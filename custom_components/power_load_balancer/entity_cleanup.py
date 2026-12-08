"""Remove entities the integration stopped providing."""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.helpers import entity_registry as er

from .const import DOMAIN

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


def remove_entity_no_longer_provided(
    hass: HomeAssistant, platform_domain: str, unique_id: str
) -> None:
    """
    Take an entity out of the registry when its feature has been switched off.

    An entity a platform no longer adds stays in the registry, listed as no
    longer provided, until someone deletes it by hand.
    """
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id(platform_domain, DOMAIN, unique_id)
    if entity_id is not None:
        registry.async_remove(entity_id)
