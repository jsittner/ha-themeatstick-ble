"""Pure predicates for cook-state binary sensors.

These are split out so they can be unit-tested without pulling in Home
Assistant imports. The binary_sensor platform wraps them.

Each predicate takes a `state` object with the attributes used; in production
that's the MeatStickCoordinator, in tests it can be any duck-typed object.
"""
from __future__ import annotations

from typing import Optional, Protocol


class CookState(Protocol):
    cook_active: bool
    target_internal: float
    early_warning_offset: float
    ambient_min: float
    ambient_max: float

    @property
    def internal_a(self) -> Optional[float]: ...

    @property
    def ambient(self) -> Optional[float]: ...


def target_reached(
    cook_active: bool,
    internal_a: Optional[float],
    target_internal: float,
) -> Optional[bool]:
    """True when A >= target_internal and a cook is running.

    Returns None if there's no reading yet (sensor shows Unavailable).
    Returns False when cook is off, even if A is already above target --
    so sitting at ambient on the counter isn't a constant alert.
    """
    if not cook_active:
        return False
    if internal_a is None:
        return None
    return internal_a >= target_internal


def early_warning_reached(
    cook_active: bool,
    internal_a: Optional[float],
    target_internal: float,
    early_warning_offset: float,
) -> Optional[bool]:
    if not cook_active:
        return False
    if internal_a is None:
        return None
    threshold = target_internal - early_warning_offset
    return internal_a >= threshold


def ambient_in_range(
    cook_active: bool,
    ambient: Optional[float],
    ambient_min: float,
    ambient_max: float,
) -> Optional[bool]:
    """True when ambient is within [min, max]. Off-cook returns True
    (no problem to report when nothing's cooking)."""
    if not cook_active:
        return True
    if ambient is None:
        return None
    return ambient_min <= ambient <= ambient_max
