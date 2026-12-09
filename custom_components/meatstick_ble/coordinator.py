"""GATT coordinator for a MeatStick probe.

Holds a persistent BLE connection, replays the handshake, subscribes to the
Nordic UART TX characteristic, and fans decoded readings out to the sensor
entities. Also seeds the advert-derived main-probe temperature so the entity
has a value before the first GATT packet arrives (or if GATT fails).

Pattern follows the MEATER BLE HACS integration (Emkraan/homeassistant-meater),
which uses bleak_retry_connector + establish_connection for robust reconnect.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable, Optional

from bleak import BleakClient
from bleak.backends.device import BLEDevice
from bleak_retry_connector import close_stale_connections, establish_connection

from homeassistant.components.bluetooth import (
    BluetoothServiceInfoBleak,
    async_ble_device_from_address,
    async_register_callback,
    BluetoothCallbackMatcher,
    BluetoothScanningMode,
    BluetoothChange,
)
from homeassistant.core import HomeAssistant, callback

from .const import (
    ALL_SENSORS,
    COOK_AMBIENT_MAX_DEFAULT,
    COOK_AMBIENT_MIN_DEFAULT,
    COOK_EARLY_WARNING_DEFAULT,
    COOK_TARGET_INTERNAL_DEFAULT,
    CTRL_SUBTYPE_READY,
    CTRL_SUBTYPE_SYNC_DONE,
    CTRL_SUBTYPES_REQUEST_MORE,
    GATT_STALE_SECONDS,
    HANDSHAKE_CMD_2,
    MEATSTICK_ADVERT_SERVICE_UUID,
    NUS_RX_CHAR_UUID,
    NUS_TX_CHAR_UUID,
    POLL_AFTER_SYNC_DONE_SECONDS,
    PROBE_COUNTER_HZ,
    RECONNECT_INTERVAL_SECONDS,
    STALE_ADVERT_SECONDS,
    STREAMING_LAG_THRESHOLD,
    STREAMING_POLL_INTERVAL_SECONDS,
    RESYNC_DISCONNECT_SECONDS,
    SENSOR_A,
    SENSOR_MAIN,
    SERVICES_DISCOVERED_DELAY_SECONDS,
)
from .parser import (
    GattReading,
    decode_advertisement,
    decode_gatt_packet,
    is_control_frame,
)

_LOGGER = logging.getLogger(__name__)

UpdateListener = Callable[[], None]


class MeatStickCoordinator:
    """Owns the GATT connection + fan-out to entities for one probe."""

    def __init__(self, hass: HomeAssistant, address: str, entry=None) -> None:
        self.hass = hass
        self.address = address
        # Config entry handle, used for on-the-fly reclassification when a
        # misclassified Xtender gets its first live advert. Optional (None
        # keeps constructor backward-compatible for tests and callers that
        # do not want reclassification).
        self._entry = entry
        # Tracks whether we have already run the first-advert reclassification
        # check; one-shot.
        self._classified_on_first_advert: bool = False
        # Latches True the first time a GATT packet delivers a real Internal S
        # reading. Used to decide whether the advert handler should synthesize
        # S from B (for 3-sensor probes without a physical S) or leave the
        # already-populated GATT value alone.
        self._gatt_has_delivered_s: bool = False
        self._client: Optional[BleakClient] = None
        self._run_task: Optional[asyncio.Task] = None
        self._stopping = asyncio.Event()
        self._listeners: list[UpdateListener] = []
        self._advert_unregister: Optional[Callable[[], None]] = None

        # Current snapshot. Entities read from here on every update.
        self.temps: dict[str, Optional[float]] = {s: None for s in ALL_SENSORS}
        self.temps[SENSOR_MAIN] = None
        self.status: Optional[int] = None
        self.rssi: Optional[int] = None
        self.connected: bool = False
        self.last_update: Optional[float] = None
        # Metadata from advert bytes 11-12. battery_pct is scaled from the
        # raw 6-bit level (0-63) to 0-100 % for display.
        self.model: Optional[int] = None
        self.color_code: Optional[int] = None
        self.color_name: Optional[str] = None
        self.battery_pct: Optional[int] = None
        # Last time we saw a valid advertisement from this probe. Used to
        # gate GATT connect attempts -- no point hammering the proxy with
        # connects for a probe that hasn't broadcast in minutes.
        self.last_advert_time: Optional[float] = None
        # Diagnostic: count of real 20-byte data packets decoded this session.
        # Does NOT include the 5-byte "nothing to sync" heartbeats.
        self.gatt_notifications: int = 0
        # Newest 18-bit probe timestamp seen per sensor. Records older than
        # this (minus GATT_STALE_SECONDS) are dropped so the UI doesn't
        # sweep through the probe's history buffer during a drain.
        self._newest_ts: dict[str, int] = {}
        # Highest probe-side counter observed, from either data packets
        # (via GattReading.max_ts) or heartbeat packets (3fff00XXXX). Used
        # to compute "GATT lag" -- how far behind the probe's live clock
        # we are when applying samples.
        self._probe_counter: int = 0
        self._last_applied_ts: int = 0
        # Resync machinery. The probe advances its "last sent" pointer when
        # the GATT connection closes; without a disconnect, repeated CMD_2
        # polls return the same batch forever. So on ack=08 ("sync done")
        # with no new data since the previous ack=08, we voluntarily
        # disconnect and let the reconnect loop pick up the next session.
        # This mirrors the official app's connect/sync/disconnect pattern.
        self._last_ack08_ts: int = -1
        self._voluntary_disconnect = asyncio.Event()
        # Set by _on_disconnect so the asyncio.wait in _connect_and_stream
        # wakes up when the peripheral drops us (vs. just _stopping /
        # _voluntary_disconnect). Without this the loop stalls indefinitely
        # on a probe-initiated disconnect mid-streaming session.
        self._unexpected_disconnect = asyncio.Event()

        # Cook state. Entirely synthetic -- the probe has no on-device cook
        # concept; the official app manages all of this client-side and
        # pushes alerts via a WiFi extender. See ActivityNewMs.java in the
        # decompiled APK. We store these here so the number/switch/
        # binary_sensor platforms share one state.
        self.target_internal: float = COOK_TARGET_INTERNAL_DEFAULT
        self.early_warning_offset: float = COOK_EARLY_WARNING_DEFAULT
        self.ambient_min: float = COOK_AMBIENT_MIN_DEFAULT
        self.ambient_max: float = COOK_AMBIENT_MAX_DEFAULT
        self.cook_active: bool = False
        self.cook_start_time: Optional[float] = None  # unix seconds

        # GATT gating. When cook_active is False we stay beacon-only: we
        # don't try to open a GATT connection at all, we just listen to
        # advertisements. This saves BLE proxy slots when idle and matches
        # the "only stream when I say so" UX. The event is set by
        # set_cook_active(True) and cleared by set_cook_active(False).
        self._gatt_enabled = asyncio.Event()

    # ---------- Cook-state setters (used by number/switch platforms) ----------

    def set_target_internal(self, value: float) -> None:
        self.target_internal = float(value)
        self._notify()

    def set_early_warning_offset(self, value: float) -> None:
        self.early_warning_offset = float(value)
        self._notify()

    def set_ambient_min(self, value: float) -> None:
        # Keep the min <= max invariant without being annoying -- just clamp.
        if value > self.ambient_max:
            self.ambient_max = float(value)
        self.ambient_min = float(value)
        self._notify()

    def set_ambient_max(self, value: float) -> None:
        if value < self.ambient_min:
            self.ambient_min = float(value)
        self.ambient_max = float(value)
        self._notify()

    def set_cook_active(self, active: bool, *, start_time: Optional[float] = None) -> None:
        """Toggle the cook state.

        Turning on records a wall-clock start timestamp (callers can pass one
        when restoring from HA's state cache after a restart; this keeps the
        elapsed timer running across HA reboots mid-cook) and opens the GATT
        connection for high-rate sync. Turning off clears the timer and
        voluntarily disconnects GATT so we drop back to beacon-only mode.
        """
        import time
        if active and not self.cook_active:
            self.cook_start_time = (
                start_time if start_time is not None else time.time()
            )
        elif not active and self.cook_active:
            self.cook_start_time = None
        self.cook_active = active
        # Gate GATT on cook state. Setting the event wakes _run() out of its
        # wait so it starts a connect attempt immediately; clearing it tells
        # the active session (if any) to end so the loop goes back to waiting.
        if active:
            self._gatt_enabled.set()
        else:
            self._gatt_enabled.clear()
            # Tell the current connect/stream cycle to tear down.
            self._voluntary_disconnect.set()
            # Clear any dangling live-GATT state so the Beacon-only status
            # sticks instead of implying we're still streaming.
            self.connected = False
            self._newest_ts.clear()
            self._last_applied_ts = 0
            self._probe_counter = 0
            self._last_ack08_ts = -1
        self._notify()

    @property
    def cook_elapsed_seconds(self) -> Optional[int]:
        """How long the current cook has been running, or None if idle."""
        if not self.cook_active or self.cook_start_time is None:
            return None
        import time
        return max(0, int(time.time() - self.cook_start_time))

    # ---------- Public API used by __init__/platform code ----------

    def add_listener(self, cb: UpdateListener) -> Callable[[], None]:
        """Register an entity to be notified on every data update."""
        self._listeners.append(cb)

        def _remove() -> None:
            if cb in self._listeners:
                self._listeners.remove(cb)

        return _remove

    async def async_start(self) -> None:
        """Begin advert watch + the persistent GATT task.

        We watch in ACTIVE mode so we also get scan-response adverts if the
        probe sends any; the host's existing passive scanner will still feed
        us primary advertisements.
        """
        self._advert_unregister = async_register_callback(
            self.hass,
            self._handle_advertisement,
            BluetoothCallbackMatcher(address=self.address),
            BluetoothScanningMode.ACTIVE,
        )
        self._run_task = self.hass.loop.create_task(self._run())

    async def async_stop(self) -> None:
        """Tear down the GATT connection and the advert callback."""
        self._stopping.set()
        if self._advert_unregister is not None:
            self._advert_unregister()
            self._advert_unregister = None
        if self._run_task is not None:
            self._run_task.cancel()
            try:
                await self._run_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        if self._client is not None and self._client.is_connected:
            try:
                await self._client.disconnect()
            except Exception:  # noqa: BLE001
                pass

    # ---------- Advert path (always-on, cheap) ----------

    @callback
    def _handle_advertisement(
        self,
        service_info: BluetoothServiceInfoBleak,
        change: BluetoothChange,
    ) -> None:
        """Decode AE0B service data and update ALL sensors.

        The AE0B payload broadcasts all 5 sensor temps bit-packed into
        bytes 2-8, so one advert gives us A, B, S, and Ambient without
        needing a GATT connection. This is why Internal S lights up in
        the official app even without a connect-and-sync session: it's
        in every passive beacon the probe emits.
        """
        self.rssi = service_info.rssi
        payload = service_info.service_data.get(MEATSTICK_ADVERT_SERVICE_UUID)
        if not payload:
            return
        # First-advert sanity check: if this device is actually an Xtender
        # that was misclassified as a probe (startup migration missed it
        # because HA had no fresh cached advert at the time), reclassify
        # now and let HA reload us. We return early so we don't apply
        # probe-style decoding to Xtender bytes.
        if not self._classified_on_first_advert and self._entry is not None:
            self._classified_on_first_advert = True
            if self.classify_on_first_advert(service_info, self._entry):
                return
        # Raw advert hex for empirical bit-layout reverse-engineering. This
        # lets us catch any model- or color-specific layout differences that
        # the APK's canonical PMSeriesA layout doesn't cover (e.g. Internal
        # S's bit position on the MeatStick 4 series).
        _LOGGER.debug(
            "MeatStick %s advert payload: %s",
            self.address,
            payload.hex(),
        )
        reading = decode_advertisement(payload)
        if reading is None:
            return
        # Fold in the per-sensor temps from the advert. The GATT path will
        # still overwrite these with higher-precision values when a sync
        # session is pulling data; the advert path keeps them fresh in
        # between.
        #
        # SENSOR_S is intentionally skipped on the AE0B advert path: verified
        # against real captures 2026-11-05 that byte 6 is a fixed 0xf1 padding
        # on the MeatStick 4 series, so the APK's `temp_s_index = ((bytes[6..7])
        # >> 2) & 0x3FF` extraction (from PMSeriesA, a different probe
        # generation) decodes garbage on these probes -- a near-constant
        # ~54-59F sentinel. The MeatStick 4 family has only A + B + Ambient
        # as physical internal sensors; the "S" line shown in the official
        # app is synthesized from B (empirically confirmed across two
        # screenshots: when B=85 app S=84, when B=90 app S=89 -- S = B - 1F
        # consistently, which is just B rounded differently). We mirror that
        # here so Internal S has a displayed value during adverts-only
        # operation. The GATT path (if it ever establishes) will overwrite
        # this with the real sensor reading via _on_notify -> temps[SENSOR_S].
        from .const import SENSOR_S as _SENSOR_S, SENSOR_B as _SENSOR_B
        if reading.temps:
            for key, value in reading.temps.items():
                if key == _SENSOR_S:
                    continue
                if value is not None:
                    self.temps[key] = value
        # Synthesize S = B when GATT hasn't yet delivered a real S value.
        # Used by 3-sensor probes (MeatStick 4 family) where there is no
        # physical S. We only overwrite if GATT hasn't already populated S;
        # the _handle_advertisement path runs after _on_notify's writes, so
        # we keep track with a one-shot flag set in _on_notify.
        if not self._gatt_has_delivered_s:
            b_value = self.temps.get(_SENSOR_B)
            if b_value is not None:
                self.temps[_SENSOR_S] = b_value
        # Main-probe entity (back-compat): the "single" probe temp. Prefer
        # the per-sensor Internal A if the advert carried it; fall back to
        # the legacy temp_f field.
        main = (reading.temps or {}).get(SENSOR_A) if reading.temps else None
        self.temps[SENSOR_MAIN] = main if main is not None else reading.temp_f
        # Metadata: scale the 6-bit battery level to 0-100 %.
        self.model = reading.model
        self.color_code = reading.color_code
        self.color_name = reading.color_name
        self.battery_pct = round((reading.battery_level / 63.0) * 100.0) if reading.battery_level else 0
        now = self.hass.loop.time()
        self.last_update = now
        self.last_advert_time = now
        self._notify()

    @callback
    def classify_on_first_advert(
        self,
        service_info: BluetoothServiceInfoBleak,
        entry_ref,
    ) -> bool:
        """Check if this device is actually an Xtender masquerading as a probe.

        The startup migration in __init__ only runs if HA has a recent cached
        advert for the MAC. When the Xtender has been quiet (which happens
        constantly -- it mirrors whichever probe is active, and goes idle
        between cooks), the migration misses it and the entry stays probed.
        This is called from the first advert handler to catch that case:
        re-classify now that we have a live advert, and if the role is
        wrong, update the config entry so the next reload picks up the
        correct platforms.

        Returns True if the entry was found to need reclassification and
        was updated; the caller should then trigger a reload. Returns False
        if the classification confirmed the current role (or classification
        was inconclusive).
        """
        try:
            from .const import (
                CONF_ROLE,
                CONF_STICK_MAC,
                CONF_XTENDER_SDK,
                ROLE_PROBE,
                ROLE_XTENDER,
            )
            from .device_classifier import DeviceRole, classify as classify_device
        except Exception:  # noqa: BLE001
            return False
        ident = classify_device(service_info)
        current_role = entry_ref.data.get(CONF_ROLE, ROLE_PROBE)
        if ident.role == DeviceRole.XTENDER and current_role != ROLE_XTENDER:
            _LOGGER.warning(
                "MeatStick %s reclassifying from probe to Xtender on first advert; "
                "reload will apply new role",
                self.address,
            )
            new_data = dict(entry_ref.data)
            new_data[CONF_ROLE] = ROLE_XTENDER
            if ident.stick_mac:
                new_data[CONF_STICK_MAC] = ident.stick_mac
            if ident.xtender_sdk is not None:
                new_data[CONF_XTENDER_SDK] = ident.xtender_sdk
            self.hass.config_entries.async_update_entry(entry_ref, data=new_data)
            self.hass.async_create_task(
                self.hass.config_entries.async_reload(entry_ref.entry_id)
            )
            return True
        return False

    @callback
    def apply_relayed_advert(
        self,
        service_info: BluetoothServiceInfoBleak,
    ) -> None:
        """Apply advert data that an Xtender coordinator relayed to us.

        Called from XtenderCoordinator._handle_advertisement when the
        Xtender's rebroadcast payload is for this probe's StickMac. Reuses
        the normal advert decoder path but keeps RSSI from the Xtender's
        receive event (which is almost always a stronger signal than the
        probe's own direct advert, since that's the whole point of an
        Xtender -- better line of sight to the proxy).

        Note: when both the probe's own direct advert AND an Xtender's
        rebroadcast of it arrive within milliseconds, whichever lands
        later simply overwrites the same cached values. Order-independent;
        no duplicate-apply logic needed.
        """
        self._handle_advertisement(service_info, None)  # type: ignore[arg-type]

    # ---------- GATT path (rich per-sensor data when a client is connected) ----------

    async def _run(self) -> None:
        """Connect-and-stream loop, gated on cook_active.

        We don't try to open a GATT connection unless cook_active is True.
        When cook_active is False we stay beacon-only: the advert path
        continues to update all 5 sensor temps from passive scanning,
        we just don't hold a GATT slot on the proxy. This matches the
        "only stream when I say so" UX and the official app's
        connect-sync-disconnect rhythm (now gated at a higher level).

        BLE connection attempts to peripherals that drift in and out of
        advertising can fail repeatedly; back off aggressively so we don't
        hog proxy connection slots or trigger scanner throttling.
        """
        backoff = RECONNECT_INTERVAL_SECONDS
        while not self._stopping.is_set():
            # Beacon-only wait: block here until the user turns Cook active on
            # (or until stop is requested). Don't burn through connect
            # attempts while idle.
            if not self._gatt_enabled.is_set():
                _LOGGER.debug(
                    "MeatStick %s: cook inactive, holding beacon-only mode",
                    self.address,
                )
                waiters = [
                    self.hass.loop.create_task(self._gatt_enabled.wait()),
                    self.hass.loop.create_task(self._stopping.wait()),
                ]
                done, pending = await asyncio.wait(
                    waiters, return_when=asyncio.FIRST_COMPLETED
                )
                for t in pending:
                    t.cancel()
                if self._stopping.is_set():
                    return
                # Fresh cycle starting -- reset the voluntary flag the cook-
                # off path set, so the first new session isn't torn down
                # on arrival.
                self._voluntary_disconnect.clear()
                backoff = RECONNECT_INTERVAL_SECONDS
            attempted = False
            voluntary = False
            notifications_before = self.gatt_notifications
            try:
                attempted = await self._connect_and_stream()
                voluntary = self._voluntary_disconnect.is_set()
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("GATT session for %s ended: %s", self.address, err)
                attempted = True
            self.connected = False
            self._notify()
            if self._stopping.is_set():
                return
            productive = self.gatt_notifications > notifications_before
            # Backoff policy:
            # - Voluntary (ack=08 stale, backlog drain): reconnect in 1s.
            # - Productive (we got data before the drop): short backoff;
            #   the probe is clearly reachable, don't punish the next
            #   attempt for prior failures.
            # - Failed connect (no data): exponential backoff up to 5 min.
            # - Not attempted (unreachable): base interval.
            if voluntary:
                backoff = 1
            elif productive:
                backoff = RECONNECT_INTERVAL_SECONDS
            elif attempted:
                backoff = min(backoff * 2, 300)
            else:
                backoff = RECONNECT_INTERVAL_SECONDS
            try:
                await asyncio.wait_for(self._stopping.wait(), timeout=backoff)
                return
            except asyncio.TimeoutError:
                pass

    @property
    def reachable(self) -> bool:
        """True iff the proxy has heard an advertisement from this probe recently.

        BLE is noisy -- probes drop in and out of range, especially inside
        smokers (metal enclosure attenuates signal). If we haven't seen an
        advert in STALE_ADVERT_SECONDS seconds, connect attempts will
        certainly fail and just waste proxy connection slots and log noise.

        Also blocks GATT until the first-advert classification has run on
        entries with an entry handle: this protects an Xtender misclassified
        as a probe from burning proxy connection slots in a tight loop
        while waiting for the reclassification reload to fire.
        """
        if self._entry is not None and not self._classified_on_first_advert:
            return False
        if self.last_advert_time is None:
            return False
        return (self.hass.loop.time() - self.last_advert_time) < STALE_ADVERT_SECONDS

    async def _connect_and_stream(self) -> bool:
        """Try one full connect/handshake/stream cycle.

        Returns True if we actually attempted to connect (even if it failed),
        False if there was nothing to connect to right now (so we don't apply
        connection-failure backoff).
        """
        if not self.reachable:
            # Probe hasn't been heard by the proxy recently. No point trying
            # to connect -- it'll just time out after 20s and spam logs.
            # Wait for an advert to arrive before attempting again.
            _LOGGER.debug(
                "MeatStick %s not reachable (no advert in %ds); skipping connect",
                self.address,
                STALE_ADVERT_SECONDS,
            )
            return False
        ble_device = async_ble_device_from_address(
            self.hass, self.address, connectable=True
        )
        if ble_device is None:
            _LOGGER.debug("No connectable BLE device for %s yet", self.address)
            return False
        await close_stale_connections(ble_device)

        _LOGGER.debug("Connecting to MeatStick %s", self.address)
        self._unexpected_disconnect.clear()
        self._client = await establish_connection(
            BleakClient,
            ble_device,
            name=f"meatstick-{self.address}",
            disconnected_callback=self._on_disconnect,
            max_attempts=3,
        )
        try:
            self.connected = True
            self._voluntary_disconnect.clear()
            # Reset the ack=08 tracking for this new session so the first
            # "nothing new" ack doesn't immediately trigger a reconnect.
            self._last_ack08_ts = -1
            self._notify()

            await self._client.start_notify(NUS_TX_CHAR_UUID, self._on_notify)

            # Match the official app's startup: wait after services are
            # discovered, then send CMD_2 only. The official app never sends
            # CMD_1 (there is no 46 B8 68 00 ... write in FirstActivity.java);
            # it only ever writes 46 B8 68 01 00 00 BA to request data.
            await asyncio.sleep(SERVICES_DISCOVERED_DELAY_SECONDS)
            await self._client.write_gatt_char(
                NUS_RX_CHAR_UUID, HANDSHAKE_CMD_2, response=False
            )

            # Hold until stopping, a voluntary ack=08-stale disconnect, OR
            # a probe-initiated disconnect (peripheral dropped us). Without
            # the unexpected-disconnect waiter, this hangs forever when the
            # probe drops mid-streaming session and nothing in our code
            # ever sets voluntary_disconnect.
            waiters = [
                self.hass.loop.create_task(self._stopping.wait()),
                self.hass.loop.create_task(self._voluntary_disconnect.wait()),
                self.hass.loop.create_task(self._unexpected_disconnect.wait()),
            ]
            done, pending = await asyncio.wait(
                waiters, return_when=asyncio.FIRST_COMPLETED
            )
            for t in pending:
                t.cancel()
        finally:
            if self._client is not None and self._client.is_connected:
                try:
                    await self._client.stop_notify(NUS_TX_CHAR_UUID)
                except Exception:  # noqa: BLE001
                    pass
                try:
                    await self._client.disconnect()
                except Exception:  # noqa: BLE001
                    pass
        return True

    def _on_disconnect(self, _client: BleakClient) -> None:
        _LOGGER.debug("MeatStick %s disconnected", self.address)
        self.connected = False
        # Wake _connect_and_stream so it can return and let _run reconnect
        # on the normal backoff. Without this a probe-initiated drop leaves
        # the asyncio.wait hung indefinitely.
        self._unexpected_disconnect.set()
        self._notify()

    async def _resync_disconnect(self) -> None:
        """End the current sync session so the reconnect loop can start fresh.

        The probe commits its "last sent" pointer on disconnect; without
        this, repeated CMD_2 polls return the same batch forever. We wait
        a short delay (matching the official app's 1500ms post-ack=08
        disconnect) before setting the voluntary-disconnect flag.
        """
        try:
            await asyncio.sleep(RESYNC_DISCONNECT_SECONDS)
        except asyncio.CancelledError:
            return
        if self._stopping.is_set():
            return
        self._voluntary_disconnect.set()

    async def _request_next_batch(self, delay: float = 0.0) -> None:
        """Re-send CMD_2 to pull another batch from the probe.

        A nonzero delay is used after ack=08 (sync-done) so we poll rather
        than busy-loop. ack=09 fires immediately for responsive streaming.
        """
        if delay:
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                return
        client = self._client
        if client is None or not client.is_connected or self._stopping.is_set():
            return
        try:
            await client.write_gatt_char(
                NUS_RX_CHAR_UUID, HANDSHAKE_CMD_2, response=False
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug(
                "MeatStick %s poll write failed: %s", self.address, err
            )

    @callback
    def _on_notify(self, _char, data: bytearray) -> None:
        """Handle a TX notification. Control-frame acks drive the keep-alive loop."""
        buf = bytes(data)
        if is_control_frame(buf):
            _LOGGER.debug("MeatStick %s control ack: %s", self.address, buf.hex())
            if len(buf) < 4:
                return
            subtype = buf[3]
            if subtype == CTRL_SUBTYPE_READY:
                # ack=09: probe is ready, send the next CMD_2 immediately.
                # Matches FirstActivity.java line 1245-1247.
                self.hass.loop.create_task(self._request_next_batch(0.0))
                return
            if subtype == CTRL_SUBTYPE_SYNC_DONE:
                # ack=08: "sync done, nothing more right now." Behavior
                # depends on whether we're backlog-draining or steady-
                # streaming at real-time:
                #
                # 1. Stale ack=08 AND lag > STREAMING_LAG_THRESHOLD ->
                #    backlog mode. The probe has drained one batch but
                #    is still behind. Voluntary disconnect lets it commit
                #    its "last sent" pointer so the next session starts
                #    where this one left off (mirrors the official app's
                #    1500ms post-ack=08 disconnect).
                # 2. Stale ack=08 AND lag <= threshold -> streaming mode.
                #    We're caught up; there's nothing to commit. Tearing
                #    the connection down just to reconnect in 1.5s is
                #    pure churn, and v0.3.11 field testing showed that
                #    doing it every ~10s for an entire cook exhausts the
                #    ESP32 proxy's BLE stack (GATT_ERROR, auth=8 errors
                #    mid-cook). Instead, stay connected and poll CMD_2
                #    again after a short wait -- new samples arrive as
                #    the probe generates them.
                # 3. New data since last ack=08 -> poll immediately for
                #    the next batch. Never force-disconnect on lag alone
                #    during an active drain.
                current = self._last_applied_ts
                lag = self.gatt_lag_seconds or 0
                stale = self._last_ack08_ts == current
                if stale and lag > STREAMING_LAG_THRESHOLD:
                    _LOGGER.debug(
                        "MeatStick %s ack=08 stale (lag=%ds); "
                        "disconnecting to commit pointer",
                        self.address,
                        lag,
                    )
                    self.hass.loop.create_task(self._resync_disconnect())
                elif stale:
                    # Caught up to real-time; stay connected.
                    self.hass.loop.create_task(
                        self._request_next_batch(STREAMING_POLL_INTERVAL_SECONDS)
                    )
                else:
                    self._last_ack08_ts = current
                    self.hass.loop.create_task(
                        self._request_next_batch(POLL_AFTER_SYNC_DONE_SECONDS)
                    )
                return
            return
        # Heartbeat packet: 3fff00XXXX where XXXX is the probe's live 16-bit
        # sample counter. Not a data packet; use it only to track the probe's
        # "now" so we can compute GATT lag. Do NOT bump gatt_notifications.
        if len(buf) == 5 and buf[0] == 0x3F and buf[1] == 0xFF:
            counter = (buf[3] << 8) | buf[4]
            if counter > self._probe_counter:
                self._probe_counter = counter
            _LOGGER.debug(
                "MeatStick %s heartbeat counter=%d", self.address, counter
            )
            self.last_update = self.hass.loop.time()
            self._notify()
            return
        reading = decode_gatt_packet(buf)
        if reading is None:
            _LOGGER.debug(
                "MeatStick %s data notify (undecoded) len=%d: %s",
                self.address,
                len(buf),
                buf.hex(),
            )
            self.last_update = self.hass.loop.time()
            self._notify()
            return
        # Real 20-byte data packet. Count it, log it, and apply only the
        # per-sensor values whose timestamps are at least as new as what
        # we've already shown (plus GATT_STALE_SECONDS slop). This prevents
        # the UI from sweeping through old history-buffer samples when the
        # probe drains minutes of logged data at once.
        self.gatt_notifications += 1
        stale_floor = max(0, self._last_applied_ts - int(GATT_STALE_SECONDS * PROBE_COUNTER_HZ))
        applied: list[str] = []
        for key, value in reading.temps.items():
            if value is None:
                continue
            ts = reading.ts_per_sensor.get(key, 0)
            prev = self._newest_ts.get(key, 0)
            if ts < prev:
                continue  # record older than one we've already applied
            if ts < stale_floor:
                continue  # record is from deep history; let the drain catch up
            self._newest_ts[key] = ts
            self.temps[key] = value
            # Latch that GATT has delivered a real Internal S so the advert
            # handler stops synthesizing S from B. Probes with a physical S
            # sensor will populate this; 3-sensor probes never will and the
            # advert synthesis path keeps providing the app-matching value.
            from .const import SENSOR_S as _SENSOR_S_LATCH
            if key == _SENSOR_S_LATCH:
                self._gatt_has_delivered_s = True
            applied.append(f"{key}={value:.1f}F@{ts}")
        if reading.max_ts > self._last_applied_ts:
            self._last_applied_ts = reading.max_ts
        if reading.max_ts > self._probe_counter:
            self._probe_counter = reading.max_ts
        # Mirror Internal A -> Probe temperature while GATT is streaming.
        # The advertisement stops arriving during an active connection, so
        # the main entity would otherwise be stuck at the pre-connect value.
        if self.temps.get(SENSOR_A) is not None:
            self.temps[SENSOR_MAIN] = self.temps[SENSOR_A]
        self.status = reading.status
        self.last_update = self.hass.loop.time()
        if applied:
            _LOGGER.debug(
                "MeatStick %s data packet applied: %s (lag=%ds)",
                self.address,
                ", ".join(applied),
                self.gatt_lag_seconds or 0,
            )
        self._notify()

    @property
    def gatt_lag_seconds(self) -> Optional[int]:
        """Seconds between the probe's live clock and the newest sample we've shown.

        Positive = we're behind real-time (draining history). Zero = caught up.
        None = no data yet.
        """
        if self._probe_counter == 0 or self._last_applied_ts == 0:
            return None
        delta = self._probe_counter - self._last_applied_ts
        if delta < 0:
            return 0
        return int(delta / PROBE_COUNTER_HZ)

    # ---------- Fan-out ----------

    @callback
    def _notify(self) -> None:
        for cb in list(self._listeners):
            try:
                cb()
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Listener for %s raised", self.address)
