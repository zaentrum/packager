"""What a package's own files say of it (measured.py), on boxes and texts
written here by hand: when a rendition starts, how many pictures it shows, how
many lines a subtitle has. What can't be told is left out, never 0."""

from __future__ import annotations

import struct
from pathlib import Path

import pytest

from packager import measured

LAVC = b"\xde\x02\x00Lavc61.19.101\x00\x02\x30"


def box(kind: bytes, *parts: bytes) -> bytes:
    body = b"".join(parts)
    return struct.pack(">I4s", 8 + len(body), kind) + body


def full(kind: bytes, flags: int, *parts: bytes, version: int = 0) -> bytes:
    return box(kind, struct.pack(">I", version << 24 | flags), *parts)


def init(scale: int, *, edits: list[tuple[int, int]] | None = None, rate: int | None = None,
         lasts: int = 0, more: bytes = b"", flags: int = 0) -> bytes:
    """An init section of one track; `edits` are (duration, media time), and a
    sound's has its sampling rate."""
    kind = b"vide" if rate is None else b"soun"
    entry = box(b"hvc1", bytes(78)) if rate is None else box(
        b"mp4a", bytes(24), struct.pack(">I", rate << 16))
    elst = b"" if edits is None else box(b"edts", full(b"elst", 0, struct.pack(
        ">I", len(edits)), *(struct.pack(">Iihh", d, m, 1, 0) for d, m in edits)))
    return box(b"ftyp", b"iso6") + box(
        b"moov", full(b"mvhd", 0, struct.pack(">III", 0, 0, 1000), bytes(84)),
        box(b"trak", full(b"tkhd", 3, struct.pack(">III", 0, 0, 1), bytes(68)), elst,
            box(b"mdia", full(b"mdhd", 0, struct.pack(">IIII", 0, 0, scale, 0), bytes(4)),
                full(b"hdlr", 0, bytes(4), kind, bytes(13)),
                box(b"minf", box(b"stbl", full(b"stsd", 0, struct.pack(">I", 1), entry))))),
        box(b"mvex", full(b"trex", 0, struct.pack(">IIIII", 1, 1, lasts, 0, flags))), more)


def segment(base: int, samples: list[tuple[int, int]], first: bytes = b"\x00\x01", *,
            of_first: int | None = None, of_each: list[int] | None = None,
            of_all: int | None = None) -> bytes:
    """A segment of one fragment: `samples` are (duration, composition
    offset), `first` the bytes of the first one; the flags of the first one,
    of each and of all, where the fragment says them."""
    sizes = [len(first)] + [2] * (len(samples) - 1)
    said = [struct.pack(">I", x) for x in of_each or []] or [b""] * len(samples)
    rows = b"".join(struct.pack(">II", d, n) + x + struct.pack(">i", o)
                    for (d, o), n, x in zip(samples, sizes, said, strict=True))
    flags = 0xB01 | (0x4 if of_first is not None else 0) | (0x400 if of_each else 0)

    def moof(at: int) -> bytes:
        return box(b"moof", full(b"mfhd", 0, struct.pack(">I", 1)), box(
            b"traf", full(b"tfhd", 0x020000 | (0x20 if of_all is not None else 0), *(
                struct.pack(">I", x) for x in (1, of_all) if x is not None)),
            full(b"tfdt", 0, struct.pack(">Q", base), version=1),
            full(b"trun", flags, struct.pack(">Ii", len(samples), at),
                 b"" if of_first is None else struct.pack(">I", of_first), rows, version=1)))

    head = moof(len(moof(0)) + 8)
    return box(b"styp", b"msdh") + head + box(b"mdat", first, bytes(2 * (len(samples) - 1)))


def rendition(folder: Path, head: bytes, *segments: bytes) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "init.mp4").write_bytes(head)
    lines = ["#EXTM3U", "#EXT-X-VERSION:6", "#EXT-X-TARGETDURATION:2", "#EXT-X-PLAYLIST-TYPE:VOD",
             '#EXT-X-MAP:URI="init.mp4"']
    for n, data in enumerate(segments, 1):
        (folder / f"seg-{n:05d}.m4s").write_bytes(data)
        lines += ["#EXTINF:1.001,", f"seg-{n:05d}.m4s"]
    (folder / "playlist.m3u8").write_text("\n".join([*lines, "#EXT-X-ENDLIST"]) + "\n")
    return folder


# Four pictures of 40 ms, decoded 1 4 2 3, two of them B pictures: shown 80 ms late.
GROUP = [(40, 80), (40, 160), (40, 40), (40, 40)]


# ---------------------------------------------------------------- pictures

@pytest.mark.parametrize(("edits", "start", "pictures"), [
    (None, 80, 8),                        # no edit list: when the first one is shown
    ([(0, 80)], 0, 8),                    # the delay of the B pictures, taken off
    ([(500, -1), (0, 80)], 500, 8),       # and an empty edit before it
    ([(200, -1), (300, -1), (0, 80)], 500, 8),
    ([(0, 120)], 0, 7),                   # ends where the edit begins: hidden whole
    ([(0, 121)], 0, 7),                   # the edit begins inside the second: it starts with it
    ([(0, 90)], 0, 8),
])
def test_when_the_pictures_start_and_how_many_there_are(
    tmp_path: Path, edits, start: int, pictures: int,
) -> None:
    r = rendition(tmp_path / "v0", init(1000, edits=edits), segment(0, GROUP), segment(160, GROUP))
    assert measured.picture(r) == {"startMs": start, "pictures": pictures}


def test_a_start_before_the_clocks_0_and_rounded_once(tmp_path: Path) -> None:
    # 2002/24000 s is 83.4 ms, and with an empty edit of 0.4 of a millisecond more 83.8.
    head = init(24000)
    ticks = [(1001, 2002)] * 3
    assert measured.picture(rendition(tmp_path / "a", head, segment(0, ticks)))["startMs"] == 83
    early = [(1001, -2002 - 1001 * 0)] * 3
    assert measured.picture(rendition(tmp_path / "b", head, segment(0, early)))["startMs"] == -83
    half = init(2000)
    assert measured.picture(rendition(tmp_path / "c", half, segment(0, [(100, 1)] * 2))) == {
        "startMs": 1, "pictures": 2}
    assert measured.picture(rendition(tmp_path / "d", half, segment(0, [(100, -1)] * 2))) == {
        "startMs": -1, "pictures": 2}


def test_pictures_of_a_group_that_is_not_there(tmp_path: Path) -> None:
    # The first one decoded is not the first one shown: leading pictures.
    r = rendition(tmp_path / "v0", init(1000), segment(0, [(40, 80), (40, 0), (40, 0), (40, 40)]))
    with pytest.raises(measured.Unreadable, match="a group that isn't there"):
        measured.picture(r)


def test_pictures_passed_over_in_no_time_are_not_counted(tmp_path: Path) -> None:
    # Two in the middle of a clip whose clock ran together there: the start is told.
    r = rendition(tmp_path / "v0", init(90000), segment(0, [(3600, 0), (1, 0), (3600, 0)]))
    assert measured.picture(r) == {"startMs": 0}


def test_two_pictures_at_the_same_time_tell_nothing(tmp_path: Path) -> None:
    r = rendition(tmp_path / "v0", init(1000), segment(0, [(40, 0), (40, 0), (40, -40)]))
    with pytest.raises(measured.Unreadable, match="at the same time"):
        measured.picture(r)


def _cut_copy(own: int, before: int = 120, tick: int = 1) -> list[tuple[int, int]]:
    """(duration, composition offset) of the copy of a cut MP4: `before`
    pictures from before the cut, of a tick each, and `own` of 40 ms after them."""
    return [*[(tick, 0)] * before, *[(3600, 0)] * own]


def test_pictures_from_before_a_cut_are_neither_counted_nor_the_start(tmp_path: Path) -> None:
    whole = rendition(tmp_path / "a", init(90000), segment(0, _cut_copy(50)))
    assert measured.picture(whole) == {"startMs": 1, "pictures": 50}     # 120 ticks are 1.33 ms
    # Ten of the cut's own gone: the 120 don't stand in for them.
    fewer = rendition(tmp_path / "b", init(90000), segment(0, _cut_copy(40)))
    assert measured.picture(fewer)["pictures"] == 40
    # The cut's first one decoded among those from before it, for its own time.
    among = [(1, 7200), (3600, 7201), (1, 3600), (3600, 7200), (3600, 7200)]
    r = rendition(tmp_path / "c", init(90000), segment(0, among))
    assert measured.picture(r) == {"startMs": 80, "pictures": 3}


@pytest.mark.parametrize(("scale", "samples"), [
    (48000, _cut_copy(5, 3)),                                    # another clock
    (90000, _cut_copy(5, 3, tick=2)),                            # other ticks
    (90000, _cut_copy(0, 3)),                                    # nothing of the cut's own
    (90000, [*_cut_copy(5, 3), (1, 0), (3600, 0)]),              # one later on
    (90000, [(1, 0), (1, 3600), (3600, 3600), (3600, 3600)]),    # presented apart
], ids=["clock", "ticks", "nothing", "later", "apart"])
def test_a_beginning_that_may_be_from_before_a_cut_tells_nothing(
    tmp_path: Path, scale: int, samples,
) -> None:
    r = rendition(tmp_path / "v0", init(scale), segment(0, samples))
    with pytest.raises(measured.Unreadable, match="from before a cut"):
        measured.picture(r)


def test_an_edit_list_that_hides_pictures_of_a_cut_copy_tells_nothing(tmp_path: Path) -> None:
    r = rendition(tmp_path / "v0", init(90000, edits=[(0, 2)]), segment(0, _cut_copy(5, 3)))
    with pytest.raises(measured.Unreadable, match="from before a cut"):
        measured.picture(r)


def test_a_first_picture_of_a_whole_millisecond_is_one(tmp_path: Path) -> None:
    r = rendition(tmp_path / "v0", init(90000), segment(0, [(90, 0), (3600, 0), (3600, 0)]))
    assert measured.picture(r) == {"startMs": 0, "pictures": 3}


KEY, NO_KEY = 0x02000000, 0x01010000


@pytest.mark.parametrize(("track", "said", "whole"), [
    (0, {}, True), (NO_KEY, {}, False),
    (0, {"of_all": NO_KEY}, False), (NO_KEY, {"of_all": KEY}, True),
    (0, {"of_each": [NO_KEY] * 4}, False), (NO_KEY, {"of_each": [KEY, *[NO_KEY] * 3]}, True),
    (NO_KEY, {"of_first": KEY}, True), (0, {"of_all": KEY, "of_first": NO_KEY}, False),
])
def test_a_segment_that_does_not_begin_with_a_key_picture(
    tmp_path: Path, track: int, said: dict, whole: bool,
) -> None:
    # Its key picture is gone, and what was made from it can't be decoded.
    r = rendition(tmp_path / "v0", init(1000, flags=track), segment(0, GROUP, of_first=KEY),
                  segment(160, GROUP, **said))
    if whole:
        assert measured.picture(r)["pictures"] == 8
    else:
        with pytest.raises(measured.Unreadable, match="seg-00002.m4s doesn't begin with a key"):
            measured.picture(r)


def test_a_later_fragment_of_a_segment_and_a_sound_need_no_key(tmp_path: Path) -> None:
    head, _, rest = segment(160, GROUP, of_first=NO_KEY).partition(b"msdh")
    assert head and rest
    two = segment(0, GROUP, of_first=KEY) + rest
    assert measured.picture(rendition(tmp_path / "v0", init(1000), two))["pictures"] == 8
    sound = rendition(tmp_path / "a0", init(48000, rate=48000, flags=NO_KEY),
                      segment(0, AAC, LAVC))
    assert measured.sound(sound) == 21


def test_a_sample_without_a_byte(tmp_path: Path) -> None:
    v = rendition(tmp_path / "v0", init(1000), segment(0, GROUP), segment(160, GROUP, b""))
    with pytest.raises(measured.Unreadable, match="without a byte"):
        measured.picture(v)


def test_segments_are_read_with_a_small_buffer(tmp_path: Path, monkeypatch) -> None:
    # Unless told, Python takes the file system's block size: a MiB of a share's.
    r = rendition(tmp_path / "v0", init(1000), segment(0, GROUP), segment(160, GROUP))
    real, taken = Path.open, []

    def opened(path: Path, mode: str = "r", buffering: int = -1, *a, **kw):
        if path.suffix == ".m4s":
            taken.append(buffering)
        return real(path, mode, buffering, *a, **kw)

    monkeypatch.setattr(Path, "open", opened)
    assert measured.picture(r)["pictures"] == 8
    assert len(taken) == 2 and all(0 < b <= 8192 for b in taken)


def test_an_edit_that_hides_by_one_length_and_not_by_the_other(tmp_path: Path) -> None:
    # Decoded 40 ms apart and shown 400 apart: whether the first one is hidden isn't told.
    uneven = [(40, 0), (40, 360), (40, 720)]
    r = rendition(tmp_path / "v0", init(1000, edits=[(0, 200)]), segment(0, uneven))
    with pytest.raises(measured.Unreadable, match="may hide or not"):
        measured.picture(r)


@pytest.mark.parametrize(("damage", "why"), [
    (lambda r: (r / "seg-00002.m4s").write_bytes(segment(160, GROUP)[:-1]), "cut short"),
    (lambda r: (r / "seg-00002.m4s").write_bytes(segment(100, GROUP)), "begins before"),
    (lambda r: (r / "seg-00002.m4s").write_bytes(b""), "holds nothing"),
    (lambda r: (r / "seg-00002.m4s").write_bytes(segment(160, GROUP)[:-16] + box(b"mdat", b"\0\0")),
     "not the samples'"),
    (lambda r: (r / "seg-00002.m4s").write_bytes(segment(160, GROUP)[:-16]),
     "a fragment without its media data"),
    (lambda r: (r / "playlist.m3u8").write_text((r / "playlist.m3u8").read_text().replace(
        "seg-00002.m4s", "seg-00001.m4s")), "one init section and its segments"),
    (lambda r: (r / "init.mp4").write_bytes(init(1000)[:-4]), "doesn't fit"),
    (lambda r: (r / "init.mp4").write_bytes(init(1000, edits=[(300, 0), (0, 400)])), "edit list"),
    (lambda r: (r / "init.mp4").write_bytes(init(1000, edits=[(300, 0)])), "edit list"),
    (lambda r: (r / "init.mp4").write_bytes(init(0)), "time scale"),
    (lambda r: (r / "playlist.m3u8").write_text(
        (r / "playlist.m3u8").read_text().replace("#EXT-X-ENDLIST\n", "")), "an end"),
    (lambda r: (r / "playlist.m3u8").write_text((r / "playlist.m3u8").read_text().replace(
        "#EXTINF:1.001,\nseg-00002", "#EXT-X-DISCONTINUITY\n#EXTINF:1.001,\nseg-00002")),
     "DISCONTINUITY"),
    (lambda r: (r / "playlist.m3u8").write_text((r / "playlist.m3u8").read_text().replace(
        "seg-00002.m4s", "../v1/seg-00002.m4s")), "elsewhere"),
])
def test_what_cannot_be_read_tells_nothing(tmp_path: Path, damage, why: str) -> None:
    r = rendition(tmp_path / "v0", init(1000), segment(0, GROUP), segment(160, GROUP))
    assert measured.picture(r)["pictures"] == 8
    damage(r)
    with pytest.raises(measured.Unreadable, match=why):
        measured.picture(r)


# ---------------------------------------------------------------- sounds

AAC = [(1024, 0)] * 4


@pytest.mark.parametrize(("edits", "base", "start"), [
    (None, 0, 21),                    # nothing hides the encoder's 1024 samples
    ([(0, 1024)], 0, 0),              # hidden: nothing is added
    ([(0, 1000)], 0, 1),              # hidden in part: the rest is added
    ([(0, 1500)], 0, 0),              # the edit begins inside the sound's own first packet
    ([(700, -1), (0, 1024)], 0, 700),
    (None, 48000, 1021),
])
def test_when_a_stereo_sound_starts(tmp_path: Path, edits, base: int, start: int) -> None:
    r = rendition(tmp_path / "a0", init(48000, rate=48000, edits=edits), segment(base, AAC, LAVC))
    assert measured.sound(r) == start


def test_a_stereo_sound_of_another_encoder(tmp_path: Path) -> None:
    r = rendition(tmp_path / "a0", init(48000, rate=48000), segment(0, AAC, b"\x21\x10libfdk"))
    with pytest.raises(measured.Unreadable, match="which encoder"):
        measured.sound(r)
    half = rendition(tmp_path / "a1", init(48000, rate=48000),
                     segment(0, [(2048, 0)] * 2, LAVC))      # HE-AAC's packets
    with pytest.raises(measured.Unreadable, match="which encoder"):
        measured.sound(half)
    clock = rendition(tmp_path / "a2", init(90000, rate=48000), segment(0, AAC, LAVC))
    with pytest.raises(measured.Unreadable, match="count samples"):
        measured.sound(clock)


@pytest.mark.parametrize(("edits", "mode", "start"), [
    (None, "encode", 5), (None, "copy", 0),
    # The edit begins inside the first frame: the sound starts with the edit,
    # not at the next frame (27) and not at the frame's own time (-5).
    ([(0, 256)], "encode", 0), ([(0, 256)], "copy", 0), ([(0, 256)], "", 0),
    ([(500, -1), (0, 256)], "encode", 500),
])
def test_when_a_surround_sound_starts(tmp_path: Path, edits, mode: str, start: int) -> None:
    r = rendition(tmp_path / "a1", init(48000, rate=48000, edits=edits),
                  segment(0, [(1536, 0)] * 3))
    assert measured.sound(r, mode) == start


def test_a_surround_sound_that_may_be_a_copy_or_an_encode(tmp_path: Path) -> None:
    r = rendition(tmp_path / "a1", init(48000, rate=48000), segment(0, [(1536, 0)] * 3))
    with pytest.raises(measured.Unreadable, match="a copy or an encode"):
        measured.sound(r, "")


def test_a_sound_whose_packets_overlap(tmp_path: Path) -> None:
    r = rendition(tmp_path / "a0", init(48000, rate=48000),
                  segment(0, [(1024, 0), (1024, -1), (1024, 0)], LAVC))
    with pytest.raises(measured.Unreadable, match="overlap"):
        measured.sound(r)


def test_a_sound_whose_first_segment_is_hidden(tmp_path: Path) -> None:
    r = rendition(tmp_path / "a0", init(48000, rate=48000, edits=[(0, 4096)]),
                  segment(0, AAC, LAVC), segment(4096, AAC))
    with pytest.raises(measured.Unreadable, match="shows nothing"):
        measured.sound(r)


# ---------------------------------------------------------------- subtitles

VTT = ("WEBVTT\n\nNOTE a remark\nof two lines\n\nSTYLE\n::cue { color: red }\n\n"
       "00:01.000 --> 00:02.000\nOne\nand two\n\n"
       "7\n01:00:03.000 --> 01:00:04.500 line:90% align:center\n<i>Three</i>\n\n")


@pytest.mark.parametrize(("text", "found"), [
    (VTT, (2, 0)),
    (VTT + "00:05.000 --> 00:06.000\n\n00:07.000 --> 00:08.000\n<b> &nbsp;\n</b>\u00a0\n", (4, 2)),
    # Characters that show nothing by themselves; beside a letter they change nothing.
    ("WEBVTT\n\n00:01.000 --> 00:02.000\n\u200b\n\n00:03.000 --> 00:04.000\n&lrm;<i>\u202b</i>\n\n"
     "00:05.000 --> 00:06.000\n\u200fOne\n\n00:07.000 --> 00:08.000\n\u266a\n", (4, 2)),
    # A line break before the text ends the cue: a player shows nothing of it.
    ("WEBVTT\n\n00:01.000 --> 00:02.000\n\nOne\n\n00:03.000 --> 00:04.000\nTwo\n", (2, 1)),
    (VTT.replace("\n", "\r\n"), (2, 0)), (VTT.replace("\n", "\r"), (2, 0)),
    ("\ufeffWEBVTT - a title\n00:01.000 --> 00:02.000\n\u2028 .\n", (1, 0)),
    ("WEBVTT\n", (0, 0)), ("WEBVTT", (0, 0)),
    ("WEBVTT\n\n100:00:01.000 --> 100:00:02.000\n&lt;i&gt;", (1, 0)),
])
def test_the_lines_of_a_webvtt(text: str, found: tuple[int, int]) -> None:
    assert measured.webvtt(text.encode()) == found


@pytest.mark.parametrize("data", [
    b"", b"1\n00:00:01,000 --> 00:00:02,000\nSubRip\n", b"WEBVTTX\n", b"WEBVTT\n\n\xff\xfe\n",
    b"WEBVTT\n\n00:01.000 --> later\nOne\n", b"WEBVTT\n\n00:01,000 --> 00:02,000\nOne\n",
    b"WEBVTT\n\n00:01.000 --> 00:02.000\nOne\n00:03.000 --> 00:04.000\nTwo\n",
    b"WEBVTT\n\nNOTE\na remark\n00:01.000 --> 00:02.000\nOne\n",
])
def test_a_webvtt_that_cannot_be_read(data: bytes) -> None:
    with pytest.raises(measured.Unreadable):
        measured.webvtt(data)


ASS = ("[Script Info]\nTitle: Dialogue: none\n\n[V4+ Styles]\nFormat: Name, Fontname\n"
       "Style: Default,Example\n\n[Events]\nFormat: Layer, Start, End, Style, Text\n"
       "Comment: 0,0:00:00.00,0:00:01.00,Default,no line\n"
       "Dialogue: 0,0:00:01.00,0:00:02.00,Default,{\\i1}One, two{\\i0}\n")


@pytest.mark.parametrize(("more", "found"), [
    ("", (1, 0)),
    ("Dialogue: 0,0:00:03.00,0:00:04.00,Default,\n", (2, 1)),
    ("Dialogue: 0,0:00:03.00,0:00:04.00,Default,{\\an8}\\N\\h \\n\u00a0\r\n", (2, 1)),
    ("Dialogue: 0,0:00:03.00,0:00:04.00,Default,{\\an8}\u200e\\N\u2060\n", (2, 1)),
    ("Dialogue: 0,0:00:03.00,0:00:04.00,Default,{\\p1}m 0 0 l 1 1\n", (2, 0)),
    ("\n[Fonts]\nfontname: a.ttf\n", (1, 0)),
])
def test_the_events_of_a_script(more: str, found: tuple[int, int]) -> None:
    assert measured.script((ASS + more).encode("utf-8-sig")) == found


@pytest.mark.parametrize("text", [
    "", "WEBVTT\n", ASS.replace("Format: Layer, Start, End, Style, Text\n", ""),
    ASS + "Dialogue: 0,0:00:03.00\n", ASS + "[Fonts]\nDialogue: 0,0,0,Default,x\n",
    ASS.replace("Style, Text", "Text, Style"),
])
def test_a_script_that_cannot_be_read(text: str) -> None:
    with pytest.raises(measured.Unreadable):
        measured.script(text.encode())


def pg(kind: int, size: int = 3) -> bytes:
    return b"PG" + struct.pack(">IIBH", 0, 0, kind, size) + bytes(size)


def test_the_display_sets_of_a_pgs() -> None:
    shows, clears = pg(0x16) + pg(0x17) + pg(0x14) + pg(0x15) + pg(0x80, 0), pg(0x16) + pg(0x80, 0)
    assert measured.pgs((shows + clears) * 3) == 6
    for cut in ((shows + clears)[:-1], shows + pg(0x16), shows + pg(0x17) + pg(0x80, 0),
                b"XX" + shows, shows + pg(0x16) + shows, shows + pg(0x99)):
        with pytest.raises(measured.Unreadable):
            measured.pgs(cut)


IDX = ("# VobSub index file, v7 (do not modify this line!)\nsize: 720x576\n"
       "id: en, index: 0\n# timestamp: a remark\n"
       "timestamp: 00:00:01:000, filepos: 000000000\ntimestamp: 00:00:03:000, filepos: 000000800\n")


def test_the_entries_of_a_vobsub() -> None:
    assert measured.vobsub(IDX.encode()) == 2
    for text in ("size: 720x576\n", IDX + "timestamp: 00:00:05\n", IDX + "id: de, index: 1\n"):
        with pytest.raises(measured.Unreadable):
            measured.vobsub(text.encode())


# ---------------------------------------------------------------- a package

def test_a_package_says_what_was_measured_and_nothing_else(tmp_path: Path) -> None:
    rendition(tmp_path / "hls/v0", init(1000), segment(0, GROUP), segment(160, GROUP))
    rendition(tmp_path / "hls/v1", init(1000), segment(0, GROUP), segment(160, GROUP)[:-1])
    rendition(tmp_path / "hls/a0", init(48000, rate=48000), segment(0, AAC, LAVC))
    rendition(tmp_path / "hls/a1", init(48000, rate=48000), segment(0, [(1536, 0)] * 3))
    subs = tmp_path / "subs"
    subs.mkdir()
    (subs / "0.vtt").write_text(VTT)
    (subs / "0.ass").write_text(ASS)
    (subs / "1.sup").write_bytes(pg(0x16) + pg(0x80, 0))
    (subs / "2.idx").write_text(IDX)
    (subs / "3.dvb").write_bytes(b"\x20\x00")
    (subs / "4.vtt").write_text("no WebVTT")
    (subs / "5.sup").write_bytes(b"")
    manifest = {
        "renditions": {"video": [{"dir": "hls/v0"}, {"dir": "hls/v1"}],
                       "audio": [{"dir": "hls/a0"}],
                       "audioSurround": [{"dir": "hls/a1", "mode": "encode"},
                                         {"dir": "hls/a2", "mode": "copy"}]},
        "subtitles": [
            {"path": "subs/0.vtt", "format": "webvtt",
             "styled": {"path": "subs/0.ass", "format": "ass"}},
            {"path": "subs/1.sup", "format": "pgs"}, {"path": "subs/2.idx", "format": "vobsub"},
            {"path": "subs/3.dvb", "format": "dvb"}, {"path": "subs/4.vtt", "format": "webvtt"},
            {"path": "subs/5.sup", "format": "pgs"}]}
    measured.measure(manifest, tmp_path)
    ren = manifest["renditions"]
    assert ren["video"] == [
        {"dir": "hls/v0", "startMs": 80, "pictures": 8, "durationMs": 2002},
        {"dir": "hls/v1", "durationMs": 2002}]              # a damaged segment: no number
    assert ren["audio"] == [{"dir": "hls/a0", "startMs": 21, "durationMs": 1001}]
    assert ren["audioSurround"] == [
        {"dir": "hls/a1", "mode": "encode", "startMs": 5, "durationMs": 1001},
        {"dir": "hls/a2", "mode": "copy"}]                  # no folder at all
    assert manifest["subtitles"] == [
        {"path": "subs/0.vtt", "format": "webvtt", "cues": 2, "emptyCues": 0,
         "styled": {"path": "subs/0.ass", "format": "ass", "cues": 1, "emptyCues": 0}},
        {"path": "subs/1.sup", "format": "pgs", "cues": 1},
        {"path": "subs/2.idx", "format": "vobsub", "cues": 2},
        {"path": "subs/3.dvb", "format": "dvb"},
        {"path": "subs/4.vtt", "format": "webvtt"},
        {"path": "subs/5.sup", "format": "pgs", "cues": 0}]


def test_a_read_the_storage_fails_is_no_number_left_out(tmp_path: Path) -> None:
    def read(path: Path) -> bytes:
        raise OSError(5, "Input/output error")

    package = {"subtitles": [{"path": "subs/0.vtt", "format": "webvtt"}]}
    with pytest.raises(OSError, match="Input/output"):
        list(measured.numbers(package, tmp_path, read=read))
