# Changelog

## 2.1.0

- **Colour bulbs**: Tapo and Kasa colour bulbs and light strips (e.g. L530,
  L535, L900, KL125, KL130) now have colour and white colour temperature in
  Home Assistant, not just brightness. Dimmers and white-only bulbs are
  unchanged.

## 2.0.0 - first public release

Local control of TP-Link Kasa and Tapo devices over MQTT, including devices
on TPAP firmware that Home Assistant's built-in TP-Link integration can't
set up yet.

- Plugs, wall switches, power strips (one switch per outlet), dimmers,
  bulbs and light strips; Tapo hubs with their motion, contact, water-leak,
  temperature, humidity and battery sensors.
- Power, today's energy and total energy for devices that measure them.
- **Migrate from TP-Link**: moves devices off the built-in integration with
  the same entity IDs, so automations, dashboards and voice assistants keep
  working.
- **Return to TP-Link**: the reverse, for when the built-in integration
  supports your devices again. A device is only taken off the bridge once
  TP-Link has it, and TP-Link's entities get the same entity IDs, names,
  icons, areas and voice-assistant exposure.
- **Scan and add** for devices that were never in Home Assistant; **Track
  by MAC** so devices keep working when their IP address changes.
- Built on Home Assistant's Python base image, with an AppArmor profile;
  the device list is kept in the app's own storage, so app backups include
  it.

Versions before 2.0.0 were private test builds.
