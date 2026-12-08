"""Config flow for MeatStick BLE.

v0.4.0: Discovery now classifies each advertised device via
device_classifier.classify() and creates two kinds of config entries:

  - PROBE entries: the familiar "MeatStick Yellow (f169346)" kind, carrying
    sensor and cook-state entities for a real probe.
  - XTENDER entries: a status-only device representing a BR500/Xtender
    bridge. These do NOT get probe-style A/B/S/Ambient entities. Instead,
    they expose signal/model/shadowing diagnostics; the Xtender's
    AE0B rebroadcast data is routed to the probe entity it's shadowing
    (identified by StickMac).

Chargers (quiet dock adverts) continue to be filtered out.

Classification is done once at discovery time and persisted in
entry.data[CONF_ROLE] so platform setup can dispatch without re-sniffing
the advert. Existing entries without CONF_ROLE are assumed to be probes
(backward compatibility); a startup migration can upgrade stale entries
whose devices turn out to be Xtenders.
"""
from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.components.bluetooth import (
    BluetoothServiceInfoBleak,
    async_discovered_service_info,
)
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import callback

from .const import (
    CONF_COLOR,
    CONF_MODEL,
    CONF_ROLE,
    CONF_STICK_MAC,
    CONF_XTENDER_SDK,
    DOMAIN,
    MEATSTICK_ADVERT_SERVICE_UUID,
    ROLE_PROBE,
    ROLE_XTENDER,
)
from .device_classifier import (
    DeviceIdentity,
    DeviceRole,
    classify,
    is_meatstick_device,
)
from .parser import decode_advertisement


def _probe_metadata(info: BluetoothServiceInfoBleak) -> dict:
    """Pull color and model number from the first decoded advert."""
    payload = info.service_data.get(MEATSTICK_ADVERT_SERVICE_UUID)
    if not payload:
        return {}
    reading = decode_advertisement(payload)
    if reading is None:
        return {}
    return {
        CONF_COLOR: reading.color_name,
        CONF_MODEL: reading.model,
    }


def _entry_data(info: BluetoothServiceInfoBleak, ident: DeviceIdentity) -> dict:
    """Assemble the config-entry data payload for a classified device.

    Carries address + role + StickMac (where known) + decoded advert
    metadata. The role decides which platform set we register on startup.
    """
    data: dict[str, Any] = {
        CONF_ADDRESS: info.address,
        CONF_ROLE: ROLE_XTENDER if ident.role == DeviceRole.XTENDER else ROLE_PROBE,
    }
    if ident.stick_mac is not None:
        data[CONF_STICK_MAC] = ident.stick_mac
    if ident.xtender_sdk is not None:
        data[CONF_XTENDER_SDK] = ident.xtender_sdk
    data.update(_probe_metadata(info))
    return data


def _mac_tail(address: str) -> str:
    """Last 4 hex chars of a MAC (the last two octets), used to
    disambiguate same-named devices.

    An Xtender rebroadcasts the probe's BLE local name verbatim, so the
    device name and color metadata are identical to the probe's -- and
    the discovery UI shows two visually identical entries. Appending the
    MAC tail (last two octets) gives each a unique, short visual tag so
    the user can pick by hardware identity. Returned as a 4-char hex
    string; caller formats it as e.g. "a2:00".
    """
    return address.replace(":", "")[-4:].lower() if address else ""


def _device_label(info: BluetoothServiceInfoBleak, ident: DeviceIdentity) -> str:
    """Build a human-friendly title for a discovered device.

    Probe: "MeatStick Yellow (f169346) [a2:00]" — color + name + mac tail.
    Xtender: "MeatStick Xtender (f169346) [93:46]" where the parenthesized
             name is the StickMac the Xtender was shadowing at discovery.

    The MAC tail is appended on every label so when a probe and its Xtender
    shadow appear with byte-identical local names, they remain visually
    distinguishable in the discovery UI.
    """
    base_name = info.name or ""
    tail = _mac_tail(info.address)
    tail_suffix = f" [{tail[:2]}:{tail[2:]}]" if tail else ""
    if ident.role == DeviceRole.XTENDER:
        if base_name:
            return f"MeatStick Xtender ({base_name}){tail_suffix}"
        if ident.stick_mac:
            return f"MeatStick Xtender ({ident.stick_mac}){tail_suffix}"
        return f"MeatStick Xtender{tail_suffix}"

    color = _probe_metadata(info).get(CONF_COLOR)
    if color and base_name:
        return f"MeatStick {color} ({base_name}){tail_suffix}"
    if color:
        return f"MeatStick {color}{tail_suffix}"
    if base_name:
        return f"{base_name}{tail_suffix}"
    return f"MeatStick {info.address}"


class MeatStickConfigFlow(ConfigFlow, domain=DOMAIN):
    """Discover MeatStick devices via BLE and let the user add them."""

    VERSION = 1

    def __init__(self) -> None:
        self._discovered: dict[str, BluetoothServiceInfoBleak] = {}
        self._selected: BluetoothServiceInfoBleak | None = None

    @staticmethod
    @callback
    def async_get_options_flow(entry: ConfigEntry) -> OptionsFlow:
        return MeatStickOptionsFlow(entry)

    async def async_step_bluetooth(
        self, discovery_info: BluetoothServiceInfoBleak
    ) -> ConfigFlowResult:
        """Handle a Bluetooth discovery."""
        await self.async_set_unique_id(discovery_info.address)
        self._abort_if_unique_id_configured()
        if not is_meatstick_device(discovery_info):
            return self.async_abort(reason="not_supported")
        self._selected = discovery_info
        ident = classify(discovery_info)
        label = _device_label(discovery_info, ident)
        self.context["title_placeholders"] = {"name": label}
        return await self.async_step_bluetooth_confirm()

    async def async_step_bluetooth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm addition of a single discovered device."""
        assert self._selected is not None
        ident = classify(self._selected)
        label = _device_label(self._selected, ident)
        if user_input is not None:
            return self.async_create_entry(
                title=label,
                data=_entry_data(self._selected, ident),
            )
        return self.async_show_form(
            step_id="bluetooth_confirm",
            description_placeholders={"name": label},
        )

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manual add: pick from already-discovered MeatStick devices."""
        if user_input is not None:
            address = user_input[CONF_ADDRESS]
            await self.async_set_unique_id(address, raise_on_progress=False)
            self._abort_if_unique_id_configured()
            info = self._discovered[address]
            ident = classify(info)
            return self.async_create_entry(
                title=_device_label(info, ident),
                data=_entry_data(info, ident),
            )

        current = {entry.unique_id for entry in self._async_current_entries()}
        for info in async_discovered_service_info(self.hass, connectable=True):
            if info.address in current:
                continue
            if is_meatstick_device(info):
                self._discovered[info.address] = info

        if not self._discovered:
            return self.async_abort(reason="no_devices_found")

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_ADDRESS): vol.In(
                        {
                            addr: f"{_device_label(info, classify(info))} ({addr})"
                            for addr, info in self._discovered.items()
                        }
                    ),
                }
            ),
        )


class MeatStickOptionsFlow(OptionsFlow):
    """Per-entry settings.

    v0.4.3: the key setting here is the device role (probe vs xtender).
    Automatic classification can't reliably detect a BR500/Xtender that's
    rebroadcasting a probe's BLE local name verbatim, so we expose a
    manual toggle. Toggling the role rewrites CONF_ROLE on the entry's
    data (not just options) so the next setup picks the right coordinator
    class and platform set, then triggers a reload so the change takes
    effect immediately.
    """

    def __init__(self, entry: ConfigEntry) -> None:
        self._entry = entry

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        current_role = self._entry.data.get(CONF_ROLE, ROLE_PROBE)
        current_is_xtender = current_role == ROLE_XTENDER

        if user_input is not None:
            new_is_xtender = bool(user_input.get("is_xtender", current_is_xtender))
            new_role = ROLE_XTENDER if new_is_xtender else ROLE_PROBE
            if new_role != current_role:
                new_data = dict(self._entry.data)
                new_data[CONF_ROLE] = new_role
                self.hass.config_entries.async_update_entry(
                    self._entry, data=new_data
                )
                # Reload so the new role picks up the right coordinator +
                # platform set. Fire-and-forget: HA handles the lifecycle.
                self.hass.async_create_task(
                    self.hass.config_entries.async_reload(self._entry.entry_id)
                )
            return self.async_create_entry(title="", data={})

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        "is_xtender", default=current_is_xtender
                    ): bool,
                }
            ),
            description_placeholders={
                "address": self._entry.unique_id or "",
                "current_role": current_role,
            },
        )
