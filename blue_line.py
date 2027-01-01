#!/usr/bin/env python3
"""
Blue Line v2 — NHL Props + Sharp Streaks + Injury Stub
"""

import math
import requests
import sys
import json
from datetime import datetime, timezone

BASE = "https://api-web.nhle.com/v1"
H = {"User-Agent": "Mozilla/5.0"}
CLUB_CACHE = {}
SCHEDULE_CACHE = {}
GAMELOG_CACHE = {}

HOT_FORM_MIN = 3.5
HOT_FORM_MIN_GAMES = 6
REAL_STREAK_THRESHOLD = 4
REAL_STREAK_MIN_LENGTH = 5
UNDER_STREAK_MAX_GOALS = 2
UNDER_STREAK_MIN_LENGTH = 5

SOG_HOT_FORM_MIN = 3.8
SOG_HOT_FORM_MIN_GAMES = 6
SOG_REAL_STREAK_THRESHOLD = 3
SOG_REAL_STREAK_MIN_LENGTH = 5
SOG_UNDER_MAX = 1
SOG_UNDER_MIN_LENGTH = 5

SAVES_HOT_FORM_MIN = 30.0
SAVES_HOT_FORM_MIN_GAMES = 6
SAVES_REAL_STREAK_THRESHOLD = 28
SAVES_REAL_STREAK_MIN_LENGTH = 5
SAVES_UNDER_MAX = 24
SAVES_UNDER_MIN_LENGTH = 5

GOALIE_SAVES_LINE_LOW = 24.5
GOALIE_SAVES_LINE_HIGH = 29.5


def fetch(u):
    return requests.get(u, headers=H, timeout=20).json()


def pois(k, lam):
    return math.exp(-lam) * lam**k / math.factorial(k)


def over_prob(line, lam):
    thr = math.floor(line) + 1
    return 1 - sum(pois(i, lam) for i in range(thr))


def under_prob(line, lam):
    return 1 - over_prob(line, lam)


def safe_line(lam, factor=0.55):
    raw = lam * factor
    line = math.floor(raw * 2) / 2
    return max(line, 0.5)


def safe_line_under(lam, factor=1.45, max_line=5.5):
    raw = lam * factor
    line = math.floor(raw * 2) / 2
    return min(max(line, 0.5), max_line)


def fetch_nhl_injuries():
    return {}


def apply_injury_adjustments(props_list, injuries):
    if not injuries or not props_list:
        return props_list
    out_ids = {
        str(pid) for pid, rec in injuries.items()
        if rec.get("status", "").lower() in ("out", "ir", "injured")
    }
    if not out_ids:
        return props_list
    for p in props_list:
        if str(p.get("player_id")) in out_ids:
            p["any"] = p["pts"] = p["sog"] = p["o1"] = p["o2"] = 0.05
            p["injury_status"] = "OUT"
        else:
            p["any"] = min(0.95, p["any"] * 1.08)
            p["pts"] = min(0.95, p["pts"] * 1.10)
            p["sog"] = round(p["sog"] * 1.06, 1)
            p["injury_boost"] = True
    return props_list


games = []
try:
    sched = fetch(f"{BASE}/schedule/now")
    game_weeks = sched.get("gameWeek", [])
    games = game_weeks[0].get("games", []) if game_weeks else []
    if len(game_weeks) > 1:
        games = games + game_weeks[1].get("games", [])
except Exception as e:
    print(f"schedule error: {e}", file=sys.stderr)
    games = []

MIN_AVG_GP = 3


def _avg_gp(st):
    return sum(t.get("gamesPlayed", 0) for t in st.values()) / len(st) if st else 0


standings = {}
using_fallback_standings = False
try:
    sd = fetch(f"{BASE}/standings/now")
    cur = {r["teamAbbrev"]["default"]: r for r in sd["standings"]}
    if _avg_gp(cur) < MIN_AVG_GP:
        raise ValueError(f"current season too thin (avg {_avg_gp(cur):.1f} GP/team)")
    standings = cur
except Exception as e:
    print(f"current-season standings unusable ({e}); falling back", file=sys.stderr)
    try:
        now = datetime.now(timezone.utc)
        fallback_year = now.year if now.month >= 8 else now.year - 1
        sd = fetch(f"{BASE}/standings/{fallback_year}-04-15")
        standings = {r["teamAbbrev"]["default"]: r for r in sd["standings"]}
        using_fallback_standings = True
    except Exception as e2:
        print(f"fallback standings also failed: {e2}", file=sys.stderr)
        standings = {}

avg_h = avg_r = 3.0
if standings:
    try:
        avg_h = sum(t["homeGoalsFor"] for t in standings.values()) / sum(
            t["homeGamesPlayed"] for t in standings.values()
        )
        avg_r = sum(t["roadGoalsFor"] for t in standings.values()) / sum(
            t["roadGamesPlayed"] for t in standings.values()
        )
    except ZeroDivisionError:
        standings = {}


def pred(home, away):
    h = standings[home]
    a = standings[away]
    raw_h = (
        (h["homeGoalsFor"] / max(h["homeGamesPlayed"], 1))
        * (a["roadGoalsAgainst"] / max(a["roadGamesPlayed"], 1))
        / avg_r
    )
    raw_a = (
        (a["roadGoalsFor"] / max(a["roadGamesPlayed"], 1))
        * (h["homeGoalsAgainst"] / max(h["homeGamesPlayed"], 1))
        / avg_h
    )
    lh = min(max(raw_h, 0.8), 5.5)
    la = min(max(raw_a, 0.8), 5.5)
    tot = lh + la
    if tot < 4.5:
        scale = 5.2 / tot
        lh *= scale
        la *= scale
    if tot > 8.0:
        scale = 7.2 / tot
        lh *= scale
        la *= scale
    return lh, la


def get_props(team, opp, is_home):
    if team not in standings:
        return []
    if team in CLUB_CACHE:
        data = CLUB_CACHE[team]
    else:
        try:
            data = fetch(f"{BASE}/club-stats/{team}/now")
            CLUB_CACHE[team] = data
        except Exception as e:
            print(f"club-stats {team} failed: {e}", file=sys.stderr)
            return []
    try:
        lh, la = (
            pred(opp if not is_home else team, team if not is_home else opp)
            if opp in standings and team in standings
            else (3, 3)
        )
        team_lam = lh if is_home else la
        season_gf = standings[team]["goalFor"] / max(standings[team]["gamesPlayed"], 1)
        pace = team_lam / max(season_gf, 0.1)
        shot_fac = 1 + 0.5 * (pace - 1)
        props = []
        for p in data.get("skaters", []):
            gp = p.get("gamesPlayed", 0)
            if gp < 3:
                continue
            gpg = p["goals"] / gp
            ppg = p["points"] / gp
            spg = p["shots"] / gp
            lam_g = gpg * pace
            lam_p = ppg * pace
            lam_s = spg * shot_fac
            props.append({
                "player_id": p.get("playerId"),
                "name": f"{p['firstName']['default']} {p['lastName']['default']}",
                "pos": p.get("positionCode", ""),
                "any": 1 - pois(0, lam_g),
                "pts": 1 - pois(0, lam_p),
                "sog": lam_s,
                "o1": over_prob(1.5, lam_s),
                "o2": over_prob(2.5, lam_s),
            })
        props.sort(key=lambda x: x["any"], reverse=True)
        top = props[:5]
        injuries = fetch_nhl_injuries()
        top = apply_injury_adjustments(top, injuries)
        for x in top:
            x["sog_recent"] = get_player_recent_sog(x.get("player_id"))
        return top
    except Exception as e:
        print(f"get_props {team} logic error: {e}", file=sys.stderr)
        return []


def get_goalie_props(team, opp):
    if team not in standings:
        return []
    if team in CLUB_CACHE:
        data = CLUB_CACHE[team]
    else:
        try:
            data = fetch(f"{BASE}/club-stats/{team}/now")
            CLUB_CACHE[team] = data
        except Exception as e:
            print(f"club-stats {team} failed: {e}", file=sys.stderr)
            return []
    try:
        league_avg_gf = (avg_h + avg_r) / 2
        opp_gf = (
            standings[opp]["goalFor"] / max(standings[opp]["gamesPlayed"], 1)
            if opp in standings
            else league_avg_gf
        )
        opp_pace = opp_gf / max(league_avg_gf, 0.1)
        props = []
        for p in data.get("goalies", []):
            gp = p.get("gamesPlayed", 0)
            if gp < 3:
                continue
            saves = p.get("saves")
            if saves is None:
                continue
            spg = saves / gp
            lam = spg * opp_pace
            props.append({
                "player_id": p.get("playerId"),
                "name": f"{p['firstName']['default']} {p['lastName']['default']}",
                "pos": "G",
                "saves_proj": lam,
                "o_low": over_prob(GOALIE_SAVES_LINE_LOW, lam),
                "o_high": over_prob(GOALIE_SAVES_LINE_HIGH, lam),
            })
        props.sort(key=lambda x: x["saves_proj"], reverse=True)
        top = props[:1]
        for x in top:
            x["saves_recent"] = get_player_recent_saves(x.get("player_id"))
        return top
    except Exception as e:
        print(f"get_goalie_props {team} logic error: {e}", file=sys.stderr)
        return []


def _get_player_gamelog(player_id):
    if not player_id:
        return None
    if player_id in GAMELOG_CACHE:
        return GAMELOG_CACHE[player_id]
    try:
        log = fetch(f"{BASE}/player/{player_id}/game-log/now")
        GAMELOG_CACHE[player_id] = log
        return log
    except Exception as e:
        print(f"game-log {player_id} failed: {e}", file=sys.stderr)
        return None


def _recent_stat(player_id, stat_key, n_games):
    log = _get_player_gamelog(player_id)
    if not log:
        return []
    try:
        entries = [g for g in log.get("gameLog", []) if g.get(stat_key) is not None]
        entries.sort(key=lambda g: g.get("gameDate") or "")
        last = entries[-n_games:]
        return [g[stat_key] for g in last]
    except Exception as e:
        print(f"game-log {player_id} parse error: {e}", file=sys.stderr)
        return []


def get_player_recent_sog(player_id):
    return _recent_stat(player_id, "shots", SOG_HOT_FORM_MIN_GAMES)


def get_player_recent_saves(player_id):
    log = _get_player_gamelog(player_id)
    if not log:
        return []
    entries = log.get("gameLog", [])
    if any(g.get("saves") is not None for g in entries):
        return _recent_stat(player_id, "saves", SAVES_HOT_FORM_MIN_GAMES)
    derived = [
        g for g in entries
        if g.get("shotsAgainst") is not None and g.get("goalsAgainst") is not None
    ]
    if derived:
        print(
            f"game-log {player_id}: deriving saves from shotsAgainst-goalsAgainst",
            file=sys.stderr,
        )
        derived.sort(key=lambda g: g.get("gameDate") or "")
        last = derived[-SAVES_HOT_FORM_MIN_GAMES:]
        return [g["shotsAgainst"] - g["goalsAgainst"] for g in last]
    return []


def get_team_recent_goals(team):
    if team in SCHEDULE_CACHE:
        sched = SCHEDULE_CACHE[team]
    else:
        try:
            sched = fetch(f"{BASE}/club-schedule-season/{team}/now")
            SCHEDULE_CACHE[team] = sched
        except Exception as e:
            print(f"club-schedule-season {team} failed: {e}", file=sys.stderr)
            return []
    try:
        finished = [
            g for g in sched.get("games", [])
            if g.get("gameState") in ("OFF", "FINAL")
            and g.get("homeTeam", {}).get("score") is not None
            and g.get("awayTeam", {}).get("score") is not None
        ]
        finished.sort(key=lambda g: g.get("gameDate") or g.get("startTimeUTC") or "")
        last = finished[-HOT_FORM_MIN_GAMES:]
        out = []
        for g in last:
            is_home = g.get("homeTeam", {}).get("abbrev") == team
            gf = g["homeTeam"]["score"] if is_home else g["awayTeam"]["score"]
            out.append(gf)
        return out
    except Exception as e:
        print(f"club-schedule-season {team} parse error: {e}", file=sys.stderr)
        return []


def _current_goal_streak(goals_oldest_first, threshold=REAL_STREAK_THRESHOLD):
    streak = 0
    for g in reversed(goals_oldest_first):
        if g >= threshold:
            streak += 1
        else:
            break
    return streak


def _current_under_streak(goals_oldest_first, max_goals=UNDER_STREAK_MAX_GOALS):
    streak = 0
    for g in reversed(goals_oldest_first):
        if g <= max_goals:
            streak += 1
        else:
            break
    return streak


def _current_under_run(values_oldest_first, max_value):
    run = 0
    for v in reversed(values_oldest_first):
        if v <= max_value:
            run += 1
        else:
            break
    return run


def _format_date_label(date_str):
    try:
        return datetime.strptime(date_str, "%Y-%m-%d").strftime("%a %b %-d")
    except ValueError:
        return date_str or "—"


DATE_FILTER_BAR = """<div style="display:flex;gap:6px;margin-bottom:10px;flex-wrap:wrap">
  <button class="date-filter-btn-{row_class} active-filter" data-date="all" onclick="filterRowsByDate('all',this,'{row_class}')" style="background:#4ea1ff;border:1px solid #4ea1ff;color:#0a1730;padding:5px 10px;border-radius:999px;font-size:11px;font-weight:700;cursor:pointer">All Dates</button>
  {buttons}
</div>
<script>
function filterRowsByDate(date, btn, rowClass) {{
  var rows = document.querySelectorAll('.streak-row-' + rowClass);
  rows.forEach(function(row) {{
    row.style.display = (date === 'all' || row.getAttribute('data-date') === date) ? 'flex' : 'none';
  }});
  document.querySelectorAll('.date-filter-btn-' + rowClass).forEach(function(b) {{
    b.style.background = '#0a1730'; b.style.color = '#4ea1ff'; b.style.fontWeight = 'normal'; b.style.border = '1px solid #1e3a6a';
  }});
  btn.style.background = '#4ea1ff'; btn.style.color = '#0a1730'; btn.style.fontWeight = '700'; btn.style.border = '1px solid #4ea1ff';
}}
</script>"""


def _date_filter_bar(entries, row_class):
    seen = []
    for e in entries:
        dk = (e.get("date") or "")[:10]
        if dk and dk not in seen:
            seen.append(dk)
    seen.sort()
    if len(seen) <= 1:
        return ""
    buttons = "".join(
        f'''<button class="date-filter-btn-{row_class}" data-date="{dk}" onclick="filterRowsByDate('{dk}',this,'{row_class}')" '''
        f'''style="background:#0a1730;border:1px solid #1e3a6a;color:#4ea1ff;padding:5px 10px;border-radius:999px;font-size:11px;cursor:pointer">{_format_date_label(dk)}</button>'''
        for dk in seen
    )
    return DATE_FILTER_BAR.format(buttons=buttons, row_class=row_class)


def render_streak_panel(hot_form_entries, real_streak_entries, under_streak_entries=None):
    under_streak_entries = under_streak_entries or []
    if not hot_form_entries and not real_streak_entries and not under_streak_entries:
        return ""

    def under_row(e):
        vs = f"{'vs' if e['is_home'] else '@'} {e['opponent']}"
        date_key = (e.get("date") or "")[:10]
        plus = "+" if e["full_sample"] else ""
        return f"""<div class="streak-row-team" data-date="{date_key}" style="display:flex;gap:10px;align-items:center;padding:6px 0;border-bottom:1px solid #1e3a6a;font-size:13px">
  <div style="min-width:62px;text-align:center;background:#0a1730;border:2px solid #60a5fa;border-radius:8px;padding:4px 2px">
    <div style="font-size:15px;font-weight:800;color:#60a5fa">{e['streak_len']}{plus}</div>
    <div style="font-size:9px;color:#8aa">under</div>
  </div>
  <span>{e['team']} {vs}</span>
  <span style="color:#8aa;font-size:11px">({"/".join(str(g) for g in e['streak_games'])})</span>
</div>"""

    under_rows = "".join(under_row(e) for e in under_streak_entries) or (
        '<p style="color:#8aa;font-size:12px">None today.</p>'
    )
    under_block = f"""<div style="background:#0f1e3a;border:1px solid #1e3a6a;border-radius:14px;padding:16px;margin:18px 0">
  <div style="font-weight:bold;margin-bottom:2px">🧊 Under Streak</div>
  <div style="color:#8aa;font-size:11px;margin-bottom:8px">Consecutive games scoring {UNDER_STREAK_MAX_GOALS} or fewer goals</div>
  {under_rows}
</div>"""

    def row(e, kind):
        vs = f"{'vs' if e['is_home'] else '@'} {e['opponent']}"
        date_key = (e.get("date") or "")[:10]
        if kind == "hot":
            return f"""<div class="streak-row-team" data-date="{date_key}" style="display:flex;gap:10px;align-items:center;padding:6px 0;border-bottom:1px solid #1e3a6a;font-size:13px">
  <div style="min-width:62px;text-align:center;background:#0a1730;border:2px solid #4ea1ff;border-radius:8px;padding:4px 2px">
    <div style="font-size:15px;font-weight:800;color:#4ea1ff">{e['last5_avg']}</div>
    <div style="font-size:9px;color:#8aa">gpg</div>
  </div>
  <span>{e['team']} {vs}</span>
</div>"""
        plus = "+" if e["full_sample"] else ""
        return f"""<div class="streak-row-team" data-date="{date_key}" style="display:flex;gap:10px;align-items:center;padding:6px 0;border-bottom:1px solid #1e3a6a;font-size:13px">
  <div style="min-width:62px;text-align:center;background:#0a1730;border:2px solid #2a6f6a;border-radius:8px;padding:4px 2px">
    <div style="font-size:15px;font-weight:800;color:#2a6f6a">{e['streak_len']}{plus}</div>
    <div style="font-size:9px;color:#8aa">streak</div>
  </div>
  <span>{e['team']} {vs}</span>
  <span style="color:#8aa;font-size:11px">({"/".join(str(g) for g in e['streak_games'])})</span>
</div>"""

    hot_rows = "".join(row(e, "hot") for e in hot_form_entries) or (
        '<p style="color:#8aa;font-size:12px">None today.</p>'
    )
    streak_rows = "".join(row(e, "streak") for e in real_streak_entries) or (
        '<p style="color:#8aa;font-size:12px">None today.</p>'
    )
    date_filter_bar = _date_filter_bar(
        hot_form_entries + real_streak_entries + under_streak_entries, "team"
    )
    return f"""
{date_filter_bar}
<div style="background:#0f1e3a;border:1px solid #1e3a6a;border-radius:14px;padding:16px;margin:18px 0">
  <div style="font-weight:bold;margin-bottom:2px">📊 Hot Form</div>
  <div style="color:#8aa;font-size:11px;margin-bottom:8px">Averaging {HOT_FORM_MIN}+ goals over last {HOT_FORM_MIN_GAMES} games</div>
  {hot_rows}
</div>
<div style="background:#0f1e3a;border:1px solid #1e3a6a;border-radius:14px;padding:16px;margin:18px 0">
  <div style="font-weight:bold;margin-bottom:2px">🔥 Real Streak</div>
  <div style="color:#8aa;font-size:11px;margin-bottom:8px">Consecutive games scoring {REAL_STREAK_THRESHOLD}+ goals</div>
  {streak_rows}
</div>
{under_block}"""


def render_player_streak_panel(
    hot_form_entries,
    real_streak_entries,
    hot_title="📊 Player SOG Hot Form",
    hot_note=f"Averaging {SOG_HOT_FORM_MIN}+ SOG over last {SOG_HOT_FORM_MIN_GAMES} games",
    hot_unit=f"SOG/g (L{SOG_HOT_FORM_MIN_GAMES})",
    streak_title="🔥 Player SOG Real Streak",
    streak_note=f"Consecutive games with {SOG_REAL_STREAK_THRESHOLD}+ SOG",
    row_class="player",
):
    if not hot_form_entries and not real_streak_entries:
        return ""

    def row(e, kind):
        vs = f"{'vs' if e['is_home'] else '@'} {e['opponent']}"
        who = f"{e['player']} ({e['team']} {vs})"
        date_key = (e.get("date") or "")[:10]
        if kind == "hot":
            return f"""<div class="streak-row-{row_class}" data-date="{date_key}" style="display:flex;gap:10px;align-items:center;padding:6px 0;border-bottom:1px solid #1e3a6a;font-size:13px">
  <div style="min-width:62px;text-align:center;background:#0a1730;border:2px solid #4ea1ff;border-radius:8px;padding:4px 2px">
    <div style="font-size:15px;font-weight:800;color:#4ea1ff">{e['last5_avg']}</div>
    <div style="font-size:9px;color:#8aa">{hot_unit.split()[0]}</div>
  </div>
  <span>{who}</span>
</div>"""
        plus = "+" if e["full_sample"] else ""
        return f"""<div class="streak-row-{row_class}" data-date="{date_key}" style="display:flex;gap:10px;align-items:center;padding:6px 0;border-bottom:1px solid #1e3a6a;font-size:13px">
  <div style="min-width:62px;text-align:center;background:#0a1730;border:2px solid #2a6f6a;border-radius:8px;padding:4px 2px">
    <div style="font-size:15px;font-weight:800;color:#2a6f6a">{e['streak_len']}{plus}</div>
    <div style="font-size:9px;color:#8aa">streak</div>
  </div>
  <span>{who}</span>
  <span style="color:#8aa;font-size:11px">({"/".join(str(g) for g in e['streak_games'])})</span>
</div>"""

    hot_rows = "".join(row(e, "hot") for e in hot_form_entries) or (
        '<p style="color:#8aa;font-size:12px">None today.</p>'
    )
    streak_rows = "".join(row(e, "streak") for e in real_streak_entries) or (
        '<p style="color:#8aa;font-size:12px">None today.</p>'
    )
    date_filter_bar = _date_filter_bar(hot_form_entries + real_streak_entries, row_class)
    return f"""
{date_filter_bar}
<div style="background:#0f1e3a;border:1px solid #1e3a6a;border-radius:14px;padding:16px;margin:18px 0">
  <div style="font-weight:bold;margin-bottom:2px">{hot_title}</div>
  <div style="color:#8aa;font-size:11px;margin-bottom:8px">{hot_note}</div>
  {hot_rows}
</div>
<div style="background:#0f1e3a;border:1px solid #1e3a6a;border-radius:14px;padding:16px;margin:18px 0">
  <div style="font-weight:bold;margin-bottom:2px">{streak_title}</div>
  <div style="color:#8aa;font-size:11px;margin-bottom:8px">{streak_note}</div>
  {streak_rows}
</div>"""


def render_player_under_panel(entries, title, note, row_class):
    if not entries:
        return ""

    def row(e):
        vs = f"{'vs' if e['is_home'] else '@'} {e['opponent']}"
        date_key = (e.get("date") or "")[:10]
        plus = "+" if e["full_sample"] else ""
        return f"""<div class="streak-row-{row_class}" data-date="{date_key}" style="display:flex;gap:10px;align-items:center;padding:6px 0;border-bottom:1px solid #1e3a6a;font-size:13px">
  <div style="min-width:62px;text-align:center;background:#0a1730;border:2px solid #60a5fa;border-radius:8px;padding:4px 2px">
    <div style="font-size:15px;font-weight:800;color:#60a5fa">{e['streak_len']}{plus}</div>
    <div style="font-size:9px;color:#8aa">under</div>
  </div>
  <div>
    <div>{e['player']} ({e['team']} {vs})</div>
    <div style="color:#93c5fd;font-size:11px;margin-top:2px">Model: {e['model_text']}</div>
  </div>
</div>"""

    rows = "".join(row(e) for e in entries)
    return f"""
{_date_filter_bar(entries, row_class)}
<div style="background:#0f1e3a;border:1px solid #1e3a6a;border-radius:14px;padding:16px;margin:18px 0">
  <div style="font-weight:bold;margin-bottom:2px">{title}</div>
  <div style="color:#8aa;font-size:11px;margin-bottom:8px">{note}</div>
  {rows}
</div>"""


BUILDER_TEMPLATE = """
<div style="background:#0f1e3a;border:1px solid #1e3a6a;border-radius:14px;padding:16px;margin:18px 0">
  <div style="font-size:15px;font-weight:700;margin-bottom:10px">🎯 Safest Bet Builder</div>
  <div id="categoryToggles" style="display:flex;gap:10px;flex-wrap:wrap;margin-bottom:10px;font-size:12px"></div>
  <div style="display:flex;gap:8px;align-items:center;margin-bottom:6px;flex-wrap:wrap">
    <label style="font-size:12px;color:#8aa">Target odds:</label>
    <input id="targetOdds" type="number" step="0.1" min="1.1" value="5.0" style="width:70px;background:#0a1730;border:1px solid #1e3a6a;color:white;border-radius:6px;padding:6px 8px;font-size:13px">
    <label style="font-size:12px;color:#8aa">Max legs:</label>
    <input id="maxLegs" type="number" step="1" min="2" value="8" style="width:55px;background:#0a1730;border:1px solid #1e3a6a;color:white;border-radius:6px;padding:6px 8px;font-size:13px">
    <button onclick="buildSafest()" style="background:#2a6f6a;border:none;color:white;padding:7px 14px;border-radius:6px;font-size:13px;cursor:pointer">Build</button>
    <button onclick="buildSafest()" style="background:#1e3a6a;border:1px solid #2a4a7a;color:white;padding:7px 14px;border-radius:6px;font-size:13px;cursor:pointer">🔀 Shuffle</button>
  </div>
  <div id="builderResult" style="font-size:12px;color:#8aa">Untick any market type you don't want considered, set a target odds and leg cap, then tap Build.</div>
</div>
<script>
const LEGS = {legs_json};
function initCategoryToggles() {{
  const container = document.getElementById('categoryToggles');
  const cats = [...new Set(LEGS.map(l => l.category))];
  container.innerHTML = cats.map(c => `
    <label style="display:flex;align-items:center;gap:4px;color:#ccc;cursor:pointer">
      <input type="checkbox" class="catToggle" value="${{c}}" checked> ${{c}}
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
  const rows = chosen.map(l =>
    `<div style="display:flex;justify-content:space-between;padding:5px 0;border-bottom:1px solid #1e3a6a">
       <span>${{l.match}}<br><span style="color:#4ea1ff">${{l.market}}</span> <span style="color:#5a6a8a">· ${{l.category}}</span>
       ${{l.detail ? `<br><span style="color:#5a6a8a;font-size:10px">${{l.detail}}</span>` : ''}}</span>
       <span style="color:#ffeb3b;font-weight:bold">${{l.prob}}%</span>
     </div>`
  ).join('');
  const capNote = chosen.length >= maxLegs && combinedOdds < target
    ? ' (hit the leg cap before reaching target)'
    : (combinedOdds < target ? ' (ran out of legs before reaching target)' : '');
  el.innerHTML = `
    <div style="color:white;font-size:13px;margin-bottom:6px">
      ${{chosen.length}} legs · est. combined odds ~<b>${{combinedOdds.toFixed(2)}}</b>${{capNote}}
    </div>
    ${{rows}}
    <div style="color:#5a6a8a;font-size:10px;margin-top:8px;line-height:1.4">
      Estimate multiplies each leg's fair odds (100/probability). Treat as a ranking tool, not a firm price.
    </div>
  `;
}}
</script>
"""

all_legs = []
hot_form_entries = []
real_streak_entries = []
under_streak_entries = []
player_hot_form_entries = []
player_real_streak_entries = []
goalie_hot_form_entries = []
goalie_real_streak_entries = []
player_under_entries = []
goalie_under_entries = []

cards = ""
for g in games:
    try:
        home = g["homeTeam"]["abbrev"]
        away = g["awayTeam"]["abbrev"]
        game_date = g.get("startTimeUTC", "")[:10]
        try:
            date_label = datetime.strptime(game_date, "%Y-%m-%d").strftime("%a %b %-d")
        except ValueError:
            date_label = game_date
        lh, la = pred(home, away)
        tot = lh + la
        o55 = 1 - sum(pois(i, tot) for i in range(6))
        ph = pa = pt = 0
        for i in range(0, 10):
            for j in range(0, 10):
                p = pois(i, lh) * pois(j, la)
                if i > j:
                    ph += p
                elif j > i:
                    pa += p
                else:
                    pt += p
        scores = []
        for i in range(0, 7):
            for j in range(0, 7):
                scores.append(((j, i), pois(j, la) * pois(i, lh)))
        scores.sort(key=lambda x: x[1], reverse=True)
        top3 = scores[:3]

        props_h = get_props(home, away, True)
        props_a = get_props(away, home, False)
        goalie_h = get_goalie_props(home, away)
        goalie_a = get_goalie_props(away, home)

        def render_props(lst):
            rows = []
            for x in lst:
                badge = ""
                if x.get("injury_status") == "OUT":
                    badge = ' <span style="color:#f87171;font-size:10px">OUT</span>'
                elif x.get("injury_boost"):
                    badge = ' <span style="color:#4ade80;font-size:10px">+USAGE</span>'
                rows.append(
                    f"<div style='display:flex;justify-content:space-between;gap:12px;font-size:13px;padding:6px 0;border-bottom:1px solid #1e3a6a'>"
                    f"<span style='min-width:120px'>{x['name']} ({x['pos']}){badge}</span>"
                    f"<span style='text-align:right'>Goal {x['any']*100:.0f}% | 1+Pt {x['pts']*100:.0f}% | SOG {x['sog']:.1f} O1.5 {x['o1']*100:.0f}%</span></div>"
                )
            return "".join(rows)

        def render_goalie(lst):
            return "".join(
                [
                    f"<div style='display:flex;justify-content:space-between;gap:12px;font-size:13px;padding:6px 0;border-bottom:1px solid #1e3a6a'>"
                    f"<span style='min-width:120px'>{x['name']} (G)</span>"
                    f"<span style='text-align:right'>Proj {x['saves_proj']:.1f} saves | O{GOALIE_SAVES_LINE_LOW} {x['o_low']*100:.0f}% | O{GOALIE_SAVES_LINE_HIGH} {x['o_high']*100:.0f}%</span></div>"
                    for x in lst
                ]
            )

        def render_scores():
            return "".join(
                [
                    f"<div style='background:#0a1730;border-radius:8px;padding:8px;text-align:center'>"
                    f"<div style='font-size:12px;color:#8aa'>{away} {a}-{h} {home}</div>"
                    f"<div style='font-weight:700;margin-top:2px'>{p*100:.1f}%</div></div>"
                    for (a, h), p in top3
                ]
            )

        recent_goals_by_team = {
            home: get_team_recent_goals(home),
            away: get_team_recent_goals(away),
        }
        home_hist = "/".join(str(v) for v in recent_goals_by_team[home]) or "—"
        away_hist = "/".join(str(v) for v in recent_goals_by_team[away]) or "—"

        win_bar = f"""<div style="margin:10px 0 6px 0"><div style="display:flex;justify-content:space-between;align-items:flex-start;font-size:12px;margin-bottom:4px"><div><div>{away} {pa*100:.0f}%</div><div style="font-size:10px;color:#cbd5e1;margin-top:2px">last {HOT_FORM_MIN_GAMES} (old→new): {away_hist}</div></div><span>Tie {pt*100:.0f}%</span><div style="text-align:right"><div>{home} {ph*100:.0f}%</div><div style="font-size:10px;color:#cbd5e1;margin-top:2px">last {HOT_FORM_MIN_GAMES} (old→new): {home_hist}</div></div></div><div style="display:flex;height:10px;border-radius:999px;overflow:hidden;background:#0a1730"><div style="width:{pa*100:.1f}%;background:#ff4d5a"></div><div style="width:{pt*100:.1f}%;background:#5a5f7a"></div><div style="width:{ph*100:.1f}%;background:#4ea1ff"></div></div></div>"""

        home_o_line, away_o_line = safe_line(lh), safe_line(la)
        home_u_line, away_u_line = safe_line_under(lh), safe_line_under(la)
        team_total_line = f"""<p style="margin:4px 0 0;color:#8aa;font-size:12px">Team Total — {away} O{away_o_line} {over_prob(away_o_line,la)*100:.0f}% / U{away_u_line} {under_prob(away_u_line,la)*100:.0f}% · {home} O{home_o_line} {over_prob(home_o_line,lh)*100:.0f}% / U{home_u_line} {under_prob(home_u_line,lh)*100:.0f}%</p>"""

        cards += f"""<div style="background:#0f1e3a;border:1px solid #1e3a6a;border-radius:14px;padding:16px;margin:18px 0"><h3 style="margin:0 0 4px 0">{away} @ {home} <span style="color:#7ec8ff;font-weight:normal;font-size:13px">· {date_label}</span> — Total {tot:.2f}</h3><p style="margin:0;color:#b7c5e6;font-size:13px">Proj: {away} {la:.2f} - {lh:.2f} {home} | O5.5 {o55*100:.0f}%</p>{team_total_line}{win_bar}<div style="margin-top:12px"><div style="font-size:12px;color:#8aa;margin-bottom:6px">Correct Score</div><div style="display:grid;grid-template-columns:repeat(3,1fr);gap:6px">{render_scores()}</div></div><details style="margin-top:12px"><summary style="cursor:pointer;color:#4ea1ff;font-size:13px">{home} Props</summary><div style="margin-top:8px">{render_props(props_h) or 'No data'}</div></details><details style="margin-top:8px"><summary style="cursor:pointer;color:#4ea1ff;font-size:13px">{away} Props</summary><div style="margin-top:8px">{render_props(props_a) or 'No data'}</div></details><details style="margin-top:8px"><summary style="cursor:pointer;color:#4ea1ff;font-size:13px">Goalie Saves</summary><div style="margin-top:8px">{render_goalie(goalie_h+goalie_a) or 'No data'}</div></details></div>"""

        match_label = f"{away} @ {home}"
        game_id = g.get("id")

        for team_label, opp_label, is_home_flag in [
            (home, away, True),
            (away, home, False),
        ]:
            recent_goals = recent_goals_by_team[team_label]
            if len(recent_goals) >= HOT_FORM_MIN_GAMES:
                avg5 = round(sum(recent_goals) / len(recent_goals), 2)
                if avg5 >= HOT_FORM_MIN:
                    hot_form_entries.append({
                        "team": team_label,
                        "opponent": opp_label,
                        "is_home": is_home_flag,
                        "last5_avg": avg5,
                        "game_id": game_id,
                        "date": game_date,
                    })
            streak_len = _current_goal_streak(recent_goals)
            if streak_len >= REAL_STREAK_MIN_LENGTH:
                real_streak_entries.append({
                    "team": team_label,
                    "opponent": opp_label,
                    "is_home": is_home_flag,
                    "streak_len": streak_len,
                    "streak_games": recent_goals[-streak_len:],
                    "full_sample": streak_len >= len(recent_goals),
                    "game_id": game_id,
                    "date": game_date,
                })
            under_len = _current_under_streak(recent_goals)
            if under_len >= UNDER_STREAK_MIN_LENGTH:
                team_lam = lh if is_home_flag else la
                under_streak_entries.append({
                    "team": team_label,
                    "opponent": opp_label,
                    "is_home": is_home_flag,
                    "streak_len": under_len,
                    "streak_games": recent_goals[-under_len:],
                    "full_sample": under_len >= len(recent_goals),
                    "p_under": round(
                        under_prob(UNDER_STREAK_MAX_GOALS + 0.5, team_lam) * 100
                    ),
                    "lam": team_lam,
                    "game_id": game_id,
                    "date": game_date,
                })

        for team_label, opp_label, is_home_flag, props in [
            (home, away, True, props_h),
            (away, home, False, props_a),
        ]:
            for x in props:
                sog_hist = x.get("sog_recent") or []
                if len(sog_hist) >= SOG_HOT_FORM_MIN_GAMES:
                    avg5 = round(sum(sog_hist) / len(sog_hist), 2)
                    if avg5 >= SOG_HOT_FORM_MIN:
                        player_hot_form_entries.append({
                            "player": x["name"],
                            "player_id": x.get("player_id"),
                            "pos": x["pos"],
                            "team": team_label,
                            "opponent": opp_label,
                            "is_home": is_home_flag,
                            "last5_avg": avg5,
                            "game_id": game_id,
                            "date": game_date,
                        })
                under_run = _current_under_run(sog_hist, SOG_UNDER_MAX)
                if under_run >= SOG_UNDER_MIN_LENGTH:
                    player_under_entries.append({
                        "player": x["name"],
                        "player_id": x.get("player_id"),
                        "pos": x["pos"],
                        "team": team_label,
                        "opponent": opp_label,
                        "is_home": is_home_flag,
                        "streak_len": under_run,
                        "streak_games": sog_hist[-under_run:],
                        "full_sample": under_run >= len(sog_hist),
                        "model_text": f"proj {x['sog']:.1f} SOG · Under 1.5 {round((1 - x['o1']) * 100)}%",
                        "game_id": game_id,
                        "date": game_date,
                    })
                streak_len = _current_goal_streak(sog_hist, SOG_REAL_STREAK_THRESHOLD)
                if streak_len >= SOG_REAL_STREAK_MIN_LENGTH:
                    player_real_streak_entries.append({
                        "player": x["name"],
                        "player_id": x.get("player_id"),
                        "pos": x["pos"],
                        "team": team_label,
                        "opponent": opp_label,
                        "is_home": is_home_flag,
                        "streak_len": streak_len,
                        "streak_games": sog_hist[-streak_len:],
                        "full_sample": streak_len >= len(sog_hist),
                        "game_id": game_id,
                        "date": game_date,
                    })

        for team_label, opp_label, is_home_flag, goalies in [
            (home, away, True, goalie_h),
            (away, home, False, goalie_a),
        ]:
            for x in goalies:
                saves_hist = x.get("saves_recent") or []
                if len(saves_hist) >= SAVES_HOT_FORM_MIN_GAMES:
                    avg5 = round(sum(saves_hist) / len(saves_hist), 2)
                    if avg5 >= SAVES_HOT_FORM_MIN:
                        goalie_hot_form_entries.append({
                            "player": x["name"],
                            "player_id": x.get("player_id"),
                            "pos": "G",
                            "team": team_label,
                            "opponent": opp_label,
                            "is_home": is_home_flag,
                            "last5_avg": avg5,
                            "game_id": game_id,
                            "date": game_date,
                        })
                under_run = _current_under_run(saves_hist, SAVES_UNDER_MAX)
                if under_run >= SAVES_UNDER_MIN_LENGTH:
                    goalie_under_entries.append({
                        "player": x["name"],
                        "player_id": x.get("player_id"),
                        "pos": "G",
                        "team": team_label,
                        "opponent": opp_label,
                        "is_home": is_home_flag,
                        "streak_len": under_run,
                        "streak_games": saves_hist[-under_run:],
                        "full_sample": under_run >= len(saves_hist),
                        "model_text": f"proj {x['saves_proj']:.1f} saves · Under {GOALIE_SAVES_LINE_LOW} {round((1 - x['o_low']) * 100)}%",
                        "game_id": game_id,
                        "date": game_date,
                    })
                streak_len = _current_goal_streak(
                    saves_hist, SAVES_REAL_STREAK_THRESHOLD
                )
                if streak_len >= SAVES_REAL_STREAK_MIN_LENGTH:
                    goalie_real_streak_entries.append({
                        "player": x["name"],
                        "player_id": x.get("player_id"),
                        "pos": "G",
                        "team": team_label,
                        "opponent": opp_label,
                        "is_home": is_home_flag,
                        "streak_len": streak_len,
                        "streak_games": saves_hist[-streak_len:],
                        "full_sample": streak_len >= len(saves_hist),
                        "game_id": game_id,
                        "date": game_date,
                    })

        for team_label, lam in [(home, lh), (away, la)]:
            line = safe_line(lam)
            all_legs.append({
                "match": match_label,
                "market": f"{team_label} Over {line} Goals",
                "prob": round(over_prob(line, lam) * 100),
                "category": "Team Total",
                "detail": f"proj {lam:.2f} goals",
                "game_id": game_id,
                "game_date": game_date,
                "is_home": team_label == home,
                "line": line,
                "direction": "over",
            })
            under_line = safe_line_under(lam)
            all_legs.append({
                "match": match_label,
                "market": f"{team_label} Under {under_line} Goals",
                "prob": round(under_prob(under_line, lam) * 100),
                "category": "Team Total",
                "detail": f"proj {lam:.2f} goals",
                "game_id": game_id,
                "game_date": game_date,
                "is_home": team_label == home,
                "line": under_line,
                "direction": "under",
            })
        all_legs.append({
            "match": match_label,
            "market": "Game Over 5.5 Total Goals",
            "prob": round(o55 * 100),
            "category": "Game Total",
            "detail": f"proj {tot:.2f} goals",
            "game_id": game_id,
            "game_date": game_date,
            "line": 5.5,
        })
        for team_label, props in [(home, props_h), (away, props_a)]:
            for x in props:
                all_legs.append({
                    "match": match_label,
                    "market": f"{x['name']} Anytime Goal",
                    "prob": round(x["any"] * 100),
                    "category": "Anytime Goalscorer",
                    "detail": f"{team_label} · {x['pos']}",
                    "game_id": game_id,
                    "game_date": game_date,
                    "player_id": x.get("player_id"),
                    "is_home": team_label == home,
                })
                all_legs.append({
                    "match": match_label,
                    "market": f"{x['name']} Over 0.5 Points",
                    "prob": round(x["pts"] * 100),
                    "category": "To Record a Point",
                    "detail": f"{team_label} · {x['pos']}",
                    "game_id": game_id,
                    "game_date": game_date,
                    "player_id": x.get("player_id"),
                    "is_home": team_label == home,
                })
                all_legs.append({
                    "match": match_label,
                    "market": f"{x['name']} Over 1.5 SOG",
                    "prob": round(x["o1"] * 100),
                    "category": "Shots on Goal",
                    "detail": f"{team_label} · {x['pos']} · proj {x['sog']:.1f} SOG",
                    "game_id": game_id,
                    "game_date": game_date,
                    "player_id": x.get("player_id"),
                    "line": 1.5,
                    "is_home": team_label == home,
                })
        for team_label, goalies in [(home, goalie_h), (away, goalie_a)]:
            for x in goalies:
                for line, prob_key in [
                    (GOALIE_SAVES_LINE_LOW, "o_low"),
                    (GOALIE_SAVES_LINE_HIGH, "o_high"),
                ]:
                    all_legs.append({
                        "match": match_label,
                        "market": f"{x['name']} Over {line} Saves",
                        "prob": round(x[prob_key] * 100),
                        "category": "Goalie Saves",
                        "detail": f"{team_label} · G · proj {x['saves_proj']:.1f} saves",
                        "game_id": game_id,
                        "game_date": game_date,
                        "player_id": x.get("player_id"),
                        "line": line,
                        "is_home": team_label == home,
                    })
    except Exception as e:
        print(f"game loop {e}", file=sys.stderr)
        continue

builder = BUILDER_TEMPLATE.format(legs_json=json.dumps(all_legs)) if all_legs else ""
streak_panel = render_streak_panel(
    hot_form_entries, real_streak_entries, under_streak_entries
)
player_streak_panel = render_player_streak_panel(
    player_hot_form_entries, player_real_streak_entries
)
goalie_streak_panel = render_player_streak_panel(
    goalie_hot_form_entries,
    goalie_real_streak_entries,
    hot_title="📊 Goalie Saves Hot Form",
    hot_note=f"Averaging {SAVES_HOT_FORM_MIN}+ saves over last {SAVES_HOT_FORM_MIN_GAMES} games",
    hot_unit=f"saves/g (L{SAVES_HOT_FORM_MIN_GAMES})",
    streak_title="🔥 Goalie Saves Real Streak",
    streak_note=f"Consecutive games with {SAVES_REAL_STREAK_THRESHOLD}+ saves",
    row_class="goalie",
)
player_under_panel = render_player_under_panel(
    player_under_entries,
    "🧊 Player SOG Under Streak",
    f"Consecutive games with {SOG_UNDER_MAX} or fewer shots on goal",
    "playerunder",
)
goalie_under_panel = render_player_under_panel(
    goalie_under_entries,
    "🧊 Goalie Saves Under Streak",
    f"Consecutive games with {SAVES_UNDER_MAX} or fewer saves",
    "goalieunder",
)

fallback_note = (
    '<p style="margin:4px 0 0;color:#ffb84e;font-size:12px">Early season — projections use last season final standings.</p>'
    if using_fallback_standings
    else ""
)

html = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Blue Line v2</title><style>body{{background:#081229;color:#fff;font-family:-apple-system,system-ui,sans-serif;padding:16px;max-width:800px;margin:0 auto}}h1{{color:#4ea1ff;font-size:22px}}</style></head><body><h1>🔵 Blue Line v2 — Sharp Streaks</h1><p style="color:#8aa;font-size:12px">Last: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')} | Games: {len(games)}</p>{fallback_note}<p style="margin:4px 0 0"><a href="results/index.html" style="color:#ffeb3b;text-decoration:none;font-size:12px">📊 Results Tracker</a></p>{builder}{streak_panel}{player_streak_panel}{player_under_panel}{goalie_streak_panel}{goalie_under_panel}{cards or '<p>No games today — model ready.</p>'}<p style="font-size:11px;color:#5a6a8a;margin-top:24px">Sharp thresholds applied. Injury stub ready (wire fetch_nhl_injuries). OUT / +USAGE tags on props when active.</p></body></html>"""

import os as _os

_os.makedirs("docs/blue-line", exist_ok=True)
with open("docs/blue-line/index.html", "w") as f:
    f.write(html)

try:
    import results_tracker_blue_line

    results_tracker_blue_line.run_results_tracker(
        all_legs,
        hot_form_entries,
        real_streak_entries,
        player_hot_form_entries,
        player_real_streak_entries,
        goalie_hot_form_entries,
        goalie_real_streak_entries,
        under_streak_entries=under_streak_entries,
        player_under_entries=player_under_entries,
        goalie_under_entries=goalie_under_entries,
    )
except Exception as e:
    print(
        f"[!] Results tracker failed, but the rest of this run succeeded: {e}",
        file=sys.stderr,
    )

print(f"Done {len(games)}")
