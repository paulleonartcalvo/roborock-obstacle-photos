"""Websocket API used by the obstacle map card."""

from __future__ import annotations

from datetime import timedelta
from functools import partial
from typing import Any

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.components.http.auth import async_sign_path
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from .const import DOMAIN, PET_TYPES, signal_map
from .manager import ObstaclePhotoManager, async_get_managers
from .views import photo_url

URL_EXPIRY = timedelta(hours=1)
LIVE_PATH_POINTS = 3000  # path points sent to a page that just opened


@callback
def async_register(hass: HomeAssistant) -> None:
    """Register the websocket commands."""
    websocket_api.async_register_command(hass, ws_obstacles)
    websocket_api.async_register_command(hass, ws_live)


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/obstacles"})
@callback
def ws_obstacles(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Return each vacuum's obstacles on the current map, all saved photos, rooms, carpets and restricted areas."""
    connection.send_result(
        msg["id"], [_vacuum_payload(hass, manager) for manager in async_get_managers(hass)]
    )


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/live"})
@callback
def ws_live(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Send where each robot is and the path it drives, on every new map.

    Only the points driven since the last message are sent. ``path_start`` is
    the place of the first one in the whole path; 0 means the path starts over.
    """
    sent: dict[str, list[tuple[int, int]]] = {}

    @callback
    def send(manager: ObstaclePhotoManager) -> None:
        path, before = manager.path, sent.get(manager.duid)
        if before is None:
            start = max(0, len(path) - LIVE_PATH_POINTS)
        elif path[: len(before)] == before:
            start = len(before)
        else:
            start = 0
        sent[manager.duid] = path
        connection.send_message(
            websocket_api.event_message(
                msg["id"],
                {
                    "duid": manager.duid,
                    "position": manager.position,
                    "path": path[start:],
                    "path_start": start,
                    "path_codes": manager.path_codes[start : len(path)],
                    "map_time": manager.map_time,
                },
            )
        )

    managers = async_get_managers(hass)
    unsubs = [
        async_dispatcher_connect(
            hass, signal_map(manager.duid), callback(partial(send, manager))
        )
        for manager in managers
    ] + [manager.async_add_viewer() for manager in managers]

    @callback
    def unsubscribe() -> None:
        for unsub in unsubs:
            unsub()

    connection.subscriptions[msg["id"]] = unsubscribe
    connection.send_result(msg["id"])
    for manager in managers:
        send(manager)


def _vacuum_payload(hass: HomeAssistant, manager: ObstaclePhotoManager) -> dict[str, Any]:
    def url(photo_id: str) -> str | None:
        if manager.photo(photo_id) is None:
            return None
        return async_sign_path(hass, photo_url(manager.duid, photo_id), URL_EXPIRY)

    current = [
        {
            "photo_id": obstacle.photo_id,
            "label": obstacle.label,
            "type": obstacle.obstacle_type,
            "is_pet": obstacle.obstacle_type in PET_TYPES,
            "confidence": obstacle.confidence,
            "x": obstacle.x,
            "y": obstacle.y,
            "captured_at": (manager.photo(obstacle.photo_id) or {}).get("captured_at"),
            "url": url(obstacle.photo_id),
        }
        for obstacle in manager.current_obstacles
    ]
    history = [
        {
            key: record.get(key)
            for key in (
                "photo_id",
                "label",
                "type",
                "is_pet",
                "confidence",
                "x",
                "y",
                "captured_at",
            )
        }
        | {"url": url(record["photo_id"])}
        for record in manager.photos()
    ]
    rooms = [
        {"id": room.segment, "outline": room.outline, "label": room.label}
        for room in manager.rooms
    ]
    return {
        "duid": manager.duid,
        "name": manager.device_name,
        "current": current,
        "history": history,
        "rooms": rooms,
        "carpets": manager.carpets,
        "areas": manager.areas,
    }
