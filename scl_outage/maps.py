import argparse
import asyncio
import datetime
from hashlib import md5
import io
import json
import logging
import math
import os
import os.path
import sys
import time
from typing import Any, Iterable, List, NotRequired, TypedDict
from pathlib import Path

import aiofiles
import aiofiles.os
import httpx
from PIL import Image, ImageDraw, ImageFont
import matplotlib
import matplotlib.pyplot as plt
import matplotlib.patches as mpatches
from matplotlib.patches import Polygon as MplPolygon
from matplotlib.collections import PatchCollection

matplotlib.use("Agg")

type Coord = list[float]
type Ring = list[Coord]
type Rings = list[Ring]


class SpatialReference(TypedDict):
    latestWkid: int
    wkid: int


class EventPolygons(TypedDict):
    type: str
    spatialReference: SpatialReference
    rings: Rings
    hasZ: bool
    hasM: bool


class Event(TypedDict):
    id: int
    type: NotRequired[str]
    startTime: int | datetime.datetime | str
    lastUpdatedTime: int | datetime.datetime | str
    etrTime: NotRequired[int | datetime.datetime | str]
    title: str
    numPeople: int
    status: NotRequired[str]
    cause: str
    identifier: str
    latitude: float
    longitude: float
    polygons: NotRequired[EventPolygons]
    city: str
    state: str
    neighborhood: NotRequired[str]


CACHE_DIR = "tile_cache"
DEFAULT_INPUT = Path("events.json")
DEFAULT_OUTPUT = Path("maps")
DEFAULT_PADDING = 0.75  # miles
DEFAULT_ZOOM = None  # auto-select
TILE_SIZE = 256
TARGET_WIDTH_PX = 800
OSM_URL = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
USER_AGENT = "SclOutage/1.0"

FILL_RGBA = (220, 40, 40, 160)
OUTLINE_RGBA = (160, 10, 10, 255)
OUTLINE_W = 2

MILES_PER_DEG_LAT = 69.0
FEET_PER_MILE = 5280.0
FALLBACK_CIRCLE_DIAMETER_FEET = 200.0
FALLBACK_CIRCLE_POINTS = 32

# bound the minmax "squared" outage area to these values
MIN_BOUND_MILES = 0.25
MAX_BOUND_MILES = 3
# proportional padding to use
MIN_PADDING_MILES = 0.75
MAX_PADDING_MILES = 1

log = logging.getLogger(__name__)


def deg2num(lat: float, lon: float, zoom: int) -> tuple[float, float]:
    """Lat/lon -> fractional OSM tile number."""
    lat_r = math.radians(lat)
    n = 2**zoom
    x = (lon + 180.0) / 360.0 * n
    y = (1.0 - math.asinh(math.tan(lat_r)) / math.pi) / 2.0 * n
    return x, y


def calculate_padding_miles(
    lat_min: float,
    lat_max: float,
    lon_min: float,
    lon_max: float,
    min_bound_miles: float = MIN_BOUND_MILES,
    max_bound_miles: float = MAX_BOUND_MILES,
    min_padding_miles: float = MIN_PADDING_MILES,
    max_padding_miles: float = MAX_PADDING_MILES,
) -> float:
    """Scale map padding proportionally"""
    ctr_lat = (lat_min + lat_max) / 2.0
    height_miles = (lat_max - lat_min) * MILES_PER_DEG_LAT
    width_miles = (
        (lon_max - lon_min)
        * MILES_PER_DEG_LAT
        * max(math.cos(math.radians(ctr_lat)), 1e-6)
    )
    min_dim = min(height_miles, width_miles)
    log.debug(f"min_dim={min_dim}")
    clamped_dim = max(min_bound_miles, min(max_bound_miles, min_dim))
    t = (clamped_dim - min_bound_miles) / (max_bound_miles - min_bound_miles)
    return max_padding_miles - t * (max_padding_miles - min_padding_miles)


def pad_bbox(
    lat_min: float, lat_max: float, lon_min: float, lon_max: float, miles: float
) -> tuple[float, float, float, float]:
    """Expand a bounding box by at least `miles` on all sides."""
    ctr_lat = (lat_min + lat_max) / 2.0
    d_lat = miles / MILES_PER_DEG_LAT
    d_lon = miles / (MILES_PER_DEG_LAT * max(math.cos(math.radians(ctr_lat)), 1e-6))
    return (lat_min - d_lat, lat_max + d_lat, lon_min - d_lon, lon_max + d_lon)


def choose_zoom(lon_span: float, target_width_px: int | None = None) -> int:
    """Smallest zoom level (up to 18) where the padded bbox width is at least target_width_px."""
    if lon_span <= 0:
        return 18

    min_width_px = TARGET_WIDTH_PX if target_width_px is None else target_width_px
    for z in range(1, 19):
        n = 2**z
        px_x = lon_span / (360.0 / n) * TILE_SIZE
        if px_x >= min_width_px:
            return z
    return 18


def cache_filename(params: Iterable[Any]) -> str:
    key = "_".join([str(p) for p in params])
    return "tile_" + key


async def fetch_tile(
    z: int, x: int, y: int, client: httpx.AsyncClient | None = None
) -> Image.Image | None:
    """returns an Image object"""
    key = (z, x, y)

    data = None

    filename = cache_filename(key)
    path = os.path.join(CACHE_DIR, filename)
    if await aiofiles.os.path.exists(path):
        async with aiofiles.open(path, "rb") as f:
            log.debug("got cached tile")
            data = await f.read()
    else:
        url = OSM_URL.format(z=z, x=x, y=y)
        headers = {"User-Agent": USER_AGENT}
        should_close = False
        active_client = client
        if active_client is None:
            active_client = httpx.AsyncClient(headers=headers, timeout=8.0)
            should_close = True
        try:
            for attempt in range(2):
                try:
                    resp = await active_client.get(url, headers=headers)
                    if resp.status_code == 200:
                        data = resp.content
                        await aiofiles.os.makedirs(CACHE_DIR, exist_ok=True)
                        async with aiofiles.open(path, "wb") as f:
                            await f.write(data)
                        break
                except Exception:
                    if attempt == 0:
                        await asyncio.sleep(0.5)
        finally:
            if should_close:
                await active_client.aclose()

    if data is None:
        return None
    return Image.open(io.BytesIO(data)).convert("RGBA")


async def check_network() -> bool:
    """Quick probe - returns True if OSM tiles are reachable."""
    try:
        async with httpx.AsyncClient(
            headers={"User-Agent": USER_AGENT}, timeout=5.0
        ) as client:
            resp = await client.get("https://tile.openstreetmap.org/0/0/0.png")
            return resp.status_code == 200
    except Exception:
        return False


def map_filename(events: List[Event]) -> str:
    """
    Returns a filename for a map showing the passed-in events.
    Filename is keyed to the Event's coverage area, so if that changes,
    the filename will also change.
    """
    events_sorted = sorted(events, key=lambda e: e["identifier"])
    event_ids = [e["identifier"] for e in events_sorted]
    event_ids_str = "_".join([event_id for event_id in event_ids])
    event_ids_hash = md5(event_ids_str.encode("utf-8")).hexdigest()

    rings_hash = md5(str(get_rings(events_sorted)).encode("utf-8")).hexdigest()

    return f"region_{event_ids_hash}_{rings_hash}.gif"


async def osm_render(
    rings: Rings,
    lat_min: float,
    lat_max: float,
    lon_min: float,
    lon_max: float,
    zoom: int,
) -> Image.Image:
    """Build an image from OSM tiles with the rings drawn on top."""
    fx_min, fy_max = deg2num(lat_min, lon_min, zoom)
    fx_max, fy_min = deg2num(lat_max, lon_max, zoom)

    tx_min = int(math.floor(fx_min))
    ty_min = int(math.floor(fy_min))
    tx_max = int(math.floor(fx_max))
    ty_max = int(math.floor(fy_max))
    max_t = 2**zoom - 1

    cols = tx_max - tx_min + 1
    rows = ty_max - ty_min + 1
    mosaic = Image.new(
        "RGBA", (cols * TILE_SIZE, rows * TILE_SIZE), (200, 200, 200, 255)
    )

    tile_requests = []
    for row, ty in enumerate(range(ty_min, ty_max + 1)):
        for col, tx in enumerate(range(tx_min, tx_max + 1)):
            tile_x = max(0, min(tx, max_t))
            tile_y = max(0, min(ty, max_t))
            tile_requests.append((col, row, tile_x, tile_y))

    async with httpx.AsyncClient(
        headers={"User-Agent": USER_AGENT}, timeout=10.0
    ) as client:
        tasks = [
            fetch_tile(zoom, tile_x, tile_y, client=client)
            for _, _, tile_x, tile_y in tile_requests
        ]
        tiles = await asyncio.gather(*tasks)

    fetched = 0
    for (col, row, _, _), tile in zip(tile_requests, tiles):
        if tile:
            mosaic.paste(tile, (col * TILE_SIZE, row * TILE_SIZE))
            fetched += 1

    if fetched == 0:
        raise RuntimeError("No tiles fetched")

    def ll2px(lat: float, lon: float) -> tuple[int, int]:
        fx, fy = deg2num(lat, lon, zoom)
        return int((fx - tx_min) * TILE_SIZE), int((fy - ty_min) * TILE_SIZE)

    overlay = Image.new("RGBA", mosaic.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    for ring in rings:
        pts = [ll2px(c[1], c[0]) for c in ring]
        if len(pts) >= 2:
            draw.polygon(pts, fill=FILL_RGBA)
            draw.line(pts + [pts[0]], fill=OUTLINE_RGBA, width=OUTLINE_W)

    comp = Image.alpha_composite(mosaic, overlay)

    # crop to padded bbox
    px0, py0 = ll2px(lat_max, lon_min)
    px1, py1 = ll2px(lat_min, lon_max)
    px0 = max(0, px0)
    py0 = max(0, py0)
    px1 = min(comp.width, px1)
    py1 = min(comp.height, py1)
    if px1 > px0 and py1 > py0:
        comp = comp.crop((px0, py0, px1, py1))

    return comp.convert("RGB")


def mpl_render(
    rings: Rings,
    lat_min: float,
    lat_max: float,
    lon_min: float,
    lon_max: float,
    event: Event | dict[str, Any] | None = None,
) -> Image.Image:
    """Render a clean cartographic-style map with matplotlib (no tile download)."""

    lon_span = lon_max - lon_min
    lat_span = lat_max - lat_min
    aspect = lon_span / max(lat_span, 1e-9)

    dpi = 150
    fig_w = TARGET_WIDTH_PX / dpi
    fig_h = max(fig_w / aspect, 2.0)
    fig, ax = plt.subplots(figsize=(fig_w, fig_h), dpi=dpi)
    ax.set_facecolor("#e8f4f8")
    fig.patch.set_facecolor("#e8f4f8")

    # grid lines
    n_lon = max(2, int(lon_span / 0.005))
    n_lat = max(2, int(lat_span / 0.005))
    lon_ticks = [lon_min + i * lon_span / n_lon for i in range(n_lon + 1)]
    lat_ticks = [lat_min + i * lat_span / n_lat for i in range(n_lat + 1)]
    for lt in lon_ticks:
        ax.axvline(lt, color="#c8dce8", linewidth=0.5, zorder=1)
    for lt in lat_ticks:
        ax.axhline(lt, color="#c8dce8", linewidth=0.5, zorder=1)

    # inner bbox highlight
    all_lats = [c[1] for ring in rings for c in ring]
    all_lons = [c[0] for ring in rings for c in ring]
    inner_lat_min, inner_lat_max = min(all_lats), max(all_lats)
    inner_lon_min, inner_lon_max = min(all_lons), max(all_lons)

    pad_rect = mpatches.Rectangle(
        (inner_lon_min, inner_lat_min),
        inner_lon_max - inner_lon_min,
        inner_lat_max - inner_lat_min,
        linewidth=0,
        facecolor="#fde8e8",
        alpha=0.35,
        zorder=2,
    )
    ax.add_patch(pad_rect)

    # polygon rings
    polys = []
    for ring in rings:
        arr = [(c[0], c[1]) for c in ring]
        if arr:
            polys.append(MplPolygon(arr, closed=True))

    if polys:
        pc = PatchCollection(
            polys,
            facecolor=(220 / 255, 40 / 255, 40 / 255, 0.45),
            edgecolor=(160 / 255, 10 / 255, 10 / 255, 1.0),
            linewidth=1.2,
            zorder=3,
        )
        ax.add_collection(pc)

    ax.set_xlim(lon_min, lon_max)
    ax.set_ylim(lat_min, lat_max)
    ax.set_aspect("equal")
    ax.set_xlabel("Longitude", fontsize=7, color="#555")
    ax.set_ylabel("Latitude", fontsize=7, color="#555")
    ax.tick_params(axis="both", labelsize=6, colors="#555")

    event_dict = event or {}
    city = event_dict.get("city", "")
    state = event_dict.get("state", "")
    title_str = event_dict.get("title", "Region")
    eid = event_dict.get("identifier", event_dict.get("id", ""))
    people = event_dict.get("numPeople", "")
    status = event_dict.get("status", "")

    header = f"{title_str}  #{eid}" if eid else title_str
    if people:
        header += (
            f"  \u00b7  {people:,} affected"
            if isinstance(people, int)
            else f"  \u00b7  {people} affected"
        )
    if status:
        header += f"  \u00b7  {status}"
    sub = f"{city}{', ' if city and state else ''}{state}"

    if header:
        ax.set_title(header, fontsize=9, fontweight="bold", color="#222", pad=6)
    if sub:
        ax.text(
            0.5,
            1.005,
            sub,
            transform=ax.transAxes,
            ha="center",
            va="bottom",
            fontsize=7,
            color="#555",
        )

    ax.text(
        0.01,
        0.01,
        "\u00a9 OpenStreetMap contributors (offline render)",
        transform=ax.transAxes,
        fontsize=5,
        color="#aaa",
        va="bottom",
    )

    buf = io.BytesIO()
    plt.savefig(
        buf, format="png", bbox_inches="tight", dpi=150, facecolor=fig.get_facecolor()
    )
    plt.close(fig)
    buf.seek(0)
    return Image.open(buf).convert("RGB")


def circle_ring(
    lat: float,
    lon: float,
    diameter_feet: float = FALLBACK_CIRCLE_DIAMETER_FEET,
    num_points: int = FALLBACK_CIRCLE_POINTS,
) -> Ring:
    """Return a closed [lon, lat] ring approximating a circle around (lat, lon)."""
    radius_miles = (diameter_feet / 2.0) / FEET_PER_MILE
    d_lat = radius_miles / MILES_PER_DEG_LAT
    d_lon = radius_miles / (MILES_PER_DEG_LAT * max(math.cos(math.radians(lat)), 1e-6))
    ring: Ring = []
    for i in range(num_points):
        angle = 2.0 * math.pi * i / num_points
        ring.append([lon + d_lon * math.cos(angle), lat + d_lat * math.sin(angle)])
    ring.append(ring[0])
    return ring


def get_rings(events: Iterable[Event]) -> Rings:
    """
    Returns ring data for all the passsed-in Events; if the "polygons" key
    is missing, fill in the data with a circle at the specific coordinate
    of the Event
    """
    rings: Rings = []
    for event in events:
        if "polygons" not in event:
            lat = event.get("latitude")
            lon = event.get("longitude")
            if lat is not None and lon is not None:
                rings.append(circle_ring(float(lat), float(lon)))
        else:
            poly_obj = event.get("polygons")
            if poly_obj:
                rings.extend(poly_obj.get("rings", []))
    return rings


def has_polygons(event: Event) -> bool:
    return any(ring for ring in get_rings([event]))


def geojson_geometry_to_rings(geom: dict[str, Any] | None) -> Rings:
    """
    Transforms the "geometry" property of a feature in a geojson file
    into "rings" format found in SCL events
    """
    rings: Rings = []
    if not geom:
        return rings
    gtype = geom.get("type")
    coords = geom.get("coordinates", [])
    if gtype == "Polygon":
        rings.extend(coords)
    elif gtype == "MultiPolygon":
        for poly in coords:
            rings.extend(poly)
    return rings


async def get_geojson_rings(geojson_source: dict[str, Any] | Path | str) -> Rings:
    """Extract polygon coordinate rings from GeoJSON (dict, file path, or string path)."""
    if isinstance(geojson_source, (str, Path)):
        async with aiofiles.open(geojson_source, "r", encoding="utf-8") as f:
            content = await f.read()
            data = json.loads(content)
    else:
        data = geojson_source

    rings: Rings = []
    for feature in data.get("features", []):
        geom = feature.get("geometry")
        if not geom:
            continue
        gtype = geom.get("type")
        coords = geom.get("coordinates", [])
        if gtype == "Polygon":
            rings.extend(coords)
        elif gtype == "MultiPolygon":
            for poly in coords:
                rings.extend(poly)
    return rings


def get_min_max(
    rings: Rings,
) -> tuple[float, float, float, float] | tuple[None, None, None, None]:
    """Returns min and max lat and lon values in a set of events"""
    if not rings:
        return (None, None, None, None)

    all_lats = [c[1] for ring in rings for c in ring]
    all_lons = [c[0] for ring in rings for c in ring]
    if not all_lats:
        return (None, None, None, None)

    lat_min, lat_max = min(all_lats), max(all_lats)
    lon_min, lon_max = min(all_lons), max(all_lons)

    return (lat_min, lat_max, lon_min, lon_max)


# ══════════════════════════════════════════════════════════════════════════════
# Per-event driver
# ══════════════════════════════════════════════════════════════════════════════


async def generate_map_from_rings(
    rings: Rings,
    output_path: Path,
    zoom_override: int | None = None,
    padding_miles: float = DEFAULT_PADDING,
    use_osm: bool = True,
    event: Event | dict[str, Any] | None = None,
) -> Path | None:
    e_lat_min, e_lat_max, e_lon_min, e_lon_max = get_min_max(rings)
    if e_lat_min is None or e_lat_max is None or e_lon_min is None or e_lon_max is None:
        return None

    # scaling the padding to the size of outage seemed like a good idea but
    # in practice, 0.75mi of static padding actually works pretty well.
    # so disable calculate_padding_miles() for now.

    # padding_miles = calculate_padding_miles(
    #     e_lat_min,
    #     e_lat_max,
    #     e_lon_min,
    #     e_lon_max,
    #     min_bound_miles=min_bound_miles,
    #     max_bound_miles=max_bound_miles,
    #     min_padding_miles=min_padding_miles,
    #     max_padding_miles=max_padding_miles,
    # )
    # log.debug(f"padding_miles={padding_miles}")

    lat_min, lat_max, lon_min, lon_max = pad_bbox(
        e_lat_min, e_lat_max, e_lon_min, e_lon_max, padding_miles
    )

    zoom = zoom_override or choose_zoom(lon_max - lon_min)
    log.debug(f"zoom is {zoom}")

    if use_osm:
        img = await osm_render(rings, lat_min, lat_max, lon_min, lon_max, zoom)
    else:
        img = await asyncio.to_thread(
            mpl_render, rings, lat_min, lat_max, lon_min, lon_max, event
        )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    await asyncio.to_thread(img.save, output_path, "GIF", optimize=True)
    return output_path


async def generate_map(
    events: List[Event],
    output_path: Path,
    zoom_override: int | None = None,
    padding_miles: float = DEFAULT_PADDING,
    use_osm: bool = True,
) -> Path | None:
    rings = get_rings(events)
    return await generate_map_from_rings(
        rings,
        output_path,
        zoom_override=zoom_override,
        padding_miles=padding_miles,
        use_osm=use_osm,
        event=events[0] if events else None,
    )


# ══════════════════════════════════════════════════════════════════════════════
# CLI
# ══════════════════════════════════════════════════════════════════════════════


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--input", default=str(DEFAULT_INPUT), help="Path to events.json")
    p.add_argument("--output", default=str(DEFAULT_OUTPUT), help="Output directory")
    p.add_argument("--zoom", type=int, default=None, help="Force OSM zoom level (1-18)")
    p.add_argument(
        "--offline",
        action="store_true",
        help="Skip OSM tile check and use matplotlib fallback",
    )
    return p.parse_args()


async def async_main() -> None:
    args = parse_args()

    src = Path(args.input)
    if not await aiofiles.os.path.exists(src):
        sys.exit(f"Input file not found: {src}")
    async with aiofiles.open(src, "r", encoding="utf-8") as f:
        content = await f.read()
        events: list[Event] = json.loads(content)

    out_dir = Path(args.output)
    out_dir.mkdir(parents=True, exist_ok=True)

    if args.offline:
        use_osm = False
        log.debug("Offline mode: using matplotlib renderer.")
    else:
        log.debug("Checking OSM tile server connectivity...")
        use_osm = await check_network()
        log.debug(
            "OK - using OSM tiles."
            if use_osm
            else "OSM unreachable - falling back to matplotlib renderer."
        )

    log.debug(f"\nGenerating {len(events)} maps -> {out_dir}")

    ok = 0
    for i, ev in enumerate(events):
        label = ev.get("identifier") or ev.get("id") or i
        city = ev.get("city", "")
        log.debug(f"[{i+1:>3}/{len(events)}] #{label}  {city}")
        try:
            output_path = out_dir / map_filename([ev])
            out = await generate_map([ev], output_path, args.zoom, use_osm)
            if out:
                log.debug(f"ok  {out.name}")
                ok += 1
            else:
                log.debug("skipped (no rings)")
        except Exception as e:
            log.error(f"ERROR  {e}")
        if use_osm:
            await asyncio.sleep(0.15)  # be polite to the tile server

    log.debug(f"Done - {ok}/{len(events)} maps saved to {out_dir}")


def main() -> None:
    asyncio.run(async_main())


if __name__ == "__main__":
    main()
