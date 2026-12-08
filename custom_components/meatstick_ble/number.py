"""Cook configuration Number entities for a MeatStick probe.

Four user-adjustable numbers per probe:

  - Target internal      (°F)  -- "done" temperature; what the official
                                   app calls `AtTarget` / `set_at_target`.
  - Early warning offset (°F)  -- how many degrees below target to fire
                                   the "nearly done" binary sensor;
                                   `EarlyWarning` in the app.
  - Ambient min          (°F)  -- lower bound for the pit/oven; the app
                                   uses `AirTemperatureBelow`.
  - Ambient max          (°F)  -- upper bound; `AirTemperatureAbove`.

All four persist across HA restarts via RestoreEntity.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from homeassistant.components.number import (
    NumberEntity,
    NumberEntityDescription,
    NumberMode,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, UnitOfTemperature
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH, DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from .const import (
    COOK_AMBIENT_MAX,
    COOK_AMBIENT_MAX_DEFAULT,
    COOK_AMBIENT_MIN,
    COOK_AMBIENT_MIN_DEFAULT,
    COOK_AMBIENT_STEP,
    COOK_EARLY_WARNING_DEFAULT,
    COOK_EARLY_WARNING_MAX,
    COOK_EARLY_WARNING_MIN,
    COOK_EARLY_WARNING_STEP,
    COOK_TARGET_INTERNAL_DEFAULT,
    COOK_TARGET_INTERNAL_MAX,
    COOK_TARGET_INTERNAL_MIN,
    COOK_TARGET_INTERNAL_STEP,
    DOMAIN,
    NUMBER_AMBIENT_MAX,
    NUMBER_AMBIENT_MIN,
    NUMBER_EARLY_WARNING,
    NUMBER_TARGET_INTERNAL,
)
from .coordinator import MeatStickCoordinator
from .entity_helpers import _device_model


@dataclass(frozen=True)
class MeatStickNumberDescription(NumberEntityDescription):
    """Number description + default + a setter on the coordinator."""

    default: float = 0.0
    setter_attr: str = ""  # name of the coordinator method, e.g. "set_target_internal"
    value_attr: str = ""   # name of the coordinator attribute to read


NUMBER_DESCRIPTIONS: tuple[MeatStickNumberDescription, ...] = (
    MeatStickNumberDescription(
        key=NUMBER_TARGET_INTERNAL,
        translation_key=NUMBER_TARGET_INTERNAL,
        name="Target internal",
        native_unit_of_measurement=UnitOfTemperature.FAHRENHEIT,
        native_min_value=COOK_TARGET_INTERNAL_MIN,
        native_max_value=COOK_TARGET_INTERNAL_MAX,
        native_step=COOK_TARGET_INTERNAL_STEP,
        mode=NumberMode.BOX,
        default=COOK_TARGET_INTERNAL_DEFAULT,
        setter_attr="set_target_internal",
        value_attr="target_internal",
        entity_category=EntityCategory.CONFIG,
    ),
    MeatStickNumberDescription(
        key=NUMBER_EARLY_WARNING,
        translation_key=NUMBER_EARLY_WARNING,
        name="Early warning offset",
        native_unit_of_measurement=UnitOfTemperature.FAHRENHEIT,
        native_min_value=COOK_EARLY_WARNING_MIN,
        native_max_value=COOK_EARLY_WARNING_MAX,
        native_step=COOK_EARLY_WARNING_STEP,
        mode=NumberMode.BOX,
        default=COOK_EARLY_WARNING_DEFAULT,
        setter_attr="set_early_warning_offset",
        value_attr="early_warning_offset",
        entity_category=EntityCategory.CONFIG,
    ),
    MeatStickNumberDescription(
        key=NUMBER_AMBIENT_MIN,
        translation_key=NUMBER_AMBIENT_MIN,
        name="Ambient min",
        native_unit_of_measurement=UnitOfTemperature.FAHRENHEIT,
        native_min_value=COOK_AMBIENT_MIN,
        native_max_value=COOK_AMBIENT_MAX,
        native_step=COOK_AMBIENT_STEP,
        mode=NumberMode.BOX,
        default=COOK_AMBIENT_MIN_DEFAULT,
        setter_attr="set_ambient_min",
        value_attr="ambient_min",
        entity_category=EntityCategory.CONFIG,
    ),
    MeatStickNumberDescription(
        key=NUMBER_AMBIENT_MAX,
        translation_key=NUMBER_AMBIENT_MAX,
        name="Ambient max",
        native_unit_of_measurement=UnitOfTemperature.FAHRENHEIT,
        native_min_value=COOK_AMBIENT_MIN,
        native_max_value=COOK_AMBIENT_MAX,
        native_step=COOK_AMBIENT_STEP,
        mode=NumberMode.BOX,
        default=COOK_AMBIENT_MAX_DEFAULT,
        setter_attr="set_ambient_max",
        value_attr="ambient_max",
        entity_category=EntityCategory.CONFIG,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: MeatStickCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        MeatStickNumber(coordinator, entry, desc) for desc in NUMBER_DESCRIPTIONS
    )


class MeatStickNumber(NumberEntity, RestoreEntity):
    """A persisted cook-config Number backed by one coordinator attribute."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self,
        coordinator: MeatStickCoordinator,
        entry: ConfigEntry,
        description: MeatStickNumberDescription,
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
        await super().async_added_to_hass()
        # Restore the last value the user set so cook configs survive restarts.
        last = await self.async_get_last_state()
        value = self._desc.default
        if last is not None and last.state not in (None, "unknown", "unavailable"):
            try:
                value = float(last.state)
            except (TypeError, ValueError):
                value = self._desc.default
        # Push into the coordinator so sensors see the restored value too.
        getattr(self.coordinator, self._desc.setter_attr)(value)
        self.async_on_remove(self.coordinator.add_listener(self._handle_update))

    @callback
    def _handle_update(self) -> None:
        self.async_write_ha_state()

    @property
    def native_value(self) -> float | None:
        return getattr(self.coordinator, self._desc.value_attr)

    async def async_set_native_value(self, value: float) -> None:
        getattr(self.coordinator, self._desc.setter_attr)(value)
