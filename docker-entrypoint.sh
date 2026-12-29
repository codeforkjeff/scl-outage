#!/usr/bin/env bash

uv run uvicorn --host 0.0.0.0 --port 8000 --limit-max-requests 1000 scl_outage:app
