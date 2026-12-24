# Run: python test_deflate.py. What we write, someone else's code reads; what we read, theirs wrote.
import gzip
import io
import os
import random
import shutil
import struct
import subprocess
import sys
import zlib
from fractions import Fraction

import deflate

CASES = {
    "empty": b"",
    "one byte": b"a",
    "no repeats": bytes(range(256)),
    "one long run": b"x" * 70000,
    "repeating pair": b"ab" * 5000,
    "english": (b"the quick brown fox jumps over the lazy dog. " * 200),
    "own source": open(__file__, "rb").read() + open(deflate.__file__, "rb").read(),
    "far match": b"needle" + os.urandom(30000) + b"needle",
    "max length match": b"z" * 258 + b"q" + b"z" * 258,
    "random": bytes(random.randrange(256) for _ in range(20000)),
    # Text, noise, then text with other letters: one set of code tables suits none of the three parts.
    "text, noise, text": b"the quick brown fox jumps over the lazy dog. " * 300 + random.Random(1).randbytes(20000)
                         + bytes(random.Random(2).choices(b"QXZJKVW0123456789", k=20000)),
}


def check(label, data, mode):
    packed = deflate.gzip_bytes(data, name="t.bin", mode=mode)
    assert gzip.decompress(packed) == data, f"{label} ({mode}): gzip module read it back wrong"
    # zlib with a raw window decodes the DEFLATE stream alone, a second opinion on the bits.
    body = packed[len(b"\x1f\x8b\x08\x08\0\0\0\0\0\x03t.bin\0"):-8]
    assert zlib.decompressobj(-15).decompress(body) == data, f"{label} ({mode}): raw stream decoded wrong"
    return len(packed)


failures = 0
for label, data in CASES.items():
    sizes = {}
    for mode in ("stored", "fixed", "dynamic", "auto"):
        try:
            sizes[mode] = check(label, data, mode)
        except AssertionError as e:
            print("FAIL", e)
            failures += 1
    theirs = len(gzip.compress(data, 9))
    # Split into blocks of its own choosing, auto is never bigger than one block of any type, and can be smaller.
    assert sizes["auto"] <= min(sizes.values()), f"{label}: auto made {sizes['auto']}, one block made {min(sizes.values())}"
    # Compared without a stored file name, as gzip.compress writes none; with it, six bytes
    # of every row were the name "t.bin", not compression.
    ours = len(deflate.gzip_bytes(data))
    print(f"{label:18} {len(data):>7} bytes -> ours {ours:>7}  gzip -9 {theirs:>7}  "
          f"({100 * ours / theirs:.0f}% of theirs)")

# The splitter decides from prices it works out without writing; each must be the bits a block really takes.
for label, data in CASES.items():
    tokens = deflate.lz77(data)
    bits, kind = deflate.block_bits(deflate.counts_of(tokens))
    w = deflate.BitWriter()
    deflate.write_block(w, tokens, data, kind, True)
    assert bits == len(w.out) * 8 + w.count, (label, kind, bits, len(w.out) * 8 + w.count)
print("each block's price is the bits it takes")

# Each part of the mixed input gets a block of its own: the noise stored, mid-stream, and the rest with new tables.
mixed = CASES["text, noise, text"]
plan = deflate.split(deflate.lz77(mixed))
kinds = [kind for _, kind in plan]
assert "stored" in kinds[:-1] and kinds.count("dynamic") >= 2, plan
one_block = min(len(deflate.deflate(mixed, m)) for m in ("stored", "fixed", "dynamic"))
assert len(deflate.deflate(mixed)) < 0.95 * one_block, (len(deflate.deflate(mixed)), one_block)
print(f"the mixed input is split into {len(plan)} blocks ({', '.join(kinds)}), {len(deflate.deflate(mixed))} bytes against {one_block} as one")

# A three-byte repeat from more than 4096 bytes back costs more as a match than as three
# literals, so, as in zlib, it must not be taken; a nearer one still must be.
filler = bytes(b for b in random.Random(0).randbytes(6000) if b not in b"xyz")[:5000]
far = deflate.lz77(b"xyz" + filler + b"xyz")
assert not any(isinstance(t, tuple) and t[0] == 3 and t[1] > 4096 for t in far), "took a too-far 3-byte match"
near = deflate.lz77(b"xyz" + filler[:100] + b"xyz")
assert (3, 103) in near, "dropped a near 3-byte match"

# Every code must be complete, its lengths filling the tree exactly (a Kraft sum of 1):
# zlib rejects an incomplete one. Fibonacci counts build the deepest possible tree, so they
# always hit the depth limit, which is where the old trimming left codes incomplete.
fib = [1, 1]
while len(fib) < 25:
    fib.append(fib[-1] + fib[-2])
for limit, n in ((7, 19), (15, 25)):
    lengths = deflate.lengths_from(dict(enumerate(fib[:n])), limit)
    assert max(lengths.values()) <= limit, f"a code is longer than {limit} bits"
    assert sum(Fraction(1, 2 ** l) for l in lengths.values()) == 1, f"incomplete code at limit {limit}"

# The real gzip program, if it is installed, is the strictest reader there is.
sample = CASES["english"] + CASES["own source"]
open("sample.bin", "wb").write(sample)
open("sample.bin.gz", "wb").write(deflate.gzip_bytes(sample, name="sample.bin"))
try:
    proc = subprocess.run(["gzip", "-dc", "sample.bin.gz"], capture_output=True)
    assert proc.returncode == 0 and proc.stdout == sample, f"gzip said: {proc.stderr[:200]}"
    print("gzip -dc read our file back byte for byte")
except FileNotFoundError:
    print("gzip not installed, skipped that check")
finally:
    os.remove("sample.bin")
    os.remove("sample.bin.gz")

# The reading half, the other way round: our inflate on streams zlib wrote, at every level
# and with each strategy, so every block type and table shape zlib makes is read.
for label, data in CASES.items():
    for level in range(10):
        for strategy in (zlib.Z_DEFAULT_STRATEGY, zlib.Z_FIXED, zlib.Z_HUFFMAN_ONLY, zlib.Z_RLE):
            z = zlib.compressobj(level, zlib.DEFLATED, -15, 9, strategy)
            raw = z.compress(data) + z.flush()
            out, end = deflate.inflate(raw + b"trailer")
            assert out == data and end == len(raw), f"{label}: inflate misread level {level}, strategy {strategy}"
    assert deflate.gunzip(gzip.compress(data)) == data, f"{label}: gunzip misread gzip.compress"

# A header with every optional field: extra data, a name, a comment and a header CRC.
z = zlib.compressobj(6, zlib.DEFLATED, -15)
body = z.compress(b"fields") + z.flush()
header = b"\x1f\x8b\x08\x1e" + bytes(6) + b"\x03\x00abc" + b"name\0" + b"comment\0"
header += struct.pack("<H", zlib.crc32(header) & 0xFFFF)
fields = header + body + struct.pack("<II", zlib.crc32(b"fields"), 6)
# zlib checks the header CRC too, so it agrees this one is right.
assert deflate.gunzip(fields) == zlib.decompress(fields, 31) == b"fields"


# Broken input must be refused with a reason, not misread or crashed on.
def refused(stream, reason, read=deflate.inflate):
    try:
        read(stream)
    except ValueError as e:
        assert reason in str(e), f"wanted {reason!r}, got {e!r}"
        return
    raise AssertionError(f"accepted a stream that should fail with {reason!r}")


refused(b"\x07", "reserved")
refused(b"\x01\x05\x00\x00\x00hello", "complement")
refused(b"\x01\x05\x00\xfa\xffhel", "ends early")
# A fixed block whose first act is to copy 3 bytes from 1 back, before there are any.
w = deflate.BitWriter()
w.write(1, 1)
w.write(1, 2)
w.write_code(1, 7)
w.write_code(0, 5)
w.align()
refused(bytes(w.out), "reaches back")
good = gzip.compress(b"some data")
# The CRC and the length are checked apart: one bit off in either is enough.
refused(good[:-8] + bytes([good[-8] ^ 1]) + good[-7:], "trailer", deflate.gunzip)
refused(good[:-4] + bytes([good[-4] ^ 1]) + good[-3:], "trailer", deflate.gunzip)
# Three one-bit codes cannot exist: two use up every one-bit pattern there is.
refused({0: 1, 1: 1, 2: 1}, "more symbols", deflate.decoder)
refused(b"PK\x03\x04", "not a gzip", deflate.gunzip)
# Cut anywhere, header included, a gzip file is refused as ending early, never crashed on:
# the header fields were once read without checking they were all there.
full = header + body + struct.pack("<II", zlib.crc32(b"fields"), 6)
for cut in range(3, len(full)):
    refused(full[:cut], "ends early", deflate.gunzip)

# Members joined end to end are one file, as cat a.gz b.gz makes; Python's gzip agrees.
joined = gzip.compress(b"first, ") + gzip.compress(b"") + gzip.compress(CASES["english"])
assert deflate.gunzip(joined) == gzip.decompress(joined) == b"first, " + CASES["english"]
# Each member's trailer is checked, not only the last one's.
broken = bytearray(joined)
broken[len(gzip.compress(b"first, ")) - 8] ^= 1
refused(bytes(broken), "trailer", deflate.gunzip)
refused(joined + b"junk", "offset", deflate.gunzip)
# Zero padding after the last member is ignored, as Python's gzip and GNU gzip ignore it.
assert deflate.gunzip(joined + bytes(512)) == gzip.decompress(joined + bytes(512)) == b"first, " + CASES["english"]
refused(joined + bytes(3) + b"\x01", "offset", deflate.gunzip)
# A header CRC one bit off in either byte, and a reserved flag bit, are refused; zlib refuses them too.
for at, bit, reason in ((len(header) - 2, 1, "header CRC"), (len(header) - 1, 0x80, "header CRC"), (3, 0x20, "reserved flag")):
    bad = bytearray(fields)
    bad[at] ^= bit
    refused(bytes(bad), reason, deflate.gunzip)
    try:
        zlib.decompress(bytes(bad), 31)
        raise AssertionError(f"zlib accepted the {reason} change, so the test is wrong")
    except zlib.error:
        pass

# Cut short anywhere in its coded data, a stream must be refused, never decoded from the
# zeros a reader sees past the end. Each of the last 40 bytes is tried as the cut.
for level in (1, 9):
    whole = zlib.compressobj(level, zlib.DEFLATED, -15)
    whole = whole.compress(CASES["english"] + CASES["own source"]) + whole.flush()
    for cut in range(1, 41):
        refused(whole[:-cut], "ends early")

# Flipping random bits of a real stream may give garbage, but only ever a ValueError.
rng = random.Random(1)
raw = zlib.compress(CASES["own source"], 9)[2:-4]
for _ in range(300):
    bad = bytearray(raw)
    for _ in range(rng.randrange(1, 4)):
        bad[rng.randrange(len(bad))] ^= 1 << rng.randrange(8)
    try:
        deflate.inflate(bytes(bad))
    except ValueError:
        pass
# Codes zlib never writes, so these are built by hand, and zlib is still the judge of each one.
# Unused room in a code is corrupt unless the code is empty or one symbol of one bit.
for label, stream, reason in (
    ("one distance code of one bit, used", "0dc081000000008020d6fc253e0b", None),
    ("no distance code, literals only", "05c081080000000020d6fd258e", None),
    ("only the end-of-block code, one bit", "05c0810800000000207feb03", None),
    ("one distance code of two bits", "0dc081000000008020d6fc257e13", "leaves room"),
    ("two distance codes of two bits", "0dc1010100000040a0adfd3f0126", "leaves room"),
    ("a literal code with a gap", "05c081000000008020d6fc254e", "leaves room"),
    ("a header code with a gap", "05c031110000000090acfa977002", "leaves room"),
    ("the unused half of a one-bit distance code", "0dc081000000008020d6fc253e0f", "no code matches"),
    ("a match with no distance code", "0dc0810c0000008030d6fb4bd42c", "no code matches"),
    ("fixed distance symbol 30", "4b043e000000", "distance symbol 30 does not exist"),
    ("fixed distance symbol 31", "4b047e000000", "distance symbol 31 does not exist"),
):
    stream, theirs = bytes.fromhex(stream), zlib.decompressobj(-15)
    if reason is None:
        assert deflate.inflate(stream)[0] == theirs.decompress(stream) and theirs.eof, label
        continue
    refused(stream, reason)
    try:
        theirs.decompress(stream)
        raise AssertionError(f"zlib accepted {label}, so the test is wrong")
    except zlib.error:
        pass


# Broken dynamic-block headers. The code-length code is 0, 16, 17 and 18, two bits each,
# and each list is (symbol, extra value, extra bits) for 257 literal and 1 distance lengths.
def dynamic_header(runs, hlit=257, hdist=1):
    w = deflate.BitWriter()
    w.write(1, 1)
    w.write(2, 2)
    w.write(hlit - 257, 5)
    w.write(hdist - 1, 5)
    w.write(0, 4)
    for _ in range(4):
        w.write(2, 3)
    for symbol, extra, bits in runs:
        w.write_code({0: 0, 16: 1, 17: 2, 18: 3}[symbol], 2)
        w.write(extra, bits)
    w.align()
    return bytes(w.out) + bytes(8)


for label, stream, reason in (
    ("287 literal codes", dynamic_header([], hlit=287), "longer than the format"),
    ("31 distance codes", dynamic_header([], hdist=31), "longer than the format"),
    ("a repeat first", dynamic_header([(16, 0, 2)]), "nothing before it"),
    ("276 lengths for 258", dynamic_header([(18, 127, 7), (18, 127, 7)]), "past the end"),
    ("every length zero", dynamic_header([(18, 127, 7), (18, 109, 7)]), "no end-of-block"),
):
    refused(stream, reason)
    try:
        zlib.decompressobj(-15).decompress(stream)
        raise AssertionError(f"zlib accepted {label}, so the test is wrong")
    except zlib.error:
        pass
print("inflate read every stream zlib wrote, and refused the broken ones")

# -t from the command line, as gzip -t: OK for a good file, the reason for a bad or missing
# one, exit status 1 if any failed, and nothing written anywhere.
good_data = CASES["english"]
open("t-good.gz", "wb").write(gzip.compress(good_data))
open("t-cut.gz", "wb").write(gzip.compress(good_data)[:-20])
try:
    script = deflate.__file__
    both = subprocess.run([sys.executable, script, "-t", "t-good.gz", "t-cut.gz", "t-missing.gz"], capture_output=True, text=True)
    assert both.returncode == 1, both
    assert f"t-good.gz: OK, {len(good_data)} bytes" in both.stdout, both.stdout
    # Reported, not crashed on: a traceback would also exit 1 and mention the name.
    assert "t-cut.gz: the stream ends early" in both.stderr and "Traceback" not in both.stderr, both.stderr
    assert any(line.startswith("t-missing.gz: ") for line in both.stderr.splitlines()), both.stderr
    alone = subprocess.run([sys.executable, script, "-t", "t-good.gz"], capture_output=True, text=True)
    assert alone.returncode == 0 and not alone.stderr, alone
    assert not os.path.exists("t-good") and not os.path.exists("t-cut"), "-t wrote a file"
finally:
    for name in ("t-good.gz", "t-cut.gz"):
        os.remove(name)
print("-t reports each file and fails if any is broken")

# -c, as gzip's: compressed bytes on standard output and nothing else, then read back the same way.
open("t-pipe.txt", "wb").write(good_data)
try:
    packed = subprocess.run([sys.executable, deflate.__file__, "t-pipe.txt", "-c"], capture_output=True)
    assert packed.returncode == 0 and gzip.decompress(packed.stdout) == good_data, packed.stderr
    open("t-pipe.txt.gz", "wb").write(packed.stdout)
    back = subprocess.run([sys.executable, deflate.__file__, "-d", "-c", "t-pipe.txt.gz"], capture_output=True)
    assert back.returncode == 0 and back.stdout == good_data, back.stderr
    assert not os.path.exists("t-pipe.txt.gz.gz") and not os.path.exists("t-pipe"), "-c wrote a file"
finally:
    for name in ("t-pipe.txt", "t-pipe.txt.gz"):
        if os.path.exists(name):
            os.remove(name)
print("-c writes to standard output, both ways")

# "-o -" is standard output, so no file called "-" appears; gzip reads what it wrote.
open("t-dash.txt", "wb").write(good_data)
try:
    packed = subprocess.run([sys.executable, deflate.__file__, "t-dash.txt", "-o", "-"], capture_output=True)
    assert packed.returncode == 0 and gzip.decompress(packed.stdout) == good_data, packed.stderr
    open("t-dash.txt.gz", "wb").write(packed.stdout)
    back = subprocess.run([sys.executable, deflate.__file__, "-d", "t-dash.txt.gz", "-o", "-"], capture_output=True)
    assert back.returncode == 0 and back.stdout == good_data, back.stderr
    assert not os.path.exists("-"), "-o - wrote a file named -"
finally:
    for name in ("t-dash.txt", "t-dash.txt.gz", "-"):
        if os.path.exists(name):
            os.remove(name)
print("-o - writes to standard output, both ways")

# "-" reads standard input, as gzip's, writes to standard output and stores no name.
cmd = [sys.executable, deflate.__file__]
packed = subprocess.run(cmd + ["-"], input=good_data, capture_output=True)
assert packed.returncode == 0 and gzip.decompress(packed.stdout) == good_data, packed.stderr
assert packed.stdout[3] & 8 == 0, "a name was stored for standard input"
back = subprocess.run(cmd + ["-d", "-"], input=packed.stdout, capture_output=True)
assert back.returncode == 0 and back.stdout == good_data, back.stderr
check = subprocess.run(cmd + ["-t", "-"], input=packed.stdout, capture_output=True, text=False)
assert check.returncode == 0 and b"-: OK" in check.stdout, check
try:
    run = subprocess.run(cmd + ["-z", "-", "-o", "t-stdin.zz"], input=good_data, capture_output=True)
    assert run.returncode == 0 and zlib.decompress(open("t-stdin.zz", "rb").read()) == good_data, run.stderr
finally:
    if os.path.exists("t-stdin.zz"):
        os.remove("t-stdin.zz")
print("- reads standard input and writes standard output")

# -o's value is the output wherever it sits, never taken for the input; a bare -o is an error.
open("t-in.txt", "wb").write(good_data)
try:
    for order in (["-o", "t-out.gz", "t-in.txt"], ["t-in.txt", "-o", "t-out.gz"]):
        run = subprocess.run([sys.executable, deflate.__file__] + order, capture_output=True, text=True)
        assert run.returncode == 0 and gzip.decompress(open("t-out.gz", "rb").read()) == good_data, (order, run)
        os.remove("t-out.gz")
    run = subprocess.run([sys.executable, deflate.__file__, "-d", "-o", "t-back.txt", "t-in.txt.gz"], capture_output=True, text=True)
    assert run.returncode == 1 and "t-in.txt.gz" in run.stderr and not os.path.exists("t-back.txt"), run
    subprocess.run([sys.executable, deflate.__file__, "t-in.txt"], capture_output=True)
    run = subprocess.run([sys.executable, deflate.__file__, "-d", "-o", "t-back.txt", "t-in.txt.gz"], capture_output=True, text=True)
    assert run.returncode == 0 and open("t-back.txt", "rb").read() == good_data, run
    run = subprocess.run([sys.executable, deflate.__file__, "t-in.txt", "-o"], capture_output=True, text=True)
    assert run.returncode == 1 and "-o needs" in run.stderr and "Traceback" not in run.stderr, run
    open("t-dict.bin", "wb").write(good_data[:100])
    run = subprocess.run([sys.executable, deflate.__file__, "--dict", "t-dict.bin", "-z", "t-in.txt"], capture_output=True, text=True)
    unpack = zlib.decompressobj(zdict=good_data[:100])
    assert run.returncode == 0 and unpack.decompress(open("t-in.txt.zz", "rb").read()) == good_data, run
    run = subprocess.run([sys.executable, deflate.__file__, "t-missing.txt"], capture_output=True, text=True)
    assert run.returncode == 1 and "t-missing.txt" in run.stderr and "Traceback" not in run.stderr, run
    # An output that cannot be written is one line, both ways; a file that grows says larger.
    for flags in (["t-in.txt"], ["-d", "t-in.txt.gz"]):
        run = subprocess.run([sys.executable, deflate.__file__, *flags, "-o", "t-no-dir/out"], capture_output=True, text=True)
        assert run.returncode == 1 and "t-no-dir" in run.stderr and "Traceback" not in run.stderr, (flags, run)
    open("t-tiny.txt", "wb").write(b"hello\n")
    run = subprocess.run([sys.executable, deflate.__file__, "t-tiny.txt", "-o", "t-out.gz"], capture_output=True, text=True)
    assert "% larger" in run.stdout and "-" not in run.stdout.split("(")[1], run.stdout
    # Two files where one is taken is refused, not half done; nothing is written for either.
    os.remove("t-tiny.txt.gz") if os.path.exists("t-tiny.txt.gz") else None
    for flags in (["t-in.txt", "t-tiny.txt"], ["-d", "t-in.txt.gz", "t-out.gz"]):
        before = sorted(os.listdir("."))
        run = subprocess.run([sys.executable, deflate.__file__, *flags], capture_output=True, text=True)
        assert run.returncode == 1 and "one file at a time" in run.stderr and sorted(os.listdir(".")) == before, (flags, run)
finally:
    for name in ("t-in.txt", "t-in.txt.gz", "t-in.txt.zz", "t-dict.bin", "t-dict.bin.zz", "t-out.gz", "t-back.txt", "t-tiny.txt"):
        if os.path.exists(name):
            os.remove(name)
print("-o names the output before or after the input")

# An existing output is kept unless -f, as gzip does it; gzip itself is the reference.
open("t-ow.txt", "wb").write(good_data)
open("t-ow.txt.gz", "wb").write(b"precious")
try:
    ref = subprocess.run(["gzip", "-k", "t-ow.txt"], capture_output=True)
    assert ref.returncode != 0 and open("t-ow.txt.gz", "rb").read() == b"precious", ref
    run = subprocess.run([sys.executable, deflate.__file__, "t-ow.txt"], capture_output=True, text=True)
    assert run.returncode == 1 and "-f" in run.stderr and open("t-ow.txt.gz", "rb").read() == b"precious", run
    run = subprocess.run([sys.executable, deflate.__file__, "t-ow.txt", "-f"], capture_output=True, text=True)
    assert run.returncode == 0 and gzip.decompress(open("t-ow.txt.gz", "rb").read()) == good_data, run
    run = subprocess.run([sys.executable, deflate.__file__, "-d", "t-ow.txt.gz"], capture_output=True, text=True)
    assert run.returncode == 1 and "-f" in run.stderr and open("t-ow.txt", "rb").read() == good_data, run
    open("t-ow.txt", "wb").write(b"keep")
    run = subprocess.run([sys.executable, deflate.__file__, "-d", "t-ow.txt.gz"], capture_output=True, text=True)
    assert run.returncode == 1 and open("t-ow.txt", "rb").read() == b"keep", run
    run = subprocess.run([sys.executable, deflate.__file__, "-d", "t-ow.txt.gz", "-f"], capture_output=True, text=True)
    assert run.returncode == 0 and open("t-ow.txt", "rb").read() == good_data, run
finally:
    for name in ("t-ow.txt", "t-ow.txt.gz"):
        if os.path.exists(name):
            os.remove(name)
print("an existing output is kept unless -f")

# The file's modification time goes in the header as gzip writes it, and -d -N puts it back, both ways
# round with the real gzip program when there is one.
when = 1580702706  # 2020-02-03 04:05:06 UTC
try:
    open("t-time.txt", "wb").write(good_data)
    os.utime("t-time.txt", (when, when))
    run = subprocess.run([sys.executable, deflate.__file__, "t-time.txt"], capture_output=True, text=True)
    ours = open("t-time.txt.gz", "rb").read()
    assert run.returncode == 0 and deflate.stored_mtime(ours) == when and ours[4:8] == struct.pack("<I", when), run
    assert deflate.stored_mtime(gzip.compress(b"x", mtime=0)) is None and deflate.stored_mtime(b"") is None
    assert deflate.stored_mtime(gzip.compress(b"x", mtime=when)) == when, "Python's header time was misread"
    os.remove("t-time.txt")
    run = subprocess.run([sys.executable, deflate.__file__, "-d", "-N", "t-time.txt.gz"], capture_output=True, text=True)
    assert run.returncode == 0 and int(os.path.getmtime("t-time.txt")) == when, run
    if shutil.which("gzip"):
        # gzip reads our header time, and ours reads the time gzip wrote.
        os.remove("t-time.txt")
        run = subprocess.run(["gzip", "-dN", "t-time.txt.gz"], capture_output=True, text=True)
        assert run.returncode == 0 and int(os.path.getmtime("t-time.txt")) == when, run
        os.utime("t-time.txt", (when + 86400, when + 86400))
        subprocess.run(["gzip", "-kf", "t-time.txt"], check=True)
        assert deflate.stored_mtime(open("t-time.txt.gz", "rb").read()) == when + 86400
        os.remove("t-time.txt")
        run = subprocess.run([sys.executable, deflate.__file__, "-d", "-N", "t-time.txt.gz"], capture_output=True, text=True)
        assert run.returncode == 0 and int(os.path.getmtime("t-time.txt")) == when + 86400, run
finally:
    for name in ("t-time.txt", "t-time.txt.gz"):
        if os.path.exists(name):
            os.remove(name)
print("the file's modification time is stored in the header and restored by -d -N")

# -l, as gzip's: sizes from the trailer, the stored name when there is one, and an error, not a
# crash, for a file that is not gzip at all.
open("t-list.gz", "wb").write(deflate.gzip_bytes(good_data, name="inside.txt"))
open("t-plain.gz", "wb").write(good_data)
try:
    run = subprocess.run([sys.executable, deflate.__file__, "-l", "t-list.gz", "t-plain.gz"], capture_output=True, text=True)
    packed = os.path.getsize("t-list.gz")
    body = packed - 10 - len("inside.txt\0") - 8
    row = run.stdout.splitlines()[1].split()
    assert row == [str(packed), str(len(good_data)), f"{100 * (1 - body / len(good_data)):.1f}%", "t-list"], row
    assert run.returncode == 1 and "t-plain.gz: not a gzip file" in run.stderr and "Traceback" not in run.stderr, run
    run = subprocess.run([sys.executable, deflate.__file__, "-l", "-N", "t-list.gz"], capture_output=True, text=True)
    assert run.stdout.splitlines()[1].split()[3] == "inside.txt", run.stdout
finally:
    for name in ("t-list.gz", "t-plain.gz"):
        os.remove(name)
print("-l lists sizes, ratio and the stored name")

# -N names the output after the name stored inside the file; a crafted name that climbs out of the
# folder is cut down to its last part, so it lands beside the .gz and nowhere else.
here = os.path.dirname(os.path.abspath(deflate.__file__))
made = [os.path.join(here, n) for n in ("t-renamed.gz", "t-original.txt", "t-evil.gz", "t-evil.txt")]
try:
    open(made[0], "wb").write(deflate.gzip_bytes(good_data, name="t-original.txt"))
    run = subprocess.run([sys.executable, deflate.__file__, "-d", "-N", made[0]], capture_output=True, text=True)
    assert run.returncode == 0 and open(made[1], "rb").read() == good_data, run
    open(made[2], "wb").write(deflate.gzip_bytes(good_data, name="../t-evil.txt"))
    run = subprocess.run([sys.executable, deflate.__file__, "-d", "-N", made[2]], capture_output=True, text=True)
    assert run.returncode == 0 and os.path.exists(made[3]), run
    assert not os.path.exists(os.path.join(os.path.dirname(here), "t-evil.txt")), "-N wrote outside the folder"
    assert deflate.stored_name(gzip.compress(b"x")) is None and deflate.stored_name(b"") is None
    # Names outside ASCII come back as they went in: ours, Python's (Latin-1) and gzip on Linux's (UTF-8).
    for name in ("café.txt", "日本.txt"):
        assert deflate.stored_name(deflate.gzip_bytes(b"x", name=name)) == name, name
    assert deflate.gzip_bytes(b"x", name="café.txt")[10:19] == b"caf\xe9.txt\0"
    python_made = io.BytesIO()
    with gzip.GzipFile(filename="café.txt", mode="wb", fileobj=python_made) as f:
        f.write(b"x")
    assert deflate.stored_name(python_made.getvalue()) == "café.txt"
    linux = b"\x1f\x8b\x08\x08" + bytes(6) + "café.txt".encode() + b"\0" + gzip.compress(b"x")[10:]
    assert deflate.stored_name(linux) == "café.txt" and deflate.gunzip(linux) == b"x"
finally:
    for name in made + [os.path.join(os.path.dirname(here), "t-evil.txt")]:
        if os.path.exists(name):
            os.remove(name)
print("-N restores the stored name, and only inside the folder")

# Levels, as gzip's: each is read back by zlib, 1 is bigger than 6 and 9 no bigger (a deeper search
# is not always smaller: here 8 can lose to 7), 6 is the default, and the header says which end.
text = CASES["english"] + CASES["own source"]
sizes = []
for level in range(1, 10):
    packed = deflate.gzip_bytes(text, level=level)
    assert gzip.decompress(packed) == text, f"level {level} read back wrong"
    sizes.append(len(packed))
assert sizes[0] > sizes[5] >= sizes[8], f"sizes by level: {sizes}"
assert deflate.deflate(text) == deflate.deflate(text, level=6)
assert [deflate.gzip_bytes(b"x", level=n)[8] for n in (1, 6, 9)] == [4, 0, 2]
try:
    deflate.deflate(b"x", level=10)
    raise AssertionError("level 10 was accepted")
except ValueError as e:
    assert "1 to 9" in str(e), e
open("t-level.txt", "wb").write(text)
try:
    run = subprocess.run([sys.executable, deflate.__file__, "t-level.txt", "-9", "-o", "t-level.gz"], capture_output=True, text=True)
    assert run.returncode == 0 and "level 9" in run.stdout, run
    written = open("t-level.gz", "rb").read()
    assert written[8] == 2 and gzip.decompress(written) == text and len(written) < sizes[0], "the -9 flag was not used"
finally:
    for name in ("t-level.txt", "t-level.gz"):
        if os.path.exists(name):
            os.remove(name)
print("levels 1 to 9 all read back; sizes by level:", sizes)

# Zlib streams (RFC 1950): Python's zlib reads ours, ours reads its, and the header carries the
# same level bits zlib writes.
for label, data in CASES.items():
    for mode in ("stored", "fixed", "dynamic", "auto"):
        packed = deflate.zlib_bytes(data, mode)
        assert zlib.decompress(packed) == data and deflate.unzlib(packed) == data, f"{label} ({mode}): zlib"
    assert deflate.unzlib(zlib.compress(data, 9)) == data, f"{label}: read zlib's stream wrong"
for level in range(1, 10):
    assert deflate.zlib_bytes(b"x", level=level)[:2] == zlib.compress(b"x", level)[:2], f"level {level} header"

# A preset dictionary: matches reach back into bytes both sides already have, so short messages
# that look alike shrink, and only the dictionary's Adler-32 is sent.
records = [b'{"user": %d, "event": "page_view", "path": "/products/%d", "agent": "Mozilla/5.0"}' % (n, n * 7)
           for n in range(20)]
shared = records[0] + records[1]
for record in records[2:]:
    plain, primed = deflate.zlib_bytes(record), deflate.zlib_bytes(record, dictionary=shared)
    reader = zlib.decompressobj(zdict=shared)
    assert reader.decompress(primed) == record and reader.eof, "zlib read a primed stream wrong"
    assert deflate.unzlib(primed, shared) == record
    assert len(primed) < len(plain) * 0.6, f"the dictionary saved too little: {len(primed)} against {len(plain)}"
    theirs = zlib.compressobj(9, zdict=shared)
    assert deflate.unzlib(theirs.compress(record) + theirs.flush(), shared) == record
assert struct.unpack(">I", primed[2:6])[0] == zlib.adler32(shared) and primed[1] & 0x20
# Matches reach the whole 32 KiB window back, into a dictionary longer than that.
far = os.urandom(40000)
packed = deflate.zlib_bytes(far[1000:1300], dictionary=far)
assert len(packed) > 300, "matched bytes that fell out of the window"
packed = deflate.zlib_bytes(far[-32768:-32468], dictionary=far)
assert len(packed) < 30 and zlib.decompressobj(zdict=far).decompress(packed) == far[-32768:-32468]

good = deflate.zlib_bytes(b"hello hello", dictionary=b"hello")
read = lambda s: deflate.unzlib(s, b"hello")
refused(good, "needs a preset dictionary", deflate.unzlib)
refused(good, "not 062d0216", lambda s: deflate.unzlib(s, b"hellp"))
refused(good[:-1] + bytes([good[-1] ^ 1]), "Adler-32 in the trailer", read)
refused(good + b"x", "bytes after", read)
refused(good[:-2], "ends early", read)
refused(good[:4], "ends early", read)
refused(bytes([0x78, good[1] ^ 1]) + good[2:], "not a zlib", read)
refused(b"\x88\x98" + good[2:], "not a zlib", read)  # a window of 64 KiB, which the format does not have
refused(b"", "not a zlib", read)

# From the command line: -z writes FILE.zz, -d and -t tell it from gzip by its first bytes.
open("t-z.txt", "wb").write(records[5])
open("t-z.dict", "wb").write(shared)
try:
    run = subprocess.run([sys.executable, deflate.__file__, "t-z.txt", "-z", "--dict", "t-z.dict"], capture_output=True, text=True)
    assert run.returncode == 0 and zlib.decompressobj(zdict=shared).decompress(open("t-z.txt.zz", "rb").read()) == records[5], run
    run = subprocess.run([sys.executable, deflate.__file__, "-t", "t-z.txt.zz"], capture_output=True, text=True)
    assert run.returncode == 1 and "needs a preset dictionary" in run.stderr, run
    run = subprocess.run([sys.executable, deflate.__file__, "-d", "t-z.txt.zz", "--dict", "t-z.dict", "-o", "t-z.out"],
                         capture_output=True, text=True)
    assert run.returncode == 0 and open("t-z.out", "rb").read() == records[5], run
    run = subprocess.run([sys.executable, deflate.__file__, "t-z.txt", "--dict", "t-z.dict"], capture_output=True, text=True)
    assert run.returncode == 1 and "needs -z" in run.stderr and not os.path.exists("t-z.txt.gz"), run
finally:
    for name in ("t-z.txt", "t-z.dict", "t-z.txt.zz", "t-z.out", "t-z.txt.gz"):
        if os.path.exists(name):
            os.remove(name)
print("zlib streams and preset dictionaries read back both ways")

print("FAILURES" if failures else "ok")
sys.exit(1 if failures else 0)
