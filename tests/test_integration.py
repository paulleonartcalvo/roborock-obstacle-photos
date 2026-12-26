"""End-to-end test with a fake core Roborock coordinator."""

from __future__ import annotations

import asyncio
from datetime import timedelta
import json
from pathlib import Path
import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_capture_events

from roborock.data import RoborockStateCode
from homeassistant.components import media_source
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from custom_components.roborock_obstacle_photos.manager import _device_name, async_get_managers
from custom_components.roborock_obstacle_photos.const import DOMAIN, EVENT_NEW_PHOTO
from custom_components.roborock_obstacle_photos.map_obstacles import (
    obstacle_categories,
    parse_position,
    zone_coverage,
)

DUID = "testduid123"

# (type, photo id) for a synthetic map: four pets (type 49) and two shoes (type 2).
OBSTACLES = [(49, "001aaaaaaaaaaaaa"), (2, "002bbbbbbbbbbbbb"), (2, "003ccccccccccccc"),
             (49, "004ddddddddddddd"), (49, "005eeeeeeeeeeeee"), (49, "006fffffffffffff")]


def _path_block(points) -> bytes:
    data = b"".join(struct.pack("<HH", x, y) for x, y in points)
    return struct.pack("<HHIIIII", 3, 20, len(data), len(data), len(points), 4, 0)[:20] + data


def _position_block(position) -> bytes:
    """The robot's own block: x, y and, on most models, the direction it faces."""
    data = struct.pack(f"<{len(position)}i", *position)
    return struct.pack("<HHI", 8, 8, len(data)) + data


def _codes_block(codes) -> bytes:
    return struct.pack("<HHI", 18, 8, len(codes)) + bytes(codes)


def _synthetic_map(obstacles=OBSTACLES, path=(), position=None, codes=()) -> bytes:
    """A minimal Roborock map: file header, one image-like filler block, block 15."""
    header = b"rr" + struct.pack("<H", 20) + bytes(16)
    filler = struct.pack("<HHI", 2, 8, 4) + b"\x00" * 4
    records = b"".join(
        struct.pack("<HHHHHH", 1000 * i, 2000 + i, t, 90, 10, 0) + pid.encode() + bytes(8)
        for i, (t, pid) in enumerate(obstacles)
    )
    block = struct.pack("<HHIH", 15, 12, len(records), len(obstacles)) + bytes(2) + records
    robot = _position_block(position) if position else b""
    modes = _codes_block(codes) if codes else b""
    return header + filler + _path_block(path) + modes + robot + block


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Allow loading the integration under test."""


def _fake_coordinator(raw: bytes):
    listeners = []

    def add_update_listener(cb):
        listeners.append(cb)
        return lambda: listeners.remove(cb)

    async def get_photo(photo_id):
        return SimpleNamespace(photo_id=photo_id, image_content=b"\xff\xd8\xff" + photo_id.encode())

    properties_api = SimpleNamespace(
        home=SimpleNamespace(add_update_listener=add_update_listener),
        map_content=SimpleNamespace(raw_api_response=raw, refresh=AsyncMock()),
        status=SimpleNamespace(in_cleaning=0, in_returning=0, state=None),
        obstacle_photos=SimpleNamespace(get_photo=AsyncMock(side_effect=get_photo)),
    )
    coordinator = SimpleNamespace(
        duid=DUID,
        duid_slug=DUID,
        device_info={"name": "Qrevo Edge 3 Pro"},
        properties_api=properties_api,
        update_map=AsyncMock(),
    )
    return coordinator, listeners


async def _setup(hass: HomeAssistant, tmp_path: Path):
    """Set up a fake core Roborock entry and this integration."""
    hass.config.media_dirs = {"local": str(tmp_path)}
    coordinator, listeners = _fake_coordinator(_synthetic_map())

    roborock_entry = MockConfigEntry(domain="roborock", state=ConfigEntryState.LOADED)
    roborock_entry.add_to_hass(hass)
    roborock_entry.runtime_data = SimpleNamespace(v1=[coordinator])
    coordinator.config_entry = roborock_entry
    vacuum = dr.async_get(hass).async_get_or_create(
        config_entry_id=roborock_entry.entry_id,
        identifiers={("roborock", DUID)},
        name="Qrevo Edge 3 Pro",
    )

    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    # A stray device left by 0.1.0 under this integration's entry.
    stray = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={("roborock", DUID)}
    )
    er.async_get(hass).async_get_or_create(
        "image",
        DOMAIN,
        f"{DUID}_latest_pet_photo",
        config_entry=entry,
        device_id=stray.id,
        suggested_object_id="roborock_obstacle_photos_latest_pet_photo",
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert dr.async_get(hass).async_get(stray.id) is None
    migrated = er.async_get(hass).async_get("image.roborock_obstacle_photos_latest_pet_photo")
    assert migrated.device_id == vacuum.id
    return entry, coordinator, listeners, vacuum


async def test_saves_photos_and_creates_entities(hass: HomeAssistant, tmp_path: Path) -> None:
    """Photos from the map are fetched once, saved, announced and exposed."""
    events = async_capture_events(hass, EVENT_NEW_PHOTO)
    entry, coordinator, listeners, vacuum = await _setup(hass, tmp_path)

    saved = sorted(tmp_path.rglob("*.jpg"))
    assert len(saved) == 6
    assert len(events) == 6
    assert sum(e.data["is_pet"] for e in events) == 4

    entities = er.async_get(hass)
    sensor_id = entities.async_get_entity_id("sensor", DOMAIN, f"{DUID}_map_obstacles")
    pet_image_id = entities.async_get_entity_id("image", DOMAIN, f"{DUID}_latest_pet_photo")
    assert entities.async_get(sensor_id).device_id == vacuum.id
    assert entities.async_get(pet_image_id).device_id == vacuum.id

    sensor = hass.states.get(sensor_id)
    assert sensor.state == "6"
    assert sensor.attributes["saved_photos"] == 6
    pet_image = hass.states.get(pet_image_id)
    assert pet_image.attributes["label"] == "cat"

    # A later map update with the same obstacles fetches nothing new.
    get_photo = coordinator.properties_api.obstacle_photos.get_photo
    calls = get_photo.await_count
    for listener in listeners:
        listener()
    await hass.async_block_till_done()
    assert get_photo.await_count == calls
    assert len(events) == 6

    # State survives a reload.
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(pet_image_id).attributes["label"] == "cat"
    assert get_photo.await_count == calls


async def test_media_browser_and_photo_view(hass: HomeAssistant, tmp_path: Path, hass_client) -> None:
    """Photos can be browsed in the Media panel and fetched over HTTP."""
    assert await async_setup_component(hass, "media_source", {})
    await _setup(hass, tmp_path)

    root = await media_source.async_browse_media(hass, f"media-source://{DOMAIN}")
    titles = [child.title for child in root.children]
    assert titles[0] == "Pets"
    assert len(titles) == 2  # Pets + one day

    pets = await media_source.async_browse_media(hass, root.children[0].media_content_id)
    assert len(pets.children) == 4
    assert all(child.thumbnail and "authSig=" in child.thumbnail for child in pets.children)

    day = await media_source.async_browse_media(hass, root.children[1].media_content_id)
    assert len(day.children) == 6

    resolved = await media_source.async_resolve_media(hass, pets.children[0].media_content_id, None)
    assert resolved.mime_type == "image/jpeg"

    client = await hass_client()
    response = await client.get(resolved.url)
    assert response.status == 200
    assert (await response.read()).startswith(b"\xff\xd8\xff")
    assert (await client.get(f"/api/{DOMAIN}/photo/{DUID}/nope")).status == 404


async def test_card_feed_and_script(hass: HomeAssistant, tmp_path: Path, hass_client, hass_ws_client) -> None:
    """The websocket feed lists obstacles with signed photo URLs; the card JS is served."""
    await _setup(hass, tmp_path)

    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": f"{DOMAIN}/obstacles"})
    result = (await ws.receive_json())["result"]
    assert len(result) == 1
    vacuum = result[0]
    assert vacuum["duid"] == DUID
    assert len(vacuum["current"]) == 6
    assert len(vacuum["history"]) == 6
    pet = next(item for item in vacuum["current"] if item["is_pet"])
    assert pet["confidence"] == 90
    assert "authSig=" in pet["url"]

    client = await hass_client()
    photo = await client.get(pet["url"])
    assert photo.status == 200
    script = await client.get(f"/{DOMAIN}/roborock-obstacle-map-card.js")
    assert script.status == 200
    assert "roborock-obstacle-map-card" in await script.text()

    # The card is a dashboard resource, versioned for cache busting.
    await ws.send_json({"id": 2, "type": "lovelace/resources"})
    resources = (await ws.receive_json())["result"]
    version = json.loads((Path(__file__).parents[1] / "custom_components" / DOMAIN / "manifest.json").read_text())["version"]
    assert [r["url"] for r in resources if DOMAIN in r["url"]] == [
        f"/{DOMAIN}/roborock-obstacle-map-card.js?v={version}"
    ]
    assert vacuum["rooms"] == []  # the synthetic map has no room cells
    assert vacuum["carpets"] == []
    assert vacuum["areas"] == {"no_go": [], "no_mop": [], "walls": []}


async def test_retention_deletes_old_photos_not_on_map(hass: HomeAssistant, tmp_path: Path) -> None:
    """Old photos are deleted once they are off the current map; options reload."""
    entry, coordinator, _listeners, _vacuum = await _setup(hass, tmp_path)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"retention_days": 14}
    )
    assert entry.options["retention_days"] == 14
    assert entry.options["obstacle_types"] is None
    await hass.async_block_till_done()
    manager = entry.runtime_data[0]
    assert manager.retention_days == 14

    # The next run only sees the first two obstacles; everything is 20 days old.
    coordinator.properties_api.map_content.raw_api_response = _synthetic_map(OBSTACLES[:2])
    old = (dt_util.now() - timedelta(days=20)).isoformat()
    for record in manager.photos():
        record["captured_at"] = old
    await manager.async_process()
    await hass.async_block_till_done()

    kept = {record["photo_id"] for record in manager.photos()}
    assert kept == {pid for _, pid in OBSTACLES[:2]}
    assert len(list(tmp_path.rglob("*.jpg"))) == 2
    assert manager.latest(pet=True)["photo_id"] == OBSTACLES[0][1]
    # Nothing evicted is downloaded again.
    assert coordinator.properties_api.obstacle_photos.get_photo.await_count == 6


async def test_gallery_media_player(hass: HomeAssistant, tmp_path: Path, hass_client) -> None:
    """The gallery shows the newest photo and any photo picked from Browse media."""
    assert await async_setup_component(hass, "homeassistant", {})
    await _setup(hass, tmp_path)
    entity_id = er.async_get(hass).async_get_entity_id(
        "media_player", DOMAIN, f"{DUID}_photo_gallery"
    )
    assert er.async_get(hass).async_get(entity_id).options["conversation"] == {"should_expose": False}
    state = hass.states.get(entity_id)
    assert state.state == "idle"
    assert state.attributes["media_content_id"] == OBSTACLES[-1][1]
    assert state.attributes["media_title"] == "cat · 90%"

    entity = hass.data["entity_components"]["media_player"].get_entity(entity_id)
    root = await entity.async_browse_media()
    assert [child.title for child in root.children][0] == "Pets"
    shoes = OBSTACLES[1][1]
    await hass.services.async_call(
        "media_player",
        "play_media",
        {
            "entity_id": entity_id,
            "media_content_type": "image/jpeg",
            "media_content_id": f"media-source://{DOMAIN}/{DUID}/photo/{shoes}",
        },
        blocking=True,
    )
    state = hass.states.get(entity_id)
    assert state.attributes["media_content_id"] == shoes
    client = await hass_client()
    picture = await client.get(state.attributes["entity_picture"])
    assert picture.status == 200
    assert (await picture.read()).endswith(shoes.encode())


async def test_only_selected_obstacle_types(hass: HomeAssistant, tmp_path: Path) -> None:
    """With only pets selected, other obstacles are neither downloaded nor shown."""
    entry, coordinator, _listeners, _vacuum = await _setup(hass, tmp_path)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    await hass.config_entries.options.async_configure(
        result["flow_id"], {"obstacle_types": ["pet"], "retention_days": 0}
    )
    await hass.async_block_till_done()
    manager = entry.runtime_data[0]
    assert manager.obstacle_types == {"pet"}
    assert len(manager.current_obstacles) == 4
    assert len(manager.photos()) == 4
    assert hass.states.get("sensor.qrevo_edge_3_pro_photographed_obstacles").state == "4"

    # Selecting everything is stored as "all", so future categories are included.
    result = await hass.config_entries.options.async_init(entry.entry_id)
    await hass.config_entries.options.async_configure(
        result["flow_id"], {"obstacle_types": obstacle_categories(), "retention_days": 0}
    )
    assert entry.options["obstacle_types"] is None


async def test_pet_gallery_only_shows_pets(hass: HomeAssistant, tmp_path: Path) -> None:
    """The pet gallery shows the newest pet photo and browses the Pets folder."""
    assert await async_setup_component(hass, "homeassistant", {})
    await _setup(hass, tmp_path)
    entity_id = er.async_get(hass).async_get_entity_id("media_player", DOMAIN, f"{DUID}_pet_gallery")
    state = hass.states.get(entity_id)
    assert state.attributes["media_content_id"] == OBSTACLES[-1][1]
    assert state.attributes["is_pet"] is True

    entity = hass.data["entity_components"]["media_player"].get_entity(entity_id)
    root = await entity.async_browse_media()
    assert root.title == "Pets"
    assert len(root.children) == 4


ZONE = [28000, 20000, 30000, 22000]
OUTSIDE = [(25000, 25000), (26000, 25500)]
INSIDE = [(29000, 21000)]


async def test_path_crossed_since_mark(hass: HomeAssistant, tmp_path: Path) -> None:
    """path_crossed only counts path driven after the mark, or in a newer job."""
    _entry, coordinator, _listeners, _vacuum = await _setup(hass, tmp_path)
    content = coordinator.properties_api.map_content

    async def call(service, **data):
        return await hass.services.async_call(DOMAIN, service, data, blocking=True, return_response=True)

    assert (await call("path_crossed", name="litter", zone=ZONE, job="A"))["marked"] is False

    # Robot passed the zone before the visit: that must not count.
    content.raw_api_response = _synthetic_map(path=OUTSIDE + INSIDE + OUTSIDE)
    mark = await call("mark_path", name="litter", job="A")
    assert mark["index"] == 5
    assert (await call("path_crossed", name="litter", zone=ZONE, job="A"))["crossed"] is False

    # Same job keeps driving and enters the zone after the visit.
    content.raw_api_response = _synthetic_map(path=OUTSIDE + INSIDE + OUTSIDE + OUTSIDE + INSIDE)
    result = await call("path_crossed", name="litter", zone=ZONE, job="A")
    assert result["crossed"] is True
    assert result["points_checked"] == 3

    # A newer job: its whole path counts.
    content.raw_api_response = _synthetic_map(path=OUTSIDE)
    assert (await call("path_crossed", name="litter", zone=ZONE, job="B"))["crossed"] is False
    content.raw_api_response = _synthetic_map(path=OUTSIDE + INSIDE)
    assert (await call("path_crossed", name="litter", zone=ZONE, job="B"))["crossed"] is True


def _lanes(zone, spacing):
    """Back-and-forth lanes across a zone, like a zone clean drives."""
    x1, y1, x2, y2 = zone
    points = []
    for i, y in enumerate(range(y1, y2 + 1, spacing)):
        points += [(x1, y), (x2, y)] if i % 2 == 0 else [(x2, y), (x1, y)]
    return points


def test_zone_coverage() -> None:
    """Coverage counts the zone area within reach of the driven line."""
    zone = [28000, 20000, 29000, 20600]
    assert zone_coverage([], zone, 125) == 0
    # Lanes 200 mm apart with 125 mm reach leave no gaps.
    assert zone_coverage(_lanes(zone, 200), zone, 125) == 1
    # One pass straight through the middle covers about 250 of 600 mm.
    middle = [(27000, 20300), (30000, 20300)]
    assert 0.35 < zone_coverage(middle, zone, 125) <= 0.5
    # Clipping a corner on the way past covers almost nothing.
    corner = [(27700, 20300), (28300, 19700)]
    assert 0 < zone_coverage(corner, zone, 125) < 0.1
    # Sorted either way round.
    assert zone_coverage(_lanes(zone, 200), [29000, 20600, 28000, 20000], 125) == 1


async def test_path_crossed_needs_coverage(hass: HomeAssistant, tmp_path: Path) -> None:
    """Touching the zone is crossed; only driving over most of it is covered."""
    _entry, coordinator, _listeners, _vacuum = await _setup(hass, tmp_path)
    content = coordinator.properties_api.map_content

    async def call(**data):
        return await hass.services.async_call(
            DOMAIN, "path_crossed", {"name": "litter", "zone": ZONE, **data},
            blocking=True, return_response=True,
        )

    content.raw_api_response = _synthetic_map(path=OUTSIDE)
    await hass.services.async_call(
        DOMAIN, "mark_path", {"name": "litter", "job": "A"}, blocking=True, return_response=True
    )

    content.raw_api_response = _synthetic_map(path=OUTSIDE + INSIDE)
    result = await call(job="B")
    assert result["crossed"] is True
    assert result["covered"] is False
    assert result["coverage"] < 0.1

    content.raw_api_response = _synthetic_map(path=OUTSIDE + _lanes(ZONE, 200))
    result = await call(job="B")
    assert result["covered"] is True
    assert result["coverage"] == 1
    # A stricter caller can still reject it, e.g. with a smaller reach.
    assert (await call(job="B", reach=20, min_coverage=0.9))["covered"] is False


async def _path_services(hass: HomeAssistant, tmp_path: Path):
    _entry, coordinator, _listeners, _vacuum = await _setup(hass, tmp_path)
    content = coordinator.properties_api.map_content

    def drive(path):
        content.raw_api_response = _synthetic_map(path=path)

    async def call(service, **data):
        return await hass.services.async_call(DOMAIN, service, data, blocking=True, return_response=True)

    return drive, call


async def test_path_crossed_same_job_whatever_the_job_label(hass: HomeAssistant, tmp_path: Path) -> None:
    """The robot's 'last clean begin' only changes when a job ends, so a mark made mid-job carries
    the previous job's label. The path itself shows it is the same job: only later points count."""
    drive, call = await _path_services(hass, tmp_path)
    drive(OUTSIDE + _lanes(ZONE, 200))  # cleaned the zone before the visit
    await call("mark_path", name="litter", job="morning job")
    drive(OUTSIDE + _lanes(ZONE, 200) + [(25500, 25200)])
    result = await call("path_crossed", name="litter", zone=ZONE, job="this job")
    assert result["coverage"] == 0
    assert result["points_checked"] == 1


async def test_path_crossed_stops_at_until_mark(hass: HomeAssistant, tmp_path: Path) -> None:
    """With until, path driven after that mark (e.g. a mop-only pass) doesn't count."""
    drive, call = await _path_services(hass, tmp_path)
    vacuuming = OUTSIDE + [(25500, 25200)]
    drive(vacuuming)
    await call("mark_path", name="litter", job="A")
    drive(vacuuming + [(24000, 24000)])
    await call("mark_path", name="mop_only", job="A")
    drive(vacuuming + [(24000, 24000)] + _lanes(ZONE, 200))  # mops the zone

    assert (await call("path_crossed", name="litter", zone=ZONE, job="A"))["covered"] is True
    result = await call("path_crossed", name="litter", zone=ZONE, job="A", until="mop_only")
    assert result["covered"] is False
    assert result["points_checked"] == 1
    assert result["until_applied"] is True


async def test_path_crossed_until_before_visit_counts_nothing(hass: HomeAssistant, tmp_path: Path) -> None:
    """Mopping had already started when the visit was marked: nothing after it was vacuumed."""
    drive, call = await _path_services(hass, tmp_path)
    drive(OUTSIDE)
    await call("mark_path", name="mop_only", job="A")
    drive(OUTSIDE + [(25500, 25200)])
    await call("mark_path", name="litter", job="A")
    drive(OUTSIDE + [(25500, 25200)] + _lanes(ZONE, 200))
    result = await call("path_crossed", name="litter", zone=ZONE, job="A", until="mop_only")
    assert result["points_checked"] == 0
    assert result["covered"] is False


async def test_path_crossed_ignores_until_mark_of_another_job(hass: HomeAssistant, tmp_path: Path) -> None:
    """An until mark left by an older job doesn't cut a newer job's path short."""
    drive, call = await _path_services(hass, tmp_path)
    drive([(24000, 24000), (24100, 24100)])
    await call("mark_path", name="mop_only", job="old")
    await call("mark_path", name="litter", job="old")
    drive(OUTSIDE + _lanes(ZONE, 200))  # a new job vacuums the zone
    result = await call("path_crossed", name="litter", zone=ZONE, job="new", until="mop_only")
    assert result["covered"] is True
    assert result["until_applied"] is False


async def test_mark_path_keep_first(hass: HomeAssistant, tmp_path: Path) -> None:
    """keep_first leaves an existing mark of the same job alone, but replaces an older job's."""
    drive, call = await _path_services(hass, tmp_path)
    drive(OUTSIDE)
    first = await call("mark_path", name="mop_only", job="A", keep_first=True)
    drive(OUTSIDE + INSIDE)
    again = await call("mark_path", name="mop_only", job="A", keep_first=True)
    assert again["index"] == first["index"] == 2
    drive([(24000, 24000), (24100, 24100), (24200, 24200)])
    newer = await call("mark_path", name="mop_only", job="A", keep_first=True)
    assert newer["index"] == 3


def test_parse_position() -> None:
    """The robot's position and heading, with and without the heading."""
    assert parse_position(_synthetic_map()) is None
    assert parse_position(_synthetic_map(position=(26099, 25607))) == (26099, 25607, None)
    assert parse_position(_synthetic_map(position=(26099, 25607, 90))) == (26099, 25607, 90)
    assert parse_position(_synthetic_map(position=(26099, 25607, -90))) == (26099, 25607, -90)
    # Some firmware stores a negative angle in one byte with junk above it.
    assert parse_position(_synthetic_map(position=(1, 2, 0x01A6))) == (1, 2, 0xA6 - 256)


async def _next_map(hass: HomeAssistant, coordinator, listeners, raw: bytes) -> None:
    coordinator.properties_api.map_content.raw_api_response = raw
    for listener in list(listeners):
        listener()
    # Not wait_background_tasks: with a page open, the live loop never ends.
    manager = async_get_managers(hass)[0]
    async with asyncio.timeout(5):
        while manager._last_raw != raw:
            await asyncio.sleep(0.01)
    await hass.async_block_till_done()


async def test_live_feed(hass: HomeAssistant, tmp_path: Path, hass_ws_client) -> None:
    """The live feed sends where the robot is, then only the newly driven part of the path."""
    _, coordinator, listeners, _ = await _setup(hass, tmp_path)
    path = [(1000 + 50 * i, 2000) for i in range(6)]
    await _next_map(hass, coordinator, listeners, _synthetic_map(path=path[:4], position=(1150, 2000, 0), codes=[8, 8, 0, 1]))

    client = await hass_ws_client(hass)
    await client.send_json_auto_id({"type": f"{DOMAIN}/live"})
    assert (await client.receive_json())["success"]
    first = (await client.receive_json())["event"]
    assert first["duid"] == DUID
    assert first["position"] == [1150, 2000, 0]
    assert first["path"] == [list(p) for p in path[:4]]
    assert first["path_start"] == 0
    assert first["path_codes"] == [8, 8, 0, 1]
    assert first["map_time"]

    await _next_map(hass, coordinator, listeners, _synthetic_map(path=path, position=(1250, 2000, 5), codes=[8, 8, 0, 1, 1, 12]))
    more = (await client.receive_json())["event"]
    assert more["position"] == [1250, 2000, 5]
    assert more["path"] == [list(p) for p in path[4:]]
    assert more["path_start"] == 4
    assert more["path_codes"] == [1, 12]

    # A new job starts a new path: it is sent from its beginning.
    await _next_map(hass, coordinator, listeners, _synthetic_map(path=[(9, 9), (59, 9)], position=(59, 9, 0)))
    new = (await client.receive_json())["event"]
    assert new["path_start"] == 0
    assert new["path"] == [[9, 9], [59, 9]]
    assert new["path_codes"] == []  # this map has no codes


async def test_live_feed_starts_with_the_end_of_a_long_path(hass: HomeAssistant, tmp_path: Path, hass_ws_client) -> None:
    """A page that opens late in a job only needs the last stretch."""
    _, coordinator, listeners, _ = await _setup(hass, tmp_path)
    path = [(i, 0) for i in range(4000)]
    await _next_map(hass, coordinator, listeners, _synthetic_map(path=path, position=(3999, 0, 0)))
    client = await hass_ws_client(hass)
    await client.send_json_auto_id({"type": f"{DOMAIN}/live"})
    assert (await client.receive_json())["success"]
    event = (await client.receive_json())["event"]
    assert event["path_start"] == 1000
    assert event["path"][-1] == [3999, 0]


async def test_live_feed_stops_when_the_page_closes(hass: HomeAssistant, tmp_path: Path, hass_ws_client) -> None:
    """Unsubscribing removes the listener."""
    _, coordinator, listeners, _ = await _setup(hass, tmp_path)
    client = await hass_ws_client(hass)
    await client.send_json_auto_id({"type": f"{DOMAIN}/live"})
    sub = (await client.receive_json())["id"]
    await client.receive_json()
    await client.send_json_auto_id({"type": "unsubscribe_events", "subscription": sub})
    assert (await client.receive_json())["success"]
    await _next_map(hass, coordinator, listeners, _synthetic_map(position=(5, 5, 0)))
    await client.send_json_auto_id({"type": "ping"})
    assert (await client.receive_json())["type"] == "pong"


async def _open_live(hass: HomeAssistant, hass_ws_client, manager, interval: float = 0.02, retry: float = 0.1):
    manager.live_interval, manager.live_retry = interval, retry
    client = await hass_ws_client(hass)
    await client.send_json_auto_id({"type": f"{DOMAIN}/live"})
    sub = (await client.receive_json())["id"]
    await client.receive_json()
    return client, sub


async def test_live_asks_for_maps_only_while_driving_and_watched(hass: HomeAssistant, tmp_path: Path, hass_ws_client) -> None:
    """Extra map requests start with the robot and end with the page."""
    entry, coordinator, _, _ = await _setup(hass, tmp_path)
    manager = async_get_managers(hass)[0]
    refresh = coordinator.properties_api.map_content.refresh
    status = coordinator.properties_api.status

    status.in_cleaning = 1
    await asyncio.sleep(0.1)
    assert refresh.await_count == 0  # nobody is watching

    status.in_cleaning = 0
    client, sub = await _open_live(hass, hass_ws_client, manager)
    await asyncio.sleep(0.1)
    assert refresh.await_count == 0  # docked

    async def new_map() -> None:
        n = refresh.await_count + 1
        coordinator.properties_api.map_content.raw_api_response = _synthetic_map(position=(n, 0, 0))

    refresh.side_effect = new_map
    status.in_returning = 1
    event = (await client.receive_json())["event"]
    assert event["position"][0] >= 1

    await client.send_json_auto_id({"type": "unsubscribe_events", "subscription": sub})
    await asyncio.sleep(0.05)
    count = refresh.await_count
    await asyncio.sleep(0.1)
    assert refresh.await_count == count


async def test_live_tries_again_after_a_break(hass: HomeAssistant, tmp_path: Path, hass_ws_client) -> None:
    """A robot that does not answer once gets a break, not silence for the rest of the job."""
    _, coordinator, _, _ = await _setup(hass, tmp_path)
    manager = async_get_managers(hass)[0]
    refresh = coordinator.properties_api.map_content.refresh
    status = coordinator.properties_api.status
    refresh.side_effect = TimeoutError
    status.in_cleaning = 1
    await _open_live(hass, hass_ws_client, manager, retry=0.3)
    await asyncio.sleep(0.15)
    assert refresh.await_count == 1
    refresh.side_effect = None
    await asyncio.sleep(0.3)
    assert refresh.await_count >= 3


async def test_live_survives_an_unexpected_error(hass: HomeAssistant, tmp_path: Path, hass_ws_client) -> None:
    """One odd answer does not end the updates until every page is closed."""
    _, coordinator, _, _ = await _setup(hass, tmp_path)
    manager = async_get_managers(hass)[0]
    refresh = coordinator.properties_api.map_content.refresh
    refresh.side_effect = KeyError("odd")
    coordinator.properties_api.status.in_cleaning = 1
    await _open_live(hass, hass_ws_client, manager, retry=0.05)
    await asyncio.sleep(0.03)
    refresh.side_effect = None
    await asyncio.sleep(0.2)
    assert refresh.await_count >= 3


async def test_live_asks_at_once_when_a_page_opens(hass: HomeAssistant, tmp_path: Path, hass_ws_client) -> None:
    """The map in memory can be old: a page does not wait a whole interval. Going from page to page does not add requests."""
    _, coordinator, _, _ = await _setup(hass, tmp_path)
    manager = async_get_managers(hass)[0]
    refresh = coordinator.properties_api.map_content.refresh
    coordinator.properties_api.status.in_cleaning = 1
    client, sub = await _open_live(hass, hass_ws_client, manager, interval=30)
    await asyncio.sleep(0.05)
    assert refresh.await_count == 1
    await client.send_json_auto_id({"type": "unsubscribe_events", "subscription": sub})
    await asyncio.sleep(0.05)
    await _open_live(hass, hass_ws_client, manager, interval=30)
    await asyncio.sleep(0.05)
    assert refresh.await_count == 1


async def test_live_follows_the_robot_home(hass: HomeAssistant, tmp_path: Path, hass_ws_client) -> None:
    """After a job has ended the counters say nothing for a while, but the state does."""
    _, coordinator, _, _ = await _setup(hass, tmp_path)
    manager = async_get_managers(hass)[0]
    status = coordinator.properties_api.status
    status.in_cleaning = status.in_returning = 0
    status.state = RoborockStateCode.returning_home
    assert manager.driving
    status.state = RoborockStateCode.charging
    assert not manager.driving
    await _open_live(hass, hass_ws_client, manager)
    await asyncio.sleep(0.05)
    assert coordinator.properties_api.map_content.refresh.await_count == 0


async def test_live_stops_with_the_integration(hass: HomeAssistant, tmp_path: Path, hass_ws_client) -> None:
    """Unloading ends the requests even with a page open."""
    entry, coordinator, _, _ = await _setup(hass, tmp_path)
    manager = async_get_managers(hass)[0]
    await _open_live(hass, hass_ws_client, manager)
    manager.async_stop()
    coordinator.properties_api.status.in_cleaning = 1
    await asyncio.sleep(0.1)
    assert coordinator.properties_api.map_content.refresh.await_count == 0


def test_device_name() -> None:
    """The name is read from both kinds of DeviceInfo, without the deprecated dict access."""

    class NewDeviceInfo:
        name = "Vacuum"

        def get(self, key: str) -> None:
            raise AssertionError("deprecated")

    assert _device_name({"name": "Vacuum"}) == "Vacuum"
    assert _device_name(NewDeviceInfo()) == "Vacuum"
    assert _device_name({}) is None
