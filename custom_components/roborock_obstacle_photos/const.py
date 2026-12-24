"""Constants for Roborock Obstacle Photos."""

from datetime import timedelta

from homeassistant.const import Platform

DOMAIN = "roborock_obstacle_photos"
ROBOROCK_DOMAIN = "roborock"

PLATFORMS = [Platform.BUTTON, Platform.IMAGE, Platform.MEDIA_PLAYER, Platform.SENSOR]

EVENT_NEW_PHOTO = f"{DOMAIN}_new_photo"

CARD_URL = f"/{DOMAIN}/roborock-obstacle-map-card.js"

STORAGE_VERSION = 1

CONF_RETENTION_DAYS = "retention_days"
CONF_OBSTACLE_TYPES = "obstacle_types"
PRUNE_INTERVAL = timedelta(hours=6)

# Obstacle type codes the robot uses for animals (see vacuum-map-parser-roborock).
PET_TYPES = frozenset({49, 50})

# While a page shows the robot live: seconds between maps, and how long to leave
# a robot alone that was slow or did not answer.
LIVE_INTERVAL = 10
LIVE_RETRY = 30
LIVE_SLOW = 3
LIVE_TIMEOUT = 8
# States (names in python-roborock) in which the robot moves around.
DRIVING_STATES = frozenset(
    {
        "cleaning",
        "docking",
        "going_to_target",
        "going_to_wash_the_mop",
        "manual_mode",
        "mapping",
        "remote_control_active",
        "returning_home",
        "segment_cleaning",
        "spot_cleaning",
        "zoned_cleaning",
    }
)


def signal_updated(duid: str) -> str:
    """Dispatcher signal sent when a device's photos change."""
    return f"{DOMAIN}_updated_{duid}"


def signal_map(duid: str) -> str:
    """Dispatcher signal sent as soon as a new map from this vacuum was read."""
    return f"{DOMAIN}_map_{duid}"
