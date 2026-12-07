"""Explore wind speed and AIS review-candidate counts by port-hour."""
import argparse
import sqlite3
from pathlib import Path

import numpy as np
import pandas as pd
from statsmodels.genmod.bayes_mixed_glm import PoissonBayesMixedGLM


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('report', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--port', choices=['Port_of_Houston', 'Port_of_LA', 'Port_of_NY_NJ'])
    args = parser.parse_args()
    with sqlite3.connect((args.report / 'study.sqlite').resolve().as_uri() + '?mode=ro', uri=True) as db:
        hours = pd.read_sql_query('SELECT ais_date,port,hour FROM traffic_hour', db)
        wind = pd.read_sql_query("SELECT ais_date,port,hour,avg(speed_mps) AS wind FROM environment_hour WHERE measurement='modeled_wind' GROUP BY ais_date,port,hour", db)
        events = pd.read_sql_query("SELECT ais_date,port,first_flag_utc FROM encounter WHERE classification IN ('likely_near_miss_for_human_review','elevated_priority_candidate')", db)
    events['hour'] = pd.to_datetime(events.first_flag_utc, utc=True).map(lambda t: int(t.timestamp()) // 3600 * 3600)
    counts = events.groupby(['ais_date','port','hour']).size().rename('count').reset_index()
    data = hours.merge(wind, on=['ais_date','port','hour'], how='left', validate='one_to_one').merge(counts, on=['ais_date','port','hour'], how='left', validate='one_to_one')
    data['count'] = data['count'].fillna(0).astype(int)
    if args.port:
        data = data[data.port == args.port].copy()
        events = events[events.port == args.port]
    total = len(data)
    data = data.dropna(subset=['wind']).copy()
    data['month'] = data.ais_date.str[:7]
    mean, sd = data.wind.mean(), data.wind.std()
    data['wind_z'] = (data.wind - mean) / sd
    random_effects = {'month': '0 + C(month)'}
    if not args.port:
        random_effects['port'] = '0 + C(port)'
    model = PoissonBayesMixedGLM.from_formula('count ~ wind_z', random_effects, data, vcp_p=0.5, fe_p=2)
    np.random.seed(42)
    fit = model.fit_vb()
    if not fit.optim_retvals.get('success', False):
        raise RuntimeError('Mixed model failed to converge')
    i = model.exog_names.index('wind_z')
    b, se = fit.fe_mean[i], fit.fe_sd[i]
    mu = np.exp(model.exog @ fit.fe_mean + model.exog_vc @ fit.vc_mean)
    dispersion = np.sum((data['count'].to_numpy() - mu)**2 / mu) / (len(data) - len(fit.fe_mean))
    data['band'] = pd.cut(data.wind, [0, 3, 6, 9, 12, np.inf], right=False, include_lowest=True, labels=['0–<3', '3–<6', '6–<9', '9–<12', '12+'])
    groups = data.groupby('band', observed=False)['count'].agg(['size','sum'])
    grouping = 'calendar month' if args.port else 'port and calendar month'
    lines = [f'# Wind speed and AIS review candidates: {args.port or "all ports"}', '',
             f'Poisson mixed model, wind as the sole fixed predictor; random intercepts for {grouping}. Port-hours: {len(data):,}/{total:,}; candidates: {data["count"].sum():,}/{len(events):,}.',
             f'Wind mean {mean:.3f} m/s; SD {sd:.3f} m/s. Rate ratio per 1 m/s: {np.exp(b/sd):.3f} (approximate 95% posterior interval {np.exp((b-1.96*se)/sd):.3f}–{np.exp((b+1.96*se)/sd):.3f}). Pearson dispersion: {dispersion:.3f}.', '',
             '| Wind speed (m/s) | Port-hours | Candidates | Candidates per 1,000 port-hours |', '|---|---:|---:|---:|']
    for name, row in groups.iterrows():
        rate = row['sum'] / row['size'] * 1000 if row['size'] else float('nan')
        lines.append(f'| {name} | {int(row["size"]):,} | {int(row["sum"]):,} | {rate:.1f} |')
    lines.extend(['', 'Bands are unadjusted descriptive rates. Candidates include elevated-priority and likely-for-review classifications, not confirmed near misses or collisions. Wind is hourly modeled wind, not gusts. Random-effect assumptions and the small number of ports limit inference. The model does not adjust for traffic volume, time of day or other confounders. Overdispersion, temporal dependence and variational approximation can make intervals too narrow; optimizer trial steps may generate numerical warnings. Association is not causation.', ''])
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text('\n'.join(lines), encoding='utf-8')
    print('\n'.join(lines))


if __name__ == '__main__':
    main()
