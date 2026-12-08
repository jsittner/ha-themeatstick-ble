"""Status/diagnostics sensors for an Xtender/BR500 bridge.

An Xtender is a piece of infrastructure, not a probe, so its device page
shows only enough to let the user confirm it's doing its job:

  - Signal strength (RSSI at the proxy -- Xtenders are plug-powered and
    usually have better signal than battery probes in metal enclosures)
  - Xtender SDK number (parsed from its BLE local name chars 20-21)
  - Currently-shadowing probe id (the 4-hex-char StickMac it was last
    seen rebroadcasting)
  - Forwarded / Orphan advert counters (did we successfully route its
    adverts to a registered probe entity, or did they land unmatched?)

Nothing here duplicates the probe's A/B/S/Ambient sensors; those live on
the probe entity, populated via XtenderCoordinator.apply_relayed_advert.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Optional

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, SIGNAL_STRENGTH_DECIBELS_MILLIWATT
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH, DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .xtender_coordinator import XtenderCoordinator


@dataclass(frozen=True)
class XtenderSensorDescription(SensorEntityDescription):
    """Wraps a value-getter so the generic entity class can read it."""

    value_fn: Optional[Callable[[XtenderCoordinator], object]] = None


def _xtender_model(coord: XtenderCoordinator) -> str:
    """DeviceInfo.model string for the Xtender device page."""
    if coord.xtender_sdk is not None:
        return f"MeatStick Xtender (SDK {coord.xtender_sdk})"
    return "MeatStick Xtender"


SENSOR_DESCRIPTIONS: tuple[XtenderSensorDescription, ...] = (
    XtenderSensorDescription(
        key="rssi",
        name="Signal strength",
        device_class=SensorDeviceClass.SIGNAL_STRENGTH,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda c: c.rssi,
    ),
    XtenderSensorDescription(
        key="xtender_sdk",
        name="SDK",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda c: c.xtender_sdk,
    ),
    XtenderSensorDescription(
        key="shadowing_stick_mac",
        name="Shadowing probe",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda c: c.last_stick_mac,
    ),
    XtenderSensorDescription(
        key="shadowed_color",
        name="Shadowed probe color",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda c: c.shadowed_color,
    ),
    XtenderSensorDescription(
        key="forwarded_adverts",
        name="Forwarded adverts",
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda c: c.forwarded,
    ),
    XtenderSensorDescription(
        key="orphan_adverts",
        name="Orphan adverts",
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda c: c.orphan,
    ),
)


async def async_setup_xtender_entities(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: XtenderCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        XtenderSensor(coordinator, entry, desc) for desc in SENSOR_DESCRIPTIONS
    )


class XtenderSensor(SensorEntity):
    """A single diagnostic sensor on an Xtender device."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self,
        coordinator: XtenderCoordinator,
        entry: ConfigEntry,
        description: XtenderSensorDescription,
    ) -> None:
        self.coordinator = coordinator
        self.entity_description = description
        self._desc = description
        self._attr_unique_id = f"{coordinator.address}_{description.key}"
        self._attr_device_info = DeviceInfo(
            connections={(CONNECTION_BLUETOOTH, coordinator.address)},
            identifiers={(DOMAIN, coordinator.address)},
            manufacturer="Soma Labs",
            name=entry.title,
            model=_xtender_model(coordinator),
        )

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self.coordinator.add_listener(self._handle_update))

    @callback
    def _handle_update(self) -> None:
        self.async_write_ha_state()

    @property
    def native_value(self) -> object:
        if self._desc.value_fn is None:
            return None
        return self._desc.value_fn(self.coordinator)
