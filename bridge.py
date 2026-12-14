#!/usr/bin/env python3
"""Tuya cloud -> MQTT bridge for Nirvana Confort mini-split heat pumps (Home Assistant discovery)."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import time
import uuid
from typing import Any

import paho.mqtt.client as mqtt
import requests

LOG = logging.getLogger("nirvana2mqtt")

DEVICE_ID = os.environ["TUYA_DEVICE_ID"]
CLIENT_ID = os.environ["TUYA_CLIENT_ID"]
CLIENT_SECRET = os.environ["TUYA_CLIENT_SECRET"]
API_BASE = os.environ.get("TUYA_API_BASE", "https://openapi.tuyaus.com").rstrip("/")

MQTT_HOST = os.environ.get("MQTT_HOST", "127.0.0.1")
MQTT_PORT = int(os.environ.get("MQTT_PORT", "1883"))
MQTT_USER = os.environ.get("MQTT_USER") or None
MQTT_PASSWORD = os.environ.get("MQTT_PASSWORD") or None

NAME = os.environ.get("DEVICE_NAME", "Thermoclim")
OBJECT_ID = os.environ.get("MQTT_OBJECT_ID", "thermoclim")
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "30"))
DISCOVERY_PREFIX = os.environ.get("MQTT_DISCOVERY_PREFIX", "homeassistant")
# Nirvana Confort nameplate size: 12000 / 18000 / 24000 (ZMSB-*-USHHCR2 brochure)
UNIT_BTU = int(os.environ.get("UNIT_BTU", "12000"))
AUX_HEAT_WATTS = float(os.environ.get("AUX_HEAT_WATTS", "1200"))
# Ignore tiny setpoint errors (real units have hysteresis / fan-only near target).
DEMAND_DEADBAND_C = float(os.environ.get("DEMAND_DEADBAND_C", "0.6"))
DEMAND_FULL_AT_C = float(os.environ.get("DEMAND_FULL_AT_C", "2.0"))
ROOT = f"nirvana/{OBJECT_ID}"
AVAIL_TOPIC = f"{ROOT}/availability"
STATE_TOPIC = f"{ROOT}/state"
CMD_TOPIC = f"{ROOT}/set"

# Brochure-derived electrical / capacity model (Confort -30°C HHCR2 series).
UNIT_PRESETS: dict[int, dict[str, float]] = {
    12000: {
        "cool_rated_btu": 12000,
        "cool_min_btu": 2500,
        "cool_max_btu": 15600,
        "cool_eer2": 14.0,
        "heat_rated_btu": 12000,
        "heat_min_btu": 2500,
        "heat_max_btu": 19700,
        "heat_cop_8c": 4.0,
        "heat_cop_m15c": 1.8,
        "breaker_a": 15,
        "freq_min_hz": 12,
        "freq_max_hz": 110,
        "outdoor_fan_max_rpm": 1000,
        "outdoor_fan_max_w": 75,
    },
    18000: {
        "cool_rated_btu": 18000,
        "cool_min_btu": 4100,
        "cool_max_btu": 19400,
        "cool_eer2": 12.5,
        "heat_rated_btu": 18000,
        "heat_min_btu": 4100,
        "heat_max_btu": 21400,
        "heat_cop_8c": 3.8,
        "heat_cop_m15c": 1.8,
        "breaker_a": 30,
        "freq_min_hz": 12,
        "freq_max_hz": 110,
        "outdoor_fan_max_rpm": 1100,
        "outdoor_fan_max_w": 95,
    },
    24000: {
        "cool_rated_btu": 24000,
        "cool_min_btu": 4800,
        "cool_max_btu": 25200,
        "cool_eer2": 11.7,
        "heat_rated_btu": 24000,
        "heat_min_btu": 4800,
        "heat_max_btu": 26900,
        "heat_cop_8c": 3.5,
        "heat_cop_m15c": 1.8,
        "breaker_a": 30,
        "freq_min_hz": 12,
        "freq_max_hz": 120,
        "outdoor_fan_max_rpm": 1200,
        "outdoor_fan_max_w": 120,
    },
}

MODE_TO_HA = {
    "0": "auto",
    "1": "cool",
    "2": "dry",
    "3": "fan_only",
    "4": "heat",
}
HA_TO_MODE = {v: k for k, v in MODE_TO_HA.items()}

FAN_TO_HA = {
    "0": "off",
    "1": "quiet",
    "2": "low",
    "3": "medlow",
    "4": "medium",
    "5": "medhigh",
    "6": "high",
    "7": "strong",
}
HA_TO_FAN = {v: k for k, v in FAN_TO_HA.items()}

SWING_V_TO_HA = {
    "1": "on",
    "2": "upper_half",
    "3": "lower_half",
    "6": "surround",
    "8": "off",
    "9": "topmost",
    "10": "top",
    "11": "middle",
    "12": "down",
    "13": "downmost",
}
HA_TO_SWING_V = {v: k for k, v in SWING_V_TO_HA.items()}

SWING_H_TO_HA = {
    "1": "on",
    "2": "left_swing",
    "3": "center_swing",
    "4": "right_swing",
    "5": "direct",
    "8": "off",
    "9": "leftmost",
    "10": "left",
    "11": "center",
    "12": "right",
    "13": "rightmost",
    "17": "surround",
}
HA_TO_SWING_H = {v: k for k, v in SWING_H_TO_HA.items()}

SLEEP_OPTIONS = {"0": "off", "1": "normal", "2": "elderly", "3": "child"}
SMART_WIND = {"0": "off", "1": "avoid_people", "2": "target_people"}
SUPPLY_FAN = {"0": "off", "1": "low", "2": "medium", "3": "strong"}
SOFT_WIND = {"0": "off", "1": "on"}
WIND3D_TYPE = {"0": "type_0", "1": "type_1"}

SWITCHES = [
    ("eco", "Eco"),
    ("drying", "Anti-mould"),
    ("heat", "Aux heat"),
    ("light", "Display"),
    ("beep", "Beep"),
    ("health", "Health"),
    ("cleaning", "Evaporator clean"),
    ("ai_eco_switch", "AI eco"),
    ("eight_add_hot", "8°C heating"),
    ("high_temperature_wind", "Hot wind"),
    ("cool_feel_wind", "Cool feel wind"),
    ("fresh_air_valve", "Fresh air"),
    ("new_wind_auto_switch", "Fresh air auto"),
    ("newwind_super", "Fresh air turbo"),
    ("voice_switch", "Voice"),
    ("light_sense", "Light sensor"),
    ("anti_directblow", "Anti direct blow"),
    ("widearea_wind", "Wide area wind"),
    ("encircle_wind", "Encircle wind"),
    ("zone_wind", "Zone wind"),
    ("wind3d_switch", "3D wind"),
    ("fireplace_sw", "Fireplace mode"),
    ("lowheat_sw", "Low heat mode"),
    ("voice_welcome_play_switch", "Voice welcome"),
]

# Simple swing toggles (in addition to the climate swing enums); Tuya values are "0"/"1".
WIND_TOGGLES = [("vertical_wind", "Vertical swing"), ("horizontal_wind", "Horizontal swing")]

SELECTS = [
    ("sleep_enum", "Sleep mode", SLEEP_OPTIONS),
    ("smart_windmode", "Smart wind", SMART_WIND),
    ("supply_fan_speed", "Fresh air speed", SUPPLY_FAN),
    ("soft_wind", "Soft wind", SOFT_WIND),
    ("wind3d_type", "3D wind type", WIND3D_TYPE),
    ("gear_vertical", "Vertical airflow", SWING_V_TO_HA),
    ("gear_horizontal", "Horizontal airflow", SWING_H_TO_HA),
]

SENSORS = [
    ("ure", "Outdoor temperature", "temperature", "°C", 100),
    ("compressor_frequency", "Compressor frequency", "frequency", "Hz", 1),
    ("electricity", "Energy", "energy", "kWh", 100),
    ("external_unit_fanspeed", "Outdoor fan speed", None, "rpm", 1),
    ("volume", "Voice volume", None, "%", 1),
]

INDOOR_FAN_WATTS = {
    "off": 8.0,
    "quiet": 18.0,
    "low": 28.0,
    "medlow": 36.0,
    "medium": 45.0,
    "medhigh": 55.0,
    "high": 65.0,
    "strong": 80.0,
    "auto": 40.0,
}


class TuyaCloud:
    def __init__(self) -> None:
        self._token: str | None = None
        self._expire_at = 0.0
        self._session = requests.Session()

    def _sign(self, method: str, path: str, body: str, token: str = "") -> dict[str, str]:
        t = str(int(time.time() * 1000))
        nonce = uuid.uuid4().hex
        content_hash = hashlib.sha256(body.encode("utf-8")).hexdigest()
        string_to_sign = f"{method}\n{content_hash}\n\n{path}"
        sign_str = CLIENT_ID + token + t + nonce + string_to_sign
        sign = (
            hmac.new(CLIENT_SECRET.encode("utf-8"), sign_str.encode("utf-8"), hashlib.sha256)
            .hexdigest()
            .upper()
        )
        headers = {
            "client_id": CLIENT_ID,
            "sign": sign,
            "sign_method": "HMAC-SHA256",
            "t": t,
            "nonce": nonce,
            "Content-Type": "application/json",
        }
        if token:
            headers["access_token"] = token
        return headers

    def _ensure_token(self) -> str:
        if self._token and time.time() < self._expire_at - 60:
            return self._token
        path = "/v1.0/token?grant_type=1"
        headers = self._sign("GET", path, "")
        resp = self._session.get(f"{API_BASE}{path}", headers=headers, timeout=20)
        resp.raise_for_status()
        payload = resp.json()
        if not payload.get("success"):
            raise RuntimeError(f"token failed: {payload}")
        result = payload["result"]
        self._token = result["access_token"]
        self._expire_at = time.time() + int(result.get("expire_time", 7200))
        LOG.info("Tuya token refreshed")
        return self._token

    def _request(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        token = self._ensure_token()
        raw = json.dumps(body, separators=(",", ":")) if body is not None else ""
        headers = self._sign(method, path, raw, token)
        resp = self._session.request(
            method, f"{API_BASE}{path}", headers=headers, data=raw or None, timeout=20
        )
        resp.raise_for_status()
        payload = resp.json()
        if not payload.get("success"):
            raise RuntimeError(f"tuya {method} {path}: {payload}")
        return payload

    def get_properties(self) -> dict[str, Any]:
        path = f"/v2.0/cloud/thing/{DEVICE_ID}/shadow/properties"
        result = self._request("GET", path).get("result") or {}
        props: dict[str, Any] = {}
        for item in result.get("properties") or []:
            props[item["code"]] = item.get("value")
        return props

    def set_properties(self, properties: dict[str, Any]) -> None:
        path = f"/v2.0/cloud/thing/{DEVICE_ID}/shadow/properties/issue"
        body = {"properties": json.dumps(properties, separators=(",", ":"))}
        self._request("POST", path, body)
        LOG.info("Sent properties: %s", properties)


def scale_temp(value: Any, scale: int = 100) -> float | None:
    if value is None:
        return None
    return round(float(value) / scale, 1)


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _smooth01(error_c: float, full_at: float = 2.0) -> float:
    """Map temperature error (°C) to 0..1 demand with a soft knee."""
    if error_c <= 0:
        return 0.0
    x = _clamp(error_c / full_at, 0.0, 1.0)
    return x * x * (3.0 - 2.0 * x)


def _thermal_demand(error_c: float) -> float:
    """Demand after thermostat-like deadband, then ramp to full by DEMAND_FULL_AT_C."""
    return _smooth01(error_c - DEMAND_DEADBAND_C, full_at=DEMAND_FULL_AT_C)


def _unit_spec() -> dict[str, float]:
    if UNIT_BTU in UNIT_PRESETS:
        return UNIT_PRESETS[UNIT_BTU]
    # Nearest preset for odd sizes.
    nearest = min(UNIT_PRESETS.keys(), key=lambda btu: abs(btu - UNIT_BTU))
    return UNIT_PRESETS[nearest]


def _heat_cop(outdoor_c: float, spec: dict[str, float]) -> float:
    """Interpolate brochure COP between +8.3°C (4.0-ish) and -15°C (1.8)."""
    cop_warm = spec["heat_cop_8c"]
    cop_cold = spec["heat_cop_m15c"]
    # Linear in outdoor temp; clamp to a realistic band.
    t0, t1 = -15.0, 8.3
    ratio = _clamp((outdoor_c - t0) / (t1 - t0), 0.0, 1.3)
    cop = cop_cold + (cop_warm - cop_cold) * ratio
    # Mild outdoor can be a bit better than rated 8.3°C point.
    if outdoor_c > 8.3:
        cop += min(0.4, (outdoor_c - 8.3) * 0.03)
    return _clamp(cop, 1.3, 5.2)


def _cool_eer(outdoor_c: float, spec: dict[str, float]) -> float:
    """Rated EER2 is at 35°C outdoor; improve when cooler outdoors."""
    eer_rated = spec["cool_eer2"]
    # Rough: +0.15 EER per °C below 35, -0.2 per °C above.
    eer = eer_rated + (35.0 - outdoor_c) * 0.15
    return _clamp(eer, 8.0, 22.0)


def estimate_power_watts(props: dict[str, Any], fan_mode: str, mode: str) -> dict[str, Any]:
    """
    Multi-factor electrical power estimate for Nirvana Confort inverter mini-splits.

    Prefer measured grid_power when the module reports it. Otherwise blend:
    - thermal demand from setpoint vs room (Hz is sticky on this firmware)
    - compressor frequency when the outdoor target Hz/fan targets are non-zero
    - outdoor temp via COP/EER curves from the Nirvana brochure
    - indoor fan speed / outdoor fan rpm
    - eco, aux electric heat, low-heat / fireplace modes
    """
    spec = _unit_spec()
    standby_w = 10.0
    grid = props.get("grid_power")
    try:
        grid_w = float(grid) if grid is not None else 0.0
    except (TypeError, ValueError):
        grid_w = 0.0
    if grid_w > 5:
        return {
            "estimated_power": round(grid_w, 0),
            "power_source": "measured",
            "power_demand": None,
            "power_cop_eer": None,
        }

    powered = bool(props.get("switch"))
    if not powered:
        return {
            "estimated_power": round(standby_w, 0),
            "power_source": "estimated",
            "power_demand": 0.0,
            "power_cop_eer": None,
        }

    indoor_fan_w = INDOOR_FAN_WATTS.get(fan_mode, 40.0)
    # Quiet swing / display / voice electronics on top of fan.
    electronics_w = 6.0 if bool(props.get("voice_switch")) else 3.0

    if mode == "fan_only":
        total = standby_w + indoor_fan_w + electronics_w
        return {
            "estimated_power": round(total, 0),
            "power_source": "estimated",
            "power_demand": 0.0,
            "power_cop_eer": None,
        }

    room = scale_temp(props.get("temp_current"))
    if room is None:
        room = 22.0
    setpoint = scale_temp(props.get("temp_set"))
    if setpoint is None:
        setpoint = room
    outdoor = scale_temp(props.get("ure"), 100)
    if outdoor is None:
        outdoor = 10.0

    if mode == "heat":
        demand = _thermal_demand(setpoint - room)
    elif mode == "cool":
        demand = _thermal_demand(room - setpoint)
    elif mode == "dry":
        # Dehumidify: low continuous compressor bias while clearly above target.
        if room >= setpoint + DEMAND_DEADBAND_C:
            demand = 0.35
        elif room >= setpoint - 0.2:
            demand = 0.12
        else:
            demand = 0.0
    elif mode == "auto":
        demand = max(_thermal_demand(setpoint - room), _thermal_demand(room - setpoint))
    else:
        demand = 0.0

    # Low-heat / fireplace are reduced-capacity heat modes.
    if mode == "heat" and (bool(props.get("lowheat_sw")) or bool(props.get("fireplace_sw"))):
        demand = max(demand, 0.25)
        demand = min(demand, 0.55)

    freq_raw = float(props.get("compressor_frequency") or 0)
    freq_set = float(props.get("outdoor_comptar_freqset") or 0)
    freq_run = float(props.get("outdoor_comptar_freqrun") or 0)
    # Prefer non-zero command/run targets; raw Hz alone is often sticky when idle.
    freq = next((v for v in (freq_set, freq_run, freq_raw) if v > 0), 0.0)
    active_cmd = freq_set > 0 or float(props.get("outdoor_fan_tarspeed") or 0) > 0

    freq_factor = 0.0
    if freq > 0:
        freq_factor = _clamp(
            (freq - spec["freq_min_hz"]) / (spec["freq_max_hz"] - spec["freq_min_hz"]),
            0.0,
            1.0,
        )
        # Compressors rarely sit at true 0 load while spinning.
        freq_factor = max(freq_factor, 0.12)

    if demand < 0.03 and not active_cmd:
        # Satisfied / circulating: indoor fan + standby only.
        # Ignore sticky compressor_frequency in this state.
        total = standby_w + indoor_fan_w + electronics_w
        return {
            "estimated_power": round(total, 0),
            "power_source": "estimated",
            "power_demand": round(demand, 3),
            "power_cop_eer": None,
        }

    # Blend thermal demand with frequency when the outdoor targets look alive.
    if active_cmd and freq_factor > 0:
        load = _clamp(0.40 * demand + 0.60 * max(demand, freq_factor * max(demand, 0.2)), 0.0, 1.0)
    else:
        # Demand-led (typical for this firmware while Hz is sticky).
        load = _clamp(0.20 + 0.80 * demand, 0.0, 1.0) if demand > 0 else 0.0

    heating = mode == "heat" or (mode == "auto" and setpoint > room)
    if heating:
        cap_min, cap_max = spec["heat_min_btu"], spec["heat_max_btu"]
        # Cold outdoor reduces available capacity (brochure points).
        if outdoor <= -15:
            cap_max *= 0.75
        elif outdoor <= -8:
            cap_max *= 0.90
        capacity_btu = cap_min + (cap_max - cap_min) * load
        cop = _heat_cop(outdoor, spec)
        if bool(props.get("eco")) or bool(props.get("ai_eco_switch")):
            cop *= 1.07
            capacity_btu *= 0.92
        power_comp = (capacity_btu / 3.412) / max(cop, 1.2)
        eff = cop
    else:
        cap_min, cap_max = spec["cool_min_btu"], spec["cool_max_btu"]
        if mode == "dry":
            capacity_btu = (cap_min + (spec["cool_rated_btu"] - cap_min) * load) * 0.55
        else:
            capacity_btu = cap_min + (cap_max - cap_min) * load
        eer = _cool_eer(outdoor, spec)
        if bool(props.get("eco")) or bool(props.get("ai_eco_switch")):
            eer *= 1.06
            capacity_btu *= 0.90
        power_comp = capacity_btu / max(eer, 8.0)
        eff = eer

    rpm = float(props.get("external_unit_fanspeed") or 0)
    # Affinity-ish outdoor fan power; only count when compressor side is loaded.
    if load > 0.05 and rpm > 50:
        rpm_ratio = _clamp(rpm / spec["outdoor_fan_max_rpm"], 0.0, 1.3)
        outdoor_fan_w = 12.0 + (rpm_ratio**2) * spec["outdoor_fan_max_w"]
    elif load > 0.05:
        outdoor_fan_w = 25.0 * load
    else:
        outdoor_fan_w = 0.0

    aux_w = 0.0
    if bool(props.get("heat_status")) or bool(props.get("heat")) or bool(props.get("eight_add_hot")):
        aux_w = AUX_HEAT_WATTS

    # Electrical ceiling from breaker (208/230V single phase, ~80% continuous).
    max_input_w = spec["breaker_a"] * 230.0 * 0.80
    total = standby_w + indoor_fan_w + electronics_w + outdoor_fan_w + power_comp + aux_w
    total = _clamp(total, standby_w, max_input_w)

    return {
        "estimated_power": round(total, 0),
        "power_source": "estimated",
        "power_demand": round(load, 3),
        "power_cop_eer": round(eff, 2),
    }


def props_to_state(props: dict[str, Any]) -> dict[str, Any]:
    powered = bool(props.get("switch"))
    mode = MODE_TO_HA.get(str(props.get("mode", "1")), "cool")
    fan_auto = bool(props.get("auto"))
    fan_raw = str(props.get("fan_speed_enum", "0"))
    if not powered:
        hvac = "off"
    else:
        hvac = mode
    if fan_auto:
        fan = "auto"
    else:
        fan = FAN_TO_HA.get(fan_raw, "medium")

    state: dict[str, Any] = {
        "hvac_mode": hvac,
        "mode": mode,
        "temperature": scale_temp(props.get("temp_set")),
        "current_temperature": scale_temp(props.get("temp_current")),
        "fan_mode": fan,
        "swing_mode": SWING_V_TO_HA.get(str(props.get("gear_vertical", "8")), "off"),
        "swing_horizontal_mode": SWING_H_TO_HA.get(str(props.get("gear_horizontal", "8")), "off"),
        "vertical_wind": str(props.get("vertical_wind", "0")) == "1",
        "horizontal_wind": str(props.get("horizontal_wind", "0")) == "1",
    }
    for code, _ in SWITCHES:
        state[code] = bool(props.get(code))
    for code, _, mapping in SELECTS:
        raw = str(props.get(code, next(iter(mapping))))
        state[code] = mapping.get(raw, raw)
    for code, _, _, _, scale in SENSORS:
        state[code] = scale_temp(props.get(code), scale) if scale != 1 else props.get(code)
    state["filter_block_status"] = bool(props.get("filter_block_status"))
    state["heat_status"] = bool(props.get("heat_status"))
    state["temperature_type"] = "fahrenheit" if props.get("temperature_type") else "celsius"
    state["lowheat_tempc"] = scale_temp(props.get("lowheat_tempc"))
    state.update(estimate_power_watts(props, fan, mode if powered else "off"))
    return state


def device_block() -> dict[str, Any]:
    return {
        "identifiers": [f"nirvana_{OBJECT_ID}"],
        "name": NAME,
        "manufacturer": "Nirvana Comfort",
        "model": "T-plus-Audio",
        "sw_version": "nirvana2mqtt",
    }


def discovery_payloads() -> list[tuple[str, dict[str, Any]]]:
    base = {
        "availability": [{"topic": AVAIL_TOPIC}],
        "device": device_block(),
    }
    out: list[tuple[str, dict[str, Any]]] = []

    climate = {
        **base,
        "name": None,  # use device name -> climate.thermoclim
        "unique_id": f"{OBJECT_ID}_climate",
        "object_id": OBJECT_ID,
        "modes": ["off", "auto", "cool", "dry", "fan_only", "heat"],
        "fan_modes": ["auto", "off", "quiet", "low", "medlow", "medium", "medhigh", "high", "strong"],
        "swing_modes": list(SWING_V_TO_HA.values()),
        "swing_horizontal_modes": list(SWING_H_TO_HA.values()),
        "min_temp": 16,
        "max_temp": 31,
        "temp_step": 0.5,
        "temperature_unit": "C",
        "current_temperature_topic": STATE_TOPIC,
        "current_temperature_template": "{{ value_json.current_temperature }}",
        "temperature_state_topic": STATE_TOPIC,
        "temperature_state_template": "{{ value_json.temperature }}",
        "temperature_command_topic": f"{CMD_TOPIC}/temperature",
        "mode_state_topic": STATE_TOPIC,
        "mode_state_template": "{{ value_json.hvac_mode }}",
        "mode_command_topic": f"{CMD_TOPIC}/hvac_mode",
        "fan_mode_state_topic": STATE_TOPIC,
        "fan_mode_state_template": "{{ value_json.fan_mode }}",
        "fan_mode_command_topic": f"{CMD_TOPIC}/fan_mode",
        "swing_mode_state_topic": STATE_TOPIC,
        "swing_mode_state_template": "{{ value_json.swing_mode }}",
        "swing_mode_command_topic": f"{CMD_TOPIC}/swing_mode",
        "swing_horizontal_mode_state_topic": STATE_TOPIC,
        "swing_horizontal_mode_state_template": "{{ value_json.swing_horizontal_mode }}",
        "swing_horizontal_mode_command_topic": f"{CMD_TOPIC}/swing_horizontal_mode",
    }
    out.append((f"{DISCOVERY_PREFIX}/climate/{OBJECT_ID}/config", climate))

    for code, label in SWITCHES + WIND_TOGGLES:
        payload = {
            **base,
            "name": f"{NAME} {label}",
            "unique_id": f"{OBJECT_ID}_{code}",
            "object_id": f"{OBJECT_ID}_{code}",
            "state_topic": STATE_TOPIC,
            "value_template": f"{{{{ value_json.{code} }}}}",
            "command_topic": f"{CMD_TOPIC}/{code}",
            "payload_on": "true",
            "payload_off": "false",
            "state_on": True,
            "state_off": False,
        }
        out.append((f"{DISCOVERY_PREFIX}/switch/{OBJECT_ID}_{code}/config", payload))

    for code, label, mapping in SELECTS:
        payload = {
            **base,
            "name": f"{NAME} {label}",
            "unique_id": f"{OBJECT_ID}_{code}",
            "object_id": f"{OBJECT_ID}_{code}",
            "state_topic": STATE_TOPIC,
            "value_template": f"{{{{ value_json.{code} }}}}",
            "command_topic": f"{CMD_TOPIC}/{code}",
            "options": list(mapping.values()),
        }
        out.append((f"{DISCOVERY_PREFIX}/select/{OBJECT_ID}_{code}/config", payload))

    for code, label, device_class, unit, _ in SENSORS:
        payload = {
            **base,
            "name": f"{NAME} {label}",
            "unique_id": f"{OBJECT_ID}_{code}",
            "object_id": f"{OBJECT_ID}_{code}",
            "state_topic": STATE_TOPIC,
            "value_template": f"{{{{ value_json.{code} }}}}",
            "unit_of_measurement": unit,
            "state_class": "measurement",
        }
        if device_class:
            payload["device_class"] = device_class
        if code == "electricity":
            payload["state_class"] = "total_increasing"
        out.append((f"{DISCOVERY_PREFIX}/sensor/{OBJECT_ID}_{code}/config", payload))

    power = {
        **base,
        "name": f"{NAME} Estimated power",
        "unique_id": f"{OBJECT_ID}_estimated_power",
        "object_id": f"{OBJECT_ID}_estimated_power",
        "state_topic": STATE_TOPIC,
        "value_template": "{{ value_json.estimated_power }}",
        "unit_of_measurement": "W",
        "device_class": "power",
        "state_class": "measurement",
        "icon": "mdi:flash",
        "entity_category": "diagnostic",
        "json_attributes_topic": STATE_TOPIC,
        "json_attributes_template": (
            "{{ {'source': value_json.power_source, "
            "'demand': value_json.power_demand, "
            "'cop_or_eer': value_json.power_cop_eer, "
            "'model_btu': " + str(UNIT_BTU) + "} | tojson }}"
        ),
    }
    out.append((f"{DISCOVERY_PREFIX}/sensor/{OBJECT_ID}_estimated_power/config", power))

    for code, label in (
        ("filter_block_status", "Filter blocked"),
        ("heat_status", "Aux heat active"),
    ):
        payload = {
            **base,
            "name": f"{NAME} {label}",
            "unique_id": f"{OBJECT_ID}_{code}",
            "object_id": f"{OBJECT_ID}_{code}",
            "state_topic": STATE_TOPIC,
            "value_template": f"{{{{ value_json.{code} }}}}",
            "payload_on": True,
            "payload_off": False,
        }
        out.append((f"{DISCOVERY_PREFIX}/binary_sensor/{OBJECT_ID}_{code}/config", payload))

    temp_unit = {
        **base,
        "name": f"{NAME} Temperature unit",
        "unique_id": f"{OBJECT_ID}_temperature_type",
        "object_id": f"{OBJECT_ID}_temperature_type",
        "state_topic": STATE_TOPIC,
        "value_template": "{{ value_json.temperature_type }}",
        "command_topic": f"{CMD_TOPIC}/temperature_type",
        "options": ["celsius", "fahrenheit"],
    }
    out.append((f"{DISCOVERY_PREFIX}/select/{OBJECT_ID}_temperature_type/config", temp_unit))

    lowheat = {
        **base,
        "name": f"{NAME} Low heat temperature",
        "unique_id": f"{OBJECT_ID}_lowheat_tempc",
        "object_id": f"{OBJECT_ID}_lowheat_tempc",
        "state_topic": STATE_TOPIC,
        "value_template": "{{ value_json.lowheat_tempc }}",
        "command_topic": f"{CMD_TOPIC}/lowheat_tempc",
        "min": 8,
        "max": 15,
        "step": 1,
        "unit_of_measurement": "°C",
        "device_class": "temperature",
    }
    out.append((f"{DISCOVERY_PREFIX}/number/{OBJECT_ID}_lowheat_tempc/config", lowheat))
    return out


class Bridge:
    def __init__(self) -> None:
        self.tuya = TuyaCloud()
        self.state: dict[str, Any] = {}
        self.client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id=f"nirvana2mqtt-{OBJECT_ID}",
        )
        if MQTT_USER:
            self.client.username_pw_set(MQTT_USER, MQTT_PASSWORD)
        self.client.on_connect = self.on_connect
        self.client.on_message = self.on_message
        self.client.will_set(AVAIL_TOPIC, "offline", retain=True)

    def on_connect(self, client: mqtt.Client, *_args: Any) -> None:
        LOG.info("Connected to MQTT %s:%s", MQTT_HOST, MQTT_PORT)
        client.subscribe(f"{CMD_TOPIC}/#")
        client.publish(AVAIL_TOPIC, "online", retain=True)
        for topic, payload in discovery_payloads():
            client.publish(topic, json.dumps(payload), retain=True)
        self.publish_state()

    def on_message(self, _client: mqtt.Client, _userdata: Any, msg: mqtt.MQTTMessage) -> None:
        key = msg.topic[len(CMD_TOPIC) + 1 :]
        value = msg.payload.decode("utf-8")
        LOG.info("Command %s=%s", key, value)
        try:
            props = self.command_to_properties(key, value)
            if props:
                self.tuya.set_properties(props)
                time.sleep(0.8)
                self.refresh()
        except Exception:
            LOG.exception("Failed command %s=%s", key, value)

    def command_to_properties(self, key: str, value: str) -> dict[str, Any]:
        if key == "hvac_mode":
            if value == "off":
                return {"switch": False}
            mode = HA_TO_MODE.get(value)
            if not mode:
                raise ValueError(f"unknown hvac_mode {value}")
            return {"switch": True, "mode": mode}

        if key == "temperature":
            temp = float(value)
            return {"temp_set": int(round(temp * 100))}

        if key == "fan_mode":
            if value == "auto":
                return {"auto": True}
            fan = HA_TO_FAN.get(value)
            if fan is None:
                raise ValueError(f"unknown fan_mode {value}")
            return {"auto": False, "fan_speed_enum": fan}

        if key == "swing_mode":
            raw = HA_TO_SWING_V.get(value)
            if raw is None:
                raise ValueError(f"unknown swing_mode {value}")
            return {"gear_vertical": raw, "vertical_wind": "1" if value != "off" else "0"}

        if key == "swing_horizontal_mode":
            raw = HA_TO_SWING_H.get(value)
            if raw is None:
                raise ValueError(f"unknown swing_horizontal_mode {value}")
            return {"gear_horizontal": raw, "horizontal_wind": "1" if value != "off" else "0"}

        if key in {code for code, _ in WIND_TOGGLES}:
            on = value.lower() in {"true", "on", "1"}
            return {key: "1" if on else "0"}

        if key == "temperature_type":
            return {"temperature_type": value == "fahrenheit"}

        if key == "lowheat_tempc":
            return {"lowheat_tempc": int(round(float(value) * 100))}

        switch_codes = {code for code, _ in SWITCHES}
        if key in switch_codes:
            return {key: value.lower() in {"true", "on", "1"}}

        for code, _, mapping in SELECTS:
            if key == code:
                inv = {v: k for k, v in mapping.items()}
                if value not in inv:
                    raise ValueError(f"unknown {key}={value}")
                return {code: inv[value]}

        raise ValueError(f"unsupported command {key}")

    def publish_state(self) -> None:
        if not self.state:
            return
        self.client.publish(STATE_TOPIC, json.dumps(self.state), retain=True)

    def refresh(self) -> None:
        props = self.tuya.get_properties()
        self.state = props_to_state(props)
        self.client.publish(AVAIL_TOPIC, "online", retain=True)
        self.publish_state()
        LOG.info(
            "State hvac=%s temp=%s current=%s fan=%s power=%sW (%s demand=%s)",
            self.state.get("hvac_mode"),
            self.state.get("temperature"),
            self.state.get("current_temperature"),
            self.state.get("fan_mode"),
            self.state.get("estimated_power"),
            self.state.get("power_source"),
            self.state.get("power_demand"),
        )

    def run(self) -> None:
        self.client.connect(MQTT_HOST, MQTT_PORT, 60)
        self.client.loop_start()
        while True:
            try:
                self.refresh()
            except Exception:
                LOG.exception("Poll failed")
                self.client.publish(AVAIL_TOPIC, "offline", retain=True)
            time.sleep(POLL_SECONDS)


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    Bridge().run()


if __name__ == "__main__":
    main()
