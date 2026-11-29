"""Map community lookups for EcoSite AI (US cities/towns only).

Primary provider: OpenStreetMap Nominatim, subject to their public API policy.
Fallback: Komoot Photon, also based on OpenStreetMap data. This is for
occasional interactive educational searches, never bulk geocoding.
"""
from __future__ import annotations

from typing import Callable
import requests


class CommunityLookupError(ValueError):
    """Neither geocoding service returned a credible US community match."""


REQUEST_HEADERS = {
    # Identifiable app URL required by Nominatim; do not use requests' stock UA.
    "User-Agent": "EcoSiteAI-LEGOLeague/1.0 (education; https://github.com/topics/ecosite-ai)",
    "Accept": "application/json",
}

# Common short state names in sample classroom inputs; full-name comparisons
# remain supported for all states without assuming the code identifies parcels.
STATE_ABBREVIATIONS = {
    'AL':'Alabama','AK':'Alaska','AZ':'Arizona','AR':'Arkansas','CA':'California',
    'CO':'Colorado','CT':'Connecticut','DE':'Delaware','FL':'Florida','GA':'Georgia',
    'HI':'Hawaii','ID':'Idaho','IL':'Illinois','IN':'Indiana','IA':'Iowa',
    'KS':'Kansas','KY':'Kentucky','LA':'Louisiana','ME':'Maine','MD':'Maryland',
    'MA':'Massachusetts','MI':'Michigan','MN':'Minnesota','MS':'Mississippi',
    'MO':'Missouri','MT':'Montana','NE':'Nebraska','NV':'Nevada','NH':'New Hampshire',
    'NJ':'New Jersey','NM':'New Mexico','NY':'New York','NC':'North Carolina',
    'ND':'North Dakota','OH':'Ohio','OK':'Oklahoma','OR':'Oregon','PA':'Pennsylvania',
    'RI':'Rhode Island','SC':'South Carolina','SD':'South Dakota','TN':'Tennessee',
    'TX':'Texas','UT':'Utah','VT':'Vermont','VA':'Virginia','WA':'Washington',
    'WV':'West Virginia','WI':'Wisconsin','WY':'Wyoming','DC':'District of Columbia',
}


def desired_state(place: str) -> str | None:
    """Extract an explicitly requested state after a comma, if present."""
    chunks = [x.strip() for x in place.split(',') if x.strip()]
    if len(chunks) < 2:
        return None
    part = chunks[1].strip().upper()
    if part in ('USA','US','UNITED STATES','UNITED STATES OF AMERICA'):
        return None
    return STATE_ABBREVIATIONS.get(part, chunks[1]).casefold()


def _valid_coords(lat: object, lon: object) -> list[float] | None:
    try:
        y, x = float(lat), float(lon)
        if not (-90 <= y <= 90 and -180 <= x <= 180):
            return None
        # User requested US communities. Keep the view in broadly US geography,
        # including Alaska, Hawaii, and Puerto Rico, instead of arbitrary places.
        return [y, x]
    except (TypeError, ValueError, OverflowError):
        return None


def _state_matches(requested: str | None, actual: str | None) -> bool:
    return not requested or (isinstance(actual, str) and actual.casefold() == requested)


def _nominatim(place: str, get: Callable) -> tuple[list[float], str | None] | None:
    query = place.strip()
    if not any(x in query.lower() for x in ('united states', ', usa', ', us')):
        query += ', United States'
    response = get(
        'https://nominatim.openstreetmap.org/search',
        params={'q':query, 'format':'jsonv2', 'addressdetails':1,
                'countrycodes':'us', 'limit':5},
        headers=REQUEST_HEADERS, timeout=12,
    )
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, list):
        return None
    expected = desired_state(place)
    for row in data:
        if not isinstance(row, dict):
            continue
        address = row.get('address') or {}
        country = str(address.get('country_code') or '').lower()
        if country and country != 'us':
            continue
        state = address.get('state')
        if not _state_matches(expected, state):
            continue
        coords = _valid_coords(row.get('lat'), row.get('lon'))
        if coords:
            return coords, state
    return None


def _photon(place: str, get: Callable) -> tuple[list[float], str | None] | None:
    query = place.strip()
    if not any(x in query.lower() for x in ('united states', ', usa', ', us')):
        query += ', United States'
    response = get(
        'https://photon.komoot.io/api/',
        params={'q':query, 'limit':10, 'lang':'en'},
        headers=REQUEST_HEADERS, timeout=12,
    )
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        return None
    features = payload.get('features') or []
    expected = desired_state(place)
    primary_name = place.split(',')[0].strip().casefold()
    options = []
    for feature in features:
        props = feature.get('properties') or {}
        country = str(props.get('countrycode') or '').lower()
        # Never send users to an international namesake on a US-only map.
        if country != 'us':
            continue
        state = props.get('state')
        if not _state_matches(expected, state):
            continue
        coords_raw = (feature.get('geometry') or {}).get('coordinates') or []
        if len(coords_raw) < 2:
            continue
        coords = _valid_coords(coords_raw[1], coords_raw[0])
        if not coords:
            continue
        name = str(props.get('name') or '').strip().casefold()
        kind = str(props.get('type') or '').strip().lower()
        # Prioritize municipal place matches over streets, buildings, and POIs.
        is_place = kind in ('city','town','village','hamlet','municipality','locality')
        match_name = name == primary_name
        options.append(((2 if match_name else 0) + (1 if is_place else 0), coords, state))
    if not options:
        return None
    options.sort(key=lambda item: item[0], reverse=True)
    # Avoid suggesting a random unrelated street as a community.
    if options[0][0] == 0:
        return None
    return options[0][1], options[0][2]


def lookup_community(place: str, get: Callable | None = None) -> tuple[list[float], str | None]:
    """Geocode a US community using Nominatim, falling back to Photon.

    Keep error messages factual; neither provider guarantees availability.
    Returned coordinates are town centers, not buildable parcels.
    """
    if not isinstance(place, str) or len(place.strip()) < 2:
        raise CommunityLookupError('Enter a town and state, for example Cedar Falls, Iowa.')
    get = get or requests.get
    failures = []
    for provider in (_nominatim, _photon):
        try:
            result = provider(place, get)
            if result:
                return result
            failures.append(f'{provider.__name__}: no matching US community')
        except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError) as exc:
            failures.append(f'{provider.__name__}: {type(exc).__name__}: {exc}')
    raise CommunityLookupError(
        'We could not locate that community using either map-search service. '
        'Please enter a city and state, such as Cedar Falls, Iowa, and try again. '
        'If the town is correct, both public lookup services may be temporarily unavailable. '
        + ('Details: '+'; '.join(failures) if failures else '')
    )


def map_widget_key(revision: int, site_count: int, demo: bool) -> str:
    """Change the Folium component key whenever a new community is selected."""
    return f'ecosite_map_r{int(revision)}_n{int(site_count)}_demo{int(bool(demo))}'
