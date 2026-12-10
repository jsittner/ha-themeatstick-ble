"""Xtender hub: one HA config entry that owns many probe child devices.

v0.5.1: per-child GATT to the probe's real MAC. The TC810EX acts as a BLE
range extender, so a GATT connection to the probe's own MAC should route
through the Xtender transparently even when the probe is in metal. The
hub learns each probe's real MAC from any direct advert it has ever seen
(source MAC in the AE0B frame when the probe adverts for itself, before
the Xtender takes over), and spins up one GATT task per child targeting
that MAC. If connection keeps timing out, we back off hard and fall back
to advert-only.

Architecture summary (v0.5.0 unchanged):
  - One config entry per Xtender.
  - Hub listens to AE0B adverts; routes to per-StickMac ChildProbeState.
  - Children surface as nested HA devices via `via_device`.
  - Known children (and their probe MACs and colors) persist on the entry.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

from homeassistant.components.bluetooth import (
    BluetoothCallbackMatcher,
    BluetoothChange,
    BluetoothScanningMode,
    BluetoothServiceInfoBleak,
    async_ble_device_from_address,
    async_register_callback,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .const import (
    CONF_XTENDER_SDK,
    DOMAIN,
    HANDSHAKE_CMD_1,
    HANDSHAKE_CMD_2,
    MEATSTICK_ADVERT_SERVICE_UUID,
    NUS_RX_CHAR_UUID,
    NUS_SERVICE_UUID,
    NUS_TX_CHAR_UUID,
    SENSOR_A,
    SENSOR_AMBIENT,
    SENSOR_B,
    SENSOR_MAIN,
    SENSOR_S,
)
from .parser import decode_advertisement, decode_gatt_packet, is_control_frame

_LOGGER = logging.getLogger(__name__)

SIGNAL_CHILD_ADDED = "meatstick_xtender_child_added_{entry_id}"

# Config entry data keys. known_children is a list of dicts
# [{"stick_mac": "9346", "probe_mac": "40:51:6C:16:93:46", "color": "Yellow"}, ...]
DATA_KNOWN_CHILDREN = "known_children"
# Backwards-compat key from v0.5.0 (plain list of stick_macs).
DATA_KNOWN_STICK_MACS = "known_stick_macs"

# GATT backoff tuning (per child).
GATT_RETRY_SECONDS = 30.0
GATT_MAX_CONSECUTIVE_TIMEOUTS = 3  # then stop trying for a long time
GATT_LONG_BACKOFF_SECONDS = 600.0


def _extract_stick_mac(local_name: Optional[str]) -> Optional[str]:
    if not local_name or len(local_name) < 7:
        return None
    candidate = local_name[3:7]
    if all(c in "0123456789abcdefABCDEF" for c in candidate):
        return candidate.lower()
    return None


@dataclass
class ChildProbeState:
    stick_mac: str
    xtender_address: str
    child_identifier: str
    # The probe's real BLE MAC (learned when the probe adverts directly, or
    # stashed in config entry on prior runs). None = unknown, no GATT possible.
    probe_mac: Optional[str] = None
    temps: dict[str, Optional[float]] = field(
        default_factory=lambda: {
            SENSOR_MAIN: None,
            SENSOR_A: None,
            SENSOR_B: None,
            SENSOR_S: None,
            SENSOR_AMBIENT: None,
        }
    )
    rssi: Optional[int] = None
    last_update: Optional[float] = None
    color_name: Optional[str] = None
    model: Optional[int] = None
    battery_pct: Optional[int] = None
    connected: bool = False
    cook_active: bool = False
    gatt_notifications: int = 0
    gatt_lag_seconds: Optional[int] = None
    cook_elapsed_seconds: Optional[int] = None
    # Per-child GATT status.
    gatt_connected: bool = False
    gatt_last_error: Optional[str] = None
    gatt_consecutive_timeouts: int = 0
    _announced: bool = False
    _listeners: list[Callable[[], None]] = field(default_factory=list)

    @property
    def address(self) -> str:
        return f"{self.xtender_address}:{self.stick_mac}"

    def add_listener(self, cb: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(cb)

        def _remove() -> None:
            if cb in self._listeners:
                self._listeners.remove(cb)

        return _remove

    def _notify(self) -> None:
        for cb in list(self._listeners):
            try:
                cb()
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Child %s listener raised", self.stick_mac)


class XtenderHub:
    """Hub for an Xtender/relay device."""

    def __init__(
        self,
        hass: HomeAssistant,
        address: str,
        entry: ConfigEntry,
    ) -> None:
        self.hass = hass
        self.address = address
        self._entry = entry
        self.children: dict[str, ChildProbeState] = {}
        self.last_shadowed: Optional[str] = None

        self.rssi: Optional[int] = None
        self.last_update: Optional[float] = None
        self.xtender_sdk: Optional[int] = entry.data.get(CONF_XTENDER_SDK)
        self.forwarded: int = 0
        self.orphan: int = 0
        # Hub-level aggregate GATT counters (sum across children).
        self.gatt_notifications: int = 0

        self._advert_unregister: Optional[Callable[[], None]] = None
        self._listeners: list[Callable[[], None]] = []
        self._child_tasks: dict[str, asyncio.Task] = {}
        self._stopping = False

    @property
    def gatt_connected(self) -> bool:
        return any(c.gatt_connected for c in self.children.values())

    @property
    def gatt_last_error(self) -> Optional[str]:
        # Prefer most recently-set error across children.
        errs = [c.gatt_last_error for c in self.children.values() if c.gatt_last_error]
        return errs[-1] if errs else None

    # ------------------------------------------------------------- listeners

    def add_listener(self, cb: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(cb)

        def _remove() -> None:
            if cb in self._listeners:
                self._listeners.remove(cb)

        return _remove

    @callback
    def _notify(self) -> None:
        for cb in list(self._listeners):
            try:
                cb()
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Xtender hub listener for %s raised", self.address)

    # ---------------------------------------------------------------- start

    async def async_start(self) -> None:
        # Hydrate children from persisted state (new schema first, fallback
        # to v0.5.0 plain stick_mac list).
        known_children = list(self._entry.data.get(DATA_KNOWN_CHILDREN, []))
        if not known_children:
            for sm in self._entry.data.get(DATA_KNOWN_STICK_MACS, []):
                known_children.append({"stick_mac": sm})
        for rec in known_children:
            sm = rec.get("stick_mac")
            if not sm:
                continue
            child = self._get_or_create_child(sm, announce=False)
            if rec.get("probe_mac"):
                child.probe_mac = rec["probe_mac"]
            if rec.get("color"):
                child.color_name = rec["color"]
            child._announced = True  # persisted children bootstrap via sensor.py
            # Kick off GATT if we know the probe MAC.
            if child.probe_mac:
                self._ensure_child_gatt(child)

        # Broader BLE matcher: catch EVERY MeatStick AE0B advert, not just
        # the Xtender's own. That way we learn each probe's real MAC when
        # it adverts directly (e.g. before being put in the smoker).
        self._advert_unregister = async_register_callback(
            self.hass,
            self._handle_advertisement,
            BluetoothCallbackMatcher(
                service_data_uuid=MEATSTICK_ADVERT_SERVICE_UUID
            ),
            BluetoothScanningMode.ACTIVE,
        )

    async def async_stop(self) -> None:
        self._stopping = True
        if self._advert_unregister is not None:
            self._advert_unregister()
            self._advert_unregister = None
        for task in list(self._child_tasks.values()):
            task.cancel()
        for task in list(self._child_tasks.values()):
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self._child_tasks.clear()

    # ------------------------------------------------------------- children

    def _get_or_create_child(
        self, stick_mac: str, announce: bool = True
    ) -> ChildProbeState:
        stick_mac = stick_mac.lower()
        if stick_mac in self.children:
            return self.children[stick_mac]
        child_identifier = f"{self.address}:probe:{stick_mac}"
        child = ChildProbeState(
            stick_mac=stick_mac,
            xtender_address=self.address,
            child_identifier=child_identifier,
        )
        self.children[stick_mac] = child
        self._persist_known_children()
        if announce:
            # Defer the dispatcher signal until we know the color, so the
            # device shows up with its real "MeatStick Yellow" name instead
            # of a generic "MeatStick Probe" placeholder.
            pass
        return child

    def _maybe_announce(self, child: ChildProbeState) -> None:
        """Fire the new-child dispatcher once color is known.

        Spawns the HA device with the proper "MeatStick <color> (<stick_mac>)"
        name on first appearance; also gives the sensor platform the chance
        to pick up a child that was registered mid-session.
        """
        if child._announced:
            return
        if child.color_name is None:
            return
        child._announced = True
        _LOGGER.info(
            "Xtender %s announces child probe %s (%s)",
            self.address,
            child.stick_mac,
            child.color_name,
        )
        async_dispatcher_send(
            self.hass,
            SIGNAL_CHILD_ADDED.format(entry_id=self._entry.entry_id),
            child.stick_mac,
        )

    def _persist_known_children(self) -> None:
        """Save stick_mac + probe_mac + color for each child to entry data."""
        records = []
        for child in self.children.values():
            rec = {"stick_mac": child.stick_mac}
            if child.probe_mac:
                rec["probe_mac"] = child.probe_mac
            if child.color_name:
                rec["color"] = child.color_name
            records.append(rec)
        records.sort(key=lambda r: r["stick_mac"])
        current = list(self._entry.data.get(DATA_KNOWN_CHILDREN, []))
        if records == current:
            return
        new_data = dict(self._entry.data)
        new_data[DATA_KNOWN_CHILDREN] = records
        # Drop the legacy key once we've written the new schema.
        new_data.pop(DATA_KNOWN_STICK_MACS, None)
        self.hass.config_entries.async_update_entry(self._entry, data=new_data)

    # ----------------------------------------------------- advert handling

    @callback
    def _handle_advertisement(
        self,
        service_info: BluetoothServiceInfoBleak,
        change: BluetoothChange,
    ) -> None:
        """Route AE0B adverts.

        Two paths:
          - Source MAC == this Xtender: it's a relay. Decode the shadowed
            probe from the BLE name, update the child, bump forwarded.
          - Source MAC != Xtender: a probe is adverting directly. If its
            StickMac matches a child we own, learn its real MAC (we need
            that for per-child GATT) and update temps from this advert too.
            If it's a new StickMac, create a child for it.
        """
        payload = service_info.service_data.get(MEATSTICK_ADVERT_SERVICE_UUID)
        if not payload:
            return
        stick_mac = _extract_stick_mac(service_info.name)
        if stick_mac is None:
            return
        reading = decode_advertisement(payload)
        if reading is None:
            return

        source = service_info.address
        is_relay = source.lower() == self.address.lower()
        if is_relay:
            self.rssi = service_info.rssi
            self.last_update = self.hass.loop.time()
            self.forwarded += 1
            self.last_shadowed = stick_mac

        child = self._get_or_create_child(stick_mac, announce=False)
        if not is_relay:
            # Direct probe advert: this is where we learn/confirm probe_mac.
            if child.probe_mac != source:
                child.probe_mac = source
                self._persist_known_children()
                self._ensure_child_gatt(child)

        child.rssi = service_info.rssi
        child.last_update = self.hass.loop.time()
        prev_color = child.color_name
        if reading.color_name:
            child.color_name = reading.color_name
        child.model = reading.model
        if reading.battery_level is not None:
            child.battery_pct = int(round(reading.battery_level * 100 / 63))
        for k in (SENSOR_A, SENSOR_B, SENSOR_S, SENSOR_AMBIENT):
            v = reading.temps.get(k)
            if v is not None:
                child.temps[k] = v
        main = (
            child.temps[SENSOR_A]
            or child.temps[SENSOR_B]
            or child.temps[SENSOR_S]
        )
        if main is not None:
            child.temps[SENSOR_MAIN] = main

        if child.color_name and prev_color != child.color_name:
            self._persist_known_children()
        # Announce the child now that (ideally) color is known.
        self._maybe_announce(child)
        child._notify()
        self._notify()

    # ------------------------------------------------------------- GATT loop

    def _ensure_child_gatt(self, child: ChildProbeState) -> None:
        """Start a per-child GATT task if not already running."""
        if self._stopping:
            return
        existing = self._child_tasks.get(child.stick_mac)
        if existing is not None and not existing.done():
            return
        self._child_tasks[child.stick_mac] = self.hass.async_create_task(
            self._child_gatt_loop(child)
        )

    async def _child_gatt_loop(self, child: ChildProbeState) -> None:
        """Per-child GATT: connect to probe's MAC and stream NUS notifications.

        The TC810EX appears to act as a BLE range extender -- a GATT
        connection to the probe's own MAC should route through it even when
        the probe is in metal. If connection repeatedly times out we assume
        the extender isn't proxying L2CAP and fall back to advert-only for
        a long interval.
        """
        from bleak import BleakClient
        from bleak_retry_connector import establish_connection

        while not self._stopping:
            if child.probe_mac is None:
                return  # nothing to connect to yet; callers re-invoke on learn
            try:
                ble_device = async_ble_device_from_address(
                    self.hass, child.probe_mac, connectable=True
                )
                if ble_device is None:
                    await asyncio.sleep(GATT_RETRY_SECONDS)
                    continue
                client = await establish_connection(
                    BleakClient,
                    ble_device,
                    f"meatstick-child-{child.stick_mac}",
                    max_attempts=2,
                )
                try:
                    services = client.services
                    has_nus = any(
                        str(s.uuid).lower() == NUS_SERVICE_UUID.lower()
                        for s in services
                    )
                    if not has_nus:
                        child.gatt_last_error = "no_nus"
                        child.gatt_consecutive_timeouts = GATT_MAX_CONSECUTIVE_TIMEOUTS
                        await asyncio.sleep(GATT_LONG_BACKOFF_SECONDS)
                        continue
                    child.gatt_connected = True
                    child.gatt_last_error = None
                    child.gatt_consecutive_timeouts = 0
                    child._notify()
                    self._notify()

                    def _on_notify(_char, data: bytes, c=child) -> None:
                        d = bytes(data)
                        if is_control_frame(d):
                            # Ack frames: nothing to decode; just pulse the
                            # handshake by sending CMD_2 again.
                            return
                        reading = decode_gatt_packet(d)
                        if reading is None:
                            return
                        for k, v in reading.temps.items():
                            if v is not None:
                                c.temps[k] = v
                        a = c.temps.get(SENSOR_A)
                        if a is not None:
                            c.temps[SENSOR_MAIN] = a
                        c.gatt_notifications += 1
                        self.gatt_notifications += 1
                        c.last_update = self.hass.loop.time()
                        c._notify()
                        self._notify()

                    await client.start_notify(NUS_TX_CHAR_UUID, _on_notify)
                    # Minimal handshake: write CMD_1 then CMD_2 so the probe
                    # starts streaming its sample log.
                    await asyncio.sleep(0.2)
                    try:
                        await client.write_gatt_char(
                            NUS_RX_CHAR_UUID, HANDSHAKE_CMD_1, response=True
                        )
                        await asyncio.sleep(0.2)
                        await client.write_gatt_char(
                            NUS_RX_CHAR_UUID, HANDSHAKE_CMD_2, response=True
                        )
                    except Exception as err:  # noqa: BLE001
                        _LOGGER.debug(
                            "Child %s handshake write failed: %s",
                            child.stick_mac,
                            err,
                        )
                    # Keep the connection alive until the probe drops us.
                    while not self._stopping and client.is_connected:
                        await asyncio.sleep(2.0)
                finally:
                    child.gatt_connected = False
                    try:
                        await client.disconnect()
                    except Exception:  # noqa: BLE001
                        pass
                    child._notify()
                    self._notify()
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001
                msg = str(err)
                child.gatt_last_error = msg[:80]
                if "Timeout" in msg:
                    child.gatt_consecutive_timeouts += 1
                else:
                    child.gatt_consecutive_timeouts = 0
                _LOGGER.debug(
                    "Child %s GATT error (%d/%d): %s",
                    child.stick_mac,
                    child.gatt_consecutive_timeouts,
                    GATT_MAX_CONSECUTIVE_TIMEOUTS,
                    err,
                )
                child._notify()
                self._notify()
                if child.gatt_consecutive_timeouts >= GATT_MAX_CONSECUTIVE_TIMEOUTS:
                    child.gatt_last_error = "unreachable"
                    _LOGGER.info(
                        "Child %s unreachable via Xtender GATT; "
                        "falling back to advert-only for %d s",
                        child.stick_mac,
                        int(GATT_LONG_BACKOFF_SECONDS),
                    )
                    await asyncio.sleep(GATT_LONG_BACKOFF_SECONDS)
                    child.gatt_consecutive_timeouts = 0
                else:
                    await asyncio.sleep(GATT_RETRY_SECONDS)
