"""
Budget sheds and restores remember a failure, as the battery path does.

A shed that kept failing blocked the ladder, a restore that raised was tried
on every reading with a notice each time, and a release that failed while
letting go dropped the appliance from the books with its shed flag still on
(plb-16, plb-17, plb-26, x-5).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from homeassistant.exceptions import HomeAssistantError

from tests.conftest import (
    DOWNSTAIRS,
    DOWNSTAIRS_POWER,
    TANK_VA,
    UPSTAIRS,
    UPSTAIRS_POWER,
    balancer_of,
    feed,
)

if TYPE_CHECKING:
    from homeassistant.core import ServiceCall


async def _tanks_drawing(hass) -> None:
    for tank, sensor in ((UPSTAIRS, UPSTAIRS_POWER), (DOWNSTAIRS, DOWNSTAIRS_POWER)):
        hass.states.async_set(tank, "electric", {"operation_list": ["electric", "off"]})
        hass.states.async_set(sensor, str(TANK_VA), {"unit_of_measurement": "W"})
    await hass.async_block_till_done()


def _failing(hass, world, service: str, entity_id: str) -> None:
    """Make one tank's shed or release service raise; the other still works."""
    original = hass.services._services["generic_water_heater"][service]

    async def _handler(call: ServiceCall) -> None:
        targets = call.data.get("entity_id")
        targets = [targets] if isinstance(targets, str) else list(targets or [])
        if entity_id in targets:
            world.calls.append(("generic_water_heater", f"{service}_failed", entity_id))
            msg = f"{entity_id} does not answer"
            raise HomeAssistantError(msg)
        await original.job.target(call)

    hass.services.async_register("generic_water_heater", service, _handler)


async def test_a_shed_that_keeps_failing_does_not_block_the_ladder(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """The rung whose turn-off raised is skipped; the next one is shed."""
    register_shed_platform(UPSTAIRS, DOWNSTAIRS)
    await setup_balancer()
    await _tanks_drawing(hass)
    _failing(hass, world, "shed", UPSTAIRS)

    await feed(hass, 9000)
    assert ("generic_water_heater", "shed_failed", UPSTAIRS) in world.calls
    await clock.advance(3)
    await feed(hass, 9010)

    assert ("generic_water_heater", "shed") in world.of(DOWNSTAIRS), world.calls
    assert world.calls.count(("generic_water_heater", "shed_failed", UPSTAIRS)) == 1


async def test_a_restore_that_raises_waits_another_cooldown(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """Not a new call and a new notice on every reading."""
    register_shed_platform(UPSTAIRS, DOWNSTAIRS)
    entry = await setup_balancer()
    controller = balancer_of(hass, entry)._appliance_controller
    await _tanks_drawing(hass)
    await feed(hass, 9000)
    assert ("generic_water_heater", "shed") in world.of(UPSTAIRS)
    hass.states.async_set(UPSTAIRS_POWER, "0", {"unit_of_measurement": "W"})
    _failing(hass, world, "release", UPSTAIRS)

    await clock.advance(200)
    await feed(hass, 1000)
    await clock.advance(31)
    await feed(hass, 1010)
    await clock.advance(31)
    await feed(hass, 1000)

    failed = ("generic_water_heater", "release_failed", UPSTAIRS)
    assert world.calls.count(failed) == 1, world.calls
    assert UPSTAIRS in controller.get_balanced_off_appliances()


async def test_switching_balancing_off_keeps_a_tank_it_could_not_give_back(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """Refused with a message, still held, and restored later by the rules."""
    register_shed_platform(UPSTAIRS, DOWNSTAIRS)
    entry = await setup_balancer()
    balancer = balancer_of(hass, entry)
    await _tanks_drawing(hass)
    await feed(hass, 9000)
    assert ("generic_water_heater", "shed") in world.of(UPSTAIRS)
    _failing(hass, world, "release", UPSTAIRS)
    subentry = next(
        sub for sub in entry.subentries.values() if sub.data["appliance"] == UPSTAIRS
    )

    with pytest.raises(HomeAssistantError):
        await balancer.async_set_appliance_balancing(
            subentry.subentry_id, enabled=False
        )

    assert UPSTAIRS in balancer._appliance_controller.get_balanced_off_appliances()
    assert balancer.is_balanced(UPSTAIRS)
    assert entry.subentries[subentry.subentry_id].data["balancing_enabled"]


async def test_disabling_keeps_a_tank_it_could_not_give_back(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """Dropped from the books, the tank kept its shed flag with no one to lift it."""
    register_shed_platform(UPSTAIRS, DOWNSTAIRS)
    entry = await setup_balancer()
    balancer = balancer_of(hass, entry)
    await _tanks_drawing(hass)
    await feed(hass, 9000)
    _failing(hass, world, "release", UPSTAIRS)

    await balancer.async_disable_and_restore()

    assert UPSTAIRS in balancer._appliance_controller.get_balanced_off_appliances()


async def test_a_tank_that_comes_back_shed_is_adopted(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """Unavailable at startup, it could not say it was shed until it came back."""
    register_shed_platform(UPSTAIRS, DOWNSTAIRS)
    hass.states.async_set(UPSTAIRS, "unavailable", {})
    entry = await setup_balancer()
    controller = balancer_of(hass, entry)._appliance_controller
    assert UPSTAIRS not in controller.get_balanced_off_appliances()

    hass.states.async_set(
        UPSTAIRS,
        "electric",
        {"operation_list": ["electric", "off"], "load_shed": True},
    )
    await hass.async_block_till_done()

    assert UPSTAIRS in controller.get_balanced_off_appliances()


async def test_balancing_stays_on_for_an_appliance_held_for_the_battery(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """Its turn-on would be refused and undone at once: a relay cycled."""
    register_shed_platform(UPSTAIRS, DOWNSTAIRS)
    entry = await setup_balancer()
    balancer = balancer_of(hass, entry)
    await _tanks_drawing(hass)
    await feed(hass, 9000)
    world.clear()
    balancer._appliance_controller.battery_hold = "Battery protection: test"
    subentry = next(
        sub for sub in entry.subentries.values() if sub.data["appliance"] == UPSTAIRS
    )

    with pytest.raises(HomeAssistantError):
        await balancer.async_set_appliance_balancing(
            subentry.subentry_id, enabled=False
        )

    assert world.of(UPSTAIRS) == [], world.calls
    assert balancer.is_balanced(UPSTAIRS)


async def test_a_timer_restore_that_raises_keeps_the_size_and_waits(
    hass, world, clock, setup_balancer, monkeypatch
):
    """The cooldown timer remembers a failure as the meter path does."""
    entry = await setup_balancer()
    controller = balancer_of(hass, entry)._appliance_controller
    controller.mark_appliance_balanced_off(UPSTAIRS, "test shed")
    controller.set_expected_power_restoration(UPSTAIRS, 2000)

    async def _raises(*_args: object, **_kwargs: object) -> bool:
        msg = "cloud timeout"
        raise HomeAssistantError(msg)

    monkeypatch.setattr(controller, "turn_on_appliance_service", _raises)
    await clock.advance(200)

    assert await controller._turn_on_from_timer(UPSTAIRS, 2000, "test") is False
    assert UPSTAIRS in controller.restore_failed
    assert controller.get_expected_power_restoration(UPSTAIRS) == 2000
    assert controller.is_in_cooldown(UPSTAIRS), "retried on the next reading"


async def test_a_tank_seen_running_that_comes_back_shed_is_left_alone(
    hass, world, clock, setup_balancer, register_shed_platform
):
    """Only what was never seen since setup is adopted: no switch on a return."""
    register_shed_platform(UPSTAIRS, DOWNSTAIRS)
    entry = await setup_balancer()
    controller = balancer_of(hass, entry)._appliance_controller
    await _tanks_drawing(hass)
    hass.states.async_set(UPSTAIRS, "unavailable", {})
    await hass.async_block_till_done()
    hass.states.async_set(
        UPSTAIRS,
        "electric",
        {"operation_list": ["electric", "off"], "load_shed": True},
    )
    await hass.async_block_till_done()

    assert UPSTAIRS not in controller.get_balanced_off_appliances()
