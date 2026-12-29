#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for tools/delete_duplicate.py — offline.

Run from the bundle root:  python3 tests/test_delete_duplicate.py
"""
import contextlib
import io
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "docker", "skills", "home-media-bot", "scripts"), os.path.join(ROOT, "tools")]
os.environ.update(HERMES_HOME=tempfile.mkdtemp(), SONARR_URL="http://sonarr", SONARR_API_KEY="k")

import delete_duplicate as dup
import media_repair as mr

checks = failures = 0


def check(name, cond, detail=""):
    global checks, failures
    checks += 1
    failures += not cond
    print(f"  ok  {name}" if cond else f"FAIL  {name}  {detail}")


class Sonarr:
    def __init__(self, broken=False):
        self.broken, self.calls, self.history = broken, [], []
        titles = {1: "Big Dark", 2: "Dental Hyjinks", 3: "Learning Curve", 4: "Jetrel Returns", 5: "Double Part", 6: "Double Part Two"}
        self.episodes = [{"id": n, "seasonNumber": 1, "episodeNumber": n, "title": t,
                          "episodeFileId": {6: 15}.get(n, 10 + n)} for n, t in titles.items()]
        scenes = {1: "Show.S01E01.Dental.Hyjinks.720p", 2: "Show.S01E02.Dental.Hyjinks.1080p", 3: None,
                  4: "Show.S01E04.Learning.Curve.720p", 5: "Show.S01E05.720p"}
        self.files = {10 + n: {"id": 10 + n, "seriesId": 7, "path": f"/tv/{n}.mkv", "size": 1048576, "sceneName": s}
                      for n, s in scenes.items()}

    def get(self, _base, _key, path, params=None, timeout=0):
        return {"series": [{"id": 7, "title": "Show"}], "episode": self.episodes, "episodefile": list(self.files.values()),
                "history/series": self.history}[path]

    def request(self, _base, _key, method, path, **_kw):
        self.calls.append((method, path))
        if self.broken:
            raise mr.ApiError("HTTP 409")
        self.files.pop(int(path.rsplit("/", 1)[1]))
        return 200, None


def run(world, *args, answer="delete"):
    mr.api_get, mr.api_request = world.get, world.request
    out = io.StringIO()

    def ask(_prompt):
        if answer is None:
            raise EOFError
        return answer

    with contextlib.redirect_stdout(out):
        code = dup.main(mr, list(args), ask)
    return code, out.getvalue()


world = Sonarr()
code, out = run(world, "show", "s01e01", "S01E02")
check("deletes exactly the one asked for", code == 0 and world.calls == [("DELETE", "episodefile/11")] and "deleted" in out, out)
check("shows path, size and release first", "/tv/1.mkv" in out and "1 MB" in out and "Show.S01E02.Dental.Hyjinks" in out, out)
world = Sonarr()
code, out = run(world, "Show", "S01E03", "S01E04")
check("a file without a release goes by its place", world.calls == [("DELETE", "episodefile/13")], out)
world = Sonarr()
world.files[11]["sceneName"] = None
stale = {"eventType": "downloadFolderImported", "sourceTitle": "Show S1E01 - Dental Hyjinks", "data": {"fileId": "4"}}
world.history = [stale]
code, out = run(world, "Show", "S01E01", "S01E02")
check("history of an earlier file proves nothing", code == 1 and world.calls == [], out)
world.history = [dict(stale, data={"fileId": "11"})]
code, out = run(world, "Show", "S01E01", "S01E02")
check("history of this file does", code == 0 and world.calls == [("DELETE", "episodefile/11")], out)
for answer in ("", "y", "yes", None):
    world = Sonarr()
    code, out = run(world, "Show", "S01E01", "S01E02", answer=answer)
    check(f"answer {answer!r} deletes nothing", world.calls == [] and "skipped" in out, out)
for name, args, words in (("different episodes", ("Show", "S01E01", "S01E03"), "not the same episode"),
                          ("the same file", ("Show", "S01E02", "S01E02"), "same file"),
                          ("a double episode", ("Show", "S01E05", "S01E02"), "several episodes"),
                          ("no such episode", ("Show", "S09E09", "S01E02"), "has no file"),
                          ("no such show", ("Nope", "S01E01", "S01E02"), "found 0 shows")):
    world = Sonarr()
    code, out = run(world, *args)
    check(f"refused: {name}", code == 1 and world.calls == [] and words in out, out)
code, out = run(Sonarr(broken=True), "Show", "S01E01", "S01E02")
check("a failed delete is not called deleted", code == 1 and "NOT confirmed" in out, out)
world = Sonarr()
code, out = run(world, "Nope", "S01E01", "S01E02", "Show", "S01E01", "S01E02")
check("one refusal does not stop the next", code == 1 and len(world.calls) == 1, out)

print()
print(f"{checks - failures}/{checks} checks passed")
sys.exit(1 if failures else 0)
