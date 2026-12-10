"""Vercel entrypoint: Vercel's Python runtime serves the top-level ASGI `app`."""

import logging

from garmin_coach_mcp.http_app import app  # noqa: F401

logging.basicConfig(level=logging.INFO)
