"""
Over the full budget with nothing left to shed: somebody has to be told.

Before v2.6.0 the milder sustained rule said "Unable to shed" and the worse
case, past the full budget, left only a log line. On the owner's install most
of the "no appliance left to shed" lines came from that silent case. The
notice is the one thing the balancer can still do there: somebody can switch
an appliance it does not manage off before the generator or the inverter
trips. One per overload, and not for a motor starting.
"""

from __future__ import annotations

import pytest

from custom_components.power_load_balancer.const import (
    NOTIFY_PROBLEM,
    RECORD_ONLY,
    SHED_LANDING_SECONDS,
    UNSHED_EPISODE_END_SECONDS,
    UNSHED_NOTICE_SECONDS,
)
from tests.conftest import (
    ARM_LEVEL,
    BUDGET,
    DOWNSTAIRS,
    MAIN_SENSOR,
    TANK_VA,
    UPSTAIRS,
    UPSTAIRS_POWER,
    balancer_of,
    feed,
    hold,
)
from tests.test_input_meter import (  # noqa: F401  (balancer_setup is a fixture)
    INPUT,
    _both,
    balancer_setup,
)

pytestmark = pytest.mark.usefixtures("live_timers")

OVER = BUDGET + 500


def _unable(hass) -> list[dict]:
    """Collect every "Unable to shed" entry from now on."""
    seen: list[dict] = []

    def _collect(event) -> None:
        if "Unable to shed" in event.data["message"]:
            seen.append(dict(event.data))

    hass.bus.async_listen("power_load_balancer_event", _collect)
    return seen


async def _tank_drawing(hass) -> None:
    hass.states.async_set(UPSTAIRS, "electric", {"operation_list": ["electric", "off"]})
    hass.states.async_set(UPSTAIRS_POWER, str(TANK_VA), {"unit_of_measurement": "W"})
    await hass.async_block_till_done()


async def test_it_is_said_once_the_overload_has_lasted(
    hass, world, clock, setup_balancer
):
    """As a problem, with the load and the budget it is over."""
    await setup_balancer()
    unable = _unable(hass)
    await hold(hass, OVER, UNSHED_NOTICE_SECONDS - 1, clock)
    assert unable == []
    await clock.advance(1)
    [entry] = unable
    assert entry["category"] == NOTIFY_PROBLEM
    assert entry["message"] == (
        "Unable to shed: 8501 W is over the budget of 8000 W and has been for "
        "30 s, with no appliance left to shed"
    )


async def test_a_meter_that_goes_on_reading_the_same_is_enough(
    hass, world, clock, setup_balancer
):
    """No reading changes, so no pass runs: the timer says it."""
    await setup_balancer()
    unable = _unable(hass)
    await feed(hass, OVER)
    await clock.advance(UNSHED_NOTICE_SECONDS + 1)
    assert len(unable) == 1


async def test_a_long_overload_is_said_once(hass, world, clock, setup_balancer):
    """Not again every 30 s, nor with every reading."""
    await setup_balancer()
    unable = _unable(hass)
    await hold(hass, OVER, 1800, clock)
    assert len(unable) == 1


async def test_a_motor_starting_is_not_an_overload(hass, world, clock, setup_balancer):
    """Over for less than the wait, again and again: nothing to act on."""
    await setup_balancer()
    unable = _unable(hass)
    for _ in range(6):
        await hold(hass, OVER, UNSHED_NOTICE_SECONDS - 10, clock)
        await hold(hass, 3000, 20, clock)
    assert unable == []


async def test_a_load_swinging_across_the_budget_is_one_overload(
    hass, world, clock, setup_balancer
):
    """Back within the budget for a minute or four is the same episode."""
    await setup_balancer()
    unable = _unable(hass)
    for _ in range(5):
        await hold(hass, OVER, 60, clock)
        await hold(hass, 3000, UNSHED_EPISODE_END_SECONDS - 60, clock)
    assert len(unable) == 1


async def test_the_next_overload_is_said_again(hass, world, clock, setup_balancer):
    """Five minutes within the budget end the episode."""
    await setup_balancer()
    unable = _unable(hass)
    await hold(hass, OVER, 60, clock)
    await hold(hass, 3000, UNSHED_EPISODE_END_SECONDS + 1, clock)
    await hold(hass, OVER, 60, clock)
    assert len(unable) == 2


async def test_the_quiet_time_is_counted_from_the_return_within_the_budget(
    hass, world, clock, setup_balancer
):
    """
    Hours over the budget are not quiet time.

    A dip of a minute after them does not end the episode.
    """
    await setup_balancer()
    unable = _unable(hass)
    await hold(hass, 3000, 600, clock)
    await hold(hass, OVER, 900, clock)
    await hold(hass, 3000, 60, clock)
    await hold(hass, OVER, 60, clock)
    assert len(unable) == 1


async def test_a_shed_that_is_enough_says_nothing(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """There was something left to shed, and it relieved the overload."""
    register_shed_platform(UPSTAIRS, DOWNSTAIRS)
    await setup_balancer()
    unable = _unable(hass)
    await _tank_drawing(hass)
    await hold(hass, OVER, 5, clock)
    assert world.count(UPSTAIRS, "shed") == 1
    hass.states.async_set(UPSTAIRS_POWER, "0", {"unit_of_measurement": "W"})
    await hold(hass, 5000, 120, clock)
    assert unable == []


async def test_after_the_last_shed_the_wait_starts_again(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """
    A shed gets its time to land before anybody is told it was not enough.

    20 s into an overload a tank that had dropped off the network is back, and
    is shed. Counted from the start of the overload the notice would come 10 s
    after that shed, with its drop not on the meter yet.
    """
    assert UNSHED_NOTICE_SECONDS > SHED_LANDING_SECONDS
    register_shed_platform(UPSTAIRS, DOWNSTAIRS)
    await setup_balancer()
    unable = _unable(hass)
    await _tank_drawing(hass)
    hass.states.async_set(UPSTAIRS, "unavailable")
    await hold(hass, OVER + TANK_VA, 20, clock)
    assert world.count(UPSTAIRS, "shed") == 0
    await _tank_drawing(hass)
    await feed(hass, OVER + TANK_VA + 5)
    assert world.count(UPSTAIRS, "shed") == 1
    await hold(hass, OVER + TANK_VA, 20, clock)
    assert unable == []
    await hold(hass, OVER + TANK_VA, 40, clock)
    assert len(unable) == 1


async def test_the_sustained_notice_does_not_repeat_it(
    hass, world, clock, setup_balancer
):
    """Back under the full budget and still too high: recorded, not sent."""
    await setup_balancer()
    unable = _unable(hass)
    await hold(hass, OVER, 60, clock)
    await hold(hass, ARM_LEVEL + 400, 240, clock)
    assert [entry["category"] for entry in unable] == [NOTIFY_PROBLEM, RECORD_ONLY]
    assert "effective budget" in unable[1]["message"]


async def test_the_sustained_notice_alone_is_still_a_problem(
    hass, world, clock, setup_balancer
):
    """And going on past the full budget is said as the worse case it is."""
    await setup_balancer()
    unable = _unable(hass)
    await hold(hass, ARM_LEVEL + 400, 240, clock)
    assert [entry["category"] for entry in unable] == [NOTIFY_PROBLEM]
    await hold(hass, OVER, 60, clock)
    assert [entry["category"] for entry in unable] == [NOTIFY_PROBLEM] * 2


async def test_without_the_sustained_rule_it_is_said_as_well(
    hass, world, clock, setup_balancer
):
    """The full budget is every install's; the sustained rule is an option."""
    await setup_balancer(sustained_shedding_enabled=False)
    unable = _unable(hass)
    await hold(hass, OVER, 60, clock)
    assert len(unable) == 1


async def test_a_meter_that_goes_dark_stops_the_wait(
    hass, world, clock, setup_balancer
):
    """No reading, no claim about the load. It starts again with the readings."""
    await setup_balancer()
    unable = _unable(hass)
    await hold(hass, OVER, 20, clock)
    hass.states.async_set(MAIN_SENSOR, "unavailable")
    await clock.advance(60)
    assert unable == []
    await hold(hass, OVER, 20, clock)
    assert unable == []
    await clock.advance(11)
    assert len(unable) == 1


@pytest.mark.parametrize(
    ("dark", "notices"),
    [(60, 1), (UNSHED_EPISODE_END_SECONDS - 5, 1), (UNSHED_EPISODE_END_SECONDS, 2)],
)
async def test_an_overload_after_a_long_outage_is_a_new_one(  # noqa: PLR0913, PLR0917
    hass, world, clock, setup_balancer, dark, notices
):
    """
    A dark meter brings no pass, so it could never end an episode.

    A short dropout in the middle of an overload is still the same one.
    """
    await setup_balancer()
    unable = _unable(hass)
    await hold(hass, OVER, 60, clock)
    hass.states.async_set(MAIN_SENSOR, "unavailable")
    await hass.async_block_till_done()
    await clock.advance(dark)
    await hold(hass, OVER, 60, clock)
    assert len(unable) == notices


async def test_switching_the_balancer_off_stops_the_wait_and_ends_the_episode(
    hass, world, clock, setup_balancer
):
    """Off, it watches nothing; on again, an overload is a new one."""
    entry = await setup_balancer()
    balancer = balancer_of(hass, entry)
    unable = _unable(hass)
    await hold(hass, OVER, 20, clock)
    balancer.set_enabled(False)
    await clock.advance(60)
    assert unable == []
    balancer.set_enabled(True)
    await hold(hass, OVER, 60, clock)
    assert len(unable) == 1
    balancer.set_enabled(False)
    balancer.set_enabled(True)
    await hold(hass, OVER, 60, clock)
    assert len(unable) == 2


async def test_unloading_stops_the_wait(hass, world, clock, setup_balancer):
    """A notice from a balancer that is gone would be about nothing."""
    entry = await setup_balancer()
    unable = _unable(hass)
    await hold(hass, OVER, 20, clock)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await clock.advance(60)
    assert unable == []


async def test_on_a_judged_supply_it_names_both_readings_and_both_limits(
    hass,
    world,
    clock,
    balancer_setup,  # noqa: F811
):
    """The notice sends someone to look, at the right pair of limits."""
    await balancer_setup(loads=(), supply_input=10)
    unable = _unable(hass)
    await _both(hass, 30, 27)
    await clock.advance(UNSHED_NOTICE_SECONDS + 1)
    [entry] = unable
    assert entry["message"] == (
        "Unable to shed: supply input 27.0 A, whole house 30.0 A is over the "
        "budget of 20.0 A (output limit 36.0 A) and has been for 30 s, with no "
        "appliance left to shed"
    )


async def test_with_its_input_lost_it_says_what_it_was_judged_on(
    hass,
    world,
    clock,
    balancer_setup,  # noqa: F811
):
    """Within both real limits, over on the fallback: no proof of an overload."""
    await balancer_setup(loads=(), supply_input=12, main=30)
    unable = _unable(hass)
    hass.states.async_set(INPUT, "unavailable")
    await hass.async_block_till_done()
    await clock.advance(UNSHED_NOTICE_SECONDS + 1)
    [entry] = unable
    assert entry["message"] == (
        "Unable to shed: 30.0 A is over the budget of 20.0 A and has been for "
        "30 s, with no appliance left to shed (judged on the whole house: the "
        "supply input cannot be read, so the supply itself may be within its "
        "limit)"
    )
