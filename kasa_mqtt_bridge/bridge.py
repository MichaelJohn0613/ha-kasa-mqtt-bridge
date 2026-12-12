"""Kasa -> MQTT bridge for Home Assistant.

Each configured device (or power-strip outlet) is published as an MQTT-discovered
switch or light. unique_id / device identifiers and an optional entity_id let it
take over entities already used by automations.

Devices come from two places:
  * the app's Configuration (options.json "devices") - fixed, edited in YAML
  * the sidebar page (stored in /data/devices.json, which is included in the
    app's backups) - added via Scan
"""
import asyncio
import difflib
import ipaddress
import json
import logging
import os
import re
import time
import urllib.error
import urllib.request
from importlib.metadata import version as _v

import aiomqtt
import yaml
from aiohttp import web
from kasa import (Credentials, Device, DeviceType, Discover, Module,
                  UnsupportedDeviceError)
from kasa.iot import IotDevice

import families as fam
import return_to_tplink as rtt

kasa_version = _v("python-kasa")
log = logging.getLogger("kasa_bridge")
VERSION = "2.1.0-dev.4"
# A development build must never touch the regular app's devices: it uses
# its own MQTT topics, its own entity unique IDs and never imports a device
# list, so both can run side by side.
DEV = "dev" in VERSION
BASE = "kasa_bridge_dev" if DEV else "kasa_bridge"
KEY = "kasadev_" if DEV else "kasa_"     # prefix of every device key / unique ID
STATUS = f"{BASE}/status"
STORE = "/data/devices.json"
# Where 1.9.0-1.11.x kept the list (so it could be carried over from the
# earlier local app). Read once to migrate; never written or deleted, so it
# stays as a backup.
LEGACY_STORE = "/share/kasa_mqtt_bridge/devices.json"
MIGRATED = "/data/.store_migrated"
UI_PORT = 8642
INGRESS_IP = "172.30.32.2"
SUPPORTED = {DeviceType.Plug, DeviceType.Strip, DeviceType.WallSwitch,
             DeviceType.Dimmer, DeviceType.Bulb, DeviceType.LightStrip,
             DeviceType.Fan, DeviceType.Vacuum}


def parse_set_topic(topic):
    """'<base>/<key>/set' or '<base>/<key>/<sub>/set' -> (key, sub or ""),
    else None."""
    if not topic.startswith(f"{BASE}/") or not topic.endswith("/set"):
        return None
    parts = topic[len(BASE) + 1:-4].split("/")
    if len(parts) == 1 and parts[0]:
        return parts[0], ""
    if len(parts) == 2 and all(parts):
        return parts[0], parts[1]
    return None


def component_of(kind):
    """HA platform for a bridge device kind."""
    return {"light": "light", "fan": "fan", "vacuum": "vacuum"}.get(kind, "switch")


def load_options():
    with open("/data/options.json") as f:
        return json.load(f)


def migrate_store():
    """One time: bring the device list from /share into /data.

    Copies when /data has no list, or has an older one (left over from before
    the move to /share). The /share file is never changed.
    """
    if DEV or os.path.exists(MIGRATED) or not os.path.exists(LEGACY_STORE):
        return
    if (not os.path.exists(STORE)
            or os.path.getmtime(LEGACY_STORE) > os.path.getmtime(STORE)):
        with open(LEGACY_STORE) as f:
            data = f.read()
        json.loads(data)  # refuse to migrate a damaged file
        tmp = STORE + ".tmp"
        with open(tmp, "w") as f:
            f.write(data)
        os.replace(tmp, STORE)
        log.info("device list copied from %s to %s (the old file is kept)",
                 LEGACY_STORE, STORE)
    with open(MIGRATED, "w") as f:
        f.write(VERSION)


def load_store():
    try:
        with open(STORE) as f:
            items = json.load(f)
    except FileNotFoundError:
        return []
    if DEV:
        # A development build only ever handles devices it added itself
        # (keys starting with its own prefix). Anything else - e.g. a list
        # copied from the regular app - belongs to the regular app: leave it
        # alone, so it's never announced or removed from here.
        foreign = [d for d in items if not str(d.get("key", "")).startswith(KEY)]
        if foreign:
            log.warning("development build: ignoring %d device(s) that belong to "
                        "the regular app", len(foreign))
        items = [d for d in items if str(d.get("key", "")).startswith(KEY)]
    return items


def save_store(items):
    os.makedirs(os.path.dirname(STORE), exist_ok=True)
    tmp = STORE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(items, f, indent=2)
    os.replace(tmp, STORE)


def supervisor_get(path):
    req = urllib.request.Request(
        f"http://supervisor{path}",
        headers={"Authorization": f"Bearer {os.environ['SUPERVISOR_TOKEN']}"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.load(r)


def mqtt_settings(opts):
    """Broker login: from the Mosquitto app via the Supervisor, else options."""
    if opts.get("mqtt_host"):
        return dict(host=opts["mqtt_host"], port=opts.get("mqtt_port", 1883),
                    username=opts.get("mqtt_username") or None,
                    password=opts.get("mqtt_password") or None)
    d = supervisor_get("/services/mqtt")["data"]
    return dict(host=d["host"], port=d["port"],
                username=d.get("username"), password=d.get("password"))


def supervisor_request(method, path):
    req = urllib.request.Request(
        f"http://supervisor{path}", method=method,
        headers={"Authorization": f"Bearer {os.environ['SUPERVISOR_TOKEN']}"})
    with urllib.request.urlopen(req, timeout=30) as r:
        body = r.read()
    return json.loads(body) if body else {}


def host_networks():
    """The Home Assistant machine's own IPv4 networks (from the Supervisor),
    for scanning when no network is set and no device is known yet. Capped
    at /22 so a wide network can't turn into thousands of probes."""
    nets = set()
    try:
        info = supervisor_request("GET", "/network/info").get("data", {})
    except Exception as ex:
        log.warning("could not read the host's network from the Supervisor: %s", ex)
        return nets
    for iface in info.get("interfaces", []):
        if not iface.get("enabled", True) or not iface.get("connected", True):
            continue
        for addr in (iface.get("ipv4") or {}).get("address", []) or []:
            try:
                n = ipaddress.ip_interface(addr).network
            except ValueError:
                continue
            if n.version == 4 and not n.is_loopback and not n.is_link_local:
                if n.prefixlen < 22:
                    n = ipaddress.ip_interface(f"{addr.split('/')[0]}/22").network
                nets.add(n)
    return nets


def remove_config_entry(entry_id):
    return supervisor_request(
        "DELETE", f"/core/api/config/config_entries/entry/{entry_id}")


def ha_path(rel):
    for base in ("/homeassistant", "/config"):
        p = os.path.join(base, rel)
        if os.path.exists(p):
            return p
    return None


def read_ha_json(name):
    rel = os.path.join(".storage", name)
    p = ha_path(rel)
    if not p:
        raise FileNotFoundError(f"can't read Home Assistant file {rel}")
    with open(p) as f:
        return json.load(f)["data"]


class _Loader(yaml.SafeLoader):
    pass


_Loader.add_multi_constructor("!", lambda loader, suffix, node: None)


def read_automations():
    out = []
    for rel in ("automations.yaml", "scripts.yaml"):
        p = ha_path(rel)
        if not p:
            continue
        try:
            with open(p) as f:
                data = yaml.load(f, Loader=_Loader) or []
        except Exception as e:
            log.warning("could not read %s: %s", rel, e)
            continue
        items = data if isinstance(data, list) else [
            dict(v, alias=v.get("alias", k)) for k, v in data.items()
            if isinstance(v, dict)]
        for a in items:
            out.append((a.get("alias") or a.get("id") or "?", json.dumps(a, default=str)))
    return out


def ha_state(entity_id):
    """Current HA state of an entity, or None if it doesn't exist."""
    try:
        return supervisor_get(f"/core/api/states/{entity_id}").get("state")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


async def open_device(host, creds, timeout, on_raw=None):
    """Discover and connect to a device. Newer Kasa devices (e.g. HS300 on
    KLAP) announce a generic family like IOT.SMARTPLUGSWITCH, so discovery
    alone opens a power strip as a single plug and its outlets are missing.
    For IOT devices reconnect so the class is chosen from the device's own
    sysinfo, as the TP-Link integration does."""
    kw = {"on_discovered_raw": on_raw} if on_raw else {}
    dev = await Discover.discover_single(host, credentials=creds,
                                         discovery_timeout=timeout, **kw)
    if dev is None or not isinstance(dev, IotDevice):
        return dev
    config = dev.config
    try:
        await dev.disconnect()
    except Exception:
        pass
    return await Device.connect(config=config)


def norm(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def slug(s):
    return re.sub(r"_+", "_", re.sub(r"[^a-z0-9]", "_", (s or "").lower())).strip("_")


class Conn:
    """One physical device (one IP). Shared by all entities on that device."""

    def __init__(self, host, creds):
        self.host = host
        self.creds = creds
        self.dev = None
        self.lock = asyncio.Lock()
        self.online = None
        self.backoff = 30
        self.retry_at = 0.0
        self.raw_logged = False
        self.entities = []

    @property
    def label(self):
        return ", ".join(e.name for e in self.entities) or self.host

    def _raw(self, raw):
        if self.raw_logged:
            return
        self.raw_logged = True
        r = (raw.get("discovery_response") or {}).get("result") or {}
        info = {k: r[k] for k in ("device_type", "device_model", "mgt_encrypt_schm",
                                  "encrypt_type") if k in r}
        log.info("%s (%s) discovery: %s", self.label, self.host, json.dumps(info))

    async def update(self, force=False):
        """Refresh the device. Returns True if reachable."""
        if self.dev is None and time.monotonic() < self.retry_at and not force:
            return False
        async with self.lock:
            try:
                if self.dev is None:
                    self.dev = await open_device(self.host, self.creds, 5,
                                                 self._raw)
                    if self.dev is None:
                        raise ConnectionError(f"no reply from {self.host}")
                await self.dev.update()
            except Exception as e:
                await self._drop(e)
                return False
        self.backoff = 30
        if self.online is not True:
            log.info("%s (%s): connected OK", self.label, self.host)
            if self.dev.children:
                log.info("  outlets on %s: %s", self.host,
                         ", ".join(repr(c.alias) for c in self.dev.children))
        self.online = True
        return True

    async def _drop(self, err):
        # Back off (30 s doubling to 10 min) so failed logins can't trigger a
        # device lockout.
        self.retry_at = time.monotonic() + self.backoff
        if self.online is not False:
            log.warning("%s (%s) unreachable: %s - retrying in %ss",
                        self.label, self.host, err, self.backoff)
        self.backoff = min(600, self.backoff * 2)
        self.online = False
        if self.dev is not None:
            try:
                await self.dev.disconnect()
            except Exception:
                pass
        self.dev = None

    async def close(self):
        if self.dev is not None:
            try:
                await self.dev.disconnect()
            except Exception:
                pass
            self.dev = None


# Energy readings published per plug/outlet: id (topic + unique_id suffix),
# python-kasa attribute, name, device_class, unit, state_class, decimals,
# entity_id suffix (matches the TP-Link integration's names).
METRICS = [
    ("power", "current_consumption", "Current consumption", "power", "W",
     "measurement", 1, "current_consumption"),
    ("energy_today", "consumption_today", "Today's consumption", "energy", "kWh",
     "total_increasing", 3, "today_s_consumption"),
    ("energy_total", "consumption_total", "Total consumption", "energy", "kWh",
     "total_increasing", 3, "total_consumption"),
]


class Entity:
    def __init__(self, cfg, conn):
        self.cfg = cfg
        self.key = cfg["key"]
        self.name = cfg["name"]
        self.child = cfg.get("child")
        self.child_id = cfg.get("child_id")
        self.kind = cfg.get("kind", "switch")
        self.entity_id = cfg.get("entity_id")
        self.device_name = cfg.get("device")
        self.conn = conn
        self.online = None
        self.state = None
        self.missing_logged = False
        self.announced_metrics = set()
        self.metric_values = {}
        # What this light can do beyond brightness, learned from the device:
        # (has_colour, (min_kelvin, max_kelvin) or None). None until known.
        self.caps = None
        self.announced_caps = None
        self.vacuum_speeds = None      # fan speed names, learned from the vacuum
        self.announced_extras = set()
        self.extra_values = {}

    t = property(lambda s: f"{BASE}/{s.key}")

    def metric_entity_id(self, suffix):
        base = (self.entity_id.split(".", 1)[1] if self.entity_id
                else slug(f"{self.device_name or ''} {self.name}"))
        return f"sensor.{base}_{suffix}"

    def _energy(self, t):
        try:
            return t.modules[Module.Energy]
        except Exception:
            return None

    def base_discovery(self):
        """Name, device and availability shared by every entity of this device."""
        if self.device_name:   # several entities share one HA device (strip)
            device = {"identifiers": [f"{BASE}_{norm(self.device_name)}"],
                      "name": self.device_name}
            name = self.name
        else:
            device = {"identifiers": [self.key], "name": self.name}
            name = None
        device.update(manufacturer="TP-Link", model="Kasa Smart Device")
        return {"name": name, "device": device, "availability_mode": "all",
                "availability": [{"topic": STATUS}, {"topic": f"{self.t}/availability"}]}

    def metric_discovery(self, mid, label, dc, unit, sc, suffix):
        d = self.base_discovery()
        d.update(name=(label if not self.device_name else f"{self.name} {label.lower()}"),
                 unique_id=f"{self.key}_{mid}", state_topic=f"{self.t}/{mid}",
                 default_entity_id=self.metric_entity_id(suffix), device_class=dc,
                 unit_of_measurement=unit, state_class=sc)
        return d

    def extra_discovery(self, mid, comp, dc, unit, label, category):
        d = self.base_discovery()
        d.update(name=(label if not self.device_name else f"{self.name} {label.lower()}"),
                 unique_id=f"{self.key}_{mid}", state_topic=f"{self.t}/{mid}",
                 default_entity_id=f"{comp}.{self.metric_entity_id(mid).split('.', 1)[1]}")
        if dc:
            d["device_class"] = dc
        if unit:
            d.update(unit_of_measurement=unit, state_class="measurement")
        if category:
            d["entity_category"] = category
        if comp == "binary_sensor":
            d.update(payload_on="ON", payload_off="OFF")
        return d

    component = property(lambda s: component_of(s.kind))

    def discovery(self):
        d = self.base_discovery()
        d.update(unique_id=self.key, state_topic=f"{self.t}/state",
                 command_topic=f"{self.t}/set")
        if self.entity_id:
            d["default_entity_id"] = self.entity_id
        if self.kind == "light":
            d.update(schema="json", brightness=True, brightness_scale=100)
            colour, ct = self.caps or (False, None)
            modes = (["hs"] if colour else []) + (["color_temp"] if ct else [])
            d["supported_color_modes"] = modes or ["brightness"]
            if ct:
                d.update(color_temp_kelvin=True, min_kelvin=ct[0], max_kelvin=ct[1])
        elif self.kind == "fan":
            d.update(payload_on="ON", payload_off="OFF",
                     percentage_state_topic=f"{self.t}/speed",
                     percentage_command_topic=f"{self.t}/speed/set",
                     speed_range_min=fam.FAN_SPEEDS[0], speed_range_max=fam.FAN_SPEEDS[1])
        elif self.kind == "vacuum":
            d.pop("name", None)
            d.update(name=None, supported_features=fam.VACUUM_FEATURES,
                     set_fan_speed_topic=f"{self.t}/fan_speed/set",
                     fan_speed_list=self.vacuum_speeds or [])
        else:
            d.update(payload_on="ON", payload_off="OFF")
        return d

    def target(self):
        dev = self.conn.dev
        if dev is None:
            return None
        if not self.child:
            return dev
        if self.child_id:
            for c in dev.children:
                if getattr(c, "device_id", None) == self.child_id:
                    return c
        for c in dev.children:
            if norm(c.alias) == norm(self.child):
                return c
        if not self.missing_logged:
            self.missing_logged = True
            log.warning("%s: no outlet named %r on %s (outlets: %s)", self.name,
                        self.child, self.conn.host,
                        ", ".join(repr(c.alias) for c in dev.children))
        return None

    def _light(self, t):
        try:
            return t.modules[Module.Light]
        except Exception:
            return None

    @staticmethod
    def light_caps(lm):
        """(has_colour, (min_kelvin, max_kelvin) or None) for a light module."""
        if lm is None:
            return (False, None)
        try:
            colour = bool(lm.has_feature("hsv"))
        except Exception:
            colour = False
        ct = None
        try:
            f = lm.get_feature("color_temp") if lm.has_feature("color_temp") else None
            lo, hi = int(f.minimum_value or 0), int(f.maximum_value or 0)
            if 0 < lo < hi:
                ct = (lo, hi)
        except Exception:
            ct = None
        return (colour, ct)

    def read(self):
        t = self.target()
        if t is None:
            return False, None
        if self.kind == "light":
            st = {"state": "ON" if t.is_on else "OFF"}
            lm = self._light(t)
            self.caps = self.light_caps(lm)
            if lm is not None and getattr(lm, "brightness", None) is not None:
                st["brightness"] = lm.brightness
            colour, ct = self.caps
            try:
                temp = int(lm.color_temp) if ct else 0
            except Exception:
                temp = 0
            # Tapo/Kasa colour bulbs report a colour temperature of 0 while
            # showing a colour, and a real temperature while in white mode.
            if ct and (temp > 0 or not colour):
                st["color_mode"] = "color_temp"
                st["color_temp"] = min(max(temp, ct[0]), ct[1])
            elif colour:
                try:
                    hsv = lm.hsv
                    st["color_mode"] = "hs"
                    st["color"] = {"h": hsv.hue, "s": hsv.saturation}
                except Exception:
                    pass
            elif "brightness" in st:
                st["color_mode"] = "brightness"
            return True, json.dumps(st)
        if self.kind == "vacuum":
            self.vacuum_speeds = fam.vacuum_speeds(t)
            state, speed, _ = fam.vacuum_status(t)
            st = {"state": state}
            if speed:
                st["fan_speed"] = speed
            return True, json.dumps(st)
        return True, "ON" if t.is_on else "OFF"

    async def publish(self, client, force=False):
        online, state = self.read() if self.conn.online else (False, self.state)
        if online and self.kind == "vacuum" and self.vacuum_speeds != self.announced_caps:
            await client.publish(f"homeassistant/{self.component}/{self.key}/config",
                                 json.dumps(self.discovery()), retain=True)
            self.announced_caps = self.vacuum_speeds
        if online and self.kind == "light" and self.caps != self.announced_caps:
            # First read, or the bulb changed what it can do: tell HA which
            # colour modes it has (re-announcing keeps the entity and its ID).
            await client.publish(f"homeassistant/{self.component}/{self.key}/config",
                                 json.dumps(self.discovery()), retain=True)
            self.announced_caps = self.caps
        if force or online != self.online:
            await client.publish(f"{self.t}/availability",
                                 "online" if online else "offline", retain=True)
        if online and (force or state != self.state):
            await client.publish(f"{self.t}/state", state, retain=True)
        self.online, self.state = online, state
        if online:
            await self.publish_extras(client, force)
            em = self._energy(self.target())
            if em is None:
                return
            for mid, attr, label, dc, unit, sc, dec, suffix in METRICS:
                try:
                    v = getattr(em, attr, None)
                except Exception:
                    v = None
                if v is None:
                    continue
                if mid not in self.announced_metrics:
                    await client.publish(
                        f"homeassistant/sensor/{self.key}_{mid}/config",
                        json.dumps(self.metric_discovery(mid, label, dc, unit, sc, suffix)),
                        retain=True)
                    self.announced_metrics.add(mid)
                v = round(float(v), dec)
                if force or v != self.metric_values.get(mid):
                    await client.publish(f"{self.t}/{mid}", str(v), retain=True)
                    self.metric_values[mid] = v

    async def publish_extras(self, client, force):
        """Fan speed, plus motion / ambient light / battery where the device
        has them - each announced the first time it's seen."""
        t = self.target()
        if t is None:
            return
        values = {}
        if self.kind == "fan":
            values["speed"] = (None, str(fam.fan_level(t)))
        for fid, mid, comp, dc, unit, label, cat in fam.EXTRAS:
            v = fam.feature_value(t, fid)
            if v is None:
                continue
            if mid not in self.announced_extras:
                await client.publish(f"homeassistant/{comp}/{self.key}_{mid}/config",
                                     json.dumps(self.extra_discovery(mid, comp, dc, unit,
                                                                     label, cat)), retain=True)
                self.announced_extras.add(mid)
            values[mid] = (comp, ("ON" if v else "OFF") if comp == "binary_sensor"
                           else str(round(v, 1) if isinstance(v, float) else v))
        for mid, (_, val) in values.items():
            if force or self.extra_values.get(mid) != val:
                await client.publish(f"{self.t}/{mid}", val, retain=True)
                self.extra_values[mid] = val

    async def sub_command(self, t, sub, payload):
        """Commands on a second topic: fan speed, vacuum fan speed."""
        if self.kind == "fan" and sub == "speed":
            level = round(float(payload))
            m = fam.module(t, "Fan")
            if level <= 0:
                await t.turn_off()
            elif m is not None:
                await m.set_fan_speed_level(min(max(level, fam.FAN_SPEEDS[0]),
                                                fam.FAN_SPEEDS[1]))
        elif self.kind == "vacuum" and sub == "fan_speed":
            m = fam.module(t, "Clean")
            if m is not None:
                await m.set_fan_speed_preset(payload)

    async def vacuum_command(self, t, payload):
        m = fam.module(t, "Clean")
        if m is None:
            return
        if payload == "start":
            await m.start()
        elif payload in ("pause", "stop"):
            await m.pause()
        elif payload == "return_to_base":
            await m.return_home()
        elif payload == "locate":
            f = t.features.get("locate")
            if f is not None:
                await f.set_value(None)

    async def light_command(self, t, cmd):
        """Apply one Home Assistant JSON light command to a device."""
        lm = self._light(t)
        if cmd.get("state") == "OFF":
            await t.turn_off()
            return
        colour, ct = self.caps if self.caps else self.light_caps(lm)
        bri = int(cmd["brightness"]) if "brightness" in cmd else None
        changed = False
        if lm is not None and colour and isinstance(cmd.get("color"), dict) \
                and "h" in cmd["color"] and "s" in cmd["color"]:
            h = int(round(float(cmd["color"]["h"]))) % 360
            sat = min(max(int(round(float(cmd["color"]["s"]))), 0), 100)
            await lm.set_hsv(h, sat, bri)
            changed = True
        elif lm is not None and ct and "color_temp" in cmd:
            k = min(max(int(round(float(cmd["color_temp"]))), ct[0]), ct[1])
            await lm.set_color_temp(k, brightness=bri)
            changed = True
        elif bri is not None and lm is not None:
            await lm.set_brightness(bri)
            changed = True
        if not t.is_on or not changed:
            await t.turn_on()

    async def command(self, client, payload, sub=None):
        # Up to 3 attempts, reconnecting in between: a missed OFF (dosing pump,
        # toaster) matters more than a slightly late one.
        for attempt in range(1, 4):
            # First try goes straight to the device when the connection is
            # already up (no refresh first - that's a full extra round trip,
            # seconds on TPAP). Retries refresh/reconnect before sending.
            fast = attempt == 1 and self.conn.dev is not None and self.conn.online
            if not fast and not await self.conn.update(force=True):
                ok = False
            else:
                try:
                    async with self.conn.lock:
                        t = self.target()
                        if t is None:
                            break
                        if sub:
                            await self.sub_command(t, sub, payload)
                        elif self.kind == "light":
                            await self.light_command(t, json.loads(payload))
                        elif self.kind == "vacuum":
                            await self.vacuum_command(t, payload)
                        elif payload == "ON":
                            await t.turn_on()
                        elif payload == "OFF":
                            await t.turn_off()
                    ok = True
                except Exception as e:
                    log.warning("%s: command %s failed (attempt %d): %s",
                                self.name, payload, attempt, e)
                    await self.conn._drop(e)
                    ok = False
            if ok:
                break
            if attempt < 3:
                await asyncio.sleep(2)
        else:
            log.error("%s: command %s FAILED after 3 attempts", self.name, payload)
        await self.conn.update(force=True)
        await safe_publish(self, client)



# Hub child sensors: module, attribute, HA component, device_class, id suffix,
# name, unit ("temp" = from the sensor's own unit setting)
SENSOR_SPECS = [
    ("MotionSensor", "motion_detected", "binary_sensor", "motion", "motion", "Motion", None),
    ("ContactSensor", "is_open", "binary_sensor", "door", "open", "Open", None),
    ("WaterleakSensor", "alert", "binary_sensor", "moisture", "water_alert", "Water alert", None),
    ("TemperatureSensor", "temperature", "sensor", "temperature", "temperature", "Temperature", "temp"),
    ("HumiditySensor", "humidity", "sensor", "humidity", "humidity", "Humidity", "%"),
    ("BatterySensor", "battery", "sensor", "battery", "battery", "Battery", "%"),
    ("BatterySensor", "battery_low", "binary_sensor", "battery", "battery_low", "Battery low", None),
]


# HA TP-Link integration feature id -> (bridge sensor suffix, HA domain), used to
# carry a hub's sensor entity IDs over when migrating it.
HA_FEATURES = {
    "motion_detected": ("motion", "binary_sensor"),
    "is_open": ("open", "binary_sensor"),
    "water_alert": ("water_alert", "binary_sensor"),
    "battery_low": ("battery_low", "binary_sensor"),
    "temperature": ("temperature", "sensor"),
    "humidity": ("humidity", "sensor"),
    "battery_level": ("battery", "sensor"),
}


class HubEntry:
    """A TP-Link hub: publishes every sensor paired to it (read-only)."""
    is_hub = True
    kind = "hub"
    component = "hub"
    child = None
    entity_id = None

    def __init__(self, cfg, conn):
        self.cfg = cfg
        self.key = cfg["key"]
        self.name = cfg["name"]
        self.conn = conn
        self.prefix = cfg.get("id_prefix") or ""
        self.id_map = cfg.get("id_map") or {}
        self.online = None
        self.state = None
        self.values = {}
        self.announced = set()
        self.retained = set()       # state topics published (cleared on removal)
        self.last_log = {}          # button: newest trigger-log id seen
        self.event_types = {}       # button: event types announced so far

    t = property(lambda s: f"{BASE}/{s.key}")

    def _cid(self, c):
        return norm(getattr(c, "device_id", None) or c.alias)

    def _device(self, c):
        return {"identifiers": [f"{BASE}_child_{self._cid(c)}"],
                "name": (f"[{self.prefix.strip('_')}] " if self.prefix else "") + c.alias,
                "manufacturer": "TP-Link",
                "model": getattr(c, "model", None) or "Hub device"}

    def _avail(self):
        return {"availability": [{"topic": STATUS}, {"topic": f"{self.t}/availability"}],
                "availability_mode": "all"}

    def controls(self):
        """Things paired to the hub that are more than sensors: radiator
        valves (climate), hub switches (switch) and buttons (event)."""
        dev = self.conn.dev
        out = []
        for c in (dev.children or []) if dev is not None else []:
            cid = self._cid(c)
            base = {"child": c, "cid": cid, "alias": c.alias}
            if fam.is_thermostat(c):
                out.append(dict(base, kind="climate", key=f"{self.key}_{cid}_climate"))
            elif fam.is_hub_switch(c):
                out.append(dict(base, kind="switch", key=f"{self.key}_{cid}_switch"))
            if fam.is_button(c):
                out.append(dict(base, kind="event", key=f"{self.key}_{cid}_event"))
        return out

    def control_discovery(self, ctl):
        k, c = ctl["key"], ctl["child"]
        tp = f"{BASE}/{k}"
        d = {"name": None, "unique_id": k, "device": self._device(c), **self._avail(),
             "default_entity_id": f"{ctl['kind']}.{self.prefix}{slug(c.alias)}"}
        if ctl["kind"] == "climate":
            st = fam.thermostat_state(c)
            d.update(modes=["off", "heat"], mode_state_topic=f"{tp}/mode",
                     mode_command_topic=f"{tp}/mode/set",
                     temperature_state_topic=f"{tp}/target",
                     temperature_command_topic=f"{tp}/target/set",
                     current_temperature_topic=f"{tp}/current",
                     action_topic=f"{tp}/action", temperature_unit=st["unit"],
                     min_temp=st["min"], max_temp=st["max"], temp_step=0.5,
                     precision=0.1)
        elif ctl["kind"] == "switch":
            d.update(state_topic=f"{tp}/state", command_topic=f"{tp}/set",
                     payload_on="ON", payload_off="OFF")
        else:
            types = sorted(self.event_types.get(ctl["cid"], set()) |
                           {"singleClick", "doubleClick"})
            d.update(name="Button", state_topic=f"{tp}/state", event_types=types,
                     device_class="button")
        return d

    def control_states(self, ctl):
        """Retained state topics -> value for a control (events excluded)."""
        k, c = ctl["key"], ctl["child"]
        tp = f"{BASE}/{k}"
        if ctl["kind"] == "climate":
            st = fam.thermostat_state(c)
            out = {f"{tp}/mode": st["mode"]}
            for name in ("target", "current", "action"):
                if name in st:
                    out[f"{tp}/{name}"] = str(st[name])
            return out
        if ctl["kind"] == "switch":
            return {f"{tp}/state": "ON" if c.is_on else "OFF"}
        return {}

    async def poll_button(self, client, ctl, force):
        """Publish button presses newer than the last one seen. The first
        read only remembers where the log is, so old presses never fire."""
        c, cid = ctl["child"], ctl["cid"]
        m = fam.module(c, "TriggerLogs")
        if m is None:
            return
        try:
            async with self.conn.lock:
                res = await m.call("get_trigger_logs", {"start_id": 0})
        except Exception as ex:
            log.debug("%s: trigger log: %s", c.alias, ex)
            return
        data = res.get("get_trigger_logs", res) if isinstance(res, dict) else {}
        logs = sorted(data.get("logs") or [], key=lambda x: x.get("id", 0))
        newest = max((x.get("id", 0) for x in logs), default=0)
        if cid not in self.last_log:
            self.last_log[cid] = newest
            return
        fresh = [x for x in logs if x.get("id", 0) > self.last_log[cid]]
        self.last_log[cid] = max(newest, self.last_log[cid])
        for x in fresh:
            ev = str(x.get("event") or "press")
            known = self.event_types.setdefault(cid, set())
            if ev not in known and ev not in ("singleClick", "doubleClick"):
                known.add(ev)      # a new kind of press: tell HA it exists first
                await client.publish(f"homeassistant/event/{ctl['key']}/config",
                                     json.dumps(self.control_discovery(ctl)), retain=True)
            await client.publish(f"{BASE}/{ctl['key']}/state",
                                 json.dumps({"event_type": ev}), retain=False)

    async def child_command(self, client, key, sub, payload):
        ctl = next((x for x in self.controls() if x["key"] == key), None)
        if ctl is None:
            log.warning("%s: no paired device for %s", self.name, key)
            return
        c = ctl["child"]
        try:
            async with self.conn.lock:
                if ctl["kind"] == "switch":
                    await (c.turn_on() if payload == "ON" else c.turn_off())
                elif ctl["kind"] == "climate":
                    m = fam.module(c, "Thermostat")
                    if sub == "mode":
                        await m.set_state(payload == "heat")
                    elif sub == "target":
                        st = fam.thermostat_state(c)
                        t = min(max(float(payload), st["min"]), st["max"])
                        await m.set_target_temperature(t)
        except Exception as ex:
            log.warning("%s: command %s %s failed: %s", c.alias, sub or "", payload, ex)
        await self.conn.update(force=True)
        await self.publish(client, force=True)

    def sensors(self):
        dev = self.conn.dev
        out = []
        if dev is None:
            return out
        for c in dev.children or []:
            cid = norm(getattr(c, "device_id", None) or c.alias)
            for mod, attr, comp, dc, suffix, label, unit in SENSOR_SPECS:
                try:
                    m = c.modules[getattr(Module, mod, mod)]
                    v = getattr(m, attr)
                except Exception:
                    continue
                if v is None:
                    continue
                if comp == "binary_sensor":
                    val = "ON" if v else "OFF"
                else:
                    val = str(round(float(v), 1)) if isinstance(v, float) else str(v)
                if unit == "temp":
                    unit = "°F" if str(getattr(m, "temperature_unit", "")) \
                        .lower().startswith("f") else "°C"
                out.append({
                    "key": f"{self.key}_{cid}_{suffix}", "comp": comp, "dc": dc,
                    "suffix": suffix, "label": label, "unit": unit, "val": val,
                    "alias": c.alias, "cid": cid,
                    "model": getattr(c, "model", None) or "Sensor",
                    "eid": self.id_map.get(f"{cid}_{suffix}")
                    or f"{comp}.{self.prefix}{slug(c.alias)}_{suffix}"})
        return out

    def topics(self):
        return (list(self.announced) + [f"{BASE}/{k.split('/')[2]}/state"
                                        for k in self.announced]
                + sorted(self.retained) + [f"{self.t}/availability"])

    async def publish(self, client, force=False):
        online = bool(self.conn.online)
        if force or online != self.online:
            await client.publish(f"{self.t}/availability",
                                 "online" if online else "offline", retain=True)
            self.online = online
        if not online:
            return
        sens = self.sensors()
        self.state = f"{len({s['cid'] for s in sens})} sensors"
        for s in sens:
            dtopic = f"homeassistant/{s['comp']}/{s['key']}/config"
            stopic = f"{BASE}/{s['key']}/state"
            if dtopic not in self.announced:
                d = {"name": s["label"], "unique_id": s["key"], "state_topic": stopic,
                     "availability": [{"topic": STATUS},
                                      {"topic": f"{self.t}/availability"}],
                     "availability_mode": "all", "device_class": s["dc"],
                     "default_entity_id": s["eid"],
                     "device": {"identifiers": [f"{BASE}_child_{s['cid']}"],
                                "name": (f"[{self.prefix.strip('_')}] " if self.prefix
                                         else "") + s["alias"],
                                "manufacturer": "TP-Link",
                                "model": s["model"]}}
                if s["comp"] == "binary_sensor":
                    d.update(payload_on="ON", payload_off="OFF")
                else:
                    d["state_class"] = "measurement"
                    if s["unit"]:
                        d["unit_of_measurement"] = s["unit"]
                if s["suffix"].startswith("battery"):
                    d["entity_category"] = "diagnostic"
                await client.publish(dtopic, json.dumps(d), retain=True)
                self.announced.add(dtopic)
                force_this = True
            else:
                force_this = force
            if force_this or self.values.get(stopic) != s["val"]:
                await client.publish(stopic, s["val"], retain=True)
                self.values[stopic] = s["val"]
        for ctl in self.controls():
            dtopic = f"homeassistant/{ctl['kind']}/{ctl['key']}/config"
            fresh = dtopic not in self.announced
            if fresh:
                await client.publish(dtopic, json.dumps(self.control_discovery(ctl)),
                                     retain=True)
                self.announced.add(dtopic)
            if ctl["kind"] == "event":
                await self.poll_button(client, ctl, force)
                continue
            try:
                states = self.control_states(ctl)
            except Exception as ex:
                log.debug("%s: %s", ctl["alias"], ex)
                continue
            for topic, val in states.items():
                if fresh or force or self.values.get(topic) != val:
                    await client.publish(topic, val, retain=True)
                    self.values[topic] = val
                    self.retained.add(topic)


async def safe_publish(e, client, force=False):
    """Publish one entity; a device-side error marks just that entity
    offline instead of tearing down the MQTT session for every device."""
    try:
        await e.publish(client, force=force)
    except aiomqtt.MqttError:
        raise
    except Exception as ex:
        if not getattr(e, "error_logged", False):
            log.warning("%s (%s): can't read state: %r", e.name, e.conn.host, ex)
            e.error_logged = True
        if e.online is not False:
            try:
                await client.publish(f"{e.t}/availability", "offline", retain=True)
            except aiomqtt.MqttError:
                raise
            e.online = False
        return
    e.error_logged = False


class Bridge:
    def __init__(self, opts):
        self.opts = opts
        self.creds = None
        if opts.get("kasa_username"):
            self.creds = Credentials(opts["kasa_username"],
                                     opts.get("kasa_password", ""))
        self.interval = max(2, int(opts.get("poll_interval", 10)))
        self.hub_interval = max(1, int(opts.get("hub_poll_interval", 2)))
        self.reload = asyncio.Event()
        self.removed = []          # entities whose discovery must be cleared
        self.conns, self.entities = {}, []
        self.build()

    def configs(self):
        """Configuration devices, overridden (same key) or extended by the
        devices managed from the page."""
        merged = {}
        for d in self.opts.get("devices", []):
            merged[d["key"]] = dict(d, source="config")
        for d in load_store():
            src = "converted" if d["key"] in merged else "added"
            merged[d["key"]] = dict(d, source=src)
        return list(merged.values())

    async def track_by_mac(self):
        """Copy Configuration devices into the page's list with their MAC, same
        key (so same entities), so they follow IP changes too."""
        sc = await self.scan()
        by_host = {d["host"]: d for d in sc["devices"] if d.get("mac")}
        store = load_store()
        have = {d["key"] for d in store}
        done, missing = [], []
        for d in self.opts.get("devices", []):
            if d["key"] in have:
                continue
            found = by_host.get(d["host"])
            if not found:
                missing.append(d["name"])
                continue
            item = {k: v for k, v in d.items() if v not in (None, "")}
            item["mac"] = found["mac"]
            store.append(item)
            done.append(d["name"])
        if done:
            save_store(store)
            self.reload.set()
        return {"converted": done, "not_found": missing}

    def build(self):
        old = {c.host: c for c in self.conns.values()}
        self.conns, self.entities = {}, []
        for d in self.configs():
            c = self.conns.get(d["host"])
            if c is None:
                c = old.pop(d["host"], None) or Conn(d["host"], self.creds)
                c.entities = []
                self.conns[d["host"]] = c
            e = HubEntry(d, c) if d.get("kind") == "hub" else Entity(d, c)
            c.entities.append(e)
            self.entities.append(e)
        self.stale_conns = list(old.values())
        log.info("%d entities on %d devices", len(self.entities), len(self.conns))

    async def announce(self, client):
        for e in self.removed:
            for t in e.get("topics", []):
                await client.publish(t, "", retain=True)
            if e.get("topics"):
                continue
            await client.publish(f"homeassistant/{e['component']}/{e['key']}/config",
                                 "", retain=True)
            for m in METRICS:
                await client.publish(f"homeassistant/sensor/{e['key']}_{m[0]}/config",
                                     "", retain=True)
            for fid, mid, comp, *_ in fam.EXTRAS:
                await client.publish(f"homeassistant/{comp}/{e['key']}_{mid}/config",
                                     "", retain=True)
            for sub in (("state", "availability") + tuple(m[0] for m in METRICS)
                        + fam.EXTRA_IDS + fam.SUB_TOPICS):
                await client.publish(f"{BASE}/{e['key']}/{sub}", "", retain=True)
        self.removed = []
        for e in self.entities:
            if getattr(e, "is_hub", False):
                e.announced = set()      # re-send hub sensor discovery
                continue
            await client.publish(f"homeassistant/{e.component}/{e.key}/config",
                                 json.dumps(e.discovery()), retain=True)
            e.announced_metrics = set()
            e.announced_extras = set()
        await client.publish(STATUS, "online", retain=True)
        for c in self.conns.values():
            await c.update(force=True)
            for e in c.entities:
                await safe_publish(e, client, force=True)

    async def poll(self, conn, client):
        hub = any(getattr(e, "is_hub", False) for e in conn.entities)
        while True:
            await conn.update()
            for e in conn.entities:
                await safe_publish(e, client)
            await asyncio.sleep(self.hub_interval if hub else self.interval)

    async def session(self, client):
        """One MQTT session; returns when a reload is requested."""
        await client.subscribe(f"{BASE}/+/set")
        await client.subscribe(f"{BASE}/+/+/set")
        await client.subscribe("homeassistant/status")
        while True:
            self.reload.clear()
            for c in self.stale_conns:
                await c.close()
            self.stale_conns = []
            await self.announce(client)
            by_key = {e.key: e for e in self.entities if not getattr(e, "is_hub", False)}
            hubs = [e for e in self.entities if getattr(e, "is_hub", False)]
            pollers = [asyncio.create_task(self.poll(c, client))
                       for c in self.conns.values()]

            async def listen():
                async for msg in client.messages:
                    topic, payload = str(msg.topic), msg.payload.decode()
                    if topic == "homeassistant/status" and payload == "online":
                        await self.announce(client)
                    elif (parsed := parse_set_topic(topic)) is not None:
                        key, sub = parsed
                        if key in by_key:
                            log.info("%s -> %s %s", by_key[key].name, sub, payload)
                            asyncio.create_task(
                                by_key[key].command(client, payload, sub or None))
                        else:
                            hub = next((h for h in hubs if key.startswith(h.key + "_")),
                                       None)
                            if hub is not None:
                                log.info("%s -> %s %s %s", hub.name, key, sub, payload)
                                asyncio.create_task(
                                    hub.child_command(client, key, sub or None, payload))

            listener = asyncio.create_task(listen())
            waiter = asyncio.create_task(self.reload.wait())
            done, _ = await asyncio.wait({listener, waiter},
                                         return_when=asyncio.FIRST_COMPLETED)
            for t in pollers + [listener, waiter]:
                t.cancel()
            if listener in done:
                listener.result()      # re-raise MQTT errors
            log.info("reloading device list")
            self.build()

    async def run_mqtt(self):
        while True:
            try:
                m = mqtt_settings(self.opts)
                async with aiomqtt.Client(
                        m["host"], m["port"], username=m["username"],
                        password=m["password"], identifier=BASE.replace("_", "-"),
                        will=aiomqtt.Will(STATUS, "offline", retain=True)) as client:
                    log.info("MQTT connected to %s:%s", m["host"], m["port"])
                    await self.session(client)
            except Exception as e:
                log.error("MQTT connection problem: %s - retrying in 10 s", e)
                for e2 in self.entities:
                    e2.online = None
                await asyncio.sleep(10)

    # ---------- sidebar page ----------

    def subnets(self):
        nets = set()
        if self.opts.get("scan_network"):
            nets.add(ipaddress.ip_network(self.opts["scan_network"], strict=False))
        for c in self.conns:
            try:
                nets.add(ipaddress.ip_network(f"{c}/24", strict=False))
            except ValueError:
                pass
        if not nets:
            nets = host_networks()
        return nets

    async def scan(self):
        """Ask every address in the device subnet(s) directly. (UDP broadcast
        doesn't leave the app's container network, unicast does.)"""
        found, unsupported, devs = {}, [], {}
        probe = asyncio.Semaphore(64)

        async def ask(ip):
            async with probe:
                try:
                    d = await open_device(ip, self.creds, 3)
                    if d is not None:
                        devs[ip] = d
                except UnsupportedDeviceError as ex:
                    unsupported.append({"host": ip, "error": str(ex)})
                except Exception:
                    pass
        nets = self.subnets()
        if not nets:
            return {"devices": [], "unsupported": [], "note":
                    "No network to scan - set 'Network to scan' in the app's "
                    "Configuration (for example 192.168.1.0/24)."}
        hosts = {str(h) for n in nets for h in n.hosts()}
        await asyncio.gather(*(ask(ip) for ip in hosts))
        sem = asyncio.Semaphore(5)
        configured = {(e.conn.host, norm(e.child or "")): e for e in self.entities}
        store = load_store()
        moved = False

        async def inspect(ip, dev):
            async with sem:
                try:
                    await asyncio.wait_for(dev.update(), 15)
                except Exception as ex:
                    found[ip] = {"host": ip, "error": str(ex), "rows": []}
                    return
            mac = (dev.mac or "").lower()
            if dev.device_type == DeviceType.Hub:
                existing = configured.get((ip, ""))
                found[ip] = {"host": ip, "alias": dev.alias or "", "model": dev.model,
                             "mac": mac, "rows": [{
                                 "key": f"{KEY}{norm(mac)}_hub", "child": None,
                                 "child_id": None, "kind": "hub",
                                 "label": f"{len(dev.children or [])} paired sensors",
                                 "suggested": "test_", "in_bridge": existing is not None,
                                 "bridge_key": existing.key if existing else None,
                                 "source": existing.cfg.get("source") if existing else None}]}
                return
            if dev.device_type not in SUPPORTED:
                found[ip] = {"host": ip, "alias": dev.alias, "model": dev.model,
                             "mac": mac, "rows": [],
                             "note": f"{dev.device_type.name} - not an on/off device"}
                return
            # Parts with their own on/off: strip outlets, or a KS240's fan
            # and light. Otherwise the device itself is the one entity.
            outlets = [c for c in (dev.children or [])
                       if c.device_type in (DeviceType.StripSocket, DeviceType.Plug,
                                            DeviceType.Fan, DeviceType.Dimmer,
                                            DeviceType.WallSwitch, DeviceType.Bulb)]
            # Part names can repeat or be blank (a KS240's fan and light often
            # share one): then name each part by what it is, and match it
            # by its ID rather than its name.
            names = [norm(c.alias) for c in outlets]
            clash = len(set(names)) < len(names) or not all(names)
            parts, targets = {}, []
            for c in outlets:
                k = fam.child_kind(c)
                label = (f"{c.alias} {k}" if c.alias and not c.alias.startswith("#")
                         else k).strip().title() if clash else c.alias
                parts[label] = k
                targets.append((label, label, getattr(c, "device_id", None)))
            if not outlets:
                targets = [(None, dev.alias, None)]
            rows = []
            for child, label, child_id in targets:
                key = f"{KEY}{norm(mac)}" + (f"_{slug(child)}" if child else "")
                kind = parts[child] if child else fam.device_kind(dev)
                suggested = f"{component_of(kind)}." + (
                    slug(f"{dev.alias or ''} {child}") if child
                    else slug(dev.alias or dev.model))
                existing = configured.get((ip, norm(child or "")))
                rows.append({
                    "key": key, "child": child, "child_id": child_id,
                    "label": label, "kind": kind,
                    "suggested": suggested,
                    "in_bridge": existing is not None,
                    "bridge_key": existing.key if existing else None,
                    "source": existing.cfg.get("source") if existing else None,
                })
            found[ip] = {"host": ip, "alias": dev.alias or "", "model": dev.model,
                         "mac": mac, "rows": rows}
            try:
                await dev.disconnect()
            except Exception:
                pass

        await asyncio.gather(*(inspect(ip, d) for ip, d in devs.items()))
        # Follow devices added from this page that changed IP (matched by MAC)
        by_mac = {norm(v.get("mac")): ip for ip, v in found.items() if v.get("mac")}
        for item in store:
            new = by_mac.get(norm(item.get("mac")))
            if new and new != item["host"]:
                log.info("%s moved %s -> %s", item["name"], item["host"], new)
                item["host"] = new
                moved = True
        if moved:
            save_store(store)
            self.reload.set()
        return {"devices": sorted(found.values(), key=lambda d: d.get("alias") or ""),
                "unsupported": unsupported}


    # ---------- migration from the TP-Link integration ----------

    async def plan(self):
        sc = await self.scan()
        entries = [e for e in read_ha_json("core.config_entries")["entries"]
                   if e.get("domain") == "tplink"]
        ereg = read_ha_json("core.entity_registry")["entities"]
        dreg = read_ha_json("core.device_registry")["devices"]
        dev_by_id = {d["id"]: d for d in dreg}
        autos = read_automations()
        scanned = [d for d in sc["devices"] if d.get("rows")]
        by_mac = {norm(d["mac"]): d for d in scanned if d.get("mac")}
        by_host = {d["host"]: d for d in scanned}
        plan = []
        for e in entries:
            eid = e["entry_id"]
            hub_row = self._hub_plan(e, ereg, dreg, dev_by_id, by_mac, by_host, autos)
            if hub_row is not None:
                plan.append(hub_row)
                continue
            mains = [x for x in ereg if x.get("config_entry_id") == eid
                     and x["entity_id"].split(".")[0] in ("switch", "light")
                     and not x.get("entity_category") and not x.get("disabled_by")]
            if not mains:
                continue
            devices = [d for d in dreg if eid in (d.get("config_entries") or [])]
            macs = {norm(c[1]) for d in devices
                    for c in (d.get("connections") or []) if c[0] == "mac"}
            old_host = (e.get("data") or {}).get("host")
            target = next((by_mac[m] for m in macs if m in by_mac), None) \
                or by_host.get(old_host)
            dev_ids = {d["id"] for d in devices} | {m.get("device_id") for m in mains}
            dev_ids.discard(None)
            row = {"entry_id": eid, "title": e.get("title"),
                   "host": target["host"] if target else old_host,
                   "model": target["model"] if target else "",
                   "items": [], "warnings": [], "checks": [],
                   "automations": sorted({a for a, js in autos
                                          if any(i in js for i in dev_ids)})}
            if target is None:
                row["warnings"].append("not found on the network - is it powered?")
                row["items"] = [{"old_entity_id": m["entity_id"]} for m in mains]
                plan.append(row)
                continue
            how_dev = "MAC" if norm(target.get("mac")) in macs else "IP"
            child_rows = [r for r in target["rows"] if r["child"]]
            parent_dev = next((d for d in devices if not d.get("via_device_id")), {})
            strip_name = target["alias"] or parent_dev.get("name_by_user") \
                or parent_dev.get("name") or target["model"]

            def add(m, r, how, child):
                kind = "light" if m["entity_id"].startswith("light.") else "switch"
                d = dev_by_id.get(m.get("device_id")) or {}
                ha_name = d.get("name_by_user") or d.get("name") or m.get("original_name")
                row["items"].append({
                    "old_entity_id": m["entity_id"], "kind": kind, "key": r["key"],
                    "child": r["child"], "device": strip_name if child else None,
                    "host": target["host"], "mac": target["mac"],
                    "in_bridge": r["in_bridge"], "match": how,
                    "name": r["child"] or target["alias"] or ha_name or target["model"],
                    "new_label": r["child"] or target["alias"] or target["model"]})

            if not child_rows:
                r = next((c for c in target["rows"] if not c["child"]), None)
                for m in mains[:1]:
                    add(m, r, how_dev, False)
                for m in mains[1:]:
                    row["warnings"].append(f"{m['entity_id']}: extra entity, not moved")
                plan.append(row)
                continue

            # Power strip: pair old outlet entities with the outlets found now.
            def texts(m):
                d = dev_by_id.get(m.get("device_id")) or {}
                return [t for t in (m["entity_id"].split(".", 1)[1], m.get("original_name"),
                                    m.get("name"), d.get("name"), d.get("name_by_user"))
                        if t]

            def ids(m):
                d = dev_by_id.get(m.get("device_id")) or {}
                return [str(m.get("unique_id") or "")] + \
                    [str(i[1]) for i in (d.get("identifiers") or [])]
            left_m, left_r = list(mains), list(child_rows)

            def take(m, r, how):
                add(m, r, how, True)
                left_m.remove(m)
                left_r.remove(r)
            for m in list(left_m):          # 1. outlet id inside the old unique id
                r = next((c for c in left_r if c["child_id"] and any(
                    i and (c["child_id"] in i or i in c["child_id"]) for i in ids(m))), None)
                if r:
                    take(m, r, "outlet id")
            for m in list(left_m):          # 2. outlet name inside the old name / id
                hits = [c for c in left_r if norm(c["child"]) and any(
                    norm(c["child"]) in norm(t) for t in texts(m))]
                if len(hits) == 1:
                    take(m, hits[0], "outlet name")
            while left_m and left_r:        # 3. closest name, best pair first
                score, m, r = max(
                    ((max(difflib.SequenceMatcher(None, norm(c["child"]), norm(t)).ratio()
                          for t in texts(mm)), mm, c) for mm in left_m for c in left_r),
                    key=lambda x: x[0])
                if score < 0.5 and not (len(left_m) == 1 and len(left_r) == 1):
                    break
                take(m, r, "similar name - CHECK" if score >= 0.5 else "last one left - CHECK")
            for m in left_m:
                row["warnings"].append(f"{m['entity_id']}: no matching outlet")
            if any("CHECK" in i["match"] for i in row["items"]):
                row["checks"].append("check the pairs marked CHECK before migrating")
            plan.append(row)
        self.last_plan = {r["entry_id"]: r for r in plan}
        return {"plan": sorted(plan, key=lambda r: r["title"] or ""),
                "automations_read": len(autos), "entries": len(entries)}

    def _hub_plan(self, e, ereg, dreg, dev_by_id, by_mac, by_host, autos):
        """Plan row for a TP-Link hub entry: map each paired sensor's old entity
        ID onto the sensor the bridge will publish (matched by device id), so
        automations keep working. None if this entry isn't a hub."""
        eid = e["entry_id"]
        devices = [d for d in dreg if eid in (d.get("config_entries") or [])]
        # A hub is recognised from HA's own registry (children linked through
        # via_device), so it doesn't depend on the scan being able to open it
        # while the bridge already holds a session to it.
        parent = next((d for d in devices if not d.get("via_device_id")), None)
        if parent is None or not any(d.get("via_device_id") for d in devices):
            return None
        mac = next((c[1] for c in (parent.get("connections") or [])
                    if c[0] == "mac"), "")
        old_host = (e.get("data") or {}).get("host")
        target = by_mac.get(norm(mac)) or by_host.get(old_host) or {}
        bridged = next((x for x in self.entities if getattr(x, "is_hub", False)
                        and (norm(x.cfg.get("mac")) == norm(mac) and mac
                             or x.conn.host == old_host)), None)
        host = target.get("host") or old_host
        if bridged is not None and bridged.conn.online:
            host = bridged.conn.host
        row = {"entry_id": eid, "title": e.get("title"), "host": host,
               "model": target.get("model") or parent.get("model") or "",
               "items": [], "warnings": [], "checks": [], "info": [],
               "automations": sorted({a for a, js in autos if any(
                   d["id"] in js for d in devices)})}
        if not mac:
            row["warnings"].append("no MAC address in HA's device registry")
        id_map, skipped = {}, 0
        for x in ereg:
            if x.get("config_entry_id") != eid or x.get("disabled_by"):
                continue
            dom = x["entity_id"].split(".")[0]
            d = dev_by_id.get(x.get("device_id")) or {}
            uid = str(x.get("unique_id") or "")
            feat = next((f for f in HA_FEATURES if uid.endswith("_" + f)), None)
            tid = next((str(i[1]) for i in (d.get("identifiers") or [])
                        if i[0] == "tplink"), None)
            if not d.get("via_device_id") or not feat or not tid \
                    or dom != HA_FEATURES[feat][1]:
                skipped += 1
                continue
            suffix = HA_FEATURES[feat][0]
            id_map[f"{norm(tid)}_{suffix}"] = x["entity_id"]
            row["items"].append({
                "old_entity_id": x["entity_id"], "key": None, "kind": "hub",
                "in_bridge": False, "match": "device id",
                "new_label": f"{d.get('name_by_user') or d.get('name')} {suffix}"})
        if not id_map:          # children aren't sensors: a strip, not a hub
            return None
        if skipped:
            row["info"].append(f"{skipped} other entities (signal, RSSI, hub "
                               "controls...) are not carried over")
        base = f"{KEY}{norm(mac)}_hub"
        old = bridged.key if bridged is not None else None
        key = base if old != base else base + "_ids"
        if old:
            row["info"].append("replaces the hub entry already on the bridge "
                               "(its test entities are removed)")
        for i in row["items"]:
            i["key"] = key
        row["hub"] = {"key": key, "replace": old,
                      "name": target.get("alias") or parent.get("name_by_user")
                      or parent.get("name") or "Hub", "host": host,
                      "mac": mac.lower(), "kind": "hub", "id_prefix": "",
                      "id_map": id_map}
        return row

    async def migrate(self, entry_ids):
        loop = asyncio.get_running_loop()
        run = lambda f, *a: loop.run_in_executor(None, f, *a)  # noqa: E731
        results, added = [], []
        for eid in entry_ids:
            row = (getattr(self, "last_plan", {}) or {}).get(eid)
            if not row or not row["items"] or any("key" not in i for i in row["items"]):
                results.append({"title": eid, "error": "not in the current plan, "
                                "or not fully matched - build the plan again"})
                continue
            if row.get("hub"):
                await self._migrate_hub(row, run, results, added)
                continue
            try:
                await run(remove_config_entry, eid)
            except Exception as ex:
                results.append({"title": row["title"], "error":
                                f"could not remove it from TP-Link: {ex}"})
                continue
            for _ in range(20):        # wait until the old entity IDs are gone
                states = [await run(ha_state, i["old_entity_id"]) for i in row["items"]]
                if all(st is None for st in states):
                    break
                await asyncio.sleep(1)
            store = load_store()
            keys = {d["key"] for d in self.configs()}
            for i in row["items"]:
                if i["in_bridge"] or i["key"] in keys:
                    continue
                d = {"key": i["key"], "name": i["name"], "host": i["host"],
                     "mac": i["mac"], "kind": i["kind"], "entity_id": i["old_entity_id"]}
                if i.get("child"):
                    d["child"] = i["child"]
                    d["device"] = i["device"]
                store.append(d)
                added.append((row["title"], i["old_entity_id"]))
            save_store(store)
            log.info("migrated %s", row["title"])
        if added:
            self.reload.set()
            await asyncio.sleep(12)
        for title, ent in added:
            st = await run(ha_state, ent)
            dup = await run(ha_state, ent + "_2")
            results.append({"title": title, "entity_id": ent,
                            "ok": st is not None and dup is None,
                            "state": st, "duplicate": dup is not None})
        return {"results": results}

    async def _migrate_hub(self, row, run, results, added):
        hub = dict(row["hub"])
        replace = hub.pop("replace", None)
        if replace:                    # clear the side-by-side test entities
            store = load_store()
            save_store([d for d in store if d["key"] != replace])
            live = next((x for x in self.entities if x.key == replace), None)
            if live is not None:
                self.removed.append({"key": replace, "topics": live.topics()})
            self.reload.set()
            await asyncio.sleep(6)
        try:
            await run(remove_config_entry, row["entry_id"])
        except Exception as ex:
            results.append({"title": row["title"], "error":
                            f"could not remove it from TP-Link: {ex}"})
            return
        ids = list(hub["id_map"].values())
        for _ in range(20):            # wait until the old entity IDs are gone
            if all([await run(ha_state, i) is None for i in ids]):
                break
            await asyncio.sleep(1)
        store = load_store()
        store.append(hub)
        save_store(store)
        added.extend((row["title"], i) for i in ids)
        log.info("migrated hub %s (%d sensor entities)", row["title"], len(ids))

    # ---------- return to the TP-Link integration ----------

    def return_plan(self):
        """Devices that can be handed back to the TP-Link integration (those
        added from the page), with the entity IDs they'll keep."""
        try:
            ereg = read_ha_json("core.entity_registry")["entities"]
        except Exception as ex:
            log.warning("could not read the entity registry: %s", ex)
            ereg = []
        rows = []
        for g in rtt.group_devices(load_store()):
            ents = sorted(e["entity_id"] for e in rtt.snapshot_entities(g, ereg))
            rows.append({"id": g["id"], "title": g["title"], "host": g["host"],
                         "kind": g["kind"], "entities": ents})
        config_only = [d["name"] for d in self.configs() if d["source"] == "config"]
        return {"devices": rows, "config_only": config_only}

    async def drop_from_bridge(self, group):
        """Take every entity of one device off the bridge."""
        keys = {i["key"] for i in group["items"]}
        save_store([d for d in load_store() if d["key"] not in keys])
        for key in keys:
            live = next((e for e in self.entities if e.key == key), None)
            if live is not None and getattr(live, "is_hub", False):
                topics = set(live.topics()) | set(group.get("discovery_topics", []))
                self.removed.append({"key": key, "topics": sorted(topics)})
            else:
                kind = next(i.get("kind") for i in group["items"] if i["key"] == key)
                self.removed.append({"key": key, "component": component_of(kind)})
        self.reload.set()

    async def return_to_tplink(self, ids):
        groups = [g for g in rtt.group_devices(load_store()) if g["id"] in set(ids)]
        creds = {"username": self.opts.get("kasa_username") or "",
                 "password": self.opts.get("kasa_password") or ""}
        return {"results": await rtt.return_devices(groups, creds, self.drop_from_bridge)}

    def ui_app(self):
        app = web.Application(middlewares=[only_ingress])
        app.router.add_get("/", lambda r: web.Response(text=page_html(),
                                                       content_type="text/html"))

        async def list_(request):
            return web.json_response([dict(
                e.cfg, online=e.online, state=e.state) for e in self.entities])

        async def scan(request):
            return web.json_response(await self.scan())

        async def check(request):
            ids = (await request.json()).get("entity_ids", [])
            loop = asyncio.get_running_loop()
            out = {}
            for i in ids:
                try:
                    out[i] = await loop.run_in_executor(None, ha_state, i)
                except Exception as ex:
                    out[i] = f"error: {ex}"
            return web.json_response(out)

        async def add(request):
            items = (await request.json()).get("items", [])
            store = load_store()
            keys = {d["key"] for d in self.configs()}
            added = 0
            for it in items:
                if it["key"] in keys:
                    continue
                d = {k: it[k] for k in ("key", "name", "host", "mac", "kind")
                     if it.get(k)}
                for k in ("child", "child_id", "device", "entity_id", "id_prefix"):
                    if it.get(k):
                        d[k] = it[k]
                store.append(d)
                keys.add(d["key"])
                added += 1
            save_store(store)
            self.reload.set()
            return web.json_response({"added": added})

        async def remove(request):
            key = (await request.json())["key"]
            store = load_store()
            gone = [d for d in store if d["key"] == key]
            if not gone:
                return web.json_response(
                    {"error": "only devices added from this page can be removed "
                              "here; others are in the app's Configuration"}, status=400)
            save_store([d for d in store if d["key"] != key])
            live = next((e for e in self.entities if e.key == key), None)
            if live is not None and getattr(live, "is_hub", False):
                self.removed.append({"key": key, "topics": live.topics()})
            elif key not in {d["key"] for d in self.opts.get("devices", [])}:
                self.removed.append({"key": key,
                                     "component": component_of(gone[0].get("kind"))})
            self.reload.set()
            return web.json_response({"removed": key})

        async def plan(request):
            try:
                return web.json_response(await self.plan())
            except Exception as ex:
                log.exception("plan failed")
                return web.json_response({"error": str(ex)}, status=500)

        async def migrate(request):
            ids = (await request.json()).get("entry_ids", [])
            return web.json_response(await self.migrate(ids))

        async def track(request):
            return web.json_response(await self.track_by_mac())

        async def return_plan(request):
            return web.json_response(self.return_plan())

        async def return_(request):
            ids = (await request.json()).get("ids", [])
            return web.json_response(await self.return_to_tplink(ids))

        app.router.add_post("/api/track_mac", track)
        app.router.add_post("/api/return_plan", return_plan)
        app.router.add_post("/api/return", return_)
        app.router.add_post("/api/plan", plan)
        app.router.add_post("/api/migrate", migrate)
        app.router.add_get("/api/list", list_)
        app.router.add_post("/api/scan", scan)
        app.router.add_post("/api/check", check)
        app.router.add_post("/api/add", add)
        app.router.add_post("/api/remove", remove)
        return app

    async def run_ui(self):
        runner = web.AppRunner(self.ui_app())
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", UI_PORT).start()
        log.info("sidebar page ready")


@web.middleware
async def only_ingress(request, handler):
    # host_network is on (for device discovery), so the port is reachable on the
    # LAN; only answer Home Assistant's ingress proxy.
    if request.remote != INGRESS_IP and not os.environ.get("KASA_BRIDGE_DEV"):
        return web.Response(status=403, text="Use the Kasa Bridge page in Home Assistant")
    return await handler(request)


def page_html():
    """The page, with a banner when this is a development build."""
    if "dev" not in VERSION:
        return PAGE
    banner = ('<div style="background:#e65100;color:#fff;padding:8px 12px;border-radius:6px;'
              'margin-bottom:12px;font-weight:600">DEVELOPMENT BUILD ' + VERSION +
              ' - for testing only. Don\'t add devices that the regular Kasa MQTT '
              'Bridge already controls.</div>')
    return PAGE.replace("<body>", "<body>" + banner, 1)


PAGE = r"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Kasa Bridge</title><style>
body{font-family:system-ui,sans-serif;margin:16px;background:#111;color:#e8e8e8}
h2{margin:20px 0 8px;font-size:18px}button{background:#03a9f4;color:#fff;border:0;
border-radius:6px;padding:8px 14px;font-size:14px;cursor:pointer}button[disabled]{opacity:.5}
button.del{background:#b00020;padding:4px 10px}table{border-collapse:collapse;width:100%}
td,th{padding:6px 8px;border-bottom:1px solid #333;text-align:left;font-size:14px;vertical-align:middle}
th{color:#aaa;font-weight:500}input[type=text]{width:100%;min-width:180px;background:#222;
color:#eee;border:1px solid #444;border-radius:4px;padding:5px}.muted{color:#999;font-size:12px}
.ok{color:#4caf50}.warn{color:#ffb300}.bad{color:#ef5350}#msg{margin:10px 0;min-height:20px}
.wrap{overflow-x:auto}</style></head><body>
<h2>Devices on the bridge</h2><div class="wrap"><table id="cur"></table></div>
<p><button id="track" style="display:none">Track Configuration devices by MAC</button> <span id="tmsg" class="muted"></span></p>
<h2>Migrate from the TP-Link integration</h2>
<p class="muted">Build a plan first - nothing changes until you click Migrate. Each ticked device
(including hubs - their sensors keep their entity IDs) is removed from TP-Link Smart Home and added here under the same entity IDs. Take a backup first.
Devices used by automations through device triggers/actions are unticked: those automations need
editing afterwards.</p>
<button id="plan">Build migration plan</button> <button id="mig" disabled>Migrate selected</button>
<div id="pmsg"></div><div class="wrap"><table id="ptab"></table></div>
<h2>Return devices to the TP-Link integration</h2>
<p class="muted">The reverse of migrating, for when Home Assistant's own TP-Link integration
supports your devices again. Each ticked device is first added to TP-Link Smart Home; only if
that works is it removed from the bridge, and TP-Link's entities then take over the same entity
IDs, names, areas and voice-assistant settings. If TP-Link can't set a device up yet, it stays on
the bridge, unchanged. Take a backup first.</p>
<button id="rplan">List devices on the bridge</button> <button id="ret" disabled>Return selected</button>
<div id="rmsg"></div><div class="wrap"><table id="rtab"></table></div>
<h2>Add devices</h2>
<p class="muted">Scan finds Kasa/Tapo devices on your network. Pick the ones to add and
check the entity ID: if an old TP-Link entity still uses that ID, remove that device from
the TP-Link integration first, or the new one gets "_2" on the end.</p>
<button id="scan">Scan network</button> <button id="add" disabled>Add selected</button>
<div id="msg"></div><div class="wrap"><table id="found"></table></div>
<script>
const $=s=>document.querySelector(s), api=(p,b)=>fetch('api/'+p,{method:b===undefined?'GET':'POST',
 headers:{'Content-Type':'application/json'},body:b===undefined?undefined:JSON.stringify(b)})
 .then(async r=>{const j=await r.json();if(!r.ok)throw new Error(j.error||r.status);return j});
const fmtState=v=>{try{const o=JSON.parse(v);if(o&&typeof o==='object')return (o.state||'')+(o.brightness!=null?' '+Math.round(o.brightness)+'%':'');}catch(e){}return v;};
const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
let rows=[];
// Results of a move, grouped per device, with a plain summary first.
// each device: {title, host, ok, error, ents:[{id, ok, note}], warnings}
function showMoves(where, msgEl, devs, dest){
 const ok=devs.filter(d=>d.ok), bad=devs.filter(d=>!d.ok);
 let m=`<div class="${bad.length?'warn':'ok'}"><b>${ok.length} of ${devs.length} device${devs.length===1?'':'s'} moved ${dest}.</b></div>`;
 if(ok.length)m+=`<div class="ok">Moved: ${ok.map(d=>esc(d.title)).join(', ')}</div>`;
 if(bad.length)m+=`<div class="bad">Not moved: ${bad.map(d=>esc(d.title)).join(', ')}</div>`;
 msgEl.innerHTML=m;
 where.innerHTML='<tr><th>Device</th><th>Result</th><th>Entity IDs</th></tr>'+devs.map(d=>`<tr>
  <td>${esc(d.title)}${d.host?`<div class="muted">${esc(d.host)}</div>`:''}</td>
  <td class="${d.ok?'ok':'bad'}">${d.ok?'&#10003; Moved':'&#10007; '+esc(d.error||'Partly moved - see entity IDs')}${d.error?'<div class="muted">Nothing was changed for this device.</div>':''}
   ${(d.warnings||[]).map(w=>`<div class="warn">${esc(w)}</div>`).join('')}</td>
  <td>${d.ents.map(e=>`<div class="${e.ok?'ok':'bad'}">${e.ok?'&#10003;':'&#10007;'} ${esc(e.id)}${e.note?` <span class="muted">- ${esc(e.note)}</span>`:''}</div>`).join('')}</td></tr>`).join('')}
async function loadCur(){const l=await api('list');$('#cur').innerHTML='<tr><th>Name</th><th>IP</th><th>Entity</th><th>Status</th><th></th></tr>'+
 l.map(d=>`<tr><td>${esc(d.device?d.device+' / ':'')}${esc(d.name)}</td><td>${esc(d.host)}</td><td>${esc(d.entity_id||'(auto)')}</td>
 <td class="${d.online?'ok':'bad'}">${d.online?('online'+(d.state?' · '+esc(fmtState(d.state)):'')):'offline'}</td>
 <td>${d.source==='added'?`<button class="del" data-k="${esc(d.key)}">Remove</button>`:d.source==='converted'?'<span class="muted">tracked by MAC</span>':'<span class="muted">in Configuration (IP only)</span>'}</td></tr>`).join('');
 $('#track').style.display=l.some(d=>d.source==='config')?'':'none';
 document.querySelectorAll('.del').forEach(b=>b.onclick=async()=>{if(!confirm('Remove from bridge? Its entity disappears from HA.'))return;
  await api('remove',{key:b.dataset.k});$('#msg').textContent='Removed.';setTimeout(loadCur,3000)})}
async function check(){const ids=[...document.querySelectorAll('input.eid')].map(i=>i.value.trim()).filter(Boolean);
 if(!ids.length)return;const st=await api('check',{entity_ids:ids});
 document.querySelectorAll('input.eid').forEach(i=>{const v=st[i.value.trim()],c=i.parentElement.nextElementSibling;
  c.innerHTML=v===null?'<span class="ok">free</span>':(String(v).startsWith('error')?`<span class="bad">${esc(v)}</span>`:
  `<span class="warn">in use (${esc(v)}) - remove the old device first</span>`)})}
let lastScan=null,showAll=false;
function renderScan(){const r=lastScan;if(!r)return;rows=[];let shown=0,onBridge=0;
 let h='<tr><th></th><th>Device</th><th>Model / IP</th><th>Entity ID</th><th>HA check</th></tr>';
 r.devices.forEach(d=>{if(d.error){h+=`<tr><td></td><td colspan=4 class="bad">${esc(d.host)}: ${esc(d.error)}</td></tr>`;return}
  if(d.note){h+=`<tr><td></td><td>${esc(d.alias)}</td><td>${esc(d.model)}<div class="muted">${esc(d.host)}</div></td><td colspan=2 class="muted">${esc(d.note)}</td></tr>`;return}
  const name=x=>x.child?(d.alias?d.alias+' / ':'')+x.child:(d.alias||d.model);
  d.rows.forEach(x=>{if(x.in_bridge){onBridge++;if(!showAll)return}
   const i=rows.length;rows.push({...x,host:d.host,mac:d.mac,alias:d.alias});shown++;
   h+=`<tr><td>${x.in_bridge?'':`<input type=checkbox class="pick" data-i="${i}">`}</td>
   <td>${esc(name(x))}${x.kind==='light'?' <span class="muted">(dimmer)</span>':''}${x.kind==='hub'?` <span class="muted">(hub, ${esc(x.label)})</span>`:''}</td>
   <td>${esc(d.model)}<div class="muted">${esc(d.host)}</div></td>
   <td>${x.in_bridge?'<span class="muted">already on bridge</span>':x.kind==='hub'?`<input type=text class="hpref" data-i="${i}" value="${esc(x.suggested)}">`:`<input type=text class="eid" data-i="${i}" value="${esc(x.suggested)}">`}</td><td>${x.kind==='hub'&&!x.in_bridge?'<span class="muted">entity ID prefix - "test_" for a side-by-side test, empty for real IDs</span>':''}</td></tr>`})});
 r.unsupported.forEach(u=>h+=`<tr><td></td><td colspan=4 class="muted">${esc(u.host)}: not supported (${esc(u.error)})</td></tr>`);
 const newCount=shown-(showAll?onBridge:0);
 $('#found').innerHTML=newCount||showAll||r.unsupported.length?h:'';
 $('#msg').innerHTML=(newCount?`<b>${newCount} new to add.</b> `:'<b>Nothing new to add</b> - every device found is already on the bridge. ')+
  (onBridge?`<span class="muted">${onBridge} already on the bridge ${showAll?'(shown)':'(hidden)'}.</span> <a href="#" id="tog" style="color:#03a9f4">${showAll?'Hide them':'Show them'}</a>`:'');
 const t=$('#tog');if(t)t.onclick=e=>{e.preventDefault();showAll=!showAll;renderScan()};
 document.querySelectorAll('input.eid').forEach(i=>i.onchange=check);
 document.querySelectorAll('.pick').forEach(c=>c.onchange=()=>$('#add').disabled=!document.querySelector('.pick:checked'));
 $('#add').disabled=true;check()}
$('#scan').onclick=async()=>{$('#scan').disabled=true;$('#msg').textContent='Scanning (about 30 s)...';
 try{lastScan=await api('scan',{});if(lastScan.note){$('#found').innerHTML='';$('#msg').innerHTML='<span class="warn">'+esc(lastScan.note)+'</span>'}else renderScan()}catch(e){$('#msg').textContent='Scan failed: '+e.message}$('#scan').disabled=false};
$('#add').onclick=async()=>{const items=[...document.querySelectorAll('.pick:checked')].map(c=>{const x=rows[c.dataset.i],
 el=document.querySelector(`input.eid[data-i="${c.dataset.i}"],input.hpref[data-i="${c.dataset.i}"]`),v=el?el.value.trim():'';
 return x.kind==='hub'?{key:x.key,name:x.alias||'Hub',host:x.host,mac:x.mac,kind:'hub',id_prefix:v}:
 {key:x.key,name:x.child||x.alias,host:x.host,mac:x.mac,kind:x.kind,child:x.child,child_id:x.child_id||null,device:x.child?x.alias:null,entity_id:v||null}});
 const r=await api('add',{items});$('#msg').textContent=`Added ${r.added}. They appear in HA within a few seconds.`;
 $('#add').disabled=true;document.querySelectorAll('.pick:checked').forEach(c=>{c.checked=false;c.disabled=true});setTimeout(loadCur,4000)};
$('#plan').onclick=async()=>{$('#plan').disabled=true;$('#pmsg').textContent='Scanning and building plan (about 30 s)...';
 try{const r=await api('plan',{});let h='<tr><th></th><th>TP-Link device</th><th>Old entity ID &rarr; new</th><th>Notes</th></tr>';
  r.plan.forEach(p=>{const ok=!p.warnings.length&&p.items.every(i=>i.key),done=ok&&p.items.every(i=>i.in_bridge);
   h+=`<tr><td>${ok&&!done?`<input type=checkbox class="mpick" data-e="${esc(p.entry_id)}" ${p.automations.length||(p.checks||[]).length?'':'checked'}>`:''}</td>
   <td>${esc(p.title)}<div class="muted">${esc(p.model)} ${esc(p.host)}</div></td>
   <td>${p.items.map(i=>`${esc(i.old_entity_id)}${i.key?` &rarr; ${esc(i.new_label)} <span class="muted">(${esc(i.match)})</span>`:''}`).join('<br>')}</td>
   <td>${p.warnings.map(w=>`<div class="bad">${esc(w)}</div>`).join('')}${(p.checks||[]).map(w=>`<div class="warn">${esc(w)}</div>`).join('')}${(p.info||[]).map(w=>`<div class="muted">${esc(w)}</div>`).join('')}${p.automations.length?`<div class="warn">Device-based automations to edit after: ${p.automations.map(esc).join(', ')}</div>`:''}${done?'<span class="ok">already on bridge</span>':''}</td></tr>`});
  $('#ptab').innerHTML=h;$('#pmsg').textContent=`${r.plan.length} TP-Link devices to move (${r.entries} TP-Link integration entries in HA). Read ${r.automations_read} automations/scripts.`;
  const upd=()=>$('#mig').disabled=!document.querySelector('.mpick:checked');document.querySelectorAll('.mpick').forEach(c=>c.onchange=upd);upd();
 }catch(e){$('#pmsg').textContent='Plan failed: '+e.message}$('#plan').disabled=false};
$('#mig').onclick=async()=>{const ids=[...document.querySelectorAll('.mpick:checked')].map(c=>c.dataset.e);
 if(!confirm(`Remove ${ids.length} device(s) from TP-Link Smart Home and move them to the bridge?`))return;
 $('#mig').disabled=true;$('#plan').disabled=true;$('#pmsg').textContent='Migrating... (about 20 s per device)';
 try{const r=await api('migrate',{entry_ids:ids});
  const by={};r.results.forEach(x=>{const d=by[x.title]=by[x.title]||{title:x.title,ok:true,ents:[]};
   if(x.error){d.ok=false;d.error=x.error;return}
   const note=x.ok?'working, currently '+x.state:x.duplicate?'also exists as '+x.entity_id+'_2 - rename needed':'not showing yet - check again in a minute';
   d.ents.push({id:x.entity_id,ok:x.ok,note});if(!x.ok)d.ok=false});
  showMoves($('#ptab'),$('#pmsg'),Object.values(by),'to the bridge');loadCur()}catch(e){$('#pmsg').textContent='Migration error: '+e.message}$('#plan').disabled=false};
$('#track').onclick=async()=>{$('#track').disabled=true;$('#tmsg').textContent='Scanning (about 30 s)...';
 try{const r=await api('track_mac',{});$('#tmsg').textContent=(r.converted.length?'Now tracked by MAC: '+r.converted.join(', ')+'. ':'')+
  (r.not_found.length?'Not found on the network: '+r.not_found.join(', '):'');setTimeout(loadCur,3000)}catch(e){$('#tmsg').textContent='Failed: '+e.message}$('#track').disabled=false};
$('#rplan').onclick=async()=>{$('#rplan').disabled=true;
 try{const r=await api('return_plan',{});let h='<tr><th></th><th>Device</th><th>Entity IDs it keeps</th></tr>';
  r.devices.forEach(d=>h+=`<tr><td><input type=checkbox class="rpick" data-g="${esc(d.id)}"></td>
   <td>${esc(d.title)}<div class="muted">${esc(d.kind)} ${esc(d.host)}</div></td>
   <td>${d.entities.length?d.entities.map(esc).join('<br>'):'<span class="warn">none found in HA</span>'}</td></tr>`);
  $('#rtab').innerHTML=h;$('#rmsg').innerHTML=`${r.devices.length} devices.`+(r.config_only.length?
   ` <span class="muted">Not listed (defined in the app's Configuration): ${r.config_only.map(esc).join(', ')} - use Track by MAC first.</span>`:'');
  const upd=()=>$('#ret').disabled=!document.querySelector('.rpick:checked');
  document.querySelectorAll('.rpick').forEach(c=>c.onchange=upd);upd();
 }catch(e){$('#rmsg').textContent='Failed: '+e.message}$('#rplan').disabled=false};
$('#ret').onclick=async()=>{const ids=[...document.querySelectorAll('.rpick:checked')].map(c=>c.dataset.g);
 if(!confirm(`Hand ${ids.length} device(s) back to the TP-Link integration?`))return;
 $('#ret').disabled=true;$('#rplan').disabled=true;$('#rmsg').textContent='Returning... (up to a minute per device)';
 try{const r=await api('return',{ids});
  showMoves($('#rtab'),$('#rmsg'),r.results.map(x=>({title:x.title,host:x.host,ok:!x.error&&x.ok,
   error:x.error,warnings:x.warnings,ents:x.entities.map(e=>({id:e.old,ok:e.ok,
   note:e.ok?'':(e.note||'not restored')+(e.new&&e.new!==e.old?', now '+e.new:'')}))})),'to the TP-Link integration');
  loadCur()}catch(e){$('#rmsg').textContent='Error: '+e.message}$('#rplan').disabled=false};
loadCur();setInterval(loadCur,15000);
</script></body></html>"""


async def main():
    opts = load_options()
    logging.basicConfig(level=opts.get("log_level", "info").upper(),
                        format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
    log.info("Kasa MQTT Bridge %s, python-kasa %s", VERSION, kasa_version)
    try:
        migrate_store()
    except (OSError, ValueError) as e:
        log.error("could not copy the device list from %s: %s", LEGACY_STORE, e)
    bridge = Bridge(opts)
    await bridge.run_ui()
    await bridge.run_mqtt()


if __name__ == "__main__":
    asyncio.run(main())
