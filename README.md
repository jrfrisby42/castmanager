# Cast Manager

Keeps the office TVs (Chromecast / Google TV) showing their dashboard display links. A watchdog
checks every TV every `check_interval_s` seconds, and also the moment a TV reports a change (connection
lost, back to its idle screen, another app), and re-casts when a TV has fallen back to its idle screen. A local web page at http://127.0.0.1:8765 shows status and lets you manage the TVs.

## Setup

```
cd C:\Apps\castmanager
python -m pip install -r requirements.txt
copy config.example.json config.json
```

Edit `config.json` (or use the web page) and paste each TV's display link into `url`.
`config.json` is git-ignored because display links are secrets.

## Run

```
python main.py            # real TVs
python main.py --fake     # fake cast layer: no TV is contacted (for trying the page)
python main.py --fake --config C:\path\to\other.json --port 8799
```

The web page only listens on 127.0.0.1. Logs go to `logs\castmanager.log` (1 MB per file, 5 files).

## Config

| Key | Meaning |
|---|---|
| `port` | Web page port (default 8765) |
| `check_interval_s` | Seconds between watchdog passes (default 20, minimum 5). Device change events trigger a check at once, so this is only the safety net |
| `refresh_interval_s` | Re-cast a TV that is showing its page every this many seconds, so a frozen page gets a fresh start (default 10800 = 3 hours, minimum 600, `0` = off) |
| `takeover` | `idle_only`: re-cast only when the TV is idle or already on DashCast. `always`: also take over other apps |
| `dashboard_url` | Dashboard server for the alert-email switches (default `https://dashboard.frazil.app`) |
| `dashboard_api_key` | The dashboard's API key (its `API_KEY`). Leave blank to hide the alert-email switches |
| `tvs[]` | `name`, `ip`, `uuid`, `url`, `enabled`. An `id` is added automatically on first start |

**Alert emails** on the page turn the dashboard's alert emails on or off by kind: TV display offline,
external dashboard sign-in needed, TV slide stopped updating, and system health
(`GET`/`PUT /api/alert-emails`, which call the dashboard's `/admin/alert-emails`). The switches live
on the dashboard server, so a change applies from its next health check (within 5 minutes). Turning
off TV display emails here overrides each display's own alert setting in the dashboard.

Watchdog rules, per enabled TV:

| TV state | Action | Status |
|---|---|---|
| Showing DashCast (app 84912283) | nothing | showing |
| Idle (Backdrop or no app) | re-cast | idle, then casting |
| Another app | `idle_only`: nothing; `always`: re-cast | in use by (app) |
| Unreachable | reconnect every 15 s for the first 2 minutes, then 30 s doubling to 2 min | offline |
| UUID does not match config | never cast | wrong device |

A TV that has been showing its page for `refresh_interval_s` since its last cast is re-cast (the
app is quit and relaunched), because a Chromecast page left running for hours can stop repainting
while it still looks like it is showing. At most one watchdog re-cast per TV per minute, except
right after a reconnect: a TV that went offline or restarted after its last cast never got that
cast, so it is re-cast at once. If a drop's re-cast went through on the same connection and the
TV is still not showing a minute later, the next attempt is an automatic soft restart (see
**Restart** below). A TV that drops offline but comes back still showing its page is left alone. Each TV is also cast once at startup and
whenever its url changes. A TV with no url, no UUID, or `enabled: false` is never cast to.
Each TV's drops today, its last drop and how long it was off are shown on the page, with a list of
recent drops and recoveries (`GET /api/events`). A drop is the TV leaving its page on its own: going
offline, back to idle, or to another app; re-casts, pauses and stops are not drops.
**Stop** quits the app on the TV and pauses that TV's watchdog until you press **Resume** or **Cast now**.
**Restart** is a soft restart: it drops the connection to the TV and opens a fresh one, quits the app,
leaves the TV idle for 3 seconds and casts its url again (`POST /api/tvs/{id}/restart`). **Restart all**
does that to every enabled TV that isn't paused, all at once (`POST /api/restart-all`). Neither reboots
the Chromecast itself: on cast firmware 1.50 a reboot needs a Google-issued local auth token, so a TV
that is fully frozen or off the network still needs its power cycled.

## TVs that get a new IP

The router hands out TV addresses by DHCP, so a TV can come back at a new IP (all but one did on
2026-11-17). When a TV with a UUID has been offline for 45 s, or a different device answers at its IP,
Cast Manager searches the TV subnets for its UUID (each device's `:8008/setup/eureka_info`, which works
across subnets where mDNS doesn't), saves the new IP to `config.json` and reconnects on the next pass.
One search covers every TV, and runs at most every 5 minutes. **Find moved TVs** on the page runs one now.

`find_subnets` (list of CIDR, optional) sets the subnets searched; by default it's the /24 of every
configured TV.

## Start with Windows

From an elevated PowerShell:

```
powershell -ExecutionPolicy Bypass -File .\install_task.ps1     # register "Cast Manager"
Start-ScheduledTask -TaskName "Cast Manager"                    # start it now
powershell -ExecutionPolicy Bypass -File .\uninstall_task.ps1   # remove it
```

The task runs `pythonw main.py` at system startup as SYSTEM (no one needs to be logged on and no
password is stored) and restarts every minute on failure. It is not run as the current user because
an S4U task for an Azure AD account is accepted but never launches. Check it with
`Get-ScheduledTask -TaskName 'Cast Manager'` and the page at http://127.0.0.1:8765.

## Tests

```
python -m pytest -q
```

Tests use the fake cast layer; no TV is contacted.
