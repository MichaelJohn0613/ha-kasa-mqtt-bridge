# Kasa MQTT Bridge

Local control of TP-Link Kasa and Tapo plugs, power strips, wall switches,
dimmers, bulbs and Tapo hubs (with their sensors) — including devices on the
newer TPAP firmware that Home Assistant's built-in TP-Link integration can't
reach. Each device appears in Home Assistant over MQTT, and it can keep the
entity IDs your automations already use.

## Before you start

- Install and start the **Mosquitto broker** app. The bridge finds it on its
  own.
- Have your **TP-Link account** email and password (the Kasa/Tapo app login).
  Devices on newer firmware need them for local control; nothing is sent to
  the cloud.

## Setup

1. In **Configuration**, enter the TP-Link email and password, and set
   **Network to scan** to your home network (for example `192.168.4.0/24`).
   Save.
2. Start the app and turn on **Show in sidebar**.
3. Open **Kasa Bridge** in the sidebar.

## The Kasa Bridge page

- **Scan** finds devices on the network. **Add** puts one on the bridge; it
  appears in Home Assistant within a few seconds.
- **Migrate from TP-Link** moves devices that are currently in Home
  Assistant's TP-Link integration onto the bridge with the **same entity
  IDs**, so automations, dashboards and voice assistants keep working. Strip
  outlets and hub sensors are matched one by one.
- **Track by MAC** lets a device keep working when its IP address changes.
- **Remove** takes a device off the bridge and deletes its entities.

Run only one of the bridge and the TP-Link integration for a given device,
or the two will fight over it.

## What you get

| Device | Entities |
|---|---|
| Plug, wall switch | Switch, plus power, today's and total energy where the device measures it |
| Power strip | One switch per outlet (with energy where measured) |
| Dimmer, bulb | Light with brightness |
| Tapo hub | Its motion, contact and other sensors |

## Options

Every option is explained on the **Configuration** tab. Usually only the
TP-Link login and **Network to scan** are needed. **Poll interval** sets how
fast changes made outside Home Assistant (the wall button, the Kasa app)
show up. Changes made from Home Assistant show immediately.

## Data and backups

The device list is kept in the app's own storage, so it's included when you
back up the app. Version 1.12.0 copies it there automatically from
`/share/kasa_mqtt_bridge/devices.json`, where earlier versions kept it, and
leaves that file as a spare copy. You can delete the spare once you're happy.

## Troubleshooting

- **A device shows offline.** Check it still answers in the Kasa/Tapo app,
  and turn on **Track by MAC** in case its IP address changed.
- **Nothing found by Scan.** Set **Network to scan** to the network the
  devices are on.
- **Login errors in the log.** Re-enter the TP-Link email and password. In
  the Kasa/Tapo app, **Third-Party Compatibility** must be off for TPAP
  devices.
- For more detail, set **Log level** to `debug`, restart the app and check
  the **Log** tab.

## Notes

The bridge uses an unofficial build of python-kasa with TPAP support, pinned
to a tested version, until that support is in an official python-kasa
release.
