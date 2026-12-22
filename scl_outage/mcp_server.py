"""
MCP server that lets AI assistants query the same outage data as the web pages
"""

import asyncio
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import dataclass
import datetime
import math
from typing import Annotated, Any, AsyncGenerator, AsyncIterator, Literal

import httpx
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import Field
from quart import Quart
import shapely

from .app import (
    ExtendedEvents,
    filter_by_area,
    get_events_extended,
    get_now,
    timestamp_to_datetime,
    UTILITIES,
)
from .maps import Event, get_rings, MILES_PER_DEG_LAT

MCP_PATH = "/mcp"
MAX_NEARBY = 10
MAX_AREAS = 15

type UtilityKey = Literal["scl", "pse"]

server = MCPServer(
    "scl-outage",
    title="Seattle Area Power Outages",
    instructions=(
        "Current power outages for Seattle City Light (scl: Seattle, Shoreline, "
        "Tukwila, Burien and nearby) and Puget Sound Energy (pse: Bellevue, "
        "Mercer Island, Redmond and most of the rest of Puget Sound). This is an "
        "unofficial copy of the utilities' outage maps. When you answer, say how "
        "old the data is (as_of) and treat restoration times as estimates. If "
        "estimate_has_passed is true, say the estimate is out of date instead of "
        "giving it as the expected time. An "
        "outage that is not listed may simply not be reported yet. This server "
        "cannot report outages; send people to the official_url for that. For "
        "downed power lines, tell people to stay away and call 911."
    ),
)

READ_ONLY = ToolAnnotations(read_only_hint=True)


@dataclass
class Outage:
    utility: UtilityKey
    id: str
    neighborhood: str
    city: str
    people_affected: int
    status: str
    cause: str
    # ISO 8601, or the utility's own text, such as "To Be Determined"
    started: str
    last_updated: str
    estimated_restoration: str
    # True when the estimate is a time that is already past, so it is out of date
    estimate_has_passed: bool


@dataclass
class Source:
    utility: UtilityKey
    name: str
    official_url: str
    as_of: str | None
    total_outages: int
    total_people_affected: int


@dataclass
class OutageList:
    source: Source
    matching_outages: int
    matching_people_affected: int
    # largest first, cut off at the requested limit
    outages: list[Outage]


@dataclass
class AreaTotal:
    area: str
    outages: int
    people_affected: int


@dataclass
class UtilitySummary:
    source: Source
    most_affected_areas: list[AreaTotal]


@dataclass
class Summary:
    utilities: list[UtilitySummary]
    # utilities whose feed could not be read, so their outages are missing here
    unavailable: list[UtilityKey]


@dataclass
class NearbyOutage:
    outage: Outage
    # 0 when the location is inside the outage's boundary
    distance_miles: float
    # False when the utility gave only a point, so the real extent is unknown
    has_boundary: bool


@dataclass
class LocationReport:
    result: Literal["inside_outage_area", "outages_nearby", "none_found"]
    # closest first
    outages: list[NearbyOutage]
    sources: list[Source]
    # utilities whose feed could not be read, so their outages are missing here
    unavailable: list[UtilityKey]


def format_time(value: Any) -> str:
    if isinstance(value, datetime.datetime):
        return value.isoformat(timespec="minutes")
    return str(value)


def to_outage(utility: UtilityKey, event: Event) -> Outage:
    estimate = event["etrTime"]
    return Outage(
        utility=utility,
        id=event["identifier"],
        neighborhood=event["neighborhood"],
        city=event["city"],
        people_affected=event["numPeople"],
        status=event["status"],
        cause=event["cause"],
        started=format_time(event["startTime"]),
        last_updated=format_time(event["lastUpdatedTime"]),
        estimated_restoration=format_time(estimate),
        estimate_has_passed=isinstance(estimate, datetime.datetime)
        and estimate < get_now(),
    )


def to_source(utility: UtilityKey, data: ExtendedEvents) -> Source:
    return Source(
        utility=utility,
        name=UTILITIES[utility].name,
        official_url=UTILITIES[utility].official_url,
        # the timestamp is 0 when events come from a sample file
        as_of=(
            format_time(timestamp_to_datetime(data.events_timestamp, "seconds"))
            if data.events_timestamp
            else None
        ),
        total_outages=data.total_outage_count,
        total_people_affected=data.total_people_affected,
    )


def distance_miles(event: Event, lat: float, lon: float) -> float:
    """
    distance from a location to the outage's boundary, or to its point if it
    has no boundary. returns 0 for a location inside the boundary.
    """
    miles_per_deg_lon = MILES_PER_DEG_LAT * math.cos(math.radians(lat))

    def to_miles(coord: list[float]) -> tuple[float, float]:
        return (
            (coord[0] - lon) * miles_per_deg_lon,
            (coord[1] - lat) * MILES_PER_DEG_LAT,
        )

    here = shapely.Point(0, 0)
    # a polygon needs at least 3 points
    rings = [ring for ring in get_rings([event]) if len(ring) >= 3]
    if not rings:
        return here.distance(
            shapely.Point(to_miles([event["longitude"], event["latitude"]]))
        )
    return min(
        # feeds can contain self-intersecting rings
        here.distance(shapely.make_valid(shapely.Polygon(map(to_miles, ring))))
        for ring in rings
    )


async def load(utility: UtilityKey) -> ExtendedEvents | None:
    """returns None if the utility's feed is down or unreadable"""
    try:
        return await get_events_extended(UTILITIES[utility])
    except httpx.HTTPError, KeyError, ValueError:
        return None


async def load_all() -> tuple[dict[UtilityKey, ExtendedEvents], list[UtilityKey]]:
    """returns data by utility, and the utilities that are unavailable"""
    keys: list[UtilityKey] = ["scl", "pse"]
    results = dict(zip(keys, await asyncio.gather(*(load(k) for k in keys))))
    available = {k: data for k, data in results.items() if data is not None}
    if not available:
        raise ToolError(
            "Neither utility's outage feed is responding. Try again in a few "
            "minutes, or check "
            + " and ".join(u.official_url for u in UTILITIES.values())
        )
    return available, [k for k in keys if k not in available]


@server.tool(title="Summarize outages", annotations=READ_ONLY)
async def summarize_outages() -> Summary:
    """
    Get outage totals and the most affected areas for both utilities. Use this for
    broad questions such as "how bad is the storm?".
    """
    available, unavailable = await load_all()
    utilities = []
    for key, data in available.items():
        outages: Counter[str] = Counter()
        people: Counter[str] = Counter()
        for e in data.events:
            outages[e["neighborhood"]] += 1
            people[e["neighborhood"]] += e["numPeople"]
        utilities.append(
            UtilitySummary(
                source=to_source(key, data),
                most_affected_areas=[
                    AreaTotal(area, outages[area], count)
                    for area, count in people.most_common(MAX_AREAS)
                ],
            )
        )
    return Summary(utilities, unavailable)


@server.tool(title="List outages", annotations=READ_ONLY)
async def list_outages(
    utility: Annotated[
        UtilityKey,
        Field(description="scl is Seattle City Light, pse is Puget Sound Energy"),
    ],
    area: Annotated[
        str,
        Field(
            description="Keep outages whose neighborhood or city contains this "
            "text, such as Ballard or Bellevue. Leave empty for all areas."
        ),
    ] = "",
    limit: Annotated[int, Field(ge=1, le=100)] = 20,
) -> OutageList:
    """
    List one utility's current outages, largest first, with cause, status and
    estimated restoration time. matching_outages counts every match, including
    those past the limit.
    """
    data = await load(utility)
    if data is None:
        raise ToolError(
            f"The {UTILITIES[utility].name} outage feed is not responding. Try again "
            f"in a few minutes, or check {UTILITIES[utility].official_url}"
        )
    events = sorted(
        filter_by_area(data.events, area), key=lambda e: e["numPeople"], reverse=True
    )
    return OutageList(
        source=to_source(utility, data),
        matching_outages=len(events),
        matching_people_affected=sum(e["numPeople"] for e in events),
        outages=[to_outage(utility, e) for e in events[:limit]],
    )


@server.tool(title="Check a location", annotations=READ_ONLY)
async def check_location(
    latitude: Annotated[float, Field(ge=46, le=50)],
    longitude: Annotated[float, Field(ge=-125, le=-120)],
    radius_miles: Annotated[float, Field(gt=0, le=10)] = 0.5,
) -> LocationReport:
    """
    Check whether a location is inside or near a current outage of either utility.
    Use this for "is the power out at my house?". Outage boundaries can be a single
    block, so get coordinates from a geocoder or the person's device. If you only
    know the neighborhood or city, use list_outages with area instead of guessing
    coordinates.

    none_found does not prove the power is on. If has_boundary is false, the outage
    could cover the location even though the distance is not 0.
    """
    available, unavailable = await load_all()
    nearby = []
    for key, data in available.items():
        for e in data.events:
            distance = distance_miles(e, latitude, longitude)
            if distance <= radius_miles:
                has_boundary = any(len(ring) >= 3 for ring in get_rings([e]))
                nearby.append(
                    NearbyOutage(to_outage(key, e), round(distance, 2), has_boundary)
                )
    nearby.sort(key=lambda n: n.distance_miles)

    result: Literal["inside_outage_area", "outages_nearby", "none_found"]
    if any(n.has_boundary and n.distance_miles == 0 for n in nearby):
        result = "inside_outage_area"
    elif nearby:
        result = "outages_nearby"
    else:
        result = "none_found"

    return LocationReport(
        result=result,
        outages=nearby[:MAX_NEARBY],
        sources=[to_source(key, data) for key, data in available.items()],
        unavailable=unavailable,
    )


@asynccontextmanager
async def running_mcp_app() -> AsyncIterator[Any]:
    # a session manager can only run once, so create one each time the app starts
    mcp_app = server.streamable_http_app(
        streamable_http_path=MCP_PATH,
        stateless_http=True,
        json_response=True,
        # Host and Origin checks protect private servers. this one is public,
        # read-only and has no logins, and its hostname depends on the deployment.
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=False
        ),
    )
    async with server.session_manager.run():
        yield mcp_app


def mount_mcp(app: Quart) -> None:
    """serve MCP at /mcp, alongside the web pages"""
    web_app = app.asgi_app
    mcp_app: Any = None

    @app.while_serving
    async def run_mcp() -> AsyncGenerator[None]:
        nonlocal mcp_app
        async with running_mcp_app() as mcp_app:
            yield

    async def dispatch(scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http" and scope["path"] == MCP_PATH:
            await mcp_app(scope, receive, send)
        else:
            await web_app(scope, receive, send)

    app.asgi_app = dispatch  # type: ignore[method-assign]
