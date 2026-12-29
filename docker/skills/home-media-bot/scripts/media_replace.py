#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""media-replace — swap a wrong or broken video for a different release.

  request [--actor ID] [--problem TEXT] -- <title>
        "Roseanne S07E22" or a movie. Looks through the release list of
        Sonarr/Radarr, picks the best one not tried before, and files it for
        owner approval (exit 3). Changes nothing.
  follow
        Watch approved replacements until they are in the library. Runs by
        itself after an approval and when the bot starts.

On approval the new download is started first and the current file is deleted
right after it, so a release that cannot be started costs nothing.

Releases are judged by name only. A movie's name and year must fit: Radarr
itself also lists other parts of a series. For an episode, in order: the right episode name, whatever
the number; no episode name; a name that fits no episode. One that names a
different episode is never used, nor one that was downloaded before.

Stdlib only. Exit codes: 0 = done / 1 = not possible / 2 = not allowed / 3 = held.
"""
import argparse
import concurrent.futures
import datetime
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import media_downloads as md
import media_repair as mr

ApiError = mr.ApiError
ERRORS = (mr.ApiError, md.ApiError)  # two modules, two classes
apply_config_file = mr.apply_config_file
load_default_env_file = mr.load_default_env_file

SEARCH_TIMEOUT = 75       # someone is waiting in chat
APPROVED_TIMEOUT = 180
POLL = 30
BLOCKED_POLLS = 3         # stuck this often in a row before it is imported by force
START_LIMIT = 15 * 60     # to show up in the history
LOST_LIMIT = 45 * 60      # gone from the queue without an outcome
GIVE_UP = 3 * 86400

CODE = re.compile(r"\bS(\d{1,4})[ ._-]*E(\d{1,4})\b|\b(\d{1,2})x(\d{1,3})\b|"
                  r"\bseason (\d{1,4}),? episode (\d{1,4})\b", re.I)
# Rejections about the file that is about to go, or about numbers, which are
# judged here by name. Any other one stands: size, profile, blocklist, seeders.
IGNORED = re.compile(
    r"existing file|.*grab event in history|(episode|series|movie) is not monitored|"
    r"one or more episodes is not monitored|wrong (episode|season)$|episode wasn.t requested|"
    r"unable to identify correct episode|proper for old file|.*does not match existing release group|"
    r"unable to determine release group for the existing|existing release group is unknown|"
    r"last episode in this season aired|waiting for better quality", re.I)
# Added by those who post a release again; the video is the same.
REPOST = re.compile(r"(?:-(?:RP|1|NZBGeek|Obfuscat(?:ed|ion)|Scrambled|sample|Pre|postbot|xpost|Rakuv[a-z0-9]*|"
                    r"WhiteRev|BUYMORE|AsRequested|AlternativeToRequested|GEROV|Z0iDS3N|Chamele0n|4P|4Planet|"
                    r"AlteZachen|RePACKPOST))+$", re.I)
ROMAN = {"ii": "2", "iii": "3", "iv": "4", "v": "5", "vi": "6", "vii": "7", "viii": "8", "ix": "9"}
MOVIE_WHY = ("its name and year fit the movie",
             "it goes by another known title of the movie, or its year is one off",
             "its year fits but its name is one I don't know, so this is a guess")
WHY = ("its name has the right episode title",
       "its name has no episode title, so this is a best guess",
       "its episode title matches nothing I know, so this is a guess")


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc)


def parse_time(text):
    try:
        return datetime.datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None


def get(service, path, params=None, timeout=20):
    return mr.api_get(*mr.service_config(service), path, params, timeout=timeout)


# ---------------------------------------------------------------- the title

def pick(rows, words):
    """The rows a title means: exact names first, else all words in the name."""
    want = mr._title_key(words)
    names = [(r, {mr._title_key(r.get("title")), mr._title_key(f"{r.get('title')} {r.get('year')}"),
                  mr._title_key(re.sub(r" \(\d{4}\)$", "", str(r.get("title"))))}) for r in rows]
    return [r for r, keys in names if want in keys] or [
        r for r, keys in names if want and set(want.split()) <= set(max(keys, key=len).split())]


def one_of(rows, words):
    if len(rows) > 1:
        raise mr.ResolveError(f"'{words}' fits several titles: " + ", ".join(
            f"{r.get('title')} ({r.get('year')})" for r in rows[:6]) + " — which one?")
    return rows[0]


def find_target(text):
    """What to replace, as a dict. Raises ResolveError with a line for the user."""
    text = " ".join(str(text or "").split())
    code = CODE.search(text)
    words = (text[:code.start()] if code else text).strip(" -–:,.")
    if not words:
        raise mr.ResolveError("which title is it?")
    if not code:
        movies = pick(get("radarr", "movie") or [], words) if mr.service_config("radarr") else []
        shows = pick(get("sonarr", "series") or [], words) if mr.service_config("sonarr") else []
        if shows and not movies:
            raise mr.ResolveError(f"which episode of {shows[0].get('title')} is it? I need the season "
                                  "and episode number, like S02E05")
        if not movies:
            raise mr.ResolveError(f"nothing called '{words}' is in the library")
        movie = one_of(movies, words)
        return {"service": "radarr", "media_id": movie["id"], "movie": movie, "file": movie.get("movieFile") or None,
                "name": f"{movie.get('title')} ({movie.get('year')})", "episodes": [], "episode": None}
    season, number = (int(g) for g in code.groups() if g)
    shows = pick(get("sonarr", "series") or [], words) if mr.service_config("sonarr") else []
    if not shows:
        raise mr.ResolveError(f"no show called '{words}' is in the library")
    show = one_of(shows, words)
    episodes = get("sonarr", "episode", {"seriesId": show["id"]}) or []
    episode = next((e for e in episodes if (e.get("seasonNumber"), e.get("episodeNumber")) == (season, number)), None)
    if not episode:
        raise mr.ResolveError(f"{show.get('title')} has no S{season:02d}E{number:02d}")
    item = None
    if episode.get("episodeFileId"):
        item = next((f for f in get("sonarr", "episodefile", {"seriesId": show["id"]}) or []
                     if f["id"] == episode["episodeFileId"]), None)
        if item and sum(e.get("episodeFileId") == item["id"] for e in episodes) > 1:
            raise mr.ResolveError("that file holds more than one episode, so I can't replace just this one")
    return {"service": "sonarr", "media_id": show["id"], "episode": episode, "episodes": episodes, "file": item,
            "translated": bool(show.get("useSceneNumbering")),
            "name": f"{show.get('title')} {mr.episode_code(episode)} {episode.get('title') or ''}".strip()}


def target_key(target):
    number = target["episode"]["id"] if target["episode"] else target["media_id"]
    return hashlib.sha256(f"{target['service']}:{number}".encode()).hexdigest()[:12]


def history(service, media_id, episode_id=None):
    path, params = (("history/movie", {"movieId": media_id}) if service == "radarr"
                    else ("history/series", {"seriesId": media_id}))
    return [e for e in get(service, path, params, timeout=40) or []
            if episode_id is None or e.get("episodeId") == episode_id]


def came_from(item, events):
    """The release a file came from. Only events of this very file count: the
    history of an episode also tells of files that were there before."""
    if item.get("sceneName"):
        return item["sceneName"]
    for event in events:
        data = {str(k).lower(): v for k, v in (event.get("data") or {}).items()}
        if event.get("eventType") == "downloadFolderImported" and str(data.get("fileid")) == str(item["id"]):
            return event.get("sourceTitle")
    return None


# ---------------------------------------------------------------- the choice

def search(target, timeout):
    """The release list. For a show with translated numbers the season's list
    too: the right release may carry a number the episode search never asks for."""
    if target["service"] == "radarr":
        return get("radarr", "release", {"movieId": target["media_id"]}, timeout) or []
    asks = [{"episodeId": target["episode"]["id"]}]
    if target.get("translated"):
        asks.append({"seriesId": target["media_id"], "seasonNumber": target["episode"]["seasonNumber"]})
    found, errors = {}, []
    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        for job in [pool.submit(get, "sonarr", "release", ask, timeout) for ask in asks]:
            try:
                for release in job.result() or []:
                    found.setdefault((release.get("indexerId"), release.get("guid")), release)
            except ERRORS as exc:
                errors.append(exc)
    if len(errors) == len(asks):
        raise errors[0]
    return list(found.values())


def same_name(release):
    """Key for "the same release", however it was posted."""
    return mr._title_key(REPOST.sub("", str(release or "").strip()))


def movie_name(text):
    """"Problem Child II" and "Problem.Child.2" as the same words."""
    return " ".join(ROMAN.get(w, w) for w in mr._title_key(re.sub(r"['’`]", "", str(text or ""))).split()
                    if w not in ("the", "a", "an", "and"))


def movie_tier(title, movie):
    """0 to 2 as in MOVIE_WHY, or None when the release is another movie."""
    year = movie.get("year") or 0
    years = [m for m in re.finditer(r"(?<!\d)(?:19|20)\d\d(?!\d)", title) if m.start() > 0]
    # A title may hold a year itself (Blade Runner 2049 2017): the last one counts.
    if not years:
        return None
    name, off = movie_name(title[:years[-1].start()]), abs(int(years[-1][0]) - year)
    if off <= 1 and name in {movie_name(movie.get("title")), movie_name(movie.get("originalTitle"))} - {""}:
        return 1 if off else 0
    if off == 0:
        known = {movie_name(a.get("title")) for a in movie.get("alternateTitles") or []}
        return 1 if name in known else 2
    return None


def group_of(release):
    match = re.search(r"-([A-Za-z0-9]+)(?:\[[^\]]*\])?$", REPOST.sub("", str(release or "").strip()))
    return match[1].casefold() if match else ""


def judge(release, target, tried):
    """(tier, "") when usable, else (None, why not)."""
    title = str(release.get("title") or "")
    if same_name(title) in tried:
        return None, "tried before"
    mine = release.get("mappedMovieId") if target["service"] == "radarr" else release.get("mappedSeriesId")
    if mine != target["media_id"]:
        return None, "a different title"
    if not target["episode"]:
        tier = movie_tier(title, target["movie"])
        if tier is None:
            return None, "a different movie by name or year"
    else:
        if release.get("fullSeason") or len(release.get("episodeNumbers") or []) != 1:
            return None, "a season pack or several episodes"
        name, real = mr.episodes_named(title, target["episodes"])
        wanted = target["episode"]
        numbered = (release.get("mappedSeasonNumber") == wanted["seasonNumber"]
                    and list(release.get("mappedEpisodeNumbers") or []) == [wanted["episodeNumber"]])
        if real:
            if real["id"] != wanted["id"]:
                return None, "a different episode by name"
            tier = 0
        elif not numbered:
            return None, "a different episode by number"
        else:
            tier = 2 if name else 1
    for reason in release.get("rejections") or []:
        if not IGNORED.match(str(reason)):
            return None, "not allowed by the settings: " + mr.truncate(md.PATH_START.split(str(reason))[0], 60)
    return tier, ""


def choose(releases, target, tried, bad_groups):
    """(best first [(tier, release)], [why the others are out])"""
    good, out = [], []
    for release in releases:
        tier, why = judge(release, target, tried)
        if tier is None:
            out.append(why)
        else:
            good.append((tier, group_of(release.get("title")) in bad_groups,
                         -(release.get("qualityWeight") or 0), -(release.get("customFormatScore") or 0),
                         release.get("releaseWeight") or 0, len(good), release))
    # The same release is often listed by several indexers.
    seen, unique = set(), []
    for row in sorted(good, key=lambda r: r[:6]):
        name = same_name(row[-1].get("title"))
        if name not in seen:
            seen.add(name)
            unique.append((row[0], row[-1]))
    return unique, out


# ---------------------------------------------------------------- the request

def size_text(count):
    return f"{(count or 0) / 1024 ** 3:.1f} GB"


def cmd_request(args):
    code = mr.preflight(args)
    if code:
        return code
    try:
        target = find_target(" ".join(args.title))
        service, item, episode = target["service"], target["file"], target["episode"]
        pkey = f"replace:{service}:{target_key(target)}"
        if any(e["key"] == pkey for e in mr.unresolved_pending()):
            print(f"already-pending: {target['name']}\npending-request: {pkey}")
            return 3
        if any(j["key"] == pkey for j in open_jobs()):
            print(f"a replacement for {target['name']} was already approved and is on its way")
            return 1
        busy = [r for r in md.all_records(service) if (
            r.get("episodeId") == episode["id"] if episode else r.get("movieId") == target["media_id"])]
        if busy:
            print(f"{target['name']} already has a download in the queue: {md.summary(busy)[1]}")
            return 1
        events = history(service, target["media_id"], episode["id"] if episode else None)
        release_now = came_from(item, events) if item else None
        releases = search(target, SEARCH_TIMEOUT)
    except mr.ResolveError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except ERRORS as exc:
        print(f"the release list could not be read, nothing was changed: {exc}", file=sys.stderr)
        return 1
    used = [release_now] + [e.get("sourceTitle") for e in events if e.get("eventType") == "grabbed"]
    tried = {same_name(t) for t in used if t}
    good, out = choose(releases, target, tried, {group_of(t) for t in used if t} - {""})
    if not good:
        print(f"no other usable release of {target['name']} was found. {len(releases)} listed"
              + (f": {mr.tally(out)}" if out else ""), file=sys.stderr)
        return 1
    tier, best = good[0]
    why = (WHY if episode else MOVIE_WHY)[tier]
    detail = [f"Problem: {mr.truncate(' '.join(str(args.problem or 'not said').split()), 200)}"]
    if item:
        detail.append(f"Now: {mr.record_quality(item) or 'unknown quality'}, {size_text(item.get('size'))}, "
                      f"from {release_now or 'an unknown release'}")
    else:
        detail.append("Now: there is no file")
    detail.append(f"New: {best.get('title')}\n  {mr.record_quality(best) or 'unknown quality'}, "
                  f"{size_text(best.get('size'))}, {best.get('protocol') or '?'}"
                  + (f", {best['seeders']} seeders" if best.get("seeders") is not None else ""))
    detail.append(f"Why this one: {why}")
    detail.append(f"Others left to try after it: {len(good) - 1}")
    if item and mr.quality_rank(mr.record_quality(best)) and mr.quality_rank(mr.record_quality(item)) and (
            mr.quality_rank(mr.record_quality(best)) < mr.quality_rank(mr.record_quality(item))):
        detail.append("Careful: the new one is lower quality.")
    if item and episode:
        real = mr.episodes_named(release_now, target["episodes"])[1]
        if real and real["id"] != episode["id"] and not real.get("hasFile"):
            detail.append(f"Careful: by its name the current file is {mr.episode_code(real)} {real.get('title')}, "
                          "which is missing. Approving deletes it.")
    detail.append("Approving starts the new download and deletes the current file right away."
                  if item else "Approving starts the download.")
    mr.append_pending({
        "key": pkey, "status": "pending", "actor": args.actor, "command": "replace", "service": service,
        "media_id": target["media_id"], "episode_id": episode["id"] if episode else None,
        "file_id": item["id"] if item else None, "target": target["name"], "detail": "\n".join(detail),
        "release": {k: best.get(k) for k in ("guid", "indexerId", "title", "quality", "languages")}})
    mr.audit({"actor": args.actor, "command": "replace", "service": service, "target": target["name"],
              "result": "owner-gated", "detail": best.get("title")})
    print(f"OWNER-GATE: replacement for {target['name']}: found a different release; {why}")
    print(f"pending-request: {pkey}")
    return 3


# ---------------------------------------------------------------- approved

def current_file(entry):
    if entry["service"] == "radarr":
        return ((get("radarr", f"movie/{entry['media_id']}") or {}).get("movieFile") or {}).get("id")
    return (get("sonarr", f"episode/{entry['episode_id']}") or {}).get("episodeFileId") or None


def grab(entry):
    """Start exactly the approved release. The server keeps a release list for
    30 minutes; after that the list is fetched again."""
    service, release = entry["service"], entry["release"]
    body = {"guid": release["guid"], "indexerId": release["indexerId"], "shouldOverride": True,
            "quality": release["quality"], "languages": release.get("languages") or []}
    if service == "radarr":
        body["movieId"] = entry["media_id"]
        ask = [{"movieId": entry["media_id"]}]
    else:
        body.update(seriesId=entry["media_id"], episodeIds=[entry["episode_id"]])
        episode = get("sonarr", f"episode/{entry['episode_id']}") or {}
        ask = [{"episodeId": entry["episode_id"]},
               {"seriesId": entry["media_id"], "seasonNumber": episode.get("seasonNumber")}]
    base, key = mr.service_config(service)
    try:
        mr.api_request(base, key, "POST", "release", body=body, timeout=60)
        return
    except ERRORS as exc:
        if "HTTP 404" not in str(exc):
            raise
    for params in ask:
        listed = get(service, "release", params, APPROVED_TIMEOUT) or []
        if any((r.get("guid"), r.get("indexerId")) == (release["guid"], release["indexerId"]) for r in listed):
            mr.api_request(base, key, "POST", "release", body=body, timeout=60)
            return
    raise ApiError("the chosen release is no longer listed")


def run_replace(entry):
    """The approved replacement, called through media_repair's approval."""
    service, name = entry["service"], entry.get("target")
    try:
        if current_file(entry) != entry.get("file_id"):
            print("The file has changed since this was asked, so nothing was done. Ask again if it is still wrong.")
            return 1
        started = utc_now()
        grab(entry)
    except ERRORS as exc:
        print(f"The new download could not be started, so nothing was deleted: {exc}")
        mr.audit({"actor": entry.get("actor"), "command": "replace", "service": service, "target": name,
                  "result": "error", "detail": str(exc)})
        return 1
    print("⬇️ The new download was started.")
    code = 0
    if entry.get("file_id"):
        kind = "moviefile" if service == "radarr" else "episodefile"
        try:
            mr.api_request(*mr.service_config(service), "DELETE", f"{kind}/{entry['file_id']}", timeout=60)
            print("🗑 The old file was deleted.")
            if not mr.emby_refresh(service):
                print("⚠️ Emby could not be told, so it may list the old one for a while.")
        except ERRORS as exc:
            print(f"⚠️ The old file could not be deleted: {exc}")
            code = 1
    mr.audit({"actor": entry.get("actor"), "command": "replace", "service": service, "target": name,
              "result": "ok" if code == 0 else "error", "detail": f"{entry['release']['title']}; owner-approved"})
    write_job({"key": entry["key"], "state": "open", "service": service, "media_id": entry["media_id"],
               "episode_id": entry.get("episode_id"), "name": name, "release": entry["release"]["title"],
               "started": started.isoformat()})
    start_follower()
    print("I'll send a message here when it is in the library, or if it goes wrong.")
    return code


# ---------------------------------------------------------------- following

def jobs_path():
    return os.path.join(os.path.dirname(mr.pending_path()) or ".", "media-replacements.jsonl")


def write_job(entry):
    with open(jobs_path(), "a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry) + "\n")


def open_jobs():
    latest = {}
    try:
        with open(jobs_path(), encoding="utf-8") as handle:
            for line in handle:
                try:
                    entry = json.loads(line)
                    latest[entry["key"]] = entry
                except (ValueError, KeyError, TypeError):
                    continue
    except OSError:
        return []
    return [e for e in latest.values() if e.get("state") == "open"]


def start_follower():
    subprocess.Popen([sys.executable, os.path.abspath(__file__), "follow"], stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


def force_import(job, record):
    """Import a finished download that the server will not take by itself. The
    owner approved this release for this very title. "" or what went wrong."""
    episodes = (get("sonarr", "episode", {"seriesId": job["media_id"]}) or []) if job["service"] == "sonarr" else []
    target = next((e for e in episodes if e["id"] == job["episode_id"]), None)
    files, _notes, refused = mr.scan_download(job["service"], job["media_id"], [record],
                                              mr.APPROVED_TIMEOUT, episodes, force=target)
    if not files:
        return mr.tally(refused) or "no usable file in it"
    best = max(files, key=lambda f: f["rank"])
    return mr.import_files(job["service"], record["downloadId"], [best["body"]])


def check_job(job, blocked):
    """What to tell the owner when a job has ended, else None."""
    age = (utc_now() - parse_time(job["started"])).total_seconds()
    since = parse_time(job["started"]) - datetime.timedelta(minutes=1)
    events = [e for e in history(job["service"], job["media_id"])
              if (parse_time(e.get("date")) or since) >= since]
    ident = next((str(e.get("downloadId")) for e in events if e.get("eventType") == "grabbed" and e.get("downloadId")
                  and mr._title_key(e.get("sourceTitle")) == mr._title_key(job["release"])), None)
    if not ident:
        return "⚠️ The download never showed up. Check it in the download app." if age > START_LIMIT else None
    mine = [e for e in events if str(e.get("downloadId")).lower() == ident.lower()]
    done = [e for e in mine if e.get("eventType") == "downloadFolderImported"]
    if done:
        if job.get("episode_id") and all(e.get("episodeId") != job["episode_id"] for e in done):
            return "⚠️ It was downloaded, but went in under a different episode. Please check it."
        return "✅ The replacement is in the library. Play it to be sure it is the right one."
    if any(e.get("eventType") == "downloadFailed" for e in mine):
        return "❌ The replacement failed to download. Ask for it again to try the next release."
    record = next((r for r in md.all_records(job["service"], {
        "includeSeries": "true"} if job["service"] == "sonarr" else {"includeMovie": "true"})
        if str(r.get("downloadId")).lower() == ident.lower()), None)
    if record and md.is_blocked(record):
        blocked[job["key"]] = blocked.get(job["key"], 0) + 1
        if blocked[job["key"]] >= BLOCKED_POLLS:
            problem = force_import(job, record)
            return (f"⚠️ It was downloaded but could not be added: {problem}" if problem else
                    "✅ The replacement is in the library. Play it to be sure it is the right one.")
        return None
    blocked.pop(job["key"], None)
    if record is None and age > LOST_LIMIT:
        return "⚠️ The download disappeared without being added. Check it in the download app."
    return "⚠️ Still not finished after 3 days, so I stopped watching it." if age > GIVE_UP else None


def tell_owner(text):
    import media_approve as ma
    try:
        for owner in ma.owner_ids()[:1]:
            ma.telegram("sendMessage", chat_id=owner, text=text[:4000])
    except ma.CardError as exc:
        print(f"[replace] {exc}", file=sys.stderr)


def cmd_follow():
    with open(jobs_path() + ".lock", "w", encoding="utf-8") as lock:
        # Only one at a time. One that is just finishing may not have seen a
        # new job, so wait a little for its place.
        for _attempt in range(10):
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                time.sleep(POLL / 5)
        else:
            return 0
        blocked = {}
        while True:
            jobs = open_jobs()
            if not jobs:
                return 0
            for job in jobs:
                try:
                    said = check_job(job, blocked)
                except ERRORS as exc:
                    print(f"[replace] {exc}", file=sys.stderr)
                    continue
                if said:
                    if not mr.emby_refresh(job["service"]) and said.startswith("✅"):
                        said += " Emby could not be told to rescan, so it may take a while to show up."
                    write_job(dict(job, state="done", said=said))
                    mr.audit({"command": "replace-result", "service": job["service"], "target": job["name"],
                              "result": "ok" if said.startswith("✅") else "error", "detail": said})
                    tell_owner(f"{job['name']}\n{said}")
            time.sleep(POLL)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="media_replace.py", description="Replace a wrong or broken video.")
    sub = parser.add_subparsers(dest="command", required=True)
    p_request = sub.add_parser("request")
    p_request.add_argument("--actor", default=None)
    p_request.add_argument("--problem", default="")
    p_request.add_argument("title", nargs="+")
    sub.add_parser("follow")
    args = parser.parse_args(argv)
    load_default_env_file()
    return cmd_follow() if args.command == "follow" else cmd_request(args)


if __name__ == "__main__":
    sys.exit(main())
