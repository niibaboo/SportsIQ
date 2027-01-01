# Injury tag snippets for Orange Line HTML cards
# Drop these into the existing prop-card / season-row templates

INJURY_BADGE_OUT = '''<span style="display:inline-block;margin-left:6px;padding:2px 6px;border-radius:4px;font-size:9px;font-weight:700;background:#7f1d1d;color:#fecaca;letter-spacing:0.4px">OUT</span>'''

INJURY_BADGE_BOOST = '''<span style="display:inline-block;margin-left:6px;padding:2px 6px;border-radius:4px;font-size:9px;font-weight:700;background:#14532d;color:#bbf7d0;letter-spacing:0.4px">+USAGE</span>'''

INJURY_NOTE = '''<div style="font-size:10px;color:#fbbf24;margin-top:4px;line-height:1.4">{note}</div>'''


def injury_badge_html(prop):
    """Return badge + optional note for a prop dict."""
    if prop.get("injury_status") == "OUT":
        badge = INJURY_BADGE_OUT
        note = prop.get("injury_note") or ""
        note_html = INJURY_NOTE.format(note=note) if note else ""
        return badge + note_html
    if prop.get("injury_boost"):
        from_who = prop.get("injury_boost_from") or ""
        badge = INJURY_BADGE_BOOST
        note_html = INJURY_NOTE.format(note=f"boosted — {from_who} out") if from_who else ""
        return badge + note_html
    return ""


# Example of how to splice it into an existing player name line:
# original:
#   <div class="player-name">{name}</div>
# becomes:
#   <div class="player-name">{name}{injury_badge}</div>
#
# Where injury_badge = injury_badge_html(prop)

# Minimal full card fragment that already includes the injury tag
PROP_CARD_WITH_INJURY = """<div class="prop-card" style="background:#1e1612;border-radius:10px;padding:12px;margin:6px 0;border:1px solid #3a2a20">
  <div style="display:flex;justify-content:space-between;align-items:center">
    <div style="font-size:15px;font-weight:700;color:#f5e6d3">{name}{injury_badge}</div>
    <div style="font-size:11px;color:#998">{team}</div>
  </div>
  <div style="font-size:12px;color:#ff9a2e;margin-top:4px">
    PTS {pts_proj} · REB {reb_proj} · AST {ast_proj} · RA {ra_proj}
  </div>
  {injury_note_block}
</div>"""


def render_prop_card_with_injury(prop, team):
    badge = injury_badge_html(prop)
    note_block = ""
    if prop.get("injury_status") == "OUT" and prop.get("injury_note"):
        note_block = INJURY_NOTE.format(note=prop["injury_note"])
    elif prop.get("injury_boost") and prop.get("injury_boost_from"):
        note_block = INJURY_NOTE.format(note=f"usage boost — {prop['injury_boost_from']} out")

    return PROP_CARD_WITH_INJURY.format(
        name=prop.get("name", ""),
        injury_badge=badge,
        team=team,
        pts_proj=prop.get("pts_proj", "-"),
        reb_proj=prop.get("reb_proj", "-"),
        ast_proj=prop.get("ast_proj", "-"),
        ra_proj=prop.get("ra_proj", "-"),
        injury_note_block=note_block,
    )
