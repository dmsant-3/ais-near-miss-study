"""Acquire per-port solar and predicted-tide context for AIS review events."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
import json
import math
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen

import count_ais_near_misses as detector

COOPS_MDAPI = 'https://api.tidesandcurrents.noaa.gov/mdapi/prod/webapi'
COOPS_DATA = 'https://api.tidesandcurrents.noaa.gov/api/prod/datagetter'
USNO_SUN = 'https://aa.usno.navy.mil/api/rstt/oneday'


def _distance_km(lon_a, lat_a, lon_b, lat_b):
    lat_a, lat_b = math.radians(lat_a), math.radians(lat_b)
    value = math.sin((lat_b-lat_a)/2)**2 + math.cos(lat_a)*math.cos(lat_b)*math.sin(math.radians(lon_b-lon_a)/2)**2
    return 2 * detector.EARTH_R / 1000 * math.asin(min(1, math.sqrt(value)))


def _fetch_json(url, cache_policy=None):
    if cache_policy is not None:
        path, report = cache_policy.fetch(url)
        return json.loads(Path(path).read_text(encoding='utf-8')), report
    with urlopen(url, timeout=60) as response:
        body = response.read()
    return json.loads(body), {'source_url': url, 'sha256': '', 'cache_status': 'not_cached'}


def _utc_on(day, value):
    try:
        return datetime.combine(day, time.fromisoformat(value), timezone.utc).isoformat()
    except (TypeError, ValueError):
        return None


def _sun_context(day, lat, lon, cache_policy):
    url = USNO_SUN + '?' + urlencode({'date': day.isoformat(), 'coords': f'{lat:.6f},{lon:.6f}', 'tz': 0, 'id': 'AISNM'})
    data, source = _fetch_json(url, cache_policy)
    payload = data.get('properties', {}).get('data', {})
    if data.get('error') or not payload:
        raise ValueError('USNO solar response did not contain daily sun data')
    values = {str(item.get('phen', '')).casefold(): item.get('time') for item in payload.get('sundata', [])}
    sunrise = _utc_on(day, values.get('rise'))
    sunset = _utc_on(day, values.get('set'))
    dawn = _utc_on(day, values.get('begin civil twilight'))
    dusk = _utc_on(day, values.get('end civil twilight'))
    if not dawn or not dusk:
        raise ValueError('USNO solar response did not contain civil-twilight limits')
    # The USNO response gives a UTC clock time for the requested civil date.
    # For western longitudes, sunset and dusk can fall after midnight UTC.
    # Preserve the chronological daylight window rather than treating them as
    # early-morning values on the request date.
    if sunrise and sunset and detector.timestamp(sunset) <= detector.timestamp(sunrise):
        sunset = (datetime.fromisoformat(sunset) + timedelta(days=1)).isoformat()
    if detector.timestamp(dusk) <= detector.timestamp(dawn):
        dusk = (datetime.fromisoformat(dusk) + timedelta(days=1)).isoformat()
    return {'source': 'US Naval Observatory sun/moon API', 'source_url': url,
            'source_sha256': source.get('sha256', ''), 'sunrise_utc': sunrise,
            'sunset_utc': sunset, 'civil_dawn_utc': dawn, 'civil_dusk_utc': dusk}


def _tide_context(day, bbox, cache_policy):
    west, south, east, north = bbox
    center = ((west + east) / 2, (south + north) / 2)
    stations_url = COOPS_MDAPI + '/stations.json?' + urlencode({'type': 'waterlevels', 'units': 'metric'})
    catalog, catalog_source = _fetch_json(stations_url, cache_policy)
    candidates = []
    for item in catalog.get('stations', []):
        try:
            candidates.append((
                _distance_km(center[0], center[1], float(item['lng']), float(item['lat'])), item))
        except (KeyError, TypeError, ValueError):
            continue
    if not candidates:
        raise ValueError('CO-OPS station catalog contained no usable water-level station')
    _, station = min(candidates, key=lambda item: item[0])
    station_id = str(station['id'])
    params = {'product': 'predictions', 'application': 'AISNearMissResearch', 'begin_date': day.strftime('%Y%m%d'),
              'end_date': day.strftime('%Y%m%d'), 'station': station_id, 'time_zone': 'gmt', 'units': 'metric',
              'datum': 'MLLW', 'interval': 'h', 'format': 'json'}
    url = COOPS_DATA + '?' + urlencode(params)
    data, source = _fetch_json(url, cache_policy)
    if data.get('error'):
        raise ValueError('CO-OPS tide prediction error: ' + str(data['error']))
    predictions = []
    for item in data.get('predictions', []):
        try:
            predictions.append((detector.timestamp(item['t']), float(item['v'])))
        except (KeyError, TypeError, ValueError):
            continue
    if not predictions:
        raise ValueError('CO-OPS tide prediction response contained no valid heights')
    return {'source': 'NOAA CO-OPS tide predictions', 'source_url': url,
            'source_sha256': source.get('sha256', ''), 'station_id': station_id,
            'station_name': station.get('name', ''), 'station_latitude': float(station['lat']),
            'station_longitude': float(station['lng']), 'datum': 'MLLW',
            'predictions': [{'utc': detector.utc(tick), 'height_m': height} for tick, height in predictions],
            'station_catalog_url': stations_url, 'station_catalog_sha256': catalog_source.get('sha256', '')}


def collect_port_context(day: date, bbox, cache_policy=None):
    """Return cached official solar and tidal context; failures remain explicit."""
    west, south, east, north = bbox
    lat, lon = (south + north) / 2, (west + east) / 2
    result = {'date': day.isoformat(), 'coordinates': {'latitude': lat, 'longitude': lon}, 'solar': {}, 'tide': {}, 'errors': []}
    for key, collector in (('solar', lambda: _sun_context(day, lat, lon, cache_policy)),
                           ('tide', lambda: _tide_context(day, bbox, cache_policy))):
        try:
            result[key] = collector()
        except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
            result['errors'].append({'kind': key, 'error': str(exc)})
    return result


def event_context(context, time_utc):
    """Return darkness and linearly interpolated predicted tide at an event time."""
    result = {'civil_dawn_utc': '', 'civil_dusk_utc': '', 'sunrise_utc': '', 'sunset_utc': '',
              'dark_at_closest_approach': '', 'predicted_tide_height_m': '', 'tide_station_id': ''}
    if not time_utc:
        return result
    try:
        tick = detector.timestamp(time_utc)
    except (ValueError, TypeError):
        return result
    solar = context.get('solar', {})
    result.update({key: solar.get(key, '') for key in ('civil_dawn_utc', 'civil_dusk_utc', 'sunrise_utc', 'sunset_utc')})
    try:
        result['dark_at_closest_approach'] = str(tick < detector.timestamp(result['civil_dawn_utc']) or tick > detector.timestamp(result['civil_dusk_utc']))
    except (ValueError, TypeError):
        pass
    tide = context.get('tide', {})
    result['tide_station_id'] = tide.get('station_id', '')
    values = []
    for item in tide.get('predictions', []):
        try:
            values.append((detector.timestamp(item['utc']), float(item['height_m'])))
        except (KeyError, TypeError, ValueError):
            continue
    values.sort()
    for (before, first), (after, second) in zip(values, values[1:]):
        if before <= tick <= after:
            result['predicted_tide_height_m'] = round(first + (second-first) * (tick-before) / (after-before), 3)
            break
    return result
