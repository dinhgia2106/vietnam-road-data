"""Packs what a driver is not allowed to do: enter one-way streets from the wrong end, forbidden turns, no stopping or parking.

    pip install osmium
    python rules.py vietnam-latest.osm.pbf rules.bin

The input comes from https://download.geofabrik.de/asia/vietnam.html. Data (c) OpenStreetMap, ODbL. Parking rules
published by the authorities are added from parking_vn.json next to this script.

Everything that needs the whole road network is worked out here, so the app only has to look things up. Whatever could be
misunderstood is left out on purpose, because a false alarm is worse than silence. The file layout is described in
cells.py, kind "RULE". A cell holds records one after another, each starting with its type (u8):
  1 approach: road name, line of the last metres up to a junction, exit count (varint), then per exit: kind (u8, see
    KINDS), direction to leave in (u8, 1/256 of a full turn, clockwise from north), from how many metres before the
    junction it is the next turn on that side (u8), flags (u8, 1 = a left turn is allowed here, 2 = shortly after comes a
    legal turn on the same side, so a blinker may be meant for that), name of the road it leads to, condition.
  2 one-way street with nothing next to it that a car could be on instead: name, condition, line in driving direction.
  3 no parking: name, kind (u8, 1 no parking, 2 no stopping), side (u8, 1 left, 2 right, 3 both, seen along the line),
    houses (u8, 0 all, 1 the side with odd house numbers, 2 even), one-way (u8), condition, source, line.
  4 traffic light: latitude and longitude as zigzag varints from the cell corner.
Strings are a varint length and utf-8. A condition is written like in OpenStreetMap ("Mo-Fr 06:00-09:00"), empty means
always, a leading "!" turns it around.
"""
import calendar
import heapq
import json
import math
import os
import re
import sys
import time
from collections import Counter, defaultdict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cells  # noqa: E402

VERSION = 1
KINDS = {'oneway': 0, 'left': 1, 'right': 2, 'straight': 3, 'u_turn': 4}
ROADS = {'motorway', 'trunk', 'primary', 'secondary', 'tertiary', 'unclassified', 'residential', 'living_street', 'service', 'road'}
APPROACH_M = 90
NEAR = 2000  # grid for "close to something interesting", 1e-6 degrees


class Way:
    __slots__ = ('id', 'cls', 'oneway', 'ring', 'name', 'nodes', 'pts', 'tags', 'closed')

    def __init__(self, id, cls, oneway, ring, name, nodes, pts, tags, closed):
        self.id, self.cls, self.oneway, self.ring, self.name, self.nodes, self.pts, self.tags, self.closed = id, cls, oneway, ring, name, nodes, pts, tags, closed


# ---------------------------------------------------------------------------------------------------- reading the source

def read(src, areas):
    """The roads a car may use near any rule and in `areas`, turn restrictions, traffic lights, and the time of the data."""
    import osmium
    ways, relations, lights = [], [], []
    stamp = osmium.io.Reader(src).header().get('osmosis_replication_timestamp')
    for o in osmium.FileProcessor(src).with_locations().with_filter(osmium.filter.KeyFilter('highway', 'type')):
        t = o.tags
        if o.is_node():
            if t.get('highway') == 'traffic_signals':
                lights.append((round(o.lat * 1e6), round(o.lon * 1e6)))
        elif o.is_way():
            h = t.get('highway')
            if h is None or h.removesuffix('_link') not in ROADS or t.get('area') == 'yes':
                continue
            nodes = [(n.ref, round(n.lat * 1e6), round(n.lon * 1e6)) for n in o.nodes if n.location.valid()]
            nodes = [n for i, n in enumerate(nodes) if i == 0 or n[1:] != nodes[i - 1][1:]]
            if len(nodes) > 1:
                ways.append(to_way(o.id, h, t, nodes))
        elif t.get('type', '') == 'restriction':
            relations.append((dict(t), [(m.type, m.ref, m.role) for m in o.members]))
    return keep_near(ways, relations, areas), relations, lights, calendar.timegm(time.strptime(stamp, '%Y-%m-%dT%H:%M:%SZ')) if stamp else int(time.time())


def to_way(id, h, t, nodes):
    ring = t.get('junction') in ('roundabout', 'circular')
    oneway = t.get('oneway:motorcar') or t.get('oneway:motor_vehicle') or t.get('oneway') or ('yes' if h.startswith('motorway') or ring else 'no')
    if oneway == '-1':
        nodes = nodes[::-1]
    tags = {k: v for k, v in t if k.startswith(('oneway:cond', 'oneway:motorcar:cond', 'parking:'))}
    # Yards, car parks and petrol stations: nobody follows the map there.
    closed = t.get('service') in ('parking_aisle', 'driveway', 'drive-through') or t.get('motorcar', t.get('motor_vehicle', t.get('access', ''))) in ('no', 'private')
    return Way(id, h, oneway in ('yes', 'true', '1', '-1'), ring, t.get('name') or '', [n[0] for n in nodes], [n[1:] for n in nodes], (tags, oneway == '-1') if tags else None, closed)


def keep_near(ways, relations, areas):
    """Most of the country's lanes are nowhere near a rule. Without them everything after this is quick."""
    wanted = {ref for _, m in relations for kind, ref, _ in m if kind == 'w'}
    grid = set()
    for w in ways:
        if w.oneway or w.tags or w.id in wanted:
            for la, lo in w.pts:
                grid.add((la // NEAR, lo // NEAR))
    grid = {(y + a, x + b) for y, x in grid for a in (-1, 0, 1) for b in (-1, 0, 1)}
    for s, w, n, e in areas:
        grid |= {(y, x) for y in range(int(s * 1e6) // NEAR, int(n * 1e6) // NEAR + 1) for x in range(int(w * 1e6) // NEAR, int(e * 1e6) // NEAR + 1)}
    return [w for w in ways if any((la // NEAR, lo // NEAR) in grid for la, lo in w.pts)]


# ------------------------------------------------------------------------------------------------------------- geometry

def metres(a, b):
    """East and north from a to b."""
    return (b[1] - a[1]) * .11132 * math.cos(a[0] * 1e-6 * math.pi / 180), (b[0] - a[0]) * .1106


def distance(a, b):
    return math.hypot(*metres(a, b))


def bearing(a, b):
    x, y = metres(a, b)
    return math.degrees(math.atan2(x, y))


def turn(a, b):
    """How far to the right direction a is of direction b, -180 to 180."""
    d = (a - b) % 360
    return d - 360 if d > 180 else d


def off_line(p, a, b):
    ax, ay = metres(p, a)
    bx, by = metres(p, b)
    dx, dy = bx - ax, by - ay
    t = max(0, min(1, -(ax * dx + ay * dy) / ((dx * dx + dy * dy) or 1)))
    return math.hypot(ax + dx * t, ay + dy * t)


def simplify(d, tolerance):
    if len(d) < 3:
        return d
    far, at = max((off_line(p, d[0], d[-1]), i) for i, p in enumerate(d[1:-1], 1))
    return [d[0], d[-1]] if far <= tolerance else simplify(d[:at + 1], tolerance)[:-1] + simplify(d[at:], tolerance)


# ---------------------------------------------------------------------------------------------------------- the network

class Network:
    def __init__(self, ways):
        self.ways = {w.id: w for w in ways}
        uses = Counter(n for w in ways for n in w.nodes)
        self.at = defaultdict(list)
        for w in ways:
            last = len(w.nodes) - 1
            for i, n in enumerate(w.nodes):
                if uses[n] > 1 or i == 0 or i == last:
                    self.at[n].append((w, i))
        self.memo = {}

    def out(self, w, i, d, reach=20):
        """The direction in which one leaves point i of a way, d = 1 along the line or -1 against it."""
        k = (w.id, i, d, reach)
        if k not in self.memo:
            here, left, j = w.pts[i], reach, i
            while 0 <= j + d < len(w.pts):
                step = distance(w.pts[j], w.pts[j + d])
                j += d
                left -= step
                if left <= 0:
                    break
            self.memo[k] = bearing(here, w.pts[j])
        return self.memo[k]

    def exits(self, n):
        """Every legal way out of a node: way, point, direction, bearing."""
        for w, i in self.at[n]:
            if i < len(w.nodes) - 1:
                yield w, i, 1, self.out(w, i, 1)
            if i > 0 and not w.oneway:
                yield w, i, -1, self.out(w, i, -1)

    def entries(self, n):
        """Every legal way to arrive at a node: way, point, direction of travel, heading on arrival."""
        for w, i in self.at[n]:
            if i > 0:
                yield w, i, 1, turn(self.out(w, i, -1) + 180, 0)
            if i < len(w.nodes) - 1 and not w.oneway:
                yield w, i, -1, turn(self.out(w, i, 1) + 180, 0)

    def onward(self, w, i, d, reach):
        """The nodes met when leaving point i, with the distance to each and the way taken, along the straightest road."""
        walked, seen = 0, set()
        while True:
            while 0 <= i + d < len(w.nodes):
                walked += distance(w.pts[i], w.pts[i + d])
                i += d
                if walked > reach:
                    return
                if w.nodes[i] in self.at:
                    yield w.nodes[i], walked, w, i, d
            n, h = w.nodes[i], turn(self.out(w, i, -d) + 180, 0)
            following = [(abs(turn(b, h)), x.id, x, j, e) for x, j, e, b in self.exits(n) if x is not w]
            if not following or (n, w.id) in seen:
                return
            seen.add((n, w.id))
            angle, _, w, i, d = min(following, key=lambda f: f[:2])
            if angle > 50:
                return


class Approach:
    """The last metres before a junction, for a car arriving on `way`."""

    def __init__(self, net, way, i, d, heading):
        self.node, self.name, self.heading, self.exits = way.nodes[i], way.name, heading, []
        self.key = (self.node, way.id, d)
        points, walked, w = [way.pts[i]], 0, way
        self.ways, self.passed = {w.id}, []  # passed: distance before the junction, heading there, node
        while walked < APPROACH_M:
            if not 0 <= i - d < len(w.nodes):
                h = self.passed[-1][1] if self.passed and self.passed[-1][2] == w.nodes[i] else self.heading
                before = [(abs(turn(g, h)), x.id, x, j, e) for x, j, e, g in net.entries(w.nodes[i]) if x is not w and not x.ring]
                if not before:
                    break
                angle, _, x, j, e = min(before, key=lambda f: f[:2])
                if angle > 40 or x.id in self.ways:
                    break
                w, i, d = x, j, e
                self.ways.add(w.id)
                continue
            a, b = w.pts[i], w.pts[i - d]
            step = distance(a, b)
            if walked + step > APPROACH_M:
                t = (APPROACH_M - walked) / step
                points.append((round(a[0] + (b[0] - a[0]) * t), round(a[1] + (b[1] - a[1]) * t)))
                walked = APPROACH_M
                break
            i -= d
            walked += step
            points.append(b)
            if w.nodes[i] in net.at:
                self.passed.append((walked, bearing(b, a), w.nodes[i]))
        self.length, self.points = walked, points[::-1]

    def spot(self, back):
        """The point `back` metres before the junction and the heading there."""
        for a, b in zip(self.points[-2::-1], self.points[::-1]):
            step = distance(a, b)
            if back <= step:
                t = back / step
                return (b[0] + (a[0] - b[0]) * t, b[1] + (a[1] - b[1]) * t), bearing(a, b)
            back -= step
        return self.points[0], bearing(self.points[0], self.points[1])


class Segments:
    """Finds the roads around a point. Only filled where someone is going to ask."""
    SIZE = 500

    def __init__(self, ways, spots):
        near = {(int(p[0]) // self.SIZE + a, int(p[1]) // self.SIZE + b) for p in spots for a in (-1, 0, 1) for b in (-1, 0, 1)}
        self.grid = defaultdict(list)
        for w in ways:
            if w.closed:
                continue
            for i in range(len(w.pts) - 1):
                a, b = w.pts[i], w.pts[i + 1]
                y0, y1, x0, x1 = a[0] // self.SIZE, b[0] // self.SIZE, a[1] // self.SIZE, b[1] // self.SIZE
                for y in range(min(y0, y1), max(y0, y1) + 1):
                    for x in range(min(x0, x1), max(x0, x1) + 1):
                        if (y, x) in near:
                            self.grid[y, x].append((w, i))

    def drivable(self, p, heading, reach, skip):
        """Is there another road within `reach` metres on which a car could drive in this direction?"""
        y, x = int(p[0]) // self.SIZE, int(p[1]) // self.SIZE
        for a in (-1, 0, 1):
            for b in (-1, 0, 1):
                for w, i in self.grid.get((y + a, x + b), ()):
                    if w.id in skip:
                        continue
                    g = abs(turn(bearing(w.pts[i], w.pts[i + 1]), heading))
                    if (g < 35 or g > 145 and not w.oneway) and off_line(p, w.pts[i], w.pts[i + 1]) < reach:
                        return True
        return False


# --------------------------------------------------------------------------------------------------------------- tags

def clauses(s):
    """"a @ (x); b @ (y; z)" -> [(a, x), (b, "y; z")]. Text that does not follow the pattern gives nothing."""
    found, depth, part, parts = [], 0, '', []
    for c in s:
        depth += (c == '(') - (c == ')')
        if c == ';' and depth == 0:
            parts.append(part)
            part = ''
        else:
            part += c
    for p in parts + [part]:
        m = re.fullmatch(r'\s*(-?\w+)\s*@\s*(.+?)\s*', p)
        if not m:
            return []
        c = m[2]
        if c.startswith('(') and c.endswith(')'):
            c = c[1:-1]
        found.append((m[1], c.strip()))
    return found


def oneway_rules(w):
    """When a way is one-way: [(1 along the line or -1, condition)]."""
    tags, turned = w.tags or ({}, False)
    s = tags.get('oneway:motorcar:conditional') or tags.get('oneway:conditional')
    found = [(1, '')] if w.oneway else []
    for value, c in clauses(s) if s else []:
        if value in ('yes', '1', '-1') and not w.oneway:
            found.append((-1 if value == '-1' else 1, c))
        elif value == 'no' and w.oneway and re.search(r'\d:\d\d', c):  # not "no @ personnel"
            found = [(1, '!' + c)]
    return found


def turn_rules(t):
    """What a restriction relation says to a car: [(value, condition)]."""
    if set(re.split(r'[;,\s]+', t.get('except', ''))) & {'motorcar', 'motor_vehicle'}:
        return []
    always = t.get('restriction:motorcar') or t.get('restriction') or ''
    timed = t.get('restriction:motorcar:conditional') or t.get('restriction:conditional') or ''
    if '@' in always:
        always, timed = '', always
    found = [(always, '')] if always else []
    for value, c in clauses(timed) if timed else []:
        if value in ('none', 'no', 'off'):
            found = [(always, '!' + c)] if always else []
        elif value != always:
            found.append((value, c))
    return found


def parking_rules(tags):
    """[(side, kind, condition)], side 1 left, 2 right, 3 both, seen along the way as drawn."""
    found = []
    for side, bit in (('left', 1), ('right', 2), ('both', 3)):
        for k in (f'parking:{side}:restriction', f'parking:{side}:restriction:motorcar', f'parking:condition:{side}'):
            for s in filter(None, (tags.get(k), tags.get(k + ':conditional'))):
                for value, c in clauses(s) if '@' in s else [(s, '')]:
                    if value in ('no_parking', 'no_stopping'):
                        found.append((bit, 2 if value == 'no_stopping' else 1, c))
    # "Never" makes a timed rule of the same kind pointless.
    return [r for r in dict.fromkeys(found) if not (r[2] and any(o[0] & r[0] == r[0] and o[1] >= r[1] and not o[2] for o in found))]


# ------------------------------------------------------------------------------------------------------------- the rules

def side_of(angle):
    return 'straight' if abs(angle) <= 35 else 'left' if angle < 0 else 'right'


class Builder:
    def __init__(self, ways, relations):
        self.net, self.stats = Network(ways), Counter()
        self.approaches, self.banned = {}, defaultdict(set)  # (coming from way, at node) -> ways out that are forbidden
        self.relations = [r for r in (self.resolve(t, m) for t, m in relations) if r]
        for rules, a, _, _, _, to, i, d in self.relations:
            if any(value.startswith('no_') for value, _ in rules):
                self.banned[a.id, to.nodes[i]].add((to.id, d))

    def approach(self, w, i, d, heading):
        k = (w.nodes[i], w.id, d)
        if k not in self.approaches:
            self.approaches[k] = Approach(self.net, w, i, d, heading)
        return self.approaches[k]

    def legal(self, n, *coming):
        """Ways out that nobody forbids at any time to a car that came along these ways."""
        no = set().union(*(self.banned.get((w, n), ()) for w in coming))
        return [e for e in self.net.exits(n) if (e[0].id, e[2]) not in no]

    def ahead(self, a, reach):
        """The junctions after this one for a car that goes straight on: node, metres, way out of there."""
        for w, i, d, b in self.net.exits(a.node):
            if abs(turn(b, a.heading)) <= 50:
                for n, walked, x, j, e in self.net.onward(w, i, d, reach):
                    for o in self.legal(n, a.key[1], x.id):
                        yield n, walked, o

    def another_way(self, a, bearing_out, side, skip):
        """
        Can the driver turn that way after all, a few metres further on? On a road with two carriageways the near one always
        looks forbidden for a left turn, the far one is meant. The same goes for a slip road that leaves earlier.
        """
        def fits(e):
            return abs(turn(e[3], bearing_out)) <= 40 and (e[0].id, e[2]) != skip
        here = self.legal(a.node, a.key[1])
        if any(fits(e) for e in here) or any(fits(e) for _, _, e in self.ahead(a, 45)):
            return True
        if side == 'straight':
            # The road bends away here, everybody follows it without a thought.
            return any(abs(turn(e[3], a.heading)) <= 60 and (e[0].id, e[2]) != skip for e in here)
        for back, h, n in a.passed:
            for w, i, d, b in self.net.exits(n):
                g = turn(b, h) * (1 if side == 'right' else -1)
                if 6 < g <= 60 and w.id not in a.ways:
                    if any(abs(turn(self.net.out(x, j, e, 15) if 0 <= j + e < len(x.pts) else self.net.out(x, j, -e, 15) + 180, bearing_out)) <= 40 for _, _, x, j, e in self.net.onward(w, i, d, 130)):
                        return True
        return False

    def clear_from(self, a, side):
        """From how many metres before the junction this is the next turn on that side."""
        if side in ('straight', 'u_turn'):
            return APPROACH_M
        sign = 1 if side == 'right' else -1
        return min([back for back, h, n in a.passed for w, _, _, b in self.net.exits(n) if w.id not in a.ways and 35 < turn(b, h) * sign < 150] + [a.length])

    def add(self, a, kind, side, bearing_out, name, condition, flags=0):
        clear, sign = self.clear_from(a, side), 1 if side == 'right' else -1
        if side in ('left', 'right') and any(35 < turn(e[3], a.heading) * sign < 150 for _, _, e in self.ahead(a, 70)):
            flags |= 2
        if clear < 15:
            self.stats['left out: another turn right before it'] += 1
        elif not any(e[0] == kind and e[5] == condition for e in a.exits):
            a.exits.append((kind, round(bearing_out / 360 * 256) % 256, int(clear), flags, name, condition))
            return True

    def one_way_streets(self):
        rings = self.small_loops()
        for w in self.net.ways.values():
            for d, condition in oneway_rules(w):
                if w.ring or w.closed or w.id in rings:
                    continue
                for i, n in enumerate(w.nodes):
                    if n not in self.net.at or not 0 <= i - d < len(w.nodes):
                        continue
                    wrong = self.net.out(w, i, -d)
                    for x, j, e, heading in self.net.entries(n):
                        angle = turn(wrong, heading)
                        if x is w or x.ring or x.closed or abs(angle) > 135:
                            continue
                        side, a = side_of(angle), self.approach(x, j, e, heading)
                        if self.another_way(a, wrong, side, (w.id, -d)):
                            self.stats['left out: there is a legal way in the same direction'] += 1
                        elif self.add(a, KINDS['oneway'], side, wrong, w.name, condition):
                            self.stats['wrong ends of one-way streets, ' + side] += 1

    def small_loops(self):
        """Roundabouts nobody tagged as such: one-way roads that come back to where they started within 200 metres."""
        found = set()
        for w in self.net.ways.values():
            if w.oneway and not w.ring and w.id not in found:
                if w.nodes[0] == w.nodes[-1]:
                    found.add(w.id)
                    continue
                path, x, walked = [w.id], w, sum(distance(a, b) for a, b in zip(w.pts, w.pts[1:]))
                while walked < 200 and len(path) < 12:
                    following = [y for y, i in self.net.at[x.nodes[-1]] if i == 0 and y.oneway and y is not x]
                    if x.nodes[-1] == w.nodes[0]:
                        found.update(path)
                        break
                    if not following:
                        break
                    h = turn(self.net.out(x, len(x.nodes) - 1, -1) + 180, 0)
                    x = min(following, key=lambda y: (turn(self.net.out(y, 0, 1), h), y.id))  # keep left, that is where the ring goes on
                    path.append(x.id)
                    walked += sum(distance(a, b) for a, b in zip(x.pts, x.pts[1:]))
        return found

    def resolve(self, t, members):
        """Which junction, from where and to where: (rules, from, node, point, direction, to, point, direction)."""
        rules = turn_rules(t)
        ways = {role: [self.net.ways.get(ref) for kind, ref, r in members if kind == 'w' and r == role] for role in ('from', 'via', 'to')}
        nodes = [ref for kind, ref, r in members if kind == 'n' and r == 'via']
        if not rules or any(None in v for v in ways.values()) or len(ways['from']) != 1 or len(ways['to']) != 1:
            self.stats['turn rules: not for cars or not usable'] += 1
            return None
        a, b = ways['from'][0], ways['to'][0]
        if ways['via']:
            first = [n for n in a.nodes if any(n in v.nodes for v in ways['via'])]
            last = [n for n in b.nodes if any(n in v.nodes for v in ways['via']) and n not in first]
            if len(first) != 1 or len(last) != 1:
                self.stats['turn rules: not for cars or not usable'] += 1
                return None
            n, m = first[0], last[0]
        elif len(nodes) == 1 and nodes[0] in a.nodes and nodes[0] in b.nodes:
            n = m = nodes[0]
        else:
            self.stats['turn rules: not for cars or not usable'] += 1
            return None
        wanted = {'left': -90, 'right': 90, 'straight': 0, 'u': 180}[next((k for k in ('left', 'right', 'straight', 'u') if f'_{k}_' in rules[0][0] + '_'), 'straight')]
        best = None
        for i in [i for i, k in enumerate(a.nodes) if k == n]:
            for d in (1, -1):
                if not 0 <= i - d < len(a.nodes) or d < 0 and a.oneway:
                    continue
                h = turn(self.net.out(a, i, -d) + 180, 0)
                for j in [j for j, k in enumerate(b.nodes) if k == m]:
                    for e in (1, -1):
                        if not 0 <= j + e < len(b.nodes):
                            continue
                        off = abs(turn(turn(self.net.out(b, j, e), h), wanted)) + (30 if e < 0 and b.oneway else 0)
                        if best is None or off < best[0]:
                            best = off, i, d, h, j, e
        if best is None or best[0] > 75:
            self.stats['turn rules: do not fit the shape of the junction'] += 1
            return None
        _, i, d, h, j, e = best
        return rules, a, n, (i, d, h), t, b, j, e

    def turns(self):
        for rules, a, n, (i, d, h), t, b, j, e in self.relations:
            if a.ring:
                continue
            p = self.approach(a, i, d, h)
            out = self.net.out(b, j, e)
            for value, condition in rules:
                if value.startswith('no_'):
                    side = {'no_left_turn': 'left', 'no_right_turn': 'right', 'no_straight_on': 'straight', 'no_u_turn': 'u_turn'}.get(value)
                    if side:
                        self.forbid(p, side, out, b.name, condition, (b.id, e))
                elif value.startswith('only_'):
                    for w, k, f, g in self.net.exits(n):
                        angle = turn(g, h)
                        if (w.id, f) != (b.id, e) and abs(angle) <= 135 and abs(turn(g, out)) > 40:
                            self.forbid(p, side_of(angle), g, w.name, condition, (w.id, f))

    def forbid(self, a, side, out, name, condition, skip):
        if side != 'u_turn' and self.another_way(a, out, side, skip):
            self.stats['left out: there is a legal way in the same direction'] += 1
            return
        # Whoever signals left at a "no U-turn" sign probably just wants to turn left, if that is possible.
        left = side == 'u_turn' and any(-150 < turn(b, a.heading) < -35 for *_, b in self.legal(a.node, a.key[1]))
        if self.add(a, KINDS[side], side, out, name, condition, 1 if left else 0):
            self.stats['forbidden turns, ' + side + (', at certain times' if condition else '')] += 1

    def parking(self):
        found = []
        for w in self.net.ways.values():
            if w.tags:
                tags, turned = w.tags
                for side, kind, condition in parking_rules(tags):
                    if turned and side != 3:
                        side = 3 - side
                    found.append((w.name, kind, side, 0, w.oneway, condition, '', w.pts))
        return found


def streets(net, lists):
    """The rules the authorities published, placed on the map. An entry that cannot be placed for certain is not used."""
    found, missing = [], []
    today = time.strftime('%Y-%m-%d')
    for doc in lists:
        if not doc['valid_from'] <= today <= doc['use_until']:
            missing.append(f"{doc['number']}: out of date")
            continue
        s, w, n, e = (round(v * 1e6) for v in doc['area'])
        inside = [x for x in net.ways.values() if any(s <= la <= n and w <= lo <= e for la, lo in x.pts)]
        for r in doc['rules']:
            line = stretch(net, [x for x in inside if x.name.removeprefix('Đường ') == r['street']], r, inside)
            if line is None:
                missing.append(f"{doc['number']}: {r['street']}, {r.get('from')} - {r.get('to')}")
                continue
            for one_way, points in line:
                side = 3
                if 'heading' in r:  # only the side of those who drive in this direction
                    side = 2 if abs(turn(bearing(points[0], points[-1]), r['heading'])) < 90 else 1
                for houses, condition in ((1, r['odd']), (2, r['even'])) if 'odd' in r else ((0, r.get('when', '')),):
                    found.append((r['street'], 2 if r['rule'] == 'no_stopping' else 1, side, houses, one_way, condition, doc['number'], points))
    return found, missing


def stretch(net, ways, r, inside):
    """The part of a street between two others: [(one-way, points)]."""
    if not ways:
        return None
    if 'from' not in r:
        return [(w.oneway, w.pts) for w in ways]
    def crossing(name):
        cross = [w for w in inside if w.name.removeprefix('Đường ') == name]
        shared = {n for w in cross for n in w.nodes}
        found = {n for w in ways for n in w.nodes if n in shared}
        # Joined by a few metres of nameless road, as at a roundabout.
        return found or {n for w in ways for n, p in zip(w.nodes, w.pts) if any(off_line(p, a, b) < 30 for c in cross for a, b in zip(c.pts, c.pts[1:]))}
    start, goal = crossing(r['from']), crossing(r['to'])
    if not start or not goal or start & goal:
        return None
    # Walk along the street itself, the shortest way from one crossing to the other.
    links = defaultdict(list)
    for w in ways:
        for i in range(len(w.nodes) - 1):
            step = distance(w.pts[i], w.pts[i + 1])
            links[w.nodes[i]].append((w.nodes[i + 1], step, w, i))
            links[w.nodes[i + 1]].append((w.nodes[i], step, w, i))
    queue, came, tie = [(0, k, n, None) for k, n in enumerate(sorted(start))], {}, len(start)
    heapq.heapify(queue)
    while queue:
        walked, _, n, before = heapq.heappop(queue)
        if n in came:
            continue
        came[n] = before
        if n in goal:
            break
        for m, step, w, i in links[n]:
            if m not in came:
                tie += 1
                heapq.heappush(queue, (walked + step, tie, m, (n, w, i)))
    else:
        return None
    used = defaultdict(set)
    while came[n]:
        n, w, i = came[n]
        used[w.id].add(i)
    return [(net.ways[k].oneway, net.ways[k].pts[min(i):max(i) + 2]) for k, i in sorted(used.items())]


def lonely(net, stats):
    """The parts of one-way streets where a car that goes the other way can only be on that street."""
    pieces = []
    for w in net.ways.values():
        for d, condition in oneway_rules(w):
            if w.ring or w.closed:
                continue
            line = w.pts[::d]
            for a, b in zip(line, line[1:]):
                n = max(1, round(distance(a, b) / 30))
                for k in range(n):
                    p, q = [(round(a[0] + (b[0] - a[0]) * t / n), round(a[1] + (b[1] - a[1]) * t / n)) for t in (k, k + 1)]
                    pieces.append((w, condition, p, q))
    middle = [((p[0] + q[0]) // 2, (p[1] + q[1]) // 2) for _, _, p, q in pieces]
    around = Segments(net.ways.values(), middle)
    found, last = [], None
    for (w, condition, p, q), m in zip(pieces, middle):
        # Its own other half counts too, some streets with two carriageways are drawn in one go.
        if around.drivable(m, turn(bearing(p, q) + 180, 0), 32, ()):
            last = None
        elif last and last[0] is w and last[1] == condition and last[2][-1] == p:
            last[2].append(q)
        else:
            last = (w, condition, [p, q])
            found.append(last)
    found = [(w.name, c, simplify(pts, 2)) for w, c, pts in found if sum(distance(a, b) for a, b in zip(pts, pts[1:])) >= 45]
    stats['stretches where driving the wrong way is certain'] = len(found)
    return found


def build(ways, relations, lights, official):
    b = Builder(ways, relations)
    b.turns()
    b.one_way_streets()
    used = [a for a in b.approaches.values() if a.exits]
    spots = [a.spot(min(40, a.length / 2)) for a in used]
    around = Segments(ways, [p for p, _ in spots])
    # Two roads side by side in the same direction, such as main and service lanes: no telling on which one the car is.
    clear = [a for a, (p, h) in zip(used, spots) if not around.drivable(p, h, 14, a.ways)]
    b.stats['junction approaches'] = len(clear)
    b.stats['left out: another road right beside it'] = len(used) - len(clear)
    parking, (listed, missing) = b.parking(), streets(b.net, official)
    b.stats['parking rules, OpenStreetMap'], b.stats['parking rules, authorities'] = len(parking), len(listed)
    out = defaultdict(list)

    def put(points, head, tail=b''):
        for y, x in cells.touched(points):
            out[y * 10000 + x].append(head + cells.line(points, (y * cells.CELL, x * cells.CELL)) + tail)
    for a in clear:
        tail = cells.varint(len(a.exits)) + b''.join(bytes(e[:4]) + cells.text(e[4]) + cells.text(e[5]) for e in sorted(a.exits))
        put(simplify(a.points, 1.5), b'\1' + cells.text(a.name), tail)
    for name, condition, points in lonely(b.net, b.stats):
        put(points, b'\2' + cells.text(name) + cells.text(condition))
    for name, kind, side, houses, one_way, condition, source, points in parking + listed:
        put(simplify(points, 1.5), b'\3' + cells.text(name) + bytes((kind, side, houses, one_way)) + cells.text(condition) + cells.text(source))
    for la, lo in lights:
        y, x = la // cells.CELL, lo // cells.CELL
        out[y * 10000 + x].append(b'\4' + cells.zigzag(la - y * cells.CELL) + cells.zigzag(lo - x * cells.CELL))
    # Sorted, so that a cell nobody edited gives the same bytes tomorrow.
    return {k: b''.join(sorted(v)) for k, v in out.items()}, b.stats, missing


def authorities():
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'parking_vn.json'), encoding='utf-8') as f:
        return json.load(f)['documents']


def main(src, out):
    began, official = time.time(), authorities()
    ways, relations, lights, stamp = read(src, [d['area'] for d in official])
    content, stats, missing = build(ways, relations, lights, official)
    size = cells.write(out, 'RULE', VERSION, stamp, content)
    for k, n in sorted(stats.items()):
        print(f'{n:8} {k}')
    for m in missing:
        print('not placed:', m)
    print(f"{len(content)} cells, {size / 1e6:.2f} MB, data of {time.strftime('%Y-%m-%d', time.gmtime(stamp))}, {time.time() - began:.0f} s")


if __name__ == '__main__':
    main(*sys.argv[1:3])
