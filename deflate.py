# Writes a real gzip file: LZ77 matching, then Huffman coding, then the DEFLATE bit layout.
# Run: python deflate.py FILE [-o OUT] [-1..-9] [--stored|--fixed|--dynamic], -d FILE.gz to read one back, -c for stdout, -z [--dict FILE] for zlib.
import heapq
import os
import struct
import sys
import zlib
from collections import Counter

WINDOW = 32768
MIN_MATCH, MAX_MATCH = 3, 258
# How many earlier starts to remember per three-byte key. DOCS.md has the measurements.
CHAIN = 64
# Levels as gzip's -1 to -9: how far back each search looks, and whether it tries the next byte
# too. 6, the default, is what CHAIN was chosen as; DOCS.md has what each one costs and saves.
LEVELS = {1: (4, False), 2: (8, False), 3: (16, False), 4: (16, True), 5: (32, True),
          6: (CHAIN, True), 7: (128, True), 8: (256, True), 9: (1024, True)}
TOO_FAR = 4096

# Lengths 3..258 are coded as symbols 257..285, each with a base and some extra bits.
LENGTH_CODES = [(257, 3, 0), (258, 4, 0), (259, 5, 0), (260, 6, 0), (261, 7, 0), (262, 8, 0), (263, 9, 0), (264, 10, 0),
                (265, 11, 1), (266, 13, 1), (267, 15, 1), (268, 17, 1), (269, 19, 2), (270, 23, 2), (271, 27, 2),
                (272, 31, 2), (273, 35, 3), (274, 43, 3), (275, 51, 3), (276, 59, 3), (277, 67, 4), (278, 83, 4),
                (279, 99, 4), (280, 115, 4), (281, 131, 5), (282, 163, 5), (283, 195, 5), (284, 227, 5), (285, 258, 0)]
# Distances 1..32768 are codes 0..29, same idea.
DISTANCE_CODES = [(0, 1, 0), (1, 2, 0), (2, 3, 0), (3, 4, 0), (4, 5, 1), (5, 7, 1), (6, 9, 2), (7, 13, 2), (8, 17, 3),
                  (9, 25, 3), (10, 33, 4), (11, 49, 4), (12, 65, 5), (13, 97, 5), (14, 129, 6), (15, 193, 6),
                  (16, 257, 7), (17, 385, 7), (18, 513, 8), (19, 769, 8), (20, 1025, 9), (21, 1537, 9), (22, 2049, 10),
                  (23, 3073, 10), (24, 4097, 11), (25, 6145, 11), (26, 8193, 12), (27, 12289, 12), (28, 16385, 13),
                  (29, 24577, 13)]
CODE_LENGTH_ORDER = [16, 17, 18, 0, 8, 7, 9, 6, 10, 5, 11, 4, 12, 3, 13, 2, 14, 1, 15]
FIXED_LIT_LENGTHS = {s: (8 if s < 144 else 9 if s < 256 else 7 if s < 280 else 8) for s in range(288)}
FIXED_DIST_LENGTHS = {s: 5 for s in range(32)}  # 30 and 31 are in the code but never valid


class BitWriter:
    # DEFLATE fills each byte from its low end, but Huffman codes are written high bit first.
    def __init__(self):
        self.out = bytearray()
        self.bits = 0
        self.count = 0

    def write(self, value, n):
        self.bits |= (value & ((1 << n) - 1)) << self.count
        self.count += n
        while self.count >= 8:
            self.out.append(self.bits & 0xFF)
            self.bits >>= 8
            self.count -= 8

    def write_code(self, code, n):
        for i in range(n - 1, -1, -1):
            self.write((code >> i) & 1, 1)

    def align(self):
        if self.count:
            self.out.append(self.bits & 0xFF)
            self.bits = self.count = 0


def code_for(table, value):
    for symbol, base, extra in reversed(table):
        if value >= base:
            return symbol, value - base, extra
    raise ValueError(value)


def lz77(data, chain_limit=CHAIN, lazy=True, start=0):
    # Longest match in the last 32 KiB, found by hashing the next three bytes. The bytes before
    # start are a preset dictionary: matched against, never sent.
    heads, tokens, i = {}, [], start

    def remember(pos):
        key = bytes(data[pos:pos + MIN_MATCH])
        if len(key) == MIN_MATCH:
            chain = heads.setdefault(key, [])
            chain.insert(0, pos)
            del chain[chain_limit:]

    def longest(at):
        best_len, best_dist = 0, 0
        for candidate in heads.get(bytes(data[at:at + MIN_MATCH]), ()):
            dist = at - candidate
            if dist > WINDOW:
                break
            length = 0
            while length < MAX_MATCH and at + length < len(data) and data[candidate + length] == data[at + length]:
                length += 1
            if length > best_len:
                best_len, best_dist = length, dist
                if length == MAX_MATCH:
                    break
        # A three-byte match from far back costs more bits than three literals, so zlib
        # refuses it, and so does this.
        if best_len == MIN_MATCH and best_dist > TOO_FAR:
            return 0, 0
        return best_len, best_dist

    for pos in range(max(0, start - WINDOW), start):
        remember(pos)
    while i < len(data):
        best_len, best_dist = longest(i)
        remember(i)
        # Lazy matching, as gzip does: if a match starting one byte later is longer, emit
        # this byte as a literal and take that one instead.
        if lazy and MIN_MATCH <= best_len < MAX_MATCH and longest(i + 1)[0] > best_len:
            tokens.append(data[i])
            i += 1
            continue
        if best_len >= MIN_MATCH:
            tokens.append((best_len, best_dist))
            for j in range(i + 1, i + best_len):
                remember(j)
            i += best_len
        else:
            tokens.append(data[i])
            i += 1
    return tokens


def huffman_lengths(counts):
    heap = [[weight, i, {symbol: 0}] for i, (symbol, weight) in enumerate(sorted(counts.items()))]
    heapq.heapify(heap)
    nxt = len(heap)
    while len(heap) > 1:
        w1, _, a = heapq.heappop(heap)
        w2, _, b = heapq.heappop(heap)
        merged = {s: d + 1 for s, d in list(a.items()) + list(b.items())}
        heapq.heappush(heap, [w1 + w2, nxt, merged])
        nxt += 1
    return heap[0][2]


def lengths_from(counts, limit):
    # A Huffman tree is always complete, which zlib requires of every code. When it is too
    # deep, the counts are flattened and the tree rebuilt, rather than trimming it after.
    if not counts:
        return {}
    if len(counts) == 1:
        return {next(iter(counts)): 1}
    while True:
        lengths = huffman_lengths(counts)
        if max(lengths.values()) <= limit:
            return lengths
        counts = {symbol: (count + 1) // 2 for symbol, count in counts.items()}


def canonical(lengths):
    # Same lengths always give the same codes: shorter first, then by symbol.
    codes, code, prev = {}, 0, 0
    for symbol in sorted(lengths, key=lambda s: (lengths[s], s)):
        code <<= lengths[symbol] - prev
        codes[symbol] = code
        code += 1
        prev = lengths[symbol]
    return codes


def run_lengths(table):
    # The code tables are themselves compressed: 16 repeats the last length, 17 and 18 are runs of zeros.
    out, i = [], 0
    while i < len(table):
        value = table[i]
        run = 1
        while i + run < len(table) and table[i + run] == value and run < 138:
            run += 1
        if value == 0 and run >= 3:
            out.append((17, run - 3, 3) if run <= 10 else (18, min(run, 138) - 11, 7))
            i += min(run, 138 if run > 10 else 10)
        elif run >= 4 and i > 0 and table[i - 1] == value:
            repeat = min(run, 6)
            out.append((16, repeat - 3, 2))
            i += repeat
        else:
            out.append((value, 0, 0))
            i += 1
    return out


def deflate(data, mode="auto", level=6, dictionary=b""):
    if level not in LEVELS:
        raise ValueError(f"the level is 1 to 9, not {level}")
    w = BitWriter()
    if mode == "stored":
        write_stored(w, data, True)
        return bytes(w.out)
    tokens = lz77(dictionary[-WINDOW:] + data, *LEVELS[level], start=len(dictionary[-WINDOW:]))
    if mode == "auto":
        plan = split(tokens)
    else:
        plan = [(len(tokens), mode)]
    start, at = 0, 0
    for n, (end, kind) in enumerate(plan):
        size = sum(1 if isinstance(t, int) else t[0] for t in tokens[start:end])
        write_block(w, tokens[start:end], data[at:at + size], kind, n == len(plan) - 1)
        start, at = end, at + size
    w.align()
    return bytes(w.out)


def write_stored(w, data, final):
    pieces = [data[s:s + 65535] for s in range(0, len(data), 65535)] or [b""]
    for n, piece in enumerate(pieces):
        w.write(1 if final and n == len(pieces) - 1 else 0, 1)
        w.write(0, 2)
        w.align()
        w.out += struct.pack("<HH", len(piece), len(piece) ^ 0xFFFF) + piece


def counts_of(tokens):
    # Symbol counts and extra bits: everything a block's size depends on, and they add across blocks.
    lit_counts, dist_counts, extra, size = Counter(), Counter(), 0, 0
    for token in tokens:
        if isinstance(token, int):
            lit_counts[token] += 1
            size += 1
        else:
            length, dist = token
            symbol, _, length_bits = code_for(LENGTH_CODES, length)
            lit_counts[symbol] += 1
            dist_symbol, _, dist_bits = code_for(DISTANCE_CODES, dist)
            dist_counts[dist_symbol] += 1
            extra += length_bits + dist_bits
            size += length
    return lit_counts, dist_counts, extra, size


def dynamic_tables(lit_counts, dist_counts):
    # The code lengths for a dynamic block, and the run-length coded header that carries them.
    lit_lengths = lengths_from(lit_counts + Counter({256: 1}), 15)
    dist_lengths = lengths_from(dist_counts, 15) or {0: 1}
    hlit = max(max(lit_lengths), 256) + 1
    hdist = max(dist_lengths) + 1
    items = run_lengths([lit_lengths.get(s, 0) for s in range(hlit)] + [dist_lengths.get(s, 0) for s in range(hdist)])
    cl_lengths = lengths_from(Counter(symbol for symbol, _, _ in items), 7)
    hclen = max(4, max((i + 1 for i, s in enumerate(CODE_LENGTH_ORDER) if cl_lengths.get(s)), default=4))
    return lit_lengths, dist_lengths, hlit, hdist, hclen, items, cl_lengths


def block_bits(counts):
    # The cheapest block type for these counts and its size in bits, worked out without writing it.
    lit_counts, dist_counts, extra, size = counts
    lit_lengths, dist_lengths, _, _, hclen, items, cl_lengths = dynamic_tables(lit_counts, dist_counts)
    body = lambda lit, dist: (sum(n * lit[s] for s, n in lit_counts.items()) + lit[256]
                              + sum(n * dist[s] for s, n in dist_counts.items()) + extra)
    dynamic = 17 + 3 * hclen + sum(cl_lengths[s] + bits for s, _, bits in items) + body(lit_lengths, dist_lengths)
    fixed = 3 + body(FIXED_LIT_LENGTHS, FIXED_DIST_LENGTHS)
    stored = max(1, -(-size // 65535)) * 40 + 8 * size  # 3 header bits, up to 7 to the byte, 4 bytes of lengths
    return min((stored, "stored"), (fixed, "fixed"), (dynamic, "dynamic"))


def split(tokens, step=2048):
    # Grows each block a step of tokens at a time while one set of tables is cheaper than two, and starts a
    # new block where the text changes enough that it is not. Returns (end token, block type) for each block.
    plan, block = [], None
    for start in range(0, max(len(tokens), 1), step):
        piece = counts_of(tokens[start:start + step])
        if block is not None:
            joined = tuple(a + b for a, b in zip(block, piece))
            if block_bits(joined)[0] <= block_bits(block)[0] + block_bits(piece)[0]:
                block = joined
                continue
            plan.append((start, block_bits(block)[1]))
        block = piece
    plan.append((len(tokens), block_bits(block)[1]))
    return plan


def write_block(w, tokens, data, mode, final):
    if mode == "stored":
        write_stored(w, data, final)
        return
    lit_counts, dist_counts, _, _ = counts_of(tokens)
    if mode == "fixed":
        lit_lengths, dist_lengths = FIXED_LIT_LENGTHS, FIXED_DIST_LENGTHS
        w.write(int(final), 1)
        w.write(1, 2)
    else:
        lit_lengths, dist_lengths, hlit, hdist, hclen, items, cl_lengths = dynamic_tables(lit_counts, dist_counts)
        w.write(int(final), 1)
        w.write(2, 2)
        w.write(hlit - 257, 5)
        w.write(hdist - 1, 5)
        w.write(hclen - 4, 4)
        for s in CODE_LENGTH_ORDER[:hclen]:
            w.write(cl_lengths.get(s, 0), 3)
        cl_codes = canonical(cl_lengths)
        for symbol, extra, extra_bits in items:
            w.write_code(cl_codes[symbol], cl_lengths[symbol])
            if extra_bits:
                w.write(extra, extra_bits)

    lit_codes, dist_codes = canonical(lit_lengths), canonical(dist_lengths)
    for token in tokens:
        if isinstance(token, int):
            w.write_code(lit_codes[token], lit_lengths[token])
        else:
            length, dist = token
            symbol, extra, extra_bits = code_for(LENGTH_CODES, length)
            w.write_code(lit_codes[symbol], lit_lengths[symbol])
            if extra_bits:
                w.write(extra, extra_bits)
            symbol, extra, extra_bits = code_for(DISTANCE_CODES, dist)
            w.write_code(dist_codes[symbol], dist_lengths[symbol])
            if extra_bits:
                w.write(extra, extra_bits)
    w.write_code(lit_codes[256], lit_lengths[256])


def gzip_bytes(data, name=None, mode="auto", level=6, mtime=0):
    # The XFL byte tells a reader the file was made for size (2) or for speed (4), as gzip -9 and -1 set it.
    xfl = 2 if level == 9 else 4 if level == 1 else 0
    header = struct.pack("<BBBBIBB", 0x1F, 0x8B, 8, 8 if name else 0, mtime & 0xFFFFFFFF, xfl, 3)
    if name:
        # RFC 1952 says Latin-1; a name it cannot spell goes as UTF-8, the bytes gzip on Linux writes.
        try: header += name.encode("latin-1") + b"\0"
        except UnicodeEncodeError: header += name.encode() + b"\0"
    return header + deflate(data, mode, level) + struct.pack("<II", zlib.crc32(data), len(data) & 0xFFFFFFFF)


def zlib_bytes(data, mode="auto", level=6, dictionary=b""):
    # RFC 1950: two header bytes that are a multiple of 31, the dictionary's Adler-32 if there is
    # one, the DEFLATE stream, then the data's Adler-32, all big-endian. FLEVEL is set as zlib sets it.
    flevel = 0 if level == 1 else 1 if level < 6 else 2 if level == 6 else 3
    flg = flevel << 6 | (0x20 if dictionary else 0)
    flg |= 31 - (0x78 << 8 | flg) % 31
    head = bytes([0x78, flg]) + (struct.pack(">I", zlib.adler32(dictionary)) if dictionary else b"")
    return head + deflate(data, mode, level, dictionary) + struct.pack(">I", zlib.adler32(data))


def unzlib(data, dictionary=None):
    if len(data) < 2 or data[0] & 15 != 8 or data[0] >> 4 > 7 or (data[0] << 8 | data[1]) % 31:
        raise ValueError("not a zlib stream")
    pos = 2
    if data[1] & 0x20:
        if len(data) < 6:
            raise ValueError("the stream ends early")
        wanted = struct.unpack(">I", data[2:6])[0]
        if dictionary is None:
            raise ValueError(f"the stream needs a preset dictionary, the one with Adler-32 {wanted:08x}")
        if zlib.adler32(dictionary) != wanted:
            raise ValueError(f"the stream needs the dictionary with Adler-32 {wanted:08x}, not {zlib.adler32(dictionary):08x}")
        pos = 6
    out, pos = inflate(data, pos, history=(dictionary or b"")[-WINDOW:])
    if len(data) < pos + 4:
        raise ValueError("the stream ends early")
    if struct.unpack(">I", data[pos:pos + 4])[0] != zlib.adler32(out):
        raise ValueError("the Adler-32 in the trailer does not match the data")
    if pos + 4 != len(data):
        raise ValueError(f"bytes after the zlib stream at offset {pos + 4}")
    return out


class BitReader:
    # The mirror of BitWriter: values come off each byte from its low end.
    def __init__(self, data, pos=0):
        self.data, self.pos, self.bit = data, pos, 0

    def peek(self, n):
        # The next n bits (15 at most), zero past the end; skip() checks they were really there.
        chunk = int.from_bytes(self.data[self.pos:self.pos + 4], "little")
        return (chunk >> self.bit) & ((1 << n) - 1)

    def skip(self, n):
        at = self.pos * 8 + self.bit + n
        if at > len(self.data) * 8:
            raise ValueError("the stream ends early")
        self.pos, self.bit = at >> 3, at & 7

    def read(self, n):
        value = self.peek(n)
        self.skip(n)
        return value

    def align(self):
        if self.bit:
            self.pos, self.bit = self.pos + 1, 0


def decoder(lengths):
    # Lengths alone rebuild the codes, as canonical() made them; more codes than fit is corrupt.
    lengths = {s: n for s, n in lengths.items() if n}
    room = (1 << 15) - sum(1 << (15 - n) for n in lengths.values())
    if room < 0:
        raise ValueError("a code has more symbols than its lengths leave room for")
    # zlib's rule: unused room is corrupt too, unless the code is empty or one symbol of one bit.
    if room and lengths and max(lengths.values()) != 1:
        raise ValueError("a code leaves room for symbols it does not define")
    # A table indexed by the next `bits` bits as they come off the stream. Codes are sent high
    # bit first into bytes filled from the low end, so each code sits in it reversed.
    bits = max(lengths.values(), default=1)
    table = [None] * (1 << bits)
    for s, code in canonical(lengths).items():
        n = lengths[s]
        reversed_code = int(f"{code:0{n}b}"[::-1], 2)
        for rest in range(0, 1 << bits, 1 << n):
            table[reversed_code | rest] = (s, n)
    return table, bits


def read_symbol(r, decode):
    # One lookup for the whole code, then only its own length is used up.
    table, bits = decode
    entry = table[r.peek(bits)]
    if entry is None:
        raise ValueError("no code matches these bits")
    r.skip(entry[1])
    return entry[0]


def read_tables(r):
    hlit, hdist, hclen = r.read(5) + 257, r.read(5) + 1, r.read(4) + 4
    if hlit > 286 or hdist > 30:
        raise ValueError("a table is longer than the format allows")
    cl_table = decoder({s: r.read(3) for s in CODE_LENGTH_ORDER[:hclen]})
    lengths = []
    while len(lengths) < hlit + hdist:
        symbol = read_symbol(r, cl_table)
        if symbol < 16:
            lengths.append(symbol)
        elif symbol == 16:
            if not lengths:
                raise ValueError("a repeat with nothing before it to repeat")
            lengths += [lengths[-1]] * (3 + r.read(2))
        else:
            lengths += [0] * (3 + r.read(3) if symbol == 17 else 11 + r.read(7))
    if len(lengths) > hlit + hdist:
        raise ValueError("a run of code lengths goes past the end of the tables")
    if not lengths[256]:
        raise ValueError("the block has no end-of-block code")
    return decoder(dict(enumerate(lengths[:hlit]))), decoder(dict(enumerate(lengths[hlit:])))


def inflate(data, pos=0, history=b""):
    # Returns the bytes and where the stream ended, since a gzip trailer follows it. History is
    # a preset dictionary: matches may reach back into it, but it is not part of the output.
    r, out, final = BitReader(data, pos), bytearray(history), 0
    while not final:
        final, kind = r.read(1), r.read(2)
        if kind == 0:
            r.align()
            if r.pos + 4 > len(data):
                raise ValueError("the stream ends early")
            n, check = struct.unpack("<HH", data[r.pos:r.pos + 4])
            if n ^ check != 0xFFFF:
                raise ValueError("a stored block's length and its complement disagree")
            if r.pos + 4 + n > len(data):
                raise ValueError("the stream ends early")
            out += data[r.pos + 4:r.pos + 4 + n]
            r.pos += 4 + n
            continue
        if kind == 3:
            raise ValueError("block type 3 is reserved")
        lit, dist = (decoder(FIXED_LIT_LENGTHS), decoder(FIXED_DIST_LENGTHS)) if kind == 1 else read_tables(r)
        while (symbol := read_symbol(r, lit)) != 256:
            if symbol < 256:
                out.append(symbol)
                continue
            if symbol > 285:
                raise ValueError(f"length symbol {symbol} does not exist")
            _, base, extra = LENGTH_CODES[symbol - 257]
            length = base + r.read(extra)
            code = read_symbol(r, dist)
            if code > 29:
                raise ValueError(f"distance symbol {code} does not exist")
            _, base, extra = DISTANCE_CODES[code]
            distance = base + r.read(extra)
            if distance > len(out):
                raise ValueError("a match reaches back before the start of the data")
            # A match may overlap what it is writing (distance 1 is a run), so the copy is the last
            # `distance` bytes repeated until there are `length` of them.
            back = out[-distance:]
            out += back * (length // distance) + back[:length % distance]
    r.align()
    return bytes(out[len(history):]), r.pos


def stored_name(data):
    # The name in the first member's header (FNAME), cut to a bare file name, since a crafted one
    # such as ../../x would otherwise write outside the folder; None if there is no usable name.
    if len(data) < 10 or data[:3] != b"\x1f\x8b\x08" or not data[3] & 8:
        return None
    pos = 10
    if data[3] & 4:
        if len(data) < 12:
            return None
        pos += 2 + struct.unpack("<H", data[10:12])[0]
    end = data.find(b"\0", pos)
    raw = data[pos:end] if end >= 0 else b""
    # Valid UTF-8 is read as UTF-8 (gzip on Linux), anything else as the Latin-1 the RFC asks for.
    try: text = raw.decode("utf-8")
    except UnicodeDecodeError: text = raw.decode("latin-1")
    name = os.path.basename(text.replace("\\", "/"))
    return name if name not in ("", ".", "..") else None


def stored_mtime(data):
    # The modification time in the first member's header, in seconds, or None when it is 0 (not recorded).
    if len(data) < 10 or data[:3] != b"\x1f\x8b\x08":
        return None
    return struct.unpack("<I", data[4:8])[0] or None


def gunzip(data):
    # Gzip files joined end to end (cat a.gz b.gz) are one valid file, read as the parts joined.
    out, pos = b"", 0
    while True:
        part, pos = gunzip_member(data, pos)
        out += part
        # Zero bytes after the last member are padding, as tape and some writers leave; gzip ignores them too.
        if not data[pos:].strip(b"\0"):
            return out


def gunzip_member(data, pos):
    out, pos = inflate(data, gzip_header(data, pos))
    if len(data) < pos + 8:
        raise ValueError("the stream ends early")
    crc, size = struct.unpack("<II", data[pos:pos + 8])
    if crc != zlib.crc32(out) or size != len(out) & 0xFFFFFFFF:
        raise ValueError("the CRC or length in the trailer does not match the data")
    return out, pos + 8


def gzip_header(data, pos):
    # Where the deflate data starts, past the header that begins at pos.
    if data[pos:pos + 3] != b"\x1f\x8b\x08":
        raise ValueError("not a gzip file" if pos == 0 else f"bytes after the gzip data at offset {pos} are not another member")
    # The header is checked for length as it is read: a file cut short there is reported, not crashed on.
    if len(data) < pos + 10:
        raise ValueError("the stream ends early")
    start, flags, pos = pos, data[pos + 3], pos + 10
    if flags & 0xE0:
        raise ValueError(f"the header sets reserved flag bits 0x{flags & 0xE0:02X}")
    if flags & 4:
        if len(data) < pos + 2:
            raise ValueError("the stream ends early")
        pos += 2 + struct.unpack("<H", data[pos:pos + 2])[0]
    for bit in (8, 16):  # a file name, then a comment, each ending in a zero byte
        if flags & bit:
            end = data.find(b"\0", pos)
            if end < 0:
                raise ValueError("the stream ends early")
            pos = end + 1
    if flags & 2:
        # FHCRC: the low 16 bits of the CRC-32 of the header so far.
        if len(data) < pos + 2:
            raise ValueError("the stream ends early")
        if struct.unpack("<H", data[pos:pos + 2])[0] != zlib.crc32(data[start:pos]) & 0xFFFF:
            raise ValueError("the header CRC does not match the header")
        pos += 2
    return pos


if __name__ == "__main__":
    argv = sys.argv[1:]

    def value(flag):
        # Taken out of argv before the file names are gathered, so it is never read as one.
        if flag not in argv:
            return None
        if argv.index(flag) + 1 == len(argv):
            sys.exit(f"deflate: {flag} needs a value")
        return argv.pop(argv.index(flag) + 1)

    output = value("-o")
    dict_name = value("--dict")
    # A lone "-" is standard input, as gzip has it, and then the output goes to standard output.
    args = [a for a in argv if a == "-" or not a.startswith("-")]
    if not args:
        sys.exit("usage: python deflate.py FILE [-o OUT] [-1..-9] [--stored|--fixed|--dynamic] [-z [--dict FILE]], -d FILE.gz [-o OUT], -t FILE.gz ..., or -l FILE.gz ...; - as FILE is standard input")
    try:
        # --dict FILE: a preset dictionary, which only zlib streams (-z, as pigz -z) can carry.
        dictionary = open(dict_name, "rb").read() if dict_name else None
    except OSError as e:
        sys.exit(f"deflate: {e}")

    def read(name):
        return sys.stdin.buffer.read() if name == "-" else open(name, "rb").read()

    def unpack(raw):
        # Gzip by its magic number, anything else as zlib.
        return gunzip(raw) if raw[:2] == b"\x1f\x8b" else unzlib(raw, dictionary)

    if "-t" in argv:
        # As gzip -t: read each file all the way through, CRC included, and write nothing.
        bad = 0
        for name in args:
            try:
                print(f"{name}: OK, {len(unpack(read(name)))} bytes")
            except (OSError, ValueError) as e:
                print(f"{name}: {e}", file=sys.stderr)
                bad += 1
        sys.exit(1 if bad else 0)
    if "-l" in argv:
        # As gzip -l, from the header and the size in the last 4 bytes, without inflating; like gzip's,
        # that size is mod 4 GiB, and the ratio leaves out the header and trailer.
        print(f"{'compressed':>10} {'uncompressed':>12}  ratio  uncompressed_name")
        bad = 0
        for name in args:
            try:
                raw = read(name)
                body = len(raw) - gzip_header(raw, 0) - 8
                if body < 0:
                    raise ValueError("the stream ends early")
            except (OSError, ValueError) as e:
                print(f"{name}: {e}", file=sys.stderr)
                bad += 1
                continue
            size = struct.unpack("<I", raw[-4:])[0]
            ratio = 100 * (size - body) / size if size else 0
            shown = name.removesuffix(".gz")
            if "-N" in argv and stored_name(raw):
                shown = os.path.join(os.path.dirname(name), stored_name(raw))
            print(f"{len(raw):>10} {size:>12} {ratio:5.1f}%  {shown}")
        sys.exit(1 if bad else 0)
    def write(out, data):
        # As gzip: an existing output is kept unless -f says to replace it.
        if os.path.exists(out) and "-f" not in argv:
            sys.exit(f"deflate: {out} already exists; use -f to overwrite")
        try:
            open(out, "wb").write(data)
        except OSError as e:
            sys.exit(f"deflate: {out}: {e}")
    # Packing and -d read args[0] only, so a second file would be skipped without a word.
    if len(args) > 1:
        sys.exit(f"deflate: {'-d' if '-d' in argv else 'packing'} takes one file at a time, not {len(args)}; -t and -l take many")
    # -c, as gzip's: the bytes go to standard output and nothing else is printed, so it pipes.
    # "-o -" means standard output too, as in curl and tar, not a file named "-".
    to_stdout = "-c" in argv or output == "-" or args[0] == "-" and output is None
    if "-d" in argv:
        try:
            raw = read(args[0])
            data = unpack(raw)
        except (OSError, ValueError) as e:
            sys.exit(f"deflate: {args[0]}: {e}")
        out = output or args[0].removesuffix(".gz").removesuffix(".zz")
        # -N, as gzip's: name the output after the name stored inside the file, in the same folder.
        if "-N" in argv and "-o" not in argv and stored_name(raw):
            out = os.path.join(os.path.dirname(args[0]), stored_name(raw))
        if out == args[0] and not to_stdout:
            sys.exit("deflate: give -o, since the output would overwrite the input")
        if to_stdout:
            sys.exit(sys.stdout.buffer.write(data) and 0)
        write(out, data)
        # -N restores the time as well as the name, as gzip's does.
        if "-N" in argv and stored_mtime(raw):
            os.utime(out, (stored_mtime(raw),) * 2)
        sys.exit(print(f"{args[0]}: {len(data)} bytes to {out}"))
    mode = "stored" if "--stored" in argv else "fixed" if "--fixed" in argv else "dynamic" if "--dynamic" in argv else "auto"
    source = args[0]
    if dictionary is not None and "-z" not in argv:
        sys.exit("deflate: --dict needs -z, since a gzip file has nowhere to name its dictionary")
    out = output or source + (".zz" if "-z" in argv else ".gz")
    try:
        data = read(source)
    except OSError as e:
        sys.exit(f"deflate: {source}: {e}")
    level = next((int(a[1]) for a in argv if len(a) == 2 and a[0] == "-" and a[1] in "123456789"), 6)
    if "-z" in argv:
        packed = zlib_bytes(data, mode=mode, level=level, dictionary=dictionary or b"")
    else:
        # As gzip, the file's own modification time goes in the header; standard input has none.
        packed = gzip_bytes(data, name=None if source == "-" else source.replace("\\", "/").split("/")[-1], mode=mode, level=level,
                            mtime=0 if source == "-" else int(os.path.getmtime(source)))
    if to_stdout:
        sys.exit(sys.stdout.buffer.write(packed) and 0)
    write(out, packed)
    # Data that does not compress grows by the headers, and "-433% smaller" says that badly.
    change = 100 * (len(packed) / len(data) - 1) if data else 0
    print(f"{source}: {len(data)} -> {len(packed)} bytes ({abs(change):.1f}% {'larger' if change > 0 else 'smaller'}), {mode} blocks, level {level}")
