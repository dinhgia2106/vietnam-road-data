"""The file layout shared by the map packs, made so that a car can fetch only the parts that changed since yesterday.

All integers are little-endian:
  "VDP2", kind (4 letters, such as "RULE"), content version (u16), 0 (u16), time of the source data (u32, unix seconds),
  cell count (u32), then per cell, sorted by key: key (u32), offset (u32), length (u32), CRC-32 of the cell before
  compression (u32). After that the cells, each deflated by itself.
A cell is 0.04 degrees wide, key = row * 10000 + column. The checksum covers the content and not the compressed bytes, so
packing the same data with another zlib does not make every cell look new.
"""
import struct
import zlib

CELL = 40000  # 0.04 degrees, in 1e-6 degrees
HEADER, ENTRY = struct.Struct('<4s4sHHII'), struct.Struct('<IIII')


def varint(n):
    b = bytearray()
    while n > 127:
        b.append(n & 127 | 128)
        n >>= 7
    b.append(n)
    return bytes(b)


def zigzag(n):
    return varint(n * 2 if n >= 0 else -n * 2 - 1)


def text(s):
    b = s.encode()
    return varint(len(b)) + b


def line(points, corner):
    """Point count, then each point as the difference from the one before, the first one from the cell corner."""
    b = bytearray(varint(len(points)))
    for p in points:
        b += zigzag(p[0] - corner[0]) + zigzag(p[1] - corner[1])
        corner = p
    return bytes(b)


def touched(points):
    """The cells a line may pass through, as (row, column)."""
    la, lo = [p[0] for p in points], [p[1] for p in points]
    return [(y, x) for y in range(min(la) // CELL, max(la) // CELL + 1) for x in range(min(lo) // CELL, max(lo) // CELL + 1)]


def write(path, kind, version, time, cells):
    """`cells`: key -> content before compression. Returns the size of the file."""
    index, blocks, offset = [], [], HEADER.size + ENTRY.size * len(cells)
    for k in sorted(cells):
        z = zlib.compressobj(9, zlib.DEFLATED, -15)
        b = z.compress(bytes(cells[k])) + z.flush()
        index.append(ENTRY.pack(k, offset, len(b), zlib.crc32(bytes(cells[k]))))
        blocks.append(b)
        offset += len(b)
    with open(path, 'wb') as f:
        f.write(HEADER.pack(b'VDP2', kind.encode(), version, 0, time, len(cells)) + b''.join(index) + b''.join(blocks))
    return offset
