#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for media_watchable.py — offline, fakes both API layers.

Run from the bundle root:  python3 tests/test_media_watchable.py

Fakes replace mc.api_get (Sonarr/Radarr) and me.emby_get (Emby) so every
verdict path is exercised without a network: ready, drift, downloading,
Emby-only, franchise lookup, per-service degradation, caps, and config
handling.
"""
import contextlib
import importlib.util
import io
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(ROOT, "docker", "skills", "home-media-bot", "scripts")
sys.path.insert(0, SCRIPTS)

spec = importlib.util.spec_from_file_location(
    "media_watchable", os.path.join(SCRIPTS, "media_watchable.py"))
mw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mw)
mc = mw.mc
me = mw.me

ENV_KEYS = ("SONARR_URL", "SONARR_API_KEY", "RADARR_URL", "RADARR_API_KEY",
            "EMBY_URL", "EMBY_API_KEY")
DEFAULT_ENV = {
    "SONARR_URL": "http://sonarr.test", "SONARR_API_KEY": "***",
    "RADARR_URL": "http://radarr.test", "RADARR_API_KEY": "***",
    "EMBY_URL": "http://emby.test", "EMBY_API_KEY": "***",
}

checks = 0
failures = 0


def check(name, cond, detail=""):
    global checks, failures
    checks += 1
    if cond:
        print(f"  ok  {name}")
    else:
        failures += 1
        print(f"FAIL  {name}  {detail}")


def setup_env(**overrides):
    for k in ENV_KEYS:
        os.environ.pop(k, None)
    os.environ.update(DEFAULT_ENV)
    os.environ.update(overrides)


class FakeSR:
    """Stands in for mc.api_get; routes by service (base url) + path."""

    def __init__(self, movies=None, series=None, episodes=None,
                 movie_lookup=None, series_lookup=None, raise_on=()):
        self.movies = movies or []
        self.series = series or []
        self.episodes = episodes or {}
        self.movie_lookup = movie_lookup or []
        self.series_lookup = series_lookup or []
        self.raise_on = set(raise_on)
        self.calls = []

    def __call__(self, base, key, path, params=None):
        self.calls.append((base, path, params))
        service = "radarr" if "radarr" in str(base) else "sonarr"
        if service in self.raise_on or path in self.raise_on:
            raise mc.ApiError("fake failure")
        if path == "movie":
            return self.movies
        if path == "series":
            return self.series
        if path == "movie/lookup":
            return self.movie_lookup
        if path == "series/lookup":
            return self.series_lookup
        if path == "episode":
            sid = (params or {}).get("seriesId")
            return self.episodes.get(sid, [])
        raise AssertionError(f"unexpected path {path}")


class FakeEmby:
    """Stands in for me.emby_get; server-side SearchTerm substring filter."""

    def __init__(self, sections=None, items=None):
        self.sections = sections or []
        self.items = items or {}

    def __call__(self, base, key, path, params=None):
        if path == "/emby/Library/VirtualFolders":
            return self.sections
        if path == "/emby/Items":
            params = params or {}
            pid = params.get("ParentId")
            term = (params.get("SearchTerm") or "").casefold()
            hits = [item for item in self.items.get(pid, [])
                    if not term or term in (item.get("Name") or "").casefold()]
            return {"Items": hits, "TotalRecordCount": len(hits)}
        raise AssertionError(f"unexpected path {path}")


class BadEmby:
    def __call__(self, base, key, path, params=None):
        raise me.ApiError("boom")


def use_fakes(sr=None, emby=None):
    mw.mc.api_get = sr if sr is not None else FakeSR()
    mw.me.emby_get = emby if emby is not None else FakeEmby()


def run_check(query):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = mw.cmd_check(query)
    return code, out.getvalue(), err.getvalue()


MOVIES_SECTION = {"Name": "Movies", "CollectionType": "movies", "ItemId": 50}
TV_SECTION = {"Name": "TV Shows", "CollectionType": "tvshows", "ItemId": 30}


# ------------------------------------------------------------ join keys

print("== join keys ==")
check("punctuation ignored",
      mw._join_key("Star Wars: Clone Wars") == mw._join_key("Star Wars Clone Wars"))
check("whitespace collapsed",
      mw._join_key("A  Charlie   Brown") == mw._join_key("A Charlie Brown"))
check("drift marker constant", mw.DRIFT_MARK == "NOT on Emby")


# ------------------------------------------------------------ ready movie

print("== ready movie ==")
setup_env()
use_fakes(
    sr=FakeSR(movies=[{"id": 1, "title": "A Charlie Brown Christmas",
                       "year": 1965, "hasFile": True, "tmdbId": 10}]),
    emby=FakeEmby([MOVIES_SECTION],
                  {50: [{"Name": "A Charlie Brown Christmas",
                         "ProductionYear": 1965, "Id": 900}]}))
code, out, err = run_check("Charlie Brown")
check("exit 0", code == 0, str(code))
check("header quotes the query", 'Watchable check for "Charlie Brown":' in out)
check("ready line", "✅ A Charlie Brown Christmas (1965)" in out, out)
check("service named", "downloaded (Radarr)" in out, out)
check("emby section named", "and on Emby: Movies" in out, out)


# ------------------------------------------------------------ ready series

print("== ready series ==")
setup_env()
use_fakes(
    sr=FakeSR(
        series=[{"id": 7, "title": "Severance", "year": 2022,
                 "hasFile": False, "tvdbId": 77}],
        episodes={7: [{"hasFile": True}] * 10}),
    emby=FakeEmby([TV_SECTION],
                  {30: [{"Name": "Severance", "ProductionYear": 2022,
                         "Id": 901}]}))
code, out, err = run_check("Severance")
check("exit 0", code == 0, str(code))
check("series ready line", "✅ Severance (2022)" in out, out)
check("sonarr named", "downloaded (Sonarr)" in out, out)
check("tv section named", "and on Emby: TV Shows" in out, out)


# ------------------------------------------------------------ drift

print("== downloaded but not on emby ==")
setup_env()
use_fakes(
    sr=FakeSR(movies=[{"id": 2, "title": "Some Movie", "year": 2024,
                       "hasFile": True}]),
    emby=FakeEmby([MOVIES_SECTION], {}))
code, out, err = run_check("Some Movie")
check("drift line", "⚠️ Some Movie (2024)" in out, out)
check("drift marker", mw.DRIFT_MARK in out, out)
check("drift explains", "may not have scanned it yet" in out, out)
check("drift is not an error exit", code == 0, str(code))


# ------------------------------------------------------------ downloading

print("== incomplete series ==")
setup_env()
use_fakes(
    sr=FakeSR(series=[{"id": 8, "title": "Partial Show", "year": 2025}],
              episodes={8: [{"hasFile": True}] * 8 + [{"hasFile": False}] * 2}))
code, out, err = run_check("Partial Show")
check("incomplete line", "⏳ Partial Show (2025)" in out, out)
check("episode progress",
      "not fully downloaded yet (8/10 episodes have files)" in out, out)
check("no active-download claim",
      "still downloading" not in out, out)
check("no false drift", mw.DRIFT_MARK not in out, out)

setup_env()
use_fakes(
    sr=FakeSR(series=[{"id": 8, "title": "Partial Show", "year": 2025}],
              episodes={8: [{"hasFile": True}] * 8 + [{"hasFile": False}] * 2}),
    emby=FakeEmby([TV_SECTION],
                  {30: [{"Name": "Partial Show", "ProductionYear": 2025}]}))
code, out, err = run_check("Partial Show")
check("downloading with partial emby",
      "Emby already lists it: TV Shows" in out, out)


# ------------------------------------------------------------ emby only

print("== on emby only ==")
setup_env()
use_fakes(
    emby=FakeEmby([MOVIES_SECTION],
                  {50: [{"Name": "Orphan Film", "ProductionYear": 2020}]}))
code, out, err = run_check("Orphan Film")
check("emby-only line", "ℹ️ Orphan Film (2020)" in out, out)
check("emby-only wording",
      "on Emby (Movies) but not on the download servers" in out, out)
check("exit 0", code == 0, str(code))


# ------------------------------------------------------------ nothing found

print("== nothing found ==")
setup_env()
use_fakes()
code, out, err = run_check("xyzzy no such title")
check("nothing found message", "Nothing found for" in out, out)
check("exit 0", code == 0, str(code))


# ------------------------------------------------------------ franchise

print("== franchise lookup ==")
setup_env()
sr = FakeSR(
    movies=[{"id": 5, "title": "Return of the Jedi", "year": 1983,
             "hasFile": True, "tmdbId": 123}],
    movie_lookup=[{"tmdbId": 123, "title": "Star Wars"}])
use_fakes(sr=sr, emby=FakeEmby([MOVIES_SECTION], {}))
code, out, err = run_check("star wars")
check("lookup endpoint called",
      any(p == "movie/lookup" for _b, p, _q in sr.calls), str(sr.calls))
check("franchise row included", "Return of the Jedi (1983)" in out, out)
check("franchise row drifts honestly", mw.DRIFT_MARK in out, out)
check("exit 0", code == 0, str(code))


# ------------------------------------------------------------ episode data unavailable

print("== episode data unavailable ==")
setup_env()
use_fakes(
    sr=FakeSR(series=[{"id": 9, "title": "Mystery Show", "year": 2026}],
              raise_on={"episode"}))
code, out, err = run_check("Mystery Show")
check("honest note", "episode data unavailable" in out, out)
check("downloading flag", "⏳ Mystery Show" in out, out)
check("still exit 0", code == 0, str(code))


# ------------------------------------------------------------ radarr down

print("== radarr unreachable ==")
setup_env()
use_fakes(
    sr=FakeSR(
        series=[{"id": 7, "title": "Severance", "year": 2022}],
        episodes={7: [{"hasFile": True}] * 10},
        raise_on={"radarr"}),
    emby=FakeEmby([TV_SECTION],
                  {30: [{"Name": "Severance", "ProductionYear": 2022}]}))
code, out, err = run_check("Severance")
check("radarr error on stderr", "[radarr] error" in err, err)
check("sonarr result still reported", "✅ Severance (2022)" in out, out)
check("exit 1 on partial failure", code == 1, str(code))


# ------------------------------------------------------------ emby down

print("== emby unreachable ==")
setup_env()
use_fakes(
    sr=FakeSR(movies=[{"id": 3, "title": "Offline Check", "year": 2023,
                       "hasFile": True}]),
    emby=BadEmby())
code, out, err = run_check("Offline Check")
check("emby error on stderr", "[emby] error" in err, err)
check("degradation note", "(The Emby check failed" in out, out)
check("no false drift when emby unchecked",
      mw.DRIFT_MARK not in out and "Emby check unavailable" in out, out)
check("exit 1", code == 1, str(code))


# ------------------------------------------------------------ emby unconfigured

print("== emby not configured ==")
setup_env(EMBY_URL="", EMBY_API_KEY="")
use_fakes(sr=FakeSR(movies=[{"id": 4, "title": "No Emby Config",
                             "year": 2021, "hasFile": True}]))
code, out, err = run_check("No Emby Config")
check("unavailable wording", "Emby check unavailable" in out, out)
check("unconfigured note", "(Emby is not configured" in out, out)
check("no false drift", mw.DRIFT_MARK not in out, out)
check("exit 0", code == 0, str(code))


# ------------------------------------------------------------ query handling

print("== query handling ==")
setup_env()
use_fakes()
long_q = "x" * 100
code, out, err = run_check(long_q)
check("query truncated to 80", f'"{long_q[:80]}"' in out, out)
check("truncated run exits cleanly", code in (0, 1), str(code))
code, out, err = run_check("   ")
check("empty query is a usage error", code == 2, str(code))
check("usage printed", "usage" in out.lower(), out)


# ------------------------------------------------------------ caps

print("== caps ==")
setup_env()
use_fakes(sr=FakeSR(movies=[{"id": i, "title": f"movie {i}", "year": 2000,
                             "hasFile": True} for i in range(1, 13)]))
code, out, err = run_check("movie")
check("download side capped at 10", out.count(mw.DRIFT_MARK) == 10,
      str(out.count(mw.DRIFT_MARK)))
check("header present", "Watchable check for" in out)

setup_env()
use_fakes(emby=FakeEmby(
    [MOVIES_SECTION],
    {50: [{"Name": f"Only Film {i}", "ProductionYear": 2020}
          for i in range(1, 8)]}))
code, out, err = run_check("Only Film")
check("emby-only capped at 5", out.count("ℹ️") == 5, str(out.count("ℹ️")))
check("overflow counted", "… and 2 more Emby-only match(es)" in out, out)


# ------------------------------------------------------------ multi-section

print("== multi-section link ==")
setup_env()
LEAVING = {"Name": "Movies - Leaving Soon", "CollectionType": "movies",
           "ItemId": 21293483}
use_fakes(
    sr=FakeSR(movies=[{"id": 6, "title": "Shared Film", "year": 2019,
                       "hasFile": True}]),
    emby=FakeEmby(
        [MOVIES_SECTION, LEAVING],
        {50: [{"Name": "Shared Film", "ProductionYear": 2019}],
         21293483: [{"Name": "Shared Film", "ProductionYear": 2019}]}))
code, out, err = run_check("Shared Film")
check("both sections listed",
      "on Emby: Movies, Movies - Leaving Soon" in out, out)


# ------------------------------------------------------------ both services

print("== both services ==")
setup_env()
sr = FakeSR(
    movies=[{"id": 11, "title": "Ready Movie", "year": 2018, "hasFile": True}],
    series=[{"id": 12, "title": "Ready Show", "year": 2017}],
    episodes={12: [{"hasFile": True}] * 3})
use_fakes(sr=sr, emby=FakeEmby(
    [MOVIES_SECTION, TV_SECTION],
    {50: [{"Name": "Ready Movie", "ProductionYear": 2018}],
     30: [{"Name": "Ready Show", "ProductionYear": 2017}]}))
code, out, err = run_check("Ready")
check("radarr movie ready", "✅ Ready Movie (2018)" in out, out)
check("sonarr series ready", "✅ Ready Show (2017)" in out, out)
check("episodes endpoint used",
      any(p == "episode" for _b, p, _q in sr.calls))


# ------------------------------------------------------------ one service configured

print("== sonarr only ==")
setup_env(RADARR_URL="", RADARR_API_KEY="")
use_fakes(
    sr=FakeSR(series=[{"id": 13, "title": "Only Sonarr Show", "year": 2016}],
              episodes={13: [{"hasFile": True}] * 2}),
    emby=FakeEmby([TV_SECTION],
                  {30: [{"Name": "Only Sonarr Show", "ProductionYear": 2016}]}))
code, out, err = run_check("Only Sonarr Show")
check("sonarr result reported", "✅ Only Sonarr Show (2016)" in out, out)
check("no radarr mention", "(Radarr)" not in out, out)
check("exit 0", code == 0, str(code))


# ------------------------------------------------------------ summary

print()
if failures:
    print(f"{checks - failures}/{checks} checks passed — {failures} FAILED")
    sys.exit(1)
print(f"{checks} checks passed")