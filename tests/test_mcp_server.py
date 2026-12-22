import datetime
import importlib
import json
from pathlib import Path

import httpx
from mcp import Client
import pytest

from scl_outage import app, mcp_server
from scl_outage.mcp_server import distance_miles, server

app_module = importlib.import_module("scl_outage.app")
SAMPLE_EVENTS_DIR = Path(__file__).parent.parent / "sample_events"


@pytest.fixture
def use_samples(monkeypatch):
    def _use_samples(scl="events-multiple-areas.json"):
        app_module.get_events_extended.cache.clear()
        monkeypatch.setenv("EVENTS_PATH", str(SAMPLE_EVENTS_DIR / scl))
        monkeypatch.setenv(
            "PSE_EVENTS_PATH", str(SAMPLE_EVENTS_DIR / "pse-events.json")
        )

    yield _use_samples
    app_module.get_events_extended.cache.clear()


async def call(tool, **arguments):
    async with Client(server) as client:
        return await client.call_tool(tool, arguments)


def make_event(rings=None, latitude=47.6, longitude=-122.3):
    event = {"latitude": latitude, "longitude": longitude}
    if rings:
        event["polygons"] = {"rings": rings}
    return event


SQUARE = [[-122.31, 47.59], [-122.29, 47.59], [-122.29, 47.61], [-122.31, 47.61]]


def test_distance_miles():
    event = make_event([SQUARE])
    assert distance_miles(event, 47.6, -122.3) == 0
    # 0.01 degrees of latitude north of the boundary
    assert distance_miles(event, 47.62, -122.3) == pytest.approx(0.69, abs=0.01)
    # 0.01 degrees of longitude is shorter than that, this far north
    assert distance_miles(event, 47.6, -122.28) == pytest.approx(0.465, abs=0.01)


def test_distance_miles_without_usable_rings():
    assert distance_miles(make_event(), 47.61, -122.3) == pytest.approx(0.69, abs=0.01)
    degenerate = make_event([[[-122.3, 47.6], [-122.3, 47.6]]])
    assert distance_miles(degenerate, 47.61, -122.3) == pytest.approx(0.69, abs=0.01)


def test_distance_miles_self_intersecting_ring():
    bowtie = [[-122.31, 47.59], [-122.29, 47.61], [-122.29, 47.59], [-122.31, 47.61]]
    assert distance_miles(make_event([bowtie]), 47.6, -122.305) == 0


async def test_list_outages_reports_matches_past_the_limit(use_samples):
    use_samples("events-no-polygons.json")
    result = await call("list_outages", utility="scl", limit=2)
    data = result.structured_content
    assert data["matching_outages"] == data["source"]["total_outages"] == 515
    assert data["matching_people_affected"] == 16399
    people = [o["people_affected"] for o in data["outages"]]
    assert len(people) == 2
    raw = json.loads((SAMPLE_EVENTS_DIR / "events-no-polygons.json").read_text())
    assert people == sorted((e["numPeople"] for e in raw), reverse=True)[:2]


async def test_list_outages_filters_by_area(use_samples):
    use_samples()
    result = await call("list_outages", utility="pse", area=" redmond ")
    data = result.structured_content
    assert 0 < data["matching_outages"] < data["source"]["total_outages"]
    assert all(
        "redmond" in (o["city"] + o["neighborhood"]).lower() for o in data["outages"]
    )


@pytest.mark.parametrize(
    "estimate, has_passed",
    [
        (datetime.datetime(2026, 12, 21, 8, 0, tzinfo=app_module.TIMEZONE), True),
        (datetime.datetime(2026, 12, 21, 20, 0, tzinfo=app_module.TIMEZONE), False),
        ("To Be Determined", False),
        ("Unknown", False),
    ],
)
async def test_estimate_has_passed(use_samples, monkeypatch, estimate, has_passed):
    use_samples()
    now = datetime.datetime(2026, 12, 21, 17, 0, tzinfo=app_module.TIMEZONE)
    monkeypatch.setattr(mcp_server, "get_now", lambda: now)
    extended = await app_module.get_events_extended(app_module.UTILITIES["scl"])
    extended.events[0]["etrTime"] = estimate

    data = (await call("list_outages", utility="scl", limit=100)).structured_content
    outages = {o["id"]: o for o in data["outages"]}
    outage = outages[extended.events[0]["identifier"]]
    assert outage["estimate_has_passed"] is has_passed


async def test_summarize_outages_covers_both_utilities(use_samples):
    use_samples("events-snowstorm.json")
    data = (await call("summarize_outages")).structured_content
    totals = {u["source"]["utility"]: u["source"] for u in data["utilities"]}
    assert totals["scl"]["total_people_affected"] == 42011
    assert totals["pse"]["total_outages"] == 7
    assert data["unavailable"] == []
    areas = data["utilities"][0]["most_affected_areas"]
    people = [a["people_affected"] for a in areas]
    assert people == sorted(people, reverse=True)


async def test_check_location_inside_boundary(use_samples):
    use_samples("events-small-and-medium.json")
    raw = json.loads((SAMPLE_EVENTS_DIR / "events-small-and-medium.json").read_text())
    ring = raw[0]["polygons"]["rings"][0]
    lon, lat = ring[0]
    data = (
        await call("check_location", latitude=lat, longitude=lon)
    ).structured_content
    assert data["result"] == "inside_outage_area"
    assert data["outages"][0]["outage"]["id"] == raw[0]["identifier"]


async def test_check_location_is_not_certain_without_boundary(use_samples):
    """at the exact point of an outage, but its extent is unknown"""
    use_samples("events-no-polygons.json")
    raw = json.loads((SAMPLE_EVENTS_DIR / "events-no-polygons.json").read_text())
    data = (
        await call(
            "check_location",
            latitude=raw[0]["latitude"],
            longitude=raw[0]["longitude"],
        )
    ).structured_content
    assert data["result"] == "outages_nearby"
    assert data["outages"][0]["has_boundary"] is False


async def test_check_location_none_found(use_samples):
    use_samples()
    data = (
        await call("check_location", latitude=46.1, longitude=-120.1)
    ).structured_content
    assert data["result"] == "none_found"
    assert data["outages"] == []


async def test_one_feed_down(use_samples, monkeypatch):
    use_samples()
    original = mcp_server.get_events_extended

    async def pse_down(utility):
        if utility is app_module.UTILITIES["pse"]:
            raise httpx.ConnectError("down")
        return await original(utility)

    monkeypatch.setattr(mcp_server, "get_events_extended", pse_down)

    data = (await call("summarize_outages")).structured_content
    assert [u["source"]["utility"] for u in data["utilities"]] == ["scl"]
    assert data["unavailable"] == ["pse"]

    result = await call("list_outages", utility="pse")
    assert result.is_error
    assert "https://www.pse.com/en/outage/outage-map" in result.content[0].text


async def test_mcp_is_served_next_to_the_web_pages(use_samples):
    use_samples()
    async with app.test_app():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="https://scl.example.com"
        ) as client:
            response = await client.post(
                "/mcp",
                headers={"Accept": "application/json, text/event-stream"},
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            )
            assert response.status_code == 200
            assert {t["name"] for t in response.json()["result"]["tools"]} == {
                "summarize_outages",
                "list_outages",
                "check_location",
            }
            assert (await client.get("/")).status_code == 200
