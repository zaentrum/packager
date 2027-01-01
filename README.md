# packager

Per-item CMAF packager for the zaentrum platform — the **terminal stage**
of the catalog pipeline. A small Python worker that consumes the Kafka
topic `stube.catalog.item.transcoded`, runs `ffmpeg` + `shaka-packager`,
and emits a streaming-friendly CMAF/HLS tree (plus trickplay sprites and
subtitle sidecars) under the per-item output directory. A second
consumer packages the extras of a title (trailers and other bonus
material) into folders of their own; see [Extras](#extras).

## Status

**Kafka event consumer.**

The packager consumes `stube.catalog.item.transcoded` (consumer group
`packager-workers`), resolves the item's full detail over the katalog
HTTP API, packages it, writes the `package` step + manifest back over
HTTP, and produces **no** downstream event. The manifest it sends the
catalog carries a `source` block (`codec`, `width`, `height`,
`durationMs`, `bitRate`), which the catalog keeps as the title's source
asset: the transcoder's renditions.json `source`, completed by a probe of
the original for what it doesn't say (all of it when there is no
handoff). `manifest.json` on disk keeps no source block. Offsets are committed
manually only after an item is fully processed and the catalog has what
became of it ([When the catalog is away](#when-the-catalog-is-away)), so a
crash mid-work reprocesses (idempotent via the katalog `(item_id, step)`
unique index + the finished-step guard).

Packaging runs on the Kafka poll thread, one item at a time, as in the
analyzer, and the consumer's `max.poll.interval.ms` is 24 h (librdkafka's
maximum). A long film with many tracks packages for far longer than the
5-minute default, and a worker that polls too late loses its partition:
the broker would hand the item, not committed yet, to the other replica,
which would package it again into the same directory. It is the
catalog's reaper, not Kafka, that decides when a silent run is dead. A
rebalance (a replica joining or leaving) waits until every busy replica
has finished its item.

The package step is finished when it is `done`, `not_applicable` or
`skipped`; an event for a finished item packages nothing. The catalog
retries a failed or silent package by sending its `transcoded` event
again, marked `"status": "retry"`. A retry whose step has finished since
— a long run the catalog's reaper took for dead that reported done after
all — is acked with one log line (`packager.retry.already_finished`) and
nothing else; any other retry packages as usual.

### When the catalog is away

A run ends in this order, each only once the one before it is there: the
package in its place, the catalog has recorded it
(`packaging-complete`), the step, the handoff deleted, the message
committed. This holds for items and extras, on both layouts, and for a
takein, which has no handoff. A packager that stops or dies between two of
them goes on at its next start, and the package is recorded once: a v2
version the catalog has already is neither built nor handed over again, and
a package-store run makes the same package from the same handoff again, over
the one row the catalog keeps for it.

What the catalog has not taken is sent until it is. The message stays
uncommitted, the consumer goes back to it and waits 30 seconds between two
tries, polling in between, so it stays in its group. Nothing is packaged
again for it, and nothing is deleted.

| The catalog answers | A read (the record, the steps, the settings) | A result (`packaging-complete`, `done`, `failed`) |
| --- | --- | --- |
| no answer, no token, 401, 403, 408, 429, 502, 503, 504 | asked again, without end | sent again, without end |
| 500 | asked again for five minutes in all, then the step fails | the same; for a `failed`, see below |
| an answer that can't be read | as a 500 | taken, with a 2xx |
| 404 | the record: the title is gone, the event is acked; the steps: the step fails; the settings: the defaults are used, and a log line says so (`settings.none`) | `packaging-complete`: the title is gone, nothing is written; a step: logged. The event is acked |
| 409 (a stale version), 422 (a broken chain), another 4xx | the step fails | `packaging-complete`: the step fails with the catalog's words; a step: logged. The event is acked |

A record with `subtitleFilesWithheld: true` names no subtitle files because
their storage is away: the catalog hands one out so to a worker that reads
none, and takes the packager for one where the title's steps do not say it is
its turn, as for a title with no step at all. Wherever the packager would run
the job, nothing is packaged or taken in from such a record, and no step is
written or failed. The event waits as for a record that can't be read,
`packager.catalog.unavailable` with `subtitle files withheld`: record and
steps are read again every 30 seconds, without end. The wait ends once the
record comes without that mark (the storage is back), or once the steps say
the event is no longer due (its step finished, or the transcode reset). A
file the catalog may not read is never marked: the record is then a 500, as in
the table above.

The step that fails is the job's own, `package` or `takein`, and never one
that is finished already. No end but a recorded `done` deletes a handoff,
so a retry finds it. `in_progress` is a sign of life, not a result: it is
sent when a run begins, once more before a run puts what it built in place,
and while the packager can't work ([below](#when-the-packager-cant-work)).

Its one answer that counts is for a title removed meanwhile: a 404 in the
catalog's own words that names it, `no such item: <id>`, or for an extra
`no such extra: <id>`. A title's run that meets it as it begins ends there,
with nothing written (an extra's run does not look at that first answer).
Every run asks once more right before it puts what it built in place: before
the swap into the package store; on library v2 before the first thing goes
into the record (for an `add`, the package), and for an extra before its
rename.

| The answer then | The run |
| --- | --- |
| 2xx | puts it in place |
| 404 `no such item: <id>`, `no such extra: <id>` | removes what it built; the event is acked, `packager.item.gone` or `packager.extra.gone` in the log |
| no answer, no token, 401, 403, 408, 429, 5xx, a 404 in other words | keeps what it built, waits and asks again every 30 seconds, without end (`packager.catalog.unavailable`) |
| 500, or an answer that can't be decoded | the same for five minutes in all, then puts it in place; the handover meets the same, as above |
| another 4xx | puts it in place: the handover and the step decide |

A run whose title is gone removes its staging folder, and in the package store
the title's folder where this run made it and it holds nothing. The original,
the handoff and whatever was in place before stay: removing them is the
catalog's. A packager stopped while it waits puts nothing in place, and the
event is taken up again.

A `failed` that meets a 500 for five minutes is followed by an
`in_progress` whose details say that the failure was not recorded. Once the
catalog has taken that, the event is acked: its reaper takes a step that
runs and says nothing more for dead (after two hours), and retries it. With
the catalog's sweep off nothing is retried by itself; an admin can retry the
step after the same two hours. What went wrong is in
the log, with the event's partition and offset
(`packager.catalog.failure_unrecorded`). While the catalog takes neither,
both are sent again, without end: the step of a first event that never ran is
not retried, and acked then, its title would wait for a run nobody starts.

A `packaging-complete` has ten minutes to be answered, every other call 30
seconds: the catalog looks at every file of a package-store package first.

Nothing else waits. What the packager itself can't send (a value JSON has no
form for) fails the step at once, and the next event goes on; a failure that
can't be sent either is one log line, `packager.failure_unsendable`.

### Why a run ended

A report that ends a `package` or `takein` step, or an extra's, says why in
`reasonCode`, beside `status`, `error` and `details`. The `in_progress` report
names none. The text is for people; the code is one of these:

| `status` | `reasonCode` | When |
| --- | --- | --- |
| `done` | `complete` | packaged, or taken in |
| `failed` | `file-missing` | a file the run needs is not there, at its start or during it |
| `failed` | `file-unreadable` | it is there and can't be read, or is cut off |
| `failed` | `disc-image` | the file that can't be read is a disc image (`.iso`, `.img`) |
| `failed` | `encode-failed` | a tool ended with a fault or made no progress |
| `failed` | `not-whole` | what was made does not hold what the source holds: its length, its sound, its renditions |
| `failed` | `timed-out` | a tool, or a read, ran over its time |
| `failed` | `other` | anything else |

What waits (no room, a storage that is away, a catalog that does not answer)
ends nothing and names no code until it is given up.

### When the packager can't work

What keeps every title from being packaged fails none of them. After a run
that failed, or whose files are not there, the packager writes a small file
where runs build (the temporary folder and the package store, or the v2
work tree's staging folder). Where that fails, the share is gone, read-only
or full: the event waits, uncommitted, with `packager.not_ready` in the log
every 30 seconds, and the work starts again once the folder takes a file. The
empty mount point of a share that is gone is not taken for the share where
the package store lies below it. Where the package store is the mount point
itself, it is: the packager can't tell it from a new one. Only where runs
build is looked at: with the originals' share alone gone, a title fails with
`source file missing`.

A new volume that holds something, the originals, say, needs nothing made by
hand. The first run with a title to write makes the package store's folder:
the transcoder's, with its handoff, or the packager's own, for a title the
transcoder had nothing to encode for.

The packager makes that folder, and a library's work tree, only where the
folder above it is there and holds something. An empty folder, or none, is
what the mount point of a share that is gone looks like: nothing is made in
it, the run ends as one whose disk went away, the event waits, and
`packager.not_ready` says `folder missing: /var/lib/katalog/packages (check
the mount: /var/lib/katalog is empty or not there)`. Below the store or the
work tree a run makes folders one level at a time, so one that goes away
during a run is not made again.

On library v2, what a finished version, extra or source record goes into
(`movies/<aa>/<itemId>/…`), and the folder an original goes back to, are made
only while what is to be renamed there is still beside them, each level in
the folder opened before it, never by its path. So a share that goes just
then gets nothing in its empty mount point. That is how a new, empty library
is told from a missing share: a library root that holds the arrivals gets
the work tree, and everything else is made beside what a run staged there; a
root that holds nothing gets nothing.

Check the mount first, and bring back a share that is gone. Only a volume
that is mounted, is the right one and holds nothing at all needs a hand: put
the store's folder on it once, writable for the workers' user:

```sh
mkdir -m 775 /var/lib/katalog/packages
```

`k8s/deployment.yaml` here mounts a volume at that folder itself. The platform
chart mounts the volume above it, at `/var/lib/katalog`; its job that loads the
demo content (`jobs.seed`, off by default) makes the folder too.

A share that was gone only for a moment fails no title either. Where the
folder takes a file again, the packager looks at what the run failed by: a
folder that could not be made, a handle the share no longer knows, or a path
that was not there and is now, or that lies below where runs build. A file or
handoff found missing is looked for once more. In each case the event waits
and the run starts again, three times at most; the next such run fails the
step with its error. A path that is still not there, anywhere else, fails it
at once, and so does a run whose error names no path, such as one of ffmpeg or
shaka-packager. A handoff that was seen and is then not found is waited for in
the same way: neither the original nor another file is packaged in its place.

No run records a failure on a step that is finished, or on an extra that is
`ready`: two runs of one title share its staging folder, and the slower one
fails on what the faster one took away. Where the catalog can't say how the
step stands, the event waits, and only that is asked again: the run is not
made again.

An event whose run met a full disk waits too, while less than 10 GiB are free
after its own files went, or less than a twentieth of the disk where that is
less. With more free, the title was too big for the disk, and its step fails;
so does the step of one that fills the disk a second time. A program missing
from the image is waited for in the same way. No memory may be one title's
doing: it is tried again for five minutes, then the step fails. An address in
`KATALOG_API_URL` or `OIDC_TOKEN_URL` that no call can use stops the packager
at its start.

While its event waits, a step is reported `in_progress` every ten minutes,
also one whose run has not begun. The catalog takes a step that runs and is
silent for two hours for dead, and a retry it sent that no worker starts in
that time, and sends the event again, maybe to a second worker. A report that
can't be made is made again after the next 30 seconds. The wait ends, with
`packager.wait_over` in the log, the event acked, and neither a build nor a
`failed`, once the catalog says that the step is no longer this run's (it
failed, finished, was reset or is gone), or has taken no report for an hour:
it retries a step that runs and says nothing more. A step the catalog has not
taken as running is not given up: that of a first event is retried only once
it runs. A look at what an event waits for that itself fails tells nothing: the
event waits on, under the same rules, with `packager.look_failed` in the log
once.

Each wait is one log event with the title's id and the reason:
`packager.catalog.unavailable` (a read) or `packager.catalog.unrecorded` (a
result), then `packager.catalog.given_up` once the five minutes are over.
An extra's are `packager.extra.catalog.…`.

A handoff is deleted only when it is known to be the one that was packaged;
one that can't be told stays, with a log line (`packager.inbox.kept`). Where the
item was encoded again in the meantime, its inbox holds another one, or
none yet: that stays, and so does the step, for the new run
(`packager.item.overtaken`). A handoff that was read and can't be found or
read, with the folder the inboxes lie in gone too, or not to be looked at, says
nothing of an encode: the share is away. The event waits, uncommitted, with
`packager.not_ready` in the log, the step is reported `in_progress` meanwhile,
and it is recorded once the folder is back.

### When a handoff is deleted

The packager deletes a handoff in one function (`library.drop_handoff`), which
four ways reach:

| Way | Layout |
| --- | --- |
| the end of a run, once the catalog has the package and the step (title, extra) | package store |
| the same | library v2 |
| the end of a run a restart cut short after the catalog had recorded its version, before the step | library v2 |
| a redelivered event of a `done` step, for what a run that died did not delete | library v2 |

Each asks the same first, and where the answer is no, or can't be told, the
handoff stays (`packager.inbox.kept`):

1. the run knows which handoff it read;
2. the inbox still holds that one;
3. the package holds every rendition the handoff lists.

For the third, a rendition is lacking when its file is not there, or can't be
read or remuxed. The title is packaged without it and plays, and the step's
details name it (`missing=v1`). One of a codec the layout does not take is left
out by rule and lacks nothing; a missing top rendition fails the step.

Only what is broken in itself is left out: a lower rendition, a subtitle, the
scrub pictures or a font. Nor is a lift of a stereo rendition's loudness
that the machine fails passed over ("Loudness"). Where the tool had no room or could not write (it says
so, or the folder it wrote to takes no file after the run), or was killed from
outside (by a signal such as `SIGKILL` or `SIGTERM`; a crash such as `SIGSEGV`
counts as the file's), the step fails. The catalog tries a failed step again, 3
attempts in a row by default (`KATALOG_RETRY_MAX_ATTEMPTS`), after which it
stays failed until someone retries it. With the folder where runs build still
short of room, the event waits instead, and so it does where there is no memory
or no process to be had ("When the packager can't work"). A subtitle track's or
a font run that the packager ends for running over its time still costs that
alone. The same holds for what a run reads before it decides: an HEVC stream's
decoder configuration, the head a copy is read through ("HEVC parameter sets":
building its record, writing it, proving it, the copy and its check), and, for
the source record, its probe of the original and an attachment's first bytes.
An original that can't be read while its head is written is waited for where
the storage fails, and fails the step where it may not be read.

On library v2 the run's sentinel keeps what its package
lacks, so that a later run asks the same; a sentinel of an older packager does
not say, and its handoff stays.

To clear by hand one kept with `why` `the package lacks renditions it lists`
or `nothing says the package holds every rendition it lists`, wait until the
package step is `done` and no transcode or package of it is waiting or
running, then remove the whole folder the log line names (`dir`), whose
renditions only a new transcode makes again; one kept for another reason may
be a newer encode's, so leave it.

A takein, and a run that reports a version of an earlier encode, delete no
handoff. The transcoder empties an inbox before it writes to it.

## Titles on several storages

With several storages a worker record names its title's as `library.storage`
(`id`, `name`, `platform`, `root`). With one it names none, and nothing of this
section applies. The first storage holds the package store; each further one is
mounted at its `root`, under `/var/lib/katalog-volumes/<name>`.

Each storage bears a mark at its top, `.storage.json`. A storage that is
missing, empty, bears another mark or does not answer within 10 seconds is
away, never a storage that lost its files.

| Met | Result |
| --- | --- |
| a record's read answered `503` with `reason` `storage-away` or `no-room` | nothing reported, the message done with: the catalog sends it again |
| the storage away before a run | step `pending`, `waits_for=storage-away`; the next title |
| the storage away under a run | waited for up to 2 minutes, then the run and its tools killed; step as above |
| a killed run that has not ended | no title of its storage begun until it has |
| a write without room, and the storage's own figures show less than 10 GiB or a twentieth free | what the run wrote taken away; step `pending`, `waits_for=no-room` |
| a write without room, and the figures show room (a quota, a full temporary folder) | the step fails, as with one storage |
| something not to be read, and the storage was away at a moment of the run, or gives it now | nothing left out: the run is tried again, 3 times at most |
| the step done before the storage went | stays `done` |

A run for such a title is a process of its own, and the storage's mark is read
every 5 seconds meanwhile: the mark decides, not the run's pace. Under a run
an answer counts however late it comes, and the 2 minutes from the last right
one: a slow storage is not away. The mark is
read again right before anything is deleted. A package is put in place after
its files are on the disk, its original renamed in once they are, and stays on
its title's storage.

A rename a killed run had sent may be carried out at any later moment. The
next run and the clean-up allow for it:

- What a dead run built gets another name first (`version.ended`,
  `source.ended`, `extra.ended`, in its staging folder). A late rename of it
  into the record then finds nothing.
- `version/` is removed by the names a run writes there and those a NAS or a
  desktop gives its own (`@eaDir`, `.DS_Store`), never by what else a listing
  finds. An original that comes meanwhile stops that, and goes back to its
  arrival. That holds with one storage too.
- An add whose package is on the disk in staging (`"flushed": true` in the
  run's sentinel) is completed, not built again, and an add that fails moves
  nothing back: the next run completes it. One whose files did not reach the
  disk is built again.
- A copy put into a source record stays there when the run fails: the next run
  takes it over. On a storage without hard links it is renamed there, never
  written there.
- A rename answered with "no such file" is done where its target is there and
  its source is not. That holds with one storage too.

**A rollback** to a packager that knows no `version.ended` costs no original.
The run's note (`.original`) names the original's place there before the folder
gets that name. The older packager takes such a note for one it can't read: it
removes nothing, fails the title's step and names the staging folder. Such a
title is packaged again once this packager is back, which looks for the original
in both folders, with one storage too. To go on with the older one, move the
original by hand from `version/` or `version.ended/` to the note's `from`, then
remove the staging folder.

The start-up
clean-up goes through each connected storage by itself, its mark read first,
and touches none while the first storage does not answer.

## File names

Every request to the catalog carries `Zaentrum-File-Names: 1`. An answer with
the same header names each file by volume and path, `<volume>:/<path>`; one
without it holds full paths, used as they are. Each answer's header decides.

`MEDIA_VOLUMES` is where this packager has the volumes mounted:
`media=/var/lib/katalog,fast=/var/lib/katalog-volumes/fast`. Without it,
`media` is `/var/lib/katalog` and every other volume is
`/var/lib/katalog-volumes/<name>`. A table that is refused stops the start.
`PACKAGES_ROOT` and the work root default to their folders on `media`.

- Every place in a record becomes a path of this packager where the record is
  read. The start-up clean-up looks at this table's own places.
- Reports and log lines carry names where the record had names. Before each
  hand-over of a version or an extra, `GET /api/settings` says whether the
  catalog still takes names; only where its answer has no header (a catalog
  rolled back during the run) is the title's record read again, for the full
  paths. While neither can be had the message waits.
- A volume this packager has not got: the step is `pending` with
  `waits_for=not-mounted:<name>`, no attempt is counted. A volume whose folder
  is away: `waits_for=storage-away`. A name that is no file's, or one that
  leads out of the volumes: the step fails with the reason. Nothing is deleted
  in any of these.

The rule is [zaentrum/schemas](https://github.com/zaentrum/schemas)'s
`files/v1`; `names.py` is a copy of its reference implementation.

## Inputs

The transcoder's handoff in `{PACKAGES_ROOT}/_inbox/{itemId}/` (schema:
the transcoder README, "Rendition contract"):

- `renditions.json` — N video rungs, largest first. v0 carries every
  audio and subtitle track (`prepared.mkv`, or the original source when
  v0 is a stream copy); v1… are video only. Segments are cut every
  `segmentSeconds` from the file, the interval the rungs' keyframes were
  forced at. The inbox files share one timeline; they are remuxed with
  `-copyts` and the original is shifted onto it by `timestampOffset`, so
  every rung, the audio and the subtitles carry identical timestamps for
  identical frames.
- only `prepared.mkv` (an older transcoder) — one rung, as before.
- nothing — the original source, one rung, as before; but never while the
  item's `transcode` step says `done`. Its handoff is gone then, the
  original would replace the renditions encoded for the title, and the
  step fails.

The handoff is deleted once the catalog has recorded the package and the
step, where the package lacks none of its renditions
([When a handoff is deleted](#when-a-handoff-is-deleted)).

**Sound the transcoder left out.** A sound track that ended before the start
of a cut file is not in the transcoder's encode, and `renditions.json` names it
in `soundLeftOut`, by ffprobe's stream index in the original. Those tracks are
passed over wherever v0's tracks are matched to the original's, so each kept
track has its own language (a `trackLanguages` override counts the original's
tracks, the left-out ones among them), title, marks, channels and
`sourceStreamIndex`. A `manifest.json` gives each audio rendition its `ordinal`
among the original's sound tracks beside `idx`, its place in v0. A library
`package.json` lists the left-out streams in `fidelity.droppedSourceStreams`,
with the loss `audio-dropped`; no rendition names them, which is what the
deletion gate keeps an original for.

A package without sound is made only where the handoff names every sound track
of the original. The step fails, with `re-encode it`, where `soundLeftOut` is
not a list of whole numbers or names a stream that is no sound track of the
original, and where v0's sound tracks are not as many as the others or differ
from them in codec, taken in their order. It fails too where a track of v0 has
another channel count than the one it stands for, and that count is one a named
track of its codec has. A count that differs alone does not fail it: ffprobe
tells a cut file's count of the start it hides, whose sound may have another
layout than what v0 carries. Tracks alike in codec and channel count are not
told apart.

**Made from the title's file.** `renditions.json` names the file the
transcoder read by its size and quick hash (`source.sizeBytes`,
`source.qh1`: sha256 of the first 64 KiB, the last 64 KiB and the size as a
big-endian uint64). The packager compares them with the file the title has
now, on both layouts, for items and extras. A handoff made from another
file fails the `package` step before anything runs (`transcoder handoff:
made from another file than … : re-encode it`; for an extra `… : package the
extra again (packageExtra)`), and the event is acked. They are compared once
more when the package is built, so a file written over meanwhile does not
end `done`. A handoff that names neither (an older transcoder, `prepared.mkv`
alone) is packaged as before. The catalog does not get the two keys.

What clears such a handoff: an item's `re-encode` action resets `transcode`
and `package`, and the transcoder empties the inbox it writes to, then writes
a new handoff, or none for a file that needs no encode (the file is then
packaged as it is). `retry` of `transcode` does nothing once it is `done`,
and the catalog's retries of `package` meet the same handoff. A failed extra
is encoded again by its own retries, and by `packageExtra`.

On the v2 layout nothing clears a handoff left in `_inbox/` from before the
switch. Made from another file, it is passed over, as if there were none (an
item whose `transcode` is `done` still fails, with `re-encode it`). An extra
is then packaged from its own file only where that file needs no encode: HEVC
within the transcoder's default caps for a movie (8 Mbit/s of video, 14 for a
4K picture, 15 GiB).

Without a contract, a package's 0 is the first video frame of v0: every
ffmpeg pass that writes a track or a script (the remux, the subtitle
sidecars, the styled scripts) is moved by the distance from where ffmpeg
starts that pass — the file's start, or in an MPEG-TS, MPEG-PS, FLV or Ogg
file the earliest of the streams the pass reads — to that frame. ffmpeg
7.1 reads a Matroska audio track with a codec delay (an AAC track ffmpeg
muxed: 21 ms) as starting that long before the first frame, 9.0 from it,
so the package is the same on both. A track that starts before the first
frame (its priming) is before 0 and the MP4's edit list trims it. A
subtitle event before it is taken out of its sidecar and script where it
is over by then, and starts at 0 where it is not. The VobSub pair
(mkvextract writes the source's own clock) and the subtitle files next to
the source (counted from its start, as a player counts them) are moved by
as much as the source's own tracks, under the same rule.

Each video rendition in the manifest (and in a library v2 `package.json`)
records what made its stream as `encoder`: `"copy"` for the original's
own stream, played as it is (a rung with `"file": null`, or no handoff at
all), the contract's encoder for an encode (`"h264_nvenc"`), `"transcoder"`
for an older transcoder's `prepared.mkv`. A rung whose contract names no
encoder is a copy only when it has no file of its own or its `mode` is
`"copy"`; any other leaves `encoder` out. chino-stream names only a
`"copy"` rung "Original".

The item record may carry `trackLanguages`, the catalog's language for
tracks whose tag is missing or wrong: `[{"kind": "audio" | "subtitle",
"ordinal": 0, "language": "eng"}]`, `ordinal` counting the source's
tracks of that kind in ffprobe order, `language` an ISO 639-2 code (B or
T form; `zxx` no dialogue, `und` unknown). A track's language is its
override, else its tag, else `und`, everywhere: the remux, the manifest,
the playlists, the whitelist and the DEFAULT pick. When v0 is the
transcoder's encode, which leaves out the subtitle tracks Matroska can't
stream-copy, an ordinal finds its track through a probe of the source.
Malformed entries, and ordinals no packaged track has, are ignored and
logged.

It may also carry `subtitleFiles`, the subtitle files next to the
source: `[{"path": "/abs/Movie.en.srt", "language": "eng", "label":
"English", "forced": false}]`. A file is taken when its path is
absolute, in the source's folder or below it, and ends in `.srt`,
`.vtt`, `.ass` or `.ssa`; its language is `und` unless it is a code as
above. Other entries are ignored and logged.

A run looks at each of these files once, before it builds anything, and
makes the package, and on library v2 the source record's copy, from the
bytes it read then. No package is made without a file unsaid:

- **It can't be read** (a stale handle, an I/O error, a timeout, a host
  that is down): the event waits ("When the packager can't work"), and
  `packager.not_ready` names the file. One that reads in the wait and not
  in the run fails the step the fourth time. While the original can be read,
  such a file is waited for 10 minutes (20 looks); then the step fails and
  names it, and the next title goes on. With the original unreadable too it
  is the storage, and the wait has no end.
- **The packager may not read it** (`EACCES`, `EPERM`): it is looked at a
  second time, 30 s later, then the step fails with `a subtitle file can't
  be read: <why>: <path>`. No wait mends a setting, and the next title goes
  on. So for an error no wait mends: `EINVAL`, `EILSEQ`, `EOVERFLOW`,
  `EFBIG`, `EBADMSG`, `ENOSYS`, `ENOTSUP`.
- **It is not there:** it is looked for a second time, then the title is
  packaged without it, and the `done` step's details end with
  `subs_missing=<name>,<name>`. Not so for an add on library v2, whose files
  are the source record's own copies: with one gone the record is not whole,
  and the step fails and names it.
- **It is there and is no subtitle** (ffmpeg can't convert it, tried twice,
  or it is too large to be one): it is left out, logged, and the `done`
  step's details name it (`subs_left_out=`). So is a file the record names
  outside those folders.

**What a package lacks of its original** is never left unsaid. A tool that
fails is not "there is none":

- A storage that fails it — the tool's words say so, or the packager's own
  look at the file does — is waited for, as for a subtitle file above, and so
  is no memory. No room to write, or no right to, fails the step.
- A tool may end with exit 0 and say on stderr that a read of its own failed
  (`Read error`, `Input/output error`, `incomplete attachment`, …). So every
  run of a tool that reads a media file is judged by the whole of what it
  says, however it ends, and nothing of such a run is kept: the event waits.
  One that reads in the wait and says the same in the run fails the step the
  fourth time. Two looks are not judged: at the first bytes of the
  attachments, for the source record, and the probes of the tools' versions.
  The `done` message's `source` block leaves out what such a probe can't
  give, rather than wait.
- A tool that fails for the file's sake is run a second time — VobSub tracks
  (mkvextract's, all in one run) and DVB tracks (which ffmpeg can't write)
  are tried once. Where it fails again, HDR10 data fails the step (`the
  original's HDR10 metadata can't be read: …`), and so does a probe of the
  original for its tracks' languages (`the original's tracks can't be
  read: …`); fonts and subtitles are left out and named.
- A look at the first frames that gets none (a stream cut in the middle of a
  group of pictures) reads further into the file; one that gets none there
  either has failed, and is never taken for "there is no HDR10 data".

**A package shorter than its source is not done**, whatever the tools said.
Each rendition's playlist is held against what its source says the stream
lasts (its duration, else its `DURATION` tag, else the file's), less what
lies before the package's first picture. One that is shorter is compared
with the source's packets, which reads the source once more. They are
counted as below, for what a rendition was made from: what an edit list
hides is not missed, and a last picture's own length is not either. The step
fails (`the package is shorter than its source`)

- where the file ends before the length it gives, counted from 0, or from a
  packet before it that is shown (a Matroska copy of an edit-listed MP4
  holds what the list hid, and its length counts it);
- or where the rendition ends before the stream's packets do, or is shorter
  than they are apart.

**Each stream is held by itself**, since a held picture is stored early: a
file cut at its end then keeps that picture, looks whole, and only its sound is
missing. So in the same listing the step also fails

- where a stream's packets end before the end the file states for that stream:
  a Matroska `DURATION` tag (`DURATION-eng` and the like only where there is no
  other, and never past the file's own length), or the stream's start and
  duration in an MP4 or AVI. An MPEG stream states nothing, and an ASF's
  lengths are the file's;
- or where a stream states nothing, ends before the file does, and the reader
  says the file is damaged (`File ended prematurely`, `partial file`, bytes
  that are no Matroska element).

A Matroska file that says how long its Segment is, holds all of that and is
read without complaint is believed over its tags: a tool that cuts a film may
copy the `DURATION` tags of the whole one along. So a Matroska tag counts only
where the Segment has no size or the reader says the file is damaged.

A track that is shorter on purpose says so in its file, or says nothing and ends
where its packets do in a whole file. The message names the stream:
`… a0 holds 34.7 s of 40.0 s (the original's sound stream 1 (English) states
40.0 s and ends at 34.7 s): check or replace the original, then package it
again`.

**Nor is a file that ends before its container says it does**, whatever its
streams seem to hold: an MP4 whose media data (`mdat`, `moof`), a Matroska file
whose Segment, or an AVI whose movie list (`movi`, each of them in an OpenDML
file) runs past the end of the file. That is asked of the original and of every
file the package is made of, by reading a few heads, and it fails the step with
`the source is cut off: …`. A Matroska Segment or an AVI list whose size was
never written (its writer could not go back) says nothing of it.

"Shorter" is by more than 1 s, or more than 0.02 % of a film longer than
83 minutes; healthy files fall short by 0.1 s at most. The failed step says
what to do: `re-encode it` (`package the extra again (packageExtra)`) for a
file the transcoder made, `check or replace the original, then package it
again` for the original. A storage that fails is waited for instead, and a
listing that runs over an hour is tried as the decode below is.

**Nor one shorter than what it was made from.** A file the transcoder hands
over short says the shorter length itself, so what it made is also held
against its source, once the package is built, for items, adds, further
versions and extras alike:

| Rendition | Held against |
|---|---|
| v0 in a file of its own, and its sound, stereo and 5.1 | the original: picture with picture, each sound track with its own |
| a lower rung | v0, by where their packets end, whatever the original holds |

The original's length is the one the stream says itself, else
`renditions.json`'s `source.durationMs`, else the file's by a probe. That
length may be the sound's, a subtitle's or wrong, so a rendition that is
shorter by more than the measure above is then held against where the
original's packets end: the start of the stream's last one, a packet marked to
be discarded (what an edit list cuts off) or corrupt not counted. A hole before
it counts, as a rendition keeps it. The original is read once more for that,
and always for an MPEG stream (`.ts`, `.mpg`, `.vob`), which gives no length of
its own. A rendition ends where its playlist says, or with its latest packet
where that is later (one that starts late adds up to less than where it
ends). A stream of the original that stops before the end it states fails here
too, with `check or replace the original`: another encode would give the same.
An MP4 original whose file goes on after v0 ends is listed even where v0 is as
long as the MP4 says its pictures are, as it says less than they are shown where
one is held for long. And all qualities of a title end together: a v0 in a file
of its own that ends before a lower rung is held against the original like a
short lower rung.

An MPEG stream is counted in parts, in the order of the file. Where its clock
starts over (a time to decode at falls back by more than 1 s, as where
recordings are joined to one file) a new part begins and its length is added:
all of each part is encoded. A gap of more than 10 s counts for nothing, as
ffmpeg closes it.

Where the clock was moved on before a picture was coded, the last picture
decoded in the old clock has the new one's time to be shown at, and by that
time the old part would be as long as the jump. Against what a transcoder made
of the file it isn't taken for that long, where a sound's clock jumps on by as
much (to 1 s) at the same place (to 2 s): the clock moved for both. With no
such sound the jump may be a hole in the picture, and counts. That goes for a
stream copy as well: one that closes the jump still shows that one picture as
late as the file does, and held to that time a whole copy would be taken to
lack the jump. A recording packaged as it is shows the picture there, and is
held to it.

A rendition that ends before that is not refused yet: the original is decoded
from where it ends, until one picture, or some sound, comes out (a recording
from its start, as the transcoder reads it).

| The decode | Then |
|---|---|
| gives something | the step fails |
| gives nothing: the file ends there | the package is done and says so (below) |
| fails on the file | the step fails, saying that the original can't be read there |
| fails by the storage | waited for and tried again |
| runs over an hour (as the listing may) | tried in two more runs, then the title fails: check the original and its storage, then package it again |

Where the packets can't be listed (a damaged file), the decode alone tells.

**A telecined film with a gap in its picture** is refused as well: the
transcoder's inverse telecine closes the gap, so the picture it hands over ends
early and parts from the sound. Another encode gives the same, and such a film
stays failed until the transcoder is mended.

The failed step names the rendition, its height or its sound's language, and
both lengths:
`the package is shorter than its source: v0 (1080p) holds 1800.0 s of 5400.0 s:
re-encode it` (for an extra `…: package the extra again (packageExtra)`). The
packager can't ask for a new transcode, so the item's `re-encode` action, or
the extra's `packageExtra`, is what gets one; the handoff stays until then, and
the catalog's retries of `package` meet the same one. A v0 without any sound,
of an original that has some, fails the step too, unless `renditions.json`
names every sound track of the original as left out
(**Sound the transcoder left out**, under [Inputs](#inputs)).

**A package that is done without the end.** Where the original's packets go on
and nothing decodes from them, another encode would give the same, so the
package is made of what there is. The log says
`packager.lengths.unreadable_end`, the step's details `end_missing=`, and a
library's `package.json` lists it in `fidelity.losses` (`lossless` false). The
catalog's deletion gate does not read that list: keep such an original.

Where nothing can tell, the package is done and the log says why
(`packager.lengths.unchecked`): the original is not there or can't be probed,
or v0 has another number of sound tracks. A lower rung shorter than v0 fails
all the same. Not found by this:

- an original that lost its end where neither its container nor a stream of it
  says more than is there: an MPEG stream (`.ts`, `.mpg`, `.vob`) cut at any
  byte, an MP4 written in fragments, cut where one of them ends, whose head
  states no whole length, a Matroska file without a Segment size or lengths, a
  file that was written again from a damaged one, so that its heads say what it
  holds (a Matroska file even where the `DURATION` tags of the whole one came
  along, as they do in a healthy cut), an AVI cut where one of its `RIFF` lists
  ends or written without list sizes;
- one stream-copy quality of a recording whose clock jumps that lacks pictures
  after the jump: the old clock's last picture, shown as late as the jump, makes
  it long enough;
- an MP4 of the full size whose end was never written (zeros), unless what is
  made of it comes out short: its packets are all listed;
- an end that is missing from a file whose packets can't be listed and whose
  header gives too short a length;
- up to 1 s (0.02 %) at the end, and before that the original's last picture,
  however long it is held;
- up to 1 s where the clock of an MPEG stream falls back by no more than that;
- a middle that is missing while the end is there: a rendition keeps its
  times across the hole, and is as long as before.

The `done` step's details end with what is lacking, each only where there is
something:

| Field | Value |
|---|---|
| `end_missing=` | the renditions that lack the original's end, which can't be decoded: `v0:5390.0/5400.0s` |
| `hdr10=` | `partial`: the original wasn't there, and v0 doesn't have both kinds |
| `sound_left_out=` | the original's sound tracks the transcoder left out, by stream index: `stream1,stream2` |
| `subs_no_rendition=` | the WebVTT subtitles (by id: `sub2`) that have no HLS rendition: shaka-packager could not make one. The sidecar `subs/N.vtt` is there |
| `fonts_left_out=` | the attachments' file names (`streamN` without one), or `unread`: they couldn't be listed |
| `subs_left_out=` | subtitle file names, and embedded tracks by their ids (`sub2`; `sub2.ass`: the styled original alone) |
| `subs_missing=` | names of subtitle files that are not there |

## Output

```
hls/master.m3u8                         assembled here (below)
hls/v0/ v1/ …   init.mp4 seg-NNNNN.m4s playlist.m3u8 iframes.m3u8
hls/a0/ a1/ …   init.mp4 seg-NNNNN.m4s playlist.m3u8
hls/s0/ s2/ …   seg-NNNNN.vtt playlist.m3u8   (WebVTT tracks only)
subs/N.vtt|.sup|.idx|.dvb                sidecars: the source's tracks, then its subtitle files
subs/N.ass                              a styled track's script, beside its WebVTT copy N.vtt
subs/fonts/<n>.ttf|.otf|.ttc|…          the fonts the original carries, as their bytes are
trickplay/  manifest.json  .complete
.next/                                  a run's staging folder, same layout
hls.old-<stamp>/ subs.old-<stamp>/ …    replaced, until its grace period ends
```

**A video playlist's durations** are when its pictures show. shaka-packager
writes each segment's `EXTINF` as the sum of its samples' durations, which
are times to decode at; where pictures come at uneven times and are decoded
out of their order (a variable frame rate, a last picture held long), those
fall behind the times to show at, and the playlist added up to less than its
segments hold (33 s of 39 s). Players take a title's length from the
playlist and find a place by its durations. So where a segment's place, or
the sum, is off by more than 0.5 s, the packager writes the durations again
from the segments' own times (`packager.playlist.retimed`): each lasts to the
start of the next, the last to its own end, and what an edit list hides is
not counted. The segments are not touched, and the I-frame playlists are
shaka's. A package made before keeps the durations it has until it is made
again.

**The video's start.** Every shaka-packager run has
`--mp4_reset_initial_composition_offset_to_zero=false`. On the transcoder's
contract timeline a video can be presented later than its first decode, which
lands at the remux's 0 — a reorder delay, a composition offset, an open-GOP
cut at a CRA — and comes to shaka as an MP4 with an empty edit of that delay
and an edit from that far into its media. Where the empty edit converts back
exactly, in any container, shaka at its default took the two for a missing
edit list and moved the video that much earlier: the picture 83 ms before the
sound at 23.976 fps with a two-frame reorder delay, 80 ms at 25 fps, more for
larger offsets. Off, it keeps the edit list's timing. Packaged as is, the first
frame is at 0 and there is no empty edit, so the flag changes nothing there.

With the flag off, shaka no longer "repairs" an MP4 that really lacks its edit
list (a composition offset with no edit): the package plays as the file itself
plays, on both paths. Its warning "An EditList is probably missing" is then
about the file, not the package; a repair of such files would belong in the
probe or origin step for both paths, not in this flag.

**A cut MP4.** An MP4 or MOV whose start was cut off without converting it
keeps the whole group of pictures the cut falls into, and its edit list hides
those before the cut. Where its pictures are decoded out of their order
(B-frames), a copy of the picture does not hide them by a list: shaka-packager
refuses such a track ("Unsupported negative pts"), and a player that plays
through media source extensions drops a picture before 0 and every one after
it up to the next key picture, so what follows the cut would be lost. The copy
holds every picture and gives each hidden one a single tick of time (1/90000 s
or less) directly before the first picture of the cut, so a player decodes
them and goes straight on (`packager.hidden_start`). Every picture's bytes are
the file's, sound and subtitles are where the file has them, and the playlists
add up to what the file shows. The first picture of the cut begins late by
those ticks; every later one is at its time.

The hidden pictures are in the package, so some can still be seen:

| where | picture from before the cut |
|---|---|
| first entry of the I-frame playlist (trick play) | the key picture the cut falls behind |
| paused at 0, not yet playing, and a seek to 0 | the same |
| 0 to the hidden pictures' ticks (under 1 ms for 90 of them) | the hidden ones |
| autoplay in Chrome | one of them, for a moment |

This is done for a file whose first picture is a hidden key picture. One that
begins with no key picture is copied as ever: ffmpeg's copy leaves out what
comes before the first key picture. Refused, with the reason, are a file whose
edit list also hides pictures after the ones it shows (an end or a middle cut
off by the list alone), one that hides more pictures than fit before the
second shown one, and a copy that comes out longer than the file
(`setts` counting otherwise than meant: ffmpeg 8.1 changed how, and is told to
count in the copy's time base). A cut MP4 whose pictures are decoded in their
order is copied with its edit list, as before.

**Master.** shaka writes the media and I-frame playlists; the master is
written by `packager/hls.py`. It keeps shaka's CODECS (read from the
bitstreams), RESOLUTION, LANGUAGE and I-frame lines, and computes the rest:

- One variant per video rung and audio group: stereo group first, then
  top rung first. That first variant is where players start and what
  client prefetchers warm.
- BANDWIDTH / AVERAGE-BANDWIDTH per RFC 8216 from the real segment
  sizes: the peak is the highest rate over any run of segments lasting
  0.5–1.5× the target duration. Each variant counts its video plus the
  largest rendition of its audio group (plus subtitles).
- FRAME-RATE from ffprobe (shaka reports 23.810 for 23.976 MKVs) and
  VIDEO-RANGE (SDR/PQ/HLG) per rung, so a tone-mapped SDR rung of an
  HDR title is labelled as such.
- Exactly one DEFAULT=YES per audio group. AUTOSELECT goes on the first
  visible rendition of each language that is its main audio, and on every
  visible audio description, whose
  `CHARACTERISTICS="public.accessibility.describes-video"` says what it is,
  so that a player picks it where its viewer asks for one (Apple's HLS
  authoring specification); never on a commentary, which no player should
  pick by itself. An audio description is one by its stream's disposition
  or by its title, as its record says.
- Within each language the main audio is listed first, before an audio
  description or a commentary, and the dialogue's subtitles before a forced
  track, subtitles for the deaf and hard of hearing or a commentary's,
  whatever order the original has them in (Apple's HLS authoring
  specification): a player that takes the first track in its viewer's
  language takes the main one. Each language keeps the places it has, and
  `manifest.json` and `package.json` keep the original's order.
- A rendition's NAME is the English name of its language: "English",
  "German", "No dialogue" for `zxx`, "Unknown" for `und`; with the script
  and the region its tag or its source title names in brackets, as the
  clients' spec writes them (docs/chino, subtitles): "Portuguese
  (Brazil)" for a `pt-BR` track, or a `por` one titled "PT-BR",
  "Português (BR)" or "Brazilian Portuguese", "Chinese (Simplified)" for
  "zh-Hans" or "简体中文", "Spanish (Latin America)" for "ES-419", and a
  region or a regional form named in English or in the language itself
  ("French (Belgium)" for "Français (Belgique)", "Dutch (Belgium)" for
  "Vlaams") — never "Brazilian Portuguese" or "pt-BR"; " 5.1" in the 5.1 group; then what
  the source's title says besides, by the rule the clients label tracks
  with: "English · Commentary", "English · SDH", "German · Kommentar", at
  most 40 characters. A title that names a format ("AC3 5.1 @ 640 Kbps",
  "DTS-HD MA"), numbers the track ("Track 0") or repeats the language
  ("English", "Deutsch", "eng", "Svenska (SV)", "Chinese (Simplified) ·
  中文") adds nothing — the language's name in itself is the language,
  never a region of the same name ("Suomi" is "Finnish", not "Finnish
  (Finland)"); one that names another region than the tag's stays
  ("Portuguese (Portugal) · PT-BR"); a track of unknown language is
  called what its title says, else "Unknown". A forced subtitle whose
  name doesn't say so gets "(forced)". A subtitle for the deaf and hard
  of hearing by its stream's disposition alone (`hearing_impaired` or
  `captions`, no title that says so) is named as a title that says so
  is, "English · SDH", unless its name says it already (SDH, CC,
  hearing); a forced one is named as forced. So is an audio or a subtitle
  track that is a commentary by its stream's disposition alone (`comment`)
  or by a title the NAME leaves out ("fr-commentaire", "Commentary (AC3)"):
  "English · Commentary", and an audio track for the blind and visually
  impaired (`visual_impaired` or `descriptions`, or such a title): "German
  · Audio description", unless its name says it already — the NAME says
  what the record does. A title that says its track is no commentary ("No
  commentary", "Kommentarlos", "sans commentaire") makes it none, for the
  NAME, the default, the 5.1 and the record alike (record logic 9). NAMEs are unique within a
  group: a second "English" is "English (2)". The names of regions, scripts and
  languages, and which regions are a language's own, are CLDR's as the
  clients' `Intl.DisplayNames` gives them: `src/packager/regions.py`,
  written by `node scripts/regions.mjs`.
  A package keeps the NAMEs it was made with.

**Metadata.** A package carries none of the original's global metadata:
the remuxes shaka-packager packages from leave out the container's title,
its other tags and its chapters (a library v2 version keeps its chapters
in `version.json`). The streams' own metadata, their languages, still
names the renditions.

**Languages.** Every track is packaged. One in a language outside the
`packager.language_whitelist` setting is marked `visible: false` in the
manifest, so the clients leave it out of their menus; when that would
hide every track of a source in one language,
`packager.keep_original_if_single` (on by default) shows them all. A
track tagged `und` (unknown) or `zxx` (no dialogue) is always visible.

**Audio.** Every source track becomes an AAC-LC 48 kHz stereo rendition
in group `audio`, as before. With `SURROUND_AUDIO` set (`eac3`; it is
`off` unless the platform turns it on), every surround track — more than
two channels, as a library record's essence counts surround — that a
client is offered also gets a 5.1 E-AC-3 rendition in group
`audio-surround`, the first per language, commentaries and audio
descriptions excluded (one first in its language would take its main
track's 5.1): a film in four languages keeps a 5.1 in each, and a stereo
film gets none. A track the language whitelist hides gets none where a
track a client is offered gets one: no client offers it, and its stereo
rendition is made as before, packet for packet. The default one
(DEFAULT=YES, and played whatever the settings show) keeps its companion
where it is hidden too — no track shown, or `PREFERRED_LANGUAGES` naming a
hidden language. Where neither a track a client is offered nor the default
one is surround — a Japanese 5.1 beside an English stereo, English shown —
the first surround track for the film keeps its companion, hidden though
it is, and no other does: the package keeps a 5.1 of an original that has
one, so its v2 record's essence keeps `surround` and the deletion gate
doesn't hold the original for it. A hidden track's companion is hidden as
its stereo rendition is. An E-AC-3 5.1 (Atmos included) is
stream-copied, bit for bit; anything else is encoded to a 5.1 at 448k: a
7.1 downmixed (a 5.1 can't keep its two extra channels, which a v2
record's deletion gate still names as lost), fewer channels upmixed.
Every companion is a 5.1: `CHANNELS="6"`, `CODECS` `ec-3`, its NAME the
language's with " 5.1" ("German 5.1"). chino-stream serves the group
only to a client whose caps include `eac3` (`internal/play/ladder.go`);
`/play/info` lists the stereo renditions. In the stereo group,
DEFAULT=YES goes to the first language of `PREFERRED_LANGUAGES`
(default: the `packager.language_whitelist` order) that has a track, to a
track of it that is no commentary and no audio description, unless nothing
else of the language is there. In
the 5.1 group it goes to that track's 5.1 companion; when it has none,
to the 5.1 rendition of its language, else of the first preferred
language that has one, else to the first, a shown one before a hidden
one — so the 5.1 group has its one default even when the default
language has no 5.1 track. Language tags
match across ISO 639-1/-2 (`de` = `ger` = `deu`). In `manifest.json`,
`renditions.audio` still lists the stereo tracks only, with exactly one
`default`. The 5.1 renditions go under `renditions.audioSurround` (also
with exactly one `default`), so readers that count or list `audio` see
the same tracks as before.

**Downmix.** A track of more than two channels gets the usual stereo
matrix (the fronts as they are, the centre and the surrounds at -3 dB, a
back centre at -6 dB, no LFE), normalised so that neither side can
exceed full scale, made up again to 3 dB under the plain matrix, and held
under -3 dBFS by a lookahead limiter (`alimiter`, 10 ms ahead, 100 ms
release, its delay compensated). The plain matrix, which ffmpeg leaves
unscaled for the AAC encoder's float input, reached +3 dBFS on a loud 5.1
and clipped in the players; on loud test mixes the downmix stays under -1
dBFS as the AAC is decoded (the encode overshoots the ceiling by up to 1.5
dB at a transient), 3 LU under the plain matrix's loudness. Layouts are
known by ffprobe's names (2.1 to 7.1, `5.1` and `5.1(side)` alike); any
other layout of more than two channels gets ffmpeg's own matrix
normalised (`rematrix_maxval=1`), as a stereo, without make-up, behind the
same limiter (the AAC encode overshoots a normalised full scale; behind the
limiter a full-scale track decodes under -1 dBFS). A mono or stereo track
is converted as before.

The 5.1 companion encoded from a track of more than six channels is
folded the same way: the channels a 5.1 has as they are (a back pair is
the surrounds where there is no side pair), a back pair beside the side
pair and a back centre into the surrounds and a front left or right of
centre into its front and the centre at -3 dB, normalised, made up again
to 3 dB under the plain fold and held under -3 dBFS by the same limiter.
ffmpeg's own fold, unscaled for the AC-3 / E-AC-3 encoder's float input,
reached +3.7 dBFS on a loud 7.1; on loud test mixes every channel of the
companion stays under -1 dBFS as it is decoded (the encode overshoots the
ceiling by up to 1.1 dB), 3 LU under ffmpeg's fold, its timing unchanged.
Layouts are known by ffprobe's names (6.1 to 7.1, `7.1(wide)` and
`octagonal` among them); any other of more than six channels (height
channels, no name) gets ffmpeg's own fold normalised
(`rematrix_maxval=1`), as a 5.1(side), behind the same limiter (the encode
overshoots a normalised full scale). A track of six channels or fewer is
made a 5.1 as before, a 5.1 sample for sample.

**Loudness.** Downloads and phones play the stereo rendition, and a film's
mix comes out of the downmix at -28 to -34 LUFS. So the signal the stereo
rendition of each track a client offers, and of the default one (it plays
whatever the settings show), is made from (after the downmix; written beside
the remux in the same run, the source is read once, as FLAC of 24 bits:
about 0.5 GB an hour) is measured (EBU R128), and a rendition more than 1
LU under the `packager.stereo_loudness` setting (integrated LUFS, `-20` by
default; `off` lifts none) is made again from it, its integrated loudness
lifted to it by at most 14 dB (quiet passages may rise more: the make-up
after the compressor lifts what it doesn't bring down): a gentle compressor
8 dB over the lifted loudness (2:1, 50 ms attack, 500 ms release), its
make-up measured with the limiter in one run at two make-ups, and a
lookahead limiter at -4 dBFS. The AAC is decoded and measured, its true
peak there only, and one whose true peak is not under -2 dBTP or whose
loudness is more than 0.5 LU off is made again, once. A lifted rendition is
an MP4 of its own, with the first timestamp, the samples and the length of
the one made before. It is packaged on that one's segments, but for its
last: the lift counts its timestamps from its first sample, where the one
made before keeps the source's rounding (Matroska's milliseconds), so its
last segment may split off at most one audio frame (a tail of 1024 samples
or fewer) as a segment of its own. On film mixes lifted 5 to 13 dB the limiter takes off
more than 3 dB for at most 0.12 % of the time, the dialogue's level moves
by under 0.5 dB, and the loudness range stays within 1.1 LU. A mix at the
target or above, one shorter than 3 s and a silent one are made as before,
as is every rendition not lifted, sample for sample; and so are all of a
title's when the temp folder would keep less than 30 GB and 12 % of its
file system free with an upper bound of the signals written (FLAC's worst
case, 24-bit PCM and its frames: 1.06 GB an hour each;
`packager.stereo.lift_skipped`): the folder is on the node's own file
system, where the kubelet evicts pods under 10 % free. A temp folder that
can't say what it has free fails the step, or has the event wait. Every ffmpeg run of
a lift has a timeout (10 min and twice the track's length); a lift that
fails or runs over leaves its track as it was, but for a failure of the
machine's, which fails the step or has the event wait as for a rendition
("What a package lacks"). The 5.1
companions and the copied tracks are never touched. The `package` step's
details say it for the tracks measured, each counted once: ` st_lift=`
lifted, ` st_keep=` made as before on purpose (at the target or above, too
short, silent), ` st_skip=` made as before though it may be quiet (the temp
space, a measurement or an encode that failed or ran over, a lift not kept
for its true peak or its timing, any other error); with the setting off,
` st=off`; nothing where the run made no package (a version reported
again).

**Subtitles.** Sidecars are extracted exactly as before; PGS / VobSub /
DVB stay sidecar-only because HLS can't carry them. The source's PGS and
text tracks are written in one ffmpeg run over it, an output per track,
so the file is read once however many tracks it has; when that run
fails, each track is extracted in a run of its own, as before, and a
track ffmpeg can't extract costs that track only: it is tried twice, then
left out and named ("What a package lacks"). VobSub tracks are
written by mkvextract as `subs/N.idx` + `subs/N.sub` (FFmpeg has no
muxer for the pair), all of a title's in one more read of the source, a
Matroska one only; a track mkvmerge can't match to the probe's stream
(by its id, codec and language) is not extracted, logged. DVB tracks
keep their own attempt, which fails as ffmpeg sets it up (it has no
format for a `.dvb` file): such tracks are not in the package today,
and the failure is logged and named. The subtitle files
next to the source (`subtitleFiles`) follow the source's own tracks:
each is decoded (by its byte order mark, else as UTF-8, else in the
legacy code page of its language, e.g. Windows-1251 for Russian, else
Windows-1252), converted to WebVTT by ffmpeg as the source's text
tracks are, and written as `subs/N.vtt`, N counting on from the
source's tracks, with the catalog's label as its `title` and
`external: true`; from there on it is a subtitle track like the
others. A file ffmpeg can't convert is left out, logged and named. In an SRT
file a line of spaces alone does not end the subtitle: what ffmpeg reads has
it empty, and the file is left as it is. A source's SRT track in Matroska
still ends at such a line, or at an empty one, and loses what follows:
ffmpeg's decoder reads the track itself. A hard space, `\h` in an ASS or SSA
script and `&nbsp;` in a WebVTT text, is a no-break space (U+00A0) in the
`subs/N.vtt`, of a source's track or a file; a styled script keeps its `\h`.
The two characters `\h` in the text of an SRT, `mov_text` or WebVTT subtitle
are the text's own and are not replaced. No cue's
text in a `subs/N.vtt` holds an empty line, which would end the cue: ffmpeg
writes one for a line break at a text's start, or for two in a row, and it is
taken out; the cues, their times and their tags stay, and a styled script
keeps its breaks. Every visible WebVTT
track is also segmented into an HLS rendition `hls/sN/` (N = the sidecar
index; `subtitles[].hls` in the manifest). Their segments carry no
`X-TIMESTAMP-MAP`, which HLS reads as cue time = media time: shaka's
default map (`MPEGTS:9000`, the 100 ms it shifts MPEG-TS output by) put
every cue 100 ms after its frame against our fMP4 media, which start
at 0. The master references them
(TYPE=SUBTITLES, DEFAULT=NO, FORCED=YES on forced tracks, and on those
for the deaf and hard of hearing, by their disposition or their title,
`CHARACTERISTICS="public.accessibility.transcribes-spoken-dialog,public.accessibility.describes-music-and-sound"`
and AUTOSELECT=YES, beside the first track of their language, so that a
player picks one where its viewer asks for it; AUTOSELECT on a forced
track and on the first of each language for the dialogue, never on a
commentary) only with `HLS_SUBTITLES=true`, which is **off by default**. A track
whose stream's disposition says it is for the deaf and hard of hearing
(`hearing_impaired` or `captions`) is `hearingImpaired: true` in the
manifest, and one whose disposition says it is a commentary (`comment`)
`commentary: true`, as an audio track is (and `visualImpaired: true` for
one for the blind and visually impaired). The clients draw the
sidecars themselves, and the playback API doesn't route `sN/` yet.
Turning it on changes the master only; the renditions are already on
disk. In the manifest, at most one subtitle is `default`: a visible
forced track that isn't in a foreign language, in the default audio
track's language first, else of no known language; any forced one when
the audio's language isn't known (`und`, `zxx`). The source's default
flag doesn't count: ffmpeg flags the first subtitle default when a file
has several and flags none, which showed German subtitles by themselves
on an English film.

**Styled subtitles and their fonts.** A styled track (ASS/SSA: ffprobe's
`ass`, which a Matroska SSA track is too) keeps its script as it is beside
its WebVTT copy: `subs/N.ass`, written in the same run over the source by
a stream copy into ffmpeg's ASS muxer (`-c:s copy -f ass`), never an
encode — the script's header (its info and its styles) and every event's
text, override tags and all, as the track holds them, each line ended
with LF. A stream ffprobe calls `ssa` (a NUT file's, never a Matroska
track's) is styled too, as its source record counts it, its script written
by ffmpeg's ASS encoder (`-c:s ass -f ass`), which the ASS muxer's copy
takes none of; an ffmpeg that reads no such stream (8.1 has no decoder for
it) makes neither file, and the track is not packaged, which the record's
essence says. Every run over the source for its subtitles has its time,
600 s and a second for every second of the source, never more than six
hours: the one pass that runs over fails the title, a track's own run
costs that track's file, each logged. A subtitle file beside the source that is a script (its text
begins with `[Script Info]`, as ffmpeg tells one) keeps it too, as
`subs/N.ass`: byte for byte when it is UTF-8, its byte order mark and line
ends included, else its text in UTF-8, the same characters. A script
ffmpeg can't copy costs that script only: its track keeps the WebVTT copy,
says nothing of a styled original, and the step's details name it
(`sub2.ass`). The fonts the original carries as
attachments — every attachment the source record calls a font: a MIME type
in any of the words a font's carries (`font`, `opentype`, `truetype`,
`sfnt`: `font/ttf`, `application/x-truetype-font`,
`application/vnd.ms-opentype`, `application/font-sfnt` …), a file name
ending `.ttf`, `.otf`, `.ttc`, `.woff` or `.woff2`, or, where neither says
so and no picture's MIME type makes it a cover, its first bytes, a font's
signature, which the record logic reads through a pipe from ffmpeg for
the source record and for this alike (`attachment_heads`; the source's
stream then says `signature`) — are taken
out of the original (not the transcoder's encode, which carries none) in
one more ffmpeg run (`-dump_attachment`) that reads the file's header and
little more — its output, the first video stream (else audio) copied for no
time, ends at that stream's first packet — each as its bytes are, into
`subs/fonts/<n>.<format>`: `n` from 0 in the
original's stream order, the format what the bytes are (`ttf`, `otf`,
`ttc`, `woff`, `woff2`, else `bin`), never the name it was attached under.
A font whose bytes ffmpeg didn't write whole (fewer than ffprobe says the
attachment holds) is tried once more, then left out, logged and named. The
probe of the attachments and the run that takes the fonts out have their
time (120 s, 300 s), and so has the record logic's read of an attachment's
first bytes (`HEAD_TIMEOUT`, 120 s): a font probe, read or run that fails
twice or runs over twice leaves the package without the fonts, named; a
read that runs over while the source record is made gives the original no
record that time (the title fails, logged), as what the attachment is can't
be told. An attachment that read gave no first bytes of is read once more: a
tool the machine fails there fails the step or has the event wait, and one over
its time gives the original no record either. No other attachment is taken: a cover is a picture, an NFO is
text.

What a client sees is what it saw: the subtitle entry stays the WebVTT
one, and the script and the fonts are references beside it a client opts
into. In `manifest.json` and `package.json` alike:

```json
"subtitles": [
  {"id": "sub2", "language": "eng", "title": "Signs", "path": "subs/2.vtt", "format": "webvtt",
   "…": "…", "styled": {"path": "subs/2.ass", "format": "ass"}}],
"fonts": [
  {"path": "subs/fonts/0.ttf", "format": "ttf",
   "names": ["Example Sans", "Example Sans Regular", "ExampleSans-Regular"],
   "sourceStreamIndex": 7}]
```

`styled` is left out of a subtitle without one, and `fonts` out of a
package with none. `styled.format` is `ass` for an ASS or an SSA script
(its `[Script Info]` says which; libass reads both). A font's `names` are
those a style or an override tag (`\fn`) asks for it by, read from its
name table as libass matches them: the family and the full names of its
Windows platform, the family name of its Macintosh one where it has no
Windows one, and its PostScript name; a collection's, every face's; none
for WOFF and WOFF2. A player that draws styles (libass, JASSUB in a
browser) loads a font by them, or every font when it can't, and draws the
script with them; a path is relative to the package folder, as every path
of the manifest is. The record logic keeps both in `package.json`
(record logic 10), and the package's essence has `styledSubtitles` and
`fonts` when it carries them for every styled stream and every font
attachment of the original: the deletion gate holds the original for
neither, and holds it still for a package that kept a styled track as
WebVTT alone, or left a font out.

**HEVC parameter sets.** Some files carry an HEVC decoder configuration
(the Matroska CodecPrivate, an MP4's `hvcC`) that names no VPS, SPS or
PPS: they are in the stream only. FFmpeg's MP4 muxer (7.1 and later)
writes an empty `hvcC` for such a stream copied as `hvc1`, which
shaka-packager can't parse.

- An MP4 is copied through Annex B (`hevc_mp4toannexb`), and the muxer
  builds the `hvcC` from the parameter sets of the first frame.
- A Matroska file, which stores no decode times, would come out of that
  mistimed at its start: FFmpeg can't tell the stream's reorder delay
  without the SPS while it times the first packets. It is read instead
  through a head of its own file whose CodecPrivate is the whole `hvcC`
  built from its first packet, then the rest of the file where it is
  (the `concat` and `subfile` protocols; nothing is copied), and copied
  as a stream whose record holds its parameter sets.
- The head is made only for a layout a test proves (FFmpeg's and
  mkvmerge's, the conditions in `packager.py`); any other Matroska file,
  and a copy through the head that fails or comes out other than the
  original (a demuxer warning, another length, another picture count),
  is copied through Annex B as before.

Nothing is re-encoded; every other stream is copied exactly as before.

**HDR10 static metadata.** An HDR10 original's mastering display colour
volume and content light level are in its container (Matroska's
`MasteringMetadata`, `MaxCLL`, `MaxFALL`; an MP4's `mdcv` and `clli`
boxes) and in its bitstream's SEI. shaka-packager writes every init
segment's sample entry with the decoder configuration (`hvcC`) and the
colour (`colr`) alone, though the remux it reads has both boxes. A copied
rung keeps the original's SEI (in its samples, and among `hvcC`'s
parameter sets where the encoder put it there), but a player that reads
the metadata from the sample entry found none there, and an encoded
rung's bitstream may carry no SEI at all. So after shaka-packager, the
init segment of every HEVC rung in PQ — a copy's and an encode's — gets
the original's two boxes, as FFmpeg's MP4 muxer writes them, after `colr`
(`packager/hdr10.py`): the values are the original's stream side data, and
what that leaves out (a container that says the mastering display and not
MaxCLL) from its first frames, whatever a rung's own bitstream carries.
Every box around them grows by their size and nothing else moves (an init
segment holds no media data and no offsets). Such a rung is
`hdr10Metadata: true` in the manifest and in a v2 record's `package.json`
(record logic 8), whose essence then has the HDR10 metadata its source's
has, the rung a copy or an encode. Where the original isn't there, v0's
own data stand in; with one kind of the two, the boxes are written and no
rung says `hdr10Metadata`, as what the original had of the other isn't
known (`hdr10=partial`). Every HEVC rung in PQ gets the boxes,
or the run fails: an init segment the packager can't read fails it
(`packager.hdr10.not_written`), so a package never says its rungs carry
the metadata while one of them lacks it. The init segment of an SDR rung,
an HLG one and every rung of an original without the metadata is
shaka-packager's, byte for byte.

**What a package says of itself.** The deletion gate of the library's
records asks whether the package has what its original had, so the manifest
says it, measured in the files the package has once they are written
(`measured.py`), never taken from the original, its probe or what an encoder
was asked for. The schemas repository's `library/v2` README defines each number:

- `renditions.video[].startMs`, `.audio[].startMs`, `.audioSurround[].startMs`:
  when the first picture is shown and when the sound itself is first heard, in
  whole milliseconds on the package's clock, by the init section's edit list
  and the boxes of the segments. What an encoder put in front of a sound is
  added where no edit list hides it: 1024 samples of ffmpeg's AAC-LC, which
  names itself in the first packet, 256 of a 5.1 the packager encoded, none of
  one it copied (`mode`).
- `renditions.video[].pictures`: the samples of all listed segments but those
  the edit list hides whole, and those from before the cut of a cut MP4 with
  B-frames, which its copy holds to be decoded and no edit list hides. The copy
  gives each of those, and no other picture, one single tick (1/90000 s or
  less) to be decoded in, and presents them all before the cut's own first
  picture, whose time `startMs` is. Where only a part of that holds, neither
  number is told.
- `subtitles[].cues` and `.emptyCues`, and those of its `styled` script: how
  many lines the file has and how many of them show nothing: neither a letter
  nor a sign is left without tags, white space and characters that show nothing
  by themselves, such as a zero-width space or a direction mark. Pictures (PGS,
  VobSub) have `cues` alone.
- `renditions.*[].durationMs`: how long the rendition's playlist says it is.

What can't be told for certain is left out and logged
(`packager.measured.left_out`), and the original then stays: a box that can't
be read, a file that isn't there, an edit list with more in it than where the
track starts, an AAC sound that doesn't name ffmpeg's encoder, a DVB subtitle;
start and pictures of a rendition that begins with pictures of an open group
whose key picture is gone, as a decoder may show them or not, and of one with a
segment that doesn't begin with a key picture or a sample without a byte;
`pictures` alone of one where a picture after the first gives way to the next
in less than a millisecond, since counting it could hide that another is
missing.
0 always means that the file was read and has none.

**Compatibility.** Rendition dirs stay `vN` / `aN`, so the existing
playback routes serve every rung and both audio groups. `renditions.video[0]`
is still the top rung. Before a ladder is enabled, the playback service
must filter the master per client. Players don't switch between HEVC
and H.264, and hls.js starts on H.264 whenever the HEVC variant's
BANDWIDTH is above its 5 Mbit/s initial estimate.

**Packaging again.** A run leaves the live package alone while it
works: it builds the new one in `.next/` inside the item folder (the
item folder itself is never moved or created again: the playback
service caches its path and NFS clients its handle) and swaps it in only
once it is whole: every playlist the master and the manifest name is
there and ends, and every init section, segment, sidecar and sprite they
reference is there. The swap goes entry by entry, `subs/` and
`trickplay/` first and `hls/` last: the live entry is renamed
`<name>.old-<stamp>` in the item folder, then the new one moved up from
`.next/`. Then `manifest.json` is replaced in one rename and `.complete`
written again. A reader gets the old package or the new one, and the new
manifest only once everything it names is in place; between an entry's
two renames, a request for it misses. Until the swap the title plays
from its old package, and a run that fails removes `.next/`, writes
`.failed` and leaves the live package, `.complete` included, as it was.
The replaced package stays for `OLD_PACKAGE_GRACE_SECONDS` (10 minutes),
for the requests that started on it and the NFS clients that still have
it cached, then goes; when the process exits first, the item's next run
or the sweep at startup removes it. The sweep, on a thread of its own,
also removes the staging folder of a run that started more than a day
ago: no run lasts that long (it would have lost its partition), so that
run died; a younger one may be another replica's, at work. A viewer
already watching gets the new package's files from the swap on, under
the same names: seamless where a rendition is unchanged (a copied v0,
the audio), not where a rung was encoded anew.

## Extras

The extras of a title (trailers, teasers, featurettes, making-ofs) are
catalog rows of their own, keyed by an extraId, and are packaged on their
own. A second consumer, on a thread of its own and in a consumer group of
its own, packages them, so a long film's run never holds a two-minute
trailer up behind it. One item and one extra can therefore package at
once per pod.

| | Items | Extras |
| --- | --- | --- |
| Consumes | `CONSUME_TOPIC` | `<KAFKA_TOPIC_PREFIX>catalog.extra.transcoded` |
| Consumer group | `KAFKA_GROUP_ID` (`packager-workers`) | `EXTRAS_GROUP_ID` (`packager-extras`) |
| Inbox | `_inbox/<itemId>/` | `_inbox/extra-<extraId>/` |
| Worker record | `GET /api/analyze/items/{id}` | `GET /api/analyze/extras/{id}` |
| Step | `PUT /api/analyze/items/{id}/steps/package` | `PUT /api/analyze/extras/{id}/steps/package` |
| Package handed over | `POST /api/items/{id}/packaging-complete` | `POST /api/extras/{id}/packaging-complete` |
| Package folder | `movies/`, `shows/`, … `<aa>/<itemId>/` | `extras/<aa>/<extraId>/` |
| Trickplay | yes | no |

`KAFKA_TOPIC_PREFIX` is the tenant's topic prefix, `stube.` by default (a
missing trailing dot is added), so the topic defaults to
`stube.catalog.extra.transcoded`. The transcoder sends the event once it
has encoded the extra, keyed by the extraId:

```json
{"eventId": "9f2b…", "extraId": "1b5c2a8e-…", "parentId": "ea886f9b-…",
 "type": "extra", "kind": "trailer", "step": "package", "status": "queued",
 "occurredAt": "2026-10-06T08:00:00Z", "source": "transcoder"}
```

It carries no `itemId`, so the item loop would skip one that reached its
topic. An extraId that is not a lower-case UUID makes the event
malformed: it is committed and skipped.

Per event:

1. `GET /api/analyze/extras/{id}`. A 404 (unknown or removed), a record
   with `removedAt`, or an extra in state `missing` (its file is gone)
   is skipped: nothing is written.
2. An extra in state `ready` is finished: nothing runs. The transcoder
   sends `catalog.extra.transcoded` again for an extra past its
   transcode whenever a trigger reaches it again, so this is a duplicate
   of a run that finished; a retry (`"status": "retry"`) is acked with
   one log line (`packager.extra.retry.already_finished`). One in state
   `pending`, `queued` or `transcoding` is being encoded again: the event
   is older than that and is acked (`packager.extra.stale_handover`), and
   the transcoder sends another when it is done. The other states package:
   `transcoded`, `packaging` (a run that died) and `failed` (given up on
   before the event was read; no other event comes).
3. The package step goes `in_progress`, and the handoff in
   `_inbox/extra-<extraId>/` is read under the unchanged contract
   ([Inputs](#inputs)): its `itemId` is the extraId, and a
   `"file": null` rung, like no handoff at all (the transcoder's step
   `not_applicable`), is the extra's file as it is. It is packaged as an
   item is, with the same options and language settings, but as type
   `extra`, without trickplay, into `extras/<aa>/<extraId>/`. The
   record's `language` (BCP 47 or ISO 639-2: `en`, `zxx`), when it names
   one, is the language of the extra's first audio track, over the file's
   own tag, as a title's track languages are: a trailer's file often says
   `und`, and one registered as `zxx` has no dialogue.
4. `POST /api/extras/{id}/packaging-complete` with the manifest and the
   source block. Only once the catalog has taken it is the step `done`,
   and only then is the handoff removed, as for an item
   ([When the catalog is away](#when-the-catalog-is-away)). When the
   catalog refuses it, the step fails: only the catalog's word makes an
   extra playable, so its retry runs the chain again. A record
   without a parent or a path, a handoff that can't be read and a file
   that is gone fail the step without a run.

The manifest has an item's keys, minus `trickplay`, plus the title the
extra belongs to (`parentId`) and the extra's kind (`extraKind`). Its
`itemId` is the extraId, its `type` is `extra`, and `year` and `tmdbId`
are null:

```json
{"version": 2, "itemId": "1b5c2a8e-…", "type": "extra", "title": "Trailer",
 "year": null, "tmdbId": null, "durationMs": 33000, "packagedAt": "…", "packager": "…",
 "renditions": {
   "video": [{"id": "v0", "dir": "hls/v0", "codec": "avc1.64001f", "width": 1280, "height": 720, "…": "…"},
             {"id": "v1", "dir": "hls/v1", "codec": "avc1.64001e", "width": 854, "height": 480, "…": "…"}],
   "audio": [{"id": "a0", "dir": "hls/a0", "codec": "mp4a.40.2", "language": "eng", "default": true, "…": "…"}],
   "audioSurround": []},
 "subtitles": [],
 "hls": {"master": "hls/master.m3u8", "segmentSeconds": 6, "audioGroups": ["audio"],
         "subtitleGroup": null},
 "parentId": "ea886f9b-…", "extraKind": "trailer"}
```

**A folder of its own.** An extra is never written inside its title's
folder. A title packaged again retires everything in its folder that its
new manifest doesn't name ("Packaging again" above), and the playback
service takes every folder with a `.complete` in a title category for a
title. `extras/` is a category of its own, packaged as the others are: a
run builds the next package in `.next/` and swaps it in whole, the
replaced one stays for its grace period, and the startup sweep clears
what dead runs left there. The playback service serves an extra under
its title only (`parentId`), and never lists one as a title.

**Mounts.** An extra's file can sit outside the media root (wherever the
catalog takes extras from). The packager reads it for a rung the
transcoder left as it was, and when there is no handoff, so mount that
directory read-only too. The zaentrum platform chart mounts the whole
volume at `/var/lib/katalog`, which covers it.

**Topic.** The topic has to exist on the broker, unless the broker
creates topics on first use. Until it does, the extras consumer logs a
warning now and then, and the item loop is unaffected.

## Library v2

When the catalog runs the library v2 layout (its setting `library.layout`
is `v2`), both worker records carry a `library` block (contract
`platform-library/1`): the folders of the title's record in the library
tree, its work tree's inbox and staging folders, the original's source
record and the version to build. The packager then writes into the
title's record instead of the package store. Every path comes from the
record; the packager never works one out. A record without the block is
packaged exactly as above. A block the packager can't work from (another
contract, a path that isn't absolute or doesn't follow the record's own
rules) fails the step and is never packaged into the package store
instead; a block whose `blocked` says why the item can't be recorded yet
fails the step with those words.

```
<itemDir>/sources/<sourceId>/    source.json  ffprobe.json  <sidecar copies>  checksums.sha256
<itemDir>/versions/<versionId>/  version.json  original.<ext>  hls/  subs/  trickplay/
                                 checksums.sha256  package.json  .complete
<itemDir>/extras/<extraId>/      extra.json  hls/  subs/  checksums.sha256  package.json  .complete
<workRoot>/staging/<versionId>/       .packaging  .original  source/  version/   a run, until its handover
<workRoot>/staging/extra-<extraId>/   .packaging  extra/
```

A version folder is the one place its media lives: its original, the
package made from it, or both. What a run writes there is the record's
`build.mode`, which the catalog decides:

| mode | when | the version folder |
| --- | --- | --- |
| `establish` | a source's first version, the pipeline's | `version.json`, the package and its chain, the original renamed in as `build.originalName` (`original.mkv`) |
| `takein` | a title that gets no package now (a takein job, below) | `version.json` and the original: no package, and so no chain |
| `add` | a version that holds only its original gets its package | the version folder there already (`build.versionDir`): the package and its chain added |
| `repackage` | a title whose version has a package | a new version folder, `version.json` (no original) with the package and its chain; the original stays where it is |

A record without a mode is a run from before the catalog named them,
built as a `repackage` is. The packager reads the original where the
record's `path` says — its arrival before its version is established, the
version folder's `original.<ext>` after — and names it by the record's
`build.originalName`: it never makes up a path or a name. That name must
be the one its source record has, or gets — the record logic names a
source's file from the name it arrived under (`original.<ext>`) — else
the run fails before anything is built.

**No name a file arrived under** is kept anywhere in the record: not as a
file's or a folder's name, not in a record, not in a package. A source
record names its original `original.<ext>`, keeps what the name it arrived
under claims (its labels, its numbering) but never the name, says nothing
of where the file came from, and keeps no container title; its
`ffprobe.json` is the tool's output with the file named so too and no
title tag. Of what came with the original, only its subtitle files are
copied, as `subtitle-<n>.<lang>[.forced][.sdh].<ext>`. A file that holds
several episodes covers them (`covers`) as the record's
`library.source.covers` lists them, in episode order, this episode — their
holder — first; a list that isn't one of distinct episode ids beginning
with the item's own fails the step, and a movie's file covers none.

Each folder is written once, built in staging and renamed into place in
one step, so a reader sees all of it or nothing; only a source record
that lacks a copy gets more (step 6). A run:

1. removes what an earlier run of the version left in its staging folder
   (an original in it goes back to its arrival first, below) and writes
   the sentinel `.packaging` (`{startedAt, pid, host}`, and for a version
   `mode`, `sourceId` and `handoff`: what the run works from; for an extra
   `handoff`);
2. builds the package in `version/`, as above (`hls/`, `subs/`,
   `trickplay/`);
3. unless the source is recorded already, builds `source/`: the
   original's probe (`ffprobe.json`), a copy of each subtitle file the
   record names that is there, numbered from 1 in the record's order
   under the name the library gives it, `source.json`, and
   `checksums.sha256` last. Where the source is recorded without the copy
   of a subtitle file the record names beside the original, `source/`
   holds what it lacks: that copy, `source.json` listing it too, and the
   checksums over all of it;
4. writes `version.json`: the catalog's chapters (else the original's
   own) and detected ranges, the edition the name it arrived under
   claims, the presentation and runtime the probe says, and the original
   it keeps (`originalFiles`), for an establish or a takein;
5. closes the chain: `checksums.sha256` over `version.json` and every
   package file — never the original, whose fixity is its source
   record's — `package.json` with the checksums file's hash, then
   `.complete` with `sha256:<hex of package.json>`; then checks that the
   package is whole (as above) and that the chain holds;
6. renames `source/` into `sources/<sourceId>/` (one there with its
   checksums stays as it is, or gets what it lacked: the copies, then
   `source.json`, then `checksums.sha256`, and a run that dies between the
   last two leaves what the next one finishes; one there without checksums
   fails the run, and so does one that lacks a copy and fails them —
   `source.json` against its line, and every other file they list against
   its own), then,
   for an establish or a takein, the original into `version/`, last, then
   `version/` into `versions/<versionId>/` ("A source record that two runs
   write", below);
7. hands the version to the catalog (`POST /api/items/{id}/packaging-complete`
   with `layout: v2`: the version and package ids, `versionDir`, the
   `.complete` value, `package.json` as written, the source id, the
   sidecars — each subtitle file's catalog id mapped to the rendition made
   from it — the source block, and `original: {path, name}` when the run
   renamed the original into the version folder, for the catalog to move
   the item's path there as it records the version). Only a 2xx makes the
   step `done`; then the handoff goes, then the sentinel, by itself, then
   the rest of the staging folder. A refusal
   (409: a stale version; 422: a broken chain) fails the step and leaves
   the version where it is.

A version that is whole and there already — a run whose handover was lost —
is reported again as it is. It needs no subtitle file: one that can't be
read by then is neither waited for nor fails the run. Its source record has
to be whole, looked at four times a second apart, and that goes for the copies
in it too, which are an add's subtitle files.

**A source record that two runs write.** What holds it:

- **No file is written over.** A copy is placed with a hard link, which is
  made only where nothing is; where the storage has none, as a new file only
  (`O_EXCL`), read back and compared (with several storages: renamed there
  where a look finds the name free). A look that fails with anything but
  "not there" is no free name: a storage that fails is waited for.
- **A lock**, `<staging>/.source-<sourceId>.lock` (`flock`), in the work
  tree and not in the title's record, held while the record is written; the
  file stays there. It is a help, not the guarantee: a share
  may ignore it. One that refuses it, whatever it answers, or a lock file
  this user may not write, is gone on without (`packager.library.no_lock`,
  once for each answer), and so is one that another run keeps locked for two
  minutes.
- **The record is read again**: `checksums.sha256` lists `source.json` and
  every copy it names, and each listed file has those bytes. Read once it is
  written, and by a run with nothing to add. Where this run's `source.json`
  or checksums stand beside another's, and every copy is there as named, the
  checksums are written again. A record that is not whole, or is no longer
  as this run read it, is read again with steps 3 to 5 after it, and after
  four tries the step fails and names the file. It is never `done` over such
  a record. One file of it that can't be read while its `source.json` can is
  waited for 10 minutes; then the step fails and names it. One the packager
  may not read, or that fails for an error no wait mends, is looked at a
  second time, 30 s later, as a subtitle file is.
- **A copy no list names** that this run put there is taken out again,
  whatever error ended the run, `source.json` read again right before. One that
  can't be told to be this run's stays (`packager.library.copy_left`). With
  several storages every one stays, for the title's next run.

Without the lock some timings are still left that no read afterwards can
catch:

- A run writes its `source.json` over another's after that one has read the
  record again and said `done`: the other's copy is then one no list names.
- With three runs, more rarely: a copy `source.json` names has been taken out
  by another run.
- A run dies between writing its checksums over another's `source.json` and
  reading them again: the record fails them.

A later run says so and fails where the record fails its checksums or lacks a
file they list; a copy no list names it does not see (the library's checker
does). Such a copy makes the catalog keep the original.

A **takein** writes steps 1, 3, 4 and 6 only, and hands over the version
with `takenIn: true` and no package (no `packageId`, `complete` or
`package`). An **add** reads the version folder's `version.json` and
never writes it again: it builds the package in `version/` beside a copy
of it, closes the chain over the two, then renames `hls/`, `subs/` and
`trickplay/` into the version folder, then `checksums.sha256`,
`package.json` and `.complete`, in that order, and checks the chain there;
a rename that fails moves back what it moved (with several storages it stays,
for the next run to complete). An add that dies between its
renames leaves a version folder with part of a package and no `.complete`:
the next run of the version moves in the rest from the staging folder, which
the startup sweep keeps for it, however old. The version folder must be
the one that keeps the original the record names, and hold nothing else
but the subtitles the catalog attached to the version since it was taken
in: each in its `subs/`, named by its bytes
(`attached-<sha256>.<lang>[.forced][.sdh].vtt`), named by no record and
listed by no chain. A `subs/` of them alone is no part of a package; the
package's subtitles go into it one by one, beside them and never over a
file of the same name, and nothing the packager does moves or removes
one. A takein reported again finds its version as it left it, or with
them.

**The original** is renamed, never copied: from its arrival into the
staged version folder as the last step before that folder is renamed into
the record, so the record gets the version and its original in one step.
The arrivals must be on the library's share, where the packager may
rename. Before the rename the run notes where the original came from
(`.original`, in the staging folder); a run that fails after it puts the
original back there, and so do the next run of the version and the
startup sweep for a run that died. A staging folder that still holds an
original — one that can't be put back, as its arrival path is taken —
is never removed: the run fails, its step names the original's path, and the
folder stays for an operator. A
package is `derived` when its version folder keeps the original beside it
(an establish, an add) and `canonical` when it is the only copy (a
repackage, an extra).

A run that fails removes its staging folder; one that dies leaves it, and
the next run of the version starts clean. A run that died between the two
renames finds the source in place and builds only the version. A version
folder already in place and whole is the work of a run whose handover was
lost: the next run hands it over again as it is, without building
anything — with the original's new place, for an establish or a takein,
though the record still names its arrival. Where the item was encoded
again since that run (the sentinel names another handoff or, where it is gone
or could not name one, the handoff is newer than the version), the version is
handed over as it is, and the next one is built from the new handoff in the
same run. A handoff that is no newer and that no sentinel names stays in its
inbox (`packager.inbox.kept`): nothing says that it was packaged. A run that died once the
catalog had recorded its version is found by its staging folder: the step is
written, where it is not yet, and what that run left is deleted. An add that died between its
renames is completed from what it left in staging, when that is the rest
of its package and the chain then holds. Nothing in the record is ever
written over: a version or extra folder that is there but not whole fails
the run. The original must be the file the catalog recorded at its arrival
(its size and `qh1`), else the run fails.

**Takein jobs** come on the item topic too, the envelope's `step`
`"takein"`, for a title the catalog takes in without a package: its
transcode refused, its transcode or package out of attempts, an admin's
word. Their step is `takein` (`PUT /api/analyze/items/{id}/steps/takein`),
and so is their guard: a finished takein is only acked. A takein has no
transcode, so no takein job is a stale handover. A package job whose
record says `takein`, and a takein job whose record says another mode, are
only acked: the catalog sends the job its record names.

**The records' contents** are the schemas repository's record logic,
`src/packager/libv2_records.py`, vendored byte for byte (the migration
writes its records with the same code, and the deletion gate is computed
from them); `tests/test_libv2_records.py` pins its hash and compares the
packager's own records against the golden ones of the same commit. To take
a new copy, copy `tools/libv2_records.py` and `tools/testdata/libv2_records/`
from the schemas repository at one commit and update the test's values.
The packager adds what only it knows: which stream of the original each
rendition was made from, and whether a subtitle's stream is for the deaf
and hard of hearing as the original's disposition says (`hearingImpaired`,
which the record logic reads as that disposition): such a subtitle is
`sdh` by `disposition` in `package.json`, its language one of the
package's `sdhSubtitleLanguages` as it is of the source's, even where the
transcoder's encode lost the flag (Matroska has none for `captions`). So
too an audio or a subtitle track whose stream is a commentary
(`commentary`) and an audio track for the blind and visually impaired
(`visualImpaired`: `visual_impaired` or `descriptions`, which Matroska has
no word for): such a track is a `commentary` or a `description` by
`disposition`, counted in the package's `commentaryTracks`,
`commentarySubtitles` and `audioDescriptionTracks` as the source's stream
is. A subtitle is forced, or for the deaf and hard of hearing, in
`package.json` as the source record reads its stream (the record logic's
own reading of the original's probe): one the source record calls forced
by its disposition, its title ("Forced") or its content (a track neither
says anything of, with a small fraction of the cues of the full track in
its language: a few lines, such as the signs and the lines in another
language) is `forced: true`, and one it calls `sdh` by its title is `sdh`
whatever title the encode kept, so the package's `forcedSubtitleLanguages`
and `sdhSubtitleLanguages` name every language of a track it carries that
the source's do. A client shows a forced subtitle in the language of the
audio it plays by itself. Only the record says so: the master's subtitle
names, flags and order are made of each stream's own disposition and
title, as before. A
subtitle made from a file that came with the
original names its copy (`fromSidecar: "sources/<sourceId>/subtitle-<n>…"`):
the file the copy was made from, or the copy itself, by its path, else a
copy of the same bytes — never by a name. No subtitle is `default` in
`package.json`, as no subtitle is DEFAULT=YES in the master: the record
forbids a forced track flagged default, which `manifest.json` uses to say
"show it by itself". A subtitle's styled original and the package's fonts
are in `package.json` as the manifest names them ("Styled subtitles and
their fonts"): a styled original by the stream its subtitle was made from,
a font by the original's attachment it was taken from
(`sourceStreamIndex`), so the package's essence has `styledSubtitles` and
`fonts` only when every styled stream and every font attachment of the
source record is carried so. What the manifest measured ("What a package says
of itself") is in `package.json` under the same names. A version's also names
the source it was made of (`sourceIds`) and keeps the transcoder's `scan` of
the original's fields as `renditions.json` has it, which the gate asks for its
count of the original's pictures.

**Finished packages** get those numbers without an encode, from the files they
have, and only when a person starts it:

```
python -m packager.finished_numbers <library root> [--items <id>,<id>] [--apply]
```

No worker, job or setting runs it. Without `--apply` it reads, says what it
would write and what it can't tell, and writes nothing. It takes a version
whose chain holds, whose state is `complete` and whose checksums aren't
pending, holds every file it reads whole to its checksum, and writes
`package.json` once more with the numbers added and nothing else changed
(`createdAt` and `durationMs` neither), then the `.complete` that names it. A
number that is there and differs, or a file that isn't the one its checksum
names, is a conflict: reported, the package left as it is, exit code 1. Each
file is put in place in one step, and a journal under
`.work/migration/package-numbers/` says beforehand what is written: a run that
is stopped leaves the old record, or one its `.complete` doesn't name, which
no reader takes for finished and the next `--apply` completes. A lock beside the
journal lets one run write at a time; on a file system without locks nothing is
written. Whether a 5.1 was copied or encoded no record of a finished package
says: the source record tells it by the stream's codec and channels, and where
that doesn't, its start is left out. Whoever keeps the hash of a version's
`package.json` or its `.complete` has to read them again.

**HEVC only.** A v2 package's video is HEVC: the original's copied, or
the transcoder's HEVC encode of it. A v0 in another codec fails the run;
a lower rung in another is left out.

**Inputs.** The transcoder's handoff in the record's `inboxDir`; else one
it left in the package store's `_inbox/<itemId>/` (`_inbox/extra-<extraId>/`)
for a transcode that finished before the layout switched; else the
original — but never while the item's transcode step says `done`: its
handoff is gone, and the run fails. The subtitle files the record names
are taken beside the original or in its source record's folder, which
keeps a copy of each that came with it: where they are once the original
is in a version folder.

**Extras** go into their title's `extras/<extraId>/` the same way, built
in `extra/` of their staging folder: `extra.json` (what the catalog took
the extra in as — a title the catalog gives none of is its kind's word —
the packager's probe of its file, and that file in `packagedFrom`, named
as the library names an original; the folder keeps no original), the
package (no
trickplay), the chain over `extra.json` and the package, one rename. Their
handover is `POST /api/extras/{id}/packaging-complete` with `layout: v2`. An
extra in place already is reported again, also when it was encoded again
since: its folder is never written over. The new handoff then stays in its
inbox (`packager.inbox.kept`), as the package in place is not made from it.

**Startup sweep.** Besides the package store, the sweep at startup walks
`<WORK_ROOT>/staging/` only — never walking the library — and removes the entries
of runs that started more than a day ago, once the original such a run
left in one is back at its arrival; one that still holds an original
stays. So does one that holds the rest of a package half added
(`packager.sweep.half_added`): it still has the `.complete` to move, and the
version folder it names holds part of a package, or can't be listed. Once
`.complete`, moved last, has moved, or that folder holds no part of a package
or is gone, the entry goes as any other; with several storages one whose
package is on the disk stays while the version folder is there. Nothing goes
before two looks say so. One an older packager left names no version folder: it
stays where its `hls/` has moved out of it. One whose `versionDir` is no path
stays too.

The sweep and a run never clear one folder at once. Each entry is looked at and
removed under a lock (`flock`) on `<WORK_ROOT>/staging` itself, and a run holds
the same one while it puts back what an earlier run left and makes its own
folder. After that its folder is young, and the sweep passes over it. The sweep
leaves an entry whose lock another keeps for two minutes. Where the share
refuses the lock, or the run is another machine's, the sweep asks once more
right before it removes the folder whether a run has begun in it, and it never
removes `version/`, `version.ended/` or the note of an original by a listing.

## Rules report

The catalog holds every movie and episode against the rules its workers
run with now, to find the packages made before a rule came (a source's
surround left out before the 5.1 companion, image subtitles before they
were carried), and knows the rules only as a worker reports them. At
startup and every ten minutes the packager reports its own, on a thread
and a client of its own:

```
PUT /api/analyze/rules/packager
{"version": "3f2a9c1", "rules": {"surroundAudio": "eac3", "surroundLayout": "5.1",
  "surroundBitrate": "448k", "surroundTracks": "shown", "preferredLanguages": [],
  "stereoAudio": "aac", "stereoBitrate": "192k", "imageSubtitles": ["pgs", "vobsub"],
  "styledSubtitles": ["ass"]}}
```

Every value is the one the process runs with: `SURROUND_AUDIO` (`off`: no
5.1 companion), the layout the companion is made in (an encode is asked
for it, and a source track of it in the target codec is copied),
`SURROUND_BITRATE` (what an encoded companion is made at;
an E-AC-3 5.1 is copied as it is), which tracks get a companion
(`shown`: those a client is offered and the default one, a commentary or
an audio description never; one the language whitelist hides gets none,
but where none of those is surround, the first surround track for the
film keeps its own, hidden, and no other — see "Audio"; a packager that
doesn't say gave one to every surround track), the languages the default
track is picked by (`PREFERRED_LANGUAGES` in its order, in lower case; `[]`
when it is unset, and then the `packager.language_whitelist` order is),
the stereo rendition's codec and bit
rate (AAC at 192k, what its encode is made with), and the
forms of image subtitles a package carries as they are, as the extraction
writes them: PGS always, VobSub where `mkvextract` and `mkvmerge` are
installed (the image has them), from a Matroska file alone. DVB and XSUB
are not carried. `styledSubtitles` are the forms of styled subtitles a
package carries as they are, with the fonts the original carries: ASS
(an SSA track is one to ffmpeg), its script beside its WebVTT copy.
`version` is the image's, `IMAGE_VERSION` (the image
build sets it to the release tag or the commit), else the package's.

A catalog older than the route answers 404 or 405: the packager says so
once (`packager.rules.unsupported`) and asks again every round. Any other
failure is logged (`packager.rules.refused`, `packager.rules.report_failed`)
and never stops the worker.

## Layout

```
src/packager/main.py        # entry point: consumer threads + FastAPI /healthz + /readyz
src/packager/config.py      # env-driven config
src/packager/events.py      # Kafka consumer factory + envelope parsing
src/packager/katalog.py     # HTTP client to the katalog API, OIDC auth
src/packager/rules.py       # the report of the rules it runs with
src/packager/worker.py      # consumer loop: one item at a time, serial packaging
src/packager/extras.py      # the extras' consumer loop: trailers and other bonus material
src/packager/renditions.py  # reads the transcoder handoff (renditions.json)
src/packager/packager.py    # ffmpeg remux + shaka-packager + trickplay + subtitles + fonts
src/packager/fonts.py       # what a font attachment is, and the names it answers to
src/packager/hls.py         # master playlist assembly + RFC 8216 bit rates
src/packager/measured.py    # what a package says of itself: starts, pictures and lines, from its files
src/packager/finished_numbers.py  # by hand: the same numbers for the finished packages of a library
src/packager/machine.py     # what fails a run and is no title's fault: a full disk, a share that is gone
src/packager/library.py     # library v2: staging, the chain, the renames into the record
src/packager/records.py     # library v2: what source.json, version.json, package.json, extra.json say
src/packager/libv2_records.py  # the schemas repository's record logic, vendored byte for byte
scripts/                    # one-off backfill / diagnostics helpers
k8s/                        # Deployment, Service, ServiceAccount, ServiceMonitor, GrafanaDashboard
Dockerfile
```

## Configuration

| Variable | Default | Description |
| --- | --- | --- |
| `KATALOG_API_URL`, `OIDC_*` | (required) | katalog API + client credentials |
| `KAFKA_BROKERS` | `kafka:9092` | Bootstrap brokers (`KAFKA_SECURITY_PROTOCOL`, `KAFKA_GROUP_ID`, `CONSUME_TOPIC`) |
| `KAFKA_TOPIC_PREFIX` | `stube.` | Tenant topic prefix of the extras' topic, `<prefix>catalog.extra.transcoded` (see [Extras](#extras)) |
| `EXTRAS_GROUP_ID` | `packager-extras` | The extras' consumer group |
| `SEGMENT_SECONDS` | `6` | Segment length when renditions.json doesn't set it |
| `SURROUND_AUDIO` | `off` | 5.1 companion codec: `eac3`, `ac3` or `off` (see "Audio"). chino-stream serves the `audio-surround` group only to clients that decode it |
| `SURROUND_BITRATE` | `448k` | Bitrate of an encoded 5.1 companion |
| `HLS_SUBTITLES` | `false` | Reference the WebVTT renditions from the master |
| `PREFERRED_LANGUAGES` | (empty) | DEFAULT=YES language order, e.g. `de,en`; empty = whitelist order. The [rules report](#rules-report) names it |
| `OLD_PACKAGE_GRACE_SECONDS` | `600` | How long a package replaced by a new one stays on disk for the requests that started on it (see "Packaging again"); keep it well above the NFS mounts' attribute cache time |
| `IMAGE_VERSION` | (the image's) | The version the [rules report](#rules-report) names; the image build sets it, empty = the package's |
| `WORK_ROOT` | `/var/lib/katalog/.work` | The library v2 work tree, on the library's share: the startup sweep clears dead runs in its `staging/` (see [Library v2](#library-v2)). A run's own paths come from its worker record |

## Local development

```bash
pip install -e '.[dev]'
pytest
```

Unit tests need nothing installed. `tests/test_package_real.py`
packages a generated clip end to end when `ffmpeg`, `ffprobe` and
shaka-packager's `packager` are on `PATH`; `tests/test_library_real.py`
does so into the library v2 tree (an HEVC clip, so ffmpeg needs
libx265). It also validates the tree it writes with the schemas
repository's `validate-library-v2.py --check-checksums` when a checkout
of it is beside this one (or `ZAENTRUM_SCHEMAS` names one) whose schemas
know the platform's additive package and extra fields, and a Python with
`jsonschema[format-nongpl]` and `referencing` can run it (this one, or
`LIBRARY_V2_PYTHON`); CI checks the schemas repository out at the commit
the vendored record logic is, and there a test that cannot validate fails
instead of skipping. `tests/test_library_modes_real.py` runs each build
mode on such a clip, a takein with `ffmpeg` and `ffprobe` alone, finds no
name the clip arrived under anywhere in the title's folder or its
handovers, and validates each tree the same way.

## Build the container

```bash
docker build -t zaentrum/packager .
```

Build and push the image to your own registry and update the image
reference in `k8s/deployment.yaml` for your environment. The deployment
expects two PVCs (read-only source media, writeable packaged output),
the `KATALOG_API_URL` / `OIDC_*` env vars wired to your katalog API and
identity provider, and `KAFKA_BROKERS` (+ optional `KAFKA_SECURITY_PROTOCOL`,
`KAFKA_GROUP_ID`, `CONSUME_TOPIC`, `KAFKA_TOPIC_PREFIX`, `EXTRAS_GROUP_ID`)
pointing at your broker. Mount the directory the catalog takes extras
from too, when it lies outside the media root ([Extras](#extras)).

## License

[MPL-2.0](LICENSE).
