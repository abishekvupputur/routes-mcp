"""MVG/MVV (Munich public transport, unofficial API, no key):
search_mvg_stop, get_mvg_departures, get_mvg_route, get_mvg_messages, get_mvg_lines.
"""

import re
from typing import Annotated, Literal

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic import Field

from .common import BERLIN, enc, http, parse_time, to_datetime, utc_iso

MVG_BASE = "https://www.mvg.de/api/bgw-pt/v3"
ALL_TRANSPORT_TYPES = "UBAHN,SBAHN,TRAM,BUS,BAHN"


async def _mvg_get(path: str, params: dict | None = None):
    resp = await http.get(MVG_BASE + path, params=params)
    if resp.status_code != 200:
        raise ToolError(f"MVG API error: HTTP {resp.status_code}")
    return resp.json()


def _stop_url(global_id: str) -> str:
    return ("https://efa.mvv-muenchen.de/ng/XSLT_DM_REQUEST?language=en&type_dm=stopID"
            f"&name_dm={enc(global_id)}&mode=direct")


def _hhmm(value) -> str:
    return to_datetime(value).astimezone(BERLIN).strftime("%H:%M")


def register(mcp: FastMCP) -> None:
    @mcp.tool(description=(
        "Search for an MVG/MVV public transport stop by name and return its globalId.\n"
        "\n"
        "IMPORTANT: Always use MVG tools (search_mvg_stop → get_mvg_departures / get_mvg_route)"
        " for any public transport query within Munich or the MVV region."
        " Do NOT use compute_route with TRANSIT mode for Munich — it lacks real-time delays,"
        " SEV (rail replacement) flags, and MVV-specific occupancy data.\n"
        "\n"
        "OUTPUT: list of matching stops, each with name, globalId, place, transport types"
        " (UBAHN / SBAHN / TRAM / BUS / BAHN), and tariff zone.\n"
        "\n"
        "USE THIS FIRST: call this to resolve a stop name to a globalId, then pass that"
        " globalId to get_mvg_departures or get_mvg_route.\n"
        "\n"
        "EXAMPLES:\n"
        "  'What is the globalId for Marienplatz?'\n"
        "  'Find the U-Bahn stop Sendlinger Tor'\n"
        "  'Look up Ostbahnhof Munich'\n"
        "\n"
        "Always share each result's mvv_url with the user as a clickable link.\n"
        "\n"
        "After finding a stop, always call get_mvg_messages to check for active disruptions"
        " on the lines serving that stop and inform the user of any issues."
    ))
    async def search_mvg_stop(
        query: Annotated[str, Field(description=(
            "Stop name to search for. Partial names work.\n"
            "Examples: 'Marienplatz', 'Hauptbahnhof', 'Ostbahnhof', 'Goetheplatz'"))],
    ) -> dict:
        data = await _mvg_get("/locations", {"query": query})
        return {
            "query": query,
            "results": [{
                "name": s.get("name"),
                "globalId": s.get("globalId"),
                "place": s.get("place"),
                "transport_types": s.get("transportTypes"),
                "tariff_zones": s.get("tariffZones"),
                "mvv_url": _stop_url(s.get("globalId", "")),
            } for s in data if s.get("type") == "STATION"],
        }

    @mcp.tool(description=(
        "Get the live departure board for an MVG/MVV stop, including real-time delays,"
        " cancellations, platform changes, SEV (rail replacement bus) flags, and occupancy.\n"
        "\n"
        "IMPORTANT: Always use MVG tools for public transport within Munich or the MVV region."
        " This tool provides live data that compute_route (TRANSIT) cannot.\n"
        "\n"
        "OUTPUT: ordered list of upcoming departures with line label, destination, planned time,"
        " realtime time, delay in minutes, cancelled flag, SEV flag, platform, occupancy"
        " (LOW / MEDIUM / HIGH), and any disruption messages.\n"
        "\n"
        "WORKFLOW: search_mvg_stop(name) → get globalId → get_mvg_departures(globalId)\n"
        "\n"
        "EXAMPLES:\n"
        "  'When is the next U6 from Garching Forschungszentrum?'\n"
        "  'Are there delays at Marienplatz right now?'\n"
        "  'Show S-Bahn departures from Hauptbahnhof'\n"
        "  'Is the tram running on time at Stachus?'\n"
        "\n"
        "Always share the mvv_url with the user as a clickable link."
    ))
    async def get_mvg_departures(
        globalId: Annotated[str, Field(description=(
            "Stop globalId from search_mvg_stop. Format: 'de:NNNNN:NNNN'.\n"
            "Example: 'de:09162:2' (Marienplatz), 'de:09162:6' (Hauptbahnhof U/Tram)"))],
        limit: Annotated[int | None, Field(description="Max departures to return. Default: 10. Range: 1–40.")] = None,
        transportTypes: Annotated[list[Literal["UBAHN", "SBAHN", "TRAM", "BUS", "BAHN"]] | None, Field(description=(
            "Filter to specific transport types. Omit to return all types.\n"
            "Examples: ['UBAHN'] for U-Bahn only, ['SBAHN', 'BAHN'] for rail lines."))] = None,
    ) -> dict:
        data = await _mvg_get("/departures", {
            "globalId": globalId,
            "limit": limit or 10,
            "transportTypes": ",".join(transportTypes) if transportTypes else ALL_TRANSPORT_TYPES,
        })
        return {
            "globalId": globalId,
            "mvv_url": _stop_url(globalId),
            "departures": [{
                "line": d.get("label"),
                "destination": d.get("destination"),
                "transport_type": d.get("transportType"),
                "planned_time": _hhmm(d["plannedDepartureTime"]),
                "realtime_time": _hhmm(d["realtimeDepartureTime"]) if d.get("realtime") else None,
                "delay_minutes": d.get("delayInMinutes"),
                "realtime": d.get("realtime"),
                "cancelled": d.get("cancelled"),
                "sev": d.get("sev"),
                "platform": d.get("platform"),
                "platform_changed": d.get("platformChanged") or False,
                "occupancy": d.get("occupancy") or "UNKNOWN",
                "messages": (d.get("messages") or []) + (d.get("infos") or []),
            } for d in data],
        }

    @mcp.tool(description=(
        "Plan a public transport route between two MVG/MVV stops using their globalIds."
        " Returns multiple route options with per-leg line info, real-time delays,"
        " transfer walking distances, tight connection warnings, and SEV flags.\n"
        "\n"
        "IMPORTANT: Always use MVG tools for public transport within Munich or the MVV region."
        " This tool provides real MVV routing with live delay propagation and SEV detection."
        " A leg with sev: true runs as a replacement bus even if transport_type shows UBAHN.\n"
        "\n"
        "OUTPUT: multiple route options, each with ordered legs. Each leg includes line label,"
        " transport type, from/to stop names, planned departure ISO timestamp, delay in minutes,"
        " platform, change_status (TIGHT = connection may be missed), walking distance and"
        " duration to next boarding point, and any disruption messages.\n"
        "\n"
        "CURRENT LOCATION: If the user does not explicitly state a starting stop, check"
        " whether a location tool is available (e.g. on mobile). If so, call it first to get"
        " the user's current coordinates, then call search_mvg_stop with the nearest stop name"
        " before routing.\n"
        "\n"
        "WORKFLOW: search_mvg_stop(origin) + search_mvg_stop(destination) → get both globalIds"
        " → get_mvg_route(originGlobalId, destinationGlobalId)\n"
        "\n"
        "EXAMPLES:\n"
        "  'How do I get from Marienplatz to Goetheplatz?'\n"
        "  'Route from Ostbahnhof to Garching Forschungszentrum tomorrow at 9am'\n"
        "  'Best way from Hauptbahnhof to Munich Airport, arrive by 10:00'\n"
        "  'Best way from Hauptbahnhof to Munich Airport by public transport'\n"
        "\n"
        "Always share the mvv_url with the user as a clickable link.\n"
        "\n"
        "FIRST/LAST MILE: provide userOrigin and/or userDestination"
        " to receive google_maps_to_start (walking from user's actual location to the first MVG stop)"
        " and google_maps_from_end (walking from the last MVG stop to the user's actual destination)."
        " Always share these as clickable links when present in the response."
    ))
    async def get_mvg_route(
        originGlobalId: Annotated[str, Field(description=(
            "GlobalId of the origin stop. Get this from search_mvg_stop.\n"
            "Example: 'de:09162:2' for Marienplatz"))],
        destinationGlobalId: Annotated[str, Field(description=(
            "GlobalId of the destination stop. Get this from search_mvg_stop.\n"
            "Example: 'de:09162:40' for Goetheplatz"))],
        departureTime: Annotated[str | None, Field(description=(
            "Plan routes departing at or after this time. ISO 8601 with timezone.\n"
            "Examples: '2026-07-01T09:00:00+02:00', '2026-07-01T07:00:00Z'.\n"
            "Omit for routes departing now. Cannot be used together with arrivalTime."))] = None,
        arrivalTime: Annotated[str | None, Field(description=(
            "Plan routes that arrive by this time ('arrive by' planning). ISO 8601 with timezone.\n"
            "Examples: '2026-07-01T10:00:00+02:00', '2026-07-01T08:00:00Z'.\n"
            "Cannot be used together with departureTime — departureTime takes precedence."))] = None,
        limit: Annotated[int | None, Field(description="Number of route options to return. Default: 3. Range: 1–5.")] = None,
        userOrigin: Annotated[str | None, Field(description=(
            "User's actual starting point (address, landmark, or 'lat,lng')."
            " Generates Google Maps walking directions to the first MVG stop."))] = None,
        userDestination: Annotated[str | None, Field(description=(
            "User's actual end destination (address, landmark, or 'lat,lng')."
            " Generates Google Maps walking directions from the last MVG stop."))] = None,
    ) -> dict:
        limit = limit or 3
        params = {
            "originStationGlobalId": originGlobalId,
            "destinationStationGlobalId": destinationGlobalId,
            "limit": limit,
        }
        if departureTime:
            params["routingDateTime"] = utc_iso(parse_time(departureTime, "departureTime", "2026-07-01T09:00:00+02:00"))
        elif arrivalTime:
            params["routingDateTime"] = utc_iso(parse_time(arrivalTime, "arrivalTime", "2026-07-01T09:00:00+02:00"))
            params["routingDateTimeIsArrival"] = "true"

        data = (await _mvg_get("/routes", params))[:limit]  # API ignores 'limit' — enforce here

        def leg(part: dict) -> dict:
            line = part.get("line") or {}
            frm = part.get("from") or {}
            to = part.get("to") or {}
            return {
                "line": line.get("label"),
                "transport_type": line.get("transportType"),
                "line_destination": line.get("destination"),
                "sev": line.get("sev", False),
                "from": frm.get("name"),
                "to": to.get("name"),
                "departure": frm.get("plannedDeparture"),
                "departure_delay_minutes": frm.get("departureDelayInMinutes") or 0,
                "arrival_delay_minutes": to.get("arrivalDelayInMinutes") or 0,
                "platform": frm.get("platform"),
                "platform_changed": frm.get("platformChanged") or False,
                "change_status": part.get("changeStatus"),
                "walking_distance_meters": round(part["interchangePathDistance"]) if part.get("interchangePathDistance") else 0,
                "walking_duration_minutes": part.get("interchangePathDurationInMinutes") or 0,
                "realtime": part.get("realTime") or False,
                "messages": (part.get("messages") or []) + (part.get("infos") or []),
            }

        result = {
            "origin_id": originGlobalId,
            "destination_id": destinationGlobalId,
            "mvv_url": "https://efa.mvv-muenchen.de/ng/XSLT_TRIP_REQUEST2?language=en"
                       f"&type_origin=stopID&name_origin={enc(originGlobalId)}"
                       f"&type_destination=stopID&name_destination={enc(destinationGlobalId)}",
            "routes": [{
                "total_distance_meters": round(route.get("distance") or 0),
                "legs": [leg(p) for p in route.get("parts") or []],
            } for route in data],
        }

        # Google Maps walking links for the first and last mile.
        parts = (data[0].get("parts") or []) if data else []
        if parts:
            first_stop, last_stop = parts[0].get("from"), parts[-1].get("to")
            if first_stop and userOrigin:
                result["google_maps_to_start"] = (
                    "https://www.google.com/maps/dir/?api=1"
                    f"&origin={enc(userOrigin)}&destination={first_stop.get('latitude')},{first_stop.get('longitude')}"
                    "&travelmode=walking")
            if last_stop and userDestination:
                result["google_maps_from_end"] = (
                    "https://www.google.com/maps/dir/?api=1"
                    f"&origin={last_stop.get('latitude')},{last_stop.get('longitude')}&destination={enc(userDestination)}"
                    "&travelmode=walking")
        return result

    @mcp.tool(description=(
        "Get active service disruptions and planned works across the MVG/MVV network.\n"
        "\n"
        "IMPORTANT: Always use MVG tools for Munich/MVV public transport."
        " Call this proactively whenever planning a route or showing departures —"
        " warn the user of any active disruptions on the relevant lines.\n"
        "\n"
        "OUTPUT: list of messages with title, plain-text description, type (INCIDENT = live"
        " disruption / PLANNED = scheduled works), valid_from/valid_to timestamps (ISO 8601),"
        " affected lines (label + transport type), and affected stop globalIds.\n"
        "\n"
        "FILTERS: all optional — omit to get all active messages network-wide.\n"
        "\n"
        "EXAMPLES:\n"
        "  'Are there any disruptions on the U-Bahn right now?'\n"
        "  'Is the S1 running normally today?'\n"
        "  'Any planned works on the tram network this week?'\n"
        "  'Check for disruptions before I travel'"
    ))
    async def get_mvg_messages(
        type: Annotated[Literal["INCIDENT", "PLANNED"] | None, Field(description=(
            "Filter by message type. INCIDENT = live disruption, PLANNED = scheduled works."))] = None,
        transportType: Annotated[Literal["UBAHN", "SBAHN", "TRAM", "BUS"] | None, Field(description=(
            "Filter to a specific transport mode."))] = None,
        lines: Annotated[str | None, Field(description="Filter to a specific line label. Examples: 'U6', 'S1', '16', '100'")] = None,
    ) -> dict:
        data = await _mvg_get("/messages")
        # The API ignores filter params — filter here.
        if type:
            data = [m for m in data if m.get("type") == type]
        if transportType:
            data = [m for m in data if any(l.get("transportType") == transportType for l in m.get("lines") or [])]
        if lines:
            data = [m for m in data if any(l.get("label") == lines for l in m.get("lines") or [])]

        def unique_lines(msg: dict) -> list[dict]:
            seen, out = set(), []
            for l in msg.get("lines") or []:
                if l.get("label") not in seen:
                    seen.add(l.get("label"))
                    out.append({"label": l.get("label"), "transport_type": l.get("transportType")})
            return out

        return {
            "count": len(data),
            "messages": [{
                "title": m.get("title"),
                "description": re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", m.get("description") or "")).strip(),
                "type": m.get("type"),
                "provider": m.get("provider"),
                "valid_from": utc_iso(m["validFrom"]) if m.get("validFrom") else None,
                "valid_to": utc_iso(m["validTo"]) if m.get("validTo") else None,
                "lines": unique_lines(m),
                "affected_stops": m.get("stationGlobalIds") or [],
                "links": [l.get("url") if isinstance(l, dict) else l for l in m.get("links") or [] if l],
            } for m in data],
        }

    @mcp.tool(description=(
        "List all MVG/MVV lines, optionally filtered by transport type.\n"
        "\n"
        "OUTPUT: all lines with label, transport type (UBAHN/SBAHN/TRAM/BUS), network operator,"
        " and SEV flag (true = currently running as rail replacement bus).\n"
        "\n"
        "USE FOR: discovering which lines exist, checking if a line runs as SEV,"
        " or getting valid line labels to pass to get_mvg_messages.\n"
        "\n"
        "EXAMPLES:\n"
        "  'Which U-Bahn lines are there in Munich?'\n"
        "  'List all tram lines'\n"
        "  'Are any lines currently running as SEV replacement buses?'"
    ))
    async def get_mvg_lines(
        transportType: Annotated[Literal["UBAHN", "SBAHN", "TRAM", "BUS"] | None, Field(description=(
            "Filter to a specific transport mode. Omit to return all lines."))] = None,
    ) -> dict:
        data = await _mvg_get("/lines")
        if transportType:
            data = [l for l in data if l.get("transportType") == transportType]
        return {
            "count": len(data),
            "lines": [{
                "label": l.get("label"),
                "transport_type": l.get("transportType"),
                "network": l.get("network"),
                "sev": l.get("sev") or False,
            } for l in data],
        }
