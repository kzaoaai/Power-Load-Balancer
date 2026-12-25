"""
Scenarios where the balancer could cycle a real contactor.

Every shed and restore here is a physical relay on a water tank. A logic bug
that oscillates costs contactor life and hot water, and the load reading that
would reveal it arrives seconds late, so these cases are cheaper to pin down
in a test than on the hardware.
"""

from __future__ import annotations

import time

import pytest

from custom_components.power_load_balancer.const import SHED_LANDING_SECONDS
from tests.conftest import (
    ARM_LEVEL,
    DOWNSTAIRS,
    DOWNSTAIRS_POWER,
    MAIN_SENSOR,
    TANK_VA,
    UPSTAIRS,
    UPSTAIRS_POWER,
    balancer_of,
    feed,
    hold,
    ladder,
)


async def _tank_drawing(hass, entity: str, power_sensor: str) -> None:
    hass.states.async_set(entity, "electric", {"operation_list": ["electric", "off"]})
    hass.states.async_set(power_sensor, str(TANK_VA), {"unit_of_measurement": "W"})
    await hass.async_block_till_done()


async def _shed_upstairs(hass, clock, world) -> None:
    """Drive one sustained episode that sheds the upstairs tank."""
    await _tank_drawing(hass, UPSTAIRS, UPSTAIRS_POWER)
    await hold(hass, ARM_LEVEL + 60, 75, clock)
    assert ("generic_water_heater", "shed") in world.of(UPSTAIRS)
    hass.states.async_set(UPSTAIRS_POWER, "0", {"unit_of_measurement": "W"})
    await hass.async_block_till_done()


async def test_restore_does_not_immediately_re_shed(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """
    A restore into a load that would re-arm is the classic relay chatter.

    Restoring must be judged against the arm level, not the raw budget: the
    tank draws about 2 kW, so coming back at 5 kW would put the house at 7 kW,
    over the 6240 arm level, and the next dwell would shed it straight again.
    """
    register_shed_platform(UPSTAIRS, DOWNSTAIRS)
    await setup_balancer()
    await _shed_upstairs(hass, clock, world)
    world.clear()

    # Comfortably under the 8000 budget but not under arm level once restored.
    await clock.advance(600)
    await hold(hass, 5000, 300, clock)

    assert world.of(UPSTAIRS) == [], (
        "restored into a load that would immediately re-shed"
    )


async def test_full_cycle_settles_without_chatter(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """Shed, genuine recovery, restore -- and then stay put."""
    register_shed_platform(UPSTAIRS, DOWNSTAIRS)
    await setup_balancer()
    await _shed_upstairs(hass, clock, world)
    world.clear()

    await clock.advance(600)
    await hold(hass, 2000, 120, clock)
    assert ("generic_water_heater", "release") in world.of(UPSTAIRS), "never restored"

    # The tank comes back and draws again, but the house is still quiet.
    world.clear()
    await _tank_drawing(hass, UPSTAIRS, UPSTAIRS_POWER)
    await hold(hass, 2000 + TANK_VA, 300, clock)

    assert world.of(UPSTAIRS) == [], f"chattered after settling: {world.of(UPSTAIRS)}"


async def test_repeated_episodes_do_not_shed_more_than_the_ladder(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """A long overload sheds each rung once, not each rung repeatedly."""
    register_shed_platform(UPSTAIRS, DOWNSTAIRS)
    await setup_balancer()
    await _tank_drawing(hass, UPSTAIRS, UPSTAIRS_POWER)
    await _tank_drawing(hass, DOWNSTAIRS, DOWNSTAIRS_POWER)

    await hold(hass, ARM_LEVEL + 400, 900, clock)

    assert world.count(UPSTAIRS, "shed") == 1, world.of(UPSTAIRS)
    assert world.count(DOWNSTAIRS, "shed") == 1, world.of(DOWNSTAIRS)


async def test_nothing_left_to_shed_is_reported_once(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """An unshakeable overload must not spam notifications every escalation."""
    register_shed_platform(UPSTAIRS, DOWNSTAIRS)
    await setup_balancer()
    events: list[str] = []
    hass.bus.async_listen(
        "power_load_balancer_event", lambda e: events.append(e.data["message"])
    )

    # No appliance is drawing, so nothing can be shed however high the load is.
    await hold(hass, ARM_LEVEL + 1000, 600, clock)

    unable = [m for m in events if "Unable to shed" in m]
    assert len(unable) <= 1, unable


async def test_load_straddling_the_arm_level_does_not_shed(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """Load bouncing across the line is not a sustained overload."""
    register_shed_platform(UPSTAIRS, DOWNSTAIRS)
    await setup_balancer()
    await _tank_drawing(hass, UPSTAIRS, UPSTAIRS_POWER)

    for _ in range(10):
        await hold(hass, ARM_LEVEL + 50, 20, clock)
        await hold(hass, ARM_LEVEL - 400, 20, clock)

    assert world.of(UPSTAIRS) == [], "shed on a load that kept dropping below arm"


async def test_single_spike_does_not_shed(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """One high sample below the hard budget is a kettle, not an overload."""
    register_shed_platform(UPSTAIRS, DOWNSTAIRS)
    await setup_balancer()
    await _tank_drawing(hass, UPSTAIRS, UPSTAIRS_POWER)

    await hold(hass, 4000, 60, clock)
    await feed(hass, ARM_LEVEL + 1000)  # 7240: over arm, under the 8000 budget
    await clock.advance(11)
    await hold(hass, 4000, 120, clock)

    assert world.of(UPSTAIRS) == []


async def test_single_sample_over_the_hard_budget_sheds_at_once(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """
    Past the real limit there is nothing to wait for.

    The dwell exists to avoid shedding on transients below the ceiling. Above
    the budget the inverter is the thing at risk, so the emergency path must
    not wait out a dwell.
    """
    register_shed_platform(UPSTAIRS, DOWNSTAIRS)
    await setup_balancer()
    await _tank_drawing(hass, UPSTAIRS, UPSTAIRS_POWER)

    await hold(hass, 4000, 30, clock)
    world.clear()
    await feed(hass, 8600)

    assert ("generic_water_heater", "shed") in world.of(UPSTAIRS)


async def test_disabling_mid_episode_stops_shedding(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """Turning the balancer off must not leave a countdown primed."""
    register_shed_platform(UPSTAIRS, DOWNSTAIRS)
    entry = await setup_balancer()
    await _tank_drawing(hass, UPSTAIRS, UPSTAIRS_POWER)

    await hold(hass, ARM_LEVEL + 60, 40, clock)  # armed, dwell not yet elapsed
    balancer = balancer_of(hass, entry)
    assert balancer.get_diagnostics_snapshot()["sustained_shedding"]["armed"] is True

    await hass.services.async_call(
        "switch",
        "turn_off",
        {"entity_id": "switch.power_load_balancer_enabled"},
        blocking=True,
    )
    await hass.async_block_till_done()
    world.clear()

    await clock.advance(3600)
    await hold(hass, ARM_LEVEL + 60, 300, clock)

    assert world.of(UPSTAIRS) == [], "shed while disabled"

    await hass.services.async_call(
        "switch",
        "turn_on",
        {"entity_id": "switch.power_load_balancer_enabled"},
        blocking=True,
    )
    await hass.async_block_till_done()
    await feed(hass, ARM_LEVEL + 61)
    await clock.advance(11)
    await feed(hass, ARM_LEVEL + 62)

    assert world.of(UPSTAIRS) == [], "re-enable shed instantly instead of re-arming"


async def test_main_sensor_dropout_does_not_shed_on_stale_data(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """A dead meter must stop the clock, not keep counting a frozen reading."""
    register_shed_platform(UPSTAIRS, DOWNSTAIRS)
    entry = await setup_balancer()
    await _tank_drawing(hass, UPSTAIRS, UPSTAIRS_POWER)

    await hold(hass, ARM_LEVEL + 60, 30, clock)
    hass.states.async_set("sensor.inverter_load_apparent_power", "unavailable")
    await hass.async_block_till_done()

    await clock.advance(600)
    hass.states.async_set(DOWNSTAIRS_POWER, "1", {"unit_of_measurement": "W"})
    await hass.async_block_till_done()

    assert world.of(UPSTAIRS) == [], "shed against a stale reading"
    snapshot = balancer_of(hass, entry).get_diagnostics_snapshot()
    assert snapshot["sustained_shedding"]["armed"] is False


async def test_a_reading_before_a_shed_lands_does_not_shed_a_second(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """
    One over-budget moment sheds one rung while the first shed is landing.

    The next meter reading used to replace the lowered estimate outright, so
    a reading taken before the tank reacted shed the next rung too (plb-20).
    One that still stands there when the tank's time is up is taken at its
    word. Less the tank, 8200 is under the level the sustained rule arms
    at: over it, that rule would shed the second tank by itself.
    """
    register_shed_platform(UPSTAIRS, DOWNSTAIRS)
    await setup_balancer()
    await _tank_drawing(hass, UPSTAIRS, UPSTAIRS_POWER)
    await _tank_drawing(hass, DOWNSTAIRS, DOWNSTAIRS_POWER)

    await feed(hass, 8200)
    assert ("generic_water_heater", "shed") in world.of(UPSTAIRS)
    await clock.advance(3)
    await feed(hass, 8210)
    assert ("generic_water_heater", "shed") not in world.of(DOWNSTAIRS), (
        "a reading taken before the first shed landed shed a second tank"
    )

    await clock.advance(SHED_LANDING_SECONDS - 3)
    await feed(hass, 8200)
    assert ("generic_water_heater", "shed") in world.of(DOWNSTAIRS), (
        "the first shed's drop was still taken off a reading past its time"
    )


async def test_a_sensor_that_falls_with_the_command_ends_no_hold(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """
    An appliance's own sensor reading nothing is not the meter showing it.

    An air conditioner told to stop reads 0 W within a second and runs on
    for up to 25 s. The meter reading after that fall used to be taken at
    its word, with the appliance still in it, and the next rung was judged
    on it. Seen twice in production. The meter's own fall ends the hold.
    """
    register_shed_platform(UPSTAIRS, DOWNSTAIRS)
    entry = await setup_balancer()
    await _tank_drawing(hass, UPSTAIRS, UPSTAIRS_POWER)
    await _tank_drawing(hass, DOWNSTAIRS, DOWNSTAIRS_POWER)

    await feed(hass, 8200)
    assert ("generic_water_heater", "shed") in world.of(UPSTAIRS)
    hass.states.async_set(UPSTAIRS_POWER, "0", {"unit_of_measurement": "W"})
    await hass.async_block_till_done()
    for reading in (8100, 8200, 8100):
        await clock.advance(5)
        await feed(hass, reading)
        assert ("generic_water_heater", "shed") not in world.of(DOWNSTAIRS), (
            "the sensor's fall was taken for the meter's"
        )
    assert _in_flight(hass, entry)

    await clock.advance(4)
    await feed(hass, 8100 - TANK_VA)
    assert not _in_flight(hass, entry)
    assert ("generic_water_heater", "shed") not in world.of(DOWNSTAIRS)


async def test_a_shed_whose_sensor_never_rose_is_still_held(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """
    A tank shed moments after it came on is in the meter, not in its sensor.

    The meter shows the tank's draw before the tank's own sensor has
    reported it, so the shed is sized on the nameplate and the sensor
    reads nothing throughout. That nothing used to end the hold at the
    next reading. In production 8 sheds in 39 were sent like this, and the
    meter fell by the tank's draw 5 to 10 s later every time.
    """
    register_shed_platform(UPSTAIRS, DOWNSTAIRS)
    entry = await setup_balancer(power_sensors=ladder(upstairs_nameplate=TANK_VA))
    hass.states.async_set(UPSTAIRS_POWER, "0", {"unit_of_measurement": "W"})
    hass.states.async_set(UPSTAIRS, "electric", {"operation_list": ["electric", "off"]})
    await _tank_drawing(hass, DOWNSTAIRS, DOWNSTAIRS_POWER)

    await feed(hass, 8200)
    assert ("generic_water_heater", "shed") in world.of(UPSTAIRS)
    await clock.advance(5)
    await feed(hass, 8100)
    assert ("generic_water_heater", "shed") not in world.of(DOWNSTAIRS), (
        "a sensor that never rose was taken for a shed landed"
    )
    assert _in_flight(hass, entry)

    await clock.advance(5)
    await feed(hass, 8100 - TANK_VA)
    assert not _in_flight(hass, entry)
    assert ("generic_water_heater", "shed") not in world.of(DOWNSTAIRS)


PANEL = "light.radiant_panel"
PANEL_POWER = "sensor.radiant_panel_power"


async def _three_drawing(hass, world, setup_balancer, register_shed_platform):
    """
    Set up both tanks and a radiant panel, each drawing a tank's size.

    The panel is a light because the balancer's own switches load the real
    switch services, which would answer for a made-up switch and record
    nothing.
    """
    register_shed_platform(UPSTAIRS, DOWNSTAIRS)
    world.register(hass, "light", "turn_off")
    hass.states.async_set(PANEL, "on", {})
    hass.states.async_set(PANEL_POWER, str(TANK_VA), {"unit_of_measurement": "W"})
    rungs = [
        *ladder(),
        {
            "appliance": PANEL,
            "entity_id": PANEL_POWER,
            "name": "Radiant Panel",
            "importance": 3,
        },
    ]
    entry = await setup_balancer(power_sensors=rungs)
    await _tank_drawing(hass, UPSTAIRS, UPSTAIRS_POWER)
    await _tank_drawing(hass, DOWNSTAIRS, DOWNSTAIRS_POWER)
    return entry


async def test_the_first_of_two_sheds_landing_sheds_no_third(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """
    Two sheds sent in one pass are not both taken as landed when one lands.

    11000 against 8000 takes both tanks. The meter then shows the first
    tank gone and the second still drawing. Each hold used to be judged by
    itself against the reading at its shed, so that one fall ended both,
    the reading stood over the budget with nothing held off it, and the
    panel was shed for a tank that was a moment from landing.
    """
    await _three_drawing(hass, world, setup_balancer, register_shed_platform)

    await feed(hass, 11000)
    assert ("generic_water_heater", "shed") in world.of(UPSTAIRS)
    assert ("generic_water_heater", "shed") in world.of(DOWNSTAIRS)
    assert world.of(PANEL) == []

    await clock.advance(3)
    await feed(hass, 11000 - TANK_VA)
    assert world.of(PANEL) == [], (
        "the first tank landing ended the second tank's hold and shed a third"
    )

    await clock.advance(3)
    await feed(hass, 11000 - 2 * TANK_VA)
    assert world.of(PANEL) == []


def _in_flight(hass, entry) -> bool:
    """Return whether the balancer still counts a shed as landing (internal)."""
    return balancer_of(hass, entry)._appliance_controller.shed_in_flight()


async def test_two_sheds_landing_one_after_the_other_end_the_holds(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """The holds stand while the second tank is landing and end when it has."""
    entry = await _three_drawing(hass, world, setup_balancer, register_shed_platform)
    await feed(hass, 11000)
    await clock.advance(3)
    await feed(hass, 11000 - TANK_VA)
    assert _in_flight(hass, entry)
    await clock.advance(3)
    await feed(hass, 11000 - 2 * TANK_VA)
    assert not _in_flight(hass, entry)
    assert world.of(PANEL) == []


async def test_a_load_arriving_as_two_tanks_go_waits_for_the_holds(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """
    The cost of not taking a sensor's word: a load hidden behind a landing.

    Both tanks are shed and both sensors show them off, but the meter has
    not fallen: something else came on. The meter alone cannot tell that
    from two tanks still running, so the panel goes only when their time
    is up.
    """
    await _three_drawing(hass, world, setup_balancer, register_shed_platform)
    await feed(hass, 10200)
    assert ("generic_water_heater", "shed") in world.of(DOWNSTAIRS)
    hass.states.async_set(UPSTAIRS_POWER, "0", {"unit_of_measurement": "W"})
    hass.states.async_set(DOWNSTAIRS_POWER, "0", {"unit_of_measurement": "W"})
    await hass.async_block_till_done()
    await clock.advance(SHED_LANDING_SECONDS - 1)
    await feed(hass, 10210)
    assert world.of(PANEL) == []
    await clock.advance(1)
    await feed(hass, 10200)
    assert ("light", "turn_off") in world.of(PANEL)


async def test_two_sheds_that_never_land_are_given_up_together(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """
    The meter never shows them: the time bound ends both.

    10200 sheds both tanks and is judged as 6100. One second short of
    SHED_LANDING_SECONDS that still holds; one second past it the reading
    is judged as it stands and the panel goes.
    """
    await _three_drawing(hass, world, setup_balancer, register_shed_platform)
    await feed(hass, 10200)
    assert ("generic_water_heater", "shed") in world.of(DOWNSTAIRS)
    await clock.advance(SHED_LANDING_SECONDS - 1)
    await feed(hass, 10210)
    assert world.of(PANEL) == []
    await clock.advance(2)
    await feed(hass, 10200)
    assert ("light", "turn_off") in world.of(PANEL)


async def test_a_load_arriving_under_two_sheds_is_shed_for_at_once(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """A rise is not taken off what the two sheds will give."""
    await _three_drawing(hass, world, setup_balancer, register_shed_platform)
    await feed(hass, 11000)
    await clock.advance(3)
    await feed(hass, 11000 + 1000)
    assert world.of(PANEL) == [], "6900 and 1000 more is inside the budget"
    await clock.advance(3)
    await feed(hass, 11000 + 1200)
    assert ("light", "turn_off") in world.of(PANEL)


async def _one_tank_shed(hass, world, setup_balancer, register_shed_platform, total):
    """Shed the upstairs tank on a reading and leave it drawing."""
    register_shed_platform(UPSTAIRS, DOWNSTAIRS)
    entry = await setup_balancer()
    await _tank_drawing(hass, UPSTAIRS, UPSTAIRS_POWER)
    await _tank_drawing(hass, DOWNSTAIRS, DOWNSTAIRS_POWER)
    await feed(hass, total)
    assert ("generic_water_heater", "shed") in world.of(UPSTAIRS)
    assert ("generic_water_heater", "shed") not in world.of(DOWNSTAIRS)
    return entry


async def test_a_swinging_meter_under_a_shed_sheds_no_second(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """
    A load switching on and off beside a shed is not that shed landing.

    Four swings of 300 add up to more than half the tank. Only where the
    reading stands counts, so the tank's hold stays and 8100 is judged as
    6050 each time. With every step down added up, the hold ended on the
    fourth and the downstairs tank was shed for the 8100.
    """
    entry = await _one_tank_shed(
        hass, world, setup_balancer, register_shed_platform, 8100
    )
    for _ in range(4):
        await clock.advance(2)
        await feed(hass, 7800)
        await clock.advance(2)
        await feed(hass, 8100)
    assert ("generic_water_heater", "shed") not in world.of(DOWNSTAIRS)
    assert _in_flight(hass, entry)


async def test_a_dip_and_return_under_a_shed_sheds_no_second(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """
    A reading back where it was is not a load that arrived.

    The tank is shed at 9900 and has not reacted. Another load goes off
    (9000) and comes back (9900). The tank's 2050 is still to come off
    9900, as before the dip. Counted from the lowest reading seen, the
    way back up read as 900 arriving: 8750, over the budget, and the
    downstairs tank was shed.
    """
    entry = await _one_tank_shed(
        hass, world, setup_balancer, register_shed_platform, 9900
    )
    await clock.advance(2)
    await feed(hass, 9000)
    await clock.advance(2)
    await feed(hass, 9900)
    assert ("generic_water_heater", "shed") not in world.of(DOWNSTAIRS)
    assert _in_flight(hass, entry)


async def test_a_budget_lowered_under_a_shed_judges_the_reading_as_it_stands(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """
    A fall short of half the tank is another load gone: the tank is still due.

    The tank is shed at 9900 and has not reacted when another load goes
    off (9000). The budget then drops to 7500. The tank's 2050 is still
    to come off the 9000: 6950, under the new budget. With the 900 taken
    as part of the tank landing, 7850 was judged and the downstairs tank
    was shed for a house heading for 6950.
    """
    entry = await _one_tank_shed(
        hass, world, setup_balancer, register_shed_platform, 9900
    )
    await clock.advance(2)
    await feed(hass, 9000)
    balancer_of(hass, entry).set_power_budget(7500)
    await clock.advance(2)
    await feed(hass, 9001)
    assert ("generic_water_heater", "shed") not in world.of(DOWNSTAIRS)
    assert _in_flight(hass, entry)


TOWEL_RAIL = "light.towel_rail"
TOWEL_RAIL_POWER = "sensor.towel_rail_power"
LAMP = "light.floor_lamp"
LAMP_POWER = "sensor.floor_lamp_power"


async def _five_drawing(hass, world, setup_balancer, register_shed_platform):
    """Set up both tanks, the panel and two 1000 W lights after them (internal)."""
    register_shed_platform(UPSTAIRS, DOWNSTAIRS)
    world.register(hass, "light", "turn_off")
    rungs = [*ladder()]
    lights = (
        (PANEL, PANEL_POWER, "Radiant Panel", TANK_VA),
        (TOWEL_RAIL, TOWEL_RAIL_POWER, "Towel Rail", 1000),
        (LAMP, LAMP_POWER, "Floor Lamp", 1000),
    )
    for importance, (entity, sensor, name, watts) in enumerate(lights, start=3):
        hass.states.async_set(entity, "on", {})
        hass.states.async_set(sensor, str(watts), {"unit_of_measurement": "W"})
        rungs.append(
            {
                "appliance": entity,
                "entity_id": sensor,
                "name": name,
                "importance": importance,
            }
        )
    entry = await setup_balancer(power_sensors=rungs)
    await _tank_drawing(hass, UPSTAIRS, UPSTAIRS_POWER)
    await _tank_drawing(hass, DOWNSTAIRS, DOWNSTAIRS_POWER)
    return entry


async def test_a_shed_noted_on_a_cut_estimate_sheds_no_further(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """
    A sustained shed's cut of the estimate is not the earlier sheds landing.

    10400 against 8000 takes both tanks, which do not react. The 6300
    left is over the arm level, and 15 s on the sustained rule sheds the
    panel and cuts the estimate to 8351 until the meter reports. Before
    it does the budget drops to 3500 and the towel rail goes, noted on
    that estimate. Nothing has landed, so 5100 is still to come off the
    8351: 3251, under the budget. With the estimate taken as a reading
    of the meter, the cut counted as a tank landed, 5300 was judged and
    the lamp was shed as well.
    """
    entry = await _five_drawing(hass, world, setup_balancer, register_shed_platform)
    balancer = balancer_of(hass, entry)

    await feed(hass, 10400)
    assert ("generic_water_heater", "shed") in world.of(UPSTAIRS)
    assert ("generic_water_heater", "shed") in world.of(DOWNSTAIRS)
    for step in range(1, 6):
        await clock.advance(3)
        await feed(hass, 10400 + step % 2)
    assert ("light", "turn_off") in world.of(PANEL)
    assert world.of(TOWEL_RAIL) == []

    await clock.advance(0.5)
    balancer.set_power_budget(3500)
    await hass.async_block_till_done()
    assert ("light", "turn_off") in world.of(TOWEL_RAIL)
    assert world.of(LAMP) == [], "the estimate's cut was taken as a tank landed"
    assert balancer.get_total_house_power() == 8351 - 2 * TANK_VA - 1000


async def _controller(hass, setup_balancer, register_shed_platform):
    """Return the appliance controller of a balancer with both tanks (internal)."""
    register_shed_platform(UPSTAIRS, DOWNSTAIRS)
    entry = await setup_balancer()
    return balancer_of(hass, entry)._appliance_controller


async def test_a_shed_that_did_not_happen_holds_nothing_off_the_meter(
    hass, setup_balancer, register_shed_platform
):
    """A drop of 0 for a tank takes back the hold it had."""
    controller = await _controller(hass, setup_balancer, register_shed_platform)
    controller.note_shed_in_flight(UPSTAIRS, TANK_VA, 9000)
    controller.note_shed_in_flight(DOWNSTAIRS, TANK_VA, 9000)
    controller.note_shed_in_flight(UPSTAIRS, 0, 9000)
    assert controller.shed_pending_power() == TANK_VA
    controller.note_shed_in_flight(DOWNSTAIRS, 0, 9000)
    assert not controller.shed_in_flight()


@pytest.mark.parametrize(
    ("before", "looks"),
    [
        ((), range(1, 38, 3)),
        ((), range(5, 36, 5)),
        ((7000, 6000, 7000), range(1, 38, 3)),
    ],
    ids=["disarmed-under-the-hold", "disarmed-as-it-ends", "after-a-dip-it-did-read"],
)
async def test_a_shed_that_was_not_enough_is_followed_once_its_hold_ends(  # noqa: PLR0913, PLR0917
    hass, world, clock, setup_balancer, register_shed_platform, before, looks
):
    """
    A shed held off the reading is not the load having gone.

    8500 takes the upstairs tank, and something else comes on as it
    leaves: the meter goes on reading 7700, under the budget and over the
    6240 the sustained rule arms at. Less the tank 5650 is judged for as
    long as the tank is held. That dip disarmed the rule and forgot the
    shed, so the next rung waited a full minute more. It waits the 15 s
    that follow any shed, from the first look after the hold.
    """
    register_shed_platform(UPSTAIRS, DOWNSTAIRS)
    await setup_balancer()
    await _tank_drawing(hass, UPSTAIRS, UPSTAIRS_POWER)
    await _tank_drawing(hass, DOWNSTAIRS, DOWNSTAIRS_POWER)
    for reading in before:
        await feed(hass, reading)
        await clock.advance(5)
    await feed(hass, 8500)
    assert ("generic_water_heater", "shed") in world.of(UPSTAIRS)

    await clock.advance(looks.start)
    for second in looks:
        assert ("generic_water_heater", "shed") not in world.of(DOWNSTAIRS), second
        await feed(hass, 7700 + second % 2)
        await clock.advance(looks.step)
    assert ("generic_water_heater", "shed") in world.of(DOWNSTAIRS)


@pytest.mark.parametrize(
    "held", [7700, 5650], ids=["read-after-the-disarm", "read-throughout"]
)
async def test_a_load_that_did_go_starts_the_dwell_over(  # noqa: PLR0913, PLR0917
    hass, world, clock, setup_balancer, register_shed_platform, held
):
    """
    A dip the meter reads forgets the shed, as it ends or later.

    8500 takes the upstairs tank and the meter shows it gone (5650), all
    through the dip or only when that has already disarmed the rule. 7000
    a moment later is a new load, and it is given the whole 60 s.
    """
    register_shed_platform(UPSTAIRS, DOWNSTAIRS)
    await setup_balancer()
    await _tank_drawing(hass, UPSTAIRS, UPSTAIRS_POWER)
    await _tank_drawing(hass, DOWNSTAIRS, DOWNSTAIRS_POWER)
    await feed(hass, 8500)
    assert ("generic_water_heater", "shed") in world.of(UPSTAIRS)
    await clock.advance(1)
    for second in range(1, 17, 3):
        await feed(hass, held + second % 2)
        await clock.advance(3)
    await feed(hass, 5650)

    await clock.advance(1)
    await hold(hass, 7000, 50, clock)
    assert ("generic_water_heater", "shed") not in world.of(DOWNSTAIRS)
    await clock.advance(10)
    await feed(hass, 7002)
    assert ("generic_water_heater", "shed") in world.of(DOWNSTAIRS)


async def _steady_after_a_shed(hass, world, setup_balancer, register_shed_platform):
    """
    Shed the upstairs tank at 8100, where the meter then stays.

    Sustained shedding is off, so that rule sheds nothing meanwhile.
    """
    register_shed_platform(UPSTAIRS, DOWNSTAIRS)
    entry = await setup_balancer(sustained_shedding_enabled=False)
    await _tank_drawing(hass, UPSTAIRS, UPSTAIRS_POWER)
    await _tank_drawing(hass, DOWNSTAIRS, DOWNSTAIRS_POWER)
    await feed(hass, 8100)
    assert ("generic_water_heater", "shed") in world.of(UPSTAIRS)
    assert ("generic_water_heater", "shed") not in world.of(DOWNSTAIRS)
    return entry


@pytest.mark.usefixtures("live_timers")
async def test_a_steady_reading_is_judged_again_when_a_hold_runs_out(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """
    A meter that goes on reading the same brings no event of its own.

    The tank never shows: something else came on as it left. Its hold ran
    out after 20 s with nobody looking, and the house stood at 8100 of
    8000 until the reading next moved. In production one reading in four
    near the budget stands for longer than those 20 s.
    """
    await _steady_after_a_shed(hass, world, setup_balancer, register_shed_platform)
    await clock.advance(SHED_LANDING_SECONDS - 1)
    assert ("generic_water_heater", "shed") not in world.of(DOWNSTAIRS)
    await clock.advance(2)
    assert ("generic_water_heater", "shed") in world.of(DOWNSTAIRS)


@pytest.mark.usefixtures("live_timers")
async def test_a_reading_from_before_the_shed_is_not_judged_again(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """
    Nothing is shed for a house nobody has seen since the last shed.

    A meter slower than the 20 s, or one that reports only what changes,
    still shows 8100 from before the tank went. Its next reading decides.
    """
    await _steady_after_a_shed(hass, world, setup_balancer, register_shed_platform)
    meter = hass.states.get(MAIN_SENSOR)
    hass.states.async_set(
        MAIN_SENSOR,
        meter.state,
        meter.attributes,
        timestamp=time.time() - SHED_LANDING_SECONDS - 1,
    )
    await clock.advance(SHED_LANDING_SECONDS + 1)
    assert ("generic_water_heater", "shed") not in world.of(DOWNSTAIRS)

    await feed(hass, 8110)
    assert ("generic_water_heater", "shed") in world.of(DOWNSTAIRS)


@pytest.mark.usefixtures("live_timers")
async def test_the_look_comes_though_the_hold_is_gone_already(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """
    Asking for the judged load lets a hold past its time go, and sheds nothing.

    A sensor or a restore's timer that asks in the second before the look
    must not leave the house at 8100 of 8000.
    """
    entry = await _steady_after_a_shed(
        hass, world, setup_balancer, register_shed_platform
    )
    await clock.advance(SHED_LANDING_SECONDS)
    assert balancer_of(hass, entry).get_total_house_power() == 8100
    assert ("generic_water_heater", "shed") not in world.of(DOWNSTAIRS)
    await clock.advance(1)
    assert ("generic_water_heater", "shed") in world.of(DOWNSTAIRS)


@pytest.mark.usefixtures("live_timers")
async def test_the_look_waits_for_the_last_shed(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """
    Two sheds ten seconds apart are looked at when the second has had its time.

    The upstairs tank (1000 W here) goes at 8100, the downstairs one at
    9100, where the meter stays. When the first runs out 7050 is judged
    and nothing is due. When the second does it is 9100, and the panel
    goes.
    """
    register_shed_platform(UPSTAIRS, DOWNSTAIRS)
    world.register(hass, "light", "turn_off")
    hass.states.async_set(PANEL, "on", {})
    hass.states.async_set(PANEL_POWER, str(TANK_VA), {"unit_of_measurement": "W"})
    panel = {
        "appliance": PANEL,
        "entity_id": PANEL_POWER,
        "name": "Radiant Panel",
        "importance": 3,
    }
    await setup_balancer(
        power_sensors=[*ladder(), panel], sustained_shedding_enabled=False
    )
    await _tank_drawing(hass, UPSTAIRS, UPSTAIRS_POWER)
    hass.states.async_set(UPSTAIRS_POWER, "1000", {"unit_of_measurement": "W"})
    await _tank_drawing(hass, DOWNSTAIRS, DOWNSTAIRS_POWER)
    await feed(hass, 8100)
    assert ("generic_water_heater", "shed") in world.of(UPSTAIRS)
    await clock.advance(10)
    await feed(hass, 9100)
    assert ("generic_water_heater", "shed") in world.of(DOWNSTAIRS)

    await clock.advance(SHED_LANDING_SECONDS - 9)
    assert world.of(PANEL) == []
    await clock.advance(10)
    assert ("light", "turn_off") in world.of(PANEL)
