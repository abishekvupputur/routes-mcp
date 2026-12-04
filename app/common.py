"""Shared helpers: HTTP client, time conversion, and Maps link builders."""

import os
from datetime import datetime, timezone
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx
from fastmcp.exceptions import ToolError

BERLIN = ZoneInfo("Europe/Berlin")

# One pooled client for all upstream APIs.
http = httpx.AsyncClient(timeout=30.0, follow_redirects=True)


def google_api_key() -> str:
    key = os.environ.get("ROUTES_API")
    if not key:
        raise ToolError("ROUTES_API (Google Maps API key) is not configured on the server")
    return key


def json_or_error(resp: httpx.Response, api_name: str) -> dict:
    """Parse a Google API response, raising the API's own error message on failure."""
    try:
        data = resp.json()
    except ValueError:
        data = {}
    if resp.status_code != 200:
        message = data.get("error", {}).get("message") if isinstance(data, dict) else None
        raise ToolError(message or f"{api_name} returned HTTP {resp.status_code}")
    return data


def parse_time(value: str, field: str, example: str) -> datetime:
    """Parse an ISO 8601 string; naive times are taken as Europe/Berlin."""
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        raise ToolError(f"Invalid {field}: '{value}'. Use ISO 8601, e.g. '{example}'")
    return dt if dt.tzinfo else dt.replace(tzinfo=BERLIN)


def to_datetime(value) -> datetime:
    """Accept a datetime, epoch milliseconds or an ISO 8601 string (as JS `new Date()` does)."""
    if isinstance(value, datetime):
        return value
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value / 1000, tz=timezone.utc)
    return parse_time(str(value), "timestamp", "2026-07-01T09:00:00+02:00")


def utc_iso(value) -> str:
    """Same shape as JS Date.toISOString(): 2026-07-01T07:00:00.000Z."""
    dt = to_datetime(value).astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def maps_point_url(lat: float, lng: float) -> str:
    return f"https://www.google.com/maps?q={lat},{lng}"


def maps_place_url(place_id: str | None) -> str | None:
    return f"https://www.google.com/maps/place/?q=place_id:{place_id}" if place_id else None


def enc(value) -> str:
    """encodeURIComponent equivalent."""
    return quote(str(value), safe="-_.!~*'()")
