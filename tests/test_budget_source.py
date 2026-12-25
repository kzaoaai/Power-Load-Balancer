"""
The budget follows the supply carrying the house.

An automation used to push the budget on a schedule and on source changes.
The balancer now follows the source sensor itself: a lower budget applies at
once, because the new supply may already be overloaded; a higher one waits,
so a supply that flickers back for a moment does not restore loads onto it.
"""

from __future__ import annotations

from datetime import timedelta

from homeassistant.data_entry_flow import FlowResultType
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.power_load_balancer import config_flow
from custom_components.power_load_balancer.const import DOMAIN
from tests.conftest import BUDGET, MAIN_SENSOR, balancer_of

SOURCE = "sensor.home_power_source"
BUDGET_ENTITY = "number.power_load_balancer_power_budget"
SOURCE_MAP = {"Solar": 8000, "Battery": 8000, "Utility": 8200, "Generator": 4400}


async def _setup(hass, setup_balancer, source_state: str):
    hass.states.async_set(SOURCE, source_state)
    return await setup_balancer(
        budget_source_entity=SOURCE,
        budget_source_map=SOURCE_MAP,
        budget_raise_delay_seconds=60,
    )


def _budget(hass) -> float:
    return float(hass.states.get(BUDGET_ENTITY).state)


async def test_the_supply_in_force_at_startup_sets_the_budget(
    hass, world, setup_balancer
):
    """A restart on the generator must not run on the last solar budget."""
    entry = await _setup(hass, setup_balancer, "Generator")
    assert balancer_of(hass, entry).power_budget == 4400
    assert _budget(hass) == 4400


async def test_a_lower_budget_applies_at_once_and_a_higher_one_waits(
    hass, world, setup_balancer
):
    """Down immediately, up only once the better supply has held."""
    entry = await _setup(hass, setup_balancer, "Solar")
    balancer = balancer_of(hass, entry)
    assert balancer.power_budget == 8000

    hass.states.async_set(SOURCE, "Generator")
    await hass.async_block_till_done()
    assert balancer.power_budget == 4400
    assert _budget(hass) == 4400

    hass.states.async_set(SOURCE, "Solar")
    await hass.async_block_till_done()
    assert balancer.power_budget == 4400, "raised before the delay"

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await hass.async_block_till_done()
    assert balancer.power_budget == 8000
    assert _budget(hass) == 8000


async def test_a_supply_that_flickers_back_does_not_raise_the_budget(
    hass, world, setup_balancer
):
    """Back to the generator within the delay cancels the pending rise."""
    entry = await _setup(hass, setup_balancer, "Generator")
    balancer = balancer_of(hass, entry)

    hass.states.async_set(SOURCE, "Solar")
    await hass.async_block_till_done()
    hass.states.async_set(SOURCE, "Generator")
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await hass.async_block_till_done()

    assert balancer.power_budget == 4400


async def test_an_unmapped_state_keeps_the_budget(hass, world, setup_balancer):
    """Unavailable or an unknown supply is not a reason to change anything."""
    entry = await _setup(hass, setup_balancer, "Generator")
    hass.states.async_set(SOURCE, "unavailable")
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await hass.async_block_till_done()

    assert balancer_of(hass, entry).power_budget == 4400


async def test_a_flip_between_supplies_with_one_budget_keeps_the_raise(
    hass, world, setup_balancer
):
    """
    Battery and Solar share a budget; a flip between them is no new supply.

    The wait restarted on every flip, so while they flipped faster than the
    raise delay the budget stayed on the generator's (x-2).
    """
    entry = await _setup(hass, setup_balancer, "Generator")
    balancer = balancer_of(hass, entry)
    start = dt_util.utcnow()

    hass.states.async_set(SOURCE, "Solar")
    await hass.async_block_till_done()
    async_fire_time_changed(hass, start + timedelta(seconds=40))
    await hass.async_block_till_done()
    pending = balancer._budget_raise_unsub
    hass.states.async_set(SOURCE, "Battery")
    await hass.async_block_till_done()
    assert balancer._budget_raise_unsub is pending, "the wait started again"
    async_fire_time_changed(hass, start + timedelta(seconds=61))
    await hass.async_block_till_done()

    assert balancer.power_budget == 8000, "the flip restarted the raise delay"


async def test_the_budget_shows_its_supply_and_a_raise_waiting(
    hass, world, setup_balancer
):
    """Read-only attributes: why the budget is what it is, and what comes (x-30)."""
    await _setup(hass, setup_balancer, "Generator")
    attributes = hass.states.get(BUDGET_ENTITY).attributes
    assert attributes["budget_source"] == "Generator"
    assert attributes["pending_raise_to"] is None
    assert attributes["raise_due_at"] is None

    hass.states.async_set(SOURCE, "Solar")
    await hass.async_block_till_done()
    attributes = hass.states.get(BUDGET_ENTITY).attributes
    assert attributes["budget_source"] == "Generator"
    assert attributes["pending_raise_to"] == 8000
    assert attributes["raise_due_at"]

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await hass.async_block_till_done()
    attributes = hass.states.get(BUDGET_ENTITY).attributes
    assert attributes["budget_source"] == "Solar"
    assert attributes["pending_raise_to"] is None
    assert attributes["raise_due_at"] is None


async def _restart(hass, entry) -> None:
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def test_a_restart_with_the_source_unknown_keeps_the_supply_in_force(
    hass, world, setup_balancer
):
    """
    Until the source reports, the budget is the one last in force (plb-1).

    It used to be the stored figure, whatever was last typed; the source
    reads unknown after a restart until its integration has seen the supply.
    """
    entry = await _setup(hass, setup_balancer, "Generator")
    hass.states.async_set(SOURCE, "unknown")
    await _restart(hass, entry)
    balancer = balancer_of(hass, entry)
    assert balancer.power_budget == 4400
    assert _budget(hass) == 4400

    hass.states.async_set(SOURCE, "Utility")
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await hass.async_block_till_done()
    assert balancer.power_budget == 8200

    hass.states.async_set(SOURCE, "unavailable")
    await _restart(hass, entry)
    assert balancer_of(hass, entry).power_budget == 8200, (
        "a raise that landed was not the budget the restart started on"
    )


async def test_a_raise_still_waiting_is_not_what_a_restart_starts_on(
    hass, world, setup_balancer
):
    """The budget in force is saved, not the one a pending raise would set."""
    entry = await _setup(hass, setup_balancer, "Generator")
    hass.states.async_set(SOURCE, "Utility")
    await hass.async_block_till_done()
    hass.states.async_set(SOURCE, "unknown")
    await _restart(hass, entry)

    assert balancer_of(hass, entry).power_budget == 4400


async def _main_form(hass, entry):
    result = await hass.config_entries.options.async_init(entry.entry_id)
    return await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "edit_main_sensor"}
    )


def _main_input(**changes: object) -> dict:
    return {
        "main_power_sensor": MAIN_SENSOR,
        "power_budget_watt": BUDGET,
        "cooldown_seconds": 10,
        **changes,
    }


async def _budget_page(hass, entry):
    """Open the per-state budget page from the options menu."""
    result = await hass.config_entries.options.async_init(entry.entry_id)
    return await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "budget_states"}
    )


async def _pick(hass, result, entity_id: str = SOURCE):
    """Choose the source on the variable budget page, which lists its states."""
    return await hass.config_entries.options.async_configure(
        result["flow_id"], {"budget_source_entity": entity_id}
    )


def _offered(result) -> list[str]:
    return [str(key) for key in result["data_schema"].schema]


async def _finish(hass, result):
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "finish"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()


async def test_a_variable_budget_is_set_per_state_in_the_main_settings(
    hass, world, setup_balancer
):
    """Pick variable, then the entity and one field per state it takes."""
    hass.states.async_set(
        SOURCE, "Solar", {"options": ["Solar", "Battery", "Utility", "Generator"]}
    )
    entry = await setup_balancer()
    result = await _main_form(hass, entry)
    assert "budget_mode" not in _offered(result)

    assert "budget_source_entity" not in _offered(result)

    result = await _budget_page(hass, entry)
    assert result["step_id"] == "budget_states"
    assert _offered(result) == ["budget_source_entity", "budget_raise_delay_seconds"]

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"budget_source_entity": SOURCE, "budget_raise_delay_seconds": 30},
    )
    assert result["step_id"] == "budget_states"
    assert _offered(result) == [
        "budget_source_entity",
        "budget_raise_delay_seconds",
        "Solar",
        "Battery",
        "Utility",
        "Generator",
        "add_states",
    ]

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "budget_source_entity": SOURCE,
            "budget_raise_delay_seconds": 30,
            "Generator": 4400,
            "Utility": 8200.0,
            "add_states": [],
        },
    )
    assert result["step_id"] == "init"
    await _finish(hass, result)

    assert entry.data["budget_source_entity"] == SOURCE
    assert entry.data["budget_source_map"] == {"Generator": 4400, "Utility": 8200}
    assert entry.data["budget_raise_delay_seconds"] == 30


async def test_a_state_the_entity_does_not_declare_can_be_added(
    hass, world, setup_balancer
):
    """A plain sensor lists no options; typing a state gives it a field."""
    hass.states.async_set(SOURCE, "Solar")
    entry = await setup_balancer()
    result = await _budget_page(hass, entry)
    result = await _pick(hass, result)
    assert _offered(result)[2:] == ["Solar", "add_states"]

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"budget_source_entity": SOURCE, "Solar": 8000, "add_states": ["Generator"]},
    )
    assert result["step_id"] == "budget_states"
    assert _offered(result)[2:] == ["Solar", "Generator", "add_states"]

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"budget_source_entity": SOURCE, "Solar": 8000, "Generator": 4400},
    )
    await _finish(hass, result)
    assert entry.data["budget_source_map"] == {"Solar": 8000, "Generator": 4400}


async def test_the_per_state_form_needs_one_budget(hass, world, setup_balancer):
    """All blank would follow the entity and never change anything."""
    hass.states.async_set(SOURCE, "Solar")
    entry = await setup_balancer()
    result = await _budget_page(hass, entry)
    result = await _pick(hass, result)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"budget_source_entity": SOURCE}
    )
    assert result["errors"] == {"base": "budget_map_required"}


async def test_a_variable_budget_needs_an_entity(hass, world):
    """
    Variable with nothing to follow is refused on its own page.

    At first setup only: from the options menu an empty entity means fixed.
    """
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], _main_input(budget_mode="source")
    )
    assert result["step_id"] == "budget_states"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["step_id"] == "budget_states"
    assert result["errors"] == {"budget_source_entity": "source_entity_required"}


async def test_a_different_source_lists_its_own_states_afresh(
    hass, world, setup_balancer
):
    """Changing the entity on the page re-lists states and drops old budgets."""
    other = "select.other_source"
    hass.states.async_set(SOURCE, "Generator")
    hass.states.async_set(other, "Day", {"options": ["Day", "Night"]})
    entry = await _setup(hass, setup_balancer, "Generator")
    result = await _budget_page(hass, entry)
    assert result["step_id"] == "budget_states"
    assert set(SOURCE_MAP) <= set(_offered(result)), "saved states not offered"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"budget_source_entity": other, "Generator": 4400}
    )
    assert result["step_id"] == "budget_states"
    assert _offered(result)[2:] == ["Day", "Night", "add_states"]

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"budget_source_entity": other, "Night": 3000}
    )
    await _finish(hass, result)
    assert entry.data["budget_source_entity"] == other
    assert entry.data["budget_source_map"] == {"Night": 3000}


async def test_switching_to_fixed_stops_following_but_keeps_the_states(
    hass, world, setup_balancer
):
    """Fixed turns the feature off; switching back offers the old budgets."""
    hass.states.async_set(SOURCE, "Generator")
    entry = await _setup(hass, setup_balancer, "Generator")
    result = await _budget_page(hass, entry)
    source = next(
        k for k in result["data_schema"].schema if str(k) == "budget_source_entity"
    )
    assert source.description["suggested_value"] == SOURCE, (
        "a following budget opened as fixed"
    )
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["step_id"] == "init"
    await _finish(hass, result)

    assert "budget_source_entity" not in entry.data
    assert entry.data["budget_source_map"] == SOURCE_MAP
    assert balancer_of(hass, entry).power_budget == BUDGET


async def test_states_are_offered_from_options_history_and_now(hass, monkeypatch):
    """Declared first, then seen, then current, then saved; junk dropped."""
    hass.states.async_set(SOURCE, "Utility", {"options": ["Solar", "Battery"]})

    async def _seen(_hass, _entity):
        return ["Generator", "unavailable", "Solar", "unknown"]

    monkeypatch.setattr(config_flow, "_recorded_states", _seen)
    states = await config_flow._known_source_states(hass, SOURCE, ["Grid", "Solar"])
    assert states == ["Solar", "Battery", "Generator", "Utility", "Grid"]


async def _take_turns(hass, clock, *states: str, every: float) -> None:
    for state in states:
        hass.states.async_set(SOURCE, state)
        await hass.async_block_till_done()
        await clock.advance(every)


async def test_supplies_taking_turns_do_not_hold_the_generators_budget(
    hass, world, clock, live_timers, setup_balancer
):
    """
    Two higher budgets named in turn, faster than the raise delay (x25-2).

    Each restarted the other's wait, so a 20 A generator budget would stay in
    force for as long as Utility and Solar alternated (76 minutes were seen).
    """
    entry = await _setup(hass, setup_balancer, "Generator")
    balancer = balancer_of(hass, entry)

    await _take_turns(hass, clock, "Utility", every=40)
    due = hass.states.get(BUDGET_ENTITY).attributes["raise_due_at"]
    assert hass.states.get(BUDGET_ENTITY).attributes["pending_raise_to"] == 8200
    hass.states.async_set(SOURCE, "Solar")
    await hass.async_block_till_done()
    attributes = hass.states.get(BUDGET_ENTITY).attributes
    assert attributes["pending_raise_to"] == 8000, "the lowest named since it began"
    assert attributes["raise_due_at"] == due, "the wait started again"
    hass.states.async_set(SOURCE, "Utility")
    await hass.async_block_till_done()
    assert hass.states.get(BUDGET_ENTITY).attributes["pending_raise_to"] == 8000
    assert balancer.power_budget == 4400

    await clock.advance(21)
    assert balancer.power_budget == 8000
    assert hass.states.get(BUDGET_ENTITY).attributes["budget_source"] == "Solar"


async def test_the_supply_named_since_follows_after_its_own_wait(
    hass, world, clock, live_timers, setup_balancer
):
    """No event need come for it: it waits for what is left of its delay."""
    entry = await _setup(hass, setup_balancer, "Generator")
    balancer = balancer_of(hass, entry)

    await _take_turns(hass, clock, "Battery", every=20)
    await _take_turns(hass, clock, "Utility", every=41)  # 61 s: the first wait ends
    assert balancer.power_budget == 8000
    await clock.advance(17)  # 58 s of Utility
    assert balancer.power_budget == 8000
    await clock.advance(4)
    assert balancer.power_budget == 8200
    assert hass.states.get(BUDGET_ENTITY).attributes["budget_source"] == "Utility"
    assert hass.states.get(BUDGET_ENTITY).attributes["pending_raise_to"] is None


async def test_nothing_follows_a_supply_the_source_no_longer_names(
    hass, world, clock, live_timers, setup_balancer
):
    entry = await _setup(hass, setup_balancer, "Generator")
    balancer = balancer_of(hass, entry)

    await _take_turns(hass, clock, "Battery", "Utility", every=20)
    hass.states.async_set(SOURCE, "unavailable")
    await hass.async_block_till_done()
    await clock.advance(21)
    assert balancer.power_budget == 8000
    await clock.advance(120)
    assert balancer.power_budget == 8000


async def test_a_lower_budget_still_drops_a_raise_that_took_turns(
    hass, world, clock, live_timers, setup_balancer
):
    entry = await _setup(hass, setup_balancer, "Generator")
    balancer = balancer_of(hass, entry)

    await _take_turns(hass, clock, "Utility", "Solar", "Generator", every=15)
    await clock.advance(200)
    assert balancer.power_budget == 4400


async def test_two_names_for_the_higher_budget_are_one_wait(
    hass, world, clock, live_timers, setup_balancer
):
    """What is waited for is the budget, not the name that carries it."""
    hass.states.async_set(SOURCE, "Generator")
    entry = await setup_balancer(
        budget_source_entity=SOURCE,
        budget_source_map={**SOURCE_MAP, "Grid": 8200},
        budget_raise_delay_seconds=60,
    )
    balancer = balancer_of(hass, entry)
    await _take_turns(hass, clock, "Battery", "Utility", every=20)
    await _take_turns(hass, clock, "Grid", every=21)
    assert balancer.power_budget == 8000
    await clock.advance(20)
    assert balancer.power_budget == 8200
