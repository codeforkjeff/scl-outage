from collections import Counter, defaultdict
import copy
from dataclasses import dataclass
import datetime
import itertools
import json
import logging
import math
import os
import re
from pathlib import Path
import time
from typing import Any, Callable, List
from zoneinfo import ZoneInfo

import aiofiles
import aiofiles.os
from cachetools_async import cached as cached_async
from cachetools import cached, TTLCache
from filelock import AsyncFileLock
import httpx
from quart import abort, make_response, Quart, render_template, Response, send_file

from .maps import (
    Event,
    generate_map,
    get_min_max,
    get_rings,
    has_polygons,
    map_filename,
    MILES_PER_DEG_LAT,
)
from .neighborhoods.all import get_neighborhood_index
from .neighborhoods.base import Match


URL = "https://utilisocial.io/datacapable/v2/p/scl/map/events"

TIMEZONE = ZoneInfo("America/Los_Angeles")

EVENTS_PATH = "events.json"
EVENTS_PATH_LOCK = "events.json.lock"
EVENTS_FILE_EXPIRATION = 120

# this should be less than EVENTS_FILE_EXPIRATION
MAINPAGE_CACHED_EXPIRATION = 60

app = Quart(__name__)

events_lock = AsyncFileLock(EVENTS_PATH_LOCK)

log = logging.getLogger(__name__)

day_suffixes = defaultdict(lambda: "th", {1: "st", 2: "nd", 3: "rd"})
special_suffixes = {11: "th", 12: "th", 13: "th"}


def get_suffix(n: int) -> str:
    mod_10 = n % 10
    mod_100 = n % 100
    return special_suffixes.get(mod_100, day_suffixes[mod_10])


if os.getenv("DEV"):
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("scl_outage").setLevel(logging.DEBUG)

    app.config["TEMPLATES_AUTO_RELOAD"] = True


@app.before_serving
async def startup() -> None:
    get_neighborhood_index()


@app.context_processor
def utility_processor() -> dict[str, Callable[..., Any]]:
    def pretty_time(dt: datetime.datetime) -> str:
        s = dt.strftime("%I:%M") + dt.strftime("%p").lower()
        return re.sub(r"^0", "", s)

    def pretty_date(dt: datetime.datetime) -> str:
        mon = dt.strftime("%b")
        day = int(re.sub(r"^0", "", dt.strftime("%d")))
        suffix = get_suffix(day)
        return f"{mon} {day}{suffix}"

    def pretty_datetime(
        dt: datetime.datetime | str | None, hide_date_if_today: bool = True
    ) -> str:
        """show just time portion if date is today's date"""
        now = get_now()
        if isinstance(dt, datetime.datetime):
            if hide_date_if_today and now.strftime("%Y/%m/%d") == dt.strftime(
                "%Y/%m/%d"
            ):
                return pretty_time(dt)
            return pretty_time(dt) + ", " + pretty_date(dt)
        else:
            return dt or "-"

    def neighborhood_sortable(s: str) -> str:
        """sorts by the parenthesized value in neighborhood string first, if present"""
        if m := re.search(r"(.+?)\((.+)\)", s):
            return f"{m.group(2)} {m.group(1)}"
        else:
            return s

    return dict(
        has_polygons=has_polygons,
        neighborhood_sortable=neighborhood_sortable,
        pretty_datetime=pretty_datetime,
    )


@cached(cache=TTLCache(maxsize=1024, ttl=2))
def get_now() -> datetime.datetime:
    return datetime.datetime.now(tz=TIMEZONE)


async def get_events() -> tuple[list[Event], float]:
    raw = None
    events_timestamp: float = 0

    from_environ = os.environ.get("EVENTS_PATH")
    if from_environ:
        async with aiofiles.open(from_environ, encoding="utf-8") as f:
            raw = await f.read()
    else:
        if await aiofiles.os.path.exists(EVENTS_PATH):
            stat = await aiofiles.os.stat(EVENTS_PATH)
            events_timestamp = stat.st_mtime
        async with events_lock:
            if await aiofiles.os.path.exists(EVENTS_PATH):
                stat = await aiofiles.os.stat(EVENTS_PATH)
                events_timestamp = stat.st_mtime

            if (
                time.time() - events_timestamp <= EVENTS_FILE_EXPIRATION
                and events_timestamp > 0
            ):
                log.debug(f"Loading cached {EVENTS_PATH}")
                async with aiofiles.open(EVENTS_PATH, encoding="utf-8") as f:
                    raw = await f.read()
            else:
                log.debug(f"Making request to {URL}")
                async with httpx.AsyncClient(timeout=10.0) as client:
                    resp = await client.get(URL)
                    resp.raise_for_status()
                    raw = resp.text
                async with aiofiles.open(
                    EVENTS_PATH, "w", encoding="utf-8"
                ) as output_file:
                    await output_file.write(raw)
                stat = await aiofiles.os.stat(EVENTS_PATH)
                events_timestamp = stat.st_mtime
    events: list[Event] = json.loads(raw)
    return (events, events_timestamp)


@dataclass
class ExtendedEvents:
    events: List[Event]
    events_timestamp: float
    total_outage_count: int
    total_people_affected: int


@cached_async(cache=TTLCache(maxsize=1, ttl=MAINPAGE_CACHED_EXPIRATION))
async def get_events_extended() -> ExtendedEvents:
    """
    extends the results of get_events() with additional info
    """
    events_data, events_timestamp = await get_events()
    events = copy.deepcopy(events_data)

    total_outage_count = 0
    total_people_affected = 0

    for e in events:
        for time_field in ("startTime", "lastUpdatedTime", "etrTime"):
            val = e.get(time_field)
            e[time_field] = (
                timestamp_to_datetime(val)
                if isinstance(val, (int, float, str)) and val
                else "Unknown"
            )
        e["status"] = e.get("status", "Unknown")

        e["neighborhood"] = get_neighborhood_for_event(e)

        total_outage_count += 1
        total_people_affected += e["numPeople"]

    return ExtendedEvents(
        events, events_timestamp, total_outage_count, total_people_affected
    )


def timestamp_to_datetime(
    ts: int | float | str, input_type: str = "milliseconds"
) -> datetime.datetime:
    _ts: float = float(ts)
    if input_type == "milliseconds":
        _ts = int(ts) / 1000
    return datetime.datetime.fromtimestamp(_ts).astimezone(tz=TIMEZONE)


DEFAULT_MAX_DISTANCE = 0.25 / MILES_PER_DEG_LAT


def get_neighborhood_for_event_by_perimeter(event: Event) -> str | None:
    """
    lookup the neighborhood by each coordinate in the geographical rings,
    and return the neighborhood with the most hits.
    """
    rings = get_rings([event])
    index = get_neighborhood_index()
    counts: Counter[str] = Counter()

    for ring in rings:
        for coord in ring:
            lon, lat = coord[0], coord[1]
            match = index.find_neighborhood(lat, lon)
            if match:
                counts[match.neighborhood.name] += 1

    if counts:
        return counts.most_common(1)[0][0]

    return None


def get_neighborhood_for_event(
    event: Event, max_distance: float = DEFAULT_MAX_DISTANCE
) -> str:
    """
    find the midpoint in a geometry ring and use that to determine neighborhood,
    using the indexes available to us
    """
    rings = get_rings([event])

    if rings:
        lat_min, lat_max, lon_min, lon_max = get_min_max(rings)

        lat_mid = lat_min + ((lat_max - lat_min) / 2)
        lon_mid = lon_min + ((lon_max - lon_min) / 2)
    else:
        lat_mid = float(event.get("latitude"))
        lon_mid = float(event.get("longitude"))

    match = get_neighborhood_index().find_neighborhood(lat_mid, lon_mid)
    if match:
        if not rings:
            return match.neighborhood.name

        # sometimes the geometry rings includes a tiny geographical location
        # that is wildly far away from what is clearly the "main" area.
        # the midpoint algorithm above will end up using a point that is far
        # from the ring points. for these cases, determine the neighborhood by its
        # ring coordinates
        cos_lat = math.cos(math.radians(lat_mid))
        within_max_distance = any(
            math.hypot((coord[0] - lon_mid) * cos_lat, coord[1] - lat_mid)
            <= max_distance
            for ring in rings
            for coord in ring
        )
        if not within_max_distance:
            by_perimeter = get_neighborhood_for_event_by_perimeter(event)
            if by_perimeter:
                return by_perimeter
        else:
            return match.neighborhood.name
    else:
        by_perimeter = get_neighborhood_for_event_by_perimeter(event)
        if by_perimeter:
            return by_perimeter

    log.warning(f"Could not find a neighborhood name for ({lat_mid}, {lon_mid})")

    return event["city"]


@app.route("/")
async def index() -> Response:
    extended_events = await get_events_extended()

    now = get_now()

    template_data = {
        "now": now,
        "ts": int(now.timestamp()),
        "events_file_expiration": EVENTS_FILE_EXPIRATION,
        "events": extended_events.events,
        "has_any_polygons": any(has_polygons(e) for e in extended_events.events),
        "events_date": timestamp_to_datetime(
            extended_events.events_timestamp, input_type="seconds"
        ),
        "total_outage_count": extended_events.total_outage_count,
        "total_people_affected": extended_events.total_people_affected,
    }

    rendered = await render_template("index.jinja", **template_data)
    response = await make_response(rendered)

    # expire immediately
    response.headers["Expires"] = "0"
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"

    return response


async def _send_events_map(events: List[Event]) -> Response:
    if not events:
        abort(404, description="No outage events found")

    output_dir = Path("maps")
    image_path = output_dir / map_filename(events)

    if not await aiofiles.os.path.exists(image_path):
        result = await generate_map(events, image_path, None, 0.25, True)
        if result is None:
            abort(404, description="No map geometry available for events")

    return await send_file(image_path, mimetype="image/gif")


@app.route("/events_map/all")
async def events_map_all() -> Response:
    extended_events = await get_events_extended()
    return await _send_events_map(extended_events.events)


@app.route("/events_map/<event_ids_str>")
async def events_map(event_ids_str: str) -> Response:
    extended_events = await get_events_extended()
    events = extended_events.events

    try:
        event_ids = sorted([int(e_id.strip()) for e_id in event_ids_str.split(",")])
    except ValueError:
        abort(400, description=f"Invalid event ids: {event_ids_str}")

    # note we use 'identifier' which is the publicly visible ID on the frontend,
    # and not the 'id' field
    filtered_events = [e for e in events if int(e["identifier"]) in event_ids]

    if len(filtered_events) != len(event_ids):
        non_existent = set(event_ids) - set(
            [int(e["identifier"]) for e in filtered_events]
        )
        abort(404, description=f"Non existent event ids: {non_existent}")

    return await _send_events_map(filtered_events)
