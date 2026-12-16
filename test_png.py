# Run: python test_png.py. Every PngSuite image read as PIL reads it, every broken one refused
# with its reason, and every rewrite read back by PIL as the same pixels.
import glob
import io
import os
import struct
import subprocess
import sys
import warnings
import zlib

from PIL import Image

import png

warnings.simplefilter("ignore", DeprecationWarning)  # Pillow's getdata, which still works
SUITE = sorted(glob.glob(os.path.join(os.path.dirname(os.path.abspath(__file__)), "pngsuite", "*.png")))
GOOD = [f for f in SUITE if not os.path.basename(f).startswith("x")]
assert len(GOOD) == 161 and len(SUITE) == 175, (len(GOOD), len(SUITE))


def as_pil_sees(image):
    # Our samples in PIL's terms: gray raw (PIL scales 1, 2 and 4 bits to 8), the rest as 8-bit RGBA.
    if image.color == 0:
        maxval = (1 << image.depth) - 1
        return [s if image.depth == 16 else s * 255 // maxval for row in image.rows for s in row]
    depth, maxval, rows = png.pixels(image)
    out = []
    for row in rows:
        for x in range(0, len(row), depth):
            p = [s >> 8 if maxval == 65535 else s for s in row[x:x + depth]]
            p = p[:1] * 3 + p[1:] if depth <= 2 else p
            out.append(tuple(p + [255] * (4 - len(p))))
    return out


def pil_pixels(data):
    im = Image.open(io.BytesIO(data))
    return list(im.getdata()) if im.mode in ("L", "I;16", "1") or im.mode.startswith("I") else list(im.convert("RGBA").getdata())


def rgba_of(data):
    # As 8-bit RGBA whatever the colour type, for an image written in a smaller one than it was made in.
    return list(Image.open(io.BytesIO(data)).convert("RGBA").getdata())


# Reading: each image as PIL decodes it, and each interlaced one the same as its plain twin.
read = {}
for f in GOOD:
    data = open(f, "rb").read()
    read[f] = png.read(data)
    assert as_pil_sees(read[f]) == pil_pixels(data), f"{os.path.basename(f)}: pixels differ from PIL's"
twins = [f for f in GOOD if os.path.basename(f).startswith("basi")]
for f in twins:
    twin = f.replace("basi", "basn")
    assert read[twin].rows == read[f].rows and read[f].interlaced and not read[twin].interlaced, f
assert len(twins) == 15
# Gray with tRNS has no alpha in PIL's terms; the key PIL reports is where ours is transparent.
for f in GOOD:
    image, key = read[f], Image.open(f).info.get("transparency")
    if image.color == 0 and key is not None:
        _, _, rows = png.pixels(image)
        assert all((a == 0) == (g == key) for row in rows for g, a in zip(row[::2], row[1::2])), f
        assert any(a == 0 for row in rows for a in row[1::2]), f
print(f"{len(GOOD)} PngSuite images read as PIL reads them, all 15 interlaced ones the same as their plain twins")


# Refusing: the suite's broken files, and breakages it lacks, each with a reason.
def refused(data, words):
    try:
        png.read(data)
    except ValueError as e:
        assert words in str(e), (words, str(e))
        return
    raise AssertionError(f"a broken PNG was read ({words})")


BROKEN = {"xs1n0g01": "signature", "xs2n0g01": "signature", "xs4n0g01": "signature", "xs7n0g01": "signature",
          "xcrn0g04": "signature", "xlfn0g04": "signature", "xhdn0g08": "IHDR chunk at offset 8 fails its CRC",
          "xc1n0g08": "color type 1", "xc9n2c08": "color type 9", "xd0n2c08": "bit depth 0",
          "xd3n2c08": "bit depth 3", "xd9n2c08": "bit depth 99", "xdtn0g01": "no IDAT", "xcsn0g01": "IDAT chunk at offset 49 fails its CRC"}
for f in SUITE:
    name = os.path.basename(f)[:-4]
    if name.startswith("x"):
        refused(open(f, "rb").read(), BROKEN.pop(name))
assert not BROKEN, BROKEN


def make(rows, filter_bytes, color=2, depth=8, extra=b"", width=4, height=None, tail=b""):
    raw = b"".join(bytes([k]) + bytes(r) for k, r in zip(filter_bytes, rows)) + tail
    ihdr = struct.pack(">IIBBBBB", width, height or len(rows), depth, color, 0, 0, 0)
    return png.SIGNATURE + png.chunk(b"IHDR", ihdr) + extra + png.chunk(b"IDAT", zlib.compress(raw)) + png.chunk(b"IEND", b"")


rows = [[10, 20, 30] * 4, [40, 50, 60] * 4]
good = make(rows, [0, 0])
assert png.read(good).rows == rows
# Up (2) adds the byte above, so a second row of up-filtered 1s is the first row plus one.
assert png.read(make([rows[0], [1] * 12], [0, 2])).rows[1] == [v + 1 for v in rows[0]]
refused(make(rows, [0, 5]), "row 1: filter type 5")
refused(make(rows, [0, 0], height=3), "ends at row 2 of 3")
refused(make(rows, [0, 0], tail=b"zz"), "2 bytes of image data after")
idat = png.chunk(b"IDAT", zlib.compress(b"\0" + bytes(12)))
refused(png.SIGNATURE + png.chunk(b"IHDR", struct.pack(">IIBBBBB", 4, 1, 8, 2, 0, 0, 0)) + idat
        + png.chunk(b"tEXt", b"a\0b") + idat + png.chunk(b"IEND", b""), "not consecutive")
refused(make([[0, 1, 2, 3]], [0], color=3), "no PLTE")
refused(make([[0, 1, 2, 3]], [0], color=3, extra=png.chunk(b"PLTE", bytes(9))), "past the end of the palette")
refused(make(rows, [0, 0], extra=png.chunk(b"ZAPd", b"")), "critical chunk ZAPd")
refused(good[:-12], "before its IEND")
refused(good[:50], "ends inside the")
print("all 14 broken suite files and 9 other breakages refused, each with its reason")

# Rewriting: PIL reads every rewrite as the same pixels, with the ancillary chunks kept and no interlacing.
ours = theirs = 0
converted, reduced = [], []
for f in GOOD:
    data = open(f, "rb").read()
    out = png.write(read[f])
    assert len(out) <= len(png.encode(read[f])), f  # a palette only when it is smaller
    same = pil_pixels(out) == pil_pixels(data) or (png.read(out).color != read[f].color and rgba_of(out) == rgba_of(data))
    assert same, f"{os.path.basename(f)}: the rewrite reads back differently"
    again = png.read(out)
    assert not again.interlaced, f
    kept = [k for k, _ in read[f].before + read[f].after]
    before = [k for k, _ in read[f].before]
    if again.color == 3 and read[f].color != 3:
        # Turned into a palette: same pixels by our reader too, the old PLTE and tRNS replaced by new ones.
        converted.append(os.path.basename(f))
        assert as_pil_sees(again) == as_pil_sees(read[f]), f
        before = [k for k in before if k not in (b"PLTE", b"tRNS")] + [b"PLTE"] + (
            [b"tRNS"] if any(k == b"tRNS" for _, k, _ in png.chunks(out)) else [])
        assert again.depth == next(d for d in (1, 2, 4, 8) if len(dict(again.before)[b"PLTE"]) // 3 <= 1 << d), f
    elif (again.color, again.depth) != (read[f].color, read[f].depth):
        # Fewer channels or bits; PIL already read it as the same pixels above.
        reduced.append(os.path.basename(f))
        assert again == png.reduce(read[f])._replace(before=again.before, after=again.after), f
    else:
        assert again.rows == read[f].rows, f
    assert [k for _, k, _ in png.chunks(out)] == [b"IHDR"] + before + [b"IDAT"] + [k for k, _ in read[f].after] + [b"IEND"], f
    assert b"gAMA" in kept or not any(k == b"gAMA" for _, k, _ in png.chunks(data)), f
    ours, theirs = ours + len(out), theirs + len(data)
print(f"all {len(GOOD)} rewritten and read back by PIL as the same pixels: {ours} bytes against the suite's {theirs}, "
      f"{len(converted)} of them as palettes and {len(reduced)} in a smaller colour type")

# The filters earn their place: a smooth gradient shrinks far more with them than with none.
gradient = png.Png(64, 64, 2, 8, False, [[(x * 4 + y) & 255 for x in range(64) for _ in range(3)] for y in range(64)], [], [])
unfiltered = png.SIGNATURE + png.chunk(b"IDAT", png.deflate.zlib_bytes(b"".join(b"\0" + bytes(r) for r in gradient.rows)))
assert len(png.encode(gradient)) * 3 < len(unfiltered), (len(png.encode(gradient)), len(unfiltered))
assert rgba_of(png.write(gradient)) == [tuple(r[x:x + 3]) + (255,) for r in gradient.rows for x in range(0, 192, 3)]
print(f"a gradient takes {len(png.encode(gradient))} bytes filtered, against {len(unfiltered)} without filters")
# A falling ramp: Sub leaves -3 a byte on the first row, Up -1 on the rest, small only when read as signed.
ramp = png.Png(40, 4, 0, 8, False, [[200 - 3 * x - y for x in range(40)] for y in range(4)], [], [])
body = b"".join(b for _, k, b in png.chunks(png.write(ramp)) if k == b"IDAT")
assert zlib.decompress(body)[::41] == b"\1\2\2\2", zlib.decompress(body)[::41]

# Palettes, worked by hand: red, clear, green and half-see-through blue, in that order. The two
# see-through colours go first, in the order met, so tRNS is two bytes; four colours fit in 2 bits.
red, clear, green, blue = (255, 0, 0, 255), (0, 0, 0, 0), (0, 255, 0, 255), (0, 0, 255, 128)
# The rest of the 64x64 is scattered, so RGBA compresses badly and the palette wins.
scatter = [(red, clear, green, blue)[(x * 7 + y * 13 + x * y) % 4] for y in range(64) for x in range(64)]
scatter[:4] = [red, clear, green, blue]
stripes = png.Png(64, 64, 6, 8, False, [[s for c in scatter[64 * y:64 * y + 64] for s in c] for y in range(64)], [], [])
assert png.to_palette(stripes).before == [(b"PLTE", bytes([0, 0, 0, 0, 0, 255, 255, 0, 0, 0, 255, 0])), (b"tRNS", b"\x00\x80")]
small = png.read(png.write(stripes))
assert (small.color, small.depth) == (3, 2), (small.color, small.depth)
assert small.rows[0][:4] == [2, 0, 3, 1], small.rows[0][:4]
# A colour image may carry a suggested palette of its own; the real one replaces it, not joins it.
suggested = png.write(stripes._replace(before=[(b"PLTE", bytes(6))]))
assert [k for _, k, _ in png.chunks(suggested)] == [b"IHDR", b"PLTE", b"tRNS", b"IDAT", b"IEND"], suggested[:80]
# 257 colours cannot be a palette, and an RGB bKGD has no palette spelling, so both stay as they are.
many = png.Png(257, 1, 2, 8, False, [[s for i in range(257) for s in (i % 256, i // 256, 0)]], [], [])
assert png.read(png.write(many)).color == 2
assert png.read(png.write(stripes._replace(before=[(b"bKGD", bytes(6))]))).color == 6
# Smaller colour types, worked by hand. An opaque RGBA photo of grey is plain grey; one see-through pixel
# keeps the alpha; black and white in 8 bits is 1 bit; 0, 85, 170 and 255 are 2 bits; one stray 1 keeps 8.
noise = [[(x * 37 + y * 91 + x * y * 13) % 251 for x in range(64)] for y in range(64)]
rgba = lambda grey, a=lambda x, y: 255: png.Png(64, 64, 6, 8, False, [[s for x, g in enumerate(row) for s in (g, g, g, a(x, y))] for y, row in enumerate(grey)], [], [])
for image, want in ((rgba(noise), (0, 8)), (rgba(noise, lambda x, y: 0 if x == y == 5 else 255), (4, 8)),
                    (rgba([[255 * ((x ^ y) & 1) for x in range(64)] for y in range(64)]), (0, 1)),
                    (rgba([[85 * ((x * y + x) % 4) for x in range(64)] for y in range(64)]), (0, 2)),
                    (rgba([[255 * ((x ^ y) & 1) or (x == y == 0) for x in range(64)] for y in range(64)]), (0, 8))):
    small = png.reduce(image)
    assert (small.color, small.depth) == want, ((small.color, small.depth), want)
    assert rgba_of(png.encode(small)) == rgba_of(png.write(image)) == [tuple(r[x:x + 4]) for r in image.rows for x in range(0, 256, 4)], want
# write() takes the reduction when it is smallest: black and white as 1-bit grey, which a palette only matches plus PLTE.
board = png.read(png.write(rgba([[255 * ((x ^ y) & 1) for x in range(64)] for y in range(64)])))
assert (board.color, board.depth) == (0, 1), (board.color, board.depth)
# Colour that is not grey keeps its colour, losing only an opaque alpha; 16 bits stay 16 bits.
tint = png.Png(64, 64, 6, 8, False, [[s for g in row for s in (g, g, g ^ 1, 255)] for row in noise], [], [])
assert (png.reduce(tint).color, png.reduce(tint).depth) == (2, 8)
deep = png.Png(4, 1, 4, 16, False, [[1000, 65535, 2000, 65535, 3000, 65535, 4000, 65535]], [], [])
assert png.reduce(deep).rows == [[1000, 2000, 3000, 4000]] and (png.reduce(deep).color, png.reduce(deep).depth) == (0, 16)
# A grey image's iCCP must be a grey profile, and bKGD, sBIT and tRNS are spelt per type, so those stay.
for name in (b"iCCP", b"bKGD", b"sBIT", b"tRNS"):
    assert png.reduce(rgba(noise)._replace(before=[(name, b"")])) is None, name
print("smaller colour types: opaque alpha dropped, grey stored as grey, 8-bit grey in 1 and 2 bits")

# A chart drawn with six flat colours, the kind of image this is for: well under half the truecolour file.
chart = Image.new("RGB", (320, 200), "white")
for i, colour in enumerate(["#3465a4", "#cc0000", "#4e9a06", "#edd400", "#75507b", "#555753"]):
    chart.paste(colour, (20 + 48 * i, 160 - 20 * i, 56 + 48 * i, 170))
buf = io.BytesIO()
chart.save(buf, "PNG")
image = png.read(buf.getvalue())
packed = png.write(image)
assert png.read(packed).color == 3 and len(packed) * 2 < len(png.encode(image)), (len(packed), len(png.encode(image)))
assert pil_pixels(packed) == pil_pixels(buf.getvalue())
print(f"palettes: stripes as worked by hand, a six-colour chart in {len(packed)} bytes against {len(png.encode(image))} as RGB")

# Netpbm: PGM and PPM as PIL reads them; PAM, which PIL cannot read, against PIL's RGBA.
for name in ("basn0g16", "basn2c08", "tbrn2c08", "basn3p04", "tp1n3p08", "basn4a08"):
    f = [g for g in GOOD if name in g][0]
    pam = png.netpbm(read[f])
    if pam.startswith(b"P7"):
        head, body = pam.split(b"ENDHDR\n")
        fields = dict(line.split(" ") for line in head.decode().split("\n")[1:-1])
        im = Image.open(f).convert("RGBA")
        want = bytes(s for p in im.getdata() for s in p)
        if fields["DEPTH"] == "2":
            want = bytes(s for p in im.getdata() for s in (p[0], p[3]))
        assert body == want and fields["WIDTH"] == str(im.width), name
    else:
        assert list(Image.open(io.BytesIO(pam)).getdata()) == list(Image.open(f).convert(
            "RGB" if pam.startswith(b"P6") else Image.open(f).mode).getdata()), name
print("decoded to PGM, PPM and PAM, matching PIL")

# And back: every PngSuite image through Netpbm and from_netpbm gives the same samples, and PGM and PPM
# that PIL wrote, comments and all, become PNGs PIL reads as the same pixels.
for f in GOOD:
    pam = png.netpbm(read[f])
    again = png.from_netpbm(pam)
    depth, maxval, rows = png.pixels(read[f])
    if again.depth == read[f].depth or maxval == 255:
        assert png.netpbm(png.read(png.write(again))) == pam, f
    else:
        # Grey under 8 bits with transparency has no PNG form as is; scaled to 8, as PNG's bit replication does.
        assert again.depth == 8 and again.rows == [[v * 255 // maxval for v in row] for row in rows], f
assert png.from_netpbm(b"P5\n3 1\n100\n\x00\x32\x64").rows == [[0, 128, 255]]
assert png.from_netpbm(b"P5\n1 1\n1000\n\x01\xf4").rows == [[32768]] and png.from_netpbm(b"P5\n1 1\n1000\n\x01\xf4").depth == 16
for mode, name in (("L", "basn0g08"), ("RGB", "basn2c08"), ("I;16", "basn0g16")):
    buf = io.BytesIO()
    Image.open([g for g in GOOD if name in g][0]).convert(mode).save(buf, "PPM")
    pnm = buf.getvalue()
    for data in (pnm, pnm.replace(b"\n", b" # a comment\n", 1)):
        ours = Image.open(io.BytesIO(png.write(png.from_netpbm(data))))
        assert list(ours.getdata()) == list(Image.open(io.BytesIO(pnm)).getdata()), (mode, data[:40])
for bad, words in ((b"P3\n1 1\n255\n0 0 0\n", "binary"), (b"P6\n2 1\n255\n\0\0\0", "stop after 3 of 6"),
                   (b"P6\n1 1\n0\n\0\0\0", "no PNG form"), (b"P7\nWIDTH 1\nHEIGHT 1\nDEPTH 5\nMAXVAL 255\nENDHDR\n\0\0\0\0\0", "no PNG form"), (b"P5\n1 1\n1\n\x02", "above the maxval"),
                   (b"P5\n1\n", "width, a height"), (b"P7\nWIDTH 1\nENDHDR\n", "needs WIDTH"), (b"P7\nWIDTH 1\n", "ENDHDR")):
    try:
        png.from_netpbm(bad)
        raise AssertionError(f"{bad!r} was accepted")
    except ValueError as e:
        assert words in str(e), (bad, e)
print(f"all {len(GOOD)} PngSuite images back from Netpbm with the same samples, low-bit grey with alpha scaled to 8 bits; PIL's PGM and PPM become PNGs; bad headers refused")

# --strip: no text or time chunk survives, every other chunk keeps its place, and PIL sees the same pixels.
def names(data):
    out, pos = [], 8
    while pos < len(data):
        n = struct.unpack(">I", data[pos:pos + 4])[0]
        out.append(data[pos + 4:pos + 8])
        pos += 12 + n
    return out


DROPPED = {b"tEXt", b"zTXt", b"iTXt", b"tIME"}
for f in GOOD:
    data = open(f, "rb").read()
    out = png.encode(png.strip(png.read(data)))
    want = [k for i, k in enumerate(names(data)) if k not in DROPPED and not (k == b"IDAT" and names(data)[i - 1] == b"IDAT")]
    assert names(out) == want, (f, names(out), want)
    assert pil_pixels(out) == pil_pixels(data), f
# PngSuite carries 8 tEXt, 30 iTXt, 4 zTXt and 3 tIME, so every kind was tried.
gone = [k for f in GOOD for k in names(open(f, "rb").read()) if k in DROPPED]
assert [gone.count(k) for k in (b"tEXt", b"iTXt", b"zTXt", b"tIME")] == [8, 30, 4, 3], len(gone)
# None of them puts text after the image data, which PNG allows, so one is made: a comment before IEND.
data = open(GOOD[0], "rb").read()
late = data[:-12] + struct.pack(">I", 9) + b"tEXt" + b"Comment\0x" + struct.pack(">I", zlib.crc32(b"tEXtComment\0x")) + data[-12:]
assert b"tEXt" not in names(png.encode(png.strip(png.read(late)))) and b"tEXt" in names(png.encode(png.read(late)))
print(f"--strip removes {len(gone)} text and time chunks and keeps every pixel and every other chunk")

# From the command line: -i checks files and says which failed, a rewrite leaves a bigger result alone.
tmp = "t-png.png"
try:
    broken = [f for f in SUITE if "xcsn0g01" in f][0]
    run = subprocess.run([sys.executable, png.__file__, "-i", GOOD[0], broken], capture_output=True, text=True)
    assert run.returncode == 1 and "basi0g01.png: 32x32 gray, 1-bit, interlaced" in run.stdout and "xcsn" not in run.stdout, run
    assert "xcsn0g01.png: the IDAT chunk at offset 49 fails its CRC" in run.stderr, run
    run = subprocess.run([sys.executable, png.__file__, [g for g in GOOD if "z00n2c08" in g][0], "-o", tmp], capture_output=True, text=True)
    assert run.returncode == 0 and "smaller" in run.stdout and pil_pixels(open(tmp, "rb").read()) == pil_pixels(
        open([g for g in GOOD if "z00n2c08" in g][0], "rb").read()), run
    # Rewriting its own output again gains nothing, so the file is left as it was.
    run = subprocess.run([sys.executable, png.__file__, tmp], capture_output=True, text=True)
    assert run.returncode == 0 and "left alone" in run.stdout, run
    # A plain rewrite keeps the text; --strip drops it, and the gamma that sets the brightness stays.
    texts = [g for g in GOOD if "ctzn0g04" in g][0]
    subprocess.run([sys.executable, png.__file__, texts, "-o", tmp], check=True, capture_output=True)
    assert b"zTXt" in names(open(tmp, "rb").read())
    subprocess.run([sys.executable, png.__file__, texts, "-o", tmp, "--strip"], check=True, capture_output=True)
    assert names(open(tmp, "rb").read()) == [b"IHDR", b"gAMA", b"IDAT", b"IEND"], names(open(tmp, "rb").read())
    # A PPM given on the command line becomes a PNG beside it.
    open("t-png.ppm", "wb").write(b"P6\n2 1\n255\n\xff\0\0\0\0\xff")
    run = subprocess.run([sys.executable, png.__file__, "t-png.ppm"], capture_output=True, text=True)
    assert run.returncode == 0 and "to t-png.png" in run.stdout and list(Image.open(tmp).getdata()) == [(255, 0, 0), (0, 0, 255)], run
finally:
    for name in (tmp, "t-png.ppm"):
        if os.path.exists(name):
            os.remove(name)
print("ok")
