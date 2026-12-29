#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for importing stuck downloads and the Telegram approval — offline.

Run from the bundle root:  python3 tests/test_media_import.py

One local server plays Radarr, Sonarr and Telegram. Field names and command
bodies follow the ManualImport code of both projects.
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
HOME = tempfile.mkdtemp()
os.environ.update(HERMES_HOME=HOME, TELEGRAM_BOT_TOKEN="tok", TELEGRAM_HOME_CHANNEL="900")

import media_approve as ma
import media_repair as mr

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
    queue = {"radarr": [], "sonarr": []}
    files = {}       # download id -> manualimport items
    library = []
    episodes = []
    history = []     # imported download ids
    commands = []
    telegram = []
    ignore = False   # the command "succeeds" but nothing is imported
    telegram_down = False


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def reply(self, body, code=200):
        self.send_response(code)
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        query = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
        service, path = url.path.strip("/").split("/api/v3/")
        if path == "queue":
            rows = World.queue[service]
            return self.reply({"totalRecords": len(rows), "records": rows})
        if path == "manualimport":
            assert query["filterExistingFiles"] == "false"
            if "movieId" in query or "seriesId" in query:  # as older versions do
                return self.reply(World.library)
            return self.reply(World.files.get(query["downloadId"], []))
        if path == "episode":
            return self.reply(World.episodes)
        if path == "system/status":
            return self.reply({"version": "4.0"})
        if path == "history":
            return self.reply({"records": [
                {"id": n, "eventType": "downloadFolderImported"}
                for n, d in enumerate(World.history) if d == query["downloadId"]]})
        if path.startswith("command/"):
            return self.reply({"status": "completed"})
        return self.reply({}, 404)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path.startswith("/bottok/"):
            if World.telegram_down:
                return self.reply({}, 502)
            World.telegram.append((self.path.rsplit("/", 1)[1], body))
            return self.reply({"ok": True})
        World.commands.append((self.path, body))
        if not World.ignore:
            for item in body["files"]:
                World.history.append(item["downloadId"])
                for rows in World.queue.values():
                    rows[:] = [r for r in rows if r["downloadId"] != item["downloadId"]]
        return self.reply({"id": 5, "status": "queued"}, 201)


server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{server.server_port}"
ma.API = BASE
mr.IMPORT_POLL = 0.01
for name in ("sonarr", "radarr"):
    os.environ[f"{name.upper()}_URL"] = f"{BASE}/{name}"
    os.environ[f"{name.upper()}_API_KEY"] = "k"
BY_ID = ("Found matching movie via grab history, but release was matched to movie by ID. "
         "Manual Import required.")


def stuck(ident, title="Problem Child 2", year=1991, media=3, why=BY_ID, **kw):
    return {"id": abs(hash(ident)) % 10 ** 9, "downloadId": ident, "movieId": media, "title": f"{title}.1080p-GRP",
            "movie": {"id": media, "title": title, "year": year}, "status": "completed",
            "trackedDownloadState": "importBlocked", "trackedDownloadStatus": "warning",
            "statusMessages": [{"title": "x", "messages": [why]}], **kw}


def stuck_episode(ident, number):
    record = stuck(ident, why="Found matching series via grab history, but release was matched to series by ID.")
    record.pop("movie"), record.pop("movieId")
    record.update(seriesId=7, episodeId=100 + number, title=f"Expedition.Unknown.S15E{number:02d}.1080p",
                  series={"id": 7, "title": "Expedition Unknown", "year": 2015},
                  episode={"seasonNumber": 15, "episodeNumber": number})
    return record


def video(ident, movie=3, episodes=None, reject=(), size=4 * 1024 ** 3, weight=10, series=7):
    item = {"path": f"/data/secret/{ident}/{size}.mkv", "folderName": ident, "size": size, "qualityWeight": weight,
            "quality": {"quality": {"id": 7, "name": "Bluray-1080p"}, "revision": {"version": 1}},
            "languages": [{"id": 1, "name": "English"}], "releaseGroup": "GRP", "indexerFlags": 0,
            "downloadId": ident, "rejections": [{"reason": r, "type": "permanent"} for r in reject]}
    if episodes is None:
        item["movie"] = {"id": movie} if movie else None
    else:
        item.update(series={"id": series}, episodes=[{"id": e} for e in episodes], releaseType="singleEpisode")
    return item


def setup(radarr=(), sonarr=(), files=None):
    World.queue = {"radarr": list(radarr), "sonarr": list(sonarr)}
    World.files, World.history, World.commands, World.telegram = files or {}, [], [], []
    World.ignore = World.telegram_down = False
    World.library, World.episodes = [], []
    if os.path.exists(mr.pending_path()):
        os.unlink(mr.pending_path())


def run(*args):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = mr.main(list(args))
    return code, out.getvalue() + err.getvalue()


def ask(title):
    code, out = run("import", "--actor", "42", "--", title)
    key = next((line.split(": ", 1)[1] for line in out.splitlines() if line.startswith("pending-request")), "")
    return code, out, key


def tap(payload, user="900"):
    with contextlib.redirect_stderr(io.StringIO()):
        return ma.main(["tap", f"--user={user}", "--chat=900", "--message=55", "--", payload])


print("== a movie, from question to import ==")
setup([stuck("A"), stuck("B", "Other Film", 2001, 4)], files={"A": [video("A", reject=[BY_ID])], "B": [video("B", 4)]})
code, out, key = ask("Problem Child 2")
check("held, with the reason in plain words", code == 3 and "does not match the title" in out, out)
check("nothing imported yet", World.commands == [])
ma.send_card(key)
method, card = World.telegram[0]
buttons = [b["callback_data"] for b in card["reply_markup"]["inline_keyboard"][0]]
check("card goes to the owner with both buttons", method == "sendMessage" and card["chat_id"] == "900"
      and buttons == [f"mediabot:yes:{key}", f"mediabot:no:{key}"], card)
check("buttons fit Telegram's limit", max(len(b) for b in buttons) <= 64)
check("card says what and why", "Problem Child 2 (1991)" in card["text"] and "Bluray-1080p, 4.0 GB" in card["text"]
      and "does not match the title" in card["text"] and "/data" not in card["text"], card["text"])
check("asking again does not file twice", "already-pending" in ask("problem child 2")[1])
check("a stranger's tap does nothing", tap(f"yes:{key}", "666") == 2 and World.commands == []
      and len(mr.unresolved_pending()) == 1)
check("the owner's tap works", tap(f"yes:{key}") == 0 and len(World.commands) == 1, World.telegram[-1])
path, body = World.commands[0]
check("the exact import command", path == "/radarr/api/v3/command" and body == {
    "name": "ManualImport", "importMode": "auto", "files": [{
        "path": f"/data/secret/A/{4 * 1024 ** 3}.mkv", "folderName": "A", "movieId": 3, "downloadId": "A",
        "quality": {"quality": {"id": 7, "name": "Bluray-1080p"}, "revision": {"version": 1}},
        "languages": [{"id": 1, "name": "English"}], "releaseGroup": "GRP", "indexerFlags": 0}]}, body)
edits = [b for m, b in World.telegram if m == "editMessageText"]
check("card shows progress, then the result, without buttons", len(edits) == 2 and "working on it" in edits[0]["text"]
      and "imported 1 of 1" in edits[1]["text"] and not any("reply_markup" in e for e in edits), edits)
check("a second tap changes nothing", tap(f"yes:{key}") == 1 and len(World.commands) == 1
      and "already handled" in World.telegram[-1][1]["text"])

print("== deny ==")
setup([stuck("A")], files={"A": [video("A")]})
key = ask("Problem Child 2 (1991)")[2]
check("denied", tap(f"no:{key}") == 0 and World.commands == [] and not mr.unresolved_pending()
      and "Denied" in World.telegram[-1][1]["text"])
check("can be asked again after a denial", ask("Problem Child 2")[0] == 3)

print("== never imported ==")
for name, item, words in (
        ("a harmful file", video("A", reject=["Caution: Found executable file with extension: '.exe'"]), "harmful"),
        ("a sample", video("A", reject=["Sample"]), "only a sample"),
        ("another movie's file", video("A", movie=99), "different title")):
    setup([stuck("A")], files={"A": [item]})
    code, out, key = ask("Problem Child 2")
    check(name, code == 1 and words in out and not key and not mr.unresolved_pending(), out)
setup([stuck("A")])
check("no files at all", "no video files" in ask("Problem Child 2")[1])
setup([stuck("A")], files={"A": [video("A")]})
key = ask("Problem Child 2")[2]
World.files["A"] = [video("A", reject=["Caution: Found executable file with extension: '.exe'"])]
check("checked again when approved", tap(f"yes:{key}") == 1 and World.commands == []
      and "harmful" in World.telegram[-1][1]["text"], World.telegram[-1])

print("== choosing files ==")
setup([stuck("A")], files={"A": [video("A", size=10), video("A", size=99)]})
tap("yes:" + ask("Problem Child 2")[2])
check("one movie, the biggest file", [f["path"] for f in World.commands[0][1]["files"]] == ["/data/secret/A/99.mkv"])
setup([stuck("A", why="Not an upgrade for existing movie file. Existing quality: Bluray-1080p. New Quality WEBDL-720p.")],
      files={"A": [video("A", reject=["Not an upgrade for existing movie file. Existing quality: Bluray-1080p. New Quality WEBDL-720p."])]})
ma.send_card(ask("Problem Child 2")[2])
check("the owner is warned about replacing a better file", "Careful: this replaces" in World.telegram[0][1]["text"]
      and "already has Bluray-1080p, and this one is WEBDL-720p" in World.telegram[0][1]["text"], World.telegram[0])

print("== a show with many stuck episodes ==")
rows = [stuck_episode(f"E{n}", n) for n in range(1, 59)]
files = {f"E{n}": [video(f"E{n}", episodes=[100 + n])] for n in range(1, 59)}
files["E2"] = [video("E2", episodes=[555])]
files["E3"] = [video("E3", episodes=[])]
setup(sonarr=rows, files=files)
code, out, key = ask("Expedition Unknown")
ma.send_card(key)
text = World.telegram[0][1]["text"]
check("one card for all of them", "58 download(s)" in out and "57 file(s)" in text and "(and 57 more)" in text, text)
check("the wrong episode is left alone", "different episode" in text, text)
check("approved", tap(f"yes:{key}") == 0 and len(World.commands) == 57, len(World.commands))
sent = {f["downloadId"]: f for _p, b in World.commands for f in b["files"]}
check("episode ids and series are sent", sent["E1"]["episodeIds"] == [101] and sent["E1"]["seriesId"] == 7
      and sent["E1"]["releaseType"] == "singleEpisode" and "movieId" not in sent["E1"])
check("a single unnamed file is the episode that was asked for", sent["E3"]["episodeIds"] == [103])
check("result counts", "imported 57 of 57" in World.telegram[-1][1]["text"], World.telegram[-1][1]["text"])
setup(sonarr=[stuck_episode("E1", 1), stuck_episode("E2", 2)], files=files)
code, out, key = ask("Expedition Unknown S15E01")
check("a single episode", "1 download(s)" in out and mr.unresolved_pending()[0]["download_ids"] == ["E1"], out)

print("== season numbers that differ between sites ==")
row = stuck_episode("P", 5)
row.update(title="Expedition.Unknown.2018.S15E05.Treasure.of.the.Pirates.Queen.720p-GRP", episodeId=405)
row["series"]["path"] = "/tv/Expedition Unknown"
names = [{"id": 405, "seasonNumber": 14, "episodeNumber": 5, "title": "Lost City"},
         {"id": 505, "seasonNumber": 15, "episodeNumber": 5, "title": "Treasure of the Pirate's Queen"}]
setup(sonarr=[row], files={"P": [video("P", episodes=[405])]})
World.episodes = [names[0], dict(names[1], hasFile=True)]
code, out, key = ask("Expedition Unknown")
check("really an episode we have: refused", code == 1 and not key and "already in the library" in out, out)
World.episodes = names
code, out, key = ask("Expedition Unknown")
ma.send_card(key)
check("really a missing episode: offered under its own number", "1 of them go in under the episode" in
      World.telegram[-1][1]["text"] and "S15E05 Treasure of the Pirate's Queen (was meant for S14E05)"
      in World.telegram[-1][1]["text"], World.telegram[-1])
check("and imported as that episode", tap(f"yes:{key}") == 0
      and World.commands[0][1]["files"][0]["episodeIds"] == [505], World.commands)
setup(sonarr=[row], files={"P": [video("P", episodes=[405]), video("P", episodes=[405])]})
World.episodes = names
check("two files: not guessed", "not clear which episode" in ask("Expedition Unknown")[1])
setup(sonarr=[row], files={"P": [video("P", episodes=[405])]})
World.episodes = [names[0]]
code, out, key = ask("Expedition Unknown")
check("a name that fits nothing is refused", code == 1 and "matches no episode" in out, out)
World.episodes = [dict(names[0], title="Treasure of the Pirate's Queen"), dict(names[1], title="Lost City")]
check("the right name goes through", ask("Expedition Unknown")[0] == 3)
World.episodes = [dict(e, title="TBA") for e in names]
check("no names known: the episode check still decides", ask("Expedition Unknown")[0] == 3)
setup(sonarr=[row], files={"P": [dict(video("P", episodes=[405]), path="/tv/Expedition Unknown/Season 14/x.mkv")]})
World.library = [video("LIB", episodes=[405])]
code, out, key = ask("Expedition Unknown")
check("a library file is never imported", code == 1 and "already in the library" in out, out)

known = [{"id": n, "title": t} for n, t in enumerate((
    "Treasure of the Warrior Queen", "Lindbergh's Lost Rivals", "Lost City", "The Secret", "The Secret Solved",
    "The Hunt for Our Ancient Ancestors", "Revealing Our Ancient Ancestors"))]
for name, number in (("The.Warrior.Queens.Treasure", 0), ("Lindberghs.Lost.Rival", 1), ("The.Secret", 3),
                     ("The.Secret.Solved", 4), ("Revealing.Our.Ancient.Ancestors", 6), ("Lost.City.of.Something.Else", None),
                     ("Brand.New.Thing", None)):
    got = mr.episodes_named(f"Show.2018.S08E05.{name}.720p.DSCP.WEB-DL.DDP2.0-GRP", known)[1]
    check(f"name: {name}", (got or {}).get("id") == number, got)
for release in ("Show.S08E05.720p.WEB-GRP", "Show.S08E05.1080p", "Show S08E05", "Show.2018.WEB"):
    check(f"no name in {release}", mr.release_episode_name(release) == "", mr.release_episode_name(release))

print("== when things go wrong ==")
setup([stuck("A")], files={"A": [video("A")]})
key = ask("Problem Child 2")[2]
World.ignore = True
check("a command that did nothing is not a success", tap(f"yes:{key}") == 1
      and "did not import it" in World.telegram[-1][1]["text"], World.telegram[-1])
setup([stuck("A")], files={"A": [video("A")]})
key = ask("Problem Child 2")[2]
World.queue["radarr"] = []
check("fixed itself meanwhile", tap(f"yes:{key}") == 0 and World.commands == []
      and "nothing is stuck any more" in World.telegram[-1][1]["text"])
setup([stuck("A", "Alien", 1979, 1), stuck("B", "Aliens Return", 2001, 2)], files={"A": [video("A", 1)]})
check("exact title wins", ask("Alien")[0] == 3)
setup([stuck("A", "Alien One", 1979, 1), stuck("B", "Alien Two", 2001, 2)])
check("two titles fit: asks which", "which one?" in ask("alien")[1])
check("not stuck", "nothing called 'Dune'" in ask("Dune")[1])
setup([stuck("A", trackedDownloadState="downloading")])
check("still downloading is not stuck", ask("Problem Child 2")[0] == 1)
setup([stuck("A")], files={"A": [video("A")]})
key = ask("Problem Child 2")[2]
World.telegram_down = True
err = io.StringIO()
with contextlib.redirect_stderr(err):
    code = ma.main(["card", key])
check("Telegram down: reported, token not shown", code == 1 and "HTTP 502" in err.getvalue() and "tok" not in err.getvalue(), err.getvalue())
check("the approval still works without the card", tap(f"yes:{key}") == 0 and len(World.commands) == 1)
os.environ["MEDIA_BOT_ALLOW_REPAIR"] = "false"
check("kill switch", ask("Problem Child 2")[0] == 2)
os.environ.pop("MEDIA_BOT_ALLOW_REPAIR")
os.environ.update(TELEGRAM_HOME_CHANNEL="-100123", TELEGRAM_ALLOWED_USERS="900, 901,@x")
check("a group chat: the listed people", ma.owner_ids() == ["900", "901"])
os.environ.update(TELEGRAM_HOME_CHANNEL="", TELEGRAM_ALLOWED_USERS="")
check("no owner set: nobody may approve", ma.owner_ids() == [] and tap("yes:x") == 2)

print()
print(f"{checks - failures}/{checks} checks passed")
sys.exit(1 if failures else 0)
