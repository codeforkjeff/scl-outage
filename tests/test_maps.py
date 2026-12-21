import io
from pathlib import Path
import pytest
from PIL import Image

from scl_outage.maps import (
    check_network,
    fetch_tile,
    generate_map_from_rings,
    get_geojson_rings,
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

