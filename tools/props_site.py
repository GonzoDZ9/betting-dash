"""Prepare a model's prop history for the Model Lab page on this site.

    python3 tools/props_site.py nhl <model repo's lab folder> <this repo's folder>
    python3 tools/props_site.py nfl <model repo's lab folder> <this repo's folder>

Called by the NHL and NFL "Model Lab prop sliders data" workflows after they rebuild lab/<sport>_props_lab.csv.
Writes two files that must always travel together:
  <sport>_props_lab.csv        the history in the compact form the page reads (numbers x 10,000; NHL player names as indexes)
  <sport>_props_lab_meta.json  the constants that history is coded against (NHL: names, monthly fits, calibration;
                               NFL: market bases and spreads). The page reads this file first.
"""
import csv, json, os, sys

NK = ["exp", "form", "toi", "opp", "team", "home", "pos", "b2b", "ob2b", "attE", "attS", "pp", "xg", "svp"]
FK = ["vol", "script", "share", "role", "eff", "opp"]
ci = lambda v, s=1000: '' if v in ('', None) else str(int(round(float(v) * s)))


def save(dst, name, head, rows, meta):
    tmp = os.path.join(dst, name + '_props_lab.csv.tmp')
    with open(tmp, 'w', newline='') as f:
        w = csv.writer(f); w.writerow(head); w.writerows(rows)
    os.replace(tmp, os.path.join(dst, name + '_props_lab.csv'))
    meta['rows'] = len(rows)
    with open(os.path.join(dst, name + '_props_lab_meta.json'), 'w') as f:
        json.dump(meta, f, separators=(',', ':'))
    print(name, 'prop history:', len(rows), 'rows')


def nhl(src, dst):
    names, nidx, fits, cal, out = [], {}, {}, {}, []
    for r in csv.DictReader(open(os.path.join(src, 'nhl_props_lab.csv'))):
        mk = r['mk']
        fits.setdefault(mk, {}).setdefault(r['d'][:7], [float(r['b']), float(r['al'])])
        cal[mk] = [float(r['ca']), float(r['cb'])]
        if r['pl'] not in nidx:
            nidx[r['pl']] = len(names); names.append(r['pl'])
        out.append([r['d'].replace('-', '')[2:], mk, nidx[r['pl']], r['tm'], r['op'], r['ln'], r['po'], r['pu'], ci(r['f'], 1e4), ci(r['o'], 1e4),
                    r['y'], ci(r['w'], 1e4)] + [ci(r[k], 1e4) for k in NK])
    if not out:
        sys.exit('nhl_props_lab.csv is empty: nothing written')
    save(dst, 'nhl', ['d', 'mk', 'pl', 'tm', 'op', 'ln', 'po', 'pu', 'f', 'o', 'y', 'w'] + NK, out, {'names': names, 'fits': fits, 'cal': cal})


def nfl(src, dst):
    base, out = {}, []
    for r in csv.DictReader(open(os.path.join(src, 'nfl_props_lab.csv'))):
        base[r['mk']] = float(r['b'])
        out.append([r['d'], r['s'], r['wk'], r['mk'], r['pl'], r['tm'], r['op'], r['pos'], r['ln'], r['po'], r['pu'], ci(r['f'], 1e4), ci(r['o'], 1e4),
                    r['nb'], r['y']] + [ci(r[k], 1e4) for k in FK])
    if not out:
        sys.exit('nfl_props_lab.csv is empty: nothing written')
    spread = json.load(open(os.path.join(src, 'nfl_props_meta.json')))['spread']
    save(dst, 'nfl', ['d', 's', 'wk', 'mk', 'pl', 'tm', 'op', 'pos', 'ln', 'po', 'pu', 'f', 'o', 'nb', 'y'] + FK, out, {'base': base, 'spread': spread})


if __name__ == '__main__':
    if len(sys.argv) != 4 or sys.argv[1] not in ('nhl', 'nfl'):
        sys.exit(__doc__)
    (nhl if sys.argv[1] == 'nhl' else nfl)(sys.argv[2], sys.argv[3])
