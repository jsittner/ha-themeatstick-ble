"""Press-to-start / press-to-end cook buttons for a MeatStick probe.

Two action-oriented buttons that mirror the Cook active switch but match the
"adjust temps, press start" ergonomic workflow:
  - Start cook  -> set_cook_active(True)
  - End cook    -> set_cook_active(False)

The underlying cook_active state is the same; the Switch entity still exists
for automations that want to toggle via state. The buttons are the one-tap
UX for the dashboard.
"""
from __future__ import annotations

from homeassistant.components.button import (
    ButtonEntity,
    ButtonEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH, DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import MeatStickCoordinator
from .entity_helpers import _device_model


START_COOK_BUTTON = ButtonEntityDescription(
    key="start_cook",
    translation_key="start_cook",
    name="Start cook",
)

END_COOK_BUTTON = ButtonEntityDescription(
    key="end_cook",
    translation_key="end_cook",
    name="End cook",
    entity_category=EntityCategory.CONFIG,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: MeatStickCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        [
            MeatStickStartCookButton(coordinator, entry, START_COOK_BUTTON),
            MeatStickEndCookButton(coordinator, entry, END_COOK_BUTTON),
        ]
    )


class _MeatStickCookButton(ButtonEntity):
    """Shared boilerplate for cook action buttons."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: MeatStickCoordinator,
        entry: ConfigEntry,
        description: ButtonEntityDescription,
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


class MeatStickStartCookButton(_MeatStickCookButton):
    """One-tap "Start cook" action. Does nothing if a cook is already running."""

    async def async_press(self) -> None:
        if not self.coordinator.cook_active:
            self.coordinator.set_cook_active(True)


class MeatStickEndCookButton(_MeatStickCookButton):
    """One-tap "End cook" action. Does nothing if no cook is running."""

    async def async_press(self) -> None:
        if self.coordinator.cook_active:
            self.coordinator.set_cook_active(False)
