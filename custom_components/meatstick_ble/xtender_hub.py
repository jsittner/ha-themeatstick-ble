"""Xtender hub: one HA config entry that owns many probe child devices.

v0.5.0 architecture. Previously each probe needed its own config entry, and
the Xtender merely forwarded adverts to those probe coordinators. That was
fine when probes were directly reachable, but with probes buried in a
smoker the only path is via the Xtender's rebroadcasts -- and HA's
bluetooth discovery only ever sees the Xtender's MAC, so probes behind an
Xtender were invisible to the discovery flow.

The hub model fixes that end-to-end:

  - One config entry per Xtender.
  - The hub listens to the Xtender's own BLE adverts (which carry each
    shadowed probe's AE0B payload rebroadcast under the Xtender's MAC).
  - For every StickMac the hub sees, it maintains a ChildProbeState (temps,
    battery, color, model, RSSI, cook state).
  - A new StickMac triggers dynamic entity creation: sensor/number/button/
    binary_sensor platforms subscribe to a dispatcher signal and spawn a
    fresh entity set for the new child, with DeviceInfo pointing at a
    distinct child device that uses `via_device` to nest under the Xtender
    in HA's device registry.
  - Known StickMacs are persisted on the config entry so children
    re-materialize at startup even before the Xtender adverts again.
  - The hub also attempts a GATT session on the Xtender's MAC and parses
    any NUS notifications that arrive, routing to whichever child is
    currently being shadowed per the most recent advert. If the Xtender
    doesn't expose probe data over GATT (likely for the TC810EX, which the
    APK doesn't document), the hub silently falls back to advert-only.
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
    COLOR_CODE_TO_NAME,
    DOMAIN,
    MEATSTICK_ADVERT_SERVICE_UUID,
    NUS_SERVICE_UUID,
    NUS_TX_CHAR_UUID,
    SENSOR_A,
    SENSOR_AMBIENT,
    SENSOR_B,
    SENSOR_MAIN,
    SENSOR_S,
)
from .parser import decode_advertisement, decode_gatt_packet

_LOGGER = logging.getLogger(__name__)

# Dispatcher signal name parameterised by the hub's config_entry_id. Platform
# setups listen on this to add entity sets for newly-seen children without
# waiting for an entry reload.
SIGNAL_CHILD_ADDED = "meatstick_xtender_child_added_{entry_id}"

# Config entry data key: list of StickMacs the hub has ever seen, so
# children persist across HA restarts.
DATA_KNOWN_STICK_MACS = "known_stick_macs"


def _extract_stick_mac(local_name: Optional[str]) -> Optional[str]:
    """Pull the 4-hex-char StickMac from a probe/xtender-rebroadcast BLE name."""
    if not local_name or len(local_name) < 7:
        return None
    candidate = local_name[3:7]
    if all(c in "0123456789abcdefABCDEF" for c in candidate):
        return candidate.lower()
    return None


@dataclass
class ChildProbeState:
    """Per-StickMac state the hub maintains for one shadowed probe.

    Shaped to match the subset of MeatStickCoordinator attributes that the
    entity classes read: `temps`, `rssi`, `last_update`, `color_name`,
    `model`, `battery_pct`, `connected`, `cook_active`, `gatt_notifications`,
    `gatt_lag_seconds`. That lets the sensor entities use a single base
    class whether they're bound to a standalone probe coordinator or to a
    child state here.
    """

    stick_mac: str
    xtender_address: str
    # The 6-byte "virtual MAC" we use as the child's HA device identifier.
    # Not a real MAC -- synthesised as f0:51:6c:<xtender-tail>:<stick_mac[:2]>:<stick_mac[2:]>
    # so it's stable across restarts and visually related to the Xtender.
    child_identifier: str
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
    # Child is never "directly connected" -- data always arrives via the
    # Xtender. These fields exist so the standalone-probe entity code can
    # run against a child without special-casing.
    connected: bool = False
    cook_active: bool = False
    gatt_notifications: int = 0
    gatt_lag_seconds: Optional[int] = None
    cook_elapsed_seconds: Optional[int] = None
    _listeners: list[Callable[[], None]] = field(default_factory=list)

    # Equivalent of MeatStickCoordinator.address for entity unique_ids: a
    # stable string per child. We use "xtender_address:stick_mac" so it
    # can't collide with a standalone probe entry's address.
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
    """Hub coordinator for an Xtender/relay device.

    Owns a dict of ChildProbeState keyed by StickMac. Listens to the
    Xtender's adverts, updates children, and attempts GATT on the Xtender
    MAC as a best-effort stream path.
    """

    GATT_RETRY_SECONDS = 30.0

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
        # Last-shadowed StickMac from the most recent advert. GATT
        # notifications (if any arrive) route to this child since the
        # TC810EX only shadows one probe at a time.
        self.last_shadowed: Optional[str] = None

        # Diagnostics on the Xtender itself.
        self.rssi: Optional[int] = None
        self.last_update: Optional[float] = None
        self.xtender_sdk: Optional[int] = entry.data.get(CONF_XTENDER_SDK)
        self.forwarded: int = 0
        self.orphan: int = 0
        self.gatt_notifications: int = 0
        self.gatt_connected: bool = False
        self.gatt_last_attempt: Optional[float] = None
        self.gatt_last_error: Optional[str] = None

        self._advert_unregister: Optional[Callable[[], None]] = None
        self._listeners: list[Callable[[], None]] = []
        self._gatt_task: Optional[asyncio.Task] = None
        self._stopping = False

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
        # Materialise children for every StickMac we've ever seen, so
        # entities exist at startup even before the Xtender adverts again.
        known = list(self._entry.data.get(DATA_KNOWN_STICK_MACS, []))
        for stick_mac in known:
            self._get_or_create_child(stick_mac, announce=False)
        self._advert_unregister = async_register_callback(
            self.hass,
            self._handle_advertisement,
            BluetoothCallbackMatcher(address=self.address),
            BluetoothScanningMode.ACTIVE,
        )
        self._gatt_task = self.hass.async_create_task(self._gatt_loop())

    async def async_stop(self) -> None:
        self._stopping = True
        if self._advert_unregister is not None:
            self._advert_unregister()
            self._advert_unregister = None
        if self._gatt_task is not None:
            self._gatt_task.cancel()
            try:
                await self._gatt_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._gatt_task = None

    # ------------------------------------------------------------- children

    def _get_or_create_child(
        self, stick_mac: str, announce: bool = True
    ) -> ChildProbeState:
        stick_mac = stick_mac.lower()
        if stick_mac in self.children:
            return self.children[stick_mac]
        xtender_tail = self.address.replace(":", "")[-4:].lower()
        child_identifier = (
            f"{self.address}:probe:{stick_mac}"
        )
        child = ChildProbeState(
            stick_mac=stick_mac,
            xtender_address=self.address,
            child_identifier=child_identifier,
        )
        self.children[stick_mac] = child
        self._persist_known_stick_macs()
        if announce:
            _LOGGER.info(
                "Xtender %s discovered new child probe %s",
                self.address,
                stick_mac,
            )
            async_dispatcher_send(
                self.hass,
                SIGNAL_CHILD_ADDED.format(entry_id=self._entry.entry_id),
                stick_mac,
            )
        return child

    def _persist_known_stick_macs(self) -> None:
        current = list(self._entry.data.get(DATA_KNOWN_STICK_MACS, []))
        updated = sorted(set(current) | set(self.children.keys()))
        if updated == current:
            return
        new_data = dict(self._entry.data)
        new_data[DATA_KNOWN_STICK_MACS] = updated
        self.hass.config_entries.async_update_entry(self._entry, data=new_data)

    # ----------------------------------------------------- advert handling

    @callback
    def _handle_advertisement(
        self,
        service_info: BluetoothServiceInfoBleak,
        change: BluetoothChange,
    ) -> None:
        self.rssi = service_info.rssi
        payload = service_info.service_data.get(MEATSTICK_ADVERT_SERVICE_UUID)
        if not payload:
            return
        now = self.hass.loop.time()
        self.last_update = now
        stick_mac = _extract_stick_mac(service_info.name)
        reading = decode_advertisement(payload)
        if reading is None or stick_mac is None:
            self.orphan += 1
            self._notify()
            return
        child = self._get_or_create_child(stick_mac)
        child.rssi = service_info.rssi
        child.last_update = now
        if reading.color_name:
            child.color_name = reading.color_name
        child.model = reading.model
        # Battery: scale the 6-bit raw (0-63) to percent.
        if reading.battery_level is not None:
            child.battery_pct = int(round(reading.battery_level * 100 / 63))
        for k in (SENSOR_A, SENSOR_B, SENSOR_S, SENSOR_AMBIENT):
            v = reading.temps.get(k)
            if v is not None:
                child.temps[k] = v
        # SENSOR_MAIN: mirror A or fall back to B/S for the simple dashboard.
        main = (
            child.temps[SENSOR_A]
            or child.temps[SENSOR_B]
            or child.temps[SENSOR_S]
        )
        if main is not None:
            child.temps[SENSOR_MAIN] = main
        self.last_shadowed = stick_mac
        self.forwarded += 1
        child._notify()
        self._notify()

    # ------------------------------------------------------------- GATT loop

    async def _gatt_loop(self) -> None:
        """Best-effort GATT session on the Xtender MAC.

        We don't know for sure the TC810EX exposes probe data on NUS; the
        APK's charger-config screen is config/OTA-only, so there's a real
        chance this returns nothing useful. If we see any 20-byte TX
        notifications with the probe's record layout, we route them to the
        currently-shadowed child. On any failure we back off and retry;
        advert-only continues to drive child state regardless.
        """
        from bleak import BleakClient
        from bleak_retry_connector import establish_connection

        while not self._stopping:
            try:
                ble_device = async_ble_device_from_address(
                    self.hass, self.address, connectable=True
                )
                if ble_device is None:
                    await asyncio.sleep(self.GATT_RETRY_SECONDS)
                    continue
                self.gatt_last_attempt = time.time()
                client = await establish_connection(
                    BleakClient,
                    ble_device,
                    f"xtender-{self.address}",
                    max_attempts=2,
                )
                try:
                    # Check if NUS is advertised on this device at all.
                    services = client.services
                    has_nus = any(
                        str(s.uuid).lower() == NUS_SERVICE_UUID.lower()
                        for s in services
                    )
                    if not has_nus:
                        _LOGGER.info(
                            "Xtender %s has no NUS service; advert-only mode",
                            self.address,
                        )
                        self.gatt_last_error = "no_nus"
                        await asyncio.sleep(300)  # don't retry for a while
                        continue
                    self.gatt_connected = True
                    self.gatt_last_error = None
                    self._notify()
                    await client.start_notify(
                        NUS_TX_CHAR_UUID, self._on_notify
                    )
                    # Stay subscribed until disconnect or stop.
                    while not self._stopping and client.is_connected:
                        await asyncio.sleep(2.0)
                finally:
                    self.gatt_connected = False
                    try:
                        await client.disconnect()
                    except Exception:  # noqa: BLE001
                        pass
                    self._notify()
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001
                self.gatt_last_error = str(err)[:80]
                _LOGGER.debug(
                    "Xtender %s GATT loop error: %s", self.address, err
                )
                await asyncio.sleep(self.GATT_RETRY_SECONDS)

    def _on_notify(self, _char, data: bytes) -> None:
        reading = decode_gatt_packet(bytes(data))
        if reading is None:
            return
        if self.last_shadowed is None:
            return
        child = self.children.get(self.last_shadowed)
        if child is None:
            return
        for k, v in reading.temps.items():
            if v is not None:
                child.temps[k] = v
        # Mirror A into MAIN for the dashboard sensor.
        a = child.temps.get(SENSOR_A)
        if a is not None:
            child.temps[SENSOR_MAIN] = a
        self.gatt_notifications += 1
        child.gatt_notifications += 1
        child.last_update = self.hass.loop.time()
        child._notify()
        self._notify()
