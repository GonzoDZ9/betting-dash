"""Rebuild tt_lab.csv, the table tennis history the Model Lab backtests and optimizes on.

Reads every graded match in tt/graded/*.jsonl (written by tt/tt_engine.py) and player names from
tt/players.json. Run after each pull or results pass so the Lab's rolling spans
(previous 7, 14, 28, 56, 112 days) always reach up to the newest graded match.
"""
import csv, glob, json, os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def main():
    rows = [json.loads(l) for f in sorted(glob.glob(os.path.join(ROOT, 'tt', 'graded', '*.jsonl'))) for l in open(f) if l.strip()]
    names = {v['id']: v['name'] for v in json.load(open(os.path.join(ROOT, 'tt', 'players.json')))['players'].values()}

    def pair(k):
        p = k.split('-')
        if p[0] == 'seed':
            return '-'.join(p[2:]), ''
        return names.get(p[0], 'Player ' + p[0]), names.get(p[1], 'Player ' + p[1]) if len(p) > 2 else ''

    out = os.path.join(ROOT, 'tt_lab.csv')
    with open(out + '.tmp', 'w', newline='') as f:
        w = csv.writer(f)
        w.writerow(['ts', 'lg', 'tot', 'hn', 'fn', 'fa'] + ['ho%d' % i for i in range(19)] + ['fo%d' % i for i in range(19)] + ['a', 'b'])
        for r in sorted(rows, key=lambda r: r['ts']):
            w.writerow([r['ts'], r['lg'], r['tot'], r['hn'], r['fn'], '' if r.get('fa') is None else r['fa']] + r['ho'] + r['fo'] + list(pair(r.get('k', ''))))
    os.replace(out + '.tmp', out)
    print('tt_lab.csv:', len(rows), 'graded matches')


if __name__ == '__main__':
    main()
