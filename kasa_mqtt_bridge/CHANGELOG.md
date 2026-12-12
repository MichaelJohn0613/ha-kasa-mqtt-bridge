# Changelog

## 1.12.0

- The device list now lives in the app's own storage, so it's included in
  the app's backups. It's copied over automatically on first start; the old
  copy in `/share/kasa_mqtt_bridge/` is left untouched as a spare.
- Built on Home Assistant's Python base image (Python 3.14), pinned to a
  version, instead of a generic Python image.
- Added an AppArmor security profile.
- Configuration options now have names and descriptions.
- Added an icon, a logo and a Documentation tab.
- Home Assistant's configuration and `/share` are now mounted read-only.

## 1.11.2

- Commands are sent without a refresh first when the device is connected,
  so switches react faster.

## 1.11.1

- Kasa power strips on KLAP firmware open as strips.
- An error on one device no longer affects the others.

## 1.11.0

- Today's and total energy (kWh) for each plug and outlet that measures it.

## 1.10.1

- Hubs to migrate are found from Home Assistant's device registry instead of
  the network scan.

## 1.10.0

- Tapo hubs can be migrated from the TP-Link integration with their sensors'
  entity IDs.

## 1.9.1

- Light state shows as "ON 85%" on the bridge page.

## 1.9.0

- First release from this repository: scan and add, migrate from TP-Link,
  track by MAC, power sensors and Tapo hub sensors.
