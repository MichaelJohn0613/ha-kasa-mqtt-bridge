# Kasa MQTT Bridge

[![Check app](../../actions/workflows/check.yaml/badge.svg)](../../actions/workflows/check.yaml)

A Home Assistant app for local control of TP-Link Kasa/Tapo devices —
including TPAP firmware — over MQTT, keeping your existing entity IDs.

Requires the Mosquitto broker app. Add this repository under **Settings →
Apps → ⋮ → Repositories**, install **Kasa MQTT Bridge**, enter your TP-Link
account email/password in Configuration, start the app, then open **Kasa
Bridge** in the sidebar to scan, add, migrate and track devices by MAC.

Full instructions are on the app's **Documentation** tab
([DOCS.md](kasa_mqtt_bridge/DOCS.md)); changes are in
[CHANGELOG.md](kasa_mqtt_bridge/CHANGELOG.md).
