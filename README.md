# The MeatStick BLE — Home Assistant integration

A local, cloud-free Home Assistant custom integration for the [Soma Labs **The MeatStick**](https://themeatstick.com/) family of Bluetooth meat probes and their BR500 / Xtender bridges. Reverse-engineered from BLE captures and the official Android app.

No MeatStick account required. No internet dependency. All cook state (target temperature, early-warning offset, ambient band, elapsed time) is maintained locally in Home Assistant.

## What it supports

- **Probes** — MeatStick 4 Black, MeatStick 4 Yellow, and other members of the "The MeatStick" family that advertise with the AE0B service UUID. A/B/S/Ambient sensors, battery, color metadata.
- **Xtender / BR500 / BR600 bridges** — recognized as a separate device type. Expose status diagnostics (signal, SDK, which probe they're currently relaying) and route rebroadcast adverts to the shadowed probe's entity.
- **Cook state** — target internal temperature, early-warning offset, ambient min/max band — all as `number` entities. Start/End cook `button` entities trigger GATT streaming and begin the elapsed timer. Target-reached, early-warning, and ambient-out-of-range are `binary_sensor` entities, ready for automations.
- **Persistence** — cook state and the probe's wall-clock start time survive Home Assistant restarts via `RestoreEntity`.
- **Charger-dock detection** — docked probes emit a distinctive quiet advert pattern; the integration recognizes it and does not attempt GATT connects while docked.

## Install

### HACS (recommended)

1. HACS → ⋮ (top right) → **Custom repositories**.
2. Add `https://github.com/jsittner/ha-themeatstick-ble` with category **Integration**.
3. Install **The MeatStick BLE**.
4. Restart Home Assistant.

### Manual

Copy `custom_components/meatstick_ble/` from this repo into your Home Assistant `config/custom_components/` directory and restart.

## Setup

1. Power on a probe within Bluetooth range of your Home Assistant host (or a connected ESPHome Bluetooth proxy).
2. Open **Settings → Devices & Services**. The probe should appear as a discovered device named like `MeatStick Black (f165692) [56:92]` — click **Add**.
3. Repeat for any additional probes and for your Xtender if you have one.
4. If a device was discovered as a probe but is actually an Xtender (rebroadcaster), open the device settings (⚙) and toggle **This is an Xtender / BR500 bridge** — the integration will reload with the Xtender's diagnostic-only entity set and route its data to the probe it shadows.

## Entities per probe

- `sensor.<probe>_internal_a`, `..._b`, `..._s`, `..._ambient` — live temperatures in °F
- `sensor.<probe>_probe_temperature` — the "main" probe temp (mirrors Internal A)
- `sensor.<probe>_battery`, `..._signal_strength`, `..._color`, `..._model_number` — diagnostics
- `sensor.<probe>_cook_elapsed` — elapsed seconds since the current cook started
- `sensor.<probe>_session_status`, `..._gatt_samples_received`, `..._gatt_lag` — streaming diagnostics
- `number.<probe>_target_internal`, `..._early_warning_offset`, `..._ambient_min`, `..._ambient_max` — cook configuration
- `binary_sensor.<probe>_cook_active` — on while a cook is running (device class: running)
- `binary_sensor.<probe>_target_reached`, `..._early_warning_reached`, `..._ambient_out_of_range` — alert hooks
- `binary_sensor.<probe>_reachable` — connectivity indicator
- `button.<probe>_start_cook`, `button.<probe>_end_cook` — cook control

## Entities per Xtender

- `sensor.<xtender>_signal_strength`
- `sensor.<xtender>_sdk`
- `sensor.<xtender>_shadowing_probe` — the 4-hex-char StickMac the Xtender is currently relaying
- `sensor.<xtender>_shadowed_probe_color`
- `sensor.<xtender>_forwarded_adverts`, `..._orphan_adverts` — routing diagnostics

The Xtender does not expose temperature sensors. Its rebroadcast data is forwarded to the probe entity it's shadowing so you only ever look at one place for a probe's values.

## Automations

Classic hook for a doneness alert:

```yaml
automation:
  - alias: MeatStick target reached
    trigger:
      platform: state
      entity_id: binary_sensor.meatstick_black_target_reached
      to: "on"
    action:
      service: notify.mobile_app_pixel
      data:
        title: "Steak is done"
        message: "Internal temp has reached target."
```

## Protocol notes

Reverse-engineered from The MeatStick Android app (decompiled with jadx) and empirical BLE captures. Key references in the source:

- Advertisement payload bit layout (`parser.decode_advertisement`) — 14-byte AE0B service data, bit-packed per-sensor temps in bytes 2-8, model/battery/color in bytes 11-12.
- GATT handshake (`coordinator._connect_and_stream`) — CMD_2 (`46 B8 68 01 00 00 BA`) over Nordic UART Service.
- 20-byte TX notification format and the `get_nordic_abcs` / `get_nordic_abcs_900` / `get_nordic_v7s` / `get_nordic_ext` calibration curves (`parser.py`) — translated verbatim from `FirstActivity.java` in the APK.
- Xtender detection via BLE name chars 20-21 (`FirstActivity.java` lines 5702/5716) in `device_classifier.py`.

If you own a probe family member the integration doesn't yet decode correctly, open an issue with a few minutes of DEBUG-level logs and I'll take a look.

## Troubleshooting

- **"Failed to connect" loops** — usually means the ESP32 Bluetooth proxy ran out of connection slots. Check that you don't have duplicate device entries for the same hardware (common when an Xtender is auto-discovered as a probe). Mark Xtender entries via their device settings as Xtenders.
- **Internal S shows wrong values** — pre-v0.3.17 used the wrong calibration. Upgrade.
- **Dashboard updates in jerky bursts** — pre-v0.3.12 disconnected after every ack=08. Upgrade to v0.3.12+ for the hybrid streaming strategy.

## License

MIT — see [LICENSE](LICENSE).
