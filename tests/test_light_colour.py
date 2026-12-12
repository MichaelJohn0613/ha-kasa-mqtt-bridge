"""Colour and white-temperature support, against python-kasa's device simulator.

Needs the pinned python-kasa fork installed and its source tree (for the
simulator and recorded device fixtures) on KASA_SRC. Skipped otherwise.
"""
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
    from tests.device_fixtures import get_device_for_fixture_protocol
    return get_device_for_fixture_protocol(fixture, protocol)


def bridge():
    import importlib
    return importlib.import_module("bridge")


class Conn:
    def __init__(self, dev):
        self.dev, self.online, self.lock, self.host = dev, True, asyncio.Lock(), "x"

    async def update(self, force=False):
        await self.dev.update()
        return True


class Client:
    def __init__(self):
        self.msgs = []

    async def publish(self, topic, payload, retain=False):
        self.msgs.append((topic, payload))


def entity(dev, kind="light"):
    return bridge().Entity({"key": "kasa_bulb", "name": "Bulb", "kind": kind}, Conn(dev))


async def state_after(e, cmd):
    await e.light_command(e.target(), cmd)
    await e.conn.dev.update()
    return json.loads(e.read()[1])


def run(coro):
    return asyncio.run(coro)


def test_l535e_colour_and_white():
    async def main():
        dev = await load("L535E(EU)_3.0_1.1.8.json", "SMART")
        e = entity(dev)
        st = json.loads(e.read()[1])
        assert e.caps == (True, (2500, 6500))
        assert st["color_mode"] == "color_temp" and st["color_temp"] == 2700
        d = e.discovery()
        assert d["supported_color_modes"] == ["hs", "color_temp"]
        assert (d["min_kelvin"], d["max_kelvin"], d["color_temp_kelvin"]) == (2500, 6500, True)

        st = await state_after(e, {"state": "ON", "color": {"h": 120.4, "s": 80}})
        assert st["color_mode"] == "hs" and st["color"] == {"h": 120, "s": 80}

        st = await state_after(e, {"state": "ON", "color": {"h": 240, "s": 100},
                                   "brightness": 30})
        assert st["color"] == {"h": 240, "s": 100} and st["brightness"] == 30

        st = await state_after(e, {"state": "ON", "color_temp": 4000})
        assert st["color_mode"] == "color_temp" and st["color_temp"] == 4000

        st = await state_after(e, {"state": "ON", "color_temp": 9000})   # clamped
        assert st["color_temp"] == 6500

        st = await state_after(e, {"state": "ON", "brightness": 75})
        assert st["brightness"] == 75 and st["color_mode"] == "color_temp"

        st = await state_after(e, {"state": "OFF"})
        assert st["state"] == "OFF"
        st = await state_after(e, {"state": "ON"})
        assert st["state"] == "ON"
    run(main())


def test_kasa_kl130_colour_bulb():
    async def main():
        dev = await load("KL130(US)_1.0_1.8.11.json", "IOT")
        e = entity(dev)
        e.read()
        colour, ct = e.caps
        assert colour and ct and ct[0] < ct[1]
        st = await state_after(e, {"state": "ON", "color": {"h": 30, "s": 90}})
        assert st["color_mode"] == "hs" and st["color"] == {"h": 30, "s": 90}
        st = await state_after(e, {"state": "ON", "color_temp": ct[0] + 100})
        assert st["color_mode"] == "color_temp" and st["color_temp"] == ct[0] + 100
    run(main())


def test_dimmer_stays_brightness_only():
    async def main():
        dev = await load("HS220(US)_1.0_1.5.7.json", "IOT")
        e = entity(dev)
        st = json.loads(e.read()[1])
        assert e.caps == (False, None)
        assert e.discovery()["supported_color_modes"] == ["brightness"]
        assert st["color_mode"] == "brightness"
        st = await state_after(e, {"state": "ON", "color": {"h": 1, "s": 1}, "brightness": 40})
        assert st["brightness"] == 40     # colour ignored, brightness applied
    run(main())


def test_capabilities_announced_once():
    async def main():
        dev = await load("L535E(EU)_3.0_1.1.8.json", "SMART")
        e = entity(dev)
        c = Client()
        await e.publish(c, force=True)
        await e.publish(c, force=True)
        configs = [json.loads(p) for t, p in c.msgs if t.endswith("/config")]
        assert len(configs) == 1
        assert configs[0]["supported_color_modes"] == ["hs", "color_temp"]
    run(main())
