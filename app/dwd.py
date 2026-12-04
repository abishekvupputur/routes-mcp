"""DWD weather via Bright Sky (no key): get_dwd_weather, get_dwd_alerts.

Falls back to Google Weather when the location is outside DWD coverage
(nearest station > 100 km) or Bright Sky errors.
"""

import os
from typing import Annotated, Literal

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic import Field

from .common import http, maps_point_url
from .google import fetch_weather

DWD_BASE = "https://api.brightsky.dev"


def _pick(*values):
    return next((v for v in values if v is not None), None)


def register(mcp: FastMCP) -> None:
    @mcp.tool(description=(
        "Get current weather from the German Weather Service (DWD) via Bright Sky.\n"
        "\n"
        "Free, no API key. Covers Germany and immediate neighbors (Austria, Switzerland, etc.).\n"
        "For locations outside DWD coverage, Google Weather data is returned automatically as a fallback.\n"
        "\n"
        "OUTPUT: temperature (°C), dew point, humidity, pressure, wind speed + gusts + direction,"
        " visibility, cloud cover, precipitation, sunshine minutes, solar radiation, condition"
        " (dry/rain/fog/snow/thunderstorm), nearest DWD station name and distance.\n"
        "\n"
        "UNITS: DWD data always in SI — °C, m/s, hPa, meters."
        " IMPERIAL only applies when Google fallback is used.\n"
        "\n"
        "PREFER THIS over get_weather for any location in Germany —"
        " more detailed (DWD station data) and free.\n"
        "\n"
        "Always share the maps_url with the user as a clickable link."
    ))
    async def get_dwd_weather(
        latitude: Annotated[float, Field(description="Location latitude.")],
        longitude: Annotated[float, Field(description="Location longitude.")],
        units: Annotated[Literal["METRIC", "IMPERIAL"] | None, Field(description=(
            "Unit system. Default: METRIC. IMPERIAL only applies if Google fallback is triggered"
            " (location outside DWD zone)."))] = None,
    ) -> dict:
        resp = await http.get(f"{DWD_BASE}/current_weather", params={"lat": latitude, "lon": longitude})

        if resp.status_code == 200:
            body = resp.json()
            w = body.get("weather") or {}
            primary = (body.get("sources") or [{}])[0]
            dist_m = primary.get("distance")
            if dist_m is not None and dist_m > 100000:
                fallback_reason = f"Nearest DWD station is {round(dist_m / 1000)} km away — outside coverage zone"
            else:
                # Bright Sky uses a _10 suffix (10-min averages) for wind/precip/solar fields.
                return {
                    "source": "DWD via Bright Sky",
                    "station": primary.get("station_name"),
                    "station_distance_km": round(dist_m / 1000) if dist_m is not None else None,
                    "timestamp": w.get("timestamp"),
                    "condition": w.get("condition"),
                    "icon": w.get("icon"),
                    "temperature_c": w.get("temperature"),
                    "dew_point_c": w.get("dew_point"),
                    "humidity_pct": w.get("relative_humidity"),
                    "pressure_hpa": w.get("pressure_msl"),
                    "wind_speed_ms": _pick(w.get("wind_speed_10"), w.get("wind_speed")),
                    "wind_direction_deg": _pick(w.get("wind_direction_10"), w.get("wind_direction")),
                    "wind_gust_ms": _pick(w.get("wind_gust_speed_10"), w.get("wind_gust_speed")),
                    "wind_gust_dir_deg": _pick(w.get("wind_gust_direction_10"), w.get("wind_gust_direction")),
                    "visibility_m": w.get("visibility"),
                    "cloud_cover_pct": w.get("cloud_cover"),
                    "precipitation_mm": _pick(w.get("precipitation_10"), w.get("precipitation")),
                    "sunshine_min": _pick(w.get("sunshine_10"), w.get("sunshine_30"), w.get("sunshine")),
                    "solar_kw_m2": _pick(w.get("solar_10"), w.get("solar")),
                    "maps_url": maps_point_url(latitude, longitude),
                }
        else:
            fallback_reason = f"Bright Sky returned HTTP {resp.status_code}"

        if not os.environ.get("ROUTES_API"):
            raise ToolError(f"DWD weather unavailable: {fallback_reason}. Google Weather fallback is not configured.")
        result = await fetch_weather(latitude, longitude, units)
        result["_dwd_fallback"] = True
        result["_dwd_fallback_reason"] = fallback_reason
        return result

    @mcp.tool(description=(
        "Get active DWD weather warnings (Unwetterwarnungen) for a location in Germany.\n"
        "\n"
        "Free, no API key. Data from Deutscher Wetterdienst via Bright Sky.\n"
        "Returns the warn cell (district/state), count of active alerts, and full details"
        " for each alert: event type, headline, description, instructions, severity, urgency,"
        " and validity window (onset → expires).\n"
        "\n"
        "SEVERITY levels: Minor → Moderate → Severe → Extreme.\n"
        "\n"
        "USE FOR: checking if there are thunderstorm, heavy rain, wind, or frost warnings"
        " before travel, events, or outdoor activities in Germany.\n"
        "\n"
        "EXAMPLES:\n"
        "  'Are there any storm warnings in Munich today?'\n"
        "  'Check DWD alerts before I cycle to work'\n"
        "  'Any weather warnings in Bavaria right now?'"
    ))
    async def get_dwd_alerts(
        latitude: Annotated[float, Field(description="Location latitude.")],
        longitude: Annotated[float, Field(description="Location longitude.")],
    ) -> dict:
        resp = await http.get(f"{DWD_BASE}/alerts", params={"lat": latitude, "lon": longitude})
        if resp.status_code != 200:
            raise ToolError(f"Bright Sky API error: HTTP {resp.status_code}")
        data = resp.json()
        loc = data.get("location") or {}
        alerts = data.get("alerts") or []
        return {
            "location": {
                "name": loc.get("name"),
                "district": loc.get("district"),
                "state": loc.get("state"),
                "warn_cell_id": loc.get("warn_cell_id"),
            },
            "alert_count": len(alerts),
            "alerts": [{
                "event": a.get("event_en") or a.get("event_de"),
                "headline": a.get("headline_en") or a.get("headline_de"),
                "description": a.get("description_en") or a.get("description_de"),
                "instruction": a.get("instruction_en") or a.get("instruction_de"),
                "severity": a.get("severity"),
                "urgency": a.get("urgency"),
                "certainty": a.get("certainty"),
                "onset": a.get("onset"),
                "expires": a.get("expires"),
            } for a in alerts],
        }
