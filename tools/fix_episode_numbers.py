#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Find library files of a show that sit under the wrong episode, going by the
episode name in the release they came from, and move the ones you list.

  ... fix_episode_numbers.py "Expedition Unknown"                    only looks
  ... fix_episode_numbers.py "Expedition Unknown" S07E05 S09E04      moves these

A file moves only when its real episode has no file yet. List a chain from its end:
S13E06 before S13E05, so that each move frees the next place. It is linked to the
right episode and then renamed by Sonarr, as its Manage Episodes screen does.
No video is deleted or downloaded. Owner tool, run on the box. Needs
misfiled_check.py beside it.
"""
import os
import sys
import time

import misfiled_check as mis

WAIT = 600


def command(mr, base, key, body):
    """Run a Sonarr command and wait for it. True when it completed."""
    _, started = mr.api_request(base, key, "POST", "command", body=body)
    deadline = time.monotonic() + WAIT
    while time.monotonic() < deadline:
        status = str((mr.api_get(base, key, f"command/{started['id']}") or {}).get("status")).lower()
        if status in ("completed", "failed", "aborted", "cancelled", "orphaned"):
            return status == "completed"
        time.sleep(mr.IMPORT_POLL)
    return False


def misplaced(mr, base, key, series_id):
    """(episodes, [(file, episode it is under, episode it really is, release)])"""
    episodes = mr.api_get(base, key, "episode", {"seriesId": series_id}, timeout=60) or []
    files = {f["id"]: f for f in mr.api_get(base, key, "episodefile", {"seriesId": series_id}, timeout=60) or []}
    came_from = mis.releases(files, lambda path, params: mr.api_get(base, key, path, params, timeout=60), series_id)
    found = []
    for episode in episodes:
        item = files.get(episode.get("episodeFileId"))
        shared = [e for e in episodes if item and e.get("episodeFileId") == item["id"]]
        if not item or len(shared) != 1:
            continue
        release = came_from.get(item["id"])
        real = mr.episodes_named(release, episodes)[1]
        if real and real["id"] != episode["id"]:
            found.append((item, episode, real, release))
    return episodes, found


# Written again by Sonarr or Emby when missing; anything else is worth keeping.
REMADE = {".nfo", ".jpg", ".jpeg", ".png", ".tbn", ".bif"}


def extras(mr, base, key, series_id):
    """{file id: [names]} of subtitles and the like beside the videos. Linking
    a video to another episode makes Sonarr delete those it knows. A folder
    that cannot be listed counts as having some: Sonarr returns it as empty."""
    folders = {}
    for item in mr.api_get(base, key, "episodefile", {"seriesId": series_id}, timeout=60) or []:
        folder, _, name = str(item.get("path") or "").rpartition("/")
        folders.setdefault(folder + "/", []).append((item["id"], name))
    found = {}
    for folder, videos in folders.items():
        listing = mr.api_get(base, key, "filesystem", {"path": folder, "includeFiles": "true"}, timeout=60) or {}
        names = [str(f.get("name")) for f in listing.get("files") or []]
        for number, video in videos:
            stem = os.path.splitext(video)[0]
            beside = [n for n in names if n != video and n.startswith((stem + ".", stem + "-"))
                      and os.path.splitext(n)[1].lower() not in REMADE]
            if video not in names:
                beside = ["(its folder could not be read)"]
            if beside:
                found[number] = beside
    return found


def move_file(mr, base, key, series_id, item, episode, real, note=""):
    """Link a file to an episode that has none, then let Sonarr rename it.
    (new file id, new name), or (None, what went wrong)."""
    def state():
        return {e["id"]: e for e in mr.api_get(base, key, "episode", {"seriesId": series_id}, timeout=60)}

    now = state()
    if now[real["id"]].get("hasFile"):
        return None, "the place is taken"
    if now[episode["id"]].get("episodeFileId") != item["id"]:
        return None, "the file is not where it was"
    body = {name: item.get(name) for name in ("path", "quality", "languages", "releaseGroup",
                                              "indexerFlags", "releaseType") if item.get(name) is not None}
    body.update(seriesId=series_id, episodeIds=[real["id"]])
    command(mr, base, key, {"name": "ManualImport", "importMode": "auto", "files": [body]})
    after = state()
    moved = after[real["id"]].get("hasFile") and not after[episode["id"]].get("hasFile")
    mr.audit({"actor": "owner", "command": "renumber", "service": "sonarr", "result": "ok" if moved else "error",
              "target": f"{mr.episode_code(episode)} -> {mr.episode_code(real)} {note}".strip()})
    if not moved:
        return None, "Sonarr did not link it"
    number = after[real["id"]]["episodeFileId"]
    command(mr, base, key, {"name": "RenameFiles", "seriesId": series_id, "files": [number]})
    # Sonarr skips a rename when the name is taken, without saying so.
    left = {r.get("episodeFileId") for r in mr.api_get(base, key, "rename", {"seriesId": series_id}, timeout=60) or []}
    if number in left:
        return None, "linked, but the file could not be renamed"
    name = next((f.get("relativePath") for f in mr.api_get(
        base, key, "episodefile", {"seriesId": series_id}, timeout=60) if f["id"] == number), "?")
    return number, os.path.basename(str(name))


def numbering(mr, show, episodes):
    """Whether Sonarr translates release numbers for this show (TheXEM)."""
    moved = {}
    for e in episodes:
        scene = (e.get("sceneSeasonNumber"), e.get("sceneEpisodeNumber"))
        if None not in scene and scene != (e.get("seasonNumber"), e.get("episodeNumber")):
            moved.setdefault(e.get("seasonNumber"), []).append(
                f"{mr.episode_code(e)}=release S{scene[0]:02d}E{scene[1]:02d}")
    print(f"monitored: {show.get('monitored')}, translates release numbers: {show.get('useSceneNumbering')}, "
          f"episodes with a different release number: {sum(map(len, moved.values()))}")
    for season, lines in sorted(moved.items()):
        print(f"  season {season}: {len(lines)}, e.g. {', '.join(lines[:2])}")


def main(mr, title, codes):
    mr.load_default_env_file()
    base, key = mr.service_config("sonarr")
    shows = [s for s in mr.api_get(base, key, "series", timeout=60) or []
             if mr._title_key(s.get("title")) == mr._title_key(title)]
    if len(shows) != 1:
        print(f"found {len(shows)} shows called {title}")
        return 1
    show = shows[0]
    _episodes, found = misplaced(mr, base, key, show["id"])
    print(f"{show['title']}: {len(found)} file(s) under the wrong episode")
    for item, episode, real, release in found:
        print(f"- {mr.episode_code(episode)} {episode.get('title')}: really {mr.episode_code(real)} "
              f"{real.get('title')} ({'have it too' if real.get('hasFile') else 'missing'}) | {release}")
    numbering(mr, show, _episodes)
    failed = 0
    for code in [c.upper() for c in codes]:
        # Fresh every time: a move can free the place the next one needs.
        found = misplaced(mr, base, key, show["id"])[1]
        match = next((f for f in found if mr.episode_code(f[1]) == code), None)
        if not match:
            print(f"{code}: not under the wrong episode, left alone")
            continue
        item, episode, real, release = match
        if real.get("hasFile"):
            print(f"{code}: {mr.episode_code(real)} already has a file, left alone")
            continue
        beside = extras(mr, base, key, show["id"]).get(item["id"])
        if beside:
            print(f"{code}: has {len(beside)} subtitle or other file(s) that Sonarr would delete, left alone")
            continue
        number, said = move_file(mr, base, key, show["id"], item, episode, real, f"({release})")
        if number is None:
            print(f"{code}: did NOT move, check it in Sonarr: {said}")
            failed += 1
            continue
        print(f"{code}: moved to {mr.episode_code(real)}, file is now {said}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.path.insert(0, "/opt/data/skills/home-media-bot/scripts")
    import media_repair
    code = main(media_repair, sys.argv[1], sys.argv[2:])
    print("=== FIX DONE ===")
    sys.exit(code)
