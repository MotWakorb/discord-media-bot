#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""media-downloads — what the download queue is really doing.

  queue    Everything Sonarr and Radarr are waiting for: progress, time left,
           or why it is waiting; then finished downloads that got stuck.

Sonarr and Radarr know what was asked for; SABnzbd and qBittorrent know how it
is going. Both sides share a download id, and only ids that Sonarr or Radarr
list are ever looked up or shown: anything else in the downloaders is private.

Configuration (real env > --config file > .env files), each part optional.
Without it, answers fall back to what Sonarr and Radarr say.
  SABNZBD_URL, SABNZBD_API_KEY         the API key; the NZB key cannot read
  QBITTORRENT_URL                      and either
  QBITTORRENT_API_KEY                  (qBittorrent 5.2 or newer) or
  QBITTORRENT_USERNAME, QBITTORRENT_PASSWORD

READ-ONLY. These logins could also pause and delete, and SABnzbd does so on
plain GETs (mode=queue&name=delete), so calls are checked against SAB_CALLS
and QBIT_PATHS before anything is sent.

Stdlib only. Exit codes: 0 = answered / 1 = a service could not be read / 2 = usage.
"""
import argparse
import hashlib
import http.cookiejar
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import media_check as mc

ApiError = mc.ApiError
apply_config_file = mc.apply_config_file
load_default_env_file = mc.load_default_env_file

TIMEOUT_SECONDS = 8
QUEUE_PAGE_SIZE = 250
MAX_QUEUE_PAGES = 8
MAX_LINES = 15
MAX_STUCK_LINES = 10
SAB_CALLS = {"queue": {"start", "limit", "nzo_ids"},
             "history": {"start", "limit", "nzo_ids"}}
QBIT_LOGIN = "/api/v2/auth/login"
QBIT_PATHS = {"/api/v2/torrents/info"}
QBIT_NO_ETA = 8640000
# qBittorrent bans an address after a few failed logins, and Sonarr and Radarr
# may share ours. A refused login is not tried again until it changes.
LOGIN_RETRY_SECONDS = 6 * 3600

# Most interesting first; also the order in the queue listing.
PHASES = {"moving": "⬇️", "finishing": "📦", "stalled": "🐢", "waiting": "⏳",
          "paused": "⏸", "blocked": "⚠️", "failed": "❌"}
PLURAL = {"moving": "downloading now", "finishing": "finishing up",
          "stalled": "not moving", "waiting": "waiting", "paused": "paused",
          "blocked": "downloaded but stuck before reaching the library",
          "failed": "failed"}


def state(phase, text, percent=None, minutes=None, fixable=False):
    """One download: phase, wording, progress and minutes left if known.
    fixable: a person may decide to add it to the library anyway."""
    return {"phase": phase, "text": text, "percent": percent, "minutes": minutes,
            "fixable": fixable}


IMPORT_HINT = ("One that is stuck after downloading can be added anyway: ask me to "
               "import it by title, and an admin gets the request to approve.")

# ---------------------------------------------------------------- reasons

# What Sonarr, Radarr and SABnzbd say, in words for the household, and whether
# a person may overrule it. Order matters: the first match wins. Texts follow
# the ImportRejection and Warn() messages in the Sonarr/Radarr source.
REASONS = tuple((re.compile(pattern, re.I), text, fixable) for pattern, text, fixable in (
    (r"dangerous file|executable file|rejected extension",
     "it contains a file type that could be harmful", False),
    (r"matched to (movie|series) by ID",
     "its release name does not match the title, so a person has to confirm it is the right one", True),
    (r"title mismatch|unknown (movie|series)|parse (movie|download)",
     "its release name does not match the title", True),
    (r"multiple (movies|series)|ambiguous", "its release name fits more than one title", True),
    (r"custom format upgrade|revision upgrade|not an upgrade|more episodes than this file",
     "the library already has the same or a better version", True),
    (r"already imported", "it was already added to the library once", True),
    (r"unable to determine if file is a sample",
     "it could not be checked whether this is the full video or only a sample", True),
    (r"^sample$", "it is only a sample, not the full video", False),
    (r"no files found are eligible", "there is no usable video file in it", False),
    (r"invalid video file|unsupported extension", "it is not a valid video file", False),
    (r"free space", "the server is out of disk space", False),
    (r"being unpacked|locked file", "its files are still in use, it should be retried shortly", False),
    (r"valid local path|remote path mapping|intermediate path",
     "the media server cannot find the downloaded files", False),
    (r"no audio", "it has no sound", True),
    (r"TBA title|does not have a title|absolute episode number and recently",
     "the episode has no official title yet; it normally goes in by itself later", True),
    (r"not found in the grabbed release|unexpected considering",
     "it seems to be a different episode than expected", True),
    (r"multi-?season|parse (file|episodes)|season or episode|partial season|all episodes in seasons|"
     r"split into multiple|multi-part|individual episode mappings",
     "it is not clear which episode or part it is", True),
    (r"password", "it is locked with a password", False),
    (r"cannot be completed|repair blocks|repair failed|missing articles",
     "parts of the download are missing, so it cannot be completed", False),
    (r"one or more (movies|episodes) expected",
     "not everything that was expected is in the download", True),
))
QUALITIES = re.compile(r"existing quality: (\S+?)\. new quality:? (\S+?)\.?$", re.I)
PATH_START = re.compile(r"(?:^|(?<=[\s\['\"(]))(?:/|[A-Za-z]:\\|\\\\|https?://)")


def explain(message):
    """(reason in plain words, may a person overrule it). An unknown message
    is passed on, cut off where a path or address starts."""
    message = " ".join(str(message or "").split())
    quality = QUALITIES.search(message)
    if quality:
        return f"the library already has {quality[1]}, and this one is {quality[2]}", True
    for pattern, text, fixable in REASONS:
        if pattern.search(message):
            return text, fixable
    return mc.truncate(PATH_START.split(message)[0].strip(" [('\"-:"), 140), True


def reasons(record):
    """[(plain words, fixable)] for why a queue record does not move on."""
    said = []
    for part in record.get("statusMessages") or []:
        said += part.get("messages") or [part.get("title")]
    if record.get("errorMessage"):
        said.append(record["errorMessage"])
    found = [r for r in dict.fromkeys(explain(m) for m in said if m) if r[0]]
    # "Not everything was there" only repeats what the other messages explain.
    detailed = [r for r in found if not r[0].startswith("not everything")]
    return detailed or found


def is_blocked(record):
    """Finished downloading, but Sonarr or Radarr will not import it by itself."""
    tracked = str(record.get("trackedDownloadState") or "").lower()
    warned = str(record.get("trackedDownloadStatus") or "").lower() == "warning"
    return tracked == "importblocked" or (
        tracked == "importpending" and warned and bool(reasons(record)))


# ---------------------------------------------------------------- SABnzbd

def sab_get(mode, **params):
    if mode not in SAB_CALLS or not set(params) <= SAB_CALLS[mode]:
        raise ApiError(f"refused: {mode} {sorted(params)} is not a known read-only call")
    base = os.environ.get("SABNZBD_URL", "").strip().rstrip("/")
    query = urllib.parse.urlencode(dict(
        params, mode=mode, output="json",
        apikey=os.environ.get("SABNZBD_API_KEY", "").strip()))
    try:
        with urllib.request.urlopen(f"{base}/api?{query}", timeout=TIMEOUT_SECONDS) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        raise ApiError("the API key was refused" if exc.code in (401, 403)
                       else f"HTTP {exc.code}") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise ApiError(f"cannot be reached ({getattr(exc, 'reason', exc)})") from exc
    except ValueError as exc:
        raise ApiError("the API key was refused, or this is not SABnzbd") from exc
    found = data.get(mode) if isinstance(data, dict) else None
    if not isinstance(found, dict):
        raise ApiError(str((data or {}).get("error") or "unexpected answer")
                       if isinstance(data, dict) else "unexpected answer")
    return found


def number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def clock_minutes(text):
    """Minutes in "0:11:40", "1:02:03:04" or "1.02:03:04", else None."""
    parts = re.fullmatch(r"(?:(\d+)[.:])?(\d+):(\d\d):(\d\d)(?:\.\d+)?", str(text or ""))
    if not parts:
        return None
    days, hours, minutes, seconds = (int(p or 0) for p in parts.groups())
    total = (days * 24 + hours) * 60 + minutes + seconds / 60
    return total or None


def sab_states(ids):
    """{id: state} for jobs still in SABnzbd's hands."""
    queue = sab_get("queue")
    speed, all_paused = number(queue.get("kbpersec")), bool(queue.get("paused"))
    resumes = clock_minutes("0:" + str(queue.get("pause_int") or ""))
    out, ahead = {}, 0
    for slot in queue.get("slots") or []:
        ident = str(slot.get("nzo_id") or "").lower()
        status = str(slot.get("status") or "").lower()
        percent = int(number(slot.get("percentage")))
        forced = str(slot.get("priority") or "").lower() == "force"
        if status == "paused" or (all_paused and not forced):
            text = "paused"
            if all_paused and not forced:
                text = "paused, because all downloads are paused"
                if resumes:
                    text += f" for {duration(resumes)} more"
            found = state("paused", text, percent)
        elif status == "propagating":
            found = state("waiting", "waiting on purpose: it was only just posted, "
                          "so it starts in a few minutes")
        elif status == "grabbing":
            found = state("waiting", "just starting: fetching the download details")
        elif status == "checking":
            found = state("moving", "being checked before the download starts")
        elif ahead:
            # Jobs run one after another, and the time left counts the ones ahead.
            found = state("waiting", f"waiting its turn, {ahead} download"
                          f"{'s' if ahead > 1 else ''} ahead of it", percent,
                          clock_minutes(slot.get("timeleft")))
        elif speed <= 0:
            found = state("stalled", "started, but no data is coming in right now", percent)
        else:
            found = state("moving", "downloading extra repair data"
                          if status == "fetching" else "downloading now", percent,
                          clock_minutes(slot.get("timeleft")))
        if found["phase"] in ("moving", "stalled") or found["text"].startswith("waiting its"):
            ahead += 1
        if ident in ids:
            out[ident] = found
    rest = [i for i in ids if i not in out]
    if rest:
        words = {"queued": "waiting to be unpacked", "quickcheck": "being checked",
                 "verifying": "being checked", "repairing": "being repaired",
                 "fetching": "fetching extra repair data", "extracting": "being unpacked",
                 "moving": "files are being moved", "running": "in final processing"}
        history = sab_get("history", nzo_ids=",".join(ids[i] for i in rest),
                          limit=len(rest))
        for slot in history.get("slots") or []:
            ident = str(slot.get("nzo_id") or "").lower()
            status = str(slot.get("status") or "").lower()
            if ident in rest and status in words:
                out[ident] = state("finishing", f"downloaded, now {words[status]}"
                                   if status != "queued" else f"downloaded, {words[status]}")
            elif ident in rest and status == "failed":
                why = explain(slot.get("fail_message"))[0]
                out[ident] = state("failed", "the download failed" + (f": {why}" if why else ""))
    return out


# ---------------------------------------------------------------- qBittorrent

def refusal_file():
    return os.path.join(os.environ.get("HERMES_HOME") or "/opt/data",
                        ".media-bot-qbittorrent-refused")


def login_mark(*parts):
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()[:16]


def was_refused(mark):
    try:
        with open(refusal_file(), encoding="utf-8") as handle:
            saved, when = handle.read().split()
        return saved == mark and time.time() - float(when) < LOGIN_RETRY_SECONDS
    except (OSError, ValueError):
        return False


def refuse(mark):
    try:
        with open(refusal_file(), "w", encoding="utf-8") as handle:
            handle.write(f"{mark} {time.time()}")
    except OSError as exc:
        print(f"[qbittorrent] cannot remember the refusal: {exc}", file=sys.stderr)
    raise ApiError("the login was refused")


def qbit_get(path, params):
    if path not in QBIT_PATHS:
        raise ApiError(f"refused: {path} is not a known read-only path")
    env = {name: os.environ.get(f"QBITTORRENT_{name}", "").strip()
           for name in ("URL", "API_KEY", "USERNAME", "PASSWORD")}
    base = env["URL"].rstrip("/")
    mark = login_mark(*env.values())
    if was_refused(mark):
        raise ApiError("the login was refused earlier, not trying it again yet")
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    try:
        if env["API_KEY"]:
            opener.addheaders = [("Authorization", f"Bearer {env['API_KEY']}")]
        elif env["USERNAME"]:
            form = urllib.parse.urlencode({"username": env["USERNAME"],
                                           "password": env["PASSWORD"]}).encode()
            with opener.open(base + QBIT_LOGIN, data=form, timeout=TIMEOUT_SECONDS) as resp:
                # Before 5.2 a wrong password is HTTP 200 with "Fails.".
                if resp.read(100).strip().lower().startswith(b"fail"):
                    refuse(mark)
        with opener.open(f"{base}{path}?{urllib.parse.urlencode(params)}",
                         timeout=TIMEOUT_SECONDS) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            refuse(mark)
        raise ApiError(f"HTTP {exc.code}") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise ApiError(f"cannot be reached ({getattr(exc, 'reason', exc)})") from exc
    except ValueError as exc:
        raise ApiError("unexpected answer") from exc


def qbit_state(torrent):
    name = str(torrent.get("state") or "")
    percent = int(number(torrent.get("progress")) * 100)
    eta = number(torrent.get("eta"))
    minutes = eta / 60 if 0 < eta < QBIT_NO_ETA else None
    if name in ("downloading", "forcedDL"):
        return state("moving", "downloading now", percent, minutes)
    if name in ("metaDL", "forcedMetaDL"):
        return state("waiting", "just starting: still looking for the file details")
    if name == "stalledDL":
        alone = (number(torrent.get("num_seeds")) <= 0
                 and number(torrent.get("num_complete")) <= 0)
        return state("stalled", "stalled: no one is sharing the full file right now" if alone
                     else "stalled: no data is coming in right now", percent)
    if name == "queuedDL":
        place = int(number(torrent.get("priority")))
        return state("waiting", "waiting its turn"
                     + (f", number {place} in line" if place > 0 else ""), percent)
    if name in ("stoppedDL", "pausedDL"):
        return state("paused", "paused", percent)
    if name in ("checkingDL", "checkingResumeData", "checkingUP"):
        return state("finishing" if name == "checkingUP" else "moving",
                     "its files are being checked", percent)
    if name == "moving":
        return state("finishing", "its files are being moved")
    if name in ("error", "missingFiles"):
        return state("failed", "stopped with an error", percent)
    if name.endswith("UP") or name == "uploading":
        return state("finishing", "downloaded, waiting to be added to the library")
    return None


def qbit_states(ids):
    torrents = qbit_get("/api/v2/torrents/info", {"hashes": "|".join(ids)})
    out = {}
    for torrent in torrents if isinstance(torrents, list) else []:
        ident, found = str(torrent.get("hash") or "").lower(), qbit_state(torrent)
        if ident in ids and found:
            out[ident] = found
    return out


# ---------------------------------------------------------------- joining

def live_states(records):
    """({download id: state}, complete) from the downloaders, for records that
    are still on their way. complete is False when a downloader that has some
    of them could not be read."""
    wanted = {"sabnzbd": {}, "qbittorrent": {}}
    for record in records:
        ident = str(record.get("downloadId") or "")
        tracked = str(record.get("trackedDownloadState") or "").lower()
        if not ident or tracked.startswith(("import", "fail", "ignored")):
            continue
        client = client_of(record)
        if client:
            wanted[client][ident.lower()] = ident
    out, complete = {}, True
    for client, read in (("sabnzbd", sab_states), ("qbittorrent", qbit_states)):
        if not wanted[client] or not os.environ.get(f"{client.upper()}_URL", "").strip():
            continue
        try:
            out.update(read(wanted[client]))
        except ApiError as exc:
            print(f"[{client}] {exc}", file=sys.stderr)
            complete = False
    return out, complete


def recorded_state(record):
    """The state as Sonarr or Radarr tells it, for when nothing better is known.
    Their messages go through explain(): they contain paths."""
    tracked = str(record.get("trackedDownloadState") or "").lower()
    status = str(record.get("status") or "").lower()
    health = str(record.get("trackedDownloadStatus") or "").lower()
    percent = mc.percent_done(record)
    percent = None if percent is None else int(percent)
    why = reasons(record)
    said = "; ".join(text for text, _fixable in why[:3])
    if tracked.startswith("fail") or status == "failed" or health == "error":
        return state("failed", "the download failed" + (f": {said}" if said else ""))
    if is_blocked(record):
        return state("blocked", "downloaded, but stuck: " + (
            said or "the media server gave no reason"), fixable=all(ok for _t, ok in why))
    if tracked.startswith("import") or status == "completed":
        return state("finishing", "download finished, being added to the library")
    if status == "delay":
        return state("waiting", "held back on purpose for now, not started yet")
    if status == "downloadclientunavailable":
        return state("waiting", "waiting: the downloader cannot be reached")
    if status == "paused" or tracked == "paused":
        return state("paused", "paused", percent)
    if status == "queued":
        return state("waiting", "waiting in the download queue, not started yet")
    if status == "warning":
        return state("stalled", "not moving: the downloader reports a problem", percent)
    return state("moving", "downloading now", percent,
                 clock_minutes(record.get("timeleft") or record.get("timeLeft")))


def duration(minutes):
    total = max(1, round(minutes))
    if total >= 48 * 60:
        return f"about {round(total / 1440)} days"
    if total >= 120:
        return f"about {round(total / 60)} hours"
    return f"about {total} minute{'s' if total > 1 else ''}"


def wording(found):
    text = found["text"]
    if found["percent"] is not None and (found["percent"] > 0 or found["phase"] == "moving"):
        text += f", {min(100, found['percent'])}% done"
    if found["minutes"]:
        text += f", {duration(found['minutes'])} left"
        if found["phase"] == "waiting":
            text += " including those"
    return text


def client_of(record):
    """"sabnzbd", "qbittorrent" or "", told by the shape of the download id:
    the name in Sonarr/Radarr is free text. SABnzbd 5 uses UUIDs, older ones
    SABnzbd_nzo_...; a torrent id is its hash."""
    ident = str(record.get("downloadId") or "").lower()
    if ident.startswith("sabnzbd_") or re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", ident):
        return "sabnzbd"
    if re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", ident):
        return "qbittorrent"
    return ""


def app_of(records):
    """" · via SABnzbd": the app that has these downloads, or "" if unknown."""
    names = set()
    for record in records:
        client = client_of(record)
        if client:
            names.add({"sabnzbd": "SABnzbd", "qbittorrent": "qBittorrent"}[client])
        elif record.get("downloadClient"):
            names.add(mc.truncate(record["downloadClient"], 30))
    return " · via " + " and ".join(sorted(names)) if names else ""


def downloads(records):
    """([(records, state)], complete), one entry per download. A season pack is
    one download that is listed once for each of its episodes."""
    live, complete = live_states(records)
    grouped = {}
    for record in records:
        grouped.setdefault(record.get("downloadId") or record.get("id"), []).append(record)
    return [(group, live.get(str(ident).lower()) or recorded_state(group[0]))
            for ident, group in grouped.items()], complete


def summary(records):
    """(emoji, text) for one title's downloads, or None when there are none."""
    found = downloads(records)[0]
    if not found:
        return None
    phases = {phase: [s for _r, s in found if s["phase"] == phase] for phase in PHASES}
    phases = {phase: states for phase, states in phases.items() if states}
    first = next(iter(phases))
    if len(found) == 1:
        text = wording(found[0][1])
    else:
        parts = []
        for phase, states in phases.items():
            if len(states) == 1:
                parts.append(f"1 {wording(states[0])}")
                continue
            slowest = max((s["minutes"] or 0) for s in states)
            parts.append(f"{len(states)} {PLURAL[phase]}"
                         + (f", the last with {duration(slowest)} left" if slowest else ""))
        text = f"{len(found)} downloads: " + "; ".join(parts)
    episodes = {r.get("episodeId") for r in records if r.get("episodeId")}
    if len(episodes) > 1:
        text += f" ({len(episodes)} episodes in the queue)"
    return PHASES[first], text + app_of(records)


# ---------------------------------------------------------------- queue command

def all_records(service, extra=None):
    """Every queue record of Sonarr or Radarr. Raises ApiError."""
    records = []
    for page in range(1, MAX_QUEUE_PAGES + 1):
        data = mc.api_get(*mc.service_config(service), "queue",
                          dict(extra or {}, page=page, pageSize=QUEUE_PAGE_SIZE))
        paged = isinstance(data, dict)
        found = (data.get("records") if paged else data) or []
        records += found
        if not paged or not found or len(records) >= (data.get("totalRecords") or 0):
            break
    return records


def name_of(group):
    """"Rounders (1998)", "Severance S02E01" or "Severance (10 episodes)"."""
    movie, series = group[0].get("movie") or {}, group[0].get("series") or {}
    if movie.get("title"):
        return movie["title"] + (f" ({movie['year']})" if movie.get("year") else "")
    if series.get("title"):
        if len(group) > 1:
            return f"{series['title']} ({len(group)} episodes)"
        episode = group[0].get("episode") or {}
        if episode.get("episodeNumber") is not None:
            return (f"{series['title']} S{int(episode.get('seasonNumber') or 0):02d}"
                    f"E{int(episode['episodeNumber']):02d}")
        return series["title"]
    return mc.truncate(mc.item_title(group[0]), 60)


def cmd_queue():
    entries, complete, failed = [], True, []
    for service, extra in (("sonarr", {"includeSeries": "true", "includeEpisode": "true"}),
                           ("radarr", {"includeMovie": "true"})):
        if not mc.service_config(service):
            continue
        try:
            found, read = downloads(all_records(service, extra))
        except ApiError as exc:
            print(f"[{service}] {exc}", file=sys.stderr)
            failed.append("shows" if service == "sonarr" else "movies")
            continue
        entries += found
        complete = complete and read

    order = list(PHASES)
    active = sorted((e for e in entries if e[1]["phase"] not in ("blocked", "failed")),
                    key=lambda e: (order.index(e[1]["phase"]), e[1]["minutes"] or 1e9))
    stuck = [e for e in entries if e[1]["phase"] in ("blocked", "failed")]
    if active:
        print(f"In the download queue: {len(active)}")
        for group, found in active[:MAX_LINES]:
            print(f"- {PHASES[found['phase']]} {name_of(group)} — {wording(found)}{app_of(group)}")
        if len(active) > MAX_LINES:
            print(f"(and {len(active) - MAX_LINES} more)")
    elif not failed:
        print("Nothing is downloading right now.")
    if stuck:
        # One line per title and reason: a show can have dozens.
        titles = {}
        for group, found in stuck:
            title = ((group[0].get("series") or group[0].get("movie") or {}).get("title")
                     or name_of(group))
            titles.setdefault((title, found["phase"], found["text"]), []).append(group)
        print(f"Stuck, not moving on without help: {len(stuck)}")
        for (title, phase, text), groups in list(titles.items())[:MAX_STUCK_LINES]:
            name = f"{title} ({len(groups)} downloads)" if len(groups) > 1 else name_of(groups[0])
            print(f"- {PHASES[phase]} {name} — {text}{app_of(r for g in groups for r in g)}")
        if len(titles) > MAX_STUCK_LINES:
            print(f"(and {len(titles) - MAX_STUCK_LINES} more)")
        if any(found["fixable"] for _g, found in stuck):
            print(IMPORT_HINT)
        if any(found["phase"] == "failed" for _g, found in stuck):
            print("A failed one can be tried again: ask me to retry it by title.")
    if failed:
        print(f"The queue for {' and '.join(failed)} could not be read.")
    if not complete:
        print("A downloader could not be read, so progress may be a little behind.")
    return 1 if failed and not entries else 0


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="media_downloads.py", description="The live download queue. Read-only.")
    parser.add_argument("--config", default="",
                        help="KEY=value file read before the .env files")
    parser.add_subparsers(dest="command").add_parser("queue", help="what is downloading")
    args = parser.parse_args(argv)
    if args.config:
        try:
            apply_config_file(args.config)
        except OSError as exc:
            print(f"cannot read --config: {exc}", file=sys.stderr)
            return 2
    load_default_env_file()
    if args.command == "queue":
        return cmd_queue()
    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
