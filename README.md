
# Seattle City Light and Puget Sound Energy Outages

See it here: https://scl.codefork.com

And here, for PSE: https://scl.codefork.com/pse/

This is an unofficial, very low bandwidth version of the official outage pages for [Seattle City Light](https://www.seattle.gov/city-light/outages) and [Puget Sound Energy](https://www.pse.com/en/outage/outage-map).

I made this so I can view outage information quickly on my phone, which has
bad reception when my home internet is down. The Seattle City Light page makes
over 300 requests and fetches over 5 MB (compressed) of assets. This app renders
a simple text list of outages that's under 100 KB (compressed) even during storms,
and static map images that average ~500 KB.

# How to Run

```sh
docker build . -t scl_outage
docker run -d --restart always -p 127.0.0.1:9000:8000 -v scl_outage_maps:/opt/scl_outage/maps -v scl_outage_tile_cache:/opt/scl_outage/tile_cache scl_outage
```

Load http://localhost:9000

# Local Development

```sh
DEV=1 uv run uvicorn --reload scl_outage:app

# use a sample events file instead of loading live data from SCL.
# files in sample_events are actual responses from the their API
DEV=1 EVENTS_PATH=sample_events/events-multiple-areas.json uv run uvicorn --reload scl_outage:app
DEV=1 PSE_EVENTS_PATH=sample_events/pse-events.json uv run uvicorn --reload scl_outage:app

# run tests
uv run --dev pytest
```

# Neighborhood Data Sources

There are GeoJSON files committed into this repo containing neighborhood information for Seattle
and the surrounding cities that Seattle City Light services. Some of these have been created
from source data in a different format. To recreate the GeoJSON files:

```sh
uv run python3 -m scl_outage.neighborhoods.tool load
```

To generate a single map image showing which neighborhoods we have coverage for:

```sh
uv run python3 -m scl_outage.neighborhoods.tool coverage
```

# Known Issues

Sometimes the region data for an outage seems corrupt. For example,
the first outage in `sample_events/events-weird-regions.json` is clearly
in Rainier Valley but the region data includes a tiny speck in Capitol Hill.
So the map ends up being huge.

Sometimes there is no region data at all for events. This happened on 12/21/26
after a snowstorm. See the `sample_events/events-no-polygons.json` file.
When this is the case, the map buttons are disabled.
