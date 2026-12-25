"""Decides whether a freshly packed file may replace yesterday's. Exits with an error when something looks wrong.

    python check.py new.bin [old.bin]

Nobody looks at the result of the nightly run, so a broken download, a bug or a mass deletion on the map has to be caught
here. The cars keep yesterday's file then, which is the safe outcome.
"""
import struct
import sys
import time
import zlib
from collections import Counter

from cells import CELL, ENTRY, HEADER

MIN_CELLS = {'ROAD': 10_000, 'RULE': 1_500}
VERSIONS = {'ROAD': 1, 'RULE': 1}


class Bad(Exception):
    pass


class Reader:
    def __init__(self, b):
        self.b, self.i = b, 0

    def byte(self):
        self.i += 1
        return self.b[self.i - 1]

    def varint(self):
        r = s = 0
        while True:
            k = self.byte()
            r |= (k & 127) << s
            if k < 128:
                return r
            s += 7

    def zigzag(self):
        v = self.varint()
        return v >> 1 ^ -(v & 1)

    def text(self):
        n = self.varint()
        self.i += n
        if self.i > len(self.b):
            raise IndexError
        return self.b[self.i - n:self.i].decode()

    def line(self, corner):
        la, lo = corner
        n = self.varint()
        if n < 2:
            raise Bad('a line with less than two points')
        for _ in range(n):
            la, lo = la + self.zigzag(), lo + self.zigzag()
            if not (7_000_000 < la < 24_500_000 and 101_000_000 < lo < 118_000_000):
                raise Bad(f'a point outside Vietnam: {la / 1e6}, {lo / 1e6}')


def records(kind, content, key):
    """Counts what is in a cell, by walking through it like the app does."""
    r, corner, found = Reader(content), (key // 10_000 * CELL, key % 10_000 * CELL), Counter()
    while r.i < len(content):
        if kind == 'ROAD':
            r.i += 5
            r.text(), r.text(), r.text()
            r.line(corner)
            found['roads'] += 1
            continue
        t = r.byte()
        if t == 1:
            r.text()
            r.line(corner)
            for _ in range(r.varint()):
                r.i += 4
                r.text(), r.text()
                found['exits'] += 1
        elif t == 2:
            r.text(), r.text()
            r.line(corner)
            found['one-way stretches'] += 1
        elif t == 3:
            r.text()
            r.i += 4
            r.text(), r.text()
            r.line(corner)
            found['parking rules'] += 1
        elif t == 4:
            r.zigzag(), r.zigzag()
            found['lights'] += 1
        else:
            raise Bad(f'unknown record {t}')
    if r.i != len(content):
        raise Bad('a cell ends in the middle of a record')
    return found


def load(path):
    """Kind, time, {key: checksum}, totals. Every byte of the file is read and checked."""
    with open(path, 'rb') as f:
        b = f.read()
    try:
        magic, kind, version, _, stamp, count = HEADER.unpack_from(b)
        kind = kind.decode()
        if magic != b'VDP2' or version != VERSIONS.get(kind):
            raise Bad('not a map pack of a known version')
        sums, totals, last, end = {}, Counter(), -1, HEADER.size + ENTRY.size * count
        for i in range(count):
            key, offset, length, crc = ENTRY.unpack_from(b, HEADER.size + ENTRY.size * i)
            if key <= last or offset != end or offset + length > len(b):
                raise Bad('the index is damaged')
            content = zlib.decompress(b[offset:offset + length], -15)
            if zlib.crc32(content) != crc:
                raise Bad(f'cell {key} has a wrong checksum')
            totals += records(kind, content, key)
            totals['bytes'] += len(content)
            sums[key], last, end = crc, key, offset + length
        if end != len(b):
            raise Bad('something is left over at the end')
    except (IndexError, UnicodeDecodeError, struct.error, zlib.error) as e:
        raise Bad(f'damaged: {e!r}') from e
    return kind, stamp, sums, totals


def compare(new, old=None, now=None):
    """One line about the difference. Raises Bad when the new pack must not be published."""
    kind, stamp, sums, totals = new
    if len(sums) < MIN_CELLS[kind]:
        raise Bad(f'only {len(sums)} cells')
    if stamp > (now or time.time()) + 86_400:
        raise Bad('the data comes from the future')
    if not old:
        return f"{kind} {time.strftime('%Y-%m-%d', time.gmtime(stamp))}, {len(sums)} cells, first of its kind"
    if old[0] != kind:
        raise Bad('compared with another kind of pack')
    if stamp < old[1]:
        raise Bad('older than what is published')
    changed = sum(old[2].get(k) != c for k, c in sums.items()) + sum(k not in sums for k in old[2])
    # Measured: 100 of 15,321 road cells change in a day, 3,710 in a month. Leave room for several months without a run.
    if changed > 0.6 * len(old[2]):
        raise Bad(f'{changed} of {len(old[2])} cells changed')
    for what, n in old[3].items():
        if n >= 200 and not 0.93 * n < totals[what] < 1.25 * n:
            raise Bad(f'{what}: {n} before, {totals[what]} now')
    return f"{kind} {time.strftime('%Y-%m-%d', time.gmtime(stamp))}, {len(sums)} cells, {changed} changed, " + ', '.join(f'{n} {k}' for k, n in sorted(totals.items()))


if __name__ == '__main__':
    try:
        print(compare(*(load(p) for p in sys.argv[1:3])))
    except Bad as bad:
        sys.exit(f'{sys.argv[1]}: {bad}')
