"""MeatStick BLE integration for Home Assistant.

v0.5.0: Xtender-as-hub. One config entry for the Xtender; each probe it
shadows appears as a child HA device nested under it via `via_device`.
Legacy probe config entries continue to work for people who plug a probe
in directly without an Xtender.
"""
from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from homeassistant.components.bluetooth import (
    async_last_service_info,
)

from .const import (
    CONF_ROLE,
    CONF_STICK_MAC,
    CONF_XTENDER_SDK,
    DOMAIN,
    ROLE_PROBE,
    ROLE_XTENDER,
)
from .coordinator import MeatStickCoordinator
from .device_classifier import DeviceRole, classify
from .xtender_hub import XtenderHub
from .xtender_registry import get_xtender_registry

_LOGGER = logging.getLogger(__name__)

PROBE_PLATFORMS: list[Platform] = [
    Platform.SENSOR,
    Platform.NUMBER,
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
]

# v0.5.0: Xtender hub now creates per-child devices with the full sensor set.
# Cook controls (number/button/binary_sensor) per-child are coming in v0.5.1;
# for now Xtender entries get SENSOR only so the probe temps + diagnostics
# appear under each child device.
XTENDER_PLATFORMS: list[Platform] = [
    Platform.SENSOR,
]


def _entry_role(entry: ConfigEntry) -> str:
    return entry.data.get(CONF_ROLE, ROLE_PROBE)


def _platforms_for(entry: ConfigEntry) -> list[Platform]:
    return (
        XTENDER_PLATFORMS if _entry_role(entry) == ROLE_XTENDER else PROBE_PLATFORMS
    )


def _migrate_entry_role_if_needed(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reclassify legacy entries whose device turns out to be an Xtender."""
    if CONF_ROLE in entry.data:
        return
    address = entry.unique_id
    if not address:
        return
    info = async_last_service_info(hass, address, connectable=True)
    if info is None:
        return
    ident = classify(info)
    if ident.role != DeviceRole.XTENDER:
        return
    new_data = dict(entry.data)
    new_data[CONF_ROLE] = ROLE_XTENDER
    if ident.stick_mac:
        new_data[CONF_STICK_MAC] = ident.stick_mac
    if ident.xtender_sdk is not None:
        new_data[CONF_XTENDER_SDK] = ident.xtender_sdk
    hass.config_entries.async_update_entry(entry, data=new_data)
    _LOGGER.info(
        "Reclassified %s (%s) from probe to Xtender",
        entry.title,
        address,
    )


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up MeatStick BLE from a config entry."""
    address = entry.unique_id
    assert address is not None, "config entry must carry the BLE address as unique_id"
    _migrate_entry_role_if_needed(hass, entry)
    role = _entry_role(entry)
    registry = get_xtender_registry(hass)

    if role == ROLE_XTENDER:
        coordinator = XtenderHub(hass, address, entry)
    else:
        coordinator = MeatStickCoordinator(hass, address, entry=entry)
        stick_mac = entry.data.get("stick_mac")
        if stick_mac:
            registry.register_probe(stick_mac, coordinator)
            entry.async_on_unload(
                lambda sm=stick_mac: registry.unregister_probe(sm)
            )

    await coordinator.async_start()

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator

    await hass.config_entries.async_forward_entry_setups(entry, _platforms_for(entry))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(
        entry, _platforms_for(entry)
    )
    coordinator = hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    if coordinator is not None:
        await coordinator.async_stop()
    return unload_ok
