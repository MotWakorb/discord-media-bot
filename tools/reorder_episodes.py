#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Put misfiled episodes in order, also when they sit in each other's places.

  ... reorder_episodes.py "Show A" "Show B"            shows the plan, changes nothing
  ... reorder_episodes.py --apply "Show A" "Show B"    carries it out
  --skip S01E09                                        leave that file out
  --move S03E05=S03E06                                 where a file belongs, when its
                                                       release name is not recognised

Every step moves one file into an empty place: a swap parks one file in an
episode that has none, usually a special, and brings it back. Files stay put
when their place is held by a file that is not moving, or when Sonarr would
delete subtitles beside them. Stops at the first step that fails.
Needs fix_episode_numbers.py and misfiled_check.py beside it.
"""
import argparse
import os
import sys

import fix_episode_numbers as fix
import misfiled_check as mis


def make_plan(findings, episodes, held):
    """(steps, stays). findings: {episode id now: episode id it belongs to}.
    A step is (from, to, parked); stays: {episode id: reason}."""
    files = {e["id"] for e in episodes if e.get("hasFile")}
    going, stays = dict(findings), {}
    for source in [s for s in going if s in held]:
        stays[source] = "has subtitle or other files that Sonarr would delete"
        del going[source]
    targets = list(going.values())
    for source in [s for s in going if targets.count(going[s]) > 1]:
        stays[source] = "another file belongs in the same place"
        del going[source]
    while True:  # what waits for a file that stays, stays too
        stuck = [s for s, t in going.items() if t in files and t not in going]
        if not stuck:
            break
        for source in stuck:
            stays[source] = "its place is held by a file that is not moving"
            del going[source]
    free = sorted((e for e in episodes if not e.get("hasFile") and e["id"] not in going.values()),
                  key=lambda e: (e.get("seasonNumber") != 0, e.get("seasonNumber"), e.get("episodeNumber")))
    steps = []
    while going:
        source = next((s for s, t in going.items() if t not in files), None)
        if source is None:  # only circles are left: open one
            if not free:
                stays.update({s: "a swap needs one episode without a file to park in" for s in going})
                break
            source = next(iter(going))
            place = free[0]["id"]
            steps.append((source, place, True))
            files.discard(source)
            files.add(place)
            going[place] = going.pop(source)
            continue
        target = going.pop(source)
        steps.append((source, target, False))
        files.discard(source)
        files.add(target)
    return steps, stays


def one_show(mr, base, key, show, skip, apply, told=()):
    def get(path, params=None):
        return mr.api_get(base, key, path, params, timeout=60)

    episodes = get("episode", {"seriesId": show["id"]}) or []
    by_id = {e["id"]: e for e in episodes}
    files = {f["id"]: f for f in get("episodefile", {"seriesId": show["id"]}) or []}
    unnamed = len(files) - len(mis.releases(files, get, show["id"]))
    found = [f for f in mis.judge(mr, show, get)[0] if mr.episode_code(f[1]) not in skip]
    came_from = mis.releases(files, get, show["id"])
    by_code = {mr.episode_code(e): e for e in episodes}
    for source, target in told:
        one, two = by_code.get(source), by_code.get(target)
        item = files.get((one or {}).get("episodeFileId"))
        shared = sum(e.get("episodeFileId") == (item or {}).get("id") for e in episodes)
        if not item or not two or source == target or shared != 1:
            print(f"\n--move {source}={target} ignored: "
                  + ("no such place" if not one or not two else "no single file to move there"))
            continue
        found = [f for f in found if f[1]["id"] != one["id"]]
        found.append((True, one, two, f"{came_from.get(item['id']) or 'unknown release'} (you said so)"))
    beside = fix.extras(mr, base, key, show["id"])
    held = {e["id"] for e in episodes if e.get("episodeFileId") in beside}
    steps, stays = make_plan({e["id"]: real["id"] for _sure, e, real, _r in found}, episodes, held)

    def name(number):
        return f"{mr.episode_code(by_id[number])} {by_id[number].get('title')}"

    print(f"\n== {show['title']}: {len(found)} misfiled, {len(steps)} step(s), {len(stays)} staying; {unnamed} file(s) of unknown release ==")
    moving = {e["id"] for _s, e, _r, _n in found}
    for sure, episode, real, release in found:
        holder = files.get(real.get("episodeFileId"))
        place = ("empty" if not holder else "held by one that moves too" if real["id"] in moving else
                 f"HELD by {holder.get('sceneName') or os.path.basename(str(holder.get('relativePath')))}")
        print(f"- {name(episode['id'])} -> {name(real['id'])}{'' if sure else ' (possible)'} | from {release} | place: {place}")
        if episode["id"] in stays:
            print(f"    STAYS: {stays[episode['id']]}"
                  + (f": {', '.join(beside[episode['episodeFileId']][:3])}" if episode["id"] in held else ""))
    if not apply:
        return 0
    where = {e["id"]: files.get(e.get("episodeFileId")) for e in episodes}
    for source, target, parked in steps:
        number, said = fix.move_file(mr, base, key, show["id"], where[source], by_id[source], by_id[target])
        if number is None:
            print(f"STOPPED: {name(source)} -> {name(target)}: {said}. Steps after this one were not done.")
            return 1
        print(f"  {'parked' if parked else 'moved'} {mr.episode_code(by_id[source])} -> {mr.episode_code(by_id[target])}: {said}")
        where[source] = None
        where[target] = next(f for f in get("episodefile", {"seriesId": show["id"]}) if f["id"] == number)
    left = [f for f in mis.judge(mr, show, get)[0] if mr.episode_code(f[1]) not in skip]
    print(f"  still misfiled by name: {len(left)}. Sonarr forgets the release name of a moved file, "
          "so play one to be sure.")
    return 0


def main(mr, argv):
    parser = argparse.ArgumentParser(prog="reorder_episodes.py")
    parser.add_argument("shows", nargs="+")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--skip", action="append", default=[])
    parser.add_argument("--move", action="append", default=[], metavar="FROM=TO")
    args = parser.parse_args(argv)
    told = [tuple(m.upper().split("=")) for m in args.move]
    if any(len(pair) != 2 for pair in told) or (told and len(args.shows) != 1):
        print("--move needs FROM=TO, and exactly one show")
        return 2
    mr.load_default_env_file()
    base, key = mr.service_config("sonarr")
    known = mr.api_get(base, key, "series", timeout=60) or []
    recycle = (mr.api_get(base, key, "config/mediamanagement") or {}).get("recycleBin")
    print(f"{'APPLYING' if args.apply else 'PLAN ONLY, nothing is changed'}; Sonarr recycle bin: {'set' if recycle else 'not set'}")
    code = 0
    for title in args.shows:
        match = [s for s in known if mr._title_key(s.get("title")) == mr._title_key(title)]
        if len(match) != 1:
            print(f"\n{title}: found {len(match)} shows by that name")
            code = 1
            continue
        code = one_show(mr, base, key, match[0], {c.upper() for c in args.skip}, args.apply, told) or code
        if code and args.apply:
            break
    return code


if __name__ == "__main__":
    sys.path.insert(0, "/opt/data/skills/home-media-bot/scripts")
    import media_repair
    result = main(media_repair, sys.argv[1:])
    print("=== REORDER DONE ===")
    sys.exit(result)
