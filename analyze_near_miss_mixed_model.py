"""Fit an exploratory Poisson mixed model to complete AIS port-hours."""
import argparse
import json
import sqlite3
from pathlib import Path

import numpy as np
import pandas as pd
from statsmodels.genmod.bayes_mixed_glm import PoissonBayesMixedGLM

from ais_event_dashboard import rectangle_area_sq_km


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('report', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    db = sqlite3.connect((args.report / 'study.sqlite').resolve().as_uri() + '?mode=ro', uri=True)
    traffic = pd.read_sql_query('SELECT t.*, p.bbox_json FROM traffic_hour t JOIN port_day p USING(ais_date,port)', db)
    wind = pd.read_sql_query("SELECT ais_date, port, hour, avg(speed_mps) AS wind FROM environment_hour WHERE measurement='modeled_wind' GROUP BY ais_date,port,hour", db)
    contexts = pd.read_sql_query('SELECT * FROM port_day_context', db)
    tide = []
    for row in contexts.itertuples(index=False):
        for point in (json.loads(row.context_json).get('tide') or {}).get('predictions', []):
            tide.append((row.ais_date, row.port, int(pd.Timestamp(point['utc']).timestamp()), point.get('height_m')))
    tide = pd.DataFrame(tide, columns=['ais_date', 'port', 'hour', 'tide'])
    events = pd.read_sql_query("SELECT ais_date, port, first_flag_utc FROM encounter WHERE classification IN ('likely_near_miss_for_human_review','elevated_priority_candidate')", db)
    events['hour'] = pd.to_datetime(events.first_flag_utc, utc=True).map(lambda t: int(t.timestamp()) // 3600 * 3600)
    counts = events.groupby(['ais_date', 'port', 'hour']).size().rename('count').reset_index()
    data = traffic.merge(wind, on=['ais_date','port','hour'], how='left', validate='one_to_one')
    data = data.merge(tide, on=['ais_date','port','hour'], how='left', validate='one_to_one')
    data = data.merge(counts, on=['ais_date','port','hour'], how='left', validate='one_to_one')
    data['count'] = data['count'].fillna(0).astype(int)
    data['density'] = (data.unique_moving + data.unique_anchored) / data.bbox_json.map(lambda x: rectangle_area_sq_km(json.loads(x)))
    data['month'] = data.ais_date.str[:7]
    dates = pd.to_datetime(data.ais_date)
    data['trend'] = (dates - dates.min()).dt.days / 365.25
    data['sin_hour'] = np.sin(2*np.pi*(data.hour // 3600 % 24)/24)
    data['cos_hour'] = np.cos(2*np.pi*(data.hour // 3600 % 24)/24)
    total = len(data)
    data = data.dropna(subset=['wind', 'tide', 'density']).copy()
    for col in ['wind','tide','density']:
        data[col+'_z'] = (data[col] - data[col].mean()) / data[col].std()
    model = PoissonBayesMixedGLM.from_formula('count ~ wind_z + tide_z + density_z + C(port) + trend + sin_hour + cos_hour', {'month': '0 + C(month)'}, data, vcp_p=0.5, fe_p=2)
    np.random.seed(42)
    fit = model.fit_vb(verbose=False)
    if not fit.optim_retvals.get('success', False):
        raise RuntimeError('Variational fit failed: ' + str(fit.optim_retvals))
    mu = np.exp(model.exog @ fit.fe_mean + model.exog_vc @ fit.vc_mean)
    dispersion = np.sum((data['count'].to_numpy() - mu)**2 / mu) / (len(data) - len(fit.fe_mean))
    lines = ['# AIS port-hour mixed model', '', 'Exploratory Poisson generalized linear mixed model; variational Bayesian fit.', '',
             f'Complete port-hours: {len(data):,} of {total:,}; events in complete hours: {data["count"].sum():,} of {len(events):,}; months: {data.month.nunique()}; dates: {data.ais_date.min()} to {data.ais_date.max()}.',
             'Outcome: number of review-classified events by first-flag UTC hour. Fixed effects: port, linear time trend, cyclic UTC hour, wind, predicted tide and traffic density. Random intercept: calendar month shared across ports. Each unit is one hour.', '',
             '| Predictor | Mean | SD | Rate ratio per SD | Approximate 95% interval |', '|---|---:|---:|---:|---:|']
    for col in ['wind','tide','density']:
        i = model.exog_names.index(col+'_z'); b = fit.fe_mean[i]; se = fit.fe_sd[i]
        lines.append(f'| {col} | {data[col].mean():.4f} | {data[col].std():.4f} | {np.exp(b):.3f} | {np.exp(b-1.96*se):.3f}–{np.exp(b+1.96*se):.3f} |')
    lines += ['', 'Wind is m/s; tide is metres relative to MLLW at the port station; density is unique moving plus anchored vessels per km² inside the port rectangle.',
              f'Month random-intercept SD (exp of mean log SD): {np.exp(fit.vcp_mean[0]):.3f}; Pearson dispersion: {dispersion:.3f}.',
              'Intervals are approximate variational posterior intervals, not frequentist confidence intervals. Numerical overflow warnings may occur during optimizer trial steps even when the final fit reports convergence. This observational model does not establish causation. It counts screened candidates rather than confirmed incidents; vessel density also affects the number of possible vessel pairs. Serial dependence, overdispersion, station differences, missing conditions, changing AIS coverage and repeated encounters may make uncertainty wider than shown. Rectangles do not independently verify distance from berths.', '']
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text('\n'.join(lines), encoding='utf-8')
    print('\n'.join(lines))


if __name__ == '__main__':
    main()
