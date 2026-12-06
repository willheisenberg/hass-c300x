"""Constants for the BTicino Door Entry (Classe 300X) integration."""
import datetime as dt
from typing import Final

DOMAIN: Final = "doorentry"
MANUFACTURER: Final = "BTicino"
MODEL: Final = "Classe 300X"

# Config entry data
CONF_PLANT_ID: Final = "plant_id"
CONF_GATEWAY_ID: Final = "gateway_id"
CONF_OPEN_PASSWORD: Final = "open_password"  # PswOpen, OpenWebNet password
CONF_SIP_ACCOUNT: Final = "sip_account"
CONF_SIP_PASSWORD: Final = "sip_password"  # digest password for the cloud SIP proxy
# Alternative to the password: MD5(user:realm:password), as stored by the app (imported accounts)
CONF_SIP_HA1: Final = "sip_ha1"
CONF_CERT: Final = "certificate"
CONF_KEY: Final = "private_key"
CONF_CA: Final = "ca_chain"

# Options
CONF_DEVADDR: Final = "devaddr"
CONF_LOCKS: Final = "locks"
# locks that only open while their door station rings or talks (pedestrian door of a gate station)
CONF_RING_LOCKS: Final = "ring_locks"
CONF_STAIR_LIGHT: Final = "stair_light"
CONF_TALK_GAIN: Final = "talk_gain"
# "21=Front door, 230=Gate 1": names by bus address (door station of a ring, lock of an opening)
CONF_NAMES: Final = "names"
CONF_RECORD_CALLS: Final = "record_calls"  # save the visitor audio of answered calls as WAV
RECORDINGS_DIR: Final = "doorentry_recordings"
# Minutes between two images of every door station (each one is a short call: its screen lights up);
# 0 = only after rings and live views.
CONF_IMAGE_INTERVAL: Final = "image_interval"
DEFAULT_IMAGE_INTERVAL: Final = 60
# Only between these times (local, "HH:MM:SS"); the door stations are left alone at night
CONF_IMAGE_FROM: Final = "image_from"
CONF_IMAGE_UNTIL: Final = "image_until"
DEFAULT_IMAGE_FROM: Final = "07:00:00"
DEFAULT_IMAGE_UNTIL: Final = "22:00:00"

# Single door station: dev=2, P=0 → DEVADDR 20, door lock *8*19*20## (verified)
DEFAULT_DEVADDR: Final = "20"
DEFAULT_LOCKS: Final = "20"
DEFAULT_TALK_GAIN: Final = 18

# The ringing sensor turns off on the end-of-call frame; this is a safety net (rings last ≈ 29 s)
RING_TIMEOUT: Final = 60

# Certificate renewal: the Eliot cloud signs certificates for about 2 years
CONF_REMEMBER: Final = "remember_password"
RENEW_BEFORE: Final = dt.timedelta(days=30)
RENEW_CHECK_INTERVAL: Final = dt.timedelta(days=1)
