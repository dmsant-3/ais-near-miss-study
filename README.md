# AIS Near-Miss Study

### Exploratory tide analysis

Run the hourly tide-height analysis against the local compact study with
`python output/analysis/investigate_tide.py`, then rebuild the findings PDF with
`python output/analysis/make_congestion_report.py`. Run both commands from the
repository root. The analysis additionally requires `numpy`, `pandas`,
`statsmodels` and `reportlab` in the same Python environment.
It joins saved NOAA predictions to hourly traffic and candidate counts, fits
separate Poisson models per port with date-clustered standard errors, and reports
missing coverage. Generated results and PDFs remain local. The existing congestion
sections in the PDF generator describe the original 451-date analysis and need
updating if the study database changes.

This project uses historical Automatic Identification System (AIS) vessel tracks to screen for possible near collisions in New York/New Jersey, Los Angeles, and Houston. It compares vessels' projected closest approach with their reconstructed separation and maneuver evidence. An eight-point score prioritizes encounters for human review. Confirming an incident requires independent evidence.

The Python batch runner downloads and processes one AIS day at a time. It produces encounter reports, hourly counts of unique moving and anchored vessels, hourly environmental records, and vessel trajectories for replay. The local Node.js dashboard serves the saved replays with playback controls, vessel labels, and wind and current arrows where data is available.

## Dependencies

| Component | Requirements |
|---|---|
| Python batch runner | Python 3.10 or newer. Install `zstandard` to read NOAA's compressed `.csv.zst` files. The remaining Python imports use the standard library. |
| Node.js dashboard | Node.js 18 or newer. The server uses built-in modules, so no `npm install` is needed. Node.js is optional for the Python batch if `zstandard` is installed. |
| Ubuntu scheduling | `cron` runs the schedule and `flock` from `util-linux` prevents overlapping runs. |

Install the Python dependency in a virtual environment:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install zstandard
```

To serve a report after a completed run:

```bash
node ais_dashboard_server.js historical_cron_report
```

Open [the local dashboard](http://127.0.0.1:8765/) on the machine running Node.js.

See the [pipeline guide](AIS_Weather_Pipeline_README.md) for analysis and dashboard usage.

## Compact study output

The compact output mode stores completed dates in SQLite and serves replay data on demand. Choose an explicit study date range and measure scratch requirements on both the work and report volumes before running. Retained study data has no default size cap; the separate environmental response cache remains limited to 2 GB by default.

```bash
.venv/bin/python run_historical_near_miss_study.py \
  --output-format compact --start-date 2016-01-01 --end-date 2016-01-30 \
  --report-dir historical_compact_report --work-dir ais_cron_work \
  --work-reserve-bytes "$WORK_RESERVE_BYTES" --report-reserve-bytes "$REPORT_RESERVE_BYTES"
node ais_dashboard_server.js historical_compact_report
```

The study processes all available dates in its configured range by default, with no retained-output size cap. Optional `--study-days` and `--retained-limit-bytes` arguments can set limits for a direct run; `--max-days` limits one invocation. The compact candidate export includes review-classified candidates and retained replay encounters. Add `--retain-audit-candidates` on the first run to retain other scored rows for audit exports. Use the same settings and report directory when resuming. The dashboard uses the project `.venv` Python when present, falling back to the system Python. Set `AIS_PYTHON` to override the interpreter.

The compact progress page displays up to 30 completed dates per page. Use its year and month menus to filter dates and the previous and next links to move between pages. Each date includes its available ports and export links.

### Official incident reports

Official incident reports can be matched independently of encounter scoring. Download the Coast Guard's closed-investigation spreadsheet from [CGMIX](https://cgmix.uscg.mil/XML/IIRExportSearch.aspx) and/or the full marine JSON export from [NTSB CAROL](https://my.ntsb.gov/); the NTSB summary CSV does not include vessel identities. Install `openpyxl` in the project virtual environment to read the Coast Guard spreadsheet. Obtain the original NOAA daily AIS files for the dates to check; compact SQLite reports do not retain every AIS observation.

For example, in Windows PowerShell (repeat `--ais-file` for additional dates):

```powershell
.\.venv\Scripts\python.exe -m pip install openpyxl
.\.venv\Scripts\python.exe match_official_incidents.py --uscg-xlsx .incident_sources\uscg.xlsx --ntsb-json .incident_sources\ntsb.json --ais-file .incident_sources\ais-2026-06-03.csv.zst --report-dir historical_compact_no_tugs_report
```

The report folder receives `official_incident_matches.json`; reload the progress page to see bold, colored official-report links and their evidence. The matching scan uses a normalized exact vessel name or a reported seven-digit identifier matching AIS IMO, a reported incident location within a study port, and an AIS position within 2 nautical miles. NTSB observations must also be within two hours of the reported UTC time. Coast Guard export times have no specified time zone, so matching uses the same calendar date without a time-of-day test. A reported identifier is not necessarily an IMO number, names can be reused, and locations or times may be imprecise: these are possible matches requiring review, not verified incident identifications. The date restriction can miss matches across midnight. Records without usable vessel names and coordinates, incidents outside the study port boundaries, unsearched dates, open Coast Guard investigations, and cases absent from the downloaded exports cannot be matched. Coast Guard search date filters may refer to investigation dates rather than incident dates. The sidecar records source and AIS checksums per processed date and agency; rerunning replaces matches only for the supplied agencies and dates.

In an encounter review, the vessel legend links each involved vessel to its VesselFinder page by MMSI. VesselFinder data is external and may reflect more recent vessel information than the historical encounter.

The replay map loads current geographic tiles from OpenStreetMap in the browser; an internet connection is needed for the basemap. Tracks and environmental observations still come from the historical study. If tiles are unavailable, the replay uses a plain background.

The cron wrapper defaults to compact output, dates `2016-01-01` through `2026-10-31`, a 20 GB work reserve, and a 5 GB report reserve. It processes available, unfinished dates in reverse chronological order, starting with the latest available date on or before October 31, 2026. There is no total study-date or retained-output size limit. The default report directory is `historical_no_moored_near_miss_report`, so results screened without the former moored-ship condition cannot mix with prior output. Run `node ais_dashboard_server.js` from the project folder to open it; until that report is initialized, the dashboard falls back to earlier compact reports. Pass another report folder as an argument to view it instead. These reserves are starting values, not measurements of your server; measure scratch requirements before unattended use and override `AIS_WORK_RESERVE_BYTES` and `AIS_REPORT_RESERVE_BYTES` as needed. The wrapper also accepts `AIS_START_DATE`, `AIS_END_DATE`, `AIS_REPORT_DIR` and `AIS_WORK_DIR`. Set `AIS_OUTPUT_FORMAT=legacy` to select legacy output.

### Expert-revised study profile

New acquisition uses the supplied study squares: NY/NJ `40°18'–40°27' N, 073°48'–073°40' W`; Houston `29°00'–29°18' N, 094°42'–094°12' W`; and Long Beach `33°32'–33°40' N, 118°18'–118°06' W`. The detector screen is predicted DCPA at or below **0.05 nautical mile (92.6 m)**. This follows the nautical-mile conversion; it deliberately does not use the conflicting “926 m” figure in the recommendation.

These rectangles define the intended offshore study areas. The geographic filter does not independently check berth locations or whether a vessel is mooring, so the absence of berth-related encounters cannot be established from the rectangle filter alone. Verify individual cases against nautical geography and vessel tracks when that distinction matters.

For an event to receive the `likely_near_miss_for_human_review` label, it must have the strong close-approach, positive-TCPA, maneuver and track-coverage evidence already required by the transparent score, and it must occur outside civil twilight. This is still a review priority, never a confirmed incident. Similar vessel headings are not an exclusion: a close pass with a meaningful speed difference can receive overtaking evidence, while the underlying CPA/TCPA detector retains it as a potential event regardless of heading similarity.

Hourly traffic density is the count of unique non-excluded moving plus anchored ships inside the applicable expert rectangle, divided by that rectangle's spherical-surface area in square kilometres. It is shown in replay details and included in both compact and legacy hourly-traffic CSV exports.

The original AIS `VesselType` transmission is the free, auditable vessel-type source. It excludes AIS pilot vessels (code 50), tugs/towing vessels (codes 31, 32 and 52), explicit barge codes, and the known tug Captain Fayra. This avoids scraping VesselFinder, which has no suitable free API. Type broadcasts can be missing or wrong, so their raw values and vessel names remain in the evidence. In addition, an otherwise eligible event is excluded as tug assistance when a type-coded tug stays within 185.2 m of either vessel, both are making at least 1 knot, their speeds differ by no more than 2 knots and courses by no more than 20°, continuously for at least three minutes.

Each port/date now collects civil dawn/dusk and sunrise/sunset from the US Naval Observatory, plus hourly NOAA CO-OPS predicted tide heights at the nearest water-level station in metres relative to MLLW. Event evidence and the dashboard show the darkness result and interpolated tide. The complete per-port/day response and any acquisition error are retained in SQLite `port_day_context` for audit. Missing solar data prevents the event from receiving the likely label; missing tide data is displayed as unavailable. Reprocess dates into `historical_no_moored_near_miss_report` to use this profile—earlier reports are intentionally not made compatible or rewritten.

Tugboat, towing and explicit barge AIS types are excluded from review candidates, replay tracks and hourly traffic. Captain Fayra is also excluded by its normalized name or MMSI `338547847` because its AIS type may not identify it as a tug ([AIS-catcher identity](https://www.aiscatcher.org/ship/details/338547847); [NOAA vessel type codes](https://coast.noaa.gov/data/marinecadastre/ais/VesselTypeCodes2018.pdf)). Type identification depends on the transmitted data; an unknown or incorrect type cannot always be recognized. Detector totals and exclusion totals still include excluded encounters for audit. Previously generated reports are not rewritten: reprocess their dates in a new report to apply this rule. If `AIS_REPORT_DIR` is set in cron, point it to a new directory for the updated scoring rules.

The detector no longer uses navigation-status `5` moored AIS reports to exclude encounters near docks. A vessel can be included when it otherwise meets the DCPA/TCPA and evidence rules, including near a dock. For an older compact report, initialize it with matching options and `--dry-run`, then run `.venv/bin/python migrate_legacy_ais_day.py historical_cron_report historical_compact_report 2016-01-01 --report-reserve-bytes "$REPORT_RESERVE_BYTES"`. The importer checks recorded source metadata, all three port summaries, hourly traffic and replay tracks before committing. It assigns replay samples to recorded source dates by their UTC timestamps. The importer does not re-download or hash the original AIS files. Dates without the required source checksums or hourly files need the original AIS sources or a separately verified archive. The legacy files remain in place.

Pass `--retain-audit-candidates` to the importer when that option was enabled for the compact report.

## Ubuntu cron

Install as a regular user. Push the updated source to GitHub before cloning it on the server. Use Python 3.10 or newer.

```bash
sudo apt update
sudo apt install git python3-venv cron util-linux
sudo systemctl enable --now cron
git clone https://github.com/dmsant-3/ais-near-miss-study.git ~/ais-near-miss-study
cd ~/ais-near-miss-study
python3 -m venv .venv
.venv/bin/python -m pip install zstandard
```

Run `/bin/sh ./run_cron.sh` once to verify installation. Then open your user crontab with `crontab -e` and add:

```cron
*/15 * * * * /bin/sh "$HOME/ais-near-miss-study/run_cron.sh" >> "$HOME/ais-near-miss-study/cron.log" 2>&1
```

This attempts up to one day every 15 minutes, in the server's timezone. Completed days are skipped. A failure stops the batch, and the next run retries the unfinished day from the beginning. Keep the same compact date range, report directory, and work directory across runs; choose a new report directory for a different range. The legacy end date advances automatically. Run the same wrapper for manual retries to avoid overlap.

Cron mode spaces requests to each host by at least five seconds and caches NOAA indexes for one day for the current year and seven days for prior years. HTTP 429 pauses requests to the affected host for at least an hour. Temporary HTTP or connection failures pause for at least 15 minutes. A longer Retry-After value takes precedence, and cooldowns persist between runs. Missing observations can still appear as gaps. The schedule is intentionally slow for a multi-year backfill.
