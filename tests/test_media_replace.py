#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for media_replace.py — offline.

Run from the bundle root:  python3 tests/test_media_replace.py

One strict local server plays Sonarr, Radarr and Telegram: a path or a
parameter that was not confirmed in their source fails the test.
"""
import contextlib
import datetime
import http.server
import io
import json
import os
import sys
import tempfile
import threading
import urllib.parse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "docker", "skills", "home-media-bot", "scripts"))
HOME = tempfile.mkdtemp()
os.environ.update(HERMES_HOME=HOME, TELEGRAM_BOT_TOKEN="tok", TELEGRAM_HOME_CHANNEL="900")

import media_approve as ma
import media_repair as mr
import media_replace as rp

checks = failures = 0


def check(name, cond, detail=""):
    global checks, failures
    checks += 1
    failures += not cond
    print(f"  ok  {name}" if cond else f"FAIL  {name}  {detail}")


NOW = datetime.datetime.now(datetime.timezone.utc)
SHOW = {"id": 7, "title": "Roseanne", "year": 1988, "useSceneNumbering": True, "path": "/tv/Roseanne"}
TITLES = {21: "Couch Potato Kid", 22: "The Blaming of the Shrew", 23: "The Birds and the Frozen Bees", 24: "Couch Potatoes"}


class World:
    pass


def reset():
    World.calls, World.telegram, World.bad, World.emby, World.emby_down = [], [], [], [], False
    World.series = [SHOW, {"id": 8, "title": "Office", "year": 2001}, {"id": 9, "title": "Office", "year": 2005}]
    World.movies = [{"id": 3, "title": "Problem Child 2", "year": 1991, "movieFile": {
        "id": 30, "size": 10 ** 9, "sceneName": "Problem.Child.2.1991.1080p.WEB-DL-AAA", "quality": {"quality": {"name": "WEBDL-1080p"}}}}]
    World.episodes = [{"id": 700 + n, "seasonNumber": 7, "episodeNumber": n, "title": t, "episodeFileId": 70 + n,
                       "hasFile": True} for n, t in TITLES.items()]
    World.files = {70 + n: {"id": 70 + n, "size": 10 ** 9, "path": f"/tv/{n}.mkv",
                            "sceneName": f"Roseanne.S07E{n}.1080p.PCOK.WEB-DL-GRP",
                            "quality": {"quality": {"name": "WEBDL-1080p"}}} for n in TITLES}
    World.files[92]["sceneName"] = "Roseanne.S07E23.The.Birds.and.the.Frozen.Bees.1080p.WEB-DL-PHOCiS"
    World.history, World.queue, World.items = [], [], []
    World.by_episode, World.by_season, World.by_movie = [], [], []
    World.cached, World.fail_grab, World.fail_delete, World.import_works = True, False, False, True
    for path in (mr.pending_path(), rp.jobs_path()):
        if os.path.exists(path):
            os.unlink(path)


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def reply(self, body, code=200):
        self.send_response(code)
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def unknown(self):
        World.bad.append(f"{self.command} {self.path}")
        self.reply({}, 500)

    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        query = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
        if url.path == "/embysrv/emby/Library/VirtualFolders":
            return self.reply([{"Name": "Movies", "CollectionType": "movies", "ItemId": "m1"},
                               {"Name": "TV", "CollectionType": "tvshows", "ItemId": "t1"}])
        service, path = url.path.strip("/").split("/api/v3/")
        keys = set(query)
        World.calls.append(("GET", f"{service}/{path}", query))
        if service == "sonarr":
            if path == "series":
                return self.reply(World.series)
            if path == "episode" and keys == {"seriesId"}:
                return self.reply(World.episodes)
            if path.startswith("episode/"):
                return self.reply(next(e for e in World.episodes if e["id"] == int(path[8:])))
            if path == "episodefile" and keys == {"seriesId"}:
                return self.reply(list(World.files.values()))
            if path == "history/series" and keys == {"seriesId"}:
                return self.reply(World.history)
            if path == "release" and keys == {"episodeId"}:
                World.cached = True
                return self.reply(World.by_episode)
            if path == "release" and keys == {"seriesId", "seasonNumber"}:
                return self.reply(World.by_season)
        else:
            if path == "movie":
                return self.reply(World.movies)
            if path.startswith("movie/"):
                return self.reply(World.movies[0])
            if path == "history/movie" and keys == {"movieId"}:
                return self.reply(World.history)
            if path == "release" and keys == {"movieId"}:
                return self.reply(World.by_movie)
        if path == "queue":
            return self.reply({"totalRecords": len(World.queue), "records": World.queue})
        if path == "manualimport" and keys == {"downloadId", "filterExistingFiles"}:
            return self.reply(World.items)
        if path == "history" and keys == {"page", "pageSize", "downloadId"}:
            return self.reply({"records": [dict(e, id=n) for n, e in enumerate(World.history)
                                           if e.get("downloadId") == query["downloadId"]]})
        if path.startswith("command/"):
            return self.reply({"status": "completed"})
        return self.unknown()

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path.startswith("/bottok/"):
            World.telegram.append(body.get("text"))
            return self.reply({"ok": True})
        if self.path.startswith("/embysrv/emby/Items/"):
            World.emby.append((urllib.parse.urlsplit(self.path).path.split("/")[4], [c[0] for c in World.calls if c[0] != "GET"]))
            return self.reply({}, 500 if World.emby_down else 200)
        World.calls.append(("POST", self.path, body))
        if self.path.endswith("/api/v3/release"):
            if World.fail_grab:
                return self.reply({"message": "Getting release from indexer failed"}, 409)
            if not World.cached:
                return self.reply({"message": "Couldn't find requested release in cache"}, 404)
            return self.reply(body)
        if self.path.endswith("/api/v3/command") and body["name"] == "ManualImport":
            if World.import_works:
                World.history.append(event("downloadFolderImported", "x", body["files"][0].get("episodeIds", [None])[0]))
            return self.reply({"id": 5}, 201)
        return self.unknown()

    def do_DELETE(self):
        World.calls.append(("DELETE", self.path, None))
        if self.path not in ("/sonarr/api/v3/episodefile/92", "/radarr/api/v3/moviefile/30"):
            return self.unknown()
        return self.reply({}, 500 if World.fail_delete else 200)


def event(kind, title, episode=722, ident="DL1", when=None, **data):
    return {"eventType": kind, "sourceTitle": title, "episodeId": episode, "downloadId": ident,
            "date": (when or NOW).isoformat(), "data": data}


server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{server.server_port}"
ma.API = BASE
os.environ.update(EMBY_URL=f"{BASE}/embysrv", EMBY_API_KEY="k")
mr.IMPORT_POLL = 0.01
for name in ("sonarr", "radarr"):
    os.environ[f"{name.upper()}_URL"] = f"{BASE}/{name}"
    os.environ[f"{name.upper()}_API_KEY"] = "k"
started = []
rp.start_follower = lambda: started.append(1)


def release(title, number=22, weight=10, **kw):
    return {"guid": f"g-{title}", "indexerId": 1, "title": title, "mappedSeriesId": 7, "episodeNumbers": [number + 1],
            "mappedSeasonNumber": 7, "mappedEpisodeNumbers": [number], "qualityWeight": weight, "size": 2 * 10 ** 9,
            "quality": {"quality": {"name": "WEBDL-1080p"}}, "languages": [{"id": 1}], "protocol": "usenet", "rejections": [], **kw}


BEES = "Roseanne.S07E23.The.Birds.and.the.Frozen.Bees.1080p.WEB-DL-{}"
PLAIN = "Roseanne.S07E23.1080p.PCOK.WEB-DL-PlayWEB"
NAMED = "Roseanne.S07E22.The.Blaming.of.the.Shrew.720p.WEB-DL-NTb"


def request(title, problem="it is the wrong episode"):
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        code = rp.main(["request", "--actor", "42", f"--problem={problem}", "--", *title.split()])
    pending = mr.unresolved_pending()
    return code, out.getvalue(), pending[-1] if pending else None


def tap(entry, choice="yes"):
    with contextlib.redirect_stderr(io.StringIO()):
        return ma.main(["tap", "--user=900", "--chat=900", "--message=5", "--", f"{choice}:{entry['key']}"])


def writes():
    return [(m, p) for m, p, _b in World.calls if m != "GET"]


print("== choosing, as with Roseanne S07E22 ==")
reset()
World.by_episode = [release(BEES.format("X"), weight=99), release(PLAIN, weight=50)]
World.by_season = [release(NAMED, 21, weight=5, rejections=["Wrong episode", "Existing file on disk is of equal or higher preference: WEBDL-1080p"])]
code, out, entry = request("Roseanne S07E22")
check("the right name wins over quality and number", code == 3 and entry["release"]["title"] == NAMED, (out, entry))
check("asking changes nothing", writes() == [])
check("the user is told why", "its name has the right episode title" in out, out)
for words in ("Problem: it is the wrong episode", f"New: {NAMED}", "Others left to try after it: 1",
              "deletes the current file right away", "from Roseanne.S07E23.The.Birds"):
    check(f"card: {words[:35]}", words in entry["detail"], entry["detail"])
check("card fits, key fits a button", len(entry["detail"]) < 1500 and len(f"mediabot:yes:{entry['key']}") <= 64)
check("asked twice, filed once", "already-pending" in request("roseanne 7x22")[1])
reset()
World.by_episode = [release(BEES.format("X"), weight=99), release(PLAIN, weight=50)]
code, out, entry = request("Roseanne season 7 episode 22")
check("without the name: a release that names none, and says it is a guess",
      entry["release"]["title"] == PLAIN and "best guess" in out, out)
reset()
World.by_episode = [release(BEES.format("X")), release(BEES.format("Y"))]
code, out, entry = request("Roseanne S07E22")
check("only wrong ones: nothing is filed, and why", code == 1 and not entry and "2x a different episode by name" in out, out)
reset()
World.history = [event("grabbed", PLAIN, ident="OLD")]
World.by_episode = [release(PLAIN, weight=99), release("Roseanne.S07E23.720p.WEB-DL-PlayWEB", weight=80),
                    release("Roseanne.S07E23.720p.WEB-DL-Other", weight=5)]
code, out, entry = request("Roseanne S07E22", "still wrong")
check("never one that was tried; another group first", entry["release"]["title"].endswith("-Other"), entry)
reset()
World.by_episode = [release(PLAIN, rejections=[why]) for why in ("Release is blocklisted", "Not enough seeders: 0. Minimum seeders: 1",
                    "SDTV is not wanted in profile", "Some new reason", "1 GB is larger than maximum allowed 0.5 GB (for x)")]
check("other rejections stand, unknown ones too", request("Roseanne S07E22")[0] == 1)
for name, change in (("season pack", {"fullSeason": True}), ("another show", {"mappedSeriesId": 99}),
                     ("two episodes", {"episodeNumbers": [22, 23]}), ("another number, no name", {"mappedEpisodeNumbers": [21]})):
    reset()
    World.by_episode = [release(PLAIN, **change)]
    check(f"not used: {name}", request("Roseanne S07E22")[0] == 1)

print("== warnings on the card ==")
reset()
World.episodes[2].update(hasFile=False, episodeFileId=0)
World.by_episode = [release(PLAIN, quality={"quality": {"name": "WEBDL-480p"}})]
entry = request("Roseanne S07E22")[2]
check("lower quality", "Careful: the new one is lower quality" in entry["detail"], entry["detail"])
check("the current file is another episode that is missing", "S07E23 The Birds and the Frozen Bees, which is missing" in entry["detail"], entry["detail"])

print("== what the user means ==")
reset()
World.by_episode = [release(PLAIN)]
for text, words in (("Roseanne", "which episode of Roseanne"), ("Office S01E01", "which one?"), ("Nope S01E01", "no show called"),
                    ("Roseanne S99E01", "has no S99E01"), ("Nope", "nothing called"), ("S01E01", "which title")):
    code, out, entry = request(text)
    check(text, code == 1 and words in out and not entry, out)
World.files[92]["id"] = 92
World.episodes[2]["episodeFileId"] = 92
check("a double episode is refused", "more than one episode" in request("Roseanne S07E22")[1])
reset()
World.by_episode = [release(PLAIN)]
World.queue = [{"id": 1, "episodeId": 722, "status": "downloading", "size": 100, "sizeleft": 50}]
check("one already on its way", "already has a download in the queue" in request("Roseanne S07E22")[1])

print("== approve ==")
reset()
World.by_episode = [release(PLAIN)]
entry = request("Roseanne S07E22")[2]
check("approved", tap(entry) == 0, World.telegram)
check("download first, then delete", writes() == [("POST", "/sonarr/api/v3/release"), ("DELETE", "/sonarr/api/v3/episodefile/92")], writes())
body = next(b for m, p, b in World.calls if m == "POST")
check("exact release, for exactly this episode", body == {"guid": f"g-{PLAIN}", "indexerId": 1, "shouldOverride": True, "seriesId": 7,
      "episodeIds": [722], "quality": {"quality": {"name": "WEBDL-1080p"}}, "languages": [{"id": 1}]}, body)
check("it is followed", len(rp.open_jobs()) == 1 and started, rp.open_jobs())
check("Emby rescans TV only, after the delete", World.emby == [("t1", ["POST", "DELETE"])], World.emby)
check("a second tap does nothing", tap(entry) == 1 and len(writes()) == 2)
check("asking meanwhile", "on its way" in request("Roseanne S07E22")[1])
reset()
World.by_episode = [release(PLAIN)]
entry = request("Roseanne S07E22")[2]
World.fail_grab = True
check("cannot start: nothing deleted", tap(entry) == 1 and [m for m, _p in writes()] == ["POST"]
      and "nothing was deleted" in World.telegram[-1] and not rp.open_jobs(), World.telegram[-1])
reset()
World.by_episode = [release(PLAIN)]
entry = request("Roseanne S07E22")[2]
World.cached = False
check("approved late: searched again, same release", tap(entry) == 0 and [m for m, _p in writes()] == ["POST", "POST", "DELETE"], writes())
reset()
World.by_episode = [release(PLAIN)]
entry = request("Roseanne S07E22")[2]
World.cached, World.by_episode = False, [release(BEES.format("X"))]
check("no longer listed: nothing else is taken", tap(entry) == 1 and ("DELETE", "/sonarr/api/v3/episodefile/92") not in writes()
      and "no longer listed" in World.telegram[-1], World.telegram[-1])
reset()
World.by_episode = [release(PLAIN)]
entry = request("Roseanne S07E22")[2]
World.episodes[1]["episodeFileId"] = 555
check("the file changed meanwhile: nothing", tap(entry) == 1 and writes() == [] and "has changed" in World.telegram[-1])
reset()
World.by_episode = [release(PLAIN)]
check("denied", tap(request("Roseanne S07E22")[2], "no") == 0 and writes() == [])
reset()
World.episodes[1].update(episodeFileId=0, hasFile=False)
World.by_episode = [release(PLAIN)]
entry = request("Roseanne S07E22")[2]
check("no file yet: only a download", "there is no file" in entry["detail"] and tap(entry) == 0 and [m for m, _p in writes()] == ["POST"], writes())

print("== a movie ==")
reset()
film = {"guid": "m", "indexerId": 2, "title": "Problem.Child.2.1991.1080p.BluRay-BBB", "mappedMovieId": 3, "qualityWeight": 9, "size": 1,
        "quality": {"quality": {"name": "Bluray-1080p"}}, "languages": [], "protocol": "torrent", "seeders": 12, "rejections": []}
World.by_movie = [dict(film, guid="same", title="Problem Child 2 1991 1080p WEB-DL-AAA", qualityWeight=99), film,
                  dict(film, guid="o", title="Problem.Child.1990.1080p-CCC", mappedMovieId=4, qualityWeight=50)]
code, out, entry = request("problem child 2", "audio is out of sync")
check("a different release of the same movie", code == 3 and entry["release"]["guid"] == "m" and "12 seeders" in entry["detail"], out)
check("approved", tap(entry) == 0 and writes() == [("POST", "/radarr/api/v3/release"), ("DELETE", "/radarr/api/v3/moviefile/30")], writes())
check("Emby rescans the movies", [e[0] for e in World.emby] == ["m1"], World.emby)
check("movie id is sent", next(b for m, _p, b in World.calls if m == "POST")["movieId"] == 3)

MOVIE = {"title": "Problem Child 2", "originalTitle": "Problem Child 2", "year": 1991, "alternateTitles": [{"title": "O Pestinha 2"}]}
for title, tier in (("Problem.Child.2.1991.1080p.BluRay.x264-GUACAMOLE", 0), ("Problem.Child.II.1991.1080p.WEB-NeX", 0),
                    ("O.Pestinha.2.1991.1080p.Bluray.Dual-CaNNIBal", 1), ("Problem.Child.2.1992.1080p-X", 1),
                    ("Problem.Child.1990.1080p.BluRay.x264-GUACAMOLE", None), ("Problem.Child.3.1995.1080p-X", None),
                    ("Problem.Child.1991.1080p-X", 2), ("Problem.Child.2.1080p-X", None)):
    check(f"movie: {title[:34]}", rp.movie_tier(title, MOVIE) == tier, rp.movie_tier(title, MOVIE))
for title, movie, tier in (("Blade.Runner.2049.2017.1080p-X", {"title": "Blade Runner 2049", "year": 2017}, 0),
                           ("Blade.Runner.1982.1080p-X", {"title": "Blade Runner 2049", "year": 2017}, None),
                           ("2012.2009.1080p-X", {"title": "2012", "year": 2009}, 0),
                           ("The.Office.Movie.2005.x-X", {"title": "Office Movie", "year": 2005}, 0)):
    check(f"movie: {title}", rp.movie_tier(title, movie) == tier, rp.movie_tier(title, movie))
reset()
World.by_movie = [dict(film, title="Problem.Child.1990.1080p.BluRay-CCC", qualityWeight=99)]
check("the first part is never taken for the second", request("Problem Child 2")[0] == 1)
reset()
World.history = [event("grabbed", "Roseanne.S07E22.The.Blaming.of.the.Shrew.DVDRip.XviD-DIMENSION", ident="OLD")]
World.by_episode = [release("Roseanne.S07E22.The.Blaming.of.the.Shrew.DVDRip.XviD-DIMENSION-Obfuscated")]
check("a repost of one that was tried is the same one", request("Roseanne S07E22")[0] == 1)
check("NTSC is not an episode name", mr.release_episode_name("Roseanne.S07E22.NTSC.DVDRip.AAC2.0.x264-BTN") == "")

print("== following it to the end ==")


def job(minutes=5, **kw):
    entry = {"key": "k", "state": "open", "service": "sonarr", "media_id": 7, "episode_id": 722, "name": "Roseanne S07E22",
             "release": PLAIN, "started": (NOW - datetime.timedelta(minutes=minutes)).isoformat(), **kw}
    return entry


grabbed = event("grabbed", PLAIN)
blocked_row = {"id": 1, "downloadId": "DL1", "episodeId": 722, "title": PLAIN, "status": "completed", "trackedDownloadState": "importBlocked",
               "trackedDownloadStatus": "warning", "series": {"id": 7, "path": "/tv/Roseanne"}, "statusMessages": [{"messages": ["Episode was not found in the grabbed release"]}]}
item = {"path": "/dl/a.mkv", "size": 5, "quality": {"quality": {"name": "x"}}, "series": {"id": 7}, "episodes": [{"id": 721}], "rejections": []}
for name, history, minutes, words in (
        ("just started", [grabbed], 5, None), ("never showed up", [], 20, "never showed up"),
        ("an older grab does not count", [event("grabbed", PLAIN, when=NOW - datetime.timedelta(days=2))], 20, "never showed up"),
        ("imported", [grabbed, event("downloadFolderImported", PLAIN)], 5, "is in the library"),
        ("imported elsewhere", [grabbed, event("downloadFolderImported", PLAIN, 721)], 5, "under a different episode"),
        ("failed", [grabbed, event("downloadFailed", PLAIN)], 5, "try the next release"),
        ("gone", [grabbed], 60, "disappeared")):
    reset()
    World.history = history
    said = rp.check_job(job(minutes), {})
    check(name, said is None if words is None else words in str(said), said)
reset()
World.history, World.queue, World.items, seen = [grabbed], [blocked_row], [item], {}
said = [rp.check_job(job(), seen) for _ in range(3)]
sent = [b for m, p, b in World.calls if m == "POST"]
check("stuck over its number: imported as the approved episode", said[:2] == [None, None] and "is in the library" in str(said[2])
      and sent[0]["files"][0]["episodeIds"] == [722], (said, sent))
for name, items, words in (("a harmful file", [dict(item, rejections=[{"reason": "Caution: Found executable file with extension: '.exe'"}])], "harmful"),
                           ("a file named after another episode", [dict(item, path="/dl/" + BEES.format("X") + ".mkv")], "not clear which episode")):
    reset()
    World.history, World.queue, World.items = [grabbed], [blocked_row], items
    said = rp.check_job(job(), {"k": 2})
    check(f"never by force: {name}", "could not be added" in said and words in said and writes() == [], said)
reset()
World.history = [grabbed, event("downloadFolderImported", PLAIN)]
rp.write_job(job())
rp.POLL = 0.01
with contextlib.redirect_stderr(io.StringIO()):
    code = rp.main(["follow"])
check("the owner gets one message, and it ends", code == 0 and not rp.open_jobs() and len(World.telegram) == 1
      and World.telegram[0].startswith("Roseanne S07E22\n✅"), World.telegram)
check("Emby rescans again when the new file is in", [e[0] for e in World.emby] == ["t1"], World.emby)
reset()
World.by_episode, World.emby_down = [release(PLAIN)], True
check("Emby down: said, and the replacement still goes on", tap(request("Roseanne S07E22")[2]) == 0
      and "Emby could not be told" in World.telegram[-1] and len(rp.open_jobs()) == 1, World.telegram[-1])
os.environ["MEDIA_BOT_ALLOW_REPAIR"] = "false"
check("kill switch", request("Roseanne S07E22")[0] == 2)
check("no unconfirmed request was made", World.bad == [], World.bad)

print()
print(f"{checks - failures}/{checks} checks passed")
sys.exit(1 if failures else 0)
