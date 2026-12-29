#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Read-only: look through every show for files that sit under the wrong
episode, by comparing the episode name in the release a file came from with
Sonarr's episode titles. Changes nothing. Owner tool, run on the box.

  ... misfiled_check.py            all shows
  ... misfiled_check.py --all      also list every finding, not 5 per show

LIKELY: the release name is exactly another episode's title (two words or
more). POSSIBLE: close, or a one-word title; look before believing it.
Files whose release name holds no episode name cannot be judged and are counted.
"""
import sys

SHOW = 5


def releases(files, get, series_id):
    """{file id: the release it came from}. A file that Sonarr linked to another
    episode is a new record without a release name, while the history of that
    episode still tells of the file before it: only events of this very file
    count. Without one the release is unknown."""
    known = {number: item["sceneName"] for number, item in files.items() if item.get("sceneName")}
    if len(known) < len(files):
        for event in get("history/series", {"seriesId": series_id}) or []:
            data = {str(k).lower(): v for k, v in (event.get("data") or {}).items()}
            number = str(data.get("fileid") or "")
            if event.get("eventType") == "downloadFolderImported" and number.isdigit() and int(number) in files:
                known.setdefault(int(number), event.get("sourceTitle"))
    return known


def judge(mr, show, get):
    """(findings, checked, unknown) for one show."""
    episodes = get("episode", {"seriesId": show["id"]}) or []
    files = {f["id"]: f for f in get("episodefile", {"seriesId": show["id"]}) or []}
    under = {}
    for episode in episodes:
        if episode.get("episodeFileId") in files:
            under.setdefault(episode["episodeFileId"], []).append(episode)
    came_from = releases({n: files[n] for n in under}, get, show["id"])
    findings, checked, unknown = [], 0, 0
    for number, mine in under.items():
        release = came_from.get(number)
        name, real = mr.episodes_named(release, episodes)
        if len(mine) != 1 or not real:
            unknown += 1
            continue
        checked += 1
        if real["id"] == mine[0]["id"]:
            continue
        words = mr.name_words(name)
        likely = len(words) > 1 and words == mr.name_words(real.get("title"))
        findings.append((likely, mine[0], real, release))
    return sorted(findings, key=lambda f: (not f[0], mr.episode_code(f[1]))), checked, unknown


def main(mr, everything=False):
    mr.load_default_env_file()
    base, key = mr.service_config("sonarr")

    def get(path, params=None):
        return mr.api_get(base, key, path, params, timeout=60)

    shows = sorted(get("series") or [], key=lambda s: str(s.get("title")))
    total = likely_total = checked_total = unknown_total = 0
    unread, shifted, blind = [], [], []
    for show in shows:
        if not (show.get("statistics") or {}).get("episodeFileCount", 1):
            continue
        try:
            findings, checked, unknown = judge(mr, show, get)
        except mr.ApiError as exc:
            unread.append(f"{show.get('title')} ({exc})")
            continue
        total += 1
        checked_total += checked
        unknown_total += unknown
        if unknown and not checked:
            blind.append(show.get("title"))
        if show.get("useSceneNumbering"):
            shifted.append(show.get("title"))
        if not findings:
            continue
        likely = sum(f[0] for f in findings)
        likely_total += likely
        print(f"\n{show.get('title')}: {likely} likely, {len(findings) - likely} possible, "
              f"of {checked} checked (translated numbers: {'yes' if show.get('useSceneNumbering') else 'no'})")
        for sure, episode, real, release in findings if everything else findings[:SHOW]:
            print(f"  {'LIKELY  ' if sure else 'POSSIBLE'} {mr.episode_code(episode)} {episode.get('title')} -> "
                  f"{mr.episode_code(real)} {real.get('title')} ({'have it' if real.get('hasFile') else 'missing'})"
                  f" | {str(release)[:90]}")
        if len(findings) > SHOW and not everything:
            print(f"  (and {len(findings) - SHOW} more)")
    print(f"\n== {total} shows with files: {checked_total} files checked, {likely_total} likely misfiled; "
          f"{unknown_total} files could not be judged ==")
    print(f"shows using TheXEM's numbers: {len(shifted)}" + (f": {', '.join(map(str, shifted))}" if shifted else ""))
    print(f"shows where no file could be judged: {len(blind)}" + (
        f": {', '.join(map(str, blind[:15]))}" + (" ..." if len(blind) > 15 else "") if blind else ""))
    if unread:
        print(f"could not be read: {', '.join(unread)}")
    return 1 if unread else 0


if __name__ == "__main__":
    sys.path.insert(0, "/opt/data/skills/home-media-bot/scripts")
    import media_repair
    code = main(media_repair, "--all" in sys.argv[1:])
    print("=== CHECK DONE ===")
    sys.exit(code)
