"""Read rooms, carpets and restricted areas from a raw Roborock map.

The map's image block stores one byte per 50 mm cell. A cell whose low three
bits are 7 belongs to a room, and the rest of the byte is the room (segment)
number, the same id the robot takes in app_segment_clean. Areas erased in the
app are flagged in the submap block and left out here, as the app does.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass
import hashlib
import struct

from .map_obstacles import _blocks

IMAGE_BLOCK = 2
SUBMAP_BLOCK = 17
AREA_BLOCKS = {"no_go": 9, "no_mop": 12}  # four corners each
WALLS_BLOCK = 10  # two ends each
CELL_MM = 50

_MAP_OUTSIDE = 0x00
_MAP_INSIDE = 0xFF
_MAP_SCAN = 0x07
_CARPET = 1
_REMOVED = 8 | 16  # removed border, removed area
_MIN_CARPET_CELLS = 20  # smaller patches are specks
_SIMPLIFY_CELLS = 0.75  # how far (in cells) a simplified outline may stray
_CLOSE_CELLS = 2  # slits and notches up to this wide (walls, furniture legs) are filled


@dataclass(frozen=True)
class MapRoom:
    """A room's outline and a good spot for its label, in map millimetres."""

    segment: int
    outline: list[tuple[int, int]]
    label: tuple[int, int]


def rooms_digest(raw: bytes) -> str:
    """Fingerprint of the room layout (image and submap blocks), to skip re-tracing."""
    digest = hashlib.sha1()
    for block_type, block_header, data in _blocks(raw):
        if block_type in (IMAGE_BLOCK, SUBMAP_BLOCK):
            digest.update(block_header)
            digest.update(data)
    return digest.hexdigest()


def parse_rooms(raw: bytes) -> list[MapRoom]:
    """Return every room on the map, largest part only, sorted by segment id."""
    image = header = submap = None
    for block_type, block_header, data in _blocks(raw):
        if block_type == IMAGE_BLOCK:
            header, image = block_header, data
        elif block_type == SUBMAP_BLOCK:
            submap = data
    if image is None or header is None or len(header) < 16:
        return []
    top, left, height, width = struct.unpack_from("<iiii", header, len(header) - 16)
    if width <= 0 or height <= 0 or len(image) < width * height:
        return []

    removed = (
        (lambda i: i < len(submap) and submap[i] & _REMOVED) if submap is not None else (lambda i: False)
    )
    cells: dict[int, set[tuple[int, int]]] = {}
    mapped: set[tuple[int, int]] = set()  # walls, furniture, scanned floor: anything but outside or erased
    for y in range(height):
        row = y * width
        for x in range(width):
            pixel = image[row + x]
            if pixel == _MAP_OUTSIDE or removed(row + x):
                continue
            if pixel & 0x07 == 0x07 and pixel not in (_MAP_INSIDE, _MAP_SCAN):
                cells.setdefault(pixel >> 3, set()).add((x, y))
            else:
                mapped.add((x, y))

    rooms = []
    for segment, room_cells in sorted(cells.items()):
        # Every cell of the room's colour counts, including pockets cut off by
        # thin furniture lines; those lines are bridged, never other rooms or
        # unmapped space.
        region = _largest_part(_close(room_cells, mapped))
        outline = _outline(region)
        if len(outline) < 3:
            continue
        lx, ly = _label_cell(region & room_cells or region)
        rooms.append(
            MapRoom(
                segment=segment,
                outline=[((x + left) * CELL_MM, (y + top) * CELL_MM) for x, y in outline],
                label=(round((lx + 0.5 + left) * CELL_MM), round((ly + 0.5 + top) * CELL_MM)),
            )
        )
    return rooms


def parse_carpets(raw: bytes) -> list[list[tuple[int, int]]]:
    """Return the outline of every carpet on the map, in map millimetres."""
    header = submap = None
    for block_type, block_header, data in _blocks(raw):
        if block_type == IMAGE_BLOCK:
            header = block_header
        elif block_type == SUBMAP_BLOCK:
            submap = data
    if submap is None or header is None or len(header) < 16:
        return []
    top, left, _height, width = struct.unpack_from("<iiii", header, len(header) - 16)
    if width <= 0:
        return []
    cells = {
        (i % width, i // width)
        for i, value in enumerate(submap)
        if value & _CARPET and not value & _REMOVED
    }
    outlines = (_outline(part) for part in _parts(cells) if len(part) >= _MIN_CARPET_CELLS)
    return sorted(
        [((x + left) * CELL_MM, (y + top) * CELL_MM) for x, y in outline]
        for outline in outlines
        if len(outline) >= 3
    )


def parse_areas(raw: bytes) -> dict[str, list[list[tuple[int, int]]]]:
    """Return no-go areas, no-mop areas and virtual walls as lists of points."""
    corners = {block: (kind, 4) for kind, block in AREA_BLOCKS.items()} | {WALLS_BLOCK: ("walls", 2)}
    areas: dict[str, list[list[tuple[int, int]]]] = {kind: [] for kind, _ in corners.values()}
    for block_type, header, data in _blocks(raw):
        if block_type not in corners or len(header) < 10:
            continue
        kind, points = corners[block_type]
        size = points * 4
        count = min(struct.unpack_from("<H", header, 8)[0], len(data) // size)
        areas[kind] += [
            [struct.unpack_from("<HH", data, i * size + p * 4) for p in range(points)]
            for i in range(count)
        ]
    return areas


def _largest_part(cells: set[tuple[int, int]]) -> set[tuple[int, int]]:
    """The biggest 4-connected group of cells (stray specks are dropped)."""
    return max(_parts(cells), key=len, default=set())


def _parts(cells: set[tuple[int, int]]) -> Iterator[set[tuple[int, int]]]:
    """Every 4-connected group of cells."""
    left = set(cells)
    while left:
        start = left.pop()
        part = {start}
        queue = deque([start])
        while queue:
            x, y = queue.popleft()
            for n in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)):
                if n in left:
                    left.remove(n)
                    part.add(n)
                    queue.append(n)
        yield part


def _close(cells: set[tuple[int, int]], fillable: set[tuple[int, int]]) -> set[tuple[int, int]]:
    """Morphological closing of the room's cells, adding only ``fillable`` cells.

    Bridges walls, furniture lines and notches up to ``2 * _CLOSE_CELLS`` cells
    wide that sit between parts of the room or cut into its edge.
    """
    r = _CLOSE_CELLS
    offsets = [(dx, dy) for dx in range(-r, r + 1) for dy in range(-r, r + 1)]
    grown = {(x + dx, y + dy) for x, y in cells for dx, dy in offsets}
    shrunk = {
        (x, y)
        for x, y in grown
        if all((x + dx, y + dy) in grown for dx, dy in offsets)
    }
    return cells | (shrunk & fillable)


def _outline(cells: set[tuple[int, int]]) -> list[tuple[float, float]]:
    """Outer boundary of a group of cells, traced along cell edges, then simplified."""
    # Directed edges with the room on their left; corners are cell corners.
    edges: dict[tuple[int, int], list[tuple[int, int]]] = {}
    for x, y in cells:
        if (x, y - 1) not in cells:
            edges.setdefault((x, y), []).append((x + 1, y))
        if (x + 1, y) not in cells:
            edges.setdefault((x + 1, y), []).append((x + 1, y + 1))
        if (x, y + 1) not in cells:
            edges.setdefault((x + 1, y + 1), []).append((x, y + 1))
        if (x - 1, y) not in cells:
            edges.setdefault((x, y + 1), []).append((x, y))

    best: list[tuple[int, int]] = []
    best_area = 0.0
    while edges:
        start = next(iter(edges))
        loop = [start]
        prev, here = start, edges[start].pop()
        if not edges[start]:
            del edges[start]
        while here != start:
            loop.append(here)
            options = edges.get(here)
            if not options:
                break
            # Where two parts touch at a corner, keep turning left so the loop stays simple.
            nxt = max(options, key=lambda n: _left_turn(prev, here, n)) if len(options) > 1 else options[0]
            options.remove(nxt)
            if not options:
                del edges[here]
            prev, here = here, nxt
        area = _area(loop)
        if area > best_area:
            best, best_area = loop, area
    return _simplify(_corners(best), _SIMPLIFY_CELLS)


def _left_turn(a, b, c) -> int:
    return (b[0] - a[0]) * (c[1] - b[1]) - (b[1] - a[1]) * (c[0] - b[0])


def _area(loop) -> float:
    return sum(
        loop[i][0] * loop[(i + 1) % len(loop)][1] - loop[(i + 1) % len(loop)][0] * loop[i][1]
        for i in range(len(loop))
    ) / 2


def _corners(loop):
    """Drop points in the middle of straight runs."""
    n = len(loop)
    return [
        loop[i]
        for i in range(n)
        if _left_turn(loop[i - 1], loop[i], loop[(i + 1) % n]) != 0
    ]


def _simplify(points, tolerance: float):
    """Douglas-Peucker on a closed outline, so stair-stepped walls become straight."""
    if len(points) < 4:
        return points
    # Split the loop at its two farthest-apart points and simplify each half.
    far = max(range(len(points)), key=lambda i: _dist_sq(points[0], points[i]))
    first = _dp(points[: far + 1], tolerance)
    second = _dp(points[far:] + [points[0]], tolerance)
    return first[:-1] + second[:-1]


def _dp(points, tolerance):
    stack = [(0, len(points) - 1)]
    keep = {0, len(points) - 1}
    while stack:
        a, b = stack.pop()
        worst, index = 0.0, None
        for i in range(a + 1, b):
            d = _segment_distance(points[i], points[a], points[b])
            if d > worst:
                worst, index = d, i
        if index is not None and worst > tolerance:
            keep.add(index)
            stack += [(a, index), (index, b)]
    return [points[i] for i in sorted(keep)]


def _dist_sq(a, b) -> float:
    return (a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2


def _segment_distance(p, a, b) -> float:
    length_sq = _dist_sq(a, b)
    if not length_sq:
        return _dist_sq(p, a) ** 0.5
    t = max(0.0, min(1.0, ((p[0] - a[0]) * (b[0] - a[0]) + (p[1] - a[1]) * (b[1] - a[1])) / length_sq))
    return _dist_sq(p, (a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1]))) ** 0.5


def _label_cell(cells: set[tuple[int, int]]) -> tuple[int, int]:
    """The cell farthest from the room's edge, so a label sits well inside it."""
    distance = {}
    queue = deque()
    for x, y in cells:
        if any(n not in cells for n in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1))):
            distance[(x, y)] = 0
            queue.append((x, y))
    while queue:
        x, y = queue.popleft()
        for n in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)):
            if n in cells and n not in distance:
                distance[n] = distance[(x, y)] + 1
                queue.append(n)
    return max(cells, key=lambda c: (distance.get(c, 0), -c[1], -c[0]))
