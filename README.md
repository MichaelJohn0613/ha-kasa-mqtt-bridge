# Kasa MQTT Bridge

[![Check app](../../actions/workflows/check.yaml/badge.svg)](../../actions/workflows/check.yaml)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)

A Home Assistant **app** (add-on) that keeps TP-Link **Kasa and Tapo** devices
under local control when Home Assistant's built-in TP-Link integration can't
reach them — in particular devices whose firmware moved to TP-Link's **TPAP**
encryption, which the built-in integration rejects with errors like:

```
Unsupported device ... encrypt_scheme EncryptionScheme(... encrypt_type='TPAP' ...)
```

Each device is published to Home Assistant over MQTT. A one-click migration
moves devices off the TP-Link integration **with the same entity IDs**, so
automations, dashboards and voice assistants keep working — and a matching
**Return to TP-Link** moves them back the same way when the built-in
integration catches up.

> **This is a workaround, not an official fix.** It uses an unreleased
> community build of python-kasa with TPAP support
> ([ZeliardM/python-kasa `feature/tpap`](https://github.com/ZeliardM/python-kasa/tree/feature/tpap),
> pinned to one tested commit). When an official python-kasa release with TPAP
> reaches Home Assistant, the built-in integration is the better long-term
> choice — see [Switching back](#switching-back). Use at your own risk.

## What it supports

| Device | In Home Assistant |
|---|---|
| Plugs, wall switches | Switch, plus power and today's/total energy where measured |
| Power strips | One switch per outlet, with energy where measured |
| Dimmers, bulbs, light strips | Light with brightness, plus colour and white temperature on colour bulbs |
| Switches with motion sensors (ES20M, KS200M, KS220M) | The switch or dimmer, plus motion and ambient-light sensors |
| KS240 fan/light switch | A fan with four speeds, and the light |
| Tapo robot vacuums (RV20, RV30) | Vacuum: start, pause, dock, locate, suction level, status; battery sensor |
| Hubs: Tapo H100/H200, Kasa KH100 | Every paired device: motion, contact, water-leak, temperature, humidity and battery sensors; radiator valves (KE100/KE110) as thermostats; S210/S220 hub switches; S200B/S200D buttons as events |

Devices marked with model numbers above are tested against python-kasa's
simulator with recorded data from real devices. If you own one, reports
that it works (or doesn't) are very welcome - see [Support](#support).

Local only: the bridge talks to devices on your network. Your TP-Link account
email and password are needed for the local handshake that newer firmware
requires; nothing is sent to TP-Link's cloud by the bridge.

## Requirements

- Home Assistant OS or Supervised (apps aren't available on Container/Core
  installs), on **amd64** or **aarch64** (e.g. Raspberry Pi 4/5).
- The **Mosquitto broker** app, installed and running.
- Your TP-Link (Kasa/Tapo app) account email and password.

## Install

1. **Settings → Apps → ⋮ → Repositories**, add
   `https://github.com/MichaelJohn0613/ha-kasa-mqtt-bridge`.
2. Install **Kasa MQTT Bridge** (the first install builds it on your machine,
   which takes a few minutes).
3. In **Configuration**, enter the TP-Link email and password and set
   **Network to scan** to your network, e.g. `192.168.1.0/24`. Save.
4. Start it and turn on **Show in sidebar**.

## Use

Open **Kasa Bridge** in the sidebar.

- **Migrate from TP-Link** — moves devices that are in the built-in TP-Link
  integration onto the bridge with their entity IDs. Strip outlets and hub
  sensors are matched individually.
- **Scan** / **Add** — for devices that were never in Home Assistant, or that
  the built-in integration can't set up.
- **Track by MAC** — keeps a device working when its IP address changes.

Don't run the bridge and the TP-Link integration for the same device at once;
they'll fight over it. The app's **Documentation** tab has the details and
troubleshooting.

**Tip:** turn off automatic firmware updates for your devices in the
Kasa/Tapo app. Firmware changes are what break local control, for any
integration.

## Switching back

When Home Assistant's built-in TP-Link integration supports your devices
again, use **Return devices to the TP-Link integration** on the Kasa Bridge
page. For each device you tick, it:

1. adds the device to the TP-Link integration first — if TP-Link can't set it
   up yet, it stops there and the device stays on the bridge, unchanged;
2. then removes it from the bridge;
3. and gives TP-Link's entities the **same entity IDs**, names, icons, areas
   and voice-assistant exposure the bridge's had, so automations and
   dashboards keep working.

Take a backup first. Automations built on **device** triggers/actions
(rather than entities) need the device re-picked, just as after migrating.
To stop using the app entirely afterwards, uninstall it once the bridge's
device list is empty.

## Support

This is a personal project shared in case it helps. Issues and pull requests
are welcome, but there's no guaranteed support, and I can only test the
devices I own. When reporting a problem, include the device model, firmware
version, and the app's log with **Log level** set to `debug` (remove your
email first).

## Development

`main` holds released versions only - it's what Home Assistant installs.
Work in progress happens on the `dev` branch and is merged into `main` once
it's tested. To try a development build, add
`https://github.com/MichaelJohn0613/ha-kasa-mqtt-bridge#dev` as a repository:
it installs as a separate app with its own device list. It's labelled so you
can't mix the two up: it's called **Kasa MQTT Bridge (dev)**, has a version
like `2.1.0-dev.1`, shows a flask icon and **Kasa Bridge (dev)** in the
sidebar, and its page has an orange "development build" banner. It's also kept
apart from the regular app: it uses its own MQTT topics and entity IDs and
starts with an empty device list, so it can't affect the regular app's
devices. Only add devices to it that the regular app doesn't control.

## License

[Apache-2.0](LICENSE). python-kasa, which the app installs when it's built,
is licensed separately under the GPL-3.0.
