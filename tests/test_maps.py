import io
import math
from pathlib import Path
import pytest
from PIL import Image

from scl_outage.maps import (
    FALLBACK_CIRCLE_DIAMETER_FEET,
    FALLBACK_CIRCLE_POINTS,
    FEET_PER_MILE,
    MILES_PER_DEG_LAT,
    TARGET_WIDTH_PX,
    TILE_SIZE,
    calculate_padding_miles,
    check_network,
    choose_zoom,
    fetch_tile,
    generate_map,
    generate_map_from_rings,
    get_geojson_rings,
    get_min_max,
    get_rings,
    pad_bbox,
)


@pytest.mark.asyncio
async def test_generate_map_from_rings_offline(tmp_path):
    out_path = tmp_path / "test_outage.png"
    rings = [
        [
            [-122.28173, 47.63446],
            [-122.28204, 47.63509],
            [-122.28116, 47.63711],
            [-122.28088, 47.63627],
            [-122.28173, 47.63446],
        ]
    ]
    result = await generate_map_from_rings(
        rings,
        out_path,
        use_osm=False,
        event={"title": "Test Event", "identifier": "12345"},
    )
    assert result == out_path
    assert out_path.exists()
    assert out_path.stat().st_size > 0


@pytest.mark.asyncio
async def test_generate_map_from_rings_empty(tmp_path):
    out_path = tmp_path / "empty.png"
    result = await generate_map_from_rings([], out_path)
    assert result is None
    assert not out_path.exists()


@pytest.mark.asyncio
async def test_get_geojson_rings_dict():
    geojson_data = {
        "features": [
            {
                "geometry": {
                    "type": "Polygon",
                    "coordinates": [
                        [
                            [-122.3, 47.6],
                            [-122.3, 47.7],
                            [-122.2, 47.7],
                            [-122.3, 47.6],
                        ]
                    ],
                }
            }
        ]
    }
    rings = await get_geojson_rings(geojson_data)
    assert len(rings) == 1
    assert len(rings[0]) == 4


@pytest.mark.asyncio
async def test_get_geojson_rings_file(tmp_path):
    geojson_path = tmp_path / "sample.geojson"
    geojson_path.write_text(
        '{"features": [{"geometry": {"type": "Polygon", "coordinates": [[[-122.3, 47.6], [-122.3, 47.7], [-122.2, 47.7], [-122.3, 47.6]]]}}]}'
    )
    rings = await get_geojson_rings(geojson_path)
    assert len(rings) == 1
    assert len(rings[0]) == 4


def test_pad_bbox():
    lat_min, lat_max, lon_min, lon_max = pad_bbox(47.6, 47.7, -122.4, -122.3, miles=0.5)
    assert lat_min < 47.6
    assert lat_max > 47.7
    assert lon_min < -122.4
    assert lon_max > -122.3


def _bbox_for_miles(
    height_miles: float, width_miles: float, ctr_lat: float = 47.6, ctr_lon: float = -122.3
) -> tuple[float, float, float, float]:
    half_lat = (height_miles / 2.0) / MILES_PER_DEG_LAT
    half_lon = (width_miles / 2.0) / (
        MILES_PER_DEG_LAT * math.cos(math.radians(ctr_lat))
    )
    return (
        ctr_lat - half_lat,
        ctr_lat + half_lat,
        ctr_lon - half_lon,
        ctr_lon + half_lon,
    )


@pytest.mark.parametrize(
    ("height_miles", "width_miles", "expected_padding"),
    [
        (0.0, 0.0, 1.0),
        (0.1, 0.1, 1.0),
        (0.1, 2.0, 1.0),
        (2.0, 0.25, 1.0),
        (0.8, 2.5, 0.95),
        (1.625, 1.625, 0.875),
        (4.0, 1.9, 0.85),
        (2.45, 4.0, 0.8),
        (3.0, 3.0, 0.75),
        (3.5, 5.0, 0.75),
    ],
)
def test_calculate_padding_miles(height_miles, width_miles, expected_padding):
    lat_min, lat_max, lon_min, lon_max = _bbox_for_miles(height_miles, width_miles)
    assert calculate_padding_miles(lat_min, lat_max, lon_min, lon_max) == pytest.approx(
        expected_padding
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("height_miles", "width_miles", "expected_padding"),
    [
        # generate_map_from_rings currently uses static 0.75 mi padding
        (0.1, 2.0, 0.75),
        (0.8, 1.5, 0.75),
        (1.625, 2.0, 0.75),
        (3.5, 4.0, 0.75),
    ],
)
async def test_generate_map_from_rings_dynamic_padding(
    tmp_path, monkeypatch, height_miles, width_miles, expected_padding
):
    import scl_outage.maps as maps_mod

    e_lat_min, e_lat_max, e_lon_min, e_lon_max = _bbox_for_miles(
        height_miles, width_miles
    )
    rings = [
        [
            [e_lon_min, e_lat_min],
            [e_lon_min, e_lat_max],
            [e_lon_max, e_lat_max],
            [e_lon_max, e_lat_min],
            [e_lon_min, e_lat_min],
        ]
    ]

    captured = {}

    def fake_mpl_render(r, lat_min, lat_max, lon_min, lon_max, event=None):
        captured["bbox"] = (lat_min, lat_max, lon_min, lon_max)
        return Image.new("RGB", (10, 10), (255, 255, 255))

    monkeypatch.setattr(maps_mod, "mpl_render", fake_mpl_render)

    out_path = tmp_path / "dynamic_pad.gif"
    result = await generate_map_from_rings(rings, out_path, use_osm=False)
    assert result == out_path

    expected_bbox = pad_bbox(
        e_lat_min, e_lat_max, e_lon_min, e_lon_max, expected_padding
    )
    assert captured["bbox"] == pytest.approx(expected_bbox)


def test_choose_zoom_meets_minimum_width():
    # City-wide Seattle outage span (~0.15 deg longitude):
    # z=13 is ~874px (< 1000), so it picks z=14 (~1748px)
    z_city = choose_zoom(0.15, target_width_px=1000)
    assert z_city == 14
    assert 0.15 / (360.0 / (2 ** (z_city - 1))) * TILE_SIZE < 1000
    assert 0.15 / (360.0 / (2**z_city)) * TILE_SIZE >= 1000

    # Single neighborhood outage span (~0.016 deg longitude):
    # z=16 is ~746px (< 1000), so it picks z=17 (~1491px)
    assert choose_zoom(0.016, target_width_px=1000) == 17

    # Default uses TARGET_WIDTH_PX
    assert choose_zoom(0.15) == choose_zoom(0.15, target_width_px=TARGET_WIDTH_PX)

    # Very small or degenerate span caps at max zoom 18
    assert choose_zoom(0.001, target_width_px=1000) == 18
    assert choose_zoom(0.0) == 18


@pytest.mark.asyncio
async def test_fetch_tile_cached(tmp_path, monkeypatch):
    import scl_outage.maps as maps_mod

    # Setup a mock tile in cache
    monkeypatch.setattr(maps_mod, "CACHE_DIR", str(tmp_path / "tile_cache"))
    cache_dir = tmp_path / "tile_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)

    # Create dummy PNG image bytes
    img = Image.new("RGBA", (256, 256), (255, 0, 0, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    tile_bytes = buf.getvalue()

    tile_filename = maps_mod.cache_filename((10, 100, 200))
    (cache_dir / tile_filename).write_bytes(tile_bytes)

    loaded_img = await maps_mod.fetch_tile(10, 100, 200)
    assert loaded_img is not None
    assert loaded_img.size == (256, 256)


def test_get_rings_fallback_circle_when_no_polygons_key():
    lat, lon = 47.6295, -122.30902
    event = {
        "id": 1,
        "identifier": "229058",
        "title": "Outage",
        "numPeople": 10,
        "cause": "Investigating",
        "latitude": lat,
        "longitude": lon,
        "city": "North Seattle",
        "state": "WA",
        "startTime": 1797820020000,
        "lastUpdatedTime": 1797865456000,
    }

    rings = get_rings([event])
    assert len(rings) == 1
    ring = rings[0]
    assert len(ring) == FALLBACK_CIRCLE_POINTS + 1
    assert ring[0] == ring[-1]

    lat_min, lat_max, lon_min, lon_max = get_min_max(rings)
    assert (lat_min + lat_max) / 2 == pytest.approx(lat)
    assert (lon_min + lon_max) / 2 == pytest.approx(lon)

    ns_feet = (lat_max - lat_min) * MILES_PER_DEG_LAT * FEET_PER_MILE
    ew_feet = (
        (lon_max - lon_min)
        * MILES_PER_DEG_LAT
        * math.cos(math.radians(lat))
        * FEET_PER_MILE
    )
    assert ns_feet == pytest.approx(FALLBACK_CIRCLE_DIAMETER_FEET, rel=1e-3)
    assert ew_feet == pytest.approx(FALLBACK_CIRCLE_DIAMETER_FEET, rel=1e-3)

    # Every vertex should be ~50 feet from the event coordinate
    expected_radius_ft = FALLBACK_CIRCLE_DIAMETER_FEET / 2.0
    cos_lat = math.cos(math.radians(lat))
    for pt_lon, pt_lat in ring:
        dy_ft = (pt_lat - lat) * MILES_PER_DEG_LAT * FEET_PER_MILE
        dx_ft = (pt_lon - lon) * MILES_PER_DEG_LAT * cos_lat * FEET_PER_MILE
        assert math.hypot(dx_ft, dy_ft) == pytest.approx(expected_radius_ft, rel=1e-3)


def test_get_rings_preserves_existing_polygons_and_handles_missing_coords():
    existing_ring = [[-122.3, 47.6], [-122.3, 47.7], [-122.2, 47.7], [-122.3, 47.6]]
    with_polygons = {
        "latitude": 47.65,
        "longitude": -122.25,
        "polygons": {"rings": [existing_ring]},
    }
    assert get_rings([with_polygons]) == [existing_ring]

    # When polygons key is explicitly present but empty/None, do not synthesize a circle
    assert get_rings([{"latitude": 47.65, "longitude": -122.25, "polygons": None}]) == []
    assert (
        get_rings([{"latitude": 47.65, "longitude": -122.25, "polygons": {"rings": []}}])
        == []
    )

    # Missing polygons and missing coordinates returns empty rings
    assert get_rings([{"identifier": "1"}]) == []


@pytest.mark.asyncio
async def test_generate_map_from_event_without_polygons_offline(tmp_path):
    out_path = tmp_path / "fallback_circle.gif"
    event = {
        "identifier": "229058",
        "title": "Outage",
        "numPeople": 10,
        "latitude": 47.6295,
        "longitude": -122.30902,
        "city": "North Seattle",
        "state": "WA",
    }
    result = await generate_map([event], out_path, None, use_osm=False)
    assert result == out_path
    assert out_path.exists()
    assert out_path.stat().st_size > 0

