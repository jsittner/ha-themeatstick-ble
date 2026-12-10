"""Sensor entities for MeatStick BLE.

v0.5.0: Xtender entries create per-StickMac child devices (nested under the
Xtender via `via_device`). Each child gets the full temp + diagnostic set.
New children appear dynamically as the Xtender rebroadcasts fresh StickMacs.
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
from homeassistant.const import EntityCategory, PERCENTAGE, UnitOfTemperature, UnitOfTime
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH, DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    CONF_ROLE,
    DOMAIN,
    ROLE_XTENDER,
    SENSOR_A,
    SENSOR_AMBIENT,
    SENSOR_B,
    SENSOR_COOK_ELAPSED,
    SENSOR_MAIN,
    SENSOR_S,
)
from .coordinator import MeatStickCoordinator
from .entity_helpers import _device_model
from .xtender_hub import SIGNAL_CHILD_ADDED, ChildProbeState, XtenderHub


@dataclass(frozen=True)
class MeatStickSensorDescription(SensorEntityDescription):
    temps_key: str = ""


SENSOR_DESCRIPTIONS: tuple[MeatStickSensorDescription, ...] = (
    MeatStickSensorDescription(
        key=SENSOR_MAIN, temps_key=SENSOR_MAIN, translation_key="probe",
        name="Probe temperature", device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.FAHRENHEIT,
        state_class=SensorStateClass.MEASUREMENT, suggested_display_precision=1,
    ),
    MeatStickSensorDescription(
        key=SENSOR_A, temps_key=SENSOR_A, translation_key="probe_a",
        name="Internal A", device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.FAHRENHEIT,
        state_class=SensorStateClass.MEASUREMENT, suggested_display_precision=1,
    ),
    MeatStickSensorDescription(
        key=SENSOR_B, temps_key=SENSOR_B, translation_key="probe_b",
        name="Internal B", device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.FAHRENHEIT,
        state_class=SensorStateClass.MEASUREMENT, suggested_display_precision=1,
    ),
    MeatStickSensorDescription(
        key=SENSOR_S, temps_key=SENSOR_S, translation_key="probe_s",
        name="Internal S", device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.FAHRENHEIT,
        state_class=SensorStateClass.MEASUREMENT, suggested_display_precision=1,
    ),
    MeatStickSensorDescription(
        key=SENSOR_AMBIENT, temps_key=SENSOR_AMBIENT, translation_key="ambient",
        name="Ambient", device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.FAHRENHEIT,
        state_class=SensorStateClass.MEASUREMENT, suggested_display_precision=1,
    ),
)

STATUS_SENSOR = MeatStickSensorDescription(
    key="status", temps_key="", translation_key="status",
    name="Session status", entity_category=EntityCategory.DIAGNOSTIC,
)
RSSI_SENSOR = MeatStickSensorDescription(
    key="rssi", temps_key="", translation_key="rssi", name="Signal strength",
    entity_category=EntityCategory.DIAGNOSTIC,
    device_class=SensorDeviceClass.SIGNAL_STRENGTH,
    native_unit_of_measurement="dBm", state_class=SensorStateClass.MEASUREMENT,
)
GATT_COUNTER_SENSOR = MeatStickSensorDescription(
    key="gatt_notifications", temps_key="", translation_key="gatt_notifications",
    name="GATT samples received", entity_category=EntityCategory.DIAGNOSTIC,
    state_class=SensorStateClass.TOTAL_INCREASING,
)
GATT_LAG_SENSOR = MeatStickSensorDescription(
    key="gatt_lag", temps_key="", translation_key="gatt_lag", name="GATT lag",
    entity_category=EntityCategory.DIAGNOSTIC, native_unit_of_measurement="s",
    state_class=SensorStateClass.MEASUREMENT, suggested_display_precision=0,
)
BATTERY_SENSOR = MeatStickSensorDescription(
    key="battery", temps_key="", translation_key="battery", name="Battery",
    entity_category=EntityCategory.DIAGNOSTIC,
    device_class=SensorDeviceClass.BATTERY,
    native_unit_of_measurement=PERCENTAGE, state_class=SensorStateClass.MEASUREMENT,
)
COLOR_SENSOR = MeatStickSensorDescription(
    key="color", temps_key="", translation_key="color", name="Color",
    entity_category=EntityCategory.DIAGNOSTIC,
)
MODEL_SENSOR = MeatStickSensorDescription(
    key="model_num", temps_key="", translation_key="model_num",
    name="Model number", entity_category=EntityCategory.DIAGNOSTIC,
)
COOK_ELAPSED_SENSOR = MeatStickSensorDescription(
    key=SENSOR_COOK_ELAPSED, temps_key="", translation_key=SENSOR_COOK_ELAPSED,
    name="Cook elapsed", native_unit_of_measurement=UnitOfTime.SECONDS,
    state_class=SensorStateClass.MEASUREMENT,
    device_class=SensorDeviceClass.DURATION, suggested_display_precision=0,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Dispatch on CONF_ROLE: probe, Xtender (child-based), or legacy."""
    if entry.data.get(CONF_ROLE) == ROLE_XTENDER:
        await _async_setup_xtender_entry(hass, entry, async_add_entities)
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


async def _async_setup_xtender_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Xtender hub: diagnostic entities for the Xtender itself, plus a child
    entity set per discovered StickMac. New children are added dynamically
    via a dispatcher signal from the hub.
    """
    from .xtender_sensor import (
        XtenderRssiSensor,
        XtenderShadowingSensor,
        XtenderShadowedColorSensor,
        XtenderForwardedSensor,
        XtenderOrphanSensor,
        XtenderSdkSensor,
        XtenderGattStatusSensor,
        XtenderGattNotificationsSensor,
    )

    hub: XtenderHub = hass.data[DOMAIN][entry.entry_id]

    # Xtender's own diagnostic entities (status-only, no cook data).
    xtender_entities: list[Entity] = [
        XtenderRssiSensor(hub, entry),
        XtenderShadowingSensor(hub, entry),
        XtenderShadowedColorSensor(hub, entry),
        XtenderForwardedSensor(hub, entry),
        XtenderOrphanSensor(hub, entry),
        XtenderSdkSensor(hub, entry),
        XtenderGattStatusSensor(hub, entry),
        XtenderGattNotificationsSensor(hub, entry),
    ]
    async_add_entities(xtender_entities)

    # Bootstrap: entity sets for any children that already exist (persisted
    # across restart, or seen during hub.async_start()).
    seen: set[str] = set()

    def _add_child_entities(stick_mac: str) -> None:
        if stick_mac in seen:
            return
        child = hub.children.get(stick_mac)
        if child is None:
            return
        seen.add(stick_mac)
        ents: list[Entity] = [
            ChildTempSensor(hub, child, entry, desc) for desc in SENSOR_DESCRIPTIONS
        ]
        ents.append(ChildRssiSensor(hub, child, entry, RSSI_SENSOR))
        ents.append(ChildBatterySensor(hub, child, entry, BATTERY_SENSOR))
        ents.append(ChildColorSensor(hub, child, entry, COLOR_SENSOR))
        ents.append(ChildModelSensor(hub, child, entry, MODEL_SENSOR))
        async_add_entities(ents)

    for stick_mac in list(hub.children.keys()):
        _add_child_entities(stick_mac)

    # Listen for newly-discovered children during this session.
    unsub = async_dispatcher_connect(
        hass,
        SIGNAL_CHILD_ADDED.format(entry_id=entry.entry_id),
        _add_child_entities,
    )
    entry.async_on_unload(unsub)


# -----------------------------------------------------------------------------
# Standalone probe entities (unchanged from v0.4.x)
# -----------------------------------------------------------------------------


class _MeatStickEntityBase(SensorEntity):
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
    _STALE_SECONDS = 120.0

    @property
    def native_value(self) -> float | None:
        return self.coordinator.temps.get(self.entity_description.temps_key)

    @property
    def available(self) -> bool:
        value = self.coordinator.temps.get(self.entity_description.temps_key)
        if value is None:
            return False
        last = self.coordinator.last_update
        if last is None:
            return True
        age = self.hass.loop.time() - last
        return age < self._STALE_SECONDS


class MeatStickStatusSensor(_MeatStickEntityBase):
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
            return "beacon_only" if has_fresh_advert else "unavailable"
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
    @property
    def native_value(self) -> int:
        return self.coordinator.gatt_notifications


class MeatStickGattLagSensor(_MeatStickEntityBase):
    @property
    def native_value(self) -> int | None:
        return self.coordinator.gatt_lag_seconds

    @property
    def available(self) -> bool:
        return self.coordinator.gatt_lag_seconds is not None


class MeatStickBatterySensor(_MeatStickEntityBase):
    @property
    def native_value(self) -> int | None:
        return self.coordinator.battery_pct

    @property
    def available(self) -> bool:
        return self.coordinator.battery_pct is not None


class MeatStickColorSensor(_MeatStickEntityBase):
    @property
    def native_value(self) -> str | None:
        return self.coordinator.color_name

    @property
    def available(self) -> bool:
        return self.coordinator.color_name is not None


class MeatStickModelSensor(_MeatStickEntityBase):
    @property
    def native_value(self) -> int | None:
        return self.coordinator.model

    @property
    def available(self) -> bool:
        return self.coordinator.model is not None


class MeatStickCookElapsedSensor(_MeatStickEntityBase):
    @property
    def native_value(self) -> int | None:
        return self.coordinator.cook_elapsed_seconds

    @property
    def available(self) -> bool:
        return self.coordinator.cook_active


# -----------------------------------------------------------------------------
# Child-probe entities (v0.5.0): one HA device per StickMac, nested under
# the Xtender via `via_device`.
# -----------------------------------------------------------------------------


def _child_device_info(
    hub: XtenderHub, child: ChildProbeState, entry: ConfigEntry
) -> DeviceInfo:
    """Build the DeviceInfo for a child probe device.

    The child's own identifier is `(DOMAIN, child.child_identifier)`. We
    nest it under the Xtender by setting `via_device=(DOMAIN, hub.address)`,
    which tells HA's device registry to show the child below the Xtender in
    the Devices tree. The child's visible name is "MeatStick <Color> <stick_mac>"
    so Jon can identify it at a glance.
    """
    if child.color_name:
        name = f"MeatStick {child.color_name} ({child.stick_mac})"
        model = f"MeatStick {child.color_name}"
    else:
        name = f"MeatStick ({child.stick_mac})"
        model = "MeatStick"
    return DeviceInfo(
        identifiers={(DOMAIN, child.child_identifier)},
        manufacturer="Soma Labs",
        name=name,
        model=model,
        via_device=(DOMAIN, hub.address),
    )


class _ChildEntityBase(SensorEntity):
    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self,
        hub: XtenderHub,
        child: ChildProbeState,
        entry: ConfigEntry,
        description: MeatStickSensorDescription,
    ) -> None:
        self._hub = hub
        self._child = child
        self.entity_description = description
        self._attr_unique_id = f"{child.child_identifier}_{description.key}"
        self._attr_device_info = _child_device_info(hub, child, entry)

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self._child.add_listener(self._handle_update))

    @callback
    def _handle_update(self) -> None:
        # Refresh DeviceInfo.model if color_name just became known.
        if self._child.color_name and "Probe" in (
            self._attr_device_info.get("name", "") or ""
        ):
            self._attr_device_info = _child_device_info(
                self._hub, self._child, self._hub._entry
            )
        self.async_write_ha_state()


class ChildTempSensor(_ChildEntityBase):
    _STALE_SECONDS = 180.0

    @property
    def native_value(self) -> float | None:
        return self._child.temps.get(self.entity_description.temps_key)

    @property
    def available(self) -> bool:
        v = self._child.temps.get(self.entity_description.temps_key)
        if v is None:
            return False
        last = self._child.last_update
        if last is None:
            return True
        return (self.hass.loop.time() - last) < self._STALE_SECONDS


class ChildRssiSensor(_ChildEntityBase):
    @property
    def native_value(self) -> int | None:
        return self._child.rssi

    @property
    def available(self) -> bool:
        return self._child.rssi is not None


class ChildBatterySensor(_ChildEntityBase):
    @property
    def native_value(self) -> int | None:
        return self._child.battery_pct

    @property
    def available(self) -> bool:
        return self._child.battery_pct is not None


class ChildColorSensor(_ChildEntityBase):
    @property
    def native_value(self) -> str | None:
        return self._child.color_name

    @property
    def available(self) -> bool:
        return self._child.color_name is not None


class ChildModelSensor(_ChildEntityBase):
    @property
    def native_value(self) -> int | None:
        return self._child.model

    @property
    def available(self) -> bool:
        return self._child.model is not None
