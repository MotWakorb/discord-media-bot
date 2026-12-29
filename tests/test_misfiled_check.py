#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for tools/misfiled_check.py — offline.

Run from the bundle root:  python3 tests/test_misfiled_check.py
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
import misfiled_check as mis

checks = failures = 0


def check(name, cond, detail=""):
    global checks, failures
    checks += 1
    failures += not cond
    print(f"  ok  {name}" if cond else f"FAIL  {name}  {detail}")


def episode(number, title, file=0):
    return {"id": number, "seasonNumber": 1, "episodeNumber": number, "title": title,
            "episodeFileId": file, "hasFile": bool(file)}


SHOWS = {
    1: ("Shifted", [episode(1, "Lost City", 1), episode(2, "Golden Owl", 2), episode(3, "Snake Kings"), episode(4, "Home", 3)],
        {1: "Show.S01E01.Lost.City.720p", 2: "Show.S01E02.Snake.Kings.720p", 3: "Show.S01E04.720p"}),
    2: ("Fine", [episode(1, "One Thing", 1), episode(2, "Two Things", 2)], {1: "Show.S01E01.One.Thing.720p", 2: None}),
    3: ("Nameless", [episode(1, "Some Title", 1)], {1: "Show.S01E01.720p"}),
    4: ("One Word", [episode(1, "Away Game", 1), episode(2, "Home")], {1: "Show.S01E01.Home.720p"}),
    5: ("Double", [episode(1, "Part Alpha", 1), episode(2, "Part Beta", 1)], {1: "Show.S01E01E02.Part.Beta.720p"}),
    6: ("Broken", [], {}),
    7: ("Empty", [], {}),
}


def api_get(_base, _key, path, params=None, timeout=0):
    if path == "series":
        return [{"id": n, "title": t, "useSceneNumbering": n == 1, "statistics": {"episodeFileCount": 0 if n == 7 else 1}}
                for n, (t, _e, _f) in SHOWS.items()]
    number = params["seriesId"]
    if number == 6:
        raise mr.ApiError("HTTP 500")
    assert number != 7, "a show without files is not worth a request"
    _title, episodes, files = SHOWS[number]
    return {"episode": episodes, "episodefile": [{"id": n, "sceneName": s} for n, s in files.items()],
            "history/series": [{"eventType": "downloadFolderImported", "episodeId": 2, "date": "1",
                                "sourceTitle": "Show.S01E02.Two.Things.720p", "data": {"fileId": "2"}},
                               {"eventType": "downloadFolderImported", "episodeId": 1, "date": "0", "sourceTitle":
                                "Show.S01E01.An.Older.File.720p", "data": {"fileId": "999"}}]}[path]


def no_writes(*_args, **_kw):
    raise AssertionError("this tool must not write")


mr.api_get, mr.api_request = api_get, no_writes
out = io.StringIO()
with contextlib.redirect_stdout(out):
    code = mis.main(mr)
out = out.getvalue()
check("the misfiled one", "Shifted: 1 likely, 0 possible, of 2 checked (translated numbers: yes)" in out and
      "LIKELY   S01E02 Golden Owl -> S01E03 Snake Kings (missing)" in out, out)
check("a one-word title is only possible", "POSSIBLE S01E01 Away Game -> S01E02 Home" in out, out)
check("right ones are not listed, also when known from history", "\nFine:" not in out and "\nDouble:" not in out, out)
check("what could not be judged is said", "5 files checked, 1 likely misfiled; 3 files could not be judged" in out, out)
check("shows that are blind spots", "no file could be judged: 2: Nameless, Double" in out
      or "no file could be judged: 2: Double, Nameless" in out, out)
check("an unreadable show is reported", code == 1 and "could not be read: Broken" in out, out)

print()
print(f"{checks - failures}/{checks} checks passed")
sys.exit(1 if failures else 0)
