"""Coordinator for an Xtender/BR500 bridge.

Unlike the probe coordinator, this one does NOT try to open a GATT session
on its own (Phase 1 behavior: v0.4.1 will add opportunistic GATT fallback
for probes that aren't reachable directly). It just:

  1. Listens to the Xtender's own BLE advertisements on its MAC
  2. Tracks which probe (by StickMac) the Xtender is currently shadowing,
     by observing the advert's decoded color/model metadata, with its
     most recent advert payload cached for diagnostics
  3. Routes the decoded sensor reading to whichever probe coordinator is
     registered in the XtenderRegistry under that StickMac

For HA the Xtender itself exposes a small set of status/diagnostic
entities (signal strength, Xtender SDK, last-shadowed probe id, uptime).
No cook-state entities live here; those belong to the probe.
"""
from __future__ import annotations

import logging
from typing import Callable, Optional

from homeassistant.components.bluetooth import (
    BluetoothCallbackMatcher,
    BluetoothChange,
    BluetoothScanningMode,
    BluetoothServiceInfoBleak,
    async_register_callback,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback

from .const import (
    CONF_STICK_MAC,
    CONF_XTENDER_SDK,
    MEATSTICK_ADVERT_SERVICE_UUID,
)
from .parser import decode_advertisement
from .xtender_registry import XtenderRegistry

_LOGGER = logging.getLogger(__name__)

UpdateListener = Callable[[], None]


def _extract_stick_mac(local_name: Optional[str]) -> Optional[str]:
    """Pull the 4-hex-char StickMac from a probe/xtender-rebroadcast BLE name.

    Mirrors device_classifier._parse_stick_mac: a probe's local name is
    'f169346'-shaped, chars 3-7 ('9346') being the StickMac. The Xtender
    rebroadcasts under the same name as whichever probe it's currently
    shadowing, so parsing chars 3-7 on each advert gives us the live
    identity of the shadowed probe -- which is what we route by.
    """
    if not local_name or len(local_name) < 7:
        return None
    candidate = local_name[3:7]
    if all(c in "0123456789abcdefABCDEF" for c in candidate):
        return candidate.lower()
    return None


class XtenderCoordinator:
    """Status + advert-relay coordinator for an Xtender bridge."""

    def __init__(
        self,
        hass: HomeAssistant,
        address: str,
        entry: ConfigEntry,
        registry: XtenderRegistry,
    ) -> None:
        self.hass = hass
        self.address = address
        self._entry = entry
        self._registry = registry
        self._listeners: list[UpdateListener] = []
        self._advert_unregister: Optional[Callable[[], None]] = None

        # Diagnostics state. We expose these as sensors on the Xtender
        # device so a user can see at a glance what the Xtender is doing.
        self.rssi: Optional[int] = None
        self.last_update: Optional[float] = None
        self.last_advert_time: Optional[float] = None
        self.last_payload_hex: Optional[str] = None
        self.last_stick_mac: Optional[str] = entry.data.get(CONF_STICK_MAC)
        self.xtender_sdk: Optional[int] = entry.data.get(CONF_XTENDER_SDK)
        # These come from the AE0B payload decode and reflect whichever
        # probe the Xtender is currently relaying -- NOT the Xtender itself.
        self.shadowed_color: Optional[str] = None
        self.shadowed_model: Optional[int] = None
        # Counter of adverts we successfully forwarded to a registered probe
        # (vs. orphan adverts where no matching probe is adopted in HA).
        self.forwarded: int = 0
        self.orphan: int = 0

    def add_listener(self, cb: UpdateListener) -> Callable[[], None]:
        self._listeners.append(cb)

        def _remove() -> None:
            if cb in self._listeners:
                self._listeners.remove(cb)

        return _remove

    async def async_start(self) -> None:
        self._advert_unregister = async_register_callback(
            self.hass,
            self._handle_advertisement,
            BluetoothCallbackMatcher(address=self.address),
            BluetoothScanningMode.ACTIVE,
        )

    async def async_stop(self) -> None:
        if self._advert_unregister is not None:
            self._advert_unregister()
            self._advert_unregister = None

    @callback
    def _handle_advertisement(
        self,
        service_info: BluetoothServiceInfoBleak,
        change: BluetoothChange,
    ) -> None:
        """Decode and forward an Xtender advert.

        Every Xtender advert carries the full AE0B payload of whichever
        probe the Xtender was last serving. We decode it to learn the
        probe's StickMac/color/model and route the sensor temperatures
        to the matching probe coordinator.
        """
        self.rssi = service_info.rssi
        payload = service_info.service_data.get(MEATSTICK_ADVERT_SERVICE_UUID)
        if not payload:
            return
        _LOGGER.debug(
            "Xtender %s advert payload: %s",
            self.address,
            payload.hex(),
        )
        self.last_payload_hex = payload.hex()
        now = self.hass.loop.time()
        self.last_update = now
        self.last_advert_time = now

        reading = decode_advertisement(payload)
        if reading is None:
            self._notify()
            return

        # The decoded color/model tell us WHICH probe the Xtender is
        # currently shadowing; display them as diagnostics only.
        self.shadowed_color = reading.color_name
        self.shadowed_model = reading.model

        # Route to the probe coordinator by StickMac.
        #
        # v0.4.5: the TC810EX (and similar BLE repeaters) rebroadcasts
        # whichever probe is currently nearby and active. The BLE device
        # name on each rebroadcast carries the SHADOWED probe's serial --
        # chars 3-7 are its StickMac. So we must re-derive the StickMac
        # from every advert's name, not use the (at-config-time) stored
        # value: a config-stored StickMac would permanently pin the
        # Xtender to one probe and silently orphan adverts when the
        # Xtender switches to shadowing a different probe mid-cook (e.g.
        # when Jon starts a Black cook after a Yellow cook).
        #
        # Fall back to the stored StickMac only if the current advert
        # has no parseable name (bare beacons without a local name).
        live_stick_mac = _extract_stick_mac(service_info.name) or (
            self.last_stick_mac or ""
        )
        probe = self._registry.lookup_probe(live_stick_mac)
        if probe is not None:
            probe.apply_relayed_advert(service_info)
            self.forwarded += 1
            # Track the latest shadowed StickMac for the diagnostic
            # "Shadowing probe" sensor so Jon can see which probe the
            # Xtender is currently relaying at a glance.
            self.last_stick_mac = live_stick_mac
            self._registry.note_xtender_shadowing(self.address, live_stick_mac)
        else:
            self.orphan += 1

        self._notify()

    @callback
    def _notify(self) -> None:
        for cb in list(self._listeners):
            try:
                cb()
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Xtender listener for %s raised", self.address)
