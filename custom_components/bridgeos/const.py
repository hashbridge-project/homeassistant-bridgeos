"""Constants for the BridgeOS Home Assistant integration.

This integration is exclusively for BridgeOS miners. It talks to the on-miner
``/v1`` HTTP API and never opens any of the miner's browser WebSocket slots.
"""

from __future__ import annotations

from typing import Final

DOMAIN: Final = "bridgeos"

# --- Identity gate -----------------------------------------------------------
# Every discovery and connection validation checks that the device reports this
# exact firmware name (GET /v1/system -> "name", or /v1/snapshot ->
# identity.name) or this brand slug (/v1/snapshot -> identity.brand.slug).
# Any device that returns a different firmware name is rejected fail-closed.
FIRMWARE_NAME: Final = "BridgeOS"
BRAND_SLUG: Final = "bridgeos"

# --- SCRAM-SHA-256 admin authentication --------------------------------------
AUTH_SCHEME: Final = "bridgeos-auth-v1"
CLIENT_KEY_LABEL: Final = "BridgeOS Client Key"
AUTH_KDF: Final = "pbkdf2-hmac-sha256"
SESSION_COOKIE: Final = "bridgeos_session"
VIEW_HEADER: Final = "X-BridgeOS-View"
DEFAULT_USERNAME: Final = "admin"

# --- Config entry kinds ------------------------------------------------------
ENTRY_TYPE_MINER: Final = "miner"
ENTRY_TYPE_ZONE: Final = "zone"

# --- Config / option keys ----------------------------------------------------
CONF_ENTRY_TYPE: Final = "entry_type"
CONF_BASE_URL: Final = "base_url"
CONF_HOST: Final = "host"
CONF_PORT: Final = "port"
CONF_USE_TLS: Final = "use_tls"
CONF_VERIFY_SSL: Final = "verify_ssl"
CONF_AUTH_TIER: Final = "auth_tier"
CONF_USERNAME: Final = "username"
CONF_PASSWORD: Final = "password"
CONF_VIEWER_KEY: Final = "viewer_key"
CONF_MAC: Final = "mac"
CONF_POLL_INTERVAL: Final = "poll_interval"
CONF_WEAR_MIN_INTERVAL: Final = "wear_min_interval_s"
CONF_WEAR_DEADBAND: Final = "wear_deadband_w"

# Auth tiers
AUTH_TIER_ADMIN: Final = "admin"
AUTH_TIER_VIEWER: Final = "viewer"
AUTH_TIER_OPEN_READ: Final = "open_read"

# --- Zone config keys --------------------------------------------------------
CONF_ZONE_NAME: Final = "zone_name"
CONF_ZONE_MEMBERS: Final = "members"
CONF_TEMPERATURE_ENTITY: Final = "temperature_entity_id"
CONF_ZONE_MAX_W: Final = "zone_max_w"
CONF_MAX_ROOM_CUTOFF_C: Final = "max_room_cutoff_c"
CONF_SENSOR_STALE_TIMEOUT: Final = "sensor_stale_timeout_s"
CONF_SENSOR_UNAVAILABLE_POLICY: Final = "sensor_unavailable_policy"
CONF_REGULATION_MODE: Final = "regulation_mode"
CONF_MIN_ON_S: Final = "min_on_s"
CONF_MIN_OFF_S: Final = "min_off_s"
CONF_STAGGER_START_S: Final = "stagger_start_s"
CONF_FOLLOW_CLIMATE_SETPOINT: Final = "follow_climate_setpoint"
CONF_LEAD_OFFSET_C: Final = "lead_offset_c"

# --- Defaults ----------------------------------------------------------------
DEFAULT_POLL_INTERVAL_S: Final = 10
MIN_POLL_INTERVAL_S: Final = 5
MAX_POLL_INTERVAL_S: Final = 60

DEFAULT_WEAR_MIN_INTERVAL_S: Final = 60
DEFAULT_WEAR_DEADBAND_W: Final = 25.0

DEFAULT_SENSOR_STALE_TIMEOUT_S: Final = 0
DEFAULT_MIN_ON_S: Final = 600
DEFAULT_MIN_OFF_S: Final = 600
DEFAULT_STAGGER_START_S: Final = 10
DEFAULT_MAX_ROOM_CUTOFF_AIR_C: Final = 30.0
DEFAULT_MAX_ROOM_CUTOFF_HYDRONIC_C: Final = 65.0
DEFAULT_LEAD_OFFSET_C: Final = 0.5
MIN_LEAD_OFFSET_C: Final = -3.0
MAX_LEAD_OFFSET_C: Final = 3.0
POWER_LIMIT_STEP_W: Final = 10

# Energy integration
ENERGY_GAP_PAUSE_S: Final = 120

# --- Sensor-unavailable policies ---------------------------------------------
POLICY_CURTAIL_OFF: Final = "curtail_off"
POLICY_DROP_TO_MIN: Final = "drop_to_min_watts"
POLICY_HOLD_LAST: Final = "hold_last_output"
SENSOR_POLICIES: Final = (POLICY_CURTAIL_OFF, POLICY_DROP_TO_MIN, POLICY_HOLD_LAST)

# --- Zone regulation ---------------------------------------------------------
REGULATION_THROTTLE_THEN_CURTAIL: Final = "throttle_then_curtail"
REGULATION_THROTTLE_ONLY: Final = "throttle_only"
REGULATION_MODES: Final = (REGULATION_THROTTLE_THEN_CURTAIL, REGULATION_THROTTLE_ONLY)
CURTAIL_OVERSHOOT_C: Final = 0.75

# --- Climate presets ---------------------------------------------------------
PRESET_COMFORT: Final = "Comfort"
PRESET_ECO: Final = "Eco"
PRESET_MANUAL_BUDGET: Final = "Manual Budget"
ZONE_PRESETS: Final = (PRESET_COMFORT, PRESET_ECO, PRESET_MANUAL_BUDGET)

# --- Miner phase enumeration -------------------------------------------------
PHASE_BOOTING: Final = "booting"
PHASE_STARTING: Final = "starting"
PHASE_WARMING: Final = "warming"
PHASE_TUNING: Final = "tuning"
PHASE_HASHING: Final = "hashing"
PHASE_CURTAILED: Final = "curtailed"
PHASE_STOPPED: Final = "stopped"
PHASE_LATCHED: Final = "latched"
PHASE_STALE: Final = "stale"
MINER_PHASES: Final = (
    PHASE_BOOTING,
    PHASE_STARTING,
    PHASE_WARMING,
    PHASE_TUNING,
    PHASE_HASHING,
    PHASE_CURTAILED,
    PHASE_STOPPED,
    PHASE_LATCHED,
    PHASE_STALE,
)

# Platforms a miner entry sets up.
MINER_PLATFORMS: Final = (
    "sensor",
    "binary_sensor",
    "switch",
    "number",
    "select",
    "button",
)
ZONE_PLATFORMS: Final = ("climate", "number", "select", "sensor", "binary_sensor")
