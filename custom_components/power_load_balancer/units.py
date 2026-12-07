"""
The unit the balancer counts in, and the conversions at its edges.

In power mode everything is watts (VA counted alike), as in every release
before 2.2. In current mode the main meter and the budgets are amps, and each
appliance figure becomes amps at the voltage the appliance gets.

The balancing code never changes unit. It works in engine units: watts in
power mode, amps x NOMINAL_VOLTAGE in current mode. Every fraction, margin and
percentage therefore keeps its meaning, an equivalence run at 230 V decides
exactly as power mode does, and conversion happens only at the edges: meter
readings, budgets, appliance readings and sizes, learned readings and the
numbers shown to people.
"""

from __future__ import annotations

import logging
import math
from typing import TYPE_CHECKING, Any

from .const import (
    LEARN_RUNNING_FLOOR_WATT,
    LOAD_CONSTANT_POWER,
    NOMINAL_VOLTAGE,
    VOLTAGE_MAX_VALID,
    VOLTAGE_MIN_VALID,
)
from .validation import convert_current_to_amps, convert_power_to_watts

if TYPE_CHECKING:
    from homeassistant.core import State

_LOGGER = logging.getLogger(__name__)


class UnitModel:
    """Convert between what sensors and people use and the engine's unit."""

    def __init__(
        self, *, current_mode: bool = False, fallback_voltage: float = NOMINAL_VOLTAGE
    ) -> None:
        """Start with no voltage reading: the fallback stands in until one."""
        self.current_mode = current_mode
        self._fallback = (
            float(fallback_voltage)
            if VOLTAGE_MIN_VALID <= float(fallback_voltage) <= VOLTAGE_MAX_VALID
            else NOMINAL_VOLTAGE
        )
        self._voltage: float | None = None

    @property
    def unit(self) -> str:
        """Return the unit people see: A in current mode, W otherwise."""
        return "A" if self.current_mode else "W"

    @property
    def voltage(self) -> float:
        """Return the last good voltage reading, else the fallback."""
        return self._voltage if self._voltage is not None else self._fallback

    @property
    def has_voltage_reading(self) -> bool:
        """Return whether a valid voltage reading has arrived."""
        return self._voltage is not None

    def update_voltage(self, raw: Any) -> bool:
        """
        Take a voltage reading if it is believable; return whether it was.

        Anything that is not a finite number between VOLTAGE_MIN_VALID and
        VOLTAGE_MAX_VALID is ignored, so an outage reading 0 V, a sensor in mV
        or an unavailable state keeps the last good reading in force.
        """
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return False
        if not math.isfinite(value) or not (
            VOLTAGE_MIN_VALID <= value <= VOLTAGE_MAX_VALID
        ):
            return False
        self._voltage = value
        return True

    def meter(self, value: float, state: State) -> float:
        """Return a main meter reading in engine units."""
        if self.current_mode:
            return convert_current_to_amps(value, state) * NOMINAL_VOLTAGE
        return convert_power_to_watts(value, state)

    def budget(self, value: float) -> float:
        """Return a budget given in the configured unit in engine units."""
        return float(value) * NOMINAL_VOLTAGE if self.current_mode else float(value)

    def to_display(self, engine: float) -> float:
        """Return an engine figure in the configured unit."""
        return engine / NOMINAL_VOLTAGE if self.current_mode else engine

    def fmt(self, engine: float) -> str:
        """Return an engine figure as people read it: '38.0 A' or '8740 W'."""
        if self.current_mode:
            return f"{engine / NOMINAL_VOLTAGE:.1f} A"
        return f"{round(engine)} W"

    def live(self, watts: float, amps: float | None = None) -> float:
        """
        Return a running appliance's draw in engine units.

        Its own current reading where it has one and its watts say it is
        running (the learner's floor); otherwise its watts at the voltage it
        gets, which is its current whatever kind of load it is. A current
        sensor can lag its power sensor: a shed AC's cloud reading held its
        last amps for two minutes after its watts read 0, which would make the
        shed look as if it had failed. It lags a start the same way, so its
        reading never counts for less than the watts do: apparent power is
        not below active power, and a running appliance read as 0 A.
        """
        if not self.current_mode:
            return watts
        from_watts = watts * NOMINAL_VOLTAGE / self.voltage
        if amps is not None and watts >= LEARN_RUNNING_FLOOR_WATT:
            return max(amps * NOMINAL_VOLTAGE, from_watts)
        return from_watts

    def reference(self, watts: float, load_type: str) -> float:
        """
        Return a size in watts (nameplate or learned) in engine units.

        The size is what the appliance draws at NOMINAL_VOLTAGE. A resistive
        load's current falls in step with the voltage; a constant-power load's
        rises as the voltage falls.
        """
        if not self.current_mode:
            return watts
        if load_type == LOAD_CONSTANT_POWER:
            return watts * NOMINAL_VOLTAGE / self.voltage
        return watts * self.voltage / NOMINAL_VOLTAGE

    def nominal(self, engine: float, load_type: str) -> float:
        """
        Return a draw seen now as the size it is at NOMINAL_VOLTAGE.

        The reverse of reference: what is kept of a shed appliance's draw, so
        that the voltage it returns to, not the one it was shed at, decides
        what restoring it costs.
        """
        if not self.current_mode:
            return engine
        if load_type == LOAD_CONSTANT_POWER:
            return engine * self.voltage / NOMINAL_VOLTAGE
        return engine * NOMINAL_VOLTAGE / self.voltage

    @staticmethod
    def rated(amps: float) -> float:
        """Return a rated current in engine units (amps x nominal voltage)."""
        return amps * NOMINAL_VOLTAGE

    def learn(self, watts: float, load_type: str) -> float:
        """
        Return a running reading as it should be learned.

        In current mode a resistive load's reading is scaled to what it would
        draw at NOMINAL_VOLTAGE, so a sag does not shrink what is learned.
        A constant-power load draws the same watts at any voltage. A reading
        below the learner's running floor is left as it is: scaled up, a
        standby draw taken in a sag would pass for a running one.
        """
        if not self.current_mode or load_type == LOAD_CONSTANT_POWER:
            return watts
        if watts < LEARN_RUNNING_FLOOR_WATT:
            return watts
        ratio = NOMINAL_VOLTAGE / self.voltage
        return watts * ratio * ratio

    def snapshot(self) -> dict[str, Any]:
        """Return the unit state for diagnostics."""
        return {
            "unit": self.unit,
            "voltage": self.voltage,
            "voltage_from_sensor": self.has_voltage_reading,
            "fallback_voltage": self._fallback,
        }
