"""Watchdog: keeps each enabled TV showing its configured url (spec B2 and B3)."""
import collections
import logging
import threading
import time
from dataclasses import dataclass

from backend import BACKDROP_APP_ID, DASHCAST_APP_ID
from config import mask_url

log = logging.getLogger("castmanager")

RECAST_MIN_INTERVAL_S = 60    # at most one re-cast per TV every minute
# Offline reconnects: most drops are a Wi-Fi blip or a reboot of a minute or two, so retry every
# FAST_RETRY_S for the first FAST_RETRY_WINDOW_S, then back off from BACKOFF_SLOW_START_S,
# doubling to BACKOFF_MAX_S.
FAST_RETRY_S = 15
FAST_RETRY_WINDOW_S = 120
BACKOFF_SLOW_START_S = 30
BACKOFF_MAX_S = 120
QUIT_SETTLE_S = 8             # how long to wait for a TV to go idle after stopping its app
POKE_SETTLE_S = 1.0           # coalesce a burst of device change events into one check
CAST_GRACE_S = 20             # after a cast, a TV briefly reporting idle is still launching
RESTART_PAUSE_S = 3           # soft restart: idle time between quitting the app and casting again
EVENTS_KEPT = 200
# A TV that stops answering at its IP may just have a new DHCP address (all but one TV moved on
# 2026-11-17). After FIND_AFTER_S offline, or when another device answers at its IP, search the TV
# subnets for its UUID and follow it. One search covers every TV; at most one per FIND_MIN_GAP_S.
FIND_AFTER_S = 45
FIND_MIN_GAP_S = 300


def _fmt_s(seconds):
    seconds = int(seconds or 0)
    return f"{seconds // 60}m {seconds % 60}s" if seconds >= 60 else f"{seconds}s"


def classify(app_id, display_name):
    """Return 'showing' (DashCast), 'idle' (Backdrop or no app) or 'other'."""
    if app_id == DASHCAST_APP_ID:
        return "showing"
    if not app_id or app_id == BACKDROP_APP_ID or display_name == "Backdrop":
        return "idle"
    return "other"


def wants_recast(kind, takeover):
    """The B3 table: should the watchdog re-cast a TV in this state?"""
    if kind == "showing":
        return False
    if kind == "idle":
        return True
    return takeover == "always"


def cast_refusal(tv, current_tv, device=None):
    """Return why a cast must not happen, or None when it is allowed.

    tv is the TV being cast to, current_tv is the same TV as it is in config right now
    (None if it was removed), device is the connected DeviceStatus (None = skip UUID check).
    """
    if current_tv is None:
        return "not in config"
    if not current_tv.get("enabled"):
        return "disabled"
    if not (current_tv.get("url") or "").strip():
        return "no url"
    if device is not None:
        want = (current_tv.get("uuid") or "").lower()
        if not want:
            return "no UUID in config"
        if device.uuid.lower() != want:
            return "wrong device at this IP"
    return None


@dataclass
class TVState:
    status: str = "starting"
    now_showing: str = ""
    last_check: float | None = None
    last_recast: float | None = None
    recasts_today: int = 0
    recast_day: str = ""
    paused: bool = False
    handle: object = None
    backoff_s: float = 0
    next_attempt: float = 0
    pending: str | None = "startup"   # reason for a cast owed (startup or url change)
    seen: tuple | None = None          # (ip, uuid, url) last applied
    offline_since: float | None = None # first failed reconnect of the current outage
    down_since: float | None = None    # when the TV stopped showing its page (unplanned)
    drops_today: int = 0
    drop_day: str = ""
    last_drop: float | None = None
    last_down_s: float | None = None   # length of the last outage, once it recovered
    poke_pending: bool = False
    connected_at: float | None = None  # when the current connection was opened


class Watchdog:
    def __init__(self, store, backend, clock=time.time, sleep=time.sleep, spawn=None):
        self.store = store
        self.backend = backend
        self.clock = clock
        self.sleep = sleep
        # How the device search runs: a background thread (tests pass a synchronous runner).
        self.spawn = spawn or (lambda fn: threading.Thread(target=fn, daemon=True).start())
        self._finding = False
        self._last_find = None
        self.last_find_result = None   # {"t", "subnets", "found", "moved"} of the last search
        self._states = {}
        self._locks = {}
        self._meta = threading.Lock()
        self.events = collections.deque(maxlen=EVENTS_KEPT)   # newest last

    # ------------------------------------------------------------ helpers

    def _lock_for(self, tv_id):
        with self._meta:
            return self._locks.setdefault(tv_id, threading.RLock())

    def _state(self, tv_id):
        with self._meta:
            return self._states.setdefault(tv_id, TVState())

    def _event(self, tv, text):
        self.events.append({"t": self.clock(), "tv_id": tv["id"], "name": tv["name"], "event": text})

    def _set_status(self, tv, st, status):
        if st.status == status:
            return
        log.info("%s (%s): status %s -> %s", tv["name"], tv["ip"], st.status, status)
        old, st.status = st.status, status
        now = self.clock()
        # A drop is the TV leaving its page on its own: going offline, back to the idle screen,
        # or another app. Our own re-casts (showing -> casting), pausing and disabling are not.
        unplanned = status in ("offline", "idle", "error") or status.startswith("in use")
        if old == "showing" and unplanned and st.down_since is None:
            day = time.strftime("%Y-%m-%d", time.localtime(now))
            if st.drop_day != day:
                st.drop_day, st.drops_today = day, 0
            st.drops_today += 1
            st.down_since = st.last_drop = now
            self._event(tv, f"dropped ({status})")
            log.warning("%s (%s): dropped (%s)", tv["name"], tv["ip"], status)
        elif status == "showing" and st.down_since is not None:
            st.last_down_s = now - st.down_since
            st.down_since = None
            self._event(tv, f"back after {_fmt_s(st.last_down_s)}")
            log.info("%s (%s): back after %s", tv["name"], tv["ip"], _fmt_s(st.last_down_s))
        elif status in ("paused", "disabled") and st.down_since is not None:
            st.down_since = None   # a manual stop ends the outage tracking

    def _retry_later(self, st, now):
        """Schedule the next reconnect of an offline TV (fast at first, then backing off)."""
        if st.offline_since is None:
            st.offline_since = now
        if now - st.offline_since < FAST_RETRY_WINDOW_S:
            st.backoff_s = FAST_RETRY_S
        else:
            st.backoff_s = min(max(st.backoff_s * 2, BACKOFF_SLOW_START_S), BACKOFF_MAX_S)
        st.next_attempt = now + st.backoff_s

    def _poke(self, tv_id):
        """Device change event (connection or app): check that TV now instead of waiting for the
        next pass. Runs on a library thread, so hand off to a short-lived thread."""
        st = self._state(tv_id)
        with self._meta:
            if st.poke_pending:
                return
            st.poke_pending = True

        def go():
            self.sleep(POKE_SETTLE_S)
            st.poke_pending = False
            try:
                self.check_tv(tv_id)
            except Exception:
                log.exception("event check failed for %s", tv_id)
        threading.Thread(target=go, daemon=True).start()

    def _disconnect(self, st):
        if st.handle is not None:
            try:
                self.backend.disconnect(st.handle)
            except Exception:
                pass
            st.handle = None

    def _track_config(self, tv, st):
        seen = (tv["ip"], tv["uuid"], tv["url"])
        if st.seen is not None:
            if seen[:2] != st.seen[:2]:
                log.info("%s: ip or uuid changed, reconnecting", tv["name"])
                self._disconnect(st)
                st.backoff_s = st.next_attempt = 0
            if seen[2] != st.seen[2] and seen[2]:
                st.pending = "url changed"
        st.seen = seen

    def _ensure_connected(self, tv, st, now):
        if st.handle is not None:
            return st.handle
        if now < st.next_attempt:
            self._set_status(tv, st, "offline")
            return None
        try:
            tv_id = tv["id"]
            st.handle = self.backend.connect(tv["ip"], tv["uuid"], on_change=lambda: self._poke(tv_id))
        except Exception as e:
            self._retry_later(st, now)
            log.warning("%s (%s): connect failed: %s; retry in %ds", tv["name"], tv["ip"], e, st.backoff_s)
            self._set_status(tv, st, "offline")
            if tv["uuid"] and now - st.offline_since >= FIND_AFTER_S:
                self.request_find(f'{tv["name"]} offline')
            return None
        st.backoff_s = st.next_attempt = 0
        st.offline_since = None
        st.connected_at = now
        log.info("%s (%s): connected", tv["name"], tv["ip"])
        return st.handle

    def _connected_status(self, tv, st, now):
        """Return (handle, DeviceStatus) or (None, None) when offline. A lost connection gets one
        immediate fresh reconnect; after that the backoff applies."""
        for attempt in (1, 2):
            handle = self._ensure_connected(tv, st, now)
            if handle is None:
                return None, None
            try:
                return handle, self.backend.status(handle)
            except Exception as e:
                log.warning("%s (%s): connection lost: %s", tv["name"], tv["ip"], e)
                self._disconnect(st)
                if attempt == 2:
                    self._retry_later(st, now)
                    self._set_status(tv, st, "offline")
        return None, None

    def _safe_cast(self, tv, st, handle, device, reason, now):
        """The only place that calls backend.cast. Returns (ok, message)."""
        refusal = cast_refusal(tv, self.store.tv(tv["id"]), device)
        if refusal:
            log.warning("%s: refused to cast (%s): %s", tv["name"], reason, refusal)
            return False, refusal
        self._stop_running_app(tv, handle)
        self.backend.cast(handle, tv["url"])
        day = time.strftime("%Y-%m-%d", time.localtime(now))
        if st.recast_day != day:
            st.recast_day, st.recasts_today = day, 0
        st.recasts_today += 1
        st.last_recast = now
        log.info("%s (%s): cast %s, reason: %s", tv["name"], tv["ip"], mask_url(tv["url"]), reason)
        self._set_status(tv, st, "casting")
        return True, "cast sent"

    def _stop_running_app(self, tv, handle):
        """Quit whatever app the TV is running before casting. DashCast force mode replaces its
        own receiver with the page it loads, so a TV already showing a page reports DashCast but
        has nothing left to accept a new url; only a fresh launch takes it (bug seen 2026-10-15)."""
        dev = self.backend.status(handle)
        if classify(dev.app_id, dev.display_name) == "idle":
            return
        log.info("%s: stopping %s before casting", tv["name"], dev.display_name or dev.app_id)
        self.backend.quit(handle)
        waited = 0.0
        while waited < QUIT_SETTLE_S:
            dev = self.backend.status(handle)
            if classify(dev.app_id, dev.display_name) == "idle":
                return
            self.sleep(0.5)
            waited += 0.5
        log.warning("%s: still running %s after stopping it; casting anyway", tv["name"], dev.display_name or dev.app_id)

    # ------------------------------------------------------------ the check

    def check_tv(self, tv_id):
        with self._lock_for(tv_id):
            tv = self.store.tv(tv_id)
            if tv is None:
                return
            st = self._state(tv_id)
            now = self.clock()
            st.last_check = now
            self._track_config(tv, st)

            if not tv["enabled"]:
                self._disconnect(st)
                self._set_status(tv, st, "disabled")
                return
            if st.paused:
                self._set_status(tv, st, "paused")
                return

            handle, dev = self._connected_status(tv, st, now)
            if dev is None:
                return
            st.now_showing = dev.display_name or "nothing"

            refusal = cast_refusal(tv, tv, dev)
            if refusal == "wrong device at this IP":
                self.request_find(f"another device answers at {tv['name']}'s IP")
            if refusal in ("wrong device at this IP", "no UUID in config"):
                self._set_status(tv, st, "wrong device" if refusal.startswith("wrong") else "no UUID set")
                return

            kind = classify(dev.app_id, dev.display_name)
            takeover = self.store.get()["takeover"]
            if refusal == "no url":
                self._set_status(tv, st, "no url")
                return
            if (kind == "idle" and st.status == "casting" and st.last_recast is not None
                    and now - st.last_recast < CAST_GRACE_S):
                return  # the TV passes through "no app" while DashCast launches; still casting
            if kind == "showing":
                self._set_status(tv, st, "showing")
            elif kind == "idle":
                self._set_status(tv, st, "idle")
            else:
                self._set_status(tv, st, f"in use by {dev.display_name or dev.app_id}")

            want = wants_recast(kind, takeover)
            refresh_s = self.store.get()["refresh_interval_s"]
            if kind == "showing" and st.last_recast is None:
                st.last_recast = now  # already showing when we started: count the refresh from now
            if (not st.pending and kind == "showing" and refresh_s
                    and now - st.last_recast >= refresh_s):
                # A long-running Chromecast page can stop repainting while its timers keep
                # running (slides stuck, seen 2026-10-16); a fresh receiver launch clears it.
                st.pending = f"scheduled refresh (every {refresh_s // 60} min)"
            if st.pending and (want or kind == "showing"):
                ok, _ = self._safe_cast(tv, st, handle, dev, st.pending, now)
                if ok:
                    st.pending = None
            elif want:
                reason = "TV was idle" if kind == "idle" else f"takeover=always, TV showed {st.now_showing}"
                # A connection opened since the last cast (the TV went offline or restarted after
                # it) means that cast never reached the TV: cast at once instead of holding.
                fresh = st.last_recast is not None and (st.connected_at or 0) > st.last_recast
                if fresh:
                    self._safe_cast(tv, st, handle, dev, reason + " (reconnected)", now)
                elif st.last_recast is not None and now - st.last_recast < RECAST_MIN_INTERVAL_S:
                    log.info("%s: %s but re-cast held (%ds limit)", tv["name"], kind, RECAST_MIN_INTERVAL_S)
                elif st.down_since is not None and st.last_recast is not None and st.last_recast >= st.down_since:
                    # This drop already got a re-cast on this same connection and it didn't take.
                    self._soft_restart(tv, st, "auto soft restart (re-cast didn't take)")
                else:
                    self._safe_cast(tv, st, handle, dev, reason, now)

    # ------------------------------------------------------------ following TVs that moved

    def request_find(self, reason, force=False):
        """Start a device search unless one is running or ran in the last FIND_MIN_GAP_S
        (force skips the gap, for the web page's Find button). Returns True when started."""
        now = self.clock()
        with self._meta:
            if self._finding:
                return False
            if not force and self._last_find is not None and now - self._last_find < FIND_MIN_GAP_S:
                return False
            self._finding, self._last_find = True, now

        def go():
            try:
                self.find_moved(reason)
            except Exception:
                log.exception("device search failed")
            finally:
                self._finding = False
        self.spawn(go)
        return True

    def find_now(self):
        """Run a device search now, in the caller's thread (the web page's Find button).
        Returns the result, or None when a search is already running."""
        with self._meta:
            if self._finding:
                return None
            self._finding, self._last_find = True, self.clock()
        try:
            self.find_moved("Find button")
            return self.last_find_result
        finally:
            self._finding = False

    def find_moved(self, reason=""):
        """Search the TV subnets for every configured UUID and point each TV found at a new IP
        there. The next check reconnects it (_track_config sees the IP change). Returns the ids moved."""
        subnets = self.store.find_subnets()
        log.info("device search (%s): %s", reason or "manual", ", ".join(subnets))
        found = self.backend.find(subnets)
        moved = []
        tvs = [t for t in self.store.tvs() if t["uuid"]]
        for tv in tvs:
            ip = found.get(tv["uuid"])
            if not ip or ip == tv["ip"]:
                continue
            self.store.update_tv(tv["id"], {"ip": ip})
            moved.append(tv["id"])
            self._event(tv, f'found at new IP {ip} (was {tv["ip"]})')
            log.warning("%s: found at new IP %s (was %s); config updated", tv["name"], ip, tv["ip"])
        missing = [t["name"] for t in tvs if t["uuid"] not in found]
        log.info("device search done: %d of %d TVs found, %d moved%s", len(tvs) - len(missing), len(tvs),
                 len(moved), f'; not found: {", ".join(missing)}' if missing else "")
        self.last_find_result = {"t": self.clock(), "subnets": subnets, "found": len(tvs) - len(missing),
                                 "moved": moved, "missing": missing}
        return moved

    def check_once(self):
        for tv in self.store.tvs():
            try:
                self.check_tv(tv["id"])
            except Exception:
                # One TV's failure must never stop the loop for the others.
                log.exception("%s (%s): check failed", tv["name"], tv["ip"])
                st = self._state(tv["id"])
                self._disconnect(st)  # start fresh next time
                self._set_status(tv, st, "error")
        with self._meta:
            live = {t["id"] for t in self.store.tvs()}
            for gone in set(self._states) - live:
                self._disconnect(self._states.pop(gone))

    def _next_wait(self):
        """Seconds until the next pass: the check interval, or sooner when an offline TV is due
        for its next reconnect attempt."""
        wait = float(self.store.get()["check_interval_s"])
        now = self.clock()
        with self._meta:
            due = [st.next_attempt for st in self._states.values() if st.handle is None and st.next_attempt]
        if due:
            wait = min(wait, max(1.0, min(due) - now))
        return wait

    def run(self, stop_event):
        log.info("watchdog started")
        while not stop_event.is_set():
            self.check_once()
            stop_event.wait(self._next_wait())
        for st in list(self._states.values()):
            self._disconnect(st)
        log.info("watchdog stopped")

    def check_soon(self, tv_id):
        """Run one check for a TV in the background (after an edit)."""
        def go():
            try:
                self.check_tv(tv_id)
            except Exception:
                log.exception("background check failed for %s", tv_id)
        threading.Thread(target=go, daemon=True).start()

    # ------------------------------------------------------------ actions from the web page

    def cast_now(self, tv_id):
        with self._lock_for(tv_id):
            tv = self.store.tv(tv_id)
            st = self._state(tv_id)
            refusal = cast_refusal(tv, tv)
            if refusal:
                return False, refusal
            st.paused = False
            st.next_attempt = 0  # a manual cast skips the offline backoff
            now = self.clock()
            handle, dev = self._connected_status(tv, st, now)
            if dev is None:
                return False, "offline"
            ok, msg = self._safe_cast(tv, st, handle, dev, "manual cast", now)
            if ok:
                st.pending = None
            return ok, msg

    def restart(self, tv_id):
        """Soft restart: drop the connection and open a fresh one, quit the app on the TV, leave
        it idle for RESTART_PAUSE_S, then cast its url. Cast now keeps the existing connection;
        this also clears a connection that has gone stale. It cannot reboot the Chromecast
        itself (cast firmware 1.50 needs a Google-issued token for that)."""
        with self._lock_for(tv_id):
            tv = self.store.tv(tv_id)
            refusal = cast_refusal(tv, tv)
            if refusal:
                return False, refusal
            st = self._state(tv_id)
            st.paused = False
            return self._soft_restart(tv, st, "soft restart")

    def _soft_restart(self, tv, st, reason):
        """The restart itself (caller holds the TV's lock): fresh connection, quit, pause, cast."""
        self._disconnect(st)
        st.backoff_s = st.next_attempt = 0
        st.offline_since = None
        handle, dev = self._connected_status(tv, st, self.clock())
        if dev is None:
            return False, "offline (could not reconnect)"
        refusal = cast_refusal(tv, self.store.tv(tv["id"]), dev)
        if refusal:
            return False, refusal
        log.info("%s (%s): %s", tv["name"], tv["ip"], reason)
        self._stop_running_app(tv, handle)
        self.sleep(RESTART_PAUSE_S)
        ok, msg = self._safe_cast(tv, st, handle, self.backend.status(handle), reason, self.clock())
        if ok:
            st.pending = None
            self._event(tv, reason)
        return ok, "restarted" if ok else msg

    def restart_all(self):
        """Soft-restart every enabled TV that is not paused, all at once. Returns one result per TV."""
        tvs = [t for t in self.store.tvs() if t["enabled"] and not self._state(t["id"]).paused]
        results = {}

        def one(t):
            try:
                results[t["id"]] = self.restart(t["id"])
            except Exception as e:
                log.exception("%s (%s): soft restart failed", t["name"], t["ip"])
                results[t["id"]] = (False, f"failed: {e}")
        threads = [threading.Thread(target=one, args=(t,), daemon=True) for t in tvs]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        return [{"id": t["id"], "name": t["name"], "ok": results[t["id"]][0], "message": results[t["id"]][1]}
                for t in tvs]

    def stop(self, tv_id):
        with self._lock_for(tv_id):
            tv = self.store.tv(tv_id)
            if tv is None:
                return False, "not in config"
            st = self._state(tv_id)
            st.paused = True
            self._set_status(tv, st, "paused")
            if st.handle is None:
                return True, "paused (not connected, nothing to stop)"
            try:
                dev = self.backend.status(st.handle)
                if cast_refusal(tv, tv, dev) in ("wrong device at this IP", "no UUID in config"):
                    return True, "paused (wrong device, left alone)"
                self.backend.quit(st.handle)
                log.info("%s: stopped casting and paused", tv["name"])
                return True, "stopped and paused"
            except Exception as e:
                log.warning("%s: stop failed: %s", tv["name"], e)
                self._disconnect(st)
                return True, f"paused, but quit failed: {e}"

    def set_paused(self, tv_id, paused):
        with self._lock_for(tv_id):
            tv = self.store.tv(tv_id)
            if tv is None:
                return False, "not in config"
            st = self._state(tv_id)
            st.paused = paused
            log.info("%s: %s", tv["name"], "paused" if paused else "resumed")
            self._set_status(tv, st, "paused" if paused else "resuming")
        if not paused:
            self.check_soon(tv_id)
        return True, "paused" if paused else "resumed"

    def snapshot(self):
        rows = []
        today = time.strftime("%Y-%m-%d", time.localtime(self.clock()))
        for tv in self.store.tvs():
            st = self._state(tv["id"])
            rows.append({
                "id": tv["id"], "name": tv["name"], "ip": tv["ip"], "uuid": tv["uuid"],
                "url_masked": mask_url(tv["url"]), "has_url": bool(tv["url"]),
                "enabled": tv["enabled"], "paused": st.paused, "status": st.status,
                "now_showing": st.now_showing, "last_check": st.last_check,
                "last_recast": st.last_recast,
                "recasts_today": st.recasts_today if st.recast_day == today else 0,
                "drops_today": st.drops_today if st.drop_day == today else 0,
                "last_drop": st.last_drop, "last_down_s": st.last_down_s, "down_since": st.down_since,
            })
        return rows

    def recent_events(self, limit=100):
        return list(reversed(list(self.events)))[:limit]
