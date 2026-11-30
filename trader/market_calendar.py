"""US stock market (NYSE) calendar: full-day holidays and 1:00 PM early closes, computed from the
exchange's standing rules, so there's no list to keep up to date. One-off closures (e.g. a national
day of mourning) aren't predictable; on such a day the bots simply find no new prices."""
from __future__ import annotations

import datetime as dt
from functools import lru_cache


def _easter(y: int) -> dt.date:
    """Gregorian Easter Sunday (anonymous algorithm)."""
    a, b, c = y % 19, y // 100, y % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return dt.date(y, month, day)


def _nth_weekday(y: int, month: int, weekday: int, n: int) -> dt.date:
    d = dt.date(y, month, 1)
    d += dt.timedelta(days=(weekday - d.weekday()) % 7)
    return d + dt.timedelta(weeks=n - 1)


def _last_weekday(y: int, month: int, weekday: int) -> dt.date:
    d = dt.date(y, month + 1, 1) - dt.timedelta(days=1) if month < 12 else dt.date(y, 12, 31)
    return d - dt.timedelta(days=(d.weekday() - weekday) % 7)


def _observed(d: dt.date, saturday_rule: bool = True) -> dt.date | None:
    """NYSE: a Saturday holiday is observed on Friday, a Sunday one on Monday."""
    if d.weekday() == 5:
        return d - dt.timedelta(days=1) if saturday_rule else None
    if d.weekday() == 6:
        return d + dt.timedelta(days=1)
    return d


@lru_cache(maxsize=None)
def holidays(y: int) -> dict[dt.date, str]:
    out = {}
    nyd = _observed(dt.date(y, 1, 1), saturday_rule=False)   # NYSE doesn't close the Friday before a Saturday New Year
    if nyd:
        out[nyd] = "New Year's Day"
    out[_nth_weekday(y, 1, 0, 3)] = "Martin Luther King Jr. Day"
    out[_nth_weekday(y, 2, 0, 3)] = "Washington's Birthday"
    out[_easter(y) - dt.timedelta(days=2)] = "Good Friday"
    out[_last_weekday(y, 5, 0)] = "Memorial Day"
    if y >= 2022:
        out[_observed(dt.date(y, 6, 19))] = "Juneteenth"
    out[_observed(dt.date(y, 7, 4))] = "Independence Day"
    out[_nth_weekday(y, 9, 0, 1)] = "Labor Day"
    out[_nth_weekday(y, 11, 3, 4)] = "Thanksgiving"
    out[_observed(dt.date(y, 12, 25))] = "Christmas"
    return out


def holiday_name(d: dt.date) -> str | None:
    return holidays(d.year).get(d)


def is_trading_day(d: dt.date) -> bool:
    return d.weekday() < 5 and d not in holidays(d.year)


@lru_cache(maxsize=None)
def early_close(d: dt.date) -> dt.time | None:
    """1:00 PM close: the day after Thanksgiving, Christmas Eve, and July 3 (when they're trading days)."""
    if not is_trading_day(d):
        return None
    if d == _nth_weekday(d.year, 11, 3, 4) + dt.timedelta(days=1):
        return dt.time(13, 0)
    if d == dt.date(d.year, 12, 24) or d == dt.date(d.year, 7, 3):
        return dt.time(13, 0)
    return None


def next_trading_day(d: dt.date) -> dt.date:
    d += dt.timedelta(days=1)
    while not is_trading_day(d):
        d += dt.timedelta(days=1)
    return d


def previous_trading_day(d: dt.date) -> dt.date:
    d -= dt.timedelta(days=1)
    while not is_trading_day(d):
        d -= dt.timedelta(days=1)
    return d
