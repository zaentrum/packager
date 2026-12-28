"""A catalog that answers with names (the header Zaentrum-File-Names): the packager opens
each file by its own mount table, here at another place than the catalog's, reports names
back, and does the same renames and removals as with full paths. A volume it lacks and a
storage that is away wait; a name that is none, and a link that leads out, fail with
words; nothing of them touches a file."""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
import structlog
from test_catalog_away import TOPIC, Rig
from test_library_flow import EXTRA, ITEM, NEXT_VERSION, VERSION, Binaries, Share
from test_one_storage_golden import (
    ASSET,
    GOLDEN,
    SCENARIOS,
    World,
    _item,
    _job,
)

from packager import apart, extras, library, main, mounts, names, storage, worker
from packager import packager as pk
from packager.katalog import (
    EXTRA_OPENED,
    EXTRA_PLACES,
    ITEM_OPENED,
    ITEM_PLACES,
    ClaimedExtra,
    ClaimedItem,
    KatalogClient,
    Unrecorded,
)

HEADER = {"Zaentrum-File-Names": "1"}
PLATFORM = "6b1f0f9e-platform"


def named(value: Any, root: str, volume: str = "media") -> Any:
    """A record as the catalog names it: every full path under root, by its volume."""
    if isinstance(value, str):
        if value == root or value.startswith(root + "/"):
            return f"{volume}:/{value[len(root):].lstrip('/')}"
        return value
    if isinstance(value, dict):
        return {k: named(v, root, volume) for k, v in value.items()}
    if isinstance(value, list):
        return [named(v, root, volume) for v in value]
    return value


class NamedWorld(World):
    """The golden test's world, its catalog answering with names."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        super().__init__(tmp_path, monkeypatch)
        self.asked: list[str | None] = []

    def _answer(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/token":
            return super()._answer(request)
        self.asked.append(request.headers.get("Zaentrum-File-Names"))
        answer = super()._answer(request)
        body = json.loads(answer.content)
        if request.method == "GET":
            body = named(body, str(self.share.lib))
        return httpx.Response(answer.status_code, json=body, headers=HEADER)


def _listen(monkeypatch: pytest.MonkeyPatch, w: World) -> None:
    """The world's log, by the service's own processors but the clock and the rendering."""
    main._configure_logging()
    before = structlog.get_config()
    kept = [p for p in before["processors"][:-1]
            if not isinstance(p, structlog.processors.TimeStamper)]

    def keep(_logger: Any, _method: str, event: dict) -> dict:
        w.said.append(["log", json.loads(json.dumps(event, default=str))])
        raise structlog.DropEvent

    structlog.configure(processors=[*kept, keep], wrapper_class=before["wrapper_class"])


@pytest.fixture(autouse=True)
def fresh(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv("MEDIA_VOLUMES", raising=False)
    monkeypatch.setattr(mounts, "_said", threading.local())
    monkeypatch.setattr(mounts, "_last", False)
    monkeypatch.setattr(storage, "_looks", {})
    yield
    structlog.reset_defaults()


def _world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: type[World]) -> World:
    Binaries(monkeypatch)
    monkeypatch.setenv("MEDIA_VOLUMES", f"media={tmp_path / 'katalog'}")
    monkeypatch.setattr(storage, "VOLUMES", tmp_path / "volumes")
    w = kind(tmp_path, monkeypatch)
    _listen(monkeypatch, w)
    return w


def _tree(root: Path) -> dict[str, bytes | str]:
    return {str(p.relative_to(root)): (os.readlink(p) if p.is_symlink() else
                                       p.read_bytes() if p.is_file() else "dir")
            for p in sorted(root.rglob("*"))}


def _writes(w: World) -> list[tuple[str, str, Any]]:
    return [(e[1], e[2], e[3]) for e in w.said if e[0] == "request" and e[1] != "GET"]


def _ops(w: World) -> list[list[str]]:
    return [e for e in w.said if e[0] not in ("request", "log")]


# ------------------------------------------- the same run, by names

def _comparable(entries: list) -> list:
    """An error's words up to their first path: where a long one is cut depends on the
    machine (test_one_storage_golden)."""
    def short(node: Any) -> Any:
        if isinstance(node, list):
            return [short(v) for v in node]
        if not isinstance(node, dict):
            return node
        out = {}
        for key, value in node.items():
            if key == "error" and isinstance(value, str):
                at = [i for i in (value.find("{tmp}"), value.find("media:/")) if i >= 0]
                value = value[: min(at)] if at else value
            out[key] = short(value)
        return out

    return short(entries)


def _by_names(entries: list) -> list:
    """What the golden file holds, with the names a catalog that answers with names hears
    and the log writes; renames and removals are of the same files. A version or an extra
    in the library is handed over once the catalog's settings have said that it still
    takes names."""
    out = []
    for entry in entries:
        if entry[0] == "request" and entry[2].endswith("/packaging-complete") \
                and entry[3].get("layout") == "v2":
            out.append(["request", "GET", "/api/settings", None])
        if entry[0] in ("request", "log"):
            text = json.dumps(entry).replace("{tmp}/katalog/", "media:/")
            entry = json.loads(text.replace("{tmp}/katalog", "media:/"))
        out.append(entry)
    return out


@pytest.mark.parametrize("scenario", SCENARIOS, ids=[s.__name__ for s in SCENARIOS])
def test_names_make_the_same_run_and_come_back_as_names(
    scenario: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = _world(tmp_path, monkeypatch, NamedWorld)
    scenario(w, monkeypatch)
    said = json.loads(w.text())
    golden = json.loads(GOLDEN.read_text())[scenario.__name__]
    assert _comparable(said) == _comparable(_by_names(golden))
    assert w.asked and set(w.asked) == {"1"}                # every request asks for names
    spoken = json.dumps([e for e in w.said if e[0] in ("request", "log")], default=str)
    # No path on a volume of this container. (A long temporary folder can have an error's
    # words cut inside the volume's own place: that is no path on it.)
    assert f"{w.share.lib}/" not in spoken


@pytest.mark.parametrize("scenario", SCENARIOS, ids=[s.__name__ for s in SCENARIOS])
def test_an_answer_without_the_header_is_used_as_before_with_a_table(
    scenario: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = _world(tmp_path, monkeypatch, World)
    scenario(w, monkeypatch)
    golden = json.loads(GOLDEN.read_text())[scenario.__name__]
    assert _comparable(json.loads(w.text())) == _comparable(golden)


# ------------------------------------------- what can't be opened

def _record(w: World, mode: str = "establish", **fields: Any) -> dict:
    body = named(_item(w, mode), str(w.share.lib))
    body.update(fields)
    return body


class Answers(World):
    """Names as the test writes them."""

    def _answer(self, request: httpx.Request) -> httpx.Response:
        answer = super()._answer(request)
        return httpx.Response(answer.status_code, content=answer.content,
                              headers={**HEADER, "content-type": "application/json"})


def _refused(w: World, takein: bool = False) -> tuple[str, str, Any]:
    """The one write of a job whose record can't be used, nothing touched."""
    before = _tree(w.share.lib)
    _job(w, takein=takein)
    assert _tree(w.share.lib) == before
    assert _ops(w) == []
    [write] = _writes(w)
    return write


STEP = f"/api/analyze/items/{ITEM}/steps"


@pytest.mark.parametrize("where", ["all", "path", "subtitle", "storage"])
@pytest.mark.parametrize("takein", [False, True], ids=["package", "takein"])
def test_a_volume_this_packager_lacks_waits(
    where: str, takein: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = _world(tmp_path, monkeypatch, Answers)
    mode = "takein" if takein else "establish"
    record = _record(w, mode)
    if where == "all":
        record = named(_item(w, mode), str(w.share.lib), "fast")
    elif where == "path":
        record["path"] = record["path"].replace("media:", "fast:")
    elif where == "subtitle":
        record["subtitleFiles"][0]["path"] = "fast:/subtitles/x.srt"
    else:
        record["library"]["storage"] = {"id": "i", "name": "fast", "platform": PLATFORM,
                                        "root": "fast:/"}
    w.record = record
    step = "takein" if takein else "package"
    w.steps = {step: "pending"}
    assert _refused(w, takein) == ("PUT", f"{STEP}/{step}", {
        "status": "pending", "details": "waits_for=not-mounted:fast"})


def test_a_further_volume_of_the_default_table_without_its_folder_is_not_mounted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    others = tmp_path / "volumes"
    (others / "archive").mkdir(parents=True)
    table = names.Table({names.MEDIA: str(tmp_path / "katalog")}, str(others))
    monkeypatch.setattr(mounts, "table", lambda: table)
    record = mounts.read({"path": "fast:/x.mkv"}, HEADER, ["path"])
    assert (record.fault.answer, record.fault.volume) == (names.NOT_MOUNTED, "fast")
    record = mounts.read({"path": "archive:/x.mkv"}, HEADER, ["path"])
    assert record.fault is None and record.body == {"path": f"{others}/archive/x.mkv"}


@pytest.mark.parametrize("path", ["media:movies/x.mkv", "media:/movies/../x.mkv", "movies/x.mkv",
                                  "Media:/x.mkv"])
def test_a_name_that_is_none_fails_with_words(
    path: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = _world(tmp_path, monkeypatch, Answers)
    w.record = _record(w, path=path)
    method, url, body = _refused(w)
    assert (method, url, body["status"]) == ("PUT", f"{STEP}/package", "failed")
    assert "malformed" in body["error"]


def test_a_link_that_leads_out_of_the_volumes_fails_with_words(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = _world(tmp_path, monkeypatch, Answers)
    w.record = _record(w)
    outside = tmp_path / "outside.mkv"
    w.share.original.rename(outside)
    w.share.original.symlink_to(outside)
    w.said.clear()
    method, url, body = _refused(w)
    assert (body["status"], url) == ("failed", f"{STEP}/package")
    assert "outside" in body["error"] and str(tmp_path) not in body["error"]
    assert outside.exists()


def test_a_volume_whose_folder_is_gone_waits_as_a_storage_that_is_away(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = _world(tmp_path, monkeypatch, Answers)
    monkeypatch.setenv("MEDIA_VOLUMES", f"media={w.share.lib},fast={tmp_path / 'gone'}")
    w.record = _record(w)
    w.record["subtitleFiles"][0]["path"] = "fast:/x.srt"
    assert _refused(w)[2] == {"status": "pending", "details": "waits_for=storage-away"}


def test_a_finished_step_is_not_said_to_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = _world(tmp_path, monkeypatch, Answers)
    w.record = _record(w, path="fast:/x.mkv")
    w.steps = {"package": "done"}
    _job(w)
    assert _writes(w) == [] and _ops(w) == []


@pytest.mark.parametrize(("path", "status", "says"), [
    ("fast:/x.mov", "pending", "waits_for=not-mounted:fast"),
    ("media:x.mov", "failed", "malformed"),
])
def test_an_extra_waits_and_fails_as_an_item(
    path: str, status: str, says: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = _world(tmp_path, monkeypatch, Answers)
    w.record = {"id": EXTRA, "parentId": ITEM, "kind": "trailer", "title": "Trailer",
                "path": path, "state": "transcoded"}
    before = _tree(w.share.lib)
    extras._handle_extra(EXTRA, {"extraId": EXTRA}, w.client)
    assert _tree(w.share.lib) == before and _ops(w) == []
    [(method, url, body)] = _writes(w)
    assert (method, url, body["status"]) == (
        "PUT", f"/api/analyze/extras/{EXTRA}/steps/package", status)
    assert says in body.get("details", "") + body.get("error", "")


def test_the_record_names_every_place(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    w = _world(tmp_path, monkeypatch, World)
    lib = str(w.share.lib)
    body = _item(w, "establish")
    body["library"]["storage"] = {"id": "i", "name": "media", "platform": PLATFORM, "root": lib}
    body["library"]["current"] = {"versionId": VERSION, "dir": str(w.share.version_dir)}
    full = ClaimedItem.from_json(body)
    sent = named(body, lib)
    reading = mounts.read(sent, HEADER, ITEM_PLACES, ITEM_OPENED)
    by_name = ClaimedItem.from_json(sent, reading)
    assert reading.fault is None and by_name.library_error is None
    for attribute in ("root", "item_dir", "inbox_dir", "current", "storage"):
        assert getattr(by_name.library, attribute) == getattr(full.library, attribute)
    assert by_name.library.build.staging_dir == full.library.build.staging_dir
    assert by_name.library.build.version_dir == full.library.build.version_dir
    assert by_name.library.source.record_dir == full.library.source.record_dir
    assert (by_name.path, by_name.subtitle_files) == (full.path, full.subtitle_files)
    assert by_name.subtitle_files[0]["id"] == ASSET
    assert by_name.library.build.version_name == f"media:/{w.share.version_dir.relative_to(lib)}"
    assert full.library.build.version_name is None
    assert "Sintel" in by_name.library.source.library_path      # no place: kept as it is
    assert sorted(reading.opened) == sorted(named(
        [str(w.share.original), str(w.share.srt), str(w.share.item_dir), str(w.share.inbox)], lib))


# ------------------------------------------- what a run that died left

def test_a_half_added_package_is_looked_for_by_this_services_own_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    staging = tmp_path / "katalog" / ".work" / "staging" / VERSION
    (staging / "version").mkdir(parents=True)
    (staging / "version" / library.COMPLETE).write_text("")
    version = tmp_path / "katalog" / "versions" / VERSION
    (version / "hls").mkdir(parents=True)
    note = {"versionDir": "/another/mount/versions/" + VERSION,
            "versionName": f"media:/versions/{VERSION}"}
    (staging / library.SENTINEL).write_text(json.dumps(note))
    monkeypatch.setenv("MEDIA_VOLUMES", f"media={tmp_path / 'katalog'}")
    assert library.half_added(staging)
    # A volume this service no longer has: nothing is known, and the folder is kept.
    (staging / library.SENTINEL).write_text(json.dumps({**note, "versionName": "fast:/v"}))
    assert library.half_added(staging)


# ------------------------------------------- the start, the sweeps, the log

@pytest.mark.parametrize("value", ["", "media", "media=/a,media=/b", "media=/a,fast=/a/b"])
def test_a_refused_table_stops_the_start_with_one_line(
    value: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("MEDIA_VOLUMES", value)
    monkeypatch.setattr(main.Config, "from_env", lambda: pytest.fail("the start went on"))
    assert main.main() == 1
    [line] = capsys.readouterr().out.strip().splitlines()
    assert json.loads(line)["event"] == "packager.mount_table_refused"


def test_the_sweeps_go_by_this_services_own_places(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def marked(root: Path, name: str) -> None:
        root.mkdir(parents=True)
        (root / storage.MARK).write_text(json.dumps(
            {"platform": PLATFORM, "storage": f"id-{name}", "name": name}))

    marked(tmp_path / "one", "media")
    marked(tmp_path / "elsewhere", "fast")
    marked(tmp_path / "volumes" / "stray", "stray")          # a folder the table hasn't
    monkeypatch.setattr(storage, "VOLUMES", tmp_path / "volumes")
    monkeypatch.setattr(pk, "PACKAGES_ROOT", tmp_path / "one" / "packages")
    monkeypatch.setenv("MEDIA_VOLUMES",
                       f"media={tmp_path / 'one'},fast={tmp_path / 'elsewhere'}")
    swept: list[tuple[str, str]] = []
    monkeypatch.setattr(apart, "sweep", lambda of, _grace, work: swept.append((of.root, work)))
    main._sweep(0.0, str(tmp_path / "one" / ".work"))
    assert sorted(swept) == [
        (str(tmp_path / "elsewhere"), str(tmp_path / "elsewhere" / ".work")),
        (str(tmp_path / "one"), str(tmp_path / "one" / ".work"))]


def test_the_places_follow_the_table(monkeypatch: pytest.MonkeyPatch) -> None:
    assert mounts.media_place() == "/var/lib/katalog" and mounts.own_places() is None
    monkeypatch.setenv("MEDIA_VOLUMES", "media=/srv/a,fast=/srv/b")
    assert mounts.media_place() == "/srv/a" and mounts.own_places() == {"fast": "/srv/b"}


def test_only_a_path_on_a_volume_is_written_as_its_name(monkeypatch: pytest.MonkeyPatch) -> None:
    said = ("/srv/a/x.mkv and '/srv/a' (/srv/a-b/x, /x/srv/a/y), /srv/b/c: "
            "[Errno 2] '/srv/b/d e.mkv'. In /srv/a.")
    monkeypatch.setenv("MEDIA_VOLUMES", "media=/srv/a,fast=/srv/b")
    mounts.read({}, HEADER, [])
    assert mounts.as_names(said) == (
        "media:/x.mkv and 'media:/' (/srv/a-b/x, /x/srv/a/y), fast:/c: "
        "[Errno 2] 'fast:/d e.mkv'. In media:/.")
    mounts.read({}, {}, [])
    assert mounts.as_names(said) == said
    monkeypatch.delenv("MEDIA_VOLUMES")
    mounts.read({}, HEADER, [])
    assert mounts.as_names("/var/lib/katalog-volumes/fast/x, /var/lib/katalog/y") == (
        "fast:/x, media:/y")


# ------------------------------------------- two storages that hold the same path

class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        body = self.rfile.read(int(self.headers.get("content-length") or 0))
        # The catalog takes the names it gave back to its own paths, as a real one does.
        sent = body.replace(b"fast:/", f"{self.server.root}/".encode())
        request = httpx.Request(self.command, f"http://catalog{self.path}", content=sent or None)
        answer = self.server.catalog(request)
        said = answer.read()
        if self.command == "GET" and self.path.endswith(ITEM):
            said = json.dumps(named(json.loads(said), self.server.root, "fast")).encode()
        if body and self.path != "/token":          # the token's request is a form
            self.server.heard.append((self.path, json.loads(body)))
        self.send_response(answer.status_code)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(said)))
        self.send_header("Zaentrum-File-Names", "1")
        self.end_headers()
        self.wfile.write(said)

    do_PUT = do_POST = do_GET

    def log_message(self, *_args: object) -> None:
        pass


def test_of_two_storages_that_hold_a_path_the_named_one_is_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("no_proxy", "*")
    monkeypatch.setattr(apart, "START_METHOD", "fork")
    monkeypatch.setattr(apart, "_lingering", {})
    other = Share(tmp_path / "first", monkeypatch)           # media: the same paths
    share = Share(tmp_path / "second", monkeypatch)          # fast: the title's
    rig = Rig("item-v2", share, Binaries(monkeypatch), monkeypatch)
    rig._record["library"]["storage"] = {"id": "id-fast", "name": "fast", "platform": PLATFORM,
                                         "root": str(share.lib)}
    for root, name in ((other.lib, "media"), (share.lib, "fast")):
        (root / storage.MARK).write_text(json.dumps(
            {"platform": PLATFORM, "storage": f"id-{name}", "name": name}))
    monkeypatch.setenv("MEDIA_VOLUMES", f"media={other.lib},fast={share.lib}")
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.catalog, server.root, server.heard = rig.catalog, str(share.lib), []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    untouched = _tree(other.lib)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    monkeypatch.setattr(worker, "build_consumer", rig.broker.consumer)
    try:
        worker.run_worker(KatalogClient(url, f"{url}/token", "worker", "not-a-secret"),
                          "broker.test:9092", "group", TOPIC, "PLAINTEXT", 0.0, rig.broker.stop,
                          pk.PackageOptions(old_package_grace_seconds=0))
    finally:
        server.shutdown()
        server.server_close()
    assert _tree(other.lib) == untouched
    assert (share.version_dir / "original.mkv").exists() and not share.original.exists()
    [done] = [b for p, b in server.heard if p.endswith("/packaging-complete")]
    version = share.version_dir.relative_to(share.lib)
    assert done["versionDir"] == f"fast:/{version}"
    assert done["original"] == {"path": f"fast:/{version}/original.mkv", "name": "original.mkv"}
    assert str(tmp_path) not in json.dumps(server.heard)


# ------------------------------------------- the catalog rolled back during a run

CATALOG = "/srv/catalog"        # where the catalog itself has the library


class RolledBack(NamedWorld):
    """Answers with names until `back` is set; from then on as the release before names:
    no header, full paths at the catalog's own place, and a version or an extra is taken
    only where its folder is one of those."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        super().__init__(tmp_path, monkeypatch)
        self.back = False
        self.fails: list[tuple[str, int]] = []      # (end of a path, status) to answer first
        self.posted: list[dict] = []

    def _answer(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/token":
            return super()._answer(request)
        post = request.url.path.endswith("/packaging-complete")
        if post:
            self.posted.append(json.loads(request.content))
        if self.fails and request.url.path.endswith(self.fails[0][0]):
            return httpx.Response(self.fails.pop(0)[1], json={"error": "not now"})
        if not self.back:
            return super()._answer(request)
        answer = World._answer(self, request)
        if post:
            folder = self.posted[-1].get("versionDir") or self.posted[-1].get("extraDir")
            if not folder.startswith(f"{CATALOG}/movies/"):
                return httpx.Response(409, json={"error": f"versionDir is {folder}"})
        return httpx.Response(answer.status_code, content=answer.content.replace(
            str(self.share.lib).encode(), CATALOG.encode()),
            headers={"content-type": "application/json"})


def _rolls_back(monkeypatch: pytest.MonkeyPatch, w: World, payload: str,
                what: str = "back") -> None:
    """Once the run has built, before it hands over: the catalog is rolled back (`what`:
    or whatever else its world turns to then)."""
    built = getattr(library, payload)

    def then(*args: Any, **kwargs: Any) -> Any:
        setattr(w, what, True)
        return built(*args, **kwargs)

    monkeypatch.setattr(library, payload, then)


@pytest.mark.parametrize("takein", [False, True], ids=["package", "takein"])
def test_a_catalog_rolled_back_during_a_run_takes_the_version(
    takein: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = _world(tmp_path, monkeypatch, RolledBack)
    w.record = _item(w, "takein" if takein else "establish")
    w.steps = {"takein" if takein else "package": "pending"}
    _rolls_back(monkeypatch, w, "version_payload")
    _job(w, takein=takein)
    [sent] = w.posted
    folder = f"{CATALOG}/{w.share.version_dir.relative_to(w.share.lib)}"
    assert sent["versionDir"] == folder
    assert sent["original"]["path"] == f"{folder}/original.mkv"
    assert _writes(w)[-1][2]["status"] == "done"


def test_a_catalog_rolled_back_during_an_extra_takes_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = _world(tmp_path, monkeypatch, RolledBack)
    _rolls_back(monkeypatch, w, "extra_payload")
    scenario = next(s for s in SCENARIOS if s.__name__ == "extra")
    scenario(w, monkeypatch)
    [sent] = w.posted
    assert sent["extraDir"] == f"{CATALOG}/{w.share.item_dir.relative_to(w.share.lib)}" \
        f"/extras/{EXTRA}"
    assert _writes(w)[-1][2]["status"] == "done"


def _handover(w: RolledBack) -> tuple[str, dict]:
    item_dir = str(w.share.item_dir)
    folder = f"{item_dir}/versions/{VERSION}"
    return item_dir, {"layout": "v2", "versionDir": folder,
                      "original": {"path": f"{folder}/original.mkv", "name": "original.mkv"}}


def test_a_hand_over_sent_again_asks_again_how_the_catalog_spells(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = _world(tmp_path, monkeypatch, RolledBack)
    w.record = _item(w, "establish")
    item_dir, payload = _handover(w)
    w.fails = [("/packaging-complete", 503)]
    with pytest.raises(Unrecorded) as held:
        w.client.packaging_complete_v2(ITEM, payload, item_dir=item_dir)
    w.back = True
    assert held.value.again().taken
    relative = w.share.version_dir.relative_to(w.share.lib)
    assert [p["versionDir"] for p in w.posted] == [f"media:/{relative}", f"{CATALOG}/{relative}"]


@pytest.mark.parametrize("status", [500, 503, 403, 400])
@pytest.mark.parametrize("asked", ["/api/settings", f"/items/{ITEM}"],
                         ids=["settings", "record-of-a-rolled-back"])
def test_a_hand_over_waits_while_the_form_cannot_be_had(
    asked: str, status: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = _world(tmp_path, monkeypatch, RolledBack)
    w.record = _item(w, "establish")
    item_dir, payload = _handover(w)
    w.back = asked != "/api/settings"           # only then is the record read
    w.fails = [(asked, status)]
    with pytest.raises(Unrecorded) as held:
        w.client.packaging_complete_v2(ITEM, payload, item_dir=item_dir)
    assert w.posted == [] and not held.value.failure
    assert held.value.again().taken and len(w.posted) == 1


def test_a_hand_over_of_a_title_that_is_gone_posts_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = _world(tmp_path, monkeypatch, RolledBack)
    w.record = _item(w, "establish")
    item_dir, payload = _handover(w)
    w.back = True
    w.fails = [(f"/items/{ITEM}", 404)]
    handed = w.client.packaging_complete_v2(ITEM, payload, item_dir=item_dir)
    assert (handed.taken, handed.status, w.posted) == (False, 404, [])


def test_a_catalog_without_settings_says_no_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = _world(tmp_path, monkeypatch, RolledBack)
    w.record = _item(w, "establish")
    item_dir, payload = _handover(w)
    w.back = True
    w.fails = [("/api/settings", 404)]
    assert w.client.packaging_complete_v2(ITEM, payload, item_dir=item_dir).taken
    assert w.posted[0]["versionDir"] == f"{CATALOG}/{w.share.version_dir.relative_to(w.share.lib)}"


class NoRoom(NamedWorld):
    """Several storages: a read of a title's record asks for the room of its running
    step, which there is none of once the package has taken it."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        super().__init__(tmp_path, monkeypatch)
        self.full = False
        self.records: list[bool] = []       # of each read of a record: whether it was full

    def _answer(self, request: httpx.Request) -> httpx.Response:
        parts = request.url.path.strip("/").split("/")
        if request.method == "GET" and parts[:2] == ["api", "analyze"] and len(parts) == 4:
            self.records.append(self.full)
            if self.full:
                return httpx.Response(503, json={"reason": "no-room"}, headers=HEADER)
        return super()._answer(request)


@pytest.mark.parametrize("how", ["package", "takein", "extra"])
def test_a_package_that_is_made_is_handed_over_without_asking_for_its_record(
    how: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = _world(tmp_path, monkeypatch, NoRoom)
    _rolls_back(monkeypatch, w, "extra_payload" if how == "extra" else "version_payload",
                what="full")
    if how == "extra":
        next(s for s in SCENARIOS if s.__name__ == "extra")(w, monkeypatch)
    else:
        w.record = _item(w, "takein" if how == "takein" else "establish")
        w.steps = {"takein" if how == "takein" else "package": "pending"}
        _job(w, takein=how == "takein")
    assert w.full and w.records == [False]          # read once, at the start
    [sent] = [body for _, url, body in _writes(w) if url.endswith("/packaging-complete")]
    assert sent["extraDir" if how == "extra" else "versionDir"].startswith("media:/movies/")
    assert _writes(w)[-1][2]["status"] == "done"


# ------------------------------------------- an original a run left in staging

class _Killed(BaseException):
    pass


def _dies_before_the_version(monkeypatch: pytest.MonkeyPatch, w: World) -> None:
    """A run of a record with names that dies with the original in its staged folder."""
    real = library.place

    def place(staged: Path, target: Path) -> bool:
        if staged.name == "version":
            raise _Killed
        return real(staged, target)

    monkeypatch.setattr(library, "place", place)
    w.record = _item(w, "establish")
    with pytest.raises(_Killed):
        _job(w)
    monkeypatch.setattr(library, "place", real)


def test_an_original_left_in_staging_comes_back_once_its_volume_has_another_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = _world(tmp_path, monkeypatch, NamedWorld)
    _dies_before_the_version(monkeypatch, w)
    assert not w.share.original.exists()
    original, staging = (p.relative_to(w.share.lib) for p in (w.share.original, w.share.staging))
    new = tmp_path / "srv"
    w.share.lib.rename(new)
    monkeypatch.setenv("MEDIA_VOLUMES", f"media={new}")
    assert library.restore_original(new / staging)
    assert (new / original).is_file()
    assert not (new / staging / library.ORIGINAL_NOTE).exists()


def test_a_note_on_a_volume_that_is_not_mounted_moves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = _world(tmp_path, monkeypatch, NamedWorld)
    _dies_before_the_version(monkeypatch, w)
    note = w.share.staging / library.ORIGINAL_NOTE
    note.write_text(note.read_text().replace('"media:/', '"fast:/'))
    before = _tree(w.share.lib)
    assert not library.restore_original(w.share.staging)
    assert _tree(w.share.lib) == before


def test_a_note_written_again_on_a_storage_of_several_keeps_the_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = _world(tmp_path, monkeypatch, NamedWorld)
    _dies_before_the_version(monkeypatch, w)
    w.share.original.write_bytes(b"another file at the arrival")     # it can't go back
    monkeypatch.setattr(storage, "current",
                        storage.Storage("id", "media", PLATFORM, str(w.share.lib)))
    assert not library.restore_original(w.share.staging)
    note = json.loads((w.share.staging / library.ORIGINAL_NOTE).read_text())
    assert Path(note["to"]).parent.name != "version"              # the folder's other name
    for key in ("from", "to"):
        assert note[f"{key}Name"] == f"media:/{Path(note[key]).relative_to(w.share.lib)}"


# ------------------------------------------- what waits, what fails, what is left

def test_a_take_in_the_catalog_recorded_already_says_that_it_waits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = _world(tmp_path, monkeypatch, Answers)
    w.record = named(_item(w, "add"), str(w.share.lib), "fast")
    w.steps = {"takein": "in_progress"}
    assert _refused(w, takein=True) == ("PUT", f"{STEP}/takein", {
        "status": "pending", "details": "waits_for=not-mounted:fast"})


@pytest.mark.parametrize(("mode", "takein"), [("takein", False), ("establish", True)])
def test_another_jobs_record_that_cannot_be_used_says_nothing(
    mode: str, takein: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = _world(tmp_path, monkeypatch, Answers)
    w.record = named(_item(w, mode), str(w.share.lib), "fast")
    w.steps = {"takein" if takein else "package": "pending"}
    _job(w, takein=takein)
    assert _writes(w) == [] and _ops(w) == []


def test_an_extra_on_a_volume_whose_folder_is_gone_waits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = _world(tmp_path, monkeypatch, Answers)
    monkeypatch.setenv("MEDIA_VOLUMES", f"media={w.share.lib},fast={tmp_path / 'gone'}")
    w.record = {"id": EXTRA, "parentId": ITEM, "kind": "trailer", "title": "Trailer",
                "path": "fast:/x.mov", "state": "transcoded"}
    before = _tree(w.share.lib)
    extras._handle_extra(EXTRA, {"extraId": EXTRA}, w.client)
    assert _tree(w.share.lib) == before and _ops(w) == []
    [(_, _, body)] = _writes(w)
    assert body == {"status": "pending", "details": "waits_for=storage-away"}


def test_an_extras_record_has_its_storage_where_this_service_has_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = _world(tmp_path, monkeypatch, World)
    lib = str(w.share.lib)
    item = str(w.share.item_dir)
    body = named({
        "id": EXTRA, "parentId": ITEM, "path": str(w.share.original), "state": "transcoded",
        "library": {
            "contract": 1, "itemDir": item, "inboxDir": str(w.share.inbox),
            "stagingDir": str(w.share.work / "staging" / f"extra-{EXTRA}"),
            "extraDir": f"{item}/extras/{EXTRA}", "recorded": False,
            "record": {"kind": "trailer"},
            "original": {"name": w.share.original.name},
            "storage": {"id": "i", "name": "media", "platform": PLATFORM, "root": lib},
        },
    }, lib)
    assert body["library"]["storage"]["root"] == "media:/"
    reading = mounts.read(body, HEADER, EXTRA_PLACES, EXTRA_OPENED)
    extra = ClaimedExtra.from_json(EXTRA, body, reading)
    assert extra.library_error is None and extra.storage.root == lib


def test_a_finished_packages_leftovers_stay_while_a_name_of_the_record_is_away(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = _world(tmp_path, monkeypatch, NamedWorld)
    finish = library.finish
    monkeypatch.setattr(library, "finish", lambda *args, **kwargs: None)
    w.record = _item(w, "establish")
    add = _item(w, "add")          # made while the original is at its arrival
    _job(w)                                       # the run dies before it clears up
    monkeypatch.setattr(library, "finish", finish)
    add["path"] = str(w.share.version_dir / "original.mkv")
    add["library"]["build"]["versionId"] = NEXT_VERSION
    for key, under in (("stagingDir", w.share.work / "staging"),
                       ("versionDir", w.share.item_dir / "versions")):
        add["library"]["build"][key] = str(under / NEXT_VERSION)
    add["library"]["current"] = {"versionId": VERSION, "dir": str(w.share.version_dir)}
    add["library"]["source"]["sizeBytes"] = (w.share.version_dir / "original.mkv").stat().st_size
    add["subtitleFiles"][0]["path"] = str(tmp_path / "gone" / "x.srt")
    w.record, w.steps = add, {"package": "done"}
    monkeypatch.setenv("MEDIA_VOLUMES", f"media={w.share.lib},fast={tmp_path / 'gone'}")
    answer = w._answer

    def away(request: httpx.Request) -> httpx.Response:
        got = answer(request)
        return httpx.Response(got.status_code, content=got.content.replace(
            f"{tmp_path / 'gone'}/".encode(), b"fast:/"), headers=dict(got.headers))

    w.client._http = httpx.Client(transport=httpx.MockTransport(away))
    assert w.share.staging.is_dir()
    _job(w)
    assert w.share.staging.is_dir()
    (tmp_path / "gone").mkdir()                   # the storage is back
    _job(w)
    assert not w.share.staging.exists()
