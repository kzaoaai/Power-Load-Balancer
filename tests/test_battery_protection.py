"""
Battery protection: a low battery turns the balanced appliances off.

The other rules answer a load that is too high now. This one answers a
battery that is running out: at or below the cutoff every balanced appliance
goes off and stays off, until a supply carries the house or the battery is
back above the cutoff by a margin. What these tests guard is a night that
ends with no power at all, and its opposite, a house kept cold for a reading
that was never true.
"""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from typing import TYPE_CHECKING

import pytest
import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_FINAL_WRITE
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.power_load_balancer.battery_guard import (
    RELEASE,
    RELEASED_BY_LEVEL,
    RELEASED_BY_SUPPLY,
    RELEASED_BY_SWITCH,
    SWEEP,
    TRIP,
    BatteryGuard,
    battery_level,
    clamp_cutoff,
)
from custom_components.power_load_balancer.const import shed_store_key
from custom_components.power_load_balancer.diagnostics import (
    async_get_config_entry_diagnostics,
)
from tests.conftest import (
    BUDGET,
    DOWNSTAIRS,
    MAIN_SENSOR,
    TANK_VA,
    UPSTAIRS,
    UPSTAIRS_POWER,
    balancer_of,
    hold,
    ladder,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant, ServiceCall

BATTERY = "sensor.pack_state_of_charge"
PANEL = "light.radiant_panel"
PANEL_POWER = "sensor.radiant_panel_power"
SOURCE = "sensor.house_supply"
SWITCH = "switch.power_load_balancer_battery_protection"
CUTOFF = "number.power_load_balancer_battery_cutoff"
ENABLED = "switch.power_load_balancer_enabled"
PENDING = "sensor.power_load_balancer_pending_actions"
LOG = "sensor.power_load_balancer_log"
NOTIFY_SERVICE = "mobile_app_test"

BATTERY_ATTRIBUTES = {"unit_of_measurement": "%", "device_class": "battery"}
SUPPLY_BUDGETS = {"Solar": 8000, "Battery": 8000, "Utility": 8000, "Generator": 8000}
WAIT_TEXT = "waiting for the battery to reach 25% or a supply to carry the house"


def _rungs() -> list[dict]:
    """
    Return the two tanks and, most important, a radiant panel.

    The panel is a light because the balancer's own switches load the real
    switch services, which would answer for a made-up switch.
    """
    return [
        *ladder(),
        {
            "appliance": PANEL,
            "entity_id": PANEL_POWER,
            "name": "Radiant Panel",
            "importance": 3,
        },
    ]


def _obedient(hass: HomeAssistant, world) -> None:
    """Make the appliances do what they are told, as real ones do."""

    def _handler(domain: str, service: str, state_for):
        async def _handle(call: ServiceCall) -> None:
            entity_id = call.data.get("entity_id")
            if isinstance(entity_id, list):
                entity_id = entity_id[0]
            world.calls.append((domain, service, entity_id))
            old = hass.states.get(entity_id)
            hass.states.async_set(
                entity_id, state_for(call), dict(old.attributes) if old else {}
            )

        hass.services.async_register(domain, service, _handle)

    _handler("light", "turn_on", lambda _call: "on")
    _handler("light", "turn_off", lambda _call: "off")
    _handler("water_heater", "turn_on", lambda _call: "electric")
    _handler("water_heater", "turn_off", lambda _call: "off")
    _handler(
        "water_heater",
        "set_operation_mode",
        lambda call: call.data.get("operation_mode", "off"),
    )


async def _protected(
    hass: HomeAssistant,
    world,
    setup_balancer,
    *,
    level: str = "80",
    source: str = "Battery",
    **overrides: object,
):
    """Set up a house on its battery, with battery protection on."""
    _obedient(hass, world)
    hass.states.async_set(PANEL, "off", {})
    hass.states.async_set(PANEL_POWER, "0", {"unit_of_measurement": "W"})
    hass.states.async_set(BATTERY, level, BATTERY_ATTRIBUTES)
    hass.states.async_set(SOURCE, source)
    options: dict[str, object] = {
        "battery_protection": True,
        "battery_entity": BATTERY,
        "battery_supply_states": ["Utility", "Generator"],
        "budget_source_entity": SOURCE,
        "budget_source_map": dict(SUPPLY_BUDGETS),
        "budget_raise_delay_seconds": 0,
        "power_sensors": _rungs(),
    }
    options.update(overrides)
    return await setup_balancer(**options)


async def _running(hass: HomeAssistant) -> None:
    """Upstairs tank heating, the panel on but idle, downstairs tank off."""
    hass.states.async_set(UPSTAIRS, "electric", {"operation_list": ["electric", "off"]})
    hass.states.async_set(UPSTAIRS_POWER, str(TANK_VA), {"unit_of_measurement": "W"})
    hass.states.async_set(PANEL, "on", {})
    hass.states.async_set(PANEL_POWER, "0", {"unit_of_measurement": "W"})
    await hass.async_block_till_done()


async def _level(hass: HomeAssistant, value: object) -> None:
    hass.states.async_set(BATTERY, str(value), BATTERY_ATTRIBUTES)
    await hass.async_block_till_done()


async def _supply(hass: HomeAssistant, value: str) -> None:
    hass.states.async_set(SOURCE, value)
    await hass.async_block_till_done()


async def _wait(hass: HomeAssistant, clock, seconds: float) -> None:
    """Let time pass with no new reading: only the balancer's timers run."""
    await clock.advance(seconds)
    async_fire_time_changed(
        hass, dt_util.utcnow() + timedelta(seconds=1), fire_all=True
    )
    await hass.async_block_till_done()


async def _tripped(hass: HomeAssistant, world, clock, *, level: object = 20) -> None:
    """Run the house down to a level at the cutoff and let protection act."""
    await _running(hass)
    await _level(hass, level)
    await _wait(hass, clock, 61)
    assert _is_off(hass, UPSTAIRS), "the tank was not turned off"
    assert _is_off(hass, PANEL), "the panel was not turned off"
    for sensor in (UPSTAIRS_POWER, PANEL_POWER):
        hass.states.async_set(sensor, "0", {"unit_of_measurement": "W"})
    await hass.async_block_till_done()
    world.clear()


def _is_off(hass: HomeAssistant, entity_id: str) -> bool:
    return hass.states.get(entity_id).state == "off"


def _turned_on(world) -> list[str]:
    """Return the appliances the balancer brought back, in order."""
    return [
        entity
        for domain, service, entity in world.calls
        if service == "turn_on"
        or (domain == "water_heater" and service == "set_operation_mode")
    ]


def _protection(hass: HomeAssistant, entry) -> dict:
    return balancer_of(hass, entry).get_diagnostics_snapshot()["battery_protection"]


# The decision itself, with no Home Assistant around it.


def test_the_guard_trips_only_after_the_whole_dwell() -> None:
    guard = BatteryGuard(cutoff=20)
    assert guard.evaluate(20, supply=False, now=0) is None
    assert guard.evaluate(19, supply=False, now=59) is None
    assert guard.evaluate(19, supply=False, now=60) == TRIP
    assert guard.held


def test_the_guard_starts_the_dwell_again_after_a_better_reading() -> None:
    guard = BatteryGuard(cutoff=20)
    guard.evaluate(18, supply=False, now=0)
    assert guard.evaluate(21, supply=False, now=30) is None
    assert guard.evaluate(18, supply=False, now=40) is None
    assert guard.evaluate(18, supply=False, now=99) is None
    assert guard.evaluate(18, supply=False, now=100) == TRIP


def test_the_guard_releases_at_the_margin_and_not_below() -> None:
    guard = BatteryGuard(cutoff=20)
    guard.evaluate(20, supply=False, now=0)
    guard.evaluate(20, supply=False, now=60)
    assert guard.evaluate(24.9, supply=False, now=100) is None
    assert guard.held
    assert guard.evaluate(25, supply=False, now=200) == RELEASE
    assert guard.released_by == RELEASED_BY_LEVEL
    assert not guard.held


def test_the_guard_releases_for_a_supply_and_for_the_switch() -> None:
    guard = BatteryGuard(cutoff=20)
    guard.evaluate(10, supply=False, now=0)
    guard.evaluate(10, supply=False, now=60)
    assert guard.evaluate(10, supply=True, now=61) is None, "one reading released it"
    assert guard.seconds_to_next_look(61) == 60
    assert guard.evaluate(10, supply=False, now=70) is None
    assert guard.evaluate(10, supply=True, now=80) is None
    assert guard.evaluate(10, supply=True, now=139) is None, "a flip kept its dwell"
    assert guard.evaluate(10, supply=True, now=140) == RELEASE
    assert guard.released_by == RELEASED_BY_SUPPLY

    guard.evaluate(10, supply=False, now=100)
    guard.evaluate(10, supply=False, now=160)
    guard.armed = False
    assert guard.evaluate(10, supply=False, now=161) == RELEASE
    assert guard.released_by == RELEASED_BY_SWITCH
    assert guard.evaluate(10, supply=False, now=400) is None, "tripped while off"


def test_the_guard_ignores_a_reading_it_cannot_believe() -> None:
    guard = BatteryGuard(cutoff=20)
    guard.evaluate(10, supply=False, now=0)
    assert guard.evaluate(None, supply=False, now=30) is None
    assert guard.evaluate(10, supply=False, now=60) is None, "the dwell was not broken"
    assert guard.evaluate(10, supply=False, now=120) == TRIP
    assert guard.evaluate(None, supply=False, now=130) is None
    assert guard.held, "an unreadable battery ended the hold"


def test_a_held_guard_looks_again_every_dwell_at_or_below_the_cutoff() -> None:
    guard = BatteryGuard(cutoff=20)
    guard.evaluate(20, supply=False, now=0)
    assert guard.evaluate(20, supply=False, now=60) == TRIP
    assert guard.evaluate(20, supply=False, now=119) is None
    assert guard.evaluate(19, supply=False, now=120) == SWEEP
    assert guard.seconds_to_trip(120) == 60, "the next look needs a new reading"
    assert guard.evaluate(19, supply=False, now=180) == SWEEP
    assert guard.held

    assert guard.evaluate(22, supply=False, now=240) is None
    assert guard.evaluate(22, supply=False, now=600) is None, "looked above the cutoff"
    assert guard.seconds_to_trip(600) is None


def test_the_restore_level_stops_at_full() -> None:
    assert BatteryGuard(cutoff=20).restore_level == 25
    assert BatteryGuard(cutoff=95).restore_level == 100


@pytest.mark.parametrize(
    ("raw", "level"),
    [
        ("42", 42.0),
        ("0", 0.0),
        ("100", 100.0),
        ("unknown", None),
        ("unavailable", None),
        ("", None),
        (None, None),
        ("-1", None),
        ("100.5", None),
        ("nan", None),
        ("inf", None),
    ],
)
def test_only_a_percentage_is_a_battery_level(raw, level) -> None:
    assert battery_level(raw) == level


@pytest.mark.parametrize(
    ("value", "cutoff"),
    [(30, 30.0), (1, 5.0), (99, 95.0), ("x", 20.0), (None, 20.0), ("nan", 20.0)],
)
def test_a_cutoff_stays_within_what_the_slider_offers(value, cutoff) -> None:
    assert clamp_cutoff(value, 20) == cutoff


# Turning off.


async def test_a_low_battery_turns_every_appliance_off(
    hass, world, clock, setup_balancer
):
    """Everything that is on goes off, an idle one included; nothing else."""
    entry = await _protected(hass, world, setup_balancer)
    await _running(hass)

    await _level(hass, 20)
    await _wait(hass, clock, 59)
    assert not world.calls, f"acted before the dwell was over: {world.calls}"

    await _wait(hass, clock, 2)
    assert _is_off(hass, UPSTAIRS)
    assert _is_off(hass, PANEL), "an appliance on but idle would start later"
    assert not world.of(DOWNSTAIRS), "an appliance already off was touched"
    assert _protection(hass, entry)["held"] is True


async def test_a_reading_above_the_cutoff_turns_nothing_off(
    hass, world, clock, setup_balancer
):
    await _protected(hass, world, setup_balancer)
    await _running(hass)
    await _level(hass, 21)
    await _wait(hass, clock, 600)
    assert not world.calls, world.calls


async def test_one_bad_poll_turns_nothing_off(hass, world, clock, setup_balancer):
    """A pack that reports 0 % for one poll must not black out the heating."""
    entry = await _protected(hass, world, setup_balancer)
    await _running(hass)
    await _level(hass, 0)
    await _wait(hass, clock, 10)
    await _level(hass, 62)
    await _wait(hass, clock, 600)
    assert not world.calls, world.calls
    assert _protection(hass, entry)["held"] is False


@pytest.mark.parametrize("reading", ["unknown", "unavailable", "-5", "140", "low"])
async def test_a_reading_that_cannot_be_believed_turns_nothing_off(
    hass, world, clock, setup_balancer, reading
):
    """And it breaks the dwell: the cutoff must be seen held for all of it."""
    await _protected(hass, world, setup_balancer)
    await _running(hass)
    await _level(hass, reading)
    await _wait(hass, clock, 600)
    assert not world.calls, world.calls

    await _level(hass, 15)
    await _wait(hass, clock, 40)
    await _level(hass, reading)
    await _level(hass, 15)
    await _wait(hass, clock, 40)
    assert not world.calls, "two half dwells either side of a gap counted as one"
    await _wait(hass, clock, 21)
    assert _is_off(hass, UPSTAIRS)


async def test_nothing_is_turned_off_while_a_supply_carries_the_house(
    hass, world, clock, setup_balancer
):
    """On the grid a low battery is charging, not running out."""
    await _protected(hass, world, setup_balancer, level="10", source="Utility")
    await _running(hass)
    await _wait(hass, clock, 600)
    assert not world.calls, world.calls

    await _supply(hass, "Battery")
    await _wait(hass, clock, 59)
    assert not world.calls, "the dwell did not start when the supply left"
    await _wait(hass, clock, 2)
    assert _is_off(hass, UPSTAIRS)
    assert _is_off(hass, PANEL)


async def test_a_supply_state_that_says_nothing_keeps_the_last_answer(
    hass, world, clock, setup_balancer
):
    """An inverter dropping off the network is not the grid going away."""
    await _protected(hass, world, setup_balancer, level="10", source="Utility")
    await _running(hass)
    await _supply(hass, "unavailable")
    await _wait(hass, clock, 600)
    assert not world.calls, world.calls


async def test_solar_counts_as_running_on_the_battery(
    hass, world, clock, setup_balancer
):
    """Only the states named as a supply stop a trip."""
    await _protected(hass, world, setup_balancer, level="10", source="Solar")
    await _running(hass)
    await _wait(hass, clock, 61)
    assert _is_off(hass, UPSTAIRS)


# Staying off.


async def test_held_appliances_stay_off_with_room_to_spare(
    hass, world, clock, setup_balancer
):
    """Neither a quiet meter nor a cooldown running out brings one back."""
    entry = await _protected(hass, world, setup_balancer)
    await _tripped(hass, world, clock)

    await hold(hass, 1000, 600, clock)
    await _wait(hass, clock, 600)
    assert not _turned_on(world), _turned_on(world)
    assert _protection(hass, entry)["held"] is True


async def test_a_level_short_of_the_margin_does_not_give_them_back(
    hass, world, clock, setup_balancer
):
    """A pack resting after its load is cut climbs a little by itself."""
    await _protected(hass, world, setup_balancer)
    await _tripped(hass, world, clock)
    await clock.advance(600)

    await _level(hass, 24)
    await hold(hass, 1000, 120, clock)
    assert not _turned_on(world), _turned_on(world)


async def test_a_turn_on_by_hand_is_refused_while_held(
    hass, world, clock, setup_balancer
):
    """And the appliance is still given back with the rest."""
    await _protected(hass, world, setup_balancer)
    await _tripped(hass, world, clock)
    await clock.advance(600)

    hass.states.async_set(PANEL, "on", {})
    await hass.async_block_till_done()
    assert world.of(PANEL) == [("light", "turn_off")], world.calls
    log = hass.states.get(LOG).attributes["events"]
    assert any("turn-on vetoed" in line and "battery" in line for line in log), log

    world.clear()
    await _supply(hass, "Utility")
    await hold(hass, 1000, 120, clock)
    assert PANEL in _turned_on(world), _turned_on(world)


async def test_the_pending_sensor_says_what_they_wait_for(
    hass, world, clock, setup_balancer
):
    """One fixed sentence, not one that is rewritten on every reading."""
    await _protected(hass, world, setup_balancer)
    await _tripped(hass, world, clock)
    await hold(hass, 1000, 20, clock)

    def _restores() -> dict[str, dict]:
        pending = hass.states.get(PENDING).attributes["pending"]
        return {i["entity_id"]: i for i in pending if i["action"] == "restore"}

    before = _restores()
    assert set(before) == {UPSTAIRS, PANEL}, before
    for item in before.values():
        assert item["reason"] == WAIT_TEXT, item
        assert item["due_at"] is None, item
        assert item["shed_reason"].startswith("Battery protection"), item

    await _level(hass, 22)
    assert _restores() == before, "the text follows the battery level"


async def test_without_supply_states_only_the_level_is_named(
    hass, world, clock, setup_balancer
):
    await _protected(hass, world, setup_balancer, battery_supply_states=[])
    await _tripped(hass, world, clock)
    await hold(hass, 1000, 20, clock)
    pending = hass.states.get(PENDING).attributes["pending"]
    assert pending[0]["reason"] == "waiting for the battery to reach 25%", pending


async def test_an_appliance_that_would_not_turn_off_is_tried_again(
    hass, world, clock, setup_balancer
):
    """
    An appliance that misses the call must not run the night on the battery.

    It is tried again at the next look and then after ever longer gaps, and
    the failure is a notification once, not every time.
    """
    await _protected(hass, world, setup_balancer)
    stubborn = True

    async def _turn_off(_call: ServiceCall) -> None:
        world.calls.append(("light", "turn_off", PANEL))
        if stubborn:
            message = "the device did not answer"
            raise HomeAssistantError(message)
        hass.states.async_set(PANEL, "off", {})

    hass.services.async_register("light", "turn_off", _turn_off)
    told: dict[str, list[str]] = {"shed": [], "problem": []}

    def _note(event) -> None:
        if event.data["category"] in told:
            told[event.data["category"]].append(event.data["message"])

    hass.bus.async_listen("power_load_balancer_event", _note)
    await _running(hass)
    await _level(hass, 20)
    await _wait(hass, clock, 61)
    assert _is_off(hass, UPSTAIRS)
    assert not _is_off(hass, PANEL)
    assert world.count(PANEL, "turn_off") == 1

    tries = []
    for _look in range(16):
        await _wait(hass, clock, 61)
        tries.append(world.count(PANEL, "turn_off"))
    assert tries[0] == 2, "not tried again at the very next look"
    assert tries[-1] == 5, f"asked every minute, or given up on: {tries}"
    assert len(told["shed"]) == 1, f"every attempt was announced: {told['shed']}"
    assert len(told["problem"]) == 1, f"every failure was a problem: {told['problem']}"

    stubborn = False
    for _look in range(15):
        await _wait(hass, clock, 61)
    assert _is_off(hass, PANEL), "given up on for good"


async def test_an_appliance_that_ignored_the_call_is_turned_off_at_the_next_look(
    hass, world, clock, setup_balancer
):
    """
    A call that is accepted and not obeyed leaves the panel on, on the books as off.

    What the next look goes by is the appliance's state, not the books.
    """
    await _protected(hass, world, setup_balancer)
    obeys = False

    async def _turn_off(_call: ServiceCall) -> None:
        world.calls.append(("light", "turn_off", PANEL))
        if obeys:
            hass.states.async_set(PANEL, "off", {})

    hass.services.async_register("light", "turn_off", _turn_off)
    await _running(hass)
    await _level(hass, 20)
    await _wait(hass, clock, 61)
    assert not _is_off(hass, PANEL)

    obeys = True
    await _wait(hass, clock, 61)
    assert world.count(PANEL, "turn_off") == 2, world.calls
    assert _is_off(hass, PANEL)


async def test_an_appliance_back_on_unasked_is_turned_off_at_the_cutoff(
    hass, world, clock, setup_balancer
):
    """
    A tank that rejoins the network heating sends no turn-on to refuse.

    Above the cutoff it is left alone. At the cutoff it is one more appliance
    that is on: turned off after a dwell, and announced once for the hold
    however often it comes back.
    """
    await _protected(hass, world, setup_balancer)
    await _tripped(hass, world, clock)
    told: list[str] = []

    def _note(event) -> None:
        if event.data["category"] == "shed":
            told.append(event.data["message"])

    hass.bus.async_listen("power_load_balancer_event", _note)

    async def _rejoins_heating() -> None:
        attributes = {"operation_list": ["electric", "off"]}
        hass.states.async_set(DOWNSTAIRS, "unavailable", attributes)
        await hass.async_block_till_done()
        hass.states.async_set(DOWNSTAIRS, "electric", attributes)
        await hass.async_block_till_done()

    await _level(hass, 22)
    await _rejoins_heating()
    await _wait(hass, clock, 600)
    assert not world.of(DOWNSTAIRS), "turned off for coming back from unavailable"

    await _level(hass, 20)
    await _wait(hass, clock, 59)
    assert not world.of(DOWNSTAIRS), "no dwell before the second look"
    await _wait(hass, clock, 2)
    assert _is_off(hass, DOWNSTAIRS)
    found = (
        "Battery protection: battery at 20% (cutoff 20%). "
        f"Found on, turning off {DOWNSTAIRS}."
    )
    assert told == [found], told

    await _rejoins_heating()
    await _wait(hass, clock, 61)
    assert _is_off(hass, DOWNSTAIRS), "the second time it was left on"
    assert len(told) == 1, told


@pytest.mark.parametrize("state_shows", ["during the call", "after the call"])
async def test_a_restore_on_its_way_when_protection_trips_does_not_stand(
    hass, world, clock, setup_balancer, state_shows
):
    """
    A turn-on already sent when the hold begins must not leave the panel on.

    The trip finds it off and skips it; the turn-on then lands as the
    balancer's own, which nothing used to refuse. And once it is off again it
    is still held, to come back with the rest.
    """
    entry = await _protected(hass, world, setup_balancer)
    await _tripped(hass, world, clock)
    await clock.advance(600)

    async def _slow_turn_on(_call: ServiceCall) -> None:
        world.calls.append(("light", "turn_on", PANEL))
        hass.states.async_set(BATTERY, "20", BATTERY_ATTRIBUTES)
        await asyncio.sleep(0)
        clock._now += 61
        hass.states.async_set(BATTERY, "19", BATTERY_ATTRIBUTES)
        await asyncio.sleep(0)
        if state_shows == "during the call":
            hass.states.async_set(PANEL, "on", {})

    hass.services.async_register("light", "turn_on", _slow_turn_on)
    await _level(hass, 25)
    assert _protection(hass, entry)["held"] is True, "the trip did not land mid-call"
    if state_shows == "after the call":
        hass.states.async_set(PANEL, "on", {})
        await hass.async_block_till_done()
    assert _is_off(hass, PANEL), "on for the whole hold"

    await _level(hass, 22)
    await _wait(hass, clock, 600)
    assert _is_off(hass, PANEL)

    _obedient(hass, world)
    world.clear()
    await _supply(hass, "Utility")
    await hold(hass, 1000, 200, clock)
    assert PANEL in _turned_on(world), "turned off and then forgotten"


async def test_a_timer_restore_on_its_way_when_the_hold_begins_does_not_stand(
    hass, world, clock, setup_balancer
):
    """The cooldown timer's turn-on is refused the same way, and keeps its size."""
    entry = await _protected(hass, world, setup_balancer)
    balancer = balancer_of(hass, entry)
    controller = balancer._appliance_controller

    async def _slow_turn_on(_call: ServiceCall) -> None:
        world.calls.append(("light", "turn_on", PANEL))
        controller.set_battery_hold("Battery protection: test")
        await asyncio.sleep(0)
        hass.states.async_set(PANEL, "on", {})

    hass.services.async_register("light", "turn_on", _slow_turn_on)
    controller.mark_appliance_balanced_off(PANEL, "test shed")
    controller.schedule_auto_turn_on(PANEL, 700, lambda: 1000.0, lambda: BUDGET)
    await hass.async_block_till_done()
    async_fire_time_changed(
        hass, dt_util.utcnow() + timedelta(seconds=121), fire_all=True
    )
    # The timer runs as a background task, which block_till_done does not
    # wait for; give its slow turn-on the turns it needs.
    for _turn in range(5):
        await asyncio.sleep(0)
        await hass.async_block_till_done()

    assert world.of(PANEL) == [("light", "turn_on"), ("light", "turn_off")], world.calls
    assert _is_off(hass, PANEL)
    assert PANEL in controller.get_balanced_off_appliances()
    assert controller.get_expected_power_restoration(PANEL) == 700
    assert controller.settling_power(lambda _entity_id: 0.0) == 0


async def test_a_refused_turn_on_keeps_the_size_the_appliance_was_shed_with(
    hass, world, clock, setup_balancer
):
    """Or a tank with nothing else to size it comes back as one never measured."""
    entry = await _protected(hass, world, setup_balancer)
    controller = balancer_of(hass, entry)._appliance_controller
    await _tripped(hass, world, clock)
    assert controller.get_expected_power_restoration(UPSTAIRS) == TANK_VA

    hass.states.async_set(UPSTAIRS, "electric", {"operation_list": ["electric", "off"]})
    await hass.async_block_till_done()
    assert _is_off(hass, UPSTAIRS)
    assert controller.get_expected_power_restoration(UPSTAIRS) == TANK_VA


# Coming back.


async def test_they_come_back_once_the_battery_is_above_the_margin(
    hass, world, clock, setup_balancer
):
    """Most important first, spaced out, as after any shed."""
    entry = await _protected(hass, world, setup_balancer)
    await _tripped(hass, world, clock)
    await clock.advance(600)

    await _level(hass, 25)
    assert _turned_on(world) == [PANEL], _turned_on(world)
    assert _protection(hass, entry)["held"] is False

    await hold(hass, 1000, 200, clock)
    assert _turned_on(world) == [PANEL, UPSTAIRS], _turned_on(world)


async def test_they_come_back_once_a_supply_has_held(
    hass, world, clock, setup_balancer
):
    """
    A supply must be seen for the dwell, as the cutoff is before a trip.

    One reading of a supply was as often a flip of the source; the
    appliances came back onto a battery still carrying the house, and the
    guard tripped again a minute later (x-6, decision 5).
    """
    entry = await _protected(hass, world, setup_balancer)
    await _tripped(hass, world, clock, level=12)
    await clock.advance(600)

    await _supply(hass, "Generator")
    await hold(hass, 1000, 30, clock)
    await _supply(hass, "Battery")
    await hold(hass, 1000, 60, clock)
    assert _turned_on(world) == [], "a flip of the source ended the hold"

    await _supply(hass, "Generator")
    await hold(hass, 1000, 50, clock)
    assert _turned_on(world) == [], _turned_on(world)
    await hold(hass, 1000, 20, clock)
    assert _turned_on(world)[0] == PANEL, _turned_on(world)
    assert _protection(hass, entry)["released_by"] == "supply"


async def test_after_coming_back_a_new_low_turns_them_off_again(
    hass, world, clock, setup_balancer
):
    await _protected(hass, world, setup_balancer)
    await _tripped(hass, world, clock)
    await clock.advance(600)
    await _level(hass, 30)
    await hold(hass, 1000, 200, clock)
    assert not _is_off(hass, PANEL)

    world.clear()
    await _level(hass, 19)
    await _wait(hass, clock, 61)
    assert _is_off(hass, PANEL)
    assert _is_off(hass, UPSTAIRS)


# The switch and the slider.


async def test_the_entities_exist_only_while_the_feature_is_on(
    hass, world, setup_balancer
):
    await setup_balancer()
    assert hass.states.get(SWITCH) is None
    assert hass.states.get(CUTOFF) is None


async def test_the_feature_adds_a_switch_and_a_slider(hass, world, setup_balancer):
    await _protected(hass, world, setup_balancer)
    assert hass.states.get(SWITCH).state == "on"
    slider = hass.states.get(CUTOFF)
    assert float(slider.state) == 20
    assert slider.attributes["min"] == 5
    assert slider.attributes["max"] == 95
    assert slider.attributes["step"] == 1
    assert slider.attributes["mode"] == "slider"
    assert slider.attributes["unit_of_measurement"] == "%"


async def test_switching_protection_off_gives_them_back_and_is_remembered(
    hass, world, clock, setup_balancer
):
    entry = await _protected(hass, world, setup_balancer)
    balancer = balancer_of(hass, entry)
    await _tripped(hass, world, clock)
    await clock.advance(600)

    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": SWITCH}, blocking=True
    )
    await hass.async_block_till_done()
    assert hass.states.get(SWITCH).state == "off"
    assert _turned_on(world) == [PANEL], _turned_on(world)
    assert entry.data["battery_armed"] is False
    assert balancer_of(hass, entry) is balancer, "the switch reloaded the balancer"
    assert entry.state is ConfigEntryState.LOADED


async def test_switched_off_a_low_battery_turns_nothing_off(
    hass, world, clock, setup_balancer
):
    await _protected(hass, world, setup_balancer, battery_armed=False)
    assert hass.states.get(SWITCH).state == "off"
    await _running(hass)
    await _level(hass, 8)
    await _wait(hass, clock, 600)
    assert not world.calls, world.calls

    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": SWITCH}, blocking=True
    )
    await _wait(hass, clock, 59)
    assert not world.calls, "switching on skipped the dwell"
    await _wait(hass, clock, 2)
    assert _is_off(hass, UPSTAIRS)


async def test_the_slider_moves_the_cutoff_without_a_reload(
    hass, world, clock, setup_balancer
):
    entry = await _protected(hass, world, setup_balancer, level="28")
    balancer = balancer_of(hass, entry)
    await _running(hass)
    await _wait(hass, clock, 600)
    assert not world.calls, world.calls

    await hass.services.async_call(
        "number", "set_value", {"entity_id": CUTOFF, "value": 30}, blocking=True
    )
    await hass.async_block_till_done()
    assert float(hass.states.get(CUTOFF).state) == 30
    assert entry.data["battery_cutoff_percent"] == 30
    assert balancer_of(hass, entry) is balancer, "the slider reloaded the balancer"

    await _wait(hass, clock, 61)
    assert _is_off(hass, UPSTAIRS), "the new cutoff waited for a new reading"


async def test_lowering_the_cutoff_can_end_a_hold(hass, world, clock, setup_balancer):
    await _protected(hass, world, setup_balancer, battery_cutoff_percent=30)
    await _tripped(hass, world, clock, level=28)
    await clock.advance(600)

    await hass.services.async_call(
        "number", "set_value", {"entity_id": CUTOFF, "value": 24}, blocking=True
    )
    await hass.async_block_till_done()
    assert not _turned_on(world), "28 is short of 24 plus the margin"

    await hass.services.async_call(
        "number", "set_value", {"entity_id": CUTOFF, "value": 23}, blocking=True
    )
    await hass.async_block_till_done()
    assert _turned_on(world) == [PANEL], _turned_on(world)


async def test_a_balancer_switched_off_holds_nothing_for_the_battery(
    hass, world, clock, setup_balancer
):
    entry = await _protected(hass, world, setup_balancer)
    await _tripped(hass, world, clock)

    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": ENABLED}, blocking=True
    )
    await hass.async_block_till_done()
    assert _protection(hass, entry)["held"] is False
    assert _protection(hass, entry)["hold"] is None

    world.clear()
    await _wait(hass, clock, 600)
    await _level(hass, 9)
    await _wait(hass, clock, 600)
    assert not [c for c in world.calls if c[1] == "turn_off"], world.calls


# Restarts.


async def test_a_start_before_the_supply_is_known_turns_nothing_off(
    hass, world, clock, setup_balancer
):
    """
    After a restart the battery sensor can be back before the supply's.

    On the grid with a low, charging battery, "not known yet" read as "on the
    battery" turned every appliance off a minute after the restart.
    """
    await _protected(hass, world, setup_balancer, level="10", source="unavailable")
    await _running(hass)
    await _wait(hass, clock, 600)
    assert not world.calls, world.calls

    await _supply(hass, "Battery")
    await _wait(hass, clock, 59)
    assert not world.calls, "time before the supply was known counted"
    await _wait(hass, clock, 2)
    assert _is_off(hass, UPSTAIRS)


async def test_a_held_house_is_still_given_back_on_the_level_alone(
    hass, world, clock, setup_balancer
):
    """A hold restored while the supply is not known yet can still end."""
    entry = await _protected(hass, world, setup_balancer)
    await _tripped(hass, world, clock)
    await _level(hass, 22)
    await clock.advance(600)
    await _supply(hass, "unavailable")

    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert _protection(hass, entry)["held"] is True
    assert _protection(hass, entry)["supply_carries_house"] is None

    await hold(hass, 1000, 300, clock)
    assert not _turned_on(world), _turned_on(world)
    await _level(hass, 25)
    await hold(hass, 1000, 60, clock)
    assert PANEL in _turned_on(world), _turned_on(world)


async def _restart(hass: HomeAssistant, entry) -> None:
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED


async def test_a_release_during_the_trip_stops_the_turn_offs(
    hass, world, clock, setup_balancer
):
    """
    The trip turns appliances off one after the other; a release stops it.

    Without the check, the loop kept turning off what the release was
    giving back (plb-67).
    """
    entry = await _protected(hass, world, setup_balancer)
    balancer = balancer_of(hass, entry)
    original = balancer._turn_off_appliance_for_balancing
    turned_off: list[str] = []

    async def _released_meanwhile(
        entity_id: str, reason: str, **kwargs: object
    ) -> None:
        turned_off.append(entity_id)
        if len(turned_off) == 1:
            balancer.set_battery_armed(False)
        await original(entity_id, reason, **kwargs)

    balancer._turn_off_appliance_for_balancing = _released_meanwhile
    await _running(hass)
    await _level(hass, 20)
    await _wait(hass, clock, 61)

    assert len(turned_off) == 1, turned_off


async def test_a_hold_survives_a_restart(hass, world, clock, setup_balancer):
    """
    Between the cutoff and the margin only the hold says the house is held.

    Without it a restart at 22 % hands every appliance back, to drain the
    battery down to the cutoff a second time.
    """
    entry = await _protected(hass, world, setup_balancer)
    await _tripped(hass, world, clock)
    await _level(hass, 22)
    await clock.advance(600)

    await _restart(hass, entry)
    assert _protection(hass, entry)["held"] is True
    await hold(hass, 1000, 300, clock)
    assert not _turned_on(world), _turned_on(world)

    await _level(hass, 25)
    await hold(hass, 1000, 60, clock)
    assert PANEL in _turned_on(world), _turned_on(world)


async def test_setup_does_not_save_the_hold_back_as_empty(
    hass, hass_storage, world, clock, setup_balancer
):
    """
    Adopting the saved sheds queues a save; it must carry the hold (plb-27).

    The hold was set after the adoptions, so the save they queued wrote the
    record back with no hold, and a second hard stop lost it.
    """
    entry = await _protected(hass, world, setup_balancer)
    await _tripped(hass, world, clock)
    await _level(hass, 22)
    # Not back yet after the restart: nothing else then saves the hold.
    await _level(hass, "unavailable")
    await _restart(hass, entry)
    # A stop with no unload, as Home Assistant's own: the pending write runs.
    hass.bus.async_fire(EVENT_HOMEASSISTANT_FINAL_WRITE)
    await hass.async_block_till_done(wait_background_tasks=True)

    saved = hass_storage[shed_store_key(entry.entry_id)]["data"]
    assert saved["battery_hold"], saved
    assert PANEL in saved["appliances"], saved


async def test_a_restart_with_the_feature_gone_drops_the_hold(
    hass, world, clock, setup_balancer
):
    """Switched off in the options, nothing is left to end a hold."""
    entry = await _protected(hass, world, setup_balancer)
    await _tripped(hass, world, clock)
    await clock.advance(600)

    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "battery_protection": False}
    )
    await hass.async_block_till_done()
    await _restart(hass, entry)
    assert hass.states.get(SWITCH) is None
    await hold(hass, 1000, 200, clock)
    assert PANEL in _turned_on(world), _turned_on(world)


# Telling the owner.


async def test_a_trip_is_one_notification(hass, world, clock, setup_balancer):
    """Two appliances off is one event to hear about, and both are on record."""
    pushed: list[str] = []

    async def _notify(call: ServiceCall) -> None:
        pushed.append(call.data.get("message"))

    hass.services.async_register("notify", NOTIFY_SERVICE, _notify)
    await _protected(
        hass,
        world,
        setup_balancer,
        notify_services=[NOTIFY_SERVICE],
        notify_channels={
            "shed": "service",
            "restore": "none",
            "budget": "none",
            "problem": "none",
        },
    )
    categories: list[str] = []
    hass.bus.async_listen(
        "power_load_balancer_event", lambda e: categories.append(e.data["category"])
    )
    await _running(hass)
    await _level(hass, 18)
    await _wait(hass, clock, 61)

    assert len(pushed) == 1, pushed
    assert "Battery protection: battery at 18% (cutoff 20%)" in pushed[0]
    assert UPSTAIRS in pushed[0]
    assert PANEL in pushed[0]
    log = hass.states.get(LOG).attributes["events"]
    for entity_id in (UPSTAIRS, PANEL):
        assert any(f"Turned off {entity_id}" in line for line in log), log
    assert categories.count("shed") == 1, categories
    assert categories.count("record") == 2, categories


async def test_diagnostics_do_not_name_the_battery_sensor(hass, world, setup_balancer):
    entry = await _protected(hass, world, setup_balancer)
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert BATTERY not in json.dumps(diagnostics)
    state = balancer_of(hass, entry).get_diagnostics_snapshot()["battery_protection"]
    assert state["configured"] is True
    assert state["level_percent"] == 80
    assert state["cutoff_percent"] == 20
    assert state["restore_percent"] == 25


# The settings page.


async def _battery_page(hass: HomeAssistant, entry):
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert "battery" in result["menu_options"]
    return await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "battery"}
    )


async def _save(hass: HomeAssistant, result) -> None:
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "finish"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()


def _fields(result) -> list[str]:
    return [str(key) for key in result["data_schema"].schema]


def _defaults(result) -> dict[str, object]:
    return {
        str(key): key.default()
        for key in result["data_schema"].schema
        if key.default is not vol.UNDEFINED
    }


async def test_the_page_is_off_by_default_and_asks_for_a_sensor(
    hass, world, setup_balancer
):
    entry = await setup_balancer()
    result = await _battery_page(hass, entry)
    assert result["type"] is FlowResultType.FORM
    assert _fields(result) == ["battery_protection", "battery_entity"]
    assert _defaults(result) == {"battery_protection": False}

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"battery_protection": True}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"battery_entity": "battery_entity_required"}
    assert _defaults(result) == {"battery_protection": True}, (
        "the refused form forgot the tick"
    )


async def test_switching_the_feature_on_creates_its_entities(
    hass, world, setup_balancer
):
    hass.states.async_set(BATTERY, "80", BATTERY_ATTRIBUTES)
    entry = await setup_balancer()
    result = await _battery_page(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"battery_protection": True, "battery_entity": BATTERY}
    )
    assert result["type"] is FlowResultType.MENU
    await _save(hass, result)

    assert entry.data["battery_protection"] is True
    assert entry.data["battery_entity"] == BATTERY
    assert "battery_supply_states" not in entry.data
    assert entry.options == {}
    assert hass.states.get(SWITCH).state == "on"
    assert float(hass.states.get(CUTOFF).state) == 20


async def test_supply_states_are_offered_from_the_budget_source(
    hass, world, setup_balancer
):
    entry = await _protected(hass, world, setup_balancer)
    result = await _battery_page(hass, entry)
    assert _fields(result) == [
        "battery_protection",
        "battery_entity",
        "battery_supply_states",
    ]
    schema = result["data_schema"].schema
    picker = next(v for k, v in schema.items() if str(k) == "battery_supply_states")
    assert set(picker.config["options"]) >= {"Battery", "Utility", "Generator"}
    suggested = {str(k): (k.description or {}).get("suggested_value") for k in schema}
    assert suggested["battery_supply_states"] == ["Utility", "Generator"]
    assert suggested["battery_entity"] == BATTERY

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "battery_protection": True,
            "battery_entity": BATTERY,
            "battery_supply_states": ["Utility"],
        },
    )
    await _save(hass, result)
    assert entry.data["battery_supply_states"] == ["Utility"]


async def test_clearing_the_supply_states_stores_none(hass, world, setup_balancer):
    """A cleared field arrives as a missing key, not as an empty list."""
    entry = await _protected(hass, world, setup_balancer)
    result = await _battery_page(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"battery_protection": True, "battery_entity": BATTERY}
    )
    await _save(hass, result)
    assert entry.data["battery_supply_states"] == []


async def test_switching_the_feature_off_removes_its_entities(
    hass, world, setup_balancer
):
    entry = await _protected(hass, world, setup_balancer)
    registry = er.async_get(hass)
    assert registry.async_get(SWITCH) is not None
    assert registry.async_get(CUTOFF) is not None

    result = await _battery_page(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"battery_protection": False, "battery_entity": BATTERY}
    )
    await _save(hass, result)

    assert entry.data["battery_protection"] is False
    assert entry.data["battery_entity"] == BATTERY, "the sensor was forgotten"
    assert registry.async_get(SWITCH) is None, "left behind as no longer provided"
    assert registry.async_get(CUTOFF) is None, "left behind as no longer provided"
    assert registry.async_get(ENABLED) is not None


async def test_saving_the_options_keeps_what_the_entities_set_meanwhile(
    hass, world, setup_balancer
):
    """A settings dialog left open must not put an old cutoff back."""
    entry = await _protected(hass, world, setup_balancer)
    result = await _battery_page(hass, entry)

    await hass.services.async_call(
        "number", "set_value", {"entity_id": CUTOFF, "value": 35}, blocking=True
    )
    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": SWITCH}, blocking=True
    )
    await hass.async_block_till_done()

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "battery_protection": True,
            "battery_entity": BATTERY,
            "battery_supply_states": ["Utility", "Generator"],
        },
    )
    await _save(hass, result)
    assert entry.data["battery_cutoff_percent"] == 35
    assert entry.data["battery_armed"] is False
    assert float(hass.states.get(CUTOFF).state) == 35
    assert hass.states.get(SWITCH).state == "off"


async def test_a_source_picked_after_fixed_asks_for_its_supply_states_again(
    hass, world, setup_balancer
):
    """
    Variable on one source, then Fixed, then Variable on another (plb-85).

    Fixed clears the source and keeps the budgets, so the change of source
    came from no source at all, and the old source's supply states stayed.
    """
    other = "select.other_supply"
    hass.states.async_set(other, "Grid", {"options": ["Grid", "Island"]})
    entry = await _protected(hass, world, setup_balancer)
    main = {
        "main_power_sensor": MAIN_SENSOR,
        "power_budget_watt": BUDGET,
        "cooldown_seconds": 120,
    }

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "edit_main_sensor"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**main, "budget_mode": "fixed"}
    )
    await _save(hass, result)
    assert "budget_source_entity" not in entry.data

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "edit_main_sensor"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**main, "budget_mode": "source"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"budget_source_entity": other}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"budget_source_entity": other, "Grid": 8000}
    )
    assert result["step_id"] == "battery", "went back to the menu with stale states"
    schema = result["data_schema"].schema
    suggested = {str(k): (k.description or {}).get("suggested_value") for k in schema}
    assert suggested["battery_supply_states"] == []


async def test_a_new_budget_source_asks_for_its_supply_states_again(
    hass, world, setup_balancer
):
    """
    The old source's state names mean nothing to the new one.

    Kept, they would match no state, and a house on the grid would count as
    running on its battery. They are dropped, and the battery page comes up
    before the menu so they are chosen again.
    """
    other = "select.other_supply"
    hass.states.async_set(other, "Grid", {"options": ["Grid", "Island"]})
    entry = await _protected(hass, world, setup_balancer)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "edit_main_sensor"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "main_power_sensor": MAIN_SENSOR,
            "power_budget_watt": BUDGET,
            "cooldown_seconds": 120,
            "budget_mode": "source",
        },
    )
    assert result["step_id"] == "budget_states"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"budget_source_entity": other}
    )
    assert result["step_id"] == "budget_states"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"budget_source_entity": other, "Grid": 8000}
    )
    assert result["step_id"] == "battery", "went back to the menu with stale states"
    schema = result["data_schema"].schema
    picker = next(v for k, v in schema.items() if str(k) == "battery_supply_states")
    assert picker.config["options"] == ["Grid", "Island"]
    suggested = {str(k): (k.description or {}).get("suggested_value") for k in schema}
    assert suggested["battery_supply_states"] == []

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "battery_protection": True,
            "battery_entity": BATTERY,
            "battery_supply_states": ["Grid"],
        },
    )
    assert result["type"] is FlowResultType.MENU
    await _save(hass, result)
    assert entry.data["budget_source_entity"] == other
    assert entry.data["battery_supply_states"] == ["Grid"]
