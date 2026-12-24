"""
Config flow for Power Load Balancer integration.

This module handles the configuration UI for setting up the Power Load Balancer,
including the main power sensor configuration and monitored appliance setup.
"""

from __future__ import annotations

import logging
from copy import deepcopy
from datetime import timedelta
from functools import partial
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    OptionsFlow,
    SubentryFlowResult,
)
from homeassistant.const import (
    CONF_ENTITY_ID,
    CONF_NAME,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import callback
from homeassistant.data_entry_flow import section
from homeassistant.helpers.selector import (
    BooleanSelector,
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
)
from homeassistant.util import dt as dt_util

from .balancing_engine import importance_of, shed_order
from .const import (
    AMPS_BUDGET_MAX,
    BATTERY_ARMING_SECONDS,
    BATTERY_CUTOFF_MAX_PERCENT,
    BATTERY_CUTOFF_MIN_PERCENT,
    BATTERY_RESTORE_MARGIN_PERCENT,
    BUDGET_MODE_FIXED,
    BUDGET_MODE_SOURCE,
    BUDGET_MODES,
    BUDGET_SOURCE_HISTORY_DAYS,
    BUDGET_SOURCE_MAX_STATES,
    CHANNEL_BOTH,
    CHANNEL_NONE,
    CHANNEL_SERVICE,
    CONF_APPLIANCE,
    CONF_BALANCER_ENABLED,
    CONF_BALANCING_ENABLED,
    CONF_BATTERY_ARMED,
    CONF_BATTERY_CUTOFF_PERCENT,
    CONF_BATTERY_ENTITY,
    CONF_BATTERY_PROTECTION,
    CONF_BATTERY_SUPPLY_STATES,
    CONF_BUDGET_MODE,
    CONF_BUDGET_RAISE_DELAY_SECONDS,
    CONF_BUDGET_SOURCE_ENTITY,
    CONF_BUDGET_SOURCE_MAP,
    CONF_COOLDOWN_SECONDS,
    CONF_CURRENT_SENSOR,
    CONF_DEVICE_COOLDOWN,
    CONF_FALLBACK_VOLTAGE,
    CONF_IMPORTANCE,
    CONF_INPUT_CHECK,
    CONF_INPUT_METER_SENSOR,
    CONF_INPUT_METER_STATES,
    CONF_LOAD_TYPE,
    CONF_MAIN_POWER_SENSOR,
    CONF_MEASURE_UNIT,
    CONF_NOMINAL_POWER_WATT,
    CONF_NOTIFY_CHANNELS,
    CONF_NOTIFY_SERVICES,
    CONF_OUTPUT_LIMIT_AMPS,
    CONF_POWER_BUDGET_WATT,
    CONF_POWER_DRAW_MODE,
    CONF_RATED_CURRENT,
    CONF_SUSTAINED_DURATION_SECONDS,
    CONF_SUSTAINED_ENABLED,
    CONF_SUSTAINED_THRESHOLD_PERCENT,
    CONF_VOLTAGE_SENSOR,
    CURRENT_UNITS,
    DEFAULT_BATTERY_CUTOFF_PERCENT,
    DEFAULT_BUDGET_RAISE_DELAY_SECONDS,
    DEFAULT_COOLDOWN_SECONDS,
    DEFAULT_FALLBACK_VOLTAGE,
    DEFAULT_IMPORTANCE,
    DEFAULT_LOAD_TYPE,
    DEFAULT_MEASURE_UNIT,
    DEFAULT_NOMINAL_POWER_WATT,
    DEFAULT_POWER_DRAW_MODE,
    DEFAULT_SUSTAINED_DURATION_SECONDS,
    DEFAULT_SUSTAINED_ENABLED,
    DEFAULT_SUSTAINED_THRESHOLD_PERCENT,
    DOMAIN,
    LOAD_TYPES,
    MEASURE_CURRENT,
    MEASURE_POWER,
    MEASURE_UNITS,
    NOMINAL_VOLTAGE,
    NOTIFY_CATEGORIES,
    NOTIFY_CHANNELS,
    POWER_DRAW_FIXED,
    POWER_DRAW_MODES,
    POWER_DRAW_RATED,
    SUBENTRY_APPLIANCE,
    SUPPORTED_APPLIANCE_DOMAINS,
)
from .draw_learning import resolve_power_draw_mode
from .notify_channels import (
    resolve_notify_channels,
    resolve_notify_services,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from homeassistant.config_entries import ConfigSubentry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.device_registry import DeviceRegistry
    from homeassistant.helpers.entity_registry import EntityRegistry

try:
    from homeassistant.helpers.device_registry import (
        async_get as async_get_device_registry,
    )
    from homeassistant.helpers.entity_registry import (
        async_get as async_get_entity_registry,
    )
except ImportError:
    async_get_device_registry = None
    async_get_entity_registry = None

_LOGGER = logging.getLogger(__name__)


def _table_cell(value: object) -> str:
    """Return a value as one Markdown table cell, its pipes escaped."""
    return str(value).replace("|", "\\|").replace("\n", " ")


def _appliances_in_shed_order(
    entry: ConfigEntry, importances: Mapping[str, float]
) -> list[tuple[int | None, ConfigSubentry, float]]:
    """
    Return each appliance with its shed rank and importance, in shed order.

    Balanced appliances come first, ranked in shed order (shed_order, the
    ladder's own sort, so the table cannot disagree with what the balancer
    does). Those whose balancing is switched off follow with no rank: the
    balancer never sheds them. An importance staged in the settings but not
    saved yet stands in for the stored one.
    """
    staged = [
        {
            **subentry.data,
            CONF_IMPORTANCE: importances.get(
                subentry.subentry_id, importance_of(subentry.data)
            ),
            "_subentry": subentry,
        }
        for subentry in entry.subentries.values()
        if subentry.subentry_type == SUBENTRY_APPLIANCE
    ]
    balanced = [data for data in staged if data.get(CONF_BALANCING_ENABLED, True)]
    left_out = [data for data in staged if not data.get(CONF_BALANCING_ENABLED, True)]
    ranked: list[tuple[int | None, ConfigSubentry, float]] = [
        (rank, data["_subentry"], importance_of(data))
        for rank, data in enumerate(shed_order(balanced), start=1)
    ]
    ranked += [(None, data["_subentry"], importance_of(data)) for data in left_out]
    return ranked


def _cooldown_cell(subentry: ConfigSubentry, cooldown: int) -> str:
    """
    Return how long the balancer holds an appliance off after shedding it.

    An appliance's own override (any value above zero, as the balancer reads
    it) is shown in bold; the rest wait out the cooldown from the main
    settings.
    """
    own = subentry.data.get(CONF_DEVICE_COOLDOWN)
    if isinstance(own, int | float) and own > 0:
        return f"**{int(own)} s**"
    return f"{cooldown} s"


def _appliance_rows(
    entry: ConfigEntry,
    importances: Mapping[str, float] | None = None,
    size_of: Callable[[str], str] | None = None,
    cooldown: int = DEFAULT_COOLDOWN_SECONDS,
) -> str:
    """
    Return the appliance table's rows; the header lives in the translation.

    An appliance whose balancing is off shows a dash for its rank. When
    measuring in amps, each name carries what a restore of it reserves now.
    The last column is its cooldown: its own override, else `cooldown`.
    """

    def _name(subentry: ConfigSubentry) -> str:
        size = size_of(str(subentry.data.get(CONF_APPLIANCE))) if size_of else ""
        return f"{subentry.title} ({size} off)" if size else subentry.title

    rows = [
        f"| {rank if rank is not None else '-'} "
        f"| {_table_cell(_name(subentry))} | {importance:g} "
        f"| {_cooldown_cell(subentry, cooldown)} |"
        for rank, subentry, importance in _appliances_in_shed_order(
            entry, importances or {}
        )
    ]
    return "\n".join(rows) or "| - | - | - | - |"


def _global_cooldown(config_data: Mapping[str, Any]) -> int:
    """Return the main settings' cooldown in seconds, as the balancer reads it."""
    value = config_data.get(CONF_COOLDOWN_SECONDS)
    return int(value) if isinstance(value, int | float) else DEFAULT_COOLDOWN_SECONDS


def _restore_size_text(
    hass: HomeAssistant, entry: ConfigEntry
) -> Callable[[str], str] | None:
    """
    Return what a restore of each appliance reserves now, as text, in amps.

    Only while the entry runs and measures in amps; a size of zero (never
    measured) shows nothing.
    """
    balancer = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if balancer is None or not _is_current_mode(entry.data):
        return None

    def _size(appliance: str) -> str:
        engine = balancer.reference_size(appliance)
        return balancer.units.fmt(engine) if engine > 0 else ""

    return _size


def _importance_fields(
    entry: ConfigEntry, importances: Mapping[str, float]
) -> dict[str, str]:
    """
    Return one form field per appliance, label to subentry id, in shed order.

    The label is the appliance's title, which Home Assistant shows as is
    because no translation names it (as the variable budget's state fields
    are shown). Two appliances with the same title get a number after it.
    """
    fields: dict[str, str] = {}
    for _rank, subentry, _importance in _appliances_in_shed_order(entry, importances):
        label = subentry.title or subentry.subentry_id
        count = 2
        while label in fields:
            label = f"{subentry.title} ({count})"
            count += 1
        fields[label] = subentry.subentry_id
    return fields


def _write_with_one_reload(
    hass: HomeAssistant, entry: ConfigEntry, writes: list[Callable[[], bool]]
) -> None:
    """
    Apply several writes to the entry and its subentries, then reload once.

    Every write that changes something calls the entry's update listener,
    which reloads the balancer (about 20 s on a busy host), so four changed
    importances reloaded it four times. Each write is let through without a
    reload instead, and one reload follows when anything changed. Core runs
    the listener as an eager task inside the write, so each armed skip is
    consumed by its own write; one whose write changed nothing is disarmed.
    """
    balancer = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    changed = False
    for write in writes:
        if balancer is not None:
            balancer.skip_next_reload()
        if write():
            changed = True
        elif balancer is not None:
            balancer.cancel_skip_reload()
    if changed:
        hass.config_entries.async_schedule_reload(entry.entry_id)


def _get_power_sensor_selector() -> EntitySelector:
    """Return the entity selector for power sensors."""
    return EntitySelector(
        EntitySelectorConfig(domain="sensor", device_class=["power", "apparent_power"])
    )


def _is_current_mode(config_data: Mapping[str, Any]) -> bool:
    """Return whether an entry measures in amps."""
    return config_data.get(CONF_MEASURE_UNIT) == MEASURE_CURRENT


def _main_meter_selector() -> EntitySelector:
    """Return the main meter selector: a power or a current sensor."""
    return EntitySelector(
        EntitySelectorConfig(
            domain="sensor", device_class=["power", "apparent_power", "current"]
        )
    )


def _current_sensor_selector() -> EntitySelector:
    """Return the selector for a sensor measuring current."""
    return EntitySelector(EntitySelectorConfig(domain="sensor", device_class="current"))


def _amps_budget_selector(*, capped: bool = True) -> NumberSelector:
    """
    Return a budget field in amps, to a tenth.

    Uncapped on the main settings form: watts typed there while switching
    back to power must reach the switch, and the ceiling is checked when the
    budget is stored as amps.
    """
    return NumberSelector(
        NumberSelectorConfig(
            min=0.1,
            **({"max": AMPS_BUDGET_MAX} if capped else {}),
            step=0.1,
            mode=NumberSelectorMode.BOX,
            unit_of_measurement="A",
        )
    )


def _budget_in_unit(value: float, *, current_mode: bool) -> float:
    """Return a budget as stored: tenths of an amp, or whole watts."""
    return round(float(value), 1) if current_mode else round(float(value))


def _convert_budget(value: float, *, to_current: bool) -> float:
    """Convert a budget between watts and amps at the nominal voltage."""
    if to_current:
        return round(float(value) / NOMINAL_VOLTAGE, 1)
    return round(float(value) * NOMINAL_VOLTAGE)


def _sustained_schema_fields(config_data: dict[str, Any]) -> dict[Any, Any]:
    """Return the schema fields for the sustained-load shedding options."""
    return {
        vol.Required(
            CONF_SUSTAINED_ENABLED,
            default=bool(
                config_data.get(CONF_SUSTAINED_ENABLED, DEFAULT_SUSTAINED_ENABLED)
            ),
        ): bool,
        vol.Required(
            CONF_SUSTAINED_THRESHOLD_PERCENT,
            default=config_data.get(
                CONF_SUSTAINED_THRESHOLD_PERCENT,
                DEFAULT_SUSTAINED_THRESHOLD_PERCENT,
            ),
        ): NumberSelector(
            NumberSelectorConfig(
                min=30,
                max=100,
                step=1,
                mode=NumberSelectorMode.BOX,
                unit_of_measurement="%",
            )
        ),
        vol.Required(
            CONF_SUSTAINED_DURATION_SECONDS,
            default=config_data.get(
                CONF_SUSTAINED_DURATION_SECONDS,
                DEFAULT_SUSTAINED_DURATION_SECONDS,
            ),
        ): NumberSelector(
            NumberSelectorConfig(
                min=10,
                max=3600,
                step=1,
                mode=NumberSelectorMode.BOX,
                unit_of_measurement="s",
            )
        ),
    }


def _channel_field(category: str) -> str:
    """Return the form field name carrying one category's delivery choice."""
    return f"notify_channel_{category}"


def _notify_schema_fields(
    hass: HomeAssistant, config_data: dict[str, Any]
) -> dict[Any, Any]:
    """Return the schema fields for the balancer-event notification options."""
    available = sorted(hass.services.async_services().get("notify", {}))
    current = resolve_notify_services(config_data)
    options = [
        SelectOptionDict(value=service, label=f"notify.{service}")
        for service in available
    ]
    # A device that is offline right now still has to stay selectable, or
    # reopening this page would quietly drop it from the selection.
    options.extend(
        SelectOptionDict(
            value=service, label=f"notify.{service} (not currently loaded)"
        )
        for service in current
        if service not in available
    )
    channels = resolve_notify_channels(config_data)
    fields: dict[Any, Any] = {
        vol.Optional(CONF_NOTIFY_SERVICES, default=list(current)): SelectSelector(
            SelectSelectorConfig(
                options=options,
                mode=SelectSelectorMode.DROPDOWN,
                custom_value=True,
                multiple=True,
            )
        ),
    }
    # One line per kind of event, each with its own delivery choice: a shed
    # and a budget change rarely deserve the same treatment.
    for category in NOTIFY_CATEGORIES:
        fields[
            vol.Required(
                _channel_field(category),
                default=channels.get(category, CHANNEL_NONE),
            )
        ] = SelectSelector(
            SelectSelectorConfig(
                options=list(NOTIFY_CHANNELS),
                mode=SelectSelectorMode.DROPDOWN,
                translation_key="notify_channel",
            )
        )
    return fields


def _notify_services_from_input(user_input: dict[str, Any]) -> list[str]:
    """Return the notify service names a submitted form selected."""
    submitted = user_input.get(CONF_NOTIFY_SERVICES) or []
    if isinstance(submitted, str):
        submitted = [submitted]
    if not isinstance(submitted, list):
        return []

    services: list[str] = []
    for raw in submitted:
        if not isinstance(raw, str):
            continue
        # The picker allows typed values, so strip on both sides of the
        # prefix: "notify. mobile_app_x" would otherwise keep a leading
        # space, pass the guard below as a non-empty name, and fail every
        # send.
        service = raw.strip().removeprefix("notify.").strip()
        if service and service not in services:
            services.append(service)
    return services


def _validate_notify_options(user_input: dict[str, Any]) -> dict[str, str]:
    """
    Return form errors for an inconsistent notification setup.

    Asking for a push with no service behind it is the one mistake worth
    blocking: it looks configured and delivers nothing, which is exactly how
    an alert goes unnoticed for weeks.
    """
    if _notify_services_from_input(user_input):
        return {}
    wants_service = any(
        user_input.get(_channel_field(category)) in (CHANNEL_SERVICE, CHANNEL_BOTH)
        for category in NOTIFY_CATEGORIES
    )
    return {"base": "notify_service_required"} if wants_service else {}


def _store_notify_options(
    config_data: dict[str, Any], user_input: dict[str, Any]
) -> None:
    """Store validated notification options into config data."""
    config_data[CONF_NOTIFY_SERVICES] = _notify_services_from_input(user_input)

    channels: dict[str, str] = {}
    for category in NOTIFY_CATEGORIES:
        channel = user_input.get(_channel_field(category), CHANNEL_NONE)
        channels[category] = (
            str(channel) if channel in NOTIFY_CHANNELS else CHANNEL_NONE
        )
    config_data[CONF_NOTIFY_CHANNELS] = channels


_ENTITY_OWNED_KEYS = (
    CONF_BATTERY_CUTOFF_PERCENT,
    CONF_BATTERY_ARMED,
    CONF_BALANCER_ENABLED,
)
"""
Settings changed from an entity on the device, never from this flow.

A flow left open keeps the copy of the configuration it started with; saving
must not put an old cutoff back over the one the slider has set since.
"""


def _page_settings(config_data: Mapping[str, Any]) -> dict[str, tuple[Any, ...]]:
    """
    Return what each options page holds, keyed by the page's label.

    Read with the defaults each form shows, so submitting a page untouched,
    which writes those defaults out, does not count as a change.
    """
    data = dict(config_data)
    return {
        "Main settings": (
            data.get(CONF_MEASURE_UNIT) or DEFAULT_MEASURE_UNIT,
            data.get(CONF_MAIN_POWER_SENSOR),
            data.get(CONF_VOLTAGE_SENSOR),
            data.get(CONF_FALLBACK_VOLTAGE, DEFAULT_FALLBACK_VOLTAGE),
            data.get(CONF_POWER_BUDGET_WATT),
            _global_cooldown(data),
            bool(data.get(CONF_SUSTAINED_ENABLED, DEFAULT_SUSTAINED_ENABLED)),
            data.get(
                CONF_SUSTAINED_THRESHOLD_PERCENT, DEFAULT_SUSTAINED_THRESHOLD_PERCENT
            ),
            data.get(
                CONF_SUSTAINED_DURATION_SECONDS, DEFAULT_SUSTAINED_DURATION_SECONDS
            ),
        ),
        "Budget per supply": (
            data.get(CONF_BUDGET_SOURCE_ENTITY),
            data.get(CONF_BUDGET_SOURCE_MAP) or {},
            data.get(
                CONF_BUDGET_RAISE_DELAY_SECONDS, DEFAULT_BUDGET_RAISE_DELAY_SECONDS
            ),
            bool(data.get(CONF_INPUT_CHECK, False)),
            data.get(CONF_INPUT_METER_SENSOR),
            sorted(data.get(CONF_INPUT_METER_STATES) or []),
            data.get(CONF_OUTPUT_LIMIT_AMPS),
        ),
        "Notifications": (
            sorted(resolve_notify_services(data)),
            resolve_notify_channels(data),
        ),
        "Battery protection": (
            bool(data.get(CONF_BATTERY_PROTECTION, False)),
            data.get(CONF_BATTERY_ENTITY),
            sorted(_supply_states(data)),
        ),
    }


def _changes_line(
    hass: HomeAssistant,
    entry: ConfigEntry,
    staged: Mapping[str, Any],
    importances: Mapping[str, int],
) -> str:
    """
    Return the menu's line naming the pages that Save has yet to store.

    It also warns of a supply input meter that the staged settings leave
    unusable, since other pages can do that without the budget page knowing.
    """
    live = _page_settings({**entry.data, **entry.options})
    changed = [
        label
        for label, values in _page_settings(staged).items()
        if values != live[label]
    ]
    if any(
        subentry_id in entry.subentries
        and importance_of(entry.subentries[subentry_id].data) != importance
        for subentry_id, importance in importances.items()
    ):
        changed.append("Appliances and shed order")
    line = "Nothing changed yet."
    if changed:
        line = f"Changed, not saved yet: {', '.join(changed)}."
    return line + _input_meter_note(hass, staged)


def _battery_schema(
    config_data: dict[str, Any], states: list[str], prefill: dict[str, Any]
) -> vol.Schema:
    """
    Return the battery protection form.

    What carries the house is read from the variable budget's source entity,
    the one entity that names the supply. Without one there is nothing to
    offer states of, and the field is left out.
    """
    fields: dict[Any, Any] = {
        vol.Optional(
            CONF_BATTERY_PROTECTION,
            default=bool(prefill.get(CONF_BATTERY_PROTECTION, False)),
        ): BooleanSelector(),
        vol.Optional(
            CONF_BATTERY_ENTITY,
            description={"suggested_value": prefill.get(CONF_BATTERY_ENTITY)},
        ): EntitySelector(
            EntitySelectorConfig(domain="sensor", device_class="battery")
        ),
    }
    if config_data.get(CONF_BUDGET_SOURCE_ENTITY):
        fields[
            vol.Optional(
                CONF_BATTERY_SUPPLY_STATES,
                description={
                    "suggested_value": _supply_states(prefill),
                },
            )
        ] = SelectSelector(
            SelectSelectorConfig(
                options=states,
                mode=SelectSelectorMode.DROPDOWN,
                custom_value=True,
                multiple=True,
            )
        )
    return vol.Schema(fields)


def _supply_states(config_data: dict[str, Any]) -> list[str]:
    """Return the stored supply states as a clean list of names."""
    stored = config_data.get(CONF_BATTERY_SUPPLY_STATES)
    if not isinstance(stored, list):
        return []
    return [state for state in stored if isinstance(state, str) and state]


def _store_battery_options(
    config_data: dict[str, Any], user_input: dict[str, Any]
) -> dict[str, str]:
    """
    Stage the battery protection page into config data; return its errors.

    A cleared field arrives as a missing key, so a missing sensor or a
    missing list of states means none. The states are only touched when the
    form offered them.
    """
    enabled = bool(user_input.get(CONF_BATTERY_PROTECTION, False))
    config_data[CONF_BATTERY_PROTECTION] = enabled
    entity = user_input.get(CONF_BATTERY_ENTITY)
    if isinstance(entity, str) and entity:
        config_data[CONF_BATTERY_ENTITY] = entity
    else:
        config_data.pop(CONF_BATTERY_ENTITY, None)
    if config_data.get(CONF_BUDGET_SOURCE_ENTITY):
        config_data[CONF_BATTERY_SUPPLY_STATES] = _supply_states(user_input)
    if enabled and CONF_BATTERY_ENTITY not in config_data:
        return {CONF_BATTERY_ENTITY: "battery_entity_required"}
    return {}


def _store_sustained_options(
    config_data: dict[str, Any], user_input: dict[str, Any]
) -> None:
    """Store validated sustained-load shedding options into config data."""
    config_data[CONF_SUSTAINED_ENABLED] = bool(
        user_input.get(CONF_SUSTAINED_ENABLED, DEFAULT_SUSTAINED_ENABLED)
    )
    threshold = user_input.get(CONF_SUSTAINED_THRESHOLD_PERCENT)
    config_data[CONF_SUSTAINED_THRESHOLD_PERCENT] = (
        int(threshold)
        if isinstance(threshold, (int, float))
        else DEFAULT_SUSTAINED_THRESHOLD_PERCENT
    )
    duration = user_input.get(CONF_SUSTAINED_DURATION_SECONDS)
    config_data[CONF_SUSTAINED_DURATION_SECONDS] = (
        int(duration)
        if isinstance(duration, (int, float))
        else DEFAULT_SUSTAINED_DURATION_SECONDS
    )


def _get_appliance_selector() -> EntitySelector:
    """Return the entity selector for controllable appliances."""
    return EntitySelector(
        EntitySelectorConfig(domain=list(SUPPORTED_APPLIANCE_DOMAINS))
    )


def _power_draw_mode_selector() -> SelectSelector:
    """Return the learn-or-fixed choice for an appliance's draw."""
    return SelectSelector(
        SelectSelectorConfig(
            options=list(POWER_DRAW_MODES),
            mode=SelectSelectorMode.LIST,
            translation_key="power_draw_mode",
        )
    )


def _nominal_power_selector() -> NumberSelector:
    """Return the field for a fixed power draw, in watts."""
    return NumberSelector(
        NumberSelectorConfig(
            min=0,
            max=20000,
            step=1,
            mode=NumberSelectorMode.BOX,
            unit_of_measurement="W",
        )
    )


def _amps_fields(
    initial_data: Mapping[str, Any], *, current_mode: bool
) -> dict[Any, Any]:
    """
    Return the appliance fields that size it in amps.

    The rated current serves the "rated" draw in either unit. The load type
    and the current sensor mean something only when the balancer measures in
    amps, so they are shown only then and kept as they are otherwise.
    """
    fields: dict[Any, Any] = {
        vol.Optional(
            CONF_RATED_CURRENT,
            description={"suggested_value": initial_data.get(CONF_RATED_CURRENT)},
        ): NumberSelector(
            NumberSelectorConfig(
                min=0,
                max=100,
                step=0.1,
                mode=NumberSelectorMode.BOX,
                unit_of_measurement="A",
            )
        ),
    }
    if current_mode:
        fields[
            vol.Required(
                CONF_LOAD_TYPE,
                default=initial_data.get(CONF_LOAD_TYPE) or DEFAULT_LOAD_TYPE,
            )
        ] = SelectSelector(
            SelectSelectorConfig(
                options=list(LOAD_TYPES),
                mode=SelectSelectorMode.LIST,
                translation_key="load_type",
            )
        )
        fields[
            vol.Optional(
                CONF_CURRENT_SENSOR,
                description={"suggested_value": initial_data.get(CONF_CURRENT_SENSOR)},
            )
        ] = _current_sensor_selector()
    return fields


def _build_sensor_edit_schema(
    initial_data: dict[str, Any], *, current_mode: bool = False
) -> vol.Schema:
    """
    Build a schema for editing a sensor configuration.

    Args:
        initial_data: Current values to use as defaults.
        current_mode: Whether the entry measures in amps.

    Returns:
        A voluptuous schema with the current values as defaults.

    """
    schema_dict: dict[Any, Any] = {}

    entity_id = initial_data.get(CONF_ENTITY_ID)
    if entity_id is not None:
        schema_dict[vol.Required(CONF_ENTITY_ID, default=entity_id)] = (
            _get_power_sensor_selector()
        )
    else:
        schema_dict[vol.Required(CONF_ENTITY_ID)] = _get_power_sensor_selector()

    name = initial_data.get(CONF_NAME)
    if name is not None:
        schema_dict[vol.Optional(CONF_NAME, default=name)] = TextSelector(
            TextSelectorConfig()
        )
    else:
        schema_dict[vol.Optional(CONF_NAME)] = TextSelector(TextSelectorConfig())

    importance = initial_data.get(CONF_IMPORTANCE, DEFAULT_IMPORTANCE)
    schema_dict[vol.Required(CONF_IMPORTANCE, default=importance)] = NumberSelector(
        NumberSelectorConfig(min=1, max=10, mode=NumberSelectorMode.SLIDER)
    )

    appliance = initial_data.get(CONF_APPLIANCE)
    if appliance is not None:
        schema_dict[vol.Required(CONF_APPLIANCE, default=appliance)] = (
            _get_appliance_selector()
        )
    else:
        schema_dict[vol.Required(CONF_APPLIANCE)] = _get_appliance_selector()

    device_cooldown = initial_data.get(CONF_DEVICE_COOLDOWN)
    default_cooldown_value = device_cooldown if device_cooldown is not None else -1
    schema_dict[vol.Optional(CONF_DEVICE_COOLDOWN, default=default_cooldown_value)] = (
        NumberSelector(
            NumberSelectorConfig(
                min=-1,
                max=3600,
                step=1,
                mode=NumberSelectorMode.BOX,
                unit_of_measurement="s",
            )
        )
    )

    schema_dict[
        vol.Required(
            CONF_POWER_DRAW_MODE, default=resolve_power_draw_mode(initial_data)
        )
    ] = _power_draw_mode_selector()
    nominal_power = initial_data.get(
        CONF_NOMINAL_POWER_WATT, DEFAULT_NOMINAL_POWER_WATT
    )
    schema_dict[vol.Optional(CONF_NOMINAL_POWER_WATT, default=nominal_power)] = (
        _nominal_power_selector()
    )
    schema_dict.update(_amps_fields(initial_data, current_mode=current_mode))

    return vol.Schema(schema_dict)


def _get_friendly_name_for_entity(hass: HomeAssistant, entity_id: str) -> str | None:
    """
    Return a friendly name for the device connected to the given sensor.

    Tries to get the device name from the device registry.
    Falls back to the entity's original_name or name.

    Args:
        hass: Home Assistant instance.
        entity_id: The entity ID to look up.

    Returns:
        A friendly name string, or None if unavailable.

    """
    if async_get_device_registry is None or async_get_entity_registry is None:
        return None

    entity_registry: EntityRegistry | None = async_get_entity_registry(hass)
    if entity_registry is None:
        return None

    entity = entity_registry.entities.get(str(entity_id))
    if entity is None:
        return None

    result: str | None = None

    if entity.device_id:
        device_registry: DeviceRegistry | None = async_get_device_registry(hass)
        if device_registry is not None:
            device = device_registry.async_get(entity.device_id)
            if device is not None and device.name:
                result = device.name

    if result is None and hasattr(entity, "original_name") and entity.original_name:
        result = entity.original_name

    if result is None and hasattr(entity, "name") and entity.name:
        result = entity.name

    return result


ADD_STATES_FIELD = "add_states"
_UNUSABLE_SOURCE_STATES = {STATE_UNKNOWN, STATE_UNAVAILABLE, ""}


def _cooldown_selector() -> NumberSelector:
    """Return the selector for the default cooldown."""
    return NumberSelector(
        NumberSelectorConfig(
            min=1,
            max=3600,
            step=1,
            mode=NumberSelectorMode.BOX,
            unit_of_measurement="s",
        )
    )


def _main_sensor_schema(
    config_data: dict[str, Any], *, with_budget_mode: bool
) -> vol.Schema:
    """
    Return the main settings form: meter, budget, cooldown, sustained load.

    The budget is either one figure or follows a source entity, one budget
    per state of it. The figure stays required in both modes: it is what the
    balancer starts on and keeps while the source reports a state with no
    budget of its own. The Fixed or Variable choice is asked only at first
    setup: the options menu has the per-state page as an entry of its own,
    and its supply entity field is that choice there.
    """
    sensor = config_data.get(CONF_MAIN_POWER_SENSOR)
    budget = config_data.get(CONF_POWER_BUDGET_WATT)
    source = config_data.get(CONF_BUDGET_SOURCE_ENTITY)
    current_mode = _is_current_mode(config_data)
    fields: dict[Any, Any] = {
        vol.Required(
            CONF_MEASURE_UNIT,
            default=config_data.get(CONF_MEASURE_UNIT) or DEFAULT_MEASURE_UNIT,
        ): SelectSelector(
            SelectSelectorConfig(
                options=list(MEASURE_UNITS),
                mode=SelectSelectorMode.LIST,
                translation_key="measure_unit",
            )
        ),
        vol.Required(
            CONF_MAIN_POWER_SENSOR,
            **({"default": sensor} if sensor is not None else {}),
        ): _main_meter_selector(),
    }
    if current_mode:
        fields[
            vol.Optional(
                CONF_VOLTAGE_SENSOR,
                description={"suggested_value": config_data.get(CONF_VOLTAGE_SENSOR)},
            )
        ] = EntitySelector(
            EntitySelectorConfig(domain="sensor", device_class="voltage")
        )
        fields[
            vol.Required(
                CONF_FALLBACK_VOLTAGE,
                default=config_data.get(
                    CONF_FALLBACK_VOLTAGE, DEFAULT_FALLBACK_VOLTAGE
                ),
            )
        ] = NumberSelector(
            NumberSelectorConfig(
                min=100,
                max=300,
                step=1,
                mode=NumberSelectorMode.BOX,
                unit_of_measurement="V",
            )
        )
    if with_budget_mode:
        fields[
            vol.Required(
                CONF_BUDGET_MODE,
                default=BUDGET_MODE_SOURCE if source else BUDGET_MODE_FIXED,
            )
        ] = SelectSelector(
            SelectSelectorConfig(
                options=list(BUDGET_MODES),
                mode=SelectSelectorMode.LIST,
                translation_key="budget_mode",
            )
        )
    fields.update(
        {
            vol.Required(
                CONF_POWER_BUDGET_WATT,
                **({"default": budget} if budget is not None else {}),
            ): (
                _amps_budget_selector(capped=False)
                if current_mode
                else vol.Coerce(float)
            ),
            vol.Required(
                CONF_COOLDOWN_SECONDS,
                default=config_data.get(
                    CONF_COOLDOWN_SECONDS, DEFAULT_COOLDOWN_SECONDS
                ),
            ): _cooldown_selector(),
        }
    )
    fields.update(_sustained_schema_fields(config_data))
    return vol.Schema(fields)


def _switch_unit(config_data: dict[str, Any], user_input: dict[str, Any]) -> str:
    """
    Change what the entry measures in, converting its budgets at 230 V.

    The stored budget is converted. One typed on the same form is taken in
    the new unit: the form that picks Current asks for amps, and a new entry
    has nothing stored to convert (38 typed there became 0.2 A). Typed amps
    above what the amps field accepts can only be watts and are converted.
    The rest of the form is kept as on any submit. Returns a note saying
    what was done with the budget, never empty; the form comes back in the
    new unit so the values can be checked before they are kept.
    """
    to_current = user_input[CONF_MEASURE_UNIT] == MEASURE_CURRENT
    old_unit, new_unit = ("W", "A") if to_current else ("A", "W")
    typed = user_input.get(CONF_POWER_BUDGET_WATT)
    stored = config_data.get(CONF_POWER_BUDGET_WATT)
    if not (isinstance(stored, int | float) and stored > 0):
        stored = None
    if not (isinstance(typed, int | float) and typed > 0):
        typed = None
    as_typed = typed is not None and (stored is None or float(typed) != float(stored))
    if as_typed and to_current and typed > AMPS_BUDGET_MAX:
        as_typed = False
    config_data[CONF_MEASURE_UNIT] = user_input[CONF_MEASURE_UNIT]
    config_data[CONF_MAIN_POWER_SENSOR] = user_input[CONF_MAIN_POWER_SENSOR]
    note = f"Enter the budget in {new_unit}. "
    before = typed if typed is not None else stored
    if as_typed:
        kept = _budget_in_unit(typed, current_mode=to_current)
        config_data[CONF_POWER_BUDGET_WATT] = kept
        note = f"The budget is taken as typed: {kept:g} {new_unit}. "
    elif before is not None:
        after = _convert_budget(before, to_current=to_current)
        config_data[CONF_POWER_BUDGET_WATT] = after
        note = f"{before:g} {old_unit} became {after:g} {new_unit}. "
    source_map = config_data.get(CONF_BUDGET_SOURCE_MAP)
    if isinstance(source_map, dict) and source_map:
        config_data[CONF_BUDGET_SOURCE_MAP] = {
            state: _convert_budget(value, to_current=to_current)
            for state, value in source_map.items()
            if isinstance(value, int | float) and value > 0
        }
        note += "The budget per supply was converted the same way. "
    _store_other_main_settings(config_data, user_input)
    return note


def _store_other_main_settings(
    config_data: dict[str, Any], user_input: dict[str, Any]
) -> None:
    """
    Store the cooldown, the sustained-load settings and the budget mode.

    Only an explicit Fixed forgets the source entity. The options form has no
    mode field, and reading its absence as Fixed would turn a variable budget
    off on every save of the main settings.
    """
    cooldown = user_input.get(CONF_COOLDOWN_SECONDS)
    config_data[CONF_COOLDOWN_SECONDS] = (
        int(cooldown)
        if isinstance(cooldown, (int, float))
        else DEFAULT_COOLDOWN_SECONDS
    )
    _store_sustained_options(config_data, user_input)
    if user_input.get(CONF_BUDGET_MODE) == BUDGET_MODE_FIXED:
        config_data.pop(CONF_BUDGET_SOURCE_ENTITY, None)


def _main_sensor_unit_error(
    hass: HomeAssistant | None, sensor: str, *, current_mode: bool
) -> str | None:
    """Return an error key when the main meter's unit does not fit the mode."""
    state = hass.states.get(sensor) if hass is not None else None
    if state is None:
        return None
    is_current = state.attributes.get("unit_of_measurement") in CURRENT_UNITS
    if current_mode and not is_current:
        return "main_sensor_not_current"
    if not current_mode and is_current:
        return "main_sensor_not_power"
    return None


def _store_main_sensor_input(
    config_data: dict[str, Any],
    user_input: dict[str, Any],
    hass: HomeAssistant | None = None,
) -> tuple[dict[str, str], str]:
    """
    Validate the main settings form and store it; return errors and a note.

    Choosing a fixed budget at first setup forgets the source entity but
    keeps its per-state budgets, so switching back offers them again. A
    variable budget picks its source on the per-state page that follows.
    Switching the unit stores the
    form with its budgets in the new unit, without checking the meter yet,
    and returns a note: the form is shown again in the new unit.
    """
    errors: dict[str, str] = {}
    unit = user_input.get(CONF_MEASURE_UNIT) or (
        config_data.get(CONF_MEASURE_UNIT) or DEFAULT_MEASURE_UNIT
    )
    if unit != (config_data.get(CONF_MEASURE_UNIT) or MEASURE_POWER):
        return {}, _switch_unit(config_data, {**user_input, CONF_MEASURE_UNIT: unit})
    current_mode = unit == MEASURE_CURRENT
    power_budget = user_input.get(CONF_POWER_BUDGET_WATT)
    if (
        not isinstance(power_budget, int | float)
        or _budget_in_unit(power_budget, current_mode=current_mode) <= 0
    ):
        errors[CONF_POWER_BUDGET_WATT] = "valid_budget_required"
        return errors, ""
    if current_mode and power_budget > AMPS_BUDGET_MAX:
        return {CONF_POWER_BUDGET_WATT: "budget_too_large"}, ""
    unit_error = _main_sensor_unit_error(
        hass, user_input[CONF_MAIN_POWER_SENSOR], current_mode=current_mode
    )
    if unit_error:
        return {CONF_MAIN_POWER_SENSOR: unit_error}, ""

    config_data[CONF_MAIN_POWER_SENSOR] = user_input[CONF_MAIN_POWER_SENSOR]
    config_data[CONF_POWER_BUDGET_WATT] = _budget_in_unit(
        power_budget, current_mode=current_mode
    )
    if current_mode:
        voltage_sensor = user_input.get(CONF_VOLTAGE_SENSOR)
        if voltage_sensor:
            config_data[CONF_VOLTAGE_SENSOR] = voltage_sensor
        else:
            config_data.pop(CONF_VOLTAGE_SENSOR, None)
        fallback = user_input.get(CONF_FALLBACK_VOLTAGE)
        if isinstance(fallback, int | float):
            config_data[CONF_FALLBACK_VOLTAGE] = int(fallback)
    _store_other_main_settings(config_data, user_input)
    return {}, ""


def _unit_note(note: str) -> str:
    """Return the line the main settings show after a unit switch, or none."""
    if not note:
        return ""
    return f"\n\n**Measuring unit changed.** {note}Check the values, then submit."


def _wants_variable_budget(user_input: dict[str, Any]) -> bool:
    """Return whether the main settings asked for a budget that follows."""
    return user_input.get(CONF_BUDGET_MODE) == BUDGET_MODE_SOURCE


async def _recorded_states(hass: HomeAssistant, entity_id: str) -> list[str]:
    """
    Return the states the recorder saw an entity report lately, newest first.

    Best effort: without the recorder, or if the query fails, the form still
    offers the declared and current states and lets the user add others.
    """
    if "recorder" not in hass.config.components:
        return []
    try:
        from homeassistant.components.recorder import (  # noqa: PLC0415
            get_instance,
            history,
        )

        start = dt_util.utcnow() - timedelta(days=BUDGET_SOURCE_HISTORY_DAYS)
        changes = await get_instance(hass).async_add_executor_job(
            partial(
                history.state_changes_during_period,
                hass,
                start,
                entity_id=entity_id,
                no_attributes=True,
                descending=True,
                limit=5000,
            )
        )
    except Exception:
        _LOGGER.debug("Could not read the history of %s", entity_id, exc_info=True)
        return []
    return [state.state for state in changes.get(entity_id.lower(), [])]


async def _known_source_states(
    hass: HomeAssistant, entity_id: str, also: list[str]
) -> list[str]:
    """
    Return the states to offer a budget for, in a stable, useful order.

    Declared options first (an enum sensor or a select lists every state it
    can take), then what the recorder saw, then the current state, then any
    already configured or added by hand.
    """
    states: list[str] = []

    def _add(value: object) -> None:
        if (
            isinstance(value, str)
            and value not in _UNUSABLE_SOURCE_STATES
            and value not in states
        ):
            states.append(value)

    current = hass.states.get(entity_id)
    if current is not None:
        for option in current.attributes.get("options") or []:
            _add(option)
    for value in await _recorded_states(hass, entity_id):
        _add(value)
    if current is not None:
        _add(current.state)
    configured = [value for value in also if value not in states]
    room = max(BUDGET_SOURCE_MAX_STATES - len(configured), 0)
    return [*states[:room], *configured]


def _raise_delay_selector() -> NumberSelector:
    """Return the selector for the delay before a higher budget applies."""
    return NumberSelector(
        NumberSelectorConfig(
            min=0,
            max=3600,
            step=1,
            mode=NumberSelectorMode.BOX,
            unit_of_measurement="s",
        )
    )


INPUT_SECTION = "supply_input_meter"
"""
The form section holding the supply input meter's fields.

Only the form nests them: the four settings stay flat in the entry's data.
"""


def _input_section(
    states: list[str], values: Mapping[str, Any]
) -> tuple[vol.Optional, section]:
    """
    Return the supply input meter group, pre-filled from `values`.

    The pickers and the number are suggested values, not defaults: a cleared
    field arrives as a missing key, and a default would be put back in its
    place, so it could never be cleared. Closed while the feature is off, to
    keep the page short for those who do not use it.
    """
    enabled = bool(values.get(CONF_INPUT_CHECK, False))
    ticked = values.get(CONF_INPUT_METER_STATES)
    fields: dict[Any, Any] = {
        vol.Optional(CONF_INPUT_CHECK, default=enabled): BooleanSelector(),
        vol.Optional(
            CONF_INPUT_METER_STATES,
            description={
                "suggested_value": [state for state in ticked or [] if state in states]
            },
        ): SelectSelector(
            SelectSelectorConfig(
                options=states, mode=SelectSelectorMode.DROPDOWN, multiple=True
            )
        ),
        vol.Optional(
            CONF_INPUT_METER_SENSOR,
            description={"suggested_value": values.get(CONF_INPUT_METER_SENSOR)},
        ): _current_sensor_selector(),
        vol.Optional(
            CONF_OUTPUT_LIMIT_AMPS,
            description={"suggested_value": values.get(CONF_OUTPUT_LIMIT_AMPS)},
        ): NumberSelector(
            NumberSelectorConfig(
                min=0.1,
                step=0.1,
                mode=NumberSelectorMode.BOX,
                unit_of_measurement="A",
            )
        ),
    }
    return (
        vol.Optional(INPUT_SECTION),
        section(vol.Schema(fields), {"collapsed": not enabled}),
    )


def _input_sensor_error(
    hass: HomeAssistant, main_sensor: str | None, sensor: str | None
) -> str | None:
    """Return why this sensor cannot be the supply input meter, or None."""
    if not sensor:
        return "input_meter_required"
    if sensor == main_sensor:
        return "input_meter_is_main"
    state = hass.states.get(sensor)
    if state is None:
        return None
    unit = state.attributes.get("unit_of_measurement")
    if unit is None and state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
        # A sensor that is down and shows no unit cannot be judged yet. The
        # balancer reports one it cannot read, so it is let through here.
        return None
    if unit not in CURRENT_UNITS:
        return "input_meter_not_current"
    return None


def _input_supplies_error(
    group: Mapping[str, Any], budgets: Mapping[str, float]
) -> str | None:
    """Return what is wrong with the judged supplies or the output limit."""
    ticked = group.get(CONF_INPUT_METER_STATES) or []
    limit = group.get(CONF_OUTPUT_LIMIT_AMPS)
    error = None
    if not ticked:
        error = "input_states_required"
    elif any(name not in budgets for name in ticked):
        error = "input_state_needs_budget"
    elif limit is None:
        error = "output_limit_required"
    elif any(limit <= budgets[name] for name in ticked):
        error = "output_limit_too_low"
    return error


def _input_meter_error(
    hass: HomeAssistant,
    main_sensor: str | None,
    group: Mapping[str, Any],
    budgets: Mapping[str, float],
) -> str | None:
    """
    Return why a switched-on supply input meter cannot work, or None.

    The balancer quietly leaves the feature off for most of these, so the
    page refuses them instead of accepting a setup that does nothing. With
    the feature off nothing is checked: a half-filled group is kept for later.
    """
    if not group.get(CONF_INPUT_CHECK):
        return None
    return _input_sensor_error(
        hass, main_sensor, group.get(CONF_INPUT_METER_SENSOR)
    ) or _input_supplies_error(group, budgets)


_INPUT_METER_REASONS = {
    "input_meter_required": "no input current sensor is chosen",
    "input_meter_is_main": "its sensor is the main meter",
    "input_meter_not_current": "its sensor does not measure current",
    "input_states_required": "no supply is chosen",
    "input_state_needs_budget": "a chosen supply has no budget",
    "output_limit_required": "no inverter output limit is set",
    "output_limit_too_low": "the output limit is not above a chosen supply's budget",
}


def _input_meter_note(hass: HomeAssistant, staged: Mapping[str, Any]) -> str:
    """
    Return the menu's warning about an unusable supply input meter, or nothing.

    Saving stays allowed. Power mode and a fixed budget leave the meter idle
    by design, so neither is worth a warning.
    """
    if not (_is_current_mode(staged) and staged.get(CONF_BUDGET_SOURCE_ENTITY)):
        return ""
    error = _input_meter_error(
        hass,
        staged.get(CONF_MAIN_POWER_SENSOR),
        staged,
        staged.get(CONF_BUDGET_SOURCE_MAP) or {},
    )
    if error is None:
        return ""
    return (
        " The supply input meter is switched on but will not be used as set: "
        f"{_INPUT_METER_REASONS[error]}. Open Budget per supply."
    )


def _store_input_meter(
    config_data: dict[str, Any],
    group: Mapping[str, Any],
    budgets: Mapping[str, float],
) -> None:
    """
    Store the supply input meter group flat in config data.

    Only supplies that have a budget can be judged, so others are dropped
    from the list. A cleared value is removed rather than stored empty.
    """
    config_data[CONF_INPUT_CHECK] = bool(group.get(CONF_INPUT_CHECK, False))
    sensor = group.get(CONF_INPUT_METER_SENSOR)
    limit = group.get(CONF_OUTPUT_LIMIT_AMPS)
    values = {
        CONF_INPUT_METER_STATES: [
            str(name)
            for name in group.get(CONF_INPUT_METER_STATES) or []
            if name in budgets
        ],
        CONF_INPUT_METER_SENSOR: str(sensor) if sensor else None,
        CONF_OUTPUT_LIMIT_AMPS: None if limit is None else float(limit),
    }
    for key, value in values.items():
        if value:
            config_data[key] = value
        else:
            config_data.pop(key, None)


def _budget_states_schema(
    config_data: dict[str, Any],
    states: list[str],
    prefill: dict[str, Any],
    typed_group: Mapping[str, Any] | None = None,
) -> vol.Schema:
    """
    Return the variable budget form: its source, then one field per state.

    Until a source is chosen there are no states to ask about, so the form is
    the source and the delay alone. When measuring current, the supply input
    meter group follows the states; `typed_group` is what was just submitted
    in it, shown instead of the stored values so nothing typed is lost.
    """
    source = config_data.get(CONF_BUDGET_SOURCE_ENTITY)
    fields: dict[Any, Any] = {
        vol.Optional(
            CONF_BUDGET_SOURCE_ENTITY,
            description={"suggested_value": source},
        ): EntitySelector(
            EntitySelectorConfig(domain=["sensor", "select", "input_select"])
        ),
        vol.Optional(
            CONF_BUDGET_RAISE_DELAY_SECONDS,
            default=config_data.get(
                CONF_BUDGET_RAISE_DELAY_SECONDS, DEFAULT_BUDGET_RAISE_DELAY_SECONDS
            ),
        ): _raise_delay_selector(),
    }
    if not source:
        return vol.Schema(fields)
    current_mode = _is_current_mode(config_data)
    for state in states:
        fields[
            vol.Optional(state, description={"suggested_value": prefill.get(state)})
        ] = (
            _amps_budget_selector()
            if current_mode
            else NumberSelector(
                NumberSelectorConfig(
                    min=1,
                    max=1_000_000,
                    step=1,
                    mode=NumberSelectorMode.BOX,
                )
            )
        )
    fields[vol.Optional(ADD_STATES_FIELD, default=[])] = SelectSelector(
        SelectSelectorConfig(options=[], multiple=True, custom_value=True)
    )
    if current_mode and states:
        key, group = _input_section(
            states, config_data if typed_group is None else typed_group
        )
        fields[key] = group
    return vol.Schema(fields)


_BUDGET_FORM_KEYS = frozenset(
    {
        CONF_BUDGET_SOURCE_ENTITY,
        CONF_BUDGET_RAISE_DELAY_SECONDS,
        ADD_STATES_FIELD,
        INPUT_SECTION,
    }
)


_SOURCE_BOUND_KEYS = (
    CONF_BUDGET_SOURCE_MAP,
    CONF_BATTERY_SUPPLY_STATES,
    CONF_INPUT_METER_STATES,
)
"""The settings that name states of the budget source, and fall with it."""


class _BudgetStatesStep:
    """
    The variable budget form, shared by the config and options flows.

    Shown after the main settings at first setup when the budget is variable,
    and from its own entry in the options menu, where leaving the source
    empty means one fixed budget. The source is picked on the same page as
    the budgets: choosing one, or a different one,
    and submitting lists its states. A different source starts its budgets
    afresh, since the old states mean nothing to it; until budgets for the new
    one are accepted, emptying the field or picking the old source again
    brings the old ones back. A state left blank has
    no budget of its own: while the source reports it, the budget stays where
    it was.
    """

    hass: HomeAssistant
    _config_data: dict[str, Any]
    _added_source_states: list[str]
    _supply_states_stale: bool = False
    _empty_source_means_fixed: bool = False
    # The source this flow first moved away from, the settings bound to it and
    # the stale flag of then. None once a new source has its budgets.
    _source_undo: tuple[str, dict[str, Any], bool] | None = None
    # The source whose settings a fixed budget chosen in this flow left in
    # place: picking it again finds them as they were.
    _fixed_from: str | None = None

    def _remember_source(self, entity_id: str) -> None:
        """
        Keep what a change of source is about to drop.

        Only the first change is kept: whatever was picked in between never
        had budgets of its own to go back to.
        """
        if self._source_undo is not None:
            return
        kept = {
            key: deepcopy(self._config_data[key])
            for key in _SOURCE_BOUND_KEYS
            if key in self._config_data
        }
        self._source_undo = (entity_id, kept, self._supply_states_stale)

    def _undo_source_change(self) -> None:
        """Put back what moving away from the remembered source dropped."""
        if self._source_undo is None:
            return
        _, kept, stale = self._source_undo
        for key in _SOURCE_BOUND_KEYS:
            self._config_data.pop(key, None)
        self._config_data.update(kept)
        self._supply_states_stale = stale
        self._source_undo = None

    def _change_source(
        self,
        previous: str | None,
        picked: str,
        typed_group: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """
        Move to another budget source and return the budgets to show for it.

        Going back to the source this flow started from restores its settings:
        a wrong pick must not cost its budgets and the states chosen among
        them. Any other source starts afresh.
        """
        back_to_first = self._source_undo is not None and picked == self._source_undo[0]
        back_from_fixed = not previous and picked == self._fixed_from
        if back_to_first:
            self._undo_source_change()
        if back_to_first or back_from_fixed:
            # The settings in place are this source's own: those just put
            # back, or those a fixed budget chosen in this flow left alone.
            if typed_group is not None:
                typed_group[CONF_INPUT_METER_STATES] = self._config_data.get(
                    CONF_INPUT_METER_STATES, []
                )
        else:
            # Remembered also when coming from a fixed budget, under the
            # source that budget was chosen from if this flow saw it, else
            # under no name: going back finds the kept settings again.
            self._remember_source(previous or self._fixed_from or "")
            if previous:
                self._config_data[CONF_BUDGET_SOURCE_MAP] = {}
            # The states named as a supply were the old source's too, also
            # after a round trip through Fixed to another source: Fixed
            # clears the source but keeps the map. Left in place they would
            # match nothing, and a house on the grid would count as running
            # on its battery.
            self._config_data.pop(CONF_BATTERY_SUPPLY_STATES, None)
            self._supply_states_stale = True
            self._config_data.pop(CONF_INPUT_METER_STATES, None)
            if typed_group is not None:
                typed_group.pop(CONF_INPUT_METER_STATES, None)
        self._fixed_from = None
        self._config_data[CONF_BUDGET_SOURCE_ENTITY] = picked
        self._added_source_states = []
        return dict(self._config_data.get(CONF_BUDGET_SOURCE_MAP) or {})

    async def _async_return_to_menu(self) -> ConfigFlowResult:
        """Return to the flow's menu once the form is done."""
        raise NotImplementedError

    async def async_step_budget_states(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the budget source and the budget for each of its states."""
        entity_id: str | None = self._config_data.get(CONF_BUDGET_SOURCE_ENTITY)
        added = getattr(self, "_added_source_states", [])
        errors: dict[str, str] = {}
        prefill: dict[str, Any] = dict(
            self._config_data.get(CONF_BUDGET_SOURCE_MAP) or {}
        )

        typed_group: dict[str, Any] | None = None

        if user_input is not None:
            if INPUT_SECTION in user_input:
                typed_group = dict(user_input[INPUT_SECTION])
            picked = user_input.get(CONF_BUDGET_SOURCE_ENTITY)
            if not picked and self._empty_source_means_fixed:
                # A fixed budget. Only the source goes: the per-state budgets
                # and everything else on this page stay for next time, those
                # of the old source if another was tried on the way here.
                owner = self._source_undo[0] if self._source_undo else entity_id
                self._undo_source_change()
                self._fixed_from = owner or self._fixed_from
                self._config_data.pop(CONF_BUDGET_SOURCE_ENTITY, None)
                self._added_source_states = []
                self._supply_states_stale = False
                return await self._async_return_to_menu()
            delay = user_input.get(CONF_BUDGET_RAISE_DELAY_SECONDS)
            if isinstance(delay, (int, float)):
                self._config_data[CONF_BUDGET_RAISE_DELAY_SECONDS] = int(delay)
            if not picked:
                errors[CONF_BUDGET_SOURCE_ENTITY] = "source_entity_required"
            elif picked != entity_id:
                prefill = self._change_source(entity_id, picked, typed_group)
                added = self._added_source_states
                entity_id = picked
            else:
                result = await self._async_take_budgets(user_input, added, errors)
                if result is not None:
                    return result
                prefill = {
                    state: value
                    for state, value in user_input.items()
                    if state not in _BUDGET_FORM_KEYS
                }
                added = self._added_source_states

        states: list[str] = []
        if entity_id:
            states = await _known_source_states(
                self.hass,
                entity_id,
                [*(self._config_data.get(CONF_BUDGET_SOURCE_MAP) or {}), *added],
            )
        return self.async_show_form(  # type: ignore[attr-defined]
            step_id="budget_states",
            data_schema=_budget_states_schema(
                self._config_data, states, prefill, typed_group
            ),
            errors=errors,
            description_placeholders={
                "budget": str(self._config_data.get(CONF_POWER_BUDGET_WATT)),
            },
        )

    async def _async_take_budgets(
        self, user_input: dict[str, Any], added: list[str], errors: dict[str, str]
    ) -> ConfigFlowResult | None:
        """
        Store the budgets entered for the source's states, or note what is missing.

        Typed-in states get a field of their own and the form comes back;
        otherwise at least one budget is needed, and a switched-on supply
        input meter has to be complete. Nothing is stored until both hold.
        """
        current_mode = _is_current_mode(self._config_data)
        entered = {
            state: _budget_in_unit(value, current_mode=current_mode)
            for state, value in user_input.items()
            if state not in _BUDGET_FORM_KEYS and value not in (None, "")
        }
        new_states = [
            str(value).strip()
            for value in user_input.get(ADD_STATES_FIELD) or []
            if str(value).strip()
        ]
        self._added_source_states = added
        if new_states:
            self._added_source_states = [
                *added,
                *(value for value in new_states if value not in added),
            ]
            return None
        if not entered:
            errors["base"] = "budget_map_required"
            return None
        group = user_input.get(INPUT_SECTION)
        if group is not None:
            error = _input_meter_error(
                self.hass,
                self._config_data.get(CONF_MAIN_POWER_SENSOR),
                group,
                entered,
            )
            if error:
                errors["base"] = error
                return None
            _store_input_meter(self._config_data, group, entered)
        self._config_data[CONF_BUDGET_SOURCE_MAP] = entered
        self._added_source_states = []
        # A source with accepted budgets is meant: nothing may revert it.
        self._source_undo = None
        return await self._async_return_to_menu()


def _amps_settings(
    user_input: Mapping[str, Any],
    *,
    current_mode: bool,
    previous: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """
    Return the appliance's rated current, load type and current sensor.

    The load type and current sensor are on the form only in current mode;
    otherwise what was stored before is kept.
    """
    settings: dict[str, Any] = {}
    rated = user_input.get(CONF_RATED_CURRENT)
    if isinstance(rated, int | float) and rated > 0:
        settings[CONF_RATED_CURRENT] = round(float(rated), 1)
    source = user_input if current_mode else (previous or {})
    if source.get(CONF_LOAD_TYPE) in LOAD_TYPES:
        settings[CONF_LOAD_TYPE] = source[CONF_LOAD_TYPE]
    if source.get(CONF_CURRENT_SENSOR):
        settings[CONF_CURRENT_SENSOR] = str(source[CONF_CURRENT_SENSOR])
    return settings


def _process_sensor_input(
    hass: HomeAssistant,
    user_input: dict[str, Any],
    *,
    current_mode: bool = False,
    previous: Mapping[str, Any] | None = None,
) -> tuple[dict[str, str], dict[str, Any] | None]:
    """
    Process and validate sensor input.

    Args:
        hass: Home Assistant instance.
        user_input: User input dictionary.
        current_mode: Whether the entry measures in amps.
        previous: The appliance's stored settings, when editing one.

    Returns:
        Tuple of (errors dict, processed sensor config or None if errors).

    """
    errors: dict[str, str] = {}

    sensor_entity_id = user_input.get(CONF_ENTITY_ID)
    appliance_entity_id = user_input.get(CONF_APPLIANCE)
    custom_name = user_input.get(CONF_NAME)

    if not sensor_entity_id:
        errors[CONF_ENTITY_ID] = "select_sensor_required"
    if not appliance_entity_id:
        errors[CONF_APPLIANCE] = "select_appliance_required"

    if errors:
        return errors, None

    sensor_entity_id_str = str(sensor_entity_id)
    appliance_entity_id_str = str(appliance_entity_id)

    friendly_name = _get_friendly_name_for_entity(
        hass, appliance_entity_id_str
    ) or _get_friendly_name_for_entity(hass, sensor_entity_id_str)
    if custom_name:
        name_to_use = str(custom_name)
    elif friendly_name:
        name_to_use = friendly_name
    else:
        name_to_use = sensor_entity_id_str

    device_cooldown = user_input.get(CONF_DEVICE_COOLDOWN)
    if device_cooldown is not None and device_cooldown < 0:
        device_cooldown = None

    importance_value = user_input.get(CONF_IMPORTANCE, DEFAULT_IMPORTANCE)
    importance = (
        int(importance_value)
        if isinstance(importance_value, (int, float))
        else DEFAULT_IMPORTANCE
    )

    sensor_config: dict[str, Any] = {
        CONF_ENTITY_ID: sensor_entity_id_str,
        CONF_NAME: name_to_use,
        CONF_IMPORTANCE: importance,
        CONF_APPLIANCE: appliance_entity_id_str,
    }

    if device_cooldown is not None:
        sensor_config[CONF_DEVICE_COOLDOWN] = int(device_cooldown)

    nominal_power = user_input.get(CONF_NOMINAL_POWER_WATT)
    if isinstance(nominal_power, (int, float)) and nominal_power > 0:
        sensor_config[CONF_NOMINAL_POWER_WATT] = int(nominal_power)

    sensor_config.update(
        _amps_settings(user_input, current_mode=current_mode, previous=previous)
    )
    if (
        user_input.get(CONF_POWER_DRAW_MODE) == POWER_DRAW_RATED
        and CONF_RATED_CURRENT not in sensor_config
    ):
        return {CONF_RATED_CURRENT: "rated_current_required"}, None
    sensor_config[CONF_POWER_DRAW_MODE] = resolve_power_draw_mode(user_input)
    if (
        sensor_config[CONF_POWER_DRAW_MODE] == POWER_DRAW_FIXED
        and CONF_NOMINAL_POWER_WATT not in sensor_config
    ):
        return {CONF_NOMINAL_POWER_WATT: "fixed_power_required"}, None

    return errors, sensor_config


STEP_ADD_SENSOR_SCHEMA: vol.Schema = vol.Schema(
    {
        vol.Required(CONF_ENTITY_ID): _get_power_sensor_selector(),
        vol.Optional(CONF_NAME): TextSelector(TextSelectorConfig()),
        vol.Required(CONF_IMPORTANCE, default=DEFAULT_IMPORTANCE): NumberSelector(
            NumberSelectorConfig(min=1, max=10, mode=NumberSelectorMode.SLIDER)
        ),
        vol.Required(CONF_APPLIANCE): _get_appliance_selector(),
        vol.Required(
            CONF_POWER_DRAW_MODE, default=DEFAULT_POWER_DRAW_MODE
        ): _power_draw_mode_selector(),
        vol.Optional(
            CONF_NOMINAL_POWER_WATT, default=DEFAULT_NOMINAL_POWER_WATT
        ): _nominal_power_selector(),
        vol.Optional(CONF_DEVICE_COOLDOWN, default=-1): NumberSelector(
            NumberSelectorConfig(
                min=-1,
                max=3600,
                step=1,
                mode=NumberSelectorMode.BOX,
                unit_of_measurement="s",
            )
        ),
    }
)


class PowerLoadBalancerConfigFlow(_BudgetStatesStep, ConfigFlow, domain=DOMAIN):
    """
    Handle a config flow for Power Load Balancer.

    This class manages the initial setup flow for the integration,
    guiding users through main sensor configuration and appliance setup.
    """

    VERSION: int = 1
    MINOR_VERSION: int = 3
    _config_data: dict[str, Any]

    async def async_step_user(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """
        Start with the main settings; appliances are added afterwards.

        Each appliance is its own subentry, added from the integration page
        once the balancer exists, and notifications are set in its options.
        """
        if not hasattr(self, "_config_data"):
            self._config_data = {}
        return await self.async_step_edit_main_sensor(user_input)

    async def _async_create(self) -> ConfigFlowResult:
        """Create the entry from the collected settings."""
        return self.async_create_entry(
            title="Power Load Balancer", data=self._config_data
        )

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls,
        config_entry: ConfigEntry,  # noqa: ARG003
    ) -> dict[str, type[ConfigSubentryFlow]]:
        """Each appliance the balancer may switch is a subentry of its entry."""
        return {SUBENTRY_APPLIANCE: ApplianceSubentryFlow}

    @staticmethod
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Provide an options flow handler for editing existing configuration."""
        return PowerLoadBalancerOptionsFlow(config_entry)

    async def async_step_edit_main_sensor(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """
        Show form to add or edit the main sensor configuration.

        Args:
            user_input: User input from the form, or None on first display.

        Returns:
            ConfigFlowResult with form or directing to next step.

        """
        _LOGGER.debug(
            "Opening config flow step: async_step_edit_main_sensor, user_input=%s",
            user_input,
        )
        errors: dict[str, str] = {}
        note = ""
        if user_input is not None:
            errors, note = _store_main_sensor_input(
                self._config_data, dict(user_input), self.hass
            )
            if not errors and not note:
                if _wants_variable_budget(dict(user_input)):
                    return await self.async_step_budget_states()
                return await self._async_create()

        return self.async_show_form(
            step_id="edit_main_sensor",
            data_schema=_main_sensor_schema(self._config_data, with_budget_mode=True),
            errors=errors,
            description_placeholders={"note": _unit_note(note)},
        )

    async def _async_return_to_menu(self) -> ConfigFlowResult:
        """Return to the menu after the per-state budget form."""
        return await self._async_create()


class PowerLoadBalancerOptionsFlow(_BudgetStatesStep, OptionsFlow):
    """
    Options flow to reconfigure Power Load Balancer after initial setup.

    It covers the balancer's own settings. Appliances are subentries, edited
    from the integration page.
    """

    _empty_source_means_fixed = True

    def __init__(self, config_entry: ConfigEntry) -> None:
        """
        Initialize PowerLoadBalancerOptionsFlow.

        Args:
            config_entry: The existing configuration entry to modify.

        """
        self._config_entry = config_entry
        data_source = {
            **config_entry.data,
            **config_entry.options,
        }
        self._config_data: dict[str, Any] = deepcopy(dict(data_source))
        # Importances changed in the shed order table, by subentry id. Held
        # here like every other setting in this flow and written on Save.
        self._importances: dict[str, int] = {}

    async def async_step_init(
        self, _user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """
        Show the settings menu.

        Appliances are added, edited and deleted elsewhere: each is a
        subentry with its own row on the integration page, and its own
        balancing switch. Here they are listed in shed order, and only their
        importance can be changed, to reorder them side by side. The menu
        says which pages hold changes that Save has not stored yet.
        """
        return self.async_show_menu(
            step_id="init",
            menu_options=[
                "edit_main_sensor",
                "budget_states",
                "edit_notifications",
                "battery",
                "appliances",
                "finish",
            ],
            description_placeholders={
                "changes": _changes_line(
                    self.hass,
                    self._config_entry,
                    self._config_data,
                    self._importances,
                ),
            },
        )

    async def async_step_appliances(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """
        Show every appliance in shed order, each with its importance box.

        A submit that changed a value shows the table again in the new order,
        so the reordering can be checked before it is kept; a submit with
        nothing moved goes back to the menu. Nothing is written until Save.
        """
        entry = self._config_entry
        fields = _importance_fields(entry, self._importances)
        if user_input is not None:
            moved = False
            for label, subentry_id in fields.items():
                value = user_input.get(label)
                if not isinstance(value, (int, float)):
                    continue
                current = self._importances.get(
                    subentry_id, importance_of(entry.subentries[subentry_id].data)
                )
                if int(value) != current:
                    self._importances[subentry_id] = int(value)
                    moved = True
            if not moved:
                return await self.async_step_init()
            fields = _importance_fields(entry, self._importances)

        # A box per appliance, not a slider: a slider puts its label on a
        # line of its own and takes three times the height, and the table
        # above already shows where each value sits. Optional so no field is
        # starred; a box left empty keeps its value.
        schema = {
            vol.Optional(
                label,
                default=int(
                    self._importances.get(
                        subentry_id, importance_of(entry.subentries[subentry_id].data)
                    )
                ),
            ): NumberSelector(
                NumberSelectorConfig(min=1, max=10, step=1, mode=NumberSelectorMode.BOX)
            )
            for label, subentry_id in fields.items()
        }
        return self.async_show_form(
            step_id="appliances",
            data_schema=vol.Schema(schema),
            description_placeholders={
                "rows": _appliance_rows(
                    entry,
                    self._importances,
                    _restore_size_text(self.hass, entry),
                    _global_cooldown(self._config_data),
                ),
            },
        )

    async def async_step_finish(
        self, _user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """
        Save the settings.

        The configuration lives in data alone (see async_migrate_entry);
        options stay empty. Changed importances go to their subentries in the
        same save, and the whole save reloads the balancer once.
        """
        entry = self._config_entry
        manager = self.hass.config_entries
        writes: list[Callable[[], bool]] = []
        for subentry_id, importance in self._importances.items():
            subentry = entry.subentries.get(subentry_id)
            if subentry is None or importance_of(subentry.data) == importance:
                continue
            writes.append(
                partial(
                    manager.async_update_subentry,
                    entry,
                    subentry,
                    data={**subentry.data, CONF_IMPORTANCE: importance},
                )
            )
        data = deepcopy(self._config_data)
        for key in _ENTITY_OWNED_KEYS:
            if key in entry.data:
                data[key] = entry.data[key]
            else:
                data.pop(key, None)
        writes.append(
            partial(
                manager.async_update_entry,
                entry,
                data=data,
                options={},
            )
        )
        _write_with_one_reload(self.hass, entry, writes)
        return self.async_create_entry(title="", data={})

    async def async_step_edit_notifications(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """
        Show the notification settings.

        These belong beside the balancer's own settings rather than inside the
        main sensor form: they say nothing about which meter is read or what
        the ceiling is, and burying them under an unrelated heading is why
        they were hard to find.
        """
        errors: dict[str, str] = {}
        prefill = self._config_data
        if user_input is not None:
            errors = _validate_notify_options(user_input)
            if not errors:
                _store_notify_options(self._config_data, user_input)
                return await self.async_step_init()
            # Re-show what was just submitted rather than what was saved, so a
            # rejected form does not throw the choices away.
            prefill = dict(self._config_data)
            _store_notify_options(prefill, user_input)

        return self.async_show_form(
            step_id="edit_notifications",
            data_schema=vol.Schema(_notify_schema_fields(self.hass, prefill)),
            errors=errors,
        )

    async def async_step_battery(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """
        Show the battery protection settings.

        Only what is set once lives here: whether the feature exists, which
        sensor is the battery, and which states mean a supply carries the
        house. The cutoff and the on/off are entities on the device, since
        they are what gets changed from day to day.
        """
        errors: dict[str, str] = {}
        prefill = self._config_data
        if user_input is not None:
            staged = deepcopy(self._config_data)
            errors = _store_battery_options(staged, user_input)
            if not errors:
                self._config_data = staged
                return await self.async_step_init()
            prefill = staged

        source: str | None = self._config_data.get(CONF_BUDGET_SOURCE_ENTITY)
        states = (
            await _known_source_states(self.hass, source, _supply_states(prefill))
            if source
            else []
        )
        return self.async_show_form(
            step_id="battery",
            data_schema=_battery_schema(self._config_data, states, prefill),
            errors=errors,
            description_placeholders={
                "margin": str(BATTERY_RESTORE_MARGIN_PERCENT),
                "dwell": str(BATTERY_ARMING_SECONDS),
                "default_cutoff": str(DEFAULT_BATTERY_CUTOFF_PERCENT),
                "min_cutoff": str(BATTERY_CUTOFF_MIN_PERCENT),
                "max_cutoff": str(BATTERY_CUTOFF_MAX_PERCENT),
            },
        )

    async def async_step_edit_main_sensor(
        self, user_input: dict[str, object] | None = None
    ) -> ConfigFlowResult:
        """
        Show form to edit the main sensor and power budget.

        Args:
            user_input: User input from the form, or None on first display.

        Returns:
            ConfigFlowResult with form or directing to next step.

        """
        _LOGGER.debug(
            "Opening options flow step: async_step_edit_main_sensor, user_input=%s",
            user_input,
        )
        errors: dict[str, str] = {}
        note = ""
        if user_input is not None:
            errors, note = _store_main_sensor_input(
                self._config_data, dict(user_input), self.hass
            )
            if not errors and not note:
                return await self.async_step_init()

        return self.async_show_form(
            step_id="edit_main_sensor",
            data_schema=_main_sensor_schema(self._config_data, with_budget_mode=False),
            errors=errors,
            description_placeholders={"note": _unit_note(note)},
        )

    async def _async_return_to_menu(self) -> ConfigFlowResult:
        """
        Return to the menu after the per-state budget form.

        By way of the battery page when the budget's source has changed and
        battery protection is on: which of the new source's states mean a
        supply has to be chosen again.
        """
        if self._supply_states_stale:
            self._supply_states_stale = False
            if self._config_data.get(CONF_BATTERY_PROTECTION):
                return await self.async_step_battery()
        return await self.async_step_init()


class ApplianceSubentryFlow(ConfigSubentryFlow):
    """
    Add or edit one appliance the balancer may switch.

    Each appliance is a subentry, so it is listed on the integration page with
    its own edit and delete instead of behind a dropdown. Its unique id is the
    appliance entity, which keeps one appliance from being added twice.
    Whether it is balanced at all is its switch, not part of this form, so
    that it can be flipped from a dashboard or an automation.
    """

    def _appliance_taken(self, appliance: str, own_id: str | None = None) -> bool:
        """Return True if another subentry already balances this appliance."""
        return any(
            subentry.unique_id == appliance and subentry.subentry_id != own_id
            for subentry in self._get_entry().subentries.values()
        )

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Add an appliance."""
        errors: dict[str, str] = {}
        current_mode = _is_current_mode(self._get_entry().data)
        if user_input is not None:
            errors, appliance = _process_sensor_input(
                self.hass, user_input, current_mode=current_mode
            )
            if appliance is not None:
                if self._appliance_taken(appliance[CONF_APPLIANCE]):
                    errors[CONF_APPLIANCE] = "appliance_already_configured"
                else:
                    return self.async_create_entry(
                        title=appliance[CONF_NAME],
                        data={**appliance, CONF_BALANCING_ENABLED: True},
                        unique_id=appliance[CONF_APPLIANCE],
                    )
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(
                    {
                        **STEP_ADD_SENSOR_SCHEMA.schema,
                        **_amps_fields({}, current_mode=current_mode),
                    }
                ),
                user_input or {},
            ),
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Edit an appliance; its balancing switch keeps its position."""
        subentry = self._get_reconfigure_subentry()
        errors: dict[str, str] = {}
        current_mode = _is_current_mode(self._get_entry().data)
        if user_input is not None:
            errors, appliance = _process_sensor_input(
                self.hass,
                user_input,
                current_mode=current_mode,
                previous=subentry.data,
            )
            if appliance is not None:
                if self._appliance_taken(
                    appliance[CONF_APPLIANCE], subentry.subentry_id
                ):
                    errors[CONF_APPLIANCE] = "appliance_already_configured"
                else:
                    return self.async_update_and_abort(
                        self._get_entry(),
                        subentry,
                        title=appliance[CONF_NAME],
                        unique_id=appliance[CONF_APPLIANCE],
                        data={
                            **appliance,
                            CONF_BALANCING_ENABLED: subentry.data.get(
                                CONF_BALANCING_ENABLED, True
                            ),
                        },
                    )
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=_build_sensor_edit_schema(
                dict(subentry.data) if user_input is None else user_input,
                current_mode=current_mode,
            ),
            errors=errors,
        )
