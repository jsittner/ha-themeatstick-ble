"""Cross-coordinator routing table for probe-to-Xtender data flow.

An Xtender's AE0B rebroadcast carries the same 14-byte payload as the
probe it's shadowing. In HA that advert lands at the Xtender coordinator
(because the BLE callback is keyed on MAC). But the DATA inside it belongs
to the probe entity, not the Xtender.

This registry is the join:

  - When a probe coordinator comes up, it registers itself under its own
    StickMac (the 4-hex-char id derived from its BLE local name).
  - When an Xtender coordinator receives an advert whose decoded content
    matches a known probe's StickMac, it forwards the data through this
    registry to the probe's coordinator.

Lookup is intentionally cheap: Xtender coordinators call lookup_probe() on
every advert, which is many times per second during a cook.

Thread-safety: all updates happen on the HA event loop; no locking needed.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Optional

from homeassistant.core import HomeAssistant

from .const import DOMAIN

if TYPE_CHECKING:  # pragma: no cover - type-checking only
    from .coordinator import MeatStickCoordinator


_REGISTRY_KEY = "xtender_registry"


class XtenderRegistry:
    """Probe-coordinator lookup by StickMac.

    Also tracks the most recent advert payload per Xtender so the
    xtender-coordinator can answer "which probe is this Xtender currently
    shadowing?" questions for diagnostic display, even when the registry
    lookup can't identify a matching probe (e.g. the probe isn't adopted
    in HA yet).
    """

    def __init__(self) -> None:
        self._probes_by_stick_mac: dict[str, "MeatStickCoordinator"] = {}
        # Address -> StickMac the Xtender was last observed shadowing.
        self._xtender_shadowing: dict[str, str] = {}

    def register_probe(self, stick_mac: str, coordinator: "MeatStickCoordinator") -> None:
        self._probes_by_stick_mac[stick_mac.lower()] = coordinator

    def unregister_probe(self, stick_mac: str) -> None:
        self._probes_by_stick_mac.pop(stick_mac.lower(), None)

    def lookup_probe(self, stick_mac: str) -> Optional["MeatStickCoordinator"]:
        if not stick_mac:
            return None
        return self._probes_by_stick_mac.get(stick_mac.lower())

    def note_xtender_shadowing(self, xtender_address: str, stick_mac: str) -> None:
        self._xtender_shadowing[xtender_address] = stick_mac.lower()

    def currently_shadowing(self, xtender_address: str) -> Optional[str]:
        return self._xtender_shadowing.get(xtender_address)


def get_xtender_registry(hass: HomeAssistant) -> XtenderRegistry:
    """Fetch the singleton registry for this HA instance.

    Lives on hass.data so unloaded entries don't drag it down and re-adds
    find the existing one.
    """
    domain_data = hass.data.setdefault(DOMAIN, {})
    reg = domain_data.get(_REGISTRY_KEY)
    if reg is None:
        reg = XtenderRegistry()
        domain_data[_REGISTRY_KEY] = reg
    return reg
