#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for tools/fix_episode_numbers.py — offline, with a small fake Sonarr.

Run from the bundle root:  python3 tests/test_fix_episode_numbers.py
"""
import contextlib
import io
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "docker", "skills", "home-media-bot", "scripts"), os.path.join(ROOT, "tools")]
os.environ.update(HERMES_HOME=tempfile.mkdtemp(), SONARR_URL="http://sonarr", SONARR_API_KEY="k")

import fix_episode_numbers as fix
import media_repair as mr

mr.IMPORT_POLL = 0
checks = failures = 0


def check(name, cond, detail=""):
    global checks, failures
    checks += 1
    failures += not cond
    print(f"  ok  {name}" if cond else f"FAIL  {name}  {detail}")


def episode(number, season, episode_number, title, file=0):
    return {"id": number, "seasonNumber": season, "episodeNumber": episode_number, "title": title,
            "episodeFileId": file, "hasFile": bool(file)}


class Sonarr:
    def __init__(self, stuck=False):
        self.stuck, self.commands = stuck, []
        self.episodes = [episode(75, 7, 5, "Siberia's Coldest Case", 1), episode(85, 8, 5, "Treasure of the Warrior Queen"),
                         episode(79, 7, 9, "Cracking The Secret", 2), episode(94, 9, 4, "The Quest for El Dorado", 3),
                         episode(104, 10, 4, "Lindbergh's Lost Rivals", 4)]
        self.files = {1: "Show.S08E05.The.Warrior.Queens.Treasure.720p.WEB", 2: "Show.S07E09.Cracking.the.Secret.720p.WEB",
                      3: None, 4: "Show.S10E04.Lindberghs.Lost.Rival.720p.WEB"}

    def get(self, _base, _key, path, params=None, timeout=0):
        if path == "series":
            return [{"id": 7, "title": "Expedition Unknown"}, {"id": 8, "title": "Other"}]
        if path == "episode":
            return [dict(e) for e in self.episodes]
        if path == "episodefile":
            return [{"id": n, "sceneName": s, "path": f"/tv/{n}.mkv", "relativePath": f"Season/{n}.mkv",
                     "quality": {"q": 1}, "releaseGroup": "GRP"} for n, s in self.files.items()]
        if path == "history/series":
            return [{"eventType": "downloadFolderImported", "episodeId": 94, "date": "2026", "sourceTitle":
                     "Show.S10E04.Lindberghs.Lost.Rival.720p.WEB", "data": {"FileId": "3"}}]
        if path == "rename":
            return []
        if path == "filesystem":
            return {"files": [{"name": f"{n}.mkv"} for n in self.files]}
        assert path == "command/1", f"not a Sonarr path: {path}"
        return {"status": "completed"}

    def request(self, _base, _key, _method, _path, body=None, **_kw):
        self.commands.append(body)
        if body["name"] == "ManualImport" and not self.stuck:
            item = body["files"][0]
            old = int(os.path.basename(item["path"])[:-4])
            self.files[old + 100] = self.files.pop(old)
            for e in self.episodes:
                if e["episodeFileId"] == old:
                    e.update(episodeFileId=0, hasFile=False)
                if e["id"] in item["episodeIds"]:
                    e.update(episodeFileId=old + 100, hasFile=True)
        return 201, {"id": 1}


def run(world, *codes):
    mr.api_get, mr.api_request = world.get, world.request
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = fix.main(mr, "expedition unknown", list(codes))
    return code, out.getvalue()


world = Sonarr()
code, out = run(world)
check("only looks without codes", code == 0 and not world.commands and "2 file(s) under the wrong episode" in out
      and "S07E05 Siberia's Coldest Case: really S08E05" in out and "S07E09" not in out, out)
code, out = run(world, "s07e05", "S09E04", "S07E09")
check("moves the file to its real episode", code == 0 and "S07E05: moved to S08E05" in out, out)
check("exact commands", world.commands == [
    {"name": "ManualImport", "importMode": "auto", "files": [{"path": "/tv/1.mkv", "quality": {"q": 1},
     "releaseGroup": "GRP", "seriesId": 7, "episodeIds": [85]}]},
    {"name": "RenameFiles", "seriesId": 7, "files": [101]}], world.commands)
check("never on top of a file that is there", "S09E04: S10E04 already has a file, left alone" in out, out)
check("a right one is left alone", "S07E09: not under the wrong episode" in out, out)
chain = Sonarr()
chain.episodes = [episode(1, 13, 4, "Sharks", 1), episode(2, 13, 5, "Lost Bomber", 2), episode(3, 13, 6, "Atlantis Found"),]
chain.files = {1: "Show.S13E04.Lost.Bomber.720p", 2: "Show.S13E05.Atlantis.Found.720p"}
chain.episodes[0].update(sceneSeasonNumber=14, sceneEpisodeNumber=4)
code, out = run(chain, "S13E05", "S13E04")
check("a chain moves from its end", "S13E05: moved to S13E06" in out and "S13E04: moved to S13E05" in out, out)
check("numbering is shown", "season 13: 1, e.g. S13E04=release S14E04" in out, out)
code, out = run(Sonarr(stuck=True), "S07E05")
check("a move that did not happen is reported", code == 1 and "did NOT move" in out, out)

print()
print(f"{checks - failures}/{checks} checks passed")
sys.exit(1 if failures else 0)
