"""Number platform for the Power Load Balancer integration."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo

from .const import (
    AMPS_BUDGET_MAX,
    BATTERY_CUTOFF_MAX_PERCENT,
    BATTERY_CUTOFF_MIN_PERCENT,
    CONF_BATTERY_CUTOFF_PERCENT,
    CONF_POWER_BUDGET_WATT,
    DEVICE_MANUFACTURER,
    DEVICE_MODEL,
    DOMAIN,
)
from .entity_cleanup import remove_entity_no_longer_provided

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from .power_balancer import PowerLoadBalancer

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Power Load Balancer number entity from a config entry."""
    _LOGGER.debug("Setting up power_load_balancer number platform")

    power_balancer: PowerLoadBalancer = hass.data[DOMAIN][config_entry.entry_id]
    async_add_entities([PowerBudgetNumber(power_balancer, config_entry)])
    if power_balancer.battery_protection_configured:
        async_add_entities([BatteryCutoffNumber(power_balancer)])
    else:
        remove_entity_no_longer_provided(
            hass, "number", battery_cutoff_unique_id(config_entry.entry_id)
        )


def battery_cutoff_unique_id(entry_id: str) -> str:
    """Return the unique id of an entry's battery cutoff slider."""
    return f"{entry_id}_battery_cutoff"


class BatteryCutoffNumber(NumberEntity):
    """
    The battery level at or below which every balanced appliance goes off.

    A slider on the device, not a setting behind the options: it moves with
    the season, and moving it must not reload the balancer. The value lives
    in the config entry, written without a reload.
    """

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_translation_key = "battery_cutoff"
    _attr_icon = "mdi:battery-arrow-down-outline"
    _attr_native_unit_of_measurement = "%"
    _attr_native_min_value = BATTERY_CUTOFF_MIN_PERCENT
    _attr_native_max_value = BATTERY_CUTOFF_MAX_PERCENT
    _attr_native_step = 1
    _attr_mode = NumberMode.SLIDER

    def __init__(self, balancer: PowerLoadBalancer) -> None:
        """Initialize the slider."""
        self._balancer = balancer
        self._attr_unique_id = battery_cutoff_unique_id(balancer.entry.entry_id)
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, balancer.entry.entry_id)},
            name="Power Load Balancer",
            manufacturer=DEVICE_MANUFACTURER,
            model=DEVICE_MODEL,
        )

    @property
    def native_value(self) -> float:
        """Return the cutoff in percent."""
        return self._balancer.battery_cutoff

    async def async_set_native_value(self, value: float) -> None:
        """Move the cutoff now and keep it for the next start."""
        self._balancer.set_battery_cutoff(value)
        self._balancer.persist_setting(
            CONF_BATTERY_CUTOFF_PERCENT, self._balancer.battery_cutoff
        )
        self.async_write_ha_state()


class PowerBudgetNumber(NumberEntity):
    """Number entity to adjust the power budget at runtime."""

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_translation_key = "power_budget"
    _attr_icon = "mdi:flash"
    _attr_native_unit_of_measurement = "W"
    _attr_native_min_value = 1
    _attr_native_max_value = 20000
    _attr_native_step = 1
    _attr_mode = NumberMode.BOX

    def __init__(self, balancer: PowerLoadBalancer, config_entry: ConfigEntry) -> None:
        """Initialize the number entity."""
        self._balancer = balancer
        self._config_entry = config_entry
        self._attr_unique_id = f"{self._balancer.entry.entry_id}_power_budget"
        if balancer.units.current_mode:
            # Tenths of an amp, up to what the settings form accepts.
            self._attr_native_unit_of_measurement = "A"
            self._attr_native_min_value = 0.1
            self._attr_native_max_value = AMPS_BUDGET_MAX
            self._attr_native_step = 0.1

    async def async_added_to_hass(self) -> None:
        """Show budget changes made by the balancer itself, not only by users."""
        await super().async_added_to_hass()
        self._balancer.register_budget_entity(self)

    @property
    def device_info(self) -> DeviceInfo | None:
        """Return device information for the number entity."""
        if self._balancer.entry.entry_id:
            return DeviceInfo(
                identifiers={(DOMAIN, self._balancer.entry.entry_id)},
                name="Power Load Balancer",
                manufacturer=DEVICE_MANUFACTURER,
                model=DEVICE_MODEL,
            )
        return None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the supply whose budget is in force and a raise waiting."""
        return self._balancer.budget_attributes()

    @property
    def native_value(self) -> float:
        """Return the current budget in the configured unit."""
        value = self._balancer.units.to_display(self._balancer.power_budget)
        return round(value, 1) if self._balancer.units.current_mode else value

    async def async_set_native_value(self, value: float) -> None:
        """Set the budget, given in the configured unit."""
        units = self._balancer.units
        new_budget: float = round(value, 1) if units.current_mode else int(value)
        if new_budget < self._attr_native_min_value:
            _LOGGER.warning(
                "Ignoring invalid budget %s %s (must be at least %s %s)",
                new_budget,
                units.unit,
                self._attr_native_min_value,
                units.unit,
            )
            self.async_write_ha_state()
            return
        engine_budget = units.budget(new_budget)
        if engine_budget == self._balancer.power_budget:
            self.async_write_ha_state()
            return
        self._balancer.set_power_budget(engine_budget)

        # The balancer already runs on the new budget; persisting it must not
        # reload it.
        self._balancer.skip_next_reload()

        # Persist to config entry so the value survives restarts. The
        # configuration lives in data; options are only touched if an entry
        # not yet migrated still carries the budget there.
        new_data = {**self._config_entry.data, CONF_POWER_BUDGET_WATT: new_budget}
        new_options = dict(self._config_entry.options)
        if CONF_POWER_BUDGET_WATT in new_options:
            new_options[CONF_POWER_BUDGET_WATT] = new_budget
        if not self.hass.config_entries.async_update_entry(
            self._config_entry,
            data=new_data,
            options=new_options,
        ):
            # A budget already stored (a variable budget moved the running
            # one away from it) calls no listener to consume the skip.
            self._balancer.cancel_skip_reload()

        _LOGGER.info("Budget updated to %s %s", new_budget, units.unit)
        self.async_write_ha_state()
