#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for media_downloads.py — offline, against local fake servers.

Run from the bundle root:  python3 tests/test_media_downloads.py

SABnzbd and qBittorrent are real HTTP servers here, so logins, refusals and
the exact requests sent are covered. Field names and states follow their source.
"""
import contextlib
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
os.environ["HERMES_HOME"] = tempfile.mkdtemp()

import media_downloads as md

mc = md.mc
checks = failures = 0


def check(name, cond, detail=""):
    global checks, failures
    checks += 1
    if cond:
        print(f"  ok  {name}")
    else:
        failures += 1
        print(f"FAIL  {name}  {detail}")


class World:
    queue = {}
    history = []
    torrents = []
    logins = 0
    old_style = False
    requests = []


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def reply(self, body, code=200, cookie=None):
        self.send_response(code)
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(body if isinstance(body, bytes) else json.dumps(body).encode())

    def do_POST(self):
        World.requests.append(("POST", self.path))
        form = urllib.parse.parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
        World.logins += 1
        if form == {"username": ["bot"], "password": ["p&ss w#rd"]}:
            return self.reply(b"Ok.", cookie="QBT_SID_8090=abc; path=/; HttpOnly")
        return self.reply(b"Fails.", 200 if World.old_style else 401)

    def do_GET(self):
        World.requests.append(("GET", self.path))
        url = urllib.parse.urlsplit(self.path)
        query = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
        if url.path == "/api":
            if query.get("apikey") != "sabkey":
                return self.reply(b"API Key Incorrect", 403)
            if query["mode"] == "queue":
                return self.reply({"queue": World.queue})
            wanted = query["nzo_ids"].split(",")
            return self.reply({"history": {"slots": [h for h in World.history if h["nzo_id"] in wanted]}})
        if url.path == "/api/v2/torrents/info":
            if ("QBT_SID_8090=abc" not in str(self.headers.get("Cookie"))
                    and self.headers.get("Authorization") != "Bearer qbkey"):
                return self.reply(b"Forbidden", 403)
            wanted = query["hashes"].split("|")
            return self.reply([t for t in World.torrents if t["hash"] in wanted])
        return self.reply(b"", 404)


server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{server.server_port}"
HASH = "ab" * 20


def configure(**env):
    for name in list(os.environ):
        if name.startswith(("SABNZBD_", "QBITTORRENT_")):
            del os.environ[name]
    os.environ.update(env)
    World.requests, World.logins, World.old_style = [], 0, False
    if os.path.exists(md.refusal_file()):
        os.unlink(md.refusal_file())


SAB = {"SABNZBD_URL": BASE, "SABNZBD_API_KEY": "sabkey"}
QBIT = {"QBITTORRENT_URL": BASE + "/", "QBITTORRENT_USERNAME": "bot",
        "QBITTORRENT_PASSWORD": "p&ss w#rd"}


def slot(ident, status="Downloading", percent=0, left="0:09:00", **kw):
    return {"nzo_id": f"SABnzbd_nzo_{ident}", "status": status, "percentage": str(percent),
            "timeleft": left, "priority": "Normal", "filename": "Private Name", **kw}


def sab_queue(*slots, speed="5000.00", paused=False, pause_int="0"):
    World.queue = {"kbpersec": speed, "paused": paused, "pause_int": pause_int, "slots": list(slots)}


def rec(ident, **kw):
    return {"id": ident, "movieId": 2, "downloadId": f"SABnzbd_nzo_{ident}", "status": "queued",
            "trackedDownloadState": "downloading", "trackedDownloadStatus": "ok",
            "size": 1000, "sizeleft": 1000, "movie": {"title": "Beta", "year": 2020}, **kw}


def say(*records):
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        found = md.summary(list(records))
    return (found or ("", ""))[1].split(" · via ")[0], err.getvalue()


print("== SABnzbd ==")
configure(**SAB)
sab_queue(slot("a", percent=62), slot("b", left="0:40:00"), slot("c", "Paused", 10), slot("d", left="1:10:00"))
check("downloading", say(rec("a"))[0] == "downloading now, 62% done, about 9 minutes left", say(rec("a")))
check("behind one other", say(rec("b"))[0] == "waiting its turn, 1 download ahead of it, "
      "about 40 minutes left including those", say(rec("b")))
check("paused jobs do not count as ahead", "2 downloads ahead" in say(rec("d"))[0], say(rec("d")))
check("one paused", say(rec("c"))[0] == "paused, 10% done", say(rec("c")))
sab_queue(slot("a", percent=62), paused=True, pause_int="12:30")
check("everything paused, with the time left", say(rec("a"))[0] ==
      "paused, because all downloads are paused for about 12 minutes more, 62% done", say(rec("a")))
sab_queue(slot("a", percent=62, left="0:00:00"), speed="0.00")
check("no data", "no data is coming in right now, 62% done" in say(rec("a"))[0], say(rec("a")))
sab_queue(slot("a", "Propagating", left="0:00:00"), slot("b", left="0:05:00"))
check("held after posting, and the next one runs", "only just posted" in say(rec("a"))[0]
      and say(rec("b"))[0].startswith("downloading now"), say(rec("a")))
sab_queue()
for status, words in (("Extracting", "downloaded, now being unpacked"), ("Repairing", "downloaded, now being repaired"),
                      ("Queued", "downloaded, waiting to be unpacked"), ("Failed", "the download failed")):
    World.history = [{"nzo_id": "SABnzbd_nzo_a", "status": status}]
    check(f"after download: {status}", say(rec("a"))[0] == words, say(rec("a")))
World.history = [{"nzo_id": "SABnzbd_nzo_a", "status": "Completed"}]
check("finished there: the server's own word counts", say(rec("a", trackedDownloadState="importPending"))[0]
      == "download finished, being added to the library")
configure(SABNZBD_URL=BASE, SABNZBD_API_KEY="wrong")
text, err = say(rec("a"))
check("refused key: fallback, said on stderr, key not shown",
      text == "waiting in the download queue, not started yet" and "key was refused" in err and "wrong" not in err, text + err)

UUID = "3f2b8c1e-9d4a-4c6b-8e7f-0a1b2c3d4e5f"
configure(**SAB)
sab_queue(slot("x", percent=62, nzo_id=UUID))
check("SABnzbd 5 ids", say(rec("x", downloadId=UUID))[0] == "downloading now, 62% done, about 9 minutes left"
      and md.app_of([rec("x", downloadId=UUID)]) == " · via SABnzbd", say(rec("x", downloadId=UUID)))
sab_queue()
World.history = [{"nzo_id": UUID, "status": "Extracting"}]
check("SABnzbd 5 ids while unpacking", say(rec("x", downloadId=UUID))[0] == "downloaded, now being unpacked")

print("== qBittorrent ==")
configure(**QBIT)


def torrent(name, **kw):
    World.torrents = [{"hash": HASH, "state": name, "progress": 0.4, "eta": 720, "priority": 0,
                       "num_seeds": 3, "num_complete": 9, "name": "Private Name", **kw}]
    return say(rec("t", downloadId=HASH.upper()))[0]


for name, extra, words in (
        ("downloading", {}, "downloading now, 40% done, about 12 minutes left"),
        ("forcedDL", {"eta": 8640000}, "downloading now, 40% done"),
        ("stalledDL", {"num_seeds": 0, "num_complete": 0}, "stalled: no one is sharing the full file right now, 40% done"),
        ("stalledDL", {}, "stalled: no data is coming in right now, 40% done"),
        ("queuedDL", {"progress": 0, "priority": 4}, "waiting its turn, number 4 in line"),
        ("stoppedDL", {}, "paused, 40% done"), ("pausedDL", {}, "paused, 40% done"),
        ("metaDL", {"progress": 0}, "just starting: still looking for the file details"),
        ("missingFiles", {}, "stopped with an error, 40% done"),
        ("stalledUP", {"progress": 1}, "downloaded, waiting to be added to the library, 100% done")):
    got = torrent(name, **extra)
    check(f"{name} {extra}", words.startswith(got) or got == words, got)
check("only our torrent is asked for", all(f"hashes={HASH}" in p for m, p in World.requests if m == "GET"))
configure(QBITTORRENT_URL=BASE, QBITTORRENT_API_KEY="qbkey")
check("API key instead of a login", "downloading now" in torrent("downloading") and World.logins == 0)
for old in (False, True):
    configure(**dict(QBIT, QBITTORRENT_PASSWORD="nope"))
    World.old_style = old
    results = [say(rec("t", downloadId=HASH)) for _ in range(5)]
    check(f"a refused login is tried once, never five times (old={old})", World.logins == 1, World.logins)
    check("and the answer falls back", "waiting in the download queue" in results[-1][0]
          and "nope" not in results[0][1] + results[-1][1], results[-1])
os.environ["QBITTORRENT_PASSWORD"] = "p&ss w#rd"
check("a corrected login works at once", "downloading now" in torrent("downloading"))

print("== nothing but reading ==")
configure(**SAB, **QBIT)
for name, call in (("pause", lambda: md.sab_get("pause")),
                   ("queue delete", lambda: md.sab_get("queue", name="delete", value="all")),
                   ("torrent delete", lambda: md.qbit_get("/api/v2/torrents/delete", {}))):
    try:
        call()
        refused = False
    except md.ApiError as exc:
        refused = "refused:" in str(exc)
    check(f"{name} is refused before sending", refused and not World.requests, World.requests)

print("== several downloads of one show ==")
sab_queue(slot("a", percent=62), slot("b", left="0:40:00"), slot("c", left="1:10:00"))
shows = [rec(i, episodeId=n) for n, i in enumerate("abc", 1)]
check("summed up", say(*shows)[0] == "3 downloads: 1 downloading now, 62% done, about 9 minutes left; "
      "2 waiting, the last with about 70 minutes left (3 episodes in the queue)", say(*shows)[0])
pack = [rec(n, downloadId="SABnzbd_nzo_a", episodeId=n) for n in (1, 2, 3)]
check("a season pack is one download", say(*pack)[0] ==
      "downloading now, 62% done, about 9 minutes left (3 episodes in the queue)", say(*pack)[0])
check("nothing queued", md.summary([]) is None)
for status, words in (("delay", "held back on purpose"), ("downloadClientUnavailable", "downloader cannot be reached"),
                      ("warning", "reports a problem")):
    check(f"never sent to a downloader: {status}", words in say(rec("x", downloadId=None, status=status))[0])
check("times", [md.duration(m) for m in (0.2, 1, 90, 160, 4000)]
      == ["about 1 minute", "about 1 minute", "about 90 minutes", "about 3 hours", "about 3 days"])

print("== which app ==")
for records, app in (([rec("a")], " · via SABnzbd"), ([rec("a", downloadId=HASH.upper())], " · via qBittorrent"),
                     ([rec("a"), rec("b", downloadId=HASH)], " · via SABnzbd and qBittorrent"),
                     ([rec("a", downloadId="x1", downloadClient="Deluge")], " · via Deluge"),
                     ([rec("a", downloadId=None)], "")):
    check(f"app{app or ': unknown is left out'}", md.app_of(records) == app, md.app_of(records))
check("the title lookup names it", md.summary([rec("a")])[1].endswith(" · via SABnzbd"))

print("== reasons ==")
for said, words, fixable in (
        ("Found matching movie via grab history, but release was matched to movie by ID. Manual Import required.",
         "does not match the title, so a person has to confirm", True),
        ("Series title mismatch; automatic import is not possible.", "does not match the title", True),
        ("No files found are eligible for import in /data/usenet/Some Movie", "no usable video file", False),
        ("Caution: Found executable file with extension: '.exe'", "could be harmful", False),
        ("Caution: Found potentially dangerous file with extension: .lnk", "could be harmful", False),
        ("Sample", "only a sample", False),
        ("Unable to determine if file is a sample", "could not be checked", True),
        ("Episode has a TBA title and recently aired", "no official title yet", True),
        ("Not enough free space", "out of disk space", False),
        ("[/data/x] is not a valid local path. You may need a Remote Path Mapping.", "cannot find the downloaded files", False),
        ("Unpacking failed, archive requires a password", "locked with a password", False),
        ("Aborted, cannot be completed - https://sabnzbd.org/not-complete", "parts of the download are missing", False)):
    got = md.explain(said)
    check(said[:45], words in got[0] and got[1] is fixable, got)
for said, left in (("Something new broke in /data/secret dir/x.mkv", "Something new broke in"),
                   ("Odd error [C:\\media\\x]", "Odd error"), ("See http://192.0.2.20:7879/x", "See"), ("/only/a/path", "")):
    check(f"unknown message keeps no path: {left}", md.explain(said)[0] == left, md.explain(said))
configure(**SAB)
sab_queue()
World.history = [{"nzo_id": "SABnzbd_nzo_a", "status": "Failed", "fail_message": "Repair failed, not enough repair blocks (12 short)"}]
check("why it failed, from SABnzbd", say(rec("a"))[0] ==
      "the download failed: parts of the download are missing, so it cannot be completed", say(rec("a")))
check("why it failed, from the queue", "locked with a password" in say(
    rec("a", trackedDownloadState="failedPending", errorMessage="archive requires a password"))[0])
pending = dict(status="completed", trackedDownloadState="importPending")
check("pending with a warning is stuck", "no official title yet" in say(rec("a", **pending, trackedDownloadStatus="warning",
      statusMessages=[{"messages": ["Episode has a TBA title and recently aired"]}]))[0])
check("pending without one is not", say(rec("a", **pending))[0] == "download finished, being added to the library")
sab_queue(slot("a", percent=62), slot("b", left="0:40:00"))
World.history = []

print("== the queue listing ==")
os.environ.update({"SONARR_URL": "http://sonarr", "SONARR_API_KEY": "k",
                   "RADARR_URL": "http://radarr", "RADARR_API_KEY": "k"})


def listing(sonarr=(), radarr=(), down=()):
    def api_get(base, _key, path, params):
        assert path == "queue", path
        if base in down:
            raise mc.ApiError("cannot reach the server")
        rows = list(sonarr if "sonarr" in base else radarr)
        start = (params["page"] - 1) * params["pageSize"]
        return {"totalRecords": len(rows), "records": rows[start:start + params["pageSize"]]}

    mc.api_get = api_get
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = md.cmd_queue()
    return code, out.getvalue()


def episode(ident, number, title="Severance", **kw):
    return rec(ident, movie=None, movieId=None, seriesId=5, episodeId=number, series={"title": title},
               episode={"seasonNumber": 2, "episodeNumber": number}, **kw)


blocked = {"status": "completed", "trackedDownloadState": "importBlocked",
           "statusMessages": [{"title": "One or more episodes expected in this release were not imported or missing from the release",
                               "messages": []}, {"title": "a.mkv", "messages": [
               "Not an upgrade for existing episode file(s). Existing quality: WEBDL-1080p. New Quality HDTV-720p."]}]}
code, out = listing([episode("b", 1)] + [episode(f"z{n}", n, "Old Show", **blocked) for n in range(58)], [rec("a")])
check("live ones first, stuck ones grouped by title", code == 0 and out ==
      "In the download queue: 2\n- ⬇️ Beta (2020) — downloading now, 62% done, about 9 minutes left · via SABnzbd\n"
      "- ⏳ Severance S02E01 — waiting its turn, 1 download ahead of it, about 40 minutes left including those · via SABnzbd\n"
      "Stuck, not moving on without help: 58\n"
      "- ⚠️ Old Show (58 downloads) — downloaded, but stuck: the library already has WEBDL-1080p, "
      "and this one is HDTV-720p · via SABnzbd\n" + md.IMPORT_HINT + "\n", out)
check("no paths, no other downloads", "/secret" not in out and "Private" not in out)
check("empty", listing()[1] == "Nothing is downloading right now.\n")
code, out = listing([], [rec("a")], down=("http://sonarr",))
check("half down: says which half", "Beta" in out and "The queue for shows could not be read." in out, out)
code, out = listing(down=("http://sonarr", "http://radarr"))
check("all down is not 'nothing'", code == 1 and "Nothing is" not in out, out)
os.environ["SABNZBD_URL"] = "http://127.0.0.1:1"
check("downloader down is admitted", "may be a little behind" in listing([], [rec("a")])[1])
check("long queue capped", "(and 25 more)" in listing([], [rec(n, downloadId=None, id=n) for n in range(40)])[1])

print()
print(f"{checks - failures}/{checks} checks passed")
sys.exit(1 if failures else 0)
