"""Fetch and store obstacle photos for one Roborock vacuum."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta
import logging
from pathlib import Path
from typing import Any

from roborock.exceptions import RoborockException

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    DOMAIN,
    DRIVING_STATES,
    EVENT_NEW_PHOTO,
    LIVE_INTERVAL,
    LIVE_RETRY,
    LIVE_SLOW,
    LIVE_TIMEOUT,
    PET_TYPES,
    ROBOROCK_DOMAIN,
    STORAGE_VERSION,
    signal_map,
    signal_updated,
)
from .map_obstacles import (
    MapObstacle,
    category_for,
    label_for,
    parse_obstacles_with_photo,
    parse_path,
    parse_path_codes,
    parse_position,
    zone_coverage,
)
from .map_rooms import (
    MapRoom,
    parse_areas,
    parse_carpets,
    parse_rooms,
    rooms_digest,
)

_LOGGER = logging.getLogger(__name__)


def async_get_managers(hass: HomeAssistant) -> list[ObstaclePhotoManager]:
    """Return the managers of the loaded config entry."""
    return [
        manager
        for entry in hass.config_entries.async_loaded_entries(DOMAIN)
        for manager in entry.runtime_data
    ]


def async_get_manager(hass: HomeAssistant, duid: str) -> ObstaclePhotoManager | None:
    """Return the manager for a vacuum."""
    return next(
        (manager for manager in async_get_managers(hass) if manager.duid == duid),
        None,
    )


MARK_HEAD_POINTS = 10  # path points kept with a mark to recognise its job


def _device_name(info: Any) -> str | None:
    """Read the name from a DeviceInfo: an object in newer Home Assistant, a dict before."""
    if isinstance(info, dict):
        return info.get("name")
    return getattr(info, "name", None)


class ObstaclePhotoManager:
    """Watches a vacuum's map and saves every new obstacle photo to /media."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        coordinator: Any,
        retention_days: int = 0,
        obstacle_types: list[str] | None = None,
    ) -> None:
        """Initialize the manager for a core Roborock V1 coordinator.

        Only obstacles whose category is in ``obstacle_types`` are downloaded
        and shown; ``None`` means every category.
        """
        self.hass = hass
        self.entry = entry
        self.coordinator = coordinator
        self.retention_days = retention_days
        self.obstacle_types = frozenset(obstacle_types) if obstacle_types else None
        self.duid: str = coordinator.duid
        self.device_name: str = _device_name(coordinator.device_info) or self.duid
        self.media_root = Path(
            hass.config.media_dirs.get("local") or hass.config.path("media")
        )
        self.photo_dir = self.media_root / DOMAIN / coordinator.duid_slug
        self.current_obstacles: list[MapObstacle] = []
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{self.duid}"
        )
        self._photos: dict[str, dict[str, Any]] = {}
        # Path driven in the current or last job, and named marks into it.
        self.path: list[tuple[int, int]] = []
        self.path_codes: list[int] = []
        # Where the robot was on the last map: x, y, heading; and when that was.
        self.position: tuple[int, int, int | None] | None = None
        self.map_time: datetime | None = None
        self._last_raw: bytes | None = None
        # Room outlines from the map, re-traced only when the layout changes.
        self.rooms: list[MapRoom] = []
        self.carpets: list[list[tuple[int, int]]] = []
        self.areas: dict[str, list[list[tuple[int, int]]]] = {}
        self._rooms_digest: str | None = None
        self._marks: dict[str, dict[str, Any]] = {}
        self._lock = asyncio.Lock()
        self._unsub: Callable[[], None] | None = None
        # Pages showing the robot live, and the task that asks for maps for them.
        self._viewers = 0
        self._live_task: asyncio.Task[None] | None = None
        self.live_interval = LIVE_INTERVAL
        self.live_retry = LIVE_RETRY
        self._live_asked: float | None = None

    @property
    def device_entry(self) -> dr.DeviceEntry | None:
        """The vacuum's device as registered by the core Roborock integration."""
        registry = dr.async_get(self.hass)
        return next(
            (
                device
                for device in dr.async_entries_for_config_entry(
                    registry, self.coordinator.config_entry.entry_id
                )
                if (ROBOROCK_DOMAIN, self.duid) in device.identifiers
            ),
            None,
        )

    @property
    def supported(self) -> bool:
        """Whether the vacuum exposes obstacle photos."""
        return self.coordinator.properties_api.obstacle_photos is not None

    def wants(self, category: str) -> bool:
        """Whether obstacles of this category are kept."""
        return self.obstacle_types is None or category in self.obstacle_types

    @property
    def photo_count(self) -> int:
        """Number of saved photos of the kept categories."""
        return len(self.photos())

    def photos(self, *, pet: bool | None = None) -> list[dict[str, Any]]:
        """Saved photo records of the kept categories, newest first."""
        records = [
            record
            for record in self._photos.values()
            if self.wants(category_for(record["type"]))
            and (pet is None or record["is_pet"] == pet)
        ]
        return sorted(records, key=lambda record: record["captured_at"], reverse=True)

    def photo(self, photo_id: str) -> dict[str, Any] | None:
        """Return a saved photo record by id."""
        return self._photos.get(photo_id)

    def latest(self, *, pet: bool = False) -> dict[str, Any] | None:
        """Return the record of the newest saved photo."""
        return next(iter(self.photos(pet=True if pet else None)), None)

    async def async_start(self) -> None:
        """Load saved state and start watching map updates."""
        if data := await self._store.async_load():
            self._photos = data.get("photos", {})
            self._marks = data.get("marks", {})
        # Labels improve over versions; keep saved photos in step.
        for record in self._photos.values():
            record["label"] = label_for(record["type"])
        self._unsub = self.coordinator.properties_api.home.add_update_listener(
            self._handle_home_update
        )

    @callback
    def async_stop(self) -> None:
        """Stop watching map updates."""
        if self._unsub:
            self._unsub()
            self._unsub = None
        self._stop_live()

    @callback
    def _handle_home_update(self) -> None:
        self.entry.async_create_background_task(
            self.hass, self.async_process(), name=f"{DOMAIN}_process_{self.duid}"
        )

    @callback
    def async_add_viewer(self) -> Callable[[], None]:
        """Keep the map fresher than core does while a page shows the robot."""
        self._viewers += 1
        if self._live_task is None:
            self._live_task = self.entry.async_create_background_task(
                self.hass, self._async_live(), name=f"{DOMAIN}_live_{self.duid}"
            )

        @callback
        def remove() -> None:
            self._viewers -= 1
            if not self._viewers:
                self._stop_live()

        return remove

    @callback
    def _stop_live(self) -> None:
        if self._live_task:
            self._live_task.cancel()
            self._live_task = None

    @property
    def driving(self) -> bool:
        """Whether the robot is out cleaning or on its way back."""
        status = self.coordinator.properties_api.status
        return (
            bool(status.in_cleaning)
            or status.in_returning == 1
            # Pushed at once; the two counters above only follow with the next poll.
            or getattr(status.state, "name", None) in DRIVING_STATES
        )

    async def _async_live(self) -> None:
        """Ask for a new map every few seconds while the robot drives.

        One request at a time, the first one right away: the map in memory can
        be minutes old when a page opens. If the robot fails to answer or is
        slow, it gets a longer break before the next try.
        """
        loop = self.hass.loop
        pause = self.live_interval
        while True:
            if self._live_asked is not None:
                await asyncio.sleep(max(0, self._live_asked + pause - loop.time()))
            if not self.driving:
                pause = self.live_interval
                await asyncio.sleep(min(1, pause))
                continue
            started = self._live_asked = loop.time()
            try:
                async with asyncio.timeout(LIVE_TIMEOUT):
                    await self.coordinator.properties_api.map_content.refresh()
            except (RoborockException, TimeoutError, ValueError) as err:
                _LOGGER.info("No live map: %s", err or "timeout")
                self._live_asked, pause = loop.time(), self.live_retry
                continue
            except Exception:  # an odd answer must not end the updates for good
                _LOGGER.exception("Could not get a live map")
                self._live_asked, pause = loop.time(), self.live_retry
                continue
            took = loop.time() - started
            _LOGGER.debug("Live map took %.2f s", took)
            pause = self.live_interval
            if took > LIVE_SLOW:
                _LOGGER.info("The live map took %.1f s", took)
                self._live_asked, pause = loop.time(), self.live_retry
            self._handle_home_update()

    async def async_refresh(self) -> None:
        """Ask the core integration for a fresh map, then process it."""
        await self.coordinator.update_map()
        await self.async_process()

    async def async_process(self) -> None:
        """Read the current map and fetch any photos not saved yet."""
        async with self._lock:
            raw = self.coordinator.properties_api.map_content.raw_api_response
            if not raw:
                return
            try:
                self.path = await self.hass.async_add_executor_job(parse_path, raw)
                self.path_codes = await self.hass.async_add_executor_job(
                    parse_path_codes, raw
                )
                self.position = await self.hass.async_add_executor_job(
                    parse_position, raw
                )
                if raw != self._last_raw:
                    self._last_raw = raw
                    self.map_time = dt_util.utcnow()
                    async_dispatcher_send(self.hass, signal_map(self.duid))
                self.areas = await self.hass.async_add_executor_job(parse_areas, raw)
                digest = await self.hass.async_add_executor_job(rooms_digest, raw)
                if digest != self._rooms_digest:
                    self.rooms = await self.hass.async_add_executor_job(parse_rooms, raw)
                    self.carpets = await self.hass.async_add_executor_job(
                        parse_carpets, raw
                    )
                    self._rooms_digest = digest
                obstacles = await self.hass.async_add_executor_job(
                    parse_obstacles_with_photo, raw
                )
            except (ValueError, IndexError) as err:
                _LOGGER.debug("Could not read obstacles from map: %s", err)
                return
            self.current_obstacles = [o for o in obstacles if self.wants(o.category)]

            photos_trait = self.coordinator.properties_api.obstacle_photos
            new_records = []
            if photos_trait is not None:
                for obstacle in self.current_obstacles:
                    if obstacle.photo_id in self._photos:
                        continue
                    try:
                        photo = await photos_trait.get_photo(obstacle.photo_id)
                    except RoborockException as err:
                        _LOGGER.debug(
                            "Fetching photo %s failed, will retry: %s",
                            obstacle.photo_id,
                            err,
                        )
                        continue
                    record = await self.hass.async_add_executor_job(
                        self._save_photo, obstacle, photo.image_content
                    )
                    self._photos[obstacle.photo_id] = record
                    new_records.append(record)

            if new_records:
                await self._async_save()
                for record in new_records:
                    self.hass.bus.async_fire(
                        EVENT_NEW_PHOTO,
                        {"device": self.device_name, "duid": self.duid, **record},
                    )
        async_dispatcher_send(self.hass, signal_updated(self.duid))
        await self.async_prune()

    async def async_prune(self) -> None:
        """Delete photos older than the retention period.

        Photos still on the robot's current map are kept; deleting them would
        only make the next map update download them again as new.
        """
        if not self.retention_days:
            return
        cutoff = dt_util.now() - timedelta(days=self.retention_days)
        on_map = {obstacle.photo_id for obstacle in self.current_obstacles}
        async with self._lock:
            expired = [
                record
                for photo_id, record in self._photos.items()
                if photo_id not in on_map
                and dt_util.parse_datetime(record["captured_at"]) < cutoff
            ]
            if not expired:
                return
            await self.hass.async_add_executor_job(self._delete_files, expired)
            for record in expired:
                del self._photos[record["photo_id"]]
            await self._async_save()
        _LOGGER.debug("Deleted %s photos older than %s", len(expired), cutoff)
        async_dispatcher_send(self.hass, signal_updated(self.duid))

    async def async_mark_path(
        self, name: str, job: str, keep_first: bool = False
    ) -> dict[str, Any]:
        """Remember how far along the robot's path is now, for path_crossed().

        The mark keeps the first few path points, which tell later whether the
        robot is still on the same job (the path continues) or started a new
        one (a new path). ``job`` is kept for marks made before that and for
        reference; the robot's own "last clean begin" only changes when a job
        ends, so it can't tell jobs apart mid-job. With ``keep_first``, an
        existing mark of the same job is left as it is.
        """
        await self._async_refresh_quietly()
        old = self._marks.get(name)
        if keep_first and old is not None and self._same_job(old, job):
            return {**old, "kept": True}
        mark = {
            "job": job,
            "index": len(self.path),
            "head": [list(point) for point in self.path[:MARK_HEAD_POINTS]],
            "at": dt_util.now().isoformat(),
        }
        self._marks[name] = mark
        await self._async_save()
        return mark

    def _same_job(self, mark: dict[str, Any], job: str) -> bool:
        """Whether the current path is the one the mark was made on."""
        if "head" not in mark:  # made before marks kept the path's start
            return job == mark["job"]
        head = [tuple(point) for point in mark["head"]]
        return len(self.path) >= mark["index"] and self.path[: len(head)] == head

    async def async_path_crossed(
        self,
        name: str,
        zone: list[int],
        job: str,
        reach: int,
        min_coverage: float,
        until: str | None = None,
    ) -> dict[str, Any]:
        """How much of ``zone`` the robot drove over since mark ``name``.

        Points of a newer job all count; within the marked job only the points
        driven after the mark do. ``crossed`` is true if the path touched the
        zone at all; ``covered`` only if at least ``min_coverage`` of it was
        within ``reach`` mm of the path, so clipping a corner doesn't count.
        With ``until``, path driven after that other mark (e.g. when the robot
        stopped vacuuming and only mopped) doesn't count, if it is from the
        same job.
        """
        await self._async_refresh_quietly()
        if (mark := self._marks.get(name)) is None:
            return {
                "crossed": False,
                "covered": False,
                "coverage": 0.0,
                "points_checked": 0,
                "marked": False,
                "until_applied": False,
            }
        start = mark["index"] if self._same_job(mark, job) else 0
        end = len(self.path)
        stop = self._marks.get(until) if until else None
        until_applied = bool(stop and stop.get("head") and self._same_job(stop, job))
        if until_applied:
            end = min(end, stop["index"])
        points = self.path[start:end]
        x1, x2 = sorted(zone[0::2])
        y1, y2 = sorted(zone[1::2])
        crossed = any(x1 <= x <= x2 and y1 <= y <= y2 for x, y in points)
        coverage = await self.hass.async_add_executor_job(
            zone_coverage, points, zone, reach
        )
        return {
            "crossed": crossed,
            "covered": coverage >= min_coverage,
            "coverage": round(coverage, 2),
            "points_checked": len(points),
            "marked": True,
            "until_applied": until_applied,
        }

    async def _async_refresh_quietly(self) -> None:
        """Fetch a fresh map so the path is current; keep the last one on failure."""
        try:
            await self.async_refresh()
        except HomeAssistantError as err:
            _LOGGER.debug("Map refresh failed, using the last map: %s", err)

    async def _async_save(self) -> None:
        await self._store.async_save({"photos": self._photos, "marks": self._marks})

    def _delete_files(self, records: list[dict[str, Any]]) -> None:
        folders = set()
        for record in records:
            path = Path(record["path"])
            path.unlink(missing_ok=True)
            folders.add(path.parent)
        for folder in folders:
            if folder.is_dir() and not any(folder.iterdir()):
                folder.rmdir()

    def _save_photo(self, obstacle: MapObstacle, content: bytes) -> dict[str, Any]:
        now = dt_util.now()
        day_dir = self.photo_dir / now.strftime("%Y-%m-%d")
        day_dir.mkdir(parents=True, exist_ok=True)
        label = obstacle.label.replace(" ", "_").replace("/", "_")
        path = day_dir / f"{now:%H%M%S}_{label}_{obstacle.photo_id}.jpg"
        path.write_bytes(content)
        relative = path.relative_to(self.media_root).as_posix()
        return {
            "photo_id": obstacle.photo_id,
            "type": obstacle.obstacle_type,
            "label": obstacle.label,
            "is_pet": obstacle.obstacle_type in PET_TYPES,
            "x": obstacle.x,
            "y": obstacle.y,
            "confidence": obstacle.confidence,
            "captured_at": now.isoformat(),
            "path": str(path),
            "media_content_id": f"media-source://media_source/local/{relative}",
        }

    def read_photo(self, record: dict[str, Any]) -> bytes | None:
        """Read a saved photo from disk (runs in the executor)."""
        try:
            return Path(record["path"]).read_bytes()
        except OSError:
            return None
