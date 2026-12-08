"""Constants for the MeatStick BLE integration.

Protocol notes (confirmed by live capture 2026-05):

Advertisement path (passive, always-on):
    Service data UUID 0xAE0B, 14-byte payload.
    Byte 5 top 2 bits = page selector (0=A, 1=B, 2=S, 3=Ambient).
    Bytes 3-4 little-endian = probe temperature (same value on every page).
    Calibration (two sessions, R2=0.993):
        T(F) = 0.005892 * raw34_le + 19.903   (~170 counts/F)

GATT path (active connection, per-session rich data):
    Nordic UART Service   6e400001-b5a3-f393-e0a9-e50e24dcca9e
    RX (write)            6e400002-...     handle 0x0015
    TX (notify)           6e400003-...     handle 0x0012
    Handshake:
        1. Enable notifications on TX (write 0100 to CCCD 0x0013)
        2. Write 46 B8 68 00 00 00 BA to RX  -> probe acks 46 B8 68 09 00 00 BA
        3. Write 46 B8 68 01 00 00 BA to RX  -> probe sends config, then
                                                20-byte TX notifications
    Data packet (20 bytes), confirmed layout:
        byte0        = 0x04 (record type)
        bytes[1:3]   = int16 LE, hundredths of degF (7218 -> 72.18 F)
        byte4        = status/flags
        bytes[5:20]  = ** per-sensor layout TBD **
                      (hypothesis: three more int16 LE sensor values at
                       offsets 5-6, 7-8, 9-10 for the other probes; will
                       be confirmed/revised after a differential capture
                       with the four sensors at distinct temperatures)
"""
from __future__ import annotations

DOMAIN = "meatstick_ble"

# BLE service / characteristic UUIDs
MEATSTICK_ADVERT_SERVICE_UUID = "0000ae0b-0000-1000-8000-00805f9b34fb"
NUS_SERVICE_UUID = "6e400001-b5a3-f393-e0a9-e50e24dcca9e"
NUS_RX_CHAR_UUID = "6e400002-b5a3-f393-e0a9-e50e24dcca9e"
NUS_TX_CHAR_UUID = "6e400003-b5a3-f393-e0a9-e50e24dcca9e"

# Handshake / control payloads
HANDSHAKE_CMD_1 = bytes.fromhex("46B8680000" + "00BA")   # 46 B8 68 00 00 00 BA
HANDSHAKE_CMD_2 = bytes.fromhex("46B8680100" + "00BA")   # 46 B8 68 01 00 00 BA (request sync)
HANDSHAKE_CMD_HDR = bytes.fromhex("46B868")  # control-frame header
HANDSHAKE_CMD_TRL = 0xBA                     # control-frame trailer
# Subtype byte in the control frame:
#   0x08 = probe says "sync complete, I have nothing more right now"
#   0x09 = probe says "ready, request your next batch" -- app responds with
#          CMD_2 to pull another batch of data.
CTRL_SUBTYPE_SYNC_DONE = 0x08
CTRL_SUBTYPE_READY = 0x09
# Any of these means "we can poll for more data by re-sending CMD_2."
CTRL_SUBTYPES_REQUEST_MORE = (CTRL_SUBTYPE_SYNC_DONE, CTRL_SUBTYPE_READY)

# Data packet magic
DATA_PACKET_TYPE = 0x04
DATA_PACKET_LEN = 20

# Advertisement calibration (fitted from two sessions, R2=0.993)
ADV_CAL_M = 0.005892
ADV_CAL_B = 19.903

# Sensor identifiers (used for entity keys and page->name mapping)
SENSOR_A = "probe_a"
SENSOR_B = "probe_b"
SENSOR_S = "probe_s"
SENSOR_AMBIENT = "ambient"
SENSOR_MAIN = "probe"   # the single advert-derived temperature

ALL_SENSORS = (SENSOR_A, SENSOR_B, SENSOR_S, SENSOR_AMBIENT)

PAGE_SENSOR = {0: SENSOR_A, 1: SENSOR_B, 2: SENSOR_S, 3: SENSOR_AMBIENT}

# ===== Data-packet layout =====
# As of v0.2.0 the 20-byte GATT TX notification is decoded as 4x 5-byte
# log records using the lookup-table algorithm from the official MeatStick
# Android app (decompiled FirstActivity.java). See parser.decode_gatt_packet.
# No more fixed-offset-into-packet constants are needed; the bit layout is
# inlined in parser._decode_record.

# Reconnect / retry
RECONNECT_INTERVAL_SECONDS = 5
# If we haven't heard an advertisement from a probe in this many seconds,
# consider it out of range / powered off, and skip GATT connect attempts
# until a fresh advert arrives. Prevents log spam and wasted proxy slots
# when a probe is in a drawer or buried in a smoker with bad signal.
STALE_ADVERT_SECONDS = 60
NOTIFY_TIMEOUT_SECONDS = 10
HANDSHAKE_DELAY_SECONDS = 0.2
# The official app waits 3 seconds after service discovery before sending
# the first CMD_2. We match that so the probe is in the same state the
# app expects.
SERVICES_DISCOVERED_DELAY_SECONDS = 3.0
# After the probe says "sync done" (ack=08) and we did get new data this
# session, re-send CMD_2 immediately -- we're actively streaming and want to
# catch up to real-time. The previous 1-second delay introduced per-cycle
# drift that accumulated to tens of seconds of GATT lag during long cooks.
POLL_AFTER_SYNC_DONE_SECONDS = 0.0
# After ack=08 with no new data since the last ack=08, we voluntarily
# disconnect so the probe can advance its "last sent" pointer. The official
# app disconnects 1500ms after ack=08 (FirstActivity.java line 1263-1272).
RESYNC_DISCONNECT_SECONDS = 1.5
# Safety-net: when GATT lag exceeds this, force a resync disconnect even if
# ack=08 said "I have new data." Caps the worst-case drift during a cook so
# the dashboard can't fall more than this far behind real-time.
MAX_GATT_LAG_SECONDS = 30

# Probe internal counter rate (samples/second). The probe's 18-bit record
# timestamp advances at this rate, and the heartbeat counter in the 5-byte
# "nothing to sync" packets does too (empirically 1Hz).
PROBE_COUNTER_HZ = 1.0

# How "old" a GATT record can be, relative to the newest sample we've seen,
# before we drop it instead of applying it to current state. Covers the
# history-buffer drain case where the probe sends many minutes of samples
# before catching up to real-time -- we don't want the UI to sweep through
# every past reading.
GATT_STALE_SECONDS = 10

# Streaming-mode threshold: when lag <= this at ack=08 stale, we're caught
# up to real-time and should NOT tear the connection down. Instead poll
# CMD_2 again after STREAMING_POLL_INTERVAL_SECONDS to pick up new samples
# as the probe generates them. The connection stays warm, which is cheaper
# than reconnecting every few seconds (and in practice avoids ESP32 proxy
# BLE-stack exhaustion that was causing auth errors mid-cook).
STREAMING_LAG_THRESHOLD = 15
STREAMING_POLL_INTERVAL_SECONDS = 2.0

# ===== Cook configuration =====
# The MeatStick x4 Black probe itself has no concept of a "cook" -- it just
# samples temperature. All cook state (target temps, duration, alerts) lives
# entirely in the official app and is forwarded to a BR500 WiFi extender for
# remote notifications. We recreate that here natively in HA.
#
# These are user-configurable Number entities with sensible BBQ defaults.

# Target doneness (°F). Default to USDA-safe medium beef (135). Range covers
# chicken (165) down to rare steak (120) and up to pork shoulder pull (205).
COOK_TARGET_INTERNAL_DEFAULT = 135.0
COOK_TARGET_INTERNAL_MIN = 70.0
COOK_TARGET_INTERNAL_MAX = 260.0
COOK_TARGET_INTERNAL_STEP = 1.0

# How many degrees F below the target to fire the "nearly done" alert.
COOK_EARLY_WARNING_DEFAULT = 5.0
COOK_EARLY_WARNING_MIN = 0.0
COOK_EARLY_WARNING_MAX = 50.0
COOK_EARLY_WARNING_STEP = 1.0

# Ambient (pit / oven) target band. The probe gets an alert if ambient
# drifts outside [min, max]. Default is a smoker range for low-and-slow.
COOK_AMBIENT_MIN_DEFAULT = 200.0
COOK_AMBIENT_MAX_DEFAULT = 275.0
COOK_AMBIENT_MIN = 50.0
COOK_AMBIENT_MAX = 600.0
COOK_AMBIENT_STEP = 1.0

# Probe color codes carried in advert bytes 11-12 (3-bit field at >>12)
# See ActivityNew*.java radio buttons for the master list.
COLOR_CODE_TO_NAME: dict[int, str] = {
    0: "Black",
    1: "Red",
    2: "Yellow",
    3: "Green",
    4: "Gray",
    5: "Blue",
}

# Keys used in ConfigEntry.data to persist color/model between HA restarts
# so entity DeviceInfo can read them without waiting for the first advert.
CONF_COLOR = "color"
CONF_MODEL = "model_num"

# v0.4.0: device-role classification lives on each config entry so the
# platforms know whether to spin up probe entities or xtender entities
# without needing to re-run classification on every start.
#   - "probe":   the entry owns a real MeatStick probe (A/B/S/Ambient)
#   - "xtender": the entry owns a BR500/Xtender bridge; its own entities
#                are status-only, and its advert/GATT data routes to the
#                probe it's currently shadowing (identified by StickMac).
# Absent on legacy entries, which we treat as "probe" to preserve behavior.
CONF_ROLE = "device_role"
ROLE_PROBE = "probe"
ROLE_XTENDER = "xtender"

# The 4-hex-char StickMac derived from the device's BLE local name
# (chars 3-7). For a probe this is its own id; for an Xtender it's the
# id of whichever probe the Xtender was shadowing at discovery. Used as
# the join key when routing Xtender adverts to probe entities.
CONF_STICK_MAC = "stick_mac"

# Xtender SDK digit parsed from chars 20-21 of its BLE local name
# (per FirstActivity.java BLE scan).
CONF_XTENDER_SDK = "xtender_sdk"


def device_model_string(color_name: str | None) -> str:
    """Build the DeviceInfo.model string shown as the device heading in HA."""
    if color_name:
        return f"MeatStick {color_name}"
    return "MeatStick"

# Entity keys used by number / switch / binary_sensor platforms
NUMBER_TARGET_INTERNAL = "target_internal"
NUMBER_EARLY_WARNING = "early_warning_offset"
NUMBER_AMBIENT_MIN = "ambient_min"
NUMBER_AMBIENT_MAX = "ambient_max"
BINARY_COOK_ACTIVE = "cook_active"
BINARY_TARGET_REACHED = "target_reached"
BINARY_EARLY_WARNING_REACHED = "early_warning_reached"
BINARY_AMBIENT_IN_RANGE = "ambient_in_range"
BINARY_REACHABLE = "reachable"
SENSOR_COOK_ELAPSED = "cook_elapsed"
SENSOR_COOK_START = "cook_start_time"
