#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for media_check.py — the read-only library availability search.

Covers cmd_available (the `available` subcommand) and cmd_status (the
`status` subcommand) against a fake API:
  * franchise matching by shared tmdbId/tvdbId (the Star Wars case:
    'Star Wars' must find 'Return of the Jedi' even though the title
    does not contain the words)
  * title substring matching, paging, --json output
  * per-service error isolation and exit codes
  * status: client-side filtering when the server ignores term/pageSize
    filters (the Entourage case), per-series episode stats, per-season
    breakdowns, and a None season/episode guard

Run from the bundle root:  python3 tests/test_media_check.py
"""
import contextlib
import importlib.util
import io
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.normpath(os.path.join(HERE, "..", "docker", "skills",
                                        "home-media-bot", "scripts"))
MC_PATH = os.path.join(SCRIPTS, "media_check.py")

# ---- fixtures ----------------------------------------------------------

MOVIES = [
    {"id": 1, "title": "Star Wars", "year": 1977, "hasFile": True,
     "tmdbId": 348, "tvdbId": 0},
    {"id": 2, "title": "Return of the Jedi", "year": 1983, "hasFile": True,
     "tmdbId": 348, "tvdbId": 0},
    {"id": 3, "title": "The Empire Strikes Back", "year": 1980,
     "hasFile": False, "tmdbId": 348, "tvdbId": 0},
    {"id": 9, "title": "Severance", "year": 2022, "hasFile": False,
     "tmdbId": 955, "tvdbId": 0},
]
SERIES = [
    {"id": 1, "title": "Severance", "tvdbId": 81607},
    {"id": 2, "title": "Star Wars", "tvdbId": 0},
]
LOOKUP_STAR_WARS = [{"title": "Star Wars", "tmdbId": 348, "tvdbId": 0}]
EPISODES = [
    {"seasonNumber": 1, "hasFile": True}, {"seasonNumber": 1, "hasFile": True},
    {"seasonNumber": 2, "hasFile": False}, {"seasonNumber": 2, "hasFile": False},
]


def setup_env():
    os.environ["SONARR_URL"] = "http://sonarr.test"
    os.environ["SONARR_API_KEY"] = "***"
    os.environ["RADARR_URL"] = "http://radarr.test"
    os.environ["RADARR_API_KEY"] = "***"


def load_module():
    spec = importlib.util.spec_from_file_location("media_check", MC_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def make_fake(mod, state):
    """Build an api_get replacement honouring state['movie_error'] /
    state['sonarr_error'] flags and returning the fixture data."""
    def fake(base, key, path, params=None):
        if state.get("movie_error") and "movie" in path:
            raise mod.ApiError("HTTP 500 on /api/v3/" + path)
        if state.get("sonarr_error") and "series" in path:
            raise mod.ApiError("HTTP 500 on /api/v3/" + path)
        if path == "movie/lookup":
            return state.get("movie_lookup", [])
        if path == "series/lookup":
            return state.get("series_lookup", [])
        if path == "movie":
            movies = state.get("movies", MOVIES)
            if params and params.get("pageSize"):
                size = int(params["pageSize"])
                page = int(params.get("page", 1))
                chunk = movies[(page - 1) * size: page * size]
                return {"page": page, "pageSize": size,
                        "totalRecords": len(movies), "records": chunk}
            return movies
        if path == "series":
            return state.get("series", SERIES)
        if path == "episode":
            return state.get("episodes", EPISODES)
        if path == "wanted/missing":
            return {"totalRecords": 2, "records": []}
        raise AssertionError("unexpected path " + path)
    return fake


def run_cli(mod, argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = mod.main(argv)
    return rc, out.getvalue(), err.getvalue()


# ---- test body ---------------------------------------------------------

_checks = 0
_failures = []


def check(label, ok, detail=""):
    global _checks
    _checks += 1
    if ok:
        print(f"  ok   {label}")
    else:
        _failures.append(label)
        print(f"  FAIL {label} {detail}")


def main():
    setup_env()
    mod = load_module()

    print("== matching helpers ==")
    check("substring match", mod.row_matches({"title": "Severance"}, "sever"))
    check("case-insensitive", mod.row_matches({"title": "STAR WARS"}, "star wars"))
    check("short query does not match long title",
          not mod.row_matches({"title": "Up"}, "up and away"))
    check("long query contains short row title",
          mod.row_matches({"title": "Severance"}, "do you have severance"))
    check("_title_strings covers alternateTitles",
          mod._title_strings({"title": "X",
                              "alternateTitles": [{"title": "Y"}, "Z"]})
          == ["X", "Y", "Z"])

    ids = {"tmdb": set(), "tvdb": set()}
    mod.api_get = lambda *a, **k: [
        {"title": "Star Wars", "tmdbId": 348, "tvdbId": 0},
        {"title": "junk", "tmdbId": "not-an-int"},
    ]
    mod.lookup_ids("http://x", "k", "movie/lookup", "Star Wars", ids)
    check("lookup_ids keeps positive ints only", ids["tmdb"] == {348}
          and ids["tvdb"] == set(), str(ids))

    print("== season breakdown helpers ==")
    bd = mod.season_breakdown([
        {"seasonNumber": 1, "hasFile": True},
        {"seasonNumber": 1, "hasFile": False},
        {"seasonNumber": None, "hasFile": True},
        {"seasonNumber": "2", "hasFile": False},
    ])
    check("breakdown sorted, None counts as Specials",
          bd == [(0, 1, 1), (1, 2, 1), (2, 1, 0)], str(bd))
    check("fmt_seasons labels + counts",
          mod.fmt_seasons(bd)
          == "3 seasons \u2014 Specials 1/1, Season 1 1/2, Season 2 0/1",
          mod.fmt_seasons(bd))
    check("fmt_seasons singular",
          mod.fmt_seasons([(1, 5, 5)]) == "1 season \u2014 Season 1 5/5",
          mod.fmt_seasons([(1, 5, 5)]))

    print("== franchise availability (the Star Wars case) ==")
    state = {"movie_lookup": LOOKUP_STAR_WARS}
    mod.api_get = make_fake(mod, state)
    rc, out, err = run_cli(mod, ["available", "Star", "Wars"])
    check("exit 0 on matches", rc == 0, str(rc))
    check("finds title match", "[Radarr] \u2705 Star Wars (1977) \u2014 file downloaded" in out, out)
    check("finds Return of the Jedi via shared tmdbId",
          "[Radarr] \u2705 Return of the Jedi (1983) \u2014 file downloaded" in out, out)
    check("finds not-downloaded franchise entry",
          "[Radarr] \u274c The Empire Strikes Back (1980) \u2014 no file on the server" in out, out)
    check("unrelated series not reported", "Severance" not in out, out)

    print("== series availability + episode stats ==")
    state = {"series_lookup": [{"title": "Severance", "tvdbId": 81607}]}
    mod.api_get = make_fake(mod, state)
    rc, out, err = run_cli(mod, ["available", "Severance"])
    check("exit 0", rc == 0, str(rc))
    check("series line with episode stats",
          "[Sonarr] Severance \u2014 2/4 episodes have files" in out, out)
    check("available per-season breakdown line",
          "2 seasons \u2014 Season 1 2/2, Season 2 0/2" in out, out)

    print("== paging ==")
    big_movies = [{"id": i, "title": f"Movie {i}", "year": 2000,
                   "hasFile": False, "tmdbId": 0, "tvdbId": 0}
                  for i in range(600)]
    state = {"movies": big_movies, "series": []}
    mod.api_get = make_fake(mod, state)
    rc, out, err = run_cli(mod, ["available", "Movie", "--json"])
    data = json.loads(out)
    check("json parses", isinstance(data, dict))
    check("pages through library", len(data["radarr"]) == 10
          and data["radarr_more"] == 590, str(len(data["radarr"])))
    rc, out, err = run_cli(mod, ["available", "Movie"])
    check("more indicator printed", "\u2026 and 590 more" in out, out)

    print("== json output ==")
    state = {"movie_lookup": LOOKUP_STAR_WARS}
    mod.api_get = make_fake(mod, state)
    rc, out, err = run_cli(mod, ["available", "Star", "Wars", "--json"])
    data = json.loads(out)
    check("json query echoed", data.get("query") == "Star Wars")
    check("json radarr rows", data["radarr"][0]["title"] == "Star Wars"
          and data["radarr"][0]["hasFile"] is True)
    check("json hasFile False for Empire",
          any(r["title"] == "The Empire Strikes Back"
              and r["hasFile"] is False for r in data["radarr"]))

    print("== no matches ==")
    state = {}
    mod.api_get = make_fake(mod, state)
    rc, out, err = run_cli(mod, ["available", "xyzzy"])
    check("exit 0 on clean no-match", rc == 0, str(rc))
    check("no-match message printed", "xyzzy" in out, out)

    print("== error isolation ==")
    state = {"movie_error": True}
    mod.api_get = make_fake(mod, state)
    rc, out, err = run_cli(mod, ["available", "Severance"])
    check("sonarr still answers when radarr errors",
          "[Sonarr] Severance" in out, out)
    check("radarr error on stderr", "[radarr] error" in err, err)
    check("exit 1 when a service errored (partial results still printed)",
          rc == 1, str(rc))

    state = {"movie_error": True, "sonarr_error": True}
    mod.api_get = make_fake(mod, state)
    rc, out, err = run_cli(mod, ["available", "Severance"])
    check("exit 1 when all services error", rc == 1, str(rc))
    check("no misleading no-match line", "Nothing in the library" not in out, out)

    print("== status: client-side filtering (the Entourage case) ==")
    # Fake a server whose legacy filters are dead: /movie and /series
    # ignore term AND paging (whole library every time), /episode honors
    # seriesId, wanted/missing ignores seriesId. This is exactly the
    # behavior observed on the home box on 2026-12-24.
    st_movies = [
        {"id": 50, "title": "Entourage", "year": 2015, "hasFile": True,
         "tmdbId": 0, "tvdbId": 0,
         "folderPath": "/data/media/movies/Entourage (2015)"},
        {"id": 51, "title": "Banshee", "year": 2013, "hasFile": True,
         "tmdbId": 0, "tvdbId": 0},
    ]
    st_series = [
        {"id": 1, "title": "Entourage", "tvdbId": 0},
        {"id": 2, "title": "Banshee", "tvdbId": 0},
        {"id": 3, "title": "Avatar: The Last Airbender", "tvdbId": 0},
    ]
    st_episodes = {
        1: [{"seasonNumber": 1, "episodeNumber": 1, "title": "Pilot",
             "hasFile": True},
            {"seasonNumber": 1, "episodeNumber": 2, "title": "The Move",
             "hasFile": False},
            {"seasonNumber": None, "episodeNumber": None, "title": None,
             "hasFile": False}],
        2: [{"seasonNumber": 1, "episodeNumber": 1, "hasFile": True}],
    }

    def fake_dead_filters(base, key, path, params=None):
        if path in ("movie/lookup", "series/lookup"):
            return []
        if path == "movie":
            return st_movies
        if path == "series":
            return st_series
        if path == "episode":
            return st_episodes.get((params or {}).get("seriesId"), [])
        raise AssertionError("unexpected path " + path)

    mod.api_get = fake_dead_filters
    rc, out, err = run_cli(mod, ["status", "Entourage"])
    check("status exit 0", rc == 0, str(rc))
    check("status finds only the match (Banshee excluded)",
          "[Radarr] \u2705 Entourage (2015) \u2014 file downloaded" in out
          and "Banshee" not in out, out)
    check("series episode counts from episode list",
          "[Sonarr] Entourage \u2014 1/3 episodes have files" in out, out)
    check("status per-season breakdown line",
          "2 seasons \u2014 Specials 0/1, Season 1 1/2" in out, out)
    check("missing sample is per-series",
          "missing: S01E02 \u2014 The Move" in out, out)
    check("None season/episode guarded as S00E00", "S00E00" in out, out)
    check("no bogus more-missing line", "more missing" not in out, out)

    rc, out, err = run_cli(mod, ["status", "Entourage", "--json"])
    data = json.loads(out)
    check("status json only matching titles",
          [m["title"] for m in data["radarr"]] == ["Entourage"]
          and [s["title"] for s in data["sonarr"]] == ["Entourage"],
          str(data))
    check("status json seasons",
          data["sonarr"][0].get("seasons") == [[0, 1, 0], [1, 2, 1]],
          str(data))

    rc, out, err = run_cli(mod, ["status", "zzz-nope"])
    check("status clean no-match",
          rc == 0 and 'No Sonarr/Radarr matches for "zzz-nope".' in out,
          out)
    rc, out, err = run_cli(mod, ["status", ""])
    check("status empty query guarded",
          rc == 0 and "No Sonarr/Radarr matches" in out, out)

    def fake_movie_error(base, key, path, params=None):
        if path == "movie":
            raise mod.ApiError("HTTP 500 on /api/v3/movie")
        return fake_dead_filters(base, key, path, params)

    mod.api_get = fake_movie_error
    rc, out, err = run_cli(mod, ["status", "Entourage"])
    check("status radarr error isolated (sonarr still answers)",
          rc == 1 and "[Sonarr] Entourage" in out and "[radarr] error" in err,
          out + err)

    def fake_episode_error(base, key, path, params=None):
        if path == "episode":
            raise mod.ApiError("HTTP 500 on /api/v3/episode")
        return fake_dead_filters(base, key, path, params)

    mod.api_get = fake_episode_error
    rc, out, err = run_cli(mod, ["status", "Entourage"])
    check("episode error degrades to unavailable line",
          "episode data unavailable" in out and rc == 0, out + err)

    print(f"\n{_checks - len(_failures)}/{_checks} checks passed")
    if _failures:
        print("FAILURES:", _failures)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())