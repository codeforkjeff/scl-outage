import copy
import datetime
from html.parser import HTMLParser
import importlib
import json
from pathlib import Path
import re
from unittest.mock import AsyncMock

import httpx
import pytest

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
    assert 'class="missing-polygons-notice"' not in body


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
    assert 'class="missing-polygons-notice"' not in body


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

    async def fake_generate_map(events, output_path):
        calls.append(events)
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
    without_poly_or_coords = {
        k: v for k, v in without_poly.items() if k not in ("latitude", "longitude")
    }

    assert has_polygons(with_poly) is True
    # Missing "polygons" key falls back to a small circle around lat/lon
    assert has_polygons(without_poly) is True
    assert has_polygons(without_poly_or_coords) is False
    assert has_polygons({**without_poly, "polygons": None}) is False
    assert has_polygons({**without_poly, "polygons": {}}) is False
    assert has_polygons({**without_poly, "polygons": {"rings": []}}) is False
    assert has_polygons({**without_poly, "polygons": {"rings": [[]]}}) is False


async def test_index_shows_missing_region_notice_and_fallback_maps_when_no_polygons_key(
    monkeypatch,
):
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

    assert 'class="missing-polygons-notice"' in body
    assert 'href="events_map/all?ts=' in body
    assert 'src="events_map/all?ts=' in body
    assert "Show Map of All Outages" in body
    for e in events:
        assert f'href="events_map/{e["identifier"]}?ts=' in body
        assert f'id="map-row-{e["identifier"]}"' in body
    assert 'aria-disabled="true"' not in body


async def test_index_disables_map_links_when_no_rings(monkeypatch):
    raw_events = json.loads(
        (SAMPLE_EVENTS_DIR / "events-no-polygons.json").read_text(encoding="utf-8")
    )[:5]
    for e in raw_events:
        e["polygons"] = {"rings": []}
    events = _prepare_events(raw_events)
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

    assert 'class="missing-polygons-notice"' not in body
    assert 'href="events_map/' not in body
    assert 'src="events_map/' not in body
    assert 'id="map-row-' not in body
    assert "Show Map of All Outages" not in body
    for e in events:
        assert f'id="map-link-{e["identifier"]}"' in body
    assert body.count('aria-disabled="true"') == len(events)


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

    # Notice is displayed because without_poly is missing the polygons key
    assert 'class="missing-polygons-notice"' in body

    # All-outages map link is enabled since events have rings
    assert 'href="events_map/all?ts=' in body

    # Events with polygons or fallback circles have enabled Show Map links and map rows
    for e in (with_poly, without_poly):
        assert f'href="events_map/{e["identifier"]}?ts=' in body
        assert f'id="map-row-{e["identifier"]}"' in body

    # Event with explicit empty rings has disabled Show Map link and no map row
    assert f'href="events_map/{empty_rings["identifier"]}' not in body
    assert f'id="map-row-{empty_rings["identifier"]}"' not in body
    assert f'id="map-link-{empty_rings["identifier"]}"' in body
    assert body.count('aria-disabled="true"') == 1


def test_parse_pse_events():
    raw = (SAMPLE_EVENTS_DIR / "pse-events.json").read_text(encoding="utf-8")
    events = {e["identifier"]: e for e in app_module.parse_pse_events(raw)}

    print(events)
    mercer = events["INC1135527702"]
    assert mercer["city"] == "Mercer Island"
    assert mercer["numPeople"] == 784
    assert mercer["title"] == "Outage"
    assert mercer["etrTime"] == "To Be Determined"
    assert isinstance(mercer["startTime"], int)
    # rings are [lon, lat], like SCL events
    lon, lat = mercer["polygons"]["rings"][0][0]
    assert -123 < lon < -122 and 47 < lat < 48

    assert events["INC1135518185"]["title"] == "Planned Outage"


def test_parse_pse_datetime_picks_year_closest_to_now(monkeypatch):
    def at(*args):
        return datetime.datetime(*args, tzinfo=app_module.TIMEZONE)

    def parsed(s):
        return app_module.timestamp_to_datetime(app_module.parse_pse_datetime(s))

    monkeypatch.setattr(app_module, "get_now", lambda: at(2027, 1, 1, 0, 30))
    assert parsed("12/31 11:00 PM") == at(2026, 12, 31, 23, 0)

    monkeypatch.setattr(app_module, "get_now", lambda: at(2026, 12, 31, 22, 0))
    assert parsed("01/01 02:00 AM") == at(2027, 1, 1, 2, 0)
    assert parsed("12/20 07:01 PM") == at(2026, 12, 20, 19, 1)

    assert app_module.parse_pse_datetime("To Be Determined") is None


async def test_pse_index(monkeypatch):
    monkeypatch.setenv("PSE_EVENTS_PATH", str(SAMPLE_EVENTS_DIR / "pse-events.json"))

    client = app.test_client()
    response = await client.get("/pse/")
    assert response.status_code == 200
    body = await response.get_data(as_text=True)

    assert "<h1>Puget Sound Energy Outages</h1>" in body
    assert 'id="row-INC1135527702"' in body
    assert "To Be Determined" in body
    assert 'href="events_map/INC1135527702?ts=' in body

    response = await client.get("/pse/?area=mercer")
    body = await response.get_data(as_text=True)
    assert 'id="row-INC1135527702"' in body
    assert 'id="row-INC1135527768"' not in body  # Bellevue
    assert 'href="events_map/all?ts=' in body and "&area=mercer" in body


async def test_index_escapes_html(monkeypatch):
    script = "<script>alert(1)</script>"
    events = _prepare_events(
        json.loads(
            (SAMPLE_EVENTS_DIR / "events-multiple-areas.json").read_text(
                encoding="utf-8"
            )
        )[:1]
    )
    events[0]["neighborhood"] = script
    extended = ExtendedEvents(
        events=events,
        events_timestamp=1797888734.0,
        total_outage_count=1,
        total_people_affected=1,
    )
    monkeypatch.setattr(
        app_module, "get_events_extended", AsyncMock(return_value=extended)
    )

    client = app.test_client()
    # from the feed, and from the area filter
    for query in ({}, {"area": f'">{script}'}):
        response = await client.get("/", query_string=query)
        body = await response.get_data(as_text=True)
        assert script not in body
        assert "&lt;script&gt;" in body


def test_pretty_elapsed_and_sortable():
    now = datetime.datetime(2026, 12, 23, 18, 0, 0, tzinfo=app_module.TIMEZONE)

    assert app_module.pretty_elapsed(None, now) == "-"
    assert app_module.pretty_elapsed("Unknown", now) == "-"
    assert app_module.pretty_elapsed("To Be Determined", now) == "-"
    assert app_module.elapsed_sortable("Unknown", now) == ""

    future = now + datetime.timedelta(minutes=5)
    assert app_module.pretty_elapsed(future, now) == "-"
    assert app_module.elapsed_sortable(future, now) == ""

    assert app_module.pretty_elapsed(now, now) == "<1m"
    assert app_module.elapsed_sortable(now, now) == "0000000000"

    t_30s = now - datetime.timedelta(seconds=30)
    assert app_module.pretty_elapsed(t_30s, now) == "<1m"
    assert app_module.elapsed_sortable(t_30s, now) == "0000000030"

    t_1m = now - datetime.timedelta(minutes=1)
    assert app_module.pretty_elapsed(t_1m, now) == "1m"
    assert app_module.elapsed_sortable(t_1m, now) == "0000000060"

    t_45m = now - datetime.timedelta(minutes=45)
    assert app_module.pretty_elapsed(t_45m, now) == "45m"

    t_1h = now - datetime.timedelta(hours=1)
    assert app_module.pretty_elapsed(t_1h, now) == "1h"

    t_2h15m = now - datetime.timedelta(hours=2, minutes=15)
    assert app_module.pretty_elapsed(t_2h15m, now) == "2h 15m"
    assert app_module.elapsed_sortable(t_2h15m, now) == "0000008100"

    t_1d = now - datetime.timedelta(days=1)
    assert app_module.pretty_elapsed(t_1d, now) == "1d"

    t_1d20m = now - datetime.timedelta(days=1, minutes=20)
    assert app_module.pretty_elapsed(t_1d20m, now) == "1d 20m"

    t_2d3h45m = now - datetime.timedelta(days=2, hours=3, minutes=45)
    assert app_module.pretty_elapsed(t_2d3h45m, now) == "2d 3h 45m"

    # Lexicographical sort values preserve ascending elapsed duration order
    sort_vals = [
        app_module.elapsed_sortable(t, now)
        for t in ("Unknown", t_30s, t_1m, t_2h15m, t_2d3h45m)
    ]
    assert sort_vals == sorted(sort_vals)


async def test_index_columns_remove_title_and_add_duration(monkeypatch):
    now = datetime.datetime(2026, 12, 23, 18, 0, 0, tzinfo=app_module.TIMEZONE)
    monkeypatch.setattr(app_module, "get_now", lambda: now)

    raw_events = json.loads(
        (SAMPLE_EVENTS_DIR / "events-multiple-areas.json").read_text(encoding="utf-8")
    )[:3]
    events = _prepare_events(raw_events)
    events[0]["startTime"] = now - datetime.timedelta(hours=2, minutes=15)
    events[1]["startTime"] = now - datetime.timedelta(seconds=30)
    events[2]["startTime"] = "Unknown"

    extended = ExtendedEvents(
        events=events,
        events_timestamp=now.timestamp(),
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

    # Title column removed from headers, cells, CSS, and sort controls
    assert "col-title" not in body
    assert 'data-label="Title"' not in body
    assert "Title (Ascending)" not in body
    assert "Title (Descending)" not in body

    # Default sort column updated to Affected (index 1)
    assert "let currentSortCol = 1;" in body
    assert '<option value="1-desc" selected>Affected (Descending)</option>' in body
    assert 'class="col-affected sortable is-sorted" data-col-index="1"' in body

    # Duration column present right after Start in headers and sort controls
    assert '<option value="4-asc">Start (Ascending)</option>' in body
    assert '<option value="5-asc">Duration (Ascending)</option>' in body
    assert '<option value="5-desc">Duration (Descending)</option>' in body
    start_th = body.index('class="col-start sortable" data-col-index="4"')
    duration_th = body.index('class="col-duration sortable" data-col-index="5"')
    etr_th = body.index('class="col-etr sortable" data-col-index="6"')
    assert start_th < duration_th < etr_th

    # Duration cells render formatted elapsed time and sortable values right after Start
    assert (
        '<td class="col-duration" data-label="Duration" data-sort-value="0000008100">2h 15m</td>'
        in body
    )
    assert (
        '<td class="col-duration" data-label="Duration" data-sort-value="0000000030">&lt;1m</td>'
        in body
    )
    assert (
        '<td class="col-duration" data-label="Duration" data-sort-value="">-</td>'
        in body
    )


async def test_index_reorganized_header_and_summary(monkeypatch):
    events = _prepare_events(
        json.loads(
            (SAMPLE_EVENTS_DIR / "events-multiple-areas.json").read_text(
                encoding="utf-8"
            )
        )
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

    client = app.test_client()
    response = await client.get("/")
    assert response.status_code == 200
    body = await response.get_data(as_text=True)

    # Header identity and simple last-checked text (header-meta removed)
    assert "<h1>Seattle City Light Outages</h1>" in body
    assert 'class="header-meta"' not in body
    assert 'class="last-checked"' in body

    # Summary grid has only the two full-width stat cards (no freshness card)
    assert 'aria-label="Outage summary"' in body
    assert "stat-card--freshness" not in body
    assert body.count('class="stat-card ') == 2
    assert f">{extended.total_outage_count:,}</span>" in body
    assert f">{extended.total_people_affected:,}</span>" in body

    # Action toolbar has search form and map button with label span
    assert 'role="search"' in body
    assert 'class="map-link-label">Show Map of All Outages</span>' in body
    assert "onkeydown=\"handleMapKeydown(this, 'all', event)\"" in body

    # On PSE page, last-checked text is under the heading, active PSE tab has no subtext, and inactive SCL tab shows region
    pse_response = await client.get("/pse/")
    assert pse_response.status_code == 200
    pse_body = await pse_response.get_data(as_text=True)
    assert 'class="header-meta"' not in pse_body
    assert 'class="last-checked"' in pse_body
    assert "utility-tab-checked" not in pse_body


async def test_index_header_states_zero_and_filtered_empty(monkeypatch):
    # Zero total outages disables the area filter and shows ok summary state
    zero_extended = ExtendedEvents(
        events=[],
        events_timestamp=1790620683.0,
        total_outage_count=0,
        total_people_affected=0,
    )
    monkeypatch.setattr(
        app_module, "get_events_extended", AsyncMock(return_value=zero_extended)
    )

    client = app.test_client()
    response = await client.get("/")
    assert response.status_code == 200
    body = await response.get_data(as_text=True)

    assert "stat-card--ok" in body
    assert 'placeholder="No active outages to filter"' in body
    assert "No active outages reported" in body
    assert 'class="filter-chip"' not in body

    # Filtered empty state when total_outage_count > 0 keeps filter enabled and offers reset
    events = _prepare_events(
        json.loads(
            (SAMPLE_EVENTS_DIR / "events-multiple-areas.json").read_text(
                encoding="utf-8"
            )
        )[:2]
    )
    non_empty = ExtendedEvents(
        events=events,
        events_timestamp=1790620683.0,
        total_outage_count=len(events),
        total_people_affected=sum(e["numPeople"] for e in events),
    )
    monkeypatch.setattr(
        app_module, "get_events_extended", AsyncMock(return_value=non_empty)
    )

    response = await client.get("/?area=Nowhereville")
    assert response.status_code == 200
    body = await response.get_data(as_text=True)

    assert 'class="filter-chip"' in body
    assert "0 events matching &ldquo;Nowhereville&rdquo;" in body
    assert "No outages matching &ldquo;Nowhereville&rdquo;" in body
    assert "Show all outages" in body
    assert 'placeholder="No active outages to filter"' not in body


async def test_index_header_layout_structure_and_used_css(monkeypatch):
    events = _prepare_events(
        json.loads(
            (SAMPLE_EVENTS_DIR / "events-multiple-areas.json").read_text(
                encoding="utf-8"
            )
        )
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

    client = app.test_client()
    response = await client.get("/?area=Test")
    assert response.status_code == 200
    body = await response.get_data(as_text=True)

    class HeaderStructureParser(HTMLParser):
        VOID_TAGS = {"meta", "link", "input", "img", "br", "hr", "path"}

        def __init__(self):
            super().__init__()
            self.stack = []
            self.errors = []
            self.header_children = []
            self.header_depth = 0

        def handle_starttag(self, tag, attrs):
            attr_map = dict(attrs)
            if tag == "header":
                self.header_depth = 1
            elif self.header_depth == 1:
                self.header_children.append((tag, attr_map.get("class", "")))

            if tag not in self.VOID_TAGS:
                self.stack.append(tag)
                if self.header_depth >= 1 and tag != "header":
                    self.header_depth += 1

        def handle_endtag(self, tag):
            if tag in self.VOID_TAGS:
                return
            if not self.stack or self.stack[-1] != tag:
                self.errors.append((tag, list(self.stack)))
            else:
                self.stack.pop()
            if self.header_depth >= 1:
                self.header_depth -= 1

    parser = HeaderStructureParser()
    parser.feed(body)
    assert parser.errors == []
    assert parser.stack == []
    assert parser.header_children == [
        ("div", "header-top"),
        ("section", "summary-grid"),
        ("div", "action-toolbar"),
    ]

    # Header uses desktop two-column grid with full-width toolbar and single-column stack on smaller screens
    assert "grid-template-columns: minmax(0, 1fr) auto;" in body
    assert "grid-column: 1 / -1;" in body
    assert "@media (max-width: 960px)" in body

    # Unused utility-switcher and brand-block rules are removed
    assert "utility-switcher" not in body
    assert "utility-tab" not in body
    assert "brand-block" not in body

    # Every CSS class defined in index.jinja's <style> is referenced in the template HTML or JS
    template_src = (
        Path(__file__).parent.parent / "scl_outage" / "templates" / "index.jinja"
    ).read_text(encoding="utf-8")
    style_match = re.search(r"<style>(.*?)</style>", template_src, re.S)
    assert style_match is not None
    style_css = style_match.group(1)
    non_style = template_src.replace(style_css, "")
    css_classes = sorted(set(re.findall(r"\.([a-zA-Z_-][a-zA-Z0-9_-]*)", style_css)))
    unused_classes = [c for c in css_classes if c not in non_style]
    assert unused_classes == []


@pytest.mark.parametrize("path", ["/", "/pse/", "/events_map/all"])
async def test_route_returns_403_on_http_status_error_403(monkeypatch, path):
    request = httpx.Request("GET", "https://example.com")
    error = httpx.HTTPStatusError(
        "403 Forbidden",
        request=request,
        response=httpx.Response(403, request=request),
    )
    monkeypatch.setattr(app_module, "get_events_extended", AsyncMock(side_effect=error))

    client = app.test_client()
    response = await client.get(path)
    assert response.status_code == 403
    body = await response.get_data(as_text=True)
    assert "There was a problem retrieving outage data. Try again later." in body


async def test_route_returns_500_on_non_403_http_status_error(monkeypatch):
    request = httpx.Request("GET", "https://example.com")
    error = httpx.HTTPStatusError(
        "502 Bad Gateway",
        request=request,
        response=httpx.Response(502, request=request),
    )
    monkeypatch.setattr(app_module, "get_events_extended", AsyncMock(side_effect=error))

    client = app.test_client()
    response = await client.get("/")
    assert response.status_code == 500
