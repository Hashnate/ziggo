"""Road distance for fares, from Google's Directions API (used by fare_service._trip_route
while SystemSettings.road_distance_enabled is on).

A straight line undercharges: roads wind, and one Kinniya trip measured 1.1 km straight
but 3.6 km by road. The lookup is maps_service.route, the one the apps draw, so the price
always follows the line on the map; it keeps answers for 30 minutes (points rounded to
about 11 m), so the vehicle cards, the map and the booking share one Google call.
Any failure returns None and the fare falls back to the straight line, so a booking
never fails because Google is slow or the key is wrong.
"""
from typing import Optional

from . import maps_service


async def road_km(points: list[tuple[float, float]]) -> Optional[float]:
    """Driving distance in km along `points` (pickup, stops in order, drop), or None."""
    found = await maps_service.route(points, for_fare=True)
    return found["distance_m"] / 1000.0 if found else None
