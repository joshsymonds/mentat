"""Constants for the mentat integration."""

DOMAIN = "mentat"

CONF_BASE_URL = "base_url"
DEFAULT_BASE_URL = "http://127.0.0.1:8484"

# mentat session ids are namespaced so a daemon shared with other surfaces
# can never collide with HA's conversation ids.
SESSION_PREFIX = "ha-"

# Assist identifies the surface. The owner of the installation may be
# different from the person at the microphone, even within one conversation.
TURN_META = {"surface": "home-assistant"}
TURN_EFFORT = "low"
