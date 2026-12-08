"""Plotly JSON builders using the copied HUD palette; missing values remain holes."""

import math

from .tokens import AXIS, GRID, GROUND, NEGATIVE, POSITIVE, SECONDARY, SERIES, TERTIARY

PALETTE = (SERIES, SECONDARY, TERTIARY)


def _number(value):
    return value if isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value) else None


def time_series(series, *, title, unit, source, as_of):
    """Each series supplies a name and timestamp/value points, already selected as of now."""
    data = []
    for index, (name, points) in enumerate(series.items()):
        points = list(points)
        data.append({'type': 'scatter', 'mode': 'lines', 'name': name,
                     'x': [ts for ts, _ in points], 'y': [_number(v) for _, v in points],
                     'connectgaps': False, 'line': {'color': PALETTE[index % len(PALETTE)]}})
    # The panel heading is the title and its Source line carries provenance; meta keeps both.
    money = unit == 'USD'
    scale, suffix = 1, ''
    if money:
        peak = max((abs(v) for trace in data for v in trace['y'] if v is not None), default=0)
        scale, suffix = (1e9, 'B') if peak >= 1e9 else (1e6, 'M') if peak >= 1e6 else (1e3, 'k') if peak >= 1e4 else (1, '')
        for trace in data:
            trace['y'] = [None if v is None else v / scale for v in trace['y']]
    return {'data': data, 'layout': {
        'paper_bgcolor': GROUND, 'plot_bgcolor': GROUND, 'margin': {'t': 16},
        'font': {'color': AXIS}, 'xaxis': {'type': 'date', 'gridcolor': GRID},
        'yaxis': {'title': {'text': '' if money else unit}, 'gridcolor': GRID,
                  'tickformat': ',.4~f' if money else ',.3~f', 'tickprefix': '$' if money else '',
                  'ticksuffix': suffix},
        'legend': {'orientation': 'h', 'y': -0.15},
        'meta': {'source': source, 'as_of': as_of, 'title': title},
    }}


def signed_bars(labels, values, *, title, unit, source, as_of):
    """Signed changes with explicit source and observation time."""
    figure = time_series({}, title=title, unit=unit, source=source, as_of=as_of)
    cleaned = [_number(v) for v in values]
    figure['data'] = [{'type': 'bar', 'x': list(labels), 'y': cleaned,
                      'marker': {'color': [POSITIVE if v is not None and v >= 0 else NEGATIVE
                                           for v in cleaned]}}]
    figure['layout']['xaxis']['type'] = 'category'
    return figure
