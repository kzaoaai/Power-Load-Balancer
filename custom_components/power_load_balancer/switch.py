"""Switch platform for the Power Load Balancer integration."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.restore_state import RestoreEntity

from .appliance_entities import ApplianceEntity, add_appliance_entities
from .const import (
    CONF_BALANCER_ENABLED,
    CONF_BALANCING_ENABLED,
    CONF_BATTERY_ARMED,
    DEVICE_MANUFACTURER,
    DEVICE_MODEL,
    DOMAIN,
)
from .entity_cleanup import remove_entity_no_longer_provided

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry, ConfigSubentry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from .power_balancer import PowerLoadBalancer

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Power Load Balancer switch from a config entry."""
    _LOGGER.debug("Setting up power_load_balancer switch platform")

    power_balancer: PowerLoadBalancer = hass.data[DOMAIN][config_entry.entry_id]
    async_add_entities([PowerLoadBalancerEnabledSwitch(power_balancer)])
    if power_balancer.battery_protection_configured:
        async_add_entities([BatteryProtectionSwitch(power_balancer)])
    else:
        remove_entity_no_longer_provided(
            hass, "switch", battery_protection_unique_id(config_entry.entry_id)
        )
    add_appliance_entities(
        config_entry,
        async_add_entities,
        lambda subentry: [
            ApplianceBalancingSwitch(hass, power_balancer, subentry, config_entry)
        ],
    )


class ApplianceBalancingSwitch(ApplianceEntity, SwitchEntity):
    """
    Whether the balancer manages this appliance at all.

    Off for an appliance put away for the season: it is not watched, shed,
    restored or learned, and raises no repairs, while its settings and what
    was learned of it are kept. Switching it reloads the balancer.
    """

    entity_key = "appliance_balancing"
    fallback_label = "PLB enable"
    _attr_icon = "mdi:scale-balance"

    def __init__(
        self,
        hass: HomeAssistant,
        balancer: PowerLoadBalancer,
        subentry: ConfigSubentry,
        entry: ConfigEntry,
    ) -> None:
        """Initialize the switch."""
        super().__init__(hass, balancer, subentry)
        self._entry = entry

    @property
    def is_on(self) -> bool:
        """Return True if the appliance is balanced."""
        subentry = self._entry.subentries.get(self._subentry_id)
        return bool(
            subentry is not None and subentry.data.get(CONF_BALANCING_ENABLED, True)
        )

    async def async_turn_on(self, **_kwargs: Any) -> None:
        """Balance this appliance again."""
        await self._balancer.async_set_appliance_balancing(
            self._subentry_id, enabled=True
        )

    async def async_turn_off(self, **_kwargs: Any) -> None:
        """Stop balancing this appliance, giving it back if it is held off."""
        await self._balancer.async_set_appliance_balancing(
            self._subentry_id, enabled=False
        )


def battery_protection_unique_id(entry_id: str) -> str:
    """Return the unique id of an entry's battery protection switch."""
    return f"{entry_id}_battery_protection"


class BatteryProtectionSwitch(SwitchEntity):
    """
    Whether a low battery turns the balanced appliances off.

    Kept apart from the cutoff so that switching protection off for a night
    leaves the cutoff where it was. Switched off, nothing is held for the
    battery, and what was held comes back as any shed appliance does. The
    state lives in the config entry, written without a reload.
    """

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_translation_key = "battery_protection"
    _attr_icon = "mdi:battery-alert-variant-outline"

    def __init__(self, balancer: PowerLoadBalancer) -> None:
        """Initialize the switch."""
        self._balancer = balancer
        self._attr_unique_id = battery_protection_unique_id(balancer.entry.entry_id)
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, balancer.entry.entry_id)},
            name="Power Load Balancer",
            manufacturer=DEVICE_MANUFACTURER,
            model=DEVICE_MODEL,
        )

    @property
    def is_on(self) -> bool:
        """Return True while battery protection is armed."""
        return self._balancer.battery_armed

    async def async_turn_on(self, **_kwargs: Any) -> None:
        """Arm battery protection."""
        self._set(armed=True)

    async def async_turn_off(self, **_kwargs: Any) -> None:
        """Disarm battery protection and give back what it holds."""
        self._set(armed=False)

    def _set(self, *, armed: bool) -> None:
        """Apply the new state now and keep it for the next start."""
        self._balancer.set_battery_armed(armed)
        self._balancer.persist_setting(CONF_BATTERY_ARMED, armed)
        self.async_write_ha_state()


class PowerLoadBalancerEnabledSwitch(SwitchEntity, RestoreEntity):
    """Switch entity to enable/disable Power Load Balancer."""

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_translation_key = "enabled"
    _attr_icon = "mdi:power"

    def __init__(self, balancer: PowerLoadBalancer) -> None:
        """Initialize the switch."""
        self._balancer = balancer
        self._attr_unique_id = f"{self._balancer.entry.entry_id}_enabled"

    async def async_added_to_hass(self) -> None:
        """
        Restore the previous enabled state across restarts.

        The entry holds it since 2.4; the restored state stands in only for
        an entry that has not saved it yet.
        """
        await super().async_added_to_hass()
        stored = self._balancer.entry.data.get(CONF_BALANCER_ENABLED)
        if isinstance(stored, bool):
            enabled = stored
        else:
            last_state = await self.async_get_last_state()
            enabled = last_state is None or last_state.state != "off"
        if not enabled:
            self._balancer.set_enabled(False)
            self.async_write_ha_state()

    @property
    def device_info(self) -> DeviceInfo | None:
        """Return device information for the switch."""
        if self._balancer.entry.entry_id:
            return DeviceInfo(
                identifiers={(DOMAIN, self._balancer.entry.entry_id)},
                name="Power Load Balancer",
                manufacturer=DEVICE_MANUFACTURER,
                model=DEVICE_MODEL,
            )
        return None

    @property
    def is_on(self) -> bool:
        """Return True if the balancer is enabled."""
        return self._balancer.enabled

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Enable power load balancing."""
        self._balancer.set_enabled(True)
        self._balancer.persist_setting(CONF_BALANCER_ENABLED, value=True)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Disable power load balancing and restore all balanced-off appliances."""
        await self._balancer.async_disable_and_restore()
        self._balancer.persist_setting(CONF_BALANCER_ENABLED, value=False)
        self.async_write_ha_state()
