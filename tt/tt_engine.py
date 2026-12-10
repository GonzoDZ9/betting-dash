"""Table tennis totals feed for the Betting Models site.

Two modes:
  python tt/tt_engine.py           full pull, once a day (about 2,000 page reads)
  python tt/tt_engine.py --grade   results only, every few minutes: reads just the
                                   pages of recommended matches that should have
                                   finished, and settles them (a handful of reads)

Once a day the full pull reads the free public player and matchup pages on
tabletennistotals.com and writes tt_dash.json at the repo root:
for every upcoming match, the total points of each player's last 20 matches
and of every head-to-head meeting, so the page can work out over/under rates
at any bar from 62.5 to 80.5. It also recommends matches (the two players combined
on one side of a bar in more than 70% of their last 20 matches each, or at least
70% of 10 or more head-to-head meetings on one side) and tracks how those
recommendations finish (tt/track.json).

Standard library only. No API key needed.
"""
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import zlib

SITE = "https://tabletennistotals.com"
BARS = [62.5 + i for i in range(19)]      # 62.5 ... 80.5
REC_PCT = 0.70                            # the two players combined must be above this share on one side
REC_MIN_MATCHES = 15                      # each player needs at least this many recent matches for that test
H2H_PCT = 0.70                            # or: their head-to-head meetings at or above this share on one side
H2H_MIN_MATCHES = 10                      # ... with at least this many meetings
SKIP_LEAGUES = ("Setka Cup Women",)
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
CACHE = os.path.join(HERE, "players.json")
OUTFILE = os.path.join(ROOT, "tt_dash.json")
TRACK = os.path.join(HERE, "track.json")
RULE_V = 3                                # 3 = head-to-head required (Dec 3 2026); bump when the rule changes
GRADED_DIR = os.path.join(HERE, "graded")   # one line per graded match with its pre-match numbers, for the review
SPLIT_SEED = os.path.join(HERE, "split_seed.json")   # graded picks by league and side up to the day the split was added
UA = "betting-dash-tt/1.0 (+https://github.com/GonzoDZ9/betting-dash; personal stats page: one daily pull plus light result checks)"
PAUSE = 0.3            # seconds between requests
ACTIVE_DAYS = 10       # players who played this recently are re-read every day
SLATE_HOURS = 40       # how far ahead to list matches
MAX_RUN_SEC = 50 * 60  # stop reading new pages after this long

T0 = time.time()
STATS = {"requests": 0, "errors": 0, "not_found": 0}
_fail_streak = 0


class Blocked(Exception):
    pass


LAST_ERR = {}


def fetch(path, timeout=30, tries=3):
    """GET a site path. Returns text, or None for 404 / repeated failure (reason kept in LAST_ERR)."""
    global _fail_streak
    url = SITE + path
    LAST_ERR.pop(path, None)
    for attempt in range(tries):
        STATS["requests"] += 1
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
                if raw[:2] == b"\x1f\x8b":          # gzip body
                    import gzip
                    raw = gzip.decompress(raw)
                body = raw.decode("utf-8", "replace")
            _fail_streak = 0
            time.sleep(PAUSE)
            return body
        except urllib.error.HTTPError as e:
            if e.code == 404:
                STATS["not_found"] += 1
                _fail_streak = 0
                time.sleep(PAUSE)
                return None
            STATS["errors"] += 1
            _fail_streak += 1
            LAST_ERR[path] = "HTTP %d" % e.code
            if e.code in (401, 403) and _fail_streak >= 6:
                raise Blocked("site refused %d requests in a row (HTTP %d)" % (_fail_streak, e.code))
            time.sleep(4 * (attempt + 1) if e.code in (429, 500, 502, 503, 504) else 1)
        except Exception as e:
            STATS["errors"] += 1
            _fail_streak += 1
            LAST_ERR[path] = type(e).__name__ + (": " + str(e)[:120] if str(e) else "")
            time.sleep(2 * (attempt + 1))
        if _fail_streak >= 25:
            raise Blocked("25 failed requests in a row")
    return None


def decode(text):
    """Decode the site's page-data format (a flat array of cross-referenced values)."""
    arr = json.loads(text)
    memo = {}

    def val(i):
        if not isinstance(i, int) or i < 0:
            return None
        if i in memo:
            return memo[i]
        v = arr[i]
        if isinstance(v, list):
            if v and isinstance(v[0], str):   # typed value (date, error...) - not needed
                memo[i] = None
                return None
            out = []
            memo[i] = out
            out.extend(val(x) for x in v)
            return out
        if isinstance(v, dict):
            out = {}
            memo[i] = out
            for k, ref in v.items():
                out[arr[int(k[1:])]] = val(ref)
            return out
        memo[i] = v
        return v

    return val(0)


def get_player(slug):
    text = fetch("/player/%s.data" % slug)
    if not text:
        return None
    try:
        d = (decode(text).get("routes/player") or {}).get("data") or {}
    except Exception:
        STATS["errors"] += 1
        return None
    if not d.get("player"):
        return None
    return d


def get_matchup(slug):
    text = fetch("/match/%s.data" % slug)
    if not text:
        return None
    try:
        d = (decode(text).get("routes/match") or {}).get("data") or {}
    except Exception:
        STATS["errors"] += 1
        return None
    return d if d.get("h2hStats") else None


def match_total(m):
    return sum((s.get("player") or 0) + (s.get("opponent") or 0) for s in (m.get("sets") or []))


def completed(m):
    """A finished best-of-five: someone won three sets."""
    sets = m.get("sets") or []
    w = sum(1 for s in sets if (s.get("player") or 0) > (s.get("opponent") or 0))
    return max(w, len(sets) - w) == 3


def recent_totals(matches):
    ms = sorted([m for m in matches if m.get("sets")], key=lambda m: -(m.get("timestamp") or 0))[:20]
    return [match_total(m) for m in ms]


def h2h_totals(d):
    hist = sorted((d.get("h2hStats") or {}).get("detailedHistory") or [], key=lambda x: -(x.get("timestamp") or 0))
    return [int(h["totalPoints"]) for h in hist if isinstance(h.get("totalPoints"), (int, float))]


def signals(ta, tb, h=()):
    """Per bar, what each test says: {bar: (form side or None, head-to-head side or None)}.
      form: the two players combined (last 20 each, pooled, 15+ apiece) above 70% on one side
      head-to-head: 10+ meetings and at least 70% of them on one side"""
    out = {}
    form_ok = len(ta) >= REC_MIN_MATCHES and len(tb) >= REC_MIN_MATCHES
    h2h_ok = len(h) >= H2H_MIN_MATCHES
    for bar in BARS:
        form = meet = None
        if form_ok:
            over = (sum(1 for t in ta if t > bar) + sum(1 for t in tb if t > bar)) / float(len(ta) + len(tb))
            form = "O" if over > REC_PCT else "U" if (1 - over) > REC_PCT else None
        if h2h_ok:
            over = sum(1 for t in h if t > bar) / float(len(h))
            meet = "O" if over >= H2H_PCT else "U" if (1 - over) >= H2H_PCT else None
        if form or meet:
            out["%.1f" % bar] = (form, meet)
    return out


def classify(ta, tb, h=()):
    """Returns (recs, tags, shadow).
    recs:   {bar: side} recommended. Since Dec 3 2026 the head-to-head test must pass; the players'
            form no longer makes a pick on its own, it can only cancel one by pointing the other way.
    tags:   {bar: 'H' | 'B'} for each recommended bar: head-to-head alone, or both tests agreeing.
    shadow: {bar: side} where only the form test passed. Not recommended; graded for comparison."""
    recs, tags, shadow = {}, {}, {}
    for bar, (form, meet) in signals(ta, tb, h).items():
        if meet and form and form != meet:
            continue
        if meet:
            recs[bar] = meet
            tags[bar] = "B" if form else "H"
        elif form:
            shadow[bar] = form
    return recs, tags, shadow


def recommend(ta, tb, h=()):
    return classify(ta, tb, h)[0]


def pre_numbers(ta, tb, h=()):
    """The pre-match counts the review needs, per bar in BARS order: meetings over the bar and
    the two players' pooled last-20 matches over the bar."""
    return {"hn": len(h), "ho": [sum(1 for t in h if t > bar) for bar in BARS],
            "fn": len(ta) + len(tb) if len(ta) >= REC_MIN_MATCHES and len(tb) >= REC_MIN_MATCHES else 0,
            "fo": [sum(1 for t in ta if t > bar) + sum(1 for t in tb if t > bar) for bar in BARS],
            # the two players' average recent total (mean of their two averages), when both have 5+ matches
            "fa": round((sum(ta) / float(len(ta)) + sum(tb) / float(len(tb))) / 2.0, 1) if len(ta) >= 5 and len(tb) >= 5 else None}


def pick_key(id_a, id_b, ts):
    lo, hi = sorted([str(id_a), str(id_b)])
    return "%s-%s-%s" % (lo, hi, ts)


def find_result(page, opp_id, ts):
    """Total points of the finished match vs opp_id that started near ts, or None."""
    best = None
    for m in (page or {}).get("recentMatches") or []:
        if str(m.get("opponentId")) != str(opp_id):
            continue
        gap = abs((m.get("timestamp") or 0) - ts)
        if gap <= 3 * 3600 and (best is None or gap < best[0]):
            best = (gap, m)
    if not best:
        return None
    m = best[1]
    return match_total(m) if completed(m) else "void"


ARCHIVE = []               # graded matches waiting to be written to tt/graded
GRADE_AFTER = 20 * 60      # light mode: first look for a result this long after the start
GRADE_MAX_READS = 150      # light mode: page reads allowed per run


def add_split(split, lg, recs, tot):
    """Count one graded match into split[league][bar] = [over wins, over losses, under wins, under losses]."""
    for bar, side in recs.items():
        won = (tot > float(bar)) == (side == "O")
        v = split.setdefault(lg or "Other", {}).setdefault(bar, [0, 0, 0, 0])
        v[(0 if side == "O" else 2) + (0 if won else 1)] += 1


def ensure_split(track):
    """The record by league and by over / under (added Dec 2 2026). It starts from split_seed.json, which holds
    every pick graded under the current recommendation rule up to that day (rebuilt from the feed's history),
    plus anything graded since that is still in the recent list."""
    if "split" in track:
        return
    split, since, cutoff, start = {}, track.get("since"), 0, 0
    try:
        seed = json.load(open(SPLIT_SEED))
        split, since = seed["split"], seed["since"]
        cutoff, start = seed["cutoff_ts"], seed.get("start_ts", 0)
    except Exception:
        pass
    for r in track.get("recent", []):
        if r["ts"] > cutoff and r["ts"] >= start:
            add_split(split, r.get("lg"), r["recs"], r["tot"])
    track["split"] = split
    track["split_since"] = since


def grade(track, pages, read, now, light=False):
    """Settle open recommendations whose match has finished. Returns how many were settled.

    light=True is the every-15-minutes pass: it looks sooner after the start, and a match
    whose result is still missing after two hours is only re-read about once an hour
    (once every six hours after six hours), so a missing result is not re-read every run."""
    still = []
    settled = 0
    for p in track["open"]:
        if p["ts"] > now - (GRADE_AFTER if light else 3600):
            still.append(p)
            continue
        if light:
            age, t = now - p["ts"], time.gmtime(now)
            wait = (age > 2 * 3600 and t.tm_min >= 15) or (age > 6 * 3600 and t.tm_hour % 6 != 0)
            if wait or STATS["requests"] >= GRADE_MAX_READS:
                still.append(p)
                continue
        page = pages.get(p["a_slug"]) or read(p["a_slug"])
        res = find_result(page, p["b_id"], p["ts"])
        if res is None and p.get("b_slug"):
            page_b = pages.get(p["b_slug"]) or read(p["b_slug"])
            res = find_result(page_b, p["a_id"], p["ts"])
        if res is None:
            if now - p["ts"] < 3 * 86400:
                still.append(p)          # result not posted yet
            continue                     # never posted: drop without grading
        settled += 1
        if res == "void":
            continue
        day = dt.datetime.utcfromtimestamp(p["ts"]).strftime("%Y-%m-%d")
        d = track["days"].setdefault(day, {}) if p["recs"] else {}
        for bar, side in p["recs"].items():
            won = (res > float(bar)) == (side == "O")
            wl = d.setdefault(bar, [0, 0])
            wl[0 if won else 1] += 1
        if p["recs"]:
            track["recent"].append({"ts": p["ts"], "lg": p["lg"], "a": p["a"], "b": p["b"], "tot": res, "recs": p["recs"]})
        if p.get("rv") == RULE_V:
            if "split" in track:
                add_split(track["split"], p.get("lg"), p["recs"], res)
            sd = track.setdefault("sides", {}).setdefault(day, {})
            for bar, side in p["recs"].items():
                won = (res > float(bar)) == (side == "O")
                sd.setdefault(bar, [0, 0, 0, 0])[(0 if side == "O" else 2) + (0 if won else 1)] += 1
            td = track.setdefault("trig", {}).setdefault(day, {})
            for bar, side in list(p["recs"].items()) + list((p.get("shadow") or {}).items()):
                tag = (p.get("tag") or {}).get(bar) if bar in p["recs"] else "F"
                if not tag:
                    continue
                won = (res > float(bar)) == (side == "O")
                td.setdefault(bar, {}).setdefault(tag, [0, 0])[0 if won else 1] += 1
        if p.get("x"):
            ARCHIVE.append(dict(p["x"], k=p["key"], ts=p["ts"], lg=p.get("lg"), tot=res))
    track["open"] = still
    track["recent"] = sorted([r for r in track["recent"] if r["ts"] > now - 4 * 86400], key=lambda r: -r["ts"])
    return settled


def sides_from_archive(since_ts):
    """{day: {bar: [over W, over L, under W, under L]}} for every archived match graded under the
    current rule (start time from since_ts on). Lets the page keep a record when the over bar and
    the under bar are different numbers. Used once, to fill in the days before this table existed."""
    out = {}
    if not os.path.isdir(GRADED_DIR):
        return out
    for name in sorted(os.listdir(GRADED_DIR)):
        if not name.endswith(".jsonl"):
            continue
        with open(os.path.join(GRADED_DIR, name)) as f:
            for line in f:
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                if r.get("ts", 0) < (since_ts or 0) or str(r.get("k", "")).startswith("seed-"):
                    continue
                hn, fn = r.get("hn", 0), r.get("fn", 0)
                if hn < H2H_MIN_MATCHES:
                    continue
                day = dt.datetime.utcfromtimestamp(r["ts"]).strftime("%Y-%m-%d")
                for i, bar in enumerate(BARS):
                    hp = r["ho"][i] / float(hn)
                    meet = "O" if hp >= H2H_PCT else "U" if (1 - hp) >= H2H_PCT else None
                    if not meet:
                        continue
                    if fn:
                        fp = r["fo"][i] / float(fn)
                        form = "O" if fp > REC_PCT else "U" if (1 - fp) > REC_PCT else None
                        if form and form != meet:
                            continue
                    won = (r["tot"] > bar) == (meet == "O")
                    v = out.setdefault(day, {}).setdefault("%.1f" % bar, [0, 0, 0, 0])
                    v[(0 if meet == "O" else 2) + (0 if won else 1)] += 1
    return out


def flush_archive():
    """Append newly graded matches to tt/graded/YYYY-MM.jsonl."""
    if not ARCHIVE:
        return 0
    os.makedirs(GRADED_DIR, exist_ok=True)
    n = 0
    for rec in ARCHIVE:
        month = dt.datetime.utcfromtimestamp(rec["ts"]).strftime("%Y-%m")
        with open(os.path.join(GRADED_DIR, month + ".jsonl"), "a") as f:
            f.write(json.dumps(rec, separators=(",", ":"), sort_keys=True) + "\n")
        n += 1
    del ARCHIVE[:]
    return n


def build_review(now):
    """The standing review, rebuilt on every daily pull from every graded match on file:
    how each part of the rule is doing and what other thresholds would have done, per bar.
    Counts are [wins, losses, wins last 7 days, losses last 7 days]."""
    rows = []
    if os.path.isdir(GRADED_DIR):
        for name in sorted(os.listdir(GRADED_DIR)):
            if name.endswith(".jsonl"):
                with open(os.path.join(GRADED_DIR, name)) as f:
                    for line in f:
                        try:
                            rows.append(json.loads(line))
                        except Exception:
                            pass
    week = now - 7 * 86400
    bars = {}
    for i, bar in enumerate(BARS):
        b = {"trig": {}, "h2h": {}, "meet": {}, "form": {}, "lg": {}, "side": {}}

        def add(group, key, side, r):
            won = (r["tot"] > bar) == (side == "O")
            v = b[group].setdefault(key, [0, 0, 0, 0])
            v[0 if won else 1] += 1
            if r["ts"] >= week:
                v[2 if won else 3] += 1

        for r in rows:
            hn, fn = r.get("hn", 0), r.get("fn", 0)
            hp = r["ho"][i] / float(hn) if hn else None
            fp = r["fo"][i] / float(fn) if fn else None
            form = None if fp is None else "O" if fp > REC_PCT else "U" if (1 - fp) > REC_PCT else None
            meet = None
            if hn >= H2H_MIN_MATCHES:
                meet = "O" if hp >= H2H_PCT else "U" if (1 - hp) >= H2H_PCT else None
            if meet and not (form and form != meet):
                add("trig", "B" if form else "H", meet, r)
                add("lg", r.get("lg") or "Other", meet, r)
                add("meet", "10-19" if hn < 20 else "20-39" if hn < 40 else "40+", meet, r)
                if r.get("fa") is not None:      # do the players' own recent totals sit on the pick's side of the bar?
                    add("side", "same" if (r["fa"] > bar) == (meet == "O") else "other", meet, r)
            elif form and not meet:
                add("trig", "F", form, r)
            if hn >= H2H_MIN_MATCHES:
                for th in (0.60, 0.65, 0.70, 0.75, 0.80):
                    sd = "O" if hp >= th else "U" if (1 - hp) >= th else None
                    if sd:
                        add("h2h", "%d" % round(th * 100), sd, r)
            if fp is not None:
                for th in (0.60, 0.70):
                    sd = "O" if fp > th else "U" if (1 - fp) > th else None
                    if sd:
                        add("form", "%d" % round(th * 100), sd, r)
        bars["%.1f" % bar] = b
    first = min([r["ts"] for r in rows] or [now])
    return {"updated": dt.datetime.utcfromtimestamp(now).strftime("%Y-%m-%dT%H:%M:%SZ"), "n": len(rows),
            "since": dt.datetime.utcfromtimestamp(first).strftime("%Y-%m-%d"), "bars": bars}


def save_match_log(pages, players):
    """Append every finished match seen on the player pages to tt/log/YYYY-MM.jsonl
    (one line per match, never repeated). This is the raw history for player ratings:
    who played whom, when, and every set score. Costs no extra page reads."""
    logdir = os.path.join(HERE, "log")
    os.makedirs(logdir, exist_ok=True)
    new = {}
    for slug, d in pages.items():
        if not d:
            continue
        pid = (players.get(slug) or {}).get("id")
        if not pid:
            continue
        for m in d.get("recentMatches") or []:
            ts, oid = m.get("timestamp"), m.get("opponentId")
            if not ts or not oid or not completed(m):
                continue
            lo, hi = sorted([str(pid), str(oid)])
            key = "%s-%s-%s" % (lo, hi, ts)
            if key in new:
                continue
            new[key] = {"k": key, "ts": ts, "lg": m.get("league"), "p": str(pid), "o": str(oid),
                        "s": [[s.get("player") or 0, s.get("opponent") or 0] for s in m.get("sets") or []]}
    by_month = {}
    for rec in new.values():
        by_month.setdefault(dt.datetime.utcfromtimestamp(rec["ts"]).strftime("%Y-%m"), []).append(rec)
    added = 0
    for month, recs in by_month.items():
        path = os.path.join(logdir, month + ".jsonl")
        seen = set()
        if os.path.exists(path):
            with open(path) as f:
                for line in f:
                    try:
                        seen.add(json.loads(line)["k"])
                    except Exception:
                        pass
        fresh = sorted([r for r in recs if r["k"] not in seen], key=lambda r: r["ts"])
        if fresh:
            with open(path, "a") as f:
                for r in fresh:
                    f.write(json.dumps(r, separators=(",", ":")) + "\n")
            added += len(fresh)
    return added


def grade_only():
    """Every-15-minutes pass: settle finished recommendations and refresh the record in
    tt_dash.json. The match list and its numbers are left exactly as the daily pull built them."""
    now = int(time.time())
    try:
        track = json.load(open(TRACK))
        out = json.load(open(OUTFILE))
    except Exception:
        print("grade: no feed yet, nothing to do")
        return
    track.setdefault("open", [])
    track.setdefault("days", {})
    track.setdefault("recent", [])
    pages = {}

    def read(slug):
        if not slug:
            return None
        if slug not in pages:
            pages[slug] = get_player(slug)
        return pages[slug]

    ensure_split(track)
    if "sides" not in track and track.get("rule_v") == RULE_V:
        track["sides"] = sides_from_archive(track.get("rule_ts"))
    settled = grade(track, pages, read, now, light=True)
    flush_archive()
    if settled:
        with open(TRACK, "w") as f:
            json.dump(track, f, separators=(",", ":"), sort_keys=True)
        out["graded_at"] = dt.datetime.utcfromtimestamp(now).strftime("%Y-%m-%dT%H:%M:%SZ")
        out["track"] = {"since": track.get("since"), "days": track["days"], "recent": track["recent"],
                        "split": track.get("split", {}), "split_since": track.get("split_since"),
                        "rule_ts": track.get("rule_ts"), "trig": track.get("trig", {}), "sides": track.get("sides", {}),
                        "open": [{"ts": p["ts"], "recs": p["recs"]} for p in track["open"] if p["recs"]]}
        with open(OUTFILE, "w") as f:
            json.dump(out, f, separators=(",", ":"))
    print("grade: settled=%d open=%d requests=%d errors=%d secs=%d" % (
        settled, len(track["open"]), STATS["requests"], STATS["errors"], time.time() - T0))


def main():
    now = int(time.time())
    try:
        cache = json.load(open(CACHE))
    except Exception:
        cache = {}
    players = cache.get("players", {})          # slug -> {id, name, lg, last}
    try:
        track = json.load(open(TRACK))
    except Exception:
        track = {}
    track.setdefault("since", dt.datetime.utcfromtimestamp(now).strftime("%Y-%m-%d"))
    track.setdefault("open", [])
    track.setdefault("days", {})
    track.setdefault("recent", [])

    sm = fetch("/sitemap.xml", timeout=90) or ""
    pat = r"<loc>\s*%s/player/([^<\s]+)\s*</loc>" % re.escape(SITE)
    slugs = re.findall(pat, sm)
    if not slugs and "<loc>" in sm:
        # a sitemap index: follow the sitemap files it lists on this site (players first)
        subs = [u for u in re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", sm) if u.startswith(SITE) and u != SITE + "/sitemap.xml"]
        if any("player" in u for u in subs):
            subs = [u for u in subs if "player" in u]      # e.g. /sitemaps/players.xml (Dec 2026)
        for u in subs[:30]:
            slugs += re.findall(pat, fetch(u[len(SITE):], timeout=90) or "")
        slugs = sorted(set(slugs))
        print("sitemap index: %d files listed, %d players found" % (len(subs), len(slugs)))
    if not slugs and sm:
        print("sitemap reply starts: %s" % re.sub(r"\s+", " ", sm[:300]))
    sitemap_ok = bool(slugs)
    if not slugs:
        # The player list could not be read. Carry on with the players already known (the cache
        # holds every player seen before); only brand-new players are missed until it works again.
        why = LAST_ERR.get("/sitemap.xml") or ("%d bytes, no player links" % len(sm) if sm else "empty reply")
        print("WARNING: sitemap unavailable (%s); using the %d cached players" % (why, len(players)))
        slugs = sorted(s for s, p in players.items() if p.get("id"))
        if len(slugs) < 200:
            raise Blocked("could not read the site's player list (%s) and too few cached players" % why)
    slugset = set(slugs)

    weekday = dt.datetime.utcnow().weekday()
    first_run = len(players) < 200
    todo = []
    for s in slugs:
        p = players.get(s)
        if p is None or first_run:
            todo.append(s)                      # new player (or first full read)
        elif p.get("lg") in SKIP_LEAGUES:
            if zlib.crc32(s.encode()) % 7 == weekday:
                todo.append(s)
        elif p.get("last") and now - p["last"] <= ACTIVE_DAYS * 86400:
            todo.append(s)                      # active: read every day
        elif zlib.crc32(s.encode()) % 7 == weekday:
            todo.append(s)                      # inactive: re-check once a week
    todo.sort(key=lambda s: -((players.get(s) or {}).get("last") or 0))

    pages = {}
    truncated = False

    def read(slug):
        if not slug or slug in pages:
            return pages.get(slug)
        d = get_player(slug)
        if not d:
            if slug in players:
                players[slug]["miss"] = players[slug].get("miss", 0) + 1
            else:
                players[slug] = {"id": None, "name": slug, "lg": None, "last": 0, "miss": 1}
            return None
        pl = d["player"]
        rm = d.get("recentMatches") or []
        last = max([m.get("timestamp") or 0 for m in rm] or [0])
        players[slug] = {"id": str(pl.get("id")), "name": pl.get("name"), "lg": pl.get("leagueName"), "last": last}
        pages[slug] = d
        return d

    for s in todo:
        if time.time() - T0 > MAX_RUN_SEC:
            truncated = True
            break
        read(s)

    by_id = {p["id"]: s for s, p in players.items() if p.get("id")}

    # ----- settle yesterday's recommendations -----
    ensure_split(track)
    if track.get("rule_v") != RULE_V:
        # the rule changed: the record by league / side / trigger starts again from here
        # (picks made under the old rule still count in the daily totals, not in these)
        track["rule_v"] = RULE_V
        track["rule_ts"] = now
        track["split"] = {}
        track["split_since"] = dt.datetime.utcfromtimestamp(now).strftime("%Y-%m-%d")
        track["trig"] = {}
        track["sides"] = {}
    if "sides" not in track:
        track["sides"] = sides_from_archive(track.get("rule_ts"))
    grade(track, pages, read, now)
    open_by_key = {p["key"]: p for p in track["open"]}

    # ----- slate: every upcoming match listed on a player page -----
    horizon = now + SLATE_HOURS * 3600
    slate = {}
    for slug, d in pages.items():
        me = players[slug]
        for u in d.get("upcomingMatches") or []:
            ts = u.get("timestamp") or 0
            lg = u.get("league") or me.get("lg")
            if ts < now - 600 or ts > horizon or lg in SKIP_LEAGUES:
                continue
            oid = str(u.get("opponentId"))
            key = pick_key(me["id"], oid, ts)
            if key in slate:
                continue
            slate[key] = {"ts": ts, "lg": lg, "a": slug, "b_id": oid, "b_name": u.get("opponentName")}

    matches = []
    for key, m in sorted(slate.items(), key=lambda kv: kv[1]["ts"]):
        a_slug = m["a"]
        b_slug = by_id.get(m["b_id"])
        if b_slug and b_slug not in pages and time.time() - T0 < MAX_RUN_SEC + 300:
            read(b_slug)
        a_page, b_page = pages.get(a_slug), pages.get(b_slug) if b_slug else None
        a_id = players[a_slug]["id"]
        ta = recent_totals(a_page.get("recentMatches") or [])
        tb = recent_totals(b_page.get("recentMatches") or []) if b_page else []
        a_name = players[a_slug]["name"]
        b_name = players[b_slug]["name"] if b_slug and b_slug in players else m["b_name"]

        ht = []
        if b_slug and time.time() - T0 < MAX_RUN_SEC + 600:
            try:
                first = int(a_id) < int(m["b_id"])
            except Exception:
                first = True
            lo, hi = (a_slug, b_slug) if first else (b_slug, a_slug)
            d = get_matchup("%s-%s" % (lo, hi)) or get_matchup("%s-%s" % (hi, lo))
            if d:
                ht = h2h_totals(d)

        recs, tags, shadow = classify(ta, tb, ht)
        extra = {"recs": recs, "tag": tags, "shadow": shadow, "rv": RULE_V, "x": pre_numbers(ta, tb, ht)}
        if key in open_by_key:
            # still to be played: keep the record in step with the latest numbers
            if (recs or shadow) and m["ts"] > now:
                open_by_key[key].update(extra)
            elif m["ts"] > now:
                track["open"] = [p for p in track["open"] if p["key"] != key]
                del open_by_key[key]
            else:
                recs = open_by_key[key]["recs"]      # already under way: show what was recorded
        else:
            if (recs or shadow) and m["ts"] > now:
                p = dict({"key": key, "ts": m["ts"], "lg": m["lg"], "a": a_name, "b": b_name,
                          "a_slug": a_slug, "b_slug": b_slug, "a_id": a_id, "b_id": m["b_id"]}, **extra)
                track["open"].append(p)
                open_by_key[key] = p
        matches.append({"id": key, "ts": m["ts"], "lg": m["lg"],
                        "a": {"name": a_name, "slug": a_slug, "t": ta}, "b": {"name": b_name, "slug": b_slug, "t": tb},
                        "h": ht, "rec": recs})

    flush_archive()
    try:
        review = build_review(now)
    except Exception as e:           # the review must never stop the feed
        print("review skipped: %s" % type(e).__name__)
        review = None
    # keep 120 days of daily records
    track["trig"] = {d: v for d, v in track.get("trig", {}).items() if d >= dt.datetime.utcfromtimestamp(now - 120 * 86400).strftime("%Y-%m-%d")}
    cutoff = dt.datetime.utcfromtimestamp(now - 120 * 86400).strftime("%Y-%m-%d")
    track["days"] = {d: v for d, v in track["days"].items() if d >= cutoff}

    out = {
        "generated_at": dt.datetime.utcfromtimestamp(now).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "v": 2,
        "bars": BARS,
        "rule": {"pct": REC_PCT, "min_matches": REC_MIN_MATCHES, "h2h_pct": H2H_PCT, "h2h_min": H2H_MIN_MATCHES, "mode": "h2h_required", "v": RULE_V},
        "source": "tabletennistotals.com public player and matchup pages",
        "leagues": sorted({m["lg"] for m in matches if m.get("lg")}),
        "counts": {"matches": len(matches), "players_read": len(pages), "players_known": len(players),
                   "requests": STATS["requests"], "errors": STATS["errors"], "truncated": truncated},
        "track": {"since": track["since"], "days": track["days"], "recent": track["recent"],
                  "split": track.get("split", {}), "split_since": track.get("split_since"),
                  "rule_ts": track.get("rule_ts"), "trig": track.get("trig", {}), "sides": track.get("sides", {}),
                  "open": [{"ts": p["ts"], "recs": p["recs"]} for p in track["open"] if p["recs"]]},
        "review": review,
        "matches": matches,
    }
    with open(OUTFILE, "w") as f:
        json.dump(out, f, separators=(",", ":"))
    with open(TRACK, "w") as f:
        json.dump(track, f, separators=(",", ":"), sort_keys=True)
    if sitemap_ok:
        players = {s: p for s, p in players.items() if s in slugset}
    with open(CACHE, "w") as f:
        json.dump({"updated": out["generated_at"], "players": players}, f, separators=(",", ":"), sort_keys=True)
    try:
        logged = save_match_log(pages, players)
        print("match log: %d new matches" % logged)
    except Exception as e:          # the log must never stop the feed
        print("match log skipped: %s" % type(e).__name__)
    print("matches=%d recs=%d open=%d players_read=%d requests=%d errors=%d truncated=%s secs=%d" % (
        len(matches), sum(1 for m in matches if m["rec"]), len(track["open"]), len(pages),
        STATS["requests"], STATS["errors"], truncated, time.time() - T0))


if __name__ == "__main__":
    try:
        if "--grade" in sys.argv[1:]:
            grade_only()
        else:
            main()
    except Blocked as e:
        # Leave yesterday's feed in place and fail loudly rather than publish an empty page.
        print("STOPPED: %s" % e)
        sys.exit(1)
