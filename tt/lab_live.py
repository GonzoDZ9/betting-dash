"""Model Lab live data for table tennis: the matches that have not started yet, already in the form the Model Lab
page uses, written to lab/tt_live.json. tt_dash.json is too big for the Lab page to read through the viewer's GitHub
connection, so this small copy is what the Lab reads. No web calls: it only reshapes tt_dash.json."""
import json, os, time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BARS = [62.5 + i for i in range(19)]


def lab_row(m):
    ta, tb, h = m["a"].get("t") or [], m["b"].get("t") or [], m.get("h") or []
    return {"ts": m["ts"], "lg": m["lg"], "a": m["a"]["name"], "b": m["b"]["name"], "hn": len(h),
            "ho": [sum(t > b for t in h) for b in BARS],
            "fn": len(ta) + len(tb) if len(ta) >= 15 and len(tb) >= 15 else 0,
            "fo": [sum(t > b for t in ta) + sum(t > b for t in tb) for b in BARS],
            "fa": round((sum(ta) / len(ta) + sum(tb) / len(tb)) / 2, 1) if len(ta) >= 5 and len(tb) >= 5 else None}


def main():
    with open(os.path.join(ROOT, "tt_dash.json"), encoding="utf-8") as f:
        d = json.load(f)
    cut = time.time() - 4 * 3600
    rows = [lab_row(m) for m in d.get("matches", []) if m["ts"] > cut]
    # In parts of at most PART bytes (tt_live_1.json, _2.json, ...): the Lab page cannot read big files.
    PART, parts, cur, size = 60000, [], [], 0
    for r in rows:
        n = len(json.dumps(r, separators=(",", ":"))) + 1
        if cur and size + n > PART:
            parts.append(cur)
            cur, size = [], 0
        cur.append(r)
        size += n
    if cur or not parts:          # always at least one part, so the job's file list never comes up empty
        parts.append(cur)
    lab = os.path.join(ROOT, "lab")
    os.makedirs(lab, exist_ok=True)
    gen = d.get("generated_at", "")
    for i, chunk in enumerate(parts, 1):
        with open(os.path.join(lab, "tt_live_%d.json" % i), "w", encoding="utf-8") as f:
            json.dump({"generated_at": gen, "part": i, "matches": chunk}, f, separators=(",", ":"))
    with open(os.path.join(lab, "tt_live.json"), "w", encoding="utf-8") as f:
        json.dump({"generated_at": gen, "lab": 1, "parts": len(parts), "n": len(rows), "matches": []}, f, separators=(",", ":"))
    print("wrote lab/tt_live.json: %d matches in %d parts" % (len(rows), len(parts)))


if __name__ == "__main__":
    main()
