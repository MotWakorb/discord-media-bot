#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Delete one of two library files that hold the same episode, through Sonarr.
Shows both files and deletes only when "delete" is typed. Owner tool.

  ... delete_duplicate.py "Show" DELETE KEEP ["Show" DELETE KEEP ...]
  e.g. delete_duplicate.py "Muppet Babies" S01E03 S01E02

Refuses unless both names belong to the same episode, going by the release,
or by the place in the library when the release names no episode.
Needs misfiled_check.py beside it.
"""
import sys

import misfiled_check as mis


def look(mr, get, title, drop, keep):
    """((file to delete, file to keep, episode both are), "") or (None, why not)."""
    shows = [s for s in get("series") or [] if mr._title_key(s.get("title")) == mr._title_key(title)]
    if len(shows) != 1:
        return None, f"found {len(shows)} shows by that name"
    episodes = get("episode", {"seriesId": shows[0]["id"]}) or []
    files = {f["id"]: f for f in get("episodefile", {"seriesId": shows[0]["id"]}) or []}
    came_from = mis.releases(files, get, shows[0]["id"])
    found = []
    for code in (drop, keep):
        episode = next((e for e in episodes if mr.episode_code(e) == code), None)
        item = files.get((episode or {}).get("episodeFileId"))
        if not item:
            return None, f"{code} has no file"
        if sum(e.get("episodeFileId") == item["id"] for e in episodes) != 1:
            return None, f"the file of {code} holds several episodes"
        item = dict(item, release=came_from.get(item["id"]))
        found.append((item, mr.episodes_named(item["release"], episodes)[1] or episode))
    (one, first), (two, second) = found
    if one["id"] == two["id"]:
        return None, "both are the same file"
    if first["id"] != second["id"]:
        return None, f"not the same episode: {mr.episode_code(first)} and {mr.episode_code(second)}"
    return (one, two, first), ""


def line(mr, item):
    return (f"{item.get('path')}\n           {mr.record_quality(item) or 'unknown quality'}, "
            f"{(item.get('size') or 0) / 1024 ** 2:.0f} MB, from {item.get('release') or 'unknown release'}")


def main(mr, argv, ask=input):
    if not argv or len(argv) % 3:
        print(__doc__)
        return 2
    mr.load_default_env_file()
    base, key = mr.service_config("sonarr")

    def get(path, params=None):
        return mr.api_get(base, key, path, params, timeout=60)

    code = 0
    for title, drop, keep in zip(argv[::3], argv[1::3], argv[2::3]):
        drop, keep = drop.upper(), keep.upper()
        print(f"\n== {title} {drop} ==")
        pair, why = look(mr, get, title, drop, keep)
        if not pair:
            print(f"nothing deleted: {why}")
            code = 1
            continue
        one, two, episode = pair
        print(f"both should be: {mr.episode_code(episode)} {episode.get('title')}")
        print(f"  DELETE   {line(mr, one)}")
        print(f"  keep     {line(mr, two)}")
        try:
            answer = ask('Type delete to remove the DELETE file for good, or press Enter to skip: ')
        except EOFError:
            answer = ""
        if answer.strip().lower() != "delete":
            print("skipped, nothing deleted")
            continue
        try:
            mr.api_request(base, key, "DELETE", f"episodefile/{one['id']}", timeout=120)
            gone = one["id"] not in {f["id"] for f in get("episodefile", {"seriesId": one["seriesId"]}) or []}
        except mr.ApiError as exc:
            print(f"Sonarr reported a problem: {exc}")
            gone = False
        mr.audit({"actor": "owner", "command": "delete-duplicate", "service": "sonarr",
                  "target": f"{title} {drop} ({one.get('path')})", "result": "ok" if gone else "error"})
        print("deleted" if gone else "NOT confirmed as deleted, check it in Sonarr")
        code = code if gone else 1
    return code


if __name__ == "__main__":
    sys.path.insert(0, "/opt/data/skills/home-media-bot/scripts")
    import media_repair
    result = main(media_repair, sys.argv[1:])
    print("=== DELETE DONE ===")
    sys.exit(result)
