"""Following a TV that got a new IP (DHCP), found by its UUID."""
import json

from fastapi.testclient import TestClient

from backend import FakeDevice, eureka_uuid
from conftest import tv
from config import ConfigStore
from watchdog import FIND_AFTER_S, FIND_MIN_GAP_S
from web import create_app

H = {"X-Requested-With": "castmanager"}


def finds(backend):
    return [c for c in backend.calls if c[0] == "find"]


def move(backend, old, new):
    backend.devices[new] = backend.devices.pop(old)


def run_offline(wd, clock, seconds, step=5):
    for _ in range(int(seconds // step)):
        wd.check_once()
        clock.advance(step)


def test_moved_tv_is_found_and_reconnected(make):
    store, backend, wd, clock = make([tv(1), tv(2)])
    wd.check_once()
    assert {t["status"] for t in wd.snapshot()} == {"casting"}
    move(backend, "10.0.201.1", "10.0.201.77")
    wd._disconnect(wd._states["tv-1"])         # the old connection is gone with the old IP
    run_offline(wd, clock, FIND_AFTER_S - 5)
    assert not finds(backend)                   # a short blip doesn't search
    run_offline(wd, clock, 20)
    assert len(finds(backend)) == 1
    assert finds(backend)[0][1] == "10.0.201.0/24"
    assert store.tv("tv-1")["ip"] == "10.0.201.77"
    assert json.load(open(store.path))["tvs"][0]["ip"] == "10.0.201.77"   # saved to config.json
    assert store.tv("tv-2")["ip"] == "10.0.201.2"                       # untouched
    wd.check_once()
    st = {t["id"]: t["status"] for t in wd.snapshot()}
    assert st["tv-1"] in ("casting", "showing")
    assert any("found at new IP 10.0.201.77 (was 10.0.201.1)" in e["event"] for e in wd.recent_events())


def test_tv_that_is_really_off_searches_at_most_every_gap(make):
    store, backend, wd, clock = make([tv(1)])
    backend.devices["10.0.201.1"].reachable = False
    run_offline(wd, clock, FIND_MIN_GAP_S * 3 + FIND_AFTER_S)
    assert 3 <= len(finds(backend)) <= 4
    assert store.tv("tv-1")["ip"] == "10.0.201.1"
    assert wd.last_find_result["missing"] == ["TV 1"]


def test_another_device_at_the_ip_triggers_a_search(make):
    # TV 1 moved to .50 and TV 2's Chromecast took TV 1's old address.
    store, backend, wd, clock = make([tv(1), tv(2)], devices={
        "10.0.201.1": FakeDevice(uuid="uuid-2"), "10.0.201.50": FakeDevice(uuid="uuid-1")})
    wd.check_once()
    assert store.tv("tv-1")["ip"] == "10.0.201.50"
    assert store.tv("tv-2")["ip"] == "10.0.201.1"
    wd.check_once()
    assert {t["status"] for t in wd.snapshot()} <= {"casting", "showing"}


def test_tv_without_uuid_is_never_searched(make):
    store, backend, wd, clock = make([tv(1, uuid="")], devices={})
    run_offline(wd, clock, FIND_AFTER_S * 3)
    assert not finds(backend)


def test_find_subnets_default_and_override(tmp_path):
    p = tmp_path / "c.json"
    p.write_text(json.dumps({"tvs": [tv(1), tv(2, ip="10.0.200.9"), tv(3)]}))
    assert ConfigStore(str(p)).find_subnets() == ["10.0.201.0/24", "10.0.200.0/24"]
    p.write_text(json.dumps({"find_subnets": ["10.0.0.5/22"], "tvs": [tv(1)]}))
    assert ConfigStore(str(p)).find_subnets() == ["10.0.0.0/22"]


def test_find_button(make):
    store, backend, wd, clock = make([tv(1), tv(2)])
    wd.check_once()
    move(backend, "10.0.201.2", "10.0.201.99")
    del backend.devices["10.0.201.1"]
    c = TestClient(create_app(store, wd, backend), base_url="http://127.0.0.1:8765")
    r = c.post("/api/find", headers=H).json()
    assert r["moved"] == ["TV 2"] and r["missing"] == ["TV 1"] and r["found"] == 1
    assert store.tv("tv-2")["ip"] == "10.0.201.99"
    assert c.post("/api/find").status_code == 403    # needs the header like every POST


def test_eureka_uuid_unreachable_is_none():
    assert eureka_uuid("127.0.0.1", timeout=0.5) is None
