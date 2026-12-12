"""Fans, vacuums, motion switches, radiator valves, hub switches and buttons,
against python-kasa's simulator with recorded data from real devices."""
import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

KASA_SRC = os.environ.get("KASA_SRC", "/tmp/fork")
pytestmark = pytest.mark.skipif(not Path(KASA_SRC, "tests").is_dir(),
                                reason="python-kasa source tree not available")
sys.path.insert(0, str(Path(__file__).parents[1] / "kasa_mqtt_bridge"))


def load(fixture, protocol):
    sys.path.insert(0, KASA_SRC)
    import pytest as _pt
    if not hasattr(_pt, "fixtures_missing_methods"):
        _pt.fixtures_missing_methods = {}
    from tests.device_fixtures import get_device_for_fixture_protocol
    return get_device_for_fixture_protocol(fixture, protocol)


def br():
    import importlib
    return importlib.import_module("bridge")


class Conn:
    def __init__(self, dev):
        self.dev, self.online, self.lock, self.host = dev, True, asyncio.Lock(), "x"

    async def update(self, force=False):
        await self.dev.update()
        return True

    async def _drop(self, err):
        raise err


class Client:
    def __init__(self):
        self.msgs = []

    async def publish(self, topic, payload, retain=False):
        self.msgs.append((topic, payload, retain))

    def last(self, topic):
        return next((p for t, p, _ in reversed(self.msgs) if t == topic), None)

    def configs(self):
        return {t: json.loads(p) for t, p, _ in self.msgs if t.endswith("/config") and p}


def entity(dev, kind, child=None, key="kasadev_x"):
    return br().Entity({"key": key, "name": "Thing", "kind": kind, "child": child},
                       Conn(dev))


def run(coro):
    return asyncio.run(coro)


def test_set_topic_parsing():
    b = br()
    assert b.parse_set_topic(f"{b.BASE}/k1/set") == ("k1", "")
    assert b.parse_set_topic(f"{b.BASE}/k1/speed/set") == ("k1", "speed")
    assert b.parse_set_topic(f"{b.BASE}/k1/state") is None
    assert b.parse_set_topic("other/k1/set") is None
    assert b.parse_set_topic(f"{b.BASE}/a/b/c/set") is None


def test_ks240_fan_and_light_parts():
    async def main():
        import families as fam
        dev = await load("KS240(US)_1.0_1.0.7.json", "SMART")
        kinds = sorted(fam.child_kind(c) for c in dev.children)
        assert kinds == ["fan", "light"]
        fan = next(c for c in dev.children if fam.child_kind(c) == "fan")
        e = br().Entity({"key": "kasadev_x", "name": "Fan", "kind": "fan", "child": "Fan",
                         "child_id": fan.device_id}, Conn(dev))
        assert e.target() is fan        # matched by ID: both parts share one name
        d = e.discovery()
        assert e.component == "fan"
        assert (d["speed_range_min"], d["speed_range_max"]) == (1, 4)
        assert d["percentage_command_topic"].endswith("/speed/set")
        c = Client()
        await e.publish(c, force=True)
        assert c.last(f"{e.t}/state") == "OFF" and c.last(f"{e.t}/speed") == "0"
        await e.command(c, "3", "speed")
        assert c.last(f"{e.t}/state") == "ON" and c.last(f"{e.t}/speed") == "3"
        await e.command(c, "9", "speed")          # clamped to the top speed
        assert c.last(f"{e.t}/speed") == "4"
        await e.command(c, "0", "speed")
        assert c.last(f"{e.t}/state") == "OFF"
        await e.command(c, "ON")
        assert c.last(f"{e.t}/state") == "ON"
    run(main())


def test_motion_switch_extras():
    async def main():
        dev = await load("KS200M(US)_1.0_1.0.12.json", "IOT")
        e = entity(dev, "switch")
        c = Client()
        await e.publish(c, force=True)
        cfg = c.configs()
        motion = cfg[f"homeassistant/binary_sensor/{e.key}_motion/config"]
        light = cfg[f"homeassistant/sensor/{e.key}_ambient_light/config"]
        assert motion["device_class"] == "motion" and motion["payload_on"] == "ON"
        assert light["unit_of_measurement"] == "%"
        assert c.last(f"{e.t}/motion") == "ON" and c.last(f"{e.t}/ambient_light") == "26"
        n = len(c.msgs)
        await e.publish(c)                     # nothing changed: nothing re-sent
        assert len(c.msgs) == n
    run(main())


def test_plain_plug_gets_no_extras():
    async def main():
        dev = await load("KP125M(US)_1.0_1.4.1.json", "SMART")
        e = entity(dev, "switch")
        c = Client()
        await e.publish(c, force=True)
        assert not [t for t in c.configs() if "_motion" in t or "_battery" in t
                    or "_ambient" in t]
    run(main())


def test_robot_vacuum():
    async def main():
        dev = await load("RV30 Max(US)_1.0_1.2.0.json", "SMART")
        e = entity(dev, "vacuum")
        sent = []
        orig = dev.protocol.query

        async def spy(request, *a, **kw):
            sent.append(request if isinstance(request, str) else list(request))
            return await orig(request, *a, **kw)
        dev.protocol.query = spy
        c = Client()
        await e.publish(c, force=True)
        cfg = c.configs()[f"homeassistant/vacuum/{e.key}/config"]
        assert e.component == "vacuum"
        assert "Standard" in cfg["fan_speed_list"] and "return_home" in cfg["supported_features"]
        st = json.loads(c.last(f"{e.t}/state"))
        assert st == {"state": "docked", "fan_speed": "Standard"}
        assert c.last(f"{e.t}/battery") == "100"
        for cmd in ("start", "pause", "return_to_base", "locate"):
            await e.command(c, cmd)
        await e.command(c, "Max", "fan_speed")
        flat = json.dumps(sent)
        for method in ("setSwitchClean", "setRobotPause", "setSwitchCharge",
                       "playSelectAudio", "setCleanAttr"):
            assert method in flat, method
    run(main())


def test_radiator_valves_on_kasa_hub():
    async def main():
        dev = await load("KH100(UK)_1.0_1.7.5.json", "SMART")
        b = br()
        hub = b.HubEntry({"key": "kasadev_hub", "name": "Hub"}, Conn(dev))
        c = Client()
        await hub.publish(c, force=True)
        climates = {t: d for t, d in c.configs().items() if "/climate/" in t}
        assert len(climates) == 2
        topic, d = next(iter(climates.items()))
        key = d["unique_id"]
        assert d["modes"] == ["off", "heat"] and d["temperature_unit"] == "C"
        assert d["min_temp"] < d["max_temp"]
        tp = f"{b.BASE}/{key}"
        assert c.last(f"{tp}/mode") == "heat" and c.last(f"{tp}/target") == "23.0"
        assert c.last(f"{tp}/current") == "23.3" and c.last(f"{tp}/action") == "idle"
        # the valves' temperature and battery still come through as sensors
        assert any("_temperature/config" in t for t in c.configs())
        await hub.child_command(c, key, "target", "21.5")
        assert c.last(f"{tp}/target") == "21.5"
        await hub.child_command(c, key, "target", "99")      # clamped
        assert float(c.last(f"{tp}/target")) == d["max_temp"]
        await hub.child_command(c, key, "mode", "off")
        assert c.last(f"{tp}/mode") == "off" and c.last(f"{tp}/action") == "off"
        assert f"{tp}/mode" in hub.topics()                  # cleared on removal
    run(main())


class FakeHub:
    """A hub whose paired devices are simulator children."""

    def __init__(self, children):
        self.children = children

    async def update(self):
        for ch in self.children:
            await ch.update()


def test_hub_switch_and_buttons():
    async def main():
        sw = await load("S210(EU)_1.0_1.9.0.json", "SMART.CHILD")
        btn = await load("S200D(EU)_1.0_1.12.0.json", "SMART.CHILD")
        b = br()
        hub = b.HubEntry({"key": "kasadev_hub", "name": "Hub"}, Conn(FakeHub([sw, btn])))
        c = Client()
        await hub.publish(c, force=True)
        cfg = c.configs()
        sw_cfg = next(d for t, d in cfg.items() if "/switch/" in t)
        ev_cfg = next(d for t, d in cfg.items() if "/event/" in t)
        assert ev_cfg["event_types"] == ["doubleClick", "singleClick"]
        sw_tp = f"{b.BASE}/{sw_cfg['unique_id']}"
        assert c.last(f"{sw_tp}/state") == "ON"
        await hub.child_command(c, sw_cfg["unique_id"], None, "OFF")
        assert c.last(f"{sw_tp}/state") == "OFF"

        ev_topic = f"{b.BASE}/{ev_cfg['unique_id']}/state"
        assert c.last(ev_topic) is None            # history never replayed
        logs = btn.protocol._transport.info["get_trigger_logs"]["logs"]
        logs.insert(0, {"event": "doubleClick", "eventId": "a", "id": 100, "timestamp": 1})
        logs.insert(0, {"event": "rotation", "eventId": "b", "id": 101, "timestamp": 2})
        await hub.publish(c)
        events = [json.loads(p)["event_type"] for t, p, r in c.msgs if t == ev_topic]
        assert events == ["doubleClick", "rotation"]
        assert all(not r for t, p, r in c.msgs if t == ev_topic)   # events not retained
        latest = [d for t, d in c.configs().items() if "/event/" in t][-1]
        assert "rotation" in latest["event_types"]
        await hub.publish(c)                        # no new presses: nothing more
        assert [t for t, *_ in c.msgs].count(ev_topic) == 2
    run(main())


def test_existing_devices_unchanged():
    """A strip outlet and a hub's motion/contact sensors publish exactly the
    entities they did before: no new controls appear on them."""
    async def main():
        import families as fam
        strip = await load("P316M(US)_1.0_1.0.12.json", "SMART") if Path(
            KASA_SRC, "tests/fixtures/smart/P316M(US)_1.0_1.0.12.json").exists() else \
            await load("P300(EU)_1.0_1.0.13.json", "SMART")
        assert all(fam.child_kind(c) == "switch" for c in strip.children)
        hub = await load("H100(AU)_1.0_1.5.23.json", "SMART")       # T310 + T100
        b = br()
        h = b.HubEntry({"key": "kasadev_hub", "name": "Hub"}, Conn(hub))
        c = Client()
        await h.publish(c, force=True)
        kinds = {t.split("/")[1] for t in c.configs()}
        assert kinds <= {"sensor", "binary_sensor"}
    run(main())
