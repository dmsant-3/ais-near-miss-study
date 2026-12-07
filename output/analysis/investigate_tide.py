"""Analyze hourly tide height against AIS review counts using the saved study."""
import json
import sqlite3
from pathlib import Path

import numpy as np
import pandas as pd
import statsmodels.api as sm
import statsmodels.formula.api as smf

DATABASE = Path('historical_no_moored_near_miss_report/study.sqlite')
with sqlite3.connect(f'file:{DATABASE}?mode=ro', uri=True) as db:
    traffic = pd.read_sql_query('select * from traffic_hour', db)
    encounters = pd.read_sql_query("""select ais_date,port,first_flag_utc from encounter
        where classification in ('likely_near_miss_for_human_review','elevated_priority_candidate')""", db)
    contexts = db.execute('select ais_date,port,context_json from port_day_context').fetchall()

predictions = []
stations = {}
for day, port, payload in contexts:
    tide = json.loads(payload).get('tide') or {}
    if tide.get('datum') != 'MLLW':
        continue
    station = tide.get('station_id')
    stations.setdefault(port, {})[station] = tide.get('station_name')
    for point in tide.get('predictions', []):
        height = point.get('height_m')
        if height is None or not np.isfinite(float(height)):
            continue
        tick = pd.Timestamp(point['utc']).timestamp()
        if tick % 3600:
            continue
        predictions.append(dict(ais_date=day, port=port, hour=int(tick), tide=float(height),
                                station=station))
tides = pd.DataFrame(predictions)
encounters['hour'] = pd.to_datetime(encounters.first_flag_utc, utc=True).map(
    lambda value: int(value.timestamp())//3600*3600)
counts = encounters.groupby(['ais_date','port','hour']).size().rename('count').reset_index()
data = traffic.merge(tides,on=['ais_date','port','hour'],how='left',validate='one_to_one')
data = data.merge(counts,on=['ais_date','port','hour'],how='left',validate='one_to_one')
data['count'] = data['count'].fillna(0)
data['ships'] = data.unique_moving + data.unique_anchored
data['month'] = data.ais_date.str[:7]
data['hour_utc'] = (data.hour//3600%24).astype(int)
results = []
for port, full in data.groupby('port'):
    part = full.dropna(subset=['tide']).copy()
    fits = []
    for formula in ['count ~ tide + C(month) + C(hour_utc)',
                    'count ~ tide + ships + C(month) + C(hour_utc)']:
        if part.station.nunique() > 1:
            formula += ' + C(station)'
        fit = smf.glm(formula,data=part,family=sm.families.Poisson()).fit(
            cov_type='cluster',cov_kwds={'groups':part.ais_date})
        interval = np.exp(fit.conf_int().loc['tide'])
        fits.append(dict(formula=formula,rr_per_metre=float(np.exp(fit.params['tide'])),
                         lower=float(interval.iloc[0]),upper=float(interval.iloc[1]),
                         p=float(fit.pvalues['tide']),
                         dispersion=float(fit.pearson_chi2/fit.df_resid)))
    part['band'] = pd.qcut(part.tide,4,duplicates='drop')
    bands = []
    for band, group in part.groupby('band',observed=True):
        bands.append(dict(band=str(band),hours=len(group),events=int(group['count'].sum()),
                          per_1000_hours=float(1000*group['count'].mean())))
    results.append(dict(port=port,hours_total=len(full),hours_matched=len(part),
                        missing_hours=int(full.tide.isna().sum()),dates=part.ais_date.nunique(),
                        events=int(part['count'].sum()),unmatched_events=int(full.loc[full.tide.isna(),'count'].sum()),
                        minimum_m=float(part.tide.min()),maximum_m=float(part.tide.max()),
                        stations=stations[port],models=fits,bands=bands))
out = Path('output/analysis')
out.mkdir(parents=True,exist_ok=True)
summary = dict(database=str(DATABASE),start=data.ais_date.min(),end=data.ais_date.max(),ports=results)
(out/'tide_near_misses.json').write_text(json.dumps(summary,indent=2),encoding='utf-8')
lines = ['# Tide height and AIS near-miss candidates','',
    'Exploratory per-port Poisson count regressions with date-clustered standard errors.',
    'NOAA predicted tide heights are in metres relative to Mean Lower Low Water (MLLW).',
    'Hourly predictions are matched exactly to the UTC start of each traffic hour. Events are assigned by first flag.',
    'Zero-event traffic hours are retained. Missing tide hours are excluded from models and counted separately.','']
for result in results:
    lines += [f"## {result['port']}",'',
              f"Matched {result['hours_matched']} of {result['hours_total']} hours. "
              f"Missing {result['missing_hours']} hours and {result['unmatched_events']} candidate events. "
              f"Observed {result['events']} candidates in matched hours.",'']
    for fit in result['models']:
        lines += [f"- {fit['formula']}. Rate ratio per metre {fit['rr_per_metre']:.3f} "
                  f"(95% interval {fit['lower']:.3f}–{fit['upper']:.3f}), p={fit['p']:.4g}."]
lines += ['','These results describe candidate counts. Predicted tides omit weather-driven water-level anomalies.',
          'Port-station datums and ranges differ, so estimates are fitted separately by port.',
          'A linear log-count effect per metre is an assumption. Ship counts adjust traffic activity but do not measure pair exposure.',
          'Station distance, unmeasured traffic characteristics, repeated encounters, and temporal dependence limit inference.']
(out/'tide_near_misses.md').write_text('\n'.join(lines)+'\n',encoding='utf-8')
print(json.dumps(summary,indent=2))
