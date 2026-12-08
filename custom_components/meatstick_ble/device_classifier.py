"""Classify BLE devices discovered by the MeatStick integration.

A single `40:51:6C:XX:XX:XX` MAC with AE0B service data could be any of:
  - A real probe (MeatStick 4 Black, Yellow, etc.) with its own sensors
  - An Xtender / BR500 / BR600 bridge that rebroadcasts probe adverts and
    serves probe GATT data under its own MAC
  - A charging dock (emits a distinctive "quiet" payload pattern)

This module encapsulates the APK-derived rules for telling them apart, so
discovery, routing, and migration code can all share the same answer.

Classification sources, in order of preference:
  1. BLE local name parsing. Per `FirstActivity.java` lines 5505-5717, the
     app uses specific character positions of the advertised name:
       - char 2 == '8': MeatStick model-8 family
       - char 7: numeric subtype indicator for probes
       - chars 20-21 ('0' + SDK digit): Xtender/Bridge signature. The APK
         reads leName2.charAt(20)=='0' && leName2.charAt(21) in '0'..'9'
         to classify a device as an Xtender with a given SDK.
  2. AE0B service-data payload shape:
       - 14 bytes, byte 0 = 0x0c, byte 1 in {0x4e, 0x4f}, rest zero:
         charger quiet pattern (dock). See _is_charger_quiet_advert.
       - Non-charger AE0B payload: a probe or an Xtender rebroadcasting
         a probe's advert. Fall back to name-based classification.
  3. Default: PROBE. Historical fallback for unrecognised names so we
     don't accidentally drop a legitimate probe.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Optional

from homeassistant.components.bluetooth import BluetoothServiceInfoBleak

from .const import MEATSTICK_ADVERT_SERVICE_UUID


class DeviceRole(str, Enum):
    """What kind of MeatStick-ecosystem device this is."""

    PROBE = "probe"
    XTENDER = "xtender"
    CHARGER = "charger"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class DeviceIdentity:
    """A classified MeatStick BLE device.

    Attributes:
        role: What this device is (probe / xtender / charger / unknown).
        address: The BLE MAC.
        local_name: The BLE local name as advertised (may be empty).
        stick_mac: 4-hex-char probe identifier (chars 3-7 of the local
            name), e.g. "9346" for Yellow f169346. Present for probes and
            for Xtender rebroadcasts of a probe's advert; None for a
            bare Xtender broadcasting its own status or a device whose
            name we cannot parse. Used to associate a probe's data with
            its entity regardless of which MAC the packet arrived under.
        xtender_sdk: SDK digit parsed from chars 20-21 of an Xtender's
            local name. None if role != XTENDER.
    """

    role: DeviceRole
    address: str
    local_name: str
    stick_mac: Optional[str]
    xtender_sdk: Optional[int]


def _is_charger_quiet_advert(payload: Optional[bytes]) -> bool:
    """Detect the "quiet" advert pattern that charging docks emit.

    The actual charging dock sends payloads that start with 0x0c 0x4e/0x4f
    and are all zeros after byte 2 (empirically observed 2026-12 logs).
    A real probe's advert has nonzero sensor data in bytes 2-8 and nonzero
    metadata in bytes 11-12.
    """
    if payload is None or len(payload) < 14:
        return False
    if payload[0] != 0x0C:
        return False
    if payload[1] not in (0x4E, 0x4F):
        return False
    return all(b == 0 for b in payload[3:])


def _parse_stick_mac(local_name: str) -> Optional[str]:
    """Extract the 4-hex-char StickMac from a BLE local name.

    The probe's BLE device name follows a pattern like 'f169346' where the
    last 4 hex chars (positions 3-7) are its StickMac. The APK repeatedly
    uses `name.substring(3, 7)` (e.g. ActivityNew2.java line 998) as the
    canonical per-probe identifier. For 'f169346' this returns '9346'.

    We accept names that are at least 7 chars long whose chars 3-7 are
    valid hex; this covers both probe names and Xtender rebroadcasts of
    a probe's identity.
    """
    if not local_name or len(local_name) < 7:
        return None
    candidate = local_name[3:7]
    if all(c in "0123456789abcdefABCDEF" for c in candidate):
        return candidate.lower()
    return None


def _parse_xtender_sdk(local_name: str) -> Optional[int]:
    """Detect an Xtender/Bridge signature in a BLE local name.

    The APK's FirstActivity.java BLE-scan code (lines 5702, 5716) treats
    a device as an Xtender when:
        leName2.charAt(20) == '0'
        && leName2.charAt(21) >= '0' && leName2.charAt(21) <= '9'
    and reads the SDK number from chars[21]. A probe's local name is
    typically shorter than 22 chars so it will not match.
    """
    if not local_name or len(local_name) < 22:
        return None
    if local_name[20] != "0":
        return None
    sdk_char = local_name[21]
    if not ("0" <= sdk_char <= "9"):
        return None
    return int(sdk_char)


def classify(info: BluetoothServiceInfoBleak) -> DeviceIdentity:
    """Classify a discovered BLE device by role.

    Order matters: charger-pattern payloads win over name heuristics so a
    docked probe isn't mistaken for a live probe just because it has a
    probe-shaped name. Xtender signature wins over the default PROBE
    classification so a bridge isn't adopted as a cooking probe.
    """
    name = info.name or ""
    payload = info.service_data.get(MEATSTICK_ADVERT_SERVICE_UUID)
    stick_mac = _parse_stick_mac(name)
    xtender_sdk = _parse_xtender_sdk(name)

    if _is_charger_quiet_advert(payload):
        return DeviceIdentity(
            role=DeviceRole.CHARGER,
            address=info.address,
            local_name=name,
            stick_mac=stick_mac,
            xtender_sdk=None,
        )

    if xtender_sdk is not None:
        return DeviceIdentity(
            role=DeviceRole.XTENDER,
            address=info.address,
            local_name=name,
            stick_mac=stick_mac,
            xtender_sdk=xtender_sdk,
        )

    # Default to PROBE for any AE0B-advertising device we can't otherwise
    # classify. This preserves backward-compatible behavior: historical
    # discovery accepted anything with AE0B service data.
    if payload is not None:
        return DeviceIdentity(
            role=DeviceRole.PROBE,
            address=info.address,
            local_name=name,
            stick_mac=stick_mac,
            xtender_sdk=None,
        )

    return DeviceIdentity(
        role=DeviceRole.UNKNOWN,
        address=info.address,
        local_name=name,
        stick_mac=stick_mac,
        xtender_sdk=None,
    )


def is_meatstick_device(info: BluetoothServiceInfoBleak) -> bool:
    """True if this BLE device is one of ours (probe or xtender).

    Charger-dock and UNKNOWN are rejected: the former is noise during
    discovery; the latter has no AE0B payload and could be any random
    device on the bus.
    """
    ident = classify(info)
    return ident.role in (DeviceRole.PROBE, DeviceRole.XTENDER)
