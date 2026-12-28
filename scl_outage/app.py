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
from quart import (
    abort,
    make_response,
    Quart,
    render_template,
    request,
    Response,
    send_file,
)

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

TIMEZONE = ZoneInfo("America/Los_Angeles")

# this should be less than Utility.events_file_expiration
MAINPAGE_CACHED_EXPIRATION = 1

app = Quart(__name__)
# Quart only escapes templates named .html, .xml and the like, not .jinja
app.jinja_options.update(
    {
        "autoescape": True,
        "trim_blocks": True,
        "lstrip_blocks": True,
    }
)

log = logging.getLogger(__name__)


def parse_pse_datetime(s: str) -> int | None:
    """
    PSE times look like "12/20 07:01 PM", with no year. Use the year that puts
    the time closest to now, so dates near New Year's land in the right year.
    Returns milliseconds since the epoch, or None for values like "To Be Determined".
    """
    try:
        # parse within a leap year so "02/29" works; the real year is chosen below
        parsed = datetime.datetime.strptime(f"2000 {s}", "%Y %m/%d %I:%M %p")
    except ValueError:
        return None
    now = get_now()
    candidates = []
    for year in (now.year - 1, now.year, now.year + 1):
        try:
            candidates.append(parsed.replace(year=year, tzinfo=TIMEZONE))
        except ValueError:  # Feb 29 in a non-leap year
            pass
    closest = min(candidates, key=lambda dt: abs(dt - now))
    return int(closest.timestamp() * 1000)


def parse_pse_events(raw: str) -> list[Event]:
    """
    converts Puget Sound Energy's outage map data into the same shape as
    Seattle City Light events
    """
    events: list[Event] = []
    for item in json.loads(raw)["PseMap"]:
        provider = item["DataProvider"]
        attrs = {a["Name"]: a["Value"] for a in provider["Attributes"]}
        poi = provider["PointOfInterest"]
        ring = [
            [float(p["Longitude"]), float(p["Latitude"])]
            for p in item.get("Polygon") or []
        ]
        event: Event = {
            "id": poi["Id"],
            "title": "Planned Outage" if poi.get("PlannedOutage") else "Outage",
            "numPeople": int(attrs.get("Customers impacted") or 0),
            "status": attrs.get("Status") or "Unknown",
            "cause": attrs.get("Cause") or "Unknown",
            "identifier": attrs.get("Outage ID") or poi["Id"],
            "latitude": float(poi["Latitude"]),
            "longitude": float(poi["Longitude"]),
            "city": poi.get("Title") or "Unknown",
            "state": "WA",
        }
        for field, attr in (
            ("startTime", "Start time"),
            ("lastUpdatedTime", "Last update"),
            ("etrTime", "Est. restoration time"),
        ):
            value = attrs.get(attr) or ""
            event[field] = parse_pse_datetime(value) or value or "Unknown"
        if ring:
            event["polygons"] = {
                "type": "polygon",
                "spatialReference": {"latestWkid": 4326, "wkid": 4326},
                "rings": [ring],
                "hasZ": False,
                "hasM": False,
            }
        events.append(event)
    return sorted(events, key=lambda e: e["numPeople"], reverse=True)


@dataclass(frozen=True)
class Utility:
    name: str
    official_url: str
    feed_url: str
    events_path: str
    events_file_expiration: int
    # env var that points at a local events file, for development
    events_path_env: str
    parse: Callable[[str], list[Event]]
    get_neighborhood_for_event: Callable[[Event]]


UTILITIES = {
    "scl": Utility(
        name="Seattle City Light",
        official_url="https://www.seattle.gov/city-light/outages",
        feed_url="https://utilisocial.io/datacapable/v2/p/scl/map/events",
        events_path="events.json",
        events_file_expiration=2,  # minutes
        events_path_env="EVENTS_PATH",
        parse=json.loads,
        get_neighborhood_for_event=lambda event: get_neighborhood_for_event(event),
    ),
    "pse": Utility(
        name="Puget Sound Energy",
        official_url="https://www.pse.com/en/outage/outage-map",
        feed_url="https://www.pse.com/api/sitecore/OutageMap/AnonymoussMapListView",
        events_path="events-pse.json",
        events_file_expiration=5,  # minutes
        events_path_env="PSE_EVENTS_PATH",
        parse=parse_pse_events,
        get_neighborhood_for_event=lambda event: event["city"],
    ),
}

events_locks = {
    utility: AsyncFileLock(utility.events_path + ".lock")
    for utility in UTILITIES.values()
}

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


@app.errorhandler(httpx.HTTPStatusError)
async def handle_http_status_error(e: httpx.HTTPStatusError):
    if e.response.status_code == 403:
        return await render_template("403.jinja", exception=e), 403

    raise e


def elapsed_seconds(
    dt: datetime.datetime | str | None, now: datetime.datetime | None = None
) -> int | None:
    if not isinstance(dt, datetime.datetime):
        return None
    if now is None:
        now = get_now()
    seconds = int((now - dt).total_seconds())
    if seconds < 0:
        return None
    return seconds


def pretty_elapsed(
    dt: datetime.datetime | str | None, now: datetime.datetime | None = None
) -> str:
    seconds = elapsed_seconds(dt, now)
    if seconds is None:
        return "-"
    total_minutes = seconds // 60
    if total_minutes == 0:
        return "<1m"
    days, rem_minutes = divmod(total_minutes, 24 * 60)
    hours, minutes = divmod(rem_minutes, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    return " ".join(parts)


def elapsed_sortable(
    dt: datetime.datetime | str | None, now: datetime.datetime | None = None
) -> str:
    seconds = elapsed_seconds(dt, now)
    if seconds is None:
        return ""
    return f"{seconds:010d}"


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
        elapsed_sortable=elapsed_sortable,
        has_polygons=has_polygons,
        neighborhood_sortable=neighborhood_sortable,
        pretty_datetime=pretty_datetime,
        pretty_elapsed=pretty_elapsed,
    )


@cached(cache=TTLCache(maxsize=1024, ttl=2))
def get_now() -> datetime.datetime:
    return datetime.datetime.now(tz=TIMEZONE)


async def get_events(utility: Utility = UTILITIES["scl"]) -> tuple[list[Event], float]:
    events_path = utility.events_path
    raw = None
    events_timestamp: float = 0

    from_environ = os.environ.get(utility.events_path_env)
    if from_environ:
        async with aiofiles.open(from_environ, encoding="utf-8") as f:
            raw = await f.read()
    else:
        if await aiofiles.os.path.exists(events_path):
            stat = await aiofiles.os.stat(events_path)
            events_timestamp = stat.st_mtime
        lock = events_locks.get(utility)
        if lock is None:
            lock = AsyncFileLock(events_path + ".lock")
            events_locks[utility] = lock
        async with lock:
            if await aiofiles.os.path.exists(events_path):
                stat = await aiofiles.os.stat(events_path)
                events_timestamp = stat.st_mtime

            if (
                time.time() - events_timestamp <= utility.events_file_expiration * 60
                and events_timestamp > 0
            ):
                log.debug(f"Loading cached {events_path}")
                async with aiofiles.open(events_path, encoding="utf-8") as f:
                    raw = await f.read()
            else:
                log.debug(f"Making request to {utility.feed_url}")

                headers = {
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36"
                }

                # PSE's response is ~5 MB, so allow more time than SCL needs
                async with httpx.AsyncClient(headers=headers, timeout=30.0) as client:
                    resp = await client.get(utility.feed_url)
                    resp.raise_for_status()
                    raw = resp.text
                async with aiofiles.open(
                    events_path, "w", encoding="utf-8"
                ) as output_file:
                    await output_file.write(raw)
                stat = await aiofiles.os.stat(events_path)
                events_timestamp = stat.st_mtime
    events = utility.parse(raw)
    return (events, events_timestamp)


@dataclass
class ExtendedEvents:
    events: List[Event]
    events_timestamp: float
    total_outage_count: int
    total_people_affected: int


@cached_async(
    cache=TTLCache(maxsize=len(UTILITIES), ttl=MAINPAGE_CACHED_EXPIRATION * 60)
)
async def get_events_extended(
    utility: Utility = UTILITIES["scl"],
) -> ExtendedEvents:
    """
    extends the results of get_events() with additional info
    """
    events_data, events_timestamp = await get_events(utility)
    events = copy.deepcopy(events_data)

    total_outage_count = 0
    total_people_affected = 0

    for e in events:
        for time_field in ("startTime", "lastUpdatedTime", "etrTime"):
            val = e.get(time_field)
            if isinstance(val, str) and val and not val.isdigit():
                # text such as PSE's "To Be Determined" is shown as is
                continue
            e[time_field] = (
                timestamp_to_datetime(val)
                if isinstance(val, (int, float, str)) and val
                else "Unknown"
            )
        e["status"] = e.get("status", "Unknown")

        e["neighborhood"] = utility.get_neighborhood_for_event(e)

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


def filter_by_area(events: List[Event]) -> List[Event]:
    """
    keeps events whose neighborhood or city contains the "area" query param,
    so PSE's long list can be narrowed to one town, e.g. ?area=Bellevue
    """
    area = request.args.get("area", "").strip().lower()
    if not area:
        return events
    return [
        e
        for e in events
        if area in e.get("neighborhood", "").lower() or area in e["city"].lower()
    ]


@app.route("/", defaults={"utility_key": "scl"})
@app.route("/<any(pse):utility_key>/")
async def index(utility_key: str) -> Response:
    utility = UTILITIES[utility_key]
    extended_events = await get_events_extended(utility)
    events = filter_by_area(extended_events.events)

    now = get_now()

    template_data = {
        "utility": utility,
        "utility_key": utility_key,
        "now": now,
        "ts": int(now.timestamp()),
        "events_file_expiration": utility.events_file_expiration,
        "events": events,
        "area": request.args.get("area", "").strip(),
        "has_any_polygons": any(has_polygons(e) for e in events),
        "has_missing_polygons": any("polygons" not in e for e in events),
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
        result = await generate_map(events=events, output_path=image_path)
        if result is None:
            abort(404, description="No map geometry available for events")

    return await send_file(image_path, mimetype="image/gif")


@app.route("/events_map/all", defaults={"utility_key": "scl"})
@app.route("/<any(pse):utility_key>/events_map/all")
async def events_map_all(utility_key: str) -> Response:
    extended_events = await get_events_extended(UTILITIES[utility_key])
    return await _send_events_map(filter_by_area(extended_events.events))


@app.route("/events_map/<event_ids_str>", defaults={"utility_key": "scl"})
@app.route("/<any(pse):utility_key>/events_map/<event_ids_str>")
async def events_map(event_ids_str: str, utility_key: str) -> Response:
    extended_events = await get_events_extended(UTILITIES[utility_key])
    events = extended_events.events

    try:
        event_ids = sorted([e_id.strip() for e_id in event_ids_str.split(",")])
    except ValueError:
        abort(400, description=f"Invalid event ids: {event_ids_str}")

    # note we use 'identifier' which is the publicly visible ID on the frontend,
    # and not the 'id' field
    filtered_events = [e for e in events if e["identifier"] in event_ids]

    if len(filtered_events) != len(event_ids):
        non_existent = set(event_ids) - set([e["identifier"] for e in filtered_events])
        abort(404, description=f"Non existent event ids: {non_existent}")

    return await _send_events_map(filtered_events)
