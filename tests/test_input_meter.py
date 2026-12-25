"""
A supply with a limit of its own is judged on the current taken from it.

Behind an inverter the main meter reads the whole house, but a generator only
carries what the panels do not. Comparing the main meter with the generator's
budget shed loads while the generator gave next to nothing. While such a
supply's budget is in force its input is held under the budget, and the whole
house under the inverter's output limit.

The figures throughout: Generator 20 A, Battery 36 A, Utility 40 A, Solar
36 A, output limit 36 A, sustained shedding at 90 % for 120 s. The two
appliances draw 8.4 A (shed first) and 5.4 A, so that a second, unneeded shed
shows.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import time
from datetime import timedelta
from typing import TYPE_CHECKING, Any

import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.power_load_balancer.const import (
    BATTERY_ARMING_SECONDS,
    DOMAIN,
    NOTIFY_PROBLEM,
    SHED_LANDING_SECONDS,
    SUSTAINED_ESCALATION_DWELL_SECONDS,
    UNAVAILABLE_DEBOUNCE_SECONDS,
)
from custom_components.power_load_balancer.diagnostics import (
    async_get_config_entry_diagnostics,
)
from tests.conftest import MAIN_SENSOR, balancer_of

if TYPE_CHECKING:
    from collections.abc import Callable

    from homeassistant.core import Event, HomeAssistant, ServiceCall
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from tests.conftest import Clock, ServiceRecorder

VOLTAGE = "sensor.supply_voltage"
INPUT = "sensor.supply_input_current"
SOURCE = "sensor.supply_source"
BUDGET_ENTITY = "number.power_load_balancer_power_budget"
LOAD_A = "switch.load_a"
LOAD_A_POWER = "sensor.load_a_power"
LOAD_B = "switch.load_b"
LOAD_B_POWER = "sensor.load_b_power"
LOAD_A_CURRENT = "sensor.load_a_current"
LOAD_C = "switch.load_c"
LOAD_C_POWER = "sensor.load_c_power"
BATTERY = "sensor.pack_state_of_charge"
LOAD_A_WATTS = 1932
LOAD_B_WATTS = 1242
LOAD_C_WATTS = 690
SOURCE_MAP = {"Generator": 20, "Battery": 36, "Utility": 40, "Solar": 36}
AMPS = {"unit_of_measurement": "A", "device_class": "current"}

APPLIANCES = [
    {
        "appliance": LOAD_A,
        "entity_id": LOAD_A_POWER,
        "name": "Load A",
        "importance": 1,
        "device_cooldown": 120,
    },
    {
        "appliance": LOAD_B,
        "entity_id": LOAD_B_POWER,
        "name": "Load B",
        "importance": 2,
        "device_cooldown": 120,
    },
]


async def _set(hass: HomeAssistant, entity_id: str, value: object) -> None:
    """Publish one current reading in amps and let the balancer react."""
    hass.states.async_set(entity_id, str(value), AMPS)
    await hass.async_block_till_done()


async def _main(hass: HomeAssistant, value: float) -> None:
    """Publish a main meter reading."""
    await _set(hass, MAIN_SENSOR, value)


async def _input(hass: HomeAssistant, value: object) -> None:
    """Publish a supply input reading."""
    await _set(hass, INPUT, value)


async def _both(hass: HomeAssistant, main: float, supply_input: float) -> None:
    """
    Publish the input and the main meter in one batch.

    One at a time, the pass in between pairs a new value with an old one and
    may rightly act on it, which is not the moment a test is about.
    """
    hass.states.async_set(INPUT, str(supply_input), AMPS)
    hass.states.async_set(MAIN_SENSOR, str(main), AMPS)
    await hass.async_block_till_done()


async def _source(hass: HomeAssistant, state: str) -> None:
    """Name the supply carrying the house."""
    hass.states.async_set(SOURCE, state)
    await hass.async_block_till_done()


async def _batch(hass: HomeAssistant, *writes: tuple[str, object]) -> None:
    """
    Write several entities back to back, then let the balancer react.

    With no await in between, as one integration publishes the readings of
    one poll, so that the order of the writes is what a test is about.
    """
    for entity_id, value in writes:
        hass.states.async_set(
            entity_id, str(value), {} if entity_id == SOURCE else AMPS
        )
    await hass.async_block_till_done()


def _orders(*writes: tuple[str, object]) -> list:
    """Return every order of some writes as test parameters."""
    names = {INPUT: "input", MAIN_SENSOR: "main", SOURCE: "source"}
    return [
        pytest.param(order, id="-".join(names[entity] for entity, _ in order))
        for order in itertools.permutations(writes)
    ]


def _turn_ons(world: ServiceRecorder) -> list[str | None]:
    """Return the appliances switched on, in order."""
    return [entity for _, service, entity in world.calls if service == "turn_on"]


def _spy_on_passes(balancer: Any, monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Count the balance passes run from now on, still running each one."""
    passes: list[int] = []
    original = balancer.async_check_and_balance

    def _counted() -> None:
        passes.append(1)
        original()

    monkeypatch.setattr(balancer, "async_check_and_balance", _counted)
    return passes


async def _hold_main(
    hass: HomeAssistant, clock: Clock, value: float, seconds: float
) -> None:
    """
    Hold a main meter load, with the small jitter a real meter has.

    A repeated value produces no event, so nothing would be judged again.
    """
    await _main(hass, value)
    for sample in range(1, int(seconds // 10) + 1):
        await clock.advance(10)
        await _main(hass, round(value + 0.01 * (sample % 2), 2))


async def _run_load(hass: HomeAssistant, entity_id: str, *, on: bool) -> None:
    """Make an appliance and its power sensor show it running or stopped."""
    sensor, watts = (
        (LOAD_A_POWER, LOAD_A_WATTS)
        if entity_id == LOAD_A
        else (LOAD_B_POWER, LOAD_B_WATTS)
    )
    hass.states.async_set(sensor, str(watts if on else 0), {"unit_of_measurement": "W"})
    hass.states.async_set(entity_id, "on" if on else "off")
    await hass.async_block_till_done()


def _record_switches(hass: HomeAssistant, world: ServiceRecorder) -> None:
    """
    Take the switch services back for the recorder.

    Loading the integration loads the switch platform for its own entities,
    and that replaces the recording services the world registered.
    """
    for service in ("turn_on", "turn_off"):
        world.register(hass, "switch", service)


def _sheds(world: ServiceRecorder) -> list[str | None]:
    """Return the appliances switched off, in order."""
    return [entity for _, service, entity in world.calls if service == "turn_off"]


def _events(hass: HomeAssistant) -> list[dict[str, Any]]:
    """Collect every balancer log entry from now on."""
    events: list[dict[str, Any]] = []

    def _collect(event: Event) -> None:
        events.append(dict(event.data))

    hass.bus.async_listen("power_load_balancer_event", _collect)
    return events


def _reasons(events: list[dict[str, Any]]) -> list[str]:
    """Return the reason of every logged turn-off."""
    return [
        event["message"].split("Reason: ", 1)[1]
        for event in events
        if "Reason: " in event["message"]
    ]


def _attributes(hass: HomeAssistant) -> dict[str, Any]:
    """Return the budget number's attributes."""
    return dict(hass.states.get(BUDGET_ENTITY).attributes)


def _budget(hass: HomeAssistant) -> float:
    """Return the budget number's value in amps."""
    return float(hass.states.get(BUDGET_ENTITY).state)


@pytest.fixture
def balancer_setup(
    hass: HomeAssistant, world: ServiceRecorder, setup_balancer: Callable
) -> Callable:
    """
    Set up a current-mode balancer with a supply input meter.

    The meters and appliances are in place before the entry loads, so the
    appliances count as running already and nothing is vetoed.
    """

    async def _setup(
        *,
        source: str = "Generator",
        main: object = 10,
        supply_input: object = 4,
        loads: tuple[str, ...] = (LOAD_A, LOAD_B),
        **overrides: object,
    ) -> MockConfigEntry:
        hass.states.async_set(VOLTAGE, "230", {"unit_of_measurement": "V"})
        hass.states.async_set(MAIN_SENSOR, str(main), AMPS)
        hass.states.async_set(INPUT, str(supply_input), AMPS)
        hass.states.async_set(SOURCE, source)
        for entity_id in (LOAD_A, LOAD_B):
            await _run_load(hass, entity_id, on=entity_id in loads)
        options: dict[str, object] = {
            "measure_unit": "current",
            "voltage_sensor": VOLTAGE,
            "power_budget_watt": 40,
            "sustained_threshold_percent": 90,
            "sustained_duration_seconds": 120,
            "budget_source_entity": SOURCE,
            "budget_source_map": dict(SOURCE_MAP),
            "budget_raise_delay_seconds": 60,
            "input_check": True,
            "input_meter_sensor": INPUT,
            "input_meter_states": ["Generator"],
            "output_limit_amps": 36,
            "power_sensors": APPLIANCES,
        }
        options.update(overrides)
        entry = await setup_balancer(**options)
        _record_switches(hass, world)
        return entry

    return _setup


async def _shed_load_a(
    hass: HomeAssistant, balancer_setup: Callable, world: ServiceRecorder
) -> None:
    """Shed the 8.4 A appliance on the generator and let it stop."""
    await balancer_setup(loads=(LOAD_A,))
    await _input(hass, 21)
    await _main(hass, 21)
    assert _sheds(world) == [LOAD_A]
    await _input(hass, 17)
    await _run_load(hass, LOAD_A, on=False)
    await _main(hass, 12.5)
    world.clear()


# A. Judging


async def test_a_quiet_input_keeps_a_house_over_the_generator_budget(
    hass, world, clock, balancer_setup
):
    """20.5 A in the house with the generator giving 6.6 A or less is no load."""
    await balancer_setup(main=10, supply_input=0)
    for reading in (0, 3, 6.6):
        await _input(hass, reading)
        await _main(hass, 20.5 + reading / 1000)
    assert _sheds(world) == []
    await _hold_main(hass, clock, 20.5, 300)
    assert _sheds(world) == []


async def test_a_rising_input_sheds_one_appliance_without_a_meter_event(
    hass, world, balancer_setup
):
    """A cloud hands the house to the generator while the main meter stands."""
    await balancer_setup(supply_input=6)
    await _main(hass, 20.5)
    assert _sheds(world) == []
    await _input(hass, 21)
    assert _sheds(world) == [LOAD_A]


async def test_a_sustained_input_load_sheds_and_names_the_supply_input(
    hass, world, clock, balancer_setup
):
    """The sustained rule arms at 90 % of the budget on the input current."""
    await balancer_setup(supply_input=18.5)
    events = _events(hass)
    await _hold_main(hass, clock, 18.4, 100)
    assert _sheds(world) == []
    await _hold_main(hass, clock, 18.5, 40)
    assert _sheds(world)[:1] == [LOAD_A]
    assert _reasons(events)[0].startswith(
        "Sustained load: supply input at or above 18.0 A (90% of 20.0 A budget)"
    )


async def test_a_house_over_the_output_limit_sheds_at_once(hass, world, balancer_setup):
    """The inverter's own limit holds however little the generator gives."""
    await balancer_setup(supply_input=2)
    events = _events(hass)
    await _main(hass, 37)
    assert _sheds(world) == [LOAD_A]
    assert _reasons(events)[0] == (
        "Automatic balancing: Whole house exceeded output limit of 36.0 A"
    )


@pytest.mark.parametrize("house", [35, 33])
async def test_a_sustained_house_near_the_output_limit_sheds(
    hass, world, clock, balancer_setup, house
):
    """
    Under the limit nothing goes at once; past 90 % of it, the dwell does.

    33 A is past 32.4 A only because the room under the output limit is
    scaled by the same 90 %: unscaled, the rule would arm at 34 A.
    """
    await balancer_setup(supply_input=2)
    events = _events(hass)
    await _hold_main(hass, clock, house, 100)
    assert _sheds(world) == []
    await _hold_main(hass, clock, house + 0.1, 40)
    assert _sheds(world)[:1] == [LOAD_A]
    assert _reasons(events)[0].startswith(
        "Sustained load: whole house at or above 32.4 A (90% of 36.0 A output limit)"
    )


async def test_a_house_under_both_limits_keeps_everything(
    hass, world, clock, balancer_setup
):
    """32 A is under 90 % of the output limit, and the input gives nothing."""
    await balancer_setup(supply_input=0)
    await _hold_main(hass, clock, 32, 300)
    assert _sheds(world) == []


async def test_a_generator_carrying_everything_is_named_as_the_input(
    hass, world, balancer_setup
):
    """With no panels both meters read alike, and the input is what binds."""
    await balancer_setup()
    events = _events(hass)
    await _both(hass, 21, 21)
    assert _sheds(world) == [LOAD_A]
    assert _reasons(events)[0] == (
        "Automatic balancing: Supply input exceeded budget of 20.0 A"
    )


# B. The supply in force, not the live name


async def test_a_pending_raise_still_judges_the_supply_in_force(
    hass, world, balancer_setup
):
    """Named Solar, budget still the generator's: the input is still judged."""
    await balancer_setup(supply_input=4)
    await _source(hass, "Solar")
    await _input(hass, 0)
    await _main(hass, 30)
    assert _sheds(world) == []
    assert _budget(hass) == 20
    assert _attributes(hass)["judged_on"] == "supply input"


async def test_a_landed_raise_judges_the_whole_house_again(hass, world, balancer_setup):
    """Once Solar's budget is in force the main meter is compared with it."""
    await balancer_setup(supply_input=0)
    events = _events(hass)
    await _source(hass, "Solar")
    await _main(hass, 30)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await hass.async_block_till_done()
    assert _budget(hass) == 36
    assert _attributes(hass)["judged_on"] == "whole house"
    assert _sheds(world) == []
    await _main(hass, 37)
    assert _sheds(world) == [LOAD_A]
    assert _reasons(events) == ["Automatic balancing: Exceeded budget of 36.0 A"]


async def test_dropping_to_the_generator_budget_does_not_shed_on_the_house(
    hass, world, balancer_setup
):
    """The pass the budget drop runs must already read the input."""
    await balancer_setup(source="Solar", supply_input=3)
    await _main(hass, 25)
    await _source(hass, "Generator")
    assert _budget(hass) == 20
    assert _sheds(world) == []


async def test_a_generator_taking_the_house_sheds_on_its_input(
    hass, world, balancer_setup
):
    """30 A fits Battery's budget and not the generator's that replaces it."""
    await balancer_setup(source="Battery", supply_input=30)
    await _main(hass, 30)
    assert _sheds(world) == []
    events = _events(hass)
    await _source(hass, "Generator")
    assert _sheds(world) == [LOAD_A]
    assert _reasons(events)[0] == (
        "Automatic balancing: Supply input exceeded budget of 20.0 A"
    )


@pytest.mark.parametrize(
    ("before", "after", "main", "supply_input"),
    [
        ("Solar", "Battery", 38, 2),
        ("Battery", "Solar", 30, 37),
    ],
    ids=["to-whole-house", "to-input"],
)
async def test_a_change_of_supply_with_one_budget_judges_again_at_once(  # noqa: PLR0913, PLR0917
    hass, world, balancer_setup, before, after, main, supply_input
):
    """
    Solar and Battery share 36 A, but only Solar is judged on its input.

    The output limit is 40 A. From Solar to Battery, 38 A with 2 A from the
    supply fits while judged on input (38 - 4 = 34 A) and is over once the
    house is judged. From Battery to Solar, 30 A in the house fits and 37 A
    on the input does not. No budget changes and no meter reports, so only
    a pass run for the change of judgement can shed.
    """
    await balancer_setup(
        source=before,
        supply_input=supply_input,
        input_meter_states=["Solar"],
        output_limit_amps=40,
    )
    await _main(hass, main)
    assert _sheds(world) == []
    await _source(hass, after)
    assert _budget(hass) == 36
    assert _sheds(world) == [LOAD_A]


async def test_a_typed_budget_keeps_the_supply_judged_on_its_input(
    hass, world, balancer_setup
):
    """Typing 18 A changes the figure, not which reading it is compared with."""
    entry = await balancer_setup(supply_input=5)
    await hass.services.async_call(
        "number", "set_value", {"entity_id": BUDGET_ENTITY, "value": 18}, blocking=True
    )
    await hass.async_block_till_done()
    assert balancer_of(hass, entry).power_budget == 18 * 230
    await _main(hass, 20.5)
    assert _sheds(world) == []
    await _input(hass, 19)
    assert _sheds(world) == [LOAD_A]


async def test_a_restart_judges_the_saved_supply_on_its_input(
    hass, world, balancer_setup
):
    """Until the source reports, the saved supply decides the reading too."""
    entry = await balancer_setup(supply_input=4)
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    hass.states.async_set(SOURCE, "unknown")
    hass.states.async_set(MAIN_SENSOR, "20.5", AMPS)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    _record_switches(hass, world)
    await _main(hass, 20.6)
    assert _budget(hass) == 20
    assert _sheds(world) == []
    assert _attributes(hass)["judged_on"] == "supply input"


# C. The input sensor failing


async def test_a_lost_input_judges_the_house_and_says_so_once_each_way(
    hass, world, balancer_setup
):
    """One problem entry however many passes run, and one on recovery."""
    await balancer_setup(supply_input=4)
    events = _events(hass)
    await _main(hass, 20.5)
    assert _sheds(world) == []
    await _input(hass, "unavailable")
    assert _sheds(world) == [LOAD_A]
    for reading in (20.6, 20.5, 20.6):
        await _main(hass, reading)
    lost = [e for e in events if "cannot be read" in e["message"]]
    message = (
        f"Supply input sensor {INPUT} cannot be read; "
        "judging the whole house against the budget"
    )
    assert [(e["message"], e["category"]) for e in lost] == [(message, NOTIFY_PROBLEM)]
    assert _attributes(hass)["judged_on"] == "whole house"

    events.clear()
    await _input(hass, 4)
    for reading in (12, 12.1, 12):
        await _main(hass, reading)
    recovered = [e for e in events if INPUT in e["message"]]
    assert len(recovered) == 1, recovered
    assert "reporting again" in recovered[0]["message"]
    assert recovered[0]["category"] == NOTIFY_PROBLEM
    assert _attributes(hass)["judged_on"] == "supply input"


async def test_an_input_that_never_reported_is_not_announced(
    hass, world, balancer_setup
):
    """A restart, with the sensor not yet up, is no problem to page about."""
    events = _events(hass)
    await balancer_setup(supply_input="unavailable")
    await _main(hass, 20.5)
    await _main(hass, 20.6)
    assert _sheds(world) == [LOAD_A]
    assert _attributes(hass)["judged_on"] == "whole house"
    assert [e for e in events if INPUT in e["message"]] == []


@pytest.mark.parametrize(
    ("age", "judged_on", "sheds"),
    [(240, "supply input", []), (360, "whole house", [LOAD_A])],
    ids=["recent", "silent"],
)
async def test_an_input_silent_too_long_judges_the_house(  # noqa: PLR0913, PLR0917
    hass, world, balancer_setup, age, judged_on, sheds
):
    """A number that stopped being reported is not a reading of the supply."""
    await balancer_setup(supply_input=4)
    hass.states.async_set(INPUT, "4.1", AMPS, timestamp=time.time() - age)
    await hass.async_block_till_done()
    await _main(hass, 20.5)
    assert _sheds(world) == sheds
    assert _attributes(hass)["judged_on"] == judged_on


async def test_both_meters_dropping_together_shed_nothing(hass, world, balancer_setup):
    """
    An integration that goes down takes its sensors out one after another.

    A pass run between the two writes would see a dead input beside a main
    reading that still looks valid, and shed on the whole house. Checked by
    making the input handler run its pass inline (patched from a pytest
    plugin outside the repository): an appliance was then shed here.
    """
    await balancer_setup(supply_input=4)
    await _main(hass, 20.5)
    assert _sheds(world) == []
    hass.states.async_set(INPUT, "unavailable", AMPS)
    hass.states.async_set(MAIN_SENSOR, "unavailable", AMPS)
    await hass.async_block_till_done()
    assert _sheds(world) == []


@pytest.mark.parametrize(
    ("state", "unit"),
    [("4", "W"), ("unknown", "A"), ("nan", "A"), ("inf", "A"), (None, None)],
    ids=["watts", "unknown", "nan", "inf", "missing"],
)
async def test_an_input_that_is_no_current_judges_the_house(
    hass, world, balancer_setup, state, unit
):
    """Each of these says nothing about what the supply gives."""
    await balancer_setup(supply_input=4)
    if state is None:
        hass.states.async_remove(INPUT)
    else:
        hass.states.async_set(INPUT, state, {"unit_of_measurement": unit})
    await hass.async_block_till_done()
    await _main(hass, 20.5)
    assert _sheds(world) == [LOAD_A]
    assert _attributes(hass)["judged_on"] == "whole house"


async def test_an_input_a_hair_under_zero_counts_as_nothing(
    hass, world, balancer_setup
):
    """A clamp meter at rest reads slightly negative; that is no current."""
    entry = await balancer_setup(supply_input=-0.1)
    await _main(hass, 20.5)
    assert _sheds(world) == []
    assert _attributes(hass)["judged_on"] == "supply input"
    await _main(hass, 10)
    assert balancer_of(hass, entry).get_total_house_power() == pytest.approx(0)


# D. Restores and the veto


@pytest.mark.parametrize(
    ("supply_input", "main", "restored"),
    [(4, 12, True), (12, 12.1, False), (2, 26, False)],
    ids=["room", "input-full", "output-full"],
)
async def test_a_restore_needs_room_under_both_limits(  # noqa: PLR0913, PLR0917
    hass, world, clock, balancer_setup, supply_input, main, restored
):
    """8.4 A has to fit under 18 A on the input and 32.4 A in the house."""
    await _shed_load_a(hass, balancer_setup, world)
    await clock.advance(600)
    await _both(hass, main, supply_input)
    assert (LOAD_A in [e for _, s, e in world.calls if s == "turn_on"]) is restored


async def test_no_restore_while_a_raise_waits(hass, world, clock, balancer_setup):
    """
    A supply that drops out for a moment reads nothing on its input.

    Restoring onto that would shed again when it returns, so a restore is
    sized against the whole house until the supply is named again.
    """
    await _shed_load_a(hass, balancer_setup, world)
    await _source(hass, "Battery")
    await clock.advance(600)
    await _both(hass, 12, 0)
    await _main(hass, 12.1)
    assert world.count(LOAD_A, "turn_on") == 0
    await _source(hass, "Generator")
    await _main(hass, 12)
    assert world.count(LOAD_A, "turn_on") == 1


@pytest.mark.parametrize(
    ("supply_input", "vetoed"), [(4, False), (12, True)], ids=["room", "input-full"]
)
async def test_a_turn_on_by_hand_is_judged_on_the_input(
    hass, world, balancer_setup, supply_input, vetoed
):
    """15 A in the house plus 8.4 A is over 18 A, but the supply may have room."""
    await balancer_setup(loads=(), supply_input=supply_input)
    await _main(hass, 15)
    await _run_load(hass, LOAD_A, on=True)
    assert _sheds(world) == ([LOAD_A] if vetoed else [])


async def test_one_overloaded_moment_sheds_one_appliance(hass, world, balancer_setup):
    """
    Until the meters move, the shed already sent is held off the judged load.

    21 A less the 8.4 A on its way out fits the budget, so the second
    appliance must stay through further readings of both meters.
    """
    await balancer_setup(supply_input=4)
    await _input(hass, 21)
    await _main(hass, 21)
    await _main(hass, 21.1)
    await _input(hass, 21.1)
    await _main(hass, 21)
    assert _sheds(world) == [LOAD_A]


# E. Inert when not set up


async def test_the_check_switched_off_judges_the_house(hass, world, balancer_setup):
    """Nothing about the feature shows while it is off."""
    entry = await balancer_setup(input_check=False)
    await _main(hass, 20.5)
    assert _sheds(world) == [LOAD_A]
    assert "judged_on" not in _attributes(hass)
    snapshot = balancer_of(hass, entry).get_diagnostics_snapshot()
    assert "supply_input_meter" not in snapshot


async def test_the_main_meter_as_its_own_input_is_not_configured(
    hass, world, balancer_setup
):
    """It would judge the whole house while claiming otherwise."""
    entry = await balancer_setup(input_meter_sensor=MAIN_SENSOR)
    await _main(hass, 20.5)
    assert _sheds(world) == [LOAD_A]
    assert "judged_on" not in _attributes(hass)
    snapshot = balancer_of(hass, entry).get_diagnostics_snapshot()
    assert "supply_input_meter" not in snapshot


async def test_power_mode_ignores_the_input_meter(hass, world, setup_balancer):
    """The keys can be left over from current mode; watts have no use for them."""
    hass.states.async_set(SOURCE, "Generator")
    hass.states.async_set(INPUT, "4", AMPS)
    entry = await setup_balancer(
        budget_source_entity=SOURCE,
        budget_source_map={"Generator": 4600},
        input_check=True,
        input_meter_sensor=INPUT,
        input_meter_states=["Generator"],
        output_limit_amps=36,
    )
    _record_switches(hass, world)
    assert "judged_on" not in _attributes(hass)
    balancer = balancer_of(hass, entry)
    assert "supply_input_meter" not in balancer.get_diagnostics_snapshot()
    hass.states.async_set(MAIN_SENSOR, "4700", {"unit_of_measurement": "VA"})
    await hass.async_block_till_done()
    assert balancer.get_total_house_power() == pytest.approx(4700)


async def test_diagnostics_describe_the_input_meter_and_redact_it(
    hass, world, balancer_setup
):
    """The block says how the supply is judged without naming the sensor."""
    entry = await balancer_setup()
    block = balancer_of(hass, entry).get_diagnostics_snapshot()["supply_input_meter"]
    assert block["input_meter_sensor"] == INPUT
    assert block["judged_on"] == "supply input"
    assert ["Generator"] in block.values()
    assert "36.0 A" in block.values()

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    redacted = diagnostics["runtime"]["snapshot"]["supply_input_meter"]
    assert redacted["input_meter_sensor"] == "**REDACTED**"
    assert diagnostics["entry"]["data"]["input_meter_sensor"] == "**REDACTED**"
    assert INPUT not in json.dumps([diagnostics["entry"], redacted], default=str)


@pytest.mark.parametrize("typed", [36, 40])
async def test_a_typed_budget_at_the_output_limit_judges_the_house(
    hass, world, balancer_setup, typed
):
    """The main meter alone covers both limits from there up."""
    entry = await balancer_setup(supply_input=4)
    assert _attributes(hass)["judged_on"] == "supply input"
    await hass.services.async_call(
        "number",
        "set_value",
        {"entity_id": BUDGET_ENTITY, "value": typed},
        blocking=True,
    )
    await hass.async_block_till_done()
    assert _attributes(hass)["judged_on"] == "whole house"
    await _main(hass, 30)
    assert balancer_of(hass, entry).get_total_house_power() == pytest.approx(30 * 230)
    assert _sheds(world) == []
    await _main(hass, typed + 0.5)
    assert _sheds(world) == [LOAD_A]


# F. One integration's writes, in any order


@pytest.mark.parametrize(
    "writes", _orders((INPUT, 0), (MAIN_SENSOR, 12), (SOURCE, "Battery"))
)
async def test_a_generator_dropping_out_restores_nothing(
    hass, world, clock, balancer_setup, writes
):
    """An input of 0 beside the old name is no room on the generator."""
    await _shed_load_a(hass, balancer_setup, world)
    await clock.advance(600)
    await _batch(hass, *writes)
    assert _turn_ons(world) == []


@pytest.mark.parametrize(
    "writes",
    _orders((SOURCE, "Generator"), (MAIN_SENSOR, 12.1), (INPUT, 12.1)),
)
async def test_a_generator_returning_before_the_raise_restores_nothing(
    hass, world, clock, balancer_setup, writes
):
    """The new name must not be paired with the input of the outage."""
    await _shed_load_a(hass, balancer_setup, world)
    await clock.advance(600)
    await _source(hass, "Battery")
    await _batch(hass, (INPUT, 0), (MAIN_SENSOR, 12))
    await _batch(hass, *writes)
    assert _turn_ons(world) == []


@pytest.mark.parametrize(
    "writes",
    _orders((SOURCE, "Generator"), (MAIN_SENSOR, 30), (INPUT, 30)),
)
async def test_a_generator_taking_a_heavy_house_sheds_one_appliance(
    hass, world, balancer_setup, writes
):
    """
    One poll is one moment, so it is judged by one pass.

    30 A less the first appliance is still over the budget, and a pass per
    write would shed the second before the first had reacted.
    """
    await balancer_setup(source="Battery", supply_input=0)
    await _batch(hass, *writes)
    assert _sheds(world) == [LOAD_A]


@pytest.mark.parametrize("writes", _orders((INPUT, 21), (MAIN_SENSOR, 21)))
async def test_a_cloud_moving_the_house_onto_the_generator_sheds_once(
    hass, world, balancer_setup, writes
):
    """The source does not change; only the two readings do."""
    await balancer_setup(supply_input=4)
    await _main(hass, 20.5)
    await _batch(hass, *writes)
    assert _sheds(world) == [LOAD_A]


@pytest.mark.parametrize("writes", _orders((MAIN_SENSOR, 20.4), (INPUT, 4)))
async def test_both_meters_coming_back_shed_nothing(
    hass, world, clock, balancer_setup, writes
):
    """A main meter back first is not a lost input beside a heavy house."""
    await balancer_setup(supply_input=4)
    await _main(hass, 20.5)
    events = _events(hass)
    await _batch(hass, (INPUT, "unavailable"), (MAIN_SENSOR, "unavailable"))
    await clock.advance(10)
    await _batch(hass, *writes)
    assert _sheds(world) == []
    assert [e for e in events if INPUT in e["message"]] == []


# G. A shed still landing, with the meters reporting apart


async def _overload(
    hass: HomeAssistant, balancer_setup: Callable, world: ServiceRecorder
) -> None:
    """Put 26 A on both meters at once, shed the first appliance and stop it."""
    await balancer_setup(supply_input=4)
    await _batch(hass, (MAIN_SENSOR, 26), (INPUT, 26))
    assert _sheds(world) == [LOAD_A]
    await _run_load(hass, LOAD_A, on=False)


async def test_meters_showing_a_shed_together_shed_no_more(hass, world, balancer_setup):
    """Main meter first, then the input, both already without the appliance."""
    await _overload(hass, balancer_setup, world)
    await _batch(hass, (MAIN_SENSOR, 17.6), (INPUT, 17.6))
    assert _sheds(world) == [LOAD_A]


async def test_a_main_meter_ahead_of_the_input_sheds_no_second_appliance(
    hass, world, balancer_setup
):
    """The input still reads what it did before the shed the main meter shows."""
    await _overload(hass, balancer_setup, world)
    await _main(hass, 17.6)
    assert _sheds(world) == [LOAD_A]
    await _input(hass, 17.6)
    assert _sheds(world) == [LOAD_A]


async def test_the_input_hold_ends_once_the_input_shows_the_shed(
    hass, world, balancer_setup
):
    """A load arriving after that is judged whole, or it could hide in the hold."""
    await _overload(hass, balancer_setup, world)
    await _main(hass, 17.6)
    await _input(hass, 17.6)
    await _input(hass, 22)
    assert _sheds(world) == [LOAD_A, LOAD_B]


async def test_the_input_hold_ends_by_time(hass, world, clock, balancer_setup):
    """An input that never falls is an overload the shed did not cure."""
    await _overload(hass, balancer_setup, world)
    await _main(hass, 17.6)
    assert _sheds(world) == [LOAD_A]
    await clock.advance(SHED_LANDING_SECONDS + 1)
    await _main(hass, 17.7)
    assert _sheds(world) == [LOAD_A, LOAD_B]


@pytest.mark.usefixtures("live_timers")
async def test_a_steady_input_is_judged_again_when_its_hold_runs_out(
    hass, world, clock, balancer_setup
):
    """
    The look at the end of a hold comes for one on the input alone too.

    The main meter has shown Load A gone, the input goes on reading 26 A.
    Nothing reports a change any more, and 20 s later its hold is up.
    """
    await _overload(hass, balancer_setup, world)
    await _main(hass, 17.6)
    await clock.advance(SHED_LANDING_SECONDS - 1)
    assert _sheds(world) == [LOAD_A]
    await clock.advance(2)
    assert _sheds(world) == [LOAD_A, LOAD_B]


@pytest.mark.usefixtures("live_timers")
async def test_the_look_waits_for_a_sustained_shed_as_well(
    hass, world, clock, balancer_setup
):
    """
    What goes for the sustained load needs its time to land too.

    Load A goes for 28 A. The 19.6 A left are over the 18 A the sustained
    rule arms at, so Load B follows 15 s later. When the hold of Load A is
    up the input still reads 28 A, with Load B on its way off it: judged
    then, Load C would go for a house on its way to 14.2 A.
    """
    await _setup_three(hass, balancer_setup)
    await _both(hass, 28, 28)
    assert _sheds(world) == [LOAD_A]
    await clock.advance(SUSTAINED_ESCALATION_DWELL_SECONDS)
    assert _sheds(world) == [LOAD_A, LOAD_B]
    await clock.advance(SHED_LANDING_SECONDS - SUSTAINED_ESCALATION_DWELL_SECONDS + 2)
    await _both(hass, 14.2, 14.2)
    await clock.advance(SHED_LANDING_SECONDS)
    assert _sheds(world) == [LOAD_A, LOAD_B]


@pytest.mark.usefixtures("live_timers")
@pytest.mark.parametrize(
    ("source", "sheds"),
    [("Generator", [LOAD_A]), ("Battery", [LOAD_A, LOAD_B])],
    ids=["judged-on-it", "not-judged-on-it"],
)
async def test_an_input_from_before_the_shed_holds_the_look_back(  # noqa: PLR0913, PLR0917
    hass, world, clock, balancer_setup, source, sheds
):
    """
    The look needs a report from after the shed of every meter it judges.

    37 A is over the output limit on the generator and over the battery's
    own 36 A. The main meter goes on reporting it, the input has not
    reported since before the shed. The generator is judged on both, so
    nothing more is shed until the next reading; the battery is not.
    """
    await balancer_setup(source=source, sustained_shedding_enabled=False)
    await _main(hass, 37)
    assert _sheds(world) == [LOAD_A]
    hass.states.async_set(
        INPUT, "4", AMPS, timestamp=time.time() - SHED_LANDING_SECONDS - 1
    )
    await clock.advance(SHED_LANDING_SECONDS + 1)
    assert _sheds(world) == sheds
    await _main(hass, 37.01)
    assert _sheds(world) == [LOAD_A, LOAD_B]


@pytest.mark.parametrize(
    ("over", "after"),
    [((21, 21), (19, 19)), ((37, 2), (34, 2))],
    ids=["on-the-input", "on-the-output-limit"],
)
async def test_a_shed_that_was_not_enough_is_followed_once_its_hold_ends(  # noqa: PLR0913, PLR0917
    hass, world, clock, balancer_setup, over, after
):
    """
    A dip that is only the hold does not start the 120 s over.

    Load A goes for 21 A on the input, or for 37 A on the whole house, and
    the reading stays over the level the sustained rule arms at (18 A and
    32.4 A). Less the 8.4 A held it is under it for 20 s. Load B follows
    15 s after the first look past that, as after any shed.
    """
    await balancer_setup(supply_input=2)
    await _both(hass, *over)
    assert _sheds(world) == [LOAD_A]
    main, supply_input = after
    await clock.advance(2)
    for second in range(2, 38, 5):
        assert _sheds(world) == [LOAD_A], second
        await _both(hass, main + 0.01 * (second % 2), supply_input)
        await clock.advance(5)
    assert _sheds(world) == [LOAD_A, LOAD_B]


async def test_the_input_hold_is_no_larger_than_the_input_carried(
    hass, world, balancer_setup
):
    """
    A shed for the output limit comes off a supply that gave almost nothing.

    The appliance drew 8.4 A and the input 2 A. Holding the full draw would
    call 23 A on the input 14.6 A and leave the generator overloaded.
    """
    await balancer_setup(supply_input=2)
    await _main(hass, 37)
    assert _sheds(world) == [LOAD_A]
    await _run_load(hass, LOAD_A, on=False)
    await _input(hass, 23)
    assert _sheds(world) == [LOAD_A, LOAD_B]


async def test_an_output_limit_shed_still_landing_sheds_no_more(
    hass, world, balancer_setup
):
    """The main meter's side of the judged load holds the shed off too."""
    await balancer_setup(supply_input=2)
    await _main(hass, 37)
    await _main(hass, 37.01)
    assert _sheds(world) == [LOAD_A]


async def test_the_input_hold_is_not_taken_off_the_house_as_well(
    hass, world, balancer_setup
):
    """45 A less the 8.4 A on its way out is still over the output limit."""
    await balancer_setup(supply_input=2)
    await _main(hass, 45)
    await _main(hass, 45.01)
    assert _sheds(world) == [LOAD_A, LOAD_B]


async def test_a_failed_turn_off_holds_nothing_off_the_input(
    hass, world, balancer_setup
):
    """
    Nothing was switched off, so nothing is on its way out of the reading.

    The next reading must shed the other appliance rather than wait with
    26 A on a 20 A supply.
    """
    await balancer_setup(supply_input=4)

    async def _turn_off(call: ServiceCall) -> None:
        entity_id = call.data["entity_id"]
        entity_id = entity_id[0] if isinstance(entity_id, list) else entity_id
        if entity_id == LOAD_A:
            message = "the switch does not answer"
            raise HomeAssistantError(message)
        world.calls.append(("switch", "turn_off", entity_id))

    hass.services.async_register("switch", "turn_off", _turn_off)
    await _batch(hass, (MAIN_SENSOR, 26), (INPUT, 26))
    assert _sheds(world) == []
    await _main(hass, 26.1)
    assert _sheds(world) == [LOAD_B]


# H. A restore needs the supply named


@pytest.mark.parametrize("unnamed", ["unknown", "unavailable", "Off"])
async def test_no_restore_while_the_source_names_no_supply(
    hass, world, clock, balancer_setup, unnamed
):
    """The input reads nothing because the supply is gone, not because it is idle."""
    await _shed_load_a(hass, balancer_setup, world)
    await clock.advance(600)
    await _batch(hass, (SOURCE, unnamed), (INPUT, 0), (MAIN_SENSOR, 12))
    await _main(hass, 12.1)
    assert _turn_ons(world) == []
    await _batch(hass, (SOURCE, "Generator"), (INPUT, 4), (MAIN_SENSOR, 12))
    assert _turn_ons(world) == [LOAD_A]


async def test_no_restore_on_a_saved_supply_the_source_has_not_named(
    hass, world, clock, balancer_setup
):
    """After a restart the saved supply judges sheds, but sizes no restore."""
    await balancer_setup(loads=(LOAD_A,))
    await _batch(hass, (MAIN_SENSOR, 21), (INPUT, 21))
    assert _sheds(world) == [LOAD_A]
    await _run_load(hass, LOAD_A, on=False)
    [entry] = hass.config_entries.async_entries(DOMAIN)
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    hass.states.async_set(SOURCE, "unknown")
    await _batch(hass, (MAIN_SENSOR, 12), (INPUT, 0))
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    _record_switches(hass, world)
    world.clear()
    await clock.advance(600)
    await _main(hass, 12.1)
    assert _attributes(hass)["judged_on"] == "supply input"
    assert _turn_ons(world) == []
    await _source(hass, "Generator")
    await _main(hass, 12)
    assert _turn_ons(world) == [LOAD_A]


async def test_no_restore_while_a_raise_to_the_named_budget_waits(
    hass, world, clock, balancer_setup
):
    """
    A raise can wait while the source names the supply already in force.

    A budget typed lower, then the supply named again, waits out the raise
    back to the supply's own figure, and restores stay on the whole house.
    """
    await _shed_load_a(hass, balancer_setup, world)
    await hass.services.async_call(
        "number", "set_value", {"entity_id": BUDGET_ENTITY, "value": 19}, blocking=True
    )
    await _source(hass, "unknown")
    await _source(hass, "Generator")
    assert _attributes(hass)["pending_raise_to"] == 20
    await clock.advance(600)
    await _batch(hass, (INPUT, 0), (MAIN_SENSOR, 12))
    assert _turn_ons(world) == []


async def test_the_cooldown_timer_waits_for_the_supply_too(
    hass, world, clock, balancer_setup
):
    """
    The timer's restore is sized as the meter's is.

    The cooldown is 1 s of real time and the raise never lands, so only the
    timer could turn the appliance on here.
    """
    entry = await balancer_setup(
        loads=(LOAD_A,),
        budget_raise_delay_seconds=3600,
        power_sensors=[{**APPLIANCES[0], "device_cooldown": 1}, APPLIANCES[1]],
    )
    await _batch(hass, (MAIN_SENSOR, 21), (INPUT, 21))
    assert _sheds(world) == [LOAD_A]
    await _run_load(hass, LOAD_A, on=False)
    await _source(hass, "Battery")
    await _batch(hass, (MAIN_SENSOR, 12), (INPUT, 0))
    await clock.advance(600)
    await asyncio.sleep(1.3)
    await hass.async_block_till_done()
    controller = balancer_of(hass, entry)._appliance_controller
    assert controller._scheduled_auto_turn_ons[LOAD_A].done()
    assert _turn_ons(world) == []


# I. When a pass runs


async def test_a_raise_to_a_supply_judged_on_the_house_acts_at_once(
    hass, world, balancer_setup
):
    """
    38 A fits a 40 A output limit and not the Battery budget that lands.

    No meter reports after the raise, so the pass it asks for has to shed.
    """
    await balancer_setup(supply_input=2, output_limit_amps=40)
    await _main(hass, 38)
    assert _sheds(world) == []
    await _source(hass, "Battery")
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await hass.async_block_till_done()
    assert _sheds(world) == [LOAD_A]


@pytest.mark.parametrize(
    "event", ["main", "appliance-power", "appliance-current", "budget", "input"]
)
async def test_every_event_asks_for_its_pass_after_the_batch(
    hass, world, balancer_setup, monkeypatch, event
):
    """Whatever asks, the pass waits for the writes still to come."""
    entry = await balancer_setup(
        power_sensors=[
            {**APPLIANCES[0], "current_sensor": LOAD_A_CURRENT},
            APPLIANCES[1],
        ]
    )
    balancer = balancer_of(hass, entry)
    passes = _spy_on_passes(balancer, monkeypatch)
    if event == "main":
        hass.states.async_set(MAIN_SENSOR, "11", AMPS)
    elif event == "appliance-power":
        hass.states.async_set(LOAD_A_POWER, "1900", {"unit_of_measurement": "W"})
    elif event == "appliance-current":
        hass.states.async_set(LOAD_A_CURRENT, "8", AMPS)
    elif event == "budget":
        balancer.set_power_budget(balancer.power_budget - 230)
    else:
        hass.states.async_set(INPUT, "5", AMPS)
    assert passes == []
    assert balancer._input_pass_handle is not None
    await hass.async_block_till_done()
    assert passes == [1]


async def _set_level(hass: HomeAssistant, level: str) -> None:
    """Publish a battery level and let the balancer react."""
    hass.states.async_set(BATTERY, level, {"unit_of_measurement": "%"})
    await hass.async_block_till_done()


async def test_the_end_of_a_battery_hold_asks_for_its_pass_after_the_batch(
    hass, world, clock, balancer_setup, monkeypatch
):
    """The level that ends the hold can arrive ahead of the meters."""
    hass.states.async_set(BATTERY, "10", {"unit_of_measurement": "%"})
    entry = await balancer_setup(
        source="Battery",
        battery_protection=True,
        battery_entity=BATTERY,
        battery_supply_states=["Utility"],
    )
    await clock.advance(BATTERY_ARMING_SECONDS + 1)
    await _set_level(hass, "9")
    balancer = balancer_of(hass, entry)
    assert balancer._appliance_controller.battery_hold
    passes = _spy_on_passes(balancer, monkeypatch)
    hass.states.async_set(BATTERY, "90", {"unit_of_measurement": "%"})
    assert not balancer._appliance_controller.battery_hold
    assert passes == []
    await hass.async_block_till_done()
    assert passes == [1]


async def test_the_input_moving_under_another_supply_runs_no_pass(
    hass, world, balancer_setup, monkeypatch
):
    """Nothing is judged on it, so there is nothing to look at again."""
    entry = await balancer_setup(source="Solar")
    passes = _spy_on_passes(balancer_of(hass, entry), monkeypatch)
    await _input(hass, 9)
    assert passes == []


async def test_unloading_leaves_no_listener_and_no_held_shed(
    hass, world, balancer_setup
):
    """A listener left behind would arm a pass on a balancer that is gone."""
    await _shed_load_a(hass, balancer_setup, world)
    await _batch(hass, (MAIN_SENSOR, 21.5), (INPUT, 26))
    [entry] = hass.config_entries.async_entries(DOMAIN)
    balancer = balancer_of(hass, entry)
    assert balancer._input_holds
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    hass.states.async_set(INPUT, "9", AMPS)
    assert balancer._input_pass_handle is None
    assert not balancer._input_holds


async def test_unloading_forgets_a_hold_still_owed(hass, world, balancer_setup):
    """What an unreadable input left owed goes with the balancer."""
    entry = await _setup_three(hass, balancer_setup, supply_input=4)
    balancer = balancer_of(hass, entry)
    await _both(hass, 30, 30)
    await _input(hass, "unavailable")
    await _main(hass, 30.01)
    assert LOAD_B in balancer._input_owed
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert not balancer._input_owed


async def test_cleanup_cancels_a_pass_still_waiting(hass, world, balancer_setup):
    """The entry can unload between the write and the end of the loop turn."""
    entry = await balancer_setup()
    balancer = balancer_of(hass, entry)
    hass.states.async_set(INPUT, "9", AMPS)
    handle = balancer._input_pass_handle
    assert handle is not None
    await balancer.async_cleanup()
    assert handle.cancelled()


# J. Not set up, everything as before


async def test_without_the_check_the_budget_is_written_before_the_supply(
    hass, world, balancer_setup
):
    """The budget number's two writes keep the order they always had."""
    await balancer_setup(source="Solar", input_check=False)
    written: list[tuple[float, str]] = []

    def _collect(event: Event) -> None:
        state = event.data["new_state"]
        if (
            event.data["entity_id"] == BUDGET_ENTITY
            and state is not None
            and state.state != "unavailable"
        ):
            written.append((float(state.state), state.attributes["budget_source"]))

    hass.bus.async_listen("state_changed", _collect)
    await _source(hass, "Generator")
    assert written == [(20, "Solar"), (20, "Generator")]


@pytest.mark.parametrize("check", [False, True], ids=["off", "on"])
async def test_only_an_input_meter_defers_the_main_meter_pass(
    hass, world, balancer_setup, monkeypatch, check
):
    """Without one, the pass still runs inside the meter's own write."""
    entry = await balancer_setup(input_check=check)
    balancer = balancer_of(hass, entry)
    passes = _spy_on_passes(balancer, monkeypatch)
    hass.states.async_set(MAIN_SENSOR, "21", AMPS)
    assert passes == ([] if check else [1])
    assert (balancer._input_pass_handle is not None) is check
    await hass.async_block_till_done()


@pytest.mark.parametrize(
    "overrides",
    [
        {"budget_source_entity": None},
        {"output_limit_amps": 0},
        {"input_meter_states": ["Island"]},
    ],
    ids=["no-source", "no-limit", "no-budgeted-supply"],
)
async def test_an_unusable_setup_shows_nothing_of_the_feature(
    hass, world, balancer_setup, overrides
):
    """Neither the attribute nor the diagnostics may claim a judged supply."""
    entry = await balancer_setup(**overrides)
    assert "judged_on" not in _attributes(hass)
    snapshot = balancer_of(hass, entry).get_diagnostics_snapshot()
    assert "supply_input_meter" not in snapshot


# K. What it says


def _unused_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    """Return the warnings that the input meter is switched on and not used."""
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING
        and "supply input meter is switched on" in record.getMessage()
    ]


@pytest.mark.parametrize(
    ("overrides", "why"),
    [
        ({"input_meter_sensor": None}, "no input current sensor is set"),
        ({"input_meter_sensor": MAIN_SENSOR}, "its sensor is the main meter itself"),
        ({"input_meter_states": ["Island"]}, "none of its supplies has a budget"),
        ({"output_limit_amps": 0}, "no output limit is set"),
    ],
    ids=["no-sensor", "main-meter", "no-budgeted-supply", "no-limit"],
)
async def test_a_check_that_cannot_be_used_says_why_once(  # noqa: PLR0913, PLR0917
    hass, world, balancer_setup, caplog, overrides, why
):
    """Switched on and silently ignored, it would be trusted."""
    await balancer_setup(**overrides)
    expected = (
        f"The supply input meter is switched on but not used: {why}. "
        "Every supply is judged on the main meter"
    )
    assert _unused_warnings(caplog) == [expected]


@pytest.mark.parametrize(
    "overrides",
    [
        {"input_check": False, "output_limit_amps": 0},
        {"budget_source_entity": None, "output_limit_amps": 0},
    ],
    ids=["check-off", "fixed-budget"],
)
async def test_nothing_is_warned_where_no_supply_is_to_be_judged(
    hass, world, balancer_setup, caplog, overrides
):
    """Switched off, or no supply to name: nothing was asked for in vain."""
    await balancer_setup(**overrides)
    assert _unused_warnings(caplog) == []


async def test_power_mode_warns_of_no_unused_check(hass, world, setup_balancer, caplog):
    """The keys left over from current mode are not a broken setup."""
    hass.states.async_set(SOURCE, "Generator")
    await setup_balancer(
        budget_source_entity=SOURCE,
        budget_source_map={"Generator": 4600},
        input_check=True,
    )
    assert _unused_warnings(caplog) == []


async def test_a_veto_names_both_readings_and_the_output_limit(
    hass, world, balancer_setup
):
    """One figure alone would not say which limit the appliance did not fit."""
    await balancer_setup(loads=(), supply_input=12)
    events = _events(hass)
    await _main(hass, 15)
    await _run_load(hass, LOAD_A, on=True)
    expected = (
        "turn-on vetoed: load supply input 12.0 A, whole house 15.0 A plus 8.4 A "
        "would exceed the effective budget of 18.0 A (output limit 32.4 A)"
    )
    assert _reasons(events) == [expected]


async def test_unable_to_shed_names_both_readings_and_the_output_limit(
    hass, world, clock, balancer_setup
):
    """The notice sends someone to look, at the right pair of limits."""
    await balancer_setup(loads=(), supply_input=18.5)
    events = _events(hass)
    await _hold_main(hass, clock, 18.5, 200)
    [message] = [e["message"] for e in events if "Unable to shed" in e["message"]]
    assert message.startswith("Unable to shed: supply input 18.5 A, whole house 18.5")
    assert message.endswith(
        "at or above the effective budget of 18.0 A (output limit 32.4 A) "
        "with no appliance available"
    )


async def test_a_sustained_shed_names_the_house_when_it_is_nearer_its_limit(
    hass, world, clock, balancer_setup
):
    """Both are past 90 %, and the house is further past than the input."""
    await balancer_setup(supply_input=19)
    events = _events(hass)
    await _hold_main(hass, clock, 34, 140)
    assert _reasons(events)[0].startswith(
        "Sustained load: whole house at or above 32.4 A (90% of 36.0 A output limit)"
    )


async def test_the_return_within_budget_names_the_judged_figure(
    hass, world, balancer_setup, caplog
):
    """21 A on the input under "<= 20.0 A" would read as a wrong comparison."""
    await balancer_setup(supply_input=4)
    await _batch(hass, (MAIN_SENSOR, 21), (INPUT, 21))
    caplog.set_level(logging.INFO, logger="custom_components.power_load_balancer")
    await _main(hass, 21.1)
    assert (
        "Power returned within budget: 12.6 A judged (supply input 21.0 A, "
        "whole house 21.1 A) <= 20.0 A (output limit 36.0 A)"
    ) in caplog.messages


# L. The input sensor's health


async def test_an_input_lost_under_another_supply_is_not_announced(
    hass, world, balancer_setup
):
    """A generator's meter going dark while the sun carries is no problem."""
    await balancer_setup(supply_input=4)
    events = _events(hass)
    await _main(hass, 10.1)
    await _source(hass, "Solar")
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await hass.async_block_till_done()
    await _input(hass, "unavailable")
    await _main(hass, 10.2)
    assert [e for e in events if INPUT in e["message"]] == []


async def test_a_first_reading_is_not_announced_as_a_recovery(
    hass, world, balancer_setup
):
    """Nothing was reported lost, so nothing is reported back."""
    events = _events(hass)
    await balancer_setup(supply_input="unavailable")
    await _main(hass, 10.1)
    await _input(hass, 4)
    await _main(hass, 10.2)
    assert [e for e in events if INPUT in e["message"]] == []


async def test_an_input_gone_for_good_raises_a_repair(
    hass, world, clock, balancer_setup
):
    """It silently widens what is judged, so it has to be listed."""
    await balancer_setup()
    await _input(hass, "unavailable")
    await _main(hass, 10.1)
    await clock.advance(UNAVAILABLE_DEBOUNCE_SECONDS + 60)
    await _main(hass, 10.2)
    issues = ir.async_get(hass).issues
    assert any(
        domain == DOMAIN
        and (issue.translation_placeholders or {}).get("entity_id") == INPUT
        for (domain, _), issue in issues.items()
    ), list(issues)


# M. Several sheds in flight on the input

APPLIANCE_C = {
    "appliance": LOAD_C,
    "entity_id": LOAD_C_POWER,
    "name": "Load C",
    "importance": 3,
    "device_cooldown": 120,
}


async def _setup_three(
    hass: HomeAssistant, balancer_setup: Callable, **overrides: object
) -> MockConfigEntry:
    """Set up with a third appliance of 3.0 A, shed last, already running."""
    hass.states.async_set(LOAD_C_POWER, str(LOAD_C_WATTS), {"unit_of_measurement": "W"})
    hass.states.async_set(LOAD_C, "on")
    return await balancer_setup(power_sensors=[*APPLIANCES, APPLIANCE_C], **overrides)


async def _two_in_flight(
    hass: HomeAssistant,
    balancer_setup: Callable,
    world: ServiceRecorder,
    start: float,
) -> MockConfigEntry:
    """
    Shed the 8.4 A and then the 5.4 A appliance before either has reacted.

    The first reading sheds Load A, and `start` less 8.4 A is still over the
    20 A budget, so the next reading, 0.01 A higher, rightly sheds Load B.
    """
    entry = await _setup_three(hass, balancer_setup, supply_input=4)
    await _both(hass, start, start)
    assert _sheds(world) == [LOAD_A]
    await _both(hass, start + 0.01, start + 0.01)
    assert _sheds(world) == [LOAD_A, LOAD_B]
    return entry


async def test_the_first_of_two_sheds_landing_leaves_the_second_held(
    hass, world, balancer_setup
):
    """
    One landing is not both.

    From 30 A, the reading at the first shed, Load A leaving reads 21.6 A:
    a fall of 8.4 A of the 13.8 A held, so 5.4 A is still to come and
    16.2 A is judged. Each hold judged alone against the reading at its own
    shed, the same fall ended Load B's hold too, and Load C was shed for
    21.6 A.
    """
    await _two_in_flight(hass, balancer_setup, world, 30)
    await _run_load(hass, LOAD_A, on=False)
    await _both(hass, 21.6, 21.6)
    await _both(hass, 21.61, 21.61)
    assert _sheds(world) == [LOAD_A, LOAD_B]


async def test_the_second_of_two_sheds_landing_first_leaves_the_first_held(
    hass, world, balancer_setup
):
    """
    The order of landing does not matter.

    Both are held from 31 A. Load B leaving reads 25.6 A: a fall of 5.4 A
    of the 13.8 A held, so 17.2 A is judged, and the same a step higher.
    Judged alone, the fall was more than half of either drop, ended both
    holds and shed Load C.
    """
    entry = await _two_in_flight(hass, balancer_setup, world, 31)
    balancer = balancer_of(hass, entry)
    await _run_load(hass, LOAD_B, on=False)
    await _both(hass, 25.6, 25.6)
    assert balancer.get_total_house_power() == pytest.approx(17.2 * 230)
    await _both(hass, 25.61, 25.61)
    assert balancer.get_total_house_power() == pytest.approx(17.2 * 230)
    assert _sheds(world) == [LOAD_A, LOAD_B]


async def test_both_sheds_landing_leave_the_reading_judged_whole(
    hass, world, balancer_setup
):
    """
    Nothing stays held once the input has given up both draws.

    Held from 30 A, the two drops are in the reading at 16.2 A. The
    judged load is then the reading, so 21 A sheds Load C at once.
    """
    entry = await _two_in_flight(hass, balancer_setup, world, 30)
    await _run_load(hass, LOAD_A, on=False)
    await _both(hass, 21.6, 21.6)
    await _run_load(hass, LOAD_B, on=False)
    await _both(hass, 16.2, 16.2)
    balancer = balancer_of(hass, entry)
    assert balancer.get_total_house_power() == pytest.approx(16.2 * 230)
    assert _sheds(world) == [LOAD_A, LOAD_B]
    await _both(hass, 21, 21)
    assert _sheds(world) == [LOAD_A, LOAD_B, LOAD_C]


async def test_a_load_arriving_between_two_landings_waits_for_the_holds(
    hass, world, clock, balancer_setup
):
    """
    Between two landings the input cannot tell a new load from an old one.

    Load A has landed (21.6 A) and 5.4 A is still held for Load B. A rise
    to 27.6 A reads exactly like neither shed having landed and another
    load having gone off: 2.4 A below the 30 A they were shed on is half
    of neither drop. So both drops are held again, 13.8 A is judged and
    nothing is shed, though the input is heading for 22.2 A. Once the
    holds have run out the reading is judged as it stands. The price of
    judging on the reading alone, SHED_LANDING_SECONDS at most.
    """
    entry = await _two_in_flight(hass, balancer_setup, world, 30)
    balancer = balancer_of(hass, entry)
    await _run_load(hass, LOAD_A, on=False)
    await _both(hass, 21.6, 21.6)
    assert balancer.get_total_house_power() == pytest.approx(16.2 * 230)
    await _both(hass, 27.6, 27.6)
    assert balancer.get_total_house_power() == pytest.approx(13.8 * 230)
    assert _sheds(world) == [LOAD_A, LOAD_B]
    await clock.advance(SHED_LANDING_SECONDS)
    assert balancer.get_total_house_power() == pytest.approx(27.6 * 230)


async def test_a_load_arriving_before_any_landing_is_judged_less_the_hold(
    hass, world, balancer_setup
):
    """
    Only what is held comes off a reading that rose.

    26 A sheds Load A. 28 A less its 8.4 A is 19.6 A and sheds nothing;
    29 A less the same is 20.6 A and sheds Load B.
    """
    entry = await balancer_setup(supply_input=4)
    await _both(hass, 26, 26)
    assert _sheds(world) == [LOAD_A]
    await _both(hass, 28, 28)
    balancer = balancer_of(hass, entry)
    assert balancer.get_total_house_power() == pytest.approx(19.6 * 230)
    assert _sheds(world) == [LOAD_A]
    await _both(hass, 29, 29)
    assert _sheds(world) == [LOAD_A, LOAD_B]


async def test_a_partial_landing_keeps_the_hold_until_half_the_drop(
    hass, world, balancer_setup
):
    """
    A fall short of half the drop is another load going off.

    26 A sheds Load A (8.4 A). At 23 A the input is 3 A down, under half
    the drop: all 8.4 A is still held and 14.6 A is judged, at 23.01 A
    14.61 A. At 21.7 A it is 4.3 A down, past half, so the hold ends and
    21.7 A, still over 20 A, sheds Load B.
    """
    entry = await balancer_setup(supply_input=4)
    await _both(hass, 26, 26)
    balancer = balancer_of(hass, entry)
    for reading in (23, 23.01):
        await _both(hass, reading, reading)
        judged = (reading - 8.4) * 230
        assert balancer.get_total_house_power() == pytest.approx(judged)
    assert _sheds(world) == [LOAD_A]
    await _both(hass, 21.7, 21.7)
    assert _sheds(world) == [LOAD_A, LOAD_B]


async def test_two_holds_end_within_half_the_smallest_drop_of_their_sum(
    hass, world, balancer_setup
):
    """
    The allowance is half the smaller drop, not half the larger.

    8.4 A and 5.4 A are held, so both end at a fall of 13.8 - 2.7 = 11.1 A.
    The fall is counted from 30 A, the reading at the first shed (30.01 A
    was a rise). Down to 20 A it is 10 A, past 13.8 - 4.2 = 9.6 A and
    short of 11.1 A: 3.8 A is still held. A further step down to 18.8 A
    takes it to 11.2 A: the holds end and the reading is judged as it
    stands.
    """
    entry = await _two_in_flight(hass, balancer_setup, world, 30)
    balancer = balancer_of(hass, entry)
    await _both(hass, 20, 20)
    assert balancer.get_total_house_power() == pytest.approx((20 - 3.8) * 230)
    await _both(hass, 18.8, 18.8)
    assert balancer.get_total_house_power() == pytest.approx(18.8 * 230)
    assert _sheds(world) == [LOAD_A, LOAD_B]


@pytest.mark.parametrize("step", [0.5, 0.1])
async def test_a_flickering_input_lands_nothing(
    hass, world, clock, balancer_setup, step
):
    """
    A reading that goes up a step and comes back has not shown a shed.

    Load A is shed at 25 A and does not react. The input then flickers by
    one step of its sensor, twice a second. Counted step by step, every
    down-tick was a fall: the 8.4 A hold melted within seconds and Load B
    was shed for an overload that was never there. The reading never
    stands below the 25 A it was shed on, so 8.4 A stays held throughout.
    """
    entry = await balancer_setup(supply_input=4)
    balancer = balancer_of(hass, entry)
    await _both(hass, 25, 25)
    assert _sheds(world) == [LOAD_A]
    for _ in range(9):
        await clock.advance(0.5)
        await _input(hass, 25 + step)
        assert balancer.get_total_house_power() == pytest.approx(
            (25 + step - 8.4) * 230
        )
        await clock.advance(0.5)
        await _input(hass, 25)
        assert balancer.get_total_house_power() == pytest.approx((25 - 8.4) * 230)
    assert _sheds(world) == [LOAD_A]


async def test_a_swinging_input_lands_nothing(hass, world, balancer_setup):
    """
    Only where the reading stands counts, not the way it took.

    Load A is shed at 25 A and does not react. Another load goes off and
    on: 22 A, 25 A, 22.01 A, 25 A. No reading is 4.2 A below 25 A, so the
    hold stands and each reading is judged less all 8.4 A. Added up, the
    two falls made 5.99 A, the hold ended and Load B was shed.
    """
    entry = await balancer_setup(supply_input=4)
    balancer = balancer_of(hass, entry)
    await _both(hass, 25, 25)
    assert _sheds(world) == [LOAD_A]
    for reading in (22, 25, 22.01, 25):
        await _input(hass, reading)
        judged = (reading - 8.4) * 230
        assert balancer.get_total_house_power() == pytest.approx(judged)
    assert _sheds(world) == [LOAD_A]


async def test_a_shed_sent_while_the_input_is_unreadable_is_held_when_it_reads(
    hass, world, balancer_setup
):
    """
    The input's first reading back can be from before the shed.

    30 A sheds Load A. The input drops out, and the whole house, 30.01 A
    less Load A, is still over the budget: Load B is shed with no input
    reading to hold its drop off. The input comes back still reading
    30 A. Both sheds are still to come off it, 16.2 A. With only Load A
    held, 21.6 A shed Load C as well.
    """
    entry = await _setup_three(hass, balancer_setup, supply_input=4)
    balancer = balancer_of(hass, entry)
    await _both(hass, 30, 30)
    assert _sheds(world) == [LOAD_A]
    await _input(hass, "unavailable")
    await _main(hass, 30.01)
    assert _sheds(world) == [LOAD_A, LOAD_B]
    await _input(hass, 30)
    assert balancer.get_total_house_power() == pytest.approx(16.2 * 230)
    assert _sheds(world) == [LOAD_A, LOAD_B]


async def test_an_input_fall_short_of_half_the_drop_lands_nothing(
    hass, world, clock, balancer_setup
):
    """
    The known cost of the main meter's rule on the input.

    Load A (8.4 A) is shed at 21 A and stops, but the input falls only to
    18 A: the inverter takes up part of what the shed freed. A fall short
    of half the drop counts for nothing, so 18 A is judged 9.6 A with all
    8.4 A still held. A load that then takes the input to 23 A on its
    20 A budget is judged 14.6 A, and Load B is shed only once the hold
    is past its time. Counting any fall, the 18 A read 12.6 A; that rule
    shed an appliance for nothing on an input that dipped and came back.
    The judged load stays under the level the sustained rule arms at.
    """
    entry = await _setup_three(hass, balancer_setup, supply_input=4)
    balancer = balancer_of(hass, entry)
    await _both(hass, 21, 21)
    assert _sheds(world) == [LOAD_A]
    await clock.advance(2)
    await _run_load(hass, LOAD_A, on=False)
    await _both(hass, 12.6, 18)
    assert balancer.get_total_house_power() == pytest.approx(9.6 * 230)
    await clock.advance(2)
    await _both(hass, 17.6, 23)
    assert balancer.get_total_house_power() == pytest.approx(14.6 * 230)
    assert _sheds(world) == [LOAD_A]
    await clock.advance(SHED_LANDING_SECONDS - 5)
    await _both(hass, 17.61, 23.01)
    assert _sheds(world) == [LOAD_A]
    await clock.advance(2)
    await _both(hass, 17.6, 23)
    assert _sheds(world) == [LOAD_A, LOAD_B]


async def test_a_hold_owed_runs_out_its_time_on_a_reading_that_shows_the_shed(
    hass, world, clock, balancer_setup
):
    """
    The known cost of a hold owed: it cannot see a landing it missed.

    Load B is shed while the input cannot be read. Three seconds on the
    input is back at 16.2 A, both sheds already in it, and Load B's drop
    is held off that reading all the same: nothing says whether the
    reading is from before the appliance reacted. A load that then
    takes the input to 21 A on its 20 A budget is judged 15.6 A, and
    Load C is shed only once the hold is past its time.
    """
    entry = await _setup_three(hass, balancer_setup, supply_input=4)
    balancer = balancer_of(hass, entry)
    await _both(hass, 30, 30)
    await _input(hass, "unavailable")
    await _main(hass, 30.01)
    assert _sheds(world) == [LOAD_A, LOAD_B]
    await _run_load(hass, LOAD_A, on=False)
    await _run_load(hass, LOAD_B, on=False)
    await clock.advance(3)
    await _both(hass, 16.2, 16.2)
    assert balancer.get_total_house_power() == pytest.approx(10.8 * 230)
    await clock.advance(2)
    await _both(hass, 21, 21)
    assert balancer.get_total_house_power() == pytest.approx(15.6 * 230)
    assert _sheds(world) == [LOAD_A, LOAD_B]
    await clock.advance(SHED_LANDING_SECONDS)
    await _both(hass, 21.01, 21.01)
    assert _sheds(world) == [LOAD_A, LOAD_B, LOAD_C]


async def test_a_shed_owed_a_hold_for_too_long_gets_none(
    hass, world, clock, balancer_setup
):
    """
    A hold owed is as old as its shed.

    Load B is shed while the input cannot be read, and the input stays
    away for SHED_LANDING_SECONDS. Both sheds have long landed when it
    reads 16.2 A: nothing is taken off that.
    """
    entry = await _setup_three(hass, balancer_setup, supply_input=4)
    balancer = balancer_of(hass, entry)
    await _both(hass, 30, 30)
    await _input(hass, "unavailable")
    await _main(hass, 30.01)
    assert _sheds(world) == [LOAD_A, LOAD_B]
    await clock.advance(SHED_LANDING_SECONDS)
    await _both(hass, 16.2, 16.2)
    assert balancer.get_total_house_power() == pytest.approx(16.2 * 230)
    assert not balancer._input_owed


async def test_a_hold_owed_keeps_the_age_of_its_shed(
    hass, world, clock, balancer_setup
):
    """
    The time a shed has to land runs from the shed, not from the reading.

    Load B is shed while the input cannot be read. Ten seconds on the
    input is back, still at 30 A, and both sheds are held off it. Ten
    seconds more and both are past their time: the 30 A stands.
    """
    entry = await _setup_three(hass, balancer_setup, supply_input=4)
    balancer = balancer_of(hass, entry)
    await _both(hass, 30, 30)
    await _input(hass, "unavailable")
    await _main(hass, 30.01)
    await clock.advance(SHED_LANDING_SECONDS / 2)
    await _input(hass, 30)
    assert balancer.get_total_house_power() == pytest.approx(16.2 * 230)
    assert _sheds(world) == [LOAD_A, LOAD_B]
    await clock.advance(SHED_LANDING_SECONDS / 2)
    assert balancer.get_total_house_power() == pytest.approx(30 * 230)


async def test_a_shed_that_did_not_happen_is_owed_no_hold(hass, balancer_setup):
    """A drop of 0 takes back what an unreadable input left owed."""
    entry = await _setup_three(hass, balancer_setup, supply_input=4)
    balancer = balancer_of(hass, entry)
    await _both(hass, 19, 19)
    await _input(hass, "unavailable")
    balancer._note_input_shed(LOAD_B, 5.4 * 230)
    assert LOAD_B in balancer._input_owed
    balancer._note_input_shed(LOAD_B, 0)
    assert not balancer._input_owed
    await _input(hass, 19)
    assert balancer.get_total_house_power() == pytest.approx(19 * 230)


async def test_a_dip_and_return_is_not_a_load_arriving(hass, world, balancer_setup):
    """
    A reading back where it was has brought nothing new.

    Load A is shed at 25 A and does not react. The input dips to 21 A,
    short of ending the hold, and returns to 25 A: Load A's 8.4 A is still
    to come off it, 16.6 A. Counted from the lowest reading seen, the way
    back up read as 4 A arriving, 20.6 A, and Load B was shed.
    """
    entry = await balancer_setup(supply_input=4)
    balancer = balancer_of(hass, entry)
    await _both(hass, 25, 25)
    await _input(hass, 21)
    await _input(hass, 25)
    assert balancer.get_total_house_power() == pytest.approx(16.6 * 230)
    assert _sheds(world) == [LOAD_A]


async def test_each_hold_expires_on_its_own_time(hass, world, clock, balancer_setup):
    """
    The older hold goes first and the younger keeps counting.

    Load B is shed 5 s after Load A and the input shows neither. Past Load
    A's SHED_LANDING_SECONDS only 5.4 A is held off 30.01 A; past Load B's,
    nothing is.
    """
    entry = await balancer_setup(supply_input=4)
    await _both(hass, 30, 30)
    await clock.advance(5)
    await _both(hass, 30.01, 30.01)
    assert _sheds(world) == [LOAD_A, LOAD_B]
    balancer = balancer_of(hass, entry)
    assert balancer.get_total_house_power() == pytest.approx((30.01 - 13.8) * 230)
    await clock.advance(SHED_LANDING_SECONDS - 4)
    assert balancer.get_total_house_power() == pytest.approx((30.01 - 5.4) * 230)
    await clock.advance(5)
    assert balancer.get_total_house_power() == pytest.approx(30.01 * 230)


async def test_an_expired_hold_takes_its_share_of_the_fall_with_it(
    hass, world, clock, balancer_setup
):
    """
    The fall that was one shed landing must not end the other's hold.

    Load A has landed (30 A to 21.6 A) when its time runs out. The level
    the fall is counted from goes down by its 8.4 A, so Load B's 5.4 A is
    still held and 21.61 A is judged as 16.21 A. Left where it was, the
    fall ended Load B's hold and shed Load C.
    """
    entry = await _setup_three(hass, balancer_setup, supply_input=4)
    balancer = balancer_of(hass, entry)
    await _both(hass, 30, 30)
    await clock.advance(5)
    await _both(hass, 30.01, 30.01)
    await _run_load(hass, LOAD_A, on=False)
    await _both(hass, 21.6, 21.6)
    await clock.advance(SHED_LANDING_SECONDS - 4)
    await _both(hass, 21.61, 21.61)
    assert balancer.get_total_house_power() == pytest.approx(16.21 * 230)
    assert _sheds(world) == [LOAD_A, LOAD_B]


async def test_a_second_hold_is_no_larger_than_what_the_first_leaves(
    hass, world, balancer_setup
):
    """
    Together the holds never exceed what the input carries.

    The supply gives 10 A while the house passes the output limit twice.
    Load A holds 8.4 A, leaving 1.6 A for Load B's hold, not its 5.4 A.
    31 A on the input is then 21 A and sheds Load C; held in full (13.8 A)
    it would read 17.2 A and the overload would stay.
    """
    await _setup_three(hass, balancer_setup, supply_input=10)
    await _main(hass, 45)
    await _main(hass, 45.01)
    assert _sheds(world) == [LOAD_A, LOAD_B]
    await _input(hass, 31)
    assert _sheds(world) == [LOAD_A, LOAD_B, LOAD_C]


async def test_a_shed_under_another_supply_holds_nothing_off_the_input(
    hass, world, balancer_setup
):
    """
    Only a supply judged on its input gets an input hold.

    Internal: the hold's store is read, since nothing judges the input under
    Battery.
    """
    entry = await balancer_setup(source="Battery", supply_input=26)
    await _main(hass, 37)
    assert _sheds(world) == [LOAD_A]
    assert not balancer_of(hass, entry)._input_holds


@pytest.mark.parametrize(
    ("first", "then", "reason"),
    [
        (
            (40, 30),
            (INPUT, 22),
            "Automatic balancing: Supply input exceeded budget of 20.0 A",
        ),
        (
            (26, 26),
            (MAIN_SENSOR, 46),
            "Automatic balancing: Whole house exceeded output limit of 36.0 A",
        ),
    ],
    ids=["main-still-landing", "input-still-landing"],
)
async def test_the_reason_names_the_limit_left_after_the_holds(  # noqa: PLR0913, PLR0917
    hass, world, balancer_setup, first, then, reason
):
    """
    Each meter is compared less the shed still on its way off it.

    First case: the input alone reports 22 A. The main meter still reads
    40 A, but less Load A's 8.4 A and the 16 A of room that is 15.6 A, so
    the input was the limit passed. Second case: the main meter rises to
    46 A, 21.6 A after hold and room, while the input still reads 26 A, which
    less its hold is 17.6 A, so the output limit was passed.
    """
    await balancer_setup(supply_input=4)
    events = _events(hass)
    await _both(hass, *first)
    assert _sheds(world) == [LOAD_A]
    await _set(hass, *then)
    assert _sheds(world) == [LOAD_A, LOAD_B]
    assert _reasons(events)[1] == reason


async def test_an_appliance_write_inside_a_poll_waits_for_the_poll(
    hass, world, balancer_setup
):
    """
    An appliance entity can be written between the meters of one poll.

    Both meters are back from an outage, main first, with an attribute write
    on a switch before the input. A pass run from that write saw 30 A in the
    house beside a dead input, shed Load A and reported the sensor lost.
    """
    await balancer_setup(supply_input=4)
    await _batch(hass, (INPUT, "unavailable"), (MAIN_SENSOR, "unavailable"))
    events = _events(hass)
    hass.states.async_set(MAIN_SENSOR, "30", AMPS)
    hass.states.async_set(LOAD_A, "on", {"written": 1})
    hass.states.async_set(INPUT, "4", AMPS)
    await hass.async_block_till_done()
    assert _sheds(world) == []
    assert [e for e in events if INPUT in e["message"]] == []


@pytest.mark.parametrize("check", [False, True], ids=["off", "on"])
async def test_only_an_input_meter_defers_the_pass_of_a_turn_on(
    hass, world, balancer_setup, monkeypatch, check
):
    """
    A person's turn-on asks twice: after its estimate and after the change.

    Without an input meter both passes run inside the switch's own write.
    With one they become a single pass at the end of the loop turn.
    """
    entry = await balancer_setup(main=5, loads=(), input_check=check)
    hass.states.async_set(LOAD_A_POWER, str(LOAD_A_WATTS), {"unit_of_measurement": "W"})
    await hass.async_block_till_done()
    balancer = balancer_of(hass, entry)
    passes = _spy_on_passes(balancer, monkeypatch)
    hass.states.async_set(LOAD_A, "on")
    assert passes == ([] if check else [1, 1])
    assert (balancer._input_pass_handle is not None) is check
    await hass.async_block_till_done()
    assert passes == ([1] if check else [1, 1])
    assert _sheds(world) == []


async def test_cleanup_forgets_what_the_input_did_under_its_holds(
    hass, world, balancer_setup
):
    """
    Nothing of an open hold outlives the balancer.

    Internal: the store, the last reading and the fall counted are read.
    """
    await _overload(hass, balancer_setup, world)
    await _input(hass, 23)
    [entry] = hass.config_entries.async_entries(DOMAIN)
    balancer = balancer_of(hass, entry)
    assert balancer._input_holds
    assert balancer._input_holds.level is not None
    assert balancer._input_holds.fall > 0
    await balancer.async_cleanup()
    assert not balancer._input_holds
    assert balancer._input_holds.level is None
    assert balancer._input_holds.fall == 0


# N. A restore takes no credit for a shed still landing


async def test_a_restore_waits_for_the_input_to_show_a_shed(
    hass, world, clock, balancer_setup
):
    """
    The hold keeps the balancer from shedding again; it makes no room.

    Load C (3.0 A, shed first) is off, has landed and is past its cooldown.
    At 17.9 A it does not fit: it needs 3.0 A and a 0.36 A margin under
    18 A. 23 A then sheds Load A. The main meter shows its 8.4 A gone while
    the input still reads 23 A. Sized with the hold, 14.6 A was judged and
    Load C came back onto a supply still reading 23 A. Once the input reads
    14.6 A itself, 17.96 A fits under 18 A.
    """
    hass.states.async_set(LOAD_C_POWER, str(LOAD_C_WATTS), {"unit_of_measurement": "W"})
    hass.states.async_set(LOAD_C, "on")
    entry = await balancer_setup(
        power_sensors=[*APPLIANCES, {**APPLIANCE_C, "importance": 0}]
    )
    await _both(hass, 21, 21)
    assert _sheds(world) == [LOAD_C]
    hass.states.async_set(LOAD_C_POWER, "0", {"unit_of_measurement": "W"})
    hass.states.async_set(LOAD_C, "off")
    await _both(hass, 17.9, 17.9)
    await clock.advance(121)
    await _both(hass, 17.91, 17.91)
    assert _turn_ons(world) == []

    await _both(hass, 23, 23)
    assert _sheds(world) == [LOAD_C, LOAD_A]
    await _run_load(hass, LOAD_A, on=False)
    await _main(hass, 14.6)
    await _main(hass, 14.61)
    balancer = balancer_of(hass, entry)
    assert balancer.get_total_house_power() == pytest.approx(14.6 * 230)
    assert _turn_ons(world) == []

    await _input(hass, 14.6)
    assert _turn_ons(world) == [LOAD_C]


async def test_a_turn_on_by_hand_during_an_input_hold_is_judged_with_it(
    hass, world, balancer_setup
):
    """
    Unlike a restore, the veto counts the shed that is still landing.

    Load A is shed at 21 A and the input has not moved. Load C (3.0 A) is
    switched on by hand: 21 - 8.4 + 3.0 = 15.6 A is under 18 A, so it
    stays. Judged on the reading alone, 24 A would have switched it off.
    """
    hass.states.async_set(LOAD_C_POWER, "0", {"unit_of_measurement": "W"})
    hass.states.async_set(LOAD_C, "off")
    await balancer_setup(power_sensors=[*APPLIANCES, APPLIANCE_C])
    await _both(hass, 21, 21)
    assert _sheds(world) == [LOAD_A]
    await _run_load(hass, LOAD_A, on=False)
    await _main(hass, 12.6)

    hass.states.async_set(LOAD_C_POWER, str(LOAD_C_WATTS), {"unit_of_measurement": "W"})
    hass.states.async_set(LOAD_C, "on")
    await hass.async_block_till_done()
    assert _sheds(world) == [LOAD_A]


@pytest.mark.parametrize("main", [17.5, 12.6], ids=["on-both-meters", "on-the-input"])
async def test_a_load_its_owner_keeps_is_not_held_off_the_input(
    hass, world, balancer_setup, main
):
    """
    A shed taken back never lands on the input either.

    Load A is shed at 21 A, another load goes off (17.5 A) and Load A is
    switched back on by hand. What was held is its own draw, so the input
    is heading for the 17.5 A it reads, under 18 A, and it stays on. 20.5 A
    is then over the 20 A budget. With its 8.4 A still held that read as
    12.1 A for the rest of the 20 s, whether or not the main meter had
    shown the shed.
    """
    entry = await balancer_setup()
    await _both(hass, 21, 21)
    assert _sheds(world) == [LOAD_A]
    await _run_load(hass, LOAD_A, on=False)
    await _both(hass, main, 17.5)
    await _run_load(hass, LOAD_A, on=True)
    assert _sheds(world) == [LOAD_A]
    judged = balancer_of(hass, entry).get_total_house_power()
    assert judged == pytest.approx(17.5 * 230)
    await _both(hass, 20.5, 20.5)
    assert _sheds(world) == [LOAD_A, LOAD_A]


# O. The input sensor has to say it measures current


@pytest.mark.parametrize(
    ("state", "unit", "judged_on", "judged"),
    [
        ("1500", None, "whole house", 10),
        ("1500", "W", "whole house", 10),
        ("4", "A", "supply input", 4),
        ("4000", "mA", "supply input", 4),
        ("0.004", "kA", "supply input", 4),
    ],
    ids=["no-unit", "watts", "amps", "milliamps", "kiloamps"],
)
async def test_only_a_reading_in_a_current_unit_is_the_supply_input(  # noqa: PLR0913, PLR0917
    hass, world, balancer_setup, state, unit, judged_on, judged
):
    """
    A number without a current unit could be anything, watts most likely.

    1500 read as 1500 A would shed every appliance, so the whole house is
    judged instead: 10 A against 20 A sheds nothing. 4 A, 4000 mA and
    0.004 kA are one reading and are judged as 4 A.
    """
    entry = await balancer_setup(main=10, supply_input=5)
    attributes = {} if unit is None else {"unit_of_measurement": unit}
    hass.states.async_set(INPUT, state, attributes)
    await hass.async_block_till_done()
    await _main(hass, 10.001)
    await _main(hass, 10)
    balancer = balancer_of(hass, entry)
    assert _sheds(world) == []
    assert _attributes(hass)["judged_on"] == judged_on
    block = balancer.get_diagnostics_snapshot()["supply_input_meter"]
    assert block["judged_on"] == judged_on
    assert balancer.get_total_house_power() == pytest.approx(judged * 230)


@pytest.mark.parametrize("unit", [None, "W"], ids=["no-unit", "watts"])
async def test_an_input_that_only_ever_reports_no_current_is_announced(
    hass, world, balancer_setup, unit
):
    """
    Such a sensor is not starting up: it will never be read.

    Silent while it is only unavailable; one problem notice once it reports
    a number that is no current, however many readings follow; and one more
    when it first reports amps.
    """
    events = _events(hass)
    await balancer_setup(supply_input="unavailable")
    await _main(hass, 10.1)
    assert [e for e in events if INPUT in e["message"]] == []

    attributes = {} if unit is None else {"unit_of_measurement": unit}
    for reading, main in (("1500", 10.2), ("1501", 10.1), ("1500", 10.2)):
        hass.states.async_set(INPUT, reading, attributes)
        await hass.async_block_till_done()
        await _main(hass, main)
    message = (
        f"Supply input sensor {INPUT} cannot be read; "
        "judging the whole house against the budget"
    )
    said = [(e["message"], e["category"]) for e in events if INPUT in e["message"]]
    assert said == [(message, NOTIFY_PROBLEM)]

    events.clear()
    await _input(hass, 4)
    await _main(hass, 10.1)
    await _main(hass, 10.2)
    said = [e for e in events if INPUT in e["message"]]
    assert len(said) == 1, said
    assert "reporting again" in said[0]["message"]
    assert said[0]["category"] == NOTIFY_PROBLEM


async def test_a_main_meter_without_a_unit_is_still_read_as_amps(
    hass, world, balancer_setup
):
    """
    Only the input sensor must name its unit.

    The main meter may come without one and is taken in the mode's own: 37 A
    is over the 36 A output limit.
    """
    await balancer_setup(supply_input=2)
    hass.states.async_set(MAIN_SENSOR, "37", {})
    await hass.async_block_till_done()
    assert _sheds(world) == [LOAD_A]


async def test_a_silent_amp_reading_before_any_live_one_is_not_announced(
    hass, world, balancer_setup
):
    """
    Old amps are not a sensor in the wrong unit.

    Before any valid reading, a number in amps that was last reported 360 s
    ago (past the 300 s a reading stays good) can still be one that is
    starting up, so nothing is said; only another unit, or none, shows at
    once that it will never be read.
    """
    events = _events(hass)
    await balancer_setup(supply_input="unavailable")
    hass.states.async_set(INPUT, "4", AMPS, timestamp=time.time() - 360)
    await hass.async_block_till_done()
    await _main(hass, 10.1)
    assert _attributes(hass)["judged_on"] == "whole house"
    assert [e for e in events if INPUT in e["message"]] == []
