"""Status/diagnostics sensors for an Xtender/relay device (v0.5.0 hub).

Shows only infrastructure info about the Xtender itself: signal strength,
SDK digit, which StickMac it most recently rebroadcast, color of that
shadowed probe, forwarded/orphan counters, and GATT status (whether the
hub managed to open a NUS subscription). Probe temperatures appear on the
per-child device nested beneath this one, not here.
"""
from __future__ import annotations

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, SIGNAL_STRENGTH_DECIBELS_MILLIWATT
from homeassistant.core import callback
from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH, DeviceInfo

from .const import DOMAIN
from .xtender_hub import XtenderHub


def _xtender_model(hub: XtenderHub) -> str:
    if hub.xtender_sdk is not None:
        return f"MeatStick Xtender (SDK {hub.xtender_sdk})"
    return "MeatStick Xtender"


class _XtenderEntityBase(SensorEntity):
    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, hub: XtenderHub, entry: ConfigEntry, key: str, name: str) -> None:
        self._hub = hub
        self._attr_unique_id = f"{hub.address}_{key}"
        self._attr_name = name
        self._attr_device_info = DeviceInfo(
            connections={(CONNECTION_BLUETOOTH, hub.address)},
            identifiers={(DOMAIN, hub.address)},
            manufacturer="Soma Labs",
            name=entry.title,
            model=_xtender_model(hub),
        )

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self._hub.add_listener(self._handle_update))

    @callback
    def _handle_update(self) -> None:
        self.async_write_ha_state()


class XtenderRssiSensor(_XtenderEntityBase):
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.SIGNAL_STRENGTH
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = SIGNAL_STRENGTH_DECIBELS_MILLIWATT

    def __init__(self, hub: XtenderHub, entry: ConfigEntry) -> None:
        super().__init__(hub, entry, "rssi", "Signal strength")

    @property
    def native_value(self) -> int | None:
        return self._hub.rssi


class XtenderShadowingSensor(_XtenderEntityBase):
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, hub: XtenderHub, entry: ConfigEntry) -> None:
        super().__init__(hub, entry, "shadowing_stick_mac", "Shadowing probe")

    @property
    def native_value(self) -> str | None:
        return self._hub.last_shadowed


class XtenderShadowedColorSensor(_XtenderEntityBase):
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, hub: XtenderHub, entry: ConfigEntry) -> None:
        super().__init__(hub, entry, "shadowed_color", "Shadowed probe color")

    @property
    def native_value(self) -> str | None:
        sm = self._hub.last_shadowed
        if sm is None:
            return None
        child = self._hub.children.get(sm)
        return child.color_name if child else None


class XtenderForwardedSensor(_XtenderEntityBase):
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_state_class = SensorStateClass.TOTAL_INCREASING

    def __init__(self, hub: XtenderHub, entry: ConfigEntry) -> None:
        super().__init__(hub, entry, "forwarded_adverts", "Forwarded adverts")

    @property
    def native_value(self) -> int:
        return self._hub.forwarded


class XtenderOrphanSensor(_XtenderEntityBase):
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_state_class = SensorStateClass.TOTAL_INCREASING

    def __init__(self, hub: XtenderHub, entry: ConfigEntry) -> None:
        super().__init__(hub, entry, "orphan_adverts", "Orphan adverts")

    @property
    def native_value(self) -> int:
        return self._hub.orphan


class XtenderSdkSensor(_XtenderEntityBase):
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, hub: XtenderHub, entry: ConfigEntry) -> None:
        super().__init__(hub, entry, "xtender_sdk", "SDK")

    @property
    def native_value(self) -> int | None:
        return self._hub.xtender_sdk


class XtenderGattStatusSensor(_XtenderEntityBase):
    """Whether the hub has an active NUS GATT subscription on the Xtender."""
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, hub: XtenderHub, entry: ConfigEntry) -> None:
        super().__init__(hub, entry, "gatt_status", "GATT status")

    @property
    def native_value(self) -> str:
        if self._hub.gatt_connected:
            return "connected"
        if self._hub.gatt_last_error == "no_nus":
            return "no_service"
        if self._hub.gatt_last_error:
            return "error"
        return "disconnected"


class XtenderGattNotificationsSensor(_XtenderEntityBase):
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_state_class = SensorStateClass.TOTAL_INCREASING

    def __init__(self, hub: XtenderHub, entry: ConfigEntry) -> None:
        super().__init__(hub, entry, "gatt_notifications", "GATT notifications")

    @property
    def native_value(self) -> int:
        return self._hub.gatt_notifications
