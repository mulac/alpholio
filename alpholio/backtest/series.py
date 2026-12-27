"""Compact compare chart series without changing full-resolution metrics."""

from decimal import Decimal

AUTO_MAX_POINTS = 300
RESOLUTIONS = frozenset({"auto", "daily"})
CHART_GBP_KEYS = ("nav", "real_nav")


def parse_series_resolution(raw, default="auto"):
    value = default if raw in (None, "") else str(raw).strip().lower()
    if value not in RESOLUTIONS:
        raise ValueError("series_resolution must be auto or daily")
    return value


def round_gbp(value):
    """Round a GBP chart value to pence. Metrics stay full precision."""
    if value is None or value == "":
        return None
    return round(float(value), 2)


def _nav(point):
    return Decimal(str(point.get("nav") or 0))


def select_chart_indices(series_list, max_points=AUTO_MAX_POINTS):
    """Order-preserving sample that keeps first, last, peak and trough dates."""
    aligned = [series for series in series_list if series]
    if not aligned:
        return []
    n = min(len(series) for series in aligned)
    if n <= max_points:
        return list(range(n))
    required = {0, n - 1}
    for series in aligned:
        values = [_nav(point) for point in series[:n]]
        required.add(max(range(n), key=lambda i: values[i]))
        required.add(min(range(n), key=lambda i: values[i]))
    chosen = set(required)
    for step in range(max_points):
        chosen.add(round(step * (n - 1) / (max_points - 1)))
    if len(chosen) > max_points:
        extras = [index for index in sorted(chosen) if index not in required]
        keep_extra = max(0, max_points - len(required))
        trimmed = set(required)
        if keep_extra == 1 and extras:
            trimmed.add(extras[len(extras) // 2])
        elif keep_extra > 1 and extras:
            last = len(extras) - 1
            for slot in range(keep_extra):
                trimmed.add(extras[round(slot * last / (keep_extra - 1))])
        chosen = trimmed
    return sorted(chosen)


def _overlay_nav_series(overlay):
    """Represent overlay rows as a nav series so sampling can keep extrema."""
    series = []
    for point in overlay:
        values = [
            Decimal(str(value))
            for value in (point.get("values") or {}).values()
            if value is not None
        ]
        series.append(dict(date=point["date"], nav=max(values) if values else Decimal(0)))
    return series


def slim_chart_point(point):
    item = {"date": point["date"]}
    for key in CHART_GBP_KEYS:
        if point.get(key) is None:
            continue
        item[key] = round_gbp(point[key])
    return item


def slim_overlay_point(point):
    item = {"date": point["date"]}
    values = {
        name: round_gbp(value)
        for name, value in (point.get("values") or {}).items()
        if value is not None
    }
    item["values"] = values
    real_values = {
        name: round_gbp(value)
        for name, value in (point.get("real_values") or {}).items()
        if value is not None
    }
    if real_values:
        item["real_values"] = real_values
    return item


def present_compare(payload, resolution="auto"):
    """Return a compare payload with chart series prepared for the wire.

    Summary metrics are copied unchanged. ``daily`` keeps every trading-day
    point. ``auto`` downsamples plotted series and overlay rows.
    """
    resolution = parse_series_resolution(resolution)
    out = dict(payload)
    out["series_resolution"] = resolution
    books = list(payload.get("strategies") or [])
    if resolution == "daily":
        out["strategies"] = [dict(book) for book in books]
        actual = payload.get("actual_portfolio")
        if actual is not None:
            out["actual_portfolio"] = dict(actual)
        return out
    series_list = [book.get("series") or [] for book in books]
    presented = []
    sampled_points = 0
    for book in books:
        item = dict(book)
        series = book.get("series") or []
        indices = select_chart_indices([series]) if series else []
        item["series"] = [slim_chart_point(series[i]) for i in indices]
        presented.append(item)
        sampled_points = max(sampled_points, len(item["series"]))
    out["strategies"] = presented
    overlay = payload.get("overlay") or []
    overlay_indices = select_chart_indices([_overlay_nav_series(overlay)]) if overlay else []
    out["overlay"] = [slim_overlay_point(overlay[i]) for i in overlay_indices]
    actual = payload.get("actual_portfolio")
    if actual is not None:
        actual_copy = dict(actual)
        actual_series = actual.get("series") or []
        if actual_series:
            actual_indices = select_chart_indices([actual_series])
            actual_copy["series"] = [
                slim_chart_point(actual_series[i]) for i in actual_indices
            ]
        out["actual_portfolio"] = actual_copy
    full_points = max((len(series) for series in series_list), default=0)
    out["series_points"] = max(sampled_points, len(overlay_indices))
    out["series_points_full"] = full_points
    return out
