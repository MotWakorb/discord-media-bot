#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for media_emby.py — read-only Emby library lookup.

Covers:
  * section discovery only searches tvshows/movies collections
  * search passes Fields=ProductionYear (the year:None lesson) + Series,Movie
  * series lines: section, title, year, season counts, Specials detection
  * movie lines, no-match message, not-configured message
  * API errors exit 1 with a clean message; query cap; empty query usage

Fixtures mirror the live library probe of 2026-12-27 (Clone Wars, Emby 4.10.3).

Run from the bundle root:  python3 tests/test_media_emby.py
"""
import contextlib
import importlib.util
import io
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.normpath(os.path.join(HERE, "..", "docker", "skills",
                                        "home-media-bot", "scripts"))
MOD_PATH = os.path.join(SCRIPTS, "media_emby.py")

SECTION_ROWS = [
    {"Name": "Movies", "CollectionType": "movies", "ItemId": 5},
    {"Name": "Movies - Leaving Soon", "CollectionType": "movies",
     "ItemId": 21293483},
    {"Name": "Recordings", "CollectionType": None, "ItemId": 100945},
    {"Name": "TV - Leaving Soon", "CollectionType": "tvshows",
     "ItemId": 24647267},
    {"Name": "TV Shows", "CollectionType": "tvshows", "ItemId": 3},
    {"Name": "Collections", "CollectionType": "boxsets", "ItemId": 4301865},
    {"Name": "Playlists", "CollectionType": "playlists", "ItemId": 9583339},
]
SERIES = {"Type": "Series", "Name": "Star Wars: Clone Wars",
          "ProductionYear": 2003, "Id": 36756472}
SEASONS = [{"IndexNumber": 1, "Name": "Season 1"},
           {"IndexNumber": 2, "Name": "Season 2"},
           {"IndexNumber": 3, "Name": "Season 3"}]
EPISODES = [{"ParentIndexNumber": s, "IndexNumber": i}
            for s, count in ((1, 10), (2, 10), (3, 5))
            for i in range(1, count + 1)]

_checks = 0
_failures = []


def check(name, cond, detail=""):
    global _checks
    _checks += 1
    if cond:
        print(f"  ok  {name}")
    else:
        _failures.append(name)
        print(f"  FAIL {name} {detail}")


def load_module():
    spec = importlib.util.spec_from_file_location("media_emby", MOD_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeEmby:
    """Stand-in for emby_get: routes by path + IncludeItemTypes."""

    def __init__(self, mod):
        self.mod = mod
        self.calls = []
        self.series = [dict(SERIES)]
        self.seasons = [dict(s) for s in SEASONS]
        self.episodes = [dict(e) for e in EPISODES]
        self.movie = None
        self.fail_on = ""   # "", "sections", "search", "seasons", "episodes"
        self.total_override = None

    def __call__(self, base, key, path, params=None):
        self.calls.append((path, params))
        if path == "/emby/Library/VirtualFolders":
            if self.fail_on == "sections":
                raise self.mod.ApiError("cannot reach the Emby server (test)")
            return [dict(row) for row in SECTION_ROWS]
        if path == "/emby/Items":
            params = params or {}
            itypes = params.get("IncludeItemTypes", "")
            pid = params.get("ParentId")
            if itypes == "Season":
                if self.fail_on == "seasons":
                    raise self.mod.ApiError("boom (test)")
                return {"TotalRecordCount": len(self.seasons),
                        "Items": self.seasons}
            if itypes == "Episode":
                if self.fail_on == "episodes":
                    raise self.mod.ApiError("boom (test)")
                total = (self.total_override if self.total_override is not None
                         else len(self.episodes))
                return {"TotalRecordCount": total, "Items": self.episodes}
            if itypes == "Series,Movie":
                if self.fail_on == "search":
                    raise self.mod.ApiError("boom (test)")
                items = []
                if pid == 3:
                    items.extend(self.series)
                if pid == 5 and self.movie:
                    items.append(self.movie)
                return {"TotalRecordCount": len(items), "Items": items}
        return {"TotalRecordCount": 0, "Items": []}


def run_lookup(mod, fake, query="Clone Wars"):
    mod.emby_get = fake
    os.environ["EMBY_URL"] = "http://emby.test:8096"
    os.environ["EMBY_API_KEY"] = "***"
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = mod.cmd_lookup(query)
    return code, buf.getvalue()


def main():
    print("== series lookup (the live Clone Wars shape) ==")
    mod = load_module()
    fake = FakeEmby(mod)
    code, out = run_lookup(mod, fake)
    check("exit 0", code == 0, f"code={code}")
    check("section named", "TV Shows" in out, out)
    check("title with year", "Star Wars: Clone Wars (2003)" in out, out)
    check("season counts",
          "Season 1 (10)" in out and "Season 2 (10)" in out
          and "Season 3 (5)" in out, out)
    check("episode total", "25 episode(s)" in out, out)
    check("no-Specials reported", "No Specials season." in out, out)

    print("== search parameters ==")
    search_calls = [(p, q) for p, q in fake.calls
                    if q and q.get("IncludeItemTypes") == "Series,Movie"]
    check("search per tv/movies section only",
          {q.get("ParentId") for _, q in search_calls}
          == {3, 5, 21293483, 24647267},
          str([q.get("ParentId") for _, q in search_calls]))
    check("Fields carries ProductionYear",
          all(q.get("Fields") == "ProductionYear" for _, q in search_calls))
    check("SearchTerm is the query",
          all(q.get("SearchTerm") == "Clone Wars" for _, q in search_calls))
    check("Recursive true",
          all(q.get("Recursive") == "true" for _, q in search_calls))

    print("== specials season ==")
    mod = load_module()
    fake = FakeEmby(mod)
    fake.seasons.append({"IndexNumber": 0, "Name": "Specials"})
    fake.episodes.extend([{"ParentIndexNumber": 0, "IndexNumber": 1},
                          {"ParentIndexNumber": 0, "IndexNumber": 2}])
    code, out = run_lookup(mod, fake)
    check("Specials counted", "Specials (2)" in out, out)
    check("no 'No Specials' claim when present",
          "No Specials season." not in out, out)

    print("== movie match ==")
    mod = load_module()
    fake = FakeEmby(mod)
    fake.movie = {"Type": "Movie", "Name": "Some Movie",
                  "ProductionYear": 1977, "Id": 99}
    code, out = run_lookup(mod, fake, query="Some Movie")
    check("movie line", "Movies — Some Movie (1977)" in out, out)

    print("== edge cases ==")
    mod = load_module()
    fake = FakeEmby(mod)
    fake.series = []
    code, out = run_lookup(mod, fake)
    check("no match -> friendly message", "No Emby results" in out, out)
    check("no match exit 0", code == 0)

    mod = load_module()
    fake = FakeEmby(mod)
    os.environ.pop("EMBY_URL", None)
    os.environ.pop("EMBY_API_KEY", None)
    mod.emby_get = fake
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = mod.cmd_lookup("Clone Wars")
    check("not configured -> message", "not configured" in buf.getvalue(),
          buf.getvalue())
    check("not configured exit 0", code == 0)

    mod = load_module()
    fake = FakeEmby(mod)
    fake.fail_on = "search"
    code, out = run_lookup(mod, fake)
    check("API error -> exit 1", code == 1, f"code={code}")
    check("API error reported cleanly", "Emby lookup failed" in out, out)

    mod = load_module()
    fake = FakeEmby(mod)
    fake.fail_on = "seasons"
    code, out = run_lookup(mod, fake)
    check("season detail failure degrades line",
          "season details unavailable" in out and code == 0, out)

    mod = load_module()
    fake = FakeEmby(mod)
    run_lookup(mod, fake, query="x" * 200)
    terms = [q.get("SearchTerm") for _, q in fake.calls
             if q and q.get("SearchTerm")]
    check("query capped at 80",
          bool(terms) and max(len(t) for t in terms) == 80,
          str([len(t) for t in terms]))

    mod = load_module()
    fake = FakeEmby(mod)
    mod.emby_get = fake
    os.environ["EMBY_URL"] = "http://emby.test:8096"
    os.environ["EMBY_API_KEY"] = "***"
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = mod.cmd_lookup("   ")
    check("empty query -> usage, exit 2",
          code == 2 and "usage" in buf.getvalue(), buf.getvalue())

    mod = load_module()
    fake = FakeEmby(mod)
    fake.total_override = 999
    code, out = run_lookup(mod, fake)
    check("total from TotalRecordCount", "999 episode(s)" in out, out)

    print(f"\n{_checks - len(_failures)}/{_checks} checks passed")
    if _failures:
        print("FAILURES:", _failures)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())