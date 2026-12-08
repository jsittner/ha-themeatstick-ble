"""Cook-state Binary Sensors for a MeatStick probe.

Four read-only indicators. The three alerts gate on cook_active being True
so they stay Off outside a cook even if the probe is at target temperature:

  - Cook active           -- restored across restarts; set via Start/End buttons
  - Target reached        -- Internal A >= target_internal
  - Early warning reached -- Internal A >= target_internal - early_warning_offset
  - Ambient out of range  -- Ambient outside [ambient_min, ambient_max]

These are the native hooks for HA automations: notify when
"binary_sensor.probe_target_reached" turns on, send a push if
"binary_sensor.probe_ambient_out_of_range" turns on, etc.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Optional

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH, DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from .const import (
    BINARY_AMBIENT_IN_RANGE,
    BINARY_COOK_ACTIVE,
    BINARY_EARLY_WARNING_REACHED,
    BINARY_REACHABLE,
    BINARY_TARGET_REACHED,
    DOMAIN,
    SENSOR_A,
    SENSOR_AMBIENT,
)
from .cook_logic import (
    ambient_in_range,
    early_warning_reached,
    target_reached,
)
from .coordinator import MeatStickCoordinator
from .entity_helpers import _device_model


@dataclass(frozen=True)
class MeatStickBinaryDescription(BinarySensorEntityDescription):
    """Binary-sensor description + a function that computes is_on."""

    is_on_fn: Optional[Callable[[MeatStickCoordinator], Optional[bool]]] = None


def _target_reached(c: MeatStickCoordinator) -> Optional[bool]:
    return target_reached(c.cook_active, c.temps.get(SENSOR_A), c.target_internal)


def _early_warning_reached(c: MeatStickCoordinator) -> Optional[bool]:
    return early_warning_reached(
        c.cook_active,
        c.temps.get(SENSOR_A),
        c.target_internal,
        c.early_warning_offset,
    )


def _ambient_in_range(c: MeatStickCoordinator) -> Optional[bool]:
    return ambient_in_range(
        c.cook_active,
        c.temps.get(SENSOR_AMBIENT),
        c.ambient_min,
        c.ambient_max,
    )


def _ambient_out_of_range(c: MeatStickCoordinator) -> Optional[bool]:
    """For the "problem"-class binary sensor: flip the sense."""
    in_range = _ambient_in_range(c)
    if in_range is None:
        return None
    return not in_range


BINARY_DESCRIPTIONS: tuple[MeatStickBinaryDescription, ...] = (
    MeatStickBinaryDescription(
        key=BINARY_TARGET_REACHED,
        translation_key=BINARY_TARGET_REACHED,
        name="Target reached",
        # No device_class -> UI renders as On/Off. Automations use "state is on".
        is_on_fn=_target_reached,
    ),
    MeatStickBinaryDescription(
        key=BINARY_EARLY_WARNING_REACHED,
        translation_key=BINARY_EARLY_WARNING_REACHED,
        name="Early warning reached",
        is_on_fn=_early_warning_reached,
    ),
    MeatStickBinaryDescription(
        key=BINARY_AMBIENT_IN_RANGE,
        translation_key=BINARY_AMBIENT_IN_RANGE,
        # Problem-style device class so "on" shows red = out of range,
        # which matches intuition for a smoker pit drifting out of band.
        device_class=BinarySensorDeviceClass.PROBLEM,
        name="Ambient out of range",
        is_on_fn=_ambient_out_of_range,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: MeatStickCoordinator = hass.data[DOMAIN][entry.entry_id]
    entities: list = [
        MeatStickBinary(coordinator, entry, desc) for desc in BINARY_DESCRIPTIONS
    ]
    entities.append(MeatStickCookActiveSensor(coordinator, entry))
    entities.append(MeatStickReachableSensor(coordinator, entry))
    async_add_entities(entities)


class MeatStickBinary(BinarySensorEntity):
    """A computed binary sensor derived from cook state + probe temps."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self,
        coordinator: MeatStickCoordinator,
        entry: ConfigEntry,
        description: MeatStickBinaryDescription,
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
            model=_device_model(entry, coordinator),
        )

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self.coordinator.add_listener(self._handle_update))

    @callback
    def _handle_update(self) -> None:
        self.async_write_ha_state()

    @property
    def is_on(self) -> Optional[bool]:
        if self._desc.is_on_fn is None:
            return None
        return self._desc.is_on_fn(self.coordinator)

    @property
    def available(self) -> bool:
        return self.is_on is not None


COOK_ACTIVE_SENSOR = BinarySensorEntityDescription(
    key=BINARY_COOK_ACTIVE,
    translation_key=BINARY_COOK_ACTIVE,
    name="Cook active",
    device_class=BinarySensorDeviceClass.RUNNING,
)


class MeatStickCookActiveSensor(BinarySensorEntity, RestoreEntity):
    """Read-only cook state. Toggled via Start cook / End cook buttons.

    State and the wall-clock start timestamp are restored across HA restarts
    so a reboot mid-cook keeps the elapsed timer running.
    """

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self,
        coordinator: MeatStickCoordinator,
        entry: ConfigEntry,
    ) -> None:
        self.coordinator = coordinator
        self.entity_description = COOK_ACTIVE_SENSOR
        self._attr_unique_id = f"{coordinator.address}_{BINARY_COOK_ACTIVE}"
        self._attr_device_info = DeviceInfo(
            connections={(CONNECTION_BLUETOOTH, coordinator.address)},
            identifiers={(DOMAIN, coordinator.address)},
            manufacturer="Soma Labs",
            name=entry.title,
            model=_device_model(entry, coordinator),
        )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is not None and last.state == "on":
            stored_start = None
            try:
                raw = last.attributes.get("cook_start_unix")
                if raw is not None:
                    stored_start = float(raw)
            except (TypeError, ValueError):
                stored_start = None
            self.coordinator.set_cook_active(True, start_time=stored_start)
        self.async_on_remove(self.coordinator.add_listener(self._handle_update))

    @callback
    def _handle_update(self) -> None:
        self.async_write_ha_state()

    @property
    def is_on(self) -> bool:
        return self.coordinator.cook_active

    @property
    def extra_state_attributes(self) -> dict:
        # Carry the wall-clock start timestamp so a HA restart mid-cook can
        # resume the same elapsed timer rather than reset it.
        return {"cook_start_unix": self.coordinator.cook_start_time}


REACHABLE_SENSOR = BinarySensorEntityDescription(
    key=BINARY_REACHABLE,
    translation_key=BINARY_REACHABLE,
    name="Reachable",
    device_class=BinarySensorDeviceClass.CONNECTIVITY,
    entity_category=EntityCategory.DIAGNOSTIC,
)


class MeatStickReachableSensor(BinarySensorEntity):
    """True iff the proxy has heard an advert from this probe within
    STALE_ADVERT_SECONDS. Flips Off when the probe goes out of range
    (drawer, smoker shield, dead battery). HA automations can trigger
    on this to alert "probe dropped off" during a cook.
    """

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self,
        coordinator: MeatStickCoordinator,
        entry: ConfigEntry,
    ) -> None:
        self.coordinator = coordinator
        self.entity_description = REACHABLE_SENSOR
        self._attr_unique_id = f"{coordinator.address}_{BINARY_REACHABLE}"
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

    @property
    def is_on(self) -> bool:
        return self.coordinator.reachable
