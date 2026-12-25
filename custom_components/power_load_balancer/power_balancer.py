"""
Core balancing logic for the Power Load Balancer integration.

This module contains the PowerLoadBalancer class which manages power monitoring,
appliance control, and automatic load balancing based on a configured power budget.
"""

from __future__ import annotations

import logging
import math
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.components.media_player.const import MediaPlayerEntityFeature
from homeassistant.const import CONF_ENTITY_ID
from homeassistant.core import Context, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.device_registry import async_get as async_get_device_registry
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from homeassistant.util import dt

if TYPE_CHECKING:
    import asyncio
    from collections.abc import Callable

    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

from .appliance_controller import ApplianceController
from .balancing_engine import BalancingCallbacks, BalancingEngine
from .battery_guard import (
    RELEASE,
    RELEASED_BY_LEVEL,
    RELEASED_BY_SUPPLY,
    SWEEP,
    TRIP,
    BatteryGuard,
    battery_level,
    clamp_cutoff,
)
from .clock import monotonic, wall_time
from .const import (
    BATTERY_RETRY_MAX_SKIPS,
    CONF_ALL_APPLIANCES,
    CONF_APPLIANCE,
    CONF_BALANCER_ENABLED,
    CONF_BALANCING_ENABLED,
    CONF_BATTERY_ARMED,
    CONF_BATTERY_CUTOFF_PERCENT,
    CONF_BATTERY_ENTITY,
    CONF_BATTERY_PROTECTION,
    CONF_BATTERY_SUPPLY_STATES,
    CONF_BUDGET_RAISE_DELAY_SECONDS,
    CONF_BUDGET_SOURCE_ENTITY,
    CONF_BUDGET_SOURCE_MAP,
    CONF_COOLDOWN_SECONDS,
    CONF_CURRENT_SENSOR,
    CONF_FALLBACK_VOLTAGE,
    CONF_INPUT_CHECK,
    CONF_INPUT_METER_SENSOR,
    CONF_INPUT_METER_STATES,
    CONF_MAIN_POWER_SENSOR,
    CONF_MEASURE_UNIT,
    CONF_OUTPUT_LIMIT_AMPS,
    CONF_POWER_BUDGET_WATT,
    CONF_POWER_SENSORS,
    CONF_SUSTAINED_DURATION_SECONDS,
    CONF_SUSTAINED_ENABLED,
    CONF_SUSTAINED_THRESHOLD_PERCENT,
    CONF_VOLTAGE_SENSOR,
    CURRENT_UNITS,
    DEFAULT_BATTERY_CUTOFF_PERCENT,
    DEFAULT_BUDGET_RAISE_DELAY_SECONDS,
    DEFAULT_COOLDOWN_SECONDS,
    DEFAULT_FALLBACK_VOLTAGE,
    DEFAULT_SUSTAINED_DURATION_SECONDS,
    DEFAULT_SUSTAINED_ENABLED,
    DEFAULT_SUSTAINED_THRESHOLD_PERCENT,
    DEVICE_MANUFACTURER,
    DEVICE_MODEL,
    DOMAIN,
    DRAW_STORE_SAVE_DELAY_SECONDS,
    DRAW_STORE_VERSION,
    ENTITY_HEALTH_SWEEP_SECONDS,
    ISSUE_TRANSLATION_KEY_DEVICE_NOT_CONTROLLABLE,
    ISSUE_TRANSLATION_KEY_DEVICE_UNAVAILABLE,
    LEARN_RUNNING_FLOOR_WATT,
    MEASURE_CURRENT,
    METER_STALE_SECONDS,
    NON_BINARY_ACTIVE_STATE_DOMAINS,
    NOT_REGISTERED_TRANSLATION_KEYS,
    NOTIFY_BUDGET,
    NOTIFY_PROBLEM,
    NOTIFY_RESTORE,
    NOTIFY_SHED,
    POWER_TICK_SWEEP_SECONDS,
    RECORD_ONLY,
    RESTORE_MARGIN_FRACTION,
    RESTORE_UNKNOWN_SIZE_FRACTION,
    SHED_LANDING_SECONDS,
    SHED_RETRY_MAX_SECONDS,
    SHED_RETRY_SECONDS,
    SHED_STORE_VERSION,
    SHED_VERIFY_GRACE_SECONDS,
    SUSTAINED_DISARM_GRACE_SECONDS,
    SUSTAINED_ESCALATION_DWELL_SECONDS,
    SUSTAINED_ESCALATION_WINDOW_SECONDS,
    UNAVAILABLE_DEBOUNCE_SECONDS,
    UNSHED_EPISODE_END_SECONDS,
    UNSHED_NOTICE_SECONDS,
    appliance_control_issue_id,
    draw_store_key,
    shed_store_key,
)
from .context_logger import ContextLogger
from .entity_health import EntityHealth, classify_entity
from .event_dispatcher import BalancerEventDispatcher
from .exceptions import ConfigurationError
from .notify_channels import (
    resolve_notify_channels,
    resolve_notify_services,
)
from .power_monitor import PowerMonitor
from .shed_landing import LandingHolds
from .units import UnitModel

_LOGGER = logging.getLogger(__name__)
AVAILABILITY_EVENT_HISTORY_SIZE = 100
UNAVAILABLE_ENTITY_ISSUE_PREFIX = "balancing_entity_unavailable"
NOT_REGISTERED_ENTITY_ISSUE_PREFIX = "balancing_entity_not_registered"
NON_CONTROLLABLE_ENTITY_ISSUE_PREFIX = "balancing_entity_not_controllable"


class PowerLoadBalancer:
    """
    Core class for managing power load balancing.

    This class coordinates the power monitor, appliance controller, and balancing engine
    to automatically turn off appliances when power exceeds the budget and restore them
    when power headroom allows.

    Attributes:
        hass: Home Assistant instance.
        entry: Configuration entry for this integration.

    """

    hass: HomeAssistant
    entry: ConfigEntry
    _config_data: dict[str, Any]
    _event_log_sensor: Any
    _device_id: str | None
    _main_power_sensor_entity_id: str
    _monitored_sensors: list[dict[str, Any]]
    _power_budget: float
    _main_power_sensor_unsub: Callable[[], None] | None
    _monitored_sensors_unsub: Callable[[], None] | None
    _appliance_unsub: Callable[[], None] | None
    _power_monitor: PowerMonitor
    _appliance_controller: ApplianceController
    _balancing_engine: BalancingEngine
    _was_over_budget: bool
    _sustained_enabled: bool
    _sustained_threshold_percent: int
    _sustained_duration_seconds: int
    _sustained_since: float | None
    _last_sustained_shed_at: float | None
    _sustained_check_unsub: Callable[[], None] | None
    _reported_sustained_failure: bool
    _below_arm_since: float | None
    _dip_read: bool
    _landing_check_unsub: Callable[[], None] | None
    _unshed_notice_unsub: Callable[[], None] | None
    _unshed_reported: bool
    _not_over_since: float | None
    _unavailable_entities: dict[str, dict[str, Any]]
    _not_registered_entities: set[str]
    _availability_events: list[dict[str, Any]]
    _non_controllable_media_players: set[str]
    _enabled: bool
    _skip_reloads: int

    def __init__(  # noqa: PLR0915
        self,
        hass: HomeAssistant,
        config_data: dict[str, Any],
        entry: ConfigEntry,
    ) -> None:
        """
        Initialize the PowerLoadBalancer.

        Args:
            hass: Home Assistant instance.
            config_data: Configuration data dictionary.
            entry: Configuration entry for this integration.

        """
        self.hass = hass
        self.entry = entry
        self._config_data = config_data
        self._event_log_sensor = None
        self._device_id = None
        self._main_power_sensor_unsub = None
        self._monitored_sensors_unsub = None
        self._appliance_unsub = None
        self._was_over_budget = False
        self._unavailable_entities = {}
        self._not_registered_entities = set()
        self._health_sweep_unsub: Callable[[], None] | None = None
        self._health_started_unsub: Callable[[], None] | None = None
        self._availability_events = []
        self._non_controllable_media_players = set()
        self._enabled = config_data.get(CONF_BALANCER_ENABLED) is not False
        self._skip_reloads = 0

        self._main_power_sensor_entity_id = config_data[CONF_MAIN_POWER_SENSOR]
        self._monitored_sensors = config_data.get(CONF_POWER_SENSORS, [])
        self._all_appliances: list[dict[str, Any]] = config_data.get(
            CONF_ALL_APPLIANCES, self._monitored_sensors
        )
        self._appliance_listeners: list[Callable[[], None]] = []
        self._units = UnitModel(
            current_mode=config_data.get(CONF_MEASURE_UNIT) == MEASURE_CURRENT,
            fallback_voltage=float(
                config_data.get(CONF_FALLBACK_VOLTAGE) or DEFAULT_FALLBACK_VOLTAGE
            ),
        )
        self._voltage_sensor: str | None = (
            config_data.get(CONF_VOLTAGE_SENSOR) or None
            if self._units.current_mode
            else None
        )
        self._voltage_unsub: Callable[[], None] | None = None
        self._current_sensors_unsub: Callable[[], None] | None = None
        self._power_budget = self._units.budget(config_data[CONF_POWER_BUDGET_WATT])
        self._global_cooldown_seconds = config_data.get(
            CONF_COOLDOWN_SECONDS, DEFAULT_COOLDOWN_SECONDS
        )
        self._sustained_enabled = bool(
            config_data.get(CONF_SUSTAINED_ENABLED, DEFAULT_SUSTAINED_ENABLED)
        )
        self._sustained_threshold_percent = int(
            config_data.get(
                CONF_SUSTAINED_THRESHOLD_PERCENT,
                DEFAULT_SUSTAINED_THRESHOLD_PERCENT,
            )
        )
        self._sustained_duration_seconds = int(
            config_data.get(
                CONF_SUSTAINED_DURATION_SECONDS,
                DEFAULT_SUSTAINED_DURATION_SECONDS,
            )
        )
        self._sustained_since = None
        self._last_sustained_shed_at = None
        self._sustained_check_unsub = None
        self._reported_sustained_failure = False
        self._below_arm_since = None
        self._dip_read = False
        self._landing_check_unsub = None
        self._unshed_notice_unsub = None
        self._unshed_reported = False
        self._not_over_since = None
        self._unverified_sheds: set[str] = set()
        self._estimate_cuts: dict[str, float] = {}
        self._seen_valid: set[str] = set()
        self._shed_failures: dict[str, tuple[int, float]] = {}
        # A shed whose turn-off failed and that may still land: when it failed,
        # why it was sent, and what the appliance drew (`_take_late_shed`).
        self._late_sheds: dict[str, tuple[float, str, float]] = {}
        self._last_tick_sweep: float | None = None
        self._meter_stale = False
        self._meter_stale_announced = False
        self._meter_seen = False
        self._budget_lowered_at: float | None = None
        self._budget_entity: Any = None
        self._budget_source_entity: str | None = (
            config_data.get(CONF_BUDGET_SOURCE_ENTITY) or None
        )
        source_map = config_data.get(CONF_BUDGET_SOURCE_MAP) or {}
        self._budget_source_map: dict[str, float] = (
            {
                str(state): self._units.budget(watts)
                for state, watts in source_map.items()
                if isinstance(watts, int | float) and watts > 0
            }
            if isinstance(source_map, dict)
            else {}
        )
        self._budget_raise_delay = int(
            config_data.get(
                CONF_BUDGET_RAISE_DELAY_SECONDS, DEFAULT_BUDGET_RAISE_DELAY_SECONDS
            )
        )
        self._budget_source_unsub: Callable[[], None] | None = None
        self._budget_raise_unsub: Callable[[], None] | None = None
        self._budget_raise_target: float | None = None
        self._budget_raise_due: str | None = None
        self._budget_raise_state = ""
        # The budget the source names now, and since when. A state with no
        # budget in between (unavailable) is not another supply.
        self._budget_named: tuple[float, float] | None = None
        self._input_sensor: str | None = None
        self._input_states: frozenset[str] = frozenset()
        self._output_limit = 0.0
        self._input_unsub: Callable[[], None] | None = None
        self._input_pass_handle: asyncio.Handle | None = None
        self._deferred_pass_wanted = False
        self._input_holds = LandingHolds()
        self._input_owed: dict[str, tuple[float, float]] = {}
        self._input_seen = False
        self._input_lost = False
        self._input_lost_announced = False
        self._configure_input_meter(config_data)
        self._battery_entity: str | None = (
            config_data.get(CONF_BATTERY_ENTITY) or None
            if config_data.get(CONF_BATTERY_PROTECTION)
            else None
        )
        supply_states = config_data.get(CONF_BATTERY_SUPPLY_STATES)
        self._battery_supply_states: frozenset[str] = (
            frozenset(str(state) for state in supply_states if isinstance(state, str))
            if isinstance(supply_states, list)
            else frozenset()
        )
        self._battery_guard: BatteryGuard | None = (
            BatteryGuard(
                cutoff=clamp_cutoff(
                    config_data.get(CONF_BATTERY_CUTOFF_PERCENT),
                    DEFAULT_BATTERY_CUTOFF_PERCENT,
                ),
                armed=bool(config_data.get(CONF_BATTERY_ARMED, True)),
            )
            if self._battery_entity
            else None
        )
        self._battery_supply: bool | None = None
        self._battery_told: set[str] = set()
        self._battery_failed: dict[str, tuple[int, int]] = {}
        self._battery_shed_task: asyncio.Task[None] | None = None
        self._battery_unsub: Callable[[], None] | None = None
        self._battery_check_unsub: Callable[[], None] | None = None
        self._pending_sensor: Any = None
        self._event_dispatcher = BalancerEventDispatcher(
            hass,
            config_data["entry_id"],
            notify_services=resolve_notify_services(config_data),
            channels=resolve_notify_channels(config_data),
        )

        self._power_monitor = PowerMonitor(
            hass,
            self._main_power_sensor_entity_id,
            self._monitored_sensors,
            self._power_budget,
            self._units,
        )
        self._appliance_controller = ApplianceController(
            hass,
            self._monitored_sensors,
            self._global_cooldown_seconds,
            self._event_dispatcher,
        )
        self._appliance_controller.power_of = self._measured_power_for_appliance
        self._appliance_controller.meter_paused = self._check_meter_stale
        self._appliance_controller.units = self._units
        self._draw_store: Store[dict[str, Any]] | None = None
        self._last_draw_save: float | None = None
        self._balancing_engine = BalancingEngine(
            hass, self._monitored_sensors, self._power_budget
        )
        self._balancing_engine.fmt = self._units.fmt
        self._apply_effective_budget()

        monitored_sensor_ids = [
            sensor.get(CONF_ENTITY_ID, "unknown") for sensor in self._monitored_sensors
        ]
        _LOGGER.info(
            "PowerLoadBalancer initialized with monitored sensors: %s",
            monitored_sensor_ids,
        )

    async def async_setup(self) -> None:
        """
        Set up the listeners and create entities.

        Initializes state tracking, registers event listeners for power sensors
        and appliances, and creates the device registry entry.
        """
        _LOGGER.debug("Setting up PowerLoadBalancer listeners and entities")

        device_registry = async_get_device_registry(self.hass)
        device_entry = device_registry.async_get_or_create(
            config_entry_id=self._config_data["entry_id"],
            identifiers={(DOMAIN, self._config_data["entry_id"])},
            name="Power Load Balancer",
            manufacturer=DEVICE_MANUFACTURER,
            model=DEVICE_MODEL,
        )
        self._device_id = getattr(device_entry, "id", None)

        self._power_monitor.initialize_power_tracking()

        self._initialize_controllability_tracking()
        store: Store[dict[str, Any]] = Store(
            self.hass,
            SHED_STORE_VERSION,
            shed_store_key(self._config_data["entry_id"]),
        )
        try:
            saved = await store.async_load() or {}
        except Exception:
            _LOGGER.exception("Could not read the saved shed record; ignoring it")
            saved = {}
        self._appliance_controller.attach_store(store)
        self._draw_store = Store(
            self.hass,
            DRAW_STORE_VERSION,
            draw_store_key(self._config_data["entry_id"]),
        )
        try:
            self._appliance_controller.learner.load(await self._draw_store.async_load())
        except Exception:
            _LOGGER.exception("Could not read the learned draws; starting afresh")
        self._appliance_controller.learner.forget_except(
            {
                str(sensor[CONF_APPLIANCE])
                for sensor in self._all_appliances
                if sensor.get(CONF_APPLIANCE)
            }
        )
        self._clear_issues_of_unbalanced_appliances()
        if not isinstance(saved, dict):
            saved = {}
        held = saved.get("battery_hold")
        if self._battery_guard is not None and isinstance(held, str) and held:
            # Held for the battery before the restart. Between the cutoff and
            # the level that ends the hold, nothing else says so, and the
            # appliances would come back to drain it to the cutoff once more.
            # Set before the adoptions below: each queues a save of the record
            # as it stands, and one taken before the hold wrote it back empty.
            self._battery_guard.held = True
            self._appliance_controller.battery_hold = held
        source_target = self._saved_source_budget(saved.get("budget_source"))
        self._adopt_appliances_already_shed()
        appliances = saved.get("appliances")
        self._adopt_saved_sheds(appliances if isinstance(appliances, dict) else {})
        if source_target is not None:
            # After the adoptions, as a source reading after a start always
            # was: what was adopted keeps its cooldown when the budget rises.
            self.set_power_budget(source_target)

        _LOGGER.debug("PowerLoadBalancer setup complete.")

    def _adopt_on_sight(self, entity_id: str, old_state: Any, new_state: Any) -> None:
        """
        Take back an appliance that comes back reporting itself shed.

        At startup a tank that is still unavailable cannot say it is shed,
        and one that was unavailable when the balancer let go kept its shed
        flag. Only an appliance not yet seen with a valid state since setup
        is taken, as the startup adoption would have: one that was seen and
        later comes back from unavailable switches nothing, and one shed by
        hand is left to whoever shed it.
        """
        if entity_id in self._seen_valid:
            return
        if new_state is not None and new_state.state not in ("unknown", "unavailable"):
            self._seen_valid.add(entity_id)
        if (
            not self._enabled
            or (
                old_state is not None
                and old_state.state not in ("unknown", "unavailable")
            )
            or self._appliance_controller.is_appliance_balanced_off(entity_id)
            or not self._appliance_controller.state_reports_shed(entity_id, new_state)
        ):
            return
        self._appliance_controller.mark_appliance_balanced_off(
            entity_id, "adopted: appliance came back reporting it is shed"
        )
        _LOGGER.info(
            "Adopted %s: it came back reporting itself shed, so the balancer "
            "will restore it when there is headroom",
            entity_id,
        )

    def _saved_source_budget(self, record: object) -> float | None:
        """
        Return the budget of the supply last in force before the restart.

        The source entity reads unknown after a restart until its integration
        has seen the supply, and the budget used to stay on the stored figure
        meanwhile: whatever was last typed, which no supply may have. The
        lowest budget instead would shed on every restart made on the
        utility. The record is kept in the controller from here on, so a save
        made before the source reports does not drop it.
        """
        if not self._budget_source_entity or not isinstance(record, dict):
            return None
        state = record.get("state")
        if record.get("entity_id") != self._budget_source_entity or not isinstance(
            state, str
        ):
            return None
        target = self._budget_source_map.get(state)
        if target is None:
            return None
        self._appliance_controller.budget_source = {
            "entity_id": self._budget_source_entity,
            "state": state,
        }
        _LOGGER.info(
            "Starting on the budget of %s, the supply last in force, until %s reports",
            state,
            self._budget_source_entity,
        )
        return target

    def _adopt_appliances_already_shed(self) -> None:
        """
        Take back ownership of appliances still reporting themselves shed.

        Which appliances the balancer had shed is held in memory, but the shed
        itself lives in the appliance and survives a restart or a reload of
        this entry. Without this the two drift apart: the appliance stays
        suppressed while the balancer no longer knows it can restore it, so
        nothing ever releases it.
        """
        for sensor_config in self._monitored_sensors:
            entity_id = sensor_config.get(CONF_APPLIANCE)
            if not isinstance(entity_id, str):
                continue
            state = self.hass.states.get(entity_id)
            if state is not None and state.state not in ("unknown", "unavailable"):
                self._seen_valid.add(entity_id)
            if not self._appliance_controller.is_appliance_shed(entity_id):
                continue

            self._appliance_controller.mark_appliance_balanced_off(
                entity_id, "adopted at startup: appliance reports it is shed"
            )
            _LOGGER.info(
                "Adopted %s: it reports itself shed, so the balancer will "
                "restore it when there is headroom",
                entity_id,
            )

    def _adopt_saved_sheds(self, saved: dict[str, Any]) -> None:
        """
        Take back appliances the saved record says the balancer had shed.

        Plain "off" does not say who turned an appliance off, so the record is
        the only evidence. An appliance that is running again was taken back by
        someone and is left alone; one that is still off, or not loaded yet,
        is held off and restored when there is headroom.
        """
        configured = {s.get(CONF_APPLIANCE) for s in self._monitored_sensors}
        for entity_id, record in saved.items():
            if entity_id not in configured or not isinstance(record, dict):
                continue
            controller = self._appliance_controller
            if controller.is_appliance_balanced_off(entity_id):
                controller.adopt_saved_record(entity_id, record, mark=False)
                continue
            if self._state_is_drawing(entity_id, self.hass.states.get(entity_id)):
                continue
            controller.adopt_saved_record(entity_id, record)
            _LOGGER.info(
                "Adopted %s from the saved shed record; it will be restored "
                "when there is headroom",
                entity_id,
            )

    @callback
    def async_start_listening(self) -> None:
        """
        Register the state-change listeners that drive balancing.

        Kept separate from async_setup so the entity platforms (and the
        Enabled switch's restored state in particular) are fully set up
        before any event can trigger a shed. Without this split, a balancer
        the user had disabled could shed during the startup window between
        listener registration and the switch restoring its 'off' state.
        """
        self._main_power_sensor_unsub = async_track_state_change_event(
            self.hass,
            self._main_power_sensor_entity_id,
            self._handle_power_sensor_state_change,
        )

        monitored_sensor_entity_ids = [
            s[CONF_ENTITY_ID] for s in self._monitored_sensors
        ]
        if monitored_sensor_entity_ids:
            self._monitored_sensors_unsub = async_track_state_change_event(
                self.hass,
                monitored_sensor_entity_ids,
                self._handle_power_sensor_state_change,
            )

        appliance_entity_ids = [s[CONF_APPLIANCE] for s in self._monitored_sensors]
        if appliance_entity_ids:
            self._appliance_unsub = async_track_state_change_event(
                self.hass,
                appliance_entity_ids,
                self._handle_appliance_state_change,
            )

        self._start_health_tracking()

        if self._voltage_sensor:
            # Taken before the meter is first acted on, so the first decision
            # already uses the voltage the appliances get.
            current = self.hass.states.get(self._voltage_sensor)
            if current is not None and self._units.update_voltage(current.state):
                # The readings taken at setup were counted at the fallback.
                self._power_monitor.refresh_readings()
            self._voltage_unsub = async_track_state_change_event(
                self.hass, self._voltage_sensor, self._handle_voltage_change
            )

        current_sensors = self._current_sensor_map()
        if current_sensors:
            self._current_sensors_unsub = async_track_state_change_event(
                self.hass, list(current_sensors), self._handle_current_sensor_change
            )

        if self._input_sensor is not None:
            self._input_unsub = async_track_state_change_event(
                self.hass, self._input_sensor, self._handle_input_meter_change
            )

        if self._budget_source_entity and self._budget_source_map:
            self._budget_source_unsub = async_track_state_change_event(
                self.hass,
                self._budget_source_entity,
                self._handle_budget_source_change,
            )
            # The supply in force now decides the budget from the start; a
            # restart should not wait for the next change of supply.
            current = self.hass.states.get(self._budget_source_entity)
            if current is not None:
                self._apply_source_budget(current.state, immediate=True)

        if self._battery_guard is not None and self._battery_entity:
            watched = [self._battery_entity]
            if self._battery_supply_states and self._budget_source_entity:
                watched.append(self._budget_source_entity)
            self._battery_unsub = async_track_state_change_event(
                self.hass, watched, self._handle_battery_input_change
            )
            self._evaluate_battery()

        _LOGGER.debug("PowerLoadBalancer listeners registered.")

    @callback
    def _handle_voltage_change(self, event: Any) -> None:
        """
        Keep the voltage the appliances get; an unbelievable one is ignored.

        Balancing reads it between events, so one pass always uses one
        voltage.
        """
        new_state = event.data.get("new_state")
        if new_state is not None and self._units.update_voltage(new_state.state):
            self._power_monitor.refresh_readings()

    def _current_sensor_map(self) -> dict[str, str]:
        """Return each appliance current sensor with its power sensor."""
        if not self._units.current_mode:
            return {}
        return {
            str(sensor[CONF_CURRENT_SENSOR]): str(sensor[CONF_ENTITY_ID])
            for sensor in self._monitored_sensors
            if sensor.get(CONF_CURRENT_SENSOR) and sensor.get(CONF_ENTITY_ID)
        }

    @callback
    def _handle_current_sensor_change(self, event: Any) -> None:
        """
        Take an appliance's current reading when it moves on its own.

        A cloud current sensor can report minutes after the power sensor it
        belongs to, which then has nothing new to say. Without this the
        appliance kept the draw worked out when its watts last changed.
        """
        power_sensor = self._current_sensor_map().get(event.data.get("entity_id"))
        if power_sensor is None:
            return
        self._power_monitor.refresh_readings(power_sensor)
        self._request_pass()

    @callback
    def _handle_budget_source_change(self, event: Any) -> None:
        """Follow the supply named by the budget source entity."""
        new_state = event.data.get("new_state")
        if new_state is not None:
            self._apply_source_budget(new_state.state, immediate=False)

    def _cancel_budget_raise(self) -> None:
        """Drop a pending budget rise, if any."""
        self._budget_raise_target = None
        self._budget_raise_due = None
        if self._budget_raise_unsub is not None:
            self._budget_raise_unsub()
            self._budget_raise_unsub = None
            self._refresh_budget_entity()

    def _note_source_in_force(self, source_state: str) -> None:
        """Save the supply whose budget is in force, for the next start."""
        if self._budget_source_entity:
            before = self._appliance_controller.budget_source
            self._appliance_controller.set_budget_source(
                self._budget_source_entity, source_state
            )
            if self._appliance_controller.budget_source != before:
                self._refresh_budget_entity()

    def _refresh_budget_entity(self) -> None:
        """Let the budget number show a change of supply or of a raise waiting."""
        if self._budget_entity is not None and self._budget_entity.hass is not None:
            self._budget_entity.async_write_ha_state()

    def budget_attributes(self) -> dict[str, Any]:
        """
        Return the supply whose budget is in force, and a raise still waiting.

        Read-only. Without them, a low budget because the source flipped
        looked the same as one because the generator was on. The due time is
        a timestamp, not a countdown, so it is recorded once per raise.
        """
        source = self._appliance_controller.budget_source
        target = self._budget_raise_target
        attributes: dict[str, Any] = {
            "budget_source": source.get("state") if source else None,
            "pending_raise_to": (
                round(self._units.to_display(target), 1) if target is not None else None
            ),
            "raise_due_at": self._budget_raise_due,
        }
        if self._input_sensor is not None:
            # Only where a supply input meter is set up: every other
            # install keeps the attributes it had.
            attributes["judged_on"] = (
                "supply input" if self._input_judgement() is not None else "whole house"
            )
        return attributes

    def _apply_source_budget(self, source_state: str, *, immediate: bool) -> None:
        """
        Set the budget for a supply, lowering at once and raising after a wait.

        A state the map does not name (unknown, unavailable, a supply nobody
        configured) leaves the budget as it is rather than guessing. A raise
        already waiting keeps its timer whatever higher budget is named next,
        and lands on the lowest one named since it began: every supply seen in
        that time allows it. A new wait for each let two supplies that take
        turns faster than the delay hold the generator's budget for as long as
        they did. What the source names by then, if higher, follows once it
        has itself been named for the whole delay.
        """
        target = self._budget_source_map.get(source_state)
        if target is None:
            _LOGGER.debug(
                "Budget source reports %s, which has no budget; keeping %s W",
                source_state,
                self._power_budget,
            )
            return

        if self._budget_named is None or self._budget_named[0] != target:
            self._budget_named = (target, monotonic())

        if target == self._power_budget:
            self._cancel_budget_raise()
            self._take_supply(source_state)
            return

        if immediate or target < self._power_budget or self._budget_raise_delay <= 0:
            self._cancel_budget_raise()
            self._take_supply(source_state, target)
            return

        waiting = self._budget_raise_target
        if self._budget_raise_unsub is None or waiting is None:
            self._start_budget_raise(source_state, target, self._budget_raise_delay)
        elif target <= waiting:
            self._budget_raise_state = source_state
            if target < waiting:
                self._budget_raise_target = target
                self._refresh_budget_entity()

    def _start_budget_raise(
        self, source_state: str, target: float, delay: float
    ) -> None:
        """Wait before a higher budget is put in force."""

        @callback
        def _raise(_now: Any) -> None:
            landed = self._budget_raise_target
            self._budget_raise_unsub = None
            self._budget_raise_target = None
            self._budget_raise_due = None
            self._take_supply(self._budget_raise_state, landed)
            self._follow_named_budget()

        self._budget_raise_state = source_state
        self._budget_raise_unsub = async_call_later(self.hass, delay, _raise)
        self._budget_raise_target = target
        due = dt.utcnow() + timedelta(seconds=delay)
        self._budget_raise_due = due.replace(microsecond=0).isoformat()
        self._refresh_budget_entity()

    def _follow_named_budget(self) -> None:
        """
        Go on to the budget the source names now, after a raise to a lower one.

        No event need come for it: the source may have named it for minutes.
        It waits for what is left of its own delay.
        """
        if self._budget_named is None or not self._budget_source_entity:
            return
        target, since = self._budget_named
        state = self.hass.states.get(self._budget_source_entity)
        if (
            state is None
            or target <= self._power_budget
            or self._budget_source_map.get(state.state) != target
        ):
            return
        left = self._budget_raise_delay - (monotonic() - since)
        self._start_budget_raise(state.state, target, max(left, 0))

    def _take_supply(self, source_state: str, target: float | None = None) -> None:
        """
        Put a supply's budget in force, if it brings one, and note the supply.

        In the order this always had: the budget, then the supply. With a
        supply input meter set up, the pass the budget asks for runs after
        both (`_request_pass`), so it already judges the reading that
        belongs to the new supply. A change of supply that changes no
        budget asks for a pass of its own when it changes which reading
        is judged: two supplies can share a budget and be judged
        differently.
        """
        judged_on_input = self._on_input
        if target is not None:
            self.set_power_budget(target)
        self._note_source_in_force(source_state)
        if (
            judged_on_input != self._on_input
            and self._main_power_sensor_unsub is not None
        ):
            self._request_pass()

    def register_budget_entity(self, entity: Any) -> None:
        """Register the budget number entity so it shows source-driven changes."""
        self._budget_entity = entity

    @property
    def battery_protection_configured(self) -> bool:
        """Return whether battery protection is set up, armed or not."""
        return self._battery_guard is not None

    @property
    def battery_armed(self) -> bool:
        """Return whether battery protection is switched on."""
        return self._battery_guard is not None and self._battery_guard.armed

    @property
    def battery_cutoff(self) -> float:
        """Return the battery level, in percent, that turns everything off."""
        if self._battery_guard is None:
            return float(DEFAULT_BATTERY_CUTOFF_PERCENT)
        return self._battery_guard.cutoff

    def set_battery_armed(self, armed: bool) -> None:  # noqa: FBT001
        """Switch battery protection on or off; off gives back what it holds."""
        if self._battery_guard is None:
            return
        self._battery_guard.armed = armed
        self._evaluate_battery()
        self._refresh_pending_sensor()

    def set_battery_cutoff(self, cutoff: float) -> None:
        """Move the cutoff, and with it the level that ends a hold."""
        if self._battery_guard is None:
            return
        self._battery_guard.cutoff = clamp_cutoff(cutoff, self._battery_guard.cutoff)
        self._evaluate_battery()
        self._refresh_pending_sensor()

    def persist_setting(self, key: str, value: Any) -> None:
        """
        Keep a setting changed from an entity, without reloading the entry.

        The balancer already runs on the new value; the entry only has to
        remember it for the next start.
        """
        new_data = {**self.entry.data, key: value}
        new_options = dict(self.entry.options)
        if key in new_options:
            # Only an entry not yet migrated still keeps settings there.
            new_options[key] = value
        self.skip_next_reload()
        if not self.hass.config_entries.async_update_entry(
            self.entry, data=new_data, options=new_options
        ):
            # Nothing changed, so no listener ran to use the skip up.
            self.cancel_skip_reload()

    def _supply_carries_house(self) -> bool | None:
        """
        Return whether a supply, not the battery, carries the house.

        The budget source entity names the supply. A state that says nothing
        (unknown, unavailable, the entity not loaded yet) leaves the last
        answer standing, as it leaves the budget. None until it has said
        something once: after a restart the battery sensor can be back
        before it, and "not known yet" must not read as "on the battery".
        """
        if not self._battery_supply_states or not self._budget_source_entity:
            return False
        state = self.hass.states.get(self._budget_source_entity)
        if state is not None and state.state not in ("unknown", "unavailable"):
            self._battery_supply = state.state in self._battery_supply_states
        return self._battery_supply

    @callback
    def _handle_battery_input_change(self, _event: Any) -> None:
        """Look again when the battery level or the supply changes."""
        self._evaluate_battery()

    @callback
    def _handle_battery_check_timer(self, _now: Any) -> None:
        """Look again once the arming dwell may have run out."""
        self._battery_check_unsub = None
        self._evaluate_battery()

    @callback
    def _evaluate_battery(self, *, rebalance: bool = True) -> None:
        """
        Start or end the hold battery protection puts on the house.

        A battery that sits at one level sends no event, so a dwell under way
        is finished by a timer. With rebalance off the caller is the balance
        pass itself, which goes on to restore what a release has just freed.
        """
        guard = self._battery_guard
        if guard is None or not self._battery_entity:
            return
        if self._battery_check_unsub is not None:
            self._battery_check_unsub()
            self._battery_check_unsub = None

        now = monotonic()
        if not self._enabled:
            # A balancer switched off holds nothing, for the battery either.
            if guard.stand_down():
                self._appliance_controller.set_battery_hold(None)
            return

        state = self.hass.states.get(self._battery_entity)
        level = battery_level(state.state) if state is not None else None
        supply = self._supply_carries_house()
        if supply is None and not guard.held:
            # What carries the house is not known yet: as good as no reading.
            level = None
        outcome = guard.evaluate(level, supply=bool(supply), now=now)
        if outcome in (TRIP, SWEEP) and level is not None:
            self._battery_trip(level, again=outcome == SWEEP)
        elif outcome == RELEASE:
            self._battery_release(level, rebalance=rebalance)

        wait = guard.seconds_to_next_look(now)
        if wait is not None:
            # Turning an appliance off changes its state, which runs this
            # again from inside the trip above and may have left a timer.
            if self._battery_check_unsub is not None:
                self._battery_check_unsub()
            self._battery_check_unsub = async_call_later(
                self.hass, max(wait, 1.0), self._handle_battery_check_timer
            )

    def _battery_wait_text(self) -> str:
        """Say what a house held for the battery is waiting for."""
        guard = self._battery_guard
        level = guard.restore_level if guard is not None else 0.0
        text = f"waiting for the battery to reach {level:.0f}%"
        if self._battery_supply_states and self._budget_source_entity:
            text += " or a supply to carry the house"
        return text

    def _battery_trip(self, level: float, *, again: bool = False) -> None:
        """
        Turn every balanced appliance that is on off, and hold them off.

        Again is the look taken every further dwell the battery spends at or
        below the cutoff. It finds the appliance whose turn-off failed, and
        the one that came back on with no turn-on to refuse (a plug that
        rejoined the network switched on). Nothing found on, nothing said,
        and an appliance is announced once per hold however often it is
        found.

        What counts is the appliance's state, not the balancer's books: one
        recorded as held off that is on all the same is turned off again.
        """
        guard = self._battery_guard
        if guard is None:
            return
        controller = self._appliance_controller
        reason = (
            f"Battery protection: battery at {level:.0f}% (cutoff {guard.cutoff:.0f}%)"
        )
        if not again:
            # Held before the first appliance goes off: a restore chosen on a
            # reading that lands meanwhile would hand one straight back.
            controller.set_battery_hold(reason)
            self._battery_told.clear()
            self._battery_failed.clear()
        elif self._battery_shed_task is not None and not self._battery_shed_task.done():
            # Still working through the last list; look again next dwell.
            return
        targets = [
            entity_id
            for entity_id in (
                str(sensor_config[CONF_APPLIANCE])
                for sensor_config in self._balancing_engine.shed_candidates(
                    controller.is_appliance_shed, lambda _entity_id: False
                )
            )
            if self._battery_due(entity_id)
        ]
        if again and not targets:
            return
        news = not again or not self._battery_told.issuperset(targets)
        self._battery_told.update(targets)
        if again:
            text = f"{reason}. Found on, turning off {', '.join(targets)}."
        else:
            doing = (
                f"Turning off {', '.join(targets)}" if targets else "No appliance is on"
            )
            text = (
                f"{reason}. {doing}; appliances stay off, {self._battery_wait_text()}."
            )
        if news:
            _LOGGER.warning("%s", text)
        self._event_dispatcher.add_log_entry(
            text, category=NOTIFY_SHED if news else RECORD_ONLY
        )
        if targets:
            self._battery_shed_task = self.hass.async_create_task(
                self._async_battery_shed(targets, reason)
            )
        self._refresh_pending_sensor()

    def _battery_due(self, entity_id: str) -> bool:
        """
        Return whether this look tries an appliance, counting it when not.

        One that would not turn off is tried again at the next look, then
        after ever more skipped looks, up to BATTERY_RETRY_MAX_SKIPS.
        """
        failures, skips = self._battery_failed.get(entity_id, (0, 0))
        if skips <= 0:
            return True
        self._battery_failed[entity_id] = (failures, skips - 1)
        return False

    async def _async_battery_shed(self, targets: list[str], reason: str) -> None:
        """
        Turn off what battery protection found on, one after the other.

        Announced as one event by the caller; each appliance's own line goes
        to the record only.
        """
        for entity_id in targets:
            if not self._appliance_controller.battery_hold:
                return
            state = self.hass.states.get(entity_id)
            if state is None or not self._state_is_drawing(entity_id, state):
                continue
            failures = self._battery_failed.get(entity_id, (0, 0))[0]
            try:
                await self._turn_off_appliance_for_balancing(
                    entity_id,
                    reason,
                    category=RECORD_ONLY,
                    problem_category=RECORD_ONLY if failures else NOTIFY_PROBLEM,
                )
            except Exception as err:  # noqa: BLE001
                # It is tried again while the battery stays low, so only the
                # first failure of a hold is worth a warning and a
                # notification, and the tries grow further apart.
                failures += 1
                self._battery_failed[entity_id] = (
                    failures,
                    min(2 ** (failures - 1) - 1, BATTERY_RETRY_MAX_SKIPS),
                )
                log = _LOGGER.warning if failures == 1 else _LOGGER.debug
                log("Battery protection could not turn off %s: %s", entity_id, err)
            else:
                self._battery_failed.pop(entity_id, None)
        self._refresh_pending_sensor()

    def _battery_release(self, level: float | None, *, rebalance: bool) -> None:
        """End the hold; what it held comes back as any shed appliance does."""
        guard = self._battery_guard
        if guard is None:
            return
        self._appliance_controller.set_battery_hold(None)
        self._battery_told.clear()
        self._battery_failed.clear()
        if guard.released_by == RELEASED_BY_SUPPLY:
            why = "a supply carries the house"
        elif guard.released_by == RELEASED_BY_LEVEL and level is not None:
            why = f"battery back at {level:.0f}%"
        else:
            why = "protection switched off"
        _LOGGER.info("Battery protection ended: %s", why)
        self._event_dispatcher.add_log_entry(
            f"Battery protection ended: {why}. Appliances come back as they fit.",
            category=NOTIFY_RESTORE,
        )
        if rebalance:
            self._request_pass()
        else:
            self._refresh_pending_sensor()

    def _battery_snapshot(self, now: float) -> dict[str, Any]:
        """Return the state of battery protection for diagnostics."""
        guard = self._battery_guard
        if guard is None:
            return {"configured": False}
        state = (
            self.hass.states.get(self._battery_entity) if self._battery_entity else None
        )
        return {
            "configured": True,
            **guard.snapshot(now),
            "level_percent": battery_level(state.state) if state is not None else None,
            "supply_states": sorted(self._battery_supply_states),
            "supply_carries_house": self._battery_supply,
            "hold": self._appliance_controller.battery_hold,
        }

    def _record_availability_event(self, event: dict[str, Any]) -> None:
        """Record an availability event for diagnostics history."""
        self._availability_events.append(event)
        if len(self._availability_events) > AVAILABILITY_EVENT_HISTORY_SIZE:
            self._availability_events = self._availability_events[
                -AVAILABILITY_EVENT_HISTORY_SIZE:
            ]

    def _get_unavailable_issue_id(self, entity_id: str) -> str:
        """Return a stable issue ID for an unavailable balancing entity."""
        sanitized_entity = entity_id.replace(".", "_")
        return (
            f"{UNAVAILABLE_ENTITY_ISSUE_PREFIX}_{self.entry.entry_id}_"
            f"{sanitized_entity}"
        )

    def _get_non_controllable_issue_id(self, entity_id: str) -> str:
        """Return a stable issue ID for a non-controllable appliance."""
        sanitized_entity = entity_id.replace(".", "_")
        return (
            f"{NON_CONTROLLABLE_ENTITY_ISSUE_PREFIX}_{self.entry.entry_id}_"
            f"{sanitized_entity}"
        )

    def _tracked_entities(self) -> list[tuple[str, str]]:
        """Return every entity balancing depends on, with its role."""
        tracked: list[tuple[str, str]] = [
            (self._main_power_sensor_entity_id, "main_power_sensor")
        ]
        tracked.extend(
            (sensor_config[CONF_ENTITY_ID], "power_sensor")
            for sensor_config in self._monitored_sensors
        )
        tracked.extend(
            (sensor_config[CONF_APPLIANCE], "appliance")
            for sensor_config in self._monitored_sensors
        )
        # None of these fails loudly when it dies: the last voltage stays in
        # force, a current reading falls back to watts, and the budget stays
        # that of the supply last named.
        if self._voltage_sensor:
            tracked.append((self._voltage_sensor, "voltage_sensor"))
        tracked.extend(
            (current_sensor, "current_sensor")
            for current_sensor in self._current_sensor_map()
        )
        if self._budget_source_entity:
            tracked.append((self._budget_source_entity, "budget_source"))
        if self._input_sensor:
            # Dead, it only widens what is judged to the whole house.
            tracked.append((self._input_sensor, "input_meter_sensor"))
        if self._battery_entity:
            # A dead battery sensor neither trips nor ends a hold.
            tracked.append((self._battery_entity, "battery_sensor"))
        return tracked

    @callback
    def _evaluate_entity_health(self, *_args: Any) -> None:
        """
        Re-judge every tracked entity and bring its repair notices into line.

        Deliberately a sweep over current state rather than a reaction to
        state edges. A dead entity sends no event to announce that it is still
        dead, and an entity that recovered while listeners were still being
        registered would never send the event that cleared it -- which is how
        a repair for a healthy sensor stayed open for a day. Judging the
        present state every time makes both cases self-correcting.
        """
        for entity_id, entity_type in self._tracked_entities():
            if not isinstance(entity_id, str) or not entity_id:
                continue
            health, state_value = classify_entity(self.hass, entity_id)
            self._apply_entity_health(entity_id, entity_type, health, state_value)
        # A silent meter sends no event, so the periodic sweep is what notices
        # it went quiet.
        if self._enabled:
            self._check_meter_stale()

    def _apply_entity_health(
        self,
        entity_id: str,
        entity_type: str,
        health: EntityHealth,
        state_value: str | None,
    ) -> None:
        """Raise, keep or withdraw the repair notices for one entity."""
        if health is EntityHealth.MISSING:
            self._clear_unavailable_issue(entity_id, entity_type, state_value)
            self._report_not_registered(entity_id, entity_type)
            return

        self._clear_not_registered_issue(entity_id)

        if health in (
            EntityHealth.OK,
            EntityHealth.DISABLED,
            EntityHealth.AWAITING_DISABLED_ENTRY,
        ):
            # Both disabled shapes are somebody's decision -- seasonal heaters
            # get switched off every summer here -- and both come back when
            # the entry is re-enabled, so neither is raised as a fault.
            self._clear_unavailable_issue(entity_id, entity_type, state_value)
            return

        self._report_unavailable(entity_id, entity_type, state_value)

    def _report_unavailable(
        self, entity_id: str, entity_type: str, state_value: str | None
    ) -> None:
        """Track an unavailable entity, raising a repair once it persists."""
        now_iso = dt.utcnow().isoformat(timespec="seconds")
        tracked = self._unavailable_entities.get(entity_id)

        if tracked is None:
            tracked = {
                "entity": entity_id,
                "entity_type": entity_type,
                "state": state_value,
                "first_seen": now_iso,
                "last_seen": now_iso,
                "since": monotonic(),
                "reported": False,
            }
            self._unavailable_entities[entity_id] = tracked
            self._record_availability_event(
                {
                    "timestamp": now_iso,
                    "event": "became_unavailable",
                    "entity": entity_id,
                    "entity_type": entity_type,
                    "state": state_value,
                    "reason": "entity unavailable for balancing",
                }
            )
        else:
            tracked["last_seen"] = now_iso
            tracked["state"] = state_value

        if tracked.get("reported"):
            return
        if monotonic() - float(tracked["since"]) < UNAVAILABLE_DEBOUNCE_SECONDS:
            return

        tracked["reported"] = True
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self._get_unavailable_issue_id(entity_id),
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_TRANSLATION_KEY_DEVICE_UNAVAILABLE,
            translation_placeholders={"entity_id": entity_id},
        )
        _LOGGER.warning(
            "Entity %s has been unavailable for balancing for over %s s "
            "(type=%s, state=%s)",
            entity_id,
            UNAVAILABLE_DEBOUNCE_SECONDS,
            entity_type,
            state_value,
        )

    def _clear_unavailable_issue(
        self, entity_id: str, entity_type: str, state_value: str | None
    ) -> None:
        """Withdraw an unavailability notice once the entity is usable again."""
        # The appliance controller raises its own notice when a service call
        # finds the appliance missing, under an id nothing else cleared; a
        # usable entity withdraws it here too.
        ir.async_delete_issue(self.hass, DOMAIN, appliance_control_issue_id(entity_id))
        tracked = self._unavailable_entities.pop(entity_id, None)
        if tracked is None:
            return

        self._record_availability_event(
            {
                "timestamp": dt.utcnow().isoformat(timespec="seconds"),
                "event": "restored",
                "entity": entity_id,
                "entity_type": entity_type,
                "state": state_value,
                "unavailable_since": tracked.get("first_seen"),
                "reason": "entity restored for balancing",
            }
        )
        ir.async_delete_issue(
            self.hass, DOMAIN, self._get_unavailable_issue_id(entity_id)
        )
        if tracked.get("reported"):
            _LOGGER.info(
                "Entity %s is available again for balancing (type=%s, state=%s)",
                entity_id,
                entity_type,
                state_value,
            )

    def _report_not_registered(self, entity_id: str, entity_type: str) -> None:
        """Flag an entity that the configuration names but that does not exist."""
        if entity_id in self._not_registered_entities:
            return
        self._not_registered_entities.add(entity_id)
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self._get_not_registered_issue_id(entity_id),
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=NOT_REGISTERED_TRANSLATION_KEYS[entity_type],
            translation_placeholders={"entity_id": entity_id},
        )
        _LOGGER.warning(
            "Entity %s is configured for balancing (type=%s) but is not in the "
            "entity registry; balancing cannot use it until the configuration "
            "names an entity that exists",
            entity_id,
            entity_type,
        )

    def _clear_not_registered_issue(self, entity_id: str) -> None:
        """Withdraw a not-registered notice once the entity exists."""
        if entity_id not in self._not_registered_entities:
            return
        self._not_registered_entities.discard(entity_id)
        ir.async_delete_issue(
            self.hass, DOMAIN, self._get_not_registered_issue_id(entity_id)
        )

    def _get_not_registered_issue_id(self, entity_id: str) -> str:
        """Return a stable issue ID for an entity that does not exist."""
        sanitized_entity = entity_id.replace(".", "_")
        return (
            f"{NOT_REGISTERED_ENTITY_ISSUE_PREFIX}_{self.entry.entry_id}_"
            f"{sanitized_entity}"
        )

    def _start_health_tracking(self) -> None:
        """
        Begin judging entity availability, once Home Assistant is up.

        Nothing is judged during startup: every entity is briefly unavailable
        then, and integrations come back in their own time, so evaluating
        early manufactures a repair for each balanced entity that happens to
        be slow. The sweep then keeps running, because an entity that stays
        down never sends another event.
        """

        @callback
        def _begin(_event: Any = None) -> None:
            self._evaluate_entity_health()
            self._health_sweep_unsub = async_track_time_interval(
                self.hass,
                self._evaluate_entity_health,
                timedelta(seconds=ENTITY_HEALTH_SWEEP_SECONDS),
            )

        self._health_started_unsub = async_at_started(self.hass, _begin)

    def _clear_unavailable_entity_issues(self) -> None:
        """Delete all outstanding Repairs issues this balancer raised."""
        for entity_id in list(self._unavailable_entities):
            ir.async_delete_issue(
                self.hass,
                DOMAIN,
                self._get_unavailable_issue_id(entity_id),
            )
        for entity_id in list(self._not_registered_entities):
            ir.async_delete_issue(
                self.hass,
                DOMAIN,
                self._get_not_registered_issue_id(entity_id),
            )
        self._not_registered_entities.clear()

    def _clear_non_controllable_entity_issues(self) -> None:
        """Delete all outstanding Repairs issues for non-controllable entities."""
        for entity_id in list(self._non_controllable_media_players):
            ir.async_delete_issue(
                self.hass,
                DOMAIN,
                self._get_non_controllable_issue_id(entity_id),
            )

    def _is_media_player_controllable(self, state: Any) -> bool:
        """Return True if a media player supports turn on/off."""
        supported_features = state.attributes.get("supported_features", 0)
        return bool(
            supported_features
            & (MediaPlayerEntityFeature.TURN_ON | MediaPlayerEntityFeature.TURN_OFF)
        )

    def _update_media_player_controllability(self, entity_id: str, state: Any) -> None:
        """Create or clear repairs for non-controllable media players."""
        if not entity_id.startswith("media_player."):
            return

        if state is None:
            return

        if self._is_media_player_controllable(state):
            if entity_id in self._non_controllable_media_players:
                ir.async_delete_issue(
                    self.hass,
                    DOMAIN,
                    self._get_non_controllable_issue_id(entity_id),
                )
                self._non_controllable_media_players.discard(entity_id)
            return

        if entity_id in self._non_controllable_media_players:
            return

        self._non_controllable_media_players.add(entity_id)
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self._get_non_controllable_issue_id(entity_id),
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_TRANSLATION_KEY_DEVICE_NOT_CONTROLLABLE,
            translation_placeholders={"entity_id": entity_id},
        )

    def _initialize_controllability_tracking(self) -> None:
        """Create initial Repairs issues for non-controllable media players."""
        for sensor_config in self._monitored_sensors:
            entity_id = sensor_config.get(CONF_APPLIANCE)
            if not isinstance(entity_id, str):
                continue
            state = self.hass.states.get(entity_id)
            self._update_media_player_controllability(entity_id, state)

    async def async_cleanup(self) -> None:
        """
        Clean up the PowerLoadBalancer and unsubscribe from events.

        Cancels all scheduled tasks and clears internal state.
        """
        logger = ContextLogger(_LOGGER, "cleanup").new_operation(
            "power_balancer_cleanup"
        )

        try:
            logger.debug("Starting PowerLoadBalancer cleanup")

            if self._main_power_sensor_unsub:
                logger.debug("Unsubscribing from main power sensor events")
                self._main_power_sensor_unsub()
                self._main_power_sensor_unsub = None

            if self._monitored_sensors_unsub:
                logger.debug("Unsubscribing from monitored sensor events")
                self._monitored_sensors_unsub()
                self._monitored_sensors_unsub = None

            if self._appliance_unsub:
                logger.debug("Unsubscribing from appliance events")
                self._appliance_unsub()
                self._appliance_unsub = None

            for listener in (
                "_budget_source_unsub",
                "_input_unsub",
                "_voltage_unsub",
                "_current_sensors_unsub",
                "_battery_unsub",
                "_battery_check_unsub",
                "_landing_check_unsub",
                "_unshed_notice_unsub",
            ):
                unsub = getattr(self, listener)
                if unsub:
                    unsub()
                    setattr(self, listener, None)
            self._cancel_budget_raise()
            self._cancel_input_pass()
            self._forget_input_sheds()
            self._budget_entity = None

            self._enabled = False
            self._cancel_sustained_check()
            self._event_dispatcher.async_dismiss_persistent()
            self._power_monitor.clear_tracking()
            await self._appliance_controller.async_flush_store()
            if self._draw_store is not None:
                await self._draw_store.async_save(
                    self._appliance_controller.learner.snapshot()
                )
                self._draw_store = None
            self._appliance_controller.cleanup()
            self._clear_unavailable_entity_issues()
            self._clear_non_controllable_entity_issues()
            self._unavailable_entities.clear()
            self._not_registered_entities.clear()
            self._availability_events.clear()
            for unsub in (self._health_sweep_unsub, self._health_started_unsub):
                if unsub is not None:
                    unsub()
            self._health_sweep_unsub = None
            self._health_started_unsub = None
            self._non_controllable_media_players.clear()
            self._event_log_sensor = None
            self._pending_sensor = None

            logger.info("PowerLoadBalancer cleanup completed successfully")

        except Exception as exc:
            logger.exception("Error during PowerLoadBalancer cleanup")
            msg = f"Failed to cleanup PowerLoadBalancer: {exc}"
            raise ConfigurationError(
                msg,
                details={"error": str(exc)},
            ) from exc

    @property
    def device_id(self) -> str | None:
        """Return the device ID."""
        return self._device_id

    @property
    def enabled(self) -> bool:
        """Return whether the balancer is enabled."""
        return self._enabled

    def set_enabled(self, enabled: bool) -> None:
        """Set the enabled state of the balancer."""
        self._enabled = enabled
        self._reset_sustained_tracking()
        self._cancel_unshed_notice()
        self._unshed_reported = False
        self._not_over_since = None
        self._unverified_sheds.clear()
        self._evaluate_battery()
        self._refresh_pending_sensor()
        _LOGGER.info("Power Load Balancer %s", "enabled" if enabled else "disabled")

    def _reset_sustained_tracking(self) -> None:
        """Fully reset the sustained-load tracking state."""
        self._sustained_since = None
        self._last_sustained_shed_at = None
        self._reported_sustained_failure = False
        self._below_arm_since = None
        self._cancel_sustained_check()

    def _cancel_sustained_check(self) -> None:
        """Cancel a pending time-based sustained-load re-check, if any."""
        if self._sustained_check_unsub is not None:
            self._sustained_check_unsub()
            self._sustained_check_unsub = None

    def _schedule_sustained_check(self, delay_seconds: float) -> None:
        """
        Schedule a time-based re-evaluation of the sustained-load state.

        State-change events alone cannot expire the dwell timer when the
        main sensor reading flat-lines (no state change means no event), so
        whenever the tracker is armed a wall-clock callback re-runs the
        balance check shortly after the dwell would elapse.
        """
        self._cancel_sustained_check()
        self._sustained_check_unsub = async_call_later(
            self.hass,
            max(delay_seconds, 1.0),
            self._handle_sustained_check_timer,
        )

    @callback
    def _handle_sustained_check_timer(self, _now: Any) -> None:
        """Re-run the balance check when the sustained dwell may have elapsed."""
        self._sustained_check_unsub = None
        self.async_check_and_balance()

    def _cancel_unshed_notice(self) -> None:
        """Stop waiting to report an overload with nothing left to shed."""
        if self._unshed_notice_unsub is not None:
            self._unshed_notice_unsub()
            self._unshed_notice_unsub = None

    def _pause_unshed_tracking(self) -> None:
        """Note that the load is not known to be over the budget from here on."""
        self._cancel_unshed_notice()
        if self._not_over_since is None:
            self._not_over_since = monotonic()

    def _unshed_episode_open(self) -> bool:
        """
        Return True while an overload already reported is not over yet.

        It is over once no pass has found the load over the budget for
        UNSHED_EPISODE_END_SECONDS. A meter that went dark brings no pass
        and counts the same: an overload after a long outage is a new one.
        """
        return self._unshed_reported and (
            self._not_over_since is None
            or monotonic() - self._not_over_since < UNSHED_EPISODE_END_SECONDS
        )

    def _track_unshed_overload(self, *, over_budget: bool, shed: bool) -> None:
        """
        Follow an overload the balancer has nothing left to shed for.

        Before v2.6.0 only the milder sustained rule said it: past the full
        budget there was a log line and no notice, so nobody was told to
        switch something off by hand. It is said after
        UNSHED_NOTICE_SECONDS in which every pass was over the budget and
        found nothing to shed, by a timer: a meter that goes on reading
        the same brings no pass. A shed starts the wait again, the
        episode does not end with it.
        """
        if not over_budget:
            self._pause_unshed_tracking()
            return
        self._unshed_reported = self._unshed_episode_open()
        self._not_over_since = None
        if shed or self._unshed_reported:
            self._cancel_unshed_notice()
        elif self._unshed_notice_unsub is None:
            self._unshed_notice_unsub = async_call_later(
                self.hass, UNSHED_NOTICE_SECONDS, self._handle_unshed_notice_timer
            )

    @callback
    def _handle_unshed_notice_timer(self, _now: Any) -> None:
        """Report the overload: no pass since the first has said otherwise."""
        self._unshed_notice_unsub = None
        self._unshed_reported = True
        message = (
            f"Unable to shed: {self._load_text(self.get_total_house_power())} is "
            f"over the budget of {self._limit_text(against_full=True)} and has "
            f"been for {UNSHED_NOTICE_SECONDS} s, with no appliance left to shed"
        )
        if self._on_input and self._input_lost:
            # The whole house against the supply's budget: right for shedding,
            # which must be on the safe side, and not proof of an overload.
            message += (
                " (judged on the whole house: the supply input cannot be read, "
                "so the supply itself may be within its limit)"
            )
        _LOGGER.warning(message)
        self._event_dispatcher.add_log_entry(message, category=NOTIFY_PROBLEM)

    def _schedule_landing_check(self) -> None:
        """
        Look at the reading again once the shed just sent has had its time.

        A shed no meter shows is held off the reading for
        SHED_LANDING_SECONDS. Only a pass acts on that time running out,
        and a meter that goes on reading the same brings none: the house
        would stay over its budget until some reading moved. A later shed
        moves the look on; the holds before it have run out by then too.
        """
        if self._landing_check_unsub is not None:
            self._landing_check_unsub()
        self._landing_check_unsub = async_call_later(
            self.hass, SHED_LANDING_SECONDS + 1, self._handle_landing_check_timer
        )

    @callback
    def _handle_landing_check_timer(self, _now: Any) -> None:
        """
        Judge the reading again, where it is one from after the shed.

        Whether a shed is still held is not asked: a hold past its time
        goes with the first look at the judged load, and that need not
        have been a pass. A meter that reports more slowly than
        SHED_LANDING_SECONDS, or only what changes, can still be showing
        the house from before the shed, and the next appliance would go
        for that. Its next change is waited for.
        """
        self._landing_check_unsub = None
        meters = [self._main_power_sensor_entity_id]
        if self._input_sensor is not None and self._input_judgement() is not None:
            meters.append(self._input_sensor)
        states = [self.hass.states.get(meter) for meter in meters]
        if all(
            state is not None
            and wall_time() - state.last_reported_timestamp < SHED_LANDING_SECONDS
            for state in states
        ):
            self.async_check_and_balance()

    @property
    def power_budget(self) -> float:
        """Return the current power budget in engine units."""
        return self._power_budget

    def reference_size(self, appliance: str) -> float:
        """Return an appliance's size while off, in engine units at this voltage."""
        return self._appliance_controller.get_reference_power(appliance)

    @property
    def units(self) -> UnitModel:
        """Return the unit the balancer counts in and its conversions."""
        return self._units

    @property
    def effective_budget(self) -> float:
        """
        Return the operating ceiling the balancer keeps the load under.

        With sustained-load shedding enabled this is the configured
        percentage of the power budget; otherwise it equals the budget.
        Turn-on vetoes and restorations are all evaluated against this
        value so the balancer never restores an appliance into a load
        level that would immediately re-trigger shedding.
        """
        if self._sustained_enabled:
            return self._power_budget * self._sustained_threshold_percent / 100.0
        return float(self._power_budget)

    def _apply_effective_budget(self) -> None:
        """Propagate the current effective budget to sub-components."""
        effective_budget = self.effective_budget
        self._power_monitor.set_effective_budget(effective_budget)
        self._balancing_engine.set_effective_budget(effective_budget)

    def set_power_budget(self, budget: float) -> None:
        """Set the power budget and propagate to sub-components."""
        if budget == self._power_budget:
            return
        old_budget = self._power_budget
        self._power_budget = budget
        self._power_monitor.set_power_budget(budget)
        self._balancing_engine.set_power_budget(budget)
        self._apply_effective_budget()
        _LOGGER.info(
            "Power budget updated to %s (effective budget %s)",
            self._units.fmt(budget),
            self._units.fmt(self.effective_budget),
        )
        self._event_dispatcher.add_log_entry(
            f"Power budget changed from {self._units.fmt(old_budget)} to "
            f"{self._units.fmt(budget)} "
            f"(effective {self._units.fmt(self.effective_budget)})",
            category=NOTIFY_BUDGET,
        )

        if budget > old_budget:
            self._appliance_controller.reset_cooldown_escalation()
        if budget < old_budget:
            self._budget_lowered_at = monotonic()
        elif self._budget_lowered_at is not None:
            # What the lower budget shed can come back as soon as it fits:
            # the cooldown guards against chatter on the load, and this was
            # the source changing, not the load. A brief switch to the
            # generator otherwise kept a tank off for a whole cooldown.
            released = self._appliance_controller.expire_cooldowns_since(
                self._budget_lowered_at
            )
            self._budget_lowered_at = None
            if released:
                _LOGGER.info(
                    "Budget raised; %s may be restored without waiting out a cooldown",
                    ", ".join(released),
                )

        if self._budget_entity is not None and self._budget_entity.hass is not None:
            self._budget_entity.async_write_ha_state()

        # Act on the new budget now rather than at the next meter reading.
        if self._main_power_sensor_unsub is not None:
            self._request_pass()

    def skip_next_reload(self) -> None:
        """
        Let the next write to the config entry pass without a reload.

        Arm it right before a write and disarm it (cancel_skip_reload) when
        the write changed nothing: an unchanged write calls no listener, and
        a skip left armed swallowed the reload of the next real change.
        Counted, so a batch of writes can each carry one.
        """
        self._skip_reloads += 1

    def cancel_skip_reload(self) -> None:
        """Disarm a skip whose write changed nothing."""
        self._skip_reloads = max(self._skip_reloads - 1, 0)

    def consume_skip_reload(self) -> bool:
        """Return True, once per armed skip, when a write should not reload."""
        if self._skip_reloads <= 0:
            return False
        self._skip_reloads -= 1
        return True

    async def async_disable_and_restore(self) -> None:
        """Disable balancing and restore all balanced-off appliances."""
        self._enabled = False
        self._reset_sustained_tracking()
        # Ends a battery hold: everything held is handed back below.
        self._evaluate_battery(rebalance=False)
        self._refresh_pending_sensor()
        _LOGGER.info(
            "Power Load Balancer disabled, restoring all balanced-off appliances"
        )

        balanced_off = self._appliance_controller.get_balanced_off_appliances()
        for entity_id in balanced_off:
            self._appliance_controller.cancel_scheduled_turn_on(entity_id)
            try:
                restored = await self._appliance_controller.turn_on_appliance_service(
                    entity_id, "Balancer disabled - restoring appliance"
                )
            except Exception:
                _LOGGER.exception(
                    "Failed to restore appliance %s during disable", entity_id
                )
                restored = False
            if restored:
                self._appliance_controller.remove_from_balanced_off(entity_id)
                continue
            # Kept on the books and in the saved record: enabling the
            # balancer again, or a restart, gives it back by the normal
            # rules. Dropped, a tank kept its shed flag with nothing left to
            # release it.
            self._event_dispatcher.add_log_entry(
                f"Could not give {entity_id} back while disabling; it stays "
                "held until the balancer is enabled again or it is turned on",
                category=NOTIFY_PROBLEM,
            )

    def register_event_log_sensor(self, sensor: Any) -> None:
        """
        Register the event log sensor instance.

        Args:
            sensor: The PowerBalancerLogSensor instance to register.

        """
        self._event_log_sensor = sensor
        self._event_dispatcher.set_sensor(sensor)

    def register_pending_sensor(self, sensor: Any) -> None:
        """Register the sensor that reports queued actions."""
        self._pending_sensor = sensor

    async def _handle_power_sensor_state_change(self, event: Any) -> None:
        """
        Handle state changes for power sensors triggered by Home Assistant events.

        Args:
            event: The state change event from Home Assistant.

        """
        # Which entity moved does not matter: the sweep re-judges all of them,
        # which is what makes a recovery nobody reported still get noticed.
        # A meter ticking along between two valid readings changes nothing
        # the sweep judges, so those ticks run it at most every
        # POWER_TICK_SWEEP_SECONDS; any reading that is, or was, invalid
        # runs it at once.
        old_state = event.data.get("old_state")
        new_state = event.data.get("new_state")
        invalid = ("unknown", "unavailable")
        routine_tick = (
            old_state is not None
            and new_state is not None
            and old_state.state not in invalid
            and new_state.state not in invalid
        )
        now = monotonic()
        if (
            not routine_tick
            or self._last_tick_sweep is None
            or now - self._last_tick_sweep >= POWER_TICK_SWEEP_SECONDS
        ):
            self._last_tick_sweep = now
            self._evaluate_entity_health()

        is_meter = event.data.get("entity_id") == self._main_power_sensor_entity_id

        @callback
        def _after_reading() -> None:
            if is_meter:
                self._appliance_controller.note_meter_reading(
                    self._power_monitor.get_total_house_power()
                )
            self._request_pass()

        await self._power_monitor.handle_power_sensor_state_change(
            event, _after_reading
        )
        self._learn_draw(event)

    async def _handle_appliance_state_change(self, event: Any) -> None:
        """Handle state changes for controllable appliances."""
        entity_id = event.data.get("entity_id")
        old_state = event.data.get("old_state")
        new_state = event.data.get("new_state")
        state_value = new_state.state if new_state is not None else None

        if new_state is None or state_value in ("unknown", "unavailable"):
            self._evaluate_entity_health()
            _LOGGER.debug("Ignoring invalid state for appliance %s", entity_id)
            return

        if isinstance(entity_id, str):
            self._evaluate_entity_health()
            self._update_media_player_controllability(entity_id, new_state)

        _LOGGER.debug(
            "Appliance %s state changed from %s to %s",
            entity_id,
            old_state.state if old_state else None,
            new_state.state,
        )

        self._adopt_on_sight(entity_id, old_state, new_state)
        is_now_active = self._state_is_drawing(entity_id, new_state)
        was_active = self._state_is_drawing(entity_id, old_state)

        if is_now_active and not was_active:
            # An appliance coming back from unavailable, or appearing at
            # startup, was not switched on by anyone: it was running all along
            # and its draw is already in the meter total. Vetoing it would
            # count that draw twice and switch off a running appliance.
            reappeared = old_state is None or old_state.state in (
                "unknown",
                "unavailable",
            )
            await self._handle_appliance_turn_on(entity_id, reappeared=reappeared)
        elif not is_now_active and was_active:
            self._handle_appliance_turn_off(entity_id)
        if not is_now_active:
            self._take_late_shed(entity_id, new_state)

        self._request_pass()

    async def _handle_appliance_turn_on(
        self, entity_id: str, *, reappeared: bool = False
    ) -> None:
        """
        Handle an appliance being turned on.

        The veto below is for people: it sheds an appliance someone switched
        on into a load it does not fit. The balancer's own restores arrive
        here too, and they were already sized against the headroom when they
        were chosen, so they skip it, as does an appliance that only
        reappeared after being unavailable. Nothing is vetoed while the main
        meter cannot be trusted either: the load it would be judged against
        is whatever the meter last said, and a house that has gone quiet
        since would still look full.

        One that only reappeared adds nothing to the estimate either: what it
        draws is in the meter's reading already, and counted on top of it the
        house could look over its budget and a running appliance was shed.
        """
        own_restore = self._appliance_controller.consume_own_restore(entity_id)
        # Held for the battery, nothing comes on: not a person's turn-on, and
        # not a restore of the balancer's own either. One of those can only
        # arrive here if it was on its way when the hold began.
        refused = (
            self._enabled
            and not reappeared
            and bool(self._appliance_controller.battery_hold)
        )
        self._appliance_controller.remove_from_balanced_off(entity_id)
        if not own_restore:
            # A person took the appliance back, so a pending automatic
            # turn-on is moot. When the balancer restored it, that pending
            # turn-on may be the very task making this change, and cancelling
            # it mid-call would drop its logbook entry and notification.
            # Refused, the appliance goes straight back to being held, and
            # keeps the size it was shed with.
            self._appliance_controller.cancel_scheduled_turn_on(
                entity_id, keep_size=refused
            )

        if not self._enabled:
            return

        if refused:
            what = "restore undone" if own_restore else "turn-on vetoed"
            await self._refuse_turn_on(
                entity_id, f"{what}: {self._battery_wait_text()}"
            )
            return

        for sensor_config in self._monitored_sensors:
            if sensor_config.get(CONF_APPLIANCE) == entity_id:
                # On again with its own shed still held off the main meter:
                # its draw has not left that reading, and it is taken as at
                # least the drop held, whatever its sensor shows yet.
                held = self._appliance_controller.shed_held(entity_id)
                power_to_add = max(
                    self._power_monitor.calculate_sensor_power(sensor_config)
                    or self._appliance_controller.get_reference_power(entity_id),
                    held,
                )

                if (
                    not reappeared
                    and not own_restore
                    and not self._check_meter_stale()
                    and self.get_total_house_power() + power_to_add
                    > self.effective_budget
                ):
                    await self._refuse_turn_on(
                        entity_id,
                        "turn-on vetoed: load "
                        f"{self._load_text(self.get_total_house_power())} plus "
                        f"{self._units.fmt(power_to_add)} would exceed the "
                        f"effective budget of "
                        f"{self._limit_text(against_full=False)}",
                    )
                    return

                # It stays on, so its shed lands on no meter any more, and a
                # hold would hide the draw of an appliance that is running.
                # The house is judged at what it was plus the appliance.
                # Ending the hold puts back what the reading still has of
                # its draw, and only the rest is new to the estimate. That is
                # not always the drop held: beside another shed, the meter
                # can have shown this one go.
                held_off = self._shed_pending()
                self._note_shed_in_flight(entity_id, 0)
                if not reappeared or own_restore:
                    self._power_monitor.update_power_estimates(
                        sensor_config, power_to_add
                    )
                    self._power_monitor.reduce_estimated_power(
                        held_off - self._shed_pending()
                    )
                self._request_pass()
                break

    async def _refuse_turn_on(self, entity_id: str, reason: str) -> None:
        """Turn an appliance back off; a call that fails may still land."""
        try:
            await self._appliance_controller.turn_off_appliance(entity_id, reason)
        except Exception:
            # Only just switched on: what it draws is not known yet.
            self._late_sheds[entity_id] = (monotonic(), reason, 0.0)
            raise

    def _handle_appliance_turn_off(self, entity_id: str) -> None:
        """Handle an appliance being turned off."""
        sensor_id = self._appliance_controller.get_sensor_for_appliance(entity_id)

        if (
            not self._appliance_controller.is_appliance_balanced_off(entity_id)
            and sensor_id
        ):
            self._power_monitor.remove_sensor_power(sensor_id)

    @callback
    def get_total_house_power(self, *, against_full: bool = False) -> float:
        """
        Return the load the budget is compared with, less sheds still landing.

        The main meter's house total, or, while the supply in force is one
        judged on its own input, the reading `_judged_load` builds from the
        two meters. `against_full` asks for the one to compare with the
        full budget (the over-budget test); the default is the one for the
        effective budget (sustained load, restores, the turn-on veto). The
        two differ only while a supply is judged on its input.

        A shed sent is not in the meter until the appliance has reacted and
        the meter has reported again; counted meanwhile, one over-budget
        moment shed a second appliance that was not needed.
        """
        return self._judged_load(
            self._power_monitor.get_total_house_power() - self._shed_pending(),
            against_full=against_full,
        )

    def _shed_pending(self) -> float:
        """Return the draw of over-budget sheds the meter does not show yet."""
        return self._appliance_controller.shed_pending_power()

    @callback
    def _restore_load(self) -> float:
        """
        Return the load a restore has to fit beside.

        The judged load, but only while the source entity names, right
        now, the supply whose budget is in force and no raise is waiting.
        Otherwise that supply may simply have dropped out for a moment
        (the entity names another, or reads unknown, or the start is
        still running on the saved supply). Its input reads nothing
        meanwhile, which would look like room for every appliance it had
        shed, each to be shed again when it returns. Such a restore is
        sized against the whole house, as all were before supplies could
        be judged on their input. Sheds and the turn-on veto stay on the
        judged load: the whole house against a generator's budget is the
        false shed this exists to end.

        Nor does a restore take credit for a shed still landing on the
        input. That hold has only the reading to go by and can stand
        for more than is still to come off (a load that arrived under
        it, another shed's landing), and room that is not there would
        bring an appliance back to be shed again. The input as it
        reads is never less than it will be, so this only waits, for
        SHED_LANDING_SECONDS at most.
        """
        if self._input_sensor is not None and (
            self._budget_raise_unsub is not None or not self._supply_named_now()
        ):
            return self._power_monitor.get_total_house_power() - self._shed_pending()
        return self._judged_load(
            self._power_monitor.get_total_house_power() - self._shed_pending(),
            against_full=False,
            input_hold=False,
        )

    def _supply_named_now(self) -> bool:
        """Return whether the source entity names the supply in force right now."""
        source = self._appliance_controller.budget_source
        if not source or not self._budget_source_entity:
            return False
        state = self.hass.states.get(self._budget_source_entity)
        return state is not None and state.state == source.get("state")

    def _configure_input_meter(self, config_data: dict[str, Any]) -> None:
        """
        Take the supply input meter from the configuration, if it is usable.

        Anything missing or contradictory leaves it off, and the balancer
        then judges every supply on the main meter as it always did: the
        feature switched off, power mode, no budget source, no sensor, the
        main meter picked as its own input (which would judge the whole
        house while claiming otherwise), no judged supply that has a
        budget, or no output limit.
        """
        if not self._units.current_mode or not config_data.get(CONF_INPUT_CHECK):
            return
        sensor = config_data.get(CONF_INPUT_METER_SENSOR)
        states = config_data.get(CONF_INPUT_METER_STATES)
        limit = config_data.get(CONF_OUTPUT_LIMIT_AMPS)
        judged = frozenset(
            state
            for state in (states if isinstance(states, list) else [])
            if isinstance(state, str) and state in self._budget_source_map
        )
        problem = None
        if not self._budget_source_entity:
            # A fixed budget: nothing names a supply. Kept for when one does.
            return
        if not isinstance(sensor, str) or not sensor:
            problem = "no input current sensor is set"
        elif sensor == self._main_power_sensor_entity_id:
            problem = "its sensor is the main meter itself"
        elif not judged:
            problem = "none of its supplies has a budget"
        elif (
            isinstance(limit, bool)
            or not isinstance(limit, int | float)
            or not math.isfinite(limit)
            or limit <= 0
        ):
            problem = "no output limit is set"
        if problem is not None:
            _LOGGER.warning(
                "The supply input meter is switched on but not used: %s. "
                "Every supply is judged on the main meter",
                problem,
            )
            return
        self._input_sensor = sensor
        self._input_states = judged
        self._output_limit = self._units.budget(float(limit))

    @property
    def _on_input(self) -> bool:
        """
        Return whether the supply whose budget is in force is judged on its input.

        Read from the supply in force, never from what the source entity
        says now: while a raise waits, the budget is still the previous
        supply's, and so is the reading it is compared with. Following
        the live name would compare the whole house with a generator's
        budget for the length of every raise delay.
        """
        if self._input_sensor is None:
            return False
        source = self._appliance_controller.budget_source
        return (
            bool(source)
            and source.get("entity_id") == self._budget_source_entity
            and source.get("state") in self._input_states
        )

    def _input_reading(self) -> float | None:
        """
        Return the current taken from the supply, in engine units, or None.

        Read when asked, never kept: a kept value would have to be moved
        with every shed and restore, and nothing would correct it while
        the input sits at one value. None for a sensor that is missing,
        unknown, unavailable, not a finite number or silent for
        METER_STALE_SECONDS, the tests the main meter gets, and for one
        that does not say it measures current. The main meter may come
        without a unit and is then taken in the mode's own; this one
        may not: the options flow lets a sensor through that is down
        and shows no unit yet, and 1500 W read as 1500 A would shed
        every appliance. A reading a hair under zero is no current.
        """
        if self._input_sensor is None:
            return None
        state = self.hass.states.get(self._input_sensor)
        if state is None or state.state in ("unknown", "unavailable"):
            return None
        try:
            value = float(state.state)
        except (TypeError, ValueError):
            return None
        if (
            not math.isfinite(value)
            or state.attributes.get("unit_of_measurement") not in CURRENT_UNITS
            or wall_time() - state.last_reported_timestamp > METER_STALE_SECONDS
        ):
            return None
        return max(0.0, self._units.meter(value, state))

    def _input_misreports(self) -> bool:
        """Return whether the input sensor reports a number that is no current."""
        state = self.hass.states.get(self._input_sensor or "")
        if state is None or state.state in ("unknown", "unavailable"):
            return False
        try:
            value = float(state.state)
        except (TypeError, ValueError):
            return False
        return (
            math.isfinite(value)
            and state.attributes.get("unit_of_measurement") not in CURRENT_UNITS
        )

    def _input_judgement(self) -> tuple[float, float] | None:
        """
        Return the input reading and the room up to the output limit, or None.

        None means the whole house is judged against the budget: the
        supply in force is not one judged on its input, its sensor cannot
        be read, or the budget has reached the output limit (typed on the
        budget number). A budget typed that high is a person asking for
        more than the limit, and it is their figure that then stands.
        The room is the output limit less the budget, in engine units.
        """
        if not self._on_input:
            return None
        room = self._output_limit - self._power_budget
        if self._power_budget <= 0 or room <= 0:
            return None
        reading = self._input_reading()
        if reading is None:
            return None
        return reading, room

    def _room(self, room: float, *, against_full: bool) -> float:
        """Return the room for the full budget, or scaled for the effective one."""
        if against_full:
            return room
        return room * self.effective_budget / self._power_budget

    def _judged_load(
        self, main: float, *, against_full: bool, input_hold: bool = True
    ) -> float:
        """
        Return the one number the budget in force is compared with.

        Two limits hold while a supply is judged on its input: the
        current taken from it stays under its budget, and the whole
        house under the output limit. The main meter less the room
        between the two reaches the budget exactly when the whole house
        reaches the output limit, so the larger of that and the input
        reading is over the budget when either limit is passed, and the
        headroom left under the budget is the smaller of the two real
        ones. The engine, the restore fit and the shed hold go on
        working with one reading and one budget.

        Against the effective budget the room is scaled by the same
        percentage, so the sustained rule arms at that percentage of
        each limit. A shed or a restore of X moves the number by at
        most X.

        `input_hold=False` leaves a shed still landing on the input in
        the reading: what a restore is sized on (`_restore_load`).
        """
        judgement = self._input_judgement()
        if judgement is None:
            return main
        reading, room = judgement
        if input_hold:
            reading -= self._input_shed_pending(reading)
        return max(reading, main - self._room(room, against_full=against_full))

    def _note_input_shed(self, entity_id: str, expected_drop: float) -> None:
        """
        Hold a shed's drop off the input reading until the input shows it.

        The controller's hold covers the main meter and ends on the main
        meter's readings. Where the two meters report apart, the main
        meter can show a shed while the input still reads what it did
        before it, and that old reading, over the budget, shed a second
        appliance. So the input gets holds of its own, judged by the
        same rule as the main meter's (`LandingHolds`) on its own
        readings. A drop of 0 forgets the hold, as it does for the main
        meter.

        A shed sent while the input cannot be read is owed its hold
        (`_input_owed`) and gets it at the input's next reading: that
        reading can be from before the appliance reacted, and with
        nothing held it shed one more appliance. The cost: where that
        reading already shows the shed, the hold never sees it land. It
        stands for what is left of its time and takes the drop off
        readings that no longer include it.
        """
        self._input_holds.forget(entity_id)
        self._input_owed.pop(entity_id, None)
        if expected_drop <= 0 or not self._on_input:
            return
        reading = self._input_reading()
        if reading is None:
            self._input_owed[entity_id] = (float(expected_drop), monotonic())
            return
        self._hold_on_input(entity_id, float(expected_drop), reading, monotonic())

    def _forget_input_sheds(self) -> None:
        """Forget every shed held, or owed a hold, on the input."""
        self._input_holds.clear()
        self._input_owed.clear()

    def _hold_on_input(
        self, entity_id: str, drop: float, reading: float, since: float
    ) -> None:
        """
        Hold a drop off the input, counted from this reading.

        No larger than what the input carries beyond what is already
        held: the input cannot fall further than that, and a larger hold
        would hide a load that arrives on it meanwhile.
        """
        held = min(drop, reading - self._input_shed_pending(reading))
        self._input_holds.add(entity_id, held, reading, since)

    def _input_shed_pending(self, reading: float) -> float:
        """
        Return the draw of sheds sent that the input reading does not show yet.

        The input has no reading handler of its own, so each look hands
        the holds the reading it is given: how far it stands below the
        level they are counted from, and their end once that covers
        them. The rule and its reasons are `LandingHolds`'. A shed owed
        its hold gets it here first, with the age it has: one owed for
        SHED_LANDING_SECONDS is past its time and goes at once.
        """
        now = monotonic()
        owed, self._input_owed = self._input_owed, {}
        for entity_id, (drop, since) in owed.items():
            self._hold_on_input(entity_id, drop, reading, since)
        self._input_holds.observe(reading, now)
        return self._input_holds.pending(now)

    def _output_binds(self, *, against_full: bool) -> bool:
        """
        Return whether the whole house, not the input, is nearer its limit.

        On the two terms the judged load compares, each less the shed
        still landing on it. On the raw readings a shed for the input
        was recorded as one for the output limit while an earlier shed
        was still on its way off the main meter.
        """
        judgement = self._input_judgement()
        if judgement is None:
            return False
        reading, room = judgement
        main = self._power_monitor.get_total_house_power() - self._shed_pending()
        return main - self._room(
            room, against_full=against_full
        ) > reading - self._input_shed_pending(reading)

    def _load_text(self, total: float, *, judged: float | None = None) -> str:
        """
        Return the load as a text says it.

        The figure itself, or both real currents while a supply is judged
        on its input: the judged number can be the main meter less the
        room, which is no current anybody can check against a meter.
        `judged` puts that number in front all the same, for the one line
        that says the load is back under the budget: the meters can still
        read above it then, with a shed on its way.
        """
        judgement = self._input_judgement()
        if judgement is None:
            return self._units.fmt(total)
        readings = (
            f"supply input {self._units.fmt(judgement[0])}, whole house "
            f"{self._units.fmt(self._power_monitor.get_total_house_power())}"
        )
        if judged is None:
            return readings
        return f"{self._units.fmt(judged)} judged ({readings})"

    def _limit_text(self, *, against_full: bool) -> str:
        """Return the budget a text names, with the output limit while it counts."""
        budget = self._power_budget if against_full else self.effective_budget
        judgement = self._input_judgement()
        if judgement is None:
            return self._units.fmt(budget)
        limit = budget + self._room(judgement[1], against_full=against_full)
        return f"{self._units.fmt(budget)} (output limit {self._units.fmt(limit)})"

    @callback
    def _request_pass(self) -> None:
        """
        Run the balance pass an event asks for: now, or once its batch is in.

        With a supply input meter set up, the budget is judged on up to
        three entities one integration writes one after another: the input,
        the main meter and the name of the supply. A pass run from inside
        one of those writes pairs it with the previous poll's values of the
        others. A generator that had dropped out read as room for a restore
        (input 0, the supply not renamed yet), and a main meter showing a
        shed beside the input from before it shed a second appliance. So a
        pass waits for the end of the current loop turn, and several asks
        in one turn make one pass. This is no delay in time. Without an
        input meter the pass runs at once, as it always has.

        An appliance's own state change asks the same way: an appliance
        entity can be written from inside that same batch (a template
        that follows one of the inverter's sensors). Only the timers
        still run their pass themselves; a timer is a loop callback of
        its own and cannot fire inside a batch.
        """
        if self._input_sensor is None:
            self.async_check_and_balance()
            return
        self._deferred_pass_wanted = True
        self._schedule_deferred_pass()

    def _schedule_deferred_pass(self) -> None:
        """Arm the one pass that runs at the end of this loop turn."""
        if self._input_pass_handle is None:
            self._input_pass_handle = self.hass.loop.call_soon(self._run_deferred_pass)

    @callback
    def _handle_input_meter_change(self, _event: Any) -> None:
        """
        Look again when the supply input moves on its own.

        The input can rise with the main meter standing still (a cloud
        hands the house from the panels to the generator), and the main
        meter then sends no event. Whether the supply in force is one
        judged on its input is asked when the pass runs, not here: the
        supply may be renamed later in this same batch.
        """
        self._schedule_deferred_pass()

    def _cancel_input_pass(self) -> None:
        """Drop a pass waiting for the end of the loop turn, if one waits."""
        self._deferred_pass_wanted = False
        if self._input_pass_handle is not None:
            self._input_pass_handle.cancel()
            self._input_pass_handle = None

    @callback
    def _run_deferred_pass(self) -> None:
        """Run the pass this loop turn's events asked for."""
        self._input_pass_handle = None
        wanted, self._deferred_pass_wanted = self._deferred_pass_wanted, False
        if self._main_power_sensor_unsub is None:
            return
        if wanted or self._on_input:
            self.async_check_and_balance()

    def _note_input_health(self) -> None:
        """
        Say once when a judged supply's input cannot be read, and when it can.

        Balancing is not paused: the whole house is judged against the
        budget meanwhile, which protects the supply and can shed what
        the input reading would have let run. Silent before the first
        reading, as the main meter is, so a restart announces nothing.
        A sensor that reports a number in another unit, or in none, is
        not starting up: it will never be read, so that is said even
        when no reading came before it.
        """
        if not self._on_input:
            return
        if self._input_reading() is not None:
            self._input_seen = True
            if not self._input_lost:
                return
            self._input_lost = False
            self._refresh_budget_entity()
            if self._input_lost_announced:
                self._input_lost_announced = False
                _LOGGER.warning(
                    "Supply input sensor %s is reporting again; the supply "
                    "is judged on its input",
                    self._input_sensor,
                )
                self._event_dispatcher.add_log_entry(
                    f"Supply input sensor {self._input_sensor} is reporting "
                    "again; the supply is judged on its input",
                    category=NOTIFY_PROBLEM,
                )
            return
        if not self._input_lost:
            self._input_lost = True
            self._refresh_budget_entity()
        if self._input_misreports():
            self._input_seen = True
        if self._input_seen and not self._input_lost_announced:
            self._input_lost_announced = True
            _LOGGER.warning(
                "Supply input sensor %s cannot be read; judging the whole "
                "house against the budget until it reports",
                self._input_sensor,
            )
            self._event_dispatcher.add_log_entry(
                f"Supply input sensor {self._input_sensor} cannot be read; "
                "judging the whole house against the budget",
                category=NOTIFY_PROBLEM,
            )

    def _meter_unit_problem(self, state: Any) -> str | None:
        """
        Return why the meter's unit cannot be used in this mode, or None.

        A power reading taken as amps (or the reverse) is off by a factor of
        about 230: 3000 VA read as 3000 A would shed everything. The options
        flow refuses such a meter; this covers one whose unit changed later.
        """
        unit = state.attributes.get("unit_of_measurement")
        is_current = unit in CURRENT_UNITS
        if self._units.current_mode and unit is not None and not is_current:
            return f"reports {unit}, not amps"
        if not self._units.current_mode and is_current:
            return f"reports {unit}; set Measure in to Current to use it"
        return None

    def _check_meter_stale(self) -> bool:
        """
        Return True, and say so once, while the main meter cannot be trusted.

        A meter that stops updating but keeps its last number looks healthy
        to every other check here, and the balancer would keep shedding or
        restoring against a house it can no longer see. Home Assistant
        refreshes last_reported on every report, even an unchanged value, so
        silence longer than METER_STALE_SECONDS means the feed has stopped.
        A meter whose unit does not fit the mode pauses it as well. A meter
        that is unknown or unavailable pauses balancing too: the
        power monitor keeps its last number, which would otherwise drive
        sheds and restores. Before the first valid reading (startup) the
        pause is silent, so a restart does not announce one.
        """
        state = self.hass.states.get(self._main_power_sensor_entity_id)
        problem: str | None = None
        if state is None or state.state in ("unknown", "unavailable"):
            problem = "has no reading" if state is None else f"is {state.state}"
        else:
            self._meter_seen = True
            problem = self._meter_unit_problem(state)
            age = wall_time() - state.last_reported_timestamp
            if problem is None and age > METER_STALE_SECONDS:
                problem = f"has not reported for {round(age)} s"

        if problem is None:
            if self._meter_stale:
                self._meter_stale = False
                if self._meter_stale_announced:
                    self._meter_stale_announced = False
                    _LOGGER.warning(
                        "Main power sensor %s is reporting again; balancing resumed",
                        self._main_power_sensor_entity_id,
                    )
                    self._event_dispatcher.add_log_entry(
                        f"Main power sensor {self._main_power_sensor_entity_id} "
                        "is reporting again; balancing resumed",
                        category=NOTIFY_PROBLEM,
                    )
            return False

        if not self._meter_stale:
            self._meter_stale = True
            self._reset_sustained_tracking()
            self._pause_unshed_tracking()
            self._refresh_pending_sensor()
        if (
            self._meter_seen
            # Named in the configuration and not in this Home Assistant: no
            # startup to wait for, and nothing is shed until it is corrected.
            or self._main_power_sensor_entity_id in self._not_registered_entities
        ) and not self._meter_stale_announced:
            self._meter_stale_announced = True
            _LOGGER.warning(
                "Main power sensor %s %s; balancing paused until it reports",
                self._main_power_sensor_entity_id,
                problem,
            )
            self._event_dispatcher.add_log_entry(
                f"Main power sensor {self._main_power_sensor_entity_id} "
                f"{problem}; balancing paused",
                category=NOTIFY_PROBLEM,
            )
        return True

    @callback
    def async_check_and_balance(self) -> None:  # noqa: PLR0912
        """Check power usage and perform balancing if necessary."""
        # Looked at on every pass as well as on its own events and timer: it
        # needs no meter, and the pass below must already know of a hold.
        self._evaluate_battery(rebalance=False)

        if not self._enabled:
            self._refresh_pending_sensor()
            return

        if self._check_meter_stale():
            return

        self._verify_sheds_took_effect()
        self._note_input_health()

        current_total_power = self.get_total_house_power()
        is_over_budget = (
            self.get_total_house_power(against_full=True) > self._power_budget
        )
        sustained_shed_due = self._update_sustained_state(current_total_power)
        if not is_over_budget:
            self._track_unshed_overload(over_budget=False, shed=False)

        _LOGGER.debug(
            "Checking balance: Current total power = %s W, Budget = %s W, "
            "Effective budget = %s W",
            current_total_power,
            self._power_budget,
            self.effective_budget,
        )

        if is_over_budget:
            if not self._was_over_budget:
                _LOGGER.warning(
                    "Total power %s exceeds budget %s. Initiating balancing.",
                    self._load_text(current_total_power),
                    self._limit_text(against_full=True),
                )
            else:
                _LOGGER.debug(
                    "Total power %s W remains above budget %s W.",
                    current_total_power,
                    self._power_budget,
                )
            shed_initiated = self._balance_down(
                over_budget_reason=self._over_budget_reason()
            )
            if shed_initiated and self._sustained_since is not None:
                self._record_sustained_shed(monotonic())
            self._track_unshed_overload(over_budget=True, shed=shed_initiated)
        elif sustained_shed_due:
            now = monotonic()
            sustained_seconds = (
                round(now - self._sustained_since)
                if self._sustained_since is not None
                else 0
            )
            shed_initiated = self._balance_down(
                f"Sustained load: {self._sustained_limit_text()} "
                f"for {sustained_seconds} s"
            )
            if shed_initiated:
                _LOGGER.warning(
                    "Sustained load: %s has stayed at or above the effective "
                    "budget of %s (%s%% of %s) for %s s. Shedding.",
                    self._load_text(current_total_power),
                    self._limit_text(against_full=False),
                    self._sustained_threshold_percent,
                    self._units.fmt(self._power_budget),
                    sustained_seconds,
                )
                self._reported_sustained_failure = False
                self._record_sustained_shed(now)
            else:
                if not self._reported_sustained_failure:
                    _LOGGER.warning(
                        "Sustained load: %s at or above the effective budget "
                        "of %s for %s s, but no appliance is available to "
                        "shed.",
                        self._load_text(current_total_power),
                        self._limit_text(against_full=False),
                        sustained_seconds,
                    )
                    self._event_dispatcher.add_log_entry(
                        f"Unable to shed: {self._load_text(current_total_power)} at or "
                        f"above the effective budget of "
                        f"{self._limit_text(against_full=False)} with no appliance "
                        f"available",
                        # The same overload, already announced as the worse
                        # case it was: past the full budget.
                        category=(
                            RECORD_ONLY
                            if self._unshed_episode_open()
                            else NOTIFY_PROBLEM
                        ),
                    )
                    self._reported_sustained_failure = True
                self._sustained_since = now
                self._schedule_sustained_check(self._current_dwell_seconds(now))
        else:
            if self._was_over_budget:
                _LOGGER.info(
                    "Power returned within budget: %s <= %s",
                    self._load_text(
                        current_total_power,
                        judged=self.get_total_house_power(against_full=True),
                    ),
                    self._limit_text(against_full=True),
                )
            _LOGGER.debug(
                "Total power %s W is within budget %s W.",
                current_total_power,
                self._power_budget,
            )
            self._balance_up()

        self._was_over_budget = is_over_budget
        self._refresh_pending_sensor()

        if (
            self._sustained_enabled
            and self._sustained_since is not None
            and self._sustained_check_unsub is None
        ):
            now = monotonic()
            remaining = self._current_dwell_seconds(now) - (now - self._sustained_since)
            self._schedule_sustained_check(remaining)

    def _refresh_pending_sensor(self) -> None:
        """Let the pending-actions sensor and per-appliance entities recompute."""
        if self._pending_sensor is not None:
            self._pending_sensor.refresh()
        for listener in list(self._appliance_listeners):
            listener()

    @callback
    def add_appliance_listener(
        self, listener: Callable[[], None]
    ) -> Callable[[], None]:
        """Call listener whenever what is shed or learned may have changed."""
        self._appliance_listeners.append(listener)

        @callback
        def _remove() -> None:
            if listener in self._appliance_listeners:
                self._appliance_listeners.remove(listener)

        return _remove

    def is_balanced(self, appliance: str) -> bool:
        """Return True if the appliance is configured and its balancing is on."""
        return any(
            sensor.get(CONF_APPLIANCE) == appliance
            for sensor in self._monitored_sensors
        )

    def shed_info(self, appliance: str) -> dict[str, Any] | None:
        """Return why and since when the balancer holds an appliance off."""
        return self._appliance_controller.get_shed_info(appliance)

    def learned_draw(self, appliance: str) -> tuple[int, int]:
        """Return the learned draw in watts (0 if unknown) and the sample count."""
        learner = self._appliance_controller.learner
        return round(learner.learned(appliance)), learner.sample_count(appliance)

    def _clear_issues_of_unbalanced_appliances(self) -> None:
        """
        Delete repairs left for appliances whose balancing is switched off.

        An appliance put away for the season is not watched at all, so
        nothing would ever clear a repair raised while it was still balanced.
        """
        roles = (CONF_APPLIANCE, CONF_ENTITY_ID, CONF_CURRENT_SENSOR)
        balanced = {
            sensor.get(role) for sensor in self._monitored_sensors for role in roles
        }
        for sensor in self._all_appliances:
            for entity in (sensor.get(role) for role in roles):
                if not isinstance(entity, str) or entity in balanced:
                    continue
                for issue_id in (
                    self._get_unavailable_issue_id(entity),
                    self._get_not_registered_issue_id(entity),
                    self._get_non_controllable_issue_id(entity),
                    appliance_control_issue_id(entity),
                ):
                    ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    async def async_set_appliance_balancing(
        self, subentry_id: str, *, enabled: bool
    ) -> None:
        """
        Switch balancing of one appliance on or off.

        Stored in its subentry, which reloads the balancer with the appliance
        included or left out. One the balancer is holding off is given back
        first: once left out, nothing would ever restore it.
        """
        entry = self.entry
        subentry = entry.subentries.get(subentry_id)
        if subentry is None:
            return
        appliance = subentry.data.get(CONF_APPLIANCE)
        kept = list(self._monitored_sensors)
        if not enabled:
            # Leave it out of this instance at once, as the reload will: the
            # restore below otherwise lands in a house still over budget and
            # the balancer sheds it again before the reload takes it away.
            # Every part of the balancer shares this list.
            self._monitored_sensors[:] = [
                sensor
                for sensor in self._monitored_sensors
                if sensor.get(CONF_APPLIANCE) != appliance
            ]
        if (
            not enabled
            and isinstance(appliance, str)
            and self._appliance_controller.is_appliance_balanced_off(appliance)
        ):
            if self._appliance_controller.battery_hold:
                # Its turn-on would be refused and undone at once: a relay
                # cycled for nothing while the battery is held.
                self._monitored_sensors[:] = kept
                message = (
                    f"{appliance} is held off for the battery, so its "
                    "balancing stays on until the hold ends"
                )
                raise HomeAssistantError(message)
            self._appliance_controller.cancel_scheduled_turn_on(appliance)
            if not await self._restore_appliance(
                appliance, "Balancing switched off for this appliance"
            ):
                # Left out while still held, nothing would ever give it back:
                # a tank keeps its own shed flag across restarts. It stays
                # balanced, and is restored by the normal rules.
                self._monitored_sensors[:] = kept
                message = (
                    f"Could not give {appliance} back, so its balancing stays "
                    "on; switch it off again once the appliance is back on"
                )
                self._event_dispatcher.add_log_entry(message, category=NOTIFY_PROBLEM)
                raise HomeAssistantError(message)
        self.hass.config_entries.async_update_subentry(
            entry,
            subentry,
            data={**subentry.data, CONF_BALANCING_ENABLED: enabled},
        )

    def _verify_sheds_took_effect(self) -> None:
        """
        Report appliances that were shed but are still drawing.

        A service call can succeed while the appliance keeps running: an
        integration may refuse the request, or a device may ignore it. The
        balancer would then hold the appliance as shed and never offer that
        rung of the ladder again, while the load it was supposed to free is
        still there. The load reading itself is authoritative and self-heals,
        so this surfaces the discrepancy rather than acting on it.
        """
        held = set(self._appliance_controller.get_balanced_off_appliances())
        self._unverified_sheds &= held

        for entity_id in held:
            age = self._appliance_controller.get_balanced_off_age(entity_id)
            if age is None or age < SHED_VERIFY_GRACE_SECONDS:
                continue

            state = self.hass.states.get(entity_id)
            if not self._state_is_drawing(entity_id, state):
                self._unverified_sheds.discard(entity_id)
                continue

            if entity_id in self._unverified_sheds:
                continue

            self._unverified_sheds.add(entity_id)
            _LOGGER.warning(
                "Shed of %s did not take effect: still reporting %s after %s s",
                entity_id,
                state.state,
                round(age),
            )
            self._event_dispatcher.add_log_entry(
                f"Shed of {entity_id} did not take effect: still {state.state} "
                f"after {round(age)} s",
                category=NOTIFY_PROBLEM,
            )

    def _state_is_drawing(self, entity_id: str, state: Any) -> bool:
        """
        Return True when a state snapshot means the appliance is drawing.

        An appliance suppressed through a managed shed keeps reporting the
        operation mode its owner chose, so the reported mode alone cannot
        separate running from shed -- and a shed being cleared by hand would
        otherwise look like no change at all.
        """
        if state is None:
            return False
        if self._appliance_controller.state_reports_shed(entity_id, state):
            return False
        if entity_id.startswith(
            tuple(f"{domain}." for domain in NON_BINARY_ACTIVE_STATE_DOMAINS)
        ):
            return state.state not in ("off", "unknown", "unavailable")
        return state.state == "on"

    def _record_sustained_shed(self, now: float) -> None:
        """
        Restart the dwell clock after a shed while the load is still at level.

        Any shed (budget-triggered or sustained-triggered) resets the dwell
        so the next rung of the ladder is only shed after the escalation
        dwell has passed with the load still at or above the effective
        budget — never immediately on the next sample.
        """
        self._last_sustained_shed_at = now
        self._sustained_since = now
        self._schedule_sustained_check(self._current_dwell_seconds(now))

    def _current_dwell_seconds(self, now: float) -> float:
        """Return the dwell that currently applies before the next shed."""
        dwell_seconds = float(self._sustained_duration_seconds)
        if (
            self._last_sustained_shed_at is not None
            and now - self._last_sustained_shed_at
            <= SUSTAINED_ESCALATION_WINDOW_SECONDS
        ):
            dwell_seconds = min(
                dwell_seconds, float(SUSTAINED_ESCALATION_DWELL_SECONDS)
            )
        return dwell_seconds

    def _load_as_read(self) -> float:
        """Return the judged load with no shed held off either meter."""
        return self._judged_load(
            self._power_monitor.get_total_house_power(),
            against_full=False,
            input_hold=False,
        )

    def _note_sustained_dip(self, current_total_power: float) -> None:
        """
        Take in a look at a load below the effective budget.

        The tracking stays armed through a dip shorter than
        SUSTAINED_DISARM_GRACE_SECONDS, and a check is scheduled for the
        end of that. Whether the meters read below it too, or only a
        shed held off them does, is kept for `_disarm_after_dip`.
        """
        read_below = self._load_as_read() < self.effective_budget
        if self._sustained_since is None:
            self._below_arm_since = None
            if read_below:
                self._last_sustained_shed_at = None
            return
        now = monotonic()
        self._dip_read = read_below
        if self._below_arm_since is None:
            self._below_arm_since = now
            _LOGGER.debug(
                "Sustained-load dip: load %s W below effective budget "
                "%s W; disarming in %s s unless it recovers",
                current_total_power,
                round(self.effective_budget),
                SUSTAINED_DISARM_GRACE_SECONDS,
            )
        if now - self._below_arm_since >= SUSTAINED_DISARM_GRACE_SECONDS:
            _LOGGER.debug(
                "Sustained-load tracking disarmed: load stayed below the "
                "effective budget of %s W for %s s",
                round(self.effective_budget),
                SUSTAINED_DISARM_GRACE_SECONDS,
            )
            self._disarm_after_dip()
        else:
            self._schedule_sustained_check(
                SUSTAINED_DISARM_GRACE_SECONDS - (now - self._below_arm_since)
            )

    def _disarm_after_dip(self) -> None:
        """
        Disarm sustained tracking after a dip below the effective budget.

        The last shed is forgotten with it, and the next one waits the
        full dwell. Not where the meters did not read below it at the
        last look: the dip is then that shed held off them. A load still
        there when the hold ends says the shed was not enough, and the
        next one waits the escalation dwell, as after any shed. The first
        reading below forgets it after all (`_note_sustained_dip`).
        """
        last_shed = None if self._dip_read else self._last_sustained_shed_at
        self._reset_sustained_tracking()
        self._last_sustained_shed_at = last_shed

    def _update_sustained_state(self, current_total_power: float) -> bool:
        """
        Track how long the load has stayed at or above the effective budget.

        Arms a monotonic timer when the load reaches the effective budget and
        disarms it when the load drops below. After a sustained shed the dwell
        time shortens to the escalation dwell while the load keeps sitting at
        or above the effective budget, so consecutive rungs of the appliance
        ladder are shed at a faster cadence when one shed was not enough.

        Args:
            current_total_power: Latest total power reading in watts.

        Returns:
            True when the sustained-load dwell time has elapsed and an
            appliance should be shed.

        """
        if not self._sustained_enabled or self._power_budget <= 0:
            self._reset_sustained_tracking()
            return False

        main_sensor_state = self.hass.states.get(self._main_power_sensor_entity_id)
        if main_sensor_state is None or main_sensor_state.state in (
            "unknown",
            "unavailable",
        ):
            if self._sustained_since is not None:
                _LOGGER.debug(
                    "Sustained-load tracking disarmed: main power sensor %s "
                    "is unavailable, last reading is stale",
                    self._main_power_sensor_entity_id,
                )
            self._reset_sustained_tracking()
            return False

        if current_total_power < self.effective_budget:
            self._note_sustained_dip(current_total_power)
            return False

        now = monotonic()
        if (
            self._below_arm_since is not None
            and now - self._below_arm_since >= SUSTAINED_DISARM_GRACE_SECONDS
        ):
            _LOGGER.debug(
                "Sustained-load tracking disarmed retroactively: the load was "
                "below the effective budget for over %s s during a gap with "
                "no sensor updates; starting a fresh episode",
                SUSTAINED_DISARM_GRACE_SECONDS,
            )
            self._disarm_after_dip()
        self._below_arm_since = None
        if self._sustained_since is None:
            self._sustained_since = now
            _LOGGER.debug(
                "Sustained-load tracking armed: load %s W at or above "
                "effective budget %s W",
                current_total_power,
                round(self.effective_budget),
            )

        dwell_seconds = self._current_dwell_seconds(now)
        elapsed = now - self._sustained_since
        if elapsed < dwell_seconds:
            if self._sustained_check_unsub is None:
                self._schedule_sustained_check(dwell_seconds - elapsed)
            return False
        return True

    def get_pending_actions(self) -> dict[str, Any]:
        """
        Describe what the balancer is currently waiting to do.

        Times are reported as the moment an action becomes due rather than as
        a countdown. A countdown would change on every evaluation, and Home
        Assistant records a new row whenever a state or any attribute changes,
        so a ticking value would write history every few seconds for the whole
        wait. A due time is stable until the plan itself changes.
        """
        if not self._enabled:
            return {
                "count": 0,
                "summary": "Balancer disabled",
                "next_due_at": None,
                "pending": [],
            }

        pending: list[dict[str, Any]] = []
        now = monotonic()

        if self._sustained_since is not None:
            remaining = self._current_dwell_seconds(now) - (now - self._sustained_since)
            candidate = self._balancing_engine.next_shed_candidate(
                self._appliance_controller.is_appliance_shed,
                self._appliance_controller.is_appliance_balanced_off,
            )
            if candidate is None:
                pending.append(
                    {
                        "action": "attention",
                        "entity_id": None,
                        "due_at": None,
                        "reason": (
                            f"load at or above the effective budget of "
                            f"{self._units.fmt(self.effective_budget)} and nothing "
                            f"is available to shed"
                        ),
                    }
                )
            else:
                pending.append(
                    {
                        "action": "shed",
                        "entity_id": candidate,
                        "due_at": self._due_at(remaining),
                        "reason": (
                            f"load at or above the effective budget of "
                            f"{self._units.fmt(self.effective_budget)}"
                        ),
                    }
                )

        for entity_id in self._appliance_controller.get_balanced_off_appliances():
            if entity_id in self._unverified_sheds:
                pending.append(
                    {
                        "action": "attention",
                        "entity_id": entity_id,
                        "due_at": None,
                        "reason": "shed did not take effect; still drawing",
                    }
                )
                continue

            pending.append(self._describe_pending_restore(entity_id))

        due_times = [item["due_at"] for item in pending if item["due_at"]]
        return {
            "count": len(pending),
            "summary": self._describe_pending(pending),
            "next_due_at": min(due_times) if due_times else None,
            "pending": pending,
        }

    def _describe_pending_restore(self, entity_id: str) -> dict[str, Any]:
        """
        Say why an appliance the balancer holds off is still off.

        Every field stays fixed while the reason does: the headroom an
        appliance needs, not the headroom there is, which moves on every
        meter reading and would write a recorder row each time. The need is
        given at the nominal voltage for the same reason: the figure the
        restore is decided on follows the voltage, and so would this.
        """
        controller = self._appliance_controller
        info = controller.get_shed_info(entity_id) or {}
        age = controller.get_balanced_off_age(entity_id)
        cooldown = controller.current_cooldown(entity_id)
        remaining = cooldown - age if age is not None else cooldown
        expected = controller.get_expected_power_restoration(entity_id, at_nominal=True)
        if expected <= 0:
            expected = self._get_sensor_power_for_appliance(entity_id)
        needs_watts = (
            round(expected + self.effective_budget * RESTORE_MARGIN_FRACTION)
            if expected > 0
            else None
        )

        due_at = None
        if controller.battery_hold:
            # A fixed sentence: the level it waits for, not the level now.
            reason = self._battery_wait_text()
        elif remaining > 0:
            due_at = self._due_at(remaining)
            reason = "waiting out the cooldown"
        elif controller.restore_spacing_remaining() > 0:
            due_at = self._due_at(controller.restore_spacing_remaining())
            settling = controller.last_restored()
            reason = (
                f"waiting for {settling} to settle after its restore"
                if settling
                else "waiting for the last restore to settle"
            )
        elif needs_watts is not None:
            reason = f"waiting for {self._units.fmt(needs_watts)} of headroom"
        else:
            half = self.effective_budget * RESTORE_UNKNOWN_SIZE_FRACTION
            reason = f"waiting for the load to fall below {self._units.fmt(half)}"

        return {
            "action": "restore",
            "entity_id": entity_id,
            "due_at": due_at,
            "reason": reason,
            "shed_reason": info.get("reason"),
            "shed_at": info.get("shed_at"),
            "needs_watts": needs_watts,
        }

    def _due_at(self, remaining_seconds: float) -> str | None:
        """
        Return when something becomes due, to the nearest second.

        The instant is rounded, never the offset. Rounding the offset and
        truncating the clock quantises the same moment twice, and the two
        quantisations drift against each other as the sub-second phase moves,
        so a deadline that has not changed reports as two alternating
        seconds -- rewriting the entity, and a recorder row, on almost every
        evaluation. That is exactly what reporting an absolute time is meant
        to avoid.
        """
        if remaining_seconds <= 0:
            return None
        due = dt.utcnow() + timedelta(seconds=remaining_seconds)
        rounded = (due + timedelta(microseconds=500000)).replace(microsecond=0)
        return rounded.isoformat()

    def _describe_pending(self, pending: list[dict[str, Any]]) -> str:
        """Summarise pending work without naming times, so it stays stable."""
        if not pending:
            return "Nothing pending"

        parts: list[str] = []
        for action, label in (
            ("shed", "to shed"),
            ("restore", "to restore"),
            ("attention", "needing attention"),
        ):
            names = [
                str(item["entity_id"]).split(".", 1)[-1]
                for item in pending
                if item["action"] == action and item["entity_id"]
            ]
            unnamed = sum(
                1
                for item in pending
                if item["action"] == action and not item["entity_id"]
            )
            if names:
                parts.append(f"{label} {', '.join(names)}")
            elif unnamed:
                parts.append(f"{label} an appliance")
        return "Waiting " + "; ".join(parts) if parts else "Nothing pending"

    def get_diagnostics_snapshot(self) -> dict[str, Any]:
        """Return runtime diagnostics data for troubleshooting."""
        now = monotonic()
        snapshot: dict[str, Any] = {
            "entry_id": self.entry.entry_id,
            "power_budget_watt": self._power_budget,
            "effective_budget_watt": self.effective_budget,
            "units": {
                **self._units.snapshot(),
                "voltage_sensor": self._voltage_sensor,
                "power_budget": self._units.fmt(self._power_budget),
                "effective_budget": self._units.fmt(self.effective_budget),
                "total": self._units.fmt(self.get_total_house_power()),
            },
            "main_power_sensor_entity_id": self._main_power_sensor_entity_id,
            "monitored_sensor_count": len(self._monitored_sensors),
            "monitored_sensors": self._monitored_sensors,
            "is_over_budget": self._was_over_budget,
            "overload_with_nothing_to_shed_reported": self._unshed_episode_open(),
            "battery_protection": self._battery_snapshot(now),
            "sustained_shedding": {
                "enabled": self._sustained_enabled,
                "threshold_percent": self._sustained_threshold_percent,
                "duration_seconds": self._sustained_duration_seconds,
                "armed": self._sustained_since is not None,
                "armed_for_seconds": (
                    round(now - self._sustained_since)
                    if self._sustained_since is not None
                    else None
                ),
                "below_arm_for_seconds": (
                    round(now - self._below_arm_since)
                    if self._below_arm_since is not None
                    else None
                ),
                "last_shed_seconds_ago": (
                    round(now - self._last_sustained_shed_at)
                    if self._last_sustained_shed_at is not None
                    else None
                ),
                "check_timer_scheduled": self._sustained_check_unsub is not None,
            },
            "listener_status": {
                "main_power_sensor_listener": self._main_power_sensor_unsub is not None,
                "monitored_sensors_listener": self._monitored_sensors_unsub is not None,
                "appliance_listener": self._appliance_unsub is not None,
            },
            "availability": {
                "currently_unavailable": dict(self._unavailable_entities),
                "recent_events": list(self._availability_events),
            },
            "notifications": self._event_dispatcher.get_diagnostics_snapshot(),
            "power_monitor": self._power_monitor.get_diagnostics_snapshot(),
            "appliance_controller": (
                self._appliance_controller.get_diagnostics_snapshot()
            ),
        }
        if self._input_sensor is not None:
            judgement = self._input_judgement()
            snapshot["supply_input_meter"] = {
                CONF_INPUT_METER_SENSOR: self._input_sensor,
                "judged_states": sorted(self._input_states),
                "output_limit": self._units.fmt(self._output_limit),
                "supply_in_force_is_judged": self._on_input,
                "judged_on": "supply input" if judgement else "whole house",
                "input": (
                    self._units.fmt(judgement[0]) if judgement is not None else None
                ),
                "whole_house": self._units.fmt(
                    self._power_monitor.get_total_house_power()
                ),
            }
        return snapshot

    @callback
    def _balance_up(self) -> None:
        """
        Turn on appliances that can safely fit within power budget.

        Not while an over-budget shed is still landing: the headroom it
        leaves is counted before the meter shows it.
        """
        controller = self._appliance_controller
        if controller.battery_hold or controller.shed_in_flight():
            return
        callbacks = BalancingCallbacks(
            get_total_power=self._restore_load,
            get_expected_power_restoration=(
                self._appliance_controller.get_expected_power_restoration
            ),
            get_sensor_power_for_appliance=self._get_sensor_power_for_appliance,
            cancel_scheduled_turn_on=self._cancel_turn_on_timer,
            reduce_estimated_power=self._power_monitor.reduce_estimated_power,
            is_appliance_balanced_off=(
                self._appliance_controller.is_appliance_balanced_off
            ),
            is_in_cooldown=self._appliance_controller.is_in_cooldown,
            is_appliance_shed=self._appliance_controller.is_appliance_shed,
            get_settling_power=self._settling_power,
            restore_spacing_remaining=(
                self._appliance_controller.restore_spacing_remaining
            ),
            begin_restore=self._appliance_controller.begin_restore,
        )

        self._balancing_engine.balance_up(
            callbacks,
            self._appliance_controller.get_balanced_off_appliances(),
            self._restore_appliance,
        )

    def _settling_power(self) -> float:
        """Return the draw still expected from restores not yet drawing."""
        return self._appliance_controller.settling_power(
            self._measured_power_for_appliance
        )

    async def _restore_appliance(
        self, entity_id: str, reason: str, expected_power: float = 0.0
    ) -> bool:
        """
        Restore an appliance and remove it from balanced off tracking.

        Returns True only when it is back and off the books. A turn-on that
        raised or did nothing keeps it held, and it is tried again after
        another cooldown; only the first failure in a row is a problem
        notification. Retried on every reading, a cloud device that timed
        out sent a new call and a notice every few seconds.

        Args:
            entity_id: Entity ID of the appliance to restore.
            reason: Reason for restoring the appliance.
            expected_power: What it is expected to draw once back, in watts.

        """
        controller = self._appliance_controller
        controller.note_own_restore(entity_id)
        try:
            restored = await controller.turn_on_appliance_service(
                entity_id,
                reason,
                problem_category=(
                    RECORD_ONLY
                    if entity_id in controller.restore_failed
                    else NOTIFY_PROBLEM
                ),
            )
        except Exception:
            _LOGGER.warning(
                "Could not restore %s; trying again after its cooldown",
                entity_id,
                exc_info=entity_id not in controller.restore_failed,
            )
            restored = False
        except BaseException:
            controller.forget_own_restore(entity_id)
            raise
        finally:
            controller.end_restore(entity_id)
        if not restored:
            # Nothing could turn it back on (a climate with no usable HVAC
            # mode, an unavailable device). Forgetting it would leave it off
            # for good; keep holding it and try again after another cooldown.
            controller.forget_own_restore(entity_id)
            controller.restart_cooldown(entity_id)
            if controller.is_appliance_balanced_off(entity_id):
                controller.restore_failed.add(entity_id)
            return False
        controller.restore_failed.discard(entity_id)
        if controller.battery_hold:
            # The battery fell to the cutoff while this turn-on was on its
            # way. The appliance stays on the books as held, with its size:
            # the turn-on handler turns it off when its state shows it on,
            # or already has.
            return False
        controller.remove_from_balanced_off(entity_id)
        controller.note_restore_settling(entity_id, expected_power)
        controller.forget_expected_power_restoration(entity_id)
        return True

    def _cancel_turn_on_timer(self, entity_id: str) -> None:
        """
        Stop an appliance's cooldown timer ahead of a restore, keeping its size.

        The size goes once the appliance is back on. Dropped here, a turn-on
        that did nothing left the next attempt to size it on its reference
        alone, or as an appliance never measured.
        """
        self._appliance_controller.cancel_scheduled_turn_on(entity_id, keep_size=True)

    @callback
    def _balance_down(
        self, reason: str | None = None, *, over_budget_reason: str | None = None
    ) -> bool:
        """
        Turn off appliances to bring power usage below budget.

        Over the budget (no reason given) every reading sheds, so a shed
        still landing is held off the house total until the meter shows it.
        A sustained shed waits its own dwell before the next one, and only
        lowers the estimate until the next reading, as it always did.
        `over_budget_reason` words an over-budget shed without making it
        a sustained one: which path a shed takes hangs on `reason` alone.
        """
        return self._balancing_engine.balance_down(
            self._appliance_controller.is_appliance_shed,
            self._get_sensor_power_for_appliance,
            self._note_shed_in_flight if reason is None else self._cut_estimate,
            self._held_or_backing_off,
            self._shed_for_budget,
            reason or over_budget_reason,
        )

    def _over_budget_reason(self) -> str | None:
        """
        Return the reason of an over-budget shed on a supply judged on its input.

        None everywhere else, which leaves the engine's own text. Here it
        names the limit that was passed: "Exceeded budget of 20 A" for a
        house at 37 A with the supply giving 2 A would send whoever reads
        the history after the wrong reading.
        """
        if self._input_judgement() is None:
            return None
        if self._output_binds(against_full=True):
            return (
                "Automatic balancing: Whole house exceeded output limit of "
                f"{self._units.fmt(self._output_limit)}"
            )
        return (
            "Automatic balancing: Supply input exceeded budget of "
            f"{self._units.fmt(self._power_budget)}"
        )

    def _sustained_limit_text(self) -> str:
        """Return what a sustained shed says the load stayed at or above."""
        percent = self._sustained_threshold_percent
        judgement = self._input_judgement()
        if judgement is None:
            return (
                f"at or above {self._units.fmt(self.effective_budget)} "
                f"({percent}% of {self._units.fmt(self._power_budget)} budget)"
            )
        if self._output_binds(against_full=False):
            return (
                "whole house at or above "
                f"{self._units.fmt(self._output_limit * percent / 100.0)} "
                f"({percent}% of {self._units.fmt(self._output_limit)} output limit)"
            )
        return (
            f"supply input at or above {self._units.fmt(self.effective_budget)} "
            f"({percent}% of {self._units.fmt(self._power_budget)} budget)"
        )

    def _held_or_backing_off(self, entity_id: str) -> bool:
        """Return True for an appliance held off, or whose last shed failed."""
        if self._appliance_controller.is_appliance_balanced_off(entity_id):
            return True
        failure = self._shed_failures.get(entity_id)
        return failure is not None and monotonic() < failure[1]

    async def _shed_for_budget(self, entity_id: str, reason: str) -> None:
        """
        Shed for the budget, remembering a failure as the battery path does.

        An appliance whose turn-off raised and that still runs is left out of
        the ladder for a while, so the rungs above it are shed instead, and
        only its first failure in a row is a problem notification.
        """
        failures, retry_at = self._shed_failures.get(entity_id, (0, 0.0))
        if failures and monotonic() >= retry_at + SHED_RETRY_MAX_SECONDS:
            # Long enough ago to be news again.
            failures = 0
        try:
            await self._turn_off_appliance_for_balancing(
                entity_id,
                reason,
                problem_category=RECORD_ONLY if failures else NOTIFY_PROBLEM,
            )
        except Exception:
            failures += 1
            backoff = min(
                SHED_RETRY_SECONDS * 2 ** (failures - 1), SHED_RETRY_MAX_SECONDS
            )
            self._shed_failures[entity_id] = (failures, monotonic() + backoff)
            raise
        self._shed_failures.pop(entity_id, None)

    async def _turn_off_appliance_for_balancing(
        self,
        entity_id: str,
        reason: str,
        *,
        category: str = NOTIFY_SHED,
        problem_category: str = NOTIFY_PROBLEM,
    ) -> None:
        """
        Turn off an appliance for balancing and schedule auto turn on.

        Args:
            entity_id: Entity ID of the appliance to turn off.
            reason: Reason for turning off the appliance.
            category: The notification category of its line in the event log.
            problem_category: The category of the line written when it fails.

        """
        drew = self._running_draw_for_appliance(entity_id)
        self._appliance_controller.mark_appliance_balanced_off(entity_id, reason)
        try:
            await self._appliance_controller.turn_off_appliance_service(
                entity_id,
                reason,
                category=category,
                problem_category=problem_category,
            )
        except Exception:
            if self._appliance_controller.has_stopped(entity_id):
                _LOGGER.warning(
                    "Turn-off service call for %s failed but the appliance "
                    "has stopped; keeping balanced-off tracking",
                    entity_id,
                )
            else:
                self._appliance_controller.undo_shed_mark(entity_id)
                self._appliance_controller.remove_from_balanced_off(entity_id)
                self._late_sheds[entity_id] = (monotonic(), reason, drew)
                raise

        self._schedule_restore(entity_id, drew)

    def _schedule_restore(self, entity_id: str, drew: float) -> None:
        """Start the cooldown after which a shed appliance may come back."""
        self._appliance_controller.schedule_auto_turn_on(
            entity_id,
            drew,
            self._restore_load,
            self._get_effective_budget,
        )

    def _take_late_shed(self, entity_id: str, new_state: Any) -> None:
        """
        Take back a shed that landed after its turn-off was given up on.

        A slow cloud appliance can take longer to answer than the call waits
        for. The shed is dropped from the books then, because the appliance
        still reads on, and when it went off moments later nothing would ever
        have switched it back on. Within SHED_VERIFY_GRACE_SECONDS of the
        failure its going off is taken as that shed landing, unless a person
        or an automation did it from Home Assistant. (An automation that ran
        on a time or by hand starts no chain of contexts and cannot be told
        from the appliance's own report.) With the balancer switched off
        meanwhile it is booked all the same: that is what gives it back when
        the balancer is switched on again.
        """
        late = self._late_sheds.pop(entity_id, None)
        if late is None:
            return
        failed_at, reason, drew = late
        waited = monotonic() - failed_at
        if (
            waited > SHED_VERIFY_GRACE_SECONDS
            or new_state.context.user_id is not None
            or new_state.context.parent_id is not None
            or self._appliance_controller.is_appliance_balanced_off(entity_id)
        ):
            return
        self._shed_failures.pop(entity_id, None)
        self._battery_failed.pop(entity_id, None)
        self._appliance_controller.mark_appliance_balanced_off(entity_id, reason)
        self._schedule_restore(entity_id, drew)
        _LOGGER.warning(
            "%s went off %s s after its turn-off was reported as failed; it is "
            "held as shed and comes back when it fits",
            entity_id,
            round(waited),
        )
        self._event_dispatcher.add_log_entry(
            f"{entity_id} did turn off, {round(waited)} s after the call failed; "
            f"it comes back when it fits. Reason: {reason}",
            category=NOTIFY_SHED,
        )

    def _cut_estimate(self, entity_id: str, expected_drop: float) -> None:
        """
        Lower the estimate until the next reading; a drop of 0 undoes it.

        Nothing is held for this shed, so a look still to come for an
        earlier one waits for it to land as well: a reading with this
        appliance still in it would cost the next one.
        """
        if expected_drop > 0:
            self._estimate_cuts[entity_id] = expected_drop
            self._power_monitor.reduce_estimated_power(expected_drop)
            if self._landing_check_unsub is not None:
                self._schedule_landing_check()
        else:
            self._power_monitor.reduce_estimated_power(
                -self._estimate_cuts.pop(entity_id, 0.0)
            )

    def _note_shed_in_flight(self, entity_id: str, expected_drop: float) -> None:
        """Hold a shed's drop off the house total until the meter shows it."""
        self._appliance_controller.note_shed_in_flight(
            entity_id, expected_drop, self._power_monitor.get_total_house_power()
        )
        self._note_input_shed(entity_id, expected_drop)
        if expected_drop > 0:
            self._schedule_landing_check()

    def _get_effective_budget(self) -> float:
        """Return the current effective budget for restore headroom checks."""
        return self.effective_budget

    def _get_sensor_power_for_appliance(self, appliance_entity_id: str) -> float:
        """Get the current power consumption for an appliance's sensor."""
        sensor_id = self._appliance_controller.get_sensor_for_appliance(
            appliance_entity_id
        )
        if sensor_id:
            measured = self._power_monitor.get_sensor_power(sensor_id)
            if measured > 0:
                return measured
        return self._appliance_controller.get_reference_power(appliance_entity_id)

    def _measured_power_for_appliance(self, appliance_entity_id: str) -> float:
        """
        Return what the appliance's power sensor reads now, 0 without one.

        Unlike _get_sensor_power_for_appliance this never falls back to the
        nameplate or learned draw: a restore is settled only when its sensor
        shows the draw, and the fallback made every restore look settled. The
        estimate a turn-on leaves in the sensor's place is not a reading
        either.
        """
        sensor_id = self._appliance_controller.get_sensor_for_appliance(
            appliance_entity_id
        )
        if not sensor_id:
            return 0.0
        return self._power_monitor.get_measured_power(sensor_id)

    def _running_draw_for_appliance(self, appliance_entity_id: str) -> float:
        """
        Return what a running appliance's sensor reads, 0 when it is not running.

        What is kept of a shed appliance to size its restore. A reading under
        the learner's running floor is standby, not a size: a tank shed while
        its thermostat was satisfied was released into 8 W of headroom, held
        8 W for it, and then drew its whole element.
        """
        sensor_id = self._appliance_controller.get_sensor_for_appliance(
            appliance_entity_id
        )
        if (
            not sensor_id
            or self._power_monitor.get_sensor_watts(sensor_id)
            < LEARN_RUNNING_FLOOR_WATT
        ):
            return 0.0
        return self._power_monitor.get_measured_power(sensor_id)

    def _learn_draw(self, event: Any) -> None:
        """Feed an appliance's own sensor reading to what is learned of it."""
        sensor_id = event.data.get("entity_id")
        appliance = self._appliance_controller.get_appliance_for_sensor(sensor_id)
        if appliance is None:
            return
        as_read = self._power_monitor.get_sensor_watts(sensor_id)
        watts = self._units.learn(
            as_read, self._appliance_controller.get_load_type(appliance)
        )
        learner = self._appliance_controller.learner
        before = learner.learned(appliance)
        if learner.add(appliance, watts, as_read=as_read):
            self._schedule_draw_save()
            if learner.learned(appliance) != before:
                for listener in list(self._appliance_listeners):
                    listener()

    def _schedule_draw_save(self) -> None:
        """
        Write the learned draws at most every DRAW_STORE_SAVE_DELAY_SECONDS.

        A delayed save restarts its delay on every call, and readings arrive
        every few seconds, so a plain delayed save would only ever be written
        at shutdown and a crash would lose everything learned since start.
        """
        if self._draw_store is None:
            return
        now = monotonic()
        if (
            self._last_draw_save is not None
            and now - self._last_draw_save < DRAW_STORE_SAVE_DELAY_SECONDS
        ):
            return
        self._last_draw_save = now
        self._draw_store.async_delay_save(
            self._appliance_controller.learner.snapshot, 1
        )

    def manages_entity(self, entity_id: str) -> bool:
        """Check if this PowerLoadBalancer instance manages the given entity."""
        if entity_id == self._main_power_sensor_entity_id:
            return True

        monitored_entities = [s.get(CONF_ENTITY_ID) for s in self._monitored_sensors]
        if entity_id in monitored_entities:
            return True

        appliance_entities = [s.get(CONF_APPLIANCE) for s in self._monitored_sensors]
        return entity_id in appliance_entities

    async def async_turn_off_appliance_service(
        self, entity_id: str, reason: str, context: Context | None = None
    ) -> None:
        """
        Handle the turn_off_appliance service call.

        Args:
            entity_id: Entity ID of the appliance to turn off.
            reason: Reason for turning off the appliance.
            context: Optional Home Assistant context.

        """
        await self._appliance_controller.turn_off_appliance_service(
            entity_id, reason, context
        )

    async def async_turn_on_appliance_service(
        self, entity_id: str, reason: str, context: Context | None = None
    ) -> None:
        """
        Handle the turn_on_appliance service call.

        Args:
            entity_id: Entity ID of the appliance to turn on.
            reason: Reason for turning on the appliance.
            context: Optional Home Assistant context.

        """
        await self._appliance_controller.turn_on_appliance_service(
            entity_id, reason, context
        )
