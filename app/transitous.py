"""Transitous (MOTIS 2) — provider-neutral public transport routing, no key.
https://transitous.org/  /  https://github.com/motis-project/motis

Wide-area layer for journeys that leave the MVV region, cross borders, or have
no dedicated local connector. Does NOT replace the MVG tools — those carry SEV
flags, occupancy, and MVV-specific disruption text that Transitous doesn't expose.

NO API KEY. The public endpoint is volunteer-hosted and has no auth — the
User-Agent, attribution, caching and rate discipline below stand in for a key.
NON-COMMERCIAL ONLY: if this ever becomes commercial, self-host MOTIS instead:
https://transitous.org/doc/#running-a-transitous-instance-locally

REAL-TIME DISCIPLINE: every leg/stopTime carries a `realTime` boolean.
  - realTime true  → times are live; compute delay vs scheduled, label "LIVE".
  - realTime false → schedule only; label "SCHEDULED" and DO NOT imply zero delay.
`cancelled`/`tripCancelled` must always be surfaced, never silently dropped.
"""

import json
import os
import time
from datetime import datetime
from typing import Annotated
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic import Field

from .common import BERLIN, http

TRANSITOUS_BASE = "https://api.transitous.org/api"
TRANSITOUS_ALLOWED_HOST = "api.transitous.org"
# Transitous asks every client for a contact address (e-mail or URL).
TRANSITOUS_USER_AGENT = f"RoutesMCP/1.0 (+{os.environ.get('TRANSITOUS_CONTACT') or os.environ.get('PUBLIC_URL', '')})"
TRANSITOUS_ATTRIBUTION = ("Data: Transitous (https://transitous.org/sources/) & OpenStreetMap contributors"
                          " (https://www.openstreetmap.org/copyright)")

# Forbidden per Transitous's usage policy — staging/internal infra, never call these.
TRANSITOUS_FORBIDDEN_HOSTS = ["staging.api.transitous.org", "motis-project.org", "motis-project.de", "spline.de"]

GEOCODE_CACHE_TTL = 6 * 3600
_geocode_cache: dict[str, tuple[float, dict]] = {}


def _guard_url(url: str) -> None:
    host = (urlparse(url).hostname or "").lower()
    if host != TRANSITOUS_ALLOWED_HOST:
        forbidden = any(host == h or host.endswith("." + h) for h in TRANSITOUS_FORBIDDEN_HOSTS)
        reason = "explicitly forbidden — staging/internal infra" if forbidden else "only api.transitous.org is permitted"
        raise ToolError(f"Transitous guard: refusing to call host '{host}' ({reason})")


def _param(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        return ",".join(map(str, value))
    return str(value)


async def _fetch(path: str, params: dict | None = None):
    url = TRANSITOUS_BASE + path
    _guard_url(url)
    clean = {k: _param(v) for k, v in (params or {}).items() if v is not None and v != ""}
    resp = await http.get(url, params=clean, headers={"User-Agent": TRANSITOUS_USER_AGENT, "Accept": "application/json"})
    if resp.status_code != 200:
        raise ToolError(f"Transitous API HTTP {resp.status_code} on {path} — {resp.text[:300]}")
    return resp.json()


def _delay_minutes(actual: str | None, scheduled: str | None) -> int | None:
    if not actual or not scheduled:
        return None
    delta = datetime.fromisoformat(actual) - datetime.fromisoformat(scheduled)
    return round(delta.total_seconds() / 60)


def _local_time(iso_utc: str | None, tz: str | None) -> str | None:
    """Upstream times are UTC; show them in the stop's own timezone with its offset."""
    if not iso_utc:
        return None
    try:
        dt = datetime.fromisoformat(iso_utc)
    except ValueError:
        return iso_utc
    try:
        zone = ZoneInfo(tz) if tz else BERLIN
    except ZoneInfoNotFoundError:
        zone = BERLIN
    return dt.astimezone(zone).isoformat(timespec="seconds").replace("+00:00", "Z")


def _line_label(leg: dict) -> str | None:
    # routeShortName is sometimes an internal index; displayName is the public label.
    if leg.get("displayName"):
        return leg["displayName"]
    if leg.get("category") and leg.get("tripShortName"):
        return f"{leg['category']} {leg['tripShortName']}"
    return leg.get("routeShortName") or leg.get("tripShortName")


def _map_leg(leg: dict) -> dict:
    real_time = bool(leg.get("realTime"))
    frm, to = leg.get("from") or {}, leg.get("to") or {}
    mapped = {
        "mode": leg.get("mode"),
        "line": _line_label(leg),
        "headsign": leg.get("headsign"),
        "from": frm.get("name"),
        "to": to.get("name"),
        "duration_minutes": round(leg["duration"] / 60) if leg.get("duration") else None,
        "trip_cancelled": bool(leg.get("cancelled")),
        "status": "LIVE" if real_time else "SCHEDULED",
        "departure": _local_time(leg.get("startTime") if real_time else leg.get("scheduledStartTime"), frm.get("tz")),
        "arrival": _local_time(leg.get("endTime") if real_time else leg.get("scheduledEndTime"), to.get("tz")),
    }
    if real_time:
        mapped["departure_delay_minutes"] = _delay_minutes(leg.get("startTime"), leg.get("scheduledStartTime"))
        mapped["arrival_delay_minutes"] = _delay_minutes(leg.get("endTime"), leg.get("scheduledEndTime"))
    cancelled_stops = [s.get("name") for s in leg.get("intermediateStops") or [] if s.get("cancelled")]
    if cancelled_stops:
        mapped["cancelled_stops"] = cancelled_stops
    return mapped


def _map_itinerary(itin: dict) -> dict:
    legs = itin.get("legs") or []
    first_tz = (legs[0].get("from") or {}).get("tz") if legs else None
    last_tz = (legs[-1].get("to") or {}).get("tz") if legs else None
    return {
        "itinerary_id": itin.get("id"),
        "departure": _local_time(itin.get("startTime"), first_tz),
        "arrival": _local_time(itin.get("endTime"), last_tz),
        "duration_minutes": round(itin["duration"] / 60) if itin.get("duration") else None,
        "transfers": itin.get("transfers"),
        "legs": [_map_leg(l) for l in legs],
    }


def _prefer_station_nodes(results: list[dict]) -> list[dict]:
    """Text search sometimes ranks a platform sub-node ("...:100:11:11") above the
    station itself ("...:100"), which adds a phantom transfer walk to routing. Among
    STOP results at ~the same coordinates, put the shortest ID (the parent station) first."""
    used = [False] * len(results)
    for i, r in enumerate(results):
        if used[i] or r["type"] != "STOP":
            continue
        cluster = [i] + [
            j for j in range(i + 1, len(results))
            if not used[j] and results[j]["type"] == "STOP"
            and abs(r["latitude"] - results[j]["latitude"]) < 0.002
            and abs(r["longitude"] - results[j]["longitude"]) < 0.002
        ]
        if len(cluster) > 1:
            members = sorted((results[k] for k in cluster), key=lambda m: str(m["id"]).count(":"))
            for k, member in zip(cluster, members):
                results[k] = member
                used[k] = True
    return results


def register(mcp: FastMCP) -> None:
    @mcp.tool(description=(
        "Autocomplete/geocode a place, address, or stop name via Transitous (MOTIS),"
        " provider-neutral across Europe. Returns place IDs to pass to"
        " transitous_plan_journey or transitous_departures.\n"
        "USE FOR: journeys leaving the MVV region or crossing borders. For Munich/MVV"
        " stops prefer search_mvg_stop.\n"
        "When a station has multiple nodes (platform groups etc.), the station-level"
        " reference point is sorted first over deeper sub-nodes."
    ))
    async def transitous_search_place(
        text: Annotated[str, Field(description="Free-text place/address/stop name, partial ok")],
        numResults: Annotated[int | None, Field(description="Max suggestions. Default: 10")] = None,
    ) -> dict:
        # Geocode results are near-static and this is a volunteer-hosted API — cache 6h.
        key = json.dumps([text, numResults])
        hit = _geocode_cache.get(key)
        if hit and hit[0] > time.monotonic():
            return hit[1]

        data = await _fetch("/v1/geocode", {"text": text, "numResults": numResults})
        results = _prefer_station_nodes([{
            "name": m.get("name"), "id": m.get("id"), "type": m.get("type"),
            "latitude": m.get("lat"), "longitude": m.get("lon"), "modes": m.get("modes") or [],
        } for m in data])
        result = {"query": text, "results": results, "attribution": TRANSITOUS_ATTRIBUTION}
        _geocode_cache[key] = (time.monotonic() + GEOCODE_CACHE_TTL, result)
        return result

    @mcp.tool(description=(
        "Plan a public transport journey between two places via Transitous (MOTIS),"
        " provider-neutral across Europe (not just Germany).\n"
        "\n"
        "USE FOR: journeys leaving the MVV region, crossing national borders, or in"
        " areas with no dedicated connector. For journeys within Munich/MVV, prefer"
        " get_mvg_route — it carries SEV (rail replacement) flags, occupancy, and"
        " MVV-specific disruption text that Transitous does not expose.\n"
        "\n"
        "REAL-TIME: each leg has a status of LIVE (real-time observed, delay computed)"
        " or SCHEDULED (no real-time coverage for this service — timetable only, not"
        " confirmed on-time). Rural/minor services are commonly SCHEDULED-only."
        " trip_cancelled must be checked before presenting a leg as valid."
        " All times are in each stop's own local timezone (with UTC offset), not UTC.\n"
        "\n"
        "WORKFLOW: transitous_search_place(origin) + transitous_search_place(destination)"
        " → get place IDs → transitous_plan_journey(origin, destination)"
    ))
    async def transitous_plan_journey(
        origin: Annotated[str, Field(description="Place ID from transitous_search_place, or 'lat,lng'")],
        destination: Annotated[str, Field(description="Place ID from transitous_search_place, or 'lat,lng'")],
        departureTime: Annotated[str | None, Field(description="ISO 8601. Omit for now. Takes precedence over arrivalTime.")] = None,
        arrivalTime: Annotated[str | None, Field(description="ISO 8601 'arrive by'. Ignored if departureTime is set.")] = None,
        maxTransfers: Annotated[int | None, Field(description="Max transfers. 0 = direct connections only.")] = None,
        transitModes: Annotated[list[str] | None, Field(description=(
            "Filter transit modes, e.g. ['RAIL','BUS']. Omit for all."
            " NOTE: RAIL/TRANSIT are macro-modes, not exact matches — RAIL expands to"
            " HIGHSPEED_RAIL,LONG_DISTANCE,NIGHT_RAIL,REGIONAL_RAIL,SUBURBAN,SUBWAY,"
            " so filtering by RAIL will still return SUBURBAN (S-Bahn) results by design."
            " For exact-only matching, list the specific modes instead of the macro"
            " (e.g. ['HIGHSPEED_RAIL','LONG_DISTANCE'] to exclude SUBURBAN)."
            " Full enum: TRAM, SUBWAY, FERRY, AIRPLANE, BUS, COACH, RAIL, HIGHSPEED_RAIL, LONG_DISTANCE,"
            " NIGHT_RAIL, REGIONAL_RAIL, SUBURBAN, FUNICULAR, AERIAL_LIFT."))] = None,
        numItineraries: Annotated[int | None, Field(description="Max itineraries to compute")] = None,
    ) -> dict:
        params = {
            "fromPlace": origin,
            "toPlace": destination,
            "maxTransfers": maxTransfers,
            "transitModes": transitModes,
            "numItineraries": numItineraries,
        }
        if departureTime:
            params.update(time=departureTime, arriveBy=False)
        elif arrivalTime:
            params.update(time=arrivalTime, arriveBy=True)

        data = await _fetch("/v6/plan", params)
        return {
            "from": (data.get("from") or {}).get("name", origin),
            "to": (data.get("to") or {}).get("name", destination),
            "itineraries": [_map_itinerary(i) for i in data.get("itineraries") or []],
            "direct": [_map_itinerary(i) for i in data.get("direct") or []],
            "attribution": TRANSITOUS_ATTRIBUTION,
        }

    @mcp.tool(description=(
        "Departure/arrival board for a stop via Transitous (MOTIS), provider-neutral."
        " REAL-TIME: each entry has status LIVE or SCHEDULED — see transitous_plan_journey"
        " for what that means. Checks 'cancelled' and 'trip_cancelled' before presenting"
        " an entry as valid."
    ))
    async def transitous_departures(
        stopId: Annotated[str, Field(description="Stop ID from transitous_search_place")],
        n: Annotated[int | None, Field(description="Minimum number of events to return")] = None,
        arriveBy: Annotated[bool | None, Field(description="true = arrivals, false (default) = departures")] = None,
        mode: Annotated[list[str] | None, Field(description=(
            "Filter by transport mode, e.g. ['RAIL','BUS']. NOTE: RAIL/TRANSIT are macro-modes that include"
            " SUBURBAN/SUBWAY by design — see transitous_plan_journey's transitModes note for exact-match alternatives."))] = None,
    ) -> dict:
        data = await _fetch("/v6/stoptimes", {"stopId": stopId, "n": n, "arriveBy": arriveBy, "mode": mode})
        stop_tz = (data.get("place") or {}).get("tz")

        def entry(st: dict) -> dict:
            place = st.get("place") or {}
            real_time = bool(st.get("realTime"))
            scheduled = place.get("scheduledDeparture") or place.get("scheduledArrival")
            t = (place.get("departure") or place.get("arrival")) if real_time else scheduled
            out = {
                "mode": st.get("mode"),
                "line": _line_label(st),
                "headsign": st.get("headsign"),
                "status": "LIVE" if real_time else "SCHEDULED",
                "time": _local_time(t, place.get("tz") or stop_tz),
                "platform": place.get("track") if real_time else place.get("scheduledTrack"),
                "cancelled": bool(st.get("cancelled")),
                "trip_cancelled": bool(st.get("tripCancelled")),
            }
            if real_time:
                out["delay_minutes"] = _delay_minutes(t, scheduled)
            return out

        return {
            "place": (data.get("place") or {}).get("name"),
            "entries": [entry(st) for st in data.get("stopTimes") or []],
            "attribution": TRANSITOUS_ATTRIBUTION,
        }

    @mcp.tool(description=(
        "Re-evaluate a previously returned Transitous itinerary against current"
        " schedule/real-time data. Get itineraryId from transitous_plan_journey's output."
    ))
    async def transitous_refresh(
        itineraryId: Annotated[str, Field(description="itinerary_id from transitous_plan_journey")],
    ) -> dict:
        mapped = _map_itinerary(await _fetch("/v6/refresh-itinerary", {"itineraryId": itineraryId}))
        mapped["attribution"] = TRANSITOUS_ATTRIBUTION
        return mapped

    @mcp.tool(description="Diagnostics only — which upstream Transitous data feeds have completed at least one update cycle.")
    async def transitous_health() -> dict:
        data = await _fetch("/v1/health")
        data["attribution"] = TRANSITOUS_ATTRIBUTION
        return data
