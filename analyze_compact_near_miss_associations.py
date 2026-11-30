#!/usr/bin/env python3
"""Analyze whether compact-study review events vary with weather and traffic.

This reads the SQLite report without modifying it.  It writes a portable SVG
scatterplot and a Markdown statistical summary to the requested output folder.
"""
from __future__ import annotations

import argparse
import csv
from dataclasses import dataclass
from datetime import datetime, timezone
import math
from pathlib import Path
import random
import sqlite3


PORT_COLORS = {'Port_of_NY_NJ': '#2a6fdb', 'Port_of_LA': '#e07a24', 'Port_of_Houston': '#198754'}
PREDICTORS = (('mean_wind_mps', 'Mean modeled wind (m/s)'),
              ('mean_wave_height_m', 'Mean wave height (m)'),
              ('mean_moving_ships', 'Mean moving ships per hour'))


def mean(values):
    return sum(values) / len(values)


def ranks(values):
    order = sorted(enumerate(values), key=lambda item: item[1])
    result = [0.0] * len(values)
    position = 0
    while position < len(order):
        end = position + 1
        while end < len(order) and order[end][1] == order[position][1]:
            end += 1
        rank = (position + 1 + end) / 2
        for index, _ in order[position:end]:
            result[index] = rank
        position = end
    return result


def correlation(x, y):
    x_mean, y_mean = mean(x), mean(y)
    x_delta = [item - x_mean for item in x]
    y_delta = [item - y_mean for item in y]
    denominator = math.sqrt(sum(item * item for item in x_delta) * sum(item * item for item in y_delta))
    return sum(a * b for a, b in zip(x_delta, y_delta)) / denominator if denominator else 0.0


def permutation_p(x, y, observed, trials=10_000):
    """Two-sided randomization p value for a descriptive Spearman correlation."""
    generator = random.Random(20261130)
    shuffled = list(y)
    extreme = 0
    for _ in range(trials):
        generator.shuffle(shuffled)
        if abs(correlation(x, shuffled)) >= abs(observed):
            extreme += 1
    return (extreme + 1) / (trials + 1)


def solve(matrix, values):
    """Solve a small square system by Gauss-Jordan elimination."""
    augmented = [list(row) + [value] for row, value in zip(matrix, values)]
    size = len(values)
    for column in range(size):
        pivot = max(range(column, size), key=lambda row: abs(augmented[row][column]))
        if abs(augmented[pivot][column]) < 1e-12:
            raise ValueError('Predictors are collinear')
        augmented[column], augmented[pivot] = augmented[pivot], augmented[column]
        divisor = augmented[column][column]
        augmented[column] = [item / divisor for item in augmented[column]]
        for row in range(size):
            if row == column:
                continue
            factor = augmented[row][column]
            augmented[row] = [a - factor * b for a, b in zip(augmented[row], augmented[column])]
    return [row[-1] for row in augmented]


def inverse(matrix):
    size = len(matrix)
    return [solve(matrix, [1 if row == column else 0 for row in range(size)]) for column in range(size)]


def poisson_quasi(rows):
    """Poisson IRLS with a quasi-Poisson standard-error adjustment.

    Predictor effects are per one standard deviation and include port fixed effects.
    The quasi adjustment accounts for observed count over-dispersion but does not
    make this observational association a causal estimate.
    """
    names = ['intercept', 'Port_of_LA', 'Port_of_NY_NJ'] + [name for name, _ in PREDICTORS]
    scales = {name: (mean([row[name] for row in rows]),
                     math.sqrt(mean([(row[name] - mean([item[name] for item in rows])) ** 2 for row in rows])))
              for name, _ in PREDICTORS}
    design = []
    outcome = []
    for row in rows:
        design.append([1.0, float(row['port'] == 'Port_of_LA'), float(row['port'] == 'Port_of_NY_NJ')] +
                      [(row[name] - scales[name][0]) / scales[name][1] for name, _ in PREDICTORS])
        outcome.append(float(row['likely_events']))
    width = len(names)
    beta = [math.log(max(mean(outcome), 1e-9))] + [0.0] * (width - 1)
    for _ in range(100):
        eta = [sum(value * coefficient for value, coefficient in zip(row, beta)) for row in design]
        fitted = [min(math.exp(max(value, -30)), 1e12) for value in eta]
        normal = [[0.0] * width for _ in range(width)]
        right = [0.0] * width
        for row, observed, expected, linear in zip(design, outcome, fitted, eta):
            working = linear + (observed - expected) / expected
            for i in range(width):
                right[i] += row[i] * expected * working
                for j in range(width):
                    normal[i][j] += row[i] * expected * row[j]
        updated = solve(normal, right)
        if max(abs(a - b) for a, b in zip(updated, beta)) < 1e-9:
            beta = updated
            break
        beta = updated
    eta = [sum(value * coefficient for value, coefficient in zip(row, beta)) for row in design]
    fitted = [math.exp(max(value, -30)) for value in eta]
    normal = [[sum(row[i] * fitted[k] * row[j] for k, row in enumerate(design))
               for j in range(width)] for i in range(width)]
    covariance = inverse(normal)
    dispersion = sum((observed - expected) ** 2 / expected for observed, expected in zip(outcome, fitted)) / (len(rows) - width)
    result = []
    for index, name in enumerate(names):
        standard_error = math.sqrt(max(0.0, covariance[index][index] * dispersion))
        z_score = beta[index] / standard_error if standard_error else 0.0
        p_value = math.erfc(abs(z_score) / math.sqrt(2))
        result.append((name, beta[index], standard_error, math.exp(beta[index]), p_value))
    return result, scales, dispersion


def load_rows(database):
    query = '''
    WITH environment AS (
        SELECT r.ais_date, r.port,
               AVG(CASE WHEN r.measurement='modeled_wind' THEN o.speed_mps END) AS mean_wind_mps,
               AVG(o.wave_height_m) AS mean_wave_height_m,
               COUNT(DISTINCT CASE WHEN o.wave_height_m IS NOT NULL THEN r.hour END) AS wave_hours
        FROM replay_hour r
        JOIN environment_observation o ON o.observation_id=r.observation_id
        GROUP BY r.ais_date, r.port
    ), traffic AS (
        SELECT ais_date, port, AVG(unique_moving) AS mean_moving_ships,
               SUM(unique_moving) AS moving_ship_hours
        FROM traffic_hour GROUP BY ais_date, port
    )
    SELECT p.ais_date, p.port, p.likely_for_human_review AS likely_events,
           p.potential_events, e.mean_wind_mps, e.mean_wave_height_m, e.wave_hours,
           t.mean_moving_ships, t.moving_ship_hours
    FROM port_day p JOIN environment e USING (ais_date, port)
    JOIN traffic t USING (ais_date, port)
    WHERE e.mean_wind_mps IS NOT NULL AND e.mean_wave_height_m IS NOT NULL
      AND t.mean_moving_ships IS NOT NULL
    ORDER BY p.ais_date, p.port
    '''
    connection = sqlite3.connect(f'file:{database}?mode=ro', uri=True)
    connection.row_factory = sqlite3.Row
    try:
        return [dict(item) for item in connection.execute(query)]
    finally:
        connection.close()


def svg_scatter(rows, destination):
    width, height, margin = 1200, 420, 55
    panel_width = (width - margin * 2) / 3
    components = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">',
                  '<style>text{font:13px system-ui;fill:#1e293b}.axis{stroke:#64748b}.grid{stroke:#dbe4ee}.trend{stroke:#1f2937;stroke-width:2}.title{font-weight:700;font-size:16px}</style>',
                  '<rect width="100%" height="100%" fill="white"/>']
    y = [row['likely_events'] for row in rows]
    y_max = max(y) or 1
    for panel, (field, label) in enumerate(PREDICTORS):
        x = [row[field] for row in rows]
        x_min, x_max = min(x), max(x)
        if x_min == x_max:
            x_min -= 1
            x_max += 1
        left = margin + panel * panel_width
        right = left + panel_width - 25
        top, bottom = 55, height - margin
        components += [f'<text class="title" x="{left}" y="25">{label}</text>',
                       f'<line class="axis" x1="{left}" y1="{bottom}" x2="{right}" y2="{bottom}"/>',
                       f'<line class="axis" x1="{left}" y1="{top}" x2="{left}" y2="{bottom}"/>']
        for fraction in (0, .5, 1):
            tick = y_max * fraction
            y_pos = bottom - fraction * (bottom - top)
            components += [f'<line class="grid" x1="{left}" y1="{y_pos}" x2="{right}" y2="{y_pos}"/>',
                           f'<text x="{left - 8}" y="{y_pos + 4}" text-anchor="end">{tick:.0f}</text>']
        slope = correlation(x, y) * (math.sqrt(sum((v - mean(y)) ** 2 for v in y) / len(y)) /
                                   math.sqrt(sum((v - mean(x)) ** 2 for v in x) / len(x)))
        intercept = mean(y) - slope * mean(x)
        line_points = []
        for value in (x_min, x_max):
            x_pos = left + (value - x_min) / (x_max - x_min) * (right - left)
            y_pos = bottom - max(0, min(y_max, intercept + slope * value)) / y_max * (bottom - top)
            line_points.append(f'{x_pos:.1f},{y_pos:.1f}')
        components.append(f'<polyline class="trend" fill="none" points="{" ".join(line_points)}"/>')
        for row in rows:
            x_pos = left + (row[field] - x_min) / (x_max - x_min) * (right - left)
            y_pos = bottom - row['likely_events'] / y_max * (bottom - top)
            components.append(f'<circle cx="{x_pos:.1f}" cy="{y_pos:.1f}" r="2.4" fill="{PORT_COLORS.get(row["port"], "#555")}" fill-opacity=".55"/>')
        components += [f'<text x="{(left + right) / 2}" y="{height - 12}" text-anchor="middle">{x_min:.2g} to {x_max:.2g}</text>']
    components += ['<text x="16" y="210" text-anchor="middle" transform="rotate(-90 16 210)">Daily likely-review events</text>',
                   '<text x="60" y="402" fill="#2a6fdb">● NY/NJ</text><text x="145" y="402" fill="#e07a24">● LA</text><text x="205" y="402" fill="#198754">● Houston</text>', '</svg>']
    destination.write_text('\n'.join(components), encoding='utf-8')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('report_dir', type=Path)
    parser.add_argument('--output-dir', type=Path)
    args = parser.parse_args()
    output = args.output_dir or args.report_dir / 'analysis'
    output.mkdir(parents=True, exist_ok=True)
    rows = load_rows(args.report_dir / 'study.sqlite')
    if len(rows) < 20:
        raise SystemExit('Too few complete port-days for analysis')
    with (output / 'near_miss_weather_traffic_data.csv').open('w', newline='', encoding='utf-8') as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    svg_scatter(rows, output / 'near_miss_weather_traffic_scatter.svg')
    model, scales, dispersion = poisson_quasi(rows)
    summaries = []
    outcome_ranks = ranks([row['likely_events'] for row in rows])
    for name, label in PREDICTORS:
        rho = correlation(ranks([row[name] for row in rows]), outcome_ranks)
        summaries.append((label, rho, permutation_p(ranks([row[name] for row in rows]), outcome_ranks, rho)))
    total_port_days = sqlite3.connect(f'file:{args.report_dir / "study.sqlite"}?mode=ro', uri=True).execute('SELECT COUNT(*) FROM port_day').fetchone()[0]
    predictor_results = {name: values for name, *values in model}
    lines = ['# Compact AIS near-miss association analysis', '',
             f'Generated {datetime.now(timezone.utc).isoformat(timespec="seconds")}.', '',
             '## Data and outcome', '',
             f'- Complete analytic rows: **{len(rows):,} of {total_port_days:,}** port-days.',
             '- Outcome: daily `likely_for_human_review` count (includes elevated-priority candidates).',
             '- Wind: daily mean modeled wind speed. Wave height: mean among available hourly observations. Traffic: daily mean hourly count of moving AIS vessels.',
             '- Each point is a port-day. The scatterplot has a simple unadjusted linear trend solely to aid reading; it is not the count-model fit.', '',
             '## Unadjusted rank associations', '',
             '| Predictor | Spearman rho | 10,000-permutation p value |', '|---|---:|---:|']
    lines += [f'| {label} | {rho:.3f} | {p_value:.4f} |' for label, rho, p_value in summaries]
    lines += ['', '## Adjusted count model', '',
              'Quasi-Poisson regression of daily likely-review events, with port fixed effects. Effects are incidence-rate ratios (IRRs) for a one-standard-deviation increase in each predictor, holding the other listed predictors and port constant. Standard errors are adjusted for over-dispersion; the observations are not assumed independent across dates, so treat the p values as exploratory.', '',
              f'Estimated dispersion: **{dispersion:.2f}**.', '',
              '| Predictor | One-SD change | IRR | 95% Wald CI | p value |', '|---|---:|---:|---:|---:|']
    for name, label in PREDICTORS:
        beta, error, irr, p_value = predictor_results[name]
        lower, upper = math.exp(beta - 1.96 * error), math.exp(beta + 1.96 * error)
        lines.append(f'| {label} | {scales[name][1]:.3g} | {irr:.3f} | {lower:.3f}–{upper:.3f} | {p_value:.4f} |')
    lines += ['', '## Interpretation guardrails', '',
              'This is an observational association analysis, not evidence that wind, waves, or traffic cause an event. Weather and traffic vary together with season, port operations, reporting coverage, and detector behavior. Wave measurements may not represent the exact encounter location. Dock and tug exclusions remain part of the report used here.']
    (output / 'near_miss_weather_traffic_analysis.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')
    print(f'Wrote {output / "near_miss_weather_traffic_scatter.svg"}')
    print(f'Wrote {output / "near_miss_weather_traffic_analysis.md"}')


if __name__ == '__main__':
    main()
