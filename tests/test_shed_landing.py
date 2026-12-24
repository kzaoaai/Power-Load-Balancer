"""
The drops a meter has still to show, judged together (`LandingHolds`).

The class is pure, so these run without Home Assistant. The numbers are
amps as a person reads them; the class does not care about the unit. The
scenarios that go through the balancer are in `test_no_looping.py` (the
main meter) and `test_input_meter.py` (a supply's input).
"""

from __future__ import annotations

import random

import pytest

from custom_components.power_load_balancer.const import (
    RESTORE_SETTLED_FRACTION,
    SHED_HOLD_FLOOR,
    SHED_LANDING_SECONDS,
)
from custom_components.power_load_balancer.shed_landing import LandingHolds

A = "switch.load_a"
B = "switch.load_b"
C = "switch.load_c"


def _two(start: float = 30.0) -> LandingHolds:
    """Hold 8.4 A and 5.4 A, both shed on a reading of `start` at time 0."""
    holds = LandingHolds()
    holds.add(A, 8.4, start, 0.0)
    holds.add(B, 5.4, start, 0.0)
    return holds


class _OneByOne:
    """
    The rule of v2.4.0: each hold against the reading at its own shed.

    Kept here to compare with. A hold ends once a reading is half its
    drop below that reading, or after SHED_LANDING_SECONDS.
    """

    def __init__(self) -> None:
        """Start with nothing held."""
        self.holds: dict[str, tuple[float, float, float]] = {}

    def add(self, entity_id: str, watts: float, reading: float, now: float) -> None:
        """Hold a drop against the reading it was shed on."""
        self.holds.pop(entity_id, None)
        if watts > 0:
            self.holds[entity_id] = (watts, reading, now)

    def drop(self, entity_id: str) -> None:
        """End a hold, landed or taken back."""
        self.holds.pop(entity_id, None)

    def observe(self, reading: float, now: float) -> None:
        """End the holds this reading shows, and the ones past their time."""
        for entity_id, (watts, shed_on, since) in list(self.holds.items()):
            shown = reading <= shed_on - watts * RESTORE_SETTLED_FRACTION
            if shown or now - since >= SHED_LANDING_SECONDS:
                del self.holds[entity_id]

    def pending(self, now: float) -> float:
        """Return what is still held."""
        for entity_id, (_, _, since) in list(self.holds.items()):
            if now - since >= SHED_LANDING_SECONDS:
                del self.holds[entity_id]
        return sum(watts for watts, _, _ in self.holds.values())


_ESTIMATE_OFF = (0.0, 0.0, 0.0, 0.0, -8.4, -5.4, -2.0, 3.0)
"""How far the figure a shed is noted on may stand from the last reading."""


def _judged(holds: LandingHolds, reading: float, now: float) -> float:
    """Return what a reading is judged as with the holds taken off."""
    holds.observe(reading, now)
    return reading - holds.pending(now)


def test_nothing_held_takes_nothing_off() -> None:
    """With no shed in flight the reading is judged as it stands."""
    holds = LandingHolds()
    assert not holds
    assert holds.pending(0.0) == 0.0
    assert holds.level is None
    assert holds.fall == 0.0
    assert holds.entities() == []
    assert holds.held(A) == 0.0
    assert A not in holds


def test_one_hold_is_held_in_full_until_the_meter_falls() -> None:
    """A shed the meter does not show yet is all still to come."""
    holds = LandingHolds()
    holds.add(A, 8.4, 25.0, 0.0)
    assert holds
    assert A in holds
    assert holds.entities() == [A]
    assert holds.held(A) == 8.4
    assert holds.level == 25.0
    assert holds.pending(1.0) == pytest.approx(8.4)


@pytest.mark.parametrize(("reading", "ended"), [(20.25, False), (20.0, True)])
def test_one_hold_ends_at_half_its_drop(reading: float, *, ended: bool) -> None:
    """Half the drop below the level is the shed landing; just short is not."""
    holds = LandingHolds()
    holds.add(A, 8.0, 24.0, 0.0)
    holds.observe(reading, 1.0)
    assert bool(holds) is not ended
    assert RESTORE_SETTLED_FRACTION == 0.5


def test_a_fall_short_of_half_the_drop_is_another_load_going_off() -> None:
    """
    All of the drop is still to come off the lower reading.

    Taken as the shed half landed, 3 A of the 8.4 A counted as given
    and 23 A was judged as 17.6 A. With the budget then lowered to
    16 A, a second appliance was shed for a load heading for 14.6 A.
    """
    holds = LandingHolds()
    holds.add(A, 8.4, 26.0, 0.0)
    assert _judged(holds, 23.0, 1.0) == pytest.approx(14.6)
    assert holds.fall == pytest.approx(3.0)
    assert holds.pending(1.0) == pytest.approx(8.4)
    assert _judged(holds, 24.0, 2.0) == pytest.approx(15.6)


def test_a_fall_counts_only_for_the_drops_it_is_half_of() -> None:
    """
    8.4 A and 5.4 A held: 3 A down can be the smaller landing, 2.5 A neither.

    At 27 A the 3 A counts and 10.8 A is still to come; at 27.5 A nothing
    counts and all 13.8 A is.
    """
    holds = _two()
    assert _judged(holds, 27.0, 1.0) == pytest.approx(27.0 - 10.8)
    assert _judged(holds, 27.5, 2.0) == pytest.approx(27.5 - 13.8)


def test_a_fall_counts_no_further_than_the_drops_it_can_be() -> None:
    """
    8.4 A and 2 A held, the meter 3.5 A down: the 2 A landed, no more.

    The other 1.5 A is short of half the 8.4 A, so it was another load
    going off, and 8.4 A is still to come off 26.5 A.
    """
    holds = LandingHolds()
    holds.add(A, 8.4, 30.0, 0.0)
    holds.add(B, 2.0, 30.0, 0.0)
    assert _judged(holds, 26.5, 1.0) == pytest.approx(26.5 - 8.4)
    assert holds.entities() == [A, B]


def test_the_first_of_two_landing_leaves_the_second_held() -> None:
    """
    One landing is not both.

    Judged one by one against the reading at its own shed, this fall
    ended both holds.
    """
    holds = _two()
    assert _judged(holds, 21.6, 1.0) == pytest.approx(16.2)
    assert holds.entities() == [A, B]
    assert holds.pending(1.0) == pytest.approx(5.4)


def test_the_second_of_two_landing_first_leaves_the_first_held() -> None:
    """The order of landing does not matter."""
    holds = _two()
    assert _judged(holds, 24.6, 1.0) == pytest.approx(16.2)
    assert holds.pending(1.0) == pytest.approx(8.4)


@pytest.mark.parametrize(("reading", "ended"), [(19.75, False), (19.5, True)])
def test_two_holds_end_at_their_sum_less_half_the_smallest(
    reading: float, *, ended: bool
) -> None:
    """
    8 A and 5 A held: 10.5 A below the level ends both.

    Half the larger drop off the sum would be 9 A, and 10.25 A below the
    level would already end them.
    """
    holds = LandingHolds()
    holds.add(A, 8.0, 30.0, 0.0)
    holds.add(B, 5.0, 30.0, 0.0)
    holds.observe(reading, 1.0)
    assert bool(holds) is not ended
    if ended:
        assert holds.level is None
        assert holds.pending(1.0) == 0.0


def test_a_flickering_reading_lands_nothing() -> None:
    """Up a step and back, again and again, is no fall at all."""
    holds = LandingHolds()
    holds.add(A, 8.4, 25.0, 0.0)
    for tick in range(1, 19):
        reading = 25.5 if tick % 2 else 25.0
        assert _judged(holds, reading, tick) == pytest.approx(reading - 8.4)
    assert holds.held(A) == 8.4


def test_swings_that_add_up_to_the_drop_land_nothing() -> None:
    """
    Only where the reading stands counts.

    Three swings of 3 A below the level are not 9 A of landing: added up
    step by step they ended an 8.4 A hold that had not landed.
    """
    holds = LandingHolds()
    holds.add(A, 8.4, 25.0, 0.0)
    for tick in range(1, 7):
        reading = 22.0 if tick % 2 else 25.0
        assert _judged(holds, reading, tick) == pytest.approx(reading - 8.4)
    assert A in holds


def test_a_dip_and_return_is_not_a_load_arriving() -> None:
    """
    A reading back at the level has all of the drop still to come.

    Counted from the lowest reading seen, the way back up from 21 A read
    as 4 A arriving and the judged load went from 16.6 A to 20.6 A.
    """
    holds = LandingHolds()
    holds.add(A, 8.4, 25.0, 0.0)
    assert _judged(holds, 21.0, 1.0) == pytest.approx(12.6)
    assert _judged(holds, 25.0, 2.0) == pytest.approx(16.6)
    assert holds.pending(2.0) == pytest.approx(8.4)


def test_a_rise_above_the_level_shows_at_once() -> None:
    """A load that arrives is not taken off what the sheds will give."""
    holds = _two()
    assert _judged(holds, 33.0, 1.0) == pytest.approx(33.0 - 13.8)
    assert holds.fall == 0.0


def test_a_landing_after_a_rise_counts_only_below_the_level() -> None:
    """
    The cost of one level: a rise hides as much of the landing that follows.

    3 A arrive (33 A), then Load A's 8.4 A leaves (24.6 A). The reading is
    5.4 A below the level, so 8.4 A is still held where 5.4 A is to come.
    """
    holds = _two()
    holds.observe(33.0, 1.0)
    assert _judged(holds, 24.6, 2.0) == pytest.approx(24.6 - 8.4)


def test_a_later_hold_on_a_fall_that_was_no_landing_counts_from_its_reading() -> None:
    """
    What fell before a shed is not that shed landing.

    Load A is shed at 30 A and another load goes off: 26 A, short of half
    its drop. Load B is shed on that reading. Counted from 30 A, the 4 A
    already gone would be most of Load B landing before it was sent.
    """
    holds = LandingHolds()
    holds.add(A, 8.4, 30.0, 0.0)
    holds.observe(26.0, 2.0)
    holds.add(B, 5.4, 26.0, 2.0)
    assert holds.level == 26.0
    assert holds.entities() == [A, B]
    assert holds.pending(2.0) == pytest.approx(13.8)
    assert _judged(holds, 23.0, 3.0) == pytest.approx(23.0 - 10.8)


def test_a_later_hold_after_a_landing_keeps_the_landing_counted() -> None:
    """
    A shed sent after another has landed needs a fall of its own.

    Load A's 8.4 A is in the reading (21.6 A) when Load C is shed: Load B
    and Load C are still to come, 9.4 A. One more ampere down is not half
    of Load C's 4 A, so it counts for Load B, the only hold it can be.
    Load C landing (17.6 A) leaves Load B's 5.4 A.
    """
    holds = _two()
    holds.observe(21.6, 1.0)
    holds.add(C, 4.0, 21.6, 2.0)
    assert holds.level == 30.0
    assert holds.pending(2.0) == pytest.approx(9.4)
    assert _judged(holds, 20.6, 3.0) == pytest.approx(20.6 - 8.4)
    assert _judged(holds, 17.6, 4.0) == pytest.approx(17.6 - 5.4)
    assert holds.entities() == [A, B, C]


def test_a_later_hold_needs_its_own_fall_before_the_holds_end() -> None:
    """
    The fall that came before a shed does not end its hold.

    4 A and 4 A have landed (32 A) when the 6 A appliance, shed with
    them and switched back on, is shed again. One of the first two is
    taken back and the other runs out, which leaves the level 4 A above
    the reading. That 4 A is past half of 6 A, but it fell before this
    shed: all 6 A is still to come.
    """
    holds = LandingHolds()
    holds.add(A, 6.0, 40.0, 0.0)
    holds.add(B, 4.0, 40.0, 0.0)
    holds.add(C, 4.0, 40.0, 0.0)
    holds.observe(32.0, 1.0)
    holds.add(A, 6.0, 32.0, 3.0)
    holds.forget(B)
    assert holds.pending(SHED_LANDING_SECONDS + 1.0) == pytest.approx(6.0)
    assert holds.entities() == [A]
    assert holds.fall == pytest.approx(4.0)


def test_a_hold_taken_out_moves_what_fell_before_a_later_one() -> None:
    """
    A landing that left the level no longer counts as fallen before.

    Load A (8.4 A) has landed when Load C (4 A) is shed, so Load C counts
    from 8.4 A down. Load A is then reported landed and the level goes
    down by its drop. Load C landing, 4 A below the new level, is its
    own landing, and Load B's 9 A is what is left.
    """
    holds = LandingHolds()
    holds.add(A, 8.4, 40.0, 0.0)
    holds.add(B, 9.0, 40.0, 0.0)
    holds.observe(31.6, 1.0)
    holds.add(C, 4.0, 31.6, 2.0)
    holds.landed(A)
    assert holds.level == pytest.approx(31.6)
    assert _judged(holds, 27.6, 3.0) == pytest.approx(27.6 - 9.0)


def test_a_hold_taken_out_takes_a_later_ones_reading_down_with_it() -> None:
    """
    A later shed sent before the first landed counts from below that landing.

    Load B is shed on 26 A, before Load A (8.4 A) has landed. Load A
    lands (17.6 A) and its time runs out, so the level is 17.6 A.
    Another 0.6 A down is not Load B landing: all 5.4 A is still to come.
    Counted from the 26 A it was shed on, any fall at all would count
    towards it.
    """
    holds = LandingHolds()
    holds.add(A, 8.4, 30.0, 0.0)
    holds.observe(26.0, 1.0)
    holds.add(B, 5.4, 26.0, 5.0)
    assert _judged(holds, 17.6, 6.0) == pytest.approx(17.6 - 5.4)
    assert _judged(holds, 17.0, SHED_LANDING_SECONDS) == pytest.approx(17.0 - 5.4)
    assert holds.entities() == [B]
    assert holds.level == pytest.approx(17.6)


def test_a_shed_noted_below_the_last_reading_is_no_reading() -> None:
    """
    The figure a later shed is noted on does not stand in for the meter.

    The balancer notes a shed on its estimate, which a shed of another
    kind may already have been taken off. Load A and Load B are held
    from 30 A and the meter still reads 30 A when Load C is shed on an
    estimate of 21.6 A. Nothing has landed: all three drops are still
    to come. Taken as a reading, the 21.6 A counted as Load A landed.
    """
    holds = LandingHolds()
    holds.add(A, 8.4, 30.0, 0.0)
    holds.add(B, 5.4, 30.0, 0.0)
    holds.observe(30.0, 1.0)
    holds.add(C, 3.0, 21.6, 2.0)
    assert holds.pending(2.0) == pytest.approx(16.8)
    assert holds.fall == 0.0
    assert holds.level == 30.0
    assert _judged(holds, 21.6, 3.0) == pytest.approx(21.6 - 8.4)


def test_a_shed_noted_above_the_last_reading_keeps_what_landed() -> None:
    """
    A turn-on raises the estimate; what the meter showed stays counted.

    Load A has landed (21.6 A from 30 A) when Load C is shed on an
    estimate of 25 A. Load B and Load C are still to come, 8.4 A. Taken
    as a reading, the 25 A read as Load A only part landed and 11.8 A
    was held.
    """
    holds = LandingHolds()
    holds.add(A, 8.4, 30.0, 0.0)
    holds.add(B, 5.4, 30.0, 0.0)
    holds.observe(21.6, 1.0)
    assert holds.pending(1.0) == pytest.approx(5.4)
    holds.add(C, 3.0, 25.0, 2.0)
    assert holds.pending(2.0) == pytest.approx(8.4)
    assert holds.fall == pytest.approx(8.4)


def test_a_later_hold_noted_above_a_fallen_meter_counts_from_the_meter() -> None:
    """
    What the meter had fallen by before a shed is not that shed landing.

    Load A (8.4 A) is held from 30 A and the meter reads 27 A: another
    load went off. A turn-on then raises the estimate to 31 A and Load B
    (5.4 A) is shed on it. Counted from the level, the 3 A already
    fallen was more than half of Load B and came off what was held the
    moment it was shed. It counts from the 27 A the meter reads.
    """
    holds = LandingHolds()
    holds.add(A, 8.4, 30.0, 0.0)
    holds.observe(27.0, 1.0)
    holds.add(B, 5.4, 31.0, 2.0)
    assert holds.pending(2.0) == pytest.approx(13.8)
    assert holds.level == 27.0
    assert _judged(holds, 24.2, 3.0) == pytest.approx(24.2 - 13.8 + 2.8)


def test_a_landing_that_met_no_test_is_lost_to_a_later_hold() -> None:
    """
    The known cost of a hold noted below the meter's reading.

    Load A (8.4 A) is held from 30 A. Load C (3 A) is noted on 21.6 A,
    an estimate another shed was taken off, and counts from there. It
    lands first (27 A): that fall meets no test, and Load B (5.4 A),
    shed on the 27 A, takes it out of the level as another load gone.
    All three land (13.2 A) and Load C's 3 A is still held. When Load
    A's and Load C's time is up their drops come out of the level, and
    Load B, landed long since, is held whole until its own time is up.
    """
    holds = LandingHolds()
    holds.add(A, 8.4, 30.0, 0.0)
    holds.add(C, 3.0, 21.6, 0.0)
    assert _judged(holds, 27.0, 1.0) == pytest.approx(27.0 - 11.4)
    holds.add(B, 5.4, 27.0, 1.0)
    assert holds.level == 27.0
    assert _judged(holds, 13.2, 2.0) == pytest.approx(13.2 - 3.0)
    assert _judged(holds, 13.2, SHED_LANDING_SECONDS - 0.1) == pytest.approx(13.2 - 3.0)
    assert holds.entities() == [A, C, B]
    assert _judged(holds, 13.2, SHED_LANDING_SECONDS + 0.5) == pytest.approx(13.2 - 5.4)
    assert holds.entities() == [B]
    assert _judged(holds, 13.2, SHED_LANDING_SECONDS + 1.0) == 13.2
    assert not holds


def test_a_hold_added_on_a_spike_leaves_the_level() -> None:
    """
    The end of a spike is not the shed it caused landing.

    Load B is shed on 33 A, a spike 3 A above the level. Back at 30 A
    nothing has landed: both drops are still to come. Each hold against
    the reading at its own shed, the 3 A back down ended Load B's hold.
    """
    holds = LandingHolds()
    holds.add(A, 8.4, 30.0, 0.0)
    holds.add(B, 5.4, 33.0, 1.0)
    assert holds.level == 30.0
    assert _judged(holds, 33.0, 2.0) == pytest.approx(33.0 - 13.8)
    assert _judged(holds, 30.0, 3.0) == pytest.approx(30.0 - 13.8)


def test_an_appliance_shed_again_gets_a_new_hold() -> None:
    """One appliance has one hold: the newer drop, time and place in line."""
    holds = _two()
    holds.add(A, 6.0, 28.0, 10.0)
    assert holds.entities() == [B, A]
    assert holds.held(A) == 6.0
    assert holds.level == 28.0
    holds.observe(28.0, SHED_LANDING_SECONDS)
    assert holds.entities() == [A]
    assert holds.pending(SHED_LANDING_SECONDS) == pytest.approx(6.0)


def test_the_only_appliance_shed_again_counts_from_its_new_reading() -> None:
    """The earlier shed's level goes with its hold."""
    holds = LandingHolds()
    holds.add(A, 8.4, 30.0, 0.0)
    holds.observe(27.0, 1.0)
    holds.add(A, 8.4, 27.0, 2.0)
    assert holds.level == 27.0
    assert holds.fall == 0.0
    assert _judged(holds, 22.9, 3.0) == pytest.approx(22.9 - 8.4)
    assert _judged(holds, 22.8, 4.0) == pytest.approx(22.8)


def test_a_hold_that_never_landed_is_judged_again_when_its_time_is_up() -> None:
    """The level goes down by its drop, and the reading stands above it."""
    holds = LandingHolds()
    holds.add(A, 8.4, 30.0, 0.0)
    holds.add(B, 5.4, 30.0, 5.0)
    assert _judged(holds, 30.0, SHED_LANDING_SECONDS - 0.01) == pytest.approx(16.2)
    assert _judged(holds, 30.0, SHED_LANDING_SECONDS) == pytest.approx(24.6)
    assert holds.entities() == [B]
    assert holds.level == pytest.approx(21.6)
    assert _judged(holds, 30.0, SHED_LANDING_SECONDS + 5) == pytest.approx(30.0)
    assert not holds
    assert holds.level is None


def test_an_expired_hold_that_had_landed_leaves_the_other_held() -> None:
    """
    The fall that was one shed landing must not end the other's hold.

    Load A has landed when its time runs out. With the level left at
    30 A, the 8.4 A fall was more than Load B's 5.4 A and ended its hold.
    """
    holds = LandingHolds()
    holds.add(A, 8.4, 30.0, 0.0)
    holds.add(B, 5.4, 30.0, 5.0)
    holds.observe(21.6, 6.0)
    assert _judged(holds, 21.6, SHED_LANDING_SECONDS) == pytest.approx(16.2)
    assert holds.entities() == [B]


def test_a_look_after_an_expiry_judges_the_holds_that_stay() -> None:
    """
    The smallest hold going can leave the rest covered.

    5.4 A and 8.4 A are held and the meter reads 10.5 A below the level,
    short of the 11.1 A that ends both. Load A's time runs out: 5.1 A
    below the new level is past half of Load B's 8.4 A, so nothing is
    held any more, with no new reading needed to say so.
    """
    holds = LandingHolds()
    holds.add(A, 5.4, 30.0, 0.0)
    holds.add(B, 8.4, 30.0, 5.0)
    holds.observe(19.5, 6.0)
    assert holds.pending(6.0) == pytest.approx(3.3)
    assert holds.pending(SHED_LANDING_SECONDS) == 0.0
    assert not holds


def test_a_hold_reported_landed_takes_its_drop_off_the_level() -> None:
    """The reading that showed it landing is not the other shed's landing."""
    holds = _two()
    holds.observe(21.6, 1.0)
    holds.landed(A)
    assert holds.entities() == [B]
    assert holds.level == pytest.approx(21.6)
    assert holds.pending(1.0) == pytest.approx(5.4)


def test_a_hold_reported_landed_before_the_meter_shows_it() -> None:
    """Its draw is judged again until the meter catches up."""
    holds = _two()
    holds.landed(A)
    assert _judged(holds, 30.0, 1.0) == pytest.approx(30.0 - 5.4)
    assert _judged(holds, 21.6, 2.0) == pytest.approx(21.6 - 5.4)


def test_the_holds_that_stay_are_judged_when_one_is_reported_landed() -> None:
    """Load A reported landed leaves Load B covered by the same reading."""
    holds = LandingHolds()
    holds.add(A, 5.4, 30.0, 0.0)
    holds.add(B, 8.4, 30.0, 0.0)
    holds.observe(19.5, 1.0)
    assert holds
    holds.landed(A)
    assert not holds
    assert holds.level is None


def test_the_last_hold_reported_landed_starts_afresh() -> None:
    """Nothing held means no level either."""
    holds = LandingHolds()
    holds.add(A, 8.4, 30.0, 0.0)
    holds.landed(A)
    assert not holds
    assert holds.level is None
    holds.landed(A)
    assert not holds


def test_a_forgotten_hold_leaves_the_level_where_it_is() -> None:
    """
    A shed that did not happen took nothing off the meter.

    The 3 A the meter fell could be the 5.4 A appliance landing while it
    was held. With that shed taken back it is short of half the 8.4 A,
    so another load went off and all 8.4 A is still to come.
    """
    holds = _two()
    holds.observe(27.0, 1.0)
    assert holds.pending(1.0) == pytest.approx(10.8)
    holds.forget(B)
    assert holds.entities() == [A]
    assert holds.level == 30.0
    assert holds.pending(1.0) == pytest.approx(8.4)


def test_forgetting_the_last_hold_starts_afresh() -> None:
    """The next shed counts from its own reading."""
    holds = LandingHolds()
    holds.add(A, 8.4, 30.0, 0.0)
    holds.observe(27.0, 1.0)
    holds.forget(A)
    assert not holds
    assert holds.level is None
    holds.forget(A)
    holds.add(B, 5.4, 22.0, 2.0)
    assert holds.level == 22.0
    assert holds.fall == 0.0
    assert holds.pending(2.0) == pytest.approx(5.4)


def test_the_first_hold_after_the_others_ended_counts_from_its_own_reading() -> None:
    """An old level is not carried into a new count."""
    holds = _two()
    holds.observe(16.2, 1.0)
    assert not holds
    holds.add(C, 4.0, 21.0, 2.0)
    assert holds.level == 21.0
    assert _judged(holds, 21.0, 3.0) == pytest.approx(17.0)


@pytest.mark.parametrize("watts", [0.0, -5.0, 3.6e-16, SHED_HOLD_FLOOR])
def test_a_drop_of_rounding_size_holds_nothing(watts: float) -> None:
    """
    What is left of a subtraction is not a shed.

    A hold of 3.6e-16 kept an earlier count's level alive, and the next
    real shed was then judged against a reading that was no longer the
    one it was shed on.
    """
    holds = LandingHolds()
    holds.add(A, watts, 30.0, 0.0)
    assert not holds
    assert holds.level is None


def test_a_drop_just_over_the_floor_is_held() -> None:
    """The floor is for rounding, not for small appliances."""
    holds = LandingHolds()
    holds.add(A, SHED_HOLD_FLOOR * 2, 30.0, 0.0)
    assert holds


def test_clear_forgets_everything() -> None:
    """Holds, level and reading all go."""
    holds = _two()
    holds.observe(25.0, 1.0)
    holds.clear()
    assert not holds
    assert holds.level is None
    assert holds.fall == 0.0
    assert holds.pending(2.0) == 0.0


def test_one_shed_in_flight_is_judged_as_it_always_was() -> None:
    """
    With one appliance the rule is the one of v2.4.0, to the reading.

    The same drop is held at every look and the hold ends on the same
    reading, whatever the meter does, also when the shed is taken back,
    reported landed or sent again, and when it is noted on an estimate
    that is not the meter's last reading.
    """
    rng = random.Random(20261224)  # noqa: S311
    for _ in range(3000):
        holds = LandingHolds()
        before = _OneByOne()
        now = 0.0
        reading = rng.uniform(10, 40)
        for _ in range(30):
            now += rng.choice([0.0, 0.5, 2.0, 5.0, 11.0])
            action = rng.random()
            if action < 0.2:
                watts = rng.choice([0.0, 2.0, 5.4, 8.4])
                noted = max(reading + rng.choice(_ESTIMATE_OFF), 0)
                holds.add(A, watts, noted, now)
                before.add(A, watts, noted, now)
            elif action < 0.25:
                holds.landed(A)
                before.drop(A)
            elif action < 0.3:
                holds.forget(A)
                before.drop(A)
            else:
                reading = max(reading + rng.choice([-8.4, -4.2, -2, -0.5, 0.5, 3]), 0)
                holds.observe(reading, now)
                before.observe(reading, now)
            assert holds.pending(now) == before.pending(now)
            assert bool(holds) is bool(before.holds)


def test_the_holds_never_take_less_off_a_reading_than_one_by_one() -> None:
    """
    Whatever the order of sheds, readings and reports.

    Judged together the holds may stand longer than each did by itself,
    never shorter: no reading is judged higher than v2.4.0 judged it, so
    nothing is shed that v2.4.0 would have spared. That holds for sheds
    noted on an estimate that is not the meter's last reading too (a
    sustained shed lowers it, a turn-on raises it). And the books add up:
    what is held is more than half the smallest drop and never more than
    the sum, no hold outlives SHED_LANDING_SECONDS past a look, and
    nothing held means no level.
    """
    rng = random.Random(20261224)  # noqa: S311
    names = [A, B, C]
    longer = 0
    for _ in range(3000):
        holds = LandingHolds()
        before = _OneByOne()
        now = 0.0
        reading = rng.uniform(10, 40)
        since: dict[str, float] = {}
        for _ in range(30):
            now += rng.choice([0.0, 0.5, 2.0, 5.0, 11.0])
            action = rng.random()
            name = rng.choice(names)
            if action < 0.3:
                watts = rng.choice([0.0, 2.0, 5.4, 8.4])
                noted = max(reading + rng.choice(_ESTIMATE_OFF), 0)
                holds.add(name, watts, noted, now)
                before.add(name, watts, noted, now)
                since.pop(name, None)
                if watts > SHED_HOLD_FLOOR:
                    since[name] = now
            elif action < 0.4:
                holds.landed(name)
                before.drop(name)
            elif action < 0.45:
                holds.forget(name)
                before.drop(name)
            else:
                reading = max(reading + rng.choice([-8.4, -5.4, -2, -0.5, 0.5, 3]), 0)
                holds.observe(reading, now)
                before.observe(reading, now)
            pending = holds.pending(now)
            one_by_one = before.pending(now)
            assert pending >= one_by_one - 1e-9
            longer += pending > one_by_one + 1e-9
            held = [holds.held(entity) for entity in holds.entities()]
            if not held:
                assert pending == 0.0
                assert holds.level is None
                continue
            assert holds.level is not None
            assert min(held) * RESTORE_SETTLED_FRACTION < pending <= sum(held) + 1e-9
            for entity in holds.entities():
                assert now - since[entity] < SHED_LANDING_SECONDS
    assert longer > 1000
