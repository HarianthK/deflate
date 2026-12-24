# What I learned writing a gzip compressor

## Bits go in two directions at once

This is the part that breaks every first attempt. DEFLATE fills a byte from
its low end: the first bit of the stream is bit 0 of byte 0. But a Huffman
code is written most significant bit first, because that is what makes a
decoder able to read it one bit at a time without knowing the length in
advance. So the packer has two methods: `write` for plain numbers, which go
in low end first, and `write_code` for Huffman codes, which walks the code
from its top bit down and hands each bit to `write`. Extra bits after a
length or distance are plain numbers again.

## Nothing is a literal byte any more

After LZ77 the data is a stream of symbols, not bytes. Symbols 0..255 are
literal bytes, 256 means the block ends, and 257..285 are lengths: symbol 269
plus two extra bits covers lengths 19 to 22. Distances are a second alphabet,
0..29, on the same base-plus-extra-bits plan. The tables look arbitrary until
you notice they are the exponents of a rough logarithmic scale: near matches
and short lengths are cheap and precise, far ones are coarse.

## Canonical codes mean the tree is never sent

A Huffman tree would be expensive to transmit. It does not have to be: if
both sides agree that codes are assigned in order of length and then symbol,
then the code lengths alone determine every code. So the block header carries
only a list of lengths, one per symbol. That list is itself compressed, with
its own little Huffman code, and with run-length symbols for repeats and for
runs of zeros, which matter because most files use a small part of the 286
possible symbols. The header is therefore three codes deep: a code for the
lengths of the code that codes the lengths.

## The depth limit is a real constraint

Codes may be at most 15 bits (7 for the header's own code). A file with a
very skewed distribution can produce a deeper tree, and then the lengths have
to be flattened so the tree still closes up: the Kraft sum, the total of one
over two to the power of each length, must come to exactly one.

The first version capped the deep codes and then lengthened short ones until
the sum fell to one or below. Below was the bug. A sum under one is an
incomplete code, and zlib rejects every incomplete code with "invalid code
lengths set", so some inputs made files that no gzip could read. None of the
test inputs happened to push the header's 7-bit code past its limit, and the
bug sat there for ten days. It surfaced when testing an unrelated change
altered the test's own source, which the test also compresses: on that one
input the header's code came out at 0.883.

The fix stops trimming a finished tree. When the tree is too deep, the counts
are halved, rounding up so nothing reaches zero, and the tree is built again,
until it fits. A Huffman tree is complete by construction, so the code always
is. It is not optimal, which package-merge would be, but it can only cost a few
bits, never a broken file. A test now builds codes from Fibonacci counts, which
make the deepest tree possible and so always hit the limit, and checks the sum
is exactly one with exact fractions; the old trimming fails it.

## Compression can make a file bigger, so gzip cheats

Random data has no matches and a flat symbol distribution, so coding it costs
more bits than it saves, and the code tables are pure overhead. That is why
the format has a stored block: no compression, five bytes of header, copy the
bytes. A compressor is expected to try the block types and keep the smallest,
which is what `auto` does here, and it is why zipping a JPEG makes it about
0.02% bigger instead of noticeably bigger.

## Where the last few percent live

The first version took the first long match it found. gzip does not: when it
finds a match at position i, it also looks at i+1, and if the match there is
longer it emits byte i as a literal and takes the better match. That is lazy
matching, and it is now here too. On three real files compressed by both
versions it saved 2 to 3.3 points of gzip's size: ember's DOCS.md went from
104.6% to 101.3%, its vm.rs from 105.4% to 102.7%. It costs about half as much
time again, because most positions are now searched twice.

Measuring that took fixing the measurement first. The comparison had stored the
file name "t.bin" in our files and none in gzip's, so six bytes of every row were
a name, not compression, and tiny files looked 30% worse than they were. Compared
like for like, this already matched gzip on most inputs; the only real gap was
ordinary text.

### How deep to search

Each three-byte key remembers a number of the most recent places it occurred,
and only those are tried as match starts. gzip -9 follows up to 4,096. This used
16, and the notes guessed that the depth was what was left of the gap. Measured on
three real files, size as a share of gzip -9's and total time:

| depth | ember DOCS.md | ember vm.rs | deflate.py | time |
| --- | --- | --- | --- | --- |
| 16 | 101.4% | 102.6% | 100.8% | 0.75s |
| 64 | 100.3% | 101.2% | 100.4% | 1.29s |
| 256 | 100.2% | 101.1% | 100.4% | 1.62s |
| 1,024 | 100.2% | 100.9% | 100.3% | 2.59s |

Sixty-four keeps nearly all of the gain for 1.7 times the time; past that, each
step costs more time for a tenth of a percent, so it is 64 now. And even at
1,024 the gap does not close, which says the rest is not depth at all. The likely
cause is block splitting: gzip ends a block and starts a new one, with new code
tables, when the statistics of the text change, where this writes one block with
one set of tables for the whole file. That is the next thing to measure, not a
finding.

### It was not block splitting

Measured, it was not. zlib -9 writes one block for every one of these files
(its buffer holds 16,384 symbols, more than any of them makes), so it has no
tables to switch. Reading zlib's own stream back into its tokens and pricing
them with this Huffman code gives its size to the byte, and pricing this
LZ77's tokens at level 9 gives the same size again, give or take 40 bytes. So
at `-9` against `-9` there was no gap. The table compared our default level, 6,
against gzip's 9, and the depth table above did the same.

Block splitting was still worth doing. The tokens are cut into steps of 2,048,
and a block grows a step at a time while one set of tables for both costs
fewer bits than two. Otherwise the block ends and a new one starts. Each block
is then the cheapest of stored, fixed and dynamic. Prices come from symbol
counts, not from writing the block, and the test checks each price equals
the bits `write_block` really writes. At level 9 against zlib -9:

| file | one block | steps of 1,024 | 2,048 | 4,096 |
| --- | --- | --- | --- | --- |
| ember DOCS.md | 100.01% | 99.11% | 99.11% | 99.57% |
| ember vm.rs | 100.33% | 100.20% | 99.90% | 100.20% |
| deflate.py | 100.03% | 100.03% | 99.61% | 100.03% |
| resolve.py | 100.00% | 99.71% | 99.36% | 100.00% |
| graft.py | 99.99% | 99.99% | 99.87% | 99.87% |

Steps of 2,048 are best on all five, and the time is the same as before,
since LZ77 now runs once, not once each for fixed and dynamic. Where the
input really changes, the gain is bigger. Text, then 20 KB of noise, then
text in other letters comes to 31,996 bytes in six blocks (the noise stored,
mid-stream), against 34,768 as the best single block, and 96% of gzip -9.

Growing greedily is not guaranteed to beat one block for the whole input. A
fallback to one block was written for that, but it never fired in 300
random mixes of runs with different alphabets, so it was taken out. The
test still checks, on every input, that auto is no bigger than any single
block.

Eight breakages fail the test: never splitting, every block marked final, a
stored block mid-stream marked final, stored bytes counted by tokens, stored
priced in bytes, the merge test reversed, the end-of-block code not priced,
and the dynamic header not priced. The end-of-block one first passed, since
one code more or less never changed a plan, and the price check was added
for it.

## The check is the whole point

Every test of the writer writes a file and then asks somebody else to read
it: Python's `gzip` module, `zlib` with a raw window, and the `gzip` program
itself. A compressor that agreed with my own decompressor would only prove the
two share my misunderstanding, which is the easiest way to be confidently
wrong about a file format.

So when the reading half arrived, the rule was turned around rather than
dropped: `inflate` is tested only on streams zlib wrote, never on this file's
own output. Every input is compressed at all ten levels with each of zlib's
four strategies, which between them produce stored, fixed and dynamic blocks,
run-length-only matching and Huffman-only coding, and all of it must come back
byte for byte.

## Reading is where the trust boundary is

A compressor only ever sees its own data. A decompressor reads whatever it is
handed, so the reader checks what the writer never had to: a block type of 3,
a stored length that disagrees with its complement, a table longer than the
format allows, a repeat of a length before there is one, a run of lengths
spilling past the tables, a block with no end-of-block code, a set of code lengths
that would need more codes than exist or fewer, a match reaching back before the first
byte, and a trailer whose CRC or length does not match. Each has a hand-built
broken stream in the test, and 300 randomly bit-flipped real streams must fail
with a `ValueError` and nothing else, never an index error from deep inside.

Two things about reading surprised me. A match may overlap the bytes it is
writing: distance 1, length 258 means "repeat the last byte 258 times", so the
copy has to go one byte at a time, and copying the slice in one step reads
bytes that do not exist yet. Breaking it that way made the "one long run" case
fail at once. And the stream does not say how long it is; the reader only
knows it is done after the end-of-block code of the block marked final, which
is why `inflate` returns where it stopped, so the gzip trailer can be found.

A gzip file may be several members concatenated: `cat a.gz b.gz > both.gz` is
a valid file, and so is what a log rotator appends to over time. `gunzip` reads
them all and joins the parts, checking each member's own CRC and length, so a
corrupt first member is caught even when the last one is fine. Anything after
the last member that is not another member is refused with its offset, rather
than silently dropped.

Three header rules came later, each matched against a reference. Zero bytes
after the last member are padding, left by tape blocks and some writers, and are
ignored, as Python's gzip and GNU gzip ignore them; a zero then anything else is
still refused. FHCRC, the low 16 bits of the CRC-32 of the header, used to be
skipped unread; it is now checked, and so are the three reserved flag bits,
which must be 0. zlib, opened with window bits 31, checks both, and the test
asks it to agree on the good header and on each broken one, so the test's own
idea of the CRC is not the only judge. Six breakages fail it.

### A code with room left over

For a long time the reader checked only one of the two ways a set of code
lengths can be wrong. Too many codes was refused. Too few, a code with unused
room, was read as if nothing were the matter, and zlib refuses those as an
"invalid distances set", "invalid literal/lengths set" or "invalid code lengths
set". A fuzz that flipped bits in real streams and asked zlib for a second
verdict found it: a distance code of one symbol two bits long, which this reader
turned into seven bytes of output.

The rule is now zlib's, from `inflate_table` in its `inftrees.c`. Unused room is
corrupt, with two exceptions. An empty code is allowed, which is how a block of
literals alone says it has no distances. So is one symbol sent as one bit, which
is what RFC 1951 asks for when only one distance is used. In both cases the bit
patterns that belong to no symbol are still refused if a stream uses them.

zlib is stricter in one place: it does not give the header's own 7-bit code the
one-bit exception. `decoder` does not single that code out, because a header
code of one symbol can only say that every length is the same, and no such
pair of tables is valid, so the stream is refused either way and only the
message differs.

The fixed distance code had the same gap in it. It is 32 codes of 5 bits, and
the table held the 30 that mean something, so the new check would have refused
every fixed block. Symbols 30 and 31 are now in the table, and are refused by
name if a stream uses them, where zlib says "invalid distance code".

zlib never writes any of this: its writer always sends at least two distance
codes. So the rule that `inflate` is tested only on what zlib wrote could not
reach it, and the test has eleven hand-built streams instead, three that must
be read and eight that must be refused. Each one is also handed to zlib inside
the test, which has to give the same verdict, so zlib is still the judge. A
one-off run of 20,000 blocks shaped by hand, with complete, empty, one-symbol,
short and overfull codes in each of the three places, agreed with zlib on every
one; the reader before the fix disagreed on 4,133. Eight breakages fail the
test, among them dropping either exception, which nothing caught before the
three streams that must be read were added.

## Making the reader fast

The first inflate read one bit at a time and matched codes by looking up
(length, code) pairs after every bit, so a 9-bit literal cost nine reads and
nine lookups. Now each Huffman table is a list indexed by the next few bits as
they come off the stream, as long as the longest code; every entry that starts
with a code's bits holds that code's symbol and length. One `peek`, one index,
one `skip`. The catch is bit order: codes are sent high bit first into bytes
filled from the low end, so in the bits as read each code sits reversed, and the
table is built with the reversed codes.

The second cost was the match copy, one byte at a time so that overlapping
matches work. A match is periodic in its distance, so the copy is now the last
`distance` bytes repeated whole, then the part of them that is left over. That
handles a run of one byte the same as a copy from far back.

Timed in-process, median of 15, on 214 KB of text compressed by zlib:

| | before | after |
| --- | --- | --- |
| level 1 | 130 ms | 54 ms |
| level 9 | 61 ms | 18 ms |

Peeking pads past the end with zeros, so the end check moved to `skip`, which
refuses to step past the last bit. Removing that check made no test fail, which
is how a hole in the tests showed up: nothing cut a stream short inside its
coded data. Now the tests cut two streams at each of their last 40 bytes and
every one must be refused. Without the check those hang, decoding the zeros as
literals forever, which is exactly what a truncated download must not do.

## Levels

gzip's `-1` to `-9` trade time for size, and the two dials are the ones this file
already had: how many earlier positions each search looks at, and whether it
tries the next byte too before taking a match. Level 6 is exactly what was here
before, a chain of 64 with lazy matching, and its output is byte for byte the
same. Lower levels shorten the chain and drop lazy matching; higher ones lengthen
the chain up to 1024. As gzip does, the header's XFL byte says 4 for the fastest
level and 2 for the smallest.

Measured in one process, median of five, on 81,569 bytes of ember's Rust and
prose, beside zlib at the same level:

| level | ours | time | zlib |
| --- | --- | --- | --- |
| 1 | 25,163 | 0.61 s | 27,183 |
| 3 | 23,882 | 0.94 s | 25,092 |
| 6 | 22,923 | 1.84 s | 22,934 |
| 9 | 22,827 | 5.16 s | 22,784 |

Level 1 is three times faster than 6 for a file 10% bigger, and level 9 nearly
three times slower for 0.4% smaller, which is about the shape of zlib's own
curve; levels 4 to 6 took about the same time here, within the noise. One thing
the tests had wrong at first: a deeper search is not always smaller. On the test
text, level 8 once came out three bytes bigger than level 7, because each match is
chosen greedily and a longer one now can cost a better one later. The test now
asks only that level 1 is bigger than 6 and 9 is no bigger than 6.


## Zip is DEFLATE with a table of contents

A gzip file holds one stream. A zip archive holds many, each compressed on its
own, which is what lets one file come out without reading the rest. Each
member is a local header (name, method, CRC-32, sizes, a DOS time), then its
data. After the last one comes the central directory, the same facts again
for every member plus where its local header starts, and last an end record
saying where the directory is. A reader starts at the back: the end record is
22 bytes, but an archive comment of up to 64 KiB may follow it, so `members`
searches the last 64 KiB for its signature.

The central directory is the one to believe. A writer that cannot seek back,
like `zipfile` writing to a pipe, sets flag bit 3 and leaves the local
header's sizes as zero, writing them after the data instead. And the local
header may carry a different extra field from the central one (`tar` does
this), so where the data starts is worked out from the local header's own
name and extra lengths.

Each file is deflated, then stored instead if that came out no smaller, as
zip tools do: random bytes, and text under about 20 bytes, are stored. Names
with any non-ASCII character set flag bit 11, which says UTF-8; without it a
reader assumes the old DOS code page and `café` comes out garbled. Times are
MS-DOS times, local, in two-second steps, with nothing before 1980. The first
version clamped to 1980 in UTC, which in Arizona is 31 December 1979, and
wrote the year 1980 with month 12; the clamp is in local time now.

Extracting is a trust boundary, as reading a gzip stream is. A member named
`../evil`, `/etc/evil`, `\evil`, `C:evil` or `a/D:/evil` would be written
outside the folder it is extracted to (zip slip), and on Windows a part with
a colon makes `os.path.join` jump to another drive. All of them are refused
before anything is written. Encrypted members, methods other than stored and
DEFLATE, and ZIP64 (archives or members over 4 GiB) are refused with a reason.

`test_pkzip.py` builds an archive of files and folders with a non-ASCII name,
an empty file and random bytes, which `zipfile` and Windows' `tar` (libarchive)
must both read and extract; then reads archives `zipfile` wrote stored, at
levels 1 and 9, with a comment, and to a pipe, one `tar` wrote, and `git
archive` of this repository, checked file by file against git; then refuses
six zip-slip names, damaged data, half an archive, bzip2, an encrypted flag and
a member cut short. Eleven breakages fail it, among them the CRC not checked,
the local extra field skipped, the UTF-8 flag not set, a backslash or drive
name allowed, and the end record looked for only where it sits without a
comment. Two checks had to go: one for DEFLATE running past a member's size
could never fire, since the data is cut to that size before inflating, and
it was deleted; and directories were never extracted in a test until the
breakage for them passed.

## Zlib, and a dictionary both ends already have

Zlib is the same DEFLATE stream in a smaller envelope than gzip's: two header
bytes and an Adler-32 at the end instead of a CRC-32, big-endian where gzip is
little. The first byte says DEFLATE with a 32 KiB window (0x78); the second
holds two bits of level, a flag for a dictionary, and five check bits that
make the two bytes together a multiple of 31. That check is all the format
has instead of a magic number, so `-d` and `-t` call anything that does not
start with gzip's 1F 8B a zlib stream and let the header check refuse it.

The level bits mean nothing to a reader, but zlib sets them, so the test
compares our two header bytes with zlib's at all nine levels. They group 1,
then 2 to 5, then 6, then 7 to 9.

A preset dictionary is bytes the compressor pretends it has already sent.
LZ77 is primed with the last 32 KiB of them, so the first match can point
back into the dictionary, and the reader starts with the dictionary as its
history and cuts it off the front of the output. Only the dictionary's
Adler-32 travels, as a check that the reader has the right one. It is worth
it for small messages: a short JSON record has nothing earlier in itself to
match, so DEFLATE barely shrinks it, but primed with two other records the
keys and most of the values are matches. Gzip has no field for any of this,
so `--dict` without `-z` is refused rather than writing a file no gzip could
read.

Twelve breakages fail the test, among them the dictionary not primed, its
bytes left in the output, the flag not set, the level bits wrong, the
dictionary's checksum, the trailer or the header check not checked, and bytes
after the stream allowed. One check was wrong at first: it meant to show that
bytes more than 32 KiB back in a long dictionary cannot be matched, and
picked bytes that were still inside the window.

## PNG is zlib with filters in front

A PNG is chunks, each a length, a four-letter name, a body and a CRC, and the
image itself is one zlib stream cut across the IDAT chunks. So the reader is
mostly bookkeeping around `unzlib`. What PNG adds is filtering: each row
starts with a byte naming one of five ways to predict a byte from its
neighbours (nothing, the byte to the left, the one above, their average, or
Paeth's pick of the three), and stores the difference instead. A smooth
image becomes rows of small numbers that LZ77 and Huffman do well on. A
64x64 gradient takes 147 bytes filtered and 1,123 without.

The writer chooses a filter per row the way libpng does: try all five and
keep the one whose bytes, read as signed, add up smallest. Read as unsigned,
a difference of -1 is 255 and looks expensive; that mistake made the 79
filtered suite images 12% bigger, and a test on a falling ramp now catches
it. Palette images and bit depths under 8 are written unfiltered, as the
spec advises, since a neighbouring palette index predicts nothing.

Three letter-case bits in a chunk's name carry meaning. A lowercase first
letter is ancillary, safe for a reader to skip; an uppercase one is
critical, and an unknown critical chunk is refused. A lowercase fourth
letter is safe to copy into an edited file. A rewrite changes only IDAT, so
it keeps every chunk that is safe to copy, plus the known unsafe ones like
tRNS and gAMA that describe the pixels and stay true. Rewrites are never
interlaced: Adam7 costs bytes and buys only a blurry preview while loading.

Adam7 is seven passes over the image, each a sub-image with its own rows and
its own filter state, starting at a different offset with a different step.
The reader works out each pass's size, unfilters it like a small image, and
scatters its pixels into place; a pass with no pixels in a tiny image has no
rows at all, not empty ones, which the PngSuite's 1x1 to 9x9 images check.

The test needs Pillow, the one outside dependency in the repo, used only as
a second reader. Pillow clips 16-bit gray when converting to RGBA and has no
alpha for gray with tRNS, so gray is compared as raw samples with the
transparency key checked on its own. The PngSuite, by Willem van Schaik, is
in `pngsuite/` under its own licence, which allows copying.

Eleven breakages fail the test: Paeth's tie order, the average not halved,
two Adam7 passes swapped, sub-byte pixels read in the wrong bit order, no
filters written, the sum read unsigned, CRCs not checked, tRNS dropped from
rewrites, palette alpha ignored, data after the last row allowed, and
palette indexes past the end let through. Two of my first expectations were
wrong, not the code: PngSuite's xcsn0g01 has a bad chunk CRC, not a bad
zlib checksum, and on the falling ramp the right filter after the first row
is Up, whose difference is -1, not Sub's -3.

Rewriting is slow at `-9`: the ray tracer's render takes 11 seconds at the
default level 6 and over a minute at 9, all of it in this repo's LZ77 search,
for 141,723 bytes instead of 148,470.

### A palette when the colours are few

A chart, a diagram or a screenshot of an app often has only a handful of
colours, yet it is saved as RGB or RGBA: three or four bytes a pixel, where
one index into a palette would do, or half a byte for up to 16 colours. A
rewrite now counts the colours of any 8-bit RGB or RGBA image. If there are
256 or fewer, it also writes the image as a palette and keeps whichever file
is smaller. On a small image, the PLTE and tRNS chunks can cost more than
they save.

The palette has to give back exactly the same pixels:

- See-through colours come first, because tRNS lists alphas in palette
  order and may stop early; every colour after it is opaque.
- An RGB image whose tRNS names one colour as transparent gets that
  colour's alpha as 0 in the new tRNS.
- The index takes the fewest bits that hold the count: 1, 2, 4 or 8.
- A colour image can carry a PLTE of its own, a suggested palette for
  displays with few colours. The real palette replaces it; two PLTE chunks
  would make the file invalid.
- bKGD, sBIT and hIST are written differently for palette images (an index,
  three bytes, and one count per entry), so an image that has any of them
  is left as it was rather than translated.

Only one PngSuite image comes out smaller as a palette: the suite is mostly
tiny or many-coloured. On a 640x400 bar chart drawn by Pillow, with six bar
colours and 1-bit text, the RGB file goes from 2,098 bytes to 1,006 and the
RGBA one from 2,413 to 1,019. Pillow's own `optimize=True` gives 1,761 and
2,043. The test works one 64x64 four-colour image out by hand: its PLTE, its
two-byte tRNS, its 2-bit depth and its first indexes. It also checks that
257 colours and a bKGD each stay truecolour, that a chart shrinks to under
half, and that no rewrite is ever bigger than the truecolour encoding. Seven
breakages each fail it. One, the suggested PLTE kept alongside the new one,
passed until its own check was added.

## Stripping what a picture says about itself

A PNG can carry text beside its pixels: an author, a comment, the software
that made it, a copyright line, in tEXt, zTXt (compressed) or iTXt (UTF-8)
chunks, plus tIME, the moment it was last edited. None of it changes a pixel,
and some of it says more than the person sharing the file meant to. `--strip`
drops those four kinds of chunk and keeps everything else in its place, since
the rest can change how the picture looks: gAMA and sRGB set its brightness,
PLTE and tRNS its colours. eXIf is left alone too, because a viewer may turn
the picture by the orientation in it.

The check rewrites all 161 good PngSuite files stripped and lists each
output's chunks with its own small reader, not png.py's: they must be the
original's, minus the four kinds, with the image data in one IDAT, and PIL must
read the same pixels. The suite carries 8 tEXt, 30 iTXt, 4 zTXt and 3 tIME, so
every kind is tried. None comes after the image data, which PNG allows, so one
file is made with a comment just before IEND. On the command line, a plain
rewrite must keep the text and `--strip` must leave only IHDR, gAMA, IDAT and
IEND.

Six breakages; all six fail the check. The one that needed the made-up file
was keeping chunks after the image data: PngSuite alone did not catch it.

## Option values

`-o OUT` and `--dict FILE` take their value out of the argument list before
the file names are gathered. Until then only `--dict` did, so `-o OUT FILE`
compressed OUT, or failed on it, instead of FILE. A bare `-o` at the end, or
an input file that does not exist, now ends with a one-line message, not a
traceback.

## File names outside ASCII

The gzip header's FNAME field is Latin-1 by RFC 1952, and `stored_name` read
it that way, but `gzip_bytes` wrote the name as UTF-8. So `café.txt`
compressed here and restored with `-d -N` came back as `cafÃ©.txt`. Names are
now written in Latin-1, as Python's gzip module writes them, and a name
Latin-1 cannot spell, such as `日本.txt`, goes as UTF-8, the bytes gzip on
Linux writes for any name. On reading, bytes that are valid UTF-8 are taken
as UTF-8, and anything else as Latin-1. A Latin-1 name with an accent is
almost never valid UTF-8, so the two seldom collide. The test round-trips both
names and reads one name written by Python and one written the Linux way;
going back to UTF-8 on writing, or to Latin-1 only on reading, fails it.

## An end record's signature inside the archive comment

`members` found the end of central directory record by searching back for its
signature, `PK\x05\x06`, and took the last one. An archive comment that holds
those four bytes put a false one after the real record, so the archive was
refused as "not a zip archive". Info-ZIP's unzip and 7-Zip read such an
archive; Python's zipfile refuses it as pkzip did. Now the search goes on back
until it finds a record whose comment length runs exactly to the end of the
file, and falls back to the last signature, as before, when none does. A
differential run of 400 archives from zipfile, with mixed methods, streamed
entries, directories and comments, failed 41 times before and none after. The
test reads one such archive; the old reader fails it.

## An output that cannot be written, and a file that grows

Reading errors were caught, but writing the result was not, so `-o` naming a
folder that does not exist ended in a traceback, packing and unpacking alike.
Both writes now go through one `write()` that prints `deflate: PATH: reason`
and exits with 1. The summary also worked out "smaller" as a signed number, so
a six-byte file that the headers grow to 32 bytes said "-433.3% smaller"; it
now says "433.3% larger".

`t-dict.bin.zz`, an output from an earlier version of the `--dict` test, had
been committed by mistake. It is gone, and the test's cleanup list now names it
along with the new `t-tiny.txt`. `test_deflate.py` checks both unwritable
outputs and the "larger" wording, and fails on the old code.

## More than one file

`-t` and `-l` walk every file they are given, so it is natural to try
`deflate.py a.txt b.txt` or `-d a.gz b.gz` too. Both read `args[0]` only:
the first file was done, the rest skipped, and the exit code was 0, so a
script would never know. Now either refuses with "takes one file at a time,
not 2" before reading or writing anything. Looping, as gzip does, would also
work, but `-o` and `-c` have no clear meaning for many files, so one at a
time stays the rule. The test checks the exit code, the message, and that
the folder is unchanged; the old code packs the first file and exits 0.

## pkzip with a missing input

`gather` took any path that was not a file to be a folder and walked it, and `os.walk` yields nothing for a path that does not exist. So `pkzip.py out.zip reprot.txt` wrote an empty 22-byte archive and exited 0. A path that is neither a file nor a folder is now an error, and nothing is written. Naming no inputs at all is refused the same way, and `-d` at the end of the line, with no folder after it, says so instead of raising IndexError.

## Standard input

A lone `-` in place of a file name is standard input, as it is for gzip, so
`cat log | python deflate.py - > log.gz` works, and so do `-d -`, `-t -` and
`-z -`. With no `-o`, the output goes to standard output, since there is no
file name to put `.gz` after. For the same reason a gzip file made this way
stores no name: gzip leaves FNAME unset too, and `-N` then has nothing to use.

The only parsing change is that `-` is no longer dropped as if it were a flag.
Everything after that goes through one `read(name)`, which is why `-t` and
`-l` took it for free.

## Netpbm to PNG

`png.py -d` turned a PNG into PGM, PPM or PAM, but nothing went the other way, so a
picture from a program that writes Netpbm, as small renderers often do, could
not become a PNG here. `from_netpbm` reads binary PGM (P5), PPM (P6) and PAM
(P7), and the command line takes any file starting with P as one. The PGM and
PPM header is three numbers split by whitespace and `#` comments, then exactly
one whitespace byte before the samples.

A maxval of 2^d - 1 for a depth PNG allows keeps its samples as they are: 255
is 8 bits, 65535 is 16, and 1, 3 and 15 are 1, 2 and 4 bits of grey. Any
other maxval is scaled to 8 bits, or 16 above 255, rounded as pnmtopng does.
That also covers grey under 8 bits with alpha, which PNG has no form for;
scaling 15 to 255 is exact, the same as PNG's own bit replication.

Every PngSuite image goes to Netpbm and back with the same samples, PGM and
PPM written by PIL, with a comment added, become PNGs PIL reads as the same
pixels, and seven broken headers are refused with a reason. Skipping comments
and scaling without rounding are each caught.

## Smaller colour types

The rewrite tried a palette and nothing else, so a screenshot of a terminal saved as RGBA, every pixel opaque and grey, was written back as four samples a pixel when one would do. `reduce` tries what optipng tries first. An alpha channel that is 255 (or 65535) everywhere is dropped. Colour whose three samples agree in every pixel becomes grey. And 8-bit grey whose samples are all multiples of one step of a smaller depth, 255 for 1 bit, 85 for 2 and 17 for 4, is stored in that depth, which is how PNG scales low-bit grey back up. `write` encodes each of the original, the reduction and the palette and keeps the smallest, as it already did for two.

Some chunks are spelt per colour type. bKGD, sBIT and tRNS would need rewriting for the new type, and an iCCP profile has to be a grey profile for a grey image, so an image carrying any of them is left alone rather than given a wrong one. 16-bit images keep 16 bits; a 16-bit image whose samples are all multiples of 257 could be 8-bit, which is not tried.

None of the PngSuite's 161 images comes out in a smaller type, since the suite stores each type as itself, so the tests make their own: an opaque grey RGBA image becomes grey, one see-through pixel keeps the alpha, a checkerboard becomes 1-bit and four levels 2-bit, a single sample of 1 keeps 8 bits, a tint one blue level off grey stays colour, 16-bit grey and alpha stay 16-bit, and each of the four chunks stops it. Always keeping alpha, judging grey by red and green alone, the wrong step for a smaller depth and forgetting iCCP are each caught. The gradient that shows the filters at work is grey stored as RGB, so that test now measures the RGB encoding directly, or it would be comparing a grey file against an RGB one.

## Not overwriting by accident

Packing `notes.txt` twice, or unpacking `notes.txt.gz` over an edited `notes.txt`, replaced the output without a word, where gzip stops with "already exists". `write` now refuses an existing output unless `-f` is given, and the file is left as it was. Standard output is not a file, so `-c` is unaffected. The test has real `gzip -k` refuse the same case first, then checks both directions with and without `-f`. Ignoring `-f` makes the forced run fail, and dropping the existence check makes the refusal checks fail.

## The file's modification time

A `.gz` header has four bytes for the modification time, and gzip fills them from the file. This packer wrote zero, so a file packed here and sent on came back with the time of the day it was unpacked, and `gzip -N` had nothing to restore. Packing a file now stores its time in whole seconds, and `-d -N` sets the unpacked file's time from the header, as `gzip -N` does, when the header has one. Standard input has no time and keeps zero, and so does `gzip_bytes` when called without one, so the library's output is as reproducible as before. Plain `-d` leaves the time alone, as gzip does without `-N`.

The test packs a file with a known time and reads the header field, unpacks with `-d -N`, and then does both against the real `gzip`: `gzip -dN` restores our time, and ours restores the time `gzip -k` wrote a day later. Writing zero, ignoring the time on `-d -N` and reading the field big-endian are each caught.

## `-o -` is standard output

`-o OUT` took any name literally, so `-o -` made a file called `-`, which `rm` then reads as an option. curl and tar both read a dash there as standard output, so `deflate.py -d f.gz -o - | wc -c` now does too, the same as `-c`. The test packs and unpacks with `-o -` and checks that gzip reads the result, that the bytes come back exactly, and that no file named `-` exists. It fails if the dash is taken as a name, which writes the file, and if only packing and not `-d` handles it.
