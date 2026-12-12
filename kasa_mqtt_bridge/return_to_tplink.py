"""Return devices from the bridge to Home Assistant's TP-Link integration.

The reverse of "Migrate from TP-Link", in the order that keeps a device
working if anything fails:

  1. Add the device to the TP-Link integration (a config flow, as if set up
     by hand). If TP-Link can't set it up - e.g. its firmware still needs
     TPAP - stop: the bridge keeps the device and nothing has changed.
  2. Wait for TP-Link's entities to appear.
  3. Note each bridge entity's entity ID and settings (name, icon, area,
     voice-assistant exposure), then remove the device from the bridge.
  4. Give TP-Link's matching entities the old entity IDs and settings, so
     automations, dashboards and voice assistants carry on.

Everything Home Assistant-specific goes through a small client (HAClient),
so the logic can be tested against a fake one.
"""
from __future__ import annotations

import asyncio
import difflib
import json
import logging
import os
import re

import aiohttp

log = logging.getLogger("kasa_bridge")

# Bridge energy metric id -> names TP-Link uses for the same sensor: the
# python-kasa feature id (its translation key and new unique-id suffix) and
# the legacy unique-id suffix kept for devices set up long ago.
METRIC_FEATURES = {
    "power": ("current_consumption", "current_power_w"),
    "energy_today": ("consumption_today", "today_energy_kwh"),
    "energy_total": ("consumption_total", "total_energy_kwh"),
}
# Bridge hub sensor suffix -> (TP-Link feature id, domain)
HUB_FEATURES = {
    "motion": ("motion_detected", "binary_sensor"),
    "open": ("is_open", "binary_sensor"),
    "water_alert": ("water_alert", "binary_sensor"),
    "battery_low": ("battery_low", "binary_sensor"),
    "temperature": ("temperature", "sensor"),
    "humidity": ("humidity", "sensor"),
    "battery": ("battery_level", "sensor"),
}
ASSISTANTS = ("conversation", "cloud.alexa", "cloud.google_assistant")

SETUP_WAIT = 45     # seconds for TP-Link's entities to appear
REMOVE_WAIT = 30    # seconds for the bridge's entities to disappear
POLL = 1.5


def norm(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


class ReturnError(Exception):
    """A device could not be returned; the bridge still has it."""


# ---------------------------------------------------------------------------
# Home Assistant access (through the Supervisor proxy)
# ---------------------------------------------------------------------------

class HAClient:
    """Home Assistant's config-flow REST API and registry websocket API."""

    def __init__(self, token=None, base="http://supervisor/core"):
        self.token = token or os.environ["SUPERVISOR_TOKEN"]
        self.base = base
        self._session = None
        self._ws = None
        self._id = 0

    async def __aenter__(self):
        self._session = aiohttp.ClientSession()
        self._ws = await self._session.ws_connect(f"{self.base}/websocket")
        hello = await self._ws.receive_json()
        if hello.get("type") != "auth_required":
            raise ReturnError(f"unexpected websocket greeting: {hello}")
        await self._ws.send_json({"type": "auth", "access_token": self.token})
        res = await self._ws.receive_json()
        if res.get("type") != "auth_ok":
            raise ReturnError("Home Assistant refused the websocket login")
        return self

    async def __aexit__(self, *exc):
        if self._ws is not None:
            await self._ws.close()
        if self._session is not None:
            await self._session.close()

    async def ws(self, type_, **data):
        self._id += 1
        msg_id = self._id
        await self._ws.send_json({"id": msg_id, "type": type_, **data})
        while True:
            res = await self._ws.receive_json(timeout=30)
            if res.get("id") != msg_id:
                continue
            if not res.get("success"):
                err = res.get("error") or {}
                raise ReturnError(f"{type_}: {err.get('message') or err}")
            return res.get("result")

    async def rest(self, method, path, body=None):
        url = f"{self.base}/api{path}"
        async with self._session.request(
                method, url, json=body,
                headers={"Authorization": f"Bearer {self.token}"}) as r:
            text = await r.text()
            if r.status >= 400:
                raise ReturnError(f"{method} {path}: HTTP {r.status} {text[:200]}")
            return json.loads(text) if text else {}

    # registries
    async def entities(self):
        return await self.ws("config/entity_registry/list")

    async def entity(self, entity_id):
        return await self.ws("config/entity_registry/get", entity_id=entity_id)

    async def devices(self):
        return await self.ws("config/device_registry/list")

    async def config_entries(self, domain=None):
        kw = {"domain": domain} if domain else {}
        return await self.ws("config_entries/get", **kw)

    async def update_entity(self, entity_id, **changes):
        return await self.ws("config/entity_registry/update",
                             entity_id=entity_id, **changes)

    async def update_device(self, device_id, **changes):
        return await self.ws("config/device_registry/update",
                             device_id=device_id, **changes)

    async def expose(self, assistant, entity_id, should_expose):
        return await self.ws("homeassistant/expose_entity", assistants=[assistant],
                             entity_ids=[entity_id], should_expose=should_expose)

    # config flows
    async def flow_start(self, handler):
        return await self.rest("POST", "/config/config_entries/flow",
                               {"handler": handler, "show_advanced_options": False})

    async def flow_step(self, flow_id, data):
        return await self.rest("POST", f"/config/config_entries/flow/{flow_id}", data)

    async def flow_abort(self, flow_id):
        try:
            await self.rest("DELETE", f"/config/config_entries/flow/{flow_id}")
        except ReturnError:
            pass

    async def remove_entry(self, entry_id):
        return await self.rest("DELETE", f"/config/config_entries/entry/{entry_id}")


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------

def bridge_unique_ids(group):
    """Unique IDs (MQTT platform) of every entity the bridge publishes for a
    device: the switch/light plus energy sensors, or a hub's sensors."""
    out = set()
    for item in group["items"]:
        key = item["key"]
        if item.get("kind") == "hub":
            out.add(("hub", key))
        else:
            out.add(key)
            out.update(f"{key}_{m}" for m in METRIC_FEATURES)
    return out


def group_devices(store):
    """Bridge device list -> one group per physical device (a strip's
    outlets travel together)."""
    groups = {}
    for d in store:
        gid = norm(d.get("mac")) or d["host"]
        g = groups.setdefault(gid, {"id": gid, "host": d["host"],
                                    "mac": d.get("mac") or "", "items": []})
        g["items"].append(d)
    for g in groups.values():
        first = g["items"][0]
        g["title"] = first.get("device") or first["name"]
        g["kind"] = "hub" if first.get("kind") == "hub" else (
            "strip" if any(i.get("child") for i in g["items"]) else first.get("kind", "switch"))
    return sorted(groups.values(), key=lambda g: g["title"].lower())


def snapshot_entities(group, ereg):
    """Bridge entities of a group, from the entity registry (MQTT platform)."""
    want = bridge_unique_ids(group)
    hub_keys = {k for t, k in (w for w in want if isinstance(w, tuple))}
    out = []
    for e in ereg:
        if e.get("platform") != "mqtt":
            continue
        uid = str(e.get("unique_id") or "")
        if uid in want or any(uid.startswith(k + "_") for k in hub_keys):
            out.append(e)
    return out


# ---------------------------------------------------------------------------
# Matching TP-Link's new entities to the bridge's old ones
# ---------------------------------------------------------------------------

def _feature_of(e, names):
    uid = str(e.get("unique_id") or "")
    tk = e.get("translation_key")
    return any(tk == n or uid.endswith("_" + n) for n in names)


def _main_entity(ents, kind):
    """The device's own switch/light (not a config or diagnostic one)."""
    dom = "light" if kind == "light" else "switch"
    cands = [e for e in ents if e["entity_id"].split(".")[0] == dom
             and not e.get("entity_category") and not e.get("disabled_by")]
    cands.sort(key=lambda e: (e.get("original_name") is not None,
                              e.get("translation_key") is not None))
    return cands[0] if cands else None


def match_entities(group, old, new_ents, new_devs):
    """Pairs (old bridge entity, new TP-Link entity) for one device.

    old: bridge entity registry entries; new_ents / new_devs: the TP-Link
    entry's entities and devices. Returns (pairs, unmatched old entity IDs).
    """
    by_uid = {str(e.get("unique_id")): e for e in old}
    root = next((d for d in new_devs if not d.get("via_device_id")), None)
    children = [d for d in new_devs if d.get("via_device_id")]
    ents_of = {}
    for e in new_ents:
        ents_of.setdefault(e.get("device_id"), []).append(e)
    pairs, used = [], set()

    def pair(o, n):
        if o is not None and n is not None and n["entity_id"] not in used:
            pairs.append((o, n))
            used.add(n["entity_id"])

    if group["kind"] == "hub":
        key = group["items"][0]["key"]
        for d in children:
            tid = next((str(i[1]) for i in (d.get("identifiers") or [])
                        if i[0] == "tplink"), None)
            if not tid:
                continue
            for suffix, (feat, dom) in HUB_FEATURES.items():
                o = by_uid.get(f"{key}_{norm(tid)}_{suffix}")
                n = next((e for e in ents_of.get(d["id"], [])
                          if e["entity_id"].startswith(dom + ".")
                          and _feature_of(e, (feat,))), None)
                pair(o, n)
    else:
        # Which TP-Link device stands for each bridge item: the root for a
        # plug/switch, the outlet's own (child) device for a strip outlet.
        left = list(children)

        def device_for(item):
            if not item.get("child"):
                return root
            want = norm(item["child"])
            hit = next((d for d in left if norm(d.get("name_by_user") or d.get("name")) == want), None)
            if hit is None and left:
                score, hit = max(((difflib.SequenceMatcher(
                    None, want, norm(d.get("name_by_user") or d.get("name"))).ratio(), d)
                    for d in left), key=lambda x: x[0])
                if score < 0.6:
                    hit = None
            if hit is not None:
                left.remove(hit)
            return hit

        for item in group["items"]:
            dev = device_for(item)
            if dev is None:
                continue
            ents = ents_of.get(dev["id"], [])
            pair(by_uid.get(item["key"]), _main_entity(ents, item.get("kind")))
            for mid, names in METRIC_FEATURES.items():
                n = next((e for e in ents if e["entity_id"].startswith("sensor.")
                          and _feature_of(e, names)), None)
                pair(by_uid.get(f"{item['key']}_{mid}"), n)
    matched = {o["entity_id"] for o, _ in pairs}
    unmatched = [o["entity_id"] for o in old if o["entity_id"] not in matched]
    return pairs, unmatched


# ---------------------------------------------------------------------------
# The return itself
# ---------------------------------------------------------------------------

def _fill_form(step, creds):
    """Answer a TP-Link config-flow form with the device's host and the
    bridge's TP-Link login. None if it asks something we can't answer."""
    out = {}
    for field in step.get("data_schema") or []:
        name = field.get("name")
        if name == "host":
            out[name] = creds["host"]
        elif name in ("username", "password"):
            if not creds.get(name):
                return None
            out[name] = creds[name]
        elif "default" in field:
            out[name] = field["default"]
        elif field.get("required"):
            return None
    return out


async def find_tplink_entry(ha, mac):
    """A TP-Link entry that already has this device (by MAC), if any."""
    if not mac:
        return None
    entries = {e["entry_id"]: e for e in await ha.config_entries("tplink")}
    for d in await ha.devices():
        if any(c[0] == "mac" and norm(c[1]) == norm(mac) for c in d.get("connections") or []):
            for eid in d.get("config_entries") or []:
                if eid in entries:
                    return entries[eid]
    return None


async def add_to_tplink(ha, host, creds):
    """Run TP-Link's config flow for a host. Returns the new entry id.
    Raises ReturnError with TP-Link's own reason if it can't set it up."""
    flow = await ha.flow_start("tplink")
    flow_id = flow.get("flow_id")
    answered = set()
    try:
        for _ in range(6):
            t = flow.get("type")
            if t == "create_entry":
                res = flow.get("result") or {}
                return res.get("entry_id") if isinstance(res, dict) else res
            if t == "abort":
                raise ReturnError(f"TP-Link stopped: {flow.get('reason')}")
            if t != "form":
                raise ReturnError(f"TP-Link setup asked for something unexpected ({t})")
            step = flow.get("step_id")
            if step in answered:      # the same form again = our answer was refused
                errors = flow.get("errors") or {}
                raise ReturnError("TP-Link can't set it up: " + (
                    ", ".join(str(v) for v in errors.values()) or f"step {step} repeated"))
            answer = _fill_form(flow, {"host": host, **creds})
            if answer is None:
                raise ReturnError(f"TP-Link setup needs input the bridge can't give "
                                  f"(step {step})")
            answered.add(step)
            flow = await ha.flow_step(flow_id, answer)
        raise ReturnError("TP-Link setup didn't finish")
    except BaseException:
        await ha.flow_abort(flow_id)
        raise


async def _entry_ents(ha, entry_id):
    ents = [e for e in await ha.entities() if e.get("config_entry_id") == entry_id]
    devs = [d for d in await ha.devices() if entry_id in (d.get("config_entries") or [])]
    return ents, devs


async def return_device(ha, group, creds, drop_from_bridge, sleep=asyncio.sleep):
    """Return one device. drop_from_bridge(group) removes it from the bridge
    (store + MQTT discovery). Returns a result dict for the page."""
    result = {"title": group["title"], "host": group["host"], "entities": [],
              "warnings": []}
    old = snapshot_entities(group, await ha.entities())
    if not old:
        raise ReturnError("none of its entities were found in Home Assistant")

    # 1. TP-Link first, so a failure leaves the device on the bridge.
    existing = await find_tplink_entry(ha, group["mac"])
    created = False
    if existing:
        entry_id = existing["entry_id"]
        result["warnings"].append("was already in the TP-Link integration")
    else:
        entry_id = await add_to_tplink(ha, group["host"], creds)
        created = True

    # 2. Wait for TP-Link's entities; give up (and undo) if they don't come.
    main_ids = {o["entity_id"] for o in old
                if o["entity_id"].split(".")[0] in ("switch", "light")}
    pairs = []
    for _ in range(int(SETUP_WAIT / POLL)):
        new_ents, new_devs = await _entry_ents(ha, entry_id)
        pairs, unmatched = match_entities(group, old, new_ents, new_devs)
        if pairs and not main_ids & set(unmatched):
            break
        await sleep(POLL)
    else:
        if created:
            await ha.remove_entry(entry_id)
        raise ReturnError("TP-Link added it, but its entities didn't match the "
                          "bridge's, so nothing was changed")

    # 3. Note the old settings, then take the device off the bridge.
    saved = {}
    for o in old:
        try:
            full = await ha.entity(o["entity_id"])
        except ReturnError:
            full = o
        saved[o["entity_id"]] = full
    devs = {d["id"]: d for d in await ha.devices()}
    old_area = next((devs[o["device_id"]].get("area_id") for o in old
                     if o.get("device_id") in devs and devs[o["device_id"]].get("area_id")), None)
    # The MQTT discovery topic of every old entity, so the bridge can clear
    # them all even if a device (e.g. a hub) is offline right now.
    group["discovery_topics"] = [
        f"homeassistant/{o['entity_id'].split('.')[0]}/{o['unique_id']}/config" for o in old]
    await drop_from_bridge(group)
    gone_ids = {o["entity_id"] for o in old}
    for _ in range(int(REMOVE_WAIT / POLL)):
        if not gone_ids & {e["entity_id"] for e in await ha.entities()}:
            break
        await sleep(POLL)
    else:
        result["warnings"].append("the bridge's entities were slow to disappear; "
                                  "some entity IDs may not have been restored")

    # 4. Old IDs and settings onto TP-Link's entities. Re-read: entity IDs
    # may have changed (e.g. TP-Link's got "_2" while the old ones existed).
    current = {e.get("unique_id"): e for e in (await _entry_ents(ha, entry_id))[0]}
    taken = {e["entity_id"] for e in await ha.entities()}
    for o, n in pairs:
        n = current.get(n.get("unique_id"), n)
        want = o["entity_id"]
        s = saved.get(want, o)
        changes = {k: s.get(k) for k in ("name", "icon", "area_id") if s.get(k)}
        if n["entity_id"] != want:
            if want in taken:
                result["entities"].append({"old": want, "new": n["entity_id"], "ok": False,
                                           "note": "old ID still in use"})
                continue
            changes["new_entity_id"] = want
        if changes:
            await ha.update_entity(n["entity_id"], **changes)
        for a in ASSISTANTS:
            should = ((s.get("options") or {}).get(a) or {}).get("should_expose")
            if should is not None:
                try:
                    await ha.expose(a, want, should)
                except ReturnError:
                    pass
        taken.discard(n["entity_id"])
        taken.add(want)
        result["entities"].append({"old": want, "new": want, "ok": True})
    for o in old:
        if not any(x["entity_id"] == o["entity_id"] for x, _ in pairs):
            result["entities"].append({"old": o["entity_id"], "new": None, "ok": False,
                                       "note": "TP-Link has no matching entity"})
    if old_area:
        for d in (await _entry_ents(ha, entry_id))[1]:
            if not d.get("area_id"):
                try:
                    await ha.update_device(d["id"], area_id=old_area)
                except ReturnError:
                    pass
    result["ok"] = all(e["ok"] for e in result["entities"])
    return result


async def return_devices(groups, creds, drop_from_bridge, client=None):
    """Return several devices, one at a time. A failure on one never
    affects the others."""
    results = []
    async with (client or HAClient()) as ha:
        for g in groups:
            try:
                results.append(await return_device(ha, g, creds, drop_from_bridge))
                log.info("returned %s to TP-Link", g["title"])
            except Exception as ex:   # noqa: BLE001 - reported per device
                log.warning("could not return %s to TP-Link: %s", g["title"], ex)
                results.append({"title": g["title"], "host": g["host"], "ok": False,
                                "error": str(ex), "entities": [], "warnings": []})
    return results
