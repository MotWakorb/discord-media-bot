#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for tools/reorder_episodes.py — offline. The fake Sonarr behaves like
the real one: linking deletes known subtitles and drops the release name while
the old history stays, and a rename is skipped without
an error when the name is taken.

Run from the bundle root:  python3 tests/test_reorder_episodes.py
"""
import contextlib
import io
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "docker", "skills", "home-media-bot", "scripts"), os.path.join(ROOT, "tools")]
os.environ.update(HERMES_HOME=tempfile.mkdtemp(), SONARR_URL="http://sonarr", SONARR_API_KEY="k")

import media_repair as mr
import reorder_episodes as reorder

mr.IMPORT_POLL = 0
checks = failures = 0


def check(name, cond, detail=""):
    global checks, failures
    checks += 1
    failures += not cond
    print(f"  ok  {name}" if cond else f"FAIL  {name}  {detail}")


NAMES = {1: "Past Prologue", 2: "Man Alone", 3: "Babel Tower", 4: "Captive Pursuit", 5: "Vortex Run"}


class Sonarr:
    """content: {episode: what the video really is}. Disk: {path: content}."""

    def __init__(self, content, special=True, subtitles=(), fail_at=None):
        self.episodes = [{"id": n, "seasonNumber": 1, "episodeNumber": n, "title": t, "episodeFileId": 0, "hasFile": False}
                         for n, t in NAMES.items()]
        if special:
            self.episodes.append({"id": 90, "seasonNumber": 0, "episodeNumber": 1, "title": "Behind Scenes",
                                  "episodeFileId": 0, "hasFile": False})
        self.files, self.disk, self.next, self.links, self.fail_at = {}, {}, 100, 0, fail_at
        for number, really in content.items():
            self.add(number, f"S01E{number:02d}.mkv", f"Show.S01E{number:02d}.{NAMES[really].replace(' ', '.')}.720p")
            self.disk[f"S01E{number:02d}.mkv"] = really
        self.history = [{"eventType": "downloadFolderImported", "episodeId": e["id"], "date": "1", "data": {
            "fileId": str(e["episodeFileId"])}, "sourceTitle": self.files[e["episodeFileId"]]["sceneName"]}
            for e in self.episodes if e["hasFile"]]
        self.subtitles = {self.at(n)["episodeFileId"] for n in subtitles}
        self.deleted_subtitles = 0
        self.unreadable = False

    def at(self, number):
        return next(e for e in self.episodes if e["id"] == number)

    def add(self, number, path, scene):
        self.next += 1
        self.files[self.next] = {"id": self.next, "relativePath": path, "path": path, "sceneName": scene, "quality": {}}
        self.at(number).update(episodeFileId=self.next, hasFile=True)

    def wanted(self, file_id):
        episode = next(e for e in self.episodes if e["episodeFileId"] == file_id)
        return f"S{episode['seasonNumber']:02d}E{episode['episodeNumber']:02d}.mkv"

    def get(self, _base, _key, path, params=None, timeout=0):
        return {"series": lambda: [{"id": 1, "title": "Show"}], "config/mediamanagement": lambda: {"recycleBin": ""},
                "episode": lambda: [dict(e) for e in self.episodes], "episodefile": lambda: [dict(f) for f in self.files.values()],
                "history/series": lambda: self.history, "rename": lambda: [{"episodeFileId": n} for n, f in self.files.items()
                                                                 if f["relativePath"] != self.wanted(n)],
                "filesystem": lambda: {"files": [] if self.unreadable else [{"name": n} for n in self.disk] + [
                    {"name": f["path"][:-4] + end} for f in self.files.values() for end in (".nfo", "-thumb.jpg")] + [
                    {"name": self.files[n]["path"][:-4] + ".en.srt"} for n in self.subtitles if n in self.files]},
                "command/1": lambda: {"status": "completed"},
                }[path]()  # a path the real Sonarr does not have must fail here

    def request(self, _base, _key, _method, _path, body=None, **_kw):
        if body["name"] == "ManualImport":
            self.links += 1
            if self.links == self.fail_at:
                return 201, {"id": 1}
            item = body["files"][0]
            old = next(n for n, f in self.files.items() if f["path"] == item["path"])
            self.files.pop(old)
            self.deleted_subtitles += old in self.subtitles
            for e in self.episodes:
                if e["episodeFileId"] == old:
                    e.update(episodeFileId=0, hasFile=False)
            self.add(item["episodeIds"][0], item["path"], None)
        else:
            for number in body["files"]:
                name = self.wanted(number)
                if name not in self.disk:
                    self.disk[name] = self.disk.pop(self.files[number]["path"])
                    self.files[number].update(path=name, relativePath=name)
        return 201, {"id": 1}


def run(world, *args):
    mr.api_get, mr.api_request = world.get, world.request
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = reorder.main(mr, [*args, "show"])
    return code, out.getvalue()


def disk(world):
    return {k: v for k, v in sorted(world.disk.items())}


right = {f"S01E{n:02d}.mkv": n for n in NAMES}
swap = {1: 2, 2: 1, 3: 3, 4: 4, 5: 5}
world = Sonarr(swap)
code, out = run(world)
check("the plan changes nothing", code == 0 and world.links == 0 and "PLAN ONLY" in out and "2 misfiled, 3 step(s)" in out, out)
code, out = run(world, "--apply")
check("a swap: every name on disk holds the right video", code == 0 and disk(world) == right and "still misfiled by name: 0" in out, out)
done = world.links
code, out = run(world, "--apply")
check("running it again moves nothing back", world.links == done and disk(world) == right and "0 misfiled" in out, out)
check("the parking place is empty again", not world.at(90)["hasFile"])
world = Sonarr({1: 2, 2: 3, 3: 1, 4: 5, 5: 4})
code, out = run(world, "--apply")
check("a ring of three and a swap", disk(world) == right, (out, world.disk))
world = Sonarr({1: 2, 2: 3, 4: 4})
code, out = run(world, "--apply")
check("a chain into an empty place needs no parking", disk(world) == {"S01E02.mkv": 2, "S01E03.mkv": 3, "S01E04.mkv": 4}
      and "parked" not in out, out)
world = Sonarr({1: 2, 2: 3, 3: 3})
code, out = run(world, "--apply")
check("a duplicate at the end holds the whole chain", world.links == 0 and out.count("STAYS") == 2
      and "HELD by Show.S01E03.Babel.Tower.720p" in out, out)
world = Sonarr({1: 3, 2: 3})
code, out = run(world, "--apply")
check("two files for one place: neither", world.links == 0 and "another file belongs in the same place" in out, out)
world = Sonarr(swap, subtitles=(1,))
code, out = run(world, "--apply")
check("subtitles are never lost", world.links == 0 and world.deleted_subtitles == 0 and "would delete: S01E01.en.srt" in out, out)
world = Sonarr(swap)
world.unreadable = True
code, out = run(world, "--apply")
check("a folder that cannot be read: nothing moves", world.links == 0 and "could not be read" in out, out)
world = Sonarr(swap, special=False)
code, out = run(world, "--apply")
check("nowhere to park: left alone", world.links == 0 and "to park in" in out, out)
world = Sonarr(swap, fail_at=2)
code, out = run(world, "--apply")
check("stops at a failed step and says so", code == 1 and "STOPPED" in out and world.links == 2, out)
code, out = run(Sonarr(swap), "--skip", "s01e01")
check("a skipped file stays, and what waits for it", "1 misfiled, 0 step(s), 1 staying" in out, out)

world = Sonarr({1: 2, 2: 3, 3: 1})
world.files[world.at(3)["episodeFileId"]]["sceneName"] = "Show.S01E03.Unclear.Words.720p"
world.history = []
code, out = run(world)
check("one unrecognised file blocks a ring", "0 step(s), 2 staying" in out, out)
code, out = run(world, "--move", "s01e03=s01e01")
check("told where it belongs, the plan is complete", "3 misfiled, 4 step(s), 0 staying" in out and world.links == 0
      and "Unclear.Words.720p (you said so)" in out, out)
code, out = run(world, "--apply", "--move", "s01e03=s01e01")
check("and carried out", code == 0 and disk(world) == {"S01E01.mkv": 1, "S01E02.mkv": 2, "S01E03.mkv": 3}, (out, world.disk))
world = Sonarr({1: 1})
for move, words in (("S01E02=S01E03", "no single file"), ("S01E01=S09E09", "no such place")):
    code, out = run(world, "--apply", "--move", move)
    check(f"ignored: {move}", world.links == 0 and words in out, out)
check("a malformed move is refused", run(world, "--apply", "--move", "S01E01")[0] == 2 and world.links == 0)

print()
print(f"{checks - failures}/{checks} checks passed")
sys.exit(1 if failures else 0)
