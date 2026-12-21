import copy
import importlib
import json
from pathlib import Path
from unittest.mock import AsyncMock

from scl_outage.app import ExtendedEvents, app, get_neighborhood_for_event
from scl_outage.maps import has_polygons, map_filename

app_module = importlib.import_module("scl_outage.app")
SAMPLE_EVENTS_DIR = Path(__file__).parent.parent / "sample_events"


def test_get_neighborhood_for_event():
    events = json.loads(
        (SAMPLE_EVENTS_DIR / "events-weird-regions.json").read_text(encoding="utf-8")
    )
    # midpoint algorithm places this event in SLU, but it's really
    # in Capitol Hill with a weird straggler region in Queen Area.
    event = [e for e in events if e["identifier"] == "225710"][0]
    hood = get_neighborhood_for_event(event)
    assert hood == "Stevens (Capitol Hill)"


def test_map_filename():
    events = json.loads(
        (SAMPLE_EVENTS_DIR / "events-multiple-areas.json").read_text(encoding="utf-8")
    )
    single_name = map_filename([events[0]])
    assert single_name.startswith("region_")
    assert single_name.endswith(".gif")
    assert len(single_name) == len("region_") + 32 + 1 + 32 + len(".gif")

    # Order of input events should not affect the filename
    assert map_filename(events) == map_filename(list(reversed(events)))

    # Many events still produce the same fixed-length hashed filename
    many_events = []
    for i in range(50):
        ev = copy.deepcopy(events[0])
        ev["identifier"] = str(200000 + i)
        many_events.append(ev)

    many_name = map_filename(many_events)
    assert many_name.startswith("region_")
    assert many_name.endswith(".gif")
    assert len(many_name) == len(single_name)


async def test_index_all_outages_map_link(monkeypatch):
    events = json.loads(
        (SAMPLE_EVENTS_DIR / "events-multiple-areas.json").read_text(encoding="utf-8")
    )
    for e in events:
        for time_field in ("startTime", "lastUpdatedTime", "etrTime"):
            val = e.get(time_field)
            e[time_field] = (
                app_module.timestamp_to_datetime(val)
                if isinstance(val, (int, float, str)) and val
                else "Unknown"
            )
        e["neighborhood"] = "Test Neighborhood"
        e["status"] = e.get("status", "Unknown")

    extended = ExtendedEvents(
        events=events,
        events_timestamp=1790620683.0,
        total_outage_count=len(events),
        total_people_affected=sum(e["numPeople"] for e in events),
    )
    monkeypatch.setattr(
        app_module, "get_events_extended", AsyncMock(return_value=extended)
    )

    client = app.test_client()
    response = await client.get("/")
    assert response.status_code == 200
    body = await response.get_data(as_text=True)
    assert 'href="events_map/all?ts=' in body
    assert 'src="events_map/all?ts=' in body
    assert "Show Map of All Outages" in body


async def test_index_omits_all_outages_map_link_when_no_events(monkeypatch):
    extended = ExtendedEvents(
        events=[],
        events_timestamp=1790620683.0,
        total_outage_count=0,
        total_people_affected=0,
    )
    monkeypatch.setattr(
        app_module, "get_events_extended", AsyncMock(return_value=extended)
    )

    client = app.test_client()
    response = await client.get("/")
    assert response.status_code == 200
    body = await response.get_data(as_text=True)
    assert "events_map/all" not in body


async def test_events_map_all_returns_gif_and_caches(monkeypatch, tmp_path):
    events = json.loads(
        (SAMPLE_EVENTS_DIR / "events-multiple-areas.json").read_text(encoding="utf-8")
    )
    extended = ExtendedEvents(
        events=events,
        events_timestamp=1790620683.0,
        total_outage_count=len(events),
        total_people_affected=sum(e["numPeople"] for e in events),
    )
    monkeypatch.setattr(
        app_module, "get_events_extended", AsyncMock(return_value=extended)
    )
    monkeypatch.chdir(tmp_path)

    # content doesn't actually matter
    fake_gif = b"STUFF"
    calls = []

    async def fake_generate_map(
        evts, output_path, zoom_override, padding_miles, use_osm
    ):
        calls.append(evts)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(fake_gif)
        return output_path

    monkeypatch.setattr(app_module, "generate_map", fake_generate_map)

    client = app.test_client()
    response = await client.get("/events_map/all")
    assert response.status_code == 200
    assert response.mimetype == "image/gif"
    assert await response.get_data() == fake_gif
    assert len(calls) == 1
    assert len(calls[0]) == len(events)

    # Second call should serve the cached file without regenerating
    response2 = await client.get("/events_map/all")
    assert response2.status_code == 200
    assert await response2.get_data() == fake_gif
    assert len(calls) == 1


async def test_events_map_all_returns_404_when_no_events(monkeypatch):
    extended = ExtendedEvents(
        events=[],
        events_timestamp=1790620683.0,
        total_outage_count=0,
        total_people_affected=0,
    )
    monkeypatch.setattr(
        app_module, "get_events_extended", AsyncMock(return_value=extended)
    )

    client = app.test_client()
    response = await client.get("/events_map/all")
    assert response.status_code == 404


def _prepare_events(events):
    for e in events:
        for time_field in ("startTime", "lastUpdatedTime", "etrTime"):
            val = e.get(time_field)
            e[time_field] = (
                app_module.timestamp_to_datetime(val)
                if isinstance(val, (int, float, str)) and val
                else "Unknown"
            )
        e["neighborhood"] = "Test Neighborhood"
        e["status"] = e.get("status", "Unknown")
    return events


def test_has_polygons():
    with_poly = json.loads(
        (SAMPLE_EVENTS_DIR / "events-multiple-areas.json").read_text(encoding="utf-8")
    )[0]
    without_poly = json.loads(
        (SAMPLE_EVENTS_DIR / "events-no-polygons.json").read_text(encoding="utf-8")
    )[0]

    assert has_polygons(with_poly) is True
    assert has_polygons(without_poly) is False
    assert has_polygons({**without_poly, "polygons": None}) is False
    assert has_polygons({**without_poly, "polygons": {}}) is False
    assert has_polygons({**without_poly, "polygons": {"rings": []}}) is False
    assert has_polygons({**without_poly, "polygons": {"rings": [[]]}}) is False


async def test_index_disables_map_links_when_no_polygons(monkeypatch):
    events = _prepare_events(
        json.loads(
            (SAMPLE_EVENTS_DIR / "events-no-polygons.json").read_text(encoding="utf-8")
        )[:5]
    )
    extended = ExtendedEvents(
        events=events,
        events_timestamp=1797888734.0,
        total_outage_count=len(events),
        total_people_affected=sum(e["numPeople"] for e in events),
    )
    monkeypatch.setattr(
        app_module, "get_events_extended", AsyncMock(return_value=extended)
    )

    client = app.test_client()
    response = await client.get("/")
    assert response.status_code == 200
    body = await response.get_data(as_text=True)

    assert 'href="events_map/' not in body
    assert 'src="events_map/' not in body
    assert 'id="map-row-' not in body
    assert 'class="map-link all-map-link is-disabled"' in body
    assert "Show Map of All Outages" in body
    for e in events:
        assert f'id="map-link-{e["identifier"]}"' in body
    assert body.count('aria-disabled="true"') == len(events) + 1


async def test_index_mixed_polygon_and_no_polygon_events(monkeypatch):
    with_poly = json.loads(
        (SAMPLE_EVENTS_DIR / "events-multiple-areas.json").read_text(encoding="utf-8")
    )[0]
    without_poly = json.loads(
        (SAMPLE_EVENTS_DIR / "events-no-polygons.json").read_text(encoding="utf-8")
    )[0]
    empty_rings = copy.deepcopy(without_poly)
    empty_rings["identifier"] = "999999"
    empty_rings["polygons"] = {"rings": []}

    events = _prepare_events([with_poly, without_poly, empty_rings])
    extended = ExtendedEvents(
        events=events,
        events_timestamp=1797888734.0,
        total_outage_count=len(events),
        total_people_affected=sum(e["numPeople"] for e in events),
    )
    monkeypatch.setattr(
        app_module, "get_events_extended", AsyncMock(return_value=extended)
    )

    client = app.test_client()
    response = await client.get("/")
    assert response.status_code == 200
    body = await response.get_data(as_text=True)

    # All-outages map link is enabled since at least one event has polygons
    assert 'href="events_map/all?ts=' in body

    # Event with polygons has enabled Show Map link and map row
    assert f'href="events_map/{with_poly["identifier"]}?ts=' in body
    assert f'id="map-row-{with_poly["identifier"]}"' in body

    # Events without polygons have disabled Show Map links and no map rows
    for e in (without_poly, empty_rings):
        assert f'href="events_map/{e["identifier"]}' not in body
        assert f'id="map-row-{e["identifier"]}"' not in body
        assert f'id="map-link-{e["identifier"]}"' in body
    assert body.count('aria-disabled="true"') == 2
