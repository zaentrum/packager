"""A handoff made from another file than the title's: renditions.json names
the file the transcoder read by its size and quick hash (`source.sizeBytes`,
`source.qh1`), and the packager refuses it for any other. A rung without a
file of its own is read from the title's file, so such a package would mix
the two. A handoff that names neither is packaged as before."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path

import httpx
import pytest

from packager import extras, worker
from packager import packager as pk
from packager.katalog import KatalogClient
from packager.libv2_records import qh1
from packager.renditions import ContractError, resolve_inputs

ITEM = "7a1c0de0-0000-4000-8000-000000000002"
EXTRA = "16aa63f3-0000-4000-8000-0000000000e1"
PARENT = "ea886f9b-0d06-4f0f-babb-d2a1162f9b01"
BASE = "http://catalog.test"

# The quick hash of the files bytes(i % 251 for i in range(size)). The
# transcoder's tests hold the same table: both sides must tell a file alike.
QH1_VECTORS = [
    (0, "sha256:af5570f5a1810b7af78caf4bc70a660f0df51e42baf91d4de5b2328de0e83dfc"),
    (10, "sha256:fa60074d03cd7559a68754df5d06995e3a10521648e913ed52c4bfb6d161af80"),
    (65536, "sha256:a88e01798571299d6a95cdfaf044f7a306e673064e8139561dcea7001841a92e"),
    (65537, "sha256:c0865b1319ec19967c808e02a03eb198dd1014338e09b450ca65817ae7651c51"),
    (100000, "sha256:90f0922ba6a6508c0fb2d27752a177eccc5b844173b7a0465782d6b54ef6bdf8"),
    (131072, "sha256:879cf991fe0d9f179bb9545da8fcb555f6d52e4c639cc6560069dfac1cb5bfc1"),
    (131073, "sha256:551c6d21d1c64099b8a021565bae2cb48815b6faa768f03160e3a269ac8ba85b"),
    (300000, "sha256:59660be23dd6871a1bca5315432f67ebead67c4be719c5d37bc8a954440e2bb6"),
]


def _bytes(size: int) -> bytes:
    return bytes(i % 251 for i in range(size))


@pytest.mark.parametrize(("size", "want"), QH1_VECTORS)
def test_the_quick_hash_both_workers_take(tmp_path: Path, size: int, want: str) -> None:
    (tmp_path / "f.bin").write_bytes(_bytes(size))
    assert qh1(str(tmp_path / "f.bin")) == want


# ------------------------------------------------------------- the handoff

COPY = {"id": "v0", "label": "source", "file": None, "mode": "copy", "encoder": "copy"}
LOWER = {"id": "v1", "label": "720p", "file": "v1.mkv", "mode": "encode", "encoder": "libx264"}
ENCODE = {"id": "v0", "label": "source", "file": "prepared.mkv", "mode": "encode",
          "encoder": "libx265"}


def _file(path: Path, size: int = 200_000) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_bytes(size))
    return path


def _made_from(path: Path) -> dict:
    """The source block of a handoff made from `path` as it is now."""
    return {"codec": "h264", "width": 1280, "height": 720, "durationMs": 33_000,
            "bitRate": 2_400_000, "sizeBytes": path.stat().st_size, "qh1": qh1(str(path))}


def _handoff(inbox: Path, source: dict, rungs: list[dict]) -> Path:
    inbox.mkdir(parents=True, exist_ok=True)
    for rung in rungs:
        if rung["file"]:
            (inbox / rung["file"]).write_bytes(b"x")
    (inbox / "renditions.json").write_text(json.dumps(
        {"version": 1, "segmentSeconds": 6, "source": source, "video": rungs}))
    return inbox


@pytest.mark.parametrize("rungs", [[COPY, LOWER], [ENCODE], [ENCODE, LOWER]],
                         ids=["mixed", "one-encode", "encodes"])
def test_a_handoff_made_from_the_titles_file_is_taken(tmp_path: Path, rungs: list) -> None:
    original = _file(tmp_path / "clip.mkv")
    inbox = _handoff(tmp_path / "inbox", _made_from(original), rungs)
    assert resolve_inputs(inbox, str(original)).kind == "contract"


@pytest.mark.parametrize("rungs", [[COPY, LOWER], [ENCODE], [ENCODE, LOWER]],
                         ids=["mixed", "one-encode", "encodes"])
def test_a_handoff_made_from_a_file_of_another_size_is_refused(
    tmp_path: Path, rungs: list,
) -> None:
    old = _file(tmp_path / "old.mkv")
    new = _file(tmp_path / "clip.mkv", 210_000)
    inbox = _handoff(tmp_path / "inbox", _made_from(old), rungs)
    with pytest.raises(ContractError) as e:
        resolve_inputs(inbox, str(new))
    assert str(e.value) == ("made from another file than clip.mkv (200000 bytes, the file now "
                            "210000): re-encode it")


def test_a_handoff_made_from_another_file_of_the_same_size_is_refused(tmp_path: Path) -> None:
    original = _file(tmp_path / "clip.mkv")
    inbox = _handoff(tmp_path / "inbox", _made_from(original), [COPY, LOWER])
    with open(original, "r+b") as f:
        f.write(b"other")
    with pytest.raises(ContractError) as e:
        resolve_inputs(inbox, str(original))
    assert str(e.value) == ("made from another file than clip.mkv (same size, another quick "
                            "hash): re-encode it")


@pytest.mark.parametrize("source", [
    None, {}, {"codec": "h264"}, {"codec": "h264", "sizeBytes": None, "qh1": None},
], ids=["no-block", "empty", "older-transcoder", "nulls"])
def test_a_handoff_that_names_no_file_is_taken_as_before(tmp_path: Path, source) -> None:
    original = _file(tmp_path / "clip.mkv")
    inbox = _handoff(tmp_path / "inbox", source, [ENCODE])
    assert resolve_inputs(inbox, str(original)).kind == "contract"
    # And with the title's file gone, as before.
    assert resolve_inputs(inbox, str(tmp_path / "gone.mkv")).kind == "contract"


def test_a_handoff_that_names_a_file_needs_the_titles_file(tmp_path: Path) -> None:
    original = _file(tmp_path / "clip.mkv")
    inbox = _handoff(tmp_path / "inbox", _made_from(original), [ENCODE])
    original.unlink()
    with pytest.raises(ContractError, match="^source file missing: .*clip.mkv$"):
        resolve_inputs(inbox, str(original))


def test_a_title_file_that_cannot_be_read_is_no_match(tmp_path: Path) -> None:
    original = _file(tmp_path / "clip.mkv")
    inbox = _handoff(tmp_path / "inbox", _made_from(original), [ENCODE])
    original.unlink()
    original.mkdir()
    source = json.loads((inbox / "renditions.json").read_text())
    source["source"]["sizeBytes"] = original.stat().st_size
    (inbox / "renditions.json").write_text(json.dumps(source))
    with pytest.raises(ContractError, match="^source file unreadable: .*clip.mkv: "):
        resolve_inputs(inbox, str(original))


def test_the_catalog_gets_the_source_block_without_the_files_name(tmp_path: Path) -> None:
    original = _file(tmp_path / "clip.mkv")
    block = _made_from(original)
    inbox = _handoff(tmp_path / "inbox", block, [ENCODE])
    inputs = resolve_inputs(inbox, str(original))
    assert worker._source_block(inputs, str(original)) == {
        k: v for k, v in block.items() if k not in ("sizeBytes", "qh1")}


# ------------------------------------------------------------- the workers

class Message:
    def __init__(self, value: dict) -> None:
        self._value = json.dumps(value).encode()

    def value(self) -> bytes:
        return self._value

    def error(self) -> None:
        return None

    def partition(self) -> int:
        return 0

    def offset(self) -> int:
        return 0


class Broker:
    """One message for the consumer; `stop` is set once it has been polled."""

    def __init__(self, value: dict, stop: threading.Event) -> None:
        self.pending = [Message(value)]
        self.stop = stop
        self.committed: list[int] = []

    def subscribe(self, _topics: list[str]) -> None:
        pass

    def poll(self, _timeout: float) -> Message | None:
        if not self.pending:
            self.stop.set()
            return None
        return self.pending.pop(0)

    def commit(self, message: Message) -> None:
        self.committed.append(message.offset())

    def close(self) -> None:
        pass


def _run(monkeypatch: pytest.MonkeyPatch, module, loop, value: dict, records: dict) -> tuple:
    """One message through `loop`, against a catalog that answers `records`
    by path. (The offsets committed, the writes.)"""
    stop = threading.Event()
    broker = Broker(value, stop)
    writes: list[tuple[str, str, object]] = []

    def catalog(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/token":
            return httpx.Response(200, json={"access_token": "t", "expires_in": 300})
        if request.method == "GET":
            return httpx.Response(200, json=records[path])
        writes.append((request.method, path, json.loads(request.content or b"null")))
        return httpx.Response(200, json={})

    client = KatalogClient(BASE, f"{BASE}/token", "worker", "not-a-secret")
    client._http = httpx.Client(transport=httpx.MockTransport(catalog))
    monkeypatch.setattr(module, "build_consumer", lambda **_kw: broker)
    monkeypatch.setattr(module, "package_item", lambda *_a, **_kw: pytest.fail("packaged"))
    loop(client, "broker.test:9092", "group", "topic", "PLAINTEXT", 0.0, stop)
    return broker.committed, writes


def _replaced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> tuple[Path, Path]:
    """The title's new file, and a handoff of its old one in the legacy inbox."""
    old = _file(tmp_path / "old.mkv")
    new = _file(tmp_path / "clip.mkv", 210_000)
    inbox = _handoff(tmp_path / "_inbox" / name, _made_from(old), [COPY, LOWER])
    monkeypatch.setattr(worker, "_INBOX_ROOT", tmp_path / "_inbox")
    monkeypatch.setattr(extras, "_INBOX_ROOT", tmp_path / "_inbox")
    return new, inbox


DIFFERS = "made from another file than clip.mkv (200000 bytes, the file now 210000)"
REFUSED = f"transcoder handoff: {DIFFERS}: re-encode it"
EXTRA_REFUSED = f"transcoder handoff: {DIFFERS}: package the extra again (packageExtra)"


def test_an_item_with_a_handoff_of_its_old_file_fails_the_step_and_is_acked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    new, inbox = _replaced(tmp_path, monkeypatch, ITEM)
    path = f"/api/analyze/items/{ITEM}"
    committed, writes = _run(
        monkeypatch, worker, worker.run_worker,
        {"itemId": ITEM, "type": "movie", "step": "package", "status": "done"},
        {path: {"id": ITEM, "type": "movie", "title": "Clip", "year": 2020,
                "durationMs": 33_000, "path": str(new)},
         f"{path}/steps": {"itemId": ITEM, "steps": {"transcode": "done"}}})
    assert writes == [("PUT", f"{path}/steps/package",
                       {"status": "failed", "reasonCode": "other", "error": REFUSED})]
    assert committed == [0]
    assert (inbox / "renditions.json").exists()  # as after any failed package step


def test_an_extra_with_a_handoff_of_its_old_file_fails_the_step_and_is_acked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    new, inbox = _replaced(tmp_path, monkeypatch, f"extra-{EXTRA}")
    path = f"/api/analyze/extras/{EXTRA}"
    committed, writes = _run(
        monkeypatch, extras, extras.run_extras_worker,
        {"extraId": EXTRA, "parentId": PARENT, "type": "extra", "step": "package",
         "status": "queued"},
        {path: {"id": EXTRA, "type": "extra", "parentId": PARENT, "kind": "trailer",
                "title": "Trailer", "language": "en", "path": str(new), "state": "transcoded",
                "removedAt": None}})
    assert writes == [("PUT", f"{path}/steps/package",
                       {"status": "failed", "reasonCode": "other", "error": EXTRA_REFUSED})]
    assert committed == [0]
    assert (inbox / "renditions.json").exists()


# ------------------------------------------------- what needs an encode

@pytest.mark.parametrize(("video", "audio", "overall", "size", "why"), [
    ({"codec_name": "hevc"}, [], None, 1000, None),
    ({"codec_name": "h264"}, [], None, 1000, "video codec h264"),
    ({"codec_name": "hevc", "bit_rate": "8000000"}, [], 9_000_000, 1000, None),
    ({"codec_name": "hevc", "bit_rate": "8100000"}, [], None, 1000,
     "8.1 Mbit/s of video, above 8"),
    # The video's rate where only the file says one: less the audio's.
    ({"codec_name": "hevc"}, [{"bit_rate": "640000"}], 8_400_000, 1000, None),
    ({"codec_name": "hevc"}, [{}], 8_400_000, 1000, "8.4 Mbit/s of video, above 8"),
    # A 4K picture has the higher cap.
    ({"codec_name": "hevc", "width": 3840, "height": 1600}, [], 13_000_000, 1000, None),
    ({"codec_name": "hevc", "width": 1920, "height": 2160}, [], 15_000_000, 1000,
     "15.0 Mbit/s of video, above 14"),
    ({"codec_name": "hevc"}, [], None, 15 * 1024 ** 3, None),
    ({"codec_name": "hevc"}, [], None, 15 * 1024 ** 3 + 1, "16106127361 bytes, above 15 GiB"),
], ids=["hevc", "codec", "at-the-cap", "above", "less-audio", "audio-unknown", "4k",
        "4k-above", "at-the-size", "above-the-size"])
def test_why_a_file_needs_an_encode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, video: dict, audio: list,
    overall: int | None, size: int, why: str | None,
) -> None:
    (tmp_path / "clip.mkv").touch()
    os.truncate(tmp_path / "clip.mkv", size)     # sparse: nothing is written
    monkeypatch.setattr(pk, "_ffprobe", lambda _path: pk._Probe(
        container="matroska", duration_ms=33_000, video=video, audio=audio, subtitles=[],
        bit_rate=overall))
    assert pk.needs_encode(tmp_path / "clip.mkv") == why


def test_a_file_that_cannot_be_probed_is_not_taken_for_fine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fails(_path: Path) -> None:
        raise OSError("no ffprobe")

    monkeypatch.setattr(pk, "_ffprobe", fails)
    assert pk.needs_encode(tmp_path / "clip.mkv") == "it can't be probed: no ffprobe"
