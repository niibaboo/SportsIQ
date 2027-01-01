#!/usr/bin/env python3
"""
Blue Line v2 — NHL Props + Sharp Streaks + Injury Stub
"""

import math, requests, sys, json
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
    out_ids = {str(pid) for pid, rec in injuries.items()
               if rec.get("status", "").lower() in ("out", "ir", "injured")}
    if not out_ids:
        return props_list
    for p in props_list:
        if str(p.get("player_id")) in out_ids:
            p["any"] = p["pts"] = p["sog"] = p["o1"] = p["o2"] = 0.05
            p["injury_status"] = "OUT"
        else:
            p["any"] = min(0.95, p["any"] * 1.08)
            p["pts"] = min(0.95, p["pts"] * 1.10
