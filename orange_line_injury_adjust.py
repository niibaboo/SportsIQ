#!/usr/bin/env python3
"""
Injury / Minutes Adjustment layer for Orange Line.
Fetches ESPN's public league-wide injury report and applies a simple
usage-redistribution boost to teammates when high-usage players are Out.

Drop-in: call apply_injury_adjustments(predictions) after build_predictions()
and before make_html(). The adjustments are applied to the projected values
that feed the Poisson projections.

DATA-SOURCE HONESTY: ESPN injury endpoint is public and undocumented.
Status labels and athlete ID extraction are defensive.
"""

import requests
from typing import Dict, List, Optional

INJURY_URL = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/injuries"

# Players whose absence is expected to meaningfully redistribute usage
HIGH_USAGE_MIN_THRESHOLD = 28.0  # projected minutes or recent avg

# Boost factors applied to remaining teammates when a high-usage player is Out
USAGE_BOOST = {
    "PTS": 0.12,   # 12% lift on points projection
    "REB": 0.08,
    "AST": 0.15,   # bigger lift for playmakers when primary creator is out
    "RA": 0.10,
    "3PM": 0.10,
}

# Statuses that count as "definitely out for tonight"
OUT_STATUSES = {"out", "injured reserve", "ir", "suspension", "inactive"}


def fetch_league_injuries() -> Dict[str, dict]:
    """Return dict keyed by ESPN athlete ID -> injury record."""
    try:
        r = requests.get(INJURY_URL, timeout=12)
        r.raise_for_status()
        data = r.json()
    except Exception as e:
        print(f"[INJURY] fetch failed: {e}")
        return {}

    out = {}
    # ESPN groups by team; structure varies slightly
    teams = data.get("injuries") or data.get("teams") or []
    if isinstance(teams, dict):
        teams = teams.get("items") or teams.get("teams") or []

    for team_block in teams:
        injuries = team_block.get("injuries") or team_block.get("items") or []
        for inj in injuries:
            athlete = inj.get("athlete") or {}
            aid = str(athlete.get("id") or "")
            if not aid:
                # try to extract from links
                for link in athlete.get("links") or []:
                    href = link.get("href") or ""
                    if "/id/" in href:
                        parts = href.split("/id/")
                        if len(parts) > 1:
                            aid = parts[1].split("/")[0]
                            break
            if not aid:
                continue

            status = (inj.get("status") or "").lower()
            fantasy = (inj.get("details") or {}).get("fantasyStatus", "").lower()
            comment = inj.get("shortComment") or inj.get("longComment") or ""

            out[aid] = {
                "status": status,
                "fantasy": fantasy,
                "comment": comment[:180],
                "name": athlete.get("displayName") or athlete.get("fullName") or "",
                "team": (team_block.get("team") or {}).get("abbreviation") or "",
            }
    print(f"[INJURY] loaded {len(out)} injury records")
    return out


def is_out(record: dict) -> bool:
    if not record:
        return False
    s = record.get("status", "")
    f = record.get("fantasy", "")
    return any(x in s for x in OUT_STATUSES) or f in ("out", "ir")


def apply_injury_adjustments(predictions: List[dict], injuries: Optional[Dict] = None) -> List[dict]:
    """
    Mutates the prop projections in place.
    When a high-usage teammate is Out, boost remaining players' projections
    by the USAGE_BOOST factors before Poisson is calculated.
    """
    if injuries is None:
        injuries = fetch_league_injuries()

    if not injuries:
        return predictions

    for game in predictions:
        for side in ("home", "away"):
            props = game.get(f"{side}_props") or []
            team_id = game.get(f"{side}_team_id")

            # Find high-usage players who are out
            out_players = []
            for prop in props:
                pid = str(prop.get("player_id") or "")
                rec = injuries.get(pid)
                if rec and is_out(rec):
                    # crude high-usage check: recent avg minutes or projected pts
                    recent_pts = prop.get("pts_proj") or 0
                    if recent_pts >= 15 or prop.get("n_games", 0) >= 5:
                        out_players.append(rec.get("name") or pid)

            if not out_players:
                continue

            # Apply boost to remaining players
            for prop in props:
                pid = str(prop.get("player_id") or "")
                if pid in injuries and is_out(injuries[pid]):
                    # zero out or heavily discount the out player
                    prop["pts_proj"] = 0.5
                    prop["reb_proj"] = 0.5
                    prop["ast_proj"] = 0.5
                    prop["ra_proj"] = 1.0
                    prop["injury_status"] = "OUT"
                    prop["injury_note"] = injuries[pid].get("comment", "")
                    continue

                # boost teammates
                prop["pts_proj"] = round((prop.get("pts_proj") or 0) * (1 + USAGE_BOOST["PTS"]), 1)
                prop["reb_proj"] = round((prop.get("reb_proj") or 0) * (1 + USAGE_BOOST["REB"]), 1)
                prop["ast_proj"] = round((prop.get("ast_proj") or 0) * (1 + USAGE_BOOST["AST"]), 1)
                prop["ra_proj"] = round((prop.get("ra_proj") or 0) * (1 + USAGE_BOOST["RA"]), 1)
                prop["injury_boost"] = True
                prop["injury_boost_from"] = ", ".join(out_players[:3])

            if out_players:
                print(f"[INJURY] {game.get('match')} {side}: boosted for {len(out_players)} out player(s)")

    return predictions


# ---------------------------------------------------------------------------
# Example integration point (call this in the main block of orange_line.py)
# ---------------------------------------------------------------------------
# if __name__ == "__main__":
#     predictions = build_predictions()
#     predictions = apply_injury_adjustments(predictions)
#     ... then make_html / write_csv as usual
