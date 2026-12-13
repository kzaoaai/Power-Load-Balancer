"""
An appliance shed again soon after its own restore waits longer each time.

On prod a tank that fit at restore time and not two minutes later was shed
and restored every 5-6 minutes with the budget steady: a relay operation and
a 2 kW step on the generator each round, and the tank never got a useful run
(x-9). A rise of the budget ends a cooldown early, but never a compressor's,
which is what the cooldown protects (plb-5).
"""

from __future__ import annotations

from custom_components.power_load_balancer.const import LOAD_CONSTANT_POWER
from tests.conftest import DOWNSTAIRS, UPSTAIRS, balancer_of, ladder


async def _cycle(controller, clock, on_for: float) -> None:
    """Restore the upstairs tank, then shed it again after on_for seconds."""
    controller.remove_from_balanced_off(UPSTAIRS)
    controller.note_restore_settling(UPSTAIRS, 2000)
    await clock.advance(on_for)
    controller.mark_appliance_balanced_off(UPSTAIRS, "test shed")


async def test_a_shed_soon_after_its_restore_doubles_the_cooldown(
    hass, world, clock, setup_balancer
):
    """180, 360, 720, 1440, then the 30 minute cap; a long run resets it."""
    entry = await setup_balancer()
    controller = balancer_of(hass, entry)._appliance_controller
    controller.mark_appliance_balanced_off(UPSTAIRS, "test shed")
    assert controller.current_cooldown(UPSTAIRS) == 180

    seen = []
    for _round in range(5):
        await _cycle(controller, clock, 150)
        seen.append(controller.current_cooldown(UPSTAIRS))
    assert seen == [360, 720, 1440, 1800, 1800]

    await clock.advance(1700)
    assert controller.is_in_cooldown(UPSTAIRS), "the doubled cooldown is not used"
    await clock.advance(101)
    assert not controller.is_in_cooldown(UPSTAIRS)

    await _cycle(controller, clock, 400)
    assert controller.current_cooldown(UPSTAIRS) == 1800, "a middling run reset it"
    await _cycle(controller, clock, 600)
    assert controller.current_cooldown(UPSTAIRS) == 180, "a 10 minute run kept it"


async def test_a_rise_of_the_budget_ends_the_doubling(
    hass, world, clock, setup_balancer
):
    """More room is a new situation; the appliance starts from its own cooldown."""
    entry = await setup_balancer()
    balancer = balancer_of(hass, entry)
    controller = balancer._appliance_controller
    controller.mark_appliance_balanced_off(UPSTAIRS, "test shed")
    await _cycle(controller, clock, 100)
    assert controller.current_cooldown(UPSTAIRS) == 360

    balancer.set_power_budget(6000)
    assert controller.current_cooldown(UPSTAIRS) == 360, "a drop reset it"
    balancer.set_power_budget(9000)
    assert controller.current_cooldown(UPSTAIRS) == 180


async def test_a_budget_rise_keeps_a_compressor_in_its_cooldown(
    hass, world, clock, setup_balancer
):
    """A tank shed by the lower budget may return; the AC serves its cooldown."""
    rungs = ladder()
    rungs[1]["load_type"] = LOAD_CONSTANT_POWER
    entry = await setup_balancer(power_sensors=rungs)
    balancer = balancer_of(hass, entry)
    controller = balancer._appliance_controller

    balancer.set_power_budget(4000)
    await clock.advance(1)
    controller.mark_appliance_balanced_off(UPSTAIRS, "test shed")
    controller.mark_appliance_balanced_off(DOWNSTAIRS, "test shed")
    await clock.advance(5)
    balancer.set_power_budget(8000)

    assert not controller.is_in_cooldown(UPSTAIRS)
    assert controller.is_in_cooldown(DOWNSTAIRS), "the compressor lost its cooldown"


async def test_a_failed_shed_leaves_the_cooldown_as_it_was(
    hass, world, clock, setup_balancer
):
    """A turn-off that raised is no shed: the retry must judge it the same."""
    entry = await setup_balancer()
    controller = balancer_of(hass, entry)._appliance_controller
    controller.mark_appliance_balanced_off(UPSTAIRS, "test shed")
    await _cycle(controller, clock, 100)
    assert controller.current_cooldown(UPSTAIRS) == 360

    controller.remove_from_balanced_off(UPSTAIRS)
    controller.note_restore_settling(UPSTAIRS, 2000)
    await clock.advance(50)
    controller.mark_appliance_balanced_off(UPSTAIRS, "failed shed")
    controller.undo_shed_mark(UPSTAIRS)
    controller.remove_from_balanced_off(UPSTAIRS)
    assert controller.current_cooldown(UPSTAIRS) == 360

    await clock.advance(30)
    controller.mark_appliance_balanced_off(UPSTAIRS, "retry")
    assert controller.current_cooldown(UPSTAIRS) == 720, "the retry lost the doubling"
