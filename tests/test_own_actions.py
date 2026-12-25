"""
The balancer must recognise the results of its own actions.

Two ways it used to misread itself, both seen on the production tanks:

- A shed whose service call failed after the shed had already landed was
  forgotten, because only an appliance reading "off" counted as stopped. A shed
  tank keeps reporting its operation mode, so the balancer dropped it from its
  books and never released it.
- A restore came back through the turn-on handler as if a person had switched
  the tank on, and the veto meant for people shed it again within the second.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.power_load_balancer.const import LOAD_CONSTANT_POWER
from tests.conftest import (
    ARM_LEVEL,
    DOWNSTAIRS,
    TANK_VA,
    UPSTAIRS,
    UPSTAIRS_POWER,
    balancer_of,
    feed,
    hold,
    ladder,
)

if TYPE_CHECKING:
    from homeassistant.core import ServiceCall

PENDING = "sensor.power_load_balancer_pending_actions"


async def test_a_shed_that_landed_but_errored_is_still_released(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """A failed call that still shed the tank must not orphan the shed."""
    register_shed_platform(UPSTAIRS, DOWNSTAIRS)

    async def _shed_then_fail(call: ServiceCall) -> None:
        world.calls.append(("generic_water_heater", "shed", UPSTAIRS))
        state = hass.states.get(UPSTAIRS)
        attributes = dict(state.attributes)
        attributes["load_shed"] = True
        hass.states.async_set(UPSTAIRS, state.state, attributes)
        msg = "relay acknowledgement timed out"
        raise HomeAssistantError(msg)

    hass.services.async_register("generic_water_heater", "shed", _shed_then_fail)
    entry = await setup_balancer()
    hass.states.async_set(UPSTAIRS, "electric", {"operation_list": ["electric", "off"]})
    hass.states.async_set(UPSTAIRS_POWER, str(TANK_VA), {"unit_of_measurement": "W"})
    await hold(hass, ARM_LEVEL + 60, 75, clock)

    assert hass.states.get(UPSTAIRS).attributes.get("load_shed") is True
    controller = balancer_of(hass, entry)._appliance_controller
    assert UPSTAIRS in controller.get_balanced_off_appliances(), (
        "forgot a tank whose shed landed before the call failed"
    )

    hass.states.async_set(UPSTAIRS_POWER, "0", {"unit_of_measurement": "W"})
    await hold(hass, 2000, 600, clock)

    assert ("generic_water_heater", "release") in world.of(UPSTAIRS), (
        "a quiet house never got the tank back"
    )


async def test_the_balancer_does_not_veto_its_own_restore(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """
    A restore sized on the measured draw must not be undone by the rating.

    The tank measured 1700 W when it was shed but is rated 2050 W. The restore
    fits on the measured draw; the veto, sizing on the rating, did not, so it
    shed the tank the balancer had just released.
    """
    register_shed_platform(UPSTAIRS, DOWNSTAIRS)
    entry = await setup_balancer(power_sensors=ladder(upstairs_nameplate=TANK_VA))
    hass.states.async_set(UPSTAIRS, "electric", {"operation_list": ["electric", "off"]})
    hass.states.async_set(UPSTAIRS_POWER, "1700", {"unit_of_measurement": "W"})
    await hold(hass, ARM_LEVEL + 60, 75, clock)
    assert world.services_for(UPSTAIRS) == ["shed"]

    hass.states.async_set(UPSTAIRS_POWER, "0", {"unit_of_measurement": "W"})
    # 1900 W of headroom: room for the measured 1700 W plus the restore
    # margin, not for the rated 2050 W.
    await hold(hass, ARM_LEVEL - 1900, 400, clock)

    assert world.services_for(UPSTAIRS) == ["shed", "release"], (
        f"undid its own restore: {world.services_for(UPSTAIRS)}"
    )
    controller = balancer_of(hass, entry)._appliance_controller
    assert UPSTAIRS not in controller.get_balanced_off_appliances()


async def test_an_ac_shed_at_low_speed_waits_for_room_for_its_rating(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """
    What a compressor drew when it was shed is not what it comes back on.

    Shed while it turned slowly, at 600 W, it was given back into a house
    with room for those 600 W. The turn-on counted its rated 3000 W, which
    put the house over its budget, and it was shed again within the second.
    A compressor climbs to about its rating within minutes of starting, so
    that is what it waits for. A tank is still given back on what it drew,
    as the test above says.
    """
    register_shed_platform(UPSTAIRS, DOWNSTAIRS)
    rungs = ladder(upstairs_nameplate=3000)
    rungs[0]["load_type"] = LOAD_CONSTANT_POWER
    await setup_balancer(power_sensors=rungs)
    hass.states.async_set(UPSTAIRS, "electric", {"operation_list": ["electric", "off"]})
    hass.states.async_set(UPSTAIRS_POWER, "600", {"unit_of_measurement": "W"})
    await hold(hass, ARM_LEVEL + 60, 75, clock)
    assert world.services_for(UPSTAIRS) == ["shed"]

    hass.states.async_set(UPSTAIRS_POWER, "0", {"unit_of_measurement": "W"})
    # 840 W of headroom: room for the 600 W it drew plus the restore margin,
    # not for its rated 3000 W.
    await hold(hass, ARM_LEVEL - 840, 400, clock)
    assert world.services_for(UPSTAIRS) == ["shed"], (
        f"given back on its low speed: {world.services_for(UPSTAIRS)}"
    )

    await hold(hass, ARM_LEVEL - 3300, 60, clock)
    assert world.services_for(UPSTAIRS) == ["shed", "release"]


@pytest.mark.parametrize(
    ("room", "services"),
    [(840, ["shed"]), (3300, ["shed", "release"])],
    ids=["room-for-its-low-speed", "room-for-its-rating"],
)
@pytest.mark.usefixtures("live_timers")
async def test_the_cooldown_timer_sizes_an_ac_on_its_rating_too(  # noqa: PLR0913, PLR0917
    hass, world, clock, setup_balancer, register_shed_platform, room, services
):
    """
    The timer and the pending sensor go by the size a reading is judged on.

    On a meter that goes on reading the same, only the cooldown's own timer
    brings an appliance back. It must wait for the rated 3000 W as well, and
    the pending sensor must name that headroom, not what the 600 W need.
    """
    register_shed_platform(UPSTAIRS, DOWNSTAIRS)
    rungs = ladder(upstairs_nameplate=3000)
    rungs[0]["load_type"] = LOAD_CONSTANT_POWER
    await setup_balancer(power_sensors=rungs)
    hass.states.async_set(UPSTAIRS, "electric", {"operation_list": ["electric", "off"]})
    hass.states.async_set(UPSTAIRS_POWER, "600", {"unit_of_measurement": "W"})
    await hold(hass, ARM_LEVEL + 60, 75, clock)
    assert world.services_for(UPSTAIRS) == ["shed"]

    hass.states.async_set(UPSTAIRS_POWER, "0", {"unit_of_measurement": "W"})
    hass.states.async_set(UPSTAIRS, "off", {"operation_list": ["electric", "off"]})
    await feed(hass, ARM_LEVEL - room)
    pending = hass.states.get(PENDING).attributes["pending"]
    waiting = next(item for item in pending if item["entity_id"] == UPSTAIRS)
    assert waiting["needs_watts"] == 3000 + round(ARM_LEVEL * 0.02), waiting

    await clock.advance(181)
    # The timer is a background task, which a plain wait leaves out.
    await hass.async_block_till_done(wait_background_tasks=True)
    assert world.services_for(UPSTAIRS) == services


async def test_a_tank_shed_while_idle_is_restored_on_its_rating(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """
    A standby reading taken at the shed is not the tank's size.

    The tank was on with its thermostat satisfied, reading 8 W, when the
    sustained load shed it. Sized on those 8 W it was released into a house
    with room for little more, and its 2050 W element followed.
    """
    register_shed_platform(UPSTAIRS, DOWNSTAIRS)
    entry = await setup_balancer(power_sensors=ladder(upstairs_nameplate=TANK_VA))
    hass.states.async_set(UPSTAIRS, "electric", {"operation_list": ["electric", "off"]})
    hass.states.async_set(UPSTAIRS_POWER, "8", {"unit_of_measurement": "W"})
    await hold(hass, ARM_LEVEL + 60, 75, clock)
    assert world.services_for(UPSTAIRS) == ["shed"]
    controller = balancer_of(hass, entry)._appliance_controller
    assert controller.get_expected_power_restoration(UPSTAIRS) == TANK_VA

    # 250 W of headroom: room for the 8 W it showed, not for its element.
    await hold(hass, ARM_LEVEL - 250, 400, clock)
    assert world.services_for(UPSTAIRS) == ["shed"], (
        f"released on a standby reading: {world.services_for(UPSTAIRS)}"
    )


async def test_a_person_turning_on_into_an_overload_is_still_vetoed(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """Skipping the veto for the balancer's restores must not skip it for people."""
    register_shed_platform(UPSTAIRS, DOWNSTAIRS)
    entry = await setup_balancer(power_sensors=ladder(upstairs_nameplate=TANK_VA))
    hass.states.async_set(UPSTAIRS, "electric", {"operation_list": ["electric", "off"]})
    hass.states.async_set(UPSTAIRS_POWER, str(TANK_VA), {"unit_of_measurement": "W"})
    await hold(hass, ARM_LEVEL + 60, 75, clock)
    hass.states.async_set(UPSTAIRS_POWER, "0", {"unit_of_measurement": "W"})
    await hold(hass, ARM_LEVEL - 100, 30, clock)
    assert world.services_for(UPSTAIRS) == ["shed"]

    # Someone asks for heat by hand: the tank clears its own shed.
    state = hass.states.get(UPSTAIRS)
    attributes = dict(state.attributes)
    attributes["load_shed"] = False
    hass.states.async_set(UPSTAIRS, state.state, attributes)
    await hass.async_block_till_done()

    assert world.services_for(UPSTAIRS) == ["shed", "shed"], (
        "let a person push the house past its budget"
    )
    controller = balancer_of(hass, entry)._appliance_controller
    assert UPSTAIRS in controller.get_balanced_off_appliances()
    log = hass.states.get("sensor.power_load_balancer_log").attributes["events"]
    assert any("turn-on vetoed" in line for line in log), log
