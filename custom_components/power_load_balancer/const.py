"""Constants for the Power Load Balancer integration."""

DOMAIN = "power_load_balancer"
ISSUE_TRANSLATION_KEY_DEVICE_UNAVAILABLE = "device_unavailable"
ISSUE_TRANSLATION_KEY_DEVICE_NOT_CONTROLLABLE = "device_not_controllable"
# What a configured entity that does not exist costs, and where it is set, by the
# role `_tracked_entities` gives it.
NOT_REGISTERED_TRANSLATION_KEYS = {
    "main_power_sensor": "main_meter_not_registered",
    "appliance": "appliance_not_registered",
    "power_sensor": "appliance_sensor_not_registered",
    "current_sensor": "appliance_sensor_not_registered",
    "voltage_sensor": "voltage_sensor_not_registered",
    "budget_source": "budget_source_not_registered",
    "input_meter_sensor": "input_meter_not_registered",
    "battery_sensor": "battery_sensor_not_registered",
}

# A restart makes every entity briefly unavailable, and some integrations take
# minutes to come back. Raising on the first miss turns an ordinary restart
# into a repair per balanced entity, so an outage has to persist before it
# counts as one.
UNAVAILABLE_DEBOUNCE_SECONDS = 300

# Availability is re-judged on a sweep rather than on state edges alone: a
# dead entity sends no event to say it is still dead, and an entity that came
# back while the listener was still being registered would otherwise stay
# flagged forever.
ENTITY_HEALTH_SWEEP_SECONDS = 60

CONF_MAIN_POWER_SENSOR = "main_power_sensor"
CONF_POWER_SENSORS = "power_sensors"
CONF_POWER_BUDGET_WATT = "power_budget_watt"
CONF_APPLIANCE = "appliance"
CONF_IMPORTANCE = "importance"
# Importance runs 1 to 10: the lowest is shed first and restored last.
DEFAULT_IMPORTANCE = 5
CONF_COOLDOWN_SECONDS = "cooldown_seconds"
CONF_DEVICE_COOLDOWN = "device_cooldown"
CONF_NOMINAL_POWER_WATT = "nominal_power_watt"
CONF_POWER_DRAW_MODE = "power_draw_mode"

# What the balancer counts in. Power (W or VA) is the default and the
# behaviour of every release before 2.2. Current (A) suits a supply limited by
# breakers: the main meter and every budget are amps, and each appliance's
# watts become amps at the voltage it gets. Stored budgets keep their
# power_budget_watt key names and are read in this unit.
CONF_MEASURE_UNIT = "measure_unit"
MEASURE_POWER = "power"
MEASURE_CURRENT = "current"
MEASURE_UNITS = (MEASURE_POWER, MEASURE_CURRENT)
DEFAULT_MEASURE_UNIT = MEASURE_POWER
CONF_VOLTAGE_SENSOR = "voltage_sensor"
CONF_FALLBACK_VOLTAGE = "fallback_voltage"
# Nameplates are rated at this voltage, and a unit switch converts budgets
# at it.
NOMINAL_VOLTAGE = 230.0
DEFAULT_FALLBACK_VOLTAGE = 230
# A voltage reading outside this range (an outage reading 0, a sensor in mV,
# a glitch) is ignored and the last good one kept.
VOLTAGE_MIN_VALID = 100.0
VOLTAGE_MAX_VALID = 300.0
# The largest budget in amps the settings form and the budget number accept.
AMPS_BUDGET_MAX = 1000
# Per appliance, used only when measuring in amps. A resistive load (heating
# element) draws less current when the voltage sags; a constant-power load
# (inverter AC, charger) draws more. It decides how a size in watts becomes
# amps while the appliance is off, and how learned readings are kept.
CONF_LOAD_TYPE = "load_type"
LOAD_RESISTIVE = "resistive"
LOAD_CONSTANT_POWER = "constant_power"
LOAD_TYPES = (LOAD_RESISTIVE, LOAD_CONSTANT_POWER)
DEFAULT_LOAD_TYPE = LOAD_RESISTIVE
# Optional per appliance: a sensor reading its current in amps. While the
# appliance runs, its reading is the appliance's draw in amps.
CONF_CURRENT_SENSOR = "current_sensor"
CONF_RATED_CURRENT = "rated_current"

# Each appliance is a config subentry of this type. Its data is the per-
# appliance settings plus whether it is balanced at all, which its switch
# flips: an appliance put away for the season keeps its settings and learned
# draw and raises nothing while it is out.
SUBENTRY_APPLIANCE = "appliance"
CONF_BALANCING_ENABLED = "balancing_enabled"

# Added to the configuration handed to the balancer at setup, never stored:
# which subentry each appliance came from, and every configured appliance,
# balanced or not, so what was learned about one that is put away is kept.
CONF_SUBENTRY_ID = "subentry_id"
CONF_ALL_APPLIANCES = "all_appliances"

DEFAULT_NOMINAL_POWER_WATT = 0

# How an appliance's draw is sized when its sensor cannot say (it is off,
# shed, or polls too slowly to have caught up): learned from what the sensor
# has measured while it ran, or a fixed value the user enters. An appliance
# configured before this choice existed is fixed when it carries a nameplate
# value and learned when it does not, so nothing changes on upgrade.
POWER_DRAW_LEARN = "learn"
POWER_DRAW_FIXED = "fixed"
# The current printed on the appliance's label, in amps. Offered when the
# balancer measures in amps: it covers a compressor's power factor, which
# watts miss.
POWER_DRAW_RATED = "rated"
POWER_DRAW_MODES = (POWER_DRAW_LEARN, POWER_DRAW_FIXED, POWER_DRAW_RATED)
DEFAULT_POWER_DRAW_MODE = POWER_DRAW_LEARN

# Learning keeps the most recent readings taken while the appliance ran and
# uses a high percentile, not the median: a water heater can step between two
# levels within one cycle, and sizing on the lower one would under-reserve for
# the step. Readings below the floor are standby, not running. Until enough
# readings exist the draw stays unknown, as it was before learning.
LEARN_RUNNING_FLOOR_WATT = 50
LEARN_WINDOW_SAMPLES = 500
LEARN_MIN_SAMPLES = 20
LEARN_PERCENTILE = 95
DRAW_STORE_VERSION = 1
DRAW_STORE_SAVE_DELAY_SECONDS = 300

SERVICE_TURN_OFF_APPLIANCE = "turn_off_appliance"
SERVICE_TURN_ON_APPLIANCE = "turn_on_appliance"

DEFAULT_COOLDOWN_SECONDS = 10

CONF_SUSTAINED_ENABLED = "sustained_shedding_enabled"
CONF_SUSTAINED_THRESHOLD_PERCENT = "sustained_threshold_percent"
CONF_SUSTAINED_DURATION_SECONDS = "sustained_duration_seconds"

DEFAULT_SUSTAINED_ENABLED = False
DEFAULT_SUSTAINED_THRESHOLD_PERCENT = 80
DEFAULT_SUSTAINED_DURATION_SECONDS = 60

SUSTAINED_ESCALATION_WINDOW_SECONDS = 180
SUSTAINED_ESCALATION_DWELL_SECONDS = 15
SUSTAINED_DISARM_GRACE_SECONDS = 15
SHED_VERIFY_GRACE_SECONDS = 45

# A budget shed whose turn-off raised (the appliance still running) leaves
# that rung out of the ladder for this long, doubling with each failure up
# to the cap, so the rungs above it are shed meanwhile. Retried on every
# reading, one wedged device blocked the whole ladder.
SHED_RETRY_SECONDS = 30

# An over-budget shed is held off the house total at most this long when the
# meter does not show it land. Longer, a turn-off accepted but not obeyed hid
# a real overload from the next rung.
SHED_LANDING_SECONDS = 20

# Over the full budget with nothing left to shed: said once it has lasted
# UNSHED_NOTICE_SECONDS (a motor starting is over before anybody could act on a
# notice), and not again until no reading has been over the budget for
# UNSHED_EPISODE_END_SECONDS: a load that swings across it is one overload, not
# one per swing. The first is longer than SHED_LANDING_SECONDS, so the last
# shed has landed by then.
UNSHED_NOTICE_SECONDS = 30
UNSHED_EPISODE_END_SECONDS = 300

# A drop this small, in engine units, is rounding and not a load: the room
# left on a reading less what is already held can come out as 1e-16 instead
# of 0. Held, it kept the count of an earlier shed alive under the next
# real one, which then could not be seen landing until its time was up.
SHED_HOLD_FLOOR = 1e-6
SHED_RETRY_MAX_SECONDS = 900
POWER_TICK_SWEEP_SECONDS = 10

# A main meter silent this long has stopped reporting even if it still shows
# a number; balancing pauses rather than act on a house it cannot see.
METER_STALE_SECONDS = 300

# An appliance adopted at startup was shed before this process began, so its
# power sensor reads zero and there is no way to size what restoring it costs.
# Restoring it only in a demonstrably quiet house bounds that uncertainty
# without leaving it suppressed forever.
RESTORE_UNKNOWN_SIZE_FRACTION = 0.5

# Headroom kept back when restoring an appliance of known size, as a share of
# the effective budget. Restoring onto the exact ceiling would arm the
# sustained-load dwell at once, and meter noise would finish the job.
RESTORE_MARGIN_FRACTION = 0.02

# How long after the balancer starts restoring an appliance its move back to
# drawing still counts as that restore. The state change reaches the turn-on
# handler like anybody else's; inside this window it is the balancer's own
# action and must not be judged by the turn-on veto meant for people.
OWN_RESTORE_GRACE_SECONDS = 30

# Restores are spaced out. After one, the next waits this long, so two
# appliances never come back in the same evaluation and the meter has time to
# show the first one before the second is sized against it.
RESTORE_SPACING_SECONDS = 30

# What a restored appliance is expected to draw is held back from the
# headroom until its own power sensor shows it drawing, or until this long has
# passed. A released water heater can stay idle for a while: generic water
# heater staggers its tanks (60 s after a sibling switches on) and a tank at
# temperature does not heat at all, and its meter may report up to a minute
# late. Without the hold, a second appliance would be sized against headroom
# the first is about to take; without the bound, an appliance that never
# draws would block every restore after it.
RESTORE_SETTLE_SECONDS = 150

# A restored appliance counts as drawing once its sensor reads at least this
# share of what it was expected to draw.
RESTORE_SETTLED_FRACTION = 0.5

# An appliance shed again within this long of its own restore doubles its
# cooldown, up to the cap; one that stayed on this long when it is shed again,
# or a rise of the budget, ends the doubling. A tank that fit at restore time
# and not two minutes later was otherwise shed and restored every 5-6 minutes
# for as long as that lasted, a relay operation and a 2 kW step each round.
REPEAT_SHED_WINDOW_SECONDS = 300
REPEAT_SHED_RESET_SECONDS = 600
REPEAT_SHED_COOLDOWN_CAP_SECONDS = 1800

# What the balancer has shed, and the modes it must give back, survive a
# restart or a reload of the entry in this store. Without it a climate or a
# switch shed just before either stayed off: unlike a managed shed, plain
# "off" says nothing about who turned it off.
SHED_STORE_VERSION = 1
SHED_STORE_SAVE_DELAY_SECONDS = 1
# Marks a saved shed whose size is the one at the nominal voltage (2.2.2 on).
SHED_SIZE_BASIS_NOMINAL = "nominal"


def shed_store_key(entry_id: str) -> str:
    """Return the storage key of one entry's shed record."""
    return f"power_load_balancer.{entry_id}.shed"


def draw_store_key(entry_id: str) -> str:
    """Return the storage key of one entry's learned appliance draws."""
    return f"power_load_balancer.{entry_id}.draw"


CONF_NOTIFY_SERVICES = "notify_services"

# The budget can follow a sensor that names the supply carrying the house
# (for instance solar, utility, generator), each supply with its own budget.
# Stored as {state: watts}. A drop applies at once, because the new supply
# may already be overloaded; a rise waits BUDGET_RAISE_DELAY so a supply that
# flickers back for a moment does not restore appliances onto it.
CONF_BUDGET_SOURCE_ENTITY = "budget_source_entity"
CONF_BUDGET_SOURCE_MAP = "budget_source_map"
CONF_BUDGET_RAISE_DELAY_SECONDS = "budget_raise_delay_seconds"
DEFAULT_BUDGET_RAISE_DELAY_SECONDS = 60

CURRENT_UNITS = ("A", "mA", "kA")
"""The units a sensor must report to be read as a current."""

# A supply with a limit of its own behind an inverter (a generator) is
# judged on the current taken from it, read by its own sensor, while its
# budget is in force; the whole house is then held under the output limit
# instead. Current mode with a variable budget only. The limit is stored
# in amps and the states are names from the budget source map.
CONF_INPUT_CHECK = "input_check"
CONF_INPUT_METER_SENSOR = "input_meter_sensor"
CONF_INPUT_METER_STATES = "input_meter_states"
CONF_OUTPUT_LIMIT_AMPS = "output_limit_amps"

# Whether the budget is one fixed figure or follows the source entity. Not
# stored: the presence of a source entity is the mode, so switching back to
# fixed keeps the per-state budgets for next time.
CONF_BUDGET_MODE = "budget_mode"
BUDGET_MODE_FIXED = "fixed"
BUDGET_MODE_SOURCE = "source"
BUDGET_MODES = (BUDGET_MODE_FIXED, BUDGET_MODE_SOURCE)

# The per-state form offers the states the source entity declares (an enum
# sensor or a select lists them), the ones the recorder saw it report in this
# many days, and its current one, so nobody has to type a state from memory.
BUDGET_SOURCE_HISTORY_DAYS = 30
BUDGET_SOURCE_MAX_STATES = 30

# Battery protection. A battery level is an amount of energy, not a load:
# shedding one appliance does not bring it back, so nothing is stepped
# through. At or below the cutoff, with no supply carrying the house, every
# balanced appliance is turned off, and held off until the battery is back
# above the cutoff by the margin or a supply takes over. The dwell rides out
# a battery that reports 0 % for one poll; the margin keeps the appliances
# coming back from pulling the level straight under the cutoff again.
# The checkbox, the sensor and the supply states are settings. The cutoff and
# whether protection is armed are entities, changed without a reload.
CONF_BATTERY_PROTECTION = "battery_protection"
CONF_BATTERY_ENTITY = "battery_entity"
CONF_BATTERY_SUPPLY_STATES = "battery_supply_states"
CONF_BATTERY_CUTOFF_PERCENT = "battery_cutoff_percent"
CONF_BATTERY_ARMED = "battery_armed"
# The balancer's Enabled switch, kept in the entry like the two above. Kept
# only as the switch's restored state, a hard stop within 15 minutes of
# switching it back on brought the balancer back disabled.
CONF_BALANCER_ENABLED = "balancer_enabled"
DEFAULT_BATTERY_CUTOFF_PERCENT = 20
BATTERY_CUTOFF_MIN_PERCENT = 5
BATTERY_CUTOFF_MAX_PERCENT = 95
BATTERY_RESTORE_MARGIN_PERCENT = 5
BATTERY_ARMING_SECONDS = 60
BATTERY_RETRY_MAX_SKIPS = 14
"""
The most looks skipped between two tries at an appliance that will not turn off.

It is tried again at the next look, then after 1, 3 and 7 skipped looks, and
from then on every fifteenth: a device that does not answer is not asked
every minute of the night, with a problem logged each time.
"""

# Read-only now: entries saved before delivery became a per-category choice
# still carry these, and notify_channels.resolve_notify_channels translates
# them. Nothing writes them any more -- do not offer them in the config flow.
CONF_NOTIFY_PERSISTENT = "notify_persistent"
CONF_NOTIFY_CATEGORIES = "notify_categories"
CONF_NOTIFY_SERVICE = "notify_service"
DEFAULT_NOTIFY_PERSISTENT = False
DEFAULT_NOTIFY_SERVICE = ""

# What a balancer event is about. Every event is always recorded and put on
# the bus; these only decide which ones are worth interrupting someone for.
NOTIFY_SHED = "shed"
NOTIFY_RESTORE = "restore"
NOTIFY_BUDGET = "budget"
NOTIFY_PROBLEM = "problem"

# Order matters: it is the order of the rows on the settings page.
NOTIFY_CATEGORIES = (NOTIFY_SHED, NOTIFY_RESTORE, NOTIFY_BUDGET, NOTIFY_PROBLEM)
# Written to the event log and the bus like any event, with no channel of its
# own: for the single lines of something already announced as a whole.
RECORD_ONLY = "record"

# Where each category is delivered. Chosen per category, because the answer
# is rarely the same for a shed and for a budget change.
CONF_NOTIFY_CHANNELS = "notify_channels"

CHANNEL_NONE = "none"
CHANNEL_PERSISTENT = "persistent"
CHANNEL_SERVICE = "service"
CHANNEL_BOTH = "both"

NOTIFY_CHANNELS = (CHANNEL_NONE, CHANNEL_PERSISTENT, CHANNEL_SERVICE, CHANNEL_BOTH)

EVENT_POWER_LOAD_BALANCER = "power_load_balancer_event"

SHED_AWARE_PLATFORMS: dict[str, dict[str, str]] = {
    "generic_water_heater": {
        "domain": "generic_water_heater",
        "shed": "shed",
        "release": "release",
        "shed_attribute": "load_shed",
    },
}

SUPPORTED_APPLIANCE_DOMAINS = (
    "switch",
    "light",
    "climate",
    "media_player",
    "water_heater",
)
NON_BINARY_ACTIVE_STATE_DOMAINS = ("climate", "media_player", "water_heater")

ATTR_ENTITY_ID = "entity_id"
ATTR_REASON = "reason"

DEVICE_MANUFACTURER = "Power Load Balancer"
DEVICE_MODEL = "Power Load Balancer"


def appliance_control_issue_id(entity_id: str) -> str:
    """Return the Repairs id raised when controlling an appliance finds it gone."""
    return f"{entity_id}_unavailable"
