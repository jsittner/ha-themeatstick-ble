"""Shared helpers for building MeatStick entity DeviceInfo."""
from __future__ import annotations

from homeassistant.config_entries import ConfigEntry

from .const import CONF_COLOR, device_model_string
from .coordinator import MeatStickCoordinator


def _device_model(entry: ConfigEntry, coordinator: MeatStickCoordinator) -> str:
    """Return the "MeatStick <color>" string for the DeviceInfo.model field.

    Order of preference:
      1. Color decoded live from the most recent advert (coordinator.color_name)
      2. Color persisted at discovery into entry.data (color_name)
      3. Fallback: plain "MeatStick"
    """
    color = getattr(coordinator, "color_name", None)
    if not color:
        color = entry.data.get(CONF_COLOR)
    return device_model_string(color)
