"""
The settings pages of the supply input meter and the per-supply budget.

A supply with a limit of its own behind an inverter is judged on the current
taken from it. These tests drive the forms as the frontend does: it sends what
each field shows, and leaves out a field that is empty instead of sending an
empty value, so a form that only works with schema defaults fails here.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import voluptuous as vol
from homeassistant.data_entry_flow import FlowResultType, section

from custom_components.power_load_balancer.const import DOMAIN

SOURCE = "sensor.supply_source"
OTHER_SOURCE = "select.other_supply"
HOUSE = "sensor.house_current"
INPUT = "sensor.supply_input_current"
GROUP = "supply_input_meter"
BUDGETS = {"Generator": 20.0, "Battery": 36.0, "Utility": 40.0, "Solar": 36.0}
INPUT_KEYS = {
    "input_check": True,
    "input_meter_states": ["Generator"],
    "input_meter_sensor": INPUT,
    "output_limit_amps": 36.0,
}
INPUT_KEYS_IN_ORDER = (
    "input_check",
    "input_meter_states",
    "input_meter_sensor",
    "output_limit_amps",
)
TRANSLATIONS = (
    Path(__file__).parents[1]
    / "custom_components"
    / "power_load_balancer"
    / "translations"
)
MENU = [
    "edit_main_sensor",
    "budget_states",
    "edit_notifications",
    "battery",
    "appliances",
    "finish",
]
ERRORS = [
    "input_meter_required",
    "input_meter_is_main",
    "input_meter_not_current",
    "input_states_required",
    "input_state_needs_budget",
    "output_limit_required",
    "output_limit_too_low",
]


@pytest.fixture
def house(hass, world):
    """Return a house metered in amps, with a source and an input sensor."""
    amps = {"unit_of_measurement": "A", "device_class": "current"}
    hass.states.async_set(HOUSE, "10", amps)
    hass.states.async_set(INPUT, "5", amps)
    hass.states.async_set(SOURCE, "Utility", {"options": list(BUDGETS)})
    hass.states.async_set(OTHER_SOURCE, "Day", {"options": ["Day", "Night"]})
    return world


async def _entry(setup_balancer, **changes: object):
    return await setup_balancer(
        **{
            "measure_unit": "current",
            "main_power_sensor": HOUSE,
            "power_budget_watt": 40.0,
            "budget_source_entity": SOURCE,
            "budget_source_map": dict(BUDGETS),
            "budget_raise_delay_seconds": 60,
            **changes,
        }
    )


def _values(schema: vol.Schema) -> dict[str, Any]:
    """Return what the frontend holds for a form as it opens."""
    held: dict[str, Any] = {}
    for key, field in schema.schema.items():
        if isinstance(field, section):
            held[str(key)] = _values(field.schema)
            continue
        suggested = (key.description or {}).get("suggested_value")
        if suggested is not None:
            held[str(key)] = suggested
        elif key.default is not vol.UNDEFINED:
            held[str(key)] = key.default()
    return held


def _payload(data: dict[str, Any]) -> dict[str, Any]:
    """Drop what the frontend does not send: empty fields."""
    return {
        key: _payload(value) if isinstance(value, dict) else value
        for key, value in data.items()
        if value is not None and value != ""
    }


async def _submit(manager, result, group: dict | None = None, **changes: object):
    """Submit a form as shown, with what the person changed."""
    data = _values(result["data_schema"])
    data.update(changes)
    if group is not None:
        data[GROUP] = {**data[GROUP], **group}
    return await manager.async_configure(result["flow_id"], _payload(data))


async def _go(hass, flow_id: str, step: str):
    return await hass.config_entries.options.async_configure(
        flow_id, {"next_step_id": step}
    )


async def _open(hass, entry, step: str = "budget_states"):
    result = await hass.config_entries.options.async_init(entry.entry_id)
    return await _go(hass, result["flow_id"], step)


async def _save(hass, result) -> None:
    result = await _go(hass, result["flow_id"], "finish")
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()


def _staged(hass, result) -> dict:
    return hass.config_entries.options._progress[result["flow_id"]]._config_data


def _fields(result) -> list[str]:
    return [str(key) for key in result["data_schema"].schema]


def _group(result) -> dict[str, Any]:
    return _values(result["data_schema"])[GROUP]


def _section(result) -> section:
    return next(
        value
        for key, value in result["data_schema"].schema.items()
        if str(key) == GROUP
    )


def _strings(language: str) -> dict:
    return json.loads((TRANSLATIONS / f"{language}.json").read_text(encoding="utf-8"))


def _keys(node: object, path: str = "") -> set[str]:
    if not isinstance(node, dict):
        return {path}
    return set().union(*(_keys(value, f"{path}.{key}") for key, value in node.items()))


async def test_the_menu_offers_the_budget_page_and_describes_every_entry(
    hass, house, setup_balancer
):
    entry = await _entry(setup_balancer)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["menu_options"] == MENU
    for language in ("en", "it"):
        init = _strings(language)["options"]["step"]["init"]
        assert list(init["menu_options"]) == MENU, language
        assert list(init["menu_option_descriptions"]) == MENU, language
        assert all(init["menu_option_descriptions"].values()), language
        assert "{changes}" in init["description"], language


def test_both_languages_have_the_same_strings() -> None:
    english, italian = _strings("en"), _strings("it")
    for part in ("config", "options"):
        assert _keys(english[part]) == _keys(italian[part]), part
        for strings in (english, italian):
            assert set(ERRORS) <= set(strings[part]["error"]), part
            group = strings[part]["step"]["budget_states"]["sections"][GROUP]
            assert list(group["data"]) == list(INPUT_KEYS_IN_ORDER), part
            assert list(group["data_description"]) == list(INPUT_KEYS_IN_ORDER), part


async def test_saving_main_settings_keeps_the_variable_budget_and_input_meter(
    hass, house, setup_balancer
):
    """The options form has no budget mode; its absence must not mean Fixed."""
    entry = await _entry(setup_balancer, **INPUT_KEYS)
    result = await _open(hass, entry, "edit_main_sensor")
    assert "budget_mode" not in _fields(result)
    result = await _submit(
        hass.config_entries.options, result, cooldown_seconds=30, power_budget_watt=38
    )
    assert result["type"] is FlowResultType.MENU
    await _save(hass, result)

    assert entry.data["cooldown_seconds"] == 30
    assert entry.data["budget_source_entity"] == SOURCE
    assert entry.data["budget_source_map"] == BUDGETS
    assert entry.data["budget_raise_delay_seconds"] == 60
    assert {key: entry.data[key] for key in INPUT_KEYS} == INPUT_KEYS


async def test_the_page_round_trips_the_input_meter(hass, house, setup_balancer):
    entry = await _entry(setup_balancer)
    result = await _open(hass, entry)
    assert _fields(result)[-1] == GROUP
    assert [str(key) for key in _section(result).schema.schema] == list(
        INPUT_KEYS_IN_ORDER
    )
    assert _section(result).options == {"collapsed": True}

    result = await _submit(hass.config_entries.options, result, group=INPUT_KEYS)
    assert result["type"] is FlowResultType.MENU, result.get("errors")
    await _save(hass, result)
    assert {key: entry.data[key] for key in INPUT_KEYS} == INPUT_KEYS
    assert GROUP not in entry.data
    assert entry.data["budget_source_map"] == BUDGETS

    result = await _open(hass, entry)
    assert _group(result) == INPUT_KEYS
    assert _section(result).options == {"collapsed": False}


async def test_cleared_fields_are_removed(hass, house, setup_balancer):
    """A cleared field is a missing key, which must not bring the old value back."""
    entry = await _entry(setup_balancer, **INPUT_KEYS)
    result = await _open(hass, entry)
    result = await _submit(
        hass.config_entries.options,
        result,
        group={
            "input_check": False,
            "input_meter_sensor": None,
            "output_limit_amps": None,
            "input_meter_states": [],
        },
    )
    assert result["type"] is FlowResultType.MENU, result.get("errors")
    await _save(hass, result)

    assert entry.data["input_check"] is False
    for key in ("input_meter_sensor", "output_limit_amps", "input_meter_states"):
        assert key not in entry.data


@pytest.mark.parametrize(
    "case",
    [
        ("input_meter_required", {"input_meter_sensor": None}, {}),
        ("input_meter_is_main", {"input_meter_sensor": HOUSE}, {}),
        ("input_meter_not_current", {"input_meter_sensor": "sensor.supply_power"}, {}),
        ("input_states_required", {"input_meter_states": []}, {}),
        ("input_state_needs_budget", {}, {"Generator": None}),
        ("output_limit_required", {"output_limit_amps": None}, {}),
        ("output_limit_too_low", {"output_limit_amps": 20.0}, {}),
    ],
    ids=ERRORS,
)
async def test_an_incomplete_input_meter_is_refused(hass, house, setup_balancer, case):
    error, group, budgets = case
    hass.states.async_set("sensor.supply_power", "900", {"unit_of_measurement": "W"})
    entry = await _entry(setup_balancer)
    result = await _open(hass, entry)
    typed = {**INPUT_KEYS, **group}
    result = await _submit(
        hass.config_entries.options, result, group=typed, Utility=39.0, **budgets
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": error}
    assert "input_check" not in _staged(hass, result), "a refused page was stored"
    assert _staged(hass, result)["budget_source_map"] == BUDGETS
    assert _values(result["data_schema"])["Utility"] == 39.0
    shown = _group(result)
    for key, value in typed.items():
        assert shown.get(key, None if value is None else []) == value, key


async def test_with_the_check_off_nothing_is_validated(hass, house, setup_balancer):
    """Half-filled values are kept for when it is switched on."""
    entry = await _entry(setup_balancer)
    result = await _open(hass, entry)
    result = await _submit(
        hass.config_entries.options,
        result,
        group={
            "input_meter_sensor": HOUSE,
            "output_limit_amps": 1.0,
            "input_meter_states": ["Generator"],
        },
    )
    assert result["type"] is FlowResultType.MENU, result.get("errors")
    await _save(hass, result)
    assert entry.data["input_check"] is False
    assert entry.data["input_meter_sensor"] == HOUSE
    assert entry.data["output_limit_amps"] == 1.0
    assert entry.data["input_meter_states"] == ["Generator"]


async def test_only_supplies_with_a_budget_are_stored(hass, house, setup_balancer):
    entry = await _entry(setup_balancer)
    result = await _open(hass, entry)
    result = await _submit(
        hass.config_entries.options,
        result,
        group={"input_meter_states": ["Generator", "Solar"]},
        Solar=None,
    )
    assert _staged(hass, result)["input_meter_states"] == ["Generator"]
    hass.config_entries.options.async_abort(result["flow_id"])


async def test_an_empty_supply_entity_makes_the_budget_fixed(
    hass, house, setup_balancer
):
    entry = await _entry(setup_balancer, **INPUT_KEYS)
    result = await _open(hass, entry)
    result = await _submit(
        hass.config_entries.options,
        result,
        budget_source_entity=None,
        budget_raise_delay_seconds=5,
    )
    assert result["type"] is FlowResultType.MENU, result.get("errors")
    assert result["step_id"] == "init"
    await _save(hass, result)

    assert "budget_source_entity" not in entry.data
    assert entry.data["budget_source_map"] == BUDGETS
    assert entry.data["budget_raise_delay_seconds"] == 60
    assert {key: entry.data[key] for key in INPUT_KEYS} == INPUT_KEYS


async def test_first_setup_still_needs_a_supply_entity(hass, house):
    manager = hass.config_entries.flow
    result = await manager.async_init(DOMAIN, context={"source": "user"})
    form = {
        "measure_unit": "current",
        "main_power_sensor": HOUSE,
        "budget_mode": "source",
        "power_budget_watt": 40.0,
    }
    """
    A new entry starts in watts, so picking Current shows the main settings
    again before moving on.
    """
    result = await manager.async_configure(result["flow_id"], form)
    result = await manager.async_configure(result["flow_id"], form)
    assert result["step_id"] == "budget_states"
    result = await _submit(manager, result)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"budget_source_entity": "source_entity_required"}


async def test_a_different_supply_entity_drops_the_judged_supplies(
    hass, house, setup_balancer
):
    entry = await _entry(setup_balancer, **INPUT_KEYS)
    result = await _open(hass, entry)
    result = await _submit(
        hass.config_entries.options, result, budget_source_entity=OTHER_SOURCE
    )
    assert result["step_id"] == "budget_states"
    staged = _staged(hass, result)
    assert "input_meter_states" not in staged
    shown = _group(result)
    assert "input_meter_states" not in shown or shown["input_meter_states"] == []
    assert shown["input_meter_sensor"] == INPUT
    assert shown["output_limit_amps"] == 36.0
    hass.config_entries.options.async_abort(result["flow_id"])


@pytest.mark.parametrize(
    "changes",
    [
        {"measure_unit": "power", "main_power_sensor": "sensor.house_power"},
        {"budget_source_entity": None, "budget_source_map": {}},
    ],
    ids=["power mode", "no supply entity"],
)
async def test_the_group_needs_amps_and_a_supply_entity(
    hass, house, setup_balancer, changes
):
    hass.states.async_set("sensor.house_power", "900", {"unit_of_measurement": "W"})
    entry = await _entry(setup_balancer, **changes)
    result = await _open(hass, entry)
    assert result["step_id"] == "budget_states"
    assert GROUP not in _fields(result)
    hass.config_entries.options.async_abort(result["flow_id"])


async def test_adding_a_state_keeps_what_was_typed_in_the_group(
    hass, house, setup_balancer
):
    entry = await _entry(setup_balancer)
    result = await _open(hass, entry)
    result = await _submit(
        hass.config_entries.options, result, group=INPUT_KEYS, add_states=["Island"]
    )
    assert result["step_id"] == "budget_states"
    assert "Island" in _fields(result)
    assert _group(result) == INPUT_KEYS
    assert _section(result).options == {"collapsed": False}
    hass.config_entries.options.async_abort(result["flow_id"])


async def test_the_menu_names_the_pages_not_saved_yet(hass, house, setup_balancer):
    """A page submitted untouched is no change, though it writes its defaults."""
    entry = await _entry(setup_balancer)
    manager = hass.config_entries.options
    result = await manager.async_init(entry.entry_id)
    flow_id = result["flow_id"]
    assert result["description_placeholders"]["changes"] == "Nothing changed yet."

    for step in ("edit_main_sensor", "budget_states", "edit_notifications", "battery"):
        result = await _submit(manager, await _go(hass, flow_id, step))
        assert result["type"] is FlowResultType.MENU, (step, result.get("errors"))
        assert (
            result["description_placeholders"]["changes"] == "Nothing changed yet."
        ), step

    result = await _submit(
        manager, await _go(hass, flow_id, "budget_states"), Generator=18.0
    )
    assert result["description_placeholders"]["changes"] == (
        "Changed, not saved yet: Budget per supply."
    )

    result = await _submit(
        manager, await _go(hass, flow_id, "edit_main_sensor"), cooldown_seconds=30
    )
    result = await _submit(
        manager,
        await _go(hass, flow_id, "battery"),
        battery_protection=True,
        battery_entity="sensor.battery_level",
    )
    result = await _submit(
        manager,
        await _go(hass, flow_id, "edit_notifications"),
        notify_channel_shed="persistent",
        notify_channel_restore="persistent",
        notify_channel_budget="none",
        notify_channel_problem="none",
    )
    table = await _go(hass, flow_id, "appliances")
    table = await _submit(manager, table, **{"Upstairs Tank": 5})
    result = await _submit(manager, table)
    assert result["description_placeholders"]["changes"] == (
        "Changed, not saved yet: Main settings, Budget per supply, Notifications, "
        "Battery protection, Appliances and shed order."
    )
    manager.async_abort(flow_id)


def _line(result) -> str:
    return result["description_placeholders"]["changes"]


def _warning(reason: str) -> str:
    return (
        " The supply input meter is switched on but will not be used as set: "
        f"{reason}. Open Budget per supply."
    )


async def test_a_page_without_the_group_keeps_the_stored_keys(
    hass, house, setup_balancer
):
    """In power mode the group is not shown, which must not read as cleared."""
    hass.states.async_set("sensor.house_power", "900", {"unit_of_measurement": "W"})
    entry = await _entry(
        setup_balancer,
        measure_unit="power",
        main_power_sensor="sensor.house_power",
        **INPUT_KEYS,
    )
    result = await _open(hass, entry)
    assert GROUP not in _fields(result)
    result = await _submit(hass.config_entries.options, result)
    assert result["type"] is FlowResultType.MENU, result.get("errors")
    await _save(hass, result)
    assert {key: entry.data.get(key) for key in INPUT_KEYS} == INPUT_KEYS


async def test_the_output_limit_is_checked_against_every_chosen_supply(
    hass, house, setup_balancer
):
    """A limit above the smallest budget only is still too low."""
    entry = await _entry(setup_balancer)
    result = await _open(hass, entry)
    result = await _submit(
        hass.config_entries.options,
        result,
        group={
            **INPUT_KEYS,
            "input_meter_states": ["Generator", "Battery"],
            "output_limit_amps": 30.0,
        },
    )
    assert result.get("errors") == {"base": "output_limit_too_low"}
    hass.config_entries.options.async_abort(result["flow_id"])


async def test_a_change_in_the_group_alone_names_the_page(hass, house, setup_balancer):
    entry = await _entry(setup_balancer)
    result = await _open(hass, entry)
    result = await _submit(hass.config_entries.options, result, group=INPUT_KEYS)
    assert _line(result) == "Changed, not saved yet: Budget per supply."
    hass.config_entries.options.async_abort(result["flow_id"])


async def test_a_new_supply_entity_forgets_the_choice_for_a_shared_state_name(
    hass, house, setup_balancer
):
    """The same name on another entity is another supply."""
    hass.states.async_set(OTHER_SOURCE, "Day", {"options": ["Day", "Generator"]})
    entry = await _entry(setup_balancer, **INPUT_KEYS)
    result = await _open(hass, entry)
    result = await _submit(
        hass.config_entries.options,
        result,
        group=INPUT_KEYS,
        budget_source_entity=OTHER_SOURCE,
    )
    assert "Generator" in _fields(result)
    assert not _group(result).get("input_meter_states")
    hass.config_entries.options.async_abort(result["flow_id"])


async def test_an_input_sensor_without_a_state_yet_is_accepted(
    hass, house, setup_balancer
):
    """It may simply not be up yet, so its unit cannot be held against it."""
    entry = await _entry(setup_balancer)
    result = await _open(hass, entry)
    result = await _submit(
        hass.config_entries.options,
        result,
        group={**INPUT_KEYS, "input_meter_sensor": "sensor.not_up_yet"},
    )
    assert result["type"] is FlowResultType.MENU, result.get("errors")
    hass.config_entries.options.async_abort(result["flow_id"])


@pytest.mark.parametrize("source", [SOURCE, None], ids=["had a source", "fixed"])
async def test_emptying_the_entity_does_not_lead_to_the_battery_page(
    hass, house, setup_balancer, source
):
    """With no source there are no states to choose a supply among."""
    hass.states.async_set("sensor.battery_level", "80", {"device_class": "battery"})
    entry = await _entry(
        setup_balancer,
        budget_source_entity=source,
        battery_protection=True,
        battery_entity="sensor.battery_level",
    )
    manager = hass.config_entries.options
    result = await _open(hass, entry)
    result = await _submit(manager, result, budget_source_entity=OTHER_SOURCE)
    assert result["step_id"] == "budget_states"
    result = await _submit(manager, result, budget_source_entity=None)
    assert result["step_id"] == "init"
    manager.async_abort(result["flow_id"])


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"input_meter_sensor": None}, "no input current sensor is chosen"),
        ({"input_meter_sensor": HOUSE}, "its sensor is the main meter"),
        (
            {"input_meter_sensor": "sensor.supply_power"},
            "its sensor does not measure current",
        ),
        ({"input_meter_states": []}, "no supply is chosen"),
        ({"input_meter_states": ["Island"]}, "a chosen supply has no budget"),
        ({"output_limit_amps": None}, "no inverter output limit is set"),
        (
            {"output_limit_amps": 20.0},
            "the output limit is not above a chosen supply's budget",
        ),
    ],
    ids=ERRORS,
)
async def test_the_menu_warns_of_an_unusable_input_meter(
    hass, house, setup_balancer, changes, reason
):
    hass.states.async_set("sensor.supply_power", "900", {"unit_of_measurement": "W"})
    entry = await _entry(setup_balancer, **{**INPUT_KEYS, **changes})
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert _line(result) == "Nothing changed yet." + _warning(reason)
    hass.config_entries.options.async_abort(result["flow_id"])


async def test_picking_the_input_sensor_as_main_meter_is_warned_of(
    hass, house, setup_balancer
):
    """Main settings can break the setup; the page stays savable."""
    entry = await _entry(setup_balancer, **INPUT_KEYS)
    result = await _open(hass, entry, "edit_main_sensor")
    result = await _submit(hass.config_entries.options, result, main_power_sensor=INPUT)
    assert _line(result) == "Changed, not saved yet: Main settings." + _warning(
        "its sensor is the main meter"
    )
    await _save(hass, result)
    assert entry.data["main_power_sensor"] == INPUT


async def test_a_budget_blanked_in_power_mode_is_warned_of_back_in_amps(
    hass, house, setup_balancer
):
    """The group is hidden in power mode, so the page cannot refuse it there."""
    hass.states.async_set("sensor.house_power", "900", {"unit_of_measurement": "W"})
    entry = await _entry(setup_balancer, **INPUT_KEYS)
    manager = hass.config_entries.options

    async def switch(flow_id: str, unit: str, sensor: str):
        """Change unit; the first submit only shows the form again."""
        result = await _go(hass, flow_id, "edit_main_sensor")
        result = await _submit(
            manager, result, measure_unit=unit, main_power_sensor=sensor
        )
        return await _submit(manager, result)

    result = await manager.async_init(entry.entry_id)
    flow_id = result["flow_id"]
    result = await switch(flow_id, "power", "sensor.house_power")
    assert "supply input meter" not in _line(result)
    result = await _submit(
        manager, await _go(hass, flow_id, "budget_states"), Generator=None
    )
    assert "supply input meter" not in _line(result)
    result = await switch(flow_id, "current", HOUSE)
    assert _line(result).endswith(_warning("a chosen supply has no budget"))
    manager.async_abort(flow_id)


@pytest.mark.parametrize(
    "changes",
    [
        {"input_check": False, "input_meter_sensor": HOUSE},
        {"measure_unit": "power", "input_meter_sensor": HOUSE},
        {"budget_source_entity": None, "input_meter_sensor": HOUSE},
        {},
    ],
    ids=["check off", "power mode", "no supply entity", "setup is fine"],
)
async def test_the_menu_does_not_warn_without_cause(
    hass, house, setup_balancer, changes
):
    entry = await _entry(setup_balancer, **{**INPUT_KEYS, **changes})
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert _line(result) == "Nothing changed yet."
    hass.config_entries.options.async_abort(result["flow_id"])


async def _wrong_entity(hass, setup_balancer):
    """Pick another supply entity by mistake, on a setup that uses the old one."""
    hass.states.async_set("sensor.battery_level", "80", {"device_class": "battery"})
    entry = await _entry(
        setup_balancer,
        battery_protection=True,
        battery_entity="sensor.battery_level",
        battery_supply_states=["Utility"],
        **INPUT_KEYS,
    )
    result = await _open(hass, entry)
    result = await _submit(
        hass.config_entries.options, result, budget_source_entity=OTHER_SOURCE
    )
    staged = _staged(hass, result)
    assert staged["budget_source_map"] == {}
    assert "battery_supply_states" not in staged
    assert "input_meter_states" not in staged
    return entry, result


def _assert_old_source_settings(data) -> None:
    assert data["budget_source_map"] == BUDGETS
    assert data["battery_supply_states"] == ["Utility"]
    assert data["input_meter_states"] == ["Generator"]


@pytest.mark.parametrize("twice", [False, True], ids=["one wrong", "two wrong"])
async def test_a_wrong_entity_then_cleared_keeps_the_old_settings(
    hass, house, setup_balancer, twice
):
    """Only the source goes, however many were tried before emptying it."""
    hass.states.async_set("input_select.third", "On", {"options": ["On", "Off"]})
    entry, result = await _wrong_entity(hass, setup_balancer)
    manager = hass.config_entries.options
    if twice:
        result = await _submit(
            manager, result, budget_source_entity="input_select.third"
        )
    result = await _submit(manager, result, budget_source_entity=None)
    assert result["step_id"] == "init"
    await _save(hass, result)
    assert "budget_source_entity" not in entry.data
    _assert_old_source_settings(entry.data)


async def test_a_wrong_entity_then_the_old_one_brings_the_settings_back(
    hass, house, setup_balancer
):
    entry, result = await _wrong_entity(hass, setup_balancer)
    manager = hass.config_entries.options
    result = await _submit(manager, result, budget_source_entity=SOURCE)
    assert result["step_id"] == "budget_states"
    shown = _values(result["data_schema"])
    assert {name: shown.get(name) for name in BUDGETS} == BUDGETS
    assert shown[GROUP] == INPUT_KEYS
    _assert_old_source_settings(_staged(hass, result))

    result = await _submit(manager, result)
    assert result["step_id"] == "init", "the supplies need no choosing again"
    await _save(hass, result)
    assert entry.data["budget_source_entity"] == SOURCE
    _assert_old_source_settings(entry.data)


async def test_an_accepted_new_entity_is_not_reverted_by_clearing_it(
    hass, house, setup_balancer
):
    entry, result = await _wrong_entity(hass, setup_balancer)
    manager = hass.config_entries.options
    result = await _submit(manager, result, group={"input_check": False}, Day=30.0)
    assert result["step_id"] == "battery", result.get("errors")
    result = await _submit(manager, result)
    result = await _submit(
        manager,
        await _go(hass, result["flow_id"], "budget_states"),
        budget_source_entity=None,
    )
    await _save(hass, result)
    assert entry.data["budget_source_map"] == {"Day": 30.0}
    assert not entry.data.get("battery_supply_states")
    assert "input_meter_states" not in entry.data


async def test_settings_put_back_once_are_not_put_back_again(
    hass, house, setup_balancer
):
    """Budgets converted since the undo must not return in the old unit."""
    hass.states.async_set("sensor.house_power", "900", {"unit_of_measurement": "W"})
    _, result = await _wrong_entity(hass, setup_balancer)
    manager = hass.config_entries.options
    result = await _submit(manager, result, budget_source_entity=None)
    result = await _go(hass, result["flow_id"], "edit_main_sensor")
    result = await _submit(
        manager,
        result,
        measure_unit="power",
        main_power_sensor="sensor.house_power",
    )
    result = await _submit(manager, result)
    converted = dict(_staged(hass, result)["budget_source_map"])
    assert converted != BUDGETS
    result = await _go(hass, result["flow_id"], "budget_states")
    result = await _submit(manager, result, budget_source_entity=SOURCE)
    assert _staged(hass, result)["budget_source_map"] == converted
    manager.async_abort(result["flow_id"])


async def _protected(setup_balancer, **changes: object):
    """Set up a balancer whose source has both battery and judged supplies."""
    return await _entry(
        setup_balancer,
        **{
            "battery_protection": True,
            "battery_entity": "sensor.battery_level",
            "battery_supply_states": ["Utility"],
            **INPUT_KEYS,
            **changes,
        },
    )


async def _pick(hass, result, source: str | None, **changes: object):
    """Pick a supply entity, or empty it, opening the page first from the menu."""
    if result["step_id"] == "init":
        result = await _go(hass, result["flow_id"], "budget_states")
    return await _submit(
        hass.config_entries.options,
        result,
        budget_source_entity=source,
        **changes,
    )


async def _fixed(hass, result):
    """Empty the supply entity, which chooses a fixed budget."""
    result = await _pick(hass, result, None)
    assert result["step_id"] == "init", result.get("errors")
    return result


def _assert_back_on_the_old_source(hass, result) -> None:
    """Check that the form shown after the pick carries what the source had."""
    assert result["step_id"] == "budget_states"
    shown = _values(result["data_schema"])
    assert {name: shown.get(name) for name in BUDGETS} == BUDGETS
    assert shown[GROUP] == INPUT_KEYS
    _assert_old_source_settings(_staged(hass, result))


async def _accept_and_save(hass, entry, result) -> None:
    """Submit the budgets as shown, with no battery page in the way, and save."""
    result = await _submit(hass.config_entries.options, result)
    assert result["step_id"] == "init", "the supplies need no choosing again"
    await _save(hass, result)
    assert entry.data["budget_source_entity"] == SOURCE
    _assert_old_source_settings(entry.data)


@pytest.mark.parametrize("times", [1, 2], ids=["fixed once", "fixed twice"])
async def test_the_same_entity_after_fixed_finds_its_settings(
    hass, house, setup_balancer, times
):
    """
    Fixed leaves the settings in place, so their own source finds them again.

    Submitting the page empty a second time must not forget which source
    that was.
    """
    hass.states.async_set("sensor.battery_level", "80", {"device_class": "battery"})
    entry = await _protected(setup_balancer)
    result = await _open(hass, entry)
    for _ in range(times):
        result = await _fixed(hass, result)
    result = await _pick(hass, result, SOURCE)
    _assert_back_on_the_old_source(hass, result)
    await _accept_and_save(hass, entry, result)


async def test_another_entity_after_fixed_drops_both_lists(hass, house, setup_balancer):
    """The kept settings are the old source's: another one starts without them."""
    hass.states.async_set("sensor.battery_level", "80", {"device_class": "battery"})
    entry = await _protected(setup_balancer)
    manager = hass.config_entries.options
    result = await _fixed(hass, await _open(hass, entry))
    result = await _pick(hass, result, OTHER_SOURCE)
    assert result["step_id"] == "budget_states"
    staged = _staged(hass, result)
    assert "battery_supply_states" not in staged
    assert "input_meter_states" not in staged
    assert not _group(result).get("input_meter_states")

    result = await _submit(manager, result, group={"input_check": False}, Day=30.0)
    assert result["step_id"] == "battery", result.get("errors")
    manager.async_abort(result["flow_id"])


async def test_a_wrong_entity_then_fixed_then_the_old_one(hass, house, setup_balancer):
    """The kept settings belong to the first source, not to the one tried."""
    entry, result = await _wrong_entity(hass, setup_balancer)
    result = await _fixed(hass, result)
    result = await _pick(hass, result, SOURCE)
    _assert_back_on_the_old_source(hass, result)
    await _accept_and_save(hass, entry, result)


@pytest.mark.parametrize("then", [None, SOURCE], ids=["fixed again", "old entity"])
async def test_an_entity_tried_after_fixed_costs_nothing(
    hass, house, setup_balancer, then
):
    """A source with no accepted budgets is a try, after Fixed as before it."""
    hass.states.async_set("sensor.battery_level", "80", {"device_class": "battery"})
    entry = await _protected(setup_balancer)
    result = await _fixed(hass, await _open(hass, entry))
    result = await _pick(hass, result, OTHER_SOURCE)
    assert "battery_supply_states" not in _staged(hass, result)

    if then is None:
        result = await _fixed(hass, result)
        await _save(hass, result)
        assert "budget_source_entity" not in entry.data
        _assert_old_source_settings(entry.data)
    else:
        result = await _pick(hass, result, then)
        _assert_back_on_the_old_source(hass, result)
        await _accept_and_save(hass, entry, result)


async def test_an_entry_saved_as_fixed_keeps_its_lists_through_a_try(
    hass, house, setup_balancer
):
    """No source was seen to go, yet emptying the field again must cost nothing."""
    hass.states.async_set("sensor.battery_level", "80", {"device_class": "battery"})
    entry = await _protected(setup_balancer, budget_source_entity=None)
    result = await _pick(hass, await _open(hass, entry), OTHER_SOURCE)
    assert "battery_supply_states" not in _staged(hass, result)
    result = await _fixed(hass, result)
    await _save(hass, result)
    assert "budget_source_entity" not in entry.data
    _assert_old_source_settings(entry.data)


async def test_an_entity_accepted_after_fixed_is_not_reverted_by_fixed(
    hass, house, setup_balancer
):
    """
    Accepted budgets end the undo, also when the way there led through Fixed.

    The kept budgets of the old states are still on the new source's form
    after Fixed, so they are emptied here to tell the two maps apart.
    """
    hass.states.async_set("sensor.battery_level", "80", {"device_class": "battery"})
    entry = await _protected(setup_balancer)
    manager = hass.config_entries.options
    result = await _fixed(hass, await _open(hass, entry))
    result = await _pick(hass, result, OTHER_SOURCE)
    result = await _submit(
        manager,
        result,
        group={"input_check": False},
        Day=30.0,
        **dict.fromkeys(BUDGETS),
    )
    assert result["step_id"] == "battery", result.get("errors")
    result = await _submit(manager, result)
    result = await _fixed(hass, result)
    await _save(hass, result)
    assert entry.data["budget_source_map"] == {"Day": 30.0}
    assert not entry.data.get("battery_supply_states")
    assert "input_meter_states" not in entry.data


@pytest.mark.parametrize(
    "case",
    [
        ("unavailable", {}, None),
        ("unknown", {}, None),
        ("unavailable", {"unit_of_measurement": "W"}, "input_meter_not_current"),
        ("unknown", {"unit_of_measurement": "W"}, "input_meter_not_current"),
        ("5", {}, "input_meter_not_current"),
        ("5", {"unit_of_measurement": "A"}, None),
    ],
    ids=[
        "unavailable, no unit",
        "unknown, no unit",
        "unavailable, in W",
        "unknown, in W",
        "reading, no unit",
        "reading in A",
    ],
)
async def test_a_sensor_that_is_down_is_judged_only_by_a_unit_it_shows(
    hass, house, setup_balancer, case
):
    """
    The page and the menu's warning agree on what cannot be a current sensor.

    Without a unit a sensor that is down cannot be judged yet; one that shows
    a wrong unit, or reads normally with none, does not measure current.
    """
    state, attributes, error = case
    hass.states.async_set(INPUT, state, attributes)
    manager = hass.config_entries.options

    entry = await _entry(setup_balancer, **INPUT_KEYS)
    result = await manager.async_init(entry.entry_id)
    warning = _warning("its sensor does not measure current") if error else ""
    assert _line(result) == "Nothing changed yet." + warning

    result = await _go(hass, result["flow_id"], "budget_states")
    result = await _submit(manager, result)
    if error:
        assert result["type"] is FlowResultType.FORM
        assert result["errors"] == {"base": error}
    else:
        assert result["type"] is FlowResultType.MENU, result.get("errors")
    manager.async_abort(result["flow_id"])
