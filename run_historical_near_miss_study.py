#!/usr/bin/env python3
"""Sequentially screen NOAA daily AIS files for likely near misses at three ports.

Each source day is downloaded once, screened separately for each port, then
removed from a temporary working directory. Only compact event-review reports
and daily summaries are retained. AIS-derived labels are research candidates,
not confirmed incidents.

Example:
  python run_historical_near_miss_study.py --start-date 2016-01-01 \
      --end-date 2016-01-03 --pause-seconds 0
"""
from __future__ import annotations

import argparse
import contextlib
from html import escape
import ais_request_policy
import csv
from datetime import date, datetime, timedelta, timezone
import hashlib
from html.parser import HTMLParser
import json
from pathlib import Path
import re 
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlparse
from urllib.request import Request
from ais_request_policy import open_request as urlopen

import count_ais_near_misses as detector
import ais_compact_store
from ais_compact_cache import CompactCache
from ais_port_context import collect_port_context
from ais_event_dashboard import (collect_hourly_environment, collect_replay_tracks,
                                 collect_wind, compact_replay_records, export)

BASE = 'https://noaaocm.blob.core.windows.net/ais/csv2/'
USER_AGENT = 'AISNearMissResearch/1.0 (sequential NOAA AIS analysis)'
STATUS_RESERVE_BYTES = 32_768
PORTS = {
    # Expert-supplied rectangles: west, south, east, north (WGS84 decimal degrees).
    'Port_of_NY_NJ': (-73.80, 40.30, -73.6666666667, 40.45),
    'Port_of_LA': (-118.30, 33.5333333333, -118.10, 33.6666666667),
    'Port_of_Houston': (-94.70, 29.00, -94.20, 29.30),
}
RANK_FIELDS = ['likely_near_miss_score_7', 'likely_near_miss_score_8', 'likely_near_miss_classification',
               'likely_near_miss_evidence', 'likely_near_miss_human_review']
EVIDENCE_FIELDS = [
    "involves_excluded_vessel", "involves_tugboat", "tug_track_pattern",
    "baseline_course_difference_deg", "baseline_speed_a_knots", "baseline_speed_b_knots",
    'rule_classification', 'human_review_label', 'reviewer_notes',
    'observed_min_separation_in_window_m', 'distance_time_utc',
    'distance_threshold_used_m', 'ship_length_a_near_pass_m',
    'ship_length_b_near_pass_m', 'synchronized_baseline_samples',
    'synchronized_encounter_samples', 'max_course_change_a_deg',
    'max_course_change_b_deg', 'max_speed_drop_a_knots',
    'max_speed_drop_b_knots', 'maneuver_evidence_a', 'maneuver_evidence_b',
]
REPORT_FIELDS = ['ais_date', 'port'] + detector.EVENT_FIELDS + EVIDENCE_FIELDS + RANK_FIELDS


class IndexParser(HTMLParser):
    """Collect only dated daily Zstandard CSV files from the requested year."""
    def __init__(self, year: int):
        super().__init__()
        self.year = year
        self.links: dict[date, str] = {}
        self.index_url = f'{BASE}csv{year}/index.html'

    def handle_starttag(self, tag, attrs):
        if tag != 'a':
            return
        href = dict(attrs).get('href', '')
        absolute = urljoin(self.index_url, href)
        parsed = urlparse(absolute)
        match = re.fullmatch(rf'ais-({self.year}-\d{{2}}-\d{{2}})\.csv\.zst',
                             Path(parsed.path).name)
        if (match and parsed.scheme == 'https' and
                parsed.netloc == urlparse(BASE).netloc and
                parsed.path.startswith(f'/ais/csv2/csv{self.year}/') and
                not parsed.query):
            try:
                self.links[date.fromisoformat(match.group(1))] = absolute
            except ValueError:
                pass


def get(url: str) -> bytes:
    """Fetch with normal TLS verification and bounded retries."""
    for attempt in range(4):
        try:
            with urlopen(Request(url, headers={'User-Agent': USER_AGENT}), timeout=120) as response:
                return response.read()
        except HTTPError as exc:
            if exc.code == 404:
                raise
            if exc.code not in (408, 429, 500, 502, 503, 504) or attempt == 3:
                raise
        except (URLError, TimeoutError, OSError):
            if attempt == 3:
                raise
        time.sleep(min(2 ** attempt, 15))
    raise RuntimeError('NOAA request retries exhausted')


def available_days(start: date, end: date, index_cache: Path | None = None) -> dict[date, str]:
    links: dict[date, str] = {}
    for year in range(start.year, end.year + 1):
        parser = IndexParser(year)
        try:
            cached = index_cache / f'{year}.html' if index_cache else None
            ttl = 86400 if year == date.today().year else 7 * 86400
            if cached and cached.exists() and time.time() - cached.stat().st_mtime < ttl:
                parser.feed(cached.read_text(encoding='utf-8'))
            else:
                content = get(parser.index_url).decode('utf-8')
                parser.feed(content)
                if cached and parser.links:
                    temp = cached.with_suffix('.part')
                    temp.write_text(content, encoding='utf-8')
                    temp.replace(cached)

        except HTTPError as exc:
            if exc.code == 404:
                print(f'No NOAA CSV archive for {year}; skipping.', flush=True)
                continue
            raise
        links.update({day: url for day, url in parser.links.items() if start <= day <= end})
    return dict(sorted(links.items()))


def download(url: str, target: Path, reserve_bytes: int = 0) -> dict:
    """Write one verified daily download, without keeping a second copy."""
    digest = __import__('hashlib').sha256()
    total = 0
    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.with_suffix(target.suffix + '.part')
    try:
        with urlopen(Request(url, headers={'User-Agent': USER_AGENT}), timeout=180) as response, part.open('wb') as out:
            expected = response.headers.get('Content-Length')
            if expected is not None and shutil.disk_usage(target.parent).free < int(expected) + reserve_bytes:
                raise OSError('Insufficient free space for AIS download and scratch reserve')
            while True:
                block = response.read(1024 * 1024)
                if not block:
                    break
                if shutil.disk_usage(target.parent).free < len(block) + reserve_bytes:
                    raise OSError('Insufficient free space for AIS download and scratch reserve')
                out.write(block)
                digest.update(block)
                total += len(block)
            if not total or (expected is not None and total != int(expected)):
                raise OSError(f'Incomplete AIS download: expected {expected}, received {total} bytes')
        part.replace(target)
        return {'source_url': url, 'compressed_bytes': total, 'sha256': digest.hexdigest()}
    finally:
        part.unlink(missing_ok=True)


def row_count(path: Path) -> int:
    with path.open(encoding='utf-8-sig', newline='') as stream:
        return max(0, sum(1 for _ in csv.DictReader(stream)))


def run_command(args: list[str]) -> None:
    print('  $ ' + subprocess.list2cmdline(args), flush=True)
    subprocess.run(args, check=True)


def analyze_port(day: date, port: str, bbox: tuple[float, ...], ais: Path,
                 staging: Path, node: str | None, adjacent=None, compact=False,
                 cache_policy=None, retain_audit_candidates=False,
                 work_reserve_bytes=0) -> dict:
    port_dir = staging / port
    detected_dir = port_dir / 'detected'
    detected_dir.mkdir(parents=True)
    events = detected_dir / 'potential_near_miss_events.csv'
    summary = detected_dir / 'summary.json'
    common = [sys.executable, str(Path(__file__).with_name('count_ais_near_misses.py')),
              str(ais), '--bbox', *(str(v) for v in bbox), '--output-dir', str(detected_dir)]
    if compact:
        common += ['--work-dir', str(staging)]
        database_budget = shutil.disk_usage(staging).free - work_reserve_bytes
        if database_budget < 4096:
            raise OSError('Insufficient free space for detector and scratch reserve')
        common += ['--max-working-bytes', str(database_budget)]
    if node:
        common += ['--node', node]
    run_command(common)
    detection_summary = json.loads(summary.read_text(encoding='utf-8'))
    # The downloaded path is intentionally temporary; preserve truthful provenance.
    detection_summary['source'] = 'Temporary NOAA daily AIS file; deleted after processing.'
    detection_summary.setdefault('parameters', {})['input'] = ais.name
    summary.write_text(json.dumps(detection_summary, indent=2) + '\n', encoding='utf-8')
    count = row_count(events)
    scored = port_dir / 'scored_candidates.csv'
    scored_rows = []
    port_context = collect_port_context(day, bbox, cache_policy)
    context_path = port_dir / 'port_context.json'
    context_path.write_text(json.dumps(port_context, indent=2) + '\n', encoding='utf-8')
    if count:
        evidence = port_dir / 'evidence_review.csv'
        confirm = [sys.executable, str(Path(__file__).with_name('confirm_near_misses.py')),
                   '--ais-file', str(ais), '--events', str(events), '--bbox',
                   *(str(v) for v in bbox), '--output', str(evidence), '--port-context', str(context_path)]
        if node:
            confirm += ['--node', node]
        run_command(confirm)
        rank = [sys.executable, str(Path(__file__).with_name('rank_likely_near_misses.py')),
                '--input', str(evidence), '--output', str(scored)]
        run_command(rank)
        classifications: dict[str, int] = {}
        with scored.open(encoding='utf-8-sig', newline='') as stream:
            for row in csv.DictReader(stream):
                if compact:
                    scored_rows.append(row)
                label = row.get('likely_near_miss_classification', '')
                classifications[label] = classifications.get(label, 0) + 1
    else:
        classifications = {}
    dock_exclusions = detection_summary.get('counts', {}).get('excluded_near_moored_location', 0)
    if dock_exclusions:
        classifications['excluded_near_moored_location'] = dock_exclusions
    detection_summary.setdefault('quality', {})['excluded_near_moored_location'] = dock_exclusions
    result = {'date': day.isoformat(), 'port': port, 'status': 'complete',
            'potential_events': count,
            'likely_for_human_review': classifications.get('likely_near_miss_for_human_review', 0) + classifications.get('elevated_priority_candidate', 0),
            'elevated_priority_candidates': classifications.get('elevated_priority_candidate', 0),
            'lower_priority_candidates': classifications.get('lower_priority_candidate', 0),
            'detector_quality': detection_summary.get('quality', {}),
            'port_context': port_context,
            'scored_file': scored.name if scored.exists() else None}
    if compact:
        result['classification_counts'] = classifications
    if not compact:
        export(day, bbox, ais, port_dir, scored, node, adjacent)
        return result
    traffic, eligible, tracks, sources = collect_replay_tracks(
        day, bbox, ais, scored, node, adjacent, include_sources=True)
    result['encounters'], result['track_samples'] = compact_replay_records(eligible, tracks, sources)
    retained = {(event['mmsi_a'], event['mmsi_b'], event['first_flag_utc'])
                for event in result['encounters']}
    for row in scored_rows:
        label = row['likely_near_miss_classification']
        if not retain_audit_candidates and label not in (
                'likely_near_miss_for_human_review', 'elevated_priority_candidate'):
            continue
        identity = (row['mmsi_a'], row['mmsi_b'], row['first_flag_utc'])
        if identity in retained:
            continue
        begin = int(detector.timestamp(row['first_flag_utc'])) - 1800
        end = int(detector.timestamp(row['distance_time_utc'])) + 600 if row['distance_time_utc'] else begin
        result['encounters'].append({
            'mmsi_a': row['mmsi_a'], 'mmsi_b': row['mmsi_b'],
            'first_flag_utc': row['first_flag_utc'], 'window_start': begin,
            'window_end': max(begin, end),
            'details': {**row, '_compact_replay': False}, 'vessels': [],
        })
    start = detector.timestamp(day.isoformat() + 'T00:00:00')
    result['traffic_hourly'] = [
        {'hour': int(start + hour * 3600), 'unique_moving': len(traffic[hour, 'moving']),
         'unique_anchored': len(traffic[hour, 'anchored'])}
        for hour in range(24)
    ]
    wind_source = {}
    wind = collect_wind(day, bbox, cache_policy, wind_source)
    result['environment_hourly'], result['environment_sources'] = collect_hourly_environment(
        day, bbox, start, wind, cache_policy)
    result['environment_sources']['modeled_wind'] = wind_source
    return result


@contextlib.contextmanager
def compact_lock(report_dir: Path):
    """Hold an operating-system file lock for the lifetime of a compact run."""
    lock = (report_dir / '.compact.lock').open('a+b')
    try:
        if sys.platform == 'win32':
            import msvcrt
            lock.seek(0)
            if not lock.read(1):
                lock.write(b'0')
                lock.flush()
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        lock.close()


def compact_size(report_dir: Path) -> int:
    return sum(path.stat().st_size for path in report_dir.rglob('*') if path.is_file())


def cleanup_compact_attempts(work_dir: Path, report_dir: Path, cache_key: str) -> None:
    """Remove abandoned attempts that identify this exact compact report."""
    prefix = f'ais_compact_{cache_key[:16]}_'
    expected_parent = work_dir.resolve()
    for candidate in work_dir.iterdir():
        if not candidate.name.startswith(prefix) or candidate.is_symlink() or not candidate.is_dir():
            continue
        if candidate.resolve().parent != expected_parent:
            continue
        marker = candidate / '.compact_attempt.json'
        try:
            data = json.loads(marker.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        if data == {'report_dir': str(report_dir), 'cache_key': cache_key}:
            shutil.rmtree(candidate)


class ScratchMeter:
    """Sample attempt files and the SQLite journal until publication completes."""
    interval = 1.0

    def __init__(self, work_dir: Path, database: Path):
        self.work_dir = work_dir
        self.journal = Path(str(database) + '-journal')
        self.work_peak = 0
        self.report_peak = 0
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self._monitor, daemon=True)

    def sample(self):
        total = 0
        for path in self.work_dir.rglob('*'):
            try:
                if path.is_file():
                    total += path.stat().st_size
            except OSError:
                continue
        self.work_peak = max(self.work_peak, total)
        try:
            self.report_peak = max(self.report_peak, self.journal.stat().st_size)
        except OSError:
            pass

    def _monitor(self):
        while not self.stopped.wait(self.interval):
            self.sample()

    def __enter__(self):
        self.sample()
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.stopped.set()
        self.thread.join()
        self.sample()


@contextlib.contextmanager
def compact_status(report_dir: Path):
    """Publish a bounded latest-run outcome while the report lock is held."""
    config_path = report_dir / 'run_config.json'
    if config_path.exists():
        if json.loads(config_path.read_text(encoding='utf-8')).get('output_format') != 'compact':
            raise ValueError('Compact runs require a separate report directory')
    elif any(path.name not in ('.compact.lock', 'run_status.json') for path in report_dir.iterdir()):
        raise ValueError('Compact runs require an empty report directory')
    target = report_dir / 'run_status.json'
    history = []
    if target.exists():
        try:
            previous = json.loads(target.read_text(encoding='utf-8'))
            if isinstance(previous.get('history'), list):
                for item in previous['history'][-100:]:
                    if isinstance(item, dict):
                        history.append({
                            key: str(item.get(key) or '').encode('ascii', errors='backslashreplace')
                                 .decode('ascii')[:limit]
                            for key, limit in (('utc', 40), ('event', 32), ('date', 10), ('message', 80))
                        })
        except (OSError, ValueError):
            pass
    metadata = {}
    def write(state, message='', event=None, **values):
        metadata.update(values)
        updated = datetime.now(timezone.utc).isoformat()
        if event:
            safe_message = message.encode('ascii', errors='backslashreplace').decode('ascii')[:80]
            history.append({'utc': updated, 'event': event,
                            'date': metadata.get('active_date') or metadata.get('latest_date'),
                            'message': safe_message})
            del history[:-100]
        status = {'state': state, 'updated_utc': updated,
                  'message': message[:400], 'history': history, **metadata}
        temporary = target.with_suffix('.part')
        temporary.write_text(json.dumps(status, ensure_ascii=True) + '\n', encoding='utf-8')
        publish_report(temporary, target)
    write('running')
    try:
        yield write
    except BaseException as exc:
        write('failed', f'{type(exc).__name__}: {exc}', event='failure')
        raise
    else:
        write('complete', event='run_complete')


def run_compact(args) -> int:
    """Process compact dates using transactional SQLite publication."""
    with compact_lock(args.report_dir), compact_status(args.report_dir) as write_status:
        config_path = args.report_dir / 'run_config.json'
        scoring_hash = hashlib.sha256()
        for name in ('count_ais_near_misses.py', 'confirm_near_misses.py',
                     'rank_likely_near_misses.py'):
            scoring_hash.update(Path(__file__).with_name(name).read_bytes())
        scoring_version = scoring_hash.hexdigest()
        config = {'output_format': 'compact', 'start_date': args.start_date.isoformat(),
                  'end_date': args.end_date.isoformat(), 'study_days': args.study_days,
                  'retain_audit_candidates': args.retain_audit_candidates,
                  'dock_exclusion': {'source': 'daily AIS moored status', 'distance_m': detector.DOCK_DISTANCE_M,
                                     'position': 'either vessel at predicted closest approach'},
                  'scoring_version': scoring_version,
                  'ports': {port: list(bounds) for port, bounds in PORTS.items()}}
        if config_path.exists():
            prior = json.loads(config_path.read_text(encoding='utf-8'))
            migrated = dict(prior)
            migrated.setdefault('retain_audit_candidates', False)
            migrated.setdefault('scoring_version', scoring_version)
            if args.study_days is None:
                migrated['study_days'] = None
            if migrated != config:
                raise ValueError('Compact report configuration differs from the existing run')
            if migrated != prior:
                temporary = config_path.with_suffix('.part')
                temporary.write_text(json.dumps(migrated, indent=2) + '\n', encoding='utf-8')
                publish_report(temporary, config_path)
        else:
            if any(path.name not in ('.compact.lock', 'run_status.json') for path in args.report_dir.iterdir()):
                raise ValueError('Compact runs require an empty report directory')
            temp = config_path.with_suffix('.part')
            temp.write_text(json.dumps(config, indent=2) + '\n', encoding='utf-8')
            publish_report(temp, config_path)
        db_path = args.report_dir / 'study.sqlite'
        cache_key = hashlib.sha256(str(args.report_dir).encode('utf-8')).hexdigest()
        cleanup_compact_attempts(args.work_dir, args.report_dir, cache_key)
        same_volume = args.work_dir.stat().st_dev == args.report_dir.stat().st_dev
        work_reserve = args.work_reserve_bytes + (args.report_reserve_bytes if same_volume else 0)
        if (shutil.disk_usage(args.work_dir).free < work_reserve
                or shutil.disk_usage(args.report_dir).free < args.report_reserve_bytes):
            raise OSError('Insufficient free space for configured scratch reserves')
        database_bytes = db_path.stat().st_size if db_path.exists() else 0
        allowed_database_bytes = (args.retained_limit_bytes - (
            compact_size(args.report_dir) - database_bytes) - STATUS_RESERVE_BYTES
            if args.retained_limit_bytes is not None else None)
        db = ais_compact_store.open_writer(db_path, max_bytes=allowed_database_bytes)
        try:
            links = available_days(args.start_date, args.end_date,
                                   args.work_dir / 'api_state' if args.cron else None)
            completed = ais_compact_store.completed_dates(db)
            missing_count = 0
            missing_dates = []
            day = args.start_date
            while day <= args.end_date:
                if day not in links:
                    missing_count += 1
                    if len(missing_dates) < 25:
                        missing_dates.append(day.isoformat())
                if day == args.end_date:
                    break
                day += timedelta(days=1)
            write_status('running', completed_dates=len(completed), missing_count=missing_count,
                         missing_dates=missing_dates)
            pending = [(day, links[day]) for day in sorted(links, reverse=True)
                       if day not in completed]
            if args.study_days is not None:
                pending = pending[:max(0, args.study_days - len(completed))]
            if args.max_days:
                pending = pending[:args.max_days]
            if args.dry_run:
                for day, url in pending:
                    print(day, url)
                return 0
            for index, (day, url) in enumerate(pending):
                write_status('running', active_date=day.isoformat(), active_port=None,
                             stage='downloading')
                same_volume = args.work_dir.stat().st_dev == args.report_dir.stat().st_dev
                work_reserve = args.work_reserve_bytes + (args.report_reserve_bytes if same_volume else 0)
                if (shutil.disk_usage(args.work_dir).free < work_reserve
                        or shutil.disk_usage(args.report_dir).free < args.report_reserve_bytes):
                    raise OSError('Insufficient free space for configured scratch reserves')
                if (args.retained_limit_bytes is not None
                        and compact_size(args.report_dir) >= args.retained_limit_bytes):
                    raise OSError('Compact retained-output limit reached')
                retained_before = compact_size(args.report_dir)
                with tempfile.TemporaryDirectory(prefix=f'ais_compact_{cache_key[:16]}_',
                                                 dir=args.work_dir) as name, \
                     contextlib.ExitStack() as resources:
                    temp = Path(name)
                    (temp / '.compact_attempt.json').write_text(
                        json.dumps({'report_dir': str(args.report_dir), 'cache_key': cache_key}),
                        encoding='utf-8')
                    meter = resources.enter_context(ScratchMeter(temp, db_path))
                    cache = CompactCache(args.work_dir / 'compact_cache' / cache_key,
                                         temp / 'cache', args.cache_limit_bytes, work_reserve)
                    sources = {}
                    def adjacent(other_day):
                        key = other_day.isoformat()
                        if key in sources:
                            return temp / f'ais-{key}.csv.zst' if sources[key]['available'] else None
                        other_url = links.get(other_day)
                        if not other_url:
                            other_url = available_days(other_day, other_day,
                                                       args.work_dir / 'api_state' if args.cron else None).get(other_day)
                        if not other_url:
                            sources[key] = {'available': False}
                            return None
                        target = temp / f'ais-{key}.csv.zst'
                        sources[key] = {'available': True, **download(other_url, target, work_reserve)}
                        return target
                    ais = temp / f'ais-{day.isoformat()}.csv.zst'
                    sources[day.isoformat()] = {'available': True, **download(url, ais, work_reserve)}
                    results = []
                    for port, bbox in PORTS.items():
                        write_status('running', active_date=day.isoformat(), active_port=port,
                                     stage='analyzing')
                        result = analyze_port(day, port, bbox, ais, temp, args.node, adjacent,
                                              compact=True, cache_policy=cache,
                                              retain_audit_candidates=args.retain_audit_candidates,
                                              work_reserve_bytes=work_reserve)
                        staged = temp / f'{port}.compact.json'
                        with staged.open('w', encoding='utf-8') as stream:
                            json.dump(result, stream, allow_nan=False, separators=(',', ':'))
                        results.append({'port': port, '_staged_path': str(staged)})
                        del result
                    if shutil.disk_usage(args.report_dir).free < args.report_reserve_bytes:
                        raise OSError('Insufficient free space for configured report reserve')
                    if args.retained_limit_bytes is not None:
                        non_database = compact_size(args.report_dir) - db_path.stat().st_size
                        page_size = db.execute('PRAGMA page_size').fetchone()[0]
                        max_pages = (args.retained_limit_bytes - non_database - STATUS_RESERVE_BYTES) // page_size
                        current_pages = db.execute('PRAGMA page_count').fetchone()[0]
                        if max_pages < current_pages:
                            raise OSError('Compact retained-output limit reached')
                        db.execute(f'PRAGMA max_page_count = {max_pages}')
                    write_status('running', active_date=day.isoformat(), active_port=None,
                                 stage='publishing')
                    ais_compact_store.publish_day(db, day, sources, results, PORTS, scoring_version)
                    meter.sample()
                    non_database = compact_size(args.report_dir) - db_path.stat().st_size
                    ais_compact_store.record_measurement(
                        db, day, retained_before, non_database, meter.work_peak,
                        meter.report_peak, cache.high_water_bytes, meter.interval)
                    write_status('running', event='day_complete')
                    write_status('running', completed_dates=len(ais_compact_store.completed_dates(db)),
                                 latest_date=day.isoformat(), active_date=None,
                                 active_port=None, stage=None)
                if index + 1 < len(pending) and args.pause_seconds:
                    time.sleep(args.pause_seconds)
            return 0
        finally:
            db.close()


def publish_report(temp: Path, target: Path) -> None:
    for delay in (0.25, 0.5, 1, 2, None):
        try:
            temp.replace(target)
            return
        except PermissionError as exc:
            if delay is None:
                raise PermissionError(
                    f'Cannot replace {target}. Close the report in Excel or its preview '
                    f'and retry. The rebuilt report is saved at {temp}.'
                ) from exc
            time.sleep(delay)


def write_csv_atomic(path: Path, fields: list[str], rows: list[dict]) -> None:
    temp = path.with_suffix(path.suffix + '.part')
    with temp.open('w', encoding='utf-8-sig', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction='ignore')
        writer.writeheader()
        writer.writerows(rows)
    publish_report(temp, path)


def log_progress(report_dir: Path, message: str) -> None:
    with (report_dir / 'progress.log').open('a', encoding='utf-8') as stream:
        stream.write(f'{datetime.now(timezone.utc).isoformat()} {message}\n')


def rebuild_reports(report_dir: Path) -> None:
    """Regenerate aggregate reports from committed per-day results."""
    all_candidates: list[dict] = []
    likely: list[dict] = []
    daily: list[dict] = []
    for summary_path in sorted((report_dir / 'daily').glob('*/summary.json')):
        summary = json.loads(summary_path.read_text(encoding='utf-8'))
        for result in summary['ports']:
            daily.append({k: v for k, v in result.items() if k != 'detector_quality'})
            filename = result.get('scored_file')
            if not filename:
                continue
            scored = summary_path.parent / result['port'] / filename
            if not scored.exists():
                continue
            with scored.open(encoding='utf-8-sig', newline='') as stream:
                for row in csv.DictReader(stream):
                    record = {'ais_date': summary['date'], 'port': result['port'], **row}
                    label = row['likely_near_miss_classification']
                    if label in ('separate_tugboat_review', 'excluded_tugboat', 'excluded_barge_or_tug') or row.get('involves_tugboat', '').lower() == 'true':
                        continue
                    all_candidates.append(record)
                    if row['likely_near_miss_classification'] in ('likely_near_miss_for_human_review', 'elevated_priority_candidate'):
                        likely.append(record)
    report_dir.mkdir(parents=True, exist_ok=True)
    write_csv_atomic(report_dir / 'candidate_review_report.csv', REPORT_FIELDS, all_candidates)
    write_csv_atomic(report_dir / 'likely_near_miss_report.csv', REPORT_FIELDS, likely)
    daily_fields = ['date', 'port', 'status', 'potential_events',
                    'likely_for_human_review', 'elevated_priority_candidates',
                    'lower_priority_candidates', 'scored_file']
    write_csv_atomic(report_dir / 'daily_summary.csv', daily_fields, daily)
    totals = {
        'generated_utc': datetime.now(timezone.utc).isoformat(),
        'data_source': BASE,
        'date_span_requested': None,
        'ports': {name: {'bbox_wgs84': bbox} for name, bbox in PORTS.items()},
        'screening': {'dcpa_max_m': 926, 'tcpa_range_seconds': [0, 360],
                      'sample_step_seconds': 30,
                      'likely_label': 'Transparent evidence score 8/8 with close-pass, imminent CPA, maneuver and coverage gates; human review still required.'},
        'limitations': [
            'AIS evidence cannot confirm that a near miss occurred; labels prioritize human review.',
            'One daily AIS file is analyzed at a time; midnight encounters may be incomplete.',
            'The three boxes are fixed geographic study boundaries and can be changed in the script.',
            'Only files linked by NOAA daily CSV year indexes are included; missing days are not inferred.',
            'A full 2016-to-present run takes weeks with the default five-minute inter-day pause and uses substantial download bandwidth.'
        ],
        'completed_day_count': len({r['date'] for r in daily}),
        'ports_day_rows': len(daily),
        'total_potential_events': sum(int(r.get('potential_events') or 0) for r in daily),
        'total_likely_for_human_review': sum(int(r.get('likely_for_human_review') or 0) for r in daily),
        'candidate_review_rows': len(all_candidates),
    }
    config = report_dir / 'run_config.json'
    if config.exists():
        totals['date_span_requested'] = json.loads(config.read_text(encoding='utf-8'))['date_span_requested']
    temp = report_dir / 'report_summary.json.part'
    temp.write_text(json.dumps(totals, indent=2) + '\n', encoding='utf-8')
    publish_report(temp, report_dir / 'report_summary.json')
    latest = max((row['date'] for row in daily), default=None)
    table_rows = []
    for row in daily:
        if row['date'] != latest:
            continue
        port = escape(row['port'])
        replay = f"daily/{escape(latest)}/{port}/event_dashboard.html"
        table_rows.append(
            f'<tr><td><a href="{replay}">{port.replace("_", " ")}</a></td>'
            f'<td>{int(row["potential_events"]):,}</td>'
            f'<td>{int(row["likely_for_human_review"]):,}</td></tr>'
        )
    progress = report_dir / 'progress.html'
    temp = progress.with_suffix('.html.part')
    temp.write_text(f"""<!doctype html>
<html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="60">
<title>AIS processing progress</title>
<style>
body{{font:16px/1.6 system-ui;margin:40px auto;padding:0 20px;max-width:900px;
background:#102437;color:#eef7ff}} a{{color:#8de9db}}
table{{border-collapse:collapse;width:100%}}th,td{{padding:10px;text-align:left;
border-bottom:1px solid #476278}} small{{color:#b9cfdf}}
</style>
<h1>AIS processing progress</h1>
<p><strong>{totals['completed_day_count']:,}</strong> completed days ·
<strong>{totals['total_potential_events']:,}</strong> screened encounters ·
<strong>{totals['total_likely_for_human_review']:,}</strong> review candidates</p>
<h2>Latest completed AIS date</h2><p>{escape(latest or 'No completed days yet')}</p>
<table><thead><tr><th>Port replay</th><th>Screened encounters</th>
<th>Review candidates</th></tr></thead><tbody>{''.join(table_rows)}</tbody></table>
<p><a href="daily_summary.csv">Full daily summary</a></p>
<h2>Run log</h2>
<p><a href="progress.log">Open full progress log</a></p>
<iframe title="AIS run log" src="progress.log"
style="width:100%;height:320px;background:white;border:0"></iframe>
<small>Generated {escape(totals['generated_utc'])}. Refreshes every minute.
Counts come from completed daily reports.</small></html>
""", encoding='utf-8')
    publish_report(temp, progress)


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--start-date', type=date.fromisoformat, default=date(2016, 1, 1))
    p.add_argument('--end-date', type=date.fromisoformat, default=date.today(),
                   help='Last date to look for; defaults to today (only published files are processed)')
    p.add_argument('--report-dir', type=Path, default=Path('historical_near_miss_report'))
    p.add_argument('--work-dir', type=Path, default=Path('ais_batch_work'),
                   help='Temporary working directory; each day is removed after analysis')
    p.add_argument('--pause-seconds', type=int, default=300,
                   help='Delay between processed days; default 300 seconds (5 minutes)')
    p.add_argument('--max-days', type=int,
                   help='Optional cap for a pilot run; omit to process every available day in range')
    p.add_argument('--dry-run', action='store_true', help='List available dates without downloading AIS files')
    p.add_argument('--cron', action='store_true', help='Pace API calls and stop on the first failed day')
    p.add_argument('--request-gap-seconds', type=float, default=5)
    p.add_argument('--node', help='Optional Node.js path when Python zstandard is unavailable')
    p.add_argument('--output-format', choices=('legacy', 'compact'), default='legacy')
    p.add_argument('--study-days', type=int, help='Optional cap on completed study dates')
    p.add_argument('--work-reserve-bytes', type=int)
    p.add_argument('--report-reserve-bytes', type=int)
    p.add_argument('--retained-limit-bytes', type=int, help='Optional retained-output size limit')
    p.add_argument('--cache-limit-bytes', type=int, default=2_000_000_000)
    p.add_argument('--retain-audit-candidates', action='store_true')
    return p


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    if args.start_date > args.end_date:
        raise ValueError('--start-date must be on or before --end-date')
    if args.pause_seconds < 0 or (args.max_days is not None and args.max_days <= 0):
        raise ValueError('--pause-seconds must be nonnegative and --max-days positive')
    if args.output_format == 'compact':
        provided = sys.argv[1:] if argv is None else argv
        if not any(value == '--end-date' or value.startswith('--end-date=') for value in provided):
            raise ValueError('Compact mode requires an explicit --end-date')
        if ((args.study_days is not None and args.study_days <= 0) or args.work_reserve_bytes is None or args.work_reserve_bytes <= 0
                or args.report_reserve_bytes is None or args.report_reserve_bytes <= 0
                or (args.retained_limit_bytes is not None and args.retained_limit_bytes <= 0) or args.cache_limit_bytes <= 0):
            raise ValueError('Compact study days, reserves, and retained limit must be positive')
    args.report_dir = args.report_dir.resolve()
    args.work_dir = args.work_dir.resolve()
    args.report_dir.mkdir(parents=True, exist_ok=True)
    args.work_dir.mkdir(parents=True, exist_ok=True)
    if args.cron:
        if not 1 <= args.request_gap_seconds <= 3600:
            raise ValueError("Request gap must be between 1 and 3600 seconds")
        ais_request_policy.configure(args.work_dir / "api_state", args.request_gap_seconds)
        args.max_days = args.max_days or 1
    if args.output_format == 'compact':
        return run_compact(args)
    config_path = args.report_dir / 'run_config.json'
    config = {'start_date': args.start_date.isoformat(), 'end_date': args.end_date.isoformat(),
              'date_span_requested': [args.start_date.isoformat(), args.end_date.isoformat()],
              'pause_seconds': args.pause_seconds, 'ports': PORTS,
              'screening': {'dcpa_max_m': 92.6, 'tcpa_max_seconds': 360}}
    if config_path.exists():
        prior = json.loads(config_path.read_text(encoding='utf-8'))
        if prior.get('output_format') == 'compact':
            raise ValueError('Choose a legacy report directory for legacy output')
        if prior.get('start_date') != config['start_date'] or (prior.get('end_date') != config['end_date'] and
                (not args.cron or config['end_date'] < prior.get('end_date', ''))):
            raise ValueError(f'{config_path} belongs to a different date range; choose another --report-dir')
    if not config_path.exists() or args.cron:
        config_temp = config_path.with_suffix('.json.part')
        config_temp.write_text(json.dumps(config, indent=2) + '\n', encoding='utf-8')
        publish_report(config_temp, config_path)

    index_cache = args.work_dir / "api_state" if args.cron else None
    log_progress(args.report_dir, f'Run started for {args.start_date} through {args.end_date}')
    try:
        links = available_days(args.start_date, args.end_date, index_cache)
    except (ais_request_policy.DeferredRequest, OSError, ValueError) as exc:
        log_progress(args.report_dir, f'FAILED during NOAA index lookup: {type(exc).__name__}: {exc}')
        rebuild_reports(args.report_dir)
        print(exc, file=sys.stderr, flush=True)
        return 1
    daily_root = args.report_dir / 'daily'
    daily_root.mkdir(parents=True, exist_ok=True)
    completed = {date.fromisoformat(p.parent.name) for p in daily_root.glob('*/summary.json')
                 if re.fullmatch(r'\d{4}-\d{2}-\d{2}', p.parent.name)}
    pending = [(d, url) for d, url in links.items() if d not in completed]
    if args.max_days:
        pending = pending[:args.max_days]
    print(f'NOAA files available: {len(links):,}; already complete: {len(completed):,}; '
          f'to process this run: {len(pending):,}.', flush=True)
    if args.dry_run:
        for day, url in pending:
            print(f'{day.isoformat()}  {url}')
        return 0

    failures = 0
    for index, (day, url) in enumerate(pending, 1):
        day_target = daily_root / day.isoformat()
        log_progress(args.report_dir, f'{day} processing started')
        print(f'[{index}/{len(pending)}] Processing {day.isoformat()}', flush=True)
        try:
            with tempfile.TemporaryDirectory(prefix=f'ais_{day.isoformat()}_', dir=args.work_dir) as temp_name:
                temp = Path(temp_name)
                ais = temp / f'ais-{day.isoformat()}.csv.zst'
                adjacent_sources = {}
                def adjacent(other_day):
                    source_date = other_day.isoformat()
                    if source_date in adjacent_sources:
                        source = adjacent_sources[source_date]
                        return temp / f'ais-{source_date}.csv.zst' if source['available'] else None
                    other_url = links.get(other_day)
                    if not other_url:
                        log_progress(args.report_dir, f'{day} warning: adjacent AIS unavailable for {other_day}')
                        other_url = available_days(other_day, other_day, index_cache).get(other_day)
                    if not other_url:
                        print(f'Adjacent AIS unavailable for {other_day}', flush=True)
                        adjacent_sources[source_date] = {'available': False}
                        return None
                    target = temp / f'ais-{other_day}.csv.zst'
                    source = download(other_url, target)
                    adjacent_sources[source_date] = {'available': True, **source}
                    log_progress(args.report_dir, f'{day} downloaded adjacent AIS for {other_day}')
                    return target

                provenance = download(url, ais)
                log_progress(args.report_dir, f'{day} downloaded AIS ({provenance["compressed_bytes"]:,} bytes)')
                print(f"  Downloaded {provenance['compressed_bytes']:,} bytes; screening three ports.", flush=True)
                with tempfile.TemporaryDirectory(prefix=f'.{day.isoformat()}_staging_', dir=daily_root) as stage_name:
                    stage = Path(stage_name)
                    port_results = []
                    for port, bbox in PORTS.items():
                        print(f'  {port}:', flush=True)
                        result = analyze_port(day, port, bbox, ais, stage, args.node, adjacent)
                        port_results.append(result)
                        source_report = stage / port / 'environment_sources.json'
                        if source_report.exists():
                            environment = json.loads(source_report.read_text(encoding='utf-8'))
                            for error in environment.get('errors', []):
                                log_progress(args.report_dir, f'{day} {port} environmental warning: {error}')
                        log_progress(args.report_dir, f'{day} {port} processing completed')
                    (stage / 'summary.json').write_text(json.dumps({
                        'date': day.isoformat(), 'source': provenance,
                        'adjacent_sources': adjacent_sources,
                        'file_deleted_after_processing': True, 'ports': port_results,
                    }, indent=2) + '\n', encoding='utf-8')
                    if day_target.exists():
                        raise FileExistsError(f'Result directory already exists: {day_target}')
                    # OneDrive and Windows security software can deny directory
                    # renames even when creating files is allowed. Copy the
                    # compact results, and use summary.json as the completion marker.
                    if args.cron:
                        stage.rename(day_target)
                    else:
                        shutil.copytree(stage, day_target)
            # The TemporaryDirectory scope above removes the compressed AIS file.
            rebuild_reports(args.report_dir)
            log_progress(args.report_dir, f'{day} SUCCESS: reports published and temporary AIS cleaned up')
            likely = sum(r['likely_for_human_review'] for r in port_results)
            events = sum(r['potential_events'] for r in port_results)
            print(f'  Done: {events} potential events; {likely} likely-labels for review. '
                  'Daily AIS file deleted.', flush=True)
        except KeyboardInterrupt:
            log_progress(args.report_dir, f'{day} interrupted')
            print('\nInterrupted. Current day will be retried on the next run.', file=sys.stderr)
            rebuild_reports(args.report_dir)
            return 130
        except Exception as exc:
            failures += 1
            log_progress(args.report_dir, f'{day} FAILED: {type(exc).__name__}: {exc}')
            print(f'  FAILED {day.isoformat()}: {type(exc).__name__}: {exc}', file=sys.stderr, flush=True)
            if args.cron:
                break
        if index < len(pending) and args.pause_seconds:
            print(f'Waiting {args.pause_seconds} seconds before the next day.', flush=True)
            time.sleep(args.pause_seconds)
    rebuild_reports(args.report_dir)
    status = 'FAILED' if failures else 'SUCCESS' if pending else 'NO WORK'
    log_progress(args.report_dir, f'Run finished: {status}; failed days: {failures}')
    print(f"Finished this run. Failures: {failures}. Reports: {args.report_dir}", flush=True)
    return 1 if failures else 0


if __name__ == '__main__':
    raise SystemExit(main())


