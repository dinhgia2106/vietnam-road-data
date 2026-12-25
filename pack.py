"""Packs Vietnam's main roads into one small file for the app: lane counts, turn arrows, bridges, tunnels.

    pip install osmium
    python pack.py vietnam-latest.osm.pbf roads.bin

The input comes from https://download.geofabrik.de/asia/vietnam.html. Data © OpenStreetMap, ODbL.

The file layout is described in cells.py, kind "ROAD". A cell holds road segments one after another: flags (u8), class
(u8), level (i8), lanes (u8), forward lanes (u8), three strings (varint length + utf-8): name, forward turns, backward
turns, point count (varint), then latitude and longitude of each point in 1e-6 degrees as the difference from the previous
point (zigzag varint); the first point is relative to the cell corner.
"""
import calendar
import os
import struct
import sys
import time
from collections import Counter, defaultdict

import osmium

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from cells import CELL, line, text, touched, write  # noqa: E402

VERSION = 1

CLASSES = {'motorway': 0, 'trunk': 1, 'primary': 2, 'secondary': 3, 'tertiary': 4, 'unclassified': 5, 'residential': 6}
ONE_WAY, BRIDGE, TUNNEL, LINK = 1, 2, 4, 8


def simplify(d, tolerance):
    """Drops points less than `tolerance` metres off the straight line, except where another road joins (marked True)."""
    out, i = [d[0]], 0
    while i < len(d) - 1:
        j = i + 1
        while j < len(d) - 1 and not d[j][2]:
            ax, ay = (d[j + 1][1] - d[i][1]) * .109, (d[j + 1][0] - d[i][0]) * .111
            length = (ax * ax + ay * ay) ** .5 or 1
            if any(abs(ax * (p[0] - d[i][0]) * .111 - ay * (p[1] - d[i][1]) * .109) / length > tolerance for p in d[i + 1:j + 1]):
                break
            j += 1
        out.append(d[j])
        i = j
    return out


def count(s):
    try:
        return max(0, min(20, int(float(s.split(';')[0]))))
    except ValueError:
        return 0


def compact_turns(s):
    """Compact turn:lanes: one group of letters per lane, separated by '|'."""
    letters = {'left': 'l', 'slight_left': 'l', 'sharp_left': 'l', 'merge_to_left': 't', 'through': 't', 'right': 'r', 'slight_right': 'r',
           'sharp_right': 'r', 'merge_to_right': 't', 'reverse': 'u'}
    if not s:
        return ''
    r = '|'.join(''.join(sorted({letters[k] for k in lane.split(';') if k in letters})) for lane in s.split('|'))
    return r if r.strip('|') else ''


def main(src, out):
    cells = defaultdict(bytearray)
    stats, node_uses, ways = Counter(), Counter(), []
    for w in osmium.FileProcessor(src).with_locations().with_filter(osmium.filter.KeyFilter('highway')):
        if not w.is_way():
            continue
        t = w.tags
        h = t['highway']
        link = h.endswith('_link')
        road_class = CLASSES.get(h.removesuffix('_link'))
        if road_class is None or t.get('area') == 'yes':
            continue
        bridge = t.get('bridge', 'no') != 'no'
        tunnel = t.get('tunnel', 'no') not in ('no', 'building_passage', 'culvert')
        lane = count(t.get('lanes', ''))
        if road_class >= 5 and not (tunnel or lane >= 3):  # the base map is enough for small streets
            continue
        points = [(round(n.lat * 1e6), round(n.lon * 1e6)) for n in w.nodes if n.location.valid()]
        points = [p for i, p in enumerate(points) if i == 0 or p != points[i - 1]]
        if len(points) < 2:
            continue
        oneway = t.get('oneway', 'yes' if h.startswith('motorway') or t.get('junction') in ('roundabout', 'circular') else 'no')
        turns_forward, turns_backward = compact_turns(t.get('turn:lanes:forward') or t.get('turn:lanes')), compact_turns(t.get('turn:lanes:backward'))
        if oneway == '-1':
            points.reverse()
        one_way = oneway in ('yes', 'true', '1', '-1')
        forward = lane if one_way else count(t.get('lanes:forward', ''))
        name = (t.get('tunnel:name') if tunnel else t.get('bridge:name') if bridge else None) or t.get('name') or t.get('ref') or ''
        try:
            level = max(-5, min(5, int(t.get('layer', '0'))))
        except ValueError:
            level = 0
        flags = ONE_WAY * one_way | BRIDGE * bridge | TUNNEL * tunnel | LINK * link
        head = struct.pack('<BBbBB', flags, road_class, level, lane, forward) + text(name) + text(turns_forward) + text(turns_backward)
        node_uses.update(points)
        ways.append((head, points, .3 if lane or tunnel else 1.5))
        stats['roads'] += 1
        stats['with lane count'] += lane > 0
        stats['with turn arrows'] += bool(turns_forward or turns_backward)
        stats['bridges'] += bridge
        stats['tunnels'] += tunnel
    for head, points, tolerance in ways:
        points = [p[:2] for p in simplify([(*p, node_uses[p] > 1) for p in points], tolerance)]
        for y, x in touched(points):
            cells[y * 10000 + x] += head + line(points, (y * CELL, x * CELL))
    stamp = osmium.io.Reader(src).header().get('osmosis_replication_timestamp')
    size = write(out, 'ROAD', VERSION, calendar.timegm(time.strptime(stamp, '%Y-%m-%dT%H:%M:%SZ')) if stamp else int(time.time()), cells)
    print(dict(stats), 'cells', len(cells), 'size', round(size / 1e6, 1), 'MB, data of', stamp)


if __name__ == '__main__':
    main(*sys.argv[1:3])
