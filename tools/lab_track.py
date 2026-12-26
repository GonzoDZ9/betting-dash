"""Model Lab tracker: log every pick the Lab shows under the saved setup, grade it, and write the dashboard's feed.

    python tools/lab_track.py            (run by .github/workflows/lab-track.yml)

1. The newest file in lab/setups/ (saved from the Lab's "Save this setup" button) becomes lab/lab_config.json.
2. The dashboard page itself is opened in a headless browser, so the picks are exactly what the Lab shows:
   same weights, same minimum edges, same live lines. Nothing about the models is re-implemented here.
3. A pick is tracked as it stood at the last check before its game started ("at close"). Until then it follows
   the Lab (a pick that stops being a bet before the start is dropped). After the start it never changes.
   Where a sport publishes opening lines (CFB), the same models are also judged against the opening line
   ("at open"): that pick is logged the first time it is seen and never changes.
4. Finished games are graded from ESPN's public scoreboard and box scores; table tennis from this repo's own
   results. One unit risked per pick, at the price shown (-110 for spreads, totals and table tennis bars).
5. lab/picks.json is the full log; lab/track.json is the summary the dashboard reads.
"""
from __future__ import annotations

import difflib
import glob
import json
import os
import re
import sys
import threading
import time
import unicodedata
import urllib.request
from datetime import datetime, timedelta, timezone
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LAB = os.path.join(ROOT, "lab")
LOG, FEED, CFG = os.path.join(LAB, "picks.json"), os.path.join(LAB, "track.json"), os.path.join(LAB, "lab_config.json")
ET = ZoneInfo("America/New_York")
ESPN = "https://site.api.espn.com/apis/site/v2/sports/"
LEAGUE = {"cfb": ("football/college-football", "&groups=80&limit=300"), "nfl": ("football/nfl", ""),
          "cbb": ("basketball/mens-college-basketball", "&groups=50&limit=400"), "nhl": ("hockey/nhl", ""),
          "nflp": ("football/nfl", ""), "nhlp": ("hockey/nhl", "")}
SPORT_NAME = {"cfb": "CFB", "cbb": "CBB", "nfl": "NFL", "nhl": "NHL", "tt": "Table Tennis", "nhlp": "NHL props", "nflp": "NFL props"}
# the Lab's abbreviations that ESPN writes differently
ABBR = {"nhl": {"TBL": "TB", "NJD": "NJ", "SJS": "SJ", "LAK": "LA", "VEG": "VGK", "UTA": "UTAH", "WSH": "WSH", "MTL": "MTL", "NSH": "NSH"},
        "nfl": {"LA": "LAR", "WAS": "WSH", "JAC": "JAX", "GNB": "GB", "KAN": "KC", "NWE": "NE", "NOR": "NO", "SFO": "SF", "TAM": "TB", "LVR": "LV", "SD": "LAC", "OAK": "LV", "STL": "LAR"}}
GRADE_AFTER_H = {"cfb": 3.5, "nfl": 3.5, "cbb": 2.5, "nhl": 3, "nflp": 3.5, "nhlp": 3, "tt": 1}
GIVE_UP_DAYS = 10
TRACK_START_MS = 1797426780000      # 2026-12-16 13:13 UTC, the first run: games that kicked off before it can be logged after the fact
PROP_STAT = {"shots": ("nhl", "S"), "points": ("nhl", "PTS"), "goals": ("nhl", "G"), "saves": ("nhl", "SV"), "PP points": ("nhl", None),
             "receptions": ("receiving", "REC"), "rec yds": ("receiving", "YDS"), "rush att": ("rushing", "CAR"), "rush yds": ("rushing", "YDS")}


def log(*a):
    print(*a, flush=True)


def norm(s) -> str:
    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode().lower()
    s = s.replace("&", " and ").replace("'", "")
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def get_json(url, tries=3):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (betting-dash lab tracker)"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:                       # noqa: BLE001
            if i == tries - 1:
                log("  fetch failed:", url.split("?")[0].rsplit("/", 2)[-2:], type(e).__name__)
                return None
            time.sleep(2 + 2 * i)


# ------------------------------------------------------------------ setup
def read_setup(path):
    """A saved setup: plain JSON, or the packed form the Lab's Save button sends ("LAB1." + gzip + URL-safe base64)."""
    txt = open(path, encoding="utf-8").read().strip()
    if txt.startswith("LAB1."):
        import base64
        import gzip
        raw = txt[5:].strip()
        txt = gzip.decompress(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))).decode("utf-8")
    return json.loads(txt)


def take_newest_setup():
    files = sorted(f for f in glob.glob(os.path.join(LAB, "setups", "*")) if f.endswith((".json", ".lab")))
    if not files:
        return
    try:
        new = read_setup(files[-1])
        assert isinstance(new.get("sports"), dict) and new.get("saved_at")
    except Exception as e:                           # noqa: BLE001
        log("newest setup file is not usable (%s): %s" % (os.path.basename(files[-1]), e))
        return
    old = json.load(open(CFG, encoding="utf-8")) if os.path.exists(CFG) else {}
    if str(new["saved_at"]) > str(old.get("saved_at", "")):
        json.dump(new, open(CFG, "w", encoding="utf-8"), separators=(",", ":"))
        log("saved setup is now", new["saved_at"])
    for f in files[:-5]:                             # keep the last few as a history
        os.remove(f)


# ------------------------------------------------------------------ the page
def read_page():
    from playwright.sync_api import sync_playwright
    handler = partial(SimpleHTTPRequestHandler, directory=ROOT)
    handler.log_message = lambda *a, **k: None
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        with sync_playwright() as p:
            b = p.chromium.launch(args=["--no-sandbox"], executable_path=os.environ.get("LAB_CHROME") or None)
            pg = b.new_page(viewport={"width": 1280, "height": 900})
            errs = []
            pg.on("pageerror", lambda e: errs.append(str(e)[:200]))
            pg.goto("http://127.0.0.1:%d/index.html" % srv.server_address[1])
            pg.wait_for_function("window.bmLab && window.bmLab.liveAt() > 0", timeout=120000)
            out = pg.evaluate("[window.bmLab.track(), window.bmLab.track('open')]")
            b.close()
            if errs:
                log("page errors:", errs[:3])
            return out
    finally:
        srv.shutdown()


# ------------------------------------------------------------------ picks
def parse_pick(key, mt, pick, price):
    """-> dict(kind, side/team/player, line, price) from the Lab's own wording."""
    if key in ("nhlp", "nflp"):
        m = re.match(r"^(.*) (Over|Under) ([\d.]+) (.*?)(?: \(([+-]\d+)\))?$", pick)
        if not m:
            return None
        tm = re.search(r"\(([A-Z]{2,4}) vs ([A-Z]{2,4})\)$", mt)
        return dict(kind="prop", player=m[1], side=m[2].lower(), line=float(m[3]), stat=m[4],
                    price=int(m[5]) if m[5] else (int(price) if price else -110), team=tm[1] if tm else "", opp=tm[2] if tm else "")
    m = re.match(r"^(Over|Under) ([\d.]+)(?: \(([+-]\d+)\))?$", pick)
    if m:
        return dict(kind="total", side=m[1].lower(), line=float(m[2]), price=int(m[3]) if m[3] else -110)
    m = re.match(r"^(.*) ML ([+-]\d+)$", pick)
    if m:
        return dict(kind="ml", team=m[1], price=int(m[2]))
    m = re.match(r"^(.*) ([+-][\d.]+)(?: \(([+-]\d+)\))?$", pick)
    if m:
        return dict(kind="spread", team=m[1], line=float(m[2]), price=int(m[3]) if m[3] else -110)
    return None


def teams_of(mt):
    m = re.match(r"^(.*?) (?:@|vs) (.*)$", mt)
    return (m[1], m[2]) if m else ("", "")


def collect(page, now_ms, log_picks, first_run=False):
    """Fold the page's current picks into the log. Returns how many were added, changed or dropped."""
    seen, added, changed = set(), 0, 0
    var = "open" if page.get("variant") == "open" else "close"
    backfill_from = now_ms - 8 * 86400e3
    for sp in page["sports"]:
        key = sp["key"]
        for row in sp["rows"]:
            t = row.get("t")
            if not isinstance(t, (int, float)):
                continue
            started = t <= now_ms
            # CFB rows carry the game date only, and the Lab keeps showing a game for a few days after it is played.
            # On the very first run those recent games are taken as shown, marked as added after the fact.
            late = key == "cfb" and started and backfill_from <= t < TRACK_START_MS
            if started and not late:
                continue
            for k, c in enumerate(row["picks"]):
                if not c:
                    continue
                d = parse_pick(key, c["mt"], c["pick"], c.get("price"))
                if not d:
                    log("  could not read pick:", key, c["pick"])
                    continue
                day = datetime.fromtimestamp(t / 1000, timezone.utc).astimezone(ET).strftime("%Y-%m-%d")
                who = d.get("player") or ""
                pid = "|".join([key, str(k), day, c["mt"], d["kind"], who, d.get("stat", "")] + (["open"] if var == "open" else []))
                seen.add(pid)
                rec = dict(id=pid, v=var, sport=key, k=k, model=sp["models"][k]["label"], mode=sp["models"][k]["mode"],
                           t=int(t), day=day, game=c["mt"], pick=c["pick"], **{x: d[x] for x in d},
                           setup=page.get("setup"), seen=page["at"], result=None, profit=None)
                if late:
                    rec["late"] = rec["frozen"] = True
                if var == "open":
                    rec["frozen"] = True            # judged against the opening line once, when first seen
                old = log_picks.get(pid)
                if old is None:
                    rec["first"] = page["at"]
                    log_picks[pid] = rec
                    added += 1
                elif old.get("result") is None and not old.get("frozen"):
                    rec["first"] = old.get("first", page["at"])
                    if old.get("pick") != rec["pick"]:
                        changed += 1
                    log_picks[pid] = rec
    dropped = 0
    for pid, r in list(log_picks.items()):
        if r.get("result") is not None or r.get("frozen") or r.get("late") or r.get("v", "close") != var:
            continue
        if r["t"] <= now_ms:
            r["frozen"] = True                      # the game has started: this is the tracked pick
        elif pid not in seen and page["live"].get(live_key(r["sport"])):
            del log_picks[pid]                      # no longer a bet before the start
            dropped += 1
    return added, changed, dropped


def live_key(sport):
    return {"nhlp": "nhl", "nflp": "nfl"}.get(sport, sport)


# ------------------------------------------------------------------ grading
def profit_of(result, price):
    if result == "W":
        return round(price / 100.0 if price > 0 else 100.0 / abs(price), 4)
    return -1.0 if result == "L" else 0.0


class Scores:
    def __init__(self):
        self.boards, self.boxes = {}, {}

    def board(self, sport, ymd):
        path, extra = LEAGUE[sport]
        k = (path, ymd)
        if k not in self.boards:
            j = get_json(ESPN + path + "/scoreboard?dates=" + ymd + extra)
            evs = []
            for e in (j or {}).get("events", []):
                comp = (e.get("competitions") or [{}])[0]
                side = {c.get("homeAway"): c for c in comp.get("competitors", [])}
                if "home" not in side or "away" not in side:
                    continue
                def tm(c):
                    t = c.get("team", {})
                    return dict(abbr=str(t.get("abbreviation", "")).upper(), names=[norm(t.get(x)) for x in ("location", "shortDisplayName", "displayName", "name", "abbreviation") if t.get(x)],
                                score=float(c.get("score") or 0))
                st = (e.get("status") or {}).get("type") or {}
                evs.append(dict(id=e.get("id"), date=e.get("date"), final=bool(st.get("completed")), state=st.get("state"),
                                home=tm(side["home"]), away=tm(side["away"])))
            self.boards[k] = evs
        return self.boards[k]

    def find(self, sport, t_ms, away, home):
        """The ESPN event for a Lab game, looking on the game's Eastern date and the days beside it."""
        base = datetime.fromtimestamp(t_ms / 1000, timezone.utc).astimezone(ET)
        lg = live_key(sport)
        best, best_s = None, 0.0
        for off in (0, -1, 1):
            for ev in self.board(sport, (base + timedelta(days=off)).strftime("%Y%m%d")):
                for flip in (False, True):
                    a, h = (ev["home"], ev["away"]) if flip else (ev["away"], ev["home"])
                    s = min(team_sim(lg, away, a), team_sim(lg, home, h))
                    if s > best_s:
                        best, best_s = dict(ev, flip=flip), s
            if best_s >= 0.99:
                break
        return (best, best_s) if best_s >= 0.82 else (None, best_s)

    def box(self, sport, event_id):
        k = (LEAGUE[sport][0], event_id)
        if k not in self.boxes:
            j = get_json(ESPN + LEAGUE[sport][0] + "/summary?event=" + str(event_id)) or {}
            players = {}
            for team in (j.get("boxscore") or {}).get("players", []):
                for grp in team.get("statistics", []):
                    labels = grp.get("labels") or grp.get("names") or []
                    for a in grp.get("athletes", []):
                        nm = norm((a.get("athlete") or {}).get("displayName"))
                        if not nm:
                            continue
                        vals = dict(zip(labels, a.get("stats") or []))
                        players.setdefault(nm, {})[str(grp.get("name", "")).lower()] = vals
            self.boxes[k] = players
        return self.boxes[k]


def team_sim(lg, lab_name, espn_team):
    if lg in ("nhl", "nfl"):
        want = ABBR.get(lg, {}).get(lab_name.upper(), lab_name.upper())
        return 1.0 if want == espn_team["abbr"] or lab_name.upper() == espn_team["abbr"] else 0.0
    n = norm(lab_name)
    best = 0.0
    for cand in espn_team["names"]:
        if n == cand:
            return 1.0
        best = max(best, difflib.SequenceMatcher(None, n, cand).ratio())
    return best


def num(v):
    try:
        return float(str(v).split("/")[0])
    except (TypeError, ValueError):
        return None


def grade_game(r, ev):
    away, home = (ev["home"], ev["away"]) if ev["flip"] else (ev["away"], ev["home"])
    lab_away, lab_home = teams_of(r["game"])
    if r["kind"] == "total":
        tot = away["score"] + home["score"]
        res = "P" if tot == r["line"] else ("W" if (tot > r["line"]) == (r["side"] == "over") else "L")
        return res, "%g-%g" % (away["score"], home["score"])
    mine, other = (home, away) if r["team"] == lab_home else (away, home)
    if r["team"] not in (lab_home, lab_away):
        return None, ""
    diff = mine["score"] - other["score"] + (r["line"] if r["kind"] == "spread" else 0)
    return ("P" if diff == 0 else "W" if diff > 0 else "L"), "%g-%g" % (away["score"], home["score"])


def grade_prop(r, players):
    grp, label = PROP_STAT.get(r["stat"], (None, None))
    if label is None:
        return "X", "no box-score source for " + r["stat"]
    who = players.get(norm(r["player"]))
    if who is None:                                   # initials, suffixes: closest name in this game
        m = difflib.get_close_matches(norm(r["player"]), list(players), n=1, cutoff=0.88)
        who = players.get(m[0]) if m else None
    if who is None:
        return "V", "did not play"                    # void, as a book would
    if grp == "nhl":
        rows = [v for g, v in who.items()]
        if label == "PTS":
            vals = [(num(v.get("G")), num(v.get("A"))) for v in rows if "G" in v and "A" in v]
            val = vals[0][0] + vals[0][1] if vals and None not in vals[0] else None
        else:
            vals = [num(v.get(label)) for v in rows if label in v]
            val = vals[0] if vals else None
    else:
        v = who.get(grp)
        val = num(v.get(label)) if v else 0.0         # played but no catch / carry
    if val is None:
        return None, ""
    res = "P" if val == r["line"] else ("W" if (val > r["line"]) == (r["side"] == "over") else "L")
    return res, "%g %s" % (val, r["stat"])


def grade(log_picks, now_ms):
    sc, n = Scores(), 0
    tt = {}
    try:
        for m in (json.load(open(os.path.join(ROOT, "tt_dash.json"), encoding="utf-8")).get("track") or {}).get("recent", []):
            tt[(int(m["ts"]), norm(m["a"]), norm(m["b"]))] = m.get("tot")
    except Exception as e:                           # noqa: BLE001
        log("  table tennis results not readable:", e)
    for r in log_picks.values():
        if r.get("result") is not None or r["t"] > now_ms - GRADE_AFTER_H[r["sport"]] * 3600e3:
            continue
        age_days = (now_ms - r["t"]) / 86400e3
        res, note = None, ""
        if r["sport"] == "tt":
            a, b = teams_of(r["game"])
            tot = tt.get((r["t"] // 1000, norm(a), norm(b)))
            if tot is None:
                tot = tt.get((r["t"] // 1000, norm(b), norm(a)))
            if tot is not None:
                res = "P" if tot == r["line"] else ("W" if (tot > r["line"]) == (r["side"] == "over") else "L")
                note = "%g points" % tot
        else:
            if r["kind"] == "prop":
                away, home = r["opp"], r["team"]
            else:
                away, home = teams_of(r["game"])
            ev, sim = sc.find(r["sport"], r["t"], away, home)
            if ev is None and r["kind"] == "prop":
                ev, sim = sc.find(r["sport"], r["t"], home, away)
            if ev is None:
                note = "game not found on the scoreboard"
            elif ev["final"]:
                if r["kind"] == "prop":
                    res, note = grade_prop(r, sc.box(r["sport"], ev["id"]))
                else:
                    res, note = grade_game(r, ev)
        if res is None and age_days > (3 if r["sport"] == "tt" else GIVE_UP_DAYS):
            res, note = "X", note or "no result found"
        if res is None:
            if note:
                r["note"] = note
            continue
        r["result"], r["note"], r["graded"] = res, note, datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        r["profit"] = profit_of(res, r["price"]) if res in ("W", "L", "P") else 0.0
        n += 1
    return n


# ------------------------------------------------------------------ feed
def archive(store, now_ms, keep_days=21):
    """Fold picks graded long ago into per-day totals so the log stays small (table tennis adds hundreds a day)."""
    agg = store.setdefault("agg", {})
    for pid, r in list(store["picks"].items()):
        if r.get("result") is None or r["t"] > now_ms - keep_days * 86400e3:
            continue
        a = agg.setdefault("%s|%d|%s" % (r["sport"], r["k"], r.get("v", "close")), dict(model=r["model"], void=0, days={}))
        if r["result"] in ("W", "L", "P"):
            d = a["days"].setdefault(r["day"], [0, 0, 0, 0.0])
            d[{"W": 0, "L": 1, "P": 2}[r["result"]]] += 1
            d[3] = round(d[3] + r["profit"], 4)
        else:
            a["void"] += 1
        del store["picks"][pid]


def feed(store, page):
    log_picks = store["picks"]
    picks = sorted(log_picks.values(), key=lambda r: (r["t"], r["id"]))
    models = {}
    for key, a in store.get("agg", {}).items():
        sport, k, v = (key.split("|") + ["close"])[:3]
        m = models.setdefault((sport, int(k), v), dict(sport=sport, name=SPORT_NAME[sport], k=int(k), v=v, model=a["model"],
                                                    w=0, l=0, p=0, units=0.0, risked=0, pending=0, void=a.get("void", 0), days={}))
        for day, (w, l, p, u) in a["days"].items():
            m["w"] += w; m["l"] += l; m["p"] += p; m["risked"] += w + l       # noqa: E702
            m["units"] = round(m["units"] + u, 4)
            m["days"][day] = [w, l, p, u]
    for r in picks:
        m = models.setdefault((r["sport"], r["k"], r.get("v", "close")), dict(sport=r["sport"], name=SPORT_NAME[r["sport"]], k=r["k"], v=r.get("v", "close"), model=r["model"],
                                                         w=0, l=0, p=0, units=0.0, risked=0, pending=0, void=0, days={}))
        m["model"] = r["model"]
        if r.get("result") in ("W", "L", "P"):
            m[r["result"].lower()] += 1
            m["units"] = round(m["units"] + r["profit"], 4)
            m["risked"] += 0 if r["result"] == "P" else 1
            d = m["days"].setdefault(r["day"], [0, 0, 0, 0.0])
            d[{"W": 0, "L": 1, "P": 2}[r["result"]]] += 1
            d[3] = round(d[3] + r["profit"], 4)
        elif r.get("result") in ("X", "V"):
            m["void"] += 1
        else:
            m["pending"] += 1
    out_models = []
    for m in models.values():
        m["days"] = [[d] + v for d, v in sorted(m["days"].items())]
        out_models.append(m)
    out_models.sort(key=lambda m: (list(SPORT_NAME).index(m["sport"]), m["k"], m["v"] != "open"))
    keep = lambda r: dict(sport=r["sport"], k=r["k"], v=r.get("v", "close"), model=r["model"], t=r["t"], day=r["day"], game=r["game"], pick=r["pick"],  # noqa: E731
                          price=r["price"], result=r.get("result"), profit=r.get("profit"), note=r.get("note", ""), late=bool(r.get("late")))
    recent, pending = [], []
    for r in picks:
        (pending if r.get("result") is None else recent).append(keep(r))
    # table tennis makes hundreds of picks a day: the feed lists the latest of each sport, the counts cover all
    def trim(rows, n):
        by = {}
        for r in rows:
            by.setdefault(r["sport"], []).append(r)
        return [r for rs in by.values() for r in rs[-n:]]
    return dict(generated_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), setup=page.get("setup") if page else None,
                since=min((r.get("first") or r.get("seen") or "") for r in picks)[:10] if picks else None,
                unit_note="1 unit risked per pick at the price shown (-110 for spreads, totals and table tennis bars).",
                has_open=sorted({m["sport"] for m in out_models if m["v"] == "open"}),
                models=out_models, graded=trim(recent, 80), pending=trim(sorted(pending, key=lambda r: r["t"]), 100))


def write_days(store):
    """lab/days/<day>.json: every at-close Lab pick of that Eastern day with its result, for the dashboard's "My picks".

    The feed (track.json) only lists the newest picks of each sport, and the log drops picks after three weeks, so a
    pick someone tracked with the + button needs a place where its result stays. One small file per day; a day's file
    is rewritten only while its picks are still in the log, and is left alone afterwards.
    Entry key: "<lab sport>|<model number>|<matchup or player>", the same parts the page builds its key from.
    """
    days = {}
    for r in store["picks"].values():
        if r.get("v", "close") != "close":
            continue
        days.setdefault(r["day"], {})["%s|%d|%s" % (r["sport"], r["k"], r["game"])] = dict(
            r=r.get("result"), u=r.get("profit"), p=r["pick"], pr=r.get("price"), n=r.get("note", ""), t=r["t"], m=r["model"])
    out_dir, n = os.path.join(LAB, "days"), 0
    os.makedirs(out_dir, exist_ok=True)
    for day, picks in days.items():
        path = os.path.join(out_dir, day + ".json")
        body = json.dumps(dict(day=day, picks=dict(sorted(picks.items()))), separators=(",", ":"), ensure_ascii=False)
        old = open(path, encoding="utf-8").read() if os.path.exists(path) else None
        if old is not None:
            # keep results already written for picks that have since left the log
            try:
                kept = json.loads(old).get("picks", {})
                merged = dict(kept); merged.update(picks)
                body = json.dumps(dict(day=day, picks=dict(sorted(merged.items()))), separators=(",", ":"), ensure_ascii=False)
            except ValueError:
                pass
        if body != old:
            with open(path, "w", encoding="utf-8") as f:
                f.write(body)
            n += 1
    return n


def main():
    os.makedirs(LAB, exist_ok=True)
    take_newest_setup()
    store = json.load(open(LOG, encoding="utf-8")) if os.path.exists(LOG) else {"v": 1, "picks": {}}
    now_ms = time.time() * 1000
    page = None
    try:
        pages = read_page()
        page = pages[0]
        for pg in pages:
            if not pg:
                continue
            pg.setdefault("live", page.get("live", {}))
            pg.setdefault("setup", page.get("setup"))
            a, c, d = collect(pg, now_ms, store["picks"])
            log("picks (%s): %d added, %d changed, %d dropped; %d in the log" % (pg.get("variant", "close"), a, c, d, len(store["picks"])))
    except Exception as e:                           # noqa: BLE001
        log("could not read the page this run (%s: %s); grading only" % (type(e).__name__, str(e)[:200]))
    if "--no-grade" not in sys.argv:
        log("graded this run:", grade(store["picks"], now_ms))
    store["updated"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    log("day files written:", write_days(store))      # before archiving, so no result is lost
    archive(store, now_ms)
    json.dump(store, open(LOG, "w", encoding="utf-8"), separators=(",", ":"))
    json.dump(feed(store, page), open(FEED, "w", encoding="utf-8"), separators=(",", ":"))
    log("wrote", os.path.relpath(FEED, ROOT), os.path.getsize(FEED), "bytes")


if __name__ == "__main__":
    main()
