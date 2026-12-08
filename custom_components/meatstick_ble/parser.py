"""Parsers for MeatStick BLE: both the passive advertisement and the GATT
Nordic UART 20-byte data packets.

Keep this module stateless; the coordinator owns the long-lived state.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Optional

from .const import (
    ADV_CAL_B,
    ADV_CAL_M,
    ALL_SENSORS,
    COLOR_CODE_TO_NAME,
    DATA_PACKET_LEN,
    HANDSHAKE_CMD_HDR,
    HANDSHAKE_CMD_TRL,
    PAGE_SENSOR,
    SENSOR_A,
    SENSOR_AMBIENT,
    SENSOR_B,
    SENSOR_MAIN,
    SENSOR_S,
)

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class AdvertisementReading:
    """One decoded AE0B advertisement frame.

    The 14-byte AE0B payload broadcasts ALL 5 sensor temperatures packed
    into bytes 2-8 as overlapping 10-bit indices (big-endian with shifts).
    Decoded in FirstActivity.java around line 7815 ("PMSeriesA" branch).

    temps is a dict keyed by SENSOR_A / SENSOR_B / SENSOR_S / SENSOR_AMBIENT
    (°F); any sensor index that lands outside the lookup-table range comes
    back as None (sensor-not-reading sentinel).

    The old per-sensor `page`/`raw`/`temp_f` fields are kept for back-compat
    with earlier captures: `temp_f` is now populated from the Internal A
    index so existing code that reads it still works, but the real signal
    for the main-probe entity now comes from temps[SENSOR_A].
    """

    page: int             # legacy; always 0 under the new decoder
    raw: int              # legacy; the raw temp_a index
    temp_f: float         # legacy; temp A in °F (same as temps[SENSOR_A])
    counter: int          # bytes 1-2, device internal counter
    temps: dict[str, Optional[float]] = None  # type: ignore[assignment]
    # Metadata decoded from bytes 11-12 (big-endian, 16-bit field).
    #   bits 0..3   = model number
    #   bits 4..9   = battery level (0-63)
    #   bits 12..14 = color code (0=Black, 1=Red, 2=Yellow, 3=Green, 4=Gray, 5=Blue)
    #   bit  15     = status flag
    # See FirstActivity.java line 7843-7847 for the extraction.
    model: int = 0
    battery_level: int = 0  # raw 6-bit value from the advert
    color_code: int = 0
    color_name: Optional[str] = None


@dataclass(frozen=True)
class GattReading:
    """One decoded 20-byte TX notification from the Nordic UART channel.

    temps keys are from const.ALL_SENSORS. Any sensor whose packet offset
    hasn't been confirmed yet may be None.

    ts_per_sensor carries the probe's internal timestamp (18-bit, 1Hz) for
    the newest record per sensor in this packet. The coordinator uses it to
    reject out-of-order samples from the probe's history buffer drain so
    the UI doesn't sweep through stale readings.
    """

    temps: dict[str, Optional[float]]
    ts_per_sensor: dict[str, int]
    status: int
    raw: bytes
    max_ts: int = 0


def _junk_adv(payload: bytes) -> bool:
    """Match the known 'placeholder' advertisement shapes."""
    if len(payload) != 14:
        return True
    b5 = payload[5]
    sig = (payload[9] << 16) | (payload[11] << 8) | payload[12]
    if b5 == 0 or sig == 0:
        return True
    # Known startup frame: ff 7f ... fd ff
    if payload[3] == 0xFF and payload[4] == 0x7F:
        return True
    return False


_ADV_INDEX_MASK = 0x3FF  # 10-bit per-sensor index; matches FastDoubleMath.DOUBLE_EXPONENT_BIAS in APK


def _be16(payload: bytes, idx: int) -> int:
    return (payload[idx] << 8) | payload[idx + 1]


def _idx_to_f_abcs(idx: int) -> Optional[float]:
    """Internal probe index -> °F via get_nordic_abcs table."""
    temp_c = _get_nordic_abcs(idx)
    if temp_c is None:
        return None
    return round(temp_c * 9.0 / 5.0 + 32.0, 2)


def _idx_to_f_ext(idx: int) -> Optional[float]:
    """Ambient/external index -> °F via get_nordic_ext table."""
    temp_c = _get_nordic_ext(idx)
    if temp_c is None:
        return None
    return round(temp_c * 9.0 / 5.0 + 32.0, 2)


def decode_advertisement(payload: bytes) -> Optional[AdvertisementReading]:
    """Decode a 14-byte AE0B service-data payload.

    Bit layout (from FirstActivity.java line 7815, PMSeriesA):
        [2..3]  temp_a_index   = be16 & 0x3FF              -> Internal A
        [4..5]  temp_b_index   = (be16 >> 6) & 0x3FF       -> Internal B
        [5..6]  temp_c_index   = (be16 >> 4) & 0x3FF       -> Internal4 (not exposed)
        [6..7]  temp_s_index   = (be16 >> 2) & 0x3FF       -> Internal S
        [7..8]  temp_ext_index = be16 & 0x3FF              -> Ambient

    Returns None for junk/placeholder frames.
    """
    if _junk_adv(payload):
        return None
    counter = (payload[1] << 8) | payload[2]

    temp_a_idx = _be16(payload, 2) & _ADV_INDEX_MASK
    temp_b_idx = (_be16(payload, 4) >> 6) & _ADV_INDEX_MASK
    temp_s_idx = (_be16(payload, 6) >> 2) & _ADV_INDEX_MASK
    temp_ext_idx = _be16(payload, 7) & _ADV_INDEX_MASK

    temps: dict[str, Optional[float]] = {
        SENSOR_A: _idx_to_f_abcs(temp_a_idx),
        SENSOR_B: _idx_to_f_abcs(temp_b_idx),
        SENSOR_S: _idx_to_f_abcs(temp_s_idx),
        SENSOR_AMBIENT: _idx_to_f_ext(temp_ext_idx),
    }

    # Metadata (model / battery / color / flag) packed into bytes 11-12.
    meta = _be16(payload, 11)
    model = meta & 0xF
    battery_level = (meta >> 4) & 0x3F
    color_code = (meta >> 12) & 0x7

    # Back-compat fields -- the main probe temp defaults to Internal A, with
    # fallback to Internal B then S if A is not reading.
    main_f = temps[SENSOR_A] or temps[SENSOR_B] or temps[SENSOR_S] or 0.0
    return AdvertisementReading(
        page=0,
        raw=temp_a_idx,
        temp_f=main_f,
        counter=counter,
        temps=temps,
        model=model,
        battery_level=battery_level,
        color_code=color_code,
        color_name=COLOR_CODE_TO_NAME.get(color_code),
    )


_RECORD_SENSORS = {
    # Record type -> (sensor1_name, sensor2_name)
    # Decoded from the MeatStick Android app's FirstActivity.java
    # (BluetoothGattCallback at line 835). For non-model-12/15 probes
    # the record type is a 4-bit field.
    # The app internally has 5 internal sensors + 1 ambient. We expose
    # the four that show on the Detailed Temps screen (A, B, S, Ambient).
    0: (SENSOR_A, SENSOR_B),       # Internal1 + Internal2
    1: (None, SENSOR_S),           # Slot 1 (tc) is not surfaced in the app;
    # slot 2 is Internal S. Verified against FirstActivity.java line 1425:
    # for non-model-12/15 probes, only slot 2's temp is written to
    # Internal4DetailInfo (which ActivityShowChart1 reads as temp_s). Slot 2
    # uses the v7s calibration (NOT abcs) on firmware >= 7 -- see the
    # record-type switch in decode_gatt_packet.
    2: (None, SENSOR_AMBIENT),     # Internal5 + External  -- hide 5, map Ambient
}


def _jbyte(x: int) -> int:
    """Convert unsigned byte to Java signed-byte semantics for arithmetic shifts."""
    return x if x < 128 else x - 256


def _get_nordic_abcs(idx: int) -> Optional[float]:
    """Lookup for internal probe temperature (deg C).

    Translated verbatim from FirstActivity.get_nordic_abcs() in the official
    MeatStick Android app. Uses 9-bit indices for non-model-12/15 probes.
    """
    if idx < 6:
        return (idx - 10) * 2.0           # -20..-10 C
    if idx < 22:
        return 0.5 * (idx - 22)           # -8..-0.5 C
    if idx < 472:
        return (idx - 22) * 0.2           # 0..90 C
    if idx >= 509:
        return None                       # 9999 sentinel
    return 0.5 * (idx - 292)              # 90..108 C


def _get_nordic_ext(idx: int) -> Optional[float]:
    """Lookup for ambient / external temperature (deg C).

    Translated verbatim from FirstActivity.get_nordic_ext() in the official
    MeatStick Android app. Simple integer-scale decoder for non-model-12/15
    probes: deg_c = idx - 20.
    """
    if idx >= 381:
        return None  # sentinel
    return float(idx - 20)


def _get_nordic_v7s(idx: int) -> Optional[float]:
    """Lookup for Internal S on firmware >= v7 probes (deg C).

    Translated verbatim from FirstActivity.get_nordic_v7s() in the official
    MeatStick Android app. For non-model-12/15 probes, the S sensor (slot 2
    of type-1 records) uses this calibration instead of get_nordic_abcs when
    the probe firmware is v7 or later. See FirstActivity.java line 1401-1403:

        double d10 = get_nordic_abcs(i63);  // fallback for FW < 7
        if (current_syncing_fw >= 7) {
            d10 = get_nordic_v7s(i63);       // v7+ override
        }

    Formula: deg_c = idx * 0.5 - 20, valid for idx < 396.

    Empirically all modern MeatSticks ship with FW v7+, so we apply this
    unconditionally for slot 2 of type-1 records.
    """
    if idx >= 396:
        return None  # sentinel
    return idx * 0.5 - 20.0


def _decode_record(buf: bytes, offset: int) -> Optional[dict]:
    """Decode a 5-byte record into (rec_type, s1_idx, s2_idx, timestamp).

    Record layout (non-model-12/15 probes):
        byte 0 bits [7:4]    = record type (sensor pair selector)
        byte 0 bits [3:0] + byte 1 bits [7:3] = sensor1 index (9 bits)
        byte 1 bits [2:0] + byte 2 bits [7:2] = sensor2 index (9 bits)
        byte 2 bits [1:0] + byte 3 + byte 4 = timestamp (18 bits)
    """
    if offset + 5 > len(buf):
        return None
    b0 = _jbyte(buf[offset])
    b2 = _jbyte(buf[offset + 2])
    b1 = _jbyte(buf[offset + 1])
    bt3 = buf[offset + 3]
    bt4 = buf[offset + 4]
    rec_type = (b0 >> 4) & 0x0F
    s1_idx = ((b0 & 0x0F) << 5) + ((b1 >> 3) & 0x1F)
    s2_idx = ((b1 & 0x07) << 6) + ((b2 >> 2) & 0x3F)
    ts = ((b2 & 0x03) << 16) + (bt3 << 8) + bt4
    return {
        "rec_type": rec_type,
        "s1_idx": s1_idx,
        "s2_idx": s2_idx,
        "ts": ts,
    }


def _debug_idx_to_f(idx: int, use_ext: bool = False) -> Optional[float]:
    """Decode an index to °F for diagnostic logging. Returns None on sentinel."""
    if idx == 0 or idx >= 509:
        return None
    temp_c = _get_nordic_ext(idx) if use_ext else _get_nordic_abcs(idx)
    if temp_c is None:
        return None
    return round(temp_c * 9.0 / 5.0 + 32.0, 1)


def decode_gatt_packet(data: bytes) -> Optional[GattReading]:
    """Decode a 20-byte Nordic UART TX notification into sensor temperatures.

    Each packet is 4 x 5-byte records. The probe streams its internal
    sample log, newest records last. We keep only the latest value per
    sensor seen in this packet.

    Protocol confirmed by decompiling FirstActivity.java in the official
    MeatStick Android app:
        - Record type (byte 0, top 4 bits) selects which sensor pair the
          two 9-bit values represent.
        - Index 0 or 511 (0x1FF) is a sentinel = sensor-not-reading;
          treated as missing data.
        - Temperatures are returned in degrees Celsius; convert to F here.
    """
    if len(data) != DATA_PACKET_LEN:
        return None
    newest_ts_per_sensor: dict[str, int] = {}
    temps: dict[str, Optional[float]] = {
        SENSOR_A: None, SENSOR_B: None, SENSOR_S: None, SENSOR_AMBIENT: None,
    }
    # Diagnostic: dump raw records so we can see what's in every slot of every
    # record type coming off this probe. Helps us figure out which slot of
    # which record type carries the actual user-facing S sensor.
    _dbg_records: list[str] = []
    for n in range(4):
        rec = _decode_record(data, n * 5)
        if rec is None:
            continue
        # Log raw record contents (both slot indices + both as °F using the
        # internal and external decoders) regardless of _RECORD_SENSORS map.
        s1_abcs = _debug_idx_to_f(rec["s1_idx"], use_ext=False)
        s2_abcs = _debug_idx_to_f(rec["s2_idx"], use_ext=False)
        s1_ext = _debug_idx_to_f(rec["s1_idx"], use_ext=True)
        s2_ext = _debug_idx_to_f(rec["s2_idx"], use_ext=True)
        raw_hex = data[n * 5 : n * 5 + 5].hex()
        _dbg_records.append(
            f"t{rec['rec_type']}@{rec['ts']} [{raw_hex}]: "
            f"s1_idx={rec['s1_idx']}(abcs={s1_abcs}F ext={s1_ext}F) "
            f"s2_idx={rec['s2_idx']}(abcs={s2_abcs}F ext={s2_ext}F)"
        )
        pair = _RECORD_SENSORS.get(rec["rec_type"])
        if pair is None:
            continue  # unknown record type; skip quietly
        s1_name, s2_name = pair
        for sensor_name, idx in ((s1_name, rec["s1_idx"]), (s2_name, rec["s2_idx"])):
            if sensor_name is None:
                continue  # this slot isn't exposed as an entity
            # Reject sentinel/invalid readings.
            if idx == 0:
                continue
            # Three calibration curves, picked by the sensor's physical role:
            #   - Ambient / external: _get_nordic_ext (deg_c = idx - 20)
            #   - Internal S on FW v7+ probes: _get_nordic_v7s
            #     (deg_c = idx * 0.5 - 20) -- verified against the APK's
            #     FirstActivity.get_nordic_v7s and matches the official
            #     app's displayed S readings, where _get_nordic_abcs was
            #     off by 25-30F in cook-temp territory.
            #   - Internal A / B (and C on multi-sensor probes):
            #     _get_nordic_abcs with its piecewise curve.
            if sensor_name == SENSOR_AMBIENT:
                temp_c = _get_nordic_ext(idx)
            elif sensor_name == SENSOR_S:
                temp_c = _get_nordic_v7s(idx)
            else:
                if idx >= 509:
                    continue
                temp_c = _get_nordic_abcs(idx)
            if temp_c is None:
                continue
            temp_f = temp_c * 9.0 / 5.0 + 32.0
            # Keep the newest sample per sensor within this packet.
            if (
                sensor_name not in newest_ts_per_sensor
                or rec["ts"] > newest_ts_per_sensor[sensor_name]
            ):
                newest_ts_per_sensor[sensor_name] = rec["ts"]
                temps[sensor_name] = round(temp_f, 2)
    # Diagnostic: emit all raw record contents so we can see which record
    # type / slot carries the user-facing Internal S. Remove once S is fixed.
    if _dbg_records:
        import logging as _dbg_logging
        _dbg_logging.getLogger(__name__).debug(
            "GATT packet raw records: %s", " | ".join(_dbg_records)
        )
    # If we got nothing useful, return None so the coordinator doesn't
    # overwrite existing state with a dict of all-Nones.
    if not any(v is not None for v in temps.values()):
        return None
    max_ts = max(newest_ts_per_sensor.values()) if newest_ts_per_sensor else 0
    return GattReading(
        temps=temps,
        ts_per_sensor=dict(newest_ts_per_sensor),
        status=0,
        raw=bytes(data),
        max_ts=max_ts,
    )


def is_control_frame(data: bytes) -> bool:
    """Return True for the 46 B8 68 XX 00 00 BA ack frames."""
    return (
        len(data) >= 3
        and data[:3] == HANDSHAKE_CMD_HDR
        and data[-1] == HANDSHAKE_CMD_TRL
    )
