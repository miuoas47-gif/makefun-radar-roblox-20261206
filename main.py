#!/usr/bin/env python3
"""Undervisited Radar: rank the next Roblox breakout.

Reads one JSON snapshot of Roblox games from stdin and writes a ranked
shortlist of game ids to stdout, one id per line (at most 10).

Eligibility: only games with fewer than 25,000 total visits may appear.

The snapshot has no published exact schema, so every field is read
tolerantly: several plausible key spellings are accepted for each concept,
and the game list may sit at the top level or under a "games" /
"snapshot" / "data" key.  A game is expected to carry a name, a creator,
total visits, favorites, average session length, days since release and
the last two weeks of daily visits.

Ranking: breakout potential is scored from momentum in the daily-visits
series (week-over-week growth and the least-squares trend), engagement
(favorites per visit) and average session length, with a mild freshness
bonus for recently released games.

Quality gate: a game only enters the shortlist when its recent week is
clearly stronger than the week before it (growth, a positive trend, a
real absolute lift in daily visits and sustained momentum into the most
recent days, plus a minimum level of recent traffic).  In a quiet week
where nothing is accelerating, the gate passes nobody and the program
prints nothing -- an empty shortlist is the honest answer when nothing
is breaking out.

Deterministic: ties break on the game id, so the same input always
produces byte-identical output.  No network, no files, no randomness.
Exit code is 0 even for empty or unparseable input (empty shortlist).
"""

import json
import math
import sys

MAX_TOTAL_VISITS = 25_000
MAX_PICKS = 10

# Quality-gate thresholds.  A breakout candidate must be visibly
# accelerating, not merely flat or noisy.
MIN_RECENT_DAILY = 10.0     # mean daily visits over the last 7 days
MIN_GROWTH_RATIO = 1.30     # last-7-days mean vs prior-7-days mean
MIN_ABSOLUTE_LIFT = 5.0     # recent-week mean minus prior-week mean, in
                            # visits/day: a ratio on a near-zero base
                            # (e.g. 1 -> 2 visits/day) is noise, not a
                            # breakout, so the lift must be real too


def _get(obj, *names):
    """Return the first present, non-None value among `names` (case-insensitive)."""
    if not isinstance(obj, dict):
        return None
    lowered = {str(k).lower(): v for k, v in obj.items()}
    for name in names:
        value = lowered.get(name.lower())
        if value is not None:
            return value
    return None


def _number(value, default=None):
    """Coerce a value to float, or return `default` when impossible."""
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return default
    return default


def _daily_visits(raw):
    """Normalise the daily-visits series to a list of floats, oldest first.

    Accepts a list of numbers, a list of {"visits": n} / {"count": n}
    objects, or a dict of date -> visits (sorted by date key).
    """
    if raw is None:
        return []
    if isinstance(raw, dict):
        series = []
        for key in sorted(raw.keys()):
            num = _number(raw[key])
            if num is not None:
                series.append(num)
        return series
    if isinstance(raw, (list, tuple)):
        series = []
        for item in raw:
            if isinstance(item, dict):
                num = _number(_get(item, "visits", "count", "value", "daily_visits"))
            else:
                num = _number(item)
            if num is not None:
                series.append(num)
        return series
    return []


def _game_id(game):
    value = _get(game, "id", "game_id", "gameId", "place_id", "placeId",
                 "universe_id", "universeId", "asset_id")
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _total_visits(game):
    return _number(_get(game, "total_visits", "totalVisits", "visits",
                        "total_visits_count", "play_count", "plays",
                        "total_plays", "visit_count", "totalVisitsCount"))


def _favorites(game):
    return _number(_get(game, "favorites", "favourites", "favorite_count",
                        "favorites_count", "favourite_count", "favourites_count",
                        "num_favorites", "favorited", "favoritesCount"))


def _session_minutes(game):
    """Average session length in minutes (accepts minutes or seconds)."""
    value = _number(_get(game, "average_session_length", "avg_session_length",
                         "average_session_minutes", "avg_session_minutes",
                         "session_length", "avg_session", "average_session",
                         "average_session_length_minutes"))
    if value is None:
        seconds = _number(_get(game, "average_session_seconds",
                               "avg_session_seconds"))
        if seconds is not None:
            return seconds / 60.0
        return None
    # A value above 300 is almost certainly seconds, not minutes.
    if value > 300:
        return value / 60.0
    return value


def _age_days(game):
    return _number(_get(game, "days_since_release", "age_days",
                        "days_since_created", "days_old", "age",
                        "days_since_publish", "days_since_launch"))


def _split_weeks(daily):
    """Split a daily series into (prior-week mean, recent-week mean).

    Uses the last 7 entries as the recent week and the 7 before them as
    the prior week; with fewer than 14 entries the series is split in
    half instead.  Returns (None, None) when there is not enough data.
    """
    n = len(daily)
    if n < 4:
        return None, None
    if n >= 14:
        prior = daily[-14:-7]
        recent = daily[-7:]
    else:
        half = n // 2
        prior = daily[:half]
        recent = daily[half:]
    if not prior or not recent:
        return None, None
    return sum(prior) / len(prior), sum(recent) / len(recent)


def _slope(daily):
    """Least-squares slope of the daily series (visits per day)."""
    n = len(daily)
    if n < 2:
        return 0.0
    mean_x = (n - 1) / 2.0
    mean_y = sum(daily) / n
    num = sum((i - mean_x) * (y - mean_y) for i, y in enumerate(daily))
    den = sum((i - mean_x) ** 2 for i in range(n))
    return num / den if den else 0.0


def _score(game, daily, prior_mean, recent_mean):
    """Breakout-potential score for a game that passed the quality gate."""
    growth = recent_mean / max(prior_mean, 1.0)
    mean_daily = sum(daily) / len(daily) if daily else 0.0
    slope_norm = _slope(daily) / max(mean_daily, 1.0)  # fractional/day

    total = _total_visits(game) or 0.0
    fav = _favorites(game) or 0.0
    fav_ratio = fav / max(total, 1.0)

    session = _session_minutes(game)
    session_term = math.log1p((session or 0.0) / 10.0)

    age = _age_days(game)
    # Mild freshness bonus: a 30-day-old game scores ~1.0, a 2-year-old
    # one ~0.2; unknown age is neutral.
    freshness = 1.0 / (1.0 + (age or 0.0) / 180.0) if age is not None else 0.5

    score = (
        3.0 * math.log(growth)
        + 2.0 * slope_norm * 7.0            # weeklyised trend
        + 1.5 * math.log1p(100.0 * fav_ratio)
        + 0.5 * session_term
        + 0.5 * freshness
    )
    return score


def rank_games(games):
    """Return the ranked list of eligible game ids (at most MAX_PICKS)."""
    ranked = []
    for game in games:
        if not isinstance(game, dict):
            continue
        gid = _game_id(game)
        if gid is None:
            continue
        total = _total_visits(game)
        if total is None or total >= MAX_TOTAL_VISITS:
            continue
        daily = _daily_visits(_get(
            game, "daily_visits", "dailyVisits", "visits_last_14_days",
            "daily_visits_last_14_days", "last_14_days_visits",
            "visits_history", "daily_history", "history",
            "visits_by_day", "daily", "daily_visits_14d"))
        prior_mean, recent_mean = _split_weeks(daily)
        if prior_mean is None or recent_mean is None:
            continue  # no usable momentum signal: cannot call a breakout
        # --- quality gate: must be clearly accelerating right now ---
        if recent_mean < MIN_RECENT_DAILY:
            continue
        if recent_mean < MIN_GROWTH_RATIO * max(prior_mean, 1.0):
            continue
        if recent_mean - prior_mean < MIN_ABSOLUTE_LIFT:
            continue
        if _slope(daily) <= 0:
            continue
        last3 = daily[-3:]
        if sum(last3) / len(last3) < prior_mean:
            continue  # spike already faded; momentum not sustained
        ranked.append((_score(game, daily, prior_mean, recent_mean), gid))
    # Highest score first; game id breaks ties so output is deterministic.
    ranked.sort(key=lambda item: (-item[0], item[1]))
    return [gid for _, gid in ranked[:MAX_PICKS]]


def _extract_games(payload):
    """Find the list of game objects inside the snapshot payload."""
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("games", "snapshot", "data", "items", "results",
                    "games_list", "roblox_games"):
            value = payload.get(key)
            if isinstance(value, list):
                return value
        # A single game object as the whole payload.
        if _game_id(payload) is not None:
            return [payload]
    return []


def main():
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else None
    except (json.JSONDecodeError, ValueError, OSError):
        return 0  # unparseable input: empty shortlist, still exit 0
    games = _extract_games(payload)
    for gid in rank_games(games):
        print(gid)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
