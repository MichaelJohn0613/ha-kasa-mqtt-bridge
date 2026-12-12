"""Device families beyond plain switches and lights.

Fans (KS240), robot vacuums (RV20/RV30), switches with motion and light
sensors (ES20M, KS200M, KS220M), and things paired to a hub: radiator
valves (KE100/KE110), hub switches (S210/S220) and buttons (S200B/S200D).

Pure helpers only - what an entity looks like and how a device's state maps
to Home Assistant's - so they can be tested without MQTT.
"""
from __future__ import annotations

from kasa import DeviceType, Module

# Extra read-only entities next to a device's main switch/light/fan/vacuum:
# library feature id -> (id suffix, HA component, device class, unit, name,
# entity category)
EXTRAS = [
    ("pir_triggered", "motion", "binary_sensor", "motion", None, "Motion", None),
    ("ambient_light", "ambient_light", "sensor", None, "%", "Ambient light", None),
    ("battery_level", "battery", "sensor", "battery", "%", "Battery", "diagnostic"),
]
EXTRA_IDS = tuple(e[1] for e in EXTRAS)
# Extra state topics some kinds use, cleared when a device is removed
SUB_TOPICS = ("speed",)

# Fan: python-kasa speed levels 1-4 (0 = off)
FAN_SPEEDS = (1, 4)

# Robot vacuum: python-kasa Status names -> HA vacuum states
VACUUM_STATES = {
    "Idle": "idle", "Undocked": "idle", "Cleaning": "cleaning", "Mapping": "cleaning",
    "GoingHome": "returning", "Charging": "docked", "Charged": "docked",
    "Paused": "paused", "Error": "error",
}
VACUUM_FEATURES = ["start", "pause", "stop", "return_home", "locate", "fan_speed"]

# Thermostat: python-kasa ThermostatState values -> HA climate actions
THERMOSTAT_ACTIONS = {
    "heating": "heating", "idle": "idle", "progress_calibration": "idle",
    "hold_on": "idle", "off": "off", "shutdown": "off",
}


def module(dev, name):
    """dev.modules[name], or None if the device doesn't have it."""
    try:
        return dev.modules[getattr(Module, name, name)]
    except Exception:
        return None


def feature_value(dev, fid):
    """A feature's current value, or None if absent or unreadable."""
    try:
        f = dev.features.get(fid)
        return None if f is None else f.value
    except Exception:
        return None


def child_kind(child):
    """Bridge kind for a part of a multi-part device (strip outlet, KS240)."""
    if child.device_type == DeviceType.Fan or module(child, "Fan") is not None:
        return "fan"
    if module(child, "Light") is not None:
        return "light"
    return "switch"


def device_kind(dev):
    """Bridge kind for a whole device (no parts)."""
    if dev.device_type == DeviceType.Vacuum:
        return "vacuum"
    if dev.device_type == DeviceType.Fan or module(dev, "Fan") is not None:
        return "fan"
    if module(dev, "Light") is not None:
        return "light"
    return "switch"


def fan_level(dev):
    m = module(dev, "Fan")
    try:
        return int(m.fan_speed_level) if m is not None and dev.is_on else 0
    except Exception:
        return 0


def vacuum_status(dev):
    """(HA state, fan speed name or None, battery % or None)."""
    m = module(dev, "Clean")
    state, speed, battery = "idle", None, None
    if m is not None:
        try:
            state = VACUUM_STATES.get(m.status.name, "idle")
        except Exception:
            pass
        try:
            speed = m.fan_speed_preset
        except Exception:
            pass
        try:
            battery = m.battery
        except Exception:
            pass
    return state, speed, battery


def vacuum_speeds(dev):
    f = getattr(dev, "features", {}).get("vacuum_fan_speed")
    return list(f.choices) if f is not None and f.choices else []


# ---- things paired to a hub ----

def is_thermostat(child):
    return module(child, "Thermostat") is not None


def is_hub_switch(child):
    return child.device_type == DeviceType.WallSwitch and not is_thermostat(child)


def is_button(child):
    comps = getattr(child, "_components", None) or {}
    return "double_click" in comps or str(getattr(child, "model", "")).startswith("S200")


def thermostat_state(child):
    """dict(mode, target, current, action, unit, min, max) for a radiator valve."""
    m = module(child, "Thermostat")
    out = {"mode": "heat" if m.state else "off"}
    try:
        out["target"] = float(m.target_temperature)
    except Exception:
        pass
    try:
        out["current"] = float(m.temperature)
    except Exception:
        pass
    try:
        out["action"] = THERMOSTAT_ACTIONS.get(m.mode.value, "idle")
    except Exception:
        pass
    if out["mode"] == "off":
        out["action"] = "off"
    try:
        out["unit"] = "F" if str(m.temperature_unit).lower().startswith("f") else "C"
    except Exception:
        out["unit"] = "C"
    lo, hi = 5, 30
    f = child.features.get("target_temperature")
    if f is not None:
        lo = f.minimum_value if f.minimum_value is not None else lo
        hi = f.maximum_value if f.maximum_value is not None else hi
    out["min"], out["max"] = lo, hi
    return out
