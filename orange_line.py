#!/usr/bin/env python3
"""
Orange Line — NBA Player Props Predictor (Points, Rebounds, Assists, RA)
Same architecture as Blitz IQ (NFL) and the rest of this suite, adapted for
NBA player props:

- Uses ESPN's public (undocumented, no-key-needed) API, same host family as
  Blitz IQ -- site.api.espn.com/apis/site/v2/sports/basketball/nba/...
- Rebounds and Assists are modeled with POISSON, not Normal -- same
  reasoning as Blitz IQ's WR/TE receptions: these are discrete, low-count
  stats, not a bell-curve shape. RA (rebounds+assists combined) is also
  Poisson -- same idea, just a bigger count.
- Recency-weighted last-7-games average, shrunk toward a league-wide prior
  for small samples -- same small-sample protection as every other tool
  in this suite.

DATA-SOURCE HONESTY NOTE: ESPN's exact gamelog label names for NBA player
stats (whether rebounds is really labeled "REB", assists "AST") are NOT
confirmed against a live response in this build -- only that the gamelog
ENDPOINT itself exists (same host/pattern already proven working for
Blitz IQ's NFL players). This script uses the exact same defensive,
diagnostic-first parsing style Blitz IQ's own gamelog fetcher already
uses for this identical uncertainty: try the assumed label, and if it's
wrong, print a [DIAG] line showing the real labels ESPN actually
returned, rather than silently guessing wrong or crashing.

Setup:
    pip3 install requests --break-system-packages
    python3 orange_line.py

Output:
    docs/orange-line/index.html, docs/orange-line/orange_line_predictions.csv
"""

import os
import sys
import time
import math
import csv
import json
import html as html_lib
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import requests

# NBA/WNBA schedules are published on a US Eastern "game day" boundary (a
# 7pm ET tip-off is still "today" in ESPN's own scheduling, even though
# it's already past midnight UTC/past midnight in the UK) -- using UTC
# calendar dates for "today"/"tomorrow" drifts by a day depending on what
# time this script happens to run and what timezone is reading the result
# (user report, 2026-10-21: Orange Line showing the 23rd's games and
# missing the 22nd's, while bet365 -- showing UK local time -- had the
# 22nd's slate live). Both scoreboard pulls below are pinned to this same
# Eastern "today"/"tomorrow", computed fresh each run, rather than mixing
# ESPN's own undocumented "today" default (unknown timezone) with an
# explicitly UTC-computed "tomorrow" -- that mismatch between the two
# calls' timezone bases was the actual bug.
EASTERN = ZoneInfo("America/New_York")

LEAGUES = [
    {"key": "nba", "name": "NBA"},
    {"key": "wnba", "name": "WNBA"},
    # College basketball (user request, 2026-11-05). ESPN league keys are
    # the usual site.api.espn.com slugs but are UNCONFIRMED against a live
    # response in this build -- watch the Actions log for [DIAG]/[!] lines
    # on the first run. "college": True switches on the limits below
    # (ranked/featured games only, lazy team form, smaller roster cap,
    # college-scale priors) because ~360 teams and 50+ daily games would
    # otherwise make the run take hours.
    {"key": "mens-college-basketball", "name": "NCAAB", "college": True},
    {"key": "womens-college-basketball", "name": "WNCAAB", "college": True},
]
COLLEGE_KEYS = {"mens-college-basketball", "womens-college-basketball"}
COLLEGE_MAX_GAMES = 6        # per league, across today + tomorrow
COLLEGE_RANK_CUTOFF = 25     # "top games" = at least one team ranked this high
COLLEGE_ROSTER_CAP = 12      # a college rotation is ~9 deep; roster order is not confirmed starters-first
# Rough NCAA D1 scoring averages and player priors -- NOT calibrated against
# live data in this build; they only matter as shrinkage anchors early in a
# season. The NBA-scale priors would badly overrate college role players.
COLLEGE_PRIORS = {'REB': 4.0, 'AST': 2.0, 'PTS': 8.0, '3PM': 1.0}


def _prior(league_key, stat):
    return COLLEGE_PRIORS[stat] if league_key in COLLEGE_KEYS else PROP_CONFIG[stat]['prior']
BASE_FMT = "https://site.api.espn.com/apis/site/v2/sports/basketball/{league}"
GAMELOG_BASE_FMT = "https://site.web.api.espn.com/apis/common/v3/sports/basketball/{league}/athletes/{athlete_id}/gamelog"
REQUEST_DELAY = 1.2  # same conservative pacing as Blitz IQ -- no official rate limit published


def _current_season_year(league_key):
    """ESPN's basketball 'season' param is keyed by the year a season
    ENDS. True for NBA, which crosses the calendar year -- the 2026-27
    season (tips off October 2026, Finals June 2027) is season=2027, not
    2026 -- but NOT for WNBA, which runs entirely within one calendar
    year (May-Oct), so season == datetime.now().year with no October
    rollover needed there.

    Every "current season" lookup in this file used to just take
    datetime.now().year regardless of league. That's only right for
    NBA's January-September tail (and for WNBA year-round) -- wrong for
    NBA's own October-December season START, where it silently pointed
    at the season that JUST ENDED (a full ~82-game past season) instead
    of the handful of games played so far this season.

    CONFIRMED as a real bug, not a theory (2026-10-26): the "100% This
    Season" panel showed players with 55-63/55-63 streaks only two
    weeks into the 2026-27 NBA season -- those counts only exist in a
    season that's already finished. This is also the most likely real
    explanation for an earlier, separate user report that DeAndre
    Ayton's Rebounds and LaMelo Ball's 3-Pointers Made history didn't
    match their actual recent games -- real numbers, just pulled from
    the wrong (just-finished) season rather than the current one."""
    now = datetime.now()
    if (league_key == "nba" or league_key in COLLEGE_KEYS) and now.month >= 10:
        return now.year + 1
    return now.year
RECENT_GAMES = 7  # matches this project's existing "last 7 games" framing
PRIOR_STRENGTH = 4
DEFAULT_TEAM_STD = 11.0  # rough per-team points stdev, same role as Blitz IQ's
ROSTER_CAP = 18  # raised from 15 -- user report, 2026-10-27: Portland's own
                   # top-5 projected starters (Lillard, Morant, Avdija, Camara,
                   # Clingan) were ENTIRELY missing from the Top Shooters/
                   # Rebounders/Playmakers block for a POR @ LAL game, all 5 at
                   # once -- too many, and too clearly "the actual starters",
                   # to be the games<3 floor coincidentally catching all of
                   # them. A 15-man cap sits right at a modern NBA active
                   # roster's own typical size, so if ESPN's roster response
                   # lists two-way/inactive players ahead of some rotation
                   # players (order isn't confirmed to be "starters first"),
                   # the real starters could land just past the old cutoff
                   # and get silently dropped before project_player_props
                   # ever sees them. Raised as a defensive margin while the
                   # new [DIAG] logging below (get_roster, project_player_props)
                   # confirms whether this was actually it.
                   # players checked per team -- covers the full rotation without
                   # hammering the gamelog endpoint for deep-bench players who'd
                   # get filtered out by the games-played floor anyway


def _get(url, params=None, timeout=15):
    try:
        r = requests.get(url, params=params or {}, timeout=timeout)
        time.sleep(REQUEST_DELAY)
        if r.status_code != 200:
            print(f"  [!] {r.status_code} on {url}")
            return None
        return r
    except Exception as e:
        time.sleep(REQUEST_DELAY)
        print(f"  [!] request failed: {url} ({e})")
        return None


def poisson_pmf(k, lam):
    return math.exp(-lam) * (lam ** k) / math.factorial(k)


def poisson_cdf(k, lam):
    return sum(poisson_pmf(i, lam) for i in range(int(k) + 1))


def get_teams(league_key):
    r = _get(f"{BASE_FMT.format(league=league_key)}/teams", params={"limit": 40})
    if r is None:
        return []
    try:
        return r.json()['sports'][0]['leagues'][0]['teams']
    except Exception as e:
        print(f"  [!] couldn't parse teams response: {e}")
        return []


def get_scoreboard(league_key, date_str=None):
    """date_str: optional ESPN-style YYYYMMDD -- omit for "today" (ESPN's own
    default), pass tomorrow's date to pull that day's slate too (see
    build_predictions(), which calls this twice and merges the two)."""
    params = {"dates": date_str} if date_str else None
    r = _get(f"{BASE_FMT.format(league=league_key)}/scoreboard", params=params)
    if r is None:
        return []
    try:
        return r.json().get('events', [])
    except Exception as e:
        print(f"  [!] couldn't parse scoreboard: {e}")
        return []


roster_cache = {}
team_form_cache = {}
team_season_meta_cache = {}  # (league_key, team_id) -> FULL current-season dated
                               # (date, scored, allowed) tuples, no RECENT_GAMES trim --
                               # feeds the "100% Team Total" season feature below.


def _extract_completed_team_games(events, team_id):
    """Same shared parsing logic as Blitz IQ's _extract_completed_games --
    identical ESPN schedule response shape (competitions[0].competitors[]
    with a score.value per side), just ported to the basketball host."""
    completed = [e for e in events if e.get('competitions', [{}])[0].get('status', {})
                 .get('type', {}).get('completed')]
    completed.sort(key=lambda e: e.get('date', ''))
    recent = completed[-RECENT_GAMES:]
    scored, allowed = [], []
    for e in recent:
        comp = e['competitions'][0]
        competitors = comp.get('competitors', [])
        me = next((c for c in competitors if str(c['team']['id']) == str(team_id)), None)
        opp = next((c for c in competitors if str(c['team']['id']) != str(team_id)), None)
        if not me or not opp:
            continue
        try:
            scored.append(float(me['score']['value']))
            allowed.append(float(opp['score']['value']))
        except (KeyError, TypeError, ValueError):
            continue
    return scored, allowed


def _is_regular_season_event(e):
    """Same uncertainty, same reason to check, as the gamelog's own
    season-type filter (see _fetch_gamelog_values' _season_type_name,
    fixed 2026-10-27 for the identical preseason-leak bug on the PLAYER
    gamelog endpoint). The team SCHEDULE endpoint (/teams/{id}/schedule)
    can plausibly carry preseason games the same way -- not yet confirmed
    against a live response in this environment either way, so this
    tries the plausible shapes (a 'seasonType' dict with name/type, or a
    numeric season.type using ESPN's own convention of 1=pre, 2=regular,
    3=post) and returns None when it can't tell, so the caller can log
    and fall back to including everything rather than guess."""
    st = e.get('seasonType')
    if isinstance(st, dict):
        name = str(st.get('name') or st.get('abbreviation') or '').lower()
        if 'regular' in name:
            return True
        if 'pre' in name or 'post' in name or 'playoff' in name:
            return False
        type_val = st.get('type') or st.get('id')
        if type_val is not None:
            try:
                return int(type_val) == 2
            except (TypeError, ValueError):
                pass
    season = e.get('season')
    if isinstance(season, dict) and season.get('type') is not None:
        try:
            return int(season['type']) == 2
        except (TypeError, ValueError):
            pass
    return None


def _extract_all_completed_team_games(events, team_id):
    """Same parsing as _extract_completed_team_games, but returns the
    FULL season's dated (date, scored, allowed) tuples with no
    RECENT_GAMES trim -- feeds the season-long "100% Team Total"
    feature, which needs every game played this season, not just the
    last {RECENT_GAMES}. Filters to games identifiable as regular
    season via _is_regular_season_event; if none can be identified,
    logs a diagnostic and falls back to including everything, same
    fallback philosophy as the gamelog fix."""
    completed = [e for e in events if e.get('competitions', [{}])[0].get('status', {})
                 .get('type', {}).get('completed')]
    flags = [_is_regular_season_event(e) for e in completed]
    if any(f is True for f in flags):
        completed = [e for e, f in zip(completed, flags) if f]
    elif completed:
        print(f"    [DIAG] team {team_id}: couldn't identify season type on team-schedule events "
              f"(checked 'seasonType' and 'season.type') -- including ALL completed games for the "
              f"100% Team Total feature, which may mix in preseason until this is confirmed against "
              f"a real response.")
    completed.sort(key=lambda e: e.get('date', ''))
    dated = []
    for e in completed:
        comp = e['competitions'][0]
        competitors = comp.get('competitors', [])
        me = next((c for c in competitors if str(c['team']['id']) == str(team_id)), None)
        opp = next((c for c in competitors if str(c['team']['id']) != str(team_id)), None)
        if not me or not opp:
            continue
        try:
            scored = float(me['score']['value'])
            allowed = float(opp['score']['value'])
        except (KeyError, TypeError, ValueError):
            continue
        dated.append((e.get('date', ''), scored, allowed))
    return dated


def get_team_form(league_key, team_id):
    """Last N completed games for a team -- points scored and allowed.
    Same Week-1-style fallback as Blitz IQ: early in a new season a team
    can have zero completed games yet, so this falls back to the tail of
    last season rather than going dark for the first week or two."""
    cache_key = (league_key, team_id)
    if cache_key in team_form_cache:
        return team_form_cache[cache_key]

    r = _get(f"{BASE_FMT.format(league=league_key)}/teams/{team_id}/schedule")
    scored, allowed, source = [], [], 'current'
    current_events = []
    if r is not None:
        try:
            current_events = r.json().get('events', [])
            scored, allowed = _extract_completed_team_games(current_events, team_id)
        except Exception as e:
            print(f"  [!] couldn't parse schedule for team {team_id}: {e}")

    # Current season's FULL dated game list -- cached regardless of
    # whether `scored` above ends up using the prior-season fallback
    # below, since "this season" for the 100% feature must never include
    # last season's games. Reuses current_events, so zero extra calls.
    team_season_meta_cache[cache_key] = (
        _extract_all_completed_team_games(current_events, team_id) if current_events else []
    )

    if not scored:
        current_year = _current_season_year(league_key)
        r2 = _get(f"{BASE_FMT.format(league=league_key)}/teams/{team_id}/schedule",
                   params={"season": current_year - 1})
        if r2 is not None:
            try:
                events2 = r2.json().get('events', [])
                scored, allowed = _extract_completed_team_games(events2, team_id)
                source = 'prior_season'
            except Exception as e:
                print(f"  [!] couldn't parse prior-season schedule for team {team_id}: {e}")

    if not scored:
        return None

    n = len(scored)
    form = {
        'avg_scored': round(sum(scored) / n, 1), 'avg_allowed': round(sum(allowed) / n, 1),
        'n_games': n, 'source': source, 'scored_list': scored, 'allowed_list': allowed,
    }
    team_form_cache[cache_key] = form
    return form


def league_averages(all_forms, fallback_scored):
    """IMPORTANT: must be called SEPARATELY per league (NBA vs WNBA),
    never on a blended set -- NBA teams average ~110-115 pts/game, WNBA
    meaningfully less, so a shared average would make WNBA teams look
    artificially cold and NBA teams artificially hot against the wrong
    baseline."""
    scored = [f['avg_scored'] for f in all_forms if f]
    allowed = [f['avg_allowed'] for f in all_forms if f]
    lg_scored = sum(scored) / len(scored) if scored else fallback_scored
    lg_allowed = sum(allowed) / len(allowed) if allowed else fallback_scored
    return lg_scored, lg_allowed


def recency_weighted_team(values):
    n = len(values)
    if n == 0:
        return None
    wts = [1.3 ** i for i in range(n)]
    return sum(w * v for w, v in zip(wts, values)) / sum(wts)


def shrink_team(value, n, league_avg, prior_strength=PRIOR_STRENGTH):
    return (n * value + prior_strength * league_avg) / (n + prior_strength)


def predict_team_total(h_form, a_form, lg_scored, lg_allowed):
    """Same Normal-distribution approach as Blitz IQ -- team scores are
    large, non-discrete-feeling totals, not a Poisson-shaped count."""
    h_recent_scored = recency_weighted_team(h_form['scored_list'])
    h_recent_allowed = recency_weighted_team(h_form['allowed_list'])
    a_recent_scored = recency_weighted_team(a_form['scored_list'])
    a_recent_allowed = recency_weighted_team(a_form['allowed_list'])

    h_scored = shrink_team(h_recent_scored, h_form['n_games'], lg_scored)
    h_allowed = shrink_team(h_recent_allowed, h_form['n_games'], lg_allowed)
    a_scored = shrink_team(a_recent_scored, a_form['n_games'], lg_scored)
    a_allowed = shrink_team(a_recent_allowed, a_form['n_games'], lg_allowed)

    exp_home = h_scored * (a_allowed / lg_allowed)
    exp_away = a_scored * (h_allowed / lg_allowed)
    exp_total = round(exp_home + exp_away, 1)
    total_std = math.sqrt(DEFAULT_TEAM_STD ** 2 + DEFAULT_TEAM_STD ** 2)

    return {
        'exp_home': round(exp_home, 1), 'exp_away': round(exp_away, 1),
        'exp_total': exp_total, 'total_std': round(total_std, 1),
    }


PACE_FAST_THRESHOLD = 1.04   # combined scoring env >= 4% above league -> "Fast"
PACE_SLOW_THRESHOLD = 0.96   # combined scoring env <= 4% below league -> "Slow"


def _pace_label(team_form, lg_scored, lg_allowed):
    """Pace/style proxy (user request, 2026-10-22). ESPN's scoreboard/
    team endpoints used elsewhere in this script don't carry a real
    possessions-per-game figure, so this uses the same combined
    scored+allowed environment a team's games actually play out in as a
    stand-in -- a team involved in high-combined-scoring games on both
    ends tends to be a fast, possession-heavy team even without a true
    pace count, the same practical proxy bettors reach for when real
    pace data isn't on hand. Informational only, same as Euro Ice's H2H
    line -- NOT blended into predict_team_total()'s projection, which
    already properly accounts for scored/allowed on each side."""
    team_env = team_form['avg_scored'] + team_form['avg_allowed']
    lg_env = lg_scored + lg_allowed
    if lg_env <= 0:
        return 'Average', 0.0
    ratio = team_env / lg_env
    if ratio >= PACE_FAST_THRESHOLD:
        label = 'Fast'
    elif ratio <= PACE_SLOW_THRESHOLD:
        label = 'Slow'
    else:
        label = 'Average'
    return label, round((ratio - 1) * 100, 1)  # label, % vs league


# --- NBA Playstyle Matrix -----------------------------------------------
# User-supplied data (NBA_Playstyle_Matrix.xlsx, 2026-10-29) -- a manual
# tactical categorization of all 30 NBA teams (primary system, pace tier,
# 3PT volume tier, defensive identity, playstyle focus). This is NOT
# derived from any API or live stat -- it's a static, hand-curated
# reference table, so it goes stale the moment a team's system changes
# (new coach, trade, in-season adjustment) and has no mechanism here to
# refresh itself. Treated as qualitative CONTEXT alongside the model's
# actual projections (Team Total, pace_matchup -- both still numeric and
# derived from real recent-game data), not a replacement for either.
#
# Keys are team displayName strings, matching ESPN's own naming exactly
# as pace_matchup/get_team_form etc. already use it (e.g. "LA Clippers",
# not "Los Angeles Clippers") -- confirmed against the spreadsheet's own
# team column, which already uses ESPN's short form for the Clippers.
PLAYSTYLE_MATRIX = {
    "Boston Celtics": {"category": "Pace-and-Space / High 3PT", "pace": "Moderate / Half-Court", "three_pt": "Very High", "defense": "Switchable Length", "focus": "5-Out Spacing, Mismatch Hunting, Drive & Kick", "rebound_tier": "Top-Tier / Scheme-Driven", "rebound_focus": "Disciplined Team Box-Outs, Defensive Glass Security"},
    "Indiana Pacers": {"category": "Pace-and-Space / High 3PT", "pace": "Very Fast", "three_pt": "High", "defense": "Up-Tempo / Risk-Taking", "focus": "7-Seconds-or-Less, Transition Pressure, Secondary Breaks", "rebound_tier": "Low Volume / Transition Focus", "rebound_focus": "Early Floor Run over Offensive Rebounding"},
    "Sacramento Kings": {"category": "Pace-and-Space / High 3PT", "pace": "Fast", "three_pt": "High", "defense": "Standard Half-Court", "focus": "High Elbow DHOs, Backdoor Cutting, Motion Offense", "rebound_tier": "Moderate / Guard-Assisted", "rebound_focus": "Defensive Board & Go, Perimeter Outlet Passes"},
    "Golden State Warriors": {"category": "Pace-and-Space / High 3PT", "pace": "Fast", "three_pt": "Very High", "defense": "Helper-Heavy / Rotational", "focus": "Off-Ball Screening, Split-Cuts, Motion & Perimeter Volume", "rebound_tier": "Moderate / Collective Effort", "rebound_focus": "Long-Rebound Chasing, Fast Outlet Triggers"},
    "Oklahoma City Thunder": {"category": "Defensive & Physical Length", "pace": "Fast", "three_pt": "Moderate-High", "defense": "Disruptive / Turnover Forcing", "focus": "Positionless Length, Isolation Drives, Drive & Kick", "rebound_tier": "Mid-Tier / Guard-Driven", "rebound_focus": "Perimeter Board Hunting into Early Break"},
    "Minnesota Timberwolves": {"category": "Defensive & Physical Length", "pace": "Moderate-Slow", "three_pt": "Moderate", "defense": "Twin-Towers Rim Protection", "focus": "Drop Coverage, Aggressive Perimeter Contest, Interior Power", "rebound_tier": "Elite Glass-Cleaners", "rebound_focus": "Twin-Towers Paint Dominance, Defensive Glass Lockdown"},
    "Orlando Magic": {"category": "Defensive & Physical Length", "pace": "Moderate", "three_pt": "Low-Moderate", "defense": "Physical Paint Denier", "focus": "Physical Ball-Pressure, Downhill Rim Attacks, Forcing Turnovers", "rebound_tier": "Top-Tier / Physical", "rebound_focus": "Heavy Offensive Glass Crashing, Denying Paint"},
    "Miami Heat": {"category": "Defensive & Physical Length", "pace": "Slow", "three_pt": "Moderate", "defense": "Zone Concepts & Gritty Pressure", "focus": "Tactical Half-Court Execution, Ball-Pressure, 'Heat Culture' Grind", "rebound_tier": "Top-Tier / Scheme-Driven", "rebound_focus": "Fundamental Team Box-Outs, Gritty Interior"},
    "Houston Rockets": {"category": "Defensive & Physical Length", "pace": "Fast", "three_pt": "Moderate", "defense": "Aggressive Help & Rebounding", "focus": "High-Energy Trapping, Glass Crashing, Early Transition", "rebound_tier": "Elite Glass-Cleaners (#1 RPG)", "rebound_focus": "Relentless Offensive Glass Crashing, Extra Possessions"},
    "Denver Nuggets": {"category": "Playmaker-Centric (Heliocentric)", "pace": "Moderate-Slow", "three_pt": "Moderate", "defense": "Positioning / Team Scheme", "focus": "High-Post Jokić Hub, Elbow Hand-Offs, Backdoor Cutting", "rebound_tier": "Top-Tier / Center-Anchored", "rebound_focus": "Jokić Defensive Board Dominance & Direct Outlets"},
    "Dallas Mavericks": {"category": "Playmaker-Centric (Heliocentric)", "pace": "Slow", "three_pt": "High", "defense": "Rim Protection & Wing Help", "focus": "Heavy PnR / Iso, Double-Team Manipulation, Corner 3s", "rebound_tier": "Mid-Tier / Big-Man Rim Protection", "rebound_focus": "Verticality Box-Outs, Guard Long Board Recovery"},
    "Cleveland Cavaliers": {"category": "Playmaker-Centric (Heliocentric)", "pace": "Moderate-Fast", "three_pt": "High", "defense": "Twin-Tower Interior Wall", "focus": "Dual-Guard PnR, High-Octane Motion, Perimeter Spacing", "rebound_tier": "Top-Tier / Scheme-Driven", "rebound_focus": "Twin-Tower Interior Board Security, Quick Outlets"},
    "Atlanta Hawks": {"category": "Playmaker-Centric (Heliocentric)", "pace": "Fast", "three_pt": "High", "defense": "Perimeter Scramble", "focus": "Deep Guard PnR, Lob Threats, Pull-Up 3s & Floaters", "rebound_tier": "Mid-Tier / Center-Dependent", "rebound_focus": "Rim Runner Board Recovery, Transition Outlet"},
    "Milwaukee Bucks": {"category": "Playmaker-Centric (Heliocentric)", "pace": "Moderate-Fast", "three_pt": "High", "defense": "Drop Coverage Rim Protection", "focus": "Spread PnR, Downhill Power Drives, Kick-out Spot-ups", "rebound_tier": "Top-Tier / Size-Dominant", "rebound_focus": "Interior Size Wall, Defensive Board Security"},
    "Phoenix Suns": {"category": "Heavy Isolation & Mid-Range", "pace": "Moderate-Slow", "three_pt": "Moderate", "defense": "Switch & Scramble", "focus": "Mid-Range Masterclass, Pick-and-Pop, Elbow Isos", "rebound_tier": "Mid-Tier", "rebound_focus": "Defensive Board Control into Half-Court Set-Up"},
    "Los Angeles Lakers": {"category": "Heavy Isolation & Mid-Range", "pace": "Moderate-Fast", "three_pt": "Moderate-Low", "defense": "Interior Rim Wall", "focus": "Inside-Out Paint Pressure, Post-ups, Transition Scoring", "rebound_tier": "Top-Tier / Interior-Heavy", "rebound_focus": "Star Big-Man Board Security, Direct Downhill Push"},
    "LA Clippers": {"category": "Heavy Isolation & Mid-Range", "pace": "Slow", "three_pt": "Moderate", "defense": "Wing Switching", "focus": "Methodical Half-Court PnR, Isolation, Pull-Up Jumpers", "rebound_tier": "Mid-Tier / Slow Pace", "rebound_focus": "Physical Wing Box-Outs, Half-Court Control"},
    "Philadelphia 76ers": {"category": "Heavy Isolation & Mid-Range", "pace": "Slow", "three_pt": "Moderate", "defense": "Anchor Rim Protection", "focus": "Post-Dominant Paint Attack, Drawing Fouls, Secondary PnR", "rebound_tier": "Mid-Tier / Anchor-Dependent", "rebound_focus": "Post-Anchor Board Control & Foul Drawing"},
    "Memphis Grizzlies": {"category": "Athletic & Transition-Driven", "pace": "Fast", "three_pt": "Moderate", "defense": "Grit-and-Grind Pressure", "focus": "Downhill Rim Pressure, Offensive Rebounding, Secondary Breaks", "rebound_tier": "Top-Tier / High-Energy", "rebound_focus": "Offensive Glass Crashing, Grit-and-Grind Putbacks"},
    "New Orleans Pelicans": {"category": "Athletic & Transition-Driven", "pace": "Moderate-Fast", "three_pt": "Moderate-Low", "defense": "Long-Wing Deflections", "focus": "Bully-Ball Rim Attack, Glass Crashes, Deflection-to-Break", "rebound_tier": "Top-Tier / Physical", "rebound_focus": "Bully-Ball Glass Crashes, Wing Athleticism"},
    "Toronto Raptors": {"category": "Athletic & Transition-Driven", "pace": "Fast", "three_pt": "Moderate", "defense": "Full-Court Aggressive Havoc", "focus": "Turnover Creation, Glass Crashing, Open-Floor Athletics", "rebound_tier": "High Volume / Offensive Focus", "rebound_focus": "Relentless Offensive Rebound Crashing"},
    "San Antonio Spurs": {"category": "Athletic & Transition-Driven", "pace": "Fast", "three_pt": "Moderate", "defense": "Length-Based Rim Protection", "focus": "High-Passing Motion, Dynamic Interior Size, Versatile Pace", "rebound_tier": "Elite Glass-Cleaners", "rebound_focus": "Length-Driven Defensive Boarding, Quick Outlet Push"},
    "Detroit Pistons": {"category": "Developing / Rebuilding System", "pace": "Moderate", "three_pt": "Low-Moderate", "defense": "Physical Interior", "focus": "Drive-Heavy Guard Play, Rim Rolling, Physical Glass", "rebound_tier": "Mid-Tier / Physical", "rebound_focus": "Interior Youth Banging, Physical Glass"},
    "Charlotte Hornets": {"category": "Developing / Rebuilding System", "pace": "Fast", "three_pt": "High", "defense": "Perimeter Gambling", "focus": "Transition Threes, Open-Floor Playmaking, High-Volume 3s", "rebound_tier": "Low Volume", "rebound_focus": "Pace Pushing over Offensive Rebound Crashing"},
    "New York Knicks": {"category": "Developing / Rebuilding System", "pace": "Slow", "three_pt": "Moderate-High", "defense": "Relentless Physical Half-Court", "focus": "Heavy Offensive Glass, Methodical PnR, Physical Defense", "rebound_tier": "Elite Glass-Cleaners / Offensive", "rebound_focus": "Relentless Offensive Glass Crashing, Second-Chance Points"},
    "Utah Jazz": {"category": "Developing / Rebuilding System", "pace": "Fast", "three_pt": "High", "defense": "Length & Rim Size", "focus": "5-Out Motion, Screening Actions, Interior Size", "rebound_tier": "Mid-Tier / Size-Driven", "rebound_focus": "Interior Size Boarding, Perimeter Spacing Outlets"},
    "Portland Trail Blazers": {"category": "Developing / Rebuilding System", "pace": "Fast", "three_pt": "Moderate", "defense": "Youthful Perimeter Pressure", "focus": "Rapid Guard PnR, Floor Spacing, Development Pace", "rebound_tier": "Low-Mid Tier", "rebound_focus": "Guard Outlets, Development Pace"},
    "Brooklyn Nets": {"category": "Developing / Rebuilding System", "pace": "Moderate-Fast", "three_pt": "High", "defense": "Perimeter Switching", "focus": "Transition Pushing, Flexible Perimeter Defense, Spacing", "rebound_tier": "Low-Mid Tier", "rebound_focus": "Perimeter Board Chasing, Spacing Transition"},
    "Washington Wizards": {"category": "Developing / Rebuilding System", "pace": "Very Fast", "three_pt": "Moderate-High", "defense": "Rebuilding Transition", "focus": "Quick Perimeter Touches, High-Pace Open Floor", "rebound_tier": "Low Volume / Fast Tempo", "rebound_focus": "Open-Floor Outlet Transition, High Pace"},
    "Chicago Bulls": {"category": "Developing / Rebuilding System", "pace": "Moderate", "three_pt": "Low-Moderate", "defense": "Guard Pressure & Help", "focus": "Mid-Range Jumpers, Half-Court PnR Execution", "rebound_tier": "Mid-Tier", "rebound_focus": "Guard-Assisted Defensive Glass, Half-Court Sets"},
}

# Ordinal rank maps for the matrix's own pace/3PT text tiers -- used only
# to compare two teams against EACH OTHER (a signed gap), never shown as
# a number themselves. Covers every exact label string appearing in
# PLAYSTYLE_MATRIX above; an unrecognized label (a typo, or the sheet
# being hand-edited later with a new tier name) falls back to a middle
# value AND prints a diagnostic, same honesty-first approach as the rest
# of this file, rather than silently miscomparing two teams.
PLAYSTYLE_PACE_RANK = {
    "Very Fast": 6, "Fast": 5, "Moderate-Fast": 4,
    "Moderate": 3, "Moderate / Half-Court": 3,
    "Moderate-Slow": 2, "Slow": 1,
}
PLAYSTYLE_3PT_RANK = {
    "Very High": 5, "High": 4, "Moderate-High": 3,
    "Moderate": 2, "Moderate-Low": 1, "Low-Moderate": 1, "Low": 0,
}


def _playstyle_rank(label, rank_map, mid, field_name):
    rank = rank_map.get(label)
    if rank is None:
        print(f"    [DIAG] unrecognized playstyle {field_name} label '{label}' -- "
              f"not in {sorted(rank_map)}, treating as a middle/neutral value")
        return mid
    return rank


def build_playstyle_matchup(home_team, away_team):
    """Qualitative pace/3PT-volume comparison from the static
    PLAYSTYLE_MATRIX, for display alongside (not instead of) the model's
    own numeric Team Total and pace_matchup sections. Returns None if
    either team isn't in the matrix (e.g. a franchise name mismatch, or
    the sheet genuinely not covering every team) -- the card simply
    skips this section rather than guessing at a team's playstyle."""
    h, a = PLAYSTYLE_MATRIX.get(home_team), PLAYSTYLE_MATRIX.get(away_team)
    if not h or not a:
        return None

    h_pace = _playstyle_rank(h["pace"], PLAYSTYLE_PACE_RANK, 3, "pace")
    a_pace = _playstyle_rank(a["pace"], PLAYSTYLE_PACE_RANK, 3, "pace")
    h_3pt = _playstyle_rank(h["three_pt"], PLAYSTYLE_3PT_RANK, 2, "3PT volume")
    a_3pt = _playstyle_rank(a["three_pt"], PLAYSTYLE_3PT_RANK, 2, "3PT volume")
    pace_gap, three_gap = h_pace - a_pace, h_3pt - a_3pt

    def _poss(name):
        # Plain English possessive -- team names ending in 's' (Pacers,
        # Celtics, Mavericks never do, but Jazz/Wizards/76ers etc. might
        # read oddly either way) get a trailing apostrophe only, not 's.
        return f"{name}'" if name.endswith('s') else f"{name}'s"

    notes = []
    if abs(pace_gap) >= 3:
        faster, slower = (home_team, away_team) if pace_gap > 0 else (away_team, home_team)
        notes.append(f"Big pace mismatch — {_poss(faster)} tempo vs {_poss(slower)} control could decide who dictates possessions.")
    elif abs(pace_gap) <= 1:
        notes.append("Similar pace profiles — tempo likely settles near both teams' own norms.")
    else:
        faster, slower = (home_team, away_team) if pace_gap > 0 else (away_team, home_team)
        notes.append(f"Moderate pace gap — {faster} likely pushes tempo above {_poss(slower)} preference.")

    if abs(three_gap) >= 2:
        heavier, lighter = (home_team, away_team) if three_gap > 0 else (away_team, home_team)
        notes.append(f"{heavier} leans far more on 3PT volume than {lighter} — more shooting variance in play.")

    if h["category"] == a["category"]:
        notes.append(f"Same primary system ({h['category']}) on both sides.")

    return {
        "home_category": h["category"], "away_category": a["category"],
        "home_pace": h["pace"], "away_pace": a["pace"],
        "home_3pt": h["three_pt"], "away_3pt": a["three_pt"],
        "home_defense": h["defense"], "away_defense": a["defense"],
        "home_rebound_tier": h["rebound_tier"], "away_rebound_tier": a["rebound_tier"],
        "note": " ".join(notes),
    }


def pace_matchup(h_form, a_form, lg_scored, lg_allowed):
    h_label, h_pct = _pace_label(h_form, lg_scored, lg_allowed)
    a_label, a_pct = _pace_label(a_form, lg_scored, lg_allowed)
    if h_label == 'Fast' and a_label == 'Fast':
        verdict, icon = 'Fast-paced matchup — leans Over', '🔥'
    elif h_label == 'Slow' and a_label == 'Slow':
        verdict, icon = 'Slow-paced matchup — leans Under', '🐢'
    elif 'Average' in (h_label, a_label) and h_label == a_label:
        verdict, icon = 'Average pace both sides', '⚖️'
    else:
        verdict, icon = 'Mixed pace — no clear lean', '↔️'
    return {
        'home_label': h_label, 'home_pct': h_pct,
        'away_label': a_label, 'away_pct': a_pct,
        'verdict': verdict, 'icon': icon,
    }


def norm_cdf(x, mean, std):
    if std <= 0:
        return 1.0 if x >= mean else 0.0
    z = (x - mean) / (std * math.sqrt(2))
    return 0.5 * (1 + math.erf(z))


def normal_prop(mean, std, factor=0.72, round_to=0.5):
    if mean is None or std is None:
        return None
    raw_line = mean * factor
    line = math.floor(raw_line / round_to) * round_to
    if line < round_to:
        line = round_to
    prob_over = 1 - norm_cdf(line, mean, std)
    return {"line": line, "prob": round(prob_over * 100), "avg": mean}


def both_teams_over_ladder(exp_home, exp_away, std=DEFAULT_TEAM_STD):
    """'Both Teams to Score X Points' -- a bet365 market, NOT a combined/sum
    total (a real NBA game total is always 200+, so odds like "90 Points
    Yes 1.005 / 100 Points Yes 1.10 / 110 Points Yes 1.66" only make sense
    read as each team INDIVIDUALLY clearing X -- an AND of two Team
    Totals). Modeled as P(home >= X) * P(away >= X), same independence
    assumption Game Total already makes when it adds the two teams' std
    together. User request, 2026-10-26.

    Three rungs around the LOWER-projected team (the binding constraint
    for an AND condition, same logic as a parlay's weakest leg), stepped
    by 10 points and rounded to the nearest 10 -- a rough, easy-to-retune
    ladder shape, not calibrated against a real book's specific rungs."""
    if exp_home is None or exp_away is None:
        return []
    base = round(min(exp_home, exp_away) / 10) * 10
    rungs = []
    for x in (base - 10, base, base + 10):
        if x <= 0:
            continue
        prob = (1 - norm_cdf(x, exp_home, std)) * (1 - norm_cdf(x, exp_away, std))
        rungs.append({"threshold": x, "prob": round(prob * 100)})
    return rungs


def get_roster(league_key, team_id):
    """Full team roster -- NBA/WNBA don't have as clean a "starters by
    position" concept as NFL's depth chart, so instead of guessing at a
    depth-chart endpoint, this just pulls the roster and lets the
    games-played floor in get_player_gamelog naturally filter out
    deep-bench players who haven't logged enough games to project."""
    cache_key = (league_key, team_id)
    if cache_key in roster_cache:
        return roster_cache[cache_key]
    r = _get(f"{BASE_FMT.format(league=league_key)}/teams/{team_id}/roster")
    players = []
    if r is None:
        roster_cache[cache_key] = players
        return players
    try:
        data = r.json()
        athletes = data.get('athletes', [])
        # ESPN sometimes groups roster by position group (a list of
        # groups each with their own 'items'), sometimes returns a flat
        # list directly -- handle both rather than assume one shape.
        # Position (user request, 2026-10-22 -- wants scorers and real
        # ball-handlers told apart rather than picking an assist prop on
        # name recognition; a scoring wing/forward going 3+ assists is a
        # much shakier bet than a team's actual point guard at the same
        # line). ESPN's athlete objects elsewhere in this API family
        # carry a "position" object with an "abbreviation" (PG/SG/SF/PF/C)
        # -- not confirmed live for THIS specific roster endpoint, so
        # pulled defensively: missing/unexpected shape degrades to "" (no
        # tag shown) rather than crashing, same diagnostic-first style as
        # _fetch_gamelog_values above.
        def _position(a):
            pos = a.get('position')
            if isinstance(pos, dict):
                return pos.get('abbreviation', '') or ''
            return ''
        if athletes and isinstance(athletes[0], dict) and 'items' in athletes[0]:
            for group in athletes:
                for a in group.get('items', []):
                    players.append({'id': a.get('id'), 'name': a.get('displayName', a.get('fullName', '?')),
                                     'position': _position(a)})
        else:
            for a in athletes:
                players.append({'id': a.get('id'), 'name': a.get('displayName', a.get('fullName', '?')),
                                 'position': _position(a)})
    except Exception as e:
        print(f"  [!] couldn't parse roster for team {team_id}: {e}")
    # [DIAG] full raw roster order before the ROSTER_CAP slice, added
    # 2026-10-27 chasing a user report of real starters (Lillard, Morant,
    # Avdija, Camara, Clingan for POR) missing entirely from the props
    # list -- this confirms whether ESPN's roster response lists them
    # at all, and if so, whether they land before or after the cap.
    if players:
        print(f"    [DIAG] team {team_id}: raw roster has {len(players)} players before ROSTER_CAP={ROSTER_CAP}: "
              f"{[p['name'] for p in players]}")
    players = players[:COLLEGE_ROSTER_CAP if league_key in COLLEGE_KEYS else ROSTER_CAP]
    roster_cache[cache_key] = players
    return players


def recency_weighted(values):
    n = len(values)
    if n == 0:
        return None
    wts = [1.3 ** i for i in range(n)]
    return sum(w * v for w, v in zip(wts, values)) / sum(wts)


def shrink(value, n, prior, prior_strength=PRIOR_STRENGTH):
    return (n * value + prior_strength * prior) / (n + prior_strength)


player_gamelog_cache = {}

# Side-channel cache, populated as a byproduct of the SAME fetch
# get_player_gamelog already triggers for REB/AST/PTS/MIN -- holds each
# game's opponent tag alongside its date/value (the main cache above
# only keeps the plain value list, since every existing caller --
# recency_weighted, shrink, hit_rate, Hot Form/Real Streak, card
# rendering -- expects that exact shape and changing it would risk all
# of those). Keyed the same way: (league_key, athlete_id, stat_key,
# season) -> list of (date_str, value, opponent_dict_or_None), sorted
# the same as the main cache. Used only by get_player_vs_opponent()
# below, added for the "matchup history vs this exact opponent" feature
# (user request, 2026-10-25, reverse-engineering props.cash) -- reading
# this cache triggers ZERO extra API calls beyond what Orange Line was
# already making for its existing props.
player_gamelog_meta_cache = {}

_OPPONENT_SHAPE_LOGGED = False


def _extract_game_opponent(game, root_events):
    """Best-effort opponent tag for one gamelog event.

    UNCONFIRMED against a live response, same honesty-first caveat as
    every other gamelog field in this file (see this function's own
    module docstring) -- no [DIAG] sample gathered so far happened to
    include an opponent field, so this tries several plausible shapes
    rather than assuming one:
      1. An inline 'opponent' dict on the per-stat event itself
         (mirrors how 'gameDate' is read inline just above).
      2. The SAME event cross-referenced by id against this gamelog
         response's top-level 'events' dict, if there is one -- some of
         ESPN's other gamelog-shaped endpoints put per-game metadata
         there instead of inline on the stat-category event.
      3. A short 'atVs' text field (e.g. "vs LAL" / "@ BOS"), stripped
         down to a best-effort abbreviation.
    Returns {'abbrev', 'name'} (either half may be '') if ANY of these
    matched, or None if none did -- callers must treat None as "can't
    tell", never as "no opponent", and must degrade to showing nothing
    rather than a wrong matchup."""
    def _from_dict(d):
        if isinstance(d, dict) and (d.get('abbreviation') or d.get('displayName')):
            return {"abbrev": d.get('abbreviation', '') or '', "name": d.get('displayName', '') or ''}
        return None

    found = _from_dict(game.get('opponent'))
    if found:
        return found

    event_id = game.get('eventId') or game.get('id')
    if event_id and isinstance(root_events, dict):
        ev = root_events.get(str(event_id)) or root_events.get(event_id)
        if isinstance(ev, dict):
            found = _from_dict(ev.get('opponent'))
            if found:
                return found

    at_vs = game.get('atVs')
    if isinstance(at_vs, str) and at_vs.strip():
        token = at_vs.replace('vs', '').replace('@', '').strip()
        if token:
            return {"abbrev": token, "name": ""}

    return None


def _extract_game_date(game, root_events):
    """Best-effort date for one gamelog event -- same honesty-first,
    try-several-shapes approach as _extract_game_opponent just above
    (added 2026-10-26, after a real [DIAG] log confirmed the inline
    'gameDate'/'date'/'eventDate' fields this used to rely on ARE
    missing on ESPN's actual response, silently tripping the "falling
    back to API order as-is" branch below -- the leading suspect for
    Orange Line showing the wrong games/wrong order for real players
    (user report, 2026-10-26: DeAndre Ayton's Rebounds and LaMelo
    Ball's 3-Pointers Made history both failed to match real box
    scores/odds, on two different stats for two different players,
    which points at something upstream of any single stat's column
    lookup -- this ordering bug is exactly that kind of upstream
    issue).

    Tries, in order:
      1. The same inline fields previously tried directly.
      2. The SAME event cross-referenced by id against this response's
         top-level 'events' -- exactly like _extract_game_opponent
         already does (root_events' real shape, dict-keyed-by-id vs a
         plain list, is handled either way, same as there).
    Returns a date string, or None if nothing matched -- the caller
    already has a visible, documented fallback for None (sorts by API
    order and prints a [DIAG] line), so this never has to guess."""
    inline = game.get('gameDate') or game.get('date') or game.get('eventDate')
    if inline:
        return inline

    event_id = game.get('eventId') or game.get('id')
    if not event_id:
        return None

    ev = None
    if isinstance(root_events, dict):
        ev = root_events.get(str(event_id)) or root_events.get(event_id)
    elif isinstance(root_events, list):
        ev = next((e for e in root_events
                   if isinstance(e, dict) and str(e.get('id')) == str(event_id)), None)

    if isinstance(ev, dict):
        return ev.get('date') or ev.get('gameDate') or ev.get('eventDate')
    return None


def get_player_vs_opponent(league_key, athlete_id, stat_key, opponent_abbr, opponent_name):
    """This player's raw per-game values (current + prior season,
    whichever have already been fetched via get_player_gamelog) from
    games specifically against `opponent_abbr`/`opponent_name` -- the
    "matchup history vs this exact opponent" props.cash has and Orange
    Line's own recent-form screens don't (those are opponent-agnostic).

    Reads ONLY from player_gamelog_meta_cache -- never fetches on its
    own -- so this costs zero extra API calls on top of whatever Orange
    Line was already pulling for this player's props, but also means it
    can only see opponent data for seasons a normal prop call already
    touched (current season, and prior season only if current season's
    fetch came back empty). Returns [] whenever nothing matched --
    which, given _extract_game_opponent's own unconfirmed-shape caveat
    above, may mean "no data available to tell" rather than a genuine
    "never played them" -- never treat an empty list here as proof of
    anything."""
    if not opponent_abbr and not opponent_name:
        return []
    out = []
    current_year = _current_season_year(league_key)
    for season in (current_year, current_year - 1):
        meta = player_gamelog_meta_cache.get((league_key, athlete_id, stat_key, season), [])
        for date_str, value, opp in meta:
            if not opp:
                continue
            abbr_match = bool(opponent_abbr) and opp.get('abbrev', '').lower() == opponent_abbr.lower()
            name_match = bool(opponent_name) and opp.get('name') and opponent_name.lower() in opp.get('name', '').lower()
            if abbr_match or name_match:
                out.append(value)
    return out


def _parse_plain_stat(raw):
    """Default value parser -- REB/AST/PTS/MIN are confirmed-plain
    numbers on this endpoint, so this is just float()."""
    return float(raw)


def _parse_makes_attempts(raw):
    """Value parser for a combined 'makes-attempts' stat, e.g. 3PT
    commonly rendering as "3-7" (3 made, 7 attempted) rather than a
    separate made-only column -- UNCONFIRMED for this specific gamelog
    endpoint (no [DIAG] sample gathered so far happened to include a
    3PT value), same honesty-first caveat as every other field in this
    file not yet proven against a live response. Tries the
    "makes-attempts" shape first (splits on '-', keeps the made count);
    falls back to treating the whole field as a plain number, in case
    this one turns out to already be made-only like every OTHER
    confirmed stat here. Returns None (not 0) on total failure, so the
    caller can skip the game rather than silently recording a zero."""
    s = str(raw).strip()
    if '-' in s:
        made_str = s.split('-', 1)[0].strip()
        try:
            return float(made_str)
        except (ValueError, TypeError):
            return None
    try:
        return float(s)
    except (ValueError, TypeError):
        return None


gamelog_response_cache = {}  # (league_key, athlete_id, season) -> requests.Response


def _get_gamelog_response(league_key, athlete_id, season):
    """ONE HTTP request per (athlete, season), shared by every stat. REB, AST,
    PTS, 3PT and MIN all read the SAME ESPN gamelog response (only which label
    they pick out of it differs), but each used to trigger its own identical
    request -- 5x the calls, each followed by REQUEST_DELAY, which is what made
    the workflow take about an hour (user report, 2026-11-05). Failed requests
    (None) are not cached, so a transient failure is still retried."""
    key = (league_key, athlete_id, season)
    if key in gamelog_response_cache:
        return gamelog_response_cache[key]
    r = _get(GAMELOG_BASE_FMT.format(league=league_key, athlete_id=athlete_id), params={"season": season})
    if r is not None:
        gamelog_response_cache[key] = r
    return r


def _fetch_gamelog_values(league_key, athlete_id, stat_key, season, value_parser=_parse_plain_stat):
    """Same defensive parsing as Blitz IQ's _fetch_gamelog_values --
    identical API family, identical uncertainty about exact label names,
    so identical treatment: try the plausible label, print a diagnostic
    with the REAL labels found if it doesn't match, never guess silently.

    ORDER FIX (Orange Line only, not carried in Blitz IQ): Blitz IQ's own
    comments flag that this event list's chronological order was never
    confirmed -- fine there, since nothing in that script depends on
    "most recent" specifically. Orange Line's Real Streak DOES depend on
    it (walking backward from the most recent game), so this version
    explicitly captures each game's date where available and SORTS by
    it, rather than trusting whatever order the API happens to return.
    If no date field is found at all, falls back to API order as-is and
    prints a diagnostic -- so a missing date field degrades visibly
    (streak feature may be unreliable) instead of silently.

    value_parser (added for 3-Pointers Made, user request, 2026-10-25):
    REB/AST/PTS/MIN are confirmed-plain numbers and use the default
    _parse_plain_stat (a thin float() wrapper, same behavior as before
    this parameter existed). 3PT is passed _parse_makes_attempts
    instead, since ESPN's shooting splits are commonly rendered as a
    combined "makes-attempts" string rather than a made-only column."""
    global _OPPONENT_SHAPE_LOGGED
    r = _get_gamelog_response(league_key, athlete_id, season)
    dated_values = []  # (date_str_or_None, value, opponent_dict_or_None)
    if r is None:
        print(f"    [!] gamelog fetch failed for athlete {athlete_id}, season {season} (no response)")
        return dated_values
    try:
        data = r.json()
        root_events = data.get('events')  # see _extract_game_opponent's cross-reference path
        top_keys = list(data.keys())
        if top_keys == ['filters']:
            print(f"    [!] gamelog for athlete {athlete_id}, season {season}: still only got 'filters' even with season param.")
        season_data = data.get('seasonTypes', [])
        if not season_data and top_keys != ['filters']:
            print(f"    [!] gamelog for athlete {athlete_id}, season {season}: no 'seasonTypes' key. Top-level keys: {top_keys}")

        root_labels = data.get('labels') or data.get('names') or data.get('displayNames')
        if season_data and not root_labels:
            print(f"    [DIAG] athlete {athlete_id}, season {season}: no root-level labels/names/displayNames. Top-level keys: {top_keys}")

        # CONFIRMED bug, 2026-10-27: season_data was being looped over
        # in full with no filter for season TYPE -- ESPN's 'seasonTypes'
        # list holds preseason, regular season, and (eventually)
        # postseason as SEPARATE entries, and this was silently
        # concatenating all of them into one "this season" game list.
        # Caught because SGA's "100% This Season" card showed 6/6 games
        # by Oct 27, but the Thunder's real schedule (confirmed via web
        # search of the official 2026-27 schedule) shows only 4 games
        # played by that date -- the extra 2 match their October
        # preseason slate. Filtering to the regular-season entry only
        # below. ESPN's exact field name for season type isn't confirmed
        # from a live response in this environment, so this tries a few
        # plausible shapes (displayName/name/shortDisplayName, plus a
        # 'type' field that may itself be a dict) and only filters when
        # at least one entry is positively identified as regular season
        # -- if none can be identified, it logs a loud diagnostic and
        # falls back to the old include-everything behavior rather than
        # risk silently dropping all games on an unexpected shape.
        def _season_type_name(st):
            name = st.get('displayName') or st.get('name') or st.get('shortDisplayName') or ''
            type_field = st.get('type')
            if isinstance(type_field, dict):
                type_name = type_field.get('name') or type_field.get('type') or type_field.get('abbreviation') or ''
            else:
                type_name = type_field or ''
            return f"{name} {type_name}".strip().lower()

        regular_season_data = [st for st in season_data if 'regular' in _season_type_name(st)]
        if regular_season_data:
            season_data = regular_season_data
        elif season_data:
            print(f"    [DIAG] athlete {athlete_id}, season {season}: couldn't identify a 'regular season' "
                  f"entry among {len(season_data)} seasonTypes entries -- shapes seen: "
                  f"{[{k: st.get(k) for k in ('displayName', 'name', 'shortDisplayName', 'type')} for st in season_data]}. "
                  f"Including ALL season types (may mix preseason/postseason games into 'this season' counts) "
                  f"until this is confirmed against a real response.")

        printed_sample = False
        for st in season_data:
            # Logs EVERY category now, not just the first -- if ESPN's
            # response actually carries more than one category here
            # (e.g. a totals/split row alongside the real per-game
            # list), the old "only log the first" version would have
            # hidden that completely, silently concatenating whatever
            # categories exist into one game list. Added 2026-10-26
            # alongside _extract_game_date, chasing the same user
            # report (see that function's own comment).
            cats = st.get('categories', [])
            for cat in cats:
                cat_events = cat.get('events', [])
                print(f"    [DIAG] athlete {athlete_id}, season {season}: category "
                      f"'{cat.get('type') or cat.get('displayName') or '?'}' has {len(cat_events)} events, "
                      f"keys: {list(cat.keys())}")
                if not printed_sample:
                    print(f"    [DIAG] athlete {athlete_id}, season {season}: {len(cats)} total categories, "
                          f"root_labels sample: {str(root_labels)[:200]}")
                    printed_sample = True
                if not root_labels:
                    continue
                for game in cat_events:
                    stats = game.get('stats', [])
                    if stat_key in root_labels:
                        idx = root_labels.index(stat_key)
                        try:
                            value = value_parser(stats[idx])
                        except (IndexError, ValueError, TypeError):
                            continue
                        if value is None:
                            continue
                        date_str = _extract_game_date(game, root_events)
                        opp = _extract_game_opponent(game, root_events)
                        dated_values.append((date_str, value, opp))
        if season_data and not dated_values:
            print(f"    [!] gamelog for athlete {athlete_id}, season {season}, stat '{stat_key}': no matching values found "
                  f"-- stat_key likely doesn't match ESPN's actual label name. Check the [DIAG] line above for real labels.")
    except Exception as e:
        print(f"  [!] couldn't parse gamelog for athlete {athlete_id}, season {season}: {e}")

    if dated_values and all(d is not None for d, _, _ in dated_values):
        dated_values.sort(key=lambda t: t[0])  # guarantees oldest -> newest
    elif dated_values:
        print(f"    [DIAG] athlete {athlete_id}, season {season}, stat '{stat_key}': some/all games missing a "
              f"date field -- falling back to API order as-is. Real Streak for this player may be unreliable "
              f"until this is confirmed against a real response.")

    if dated_values and not _OPPONENT_SHAPE_LOGGED and all(opp is None for _, _, opp in dated_values):
        print(f"    [DIAG] athlete {athlete_id}, season {season}: no opponent field found on any gamelog event "
              f"(checked inline 'opponent', a top-level 'events' cross-reference, and 'atVs') -- matchup-history "
              f"vs a specific opponent will show nothing until this is confirmed against a real response.")
        _OPPONENT_SHAPE_LOGGED = True

    player_gamelog_meta_cache[(league_key, athlete_id, stat_key, season)] = \
        [(d, v, opp) for d, v, opp in dated_values]
    return [v for _, v, _ in dated_values]


def get_player_gamelog(league_key, athlete_id, stat_key, value_parser=_parse_plain_stat):
    # value_parser isn't part of the cache key -- a given (league, athlete,
    # stat) is only ever fetched with one parser in practice (PROP_CONFIG
    # fixes the pairing per stat_key), so this mirrors the existing
    # cache-key shape rather than adding a parser identity to it.
    cache_key = (league_key, athlete_id, stat_key)
    if cache_key in player_gamelog_cache:
        return player_gamelog_cache[cache_key]
    current_year = _current_season_year(league_key)
    values = _fetch_gamelog_values(league_key, athlete_id, stat_key, current_year, value_parser=value_parser)
    if not values:
        values = _fetch_gamelog_values(league_key, athlete_id, stat_key, current_year - 1, value_parser=value_parser)
    values = values[-RECENT_GAMES:]  # oldest-first list -- last N entries ARE the most recent N games
    player_gamelog_cache[cache_key] = values
    return values


PROP_CONFIG = {
    'REB': {'stat': 'REB', 'label': 'Rebounds', 'prior': 5.5},
    'AST': {'stat': 'AST', 'label': 'Assists', 'prior': 3.0},
    'PTS': {'stat': 'PTS', 'label': 'Points', 'prior': 10.0},
    # 3-Pointers Made (user request, 2026-10-25). 'stat': '3PT' is the
    # confirmed-live root label (seen in project_player_props' own 'MIN'
    # comment: [...'3PT','3P%'...]) -- but that confirmation only covers
    # the LABEL existing, not its value shape, so this pairs it with
    # _parse_makes_attempts rather than the plain-float default every
    # other stat here uses. prior=1.2 is a rough role-player-average
    # starting point (lower than REB/AST's priors, matching that most
    # rotation players make 0-2 threes/game) -- easy to retune once real
    # data is flowing.
    '3PM': {'stat': '3PT', 'label': '3-Pointers Made', 'prior': 1.2, 'value_parser': _parse_makes_attempts},
}


PACE_SCALE_MIN = 0.85
PACE_SCALE_MAX = 1.15
MIN_REST_RISK_RATIO = 0.70  # last game's minutes vs recent avg, below this -> flagged
MIN_REST_RISK_FLOOR = 15.0  # don't flag bench noise -- only players averaging real minutes


def project_player_props(league_key, team_id, pts_scale=1.0):
    """pts_scale (user request, 2026-10-22 -- "will top scorers hit their
    average point zone" given the pace matchup): scales pts_proj by how
    much MORE or LESS this team is projected to score in TONIGHT's
    specific matchup vs their own season average, i.e.
    exp_team / team_form['avg_scored'] from predict_team_total() --
    already accounts for both pace AND the opponent's own defense
    (exp_home/exp_away are themselves scored * opponent_allowed/lg_allowed),
    so this is a better-grounded adjustment than reapplying the blunt
    pace label a second time. Clamped to [0.85, 1.15] -- same defensive
    clamping philosophy as predict_team_total()'s own lh/la bounds --
    so one early-season outlier game can't send a player's whole
    projection off a cliff. Caller passes 1.0 (the default) when no team
    form was available, leaving pts_proj unadjusted. Scoped to points
    only, per the specific ask -- rebounds/assists/RA are untouched."""
    roster = get_roster(league_key, team_id)
    if not roster:
        print(f"    no roster found for team {team_id} — 0 player props possible")
    props = []
    for player in roster:
        if not player.get('id'):
            continue
        rebs = get_player_gamelog(league_key, player['id'], PROP_CONFIG['REB']['stat'])
        asts = get_player_gamelog(league_key, player['id'], PROP_CONFIG['AST']['stat'])
        pts = get_player_gamelog(league_key, player['id'], PROP_CONFIG['PTS']['stat'])
        if len(rebs) < 3 or len(asts) < 3 or len(pts) < 3 or len(rebs) != len(asts) or len(rebs) != len(pts):
            # [DIAG] added 2026-10-27, same user report as the ROSTER_CAP
            # comment above -- a skip here was previously silent, so a
            # whole team's worth of real starters going missing from the
            # Top Shooters/Rebounders/Playmakers block left no trace of
            # WHY. Now every skip names the player and the exact counts
            # that failed the floor/mismatch check.
            print(f"    [DIAG] {player['name']} (team {team_id}): skipped from props -- "
                  f"REB={len(rebs)} AST={len(asts)} PTS={len(pts)} games (need 3+ each, matching counts)")
            continue  # not enough data, or mismatched game counts between
                        # the separate stat pulls -- skip rather than pair
                        # up games that may not actually correspond
        n = len(rebs)
        reb_proj = shrink(recency_weighted(rebs), n, _prior(league_key, 'REB'))
        ast_proj = shrink(recency_weighted(asts), n, _prior(league_key, 'AST'))
        pts_proj_raw = shrink(recency_weighted(pts), n, _prior(league_key, 'PTS'))
        pts_proj = pts_proj_raw * pts_scale
        ra_values = [r + a for r, a in zip(rebs, asts)]
        ra_proj = reb_proj + ast_proj

        # 3-Pointers Made (user request, 2026-10-25) -- fetched and
        # gated SEPARATELY from the REB/AST/PTS trio above rather than
        # folded into that same mismatch check: _parse_makes_attempts is
        # unconfirmed against a live response (see its own docstring)
        # and may legitimately drop more games than the plain-float
        # stats do, so a thin/failed 3PT pull degrades to "no 3PM prop
        # for this player" rather than killing their REB/AST/PTS/RA
        # props too. tpm_n_games tracked separately from `n` for the
        # same reason -- build_legs uses it instead of `n` for this
        # stat's own game-count display.
        tpm = get_player_gamelog(league_key, player['id'], PROP_CONFIG['3PM']['stat'],
                                  value_parser=PROP_CONFIG['3PM']['value_parser'])
        tpm_proj, tpm_n_games = None, 0
        if len(tpm) >= 3:
            tpm_n_games = len(tpm)
            tpm_proj = round(shrink(recency_weighted(tpm), tpm_n_games, _prior(league_key, '3PM')), 1)

        # Minutes/rest risk (user request, same turn) -- same gamelog
        # endpoint already hit for REB/AST/PTS, 'MIN' is one of the same
        # root-level labels (confirmed live via the [DIAG] sample the
        # user shared earlier: ['MIN','FG','FG%','3PT','3P%','FT','FT%',
        # 'REB','AST','BLK','STL','PF','TO','PTS']). Best-effort: missing
        # or short minutes data just leaves rest_risk False rather than
        # blocking the rest of this player's prop.
        # Blocks / Steals (user request, 2026-11-17: season-streak markets
        # matching the book's Blocks / Steals / Pts+Ast+Reb tabs). 'BLK' and
        # 'STL' are confirmed root labels (see the MIN comment above); this
        # only fills player_gamelog_meta_cache for the 100% This Season panel
        # and reuses the already-cached gamelog response, so it costs no
        # extra HTTP requests.
        for _k in ('BLK', 'STL'):
            get_player_gamelog(league_key, player['id'], _k)

        mins = get_player_gamelog(league_key, player['id'], 'MIN')
        min_avg, min_last, rest_risk = None, None, False
        if len(mins) >= 3:
            min_avg = round(recency_weighted(mins), 1)
            min_last = mins[-1]
            rest_risk = min_avg >= MIN_REST_RISK_FLOOR and min_last < MIN_REST_RISK_RATIO * min_avg

        props.append({
            'name': player['name'], 'player_id': player['id'], 'position': player.get('position', ''),
            'reb_proj': round(reb_proj, 1), 'ast_proj': round(ast_proj, 1), 'ra_proj': round(ra_proj, 1),
            'pts_proj': round(pts_proj, 1), 'pts_proj_raw': round(pts_proj_raw, 1),
            'tpm_proj': tpm_proj,
            'min_avg': min_avg, 'min_last': min_last, 'rest_risk': rest_risk,
            'rebs': rebs, 'asts': asts, 'ra_values': ra_values, 'pts': pts, 'tpm': tpm,
            'n_games': n, 'tpm_n_games': tpm_n_games,
        })
    return props


def safe_line(mean, factor=0.72, round_to=0.5):
    if mean is None:
        return None
    raw_line = mean * factor
    line = math.floor(raw_line * 2) / 2
    if line < 0.5:
        line = 0.5
    threshold = int(math.floor(line)) + 1
    prob = 1 - poisson_cdf(threshold - 1, mean)
    return {"line": line, "prob": round(prob * 100), "avg": mean}


def hit_rate(values, line):
    if not values:
        return None
    hits = sum(1 for v in values if v > line)
    return {"hits": hits, "total": len(values)}


LEAGUE_FALLBACK_AVG = {"nba": 113.0, "wnba": 82.0,
                       "mens-college-basketball": 72.0, "womens-college-basketball": 66.0}  # only used if literally no team
                                                        # in a league has any form data yet


def _college_best_rank(event):
    """Best (lowest) AP/curated rank among the two teams, or None. The
    'curatedRank': {'current': N} field on scoreboard competitors is the
    usual ESPN shape but unconfirmed for this endpoint -- see the [DIAG]
    in select_college_games."""
    best = None
    for c in (event.get('competitions') or [{}])[0].get('competitors', []):
        r = (c.get('curatedRank') or {}).get('current')
        try:
            r = int(r)
        except (TypeError, ValueError):
            continue
        if 1 <= r <= COLLEGE_RANK_CUTOFF and (best is None or r < best):
            best = r
    return best


def select_college_games(events, league_name):
    """"Top games only": unfinished games with at least one team ranked
    COLLEGE_RANK_CUTOFF or better, best-ranked first, capped at
    COLLEGE_MAX_GAMES. If NO game carries a rank (early season, or the rank
    field isn't where this expects it), falls back to the first
    COLLEGE_MAX_GAMES unfinished games ESPN lists and says so."""
    open_events = [e for e in events
                   if not ((e.get('competitions') or [{}])[0].get('status', {}).get('type', {}).get('completed'))]
    ranked = [(r, e) for e in open_events for r in [_college_best_rank(e)] if r is not None]
    print(f"  [DIAG] {league_name}: {len(open_events)} unfinished game(s) on the scoreboard, "
          f"{len(ranked)} with a team ranked in the top {COLLEGE_RANK_CUTOFF}")
    if ranked:
        ranked.sort(key=lambda x: (x[0], x[1].get('date', '')))
        return [e for _, e in ranked[:COLLEGE_MAX_GAMES]]
    if open_events:
        print(f"  [DIAG] {league_name}: no ranked-team field found -- using the first "
              f"{COLLEGE_MAX_GAMES} games ESPN lists instead")
    return open_events[:COLLEGE_MAX_GAMES]


def build_predictions():
    predictions = []
    for league in LEAGUES:
        league_key, league_name = league["key"], league["name"]
        is_college = bool(league.get("college"))
        all_forms = {}
        if is_college:
            # ~360 teams: fetching every team's form up front would be ~360
            # requests per league. Form is fetched lazily for just the teams
            # in the selected games (get_team_form is cached), and the league
            # averages are the fixed fallbacks above.
            print(f"\n{league_name}: college league -- team form fetched only for selected games")
            lg_scored, lg_allowed = league_averages([], LEAGUE_FALLBACK_AVG.get(league_key, 70.0))
        else:
            print(f"\nFetching {league_name} teams…")
            teams = get_teams(league_key)
            if not teams:
                print(f"No {league_name} teams returned — skipping this league for now, "
                      f"still trying the others.")
                continue

            print(f"Fetching {league_name} team form for {len(teams)} teams…")
            for t in teams:
                tid = t['team']['id']
                all_forms[tid] = get_team_form(league_key, tid)
            lg_scored, lg_allowed = league_averages(all_forms.values(), LEAGUE_FALLBACK_AVG.get(league_key, 100.0))
        print(f"  {league_name} averages: {lg_scored:.1f} scored/game, {lg_allowed:.1f} allowed/game")

        print(f"Fetching {league_name}'s scoreboard for today and tomorrow…")
        now_et = datetime.now(EASTERN)
        today_et = now_et.strftime('%Y%m%d')
        tomorrow_et = (now_et + timedelta(days=1)).strftime('%Y%m%d')
        events_today = get_scoreboard(league_key, today_et)
        events_tomorrow = get_scoreboard(league_key, tomorrow_et)
        seen_ids = set()
        events = []
        for ev in events_today + events_tomorrow:
            eid = ev.get('id')
            if eid and eid in seen_ids:
                continue  # same game showed up in both pulls -- keep the first copy only
            if eid:
                seen_ids.add(eid)
            events.append(ev)
        if is_college:
            events = select_college_games(events, league_name)
        print(f"{len(events)} {league_name} games today & tomorrow "
              f"({len(events_today)} today, {len(events_tomorrow)} tomorrow)")

        for e in events:
            comp = e.get('competitions', [{}])[0]
            competitors = comp.get('competitors', [])
            home = next((c for c in competitors if c.get('homeAway') == 'home'), None)
            away = next((c for c in competitors if c.get('homeAway') == 'away'), None)
            if not home or not away:
                continue
            if comp.get('status', {}).get('type', {}).get('completed'):
                continue

            h_id, a_id = home['team']['id'], away['team']['id']
            h_form = all_forms.get(h_id) or get_team_form(league_key, h_id)
            a_form = all_forms.get(a_id) or get_team_form(league_key, a_id)
            team_total_proj = {}
            pace = None
            home_pts_scale, away_pts_scale = 1.0, 1.0
            if h_form and a_form:
                team_total_proj = predict_team_total(h_form, a_form, lg_scored, lg_allowed)
                pace = pace_matchup(h_form, a_form, lg_scored, lg_allowed)
                # Points pace-adjustment scale -- see project_player_props()'s
                # own docstring for why this ratio (not the pace label) is
                # used. avg_scored is already a confirmed-nonzero value by
                # the time a form dict exists (get_team_form only returns
                # one once it has at least one completed game).
                if team_total_proj.get('exp_home') is not None:
                    home_pts_scale = min(max(team_total_proj['exp_home'] / h_form['avg_scored'],
                                              PACE_SCALE_MIN), PACE_SCALE_MAX)
                if team_total_proj.get('exp_away') is not None:
                    away_pts_scale = min(max(team_total_proj['exp_away'] / a_form['avg_scored'],
                                              PACE_SCALE_MIN), PACE_SCALE_MAX)
            else:
                print(f"    no team form for one/both sides of {away['team']['displayName']} @ "
                      f"{home['team']['displayName']} — Team/Game Total skipped for this game, "
                      f"player props unaffected")

            print(f"  Player props: {away['team']['displayName']} @ {home['team']['displayName']} ({league_name})")
            home_props = project_player_props(league_key, h_id, pts_scale=home_pts_scale)
            away_props = project_player_props(league_key, a_id, pts_scale=away_pts_scale)
            predictions.append({
                'date': e.get('date', ''), 'game_id': e.get('id'),
                'league': league_name,
                'match': f"{away['team']['displayName']} @ {home['team']['displayName']}",
                'home_team': home['team']['displayName'], 'away_team': away['team']['displayName'],
                # Abbreviations, for matching against get_player_vs_opponent's
                # opponent tags (matchup-history feature, see that function) --
                # UNCONFIRMED field on this scoreboard competitor shape, same
                # defensive '' fallback as get_roster's own position lookup.
                'home_abbr': home['team'].get('abbreviation', ''), 'away_abbr': away['team'].get('abbreviation', ''),
                'home_team_id': h_id, 'away_team_id': a_id,
                'home_props': home_props, 'away_props': away_props,
                'home_form': h_form, 'away_form': a_form, 'pace': pace,
                # NBA-only (PLAYSTYLE_MATRIX has no WNBA entries) -- returns
                # None for WNBA games and for any NBA team name mismatch,
                # which the card template below already treats as "section
                # not shown" rather than an error.
                'playstyle': build_playstyle_matchup(home['team']['displayName'], away['team']['displayName']),
                **team_total_proj,
            })
    return predictions


def build_team_stat_entries(predictions):
    """Tracker entries for the team rebound/assist/3PT markets, for
    CALIBRATION: the combined over/under at the middle line (value = model
    P(over); a 'hit' means it went over) and the 1X2 top pick (value = model
    P(that pick); a 'hit' means it was right). Pending until graded."""
    out = []
    for p in predictions:
        game_id = p.get('game_id')
        if not game_id:
            continue
        date_key = (p.get('date') or '')[:10]
        fh = first_half_params(p)
        if fh:
            # Spread check: 'hit' = the real first-half margin landed within one
            # sd of the model's mean (the model says that should be ~68%).
            out.append({'match': p['match'], 'league': p.get('league'), 'game_id': game_id,
                        'game_date': date_key, 'stat_key': '1H', 'scanner': 'first_half_margin',
                        'market': '1st-half margin within +/-1 sd', 'prob': 0.6827, 'line': None,
                        'pred_mean': round(fh[0], 3), 'sd': fh[1]})
        for key, label, step, stat_label in TEAM_STAT_SPECS:
            mh = team_stat_total(p.get('home_props'), key)
            ma = team_stat_total(p.get('away_props'), key)
            if mh is None or ma is None:
                continue
            base = {'match': p['match'], 'league': p.get('league'), 'game_id': game_id,
                    'game_date': date_key, 'stat_key': stat_label}
            mu, ladder = stat_over_ladder(mh, ma, step)
            mid = min(ladder, key=lambda r: abs(r[0] - mu)) if ladder else None
            if mid:
                out.append(dict(base, scanner='team_stat_ou', market=f'Team {label} Over {mid[0]:g} (combined)',
                                prob=mid[1], line=mid[0]))
            ph, pt, pa = stat_1x2(mh, ma)
            pick, prob = max(('home', ph), ('tie', pt), ('away', pa), key=lambda t: t[1])
            team = {'home': p['home_team'], 'away': p['away_team'], 'tie': 'Tie'}[pick]
            out.append(dict(base, scanner='team_stat_1x2', market=f'Team {label} 1X2: {team}',
                            prob=prob, line=None, pick=pick))
    return out


def build_legs(predictions):
    legs = []
    for p in predictions:
        match_label = p["match"]
        game_id = p.get("game_id")
        game_date = (p.get("date") or "")[:10]
        league_name = p.get("league", "")
        hf, af = p.get("home_form"), p.get("away_form")

        if hf and af and p.get("exp_home") is not None:
            # factor=1.0 -- unlike player props, a Team/Game Total line
            # needs to sit at the model's actual projected number, not
            # shaded down by the same 0.72 margin player props use. The
            # shared default produced lines ~28% below the projection
            # (e.g. a 230.6pt projected game total printing "Over 166.0"),
            # a number no real book offers -- user report, 2026-10-21.
            home_total = normal_prop(p["exp_home"], DEFAULT_TEAM_STD, factor=1.0)
            if home_total:
                legs.append({
                    "match": f"{match_label} ({league_name})",
                    "market": f"{p['home_team']} Over {home_total['line']} Points",
                    "prob": home_total["prob"], "category": "Team Total",
                    "hit_rate": hit_rate(hf.get("scored_list"), home_total["line"]),
                    "detail": f"{league_name} · proj {home_total['avg']} pts ({hf['n_games']}gm"
                              f"{' · last season' if hf.get('source') == 'prior_season' else ''})",
                    "history": "/".join(str(v) for v in hf.get("scored_list", [])),
                    "game_id": game_id, "game_date": game_date, "line": home_total["line"],
                    "is_home": True, "league": league_name,
                })
            away_total = normal_prop(p["exp_away"], DEFAULT_TEAM_STD, factor=1.0)
            if away_total:
                legs.append({
                    "match": f"{match_label} ({league_name})",
                    "market": f"{p['away_team']} Over {away_total['line']} Points",
                    "prob": away_total["prob"], "category": "Team Total",
                    "hit_rate": hit_rate(af.get("scored_list"), away_total["line"]),
                    "detail": f"{league_name} · proj {away_total['avg']} pts ({af['n_games']}gm"
                              f"{' · last season' if af.get('source') == 'prior_season' else ''})",
                    "history": "/".join(str(v) for v in af.get("scored_list", [])),
                    "game_id": game_id, "game_date": game_date, "line": away_total["line"],
                    "is_home": False, "league": league_name,
                })
            game_total = normal_prop(p["exp_total"], p["total_std"], factor=1.0)
            if game_total:
                legs.append({
                    "match": f"{match_label} ({league_name})",
                    "market": f"Game Over {game_total['line']} Total Points",
                    "prob": game_total["prob"], "category": "Game Total",
                    # No hit_rate -- same reasoning as Blitz IQ: no real paired
                    # "these two teams' actual combined score" history exists.
                    "hit_rate": None,
                    "detail": f"{league_name} · proj {game_total['avg']} pts ({hf['n_games']}v{af['n_games']}gm)",
                    "history": None,
                    "game_id": game_id, "game_date": game_date, "line": game_total["line"],
                    "league": league_name,
                })

            for rung in both_teams_over_ladder(p["exp_home"], p["exp_away"]):
                if rung["prob"] <= 0 or rung["prob"] >= 100:
                    continue  # a 0% or 100% rung tells the user nothing a real ladder doesn't already imply
                legs.append({
                    "match": f"{match_label} ({league_name})",
                    "market": f"Both Teams Over {rung['threshold']} Points",
                    "prob": rung["prob"], "category": "Both Teams Total",
                    # Same reasoning as Game Total -- no real paired "both
                    # teams' actual scores together" history exists.
                    "hit_rate": None,
                    "detail": f"{league_name} · needs {p['home_team']} AND {p['away_team']} each "
                              f"{rung['threshold']}+ · proj {p['exp_home']} / {p['exp_away']}",
                    "history": None,
                    "game_id": game_id, "game_date": game_date, "line": rung["threshold"],
                    "league": league_name,
                })

        for team_name, props in [(p["home_team"], p.get("home_props") or []),
                                   (p["away_team"], p.get("away_props") or [])]:
            for prop in props:
                for stat_key, values, proj, label, n_games in [
                    ("REB", prop["rebs"], prop["reb_proj"], "Rebounds", prop["n_games"]),
                    ("AST", prop["asts"], prop["ast_proj"], "Assists", prop["n_games"]),
                    ("RA", prop["ra_values"], prop["ra_proj"], "Rebounds+Assists", prop["n_games"]),
                    ("PTS", prop["pts"], prop["pts_proj"], "Points", prop["n_games"]),
                    # 3-Pointers Made (user request, 2026-10-25) -- its own
                    # n_games (tpm_n_games), separate from the REB/AST/PTS
                    # trio's shared `n_games`, since _parse_makes_attempts
                    # can legitimately drop a different number of games
                    # (see project_player_props). tpm_proj is None whenever
                    # fewer than 3 games parsed, and safe_line(None) already
                    # returns None -- same "if not result: continue" skip
                    # below handles that with no extra check needed here.
                    ("3PM", prop["tpm"], prop["tpm_proj"], "3-Pointers Made", prop["tpm_n_games"]),
                ]:
                    result = safe_line(proj)
                    if not result:
                        continue

                    # Matchup history vs the EXACT upcoming opponent (user
                    # request, 2026-10-25, reverse-engineering props.cash) --
                    # scoped to PTS only to keep this to one stat while the
                    # underlying opponent-tag extraction is still unconfirmed
                    # against a live response (see get_player_vs_opponent's
                    # own docstring). Costs zero extra API calls: reads from
                    # whatever get_player_gamelog('PTS') already populated
                    # for this player a few lines up in project_player_props.
                    vs_opponent = None
                    if stat_key == "PTS":
                        is_home_leg = team_name == p["home_team"]
                        opp_abbr = p.get("away_abbr") if is_home_leg else p.get("home_abbr")
                        opp_name = p["away_team"] if is_home_leg else p["home_team"]
                        # league_name.lower() ("NBA"->"nba"/"WNBA"->"wnba")
                        # recovers the lowercase league_key get_player_gamelog
                        # was actually cached under -- true by construction of
                        # the LEAGUES config above, not a guess.
                        vs_values = get_player_vs_opponent(
                            league_name.lower(), prop["player_id"], "PTS", opp_abbr, opp_name)
                        if vs_values:
                            vs_opponent = {
                                "opponent": opp_name,
                                "values": vs_values,
                                "hit_rate": hit_rate(vs_values, result["line"]),
                            }

                    legs.append({
                        "match": f"{match_label} ({league_name})",
                        "market": f"{prop['name']} Over {result['line']} {label}",
                        "prob": result["prob"], "category": label,
                        "hit_rate": hit_rate(values, result["line"]),
                        "detail": f"{team_name} · {league_name} · proj {result['avg']} ({n_games}gm)",
                        "history": "/".join(str(v) for v in values),
                        "vs_opponent": vs_opponent,
                        "game_id": game_id, "game_date": game_date, "line": result["line"],
                        "player_id": prop["player_id"], "stat_key": stat_key,
                        "is_home": team_name == p["home_team"], "league": league_name,
                    })
    return legs


# --- Hot Form / Real Streak ---------------------------------------------
# Same distinction as every other tool in this suite -- "Hot Form" is an
# AVERAGE over the last HOT_FORM_MIN_GAMES games, which can flag a player
# even if their most recent game was quiet, as long as earlier games
# pulled the average up. "Real Streak" is a stricter, separate check:
# walking backward from the most recent game (now that _fetch_gamelog_values
# sorts by date rather than trusting API order) and counting how many in a
# ROW cleared a per-game threshold, stopping at the first one that didn't.
# PTS thresholds follow the same ratio every other stat here already uses
# between its Hot Form bar (an AVERAGE, so set higher) and its Real Streak
# bar (every one of several CONSECUTIVE games must individually clear it,
# so set lower) -- roughly 1.3x. Real Streak's 15.0 is per user request
# (2026-10-21: "include 15 point streak players"); Hot Form's 20.0 follows
# from that same ratio, not a separate request -- easy to retune later.
HOT_FORM_MIN = {"REB": 8.0, "AST": 5.0, "RA": 13.0, "PTS": 20.0,
                 # 3-Pointers Made (user request, 2026-10-25) -- a looser
                 # ~1.5x ratio to its own Real Streak bar below rather than
                 # the ~1.3x every other stat here uses, since 3PM is a much
                 # lower-count stat where that smaller gap would barely
                 # separate the two screens at all. Both numbers are a
                 # starting judgment call, not derived from real data yet --
                 # easy to retune once results are flowing.
                 "3PM": 3.0}
HOT_FORM_MIN_GAMES = 5
REAL_STREAK_THRESHOLD = {"REB": 6.0, "AST": 4.0, "RA": 10.0, "PTS": 15.0, "3PM": 2.0}
REAL_STREAK_MIN_LENGTH = 3
STAT_LABELS = {"REB": "Rebounds", "AST": "Assists", "RA": "Rebounds+Assists", "PTS": "Points", "3PM": "3-Pointers Made"}


def _last_n_avg(values, n):
    if len(values) < n:
        return None
    lastn = values[-n:]
    return round(sum(lastn) / len(lastn), 2), lastn


def _current_stat_streak(values, threshold):
    """values must be oldest-first (see _fetch_gamelog_values) -- walking
    in REVERSE goes from the most recent game backward."""
    streak = 0
    for v in reversed(values):
        if v >= threshold:
            streak += 1
        else:
            break
    return streak


# Hot Form / Real Streak panel switch (user request, 2026-11-05: "I just want
# to rely on the 100% this season"). False hides the panel from the page and
# stops logging those picks to the Results tracker; the code is untouched, so
# setting this back to True restores both. The "100% This Season" and Team
# Total panels are separate and unaffected.
SHOW_STREAK_PANEL = False


def build_hot_form_entries(predictions):
    entries = []
    for p in predictions:
        for team_name, props in [(p["home_team"], p.get("home_props") or []),
                                   (p["away_team"], p.get("away_props") or [])]:
            for prop in props:
                for stat_key, values in [("REB", prop["rebs"]), ("AST", prop["asts"]), ("RA", prop["ra_values"]),
                                          ("PTS", prop["pts"]), ("3PM", prop["tpm"])]:
                    result = _last_n_avg(values, HOT_FORM_MIN_GAMES)
                    if not result:
                        continue
                    avg, lastn = result
                    if avg >= HOT_FORM_MIN[stat_key]:
                        entries.append({
                            "name": prop["name"], "team": team_name, "league": p.get("league", ""),
                            "match": p["match"], "stat": stat_key, "avg": avg, "values": lastn,
                            "player_id": prop["player_id"], "game_id": p.get("game_id"),
                            "date": p.get("date", ""), "threshold": HOT_FORM_MIN[stat_key],
                        })
    entries.sort(key=lambda e: -e["avg"])
    return entries


def build_real_streak_entries(predictions):
    entries = []
    for p in predictions:
        for team_name, props in [(p["home_team"], p.get("home_props") or []),
                                   (p["away_team"], p.get("away_props") or [])]:
            for prop in props:
                for stat_key, values in [("REB", prop["rebs"]), ("AST", prop["asts"]), ("RA", prop["ra_values"]),
                                          ("PTS", prop["pts"]), ("3PM", prop["tpm"])]:
                    streak_len = _current_stat_streak(values, REAL_STREAK_THRESHOLD[stat_key])
                    if streak_len >= REAL_STREAK_MIN_LENGTH:
                        entries.append({
                            "name": prop["name"], "team": team_name, "league": p.get("league", ""),
                            "match": p["match"], "stat": stat_key, "streak_len": streak_len,
                            "streak_games": values[-streak_len:], "full_sample": streak_len >= len(values),
                            "player_id": prop["player_id"], "game_id": p.get("game_id"),
                            "date": p.get("date", ""), "threshold": REAL_STREAK_THRESHOLD[stat_key],
                        })
    entries.sort(key=lambda e: -e["streak_len"])
    return entries


# --- 100% This Season -----------------------------------------------------
# A stricter, SEASON-LONG cousin of Real Streak (user request, 2026-10-26,
# reverse-engineered from a props.cash-style "Props" screen showing e.g.
# "100% 3/3" / "100% 10/10" per player+line): every game played so far
# THIS SEASON clears the line, not just the last RECENT_GAMES=7 window Real
# Streak is capped to. Both an Over and an Under version, since the
# screenshot's own list mixes both directions.
#
# Reads straight from player_gamelog_meta_cache -- the FULL, un-trimmed
# per-game list _fetch_gamelog_values already builds for the CURRENT season
# before get_player_gamelog slices it down to RECENT_GAMES -- so this costs
# zero extra API calls, the same reuse trick get_player_vs_opponent already
# relies on. Only the current season's cache entry is read (never the
# prior-season fallback get_player_gamelog falls back to), since "this
# season only" is the whole point -- a player whose current season hasn't
# started yet just won't appear.
#
# Being a perfect-record check (every value must clear the line) makes this
# ORDER-INDEPENDENT, unlike Real Streak -- it doesn't matter whether
# _extract_game_date's cross-reference fix actually recovered every game's
# real date, since "all N values clear the line" gives the same answer
# regardless of what order those N values are listed in. It can still be
# thrown off by a DIFFERENT, not-yet-ruled-out failure mode though (extra or
# wrong games getting concatenated into the per-game list in the first
# place, from _fetch_gamelog_values' per-category loop) -- the expanded
# [DIAG] category logging added alongside _extract_game_date will show that
# if it's happening.
#
# Lines reuse REAL_STREAK_THRESHOLD (Over) and a parallel, separately tuned
# SEASON_STREAK_UNDER_THRESHOLD (Under) -- both rough judgment calls like
# every other threshold in this file, not fitted to real data yet.
SEASON_STREAK_MIN_GAMES = 3  # "100%, 1/1" after one game isn't a signal worth flagging
SEASON_STREAK_UNDER_THRESHOLD = {"REB": 4.0, "AST": 2.0, "RA": 6.0, "PTS": 10.0, "3PM": 1.0,
                                 "PRA": 15.0}
# Blocks / Steals / Pts+Ast+Reb (user request, 2026-11-17, from the book's
# market tabs). Over-only for BLK/STL: "never blocked a shot all season" is
# mostly bench noise, so no Under line is defined for them. Thresholds are
# judgment calls, not fitted: 1+ block / 1+ steal in EVERY game, 25+ PRA.
SEASON_EXTRA_OVER = {"BLK": 1.0, "STL": 1.0, "PRA": 25.0}
STAT_LABELS.update({"BLK": "Blocks", "STL": "Steals", "PRA": "Points+Assists+Rebounds",
                    "PR": "Points+Rebounds", "PA": "Points+Assists"})
# Panel trimmed to the four lines that matter (user request, 2026-11-24:
# "kill the noise"): Over only, STRICTLY above the line, every game this
# season. Under, RA, Blocks, Steals and Pts+Ast+Reb are switched off by
# leaving them out of this dict (their helpers above are kept for reuse).
SEASON_ALLOW_MISS_FROM = 5
SEASON_PANEL_OVER = {"PTS": 17.0, "REB": 7.0, "AST": 4.0, "3PM": 2.0}
# Combo markets (user request 2026-12-02, from the book's Combos tab) live in
# their own LAST-7 Real Streak panel below, not in this season panel
# (user, same day: "make it last 7 real streak"). Lines are the SUM of the
# single-stat lines above -- consistent, but a judgment call, not fitted.
COMBO_STREAK_LINES = {"PRA": 28.0, "PR": 24.0, "PA": 21.0, "RA": 11.0}
COMBO_STREAK_WINDOW = 7       # same last-7 window as Real Streak (RECENT_GAMES)
COMBO_STREAK_MIN_LENGTH = 5   # consecutive most-recent games above the line
SEASON_COMBINED = {"RA": ("REB", "AST"), "PRA": ("PTS", "REB", "AST"),
                   "PR": ("PTS", "REB"), "PA": ("PTS", "AST")}


def _season_values(league_key, athlete_id, stat_key, year):
    """Full current-season values for a stat. Combined stats (RA, PRA) are
    summed game by game, matching games by date -- a game missing from any
    component, or lacking a date, is dropped rather than mis-paired.
    (RA never appeared in this panel before: nothing stored a 'RA' gamelog
    entry, so the lookup always came back empty.)"""
    parts = SEASON_COMBINED.get(stat_key)
    if not parts:
        dated = player_gamelog_meta_cache.get((league_key, athlete_id, stat_key, year))
        return [v for _, v, _ in dated] if dated else []
    maps = []
    for k in parts:
        dated = player_gamelog_meta_cache.get((league_key, athlete_id, k, year))
        if not dated or any(d is None for d, _, _ in dated):
            return []
        maps.append({d: v for d, v, _ in dated})
    common = sorted(set(maps[0]).intersection(*maps[1:]))
    return [sum(m[d] for m in maps) for d in common]


def build_season_perfect_entries(predictions):
    entries = []
    for p in predictions:
        league_key = p.get("league", "").lower()
        current_year = _current_season_year(league_key)  # NBA/WNBA differ -- see _current_season_year
        for team_name, props in [(p["home_team"], p.get("home_props") or []),
                                   (p["away_team"], p.get("away_props") or [])]:
            for prop in props:
                for stat_key, over_line in SEASON_PANEL_OVER.items():
                    values = _season_values(league_key, prop["player_id"], stat_key, current_year)
                    if len(values) < SEASON_STREAK_MIN_GAMES:
                        continue
                    hits = sum(1 for v in values if v > over_line)  # strictly above the line
                    # One miss allowed once there are SEASON_ALLOW_MISS_FROM+ games
                    # (user request 2026-11-24: 100% was too tight); below that
                    # a single miss would be 2/3 or 3/4 -- not worth flagging.
                    allowed_miss = 1 if len(values) >= SEASON_ALLOW_MISS_FROM else 0
                    if hits >= len(values) - allowed_miss:
                        entries.append({
                            "hits": hits,
                            "name": prop["name"], "team": team_name, "league": p.get("league", ""),
                            "match": p["match"], "stat": stat_key, "total": len(values), "values": values,
                            "player_id": prop["player_id"], "game_id": p.get("game_id"), "date": p.get("date", ""),
                            "direction": "over", "line": over_line,
                        })
    entries.sort(key=lambda e: (-(e["hits"] / e["total"]), -e["total"]))
    return entries


SEASON_PERFECT_ENTRY_TEMPLATE = """<div class="season-row" data-match="{match}" data-direction="{direction}" data-stat="{stat}" style="background:#241a14;border-radius:8px;padding:10px 12px;margin:8px 0;display:flex;gap:10px;align-items:flex-start">
  <div style="min-width:56px;text-align:center;background:#0f0a08;border:1px solid #10b981;border-radius:8px;padding:6px 4px;flex-shrink:0">
    <div style="font-size:9px;color:#998">{pct}%</div>
    <div style="font-size:15px;font-weight:bold;color:#10b981">{hits}/{total}</div>
  </div>
  <div style="flex:1;min-width:0">
    <div style="font-size:10px;color:#998">{league} · {match}</div>
    <div style="font-size:14px;font-weight:bold;margin:1px 0 4px">{name} ({team}) <span style="color:#998;font-weight:normal;font-size:11px">{direction_label} {line} {stat_label}</span></div>
    <div style="font-size:10px;color:#cbd5e1;overflow-wrap:anywhere;word-break:break-word;line-height:1.5">games this season: {values_str}</div>
  </div>
</div>"""

SEASON_FILTER_BAR = """<div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:10px;font-size:11px">
  <select id="seasonFixtureFilter" onchange="filterSeasonPerfect()" style="background:#0f0a08;border:1px solid #3a2a20;color:#f59e0b;padding:5px 8px;border-radius:6px">
    <option value="all">All Fixtures</option>
    {fixture_options}
  </select>
  <select id="seasonStatFilter" onchange="filterSeasonPerfect()" style="background:#0f0a08;border:1px solid #3a2a20;color:#f59e0b;padding:5px 8px;border-radius:6px">
    <option value="all">All Bet Types</option>
    {stat_options}
  </select>
</div>
<script>
function filterSeasonPerfect() {{
  var fixture = document.getElementById('seasonFixtureFilter').value;
  var stat = document.getElementById('seasonStatFilter').value;
  document.querySelectorAll('.season-row').forEach(function(row) {{
    var show = (fixture === 'all' || row.getAttribute('data-match') === fixture)
      && (stat === 'all' || row.getAttribute('data-stat') === stat);
    row.style.display = show ? 'flex' : 'none';
  }});
}}
</script>"""

SEASON_PERFECT_PANEL_TEMPLATE = """<div style="background:#1a1310;border-radius:12px;padding:16px;margin:12px 0;border:1px solid #3a2a20">
  <div style="font-size:14px;font-weight:bold;margin-bottom:10px">💯 100% This Season</div>
  <div style="font-size:11px;color:#998;margin-bottom:10px">
    Cleared the line shown in every game played THIS SEASON -- or all but one once
    a player has 5+ games (e.g. 15/16 = 94%). Resets each new season. A short season
    is still a short sample -- "3/3" means three games, not three months.
  </div>
  {filters}
  <div id="seasonPerfectRows">{cards}</div>
</div>"""


def render_season_perfect_panel(entries):
    if not entries:
        return ""
    seen_fixtures, seen_stats = [], []
    for e in entries:
        if e["match"] not in seen_fixtures:
            seen_fixtures.append(e["match"])
        if e["stat"] not in seen_stats:
            seen_stats.append(e["stat"])
    fixture_options = "".join(f'<option value="{m}">{m}</option>' for m in seen_fixtures)
    stat_options = "".join(f'<option value="{s}">{STAT_LABELS[s]}</option>' for s in seen_stats)
    cards = "".join(
        SEASON_PERFECT_ENTRY_TEMPLATE.format(
            match=e["match"], direction=e["direction"], stat=e["stat"], hits=e["hits"], total=e["total"], pct=round(100 * e["hits"] / e["total"]),
            league=e["league"], name=e["name"], team=e["team"],
            direction_label="Over" if e["direction"] == "over" else "Under", line=e["line"],
            stat_label=STAT_LABELS[e["stat"]], values_str=", ".join(f"{v:g}" for v in e["values"]),
        )
        for e in entries
    )
    filters = SEASON_FILTER_BAR.format(fixture_options=fixture_options, stat_options=stat_options)
    return SEASON_PERFECT_PANEL_TEMPLATE.format(recent=RECENT_GAMES, filters=filters, cards=cards)


# --- Combo Streaks (last 7) ------------------------------------------------
# Real-Streak logic (consecutive most-recent games, walking backward, stopping
# at the first game that does not clear the line) applied to the book's
# combo markets within the last COMBO_STREAK_WINDOW games. STRICTLY above the
# line, like the season panel. Reads the full-season dated gamelog cache via
# _season_values (combos are summed game by game, date-matched), so no extra
# requests. The single-stat Hot Form / Real Streak panel stays hidden.

def build_combo_streak_entries(predictions):
    entries = []
    for p in predictions:
        league_key = p.get("league", "").lower()
        current_year = _current_season_year(league_key)
        for team_name, props in [(p["home_team"], p.get("home_props") or []),
                                   (p["away_team"], p.get("away_props") or [])]:
            for prop in props:
                for stat_key, line in COMBO_STREAK_LINES.items():
                    values = _season_values(league_key, prop["player_id"], stat_key, current_year)
                    window = values[-COMBO_STREAK_WINDOW:]
                    streak = 0
                    for v in reversed(window):
                        if v > line:
                            streak += 1
                        else:
                            break
                    if streak >= COMBO_STREAK_MIN_LENGTH:
                        entries.append({
                            "name": prop["name"], "team": team_name, "league": p.get("league", ""),
                            "match": p["match"], "stat": stat_key, "line": line, "values": window,
                            "streak": streak, "player_id": prop["player_id"],
                            "game_id": p.get("game_id"), "date": p.get("date", ""),
                        })
    entries.sort(key=lambda e: (-e["streak"], e["name"]))
    return entries


def render_combo_streak_panel(entries):
    if not entries:
        return ""
    fixtures = sorted({e["match"] for e in entries})
    stats = [s for s in COMBO_STREAK_LINES if any(e["stat"] == s for e in entries)]
    rows = ""
    for e in entries:
        chips = "".join(
            f'<span style="display:inline-block;margin:1px 2px 1px 0;padding:1px 5px;border-radius:4px;font-size:10px;'
            f'background:{"#12301f" if v > e["line"] else "#3a1414"};color:{"#10b981" if v > e["line"] else "#f87171"}">{v:g}</span>'
            for v in e["values"])
        rows += (f'<div class="combo-row" data-match="{html_lib.escape(e["match"], quote=True)}" data-stat="{e["stat"]}" '
                 f'style="background:#241a14;border-radius:8px;padding:10px 12px;margin:8px 0;display:flex;gap:10px;align-items:flex-start">'
                 f'<div style="min-width:56px;text-align:center;background:#0f0a08;border:1px solid #f59e0b;border-radius:8px;padding:6px 4px;flex-shrink:0">'
                 f'<div style="font-size:9px;color:#998">STREAK</div>'
                 f'<div style="font-size:18px;font-weight:bold;color:#f59e0b">{e["streak"]}</div></div>'
                 f'<div style="flex:1;min-width:0"><div style="font-size:10px;color:#998">{html_lib.escape(e["league"])} · {html_lib.escape(e["match"])}</div>'
                 f'<div style="font-size:14px;font-weight:bold;margin:1px 0 4px">{html_lib.escape(e["name"])} ({html_lib.escape(e["team"])}) '
                 f'<span style="color:#998;font-weight:normal;font-size:11px">Over {e["line"]:g} {STAT_LABELS[e["stat"]]}</span></div>'
                 f'<div style="line-height:1.6">{chips}</div>'
                 f'<div style="font-size:10px;color:#998;margin-top:2px">{e["streak"]} straight above the line · last {len(e["values"])} games, oldest → newest</div></div></div>')
    sel = ('background:#0f0a08;border:1px solid #3a2a20;color:#f59e0b;padding:5px 8px;border-radius:6px')
    filters = (f'<div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:10px;font-size:11px">'
               f'<select id="comboFixtureFilter" onchange="filterComboStreak()" style="{sel}"><option value="all">All Fixtures</option>'
               + "".join(f'<option value="{html_lib.escape(m, quote=True)}">{html_lib.escape(m)}</option>' for m in fixtures) + '</select>'
               f'<select id="comboStatFilter" onchange="filterComboStreak()" style="{sel}"><option value="all">All Combos</option>'
               + "".join(f'<option value="{s}">{STAT_LABELS[s]}</option>' for s in stats) + '</select></div>')
    script = ("<script>function filterComboStreak(){var f=document.getElementById('comboFixtureFilter').value;"
              "var s=document.getElementById('comboStatFilter').value;"
              "document.querySelectorAll('.combo-row').forEach(function(r){"
              "r.style.display=((f==='all'||r.getAttribute('data-match')===f)&&(s==='all'||r.getAttribute('data-stat')===s))?'flex':'none';});}</script>")
    return ('<div style="background:#1a1310;border-radius:12px;padding:16px;margin:12px 0;border:1px solid #3a2a20">'
            '<div style="font-size:14px;font-weight:bold;margin-bottom:10px">🔥 Combo Streaks — Last 7</div>'
            f'<div style="font-size:11px;color:#998;margin-bottom:10px">Points+Assists+Rebounds, Points+Rebounds, Points+Assists and '
            f'Assists+Rebounds. A player appears when his {COMBO_STREAK_MIN_LENGTH}+ most recent games in a row (within the last '
            f'{COMBO_STREAK_WINDOW}) were all above the line; one bad game ends the streak. Lines are set by this tool, not the bookmaker — '
            f'compare with the price on offer.</div>{filters}{rows}{script}</div>')


# --- 100% Team Total ---------------------------------------------------
# Same "100% This Season" idea as above, but for a TEAM's own game total
# instead of a player prop -- user request, 2026-10-27: "100% team season
# total above 105". Reads from team_season_meta_cache, the full-season
# dated (date, scored, allowed) list get_team_form already builds (and
# now filters to regular season -- see _extract_all_completed_team_games)
# for zero extra API calls, same reuse trick as the player version.
#
# Over-only, fixed line, unlike the player panel's per-stat Over/Under
# pair -- that's what was asked for, not a limitation worth generalizing
# ahead of an actual second use case. A flat 105.0 line is an NBA-scale
# number; WNBA teams average meaningfully fewer points per game (see
# league_averages' own comment), so this will likely show NBA teams only
# -- an accurate reflection of the real scoring gap between the two
# leagues, not a bug, same as the Assists/Rebounds Over thresholds being
# lopsided toward Under for low-usage bigs.
SEASON_TEAM_TOTAL_MIN_GAMES = 3
SEASON_TEAM_TOTAL_OVER_LINE = 115.0  # raised from 105 -- user feedback 2026-10-27:
                                       # 105 was too soft, nearly every NBA team was
                                       # clearing it every game, so the panel wasn't
                                       # a meaningful "hot scoring" signal


def build_season_team_total_entries(predictions):
    entries = []
    seen = set()
    for p in predictions:
        league_key = p.get("league", "").lower()
        for team_name, team_id in [(p["home_team"], p.get("home_team_id")),
                                     (p["away_team"], p.get("away_team_id"))]:
            if not team_id:
                continue
            key = (league_key, team_id)
            if key in seen:
                continue  # same team can't appear twice in one slate (one game/day)
            seen.add(key)
            dated = team_season_meta_cache.get(key)
            if not dated:
                continue
            values = [v for _, v, _ in dated]
            if len(values) < SEASON_TEAM_TOTAL_MIN_GAMES:
                continue
            if all(v > SEASON_TEAM_TOTAL_OVER_LINE for v in values):
                entries.append({
                    "name": team_name, "league": p.get("league", ""), "match": p["match"],
                    "total": len(values), "values": values, "line": SEASON_TEAM_TOTAL_OVER_LINE,
                    "game_id": p.get("game_id"), "date": p.get("date", ""),
                })
    entries.sort(key=lambda e: -e["total"])
    return entries


SEASON_TEAM_TOTAL_ENTRY_TEMPLATE = """<div class="team-total-row" data-match="{match}" style="background:#241a14;border-radius:8px;padding:10px 12px;margin:8px 0;display:flex;gap:10px;align-items:flex-start">
  <div style="min-width:56px;text-align:center;background:#0f0a08;border:1px solid #10b981;border-radius:8px;padding:6px 4px;flex-shrink:0">
    <div style="font-size:9px;color:#998">100%</div>
    <div style="font-size:15px;font-weight:bold;color:#10b981">{hits}/{hits}</div>
  </div>
  <div style="flex:1;min-width:0">
    <div style="font-size:10px;color:#998">{league} · {match}</div>
    <div style="font-size:14px;font-weight:bold;margin:1px 0 4px">{name} <span style="color:#998;font-weight:normal;font-size:11px">Over {line} Team Total</span></div>
    <div style="font-size:10px;color:#cbd5e1">every game this season: {values_str}</div>
  </div>
</div>"""

TEAM_TOTAL_FILTER_BAR = """<div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:10px;font-size:11px">
  <select id="teamTotalFixtureFilter" onchange="filterTeamTotal()" style="background:#0f0a08;border:1px solid #3a2a20;color:#f59e0b;padding:5px 8px;border-radius:6px">
    <option value="all">All Fixtures</option>
    {fixture_options}
  </select>
</div>
<script>
function filterTeamTotal() {{
  var fixture = document.getElementById('teamTotalFixtureFilter').value;
  document.querySelectorAll('.team-total-row').forEach(function(row) {{
    row.style.display = (fixture === 'all' || row.getAttribute('data-match') === fixture) ? 'flex' : 'none';
  }});
}}
</script>"""

SEASON_TEAM_TOTAL_PANEL_TEMPLATE = """<div style="background:#1a1310;border-radius:12px;padding:16px;margin:12px 0;border:1px solid #3a2a20">
  <div style="font-size:14px;font-weight:bold;margin-bottom:10px">💯 100% Team Total</div>
  <div style="font-size:11px;color:#998;margin-bottom:10px">
    Every game this team has played so far THIS SEASON, their own total has finished above
    {line}. Resets each new season -- "3/3" means three games, not three months.
  </div>
  {filters}
  <div id="teamTotalRows">{cards}</div>
</div>"""


def render_season_team_total_panel(entries):
    if not entries:
        return ""
    seen_fixtures = []
    for e in entries:
        if e["match"] not in seen_fixtures:
            seen_fixtures.append(e["match"])
    fixture_options = "".join(f'<option value="{m}">{m}</option>' for m in seen_fixtures)
    cards = "".join(
        SEASON_TEAM_TOTAL_ENTRY_TEMPLATE.format(
            match=e["match"], hits=e["total"], league=e["league"], name=e["name"],
            line=e["line"], values_str="/".join(str(v) for v in e["values"]),
        )
        for e in entries
    )
    filters = TEAM_TOTAL_FILTER_BAR.format(fixture_options=fixture_options)
    return SEASON_TEAM_TOTAL_PANEL_TEMPLATE.format(line=SEASON_TEAM_TOTAL_OVER_LINE, filters=filters, cards=cards)


STREAK_ENTRY_TEMPLATE ="""<div class="streak-row" data-match="{match}" data-date="{date_key}" style="background:#241a14;border-radius:8px;padding:10px 12px;margin:8px 0;display:flex;gap:10px;align-items:flex-start">
  <div style="min-width:56px;text-align:center;background:#0f0a08;border:1px solid #3a2a20;border-radius:8px;padding:6px 4px;flex-shrink:0">
    <div style="font-size:9px;color:#998">AVG</div>
    <div style="font-size:17px;font-weight:bold;color:#7dd3a8">{avg}</div>
  </div>
  <div style="flex:1;min-width:0">
    <div style="font-size:10px;color:#998">{league} · {match}</div>
    <div style="font-size:14px;font-weight:bold;margin:1px 0 4px">{name} ({team}) <span style="color:#998;font-weight:normal;font-size:11px">{stat_label}</span></div>
    <div style="font-size:10px;color:#cbd5e1">last {n} (old→new): {values_str}</div>
  </div>
</div>"""

REAL_STREAK_ENTRY_TEMPLATE = """<div class="streak-row" data-match="{match}" data-date="{date_key}" style="background:#241a14;border-radius:8px;padding:10px 12px;margin:8px 0;display:flex;gap:10px;align-items:flex-start">
  <div style="min-width:56px;text-align:center;background:#0f0a08;border:1px solid #f59e0b;border-radius:8px;padding:6px 4px;flex-shrink:0">
    <div style="font-size:9px;color:#998">STREAK</div>
    <div style="font-size:17px;font-weight:bold;color:#f59e0b">{streak_len}{plus}</div>
  </div>
  <div style="flex:1;min-width:0">
    <div style="font-size:10px;color:#998">{league} · {match}</div>
    <div style="font-size:14px;font-weight:bold;margin:1px 0 4px">{name} ({team}) <span style="color:#998;font-weight:normal;font-size:11px">{stat_label}</span></div>
    <div style="font-size:10px;color:#cbd5e1">{streak_len} straight ≥{threshold} (old→new): {values_str}</div>
  </div>
</div>"""

STREAK_PANEL_TEMPLATE = """<div style="background:#1a1310;border-radius:12px;padding:16px;margin:12px 0;border:1px solid #3a2a20">
  <div style="font-size:14px;font-weight:bold;margin-bottom:10px">🔥 Hot Form &amp; Streaks</div>
  <div style="font-size:11px;color:#998;margin-bottom:10px">
    Raw recent-FORM screens, not probabilistic predictions like the props above. Hot Form
    (average) and Real Streak (consecutive, no break) measure genuinely different things --
    a player can appear in one, both, or neither. Cross-check against that player's own prop
    line above before treating either alone as a signal.
  </div>
  {fixture_filter_bar}
  {hot_form_section}
  {real_streak_section}
</div>"""

# Fixture filter bar (user request, 2026-10-22: "the form and streak
# look clamzy at a glance" -- this panel is one flat list across every
# game on the slate, today AND tomorrow, both leagues, sorted by
# avg/streak length rather than grouped by game, so a busy slate turns
# into a wall of cards with no way to jump to one fixture). Same
# client-side button-filter pattern already used on the Streaks Scanner
# page (streaks_scanner.py's tool/date filter) -- no server round trip,
# just toggling data-match on each row.
FIXTURE_FILTER_BAR = """<div style="display:flex;gap:6px;margin-bottom:10px;flex-wrap:wrap">
  <button class="fixture-filter-btn active-filter" data-match="all" onclick="filterStreaksByFixture('all',this)" style="background:#f59e0b;border:1px solid #f59e0b;color:#1a1310;padding:5px 10px;border-radius:999px;font-size:11px;font-weight:700;cursor:pointer">All Fixtures</button>
  {buttons}
</div>
<script>
function filterStreaksByFixture(match, btn) {{
  var rows = document.querySelectorAll('.streak-row');
  rows.forEach(function(row) {{
    row.style.display = (match === 'all' || row.getAttribute('data-match') === match) ? 'flex' : 'none';
  }});
  document.querySelectorAll('.fixture-filter-btn').forEach(function(b) {{
    b.style.background = '#241a14'; b.style.color = '#f59e0b'; b.style.fontWeight = 'normal';
  }});
  btn.style.background = '#f59e0b'; btn.style.color = '#1a1310'; btn.style.fontWeight = '700';
}}
</script>"""


def _fixture_filter_bar(entries):
    # One button per unique fixture appearing in either section, in the
    # order each match first appears (entries are already sorted by
    # avg/streak_len, not match, so this naturally groups same-game
    # buttons together without a separate sort pass).
    seen = []
    for e in entries:
        if e["match"] not in seen:
            seen.append(e["match"])
    if len(seen) <= 1:
        return ""  # nothing to filter with only one (or zero) fixtures on the slate
    buttons = "".join(
        f'''<button class="fixture-filter-btn" data-match="{m}" onclick="filterStreaksByFixture('{m}',this)" '''
        f'''style="background:#241a14;border:1px solid #3a2a20;color:#f59e0b;padding:5px 10px;border-radius:999px;font-size:11px;cursor:pointer">{m}</button>'''
        for m in seen
    )
    return FIXTURE_FILTER_BAR.format(buttons=buttons)


def _render_stat_section(entries, template, icon, label, extra_fields_fn):
    if not entries:
        return ""
    cards = "".join(
        template.format(**extra_fields_fn(e), name=e["name"], team=e["team"], league=e["league"],
                         match=e["match"], date_key=(e.get("date") or "")[:10], stat_label=STAT_LABELS[e["stat"]])
        for e in entries
    )
    return f'<div style="font-size:12px;font-weight:700;color:#e8dcd0;margin:10px 0 4px">{icon} {label}</div>{cards}'


def render_streak_panel(hot_form_entries, real_streak_entries):
    if not hot_form_entries and not real_streak_entries:
        return ""
    hot_form_html = _render_stat_section(
        hot_form_entries, STREAK_ENTRY_TEMPLATE, "📊",
        f"Hot Form (avg over last {HOT_FORM_MIN_GAMES})",
        lambda e: {"avg": e["avg"], "n": HOT_FORM_MIN_GAMES, "values_str": "/".join(str(v) for v in e["values"])},
    )
    real_streak_html = _render_stat_section(
        real_streak_entries, REAL_STREAK_ENTRY_TEMPLATE, "🔥",
        f"Real Streak (≥{REAL_STREAK_MIN_LENGTH}+ CONSECUTIVE games)",
        lambda e: {"streak_len": e["streak_len"], "plus": "+" if e["full_sample"] else "",
                    "threshold": REAL_STREAK_THRESHOLD[e["stat"]],
                    "values_str": "/".join(str(v) for v in e["streak_games"])},
    )
    fixture_filter_bar = _fixture_filter_bar(hot_form_entries + real_streak_entries)
    return STREAK_PANEL_TEMPLATE.format(
        fixture_filter_bar=fixture_filter_bar, hot_form_section=hot_form_html, real_streak_section=real_streak_html,
    )



BUILDER_TEMPLATE = """
<div style="background:#1a1310;border-radius:12px;padding:16px;margin:12px 0;border:1px solid #3a2a20">
  <div style="font-size:14px;font-weight:bold;margin-bottom:10px">🎯 Safest Bet Builder</div>
  <div id="categoryToggles" style="display:flex;gap:10px;flex-wrap:wrap;margin-bottom:10px;font-size:12px"></div>
  <div style="display:flex;gap:8px;align-items:center;margin-bottom:6px;flex-wrap:wrap">
    <label style="font-size:12px;color:#c9a">Target odds:</label>
    <input id="targetOdds" type="number" step="0.1" min="1.1" value="5.0"
      style="width:70px;background:#0f0a08;border:1px solid #443;color:white;border-radius:6px;padding:6px 8px;font-size:13px">
    <label style="font-size:12px;color:#c9a">Max legs:</label>
    <input id="maxLegs" type="number" step="1" min="2" value="8"
      style="width:55px;background:#0f0a08;border:1px solid #443;color:white;border-radius:6px;padding:6px 8px;font-size:13px">
    <button onclick="buildSafest()"
      style="background:#c9642a;border:none;color:white;padding:7px 14px;border-radius:6px;font-size:13px;cursor:pointer">
      Build
    </button>
    <button onclick="buildSafest()"
      style="background:#2a201a;border:1px solid #443;color:white;padding:7px 14px;border-radius:6px;font-size:13px;cursor:pointer">
      🔀 Shuffle
    </button>
  </div>
  <div id="builderResult" style="font-size:12px;color:#998">
    Untick any market type you don't want considered, set a target odds and
    leg cap, then tap Build. It rotates through whichever categories are
    ticked, groups near-tied legs and shuffles within each group so it draws
    from more of today's games rather than always the exact same few, and
    caps at 2 legs per game to avoid stacking correlated legs from one
    matchup. Tap Shuffle for a fresh pick among equally-safe options without
    changing your settings.
  </div>
</div>
<script>
const LEGS = {legs_json};

function initCategoryToggles() {{
  const container = document.getElementById('categoryToggles');
  const cats = [...new Set(LEGS.map(l => l.category))];
  container.innerHTML = cats.map(c => `
    <label style="display:flex;align-items:center;gap:4px;color:#ccc;cursor:pointer">
      <input type="checkbox" class="catToggle" value="${{c}}" checked>
      ${{c}}
    </label>
  `).join('');
}}
initCategoryToggles();

function shuffle(arr) {{
  for (let i = arr.length - 1; i > 0; i--) {{
    const j = Math.floor(Math.random() * (i + 1));
    [arr[i], arr[j]] = [arr[j], arr[i]];
  }}
  return arr;
}}

function tieredShuffle(legs, bandSize) {{
  const bands = {{}};
  legs.forEach(l => {{
    const band = Math.floor(l.prob / bandSize);
    (bands[band] = bands[band] || []).push(l);
  }});
  const bandKeys = Object.keys(bands).map(Number).sort((a, b) => b - a);
  let result = [];
  bandKeys.forEach(b => {{ result = result.concat(shuffle(bands[b])); }});
  return result;
}}

function buildSafest() {{
  const target = parseFloat(document.getElementById('targetOdds').value) || 5.0;
  const maxLegs = parseInt(document.getElementById('maxLegs').value) || 8;
  const activeCats = [...document.querySelectorAll('.catToggle:checked')].map(el => el.value);

  const byCategory = {{}};
  LEGS.filter(l => l.prob > 0 && activeCats.includes(l.category)).forEach(l => {{
    (byCategory[l.category] = byCategory[l.category] || []).push(l);
  }});
  const categories = Object.keys(byCategory);
  categories.forEach(c => {{ byCategory[c] = tieredShuffle(byCategory[c], 5); }});
  const cursor = {{}};
  categories.forEach(c => cursor[c] = 0);

  const chosen = [];
  const matchCount = {{}};
  let combinedOdds = 1;
  let addedThisPass = true;

  while (addedThisPass && combinedOdds < target && chosen.length < maxLegs) {{
    addedThisPass = false;
    for (const cat of categories) {{
      if (combinedOdds >= target || chosen.length >= maxLegs) break;
      const arr = byCategory[cat];
      while (cursor[cat] < arr.length) {{
        const leg = arr[cursor[cat]];
        cursor[cat]++;
        const count = matchCount[leg.match] || 0;
        if (count >= 2) continue;
        chosen.push(leg);
        combinedOdds *= 100 / leg.prob;
        matchCount[leg.match] = count + 1;
        addedThisPass = true;
        break;
      }}
    }}
  }}

  const el = document.getElementById('builderResult');
  if (!chosen.length) {{
    el.innerHTML = 'No legs available to build from.';
    return;
  }}

  // Reverse-engineered from props.cash (user request, 2026-10-25):
  // "Hit Rate -> Fair Odds" (prob%, as a comparable price) and an
  // adjustable custom line with a live-recomputed hit-rate, both now
  // added per leg below -- see recomputeCustomLine()/fairOddsStr().
  window.__CHOSEN_LEGS = chosen;

  const rows = chosen.map((l, idx) => {{
    const fo = fairOddsStr(l.prob);
    const vsOppLine = l.vs_opponent
      ? `<br><span style="color:#7dd3a8;font-size:10px">vs ${{l.vs_opponent.opponent}} (all-time): `
        + `${{l.vs_opponent.hit_rate ? l.vs_opponent.hit_rate.hits + '/' + l.vs_opponent.hit_rate.total : '—'}} `
        + `(${{l.vs_opponent.values.join('/')}})</span>`
      : '';
    return `<div style="padding:5px 0;border-bottom:1px solid #3a2a20">
       <div style="display:flex;justify-content:space-between">
         <span>${{l.match}}<br><span style="color:#ff9a2e">${{l.market}}</span> <span style="color:#665">· ${{l.category}}</span>
         ${{l.detail ? `<br><span style="color:#776;font-size:10px">${{l.detail}}</span>` : ''}}
         ${{l.history ? `<br><span style="color:#665;font-size:10px">last games: ${{l.history}}</span>` : ''}}${{vsOppLine}}</span>
         <span style="text-align:right">
           <span style="color:#ffeb3b;font-weight:bold">${{l.prob}}%</span>
           ${{fo ? `<br><span style="color:#998;font-size:11px">fair ${{fo.decimal}} / ${{fo.american}}</span>` : ''}}
           ${{l.hit_rate ? `<br><span style="color:#998;font-size:11px">${{l.hit_rate.hits}}/${{l.hit_rate.total}}</span>` : ''}}
         </span>
       </div>
       ${{l.history ? `<div style="display:flex;align-items:center;gap:6px;margin-top:4px;font-size:11px;color:#998">
         <label>Try line:</label>
         <input type="number" step="0.5" value="${{l.line}}" id="customLine${{idx}}"
           oninput="recomputeCustomLine(${{idx}})"
           style="width:55px;background:#0f0a08;border:1px solid #443;color:white;border-radius:4px;padding:3px 5px;font-size:11px">
         <span id="customLineResult${{idx}}"></span>
       </div>` : ''}}
     </div>`;
  }}).join('');

  const capNote = chosen.length >= maxLegs && combinedOdds < target
    ? ' (hit the leg cap before reaching target — raise Max legs or lower Target odds)'
    : (combinedOdds < target ? ' (ran out of legs before reaching target)' : '');

  el.innerHTML = `
    <div style="color:white;font-size:13px;margin-bottom:6px">
      ${{chosen.length}} legs · est. combined odds ~<b>${{combinedOdds.toFixed(2)}}</b>${{capNote}}
    </div>
    ${{rows}}
    <div style="color:#776;font-size:10px;margin-top:8px;line-height:1.4">
      Estimate multiplies each leg's fair odds (100/probability) — real
      sportsbook odds include their margin and legs within the same game
      aren't fully independent, so treat this as a ranking tool, not a firm
      price. All three markets use Poisson projections with the line set
      below the model's expectation for a safety margin. "Fair" odds above
      are the zero-margin break-even price for that probability (1/prob) —
      a real sportsbook price will always be a little worse than this.
      "Try line" recomputes an EMPIRICAL hit-rate straight from the actual
      recent games shown, not a re-run of the model.
    </div>
  `;
}}

// Converts a probability percentage (0-100) into a zero-vig "fair"
// price -- same hit-rate-to-odds conversion props.cash's own tool does
// (user request, 2026-10-25). This is a ceiling to compare a real book
// price against, not a quote you'd actually get -- any real sportsbook
// price is worse than this by their margin.
function fairOddsStr(probPct) {{
  if (!probPct || probPct <= 0 || probPct >= 100) return null;
  const decimal = 100 / probPct;
  const american = decimal >= 2
    ? '+' + Math.round((decimal - 1) * 100)
    : String(Math.round(-100 / (decimal - 1)));
  return {{ decimal: decimal.toFixed(2), american }};
}}

// Adjustable custom line (user request, 2026-10-25, reverse-engineering
// props.cash's own "change the line, see the value" filter) -- recomputes
// an empirical hit-rate (and its own fair-odds-from-hit-rate) straight
// from the SAME raw per-game values already shown in "last games", with
// no server round trip and no re-running the Poisson model.
function recomputeCustomLine(idx) {{
  const leg = window.__CHOSEN_LEGS[idx];
  const input = document.getElementById('customLine' + idx);
  const out = document.getElementById('customLineResult' + idx);
  const line = parseFloat(input.value);
  if (isNaN(line) || !leg || !leg.history) {{ out.textContent = ''; return; }}
  const values = leg.history.split('/').map(Number).filter(v => !isNaN(v));
  if (!values.length) {{ out.textContent = 'no game data'; return; }}
  const hits = values.filter(v => v > line).length;
  const pct = Math.round((hits / values.length) * 100);
  const fo = fairOddsStr(pct);
  out.textContent = `${{hits}}/${{values.length}} (${{pct}}%)` + (fo ? ` · fair ${{fo.decimal}} / ${{fo.american}}` : '');
}}
</script>
"""

HTML_TEMPLATE = """<!DOCTYPE html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Orange Line — NBA</title></head>
<body style="background:#0f0a08;color:#e8dcd0;font-family:Arial;padding:12px;max-width:600px;margin:auto">
<h2 style="text-align:center;color:#ff9a2e">🟠 ORANGE LINE — NBA Player Props</h2>
<p style="text-align:center;color:#998;font-size:11px">Recency-weighted, Poisson-projected · Last {recent}g · {generated}</p>
<p style="text-align:center;margin-bottom:16px"><a href="orange_line_predictions.csv" download style="background:#2a201a;border:1px solid #443;color:white;padding:8px 14px;border-radius:8px;text-decoration:none;font-size:13px">⬇ Download CSV</a></p>
<p style="text-align:center;margin-bottom:16px">
  <a href="results/index.html" style="color:#ffeb3b;text-decoration:none;font-size:12px">📊 Results Tracker</a>
</p>
{builder}
{streak_panel}
{season_panel}
{combo_streak_panel}
{team_total_panel}
{volume_panel}
{cards}
</body></html>"""

CARD_TEMPLATE = """<div class="gamecard" data-volume="{volume_level}" data-home="{home_attr}" data-away="{away_attr}" style="background:#1a1310;border-radius:12px;padding:16px;margin:12px 0;border:1px solid #3a2a20">
  <div style="font-size:11px;color:#998;margin-bottom:4px">{date} · <span style="color:#ff9a2e">{league}</span></div>{volume_badge}
  <div style="font-size:17px;font-weight:bold;margin-bottom:10px">{match}</div>
  {team_total_html}
  {recent_html}
  {team_stats_html}
  {first_half_html}
  {pace_html}
  {playstyle_html}
  {top_players_html}
</div>"""

# Recent team points / game totals + streak (user request, 2026-11-05 --
# "team last 5-7 game total and streak"). Uses the scored_list/allowed_list
# every team form already carries (last RECENT_GAMES completed games,
# oldest first), so no extra API calls. Lines are tonight's own projection
# rounded to the nearest half point, so a green chip means "beat tonight's
# projection". Because the projection is built from these same games,
# roughly half will land each side by construction -- the useful part is
# the run (streak) and how far the numbers sit from the line.
def _half(x):
    return round(x * 2) / 2


def _fmt_num(v):
    return str(int(v)) if float(v).is_integer() else f"{v:.1f}"


def _over_under_run(values, line):
    """Current run at the END of an oldest-first list: ('over'|'under'|None, length).
    A value exactly on the line is a push and ends the run."""
    kind, n = None, 0
    for v in reversed(values):
        k = 'over' if v > line else ('under' if v < line else None)
        if k is None or (kind is not None and k != kind):
            break
        kind, n = k, n + 1
    return kind, n


def _chips_row(label, values, line):
    if not values:
        return ""
    chips = ""
    for v in values:
        bg, fg = ("#1f3a24", "#7ee09a") if v > line else (("#3a1f1f", "#f08a8a") if v < line else ("#2a2a2a", "#aaa"))
        chips += (f'<span style="display:inline-block;min-width:24px;text-align:center;padding:1px 4px;margin:1px;'
                  f'border-radius:4px;background:{bg};color:{fg}">{_fmt_num(v)}</span>')
    overs = sum(1 for v in values if v > line)
    kind, n = _over_under_run(values, line)
    run = f" · <b style=\"color:{'#7ee09a' if kind == 'over' else '#f08a8a'}\">{n} straight {kind}</b>" if kind and n >= 2 else ""
    return (f'<div style="margin-bottom:6px"><div style="color:#e8dcd0">{label} <span style="color:#776">vs {_fmt_num(line)}</span></div>'
            f'<div>{chips}</div>'
            f'<div style="color:#998">avg {sum(values) / len(values):.1f} · over {overs}/{len(values)}{run}</div></div>')


def recent_totals_html(p):
    hf, af = p.get('home_form'), p.get('away_form')
    if not hf or not af or p.get('exp_total') is None:
        return ""
    team_line = {'away': _half(p['exp_away']), 'home': _half(p['exp_home'])}
    game_line = _half(p['exp_total'])
    def game_totals(form):
        return [a + b for a, b in zip(form.get('scored_list') or [], form.get('allowed_list') or [])]
    n = max(len(hf.get('scored_list') or []), len(af.get('scored_list') or []))
    rows = (
        _chips_row(f"{p['away_team']} points", af.get('scored_list'), team_line['away'])
        + _chips_row(f"{p['home_team']} points", hf.get('scored_list'), team_line['home'])
        + _chips_row(f"{p['away_team']} game totals", game_totals(af), game_line)
        + _chips_row(f"{p['home_team']} game totals", game_totals(hf), game_line)
    )
    if not rows:
        return ""
    return (f'<div style="background:#0f0a08;border-radius:8px;padding:8px 10px;margin-bottom:8px;font-size:11px">'
            f'<div style="color:#776;text-transform:uppercase;font-size:9px;margin-bottom:5px">Last {n} games · oldest → latest · green = over tonight\'s projection</div>'
            f'{rows}</div>')


# Team rebounds / assists / 3PT: head-to-head "1X2" and combined over/under
# (user request, 2026-11-16). MODEL-ONLY -- no bookmaker line is available
# here, so the over/under is a ladder of lines around the model's own
# projection, not a price comparison.
#
# How it works: a team's projected total for a stat is the sum of its top
# TEAM_STAT_ROTATION players' own projections (ranked by average minutes),
# the same recency-weighted, shrunk numbers the player rows use. Each team's
# total is treated as roughly normal with sd = TEAM_STAT_STD_COEF * sqrt(mean)
# (count-like stats: sd grows with the square root of the level, so the same
# rule covers NBA, WNBA and college). The Tie probability in the 1X2 is the
# chance both teams finish on exactly the same integer total.
#
# UNCALIBRATED assumptions, to be checked against real results: the 0.9
# coefficient (set so a ~44-rebound team gets sd ~6), the two teams being
# independent (real totals are positively linked through pace, so true
# spread on the COMBINED total is a little wider than shown), and the
# rotation sum missing injuries, lineup changes and minutes limits.
TEAM_STAT_ROTATION = 10
TEAM_STAT_MIN_PLAYERS = 5
TEAM_STAT_STD_COEF = 0.9
TEAM_STAT_SPECS = [
    # key in the player dict, label, ladder step between lines, ESPN gamelog stat label
    ('reb_proj', 'Rebounds', 2.0, 'REB'),
    ('ast_proj', 'Assists', 2.0, 'AST'),
    ('tpm_proj', '3-Pointers Made', 1.5, '3PT'),
]


def _rotation(props, key):
    """The top TEAM_STAT_ROTATION players by average minutes that have a
    projection for `key`; [] when fewer than TEAM_STAT_MIN_PLAYERS."""
    rows = [pl for pl in (props or []) if pl.get(key) is not None]
    rows.sort(key=lambda pl: (pl.get('min_avg') or 0.0,
                              (pl.get('pts_proj') or 0) + (pl.get('reb_proj') or 0) + (pl.get('ast_proj') or 0)),
              reverse=True)
    rows = rows[:TEAM_STAT_ROTATION]
    return rows if len(rows) >= TEAM_STAT_MIN_PLAYERS else []


TEAM_STAT_RAW_KEY = {'reb_proj': 'rebs', 'ast_proj': 'asts', 'tpm_proj': 'tpm'}
TEAM_STAT_WARN_PCT = 10.0


def _player_raw_mean(pl, key):
    """Recency-weighted mean of the player's own logged games -- NOT shrunk
    toward the league prior. Shrinking pulls low-minute players up toward an
    average player, which inflates a sum over ten players; falls back to the
    shrunk projection when no raw list is present."""
    vals = pl.get(TEAM_STAT_RAW_KEY.get(key, ''))
    if vals:
        m = recency_weighted(list(vals))
        if m is not None:
            return m
    return pl.get(key)


def team_stat_total(props, key):
    """Sum of the rotation's own (unshrunk) recent averages for `key`, or
    None when too few players have a projection."""
    rows = _rotation(props, key)
    vals = [_player_raw_mean(pl, key) for pl in rows]
    vals = [v for v in vals if v is not None]
    return sum(vals) if len(vals) == len(rows) and rows else None


def _player_dated_values(league_key, athlete_id, stat_key):
    """The (date, value, opponent) rows orange_line already fetched for this
    player, from the same season get_player_gamelog() used (current season if
    it had games, else the prior one). Read-only -- no request is made."""
    year = _current_season_year(league_key)
    for season in (year, year - 1):
        rows = player_gamelog_meta_cache.get((league_key, athlete_id, stat_key, season))
        if rows:
            return rows
    return []


def team_stat_history(league_name, props, proj_key, stat_label):
    """Estimated team total per game for the last RECENT_GAMES games, oldest
    first: the sum, game by game, of this rotation's own logged stat. There is
    no official per-team rebounds/assists/3PT history in this feed, so this is
    the CURRENT rotation's production -- a game counts only if at least 70% of
    the rotation played in it (otherwise a missing starter would drag that
    game's total down and fake an 'under'). Players who have since left the
    team, and bench players outside the top 10, are not in it -- the same
    scope as the projection it is compared with."""
    league_key = next((l['key'] for l in LEAGUES if l['name'] == league_name), None)
    rows = _rotation(props, proj_key)
    if not league_key or not rows:
        return []
    by_date = {}
    for pl in rows:
        for d, v, _opp in _player_dated_values(league_key, pl.get('player_id'), stat_label):
            if d:
                by_date.setdefault(str(d)[:10], {})[pl.get('player_id')] = v
    need = max(TEAM_STAT_MIN_PLAYERS, math.ceil(0.7 * len(rows)))
    # A rotation player who sat out a counted game is filled in at their own
    # average, so the chips are comparable with the projection (which also
    # assumes everyone plays).
    avgs = {pl.get('player_id'): _player_raw_mean(pl, proj_key) for pl in rows}
    games = []
    for d, m in sorted(by_date.items()):
        if len(m) < need:
            continue
        total = sum(m.values())
        for pid, avg in avgs.items():
            if pid not in m and avg is not None:
                total += avg
        games.append((d, total))
    return [total for _d, total in games][-RECENT_GAMES:]


def _recent_avg(hist):
    return sum(hist) / len(hist) if hist else None


def _disagree_pct(proj, hist):
    avg = _recent_avg(hist)
    if avg is None or not avg:
        return None
    return (proj - avg) / avg * 100.0


def _stat_sd(mean):
    return TEAM_STAT_STD_COEF * math.sqrt(max(mean, 0.0))


def stat_1x2(mu_home, mu_away):
    """(P home more, P tie, P away more) for integer-valued team totals.
    The difference D = home - away is integer-valued, so Tie = P(-0.5 < D < 0.5)
    under a normal approximation with a continuity correction."""
    sd = math.sqrt(_stat_sd(mu_home) ** 2 + _stat_sd(mu_away) ** 2)
    mu = mu_home - mu_away
    p_away = norm_cdf(-0.5, mu, sd)
    p_home = 1.0 - norm_cdf(0.5, mu, sd)
    return p_home, max(0.0, 1.0 - p_home - p_away), p_away


def stat_over_ladder(mu_home, mu_away, step, n_lines=3):
    """Over/under on the COMBINED total at n_lines half-point lines around
    the projection. Half-point lines have no push, so Over + Under = 100%."""
    mu = mu_home + mu_away
    sd = math.sqrt(_stat_sd(mu_home) ** 2 + _stat_sd(mu_away) ** 2)
    main = math.floor(mu) + 0.5
    half = n_lines // 2
    out = []
    for i in range(-half, half + 1):
        line = main + i * step
        if line < 0.5:
            continue
        over = 1.0 - norm_cdf(line, mu, sd)
        out.append((line, over, 1.0 - over))
    return mu, out


# --- 1st Half Winning Margin (user request, 2026-11-16) -------------------
# Bookmaker market: who leads at half-time and by how much (1-3, 4-6, 7-9,
# 10-12, 13-15, 16+ for either team, plus a tie). Model: the first-half margin
# D = home - away is roughly NORMAL with mean = FIRST_HALF_SHARE x (projected
# full-game margin) and a spread that is an UNCALIBRATED starting estimate per
# league (see FIRST_HALF_SD) -- the Results tracker logs every game's real
# first-half margin so the spread can be checked and corrected. Integer margins
# use a continuity correction (e.g. "1-3 home" = D between 0.5 and 3.5).
# MODEL ONLY: no odds feed exists here, so each card has a small calculator
# where the bookmaker's prices are typed in; it strips their margin and shows
# the edge per bucket. A 13-way market usually carries a heavy overround, so
# only a clear gap means anything.
FIRST_HALF_SHARE = 0.5
FIRST_HALF_SD = {'nba': 8.5, 'wnba': 7.5, 'mens-college-basketball': 8.5, 'womens-college-basketball': 8.0}
FIRST_HALF_SD_DEFAULT = 8.5
HALF_MARGIN_BUCKETS = [(1, 3), (4, 6), (7, 9), (10, 12), (13, 15), (16, None)]
_LEAGUE_KEY_BY_NAME = {lg['name']: lg['key'] for lg in LEAGUES}


def first_half_params(p):
    """(mean margin home-away at half-time, sd) for a prediction, or None."""
    if p.get('exp_home') is None or p.get('exp_away') is None:
        return None
    key = _LEAGUE_KEY_BY_NAME.get(p.get('league'))
    return (p['exp_home'] - p['exp_away']) * FIRST_HALF_SHARE, FIRST_HALF_SD.get(key, FIRST_HALF_SD_DEFAULT)


def first_half_margin_probs(mu, sd):
    """{'away': [p per bucket], 'home': [...], 'tie': p} -- sums to 1."""
    def band(lo, hi):  # P(lo <= D <= hi) for integer D; None = open end
        a = 0.0 if lo is None else norm_cdf(lo - 0.5, mu, sd)
        b = 1.0 if hi is None else norm_cdf(hi + 0.5, mu, sd)
        return max(0.0, b - a)
    home = [band(lo, hi) for lo, hi in HALF_MARGIN_BUCKETS]
    away = [band(-hi if hi is not None else None, -lo) for lo, hi in HALF_MARGIN_BUCKETS]
    return {'home': home, 'away': away, 'tie': band(0, 0)}


def _bucket_label(lo, hi):
    return f"{lo}+" if hi is None else f"{lo}-{hi}"


def first_half_margin_html(p):
    params = first_half_params(p)
    if not params:
        return ""
    mu, sd = params
    probs = first_half_margin_probs(mu, sd)
    away, home = p['away_team'], p['home_team']
    lead = home if mu > 0 else away
    p_home, p_away, p_tie = sum(probs['home']), sum(probs['away']), probs['tie']
    # The three most likely single outcomes, for a quick read.
    flat = [(probs['home'][i], f"{home} {_bucket_label(*HALF_MARGIN_BUCKETS[i])}") for i in range(len(HALF_MARGIN_BUCKETS))]
    flat += [(probs['away'][i], f"{away} {_bucket_label(*HALF_MARGIN_BUCKETS[i])}") for i in range(len(HALF_MARGIN_BUCKETS))]
    flat.append((p_tie, "Tie"))
    top3 = " · ".join(f"{n} {pr * 100:.0f}%" for pr, n in sorted(flat, reverse=True)[:3])
    cell = 'style="padding:3px 4px;text-align:center"'
    rows = ""
    for i, (lo, hi) in enumerate(HALF_MARGIN_BUCKETS):
        def box(side, team):
            pr = probs[side][i]
            return (f'<td {cell}><input type="number" step="0.01" min="1.01" inputmode="decimal" class="fhin" data-p="{pr:.5f}" placeholder="odds" '
                    f'style="width:62px;background:#0f0a08;color:#e8dcd0;border:1px solid #443;border-radius:4px;padding:3px;text-align:center">'
                    f'<div class="fho" style="font-size:10px;color:#998">{pr * 100:.1f}% · fair {1 / pr:.1f}</div></td>' if pr > 0 else f'<td {cell}>&ndash;</td>')
        rows += (f'<tr><td style="padding:3px 4px;color:#998">{_bucket_label(lo, hi)}</td>{box("away", away)}{box("home", home)}</tr>')
    pt = probs['tie']
    rows += (f'<tr><td style="padding:3px 4px;color:#998">Tie</td><td colspan="2" {cell}>'
             f'<input type="number" step="0.01" min="1.01" inputmode="decimal" class="fhin" data-p="{pt:.5f}" placeholder="odds" '
             f'style="width:62px;background:#0f0a08;color:#e8dcd0;border:1px solid #443;border-radius:4px;padding:3px;text-align:center">'
             f'<div class="fho" style="font-size:10px;color:#998">{pt * 100:.1f}% · fair {1 / pt:.1f}</div></td></tr>')
    return ('<details class="fh" style="background:#0f0a08;border-radius:8px;padding:8px 10px;margin-bottom:8px;font-size:11px">'
            '<summary style="cursor:pointer;color:#ff9a2e">1st Half Winning Margin — model vs bookmaker (type in the odds)</summary>'
            f'<div style="color:#998;margin:6px 0">Model: expected half-time lead {lead} by {abs(mu):.1f} (spread &plusmn;{sd:.1f}, uncalibrated). '
            'Each box shows the model\'s chance of that outcome and its fair odds; type the bookmaker\'s decimal odds to see their margin-free chance beside it.</div>'
            f'<div style="color:#e8dcd0;margin:4px 0 6px"><b>{home} lead at half {p_home * 100:.0f}%</b> · tie {p_tie * 100:.0f}% · <b>{away} lead {p_away * 100:.0f}%</b><br>'
            f'<span style="color:#998">Most likely: {top3}</span></div>'
            f'<table style="width:100%;border-collapse:collapse"><tr style="color:#e8dcd0"><th></th><th>{away}</th><th>{home}</th></tr>{rows}</table>'
            '<div class="fhsum" style="margin-top:6px;color:#998"></div>'
            '<div style="color:#776;font-size:10px;line-height:1.5;margin-top:4px">&ldquo;Fair&rdquo; odds = 1 divided by the model\'s chance; the bookmaker\'s margin-free chance removes their built-in margin. '
            'The spread behind these numbers is a starting guess until enough first halves are logged; '
            'a wrong spread moves the big-margin buckets the most.</div></details>')


HALF_SPREAD_LINES = 9  # half-point lines shown either side of the model's expected margin


def first_half_spread_html(p):
    """1st Half Result (home / tie / away) + Alternative 1st Half Point Spread ladder.
    Same margin model as the winning-margin block: D = home - away ~ Normal(mu, sd).
    Half-point lines only (no pushes): home covers a handicap of h when D > -h."""
    params = first_half_params(p)
    if not params:
        return ""
    mu, sd = params
    home, away = p['home_team'], p['away_team']
    box_style = ('style="width:58px;background:#0f0a08;color:#e8dcd0;border:1px solid #443;'
                 'border-radius:4px;padding:3px;text-align:center"')
    cell = 'style="padding:3px 4px;text-align:center"'

    def inp(pr, grp):
        pr = min(max(pr, 0.0005), 0.9995)
        return (f'<td {cell}><input type="number" step="0.01" min="1.01" inputmode="decimal" class="fhsin" '
                f'data-g="{grp}" data-p="{pr:.5f}" placeholder="odds" {box_style}>'
                f'<div class="fhso" style="font-size:10px;color:#998">{pr * 100:.1f}% &middot; fair {1 / pr:.2f}</div></td>')

    # 1st half result (3-way, from the integer margin with the same continuity correction)
    p_tie = norm_cdf(0.5, mu, sd) - norm_cdf(-0.5, mu, sd)
    p_home = 1 - norm_cdf(0.5, mu, sd)
    p_away = norm_cdf(-0.5, mu, sd)
    res = (f'<table style="width:100%;border-collapse:collapse"><tr style="color:#e8dcd0"><th>{home}</th><th>Tie</th><th>{away}</th></tr>'
           f'<tr>{inp(p_home, "res")}{inp(p_tie, "res")}{inp(p_away, "res")}</tr></table>'
           '<div class="fhss" data-g="res" style="margin:2px 0 8px;color:#998"></div>')

    # Spread ladder centred on the model's expected margin
    base = math.floor(-mu) + 0.5
    rows = ""
    for i in range(-(HALF_SPREAD_LINES // 2), HALF_SPREAD_LINES // 2 + 1):
        h = base + i  # handicap applied to the HOME team
        p_h = 1 - norm_cdf(-h, mu, sd)
        p_a = 1 - p_h
        grp = f"s{i + HALF_SPREAD_LINES}"
        rows += (f'<tr><td style="padding:3px 4px;color:#998;white-space:nowrap">{home} {h:+g}</td>{inp(p_h, grp)}'
                 f'{inp(p_a, grp)}<td style="padding:3px 4px;color:#998;white-space:nowrap">{away} {-h:+g}</td>'
                 f'<td class="fhss" data-g="{grp}" style="font-size:10px;color:#998"></td></tr>')
    lead = home if mu > 0 else away
    return ('<details class="fhs" style="background:#0f0a08;border-radius:8px;padding:8px 10px;margin-bottom:8px;font-size:11px">'
            '<summary style="cursor:pointer;color:#ff9a2e">1st Half Result &amp; Alternative Spread — model vs bookmaker</summary>'
            f'<div style="color:#998;margin:6px 0">Model: expected half-time lead {lead} by {abs(mu):.1f} (spread &plusmn;{sd:.1f}, uncalibrated). '
            'Each box = the model\'s chance of that bet winning and its fair odds. Type the bookmaker\'s decimal odds to see their margin-free chance beside it '
            '(removed per market: result across its 3 prices, each spread line across its 2).</div>'
            f'<div style="color:#e8dcd0;margin:4px 0 4px"><b>1st Half Result</b></div>{res}'
            '<div style="color:#e8dcd0;margin:4px 0 4px"><b>Alternative 1st Half Point Spread</b> (half-point lines; a handicap covers when the team\'s half-time score plus the handicap beats the opponent)</div>'
            f'<table style="width:100%;border-collapse:collapse">{rows}</table>'
            '<div style="color:#776;font-size:10px;line-height:1.5;margin-top:4px">Fair odds = 1 divided by the model\'s chance. '
            'Lines far from the expected margin depend heavily on the spread guess, which stays a starting estimate until enough first halves are logged '
            '(see the Results tracker\'s 1st-half calibration). Whole-number lines (with pushes) are not shown.</div></details>')


def first_half_html(p):
    return first_half_spread_html(p) + first_half_margin_html(p)


FIRST_HALF_SPREAD_SCRIPT = """<script>
(function(){
  document.addEventListener('input', function(e){
    var t = e.target;
    if (!t.classList || !t.classList.contains('fhsin')) return;
    var box = t.closest('.fhs'); if (!box) return;
    var g = t.getAttribute('data-g');
    var ins = Array.prototype.slice.call(box.querySelectorAll('.fhsin[data-g="' + g + '"]'));
    var odds = ins.map(function(i){ return parseFloat(i.value); });
    var filled = odds.filter(function(o){ return o > 1; }).length;
    var total = 0; odds.forEach(function(o){ if (o > 1) total += 1 / o; });
    ins.forEach(function(inp, k){
      var out = inp.parentNode.querySelector('.fhso'), p = parseFloat(inp.getAttribute('data-p'));
      var base = (p * 100).toFixed(1) + '% \\u00b7 fair ' + (1 / p).toFixed(2);
      if (!(odds[k] > 1)) { out.textContent = base; return; }
      if (filled < ins.length) { out.textContent = base + ' \\u00b7 book ' + (100 / odds[k]).toFixed(1) + '% (raw)'; return; }
      out.textContent = base + ' \\u00b7 book ' + ((1 / odds[k]) / total * 100).toFixed(1) + '%';
    });
    var s = box.querySelector('.fhss[data-g="' + g + '"]');
    if (s) s.textContent = filled < ins.length ? '' : 'margin ' + ((total - 1) * 100).toFixed(1) + '%';
  });
})();
</script>"""


FIRST_HALF_SCRIPT = """<script>
(function(){
  document.addEventListener('input', function(e){
    var box = e.target.closest ? e.target.closest('.fh') : null;
    if (!box || !e.target.classList.contains('fhin')) return;
    var ins = Array.prototype.slice.call(box.querySelectorAll('.fhin'));
    var odds = ins.map(function(i){ return parseFloat(i.value); });
    var filled = odds.filter(function(o){ return o > 1; }).length;
    var total = 0; odds.forEach(function(o){ if (o > 1) total += 1 / o; });
    var sum = box.querySelector('.fhsum');
    ins.forEach(function(inp, k){
      var out = inp.parentNode.querySelector('.fho'), p = parseFloat(inp.getAttribute('data-p'));
      var base = (p * 100).toFixed(1) + '% \u00b7 fair ' + (1 / p).toFixed(1);
      if (!(odds[k] > 1)) { out.textContent = base; out.style.color = '#998'; return; }
      if (filled < ins.length) { out.textContent = base + ' \u00b7 book ' + (100 / odds[k]).toFixed(1) + '% (raw)'; out.style.color = '#998'; return; }
      var dv = (1 / odds[k]) / total * 100;
      out.textContent = base + ' \\u00b7 book ' + dv.toFixed(1) + '%';
      out.style.color = '#998';
    });
    sum.textContent = filled < ins.length ? (filled + ' of ' + ins.length + ' prices entered') :
      'Bookmaker margin (overround): ' + ((total - 1) * 100).toFixed(1) + '%';
  });
})();
</script>"""


def team_stats_html(p):
    away_team, home_team = p['away_team'], p['home_team']
    blocks = ""
    for key, label, step, stat_label in TEAM_STAT_SPECS:
        mh = team_stat_total(p.get('home_props'), key)
        ma = team_stat_total(p.get('away_props'), key)
        if mh is None or ma is None:
            continue
        ph, pt, pa = stat_1x2(mh, ma)
        best = max((ph, 'h'), (pt, 't'), (pa, 'a'))[1]
        def cell(txt, val, tag):
            hi = tag == best
            return (f'<div style="flex:1;text-align:center;padding:4px 2px;border-radius:6px;'
                    f'background:{"#2a1c10" if hi else "#1a1310"};border:1px solid {"#5a3a18" if hi else "#2a201a"}">'
                    f'<div style="color:#998;font-size:10px">{txt}</div>'
                    f'<div style="color:{"#ffeb3b" if hi else "#e8dcd0"};font-weight:bold">{val * 100:.0f}%</div></div>')
        mu, ladder = stat_over_ladder(mh, ma, step)
        lad = ""
        for line, over, under in ladder:
            lad += (f'<div style="flex:1;text-align:center;padding:4px 2px;border-radius:6px;background:#1a1310;border:1px solid #2a201a">'
                    f'<div style="color:#998;font-size:10px">{line:g}</div>'
                    f'<div style="color:#7ee09a">O {over * 100:.0f}%</div>'
                    f'<div style="color:#f08a8a">U {under * 100:.0f}%</div></div>')
        hist_away = team_stat_history(p.get('league'), p.get('away_props'), key, stat_label)
        hist_home = team_stat_history(p.get('league'), p.get('home_props'), key, stat_label)
        recent = ""
        if hist_away or hist_home:
            shared = _half((ma + mh) / 2)  # ONE line for both teams so the rows compare like with like
            gap = ""
            if hist_away and hist_home:
                avg_a, avg_h = sum(hist_away) / len(hist_away), sum(hist_home) / len(hist_home)
                recent_lead = 'h' if avg_h > avg_a else ('a' if avg_a > avg_h else 't')
                agrees = recent_lead == best
                gap = (f'<div style="margin:2px 0 4px;color:{"#7ee09a" if agrees else "#ffb74d"}">'
                       f'Recent average: {away_team} {avg_a:.1f} vs {home_team} {avg_h:.1f} '
                       f'({home_team if avg_h >= avg_a else away_team} +{abs(avg_h - avg_a):.1f}) &mdash; '
                       f'{"agrees with" if agrees else "differs from"} the model pick</div>')
            recent = ('<div style="color:#776;font-size:9px;text-transform:uppercase;margin:6px 0 3px">'
                      f"Last games · rotation total (absent players at their average) · oldest → latest · green = over the shared line {_fmt_num(shared)} (same for both teams)</div>"
                      + _chips_row(f"{away_team} {label.lower()}", hist_away, shared)
                      + _chips_row(f"{home_team} {label.lower()}", hist_home, shared) + gap)
        warn = ""
        for tm, proj, hist in ((away_team, ma, hist_away), (home_team, mh, hist_home)):
            dp = _disagree_pct(proj, hist)
            if dp is not None and abs(dp) > TEAM_STAT_WARN_PCT:
                warn += (f'<div style="color:#ffb74d;font-size:10px;margin-bottom:3px">&#9888; {tm}: projection {proj:.1f} vs recent '
                         f'{_recent_avg(hist):.1f} ({dp:+.0f}%) &mdash; treat with caution</div>')
        blocks += (f'<div style="margin-bottom:10px"><div style="color:#e8dcd0;margin-bottom:4px"><b>{label}</b> '
                   f'<span style="color:#776">{away_team} {ma:.1f} · {home_team} {mh:.1f} · total {mu:.1f}</span></div>'
                   f'<div style="display:flex;gap:4px;margin-bottom:4px">{cell(away_team + " more", pa, "a")}{cell("Tie", pt, "t")}{cell(home_team + " more", ph, "h")}</div>'
                   f'<div style="display:flex;gap:4px">{lad}</div>{warn}{recent}</div>')
    if not blocks:
        return ""
    return ('<div style="background:#0f0a08;border-radius:8px;padding:8px 10px;margin-bottom:8px;font-size:11px">'
            '<div style="color:#776;text-transform:uppercase;font-size:9px;margin-bottom:6px">Team rebounds · assists · 3PT — which team gets more, and combined over/under (model only)</div>'
            f'{blocks}'
            f'<div style="color:#776;font-size:10px;line-height:1.5">Each team = its top {TEAM_STAT_ROTATION} players by minutes, their own recent averages summed (not pulled toward the league average). '
            'No injuries or lineup news, no bookmaker line: the lines are placed around the model\'s own projection, so check them against your bookmaker\'s actual line. The last-games chips add up the same players\' logged stats game by game (only games where at least 70% of them played), so they estimate this rotation\'s output, not an official team figure.</div></div>')


PACE_ROW = """<div style="font-size:11px;color:#998;margin-bottom:8px">{icon} <span style="color:#e8dcd0">{verdict}</span> — {away_team} {away_label} ({away_pct_str}) · {home_team} {home_label} ({home_pct_str})</div>"""

# Playstyle matchup (user-supplied NBA_Playstyle_Matrix.xlsx, 2026-10-29,
# merged with a later NBA_Playstyle_and_Rebounding_Matrix.xlsx for the
# Rebounding Tier field) -- qualitative tactical context, clearly
# visually separated (its own boxed row) from the numeric Team
# Total/pace sections above it, since this data is hand-curated and NOT
# derived from live stats the way everything else on the card is.
#
# Rebounding Tier is shown as plain text only, same as Defensive
# Identity -- deliberately NOT turned into a ranked/numeric comparison
# the way pace and 3PT volume are (see build_playstyle_matchup's pace_gap/
# three_gap), per user decision 2026-10-29: REB is the one prop stat
# with no opponent-adjustment at all right now, which makes this tier
# label genuinely useful CONTEXT for a REB bet -- but turning unvalidated
# hand-typed tiers into a scale factor that actually moves reb_proj
# would put real risk on real numbers with no backtesting behind it.
PLAYSTYLE_ROW = """<div style="background:#0f0a08;border-radius:8px;padding:8px 10px;margin-bottom:8px;font-size:11px">
  <div style="color:#776;text-transform:uppercase;font-size:9px;margin-bottom:3px">Playstyle Matchup</div>
  <div style="color:#e8dcd0;margin-bottom:3px"><b>{away_team}</b> — {away_category} · {away_pace} pace · {away_3pt} 3PT · {away_defense} · Reb: {away_rebound_tier}</div>
  <div style="color:#e8dcd0;margin-bottom:5px"><b>{home_team}</b> — {home_category} · {home_pace} pace · {home_3pt} 3PT · {home_defense} · Reb: {home_rebound_tier}</div>
  <div style="color:#998">{note}</div>
</div>"""

TEAM_TOTAL_ROW = """<div style="display:flex;justify-content:space-between;text-align:center;background:#0f0a08;border-radius:8px;padding:8px;margin-bottom:8px">
  <div><div style="color:#998;font-size:11px">{away_team}</div><div style="color:#ffeb3b;font-size:18px;font-weight:bold">{exp_away}</div></div>
  <div><div style="color:#998;font-size:11px">TOTAL</div><div style="color:#7ec8ff;font-size:20px;font-weight:bold">{exp_total}</div></div>
  <div><div style="color:#998;font-size:11px">{home_team}</div><div style="color:#ffeb3b;font-size:18px;font-weight:bold">{exp_home}</div></div>
</div>"""

# Top 3 Point Shooters / Top 3 Rebounders / Top 3 Playmakers per team
# (user request, 2026-10-22). Different from the full-roster per-player
# listing dropped on 2026-10-21 -- that was every projected player with
# all 4 stats; this is just the ranked top 3 by pts_proj/reb_proj/ast_proj
# each, a leaner "who to look at" view rather than a full stat dump.
#
# Playmakers added same day, separately from Shooters/Rebounders, after
# the user flagged that their own bet-builder slips kept missing on
# assist legs specifically for scoring wings (Booker, Siakam, Curry --
# all 3+ AST picks chosen "on instinct") while assist picks for actual
# primary ball-handlers (Haliburton, Lillard, Doncic) hit. Ranking by
# ast_proj surfaces who's genuinely producing assists for THIS team
# right now, rather than picking a scorer's name on recognition. The
# position tag (PG/SG/SF/PF/C) is shown alongside each name too, pulled
# from get_roster's defensive position lookup above, as a second,
# independent signal -- not confirmed live for this roster endpoint, so
# it degrades to no tag rather than a wrong one if ESPN's shape differs.
# Reuses the same props already computed for the Safest Bet
# Builder/Hot Form panel, no new API calls.
TOP_PLAYERS_TEAM_BLOCK = """<div style="flex:1;min-width:0">
    <div style="font-size:11px;color:#998;margin-bottom:3px">{team}</div>
    <div style="font-size:10px;color:#ff9a2e;text-transform:uppercase;margin-bottom:1px">Top Shooters</div>
    {pts_rows}
    <div style="font-size:10px;color:#7ec8ff;text-transform:uppercase;margin:4px 0 1px">Top Rebounders</div>
    {reb_rows}
    <div style="font-size:10px;color:#9a7ec8;text-transform:uppercase;margin:4px 0 1px">Top Playmakers</div>
    {ast_rows}
  </div>"""
TOP_PLAYER_ROW = """<div style="display:flex;justify-content:space-between;font-size:12px;padding:1px 0"><span>{name}{pos_tag}{rest_tag}</span><span style="color:#e8dcd0;font-weight:bold">{val}{raw_note}</span></div>"""
TOP_PLAYERS_SECTION = """<div style="display:flex;gap:14px;background:#0f0a08;border-radius:8px;padding:8px 10px;margin-top:4px">{away_block}{home_block}</div>"""


# --- Volume teams (user request, 2026-11-05) -----------------------------
# "Pick just a few teams with more points, rebounds and assists volume per
# game so I concentrate on their games only." Built ONLY from data this
# script already fetches (no extra API calls): each team's projected
# PTS/REB/AST are the sum of its top VOLUME_TOP_PLAYERS players' own
# projections (same recency-weighted, shrunk numbers the cards use), and
# the scoring environment is the same scored+allowed proxy the pace label
# uses (ESPN gives no real possessions count here). Teams are ranked only
# against the other teams on TODAY'S/TOMORROW'S slate, per league, by the
# average z-score of the four measures -- so it answers "who has the most
# volume among tonight's teams", not an all-season league ranking.
#
# Honest limit: bookmakers already raise lines in high-volume games, so
# this narrows where to look, it does not by itself find value. Display
# only -- no projection is changed by it.
VOLUME_TOP_PLAYERS = 8
VOLUME_MIN_TEAMS = 4      # fewer teams on a slate than this -> no ranking
VOLUME_TOP_SHARE = 0.4    # top 40% of the slate's teams, min 2, max 8


def _team_volume(props, form):
    top = sorted(props or [], key=lambda p: p['pts_proj'] + p['reb_proj'] + p['ast_proj'], reverse=True)[:VOLUME_TOP_PLAYERS]
    if len(top) < 5 or not form:
        return None
    return {
        'pts': sum(p['pts_proj'] for p in top), 'reb': sum(p['reb_proj'] for p in top),
        'ast': sum(p['ast_proj'] for p in top),
        'env': form['avg_scored'] + form['avg_allowed'],
    }


def build_volume_teams(predictions):
    """Returns (ranked_teams, game_tags). ranked_teams: list of dicts sorted
    best-first with 'top' flags; game_tags: {game_id: (level, text)} where
    level is 2 when both teams are top-volume, 1 when one is, else 0."""
    by_league = {}
    for p in predictions:
        for side, props_key, form_key in (('home_team', 'home_props', 'home_form'),
                                          ('away_team', 'away_props', 'away_form')):
            v = _team_volume(p.get(props_key), p.get(form_key))
            if v:
                v.update(team=p[side], league=p.get('league', ''), game_id=p.get('game_id'))
                by_league.setdefault(p.get('league', ''), {})[p[side]] = v
    ranked = []
    for league, teams in by_league.items():
        rows = list(teams.values())
        if len(rows) < VOLUME_MIN_TEAMS:
            continue
        for key in ('pts', 'reb', 'ast', 'env'):
            vals = [r[key] for r in rows]
            mean = sum(vals) / len(vals)
            sd = (sum((x - mean) ** 2 for x in vals) / len(vals)) ** 0.5 or 1.0
            for r in rows:
                r['z_' + key] = (r[key] - mean) / sd
        mean_env = sum(r['env'] for r in rows) / len(rows)
        for r in rows:
            r['env_pct'] = (r['env'] / mean_env - 1) * 100 if mean_env else 0.0   # scoring environment vs slate average
            r['score'] = sum(r['z_' + k] for k in ('pts', 'reb', 'ast', 'env')) / 4
        rows.sort(key=lambda r: r['score'], reverse=True)
        k = min(8, max(2, round(len(rows) * VOLUME_TOP_SHARE)))
        for i, r in enumerate(rows):
            r['rank'] = i + 1
            r['top'] = i < k
        ranked.extend(rows)
    top_names = {r['team'] for r in ranked if r['top']}
    known = {r['team'] for r in ranked}
    tags = {}
    for p in predictions:
        if p['home_team'] not in known and p['away_team'] not in known:
            continue
        hot = [t for t in (p['home_team'], p['away_team']) if t in top_names]
        if len(hot) == 2:
            tags[p.get('game_id')] = (2, "Volume game · both teams top-volume")
        elif len(hot) == 1:
            tags[p.get('game_id')] = (1, f"Volume side · {hot[0]}")
    return ranked, tags


VOLUME_PANEL_TEMPLATE = """<div id="volPanel" data-k='{k_json}' style="background:#1a1310;border-radius:12px;padding:16px;margin:12px 0;border:1px solid #3a2a20">
  <div style="font-weight:bold;color:#ff9a2e;margin-bottom:2px">📈 Volume teams</div>
  <div style="font-size:11px;color:#998;margin-bottom:8px">Teams playing today &amp; tomorrow, ranked among themselves. Pick what to rank by; the 🔥 marks the top {share}% on that measure. PTS / REB / AST are the projected totals for each team's top {players} players; pace is the scoring environment vs the slate average.</div>
  <div style="font-size:11px;color:#998;margin-bottom:4px">Rank by:</div>
  <div id="volSort" style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:10px">
    <button type="button" class="vs" data-key="score">Overall</button>
    <button type="button" class="vs" data-key="pts">Points</button>
    <button type="button" class="vs" data-key="reb">Rebounds</button>
    <button type="button" class="vs" data-key="ast">Assists</button>
    <button type="button" class="vs" data-key="pace">Pace</button>
  </div>
  <div id="volRows">{rows}</div>
  <div style="font-size:11px;color:#998;margin:10px 0 6px">Show games:</div>
  <div id="volFilter" style="display:flex;gap:6px;flex-wrap:wrap">
    <button type="button" class="vf" data-min="0">All</button>
    <button type="button" class="vf" data-min="1">Any volume team</button>
    <button type="button" class="vf" data-min="2">Both volume teams</button>
  </div>
  <div style="font-size:10px;color:#776;margin-top:8px;line-height:1.5">Bookmakers already raise lines in high-volume games, so this narrows where to look; it does not on its own find value. Only the game cards below are filtered. Game badges follow the measure you rank by.</div>
</div>
<script>
(function(){
  var panel = document.getElementById('volPanel'); if (!panel) return;
  var K = JSON.parse(panel.getAttribute('data-k'));
  var sortKey = 'score', minLevel = 0;
  var rowsBox = document.getElementById('volRows');
  function pill(b, on){
    b.style.background = on ? '#ff9a2e' : '#2a201a'; b.style.color = on ? '#0f0a08' : '#e8dcd0';
    b.style.fontWeight = on ? 'bold' : 'normal'; b.style.border = on ? '0' : '1px solid #443';
    b.style.borderRadius = '999px'; b.style.padding = '6px 12px'; b.style.fontSize = '12px';
  }
  var STATKEY = {score:null, pts:'pts', reb:'reb', ast:'ast', pace:'pace'};
  function render(){
    var rows = Array.prototype.slice.call(rowsBox.querySelectorAll('.vrow'));
    var leagues = {};
    rows.forEach(function(r){ (leagues[r.getAttribute('data-league')] = leagues[r.getAttribute('data-league')] || []).push(r); });
    var top = {}, ordered = [];
    Object.keys(leagues).forEach(function(lg){
      var g = leagues[lg].sort(function(a, b){ return parseFloat(b.getAttribute('data-' + sortKey)) - parseFloat(a.getAttribute('data-' + sortKey)); });
      g.forEach(function(r, i){
        var isTop = i < (K[lg] || 0);
        r.querySelector('.vrank').textContent = (i + 1) + '.';
        r.querySelector('.vflame').style.display = isTop ? '' : 'none';
        r.style.background = isTop ? '#2a1c10' : 'transparent'; r.style.color = isTop ? '#e8dcd0' : '#998';
        if (isTop) top[r.getAttribute('data-team')] = true;
        r.querySelectorAll('.vstat').forEach(function(sp){
          sp.style.color = (STATKEY[sortKey] === sp.getAttribute('data-k')) ? '#ff9a2e' : ''; });
        ordered.push(r);
      });
    });
    ordered.forEach(function(r){ rowsBox.appendChild(r); });
    document.querySelectorAll('.gamecard').forEach(function(c){
      var h = c.getAttribute('data-home'), a = c.getAttribute('data-away');
      var level = (top[h] ? 1 : 0) + (top[a] ? 1 : 0);
      c.setAttribute('data-volume', level);
      var badge = c.querySelector('.vbadge');
      if (badge) {
        badge.style.display = level ? 'inline-block' : 'none';
        badge.textContent = level === 2 ? '🔥 Volume game · both teams top-volume'
          : level === 1 ? '🔥 Volume side · ' + (top[h] ? h : a) : '';
      }
      c.style.display = level >= minLevel ? '' : 'none';
    });
  }
  document.getElementById('volSort').addEventListener('click', function(e){
    var b = e.target.closest('.vs'); if (!b) return;
    sortKey = b.getAttribute('data-key');
    document.querySelectorAll('#volSort .vs').forEach(function(x){ pill(x, x === b); });
    render();
  });
  document.getElementById('volFilter').addEventListener('click', function(e){
    var b = e.target.closest('.vf'); if (!b) return;
    minLevel = parseInt(b.getAttribute('data-min'), 10);
    document.querySelectorAll('#volFilter .vf').forEach(function(x){ pill(x, x === b); });
    render();
  });
  document.querySelectorAll('#volSort .vs').forEach(function(x){ pill(x, x.getAttribute('data-key') === 'score'); });
  document.querySelectorAll('#volFilter .vf').forEach(function(x){ pill(x, x.getAttribute('data-min') === '0'); });
  render();
})();
</script>"""


def render_volume_panel(ranked):
    if not ranked:
        return ""
    multi = len({x['league'] for x in ranked}) > 1
    k_by_league = {}
    for r in ranked:
        k_by_league[r['league']] = k_by_league.get(r['league'], 0) + (1 if r['top'] else 0)
    rows = ""
    for r in ranked:
        hi = r['top']
        flame_style = '' if hi else ' style="display:none"'
        lg = ' <span style="color:#776">' + html_lib.escape(r['league']) + '</span>' if multi else ''
        rows += (f'<div class="vrow" data-team="{html_lib.escape(r["team"], quote=True)}" data-league="{html_lib.escape(r["league"], quote=True)}" '
                 f'data-score="{r["score"]:.4f}" data-pts="{r["pts"]:.2f}" data-reb="{r["reb"]:.2f}" '
                 f'data-ast="{r["ast"]:.2f}" data-pace="{r["env_pct"]:.2f}" '
                 f'style="display:flex;justify-content:space-between;gap:8px;padding:5px 8px;margin:2px 0;border-radius:6px;font-size:12px;'
                 f'background:{"#2a1c10" if hi else "transparent"};color:{"#e8dcd0" if hi else "#998"}">'
                 f'<span><b class="vrank">{r["rank"]}.</b> {html_lib.escape(r["team"])}<span class="vflame"{flame_style}> 🔥</span>{lg}</span>'
                 f'<span style="white-space:nowrap"><span class="vstat" data-k="pts">{r["pts"]:.0f} pts</span> · '
                 f'<span class="vstat" data-k="reb">{r["reb"]:.0f} reb</span> · '
                 f'<span class="vstat" data-k="ast">{r["ast"]:.0f} ast</span> · '
                 f'<span class="vstat" data-k="pace">{r["env_pct"]:+.1f}% pace</span></span></div>')
    # str.replace, not .format: the template carries JS braces.
    return (VOLUME_PANEL_TEMPLATE.replace("{players}", str(VOLUME_TOP_PLAYERS))
            .replace("{share}", str(round(VOLUME_TOP_SHARE * 100)))
            .replace("{k_json}", html_lib.escape(json.dumps(k_by_league), quote=True).replace("&quot;", '"'))
            .replace("{rows}", rows))


def top_n(props, key, n=3):
    return sorted((p for p in props if p.get(key) is not None), key=lambda p: p[key], reverse=True)[:n]


def _pos_tag(p):
    pos = p.get('position')
    return f""" <span style="color:#776;font-weight:normal;font-size:10px">({pos})</span>""" if pos else ""


def _rest_tag(p):
    # Minutes/rest risk (user request, 2026-10-22): flags a player whose
    # most recent game's minutes dropped well below their own recent
    # average -- blowout garbage time, load management, etc. -- a signal
    # that their point/rebound/assist average may not be a reliable
    # floor tonight even before accounting for pace. Shown wherever the
    # player appears (Shooters/Rebounders/Playmakers alike), since a
    # minutes cut affects all three the same way.
    if not p.get('rest_risk'):
        return ""
    return (f""" <span title="Last game: {p['min_last']} min vs recent avg {p['min_avg']} min" """
            f"""style="color:#f59e0b;font-weight:normal;font-size:10px">⚠️ rest risk</span>""")


def _top_rows(top, val_key):
    rows = []
    for p in top:
        raw_note = ""
        if val_key == 'pts_proj' and p.get('pts_proj_raw') is not None and p['pts_proj_raw'] != p[val_key]:
            # Pace-adjusted projection now feeds the actual number/line
            # (see project_player_props()'s pts_scale docstring) -- the
            # raw season average is kept visible alongside it rather than
            # silently replaced, same honesty standard as every other
            # adjustment in this suite.
            raw_note = f""" <span style="color:#776;font-weight:normal;font-size:10px">(season {p['pts_proj_raw']})</span>"""
        rows.append(TOP_PLAYER_ROW.format(
            name=p['name'], pos_tag=_pos_tag(p), rest_tag=_rest_tag(p), val=p[val_key], raw_note=raw_note,
        ))
    return "".join(rows) or '<div style="font-size:11px;color:#776">No data</div>'


def _top_players_team_block(team, props):
    return TOP_PLAYERS_TEAM_BLOCK.format(
        team=team,
        pts_rows=_top_rows(top_n(props, 'pts_proj'), 'pts_proj'),
        reb_rows=_top_rows(top_n(props, 'reb_proj'), 'reb_proj'),
        ast_rows=_top_rows(top_n(props, 'ast_proj'), 'ast_proj'),
    )


def make_html(predictions):
    # Game cards show Team Total, then Top Shooters/Rebounders -- the
    # full per-player PTS/REB/AST/RA list that used to sit under each
    # card was dropped per user request (2026-10-21: "take off the
    # player stats from the card and keep only the form and streak").
    # The ranked top-3 view below is a separate, later request
    # (2026-10-22) for a leaner "who to look at" summary, not a return
    # to the full listing. Props are still computed once and feed the
    # Safest Bet Builder legs, the Hot Form & Real Streak panel, and now
    # this block too -- no extra API calls.
    volume_ranked, volume_tags = build_volume_teams(predictions)

    def _vol(p):
        level, text = volume_tags.get(p.get('game_id'), (0, ''))
        badge = (f'<div class="vbadge" style="display:{"inline-block" if level else "none"};font-size:11px;color:#ff9a2e;'
                 f'background:#2a1c10;border:1px solid #5a3a18;border-radius:999px;padding:2px 8px;margin-bottom:6px">'
                 f'{"🔥 " + text if level else ""}</div>')
        return level, badge

    cards = "".join(CARD_TEMPLATE.format(
        volume_level=_vol(p)[0], volume_badge=_vol(p)[1], recent_html=recent_totals_html(p), team_stats_html=team_stats_html(p), first_half_html=first_half_html(p),
        home_attr=html_lib.escape(p['home_team'], quote=True), away_attr=html_lib.escape(p['away_team'], quote=True),
        date=p['date'][:16].replace('T', ' '), match=p['match'], league=p.get('league', ''),
        team_total_html=(
            TEAM_TOTAL_ROW.format(
                away_team=p['away_team'], home_team=p['home_team'],
                exp_away=p['exp_away'], exp_home=p['exp_home'], exp_total=p['exp_total'],
            ) if p.get('exp_total') is not None else
            '<div style="color:#776;font-size:11px;margin-bottom:8px">Team Total unavailable for this game (missing team form)</div>'
        ),
        pace_html=(
            PACE_ROW.format(
                icon=p['pace']['icon'], verdict=p['pace']['verdict'],
                away_team=p['away_team'], away_label=p['pace']['away_label'],
                away_pct_str=f"{p['pace']['away_pct']:+.1f}%",
                home_team=p['home_team'], home_label=p['pace']['home_label'],
                home_pct_str=f"{p['pace']['home_pct']:+.1f}%",
            ) if p.get('pace') else ""
        ),
        playstyle_html=(
            PLAYSTYLE_ROW.format(
                away_team=p['away_team'], home_team=p['home_team'],
                away_category=p['playstyle']['away_category'], away_pace=p['playstyle']['away_pace'],
                away_3pt=p['playstyle']['away_3pt'], away_defense=p['playstyle']['away_defense'],
                away_rebound_tier=p['playstyle']['away_rebound_tier'],
                home_category=p['playstyle']['home_category'], home_pace=p['playstyle']['home_pace'],
                home_3pt=p['playstyle']['home_3pt'], home_defense=p['playstyle']['home_defense'],
                home_rebound_tier=p['playstyle']['home_rebound_tier'],
                note=p['playstyle']['note'],
            ) if p.get('playstyle') else ""
        ),
        top_players_html=(
            TOP_PLAYERS_SECTION.format(
                away_block=_top_players_team_block(p['away_team'], p.get('away_props') or []),
                home_block=_top_players_team_block(p['home_team'], p.get('home_props') or []),
            ) if (p.get('away_props') or p.get('home_props')) else ""
        ),
    ) for p in predictions)
    if not cards:
        cards = '<p style="text-align:center;color:#998">No games today or tomorrow with usable player data.</p>'

    legs = build_legs(predictions)
    builder = BUILDER_TEMPLATE.format(legs_json=json.dumps(legs)) if legs else ""

    streak_panel = ""
    if SHOW_STREAK_PANEL:
        streak_panel = render_streak_panel(build_hot_form_entries(predictions), build_real_streak_entries(predictions))
    season_panel = render_season_perfect_panel(build_season_perfect_entries(predictions))
    team_total_panel = render_season_team_total_panel(build_season_team_total_entries(predictions))

    page = HTML_TEMPLATE.format(
        recent=RECENT_GAMES, generated=datetime.now().strftime('%d %b %H:%M'),
        builder=builder, streak_panel=streak_panel, season_panel=season_panel,
        combo_streak_panel=render_combo_streak_panel(build_combo_streak_entries(predictions)),
        team_total_panel=team_total_panel, volume_panel=render_volume_panel(volume_ranked), cards=cards,
    )
    # The calculator script is added after .format (it carries JS braces).
    return page.replace("</body>", FIRST_HALF_SCRIPT + FIRST_HALF_SPREAD_SCRIPT + "</body>")


def write_csv(predictions, path):
    with open(path, 'w', newline='') as f:
        writer = csv.writer(f)
        writer.writerow(['Date', 'League', 'Match', 'HomeTeam', 'AwayTeam', 'ExpHome', 'ExpAway', 'ExpTotal',
                          'Team', 'Player', 'PtsProj', 'RebProj', 'AstProj', 'RaProj', 'SampleSize',
                          'PtsValues', 'RebValues', 'AstValues'])
        for p in predictions:
            for team_label, props in [(p['away_team'], p.get('away_props', [])),
                                       (p['home_team'], p.get('home_props', []))]:
                for prop in props:
                    writer.writerow([
                        p['date'], p.get('league', ''), p['match'], p['home_team'], p['away_team'],
                        p.get('exp_home', ''), p.get('exp_away', ''), p.get('exp_total', ''),
                        team_label, prop['name'],
                        prop['pts_proj'], prop['reb_proj'], prop['ast_proj'], prop['ra_proj'], prop['n_games'],
                        '; '.join(str(v) for v in prop['pts']), '; '.join(str(v) for v in prop['rebs']), '; '.join(str(v) for v in prop['asts']),
                    ])


if __name__ == "__main__":
    predictions = build_predictions()
    os.makedirs('docs/orange-line', exist_ok=True)
    with open('docs/orange-line/index.html', 'w') as f:
        f.write(make_html(predictions))
    write_csv(predictions, 'docs/orange-line/orange_line_predictions.csv')
    with open('docs/orange-line/orange_line.json', 'w') as f:
        json.dump(predictions, f, indent=2, default=str)
    print(f"\nDone — {len(predictions)} games projected.")

    try:
        import orange_line_results_tracker
        legs = build_legs(predictions)
        # Hidden panels are not logged either -- tracking picks nobody can see
        # on the page would be misleading.
        hot_form = build_hot_form_entries(predictions) if SHOW_STREAK_PANEL else []
        real_streak = build_real_streak_entries(predictions) if SHOW_STREAK_PANEL else []
        orange_line_results_tracker.run_results_tracker(legs, hot_form, real_streak,
                                                        team_stat_entries=build_team_stat_entries(predictions))
    except Exception as e:
        print(f"[!] Results tracker failed, but the rest of this run succeeded: {e}")
