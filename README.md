# nirvana2mqtt

Control a **Nirvana Confort** mini-split heat pump from **Home Assistant**.

The unit's Wi-Fi module is Tuya-based, but the stock Home Assistant Tuya integration does not expose it fully. This small bridge polls the Tuya cloud API, publishes the state to MQTT, and registers everything through MQTT discovery — no custom integration needed.

```
Heat pump  <-->  Tuya cloud  <-->  nirvana2mqtt  <-->  MQTT broker  <-->  Home Assistant
```

## What you get

- A full `climate` entity: mode, target temperature (0.5 °C steps), fan speed, vertical and horizontal swing.
- Switches: eco, aux heat, display, beep, 8 °C heating, low heat, fireplace mode, anti direct blow, and more.
- Selects: sleep mode, smart wind, airflow direction.
- Sensors: outdoor temperature, compressor frequency, outdoor fan speed, energy, filter blocked, aux heat active.
- An estimated power sensor (W), usable in the Energy dashboard through a Riemann sum helper.

## Compatibility

Tested on a Nirvana Confort -30 °C 12 000 BTU (ZMSB-*-USHHCR2 series), Tuya product ID `nn2ooaacswz6uyi0`.

Other Tuya air conditioners that use the same data points (`temp_set`, `fan_speed_enum`, `gear_vertical`…) will likely work. The full list for this unit is in [dp_map.json](dp_map.json).

## Requirements

- Docker with Compose.
- An MQTT broker already connected to Home Assistant (for example Mosquitto).
- The heat pump paired in the **Smart Life** or **Tuya Smart** phone app.
- A free Tuya developer account.

## Tuya setup

1. Sign up at [platform.tuya.com](https://platform.tuya.com).
2. **Cloud → Development → Create Cloud Project.** Pick *Smart Home* as the development method and the **data center of your app account's region** (Western America for Canada and the US).
3. When asked for API services, keep **IoT Core** and **Authorization Token Management**.
4. Open the project → **Devices → Link App Account → Add App Account**. Scan the QR code from the phone app (*Me* tab → scan icon). Your heat pump now appears in the device list.
5. Note three values:
   - **Device ID**: in the device list.
   - **Access ID / Client ID** and **Access Secret / Client Secret**: on the project *Overview* tab.

> The IoT Core service is a free trial. Extend it when it expires (**Cloud → Cloud Services → IoT Core → Extend Trial Period**), otherwise the API stops answering.

## Install

```sh
git clone https://github.com/Adrien0005/nirvana2mqtt.git
cd nirvana2mqtt
cp .env.example .env     # then fill in the three Tuya values and your MQTT settings
docker compose up -d --build
docker logs -f nirvana2mqtt
```

A healthy start logs `Connected to MQTT`, `Tuya token refreshed`, then one `State hvac=…` line per poll. The device shows up in Home Assistant under **Settings → Devices & services → MQTT**.

The container uses host networking so that `MQTT_HOST=127.0.0.1` reaches a broker on the same machine.

## Configuration

All settings live in `.env` (never commit it).

| Variable | Default | Purpose |
|---|---|---|
| `TUYA_DEVICE_ID` | required | Device ID from the Tuya project |
| `TUYA_CLIENT_ID` | required | Access ID of the Tuya project |
| `TUYA_CLIENT_SECRET` | required | Access Secret of the Tuya project |
| `TUYA_API_BASE` | `https://openapi.tuyaus.com` | API endpoint of your data center (list in `.env.example`) |
| `MQTT_HOST` / `MQTT_PORT` | `127.0.0.1` / `1883` | MQTT broker |
| `MQTT_USER` / `MQTT_PASSWORD` | none | Broker credentials, if any |
| `MQTT_DISCOVERY_PREFIX` | `homeassistant` | Home Assistant discovery prefix |
| `DEVICE_NAME` | `Thermoclim` | Device name in Home Assistant |
| `MQTT_OBJECT_ID` | `thermoclim` | Entity ID suffix and MQTT topic (`nirvana/<id>/…`) |
| `POLL_SECONDS` | `30` | Polling interval; 300 is plenty |
| `LOG_LEVEL` | `INFO` | Python log level |
| `UNIT_BTU` | `12000` | Unit size for the power estimate: 12000, 18000 or 24000 |
| `AUX_HEAT_WATTS` | `1200` | Power of the auxiliary electric heater |
| `DEMAND_DEADBAND_C` | `0.6` | Setpoint error (°C) below which the compressor is assumed idle |
| `DEMAND_FULL_AT_C` | `2.0` | Setpoint error (°C) at which the compressor is assumed at full load |

## Power estimate

The unit does not report its real consumption, so the *Estimated power* sensor is a **model, not a measurement**. It combines the setpoint error, compressor frequency, outdoor temperature (COP and EER curves from the Nirvana brochure), fan speeds, eco mode and auxiliary heat. Treat it as an order of magnitude. If the module ever reports `grid_power`, that measured value is used instead.

## Limitations

- **Cloud-dependent**: it needs internet and Tuya's servers. Commands take about a second.
- State changes made from the remote or the app appear at the next poll.
- One heat pump per container. Run a second copy with a different `MQTT_OBJECT_ID` for another unit.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| `token failed` / `sign invalid` | Wrong Access ID or Secret, or `TUYA_API_BASE` does not match the project's data center |
| `permission deny` | Device not linked to the project, or the IoT Core trial has expired |
| No device in Home Assistant | Wrong MQTT host or credentials, or MQTT discovery disabled |
| Entities `unavailable` | The last poll failed; check `docker logs nirvana2mqtt` |

## License

[MIT](LICENSE). Not affiliated with Nirvana or Tuya.
