"""MeatStick BLE integration for Home Assistant.

v0.4.0: Each config entry now carries a role (probe or xtender). We choose
the coordinator class and the platform set based on that role.

Probe entries still do the familiar thing: GATT handshake, cook state,
A/B/S/Ambient sensors, cook buttons. Xtender entries behave differently --
they expose status-only diagnostic entities (signal, model, SDK, the
StickMac they're currently shadowing) and route any sensor data they
receive to the probe entity that owns that StickMac. Full shadow-routing
and GATT-fallback wiring lands in v0.4.1; this release introduces the
classification + registry plumbing it needs.

Legacy entries without CONF_ROLE are assumed to be probes (backward
compatibility). A future startup migration can detect ones whose devices
turn out to be Xtenders and reclassify them in-place.
"""
from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from homeassistant.components.bluetooth import (
    async_last_service_info,
)

from .const import CONF_ROLE, CONF_STICK_MAC, CONF_XTENDER_SDK, DOMAIN, ROLE_PROBE, ROLE_XTENDER
from .coordinator import MeatStickCoordinator
from .device_classifier import DeviceRole, classify
from .xtender_coordinator import XtenderCoordinator
from .xtender_registry import get_xtender_registry

_LOGGER = logging.getLogger(__name__)

PROBE_PLATFORMS: list[Platform] = [
    Platform.SENSOR,
    Platform.NUMBER,
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
]

XTENDER_PLATFORMS: list[Platform] = [
    Platform.SENSOR,
]


def _entry_role(entry: ConfigEntry) -> str:
    """Return the role carried on the entry, defaulting to probe for legacy."""
    return entry.data.get(CONF_ROLE, ROLE_PROBE)


def _platforms_for(entry: ConfigEntry) -> list[Platform]:
    return (
        XTENDER_PLATFORMS if _entry_role(entry) == ROLE_XTENDER else PROBE_PLATFORMS
    )


def _migrate_entry_role_if_needed(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reclassify legacy entries whose device turns out to be an Xtender.

    v0.3.x created a config entry for every AE0B-advertising device, under
    the (incorrect) assumption that it was always a probe. v0.4.0's
    classifier can distinguish a BR500/Xtender rebroadcaster from a real
    probe by parsing the BLE local name. For entries missing CONF_ROLE,
    we do one-time classification against the most recently seen advert
    and update the entry's data in place if the device is actually an
    Xtender. Probes stay as-is (their default is probe).

    Called from async_setup_entry before coordinator instantiation. If the
    device isn't currently advertising, we can't classify yet and leave
    the entry as a probe; the next entry reload after discovery will catch
    it.
    """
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
        coordinator = XtenderCoordinator(hass, address, entry, registry)
    else:
        coordinator = MeatStickCoordinator(hass, address, entry=entry)
        # Probes register themselves with the shadow registry so Xtender
        # coordinators can route rebroadcast adverts back to them.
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
