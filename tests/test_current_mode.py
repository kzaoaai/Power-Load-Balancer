"""
Measuring in amps.

The balancing code works in engine units (amps x 230 in current mode), so at
230 V every scenario written for power mode must decide exactly the same in
current mode. The first test re-runs existing scenarios that way: the meter
reports amps, the budgets are divided by 230, the voltage sensor reads 230 V.
The rest cover what only current mode has: the voltage, the load types, the
appliance's own current sensor, the rated current, the unit switch.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from homeassistant.data_entry_flow import FlowResultType

from custom_components.power_load_balancer.const import DOMAIN
from custom_components.power_load_balancer.units import UnitModel
from tests import conftest, test_no_looping, test_restore_policy, test_restore_spacing
from tests.conftest import (
    ARM_LEVEL,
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
    from collections.abc import Callable

VOLTAGE = "sensor.inverter_output_voltage"
UPSTAIRS_CURRENT = "sensor.upstairs_tank_current"


async def _feed_amps(hass, value: float, *, sensor: str = MAIN_SENSOR) -> None:
    """Publish a reading given in watts as the amps it is at 230 V."""
    hass.states.async_set(
        sensor,
        str(value / 230),
        {"unit_of_measurement": "A", "device_class": "current"},
    )
    await hass.async_block_till_done()


@pytest.fixture
def current_mode(hass, setup_balancer, monkeypatch) -> Callable:
    """Set up an entry measuring in amps with the voltage at 230 V."""
    monkeypatch.setattr(conftest, "feed", _feed_amps)

    async def _setup(**overrides: Any):
        hass.states.async_set(VOLTAGE, "230", {"unit_of_measurement": "V"})
        meter = hass.states.get(MAIN_SENSOR)
        if meter is not None and meter.attributes.get("unit_of_measurement") != "A":
            await _feed_amps(hass, float(meter.state))
        overrides.setdefault("power_budget_watt", BUDGET)
        overrides["power_budget_watt"] = overrides["power_budget_watt"] / 230
        if "budget_source_map" in overrides:
            overrides["budget_source_map"] = {
                state: value / 230
                for state, value in overrides["budget_source_map"].items()
            }
        return await setup_balancer(
            measure_unit="current", voltage_sensor=VOLTAGE, **overrides
        )

    return _setup


EQUIVALENT = [
    test_no_looping.test_restore_does_not_immediately_re_shed,
    test_no_looping.test_full_cycle_settles_without_chatter,
    test_no_looping.test_repeated_episodes_do_not_shed_more_than_the_ladder,
    test_no_looping.test_load_straddling_the_arm_level_does_not_shed,
    test_no_looping.test_single_spike_does_not_shed,
    test_no_looping.test_single_sample_over_the_hard_budget_sheds_at_once,
    test_restore_spacing.test_restores_are_spaced_out,
    test_restore_spacing.test_a_released_tank_not_yet_heating_keeps_its_headroom,
    test_restore_spacing.test_a_restored_tank_seen_drawing_ends_its_hold,
    test_restore_policy.test_the_most_important_appliance_comes_back_first,
    test_restore_policy.test_a_restore_keeps_a_margin_below_the_ceiling,
]


@pytest.mark.parametrize("scenario", EQUIVALENT, ids=lambda f: f.__name__)
async def test_current_mode_at_230_v_decides_as_power_mode(  # noqa: PLR0913, PLR0917
    scenario, hass, world, clock, current_mode, register_shed_platform, monkeypatch
):
    """An existing power-mode scenario passes unchanged in current mode."""
    if "feed" in scenario.__globals__:
        monkeypatch.setitem(scenario.__globals__, "feed", _feed_amps)
    kwargs = {
        "hass": hass,
        "world": world,
        "clock": clock,
        "setup_balancer": current_mode,
        "register_shed_platform": register_shed_platform,
    }
    names = scenario.__code__.co_varnames[: scenario.__code__.co_argcount]
    await scenario(**{name: kwargs[name] for name in names})


def test_a_voltage_reading_is_kept_only_when_believable() -> None:
    """0 V, NaN, mV-sized and unavailable readings keep the last good one."""
    units = UnitModel(current_mode=True, fallback_voltage=225)
    assert units.voltage == 225
    assert not units.has_voltage_reading
    assert units.update_voltage("212.4")
    for bad in ("0", "nan", "inf", "5000", "unavailable", None, "99.9", "300.1"):
        assert not units.update_voltage(bad), bad
    assert units.voltage == pytest.approx(212.4)
    assert UnitModel(current_mode=True, fallback_voltage=0).voltage == 230


def test_load_types_turn_watts_into_amps_at_the_voltage() -> None:
    """A heater draws less current in a sag, a constant-power load more."""
    units = UnitModel(current_mode=True)
    units.update_voltage(187)
    resistive = units.reference(2000, "resistive") / 230
    constant = units.reference(2000, "constant_power") / 230
    assert resistive == pytest.approx(2000 / 230 * 187 / 230)
    assert round(resistive, 1) == 7.1
    assert constant == pytest.approx(2000 / 187)
    assert units.live(1500) / 230 == pytest.approx(1500 / 187)
    assert units.live(1500, amps=9.4) / 230 == pytest.approx(9.4)
    assert units.live(1500, amps=0.0) / 230 == pytest.approx(1500 / 187)
    assert units.live(1500, amps=0.1) / 230 == pytest.approx(1500 / 187)
    assert units.rated(8) == 8 * 230
    assert units.learn(1000, "resistive") == pytest.approx(1000 * (230 / 187) ** 2)
    assert units.learn(1000, "constant_power") == 1000
    assert units.fmt(38 * 230) == "38.0 A"
    power = UnitModel()
    assert power.reference(2000, "constant_power") == 2000
    assert power.live(1500, amps=9.4) == 1500
    assert power.fmt(8740.4) == "8740 W"


async def test_the_meter_and_budget_run_in_amps(hass, current_mode) -> None:
    """A 30 A reading against a 38 A budget; mA is scaled; diagnostics say A."""
    entry = await current_mode(power_budget_watt=38 * 230)
    balancer = balancer_of(hass, entry)
    hass.states.async_set(MAIN_SENSOR, "30", {"unit_of_measurement": "A"})
    await hass.async_block_till_done()
    assert balancer.get_total_house_power() == pytest.approx(30 * 230)
    assert balancer.power_budget == pytest.approx(38 * 230)
    hass.states.async_set(MAIN_SENSOR, "31500", {"unit_of_measurement": "mA"})
    await hass.async_block_till_done()
    assert balancer.get_total_house_power() == pytest.approx(31.5 * 230)
    units = balancer.get_diagnostics_snapshot()["units"]
    assert units["unit"] == "A"
    assert units["power_budget"] == "38.0 A"
    number = hass.states.get("number.power_load_balancer_power_budget")
    assert number.attributes["unit_of_measurement"] == "A"
    assert float(number.state) == 38.0


async def test_an_appliance_sizes_by_its_load_type_in_a_sag(hass, current_mode):
    """At 187 V a 2050 W resistive tank reserves less than one counted in W."""
    tank = {**ladder(upstairs_nameplate=TANK_VA)[0], "load_type": "resistive"}
    entry = await current_mode(power_sensors=[tank, *ladder()[1:]])
    balancer = balancer_of(hass, entry)
    hass.states.async_set(VOLTAGE, "187", {"unit_of_measurement": "V"})
    await hass.async_block_till_done()
    assert balancer.reference_size(UPSTAIRS) / 230 == pytest.approx(
        TANK_VA / 230 * 187 / 230
    )

    hass.states.async_set(VOLTAGE, "0", {"unit_of_measurement": "V"})
    await hass.async_block_till_done()
    assert balancer.units.voltage == 187, "an outage reading replaced the voltage"


async def test_a_rated_current_is_the_size_at_any_voltage(hass, current_mode):
    """An AC sized from its label reserves its rated amps."""
    ac = {**ladder()[0], "power_draw_mode": "rated", "rated_current": 8.0}
    entry = await current_mode(power_sensors=[ac, *ladder()[1:]])
    balancer = balancer_of(hass, entry)
    hass.states.async_set(VOLTAGE, "190", {"unit_of_measurement": "V"})
    await hass.async_block_till_done()
    assert balancer.reference_size(UPSTAIRS) == pytest.approx(8.0 * 230)


async def test_a_running_appliance_reads_its_own_current_sensor(hass, current_mode):
    """With a current sensor, its reading is the draw; without, watts / volts."""
    tank = {**ladder()[0], "current_sensor": UPSTAIRS_CURRENT}
    entry = await current_mode(power_sensors=[tank, *ladder()[1:]])
    balancer = balancer_of(hass, entry)
    monitor = balancer._power_monitor
    hass.states.async_set(VOLTAGE, "200", {"unit_of_measurement": "V"})
    hass.states.async_set(UPSTAIRS_CURRENT, "9.5", {"unit_of_measurement": "A"})
    hass.states.async_set(UPSTAIRS_POWER, "1900", {"unit_of_measurement": "W"})
    await hass.async_block_till_done()
    assert monitor.get_sensor_power(UPSTAIRS_POWER) == pytest.approx(9.5 * 230)
    assert monitor.get_sensor_watts(UPSTAIRS_POWER) == 1900

    hass.states.async_set(UPSTAIRS_CURRENT, "unavailable")
    hass.states.async_set(UPSTAIRS_POWER, "1800", {"unit_of_measurement": "W"})
    await hass.async_block_till_done()
    assert monitor.get_sensor_power(UPSTAIRS_POWER) == pytest.approx(1800 * 230 / 200)


async def test_a_current_sensor_counts_only_while_the_watts_say_running(
    hass, current_mode
):
    """A current sensor lagging an appliance that stopped is not its draw."""
    tank = {**ladder()[0], "current_sensor": UPSTAIRS_CURRENT}
    entry = await current_mode(power_sensors=[tank, *ladder()[1:]])
    balancer = balancer_of(hass, entry)
    monitor = balancer._power_monitor
    hass.states.async_set(VOLTAGE, "200", {"unit_of_measurement": "V"})
    hass.states.async_set(UPSTAIRS_CURRENT, "6.4", {"unit_of_measurement": "A"})
    hass.states.async_set(UPSTAIRS_POWER, "0", {"unit_of_measurement": "W"})
    await hass.async_block_till_done()
    assert monitor.get_sensor_power(UPSTAIRS_POWER) == 0

    hass.states.async_set(UPSTAIRS_POWER, "20", {"unit_of_measurement": "W"})
    await hass.async_block_till_done()
    assert monitor.get_sensor_power(UPSTAIRS_POWER) == pytest.approx(20 * 230 / 200)

    hass.states.async_set(UPSTAIRS_POWER, "1200", {"unit_of_measurement": "W"})
    await hass.async_block_till_done()
    assert monitor.get_sensor_power(UPSTAIRS_POWER) == pytest.approx(6.4 * 230)


async def test_a_current_sensor_lagging_a_start_does_not_hide_the_draw(
    hass, current_mode
):
    """
    A current sensor still at 0 A cannot mean less than the watts do.

    Apparent power is never below active power, so the watts over the voltage
    are the least the appliance can be drawing. A cloud current reading that
    had not caught up with a start made a running appliance count as 0 A.
    When it does catch up, with the watts steady, its reading is taken.
    """
    tank = {**ladder()[0], "current_sensor": UPSTAIRS_CURRENT}
    entry = await current_mode(power_sensors=[tank, *ladder()[1:]])
    monitor = balancer_of(hass, entry)._power_monitor
    hass.states.async_set(VOLTAGE, "200", {"unit_of_measurement": "V"})
    hass.states.async_set(UPSTAIRS_CURRENT, "0.1", {"unit_of_measurement": "A"})
    hass.states.async_set(UPSTAIRS_POWER, "1500", {"unit_of_measurement": "W"})
    await hass.async_block_till_done()
    assert monitor.get_sensor_power(UPSTAIRS_POWER) == pytest.approx(1500 * 230 / 200)

    hass.states.async_set(UPSTAIRS_CURRENT, "9.2", {"unit_of_measurement": "A"})
    await hass.async_block_till_done()
    assert monitor.get_sensor_power(UPSTAIRS_POWER) == pytest.approx(9.2 * 230), (
        "the current sensor caught up and nothing read it"
    )


async def test_a_reading_follows_the_voltage_between_its_own_reports(
    hass, current_mode
):
    """A steady 1800 W is more amps when the voltage falls, without a new report."""
    hass.states.async_set(UPSTAIRS_POWER, "1800", {"unit_of_measurement": "W"})
    hass.states.async_set(VOLTAGE, "200", {"unit_of_measurement": "V"})
    entry = await current_mode()
    monitor = balancer_of(hass, entry)._power_monitor
    hass.states.async_set(VOLTAGE, "200", {"unit_of_measurement": "V"})
    await hass.async_block_till_done()
    assert monitor.get_sensor_power(UPSTAIRS_POWER) == pytest.approx(1800 * 230 / 200)

    hass.states.async_set(VOLTAGE, "220", {"unit_of_measurement": "V"})
    await hass.async_block_till_done()
    assert monitor.get_sensor_power(UPSTAIRS_POWER) == pytest.approx(1800 * 230 / 220)


async def test_a_reading_present_at_startup_uses_the_voltage_sensor(
    hass, setup_balancer
):
    """What the appliances read at setup is counted at the voltage they get."""
    hass.states.async_set(MAIN_SENSOR, "13", {"unit_of_measurement": "A"})
    hass.states.async_set(UPSTAIRS_POWER, "1800", {"unit_of_measurement": "W"})
    hass.states.async_set(VOLTAGE, "200", {"unit_of_measurement": "V"})
    entry = await setup_balancer(
        measure_unit="current", voltage_sensor=VOLTAGE, power_budget_watt=34.8
    )
    monitor = balancer_of(hass, entry)._power_monitor
    assert monitor.get_sensor_power(UPSTAIRS_POWER) == pytest.approx(1800 * 230 / 200)


async def test_a_standby_draw_in_a_sag_is_not_learned_as_running(hass, current_mode):
    """40 W scaled to 230 V passes the 50 W floor; the floor is on what was read."""
    entry = await current_mode()
    balancer = balancer_of(hass, entry)
    hass.states.async_set(VOLTAGE, "187", {"unit_of_measurement": "V"})
    for reading in range(25):
        hass.states.async_set(
            UPSTAIRS_POWER, str(40 + reading % 2), {"unit_of_measurement": "W"}
        )
        await hass.async_block_till_done()
    assert balancer.learned_draw(UPSTAIRS) == (0, 0)


async def test_a_resistive_reading_is_learned_at_230_v(hass, current_mode):
    """A tank read at 207 V is learned as what it draws at 230 V."""
    entry = await current_mode()
    balancer = balancer_of(hass, entry)
    hass.states.async_set(VOLTAGE, "207", {"unit_of_measurement": "V"})
    for reading in range(25):
        hass.states.async_set(
            UPSTAIRS_POWER, str(1000 + reading % 2), {"unit_of_measurement": "W"}
        )
        await hass.async_block_till_done()
    learned, _samples = balancer.learned_draw(UPSTAIRS)
    assert learned == round(1001 * (230 / 207) ** 2)


async def test_a_small_appliance_is_learned_above_230_v(hass, current_mode):
    """
    A 54 W reading at 250 V is a running one, though it scales to under 50 W.

    The floor that tells running from standby is for the reading as the
    sensor gave it. Applied to the figure scaled to 230 V, it dropped every
    reading of a small appliance whenever the voltage was high.
    """
    entry = await current_mode()
    balancer = balancer_of(hass, entry)
    hass.states.async_set(VOLTAGE, "250", {"unit_of_measurement": "V"})
    for reading in range(25):
        hass.states.async_set(
            UPSTAIRS_POWER, str(53 + reading % 2), {"unit_of_measurement": "W"}
        )
        await hass.async_block_till_done()
    learned, samples = balancer.learned_draw(UPSTAIRS)
    assert samples == 25
    assert learned == round(54 * (230 / 250) ** 2)


async def test_a_shed_saved_in_watts_is_not_read_as_amps(hass, current_mode):
    """A record from power mode keeps the shed but not its size."""
    entry = await current_mode()
    controller = balancer_of(hass, entry)._appliance_controller
    controller.adopt_saved_record(UPSTAIRS, {"reason": "x", "expected_power": 2050})
    assert controller._expected_power_restoration.get(UPSTAIRS) is None
    controller.adopt_saved_record(
        UPSTAIRS,
        {"reason": "x", "expected_power": 2050, "unit": "A", "basis": "nominal"},
        mark=False,
    )
    assert controller._expected_power_restoration[UPSTAIRS] == 2050


async def test_a_size_saved_by_2_2_1_in_amps_is_not_read_as_a_size_at_230_v(
    hass, current_mode
):
    """
    A record from before sizes were kept at 230 V keeps the shed, not its size.

    2.2.1 saved what the appliance drew at the voltage of the shed and did not
    save that voltage. Taken as the size at 230 V, a tank shed in a sag is
    restored undersized: the fault 2.2.2 fixed, once more after the upgrade.
    """
    entry = await current_mode()
    controller = balancer_of(hass, entry)._appliance_controller
    controller.adopt_saved_record(
        UPSTAIRS, {"reason": "x", "expected_power": 1667, "unit": "A"}
    )
    assert UPSTAIRS in controller.get_balanced_off_appliances()
    assert controller._expected_power_restoration.get(UPSTAIRS) is None


async def test_a_size_saved_in_watts_needs_no_voltage(hass, setup_balancer):
    """In power mode a saved size is watts whatever the voltage was."""
    entry = await setup_balancer()
    controller = balancer_of(hass, entry)._appliance_controller
    controller.adopt_saved_record(UPSTAIRS, {"reason": "x", "expected_power": 1700})
    assert controller._expected_power_restoration[UPSTAIRS] == 1700


async def test_a_restore_is_sized_at_the_voltage_it_returns_to(
    hass, world, clock, current_mode, register_shed_platform
):
    """
    A tank shed in a sag costs its full current once the voltage is back.

    At 187 V a 2050 W element draws 1355 W, 7.2 A. Kept at that figure, the
    restore fitted into 8.5 A of headroom at 230 V, where the tank draws
    8.9 A, and tripped the budget it had just been restored under.
    """
    register_shed_platform(UPSTAIRS, DOWNSTAIRS)
    await current_mode()
    hass.states.async_set(VOLTAGE, "187", {"unit_of_measurement": "V"})
    hass.states.async_set(UPSTAIRS, "electric", {"operation_list": ["electric", "off"]})
    sagging = round(TANK_VA * (187 / 230) ** 2)
    hass.states.async_set(UPSTAIRS_POWER, str(sagging), {"unit_of_measurement": "W"})
    await hold(hass, ARM_LEVEL + 60, 75, clock)
    assert ("generic_water_heater", "shed") in world.of(UPSTAIRS)

    hass.states.async_set(UPSTAIRS_POWER, "0", {"unit_of_measurement": "W"})
    hass.states.async_set(VOLTAGE, "230", {"unit_of_measurement": "V"})
    # Room for the 7.2 A it drew in the sag and the margin, not for 8.9 A.
    await hold(hass, ARM_LEVEL - 1950, 400, clock)
    assert ("generic_water_heater", "release") not in world.of(UPSTAIRS), (
        "restored on the current it drew at 187 V"
    )

    await hold(hass, ARM_LEVEL - TANK_VA - 300, 20, clock)
    assert ("generic_water_heater", "release") in world.of(UPSTAIRS)


async def test_a_constant_power_restore_costs_more_in_a_sag(hass, current_mode):
    """An AC shed at 230 V drawing 10 A needs 12.3 A when it returns at 187 V."""
    ac = {**ladder()[0], "load_type": "constant_power"}
    entry = await current_mode(power_sensors=[ac, *ladder()[1:]])
    controller = balancer_of(hass, entry)._appliance_controller
    controller.set_expected_power_restoration(UPSTAIRS, 10 * 230)
    assert controller.get_expected_power_restoration(UPSTAIRS) == pytest.approx(2300)

    hass.states.async_set(VOLTAGE, "187", {"unit_of_measurement": "V"})
    await hass.async_block_till_done()
    assert controller.get_expected_power_restoration(UPSTAIRS) / 230 == pytest.approx(
        2300 / 187
    )
    assert controller.get_expected_power_restoration(
        UPSTAIRS, at_nominal=True
    ) == pytest.approx(2300), "the figure shown while it waits moved with the voltage"


async def test_a_rated_appliance_returns_at_its_rated_current(hass, current_mode):
    """An AC shed while only its fan ran is restored as the 8 A on its label."""
    ac = {**ladder()[0], "power_draw_mode": "rated", "rated_current": 8.0}
    entry = await current_mode(power_sensors=[ac, *ladder()[1:]])
    balancer = balancer_of(hass, entry)
    controller = balancer._appliance_controller
    controller.set_expected_power_restoration(UPSTAIRS, balancer.units.live(80))
    assert controller.get_expected_power_restoration(UPSTAIRS) == pytest.approx(8 * 230)

    controller.set_expected_power_restoration(UPSTAIRS, 9.5 * 230)
    assert controller.get_expected_power_restoration(UPSTAIRS) == pytest.approx(
        9.5 * 230
    ), "a draw above the label was cut down to it"


@pytest.mark.parametrize(
    ("load_type", "at_187", "waiting"),
    [("constant_power", 1800 * 230 / 187, 1800), ("resistive", 600 * 187 / 230, 600)],
    ids=["an-ac", "a-heater"],
)
async def test_a_fixed_draw_sizes_the_restore_of_a_constant_power_load(
    hass, current_mode, load_type, at_187, waiting
):
    """
    An AC shed at 600 W is restored as its 1800 W, a heater as its 600 W.

    A draw above the fixed one counts for either: neither is cut down to it.
    """
    rung = {**ladder(upstairs_nameplate=1800)[0], "load_type": load_type}
    entry = await current_mode(power_sensors=[rung, *ladder()[1:]])
    controller = balancer_of(hass, entry)._appliance_controller
    controller.set_expected_power_restoration(UPSTAIRS, 600)
    hass.states.async_set(VOLTAGE, "187", {"unit_of_measurement": "V"})
    await hass.async_block_till_done()
    assert controller.get_expected_power_restoration(UPSTAIRS) == pytest.approx(at_187)
    assert controller.get_expected_power_restoration(
        UPSTAIRS, at_nominal=True
    ) == pytest.approx(waiting)

    controller.set_expected_power_restoration(UPSTAIRS, 2300)
    assert controller.get_expected_power_restoration(UPSTAIRS) == pytest.approx(2300)


async def test_the_waiting_figure_does_not_follow_the_voltage(
    hass, world, clock, current_mode, register_shed_platform
):
    """
    What a held appliance is said to need stays put while the voltage moves.

    The restore itself is decided at the voltage now. Reporting that figure
    would rewrite the pending sensor, and a recorder row, on every voltage
    reading for as long as anything is held off.
    """
    register_shed_platform(UPSTAIRS, DOWNSTAIRS)
    await current_mode()
    hass.states.async_set(UPSTAIRS, "electric", {"operation_list": ["electric", "off"]})
    hass.states.async_set(UPSTAIRS_POWER, str(TANK_VA), {"unit_of_measurement": "W"})
    await hold(hass, ARM_LEVEL + 60, 75, clock)
    hass.states.async_set(UPSTAIRS_POWER, "0", {"unit_of_measurement": "W"})
    await hold(hass, ARM_LEVEL - 500, 400, clock)
    pending = "sensor.power_load_balancer_pending_actions"
    before = hass.states.get(pending).attributes["pending"]
    assert before[0]["needs_watts"] is not None, before

    hass.states.async_set(VOLTAGE, "221.7", {"unit_of_measurement": "V"})
    await hold(hass, ARM_LEVEL - 500, 20, clock)
    assert hass.states.get(pending).attributes["pending"] == before


async def test_a_size_saved_before_a_restart_follows_the_voltage(hass, current_mode):
    """A saved shed keeps its size as watts at 230 V, whatever the voltage was."""
    entry = await current_mode()
    controller = balancer_of(hass, entry)._appliance_controller
    hass.states.async_set(VOLTAGE, "187", {"unit_of_measurement": "V"})
    await hass.async_block_till_done()
    controller.mark_appliance_balanced_off(UPSTAIRS, "test shed")
    controller.set_expected_power_restoration(UPSTAIRS, TANK_VA * 187 / 230)
    record = controller._shed_snapshot()["appliances"][UPSTAIRS]
    assert record["expected_power"] == pytest.approx(TANK_VA)
    assert record["unit"] == "A"
    assert record["basis"] == "nominal"


async def test_switching_to_current_converts_the_budgets(hass, setup_balancer):
    """Main settings: power to current converts at 230 V and shows the form again."""
    entry = await setup_balancer(
        power_budget_watt=8740,
        budget_source_entity="sensor.supply",
        budget_source_map={"Utility": 8740, "Generator": 3680},
    )
    hass.states.async_set("sensor.mains_current", "20", {"unit_of_measurement": "A"})
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "edit_main_sensor"}
    )
    form = {
        "measure_unit": "current",
        "main_power_sensor": "sensor.mains_current",
        "power_budget_watt": 8740,
        "cooldown_seconds": 120,
        "sustained_shedding_enabled": True,
        "sustained_threshold_percent": 90,
        "sustained_duration_seconds": 75,
    }
    result = await hass.config_entries.options.async_configure(result["flow_id"], form)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "edit_main_sensor"
    assert "8740 W became 38 A" in result["description_placeholders"]["note"]
    fields = {str(key) for key in result["data_schema"].schema}
    assert {"voltage_sensor", "fallback_voltage"} <= fields

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {**form, "power_budget_watt": 38.0, "fallback_voltage": 230},
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "budget_states"}
    )
    assert result["step_id"] == "budget_states"
    flow = hass.config_entries.options._progress[result["flow_id"]]
    assert flow._config_data["budget_source_map"] == {
        "Utility": 38.0,
        "Generator": 16.0,
    }
    assert flow._config_data["power_budget_watt"] == 38.0


_MAIN_FORM = {
    "measure_unit": "current",
    "main_power_sensor": "sensor.mains_current",
    "budget_mode": "fixed",
    "power_budget_watt": 34.8,
    "cooldown_seconds": 120,
    "sustained_shedding_enabled": True,
    "sustained_threshold_percent": 78,
    "sustained_duration_seconds": 60,
}


async def test_a_new_entry_can_start_in_amps(hass):
    """
    Choosing Current on the first form takes the budget typed there as amps.

    The first form is in watts, since nothing is stored yet. It refused 34.8
    outright, and read a typed 38 as 38 W, which it turned into 0.2 A.
    """
    hass.states.async_set("sensor.mains_current", "20", {"unit_of_measurement": "A"})
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], _MAIN_FORM
    )
    assert result["type"] is FlowResultType.FORM, result
    assert "34.8 A" in result["description_placeholders"]["note"]
    fields = {str(key) for key in result["data_schema"].schema}
    assert {"voltage_sensor", "fallback_voltage"} <= fields

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**_MAIN_FORM, "fallback_voltage": 230}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY, result
    assert result["data"]["measure_unit"] == "current"
    assert result["data"]["power_budget_watt"] == 34.8


_OPTIONS_FORM = {k: v for k, v in _MAIN_FORM.items() if k != "budget_mode"}


@pytest.mark.parametrize(
    ("typed", "kept", "said"),
    [
        (8740, 38.0, "8740 W became 38 A"),
        (32, 32.0, "32 A"),
        (9200, 40.0, "9200 W became 40 A"),
    ],
    ids=["untouched budget is converted", "amps typed are kept", "watts are not amps"],
)
async def test_a_budget_typed_while_switching_is_read_in_the_new_unit(
    hass, setup_balancer, typed, kept, said
):
    """
    Switching unit converts the stored budget, and keeps one typed in amps.

    A figure typed on the form that picks Current is meant in amps, unless it
    is one no amps field accepts, which can only be watts.
    """
    entry = await setup_balancer(power_budget_watt=8740)
    hass.states.async_set("sensor.mains_current", "20", {"unit_of_measurement": "A"})
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "edit_main_sensor"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {**_OPTIONS_FORM, "power_budget_watt": typed, "cooldown_seconds": 300},
    )
    assert result["step_id"] == "edit_main_sensor"
    assert said in result["description_placeholders"]["note"]
    flow = hass.config_entries.options._progress[result["flow_id"]]
    assert flow._config_data["power_budget_watt"] == kept
    assert flow._config_data["cooldown_seconds"] == 300, (
        "the unit switch threw away the rest of the form"
    )
    assert flow._config_data["sustained_threshold_percent"] == 78


async def test_switching_back_to_power_takes_a_budget_typed_in_watts(
    hass, current_mode
):
    """
    The amps form does not refuse the watts typed while switching to power.

    The form on screen is still the amps one, and its budget field stopped at
    1000, so 8000 typed beside Power never reached the switch. The limit is
    checked when the budget is stored as amps instead.
    """
    entry = await current_mode()
    hass.states.async_set(MAIN_SENSOR, "3000", {"unit_of_measurement": "VA"})
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "edit_main_sensor"}
    )
    form = {
        **_OPTIONS_FORM,
        "measure_unit": "power",
        "main_power_sensor": MAIN_SENSOR,
        "fallback_voltage": 230,
        "power_budget_watt": 8000,
    }
    result = await hass.config_entries.options.async_configure(result["flow_id"], form)
    assert result["step_id"] == "edit_main_sensor"
    assert "8000 W" in result["description_placeholders"]["note"]
    flow = hass.config_entries.options._progress[result["flow_id"]]
    assert flow._config_data["power_budget_watt"] == 8000


async def test_a_budget_in_amps_has_a_ceiling(hass, current_mode):
    """Staying in amps, a budget above what the number entity takes is refused."""
    entry = await current_mode()
    hass.states.async_set(MAIN_SENSOR, "13", {"unit_of_measurement": "A"})
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "edit_main_sensor"}
    )
    form = {
        **_OPTIONS_FORM,
        "main_power_sensor": MAIN_SENSOR,
        "fallback_voltage": 230,
        "power_budget_watt": 8000,
    }
    result = await hass.config_entries.options.async_configure(result["flow_id"], form)
    assert result["errors"] == {"power_budget_watt": "budget_too_large"}


async def test_the_budget_number_takes_what_the_settings_take(hass, current_mode):
    """A budget the form accepts is not out of range for the number entity."""
    await current_mode()
    number = hass.states.get("number.power_load_balancer_power_budget")
    assert number.attributes["max"] == 1000


async def test_a_meter_in_watts_pauses_current_mode(hass, world, current_mode):
    """A meter whose unit changed to VA is not read as amps."""
    entry = await current_mode()
    balancer = balancer_of(hass, entry)
    hass.states.async_set(MAIN_SENSOR, "3000", {"unit_of_measurement": "VA"})
    await hass.async_block_till_done()
    assert balancer._check_meter_stale() is True
    log = hass.states.get("sensor.power_load_balancer_log").attributes["events"]
    assert any("reports VA, not amps" in line for line in log), log
    assert world.of(UPSTAIRS) == []


async def test_a_power_sensor_is_refused_when_measuring_current(hass, current_mode):
    """The meter's unit must match what the entry measures in."""
    entry = await current_mode()
    hass.states.async_set(MAIN_SENSOR, "3000", {"unit_of_measurement": "VA"})
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "edit_main_sensor"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "measure_unit": "current",
            "main_power_sensor": MAIN_SENSOR,
            "fallback_voltage": 230,
            "power_budget_watt": 34.8,
            "cooldown_seconds": 120,
            "sustained_shedding_enabled": True,
            "sustained_threshold_percent": 78,
            "sustained_duration_seconds": 60,
        },
    )
    assert result["errors"] == {"main_power_sensor": "main_sensor_not_current"}
