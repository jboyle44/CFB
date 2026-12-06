"""
Runs weekly via GitHub Actions. Pulls the current season's ranking -- the
CFP committee's poll once it starts releasing (~week 10-13 each year), the
AP poll as a proxy before that -- plus current SP+ ratings and games played
so far, recomputes BRR for every currently ranked team, and replaces that
season's rows in brr_data.json -- leaving all other years untouched.

IMPORTANT CAVEAT (read this if something looks wrong after a run):
"Ranked win / ranked loss / bad loss" here are tagged using each opponent's
rank in the MOST RECENT ranking (committee poll if out, AP poll otherwise),
recomputed fresh every run -- not the opponent's rank at the time the game
was actually played. This means a win over a team that was ranked in
September but has since fallen out of the poll will stop counting as a
"ranked win" later in the season. This is a simplification made for a live
in-season display; the historical model (2014-2025) uses each opponent's
FINAL season rank instead, which is why in-season BRR numbers won't be
perfectly apples-to-apples with prior years until the season is complete
and final rankings are out.
"""

import os
import sys
import json
import time
from datetime import datetime, timezone

import requests

API_KEY = os.environ.get("CFBD_API_KEY")
BASE = "https://api.collegefootballdata.com"
HEADERS = {"Authorization": f"Bearer {API_KEY}"} if API_KEY else {}

DATA_FILE = "brr_data.json"
HISTORY_FILE = "brr_history.json"

COEFS = dict(
    intercept=14.3946, sp=0.1799, rw=0.8549, spw=0.0514,
    bl=-1.3402, cl=0.5983, l=-2.9912,
)
CLOSE_GAME_MARGIN = 8


def get(endpoint, params=None):
    r = requests.get(f"{BASE}{endpoint}", headers=HEADERS, params=params or {}, timeout=30)
    r.raise_for_status()
    return r.json()


def current_season_year():
    now = datetime.now(timezone.utc)
    # CFB season "year" = the year it started in (e.g. games in Jan 2027 are
    # still part of the "2026" season). Season kicks off in August.
    return now.year if now.month >= 7 else now.year - 1


def latest_poll(rankings, keyword):
    """From one /rankings response, return (ranks, week) for the most recent
    week that has a poll whose name contains `keyword`."""
    weeks = [
        w for w in rankings
        if any(keyword in p.get("poll", "") for p in w.get("polls", []))
    ]
    if not weeks:
        return None, None
    latest = max(weeks, key=lambda w: w["week"])
    poll = next(p for p in latest["polls"] if keyword in p["poll"])
    ranks = {team["school"]: team["rank"] for team in poll["ranks"]}
    return ranks, latest["week"]


def fetch_latest_ranking(year):
    """Use whichever ranking is newest. The AP poll drops Sunday after games
    and the CFP committee ranking drops Tuesday for the same week, so:
      - Sunday/Monday (AP week ahead of committee) -> AP poll, giving the
        BRR read on the new results before the committee weighs in
      - Tuesday onward (committee caught up)        -> committee ranking
      - before the committee's first release         -> AP poll
    One /rankings call covers both polls. Returns (ranks, week, source)."""
    rankings = get("/rankings", {"year": year, "seasonType": "regular"})
    c_ranks, c_week = latest_poll(rankings, "Playoff Committee")
    a_ranks, a_week = latest_poll(rankings, "AP")
    if c_ranks and (not a_ranks or c_week >= a_week):
        return c_ranks, c_week, "committee"
    if a_ranks:
        return a_ranks, a_week, "AP"
    return None, None, None


def fetch_sp_ratings(year):
    data = get("/ratings/sp", {"year": year})
    return {t["team"]: t.get("rating") for t in data}


def fetch_records(year):
    data = get("/records", {"year": year})
    return {t["team"]: t.get("conference") for t in data}


def fetch_games(year):
    return get("/games", {"year": year, "seasonType": "regular", "division": "fbs"})


def compute_features(year, ranks, sp_ratings, games):
    per_team = {}

    def bucket(team):
        if team not in per_team:
            per_team[team] = dict(w=0, l=0, rw=0, rl=0, bl=0, cl=0, spw=0.0)
        return per_team[team]

    for g in games:
        if g.get("homePoints") is None or g.get("awayPoints") is None:
            continue
        home, away = g["homeTeam"], g["awayTeam"]
        hp, ap = g["homePoints"], g["awayPoints"]
        margin = hp - ap

        for team, opp, m in [(home, away, margin), (away, home, -margin)]:
            b = bucket(team)
            win = m > 0
            close = abs(m) <= CLOSE_GAME_MARGIN
            opp_rank = ranks.get(opp)
            opp_sp = sp_ratings.get(opp, 0) or 0
            if win:
                b["w"] += 1
                b["spw"] += opp_sp
                if opp_rank:
                    b["rw"] += 1
            else:
                b["l"] += 1
                if opp_rank:
                    b["rl"] += 1
                else:
                    b["bl"] += 1
                if close:
                    b["cl"] += 1

    return per_team


def brr_score(sp, rw, spw, bl, cl, l):
    return (COEFS["intercept"] + COEFS["sp"] * sp + COEFS["rw"] * rw
            + COEFS["spw"] * spw + COEFS["bl"] * bl + COEFS["cl"] * cl
            + COEFS["l"] * l)


def main():
    if not API_KEY:
        print("ERROR: CFBD_API_KEY not set. Add it as a repo secret.", file=sys.stderr)
        sys.exit(1)

    year = current_season_year()
    print(f"Updating BRR for season {year}...")

    ranks, week, source = fetch_latest_ranking(year)
    if ranks is None:
        print(f"No ranking found yet for {year} -- likely too early in the season. Skipping update.")
        return
    print(f"Latest ranking: {source} poll, week {week}, {len(ranks)} ranked teams")

    # On-demand projection: BRR on the latest results BEFORE the next
    # ranking exists (e.g. Selection Sunday morning). Only a push of
    # .github/triggers/brr whose first word is "projection" does this;
    # scheduled runs never project. Ranks stay the latest ranking's, so
    # diff reads as "how BRR would reorder last week's ranking". Saved
    # as its own snapshot for the next week; the real poll later gets
    # its own snapshot and does not overwrite it.
    projection = False
    if os.environ.get("GITHUB_EVENT_NAME") == "push":
        try:
            with open(".github/triggers/brr") as tf:
                projection = tf.read().split()[:1] == ["projection"]
        except FileNotFoundError:
            pass
    if projection:
        base_source, base_week = source, week
        source, week = "projection", week + 1
        print(f"PROJECTION: scoring current results against {base_source} week {base_week} ranks, "
              f"saved as week {week} projection")

    sp_ratings = fetch_sp_ratings(year)
    conferences = fetch_records(year)
    games = fetch_games(year)
    print(f"Pulled {len(games)} games, {len(sp_ratings)} SP+ ratings")

    features = compute_features(year, ranks, sp_ratings, games)

    rows = []
    for team, rank in ranks.items():
        f = features.get(team, dict(w=0, l=0, rw=0, rl=0, bl=0, cl=0, spw=0.0))
        sp = sp_ratings.get(team, 0) or 0
        score = brr_score(sp, f["rw"], f["spw"], f["bl"], f["cl"], f["l"])
        rows.append({
            "year": year, "rank": rank, "team": team,
            "conf": conferences.get(team, "Unknown"),
            "sp": round(sp, 1), "rw": f["rw"], "spw": round(f["spw"], 1),
            "bl": f["bl"], "cl": f["cl"], "l": f["l"], "w": f["w"],
            "score": round(score, 2), "rankSource": source,
        })

    rows.sort(key=lambda r: -r["score"])
    for i, r in enumerate(rows, start=1):
        r["brrRank"] = i
        r["diff"] = r["brrRank"] - r["rank"]

    # Stale-poll guard. CFBD can lag the real AP release by hours, so a
    # Sunday run may still see last week's poll. If the newest poll's week
    # is one we already snapshotted, but ranked teams have played games
    # since that snapshot, the poll predates this weekend's results:
    # writing it would pair old ranks with new records (e.g. a team that
    # just lost still sitting at #2) and overwrite the good snapshot.
    # Skip the write and let the next scheduled run pick up the new poll.
    try:
        with open(HISTORY_FILE) as f:
            prior = {(h["year"], h["week"], h.get("rankSource")): h
                     for h in json.load(f)}.get((year, week, source))
    except FileNotFoundError:
        prior = None
    if prior and not projection:
        prior_gp = {r["team"]: r["w"] + r["l"] for r in prior["rows"]}
        advanced = [r["team"] for r in rows
                    if r["team"] in prior_gp and r["w"] + r["l"] > prior_gp[r["team"]]]
        if advanced:
            print(f"STALE POLL: latest {source} poll is still week {week}, but "
                  f"{len(advanced)} ranked teams have played since it was captured "
                  f"({', '.join(advanced[:5])}...). New poll not in CFBD yet; "
                  f"leaving existing data untouched.")
            return

    try:
        with open(DATA_FILE) as f:
            existing_data = json.load(f)
        existing = existing_data.get("rows", []) if isinstance(existing_data, dict) else existing_data
    except FileNotFoundError:
        existing = []

    existing = [r for r in existing if r["year"] != year]
    existing.extend(rows)

    now_iso = datetime.now(timezone.utc).isoformat()

    # Wrapped in an object with a generation timestamp -- not a bare array
    # -- so the front end can show an accurate "data last refreshed at"
    # time instead of just describing the schedule in prose.
    with open(DATA_FILE, "w") as f:
        json.dump({
            "generatedAt": now_iso,
            "rows": existing,
        }, f, separators=(",", ":"))

    # Weekly snapshot history -- unlike brr_data.json (which only ever shows
    # the current/latest state for a season), this accumulates one entry per
    # (year, week) so the front end can offer a week filter and let the user
    # look back at exactly what the rankings looked like at any prior point
    # in the season. Mirrors the same pattern already used for DFI-CFB's
    # ratings_history.json. Re-running within the same week overwrites only
    # that week's entry, not any other week's.
    try:
        with open(HISTORY_FILE) as f:
            existing_history = json.load(f)
    except FileNotFoundError:
        existing_history = []

    # Keyed by source too: the AP (Sunday) and committee (Tuesday) versions
    # of the same week are separate snapshots, so Tuesday doesn't erase
    # Sunday's pre-committee BRR.
    history_by_key = {(h["year"], h["week"], h.get("rankSource")): h for h in existing_history}
    history_by_key[(year, week, source)] = {
        "year": year,
        "week": week,
        "rankSource": source,
        "capturedAt": now_iso,
        "rows": rows,
    }
    all_history = list(history_by_key.values())
    SOURCE_ORDER = {"AP": 0, "projection": 1, "committee": 2}
    all_history.sort(key=lambda h: (h["year"], h["week"], SOURCE_ORDER.get(h.get("rankSource"), 0)))

    with open(HISTORY_FILE, "w") as f:
        json.dump(all_history, f, separators=(",", ":"))

    print(f"Wrote {len(rows)} rows for {year} (week {week}). Total rows in file: {len(existing)}")
    print(f"Wrote weekly snapshot for {year} week {week} ({source}). Total snapshots in history: {len(all_history)}")


if __name__ == "__main__":
    main()

