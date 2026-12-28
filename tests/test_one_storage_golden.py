"""One storage and a catalog that answers without names: every request's body, every log
line and every rename and removal a run makes on the share, as they were before files were
named by volume and path (zaentrum#946). tests/golden/one-storage.json was written by this
test on the code before that change; GOLDEN_WRITE=1 writes it again."""

from __future__ import annotations

import errno
import json
import os
import re
import shutil
import types
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
import structlog
from test_library_flow import (
    ASSET,
    EXTRA,
    ITEM,
    VERSION,
    Binaries,
    Share,
    _handoff,
)

from packager import extras, library, main, worker
from packager import packager as pk
from packager.katalog import KatalogClient

GOLDEN = Path(__file__).parent / "golden" / "one-storage.json"
BASE = "http://catalog.test"
NOW = "2026-11-17T12:00:00Z"
MTIME = 1_700_000_000


def _errors(said: Any, tmp: str) -> Any:
    """An error's words are cut to a length in the code, so where a long one ends depends on
    how long this machine's temporary folder is: a long one is kept up to its first path."""
    if isinstance(said, list):
        return [_errors(v, tmp) for v in said]
    if not isinstance(said, dict):
        return said
    out = {}
    for key, value in said.items():
        if key == "error" and isinstance(value, str):
            for k in range(len(tmp) - 1, 7, -1):          # a path the code cut short
                if value.endswith(tmp[:k]):
                    value = value[:-k] + tmp
                    break
            value = value.replace(tmp, "{tmp}")
            if "{tmp}" in value and (len(value) > 150 or value.count("{tmp}") > 1):
                value = value[: value.index("{tmp}")] + "{tmp}…"
        out[key] = _errors(value, tmp)
    return out


class World:
    """The share of test_library_flow.py, a catalog over httpx that answers as the one
    before names did, and everything a run says and does, written down."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tmp = tmp_path
        self.share = Share(tmp_path, monkeypatch)
        os.utime(self.share.original, (MTIME, MTIME))
        monkeypatch.setattr(pk, "PACKAGES_ROOT", self.share.lib / "packages")
        self.record: dict[str, Any] = {}
        self.steps: dict[str, str] = {"package": "pending"}
        self.said: list[Any] = []
        ids = iter(range(1, 1000))
        monkeypatch.setattr(library, "uuid", types.SimpleNamespace(
            uuid4=lambda: uuid.UUID(int=next(ids))))
        monkeypatch.setattr(library, "utc_now", lambda: NOW)
        self.client = KatalogClient(BASE, f"{BASE}/token", "packager", "secret")
        self.client._http = httpx.Client(transport=httpx.MockTransport(self._answer))
        self._watch(monkeypatch)

    def _answer(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/token":
            return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})
        body = json.loads(request.content) if request.content else None
        self.said.append(["request", request.method, path, body])
        if request.method == "GET":
            if path == "/api/settings":
                return httpx.Response(200, json={})
            if path.endswith("/steps"):
                return httpx.Response(200, json={"steps": self.steps})
            return httpx.Response(200, json=self.record)
        if path.endswith("/packaging-complete"):
            return httpx.Response(200, json={"itemId": ITEM, "current": True})
        return httpx.Response(200, json={})

    def _watch(self, monkeypatch: pytest.MonkeyPatch) -> None:
        here = str(self.tmp)

        def note(what: str, *paths: Any) -> None:
            # A tempfile.TemporaryFile's own name is the standard library's, unlinked by
            # hand on some systems and never made on others.
            if any(".packager-" in str(p) for p in paths):
                return
            if any(str(p).startswith(here) for p in paths):
                self.said.append([what, *(str(p) for p in paths)])

        def watched(module: Any, name: str, count: int) -> None:
            real = getattr(module, name)

            def call(*args: Any, **kw: Any) -> Any:
                note(name, *args[:count])
                return real(*args, **kw)

            monkeypatch.setattr(module, name, call)

        watched(os, "rename", 2)
        watched(os, "replace", 2)
        watched(os, "unlink", 1)
        watched(os, "remove", 1)
        watched(os, "rmdir", 1)
        watched(shutil, "rmtree", 1)

    def text(self) -> str:
        """Everything said, the run's own folder, times and digests of the moment taken
        out."""
        out = json.dumps(_errors(self.said, str(self.tmp)), indent=1, sort_keys=True, default=str)
        for folder in {os.path.realpath(self.tmp), str(self.tmp)}:
            out = out.replace(folder, "{tmp}")
        out = re.sub(r"\.[0-9a-f]{8}\.tmp", ".N.tmp", out)
        out = re.sub(r"dur_s=[0-9.]+", "dur_s=N", out)
        out = re.sub(r'("(?:seconds|elapsed_s)": )[0-9.]+', r'\1"N"', out)
        out = re.sub(r'("packagedAt": )"[^"]+"', r'\1"N"', out)          # the clock
        return out


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    Binaries(monkeypatch)
    w = World(tmp_path, monkeypatch)
    main._configure_logging()
    before = structlog.get_config()
    # The service's own processors, but for the clock and the rendering.
    kept = [p for p in before["processors"][:-1]
            if not isinstance(p, structlog.processors.TimeStamper)]

    def keep(_logger: Any, _method: str, event: dict) -> dict:
        w.said.append(["log", json.loads(json.dumps(event, default=str))])
        raise structlog.DropEvent

    structlog.configure(processors=[*kept, keep], wrapper_class=before["wrapper_class"])
    yield w
    structlog.reset_defaults()


def _item(w: World, mode: str | None, **build: Any) -> dict:
    body = w.share.record()
    block = body["library"]["build"]
    if mode is not None:
        block["mode"] = mode
    if mode in ("establish", "takein"):
        block["originalName"] = "original.mkv"
    block.update(build)
    return body


def _job(w: World, takein: bool = False) -> None:
    worker._handle_message(ITEM, w.client, pk.PackageOptions(), takein=takein)


def establish(w: World, _monkeypatch: pytest.MonkeyPatch) -> None:
    w.record = _item(w, "establish")
    _job(w)


def takein_then_add(w: World, _monkeypatch: pytest.MonkeyPatch) -> None:
    add = _item(w, "add")          # made while the original is at its arrival
    w.record = _item(w, "takein")
    _job(w, takein=True)
    original = w.share.version_dir / "original.mkv"
    add["path"] = str(original)
    add["subtitleFiles"] = [{**add["subtitleFiles"][0],
                             "path": str(w.share.source_dir / "subtitle-1.en.srt")}]
    add["library"]["source"]["recorded"] = True
    add["library"]["source"]["sizeBytes"] = original.stat().st_size
    w.record = add
    w.said.append(["---"])
    _job(w)


def version_rename_fails(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    real = library.place

    def place(staged: Path, target: Path) -> bool:
        if staged.name == "version":
            raise OSError(errno.EIO, "Input/output error", str(staged), None, str(target))
        return real(staged, target)

    monkeypatch.setattr(library, "place", place)
    w.record = _item(w, "establish")
    _job(w)


def source_missing(w: World, _monkeypatch: pytest.MonkeyPatch) -> None:
    w.record = _item(w, "repackage")
    w.record["path"] = str(w.share.original.with_name("gone.mkv"))
    _job(w)


def handoff_packaged(w: World, _monkeypatch: pytest.MonkeyPatch) -> None:
    _handoff(w.share.inbox)
    w.steps = {"transcode": "done", "package": "pending"}
    w.record = _item(w, "repackage")
    _job(w)
    assert not w.share.inbox.exists()


def handoff_broken(w: World, _monkeypatch: pytest.MonkeyPatch) -> None:
    w.record = _item(w, "repackage")
    w.steps = {"transcode": "done", "package": "pending"}
    w.share.inbox.mkdir(parents=True)
    (w.share.inbox / "renditions.json").write_text("{")
    _job(w)


def handoff_missing(w: World, _monkeypatch: pytest.MonkeyPatch) -> None:
    w.record = _item(w, "repackage")
    w.steps = {"transcode": "done", "package": "pending"}
    _job(w)


def legacy(w: World, _monkeypatch: pytest.MonkeyPatch) -> None:
    w.steps = {"package": "pending"}
    w.record = _item(w, None)
    del w.record["library"]
    _job(w)


def extra(w: World, _monkeypatch: pytest.MonkeyPatch) -> None:
    item = w.share.item_dir
    w.record = {
        "id": EXTRA, "type": "extra", "parentId": ITEM, "parentTitle": "Sintel",
        "kind": "trailer", "title": "Trailer", "language": "eng", "path": str(w.share.original),
        "state": "transcoded",
        "library": {
            "contract": 1, "itemDir": str(item), "inboxDir": str(w.share.inbox),
            "stagingDir": str(w.share.work / "staging" / f"extra-{EXTRA}"),
            "extraDir": str(item / "extras" / EXTRA), "recorded": False,
            "record": {"kind": "trailer", "title": "Trailer", "localizedTitles": {},
                       "language": "eng", "seasonNumber": None, "origin": None,
                       "createdAt": NOW, "createdBy": "katalog-manager/test"},
            "original": {"name": w.share.original.name, "sizeBytes": None, "qh1": None},
        },
    }
    extras._handle_extra(EXTRA, {}, w.client, pk.PackageOptions())


def sweep(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """A run that died with the original in its staging folder, and a package store's
    dead run, met by the next start."""
    real = library.place

    class _Killed(BaseException):
        pass

    def place(staged: Path, target: Path) -> bool:
        if staged.name == "version":
            raise _Killed
        return real(staged, target)

    monkeypatch.setattr(library, "place", place)
    w.record = _item(w, "establish")
    with pytest.raises(_Killed):
        _job(w)
    dead = w.share.lib / "packages" / "movies" / "f0" / ITEM / pk.STAGING_DIR
    dead.mkdir(parents=True)
    (dead / "left").write_text("x")
    for folder in (w.share.staging, dead):
        sentinel = folder / pk.SENTINEL
        sentinel.touch()
        os.utime(sentinel, (MTIME, MTIME))
        os.utime(folder, (MTIME, MTIME))
    doc = json.loads((w.share.staging / pk.SENTINEL).read_text())
    doc["startedAt"] = "2023-11-14T22:13:20Z"
    (w.share.staging / pk.SENTINEL).write_text(json.dumps(doc))
    os.utime(w.share.staging / pk.SENTINEL, (MTIME, MTIME))
    w.said.append(["---"])
    main._sweep(600.0, str(w.share.work))
    assert w.share.original.exists() and not w.share.staging.exists() and not dead.exists()


SCENARIOS = (establish, takein_then_add, version_rename_fails, source_missing, handoff_packaged,
             handoff_broken, handoff_missing, legacy, extra, sweep)


@pytest.mark.parametrize("scenario", SCENARIOS, ids=[s.__name__ for s in SCENARIOS])
def test_one_storage_and_no_names_is_as_before(
    scenario: Any, world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The marks of further storages are looked for in the share's own folder, which
    # holds none.
    from packager import storage

    monkeypatch.setattr(storage, "VOLUMES", world.tmp / "volumes")
    monkeypatch.setattr(storage, "_looks", {})
    scenario(world, monkeypatch)
    said = json.loads(world.text())
    every = json.loads(GOLDEN.read_text()) if GOLDEN.exists() else {}
    if os.environ.get("GOLDEN_WRITE"):
        every[scenario.__name__] = said
        GOLDEN.write_text(json.dumps(every, indent=1, sort_keys=True) + "\n")
    assert said == every[scenario.__name__]


def test_the_golden_holds_something_of_every_scenario() -> None:
    every = json.loads(GOLDEN.read_text())
    assert sorted(every) == sorted(s.__name__ for s in SCENARIOS)
    assert ASSET in json.dumps(every["establish"]) and VERSION in json.dumps(every["sweep"])
