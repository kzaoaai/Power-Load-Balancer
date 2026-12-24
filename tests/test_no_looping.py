"""
Scenarios where the balancer could cycle a real contactor.

Every shed and restore here is a physical relay on a water tank. A logic bug
that oscillates costs contactor life and hot water, and the load reading that
would reveal it arrives seconds late, so these cases are cheaper to pin down
in a test than on the hardware.
"""

from __future__ import annotations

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
    Once the tank's own sensor has shown the drop, a later reading is taken
    at its word.
    """
    register_shed_platform(UPSTAIRS, DOWNSTAIRS)
    await setup_balancer()
    await _tank_drawing(hass, UPSTAIRS, UPSTAIRS_POWER)
    await _tank_drawing(hass, DOWNSTAIRS, DOWNSTAIRS_POWER)

    await feed(hass, 9000)
    assert ("generic_water_heater", "shed") in world.of(UPSTAIRS)
    await clock.advance(3)
    await feed(hass, 9010)
    assert ("generic_water_heater", "shed") not in world.of(DOWNSTAIRS), (
        "a reading taken before the first shed landed shed a second tank"
    )

    hass.states.async_set(UPSTAIRS_POWER, "0", {"unit_of_measurement": "W"})
    await hass.async_block_till_done()
    await clock.advance(3)
    await feed(hass, 9000)
    assert ("generic_water_heater", "shed") in world.of(DOWNSTAIRS), (
        "the first shed's drop was still taken off a reading that includes it"
    )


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


async def test_a_tank_seen_off_does_not_end_the_other_tanks_hold(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """
    A hold ended on its own sensor's word takes its drop with it.

    The upstairs tank's sensor shows it off, so the next reading ends its
    hold, and the level the meter's fall is counted from goes down by
    that tank's draw. Left where it was, the upstairs tank's fall would
    stand for the downstairs tank landing: that hold would end with the
    tank still drawing, and the panel would go.
    """
    entry = await _three_drawing(hass, world, setup_balancer, register_shed_platform)
    await feed(hass, 11000)
    hass.states.async_set(UPSTAIRS_POWER, "0", {"unit_of_measurement": "W"})
    await hass.async_block_till_done()
    await clock.advance(3)
    await feed(hass, 11000 - TANK_VA)
    assert world.of(PANEL) == [], (
        "the upstairs tank's fall was counted as the downstairs tank landing"
    )
    assert _in_flight(hass, entry)

    hass.states.async_set(DOWNSTAIRS_POWER, "0", {"unit_of_measurement": "W"})
    await hass.async_block_till_done()
    await clock.advance(3)
    await feed(hass, 11000 - 2 * TANK_VA)
    assert not _in_flight(hass, entry)
    assert world.of(PANEL) == []


async def test_a_tank_seen_off_ends_its_hold_though_the_meter_did_not_fall(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """
    A load that arrives as a tank goes is not hidden behind that tank's hold.

    Both tanks are shed and both sensors show them off, but the meter has
    not fallen: something else came on. The holds end at the next reading
    on the sensors' word, and that reading sheds the panel.
    """
    await _three_drawing(hass, world, setup_balancer, register_shed_platform)
    await feed(hass, 11000)
    hass.states.async_set(UPSTAIRS_POWER, "0", {"unit_of_measurement": "W"})
    hass.states.async_set(DOWNSTAIRS_POWER, "0", {"unit_of_measurement": "W"})
    await hass.async_block_till_done()
    assert world.of(PANEL) == []
    await clock.advance(3)
    await feed(hass, 11010)
    assert ("light", "turn_off") in world.of(PANEL)


async def test_two_sheds_that_never_land_are_given_up_together(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """
    Neither the meter nor a sensor shows them: the time bound ends both.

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


async def test_a_drop_seen_only_at_a_reading_is_held_for_one_more(
    hass, setup_balancer, register_shed_platform
):
    """
    A sensor that shows the drop as the reading arrives proves nothing of it.

    The reading may have been taken before the tank went, so the hold
    stands through it and ends at the next one.
    """
    controller = await _controller(hass, setup_balancer, register_shed_platform)
    controller.note_shed_in_flight(UPSTAIRS, TANK_VA, 9000)
    controller.note_meter_reading(9000, lambda _entity: 0.0)
    assert controller.shed_in_flight()
    controller.note_meter_reading(9000, lambda _entity: 0.0)
    assert not controller.shed_in_flight()


async def test_what_stays_held_is_judged_on_the_reading_after_a_reported_landing(
    hass, setup_balancer, register_shed_platform
):
    """
    A tank seen off leaves the other hold to the reading that follows.

    460 and a tank are held from 9000. At 7100 the two are not yet
    covered. The small one's sensor then shows it off, and the next
    reading is 7800: a load arrived. Taken out first and the tank judged
    on the 7100, its hold ended and the 7800 was judged with nothing
    held; judged on the 7800 the tank is still due.
    """
    controller = await _controller(hass, setup_balancer, register_shed_platform)
    draws = {UPSTAIRS: 460.0, DOWNSTAIRS: float(TANK_VA)}
    controller.note_shed_in_flight(UPSTAIRS, 460, 9000)
    controller.note_shed_in_flight(DOWNSTAIRS, TANK_VA, 9000)
    controller.note_meter_reading(7100, lambda entity: draws[entity])
    draws[UPSTAIRS] = 0.0
    assert controller.shed_pending_power(lambda entity: draws[entity]) > 0
    controller.note_meter_reading(7800, lambda entity: draws[entity])
    assert controller.shed_pending_power(lambda entity: draws[entity]) == TANK_VA


async def test_a_tank_shed_again_needs_evidence_of_its_own(
    hass, setup_balancer, register_shed_platform
):
    """
    What its sensor showed for the first shed says nothing of the second.

    The tank was seen off, came on and was shed again before a reading. It
    is drawing, so the reading that follows leaves its hold in place.
    """
    controller = await _controller(hass, setup_balancer, register_shed_platform)
    controller.note_shed_in_flight(UPSTAIRS, TANK_VA, 9000)
    assert controller.shed_pending_power(lambda _entity: 0.0) == TANK_VA
    controller.note_shed_in_flight(UPSTAIRS, TANK_VA, 9000)
    controller.note_meter_reading(9000, lambda _entity: float(TANK_VA))
    assert controller.shed_in_flight()


async def test_a_shed_that_did_not_happen_holds_nothing_off_the_meter(
    hass, setup_balancer, register_shed_platform
):
    """A drop of 0 for a tank takes back the hold it had."""
    controller = await _controller(hass, setup_balancer, register_shed_platform)
    controller.note_shed_in_flight(UPSTAIRS, TANK_VA, 9000)
    controller.note_shed_in_flight(DOWNSTAIRS, TANK_VA, 9000)
    controller.note_shed_in_flight(UPSTAIRS, 0, 9000)
    assert controller.shed_pending_power(lambda _entity: float(TANK_VA)) == TANK_VA
    controller.note_shed_in_flight(DOWNSTAIRS, 0, 9000)
    assert not controller.shed_in_flight()
