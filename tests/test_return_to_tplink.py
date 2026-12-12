"""Return-to-TP-Link: logic against a fake Home Assistant, plus the wire format."""
import asyncio
import copy
import json
import sys
from pathlib import Path

import pytest
from aiohttp import web

sys.path.insert(0, str(Path(__file__).parents[1] / "kasa_mqtt_bridge"))
import return_to_tplink as rtt  # noqa: E402

CREDS = {"username": "me@example.com", "password": "pw"}
MAC = "AA:BB:CC:DD:EE:01"


async def no_sleep(_s):
    await asyncio.sleep(0)


class FakeHA:
    """Just enough of HA's registries and TP-Link's config flow."""

    def __init__(self, ents, devs, tplink_result, *, refuse=None, ask_auth=True):
        self.ents = {e["entity_id"]: dict(e) for e in ents}
        self.devs = {d["id"]: dict(d) for d in devs}
        self.entries = []
        self.tplink_result = tplink_result      # (entities, devices) TP-Link creates
        self.refuse = refuse                    # errors dict to refuse with
        self.ask_auth = ask_auth
        self.exposed = []
        self.flows = {}
        self.aborted = []
        self.removed_entries = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        pass

    # registries
    async def entities(self):
        return [copy.deepcopy(e) for e in self.ents.values()]

    async def entity(self, entity_id):
        if entity_id not in self.ents:
            raise rtt.ReturnError("not found")
        return copy.deepcopy(self.ents[entity_id])

    async def devices(self):
        return [copy.deepcopy(d) for d in self.devs.values()]

    async def config_entries(self, domain=None):
        return [e for e in self.entries if domain in (None, e["domain"])]

    async def update_entity(self, entity_id, **ch):
        e = self.ents.pop(entity_id)
        new = ch.pop("new_entity_id", None)
        if new:
            assert new not in self.ents, f"{new} taken"
            e["entity_id"] = new
        e.update(ch)
        self.ents[e["entity_id"]] = e

    async def update_device(self, device_id, **ch):
        self.devs[device_id].update(ch)

    async def expose(self, assistant, entity_id, should_expose):
        self.exposed.append((assistant, entity_id, should_expose))

    # config flow
    async def flow_start(self, handler):
        assert handler == "tplink"
        self.flows["f1"] = "user"
        return {"type": "form", "flow_id": "f1", "step_id": "user",
                "data_schema": [{"name": "host", "required": True}], "errors": {}}

    async def flow_step(self, flow_id, data):
        step = self.flows[flow_id]
        if step == "user":
            assert data == {"host": "192.168.1.20"}
            if self.refuse:
                return {"type": "form", "flow_id": flow_id, "step_id": "user",
                        "data_schema": [{"name": "host", "required": True}],
                        "errors": self.refuse}
            if self.ask_auth:
                self.flows[flow_id] = "user_auth_confirm"
                return {"type": "form", "flow_id": flow_id, "step_id": "user_auth_confirm",
                        "data_schema": [{"name": "username", "required": True},
                                        {"name": "password", "required": True}],
                        "errors": {}}
        else:
            assert data == {"username": "me@example.com", "password": "pw"}
        return self._create()

    def _create(self):
        entry = {"entry_id": "tp1", "domain": "tplink", "title": "x"}
        self.entries.append(entry)
        ents, devs = self.tplink_result
        for d in devs:
            self.devs[d["id"]] = dict(d, config_entries=["tp1"])
        for e in ents:
            eid = e["entity_id"]
            while eid in self.ents:                # HA's "_2" on a clash
                eid += "_2"
            self.ents[eid] = dict(e, entity_id=eid, config_entry_id="tp1", platform="tplink")
        return {"type": "create_entry", "result": {"entry_id": "tp1"}}

    async def flow_abort(self, flow_id):
        self.aborted.append(flow_id)

    async def remove_entry(self, entry_id):
        self.removed_entries.append(entry_id)
        self.ents = {k: v for k, v in self.ents.items() if v.get("config_entry_id") != entry_id}

    # what the bridge does when told to drop a device
    def dropper(self, log):
        async def drop(group):
            log.append(group["id"])
            uids = rtt.bridge_unique_ids(group)
            hubs = {k for t, k in (u for u in uids if isinstance(u, tuple))}
            self.ents = {k: v for k, v in self.ents.items() if not (
                v.get("platform") == "mqtt" and (v["unique_id"] in uids or any(
                    v["unique_id"].startswith(h + "_") for h in hubs)))}
        return drop


def mqtt(entity_id, uid, **kw):
    return {"entity_id": entity_id, "unique_id": uid, "platform": "mqtt",
            "device_id": "mqttdev", **kw}


def tp(entity_id, uid, device_id, **kw):
    return {"entity_id": entity_id, "unique_id": uid, "device_id": device_id,
            "original_name": None, "translation_key": None, **kw}


MQTT_DEV = {"id": "mqttdev", "identifiers": [["mqtt", "x"]], "area_id": "kitchen",
            "connections": []}


def plug_case(**ha_kw):
    store = [{"key": "kasa_aabbccddee01", "name": "Kurig", "host": "192.168.1.20",
              "mac": MAC, "kind": "switch", "entity_id": "switch.kurig"}]
    old = [mqtt("switch.kurig", "kasa_aabbccddee01", name="Coffee",
                options={"conversation": {"should_expose": True},
                         "cloud.alexa": {"should_expose": False}}),
           mqtt("sensor.kurig_current_consumption", "kasa_aabbccddee01_power"),
           mqtt("sensor.kurig_today_s_consumption", "kasa_aabbccddee01_energy_today")]
    root = {"id": "tpdev", "identifiers": [["tplink", "8006ABC"]], "via_device_id": None,
            "name": "Kurig", "connections": [["mac", MAC.lower()]]}
    new = [tp("switch.kurig", "8006ABC", "tpdev"),
           tp("switch.kurig_led", "8006ABC_led", "tpdev", entity_category="config",
              translation_key="led"),
           tp("sensor.kurig_current_consumption", "8006ABC_current_power_w", "tpdev",
              translation_key="current_consumption"),
           tp("sensor.kurig_today_s_consumption", "8006ABC_consumption_today", "tpdev",
              translation_key="consumption_today")]
    ha = FakeHA(old, [MQTT_DEV], (new, [root]), **ha_kw)
    return store, ha


def run(store, ha, ids=None):
    dropped = []
    groups = rtt.group_devices(store)
    if ids is not None:
        groups = [g for g in groups if g["id"] in ids]
    orig = rtt.asyncio.sleep
    rtt.SETUP_WAIT, rtt.REMOVE_WAIT, rtt.POLL = 0.3, 0.3, 0.1
    try:
        res = asyncio.run(rtt.return_devices(groups, CREDS, ha.dropper(dropped), client=ha))
    finally:
        rtt.asyncio.sleep = orig
    return res, dropped


def test_plug_returns_with_ids_and_settings():
    store, ha = plug_case()
    (res,), dropped = run(store, ha)
    assert res["ok"], res
    assert dropped == ["aabbccddee01"]
    e = ha.ents["switch.kurig"]
    assert e["platform"] == "tplink" and e["name"] == "Coffee"
    assert ha.ents["sensor.kurig_current_consumption"]["platform"] == "tplink"
    assert ha.ents["sensor.kurig_today_s_consumption"]["platform"] == "tplink"
    assert not any(k.endswith("_2") for k in ha.ents)
    assert ("conversation", "switch.kurig", True) in ha.exposed
    assert ("cloud.alexa", "switch.kurig", False) in ha.exposed
    assert ha.devs["tpdev"]["area_id"] == "kitchen"
    assert "switch.kurig_led" in ha.ents          # untouched extras stay


def test_tplink_refuses_device_stays_on_bridge():
    store, ha = plug_case(refuse={"base": "cannot_connect"})
    (res,), dropped = run(store, ha)
    assert not res["ok"] and "cannot_connect" in res["error"]
    assert dropped == []
    assert ha.ents["switch.kurig"]["platform"] == "mqtt"
    assert ha.aborted == ["f1"]


def test_entities_never_match_entry_is_undone():
    store, ha = plug_case()
    ha.tplink_result = ([], ha.tplink_result[1])     # entry, but no entities
    (res,), dropped = run(store, ha)
    assert not res["ok"] and "nothing was changed" in res["error"]
    assert dropped == [] and ha.removed_entries == ["tp1"]
    assert ha.ents["switch.kurig"]["platform"] == "mqtt"


def test_already_in_tplink_skips_flow():
    store, ha = plug_case()
    ents, devs = ha.tplink_result
    ha.entries.append({"entry_id": "tp1", "domain": "tplink", "title": "Kurig"})
    for d in devs:
        ha.devs[d["id"]] = dict(d, config_entries=["tp1"])
    for e in ents:
        eid = e["entity_id"] + ("_2" if e["entity_id"] in ha.ents else "")
        ha.ents[eid] = dict(e, entity_id=eid, config_entry_id="tp1", platform="tplink")
    ha.flow_start = None                                # must not be called
    (res,), _ = run(store, ha)
    assert res["ok"] and "already in the TP-Link" in res["warnings"][0]
    assert ha.ents["switch.kurig"]["platform"] == "tplink"


def test_no_login_needed_and_no_credentials_needed():
    store, ha = plug_case(ask_auth=False)
    (res,), _ = run(store, ha)
    assert res["ok"]


def test_strip_outlets_matched_by_name():
    store = [{"key": f"kasa_s_{i}", "name": n, "host": "192.168.1.20", "mac": MAC,
              "kind": "switch", "child": n, "device": "Reef strip",
              "entity_id": f"switch.{eid}"}
             for i, (n, eid) in enumerate([("Return pump", "mcp150"), ("Skimmer", "skimmer")])]
    old = [mqtt("switch.mcp150", "kasa_s_0"), mqtt("switch.skimmer", "kasa_s_1"),
           mqtt("sensor.mcp150_current_consumption", "kasa_s_0_power")]
    root = {"id": "root", "identifiers": [["tplink", "R"]], "via_device_id": None,
            "name": "Reef strip", "connections": [["mac", MAC]]}
    kids = [{"id": "c0", "identifiers": [["tplink", "R00"]], "via_device_id": "root",
             "name": "Skimmer"},
            {"id": "c1", "identifiers": [["tplink", "R01"]], "via_device_id": "root",
             "name": "Return Pump"}]
    new = [tp("switch.skimmer", "R00", "c0"), tp("switch.return_pump", "R01", "c1"),
           tp("sensor.return_pump_current_consumption", "R01_current_consumption", "c1",
              translation_key="current_consumption")]
    ha = FakeHA(old, [MQTT_DEV], (new, [root] + kids))
    (res,), _ = run(store, ha)
    assert res["ok"], res
    assert ha.ents["switch.mcp150"]["unique_id"] == "R01"       # the pump outlet
    assert ha.ents["switch.skimmer"]["unique_id"] == "R00"
    assert ha.ents["sensor.mcp150_current_consumption"]["unique_id"] == "R01_current_consumption"


def test_hub_sensors_by_device_id():
    store = [{"key": "kasa_aabbccddee01_hub", "name": "Hub", "host": "192.168.1.20",
              "mac": MAC, "kind": "hub", "id_prefix": "", "id_map": {}}]
    old = [mqtt("binary_sensor.left_bay_1_motion", "kasa_aabbccddee01_hub_s1_motion"),
           mqtt("sensor.left_bay_1_battery", "kasa_aabbccddee01_hub_s1_battery"),
           mqtt("binary_sensor.side_door", "kasa_aabbccddee01_hub_s2_open")]
    root = {"id": "h", "identifiers": [["tplink", "HUB"]], "via_device_id": None,
            "name": "Hub", "connections": [["mac", MAC]]}
    kids = [{"id": "d1", "identifiers": [["tplink", "S1"]], "via_device_id": "h", "name": "Bay 1"},
            {"id": "d2", "identifiers": [["tplink", "S2"]], "via_device_id": "h", "name": "Side"}]
    new = [tp("binary_sensor.bay_1_motion", "S1_motion_detected", "d1",
              translation_key="motion_detected"),
           tp("sensor.bay_1_battery", "S1_battery_level", "d1", translation_key="battery_level"),
           tp("binary_sensor.side_door", "S2_is_open", "d2", translation_key="is_open"),
           tp("sensor.bay_1_signal", "S1_rssi", "d1", entity_category="diagnostic")]
    ha = FakeHA(old, [MQTT_DEV], (new, [root] + kids))
    (res,), _ = run(store, ha)
    assert res["ok"], res
    assert ha.ents["binary_sensor.left_bay_1_motion"]["unique_id"] == "S1_motion_detected"
    assert ha.ents["sensor.left_bay_1_battery"]["unique_id"] == "S1_battery_level"
    assert ha.ents["binary_sensor.side_door"]["unique_id"] == "S2_is_open"


def test_one_failure_does_not_stop_others():
    store, ha = plug_case(refuse={"base": "unsupported"})
    store.append({"key": "kasa_other", "name": "Other", "host": "192.168.1.21",
                  "mac": "AA:BB:CC:DD:EE:02", "kind": "switch", "entity_id": "switch.other"})
    res, dropped = run(store, ha)
    assert len(res) == 2 and not any(r["ok"] for r in res) and dropped == []


def test_group_devices():
    store = [{"key": "a", "name": "A", "host": "h1", "mac": "M1", "child": "A", "device": "Strip"},
             {"key": "b", "name": "B", "host": "h1", "mac": "M1", "child": "B", "device": "Strip"},
             {"key": "c", "name": "Plug", "host": "h2", "kind": "light"}]
    g = rtt.group_devices(store)
    assert [(x["title"], x["kind"], len(x["items"])) for x in g] == [
        ("Plug", "light", 1), ("Strip", "strip", 2)]


# ---- wire format against a tiny fake of HA's real endpoints ----

def test_haclient_wire_format():
    seen = []

    async def ws_handler(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.send_json({"type": "auth_required"})
        auth = await ws.receive_json()
        assert auth == {"type": "auth", "access_token": "tok"}
        await ws.send_json({"type": "auth_ok"})
        async for msg in ws:
            m = json.loads(msg.data)
            seen.append(m)
            await ws.send_json({"id": m["id"] + 100, "type": "event"})   # noise first
            if m["type"] == "config/entity_registry/update":
                await ws.send_json({"id": m["id"], "type": "result", "success": False,
                                    "error": {"code": "invalid_info", "message": "taken"}})
            else:
                await ws.send_json({"id": m["id"], "type": "result", "success": True,
                                    "result": [{"entity_id": "switch.x"}]})
        return ws

    async def flow(request):
        assert request.headers["Authorization"] == "Bearer tok"
        seen.append(("flow", await request.json()))
        return web.json_response({"type": "form", "flow_id": "f", "step_id": "user"})

    async def main():
        app = web.Application()
        app.router.add_get("/core/websocket", ws_handler)
        app.router.add_post("/core/api/config/config_entries/flow", flow)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        try:
            async with rtt.HAClient("tok", f"http://127.0.0.1:{port}/core") as ha:
                assert await ha.entities() == [{"entity_id": "switch.x"}]
                with pytest.raises(rtt.ReturnError, match="taken"):
                    await ha.update_entity("switch.x", new_entity_id="switch.y")
                assert (await ha.flow_start("tplink"))["flow_id"] == "f"
        finally:
            await runner.cleanup()

    asyncio.run(main())
    assert seen[0] == {"id": 1, "type": "config/entity_registry/list"}
    assert seen[1] == {"id": 2, "type": "config/entity_registry/update",
                       "entity_id": "switch.x", "new_entity_id": "switch.y"}
    assert seen[2] == ("flow", {"handler": "tplink", "show_advanced_options": False})
