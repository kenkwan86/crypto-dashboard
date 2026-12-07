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
    return {'data': data, 'layout': {
        'title': {'text': title}, 'paper_bgcolor': GROUND, 'plot_bgcolor': GROUND,
        'font': {'color': AXIS}, 'xaxis': {'type': 'date', 'gridcolor': GRID},
        'yaxis': {'title': {'text': unit}, 'gridcolor': GRID, 'tickformat': ',.2f'},
        'meta': {'source': source, 'as_of': as_of},
        'annotations': [{'text': f'Source: {source} · As of {as_of}', 'xref': 'paper',
                         'yref': 'paper', 'x': 0, 'y': 1.12, 'showarrow': False}],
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
