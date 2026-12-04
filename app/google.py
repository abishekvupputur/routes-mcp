"""Google Maps Platform tools: compute_route, search_places, search_nearby, get_weather."""

from typing import Annotated, Literal

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic import Field

from .common import enc, google_api_key, http, json_or_error, maps_place_url, maps_point_url, parse_time

ROUTES_ENDPOINT = "https://routes.googleapis.com/directions/v2:computeRoutes"
PLACES_TEXT_SEARCH_ENDPOINT = "https://places.googleapis.com/v1/places:searchText"
PLACES_NEARBY_SEARCH_ENDPOINT = "https://places.googleapis.com/v1/places:searchNearby"
WEATHER_ENDPOINT = "https://weather.googleapis.com/v1/currentConditions:lookup"

# Only request the fields we use; the field mask decides the billing tier.
ROUTES_FIELD_MASK = ",".join([
    "routes.distanceMeters",
    "routes.duration",
    "routes.legs.distanceMeters",
    "routes.legs.duration",
    "routes.legs.steps.navigationInstruction",
    "routes.legs.steps.distanceMeters",
])
PLACES_FIELD_MASK = ",".join([
    "places.id",
    "places.displayName",
    "places.formattedAddress",
    "places.location",
    "places.rating",
    "places.userRatingCount",
    "places.types",
    "places.businessStatus",
    "places.nationalPhoneNumber",
    "places.websiteUri",
])
# Nearby search omits phone/website.
NEARBY_FIELD_MASK = ",".join(PLACES_FIELD_MASK.split(",")[:8])

TRAVEL_MODE_URL = {"DRIVE": "driving", "WALK": "walking", "BICYCLE": "bicycling", "TRANSIT": "transit", "TWO_WHEELER": "driving"}


def format_place(p: dict) -> dict:
    return {
        "name": (p.get("displayName") or {}).get("text"),
        "address": p.get("formattedAddress"),
        "location": p.get("location"),
        "rating": p.get("rating"),
        "total_ratings": p.get("userRatingCount"),
        "types": p.get("types") or [],
        "status": p.get("businessStatus"),
        "phone": p.get("nationalPhoneNumber"),
        "website": p.get("websiteUri"),
        "place_id": p.get("id"),
        "maps_url": maps_place_url(p.get("id")),
    }


async def fetch_weather(latitude: float, longitude: float, units: str | None) -> dict:
    params = {"key": google_api_key(), "location.latitude": latitude, "location.longitude": longitude}
    if units == "IMPERIAL":
        params["unitsSystem"] = "IMPERIAL"
    data = json_or_error(await http.get(WEATHER_ENDPOINT, params=params), "Weather API")
    data["maps_url"] = maps_point_url(latitude, longitude)
    return data


def register(mcp: FastMCP) -> None:
    @mcp.tool(description=(
        "Compute a route between two locations and return navigation details.\n"
        "\n"
        "OUTPUT: distance (meters + km), duration (seconds as '1234s'), and an ordered"
        " list of turn-by-turn step instructions with per-step distance.\n"
        "\n"
        "TRAVEL MODES:\n"
        "  DRIVE      — car, default, uses live traffic\n"
        "  WALK       — pedestrian paths and sidewalks\n"
        "  BICYCLE    — bike lanes and cycleways\n"
        "  TRANSIT    — public transport (bus, metro, train)\n"
        "  TWO_WHEELER — motorcycle/scooter\n"
        "\n"
        "EXAMPLES:\n"
        "  'How long does it take to drive from Munich to Vienna?'\n"
        "  'Walking directions from the Louvre to the Eiffel Tower'\n"
        "  'Cycling route from Amsterdam Centraal to Vondelpark'\n"
        "\n"
        "NOTE: origin and destination can be any address, landmark, or city name."
        " No geocoding step needed — the API resolves them directly.\n"
        "\n"
        "CURRENT LOCATION: If the user does not explicitly state a starting point, check"
        " whether a location tool is available (e.g. on mobile). If so, call it to get the"
        " user's current coordinates and use those as the origin before calling this tool.\n"
        "\n"
        "Always share the maps_url with the user as a clickable link."
    ))
    async def compute_route(
        origin: Annotated[str, Field(description=(
            "Start location. Accepts full addresses, landmarks, or city names.\n"
            "Examples: 'Berlin Hauptbahnhof', 'Eiffel Tower, Paris', '1 Infinite Loop, Cupertino, CA'"))],
        destination: Annotated[str, Field(description=(
            "End location. Same format as origin.\n"
            "Examples: 'Vienna Airport', 'Colosseum, Rome', 'Tokyo Station'"))],
        travelMode: Annotated[Literal["DRIVE", "WALK", "BICYCLE", "TRANSIT", "TWO_WHEELER"] | None, Field(description=(
            "Mode of transport. Default: TRANSIT.\n"
            "Use DRIVE for car routes, WALK for pedestrian routes."))] = None,
        departureTime: Annotated[str | None, Field(description=(
            "Depart at this time. ISO 8601 with timezone.\n"
            "Examples: '2026-07-01T09:00:00+02:00', '2026-07-01T07:00:00Z'.\n"
            "For DRIVE: uses predicted traffic at that time.\n"
            "For TRANSIT: routes based on schedule. Cannot combine with arrivalTime."))] = None,
        arrivalTime: Annotated[str | None, Field(description=(
            "Arrive by this time. ISO 8601 with timezone. TRANSIT only.\n"
            "Examples: '2026-07-01T10:00:00+02:00'.\n"
            "Cannot combine with departureTime — departureTime takes precedence."))] = None,
    ) -> dict:
        mode = travelMode or "TRANSIT"
        payload = {"origin": {"address": origin}, "destination": {"address": destination}, "travelMode": mode}
        if departureTime:
            payload["departureTime"] = parse_time(departureTime, "departureTime", "2026-07-01T09:00:00+02:00").isoformat()
        elif arrivalTime:
            if mode != "TRANSIT":
                raise ToolError("arrivalTime is only supported for travelMode TRANSIT")
            payload["arrivalTime"] = parse_time(arrivalTime, "arrivalTime", "2026-07-01T10:00:00+02:00").isoformat()

        resp = await http.post(ROUTES_ENDPOINT, json=payload, headers={
            "X-Goog-Api-Key": google_api_key(),
            "X-Goog-FieldMask": ROUTES_FIELD_MASK,
        })
        data = json_or_error(resp, "Routes API")
        if not data.get("routes"):
            raise ToolError(f"No routes found between '{origin}' and '{destination}'")

        route = data["routes"][0]
        # Flatten navigation steps from all legs into one ordered list.
        steps = [
            {"instruction": step["navigationInstruction"].get("instructions"), "distance_meters": step.get("distanceMeters", 0)}
            for leg in route.get("legs", [])
            for step in leg.get("steps", [])
            if step.get("navigationInstruction")
        ]
        meters = route.get("distanceMeters")
        return {
            "origin": origin,
            "destination": destination,
            "travel_mode": mode,
            "distance_meters": meters,
            "distance_km": round(meters / 100) / 10 if meters else None,
            "duration": route.get("duration"),
            "steps": steps,
            "maps_url": "https://www.google.com/maps/dir/?api=1"
                        f"&origin={enc(origin)}&destination={enc(destination)}"
                        f"&travelmode={TRAVEL_MODE_URL.get(mode, 'driving')}",
        }

    @mcp.tool(description=(
        "Search for places using a natural language text query.\n"
        "\n"
        "OUTPUT: list of places, each with name, formatted address, lat/lng coordinates,"
        " rating (0–5), total review count, place types, business status (OPERATIONAL / CLOSED_PERMANENTLY),"
        " phone number, and website URL.\n"
        "\n"
        "USE THIS WHEN: you have a descriptive query that includes both what and where"
        " (e.g. 'pizza in Naples', 'pharmacies near Central Park').\n"
        "USE search_nearby INSTEAD WHEN: you have exact coordinates and want type-filtered results.\n"
        "\n"
        "EXAMPLES:\n"
        "  'Find coffee shops near the Eiffel Tower'\n"
        "  'Best sushi restaurants in Berlin open right now'\n"
        "  'Emergency hospitals in Tokyo'\n"
        "  'Cheap hotels near Barcelona airport'\n"
        "\n"
        "TIP: The coordinates in the response can be passed directly to get_weather or search_nearby.\n"
        "\n"
        "Always share the maps_search_url and each place's maps_url with the user as clickable links."
    ))
    async def search_places(
        query: Annotated[str, Field(description=(
            "Natural language search query. Include both what you want and where.\n"
            "Examples: 'coffee shops near Eiffel Tower', 'hospitals in Tokyo', 'vegan restaurants Berlin Mitte'"))],
        maxResults: Annotated[int | None, Field(description=(
            "Number of results to return. Range: 1–20. Default: 5.\n"
            "Use a higher number when comparing many options."))] = None,
        openNow: Annotated[bool | None, Field(description=(
            "Set true to filter to only currently open places.\n"
            "Omit or set false to include all places regardless of hours."))] = None,
        languageCode: Annotated[str | None, Field(description=(
            "BCP-47 language code for place names and addresses in the response.\n"
            "Examples: 'en' (English), 'de' (German), 'ja' (Japanese), 'fr' (French). Default: en"))] = None,
    ) -> dict:
        payload = {"textQuery": query, "pageSize": min(max(maxResults or 5, 1), 20), "languageCode": languageCode or "en"}
        # Only send openNow when given — omitting it returns all places.
        if openNow is not None:
            payload["openNow"] = openNow
        resp = await http.post(PLACES_TEXT_SEARCH_ENDPOINT, json=payload, headers={
            "X-Goog-Api-Key": google_api_key(),
            "X-Goog-FieldMask": PLACES_FIELD_MASK,
        })
        places = json_or_error(resp, "Places API").get("places", [])
        return {
            "query": query,
            "count": len(places),
            "maps_search_url": "https://www.google.com/maps/search/" + enc(query),
            "places": [format_place(p) for p in places],
        }

    @mcp.tool(description=(
        "Search for places near a geographic coordinate within a given radius.\n"
        "\n"
        "OUTPUT: list of nearby places with name, address, coordinates, rating,"
        " review count, business types, and operational status. Results ranked by popularity.\n"
        "\n"
        "USE THIS WHEN: you have a lat/lng and want to find places of a specific type within a distance.\n"
        "USE search_places INSTEAD WHEN: you only have a place name or text description.\n"
        "\n"
        "WORKFLOW EXAMPLE — 'restaurants near the Colosseum':\n"
        "  1. search_places('Colosseum, Rome') → lat: 41.8902, lng: 12.4922\n"
        "  2. search_nearby(41.8902, 12.4922, radius: 500, includedTypes: ['restaurant'])\n"
        "\n"
        "COMMON TYPE VALUES: restaurant, cafe, bar, hotel, hospital, pharmacy, atm,"
        " gas_station, supermarket, museum, park, tourist_attraction, airport.\n"
        "Full list: https://developers.google.com/maps/documentation/places/web-service/place-types\n"
        "\n"
        "Always share the maps_url (center pin) and each place's maps_url with the user as clickable links."
    ))
    async def search_nearby(
        latitude: Annotated[float, Field(description=(
            "Latitude of the center point. Obtain from search_places if you only have an address."))],
        longitude: Annotated[float, Field(description=(
            "Longitude of the center point. Obtain from search_places if you only have an address."))],
        radius: Annotated[float | None, Field(description=(
            "Search radius in meters. Maximum: 50,000 (50 km). Default: 1000 (1 km).\n"
            "Examples: 500 = walking distance, 5000 = neighbourhood, 20000 = city district"))] = None,
        includedTypes: Annotated[list[str] | None, Field(description=(
            "Filter results to specific place types. Up to 50 types allowed.\n"
            "Examples: ['restaurant'], ['cafe', 'bakery'], ['hospital', 'pharmacy']\n"
            "Omit to return all place types."))] = None,
        maxResults: Annotated[int | None, Field(description="Number of results to return. Range: 1–20. Default: 10.")] = None,
    ) -> dict:
        payload = {
            "locationRestriction": {"circle": {
                "center": {"latitude": latitude, "longitude": longitude},
                "radius": min(radius or 1000, 50000),
            }},
            "maxResultCount": min(max(maxResults or 10, 1), 20),
        }
        if includedTypes:
            payload["includedTypes"] = includedTypes
        resp = await http.post(PLACES_NEARBY_SEARCH_ENDPOINT, json=payload, headers={
            "X-Goog-Api-Key": google_api_key(),
            "X-Goog-FieldMask": NEARBY_FIELD_MASK,
        })
        places = json_or_error(resp, "Places API").get("places", [])
        return {
            "center": {"latitude": latitude, "longitude": longitude},
            "radius_meters": radius or 1000,
            "count": len(places),
            "maps_url": maps_point_url(latitude, longitude),
            "places": [format_place(p) for p in places],
        }

    @mcp.tool(description=(
        "Get current weather conditions for any location by geographic coordinate.\n"
        "\n"
        "OUTPUT: current temperature, feels-like temperature, dew point, humidity (%),"
        " wind speed and direction (degrees + cardinal), wind gust speed, UV index,"
        " precipitation probability and type, cloud cover (%), visibility, air pressure,"
        " and a weather condition description with icon URI.\n"
        "\n"
        "UNITS:\n"
        "  METRIC   — °C, km/h, hPa, km  (default)\n"
        "  IMPERIAL — °F, mph, inHg, miles\n"
        "\n"
        "WORKFLOW EXAMPLE — 'What is the weather in Lisbon?':\n"
        "  1. search_places('Lisbon, Portugal') → lat: 38.7169, lng: -9.1395\n"
        "  2. get_weather(38.7169, -9.1395)\n"
        "\n"
        "NOTE: This tool requires coordinates. If you only have a city or address,"
        " call search_places first to get the lat/lng.\n"
        "\n"
        "Always share the maps_url with the user as a clickable link."
    ))
    async def get_weather(
        latitude: Annotated[float, Field(description="Location latitude. Use search_places to get this from an address or city name.")],
        longitude: Annotated[float, Field(description="Location longitude. Use search_places to get this from an address or city name.")],
        units: Annotated[Literal["METRIC", "IMPERIAL"] | None, Field(description=(
            "Unit system for all measurements. Default: METRIC (°C, km/h).\n"
            "Use IMPERIAL for °F and mph."))] = None,
    ) -> dict:
        return await fetch_weather(latitude, longitude, units)
