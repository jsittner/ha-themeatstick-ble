"""Sensor entities for a MeatStick probe.

Five entities per probe:
  - Probe Temperature    (from advertisement; always on, no connection needed)
  - Internal A           (from GATT; needs active connection)
  - Internal B           (from GATT; needs active connection)
  - Internal S           (from GATT; needs active connection)
  - Ambient              (from GATT; needs active connection)
"""
from __future__ import annotations

from dataclasses import dataclass

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, UnitOfTemperature
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH, DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from homeassistant.const import PERCENTAGE, UnitOfTime

from .const import (
    DOMAIN,
    SENSOR_A,
    SENSOR_AMBIENT,
    SENSOR_B,
    SENSOR_COOK_ELAPSED,
    SENSOR_MAIN,
    SENSOR_S,
)
from .coordinator import MeatStickCoordinator
from .entity_helpers import _device_model


@dataclass(frozen=True)
class MeatStickSensorDescription(SensorEntityDescription):
    """Description + which temps[] key to read."""

    temps_key: str = ""


SENSOR_DESCRIPTIONS: tuple[MeatStickSensorDescription, ...] = (
    MeatStickSensorDescription(
        key=SENSOR_MAIN,
        temps_key=SENSOR_MAIN,
        translation_key="probe",
        name="Probe temperature",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.FAHRENHEIT,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    MeatStickSensorDescription(
        key=SENSOR_A,
        temps_key=SENSOR_A,
        translation_key="probe_a",
        name="Internal A",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.FAHRENHEIT,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    MeatStickSensorDescription(
        key=SENSOR_B,
        temps_key=SENSOR_B,
        translation_key="probe_b",
        name="Internal B",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.FAHRENHEIT,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    MeatStickSensorDescription(
        key=SENSOR_S,
        temps_key=SENSOR_S,
        translation_key="probe_s",
        name="Internal S",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.FAHRENHEIT,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    MeatStickSensorDescription(
        key=SENSOR_AMBIENT,
        temps_key=SENSOR_AMBIENT,
        translation_key="ambient",
        name="Ambient",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.FAHRENHEIT,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
)

STATUS_SENSOR = MeatStickSensorDescription(
    key="status",
    temps_key="",
    translation_key="status",
    name="Session status",
    entity_category=EntityCategory.DIAGNOSTIC,
)

RSSI_SENSOR = MeatStickSensorDescription(
    key="rssi",
    temps_key="",
    translation_key="rssi",
    name="Signal strength",
    entity_category=EntityCategory.DIAGNOSTIC,
    device_class=SensorDeviceClass.SIGNAL_STRENGTH,
    native_unit_of_measurement="dBm",
    state_class=SensorStateClass.MEASUREMENT,
)

GATT_COUNTER_SENSOR = MeatStickSensorDescription(
    key="gatt_notifications",
    temps_key="",
    translation_key="gatt_notifications",
    name="GATT samples received",
    entity_category=EntityCategory.DIAGNOSTIC,
    state_class=SensorStateClass.TOTAL_INCREASING,
)

GATT_LAG_SENSOR = MeatStickSensorDescription(
    key="gatt_lag",
    temps_key="",
    translation_key="gatt_lag",
    name="GATT lag",
    entity_category=EntityCategory.DIAGNOSTIC,
    native_unit_of_measurement="s",
    state_class=SensorStateClass.MEASUREMENT,
    suggested_display_precision=0,
)

BATTERY_SENSOR = MeatStickSensorDescription(
    key="battery",
    temps_key="",
    translation_key="battery",
    name="Battery",
    entity_category=EntityCategory.DIAGNOSTIC,
    device_class=SensorDeviceClass.BATTERY,
    native_unit_of_measurement=PERCENTAGE,
    state_class=SensorStateClass.MEASUREMENT,
)

COLOR_SENSOR = MeatStickSensorDescription(
    key="color",
    temps_key="",
    translation_key="color",
    name="Color",
    entity_category=EntityCategory.DIAGNOSTIC,
)

MODEL_SENSOR = MeatStickSensorDescription(
    key="model_num",
    temps_key="",
    translation_key="model_num",
    name="Model number",
    entity_category=EntityCategory.DIAGNOSTIC,
)

COOK_ELAPSED_SENSOR = MeatStickSensorDescription(
    key=SENSOR_COOK_ELAPSED,
    temps_key="",
    translation_key=SENSOR_COOK_ELAPSED,
    name="Cook elapsed",
    native_unit_of_measurement=UnitOfTime.SECONDS,
    state_class=SensorStateClass.MEASUREMENT,
    device_class=SensorDeviceClass.DURATION,
    suggested_display_precision=0,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up MeatStick sensors from a config entry.

    Dispatches on CONF_ROLE: probe entries get the full temp + cook-state
    sensor set; Xtender entries get a small diagnostics-only set.
    """
    from .const import CONF_ROLE, ROLE_XTENDER

    if entry.data.get(CONF_ROLE) == ROLE_XTENDER:
        from .xtender_sensor import async_setup_xtender_entities

        await async_setup_xtender_entities(hass, entry, async_add_entities)
        return

    coordinator: MeatStickCoordinator = hass.data[DOMAIN][entry.entry_id]

    entities: list[Entity] = [
        MeatStickTempSensor(coordinator, entry, desc) for desc in SENSOR_DESCRIPTIONS
    ]
    entities.append(MeatStickStatusSensor(coordinator, entry, STATUS_SENSOR))
    entities.append(MeatStickRssiSensor(coordinator, entry, RSSI_SENSOR))
    entities.append(MeatStickGattCounterSensor(coordinator, entry, GATT_COUNTER_SENSOR))
    entities.append(MeatStickGattLagSensor(coordinator, entry, GATT_LAG_SENSOR))
    entities.append(MeatStickCookElapsedSensor(coordinator, entry, COOK_ELAPSED_SENSOR))
    entities.append(MeatStickBatterySensor(coordinator, entry, BATTERY_SENSOR))
    entities.append(MeatStickColorSensor(coordinator, entry, COLOR_SENSOR))
    entities.append(MeatStickModelSensor(coordinator, entry, MODEL_SENSOR))
    async_add_entities(entities)


class _MeatStickEntityBase(SensorEntity):
    """Shared boilerplate for all MeatStick sensors."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self,
        coordinator: MeatStickCoordinator,
        entry: ConfigEntry,
        description: MeatStickSensorDescription,
    ) -> None:
        self.coordinator = coordinator
        self.entity_description = description
        self._attr_unique_id = f"{coordinator.address}_{description.key}"
        self._attr_device_info = DeviceInfo(
            connections={(CONNECTION_BLUETOOTH, coordinator.address)},
            identifiers={(DOMAIN, coordinator.address)},
            manufacturer="Soma Labs",
            name=entry.title,
            model=_device_model(entry, coordinator),
        )

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self.coordinator.add_listener(self._handle_update))

    @callback
    def _handle_update(self) -> None:
        self.async_write_ha_state()


class MeatStickTempSensor(_MeatStickEntityBase):
    """A temperature entity backed by coordinator.temps[key].

    Holds the last known value through brief disconnects. The coordinator
    cycles the GATT connection every few seconds between sync sessions
    (this is how the probe advances its "last sent" pointer); if we gated
    availability on `connected`, every GATT sensor would flap Unavailable
    once a cycle. Instead we hold the last reading for 2 minutes, so the
    dashboard shows a stable value through the ordinary resync cadence
    but still goes Unavailable when the probe is actually gone.
    """

    _STALE_SECONDS = 120.0

    @property
    def native_value(self) -> float | None:
        return self.coordinator.temps.get(self.entity_description.temps_key)

    @property
    def available(self) -> bool:
        value = self.coordinator.temps.get(self.entity_description.temps_key)
        if value is None:
            return False
        # Main-probe entity is driven by the advert and the GATT A-mirror;
        # either source is fine as long as some update arrived recently.
        last = self.coordinator.last_update
        if last is None:
            return True  # value present but no timestamp -- trust it
        age = self.hass.loop.time() - last
        return age < self._STALE_SECONDS


class MeatStickStatusSensor(_MeatStickEntityBase):
    """Session status: streaming / beacon_only / unavailable.

    GATT streaming is gated on Cook active, so this sensor's logic is:
      - cook off  -> beacon_only (if we're receiving adverts) else unavailable
      - cook on   -> streaming (connected or recent GATT), else beacon_only
                     during a brief disconnect window (hysteresis), else
                     beacon_only if the connection just can't come up.
    """

    _STREAM_HYSTERESIS_SECONDS = 60.0
    _STALE_SECONDS = 120.0

    @property
    def native_value(self) -> str | None:
        c = self.coordinator
        now = self.hass.loop.time()
        last = c.last_update
        has_fresh_advert = (
            c.temps.get(SENSOR_MAIN) is not None
            and last is not None
            and (now - last) < self._STALE_SECONDS
        )
        if not c.cook_active:
            # Cook is off: we never try to open a GATT connection in this
            # state. Treat the probe as beacon-only whenever its advert is
            # updating recently; unavailable once it's gone silent.
            return "beacon_only" if has_fresh_advert else "unavailable"
        # Cook is on: stream state follows the GATT connection with
        # hysteresis to smooth over resync disconnects.
        if c.connected:
            return "streaming"
        if (
            last is not None
            and c.gatt_notifications > 0
            and (now - last) < self._STREAM_HYSTERESIS_SECONDS
        ):
            return "streaming"
        return "beacon_only" if has_fresh_advert else "unavailable"


class MeatStickRssiSensor(_MeatStickEntityBase):
    @property
    def native_value(self) -> int | None:
        return self.coordinator.rssi

    @property
    def available(self) -> bool:
        return self.coordinator.rssi is not None


class MeatStickGattCounterSensor(_MeatStickEntityBase):
    """Counts real 20-byte data packets decoded this session.

    Does NOT include the 5-byte "nothing to sync" heartbeat packets, so this
    is a direct read on whether cook data is actually flowing. 0 with a
    live connection means the probe isn't logging samples right now.
    """

    @property
    def native_value(self) -> int:
        return self.coordinator.gatt_notifications


class MeatStickGattLagSensor(_MeatStickEntityBase):
    """Seconds between probe's live clock and the newest sample we've applied.

    0 = caught up to real-time. Positive = draining history buffer. The UI's
    temperature values will stabilize once this reaches 0.
    """

    @property
    def native_value(self) -> int | None:
        return self.coordinator.gatt_lag_seconds

    @property
    def available(self) -> bool:
        return self.coordinator.gatt_lag_seconds is not None


class MeatStickBatterySensor(_MeatStickEntityBase):
    """Battery level in %, scaled from the 6-bit raw value in advert bytes 11-12."""

    @property
    def native_value(self) -> int | None:
        return self.coordinator.battery_pct

    @property
    def available(self) -> bool:
        return self.coordinator.battery_pct is not None


class MeatStickColorSensor(_MeatStickEntityBase):
    """Probe color (Black / Red / Yellow / Green / Gray / Blue)."""

    @property
    def native_value(self) -> str | None:
        return self.coordinator.color_name

    @property
    def available(self) -> bool:
        return self.coordinator.color_name is not None


class MeatStickModelSensor(_MeatStickEntityBase):
    """Probe model number (0-15) from the low nibble of the status word."""

    @property
    def native_value(self) -> int | None:
        return self.coordinator.model

    @property
    def available(self) -> bool:
        return self.coordinator.model is not None


class MeatStickCookElapsedSensor(_MeatStickEntityBase):
    """How long the current cook has been running, in seconds.

    Returns None (Unavailable) when no cook is active; the HA UI will show
    this as a nicely-formatted duration via the duration device class.
    """

    @property
    def native_value(self) -> int | None:
        return self.coordinator.cook_elapsed_seconds

    @property
    def available(self) -> bool:
        return self.coordinator.cook_active
