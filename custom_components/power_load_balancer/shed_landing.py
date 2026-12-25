"""
Sheds sent whose drop a meter does not show yet.

Pure bookkeeping: it reads no state and no clock. The balancer hands it
the meter's readings and the time, once for the main meter (through the
appliance controller) and once for a supply's input.
"""

from __future__ import annotations

from .const import RESTORE_SETTLED_FRACTION, SHED_HOLD_FLOOR, SHED_LANDING_SECONDS


class LandingHolds:
    """
    The drops one meter has still to show, judged together.

    A shed sent is not in the meter until the appliance has reacted and
    the meter has reported again, so its drop is held off the reading
    meanwhile. A hold used to end once the meter read half its drop
    below the reading it was shed on, each hold judged by itself. Two
    sheds sent in one pass share that reading, so the first one landing
    ended the second hold too, with its appliance still drawing, and a
    third appliance was shed for it.

    Each hold keeps that test. What is new is that a fall is spent
    once. The holds share one level, the reading the first of them was
    shed on, and the fall is how far the meter reads below it. What is
    still to come off is the sum of the drops held, less the part of
    the fall that is sheds landing:

    - A fall counts no further than the drops whose own test it meets,
      half the drop below the reading the shed counts from. Short of
      half the smallest it counts for nothing: another load went off,
      and the whole of every drop is still to come.
    - All holds end together once every test is met and the fall
      reaches their sum less half the smallest.
    - Only the meter's reading as it stands counts, never the figure
      a later shed was noted on. A reading that dips and
      comes back was another load going off and on. With every step
      down added up, a reading flickering by one step of its sensor
      melted a hold in seconds; counted from the lowest reading seen,
      the way back up from a dip read as a load arriving. Each shed an
      appliance for nothing.
    - A rise shows in the judged load at once: the drops held come off
      the reading, never off the level.

    So for a shed that is the only one in flight from the moment it is
    sent until it ends, what comes off a reading is exactly what the
    old rule took (a drop no larger than SHED_HOLD_FLOOR aside, which
    holds nothing). And whatever else is in flight, the holds never
    take less off a reading than the old rule did: no appliance is shed
    that it would have spared.

    A hold also ends by itself when it is SHED_LANDING_SECONDS old. That
    lowers the level by its drop, on the reckoning that it landed: if it
    did not, the reading stands above the new level and its draw is
    judged again. Nothing but the meter and the time counts as a shed
    landing; one taken back is forgotten (`forget`).

    Where this differs from the old rule it holds more, never less,
    for no longer than SHED_LANDING_SECONDS from the last shed. So a
    needed shed can be judged late:

    - A load that arrives after one of several sheds has landed takes
      the reading back above that shed's test, and its drop is held
      again as if it had not landed. What is hidden is up to the drops
      already landed, which can be more than the load. It lasts until
      the holds end, and the other sheds landing ends them only if the
      load is no more than half the smallest drop.
    - A landing that follows a rise counts only as far as it goes below
      the level.
    - A hold that has had another beside it counts from the shared
      level and the meter's last reading, which is never above the
      figure it was noted on, where the old rule counted it from. It
      can so stand to the end of its time where the old rule ended it,
      also once it is alone again: after a later shed on a fall that
      was no landing, after a hold beside it has run out, or when it
      was itself noted above the reading. Where a hold runs out after
      another shed's landing, that one stays held until its own time
      is up: the reading cannot say whose fall it was.
    - A hold noted on an estimate below the meter's reading counts from
      there. If it lands before whatever cut the estimate and the
      reading stays above every hold's test, that fall counts for
      nothing, and a later shed takes it out of the level as another
      load gone: the hold can stand to the end of its time with every
      shed landed.

    What the old rule got wrong the other way is unchanged: a fall of
    half a drop by another load still ends a lone hold with its
    appliance drawing, and so does the time limit on a slow appliance.
    With several held, another load going off as one of them lands
    counts towards the drops still to come, and that much less is held
    than will still come off: the reading cannot say whose fall it was.

    `__bool__` does not look at the clock: a hold past its time still
    counts as held until the next look (`observe`, `pending`). The old
    rule let a hold run out only when asked what is pending, not at a
    reading.
    """

    def __init__(self) -> None:
        """Start with nothing held."""
        self._holds: dict[str, dict[str, float]] = {}
        self._level: float | None = None
        self._reading: float | None = None

    def __bool__(self) -> bool:
        """Return True while any shed is held."""
        return bool(self._holds)

    def __contains__(self, entity_id: object) -> bool:
        """Return True while this appliance's shed is held."""
        return entity_id in self._holds

    @property
    def level(self) -> float | None:
        """Return the level the meter's fall is counted from."""
        return self._level

    @property
    def fall(self) -> float:
        """Return how far the meter last read below that level."""
        if self._level is None or self._reading is None:
            return 0.0
        return max(self._level - self._reading, 0.0)

    def entities(self) -> list[str]:
        """Return the appliances held, oldest first."""
        return list(self._holds)

    def held(self, entity_id: str) -> float:
        """Return the drop held for an appliance, 0 if none is."""
        hold = self._holds.get(entity_id)
        return hold["watts"] if hold else 0.0

    def add(self, entity_id: str, watts: float, reading: float, now: float) -> None:
        """
        Hold a shed's drop; an appliance shed again gets a new hold.

        The first hold sets the level to the reading it was shed on. A
        later one, shed on a reading below the level, keeps of that fall
        only what counts as sheds landing, and remembers it as fallen
        before its time: the rest was another load going off, and none
        of it may count towards the new shed landing. The level never
        moves up: the end of a spike that caused the shed would then
        count as that shed landing. A drop no larger than
        SHED_HOLD_FLOOR holds nothing.

        The figure a shed is noted on says where its hold counts from.
        It is a reading of the meter only for the first hold, which has
        nothing else to go by: the balancer notes a shed on its
        estimate, which a sustained shed has lowered and a turn-on
        raised since the meter last reported. Taken as a reading, a
        lowered estimate counted as the earlier sheds landing, and an
        appliance was shed for a house heading under its budget. A
        later hold counts from that figure or from the meter's last
        reading, whichever is lower: what the meter had already fallen
        by cannot be this shed landing either.
        """
        self.forget(entity_id)
        if watts <= SHED_HOLD_FLOOR:
            return
        before = 0.0
        if self._level is None or self._reading is None:
            self._level = reading
            self._reading = reading
        else:
            counted_from = min(reading, self._reading)
            if counted_from < self._level:
                before = self._landing(counted_from)
                if before < self._level - counted_from:
                    self._level = counted_from + before
        self._holds[entity_id] = {"watts": watts, "since": now, "before": before}

    def forget(self, entity_id: str) -> None:
        """
        Drop the hold of a shed that did not happen; the level stays.

        The holds that stay are judged at the next look (`observe`,
        `pending`), which first takes out any that are past their time.
        """
        self._holds.pop(entity_id, None)
        if not self._holds:
            self.clear()

    def observe(self, reading: float, now: float) -> None:
        """Take a reading of the meter the holds are for."""
        self._expire(now)
        if not self._holds:
            self.clear()
            return
        self._reading = reading
        self._settle()

    def pending(self, now: float) -> float:
        """Return what the meter has still to show."""
        self._expire(now)
        self._settle()
        if not self._holds or self._reading is None:
            return 0.0
        held = sum(hold["watts"] for hold in self._holds.values())
        return held - self._landing(self._reading)

    def clear(self) -> None:
        """Forget every hold, the level and the reading."""
        self._holds.clear()
        self._level = None
        self._reading = None

    def _shows(self, hold: dict[str, float], reading: float) -> bool:
        """
        Return whether a reading can be this hold's shed landing.

        The test each hold had by itself: half its drop below the
        reading it counts from, which is the level less what had fallen
        before its shed.
        """
        if self._level is None:
            return False
        counted_from = self._level - hold["before"]
        return reading <= counted_from - hold["watts"] * RESTORE_SETTLED_FRACTION

    def _landing(self, reading: float) -> float:
        """
        Return how much of the fall to a reading is sheds landing.

        No more than the drops whose own test the reading meets: the
        rest, and all of a fall that meets none, was another load going
        off.
        """
        if self._level is None:
            return 0.0
        shown = sum(
            hold["watts"] for hold in self._holds.values() if self._shows(hold, reading)
        )
        return min(max(self._level - reading, 0.0), shown)

    def _take_out(self, entity_id: str) -> None:
        """
        Remove a hold and lower the level by its drop.

        What a later hold counts as fallen before its time goes down
        with it: that fall was this drop, and it is out of the level
        now.
        """
        hold = self._holds.pop(entity_id, None)
        if hold is None or self._level is None:
            return
        self._level -= hold["watts"]
        for other in self._holds.values():
            other["before"] = max(other["before"] - hold["watts"], 0.0)

    def _expire(self, now: float) -> None:
        """Take out the holds that are SHED_LANDING_SECONDS old."""
        for entity_id, hold in list(self._holds.items()):
            if now - hold["since"] >= SHED_LANDING_SECONDS:
                self._take_out(entity_id)

    def _settle(self) -> None:
        """End every hold once the reading shows all but half the smallest."""
        if not self._holds or self._level is None or self._reading is None:
            if not self._holds:
                self.clear()
            return
        reading = self._reading
        held = [hold["watts"] for hold in self._holds.values()]
        covered = sum(held) - min(held) * RESTORE_SETTLED_FRACTION
        if reading <= self._level - covered and all(
            self._shows(hold, reading) for hold in self._holds.values()
        ):
            self.clear()
