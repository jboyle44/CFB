"""Fetch current-season CBB data for live picks: box scores to date, upcoming
schedule, CBBD lines, and the-odds-api current spreads. ~4 CBBD calls + 1 odds credit."""
import datetime as dt, json, os, urllib.parse, urllib.request
OUT = "cbb/live"; os.makedirs(OUT, exist_ok=True)
SEASON = int(os.environ.get("SEASON", "2027"))
today = dt.date.today()
ahead = today + dt.timedelta(days=int(os.environ.get("DAYS_AHEAD", "14")))
start = dt.date(SEASON - 1, 11, 1)

def get(url, headers=None):
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.loads(r.read()), dict(r.headers)

def cbbd(path, **p):
    data, _ = get(f"https://api.collegebasketballdata.com{path}?{urllib.parse.urlencode(p)}",
                  {"Authorization": f"Bearer {os.environ['CFBD_API_KEY']}", "Accept": "application/json"})
    print(path, p, len(data)); return data

def team_box_chunked():
    """The API caps each response at 3000 rows (~1500 games), so pull box scores a week at a time."""
    rows, seen, s, end = [], set(), start, today + dt.timedelta(days=1)
    while True:   # windows overlap by one day (dedup below) in case endDateRange is exclusive
        e = min(s + dt.timedelta(days=7), end)
        chunk = cbbd("/games/teams", season=SEASON, startDateRange=s.isoformat(), endDateRange=e.isoformat())
        if len(chunk) >= 3000:
            raise SystemExit(f"team_box chunk {s}..{e} hit the 3000-row cap; shrink the window")
        for r in chunk:
            k = (r["gameId"], r["teamId"])
            if k not in seen:
                seen.add(k); rows.append(r)
        if e >= end:
            break
        s = e
    print("team_box total", len(rows)); return rows

out = {
    "fetched_at": dt.datetime.utcnow().isoformat() + "Z",
    "team_box": team_box_chunked(),
    "schedule": cbbd("/games", season=SEASON, startDateRange=today.isoformat(), endDateRange=ahead.isoformat()),
    "lines": cbbd("/lines", season=SEASON, startDateRange=today.isoformat(), endDateRange=ahead.isoformat()),
}
try:
    odds, hdr = get("https://api.the-odds-api.com/v4/sports/basketball_ncaab/odds?" + urllib.parse.urlencode(
        {"apiKey": os.environ["ODDS_API_KEY"], "regions": "us", "markets": "spreads", "oddsFormat": "american"}))
    out["odds"] = odds
    out["odds_remaining"] = hdr.get("x-requests-remaining") or hdr.get("X-Requests-Remaining")
    print("odds events", len(odds), "remaining", out["odds_remaining"])
except Exception as e:
    out["odds"], out["odds_error"] = [], str(e); print("odds error", e)
json.dump(out, open(f"{OUT}/live_raw.json", "w"))
