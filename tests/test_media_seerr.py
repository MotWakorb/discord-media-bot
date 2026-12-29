#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for media_seerr.py — offline, fakes all three API layers.

Run from the bundle root:  python3 tests/test_media_seerr.py

Fakes replace ms.seerr_get (Seerr), mc.api_get (Sonarr/Radarr) and
me.emby_get (Emby) and mt.get (Maintainerr), so every path is exercised
without a network: verdicts, mismatches, title matching, removals, outages.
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
    "media_seerr", os.path.join(SCRIPTS, "media_seerr.py"))
ms = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ms)
mc = ms.mc
me = ms.me
mt = ms.mt

ENV_KEYS = ("SONARR_URL", "SONARR_API_KEY", "RADARR_URL", "RADARR_API_KEY",
            "EMBY_URL", "EMBY_API_KEY", "SEERR_URL", "SEERR_API_KEY",
            "MAINTAINERR_URL", "MEDIA_BOT_REPAIR_ALLOWED_USERS")
DEFAULT_ENV = {
    "SONARR_URL": "http://sonarr.test", "SONARR_API_KEY": "***",
    "RADARR_URL": "http://radarr.test", "RADARR_API_KEY": "***",
    "EMBY_URL": "http://emby.test", "EMBY_API_KEY": "***",
    "SEERR_URL": "http://seerr.test", "SEERR_API_KEY": "***",
}

real_get = mt.get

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
                 movie_lookup=None, series_lookup=None, raise_on=(),
                 history=None, queue=None):
        self.queue = queue or []
        self.history = history or {}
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
        if path == "queue":
            size, page = params["pageSize"], params["page"]
            mine = [r for r in self.queue if ("movieId" in r) == (service == "radarr")]
            return {"totalRecords": len(mine), "records": mine[(page - 1) * size:page * size]}
        if path == "series":
            return self.series
        if path == "movie/lookup":
            return self.movie_lookup
        if path == "series/lookup":
            return self.series_lookup
        if path == "episode":
            sid = (params or {}).get("seriesId")
            return self.episodes.get(sid, [])
        if path in ("history/movie", "history/series"):
            return self.history.get((params or {}).get("movieId")
                                    or (params or {}).get("seriesId"), [])
        raise AssertionError(f"unexpected path {path}")


class FakeCleanup:
    """Stands in for mt.get: one movie and one season collection."""

    def __init__(self, movies=(), seasons=(), action=1):
        self.logs = {1: list(movies), 2: list(seasons)}
        self.action = action

    def __call__(self, base, path, params=None):
        assert mt.SAFE_PATHS.fullmatch(path), path
        if path.endswith("overlay-data"):
            return [{"id": 1, "type": "movie", "arrAction": self.action},
                    {"id": 2, "type": "season", "arrAction": 0}]
        parts = path.split("/")
        logs, page = self.logs[int(parts[4])], int(parts[6])
        size = params["size"]
        return {"totalSize": len(logs), "items": [
            {"message": f'Successfully handled "{name}"', "timestamp": when}
            for name, when in logs[(page - 1) * size:page * size]]}


class FakeEmby:
    """Stands in for me.emby_get; sections + per-section item lists."""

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


STATUS_TO_FILTER = {1: "pending", 2: "approved", 4: "failed", 5: "completed"}


class FakeSeerr:
    """Stands in for ms.seerr_get; routes by path, pages /request."""

    def __init__(self, requests=None, count=None, search=None, details=None,
                 raise_on=()):
        self.requests = requests or []
        self.count = count or {}
        self.search = search or []
        self.details = details or {}
        self.raise_on = set(raise_on)
        self.calls = []

    def __call__(self, base, key, path, params=None):
        self.calls.append((path, params))
        if path in self.raise_on:
            raise ms.ApiError("fake failure")
        if path == "request/count":
            return dict(self.count)
        if path == "request":
            params = params or {}
            flt = params.get("filter")
            results = self.requests
            if flt:
                want = {v: k for k, v in STATUS_TO_FILTER.items()}[flt]
                results = [r for r in results if r.get("status") == want]
            take = params.get("take") or 10
            skip = params.get("skip") or 0
            pages = (len(results) + take - 1) // take if results else 0
            return {"pageInfo": {"pages": pages, "pageSize": take,
                                 "results": len(results), "page": 1},
                    "results": results[skip:skip + take]}
        if path == "search":
            return {"results": list(self.search)}
        for kind in ("movie", "tv"):
            if path.startswith(f"{kind}/"):
                try:
                    rid = int(path.split("/", 1)[1])
                except ValueError:
                    raise AssertionError(f"unexpected path {path}")
                return dict(self.details.get((kind, rid), {}))
        raise AssertionError(f"unexpected path {path}")


def make_request(rid, status, media_type, tmdb, tvdb, who="alice",
                 created="2025-03-12T10:00:00.000Z"):
    return {
        "id": rid, "status": status, "type": media_type,
        "createdAt": created,
        "requestedBy": {"displayName": who, "username": who.lower()},
        "media": {"mediaType": media_type, "tmdbId": tmdb, "tvdbId": tvdb},
        "seasons": [], "seasonCount": 0,
    }


def use_fakes(seerr=None, sr=None, emby=None):
    ms.seerr_get = seerr if seerr is not None else FakeSeerr()
    ms.mc.api_get = sr if sr is not None else FakeSR()
    ms.me.emby_get = emby if emby is not None else FakeEmby()


def run_status(query):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = ms.cmd_status(query)
    return code, out.getvalue(), err.getvalue()


MOVIES_SECTION = {"Name": "Movies", "CollectionType": "movies", "ItemId": 50}
TV_SECTION = {"Name": "TV Shows", "CollectionType": "tvshows", "ItemId": 30}
BOTH_SECTIONS = [MOVIES_SECTION, TV_SECTION]


# ------------------------------------------------------------ config units

print("== seerr config ==")
setup_env()
os.environ["SEERR_API_KEY"] = "-".join(["unit", "test", "value"])
check("seerr_config returns url+key",
      ms.seerr_config() == ("http://seerr.test", "unit-test-value"))
os.environ["SEERR_URL"] = "http://seerr.test:5057/"
check("seerr_config strips trailing slash",
      ms.seerr_config()[0] == "http://seerr.test:5057")
os.environ.pop("SEERR_API_KEY")
check("seerr_config None without key", ms.seerr_config() is None)

print("== HTTP request shape ==")
captured = []


class FakeResponse(io.BytesIO):
    pass


real_urlopen = ms.urllib.request.urlopen
ms.urllib.request.urlopen = lambda req, timeout=None: (
    captured.append(req) or FakeResponse(b"{}"))
try:
    ms.seerr_get("http://seerr.test", "k", "search", {"query": "Ocean's Eleven (2001)"})
finally:
    ms.urllib.request.urlopen = real_urlopen
check("query is percent-encoded, never '+'",
      captured[0].full_url.endswith("search?query=Ocean%27s%20Eleven%20%282001%29"),
      captured[0].full_url)
check("request is a GET without a body",
      captured[0].get_method() == "GET" and captured[0].data is None)



def movie(tmdb, title, year=2020, has=True):
    return {"id": tmdb, "title": title, "year": year, "hasFile": has, "tmdbId": tmdb}


def hit(tmdb, title, date="2020-05-01", kind="movie"):
    names = {"title": title, "releaseDate": date} if kind == "movie" else \
            {"name": title, "firstAirDate": date}
    return {"id": tmdb, "mediaType": kind, **names}


def ask(query, requests=(), search=(), movies=(), series=(), episodes=None,
        emby=(), tv=(), seerr_down=(), sr_down=(), emby_fake=None,
        history=None, cleanup=None, queue=None):
    setup_env()
    if cleanup:
        os.environ["MAINTAINERR_URL"] = "http://cleanup.test:6246/"
        mt.get = cleanup
    use_fakes(
        seerr=FakeSeerr(requests=list(requests), search=list(search), raise_on=seerr_down),
        sr=FakeSR(movies=list(movies), series=list(series),
                  episodes=episodes, raise_on=sr_down, history=history, queue=queue),
        emby=emby_fake or FakeEmby(sections=BOTH_SECTIONS, items={
            50: [{"Name": n, "ProductionYear": y, "Type": "Movie"} for n, y in emby],
            30: [{"Name": n, "ProductionYear": y, "Type": "Series"} for n, y in tv]}))
    return run_status(query)


def req(status, tmdb, kind="movie", tvdb=None, media=None, **kw):
    made = make_request(tmdb, status, kind, tmdb, tvdb, **kw)
    made["media"]["status"] = media
    return made


print("== available and everything agrees ==")
code, out, err = ask("rounders", [req(5, 1)], [hit(1, "Rounders", "1998-09-11")],
                     [movie(1, "Rounders", 1998)], emby=[("Rounders", 1998)])
check("verdict available", code == 0
      and "- Rounders (1998) — ✅ available on Emby: Movies" in out, out + err)
check("facts line", "Requested: 2025-03-12 (request completed) · Downloaded: yes · On Emby: yes" in out, out)
check("no mismatch", "Mismatch" not in out, out)
check("requester never named", "alice" not in out + err)

print("== available but never requested ==")
code, out, err = ask("Rounders", movies=[movie(1, "Rounders", 1998)], emby=[("Rounders", 1998)])
check("available, requested no", "✅ available" in out and "Requested: no" in out, out)

print("== not requested, not available ==")
code, out, err = ask("Rounders", search=[hit(1, "Rounders")])
check("plain no", code == 0 and out.strip()
      == '❌ "Rounders" is not requested and not available.', out)

print("== requested, not available ==")
for number, words in ((1, "⏳ requested, waiting for approval"),
                      (2, "⏳ requested and approved, not downloaded yet"),
                      (3, "the request was declined"), (4, "the request failed"),
                      (5, "though the request is marked completed")):
    code, out, err = ask("Beta", [req(number, 2)], [hit(2, "Beta")])
    check(f"status {number}", words in out, out)
code, out, err = ask("Beta", [req(2, 2)], [hit(2, "Beta")])
check("approved but absent is a mismatch", "never reached the download servers" in out, out)
code, out, err = ask("Beta", [req(2, 2)], [hit(2, "Beta")], [movie(2, "Beta", has=False)])
check("approved and queued is not", "Mismatch" not in out, out)
code, out, err = ask("Beta", [req(5, 2, media=7)], [hit(2, "Beta")], [movie(2, "Beta", has=False)])
check("removed", "was downloaded, since removed" in out and "Mismatch" not in out, out)

print("== disagreements ==")
code, out, err = ask("Beta", [req(5, 2)], [], [movie(2, "Beta")])
check("downloaded, not on Emby", "downloaded but NOT on Emby" in out, out)
code, out, err = ask("Beta", [req(5, 2)], [], [movie(2, "Beta", has=False)], emby=[("Beta", 2020)])
check("on Emby without a file", "Mismatch: it is on Emby, but" in out, out)
code, out, err = ask("Beta", [req(4, 2)], [], [movie(2, "Beta")], emby=[("Beta", 2020)])
check("available but request failed", "still marked failed" in out, out)

print("== series ==")
show = {"id": 9, "title": "Delta", "year": 2019, "tmdbId": 2, "tvdbId": 201}
eps = {9: [{"hasFile": i < 7, "seasonNumber": 1} for i in range(10)]}
code, out, err = ask("Delta", [req(2, 2, "tv", 201)], [], [], [show], eps, tv=[("Delta", 2019)])
check("series counts", "7/10 episodes" in out and "✅ available on Emby: TV Shows" in out
      and "Mismatch" not in out, out)
code, out, err = ask("Delta", [req(2, 2, "movie")], [], [], [show], eps, tv=[("Delta", 2019)])
check("movie request with the same TMDB number ignored", "Requested: no" in out, out)
code, out, err = ask("Delta", [req(5, 2, "tv", 201, created="2025-01-01T12:00:00Z"),
                               req(1, 2, "tv", 201, created="2026-01-01T12:00:00Z")],
                     [], [], [show], eps, tv=[("Delta", 2019)])
check("newest request wins", "Requested: 2026-01-01 (request pending)" in out, out)

print("== which title ==")
code, out, err = ask("Air", [req(5, 3)], [], [movie(3, "Con Air", 1997), movie(4, "Air", 2023)],
                     emby=[("Con Air", 1997), ("Air", 2023)])
check("exact title answered, others only named",
      out.count("Requested:") == 1 and "- Air (2023)" in out
      and "Other titles matching: Con Air (1997)" in out, out)
code, out, err = ask("Air", [req(5, 3)], [], [movie(3, "Con Air", 1997)], emby=[("Con Air", 1997)])
check("near miss is announced", 'No title is exactly "Air". Closest:' in out, out)
code, out, err = ask("Dune", [], [], [movie(5, "Dune", 1984, has=False)], emby=[("Dune", 2021)])
check("remake on Emby does not count for the original",
      "- Dune (1984) — ❌" in out and "- Dune (2021) — ✅" in out, out)
code, out, err = ask("odyssey", [], [], [movie(6, "The Odyssey", 2026)], emby=[("The Odyssey", 2026)])
check("article ignored", "- The Odyssey (2026) — ✅" in out and "No title" not in out, out)
code, out, err = ask("Rounders 1998", [], [], [movie(1, "Rounders", 1998)], emby=[("Rounders", 1998)])
check("title plus year", "- Rounders (1998) — ✅" in out, out)
code, out, err = ask("Gamma", [req(2, 8)], [hit(8, "Gamma")] + [hit(100, "Unrelated")])
check("unrelated search results ignored", "Unrelated" not in out, out)

crowd = [movie(100 + i, f"Con Air {i}") for i in range(30)]
code, out, err = ask("Air", [], [], crowd + [movie(4, "Air", 2023)],
                     emby=[(m["title"], 2020) for m in crowd] + [("Air", 2023)])
check("short title not crowded out", "- Air (2023) — ✅" in out
      and "and 25 more" in out, out)
code, out, err = ask("spiderman", [], [], [movie(7, "Spider-Man", 2002)], emby=[("Spider-Man", 2002)])
check("word breaks ignored", "- Spider-Man (2002) — ✅" in out
      and "No title" not in out, out)
alt = dict(movie(8, "Spirited Away", 2001), alternateTitles=[{"title": "Sen to Chihiro"}])
code, out, err = ask("Sen to Chihiro", [], [], [alt], emby=[("Spirited Away", 2001)])
check("alternative title found under its Emby name",
      "- Spirited Away (2001) — ✅ available on Emby" in out, out)

print("== is it downloading? ==")


def queued(state="downloading", movie_id=2, **kw):
    return {"id": 70, "movieId": movie_id, "trackedDownloadState": state,
            "trackedDownloadStatus": "ok", "status": "downloading",
            "size": 1000, "sizeleft": 250, "timeleft": "00:11:40", **kw}


waiting = [movie(2, "Beta", has=False)]
code, out, err = ask("Beta", [req(2, 2)], [], waiting, queue=[queued(movie_id=9), queued()])
check("progress and time left", "- Beta (2020) — ⬇️ not available yet: downloading now, "
      "75% done, about 12 minutes left\n" in out, out)
code, out, err = ask("Beta", [req(2, 2)], [], waiting, queue=[queued(movie_id=9)])
check("someone else's download is not this one", "not downloaded yet; nothing is downloading "
      "for it right now" in out, out)
for state, extra, words in (
        ("importPending", {}, "download finished, being added to the library"),
        ("importBlocked", {}, "downloaded, but stuck: the media server gave no reason"),
        ("failed", {}, "the download failed"),
        ("downloading", {"status": "queued"}, "waiting in the download queue, not started yet")):
    code, out, err = ask("Beta", [req(2, 2)], [], waiting, queue=[queued(state, errorMessage="/secret/path", **extra)])
    check(f"queue: {state} {extra}", words in out and "/secret" not in out, out)
code, out, err = ask("Beta", [req(2, 2)], [], waiting, sr_down={"queue"})
check("queue unreadable is not nothing", "download queue could not be checked" in out
      and "nothing is downloading" not in out, out)
code, out, err = ask("Beta", [req(2, 2)], [], waiting, queue=[queued(movie_id=9)] * 260 + [queued()])
check("long queue read to the end", "75% done" in out, out)
code, out, err = ask("Rounders", [req(5, 1, media=7)], [], [movie(1, "Rounders", 1998, has=False)],
                     history={1: [{"eventType": "movieFileDeleted", "date": "2026-12-08T06:00:09Z"}]},
                     queue=[queued(movie_id=1)])
check("a removed title coming back is downloading", "downloading now" in out
      and "Removed earlier: 2026-12-08" in out, out)
swap = dict(requests=[req(5, 1, media=7)], movies=[movie(1, "Problem Child 2", 1991, has=False)],
            history={1: [{"eventType": "movieFileDeleted", "date": "2026-12-29T17:31:00Z"}]}, emby=[("Problem Child 2", 1991)])
code, out, err = ask("Problem Child 2", queue=[queued(movie_id=1)], **swap)
check("being replaced: Emby's old entry is not 'available', nor a mismatch",
      "not available right now: a new copy is on its way, downloading now, 75% done" in out
      and "still listed until its next scan" in out and "✅" not in out and "Mismatch" not in out, out)
code, out, err = ask("Problem Child 2", **swap)
check("nothing on its way: still reported as a mismatch", "Mismatch: it is on Emby, but the download servers" in out, out)

import datetime

real_now, ms.utc_now = ms.utc_now, lambda: datetime.datetime(2026, 12, 28, 2, 32, 18, tzinfo=datetime.timezone.utc)


def event(kind, date, download="A"):
    return {"eventType": kind, "date": date, "downloadId": download}


grab = event("grabbed", "2026-12-28T02:31:38Z")
code, out, err = ask("Beta", [req(2, 2)], [], waiting, history={2: [grab]})
check("asked 40 seconds after it started", "⬇️ not available yet: the download was started at "
      "8:31 PM CST, no progress to show yet" in out and "nothing is downloading" not in out, out)
code, out, err = ask("Beta", [req(2, 2)], [], waiting, history={2: [grab]}, queue=[queued()])
check("the queue's progress is preferred", "75% done" in out and "was started" not in out, out)
code, out, err = ask("Beta", [req(2, 2)], [], waiting, history={2: [grab]}, sr_down={"queue"})
check("queue down, history still knows", "was started at 8:31 PM" in out, out)
for name, events in (("failed since", [grab, event("downloadFailed", "2026-12-28T02:32:00Z")]),
                     ("started long ago", [event("grabbed", "2026-12-28T01:31:38Z")]),
                     ("later events do not exist yet", [event("grabbed", "2026-12-28T03:00:00Z")])):
    code, out, err = ask("Beta", [req(2, 2)], [], waiting, history={2: events})
    check(f"not downloading: {name}", "nothing is downloading for it right now" in out, out)
code, out, err = ask("Beta", [req(2, 2)], [], waiting, history={2: [
    event("downloadFailed", "2026-12-28T02:32:00Z", "B"), grab]})
check("another attempt failing does not hide this one", "was started at 8:31 PM" in out, out)
code, out, err = ask("Delta", [], [], [], [show], eps, tv=[("Delta", 2019)], history={9: [grab]})
check("series", "Download: the download was started at 8:31 PM" in out, out)
ms.utc_now = real_now
pack = [{"id": n, "seriesId": 9, "episodeId": n, "downloadId": "x", "trackedDownloadState": "downloading",
         "size": 1000, "sizeleft": 500, "timeleft": "00:30:00"} for n in (8, 9, 10)]
code, out, err = ask("Delta", [], [], [], [show], eps, tv=[("Delta", 2019)], queue=pack)
check("series: more episodes on the way", "✅ available on Emby" in out and
      "Download: downloading now, 50% done, about 30 minutes left (3 episodes in the queue)" in out, out)
code, out, err = ask("Beta", [req(2, 2, created="2026-12-28T02:20:00.000Z")], [], waiting)
check("an evening request carries the local date", "Requested: 2026-12-27 (request approved)" in out, out)

print("== removed: when, and by what ==")


def gone(date, reason="Manual", kind="movie", episode=None):
    return {"eventType": f"{kind}FileDeleted", "date": date,
            "data": {"reason": reason}, "episodeId": episode}


old = [movie(1, "Rounders", 1998, has=False)]
log = FakeCleanup(movies=[("Rounders", "2026-09-11T05:06:27.305Z"),
                          ("Rounders", "2026-12-08T06:00:11.491Z")])
two = {1: [gone("2026-09-11T05:06:27Z"), gone("2026-12-08T06:00:09Z")]}
code, out, err = ask("Rounders", [req(5, 1, media=7, created="2026-11-08T00:00:00Z")],
                     [], old, history=two, cleanup=log)
check("latest removal, attributed",
      "❌ not available: was removed 2026-12-08 by scheduled cleanup" in out
      and "2026-09-11" not in out, out)
check("a removed title is stated as having been downloaded",
      "Downloaded: yes, but since removed · On Emby: not any more" in out, out)
code, out, err = ask("Beta", [req(2, 2)], [], [movie(2, "Beta", has=False)])
check("a title that never arrived still says no",
      "Downloaded: no · On Emby: no" in out, out)
code, out, err = ask("Rounders", [], [], old, history=two, cleanup=log)
check("removed without a request", "was removed 2026-12-08" in out
      and "Requested: no" in out, out)
code, out, err = ask("Rounders", [req(5, 1, media=7)], [], old,
                     history={1: [gone("2026-12-20T10:00:00Z")]}, cleanup=log)
check("a hand deletion is not credited to the cleanup",
      "was removed 2026-12-20\n" in out, out)
code, out, err = ask("Rounders", [req(2, 1, created="2026-12-20T00:00:00Z")], [], old,
                     history=two, cleanup=log)
check("requested again after removal", "⏳ requested and approved" in out
      and "Removed earlier: 2026-12-08 by scheduled cleanup" in out, out)
code, out, err = ask("Rounders", [], [], [movie(1, "Rounders", 1998)],
                     emby=[("Rounders", 1998)], history=two, cleanup=log)
check("back again: old removals not mentioned", "emoved" not in out, out)
code, out, err = ask("Rounders", [], [], old, history={1: [gone("2026-12-08T06:00:09Z", "Upgrade")]})
check("an upgrade is not a removal", "emoved" not in out, out)
code, out, err = ask("Rounders", cleanup=log)
check("known only to the cleanup log",
      "- Rounders — ❌ not available: was removed 2026-12-08 by scheduled cleanup" in out, out)
code, out, err = ask("Rounders", [], [], old, cleanup=log)
check("same-named film in the log is not assumed to be this one", "emoved" not in out, out)
code, out, err = ask("Rounders", [req(5, 1, media=7)], [], old, cleanup=FakeCleanup())
check("undated removal was still downloaded", "Downloaded: yes, but since removed" in out, out)
check("undated removal says so", "since removed (date not on record)" in out, out)
code, out, err = ask("Rounders", cleanup=FakeCleanup(
    movies=[("Rounders", "2026-12-08T06:00:11Z")], action=3))
check("an unmonitor-only collection deletes nothing", "is not requested and not available" in out, out)

print("== removed seasons ==")
tvshow = {"id": 9, "title": "Entourage", "year": 2004, "tmdbId": 2, "tvdbId": 201}
parts = {9: [{"id": n, "seasonNumber": n, "hasFile": n == 6} for n in range(4, 7)]}
tvlog = FakeCleanup(seasons=[("Entourage - season 5", "2026-12-26T06:00:04.133Z"),
                             ("Entourage - season 6", "2026-10-01T06:00:04.133Z")])
past = {9: [gone("2026-12-26T06:00:03Z", kind="episode", episode=5),
            gone("2026-10-01T06:00:03Z", kind="episode", episode=6),
            gone("2026-11-02T10:00:00Z", kind="episode", episode=4)]}
code, out, err = ask("Entourage", [], [], [], [tvshow], parts, tv=[("Entourage", 2004)],
                     history=past, cleanup=tvlog)
check("each missing season dated, returned season left out",
      "✅ partly available on Emby: TV Shows (seasons 4, 5 removed)" in out
      and "Removed earlier: season 5 on 2026-12-26 by scheduled "
      "cleanup; season 4 on 2026-11-02" in out and "season 6" not in out, out)
none = {9: [dict(e, hasFile=False) for e in parts[9]]}
check("remaining seasons are spelled out",
      "Seasons here now: 6 (1/1 episodes)\n" in out, out)
check("remaining episodes are described as what is left",
      "1/3 episodes now, others since removed" in out, out)
code, out, err = ask("Entourage", [], [], [], [tvshow], none, history=past, cleanup=tvlog)
check("whole series removed", "was removed 2026-12-26 by scheduled cleanup" in out
      and "Removed: season 5" in out, out)
code, out, err = ask("Dig", cleanup=FakeCleanup(seasons=[
    ("Dig (2026) - season 1", "2026-12-25T18:00:01.464Z")]))
check("year in the logged title understood", "- Dig (2026) — ❌" in out, out)

print("== cleanup server problems ==")


def broken(base, path, params=None):
    raise mt.ApiError("down")


code, out, err = ask("Rounders", [req(5, 1, media=7)], [], old, history=two, cleanup=broken)
check("date still known without it", code == 0 and "was removed 2026-12-08\n" in out, out)
code, out, err = ask("Rounders", [req(5, 1, media=7)], [], old, cleanup=broken)
check("no date: says it could not be checked", "date could not be checked" in out, out)
code, out, err = ask("Nothing", cleanup=broken)
check("absence still answered", code == 0 and "is not requested" in out, out)
code, out, err = ask("Rounders", [req(5, 1, media=7)], [], old, sr_down={"history/movie"}, cleanup=log)
check("history down: cleanup log supplies the date", "was removed 2026-12-08 by" in out, out)
mt.LOG_PAGE_SIZE, keep = 2, mt.LOG_PAGE_SIZE
code, out, err = ask("Last", cleanup=FakeCleanup(
    movies=[(f"M{i}", "2026-12-01T00:00:00Z") for i in range(4)] + [("Last", "2026-12-02T12:00:00Z")]))
mt.LOG_PAGE_SIZE = keep
check("log paging", "was removed 2026-12-02" in out, out)
mt.get = real_get
for path in ("/api/collections/deactivate/1", "/api/collections/activate/1",
             "/api/collections/logs/1/content/1/../../../deactivate/1", "/api/settings"):
    try:
        mt.get("http://127.0.0.1:1", path)
        refused = False
    except mt.ApiError as exc:
        refused = "refused" in str(exc) and "read-only" in str(exc)
    check(f"unsafe path refused: {path}", refused)

print("== outages are never reported as absence ==")
code, out, err = ask("Beta", seerr_down={"request"})
check("nothing found + Seerr down", code == 1 and not out and "requests" in err, out + err)
code, out, err = ask("Beta", movies=[movie(2, "Beta")], emby=[("Beta", 2020)], seerr_down={"search"})
check("still answers availability", code == 0 and "✅ available" in out
      and "Requested: could not check" in out, out)
code, out, err = ask("Beta", [req(2, 2)], [hit(2, "Beta")], sr_down={"radarr"})
check("downloads down", "Downloaded: could not check" in out and "Mismatch" not in out, out)
code, out, err = ask("Beta", [req(5, 2)], [], [movie(2, "Beta")], emby_fake=BadEmby())
check("Emby down", "Emby could not be checked" in out and "NOT on Emby" not in out, out)

print("== paging + usage ==")
ms.REQUEST_PAGE_SIZE, keep = 2, ms.REQUEST_PAGE_SIZE
code, out, err = ask("Beta", [req(5, n) for n in (11, 12, 13, 14, 2)], [hit(2, "Beta")])
ms.REQUEST_PAGE_SIZE = keep
check("later pages read", "completed" in out, out)
check("empty query", run_status("")[0] == 2)

print()
print(f"{checks - failures}/{checks} checks passed")
sys.exit(1 if failures else 0)
