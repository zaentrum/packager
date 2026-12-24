"""The I-frame playlist beside a video playlist says the durations it is given (fragments.py)."""
from __future__ import annotations

from pathlib import Path

from test_retime import _durations, _held, _rendition, _segment

from packager import fragments


def _key_pictures(playlist: Path, *, names: list[str] | None = None) -> Path:
    """The I-frame playlist shaka writes beside a video playlist: one key
    picture a segment, lasting as long as the video playlist says."""
    lines = []
    for line in playlist.read_text().splitlines():
        if line.startswith("#EXT-X-MAP"):
            lines.append("#EXT-X-I-FRAMES-ONLY")
        if line.startswith("#EXTINF"):
            lines += [line, "#EXT-X-BYTERANGE:900@84"]
        else:
            lines.append(line)
    if names is not None:
        given = iter(names)
        lines = [next(given) if line.startswith("seg-") else line for line in lines]
    out = playlist.with_name("iframes.m3u8")
    out.write_text("\n".join(lines) + "\n")
    return out


def test_the_key_pictures_playlist_says_the_same_durations(tmp_path: Path) -> None:
    playlist = _rendition(tmp_path, [6.0, 4.0, 0.04], _held())
    iframes = _key_pictures(playlist)
    before = iframes.read_text().splitlines()
    assert fragments.retime(playlist)
    assert _durations(iframes) == _durations(playlist) == [6.0, 14.0, 0.04]
    after = iframes.read_text().splitlines()
    assert "#EXT-X-TARGETDURATION:14" in after
    changed = {"#EXT-X-TARGETDURATION", "#EXTINF"}
    assert [x for x in after if x.split(":")[0] not in changed] == [
        x for x in before if x.split(":")[0] not in changed]


def test_a_key_pictures_playlist_of_other_segments_is_left(tmp_path: Path) -> None:
    """Its durations can only be told where it lists a picture for each segment."""
    playlist = _rendition(tmp_path, [6.0, 4.0, 0.04], _held())
    iframes = _key_pictures(playlist, names=["seg-1.m4s", "seg-1.m4s", "seg-3.m4s"])
    written = iframes.read_text()
    assert fragments.retime(playlist) and iframes.read_text() == written


def test_a_playlist_that_is_not_written_again_keeps_its_key_pictures(tmp_path: Path) -> None:
    segments = [_segment(0, [(6000, 0)]), _segment(6000, [(6000, 0)])]
    playlist = _rendition(tmp_path, [6.0, 6.0], segments)
    iframes = _key_pictures(playlist)
    iframes.write_text(iframes.read_text().replace("#EXTINF:6.000", "#EXTINF:5.900"))
    written = iframes.read_text()
    assert not fragments.retime(playlist) and iframes.read_text() == written
