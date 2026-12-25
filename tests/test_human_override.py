"""
Someone wants hot water while the balancer is holding a tank off.

The appliance clears its own shed when a person asks for heat, and it does so
without changing the mode it reports -- the shed and the release look
identical from the outside except for one attribute. Anything that watches
only the reported mode sees no change at all, and then acts on a picture of
the house that is a shed out of date.
"""

from __future__ import annotations

import pytest

from custom_components.power_load_balancer.const import SHED_LANDING_SECONDS
from tests.conftest import (
    ARM_LEVEL,
    DOWNSTAIRS,
    DOWNSTAIRS_POWER,
    TANK_VA,
    UPSTAIRS,
    UPSTAIRS_POWER,
    balancer_of,
    feed,
    hold,
    ladder,
)


async def _shed_the_upstairs_tank(hass, clock, world) -> None:
    hass.states.async_set(UPSTAIRS, "electric", {"operation_list": ["electric", "off"]})
    hass.states.async_set(UPSTAIRS_POWER, str(TANK_VA), {"unit_of_measurement": "W"})
    await hold(hass, ARM_LEVEL + 60, 75, clock)
    assert ("generic_water_heater", "shed") in world.of(UPSTAIRS)
    # Shedding worked: the tank stops drawing and the house falls back.
    hass.states.async_set(UPSTAIRS_POWER, "0", {"unit_of_measurement": "W"})
    await hold(hass, ARM_LEVEL - TANK_VA, 30, clock)


def _clear_shed_by_hand(hass) -> None:
    """Ask for heat by hand; the appliance drops the shed, mode unchanged."""
    state = hass.states.get(UPSTAIRS)
    attributes = dict(state.attributes)
    attributes["load_shed"] = False
    hass.states.async_set(UPSTAIRS, state.state, attributes)


async def test_clearing_a_shed_by_hand_is_noticed(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """The balancer must stop believing it still owns the tank."""
    register_shed_platform(UPSTAIRS, DOWNSTAIRS)
    entry = await setup_balancer()
    await _shed_the_upstairs_tank(hass, clock, world)

    controller = balancer_of(hass, entry)._appliance_controller
    assert UPSTAIRS in controller.get_balanced_off_appliances()

    _clear_shed_by_hand(hass)
    await hass.async_block_till_done()

    assert UPSTAIRS not in controller.get_balanced_off_appliances(), (
        "kept holding a tank the owner had already taken back"
    )


async def test_clearing_a_shed_by_hand_raises_no_false_alarm(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """
    The regression this guards: paging the owner for their own action.

    Left unnoticed, the tank stays on the balanced-off list while reporting
    that it is running again, which is exactly the shape of a shed that did
    not take effect -- and the owner gets told so, every time they want a
    shower during an overload.
    """
    register_shed_platform(UPSTAIRS, DOWNSTAIRS)
    await setup_balancer()
    events: list[str] = []
    hass.bus.async_listen(
        "power_load_balancer_event", lambda e: events.append(e.data["message"])
    )

    await _shed_the_upstairs_tank(hass, clock, world)
    _clear_shed_by_hand(hass)
    await hass.async_block_till_done()

    # Well past the window in which an ineffective shed would be reported.
    await clock.advance(300)
    await hold(hass, 3000, 120, clock)

    assert not [m for m in events if "did not take effect" in m], events


async def test_owner_wins_but_the_balancer_re_sheds_if_still_over(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """Taking the tank back is allowed; keeping it is not, while over."""
    register_shed_platform(UPSTAIRS, DOWNSTAIRS)
    await setup_balancer()
    await _shed_the_upstairs_tank(hass, clock, world)
    world.clear()

    _clear_shed_by_hand(hass)
    hass.states.async_set(UPSTAIRS_POWER, str(TANK_VA), {"unit_of_measurement": "W"})
    await hass.async_block_till_done()

    # The rest of the house keeps the load over the line on its own.
    await hold(hass, ARM_LEVEL + 60, 120, clock)

    assert ("generic_water_heater", "shed") in world.of(UPSTAIRS), (
        "the tank came back and the house stayed over, but nothing re-shed it"
    )


async def _shed_still_landing(hass, clock, world, reads="0") -> None:
    """Shed the upstairs tank over the budget; the meter has yet to show it."""
    for tank, sensor in ((UPSTAIRS, UPSTAIRS_POWER), (DOWNSTAIRS, DOWNSTAIRS_POWER)):
        hass.states.async_set(tank, "electric", {"operation_list": ["electric", "off"]})
        hass.states.async_set(sensor, str(TANK_VA), {"unit_of_measurement": "W"})
    await feed(hass, 8200)
    assert ("generic_water_heater", "shed") in world.of(UPSTAIRS)
    hass.states.async_set(UPSTAIRS_POWER, reads, {"unit_of_measurement": "W"})
    await clock.advance(3)
    await feed(hass, 7900)
    assert ("generic_water_heater", "shed") not in world.of(DOWNSTAIRS)
    world.clear()


@pytest.mark.parametrize("reads", ["0", "300"], ids=["reads-nothing", "winding-down"])
async def test_a_tank_taken_back_before_its_shed_lands_is_not_taken_for_free(  # noqa: PLR0913, PLR0917
    hass, world, clock, setup_balancer, register_shed_platform, reads
):
    """
    The draw held off the reading comes back with the tank.

    The meter reads 7900 with the tank still in it, so 5850 is judged. Its
    sensor reads nothing any more, or little, and it has no rating: sized
    on those it was let back into a house at 7900 of 6240. It is sized on
    the drop held for it. Refused, it is on its way off again, and what
    was held stays held: 8100 is still 6050.
    """
    register_shed_platform(UPSTAIRS, DOWNSTAIRS)
    await setup_balancer()
    await _shed_still_landing(hass, clock, world, reads)

    _clear_shed_by_hand(hass)
    await hass.async_block_till_done()
    assert world.of(UPSTAIRS) == [("generic_water_heater", "shed")]

    await clock.advance(3)
    await feed(hass, 8100)
    assert world.of(DOWNSTAIRS) == []


async def test_a_tank_its_owner_keeps_is_not_held_off_the_reading(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """
    A shed taken back never lands, and nothing may stand for it.

    Without sustained shedding the limit is the budget itself, 8000. The
    meter reads 7900 with the tank still in it, so the tank fits and
    stays, and the house is 7900: its draw is not added to a reading it
    never left. The next reading over the budget is then judged as it
    stands. With the hold left in place 8100 was judged as 6050 for the
    rest of its time, with the tank running. The tank is shed again on the
    size it was taken back with, its sensor still reading nothing: that
    is enough, and the second tank stays.
    """
    register_shed_platform(UPSTAIRS, DOWNSTAIRS)
    entry = await setup_balancer(sustained_shedding_enabled=False)
    await _shed_still_landing(hass, clock, world)

    _clear_shed_by_hand(hass)
    await hass.async_block_till_done()
    assert world.of(UPSTAIRS) == []
    assert balancer_of(hass, entry).get_total_house_power() == 7900

    await clock.advance(3)
    await feed(hass, 8100)
    assert world.of(UPSTAIRS) == [("generic_water_heater", "shed")]
    assert world.of(DOWNSTAIRS) == []


async def test_a_tank_taken_back_after_its_hold_is_sized_as_any_other(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """
    A drop past its time is on its way no more, looked at since or not.

    The shed is 25 s old and nothing has looked at it for 22. The tank
    reads nothing and has no rating, so its size is not known: it is let
    on, and the next reading decides. The drop it was shed with, added to
    a reading that may still have it in it, would have refused it.
    """
    register_shed_platform(UPSTAIRS, DOWNSTAIRS)
    entry = await setup_balancer(sustained_shedding_enabled=False)
    await _shed_still_landing(hass, clock, world)
    await clock.advance(SHED_LANDING_SECONDS + 2)

    _clear_shed_by_hand(hass)
    await hass.async_block_till_done()
    assert world.of(UPSTAIRS) == []
    assert balancer_of(hass, entry).get_total_house_power() == 7900


@pytest.mark.parametrize(
    ("upstairs", "downstairs", "reading"),
    [
        (3000, 1000, 11500),
        (3000, 1000, 8500),
        (3000, 1000, 10500),
        (1000, 3000, 10500),
        (1000, 3000, 9600),
    ],
    ids=[
        "neither-landed",
        "it-landed",
        "the-other-landed",
        "it-landed-the-smaller",
        "the-other-half-landed",
    ],
)
async def test_a_tank_taken_back_beside_another_shed_adds_what_it_draws(  # noqa: PLR0913, PLR0917
    hass,
    world,
    clock,
    setup_balancer,
    register_shed_platform,
    upstairs,
    downstairs,
    reading,
):
    """
    The house is judged at what it was plus the tank, landed or not.

    11500 of 8000 takes both tanks, and 7500 is judged until both are off.
    With room for it under a raised budget the owner takes the upstairs
    one back. Where the meter has shown it go, its draw is no longer in
    the reading: with the whole drop taken as still in there, 3000 were
    missing from the estimate, and the pass that followed gave another
    appliance back for them.
    """
    register_shed_platform(UPSTAIRS, DOWNSTAIRS)
    entry = await setup_balancer(sustained_shedding_enabled=False)
    balancer = balancer_of(hass, entry)
    for tank, sensor, draw in (
        (UPSTAIRS, UPSTAIRS_POWER, upstairs),
        (DOWNSTAIRS, DOWNSTAIRS_POWER, downstairs),
    ):
        hass.states.async_set(tank, "electric", {"operation_list": ["electric", "off"]})
        hass.states.async_set(sensor, str(draw), {"unit_of_measurement": "W"})
    await feed(hass, 11500)
    assert ("generic_water_heater", "shed") in world.of(UPSTAIRS)
    assert ("generic_water_heater", "shed") in world.of(DOWNSTAIRS)
    hass.states.async_set(UPSTAIRS_POWER, "0", {"unit_of_measurement": "W"})
    await clock.advance(3)
    await feed(hass, reading)
    assert balancer.get_total_house_power() == 7500
    balancer.set_power_budget(13000)
    world.clear()

    _clear_shed_by_hand(hass)
    await hass.async_block_till_done()
    assert world.of(UPSTAIRS) == []
    assert balancer.get_total_house_power() == 7500 + upstairs


@pytest.mark.usefixtures("live_timers")
async def test_a_tank_taken_back_does_not_put_off_the_look_at_the_other(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """
    Only a shed moves the look at the end of the holds.

    10200 takes both tanks. Ten seconds later the meter reads 10000 and the
    owner takes the upstairs one back, which fits with the other still to
    come off. That one never shows, and its time is up 20 s after it was
    shed, not 20 s after the owner's hand.
    """
    register_shed_platform(UPSTAIRS, DOWNSTAIRS)
    await setup_balancer(sustained_shedding_enabled=False)
    for tank, sensor in ((UPSTAIRS, UPSTAIRS_POWER), (DOWNSTAIRS, DOWNSTAIRS_POWER)):
        hass.states.async_set(tank, "electric", {"operation_list": ["electric", "off"]})
        hass.states.async_set(sensor, str(TANK_VA), {"unit_of_measurement": "W"})
    await feed(hass, 10200)
    assert ("generic_water_heater", "shed") in world.of(UPSTAIRS)
    assert ("generic_water_heater", "shed") in world.of(DOWNSTAIRS)
    world.clear()

    await clock.advance(10)
    await feed(hass, 10000)
    _clear_shed_by_hand(hass)
    await hass.async_block_till_done()
    assert world.of(UPSTAIRS) == []
    await clock.advance(SHED_LANDING_SECONDS - 9)
    assert world.of(UPSTAIRS) == [("generic_water_heater", "shed")]


async def test_owner_keeps_the_tank_when_the_house_is_quiet(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """No overload, no reason to take it away again."""
    register_shed_platform(UPSTAIRS, DOWNSTAIRS)
    await setup_balancer()
    await _shed_the_upstairs_tank(hass, clock, world)
    world.clear()

    await hold(hass, 2500, 60, clock)
    world.clear()

    _clear_shed_by_hand(hass)
    hass.states.async_set(UPSTAIRS_POWER, str(TANK_VA), {"unit_of_measurement": "W"})
    await hass.async_block_till_done()

    await hold(hass, 2500 + TANK_VA, 300, clock)

    assert world.of(UPSTAIRS) == [], "re-shed a tank while the house was quiet"


async def test_veto_sizes_an_unmeasured_tank_from_its_own_rating(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """
    A tank's power sensor lags by a minute; its rating does not.

    Straight after the owner takes the tank back its sensor still reads zero,
    so a decision made on the sensor alone believes the tank is free. The
    appliance's declared rating answers immediately.
    """
    register_shed_platform(UPSTAIRS, DOWNSTAIRS)
    await setup_balancer(power_sensors=ladder(upstairs_nameplate=2500))

    hass.states.async_set(UPSTAIRS, "electric", {"operation_list": ["electric", "off"]})
    hass.states.async_set(UPSTAIRS_POWER, "0", {"unit_of_measurement": "W"})
    await hold(hass, ARM_LEVEL + 60, 75, clock)

    assert ("generic_water_heater", "shed") in world.of(UPSTAIRS), (
        "a tank reporting no power yet was treated as costing nothing to keep"
    )


async def test_a_rating_of_zero_means_unknown_not_free(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """An unset rating must not be read as an appliance that draws nothing."""
    register_shed_platform(UPSTAIRS, DOWNSTAIRS)
    entry = await setup_balancer()
    hass.states.async_set(UPSTAIRS, "electric", {"operation_list": ["electric", "off"]})
    await hass.async_block_till_done()

    controller = balancer_of(hass, entry)._appliance_controller
    assert controller.get_nominal_power(UPSTAIRS) == 0.0

    # It is still a shed candidate; the balancer simply cannot size it.
    await hold(hass, ARM_LEVEL + 60, 75, clock)
    assert ("generic_water_heater", "shed") in world.of(UPSTAIRS)


async def test_release_lag_is_not_mistaken_for_a_failed_restore(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """
    A released tank may take minutes to draw again; that is normal.

    The appliance holds a minimum off period, so after a release the element
    stays cold for a while and its power sensor keeps reading zero. Nothing
    should read that quiet period as a restore that failed.
    """
    register_shed_platform(UPSTAIRS, DOWNSTAIRS)
    await setup_balancer()
    events: list[str] = []
    hass.bus.async_listen(
        "power_load_balancer_event", lambda e: events.append(e.data["message"])
    )

    await _shed_the_upstairs_tank(hass, clock, world)
    hass.states.async_set(UPSTAIRS_POWER, "0", {"unit_of_measurement": "W"})
    await clock.advance(600)
    await hold(hass, 2000, 120, clock)
    assert ("generic_water_heater", "release") in world.of(UPSTAIRS)

    # Four minutes of the element staying cold after the release.
    events.clear()
    await hold(hass, 2000, 240, clock)

    assert events == [], f"complained about a normal minimum-off period: {events}"
