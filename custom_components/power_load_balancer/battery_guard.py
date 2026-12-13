"""
Battery protection: when to turn every balanced appliance off, and when to stop.

The balancer's other rules answer a load that is too high now. This one
answers a battery that is running low: a level is an amount of energy, and
shedding one appliance does not bring it back, so nothing is stepped through.
At or below the cutoff every balanced appliance goes off, and stays off until
the battery is back above the cutoff by a margin or a supply (a grid, a
generator) carries the house.

This module only decides. It reads no entity and switches nothing: the
balancer hands it the level, whether a supply carries the house and the time,
and acts on what it answers. Held is the one piece of state that must survive
a restart, and the balancer saves it with the sheds.
"""

from __future__ import annotations

import math
from typing import Any

from .const import (
    BATTERY_ARMING_SECONDS,
    BATTERY_CUTOFF_MAX_PERCENT,
    BATTERY_CUTOFF_MIN_PERCENT,
    BATTERY_RESTORE_MARGIN_PERCENT,
)

TRIP = "trip"
SWEEP = "sweep"
RELEASE = "release"

RELEASED_BY_SUPPLY = "supply"
RELEASED_BY_LEVEL = "level"
RELEASED_BY_SWITCH = "switch"

_FULL_PERCENT = 100.0


def battery_level(raw: Any) -> float | None:
    """
    Return a battery level in percent, or None when it cannot be believed.

    Unknown, unavailable, text and anything outside 0 to 100 are no reading
    at all. A believable 0 is taken as it comes: the arming dwell, not this,
    rides out a battery that reports 0 % for one poll.
    """
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value) or not 0.0 <= value <= _FULL_PERCENT:
        return None
    return value


def clamp_cutoff(value: Any, default: float) -> float:
    """Return a cutoff within the range the slider offers, else the default."""
    try:
        cutoff = float(value)
    except (TypeError, ValueError):
        return float(default)
    if not math.isfinite(cutoff):
        return float(default)
    return min(max(cutoff, BATTERY_CUTOFF_MIN_PERCENT), BATTERY_CUTOFF_MAX_PERCENT)


class BatteryGuard:
    """Decide when the battery holds the balanced appliances off."""

    def __init__(self, *, cutoff: float, armed: bool = True) -> None:
        """Start released, with no low reading seen yet."""
        self.cutoff = float(cutoff)
        self.armed = armed
        self.held = False
        self.released_by: str | None = None
        self._low_since: float | None = None
        self._supply_since: float | None = None

    @property
    def restore_level(self) -> float:
        """Return the level at which a held house is given back."""
        return min(self.cutoff + BATTERY_RESTORE_MARGIN_PERCENT, _FULL_PERCENT)

    def evaluate(self, level: float | None, *, supply: bool, now: float) -> str | None:
        """
        Take the state of things now; return TRIP, SWEEP, RELEASE or None.

        Switched off, or with a supply carrying the house, nothing is held
        and nothing counts toward a trip: the appliances are not running off
        the battery, or the owner said not tonight. A level that cannot be
        believed changes nothing either way, and breaks the dwell: the
        cutoff must be seen held for the whole of it.

        SWEEP is every further dwell a held house spends at or below the
        cutoff: time to look for an appliance that is on all the same.

        A held house is given back to a supply only once the supply has been
        seen for the whole dwell, as a trip waits for the cutoff: one reading
        of a supply was as often a flip of the source, and the appliances
        came back onto a battery still carrying the house.
        """
        if not self.armed:
            return self._release(RELEASED_BY_SWITCH)
        if supply:
            if self.held and level is not None and level >= self.restore_level:
                return self._release(RELEASED_BY_LEVEL)
            return self._supply_seen(now)
        self._supply_since = None
        if level is None:
            self._low_since = None
            return None
        if self.held and level >= self.restore_level:
            return self._release(RELEASED_BY_LEVEL)
        return self._count_toward_trip(level, now)

    def _count_toward_trip(self, level: float, now: float) -> str | None:
        """
        Count a believable reading toward the dwell; act once it is over.

        The next dwell starts at once, so a house that stays at or below the
        cutoff is looked at again every dwell without waiting for a reading.
        """
        if level > self.cutoff:
            self._low_since = None
            return None
        if self._low_since is None:
            self._low_since = now
        if now - self._low_since < BATTERY_ARMING_SECONDS:
            return None
        self._low_since = now
        if self.held:
            return SWEEP
        self.held = True
        self.released_by = None
        return TRIP

    def _supply_seen(self, now: float) -> str | None:
        """Count a supply toward the release of a hold; nothing trips meanwhile."""
        if not self.held:
            return self._release(RELEASED_BY_SUPPLY)
        self._low_since = None
        if self._supply_since is None:
            self._supply_since = now
        if now - self._supply_since < BATTERY_ARMING_SECONDS:
            return None
        return self._release(RELEASED_BY_SUPPLY)

    def stand_down(self) -> bool:
        """
        Stop holding and forget any dwell; return whether it was holding.

        For a balancer that is switched off as a whole: it holds nothing.
        """
        return self._release(RELEASED_BY_SWITCH) == RELEASE

    def _release(self, by: str) -> str | None:
        """Stop holding, if holding; a dwell under way is dropped."""
        self._low_since = None
        self._supply_since = None
        if not self.held:
            return None
        self.held = False
        self.released_by = by
        return RELEASE

    def seconds_to_trip(self, now: float) -> float | None:
        """Return how long until a dwell under way trips, None without one."""
        if self._low_since is None:
            return None
        return max(BATTERY_ARMING_SECONDS - (now - self._low_since), 0.0)

    def seconds_to_next_look(self, now: float) -> float | None:
        """Return how long until a trip or a supply's release is due, if any."""
        waits = [
            BATTERY_ARMING_SECONDS - (now - since)
            for since in (self._low_since, self._supply_since)
            if since is not None
        ]
        return max(min(waits), 0.0) if waits else None

    def snapshot(self, now: float) -> dict[str, Any]:
        """Return the guard's state for diagnostics."""
        return {
            "armed": self.armed,
            "cutoff_percent": self.cutoff,
            "restore_percent": self.restore_level,
            "held": self.held,
            "released_by": self.released_by,
            "low_for_seconds": (
                round(now - self._low_since) if self._low_since is not None else None
            ),
            "supply_for_seconds": (
                round(now - self._supply_since)
                if self._supply_since is not None
                else None
            ),
        }
