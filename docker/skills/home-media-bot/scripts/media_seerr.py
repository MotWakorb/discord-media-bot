#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""media-seerr — one title, one answer: requested? downloaded? on Emby?

  status <title>   Reconciles Seerr, the download servers and Emby for one
                   title and prints a verdict (available / requested but not
                   there yet / removed / not requested), the three facts
                   behind it, any disagreement between them, and when
                   it was removed if it was.

Configuration — SEERR_URL / SEERR_API_KEY, wired exactly like the other
services (real env > --config file > .env files):
  SEERR_URL       e.g. http://192.168.1.10:5057 (base URL — no /api/v1,
                  no trailing slash; both are handled)
  SEERR_API_KEY   Seerr: Settings -> General -> API Key

PRIVACY: never says who requested a title.
READ-ONLY: this module only ever issues GET requests.

Stdlib only. Exit codes: 0 = answered / 1 = nothing found and a service could
not be checked / 2 = usage.
"""
import argparse
import datetime
import json
import os
import re
import sys
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zoneinfo

# Sibling modules live next to this file; make them importable no matter
# how this script is launched (direct run, subprocess, importlib load).
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import media_check as mc
import media_downloads as md
import media_emby as me
import media_maintainerr as mt
import media_timezone as mz
import media_watchable as mw

TIMEOUT_SECONDS = 20
MAX_TITLE_LEN = 80
# Verified live against Seerr 3.5.2: take=250 is honored.
REQUEST_PAGE_SIZE = 250
MAX_REQUEST_PAGES = 40
MAX_RESULTS = 5
# Per Emby section. The shared helpers stop at 10, which hides a short exact
# title ("Air") behind longer ones that contain it ("Affair", "Fairy").
EMBY_SEARCH_LIMIT = 200

# Seerr's MediaRequestStatus enum (server/constants/media.ts). The published
# OpenAPI description stops at 3, but 5 is what most real requests carry.
REQUEST_STATUS = {1: "pending", 2: "approved", 3: "declined", 4: "failed",
                  5: "completed"}
# Seerr's MediaStatus: the title was on the servers and has been deleted.
MEDIA_DELETED = 7
# The cleanup logs a deletion seconds after the server records it; a season
# takes longer. Its runs are hours apart.
SAME_DELETION = datetime.timedelta(hours=1)
# How long a started download may be missing from the queue.
JUST_STARTED = datetime.timedelta(minutes=10)


class ApiError(Exception):
    """HTTP-level failure talking to Seerr."""


def seerr_config():
    """Return (url, api_key) for Seerr, or None if not configured.

    Environment variables win; the .env loaders below use setdefault so a
    real environment always takes precedence.
    """
    url = os.environ.get("SEERR_URL", "").strip().rstrip("/")
    key = os.environ.get("SEERR_API_KEY", "").strip()
    if url and key:
        return url, key
    return None


def seerr_get(base, key, path, params=None):
    """GET {base}/api/v1/{path} with the X-Api-Key header."""
    base = base.rstrip("/")
    # Tolerate a URL that already carries the API prefix.
    if base.endswith("/api/v1"):
        base = base[: -len("/api/v1")]
    # Seerr answers 400 to "+" for a space, so percent-encode everything.
    query = "?" + urllib.parse.urlencode(
        params, quote_via=urllib.parse.quote, safe="") if params else ""
    req = urllib.request.Request(
        f"{base}/api/v1/{path.lstrip('/')}{query}",
        headers={"X-Api-Key": key, "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")[:200]
        except Exception:  # noqa: BLE001 — best-effort detail only
            pass
        if exc.code in (401, 403):
            raise ApiError(
                "authentication failed — check SEERR_API_KEY "
                "(Settings -> General -> API Key)"
            ) from exc
        raise ApiError(f"HTTP {exc.code} on /api/v1/{path}: {detail}") from exc
    except OSError as exc:  # also a connection that opens and then stays silent
        raise ApiError(f"cannot reach the Seerr server: {getattr(exc, 'reason', exc)}") from exc


def fetch_requests(base, key):
    """Page through /api/v1/request and return every request record."""
    out = []
    for page in range(MAX_REQUEST_PAGES):
        data = seerr_get(base, key, "request", {
            "take": REQUEST_PAGE_SIZE, "skip": page * REQUEST_PAGE_SIZE})
        results = data.get("results") if isinstance(data, dict) else None
        if not isinstance(results, list):
            raise ApiError("unexpected answer to the request list")
        out.extend(results)
        pages = (data.get("pageInfo") or {}).get("pages")
        if not isinstance(pages, int) or page + 1 >= pages:
            break
    return out


def request_ids(req):
    """{(kind, id name, id)} for a request's media; kind is "movie" or "tv".

    The kind is part of the key because TMDB numbers movies and series
    separately: movie 1396 and series 1396 are unrelated titles.
    """
    media = req.get("media") or {}
    kind = str(media.get("mediaType") or req.get("type") or "").lower()
    return {(kind, name, media[name]) for name in ("tmdbId", "tvdbId")
            if isinstance(media.get(name), int) and media[name] > 0}


def row_ids(row):
    """The same (kind, id name, id) keys for a download-server row."""
    kind = "movie" if row.get("service") == "radarr" else "tv"
    return {(kind, name, row[name]) for name in ("tmdbId", "tvdbId")
            if isinstance(row.get(name), int) and row[name] > 0}


def search_titles(base, key, query):
    """Seerr's title search -> {(kind, "tmdbId", id): (title, year)}."""
    data = seerr_get(base, key, "search", {"query": query})
    found = {}
    for item in (data.get("results") if isinstance(data, dict) else None) or []:
        if (not isinstance(item, dict) or not isinstance(item.get("id"), int)
                or item.get("mediaType") not in ("movie", "tv")):
            continue
        title = item.get("title") or item.get("name") or ""
        date = item.get("releaseDate") or item.get("firstAirDate") or ""
        found[(item["mediaType"], "tmdbId", item["id"])] = (title, date[:4])
    return found


# ---------------------------------------------------------------- matching

def title_key(text):
    """Words of a title, ignoring case, accents, punctuation and articles."""
    plain = "".join(ch for ch in unicodedata.normalize("NFKD", str(text or ""))
                    if not unicodedata.combining(ch))
    words = mw._join_key(plain).split()
    return tuple(w for w in words if w not in ("the", "a", "an", "and")) \
        or tuple(words)


def same_title(one, other):
    """Equal apart from the above and word breaks ("Spider-Man", "spiderman")."""
    return "".join(title_key(one)) == "".join(title_key(other))


def bare(title):
    """The title without a trailing "(2026)", which some sources append."""
    return re.sub(r"\s*\((?:19|20)\d\d\)$", "", str(title or ""))


def title_year(title):
    found = re.search(r"\(((?:19|20)\d\d)\)$", str(title or ""))
    return found.group(1) if found else None


def same_year(one, other):
    """Years agree, or one is unknown. Sources differ by a year at times."""
    try:
        return abs(int(one) - int(other)) <= 1
    except (TypeError, ValueError):
        return True


def emby_sections(items, kind, title, year):
    """Emby sections holding this title, from (section, item) pairs."""
    wanted = {"movie": "Movie", "tv": "Series"}[kind]
    return list(dict.fromkeys(
        section for section, item in items
        if item.get("Type", wanted) == wanted
        and same_title(bare(item.get("Name")), bare(title))
        and same_year(item.get("ProductionYear"), year)))


def emby_search(title):
    """[(section, item)] for a title, or None when Emby cannot be checked."""
    cfg = me.emby_config()
    if not cfg:
        return None
    try:
        found = []
        for section, _ctype, section_id in me.get_sections(*cfg):
            data = me.emby_get(*cfg, "/emby/Items", {
                "ParentId": section_id, "SearchTerm": title,
                "IncludeItemTypes": "Series,Movie", "Recursive": "true",
                "Fields": "ProductionYear", "Limit": EMBY_SEARCH_LIMIT})
            found += [(section, item) for item in data.get("Items") or []]
        return found
    except Exception as exc:  # noqa: BLE001 — degrade to "could not check"
        print(f"[emby] error: {exc}", file=sys.stderr)
        return None


def library_matches(query, idents):
    """(rows, failed) — library titles containing the query words, or whose id
    is in `idents`. Uncapped, unlike media_watchable.download_matches."""
    want, rows, failed = set(title_key(query)), [], False
    for service in mc.SERVICES:
        cfg = mc.service_config(service)
        if not cfg:
            failed = True
            continue
        path, params = (("movie", {}) if service == "radarr"
                        else ("series", {"includeSeasons": False}))

        def wanted(row):
            return (bool(row_ids(dict(row, service=service)) & idents)
                    or any(want <= set(title_key(name)) or same_title(name, query)
                           for name in mc._title_strings(row)))

        try:
            rows += [dict(row, service=service)
                     for row in mc.scan_library(*cfg, path, params, wanted)]
        except mc.ApiError as exc:
            print(f"[{service}] error: {exc}", file=sys.stderr)
            failed = True
    return rows, failed


def series_episodes(row):
    """Sonarr's episode list for a series row, or None when unavailable."""
    try:
        episodes = mc.api_get(*mc.service_config("sonarr"), "episode",
                              {"seriesId": row.get("id")})
    except mc.ApiError:
        return None
    return episodes if isinstance(episodes, list) else None


def gather(query):
    """(entries, unchecked) — every title matching the query on any service.

    An entry is {kind, title, names, year, row, req, emby, cleanups,
    ambiguous}; names adds the library's alternative titles, cleanups are the
    scheduled-cleanup records under its title, and ambiguous means another
    entry shares that title. `unchecked` names the
    services that could not be read ("requests", "downloads", "emby"), so an
    outage is never reported as "not requested" or "not available".
    """
    unchecked = set()
    hits, requests = {}, []
    cfg = seerr_config()
    try:
        if not cfg:
            raise ApiError("not configured")
        requests = fetch_requests(*cfg)
        hits = search_titles(*cfg, query)
    except ApiError as exc:
        print(f"[seerr] error: {exc}", file=sys.stderr)
        unchecked.add("requests")

    rows, failed = library_matches(query, set(hits))
    if failed:
        unchecked.add("downloads")

    # Newest request per title wins; a series has one per batch of seasons.
    by_id = {}
    for req in sorted(requests, key=lambda r: r.get("createdAt") or ""):
        for ident in request_ids(req):
            by_id[ident] = req

    def request_for(idents):
        return next((by_id[i] for i in sorted(idents) if i in by_id), None)

    entries, seen = [], set()
    for row in rows:
        idents = row_ids(row)
        seen |= idents
        entries.append({"kind": "movie" if row["service"] == "radarr" else "tv",
                        "title": row.get("title") or "",
                        "names": mc._title_strings(row), "year": row.get("year"),
                        "row": row, "req": request_for(idents)})
    for ident, (title, year) in hits.items():
        if ident in by_id and ident not in seen:
            entries.append({"kind": ident[0], "title": title, "year": year,
                            "row": None, "req": by_id[ident]})

    items = emby_search(query)
    if items is None:
        unchecked.add("emby")
    for _section, item in items or []:
        kind = "tv" if item.get("Type") == "Series" else "movie"
        if not any(e["kind"] == kind
                   and same_title(bare(e["title"]), bare(item.get("Name")))
                   and same_year(e["year"], item.get("ProductionYear"))
                   for e in entries):
            entries.append({"kind": kind, "title": item.get("Name") or "",
                            "year": item.get("ProductionYear"),
                            "row": None, "req": None})
    for entry in entries:
        entry["emby"] = emby_sections(items or [], entry["kind"],
                                      entry["title"], entry["year"])

    log = []
    if mt.config():
        try:
            log = mt.cleanups(mt.config())
        except mt.ApiError as exc:
            print(f"[cleanup] error: {exc}", file=sys.stderr)
            unchecked.add("cleanup")

    def logged_as(item, entry):
        return (item["kind"] == entry["kind"]
                and same_year(title_year(item["title"]), entry["year"])
                and any(same_title(bare(item["title"]), bare(name))
                        for name in [entry["title"], *entry.get("names", ())]))

    # Deleted and known nowhere else any more: the log is all that is left.
    for item in log:
        if (same_title(bare(item["title"]), query)
                and not any(logged_as(item, e) for e in entries)):
            entries.append({"kind": item["kind"], "title": bare(item["title"]),
                            "year": title_year(item["title"]), "row": None,
                            "req": None, "emby": []})
    for entry in entries:
        entry["cleanups"] = [i for i in log if logged_as(i, entry)]
        entry["ambiguous"] = any(
            e is not entry and e["kind"] == entry["kind"]
            and same_title(bare(e["title"]), bare(entry["title"]))
            for e in entries)
    return entries, unchecked


def select(entries, query):
    """(exact, close) — entries titled like the query, and looser ones.

    Loose lookup results that do not even contain the query words are kept
    only when nothing better exists (translated or alternative titles).
    """
    want = set(title_key(query))
    exact = [e for e in entries
             if any(same_title(name, query) or same_title(bare(name), query)
                    for name in [e["title"], *e.get("names", ())])]
    close = [e for e in entries if e not in exact
             and want <= set(title_key(e["title"]))]
    return exact, close or ([] if exact else entries)


# ---------------------------------------------------------------- verdict

def label(entry):
    if not entry["year"] or title_year(entry["title"]):
        return entry["title"]
    return f"{entry['title']} ({entry['year']})"


# ---------------------------------------------------------------- removals

def file_deletions(row, episodes):
    """[(season or None, when)] from the download server's own history, or
    None when it cannot be read. Upgrades replace a file; they do not count."""
    movie = row["service"] == "radarr"
    path, params, wanted = (
        ("history/movie", {"movieId": row.get("id")}, "movieFileDeleted")
        if movie else
        ("history/series", {"seriesId": row.get("id")}, "episodeFileDeleted"))
    try:
        events = mc.api_get(*mc.service_config(row["service"]), path, params)
    except mc.ApiError as exc:
        print(f"[{row['service']}] history error: {exc}", file=sys.stderr)
        return None
    seasons = {e.get("id"): e.get("seasonNumber") for e in episodes or []}
    out = []
    for event in events if isinstance(events, list) else []:
        reason = str((event.get("data") or {}).get("reason") or "").lower()
        when = mt.parse_time(event.get("date"))
        if event.get("eventType") != wanted or reason == "upgrade" or not when:
            continue
        season = None if movie else seasons.get(event.get("episodeId"))
        if movie or season is not None:
            out.append((season, when))
    return out


def removals(entry, episodes, seerr_deleted):
    """(found, complete) — what was removed and is still gone.

    found: [{season, when, cleanup}], newest first; season is None for a
    movie or a whole series. Dates come from the download server, which knows
    the exact title. The cleanup log says whether the cleanup did it, and
    supplies the date where the server has none. complete is False when a
    source could not be read.
    """
    row, movie = entry["row"], entry["kind"] == "movie"
    if row is not None and (row.get("hasFile") if movie else episodes is None):
        return [], True
    history = file_deletions(row, episodes) if row is not None else []
    latest = {}
    for season, when in history or []:
        latest[season] = max(when, latest.get(season, when))
    found = {season: {"season": season, "when": when, "cleanup": any(
                 item["season"] in (None, season)
                 and abs(item["when"] - when) <= SAME_DELETION
                 for item in entry["cleanups"])}
             for season, when in latest.items()}

    # Titles in the log carry no id: only rely on one alone when nothing
    # suggests it is a different film or show of the same name.
    trusted = not entry["ambiguous"] and (
        row is None or history is None or seerr_deleted or bool(latest))
    for item in entry["cleanups"] if trusted else []:
        season = item["season"]
        if item["episode"] or (season is None and not movie and latest):
            continue
        known = found.get(season)
        if known is None or item["when"] > known["when"] + SAME_DELETION:
            found[season] = {"season": season, "when": item["when"], "cleanup": True}

    if not movie and episodes is not None:
        have = {e.get("seasonNumber") for e in episodes if e.get("hasFile")}
        found = {season: item for season, item in found.items()
                 if (season not in have if season is not None else not have)}
    return (sorted(found.values(), key=lambda item: item["when"], reverse=True),
            history is not None)


def local_day(when):
    """The household's date for a moment. The servers and the container run on
    UTC, where an evening here is already tomorrow."""
    return when.astimezone(zoneinfo.ZoneInfo(mz.default_name())).date().isoformat()


def removal_day(item):
    day = local_day(item["when"])
    return day + (" by scheduled cleanup" if item["cleanup"] else "")


def removal_text(found):
    """"seasons 1, 2 on 2026-10-01 by scheduled cleanup; season 3 on ..."."""
    days = {}
    for item in found:
        days.setdefault(removal_day(item), []).append(item["season"])
    parts = []
    for day, seasons in days.items():
        numbers = sorted(n for n in seasons if n is not None)
        if numbers:
            names = ", ".join("specials" if n == 0 else str(n) for n in numbers)
            plural = "s" if len(numbers) > 1 else ""
            parts.append(names + f" on {day}" if numbers == [0]
                         else f"season{plural} {names} on {day}")
        else:
            parts.append(day)
    return "; ".join(parts)


def queue_records(row):
    """The download queue's records for one title, or None when unreadable."""
    id_name = "movieId" if row["service"] == "radarr" else "seriesId"
    try:
        records = md.all_records(row["service"])
    except mc.ApiError as exc:
        print(f"[{row['service']}] queue error: {exc}", file=sys.stderr)
        return None
    return [r for r in records if r.get(id_name) == row.get("id")]


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc)


def recent_grab(row):
    """(emoji, text) when a download was started in the last minutes and has
    not ended since, else None. The history has it at once; the queue only
    after its next refresh, which is just when people ask."""
    movie = row["service"] == "radarr"
    path, params = (("history/movie", {"movieId": row.get("id")}) if movie
                    else ("history/series", {"seriesId": row.get("id")}))
    try:
        events = mc.api_get(*mc.service_config(row["service"]), path, params)
    except mc.ApiError as exc:
        print(f"[{row['service']}] history error: {exc}", file=sys.stderr)
        return None
    now, grabs, others = utc_now(), [], []
    for event in events if isinstance(events, list) else []:
        when = mt.parse_time(event.get("date"))
        if when and when <= now:
            (grabs if event.get("eventType") == "grabbed" else others).append(
                (when, event.get("downloadId")))
    open_grabs = [when for when, download in grabs
                  if now - when <= JUST_STARTED
                  and not any(later >= when and (not download or other in (None, download))
                              for later, other in others)]
    if not open_grabs:
        return None
    local = max(open_grabs).astimezone(zoneinfo.ZoneInfo(mz.default_name()))
    clock = local.strftime("%I:%M %p").lstrip("0")
    return "⬇️", (f"the download was started at {clock} {mz.label(local)}, "
                  "no progress to show yet")


def describe(entry, unchecked):
    """[verdict, facts, optional removal and mismatch lines] for one title."""
    row, req, emby = entry["row"], entry["req"], entry["emby"]
    status = REQUEST_STATUS.get(req.get("status"), "unknown") if req else None
    seerr_deleted = (bool(req)
                     and (req.get("media") or {}).get("status") == MEDIA_DELETED)
    episodes = None

    # Downloads: files is True / False / None (cannot tell).
    if row is None:
        files = None if "downloads" in unchecked else False
        have = "could not check" if files is None else "no"
    elif row["service"] == "radarr":
        files = bool(row.get("hasFile"))
        have = "yes" if files else "no"
    else:
        episodes = series_episodes(row)
        count = sum(1 for e in episodes or [] if e.get("hasFile"))
        files = count > 0 if episodes is not None else None
        have = (f"{count}/{len(episodes)} episodes" if episodes is not None
                else "could not check")

    gone, complete = removals(entry, episodes, seerr_deleted)
    asked_at = mt.parse_time(req.get("createdAt")) if req else None
    # A request made after the removal is a new one, still to be fulfilled.
    removed = seerr_deleted or bool(
        gone and (asked_at is None or asked_at < gone[0]["when"]))

    # What the queue is doing: the difference between "coming" and "nothing
    # is happening". A movie that is here can still have a stuck upgrade.
    records = queue_records(row) if row is not None else []
    active = md.summary(records or [])
    if not active and row is not None and not (entry["kind"] == "movie" and files):
        active = recent_grab(row)

    # Emby lists a title until its next scan. With the file removed and a new
    # one on its way, that entry does not play.
    stale = bool(emby and active and gone and files is False and entry["kind"] == "movie")

    if stale:
        verdict = f"{active[0]} not available right now: a new copy is on its way, {active[1]}"
    elif emby:
        lost = sorted(i["season"] for i in gone if i["season"])
        verdict = (f"✅ {'partly ' if lost else ''}available on Emby: "
                   + " / ".join(emby))
        if lost:
            verdict += (f" (season{'s' if len(lost) > 1 else ''} "
                        f"{', '.join(map(str, lost))} removed)")
    elif files and "emby" in unchecked:
        verdict = "⚠️ downloaded, but Emby could not be checked"
    elif files:
        verdict = f"⚠️ not available yet: downloaded but {mw.DRIFT_MARK}"
    elif active:
        verdict = f"{active[0]} not available yet: {active[1]}"
    elif "emby" in unchecked or files is None:
        verdict = "⚠️ could not fully check availability"
    elif removed:
        if gone:
            verdict = f"❌ not available: was removed {removal_day(gone[0])}"
        else:
            verdict = ("❌ not available: was downloaded, since removed ("
                       + ("date not on record" if complete
                          and "cleanup" not in unchecked
                          else "date could not be checked") + ")")
    else:
        verdict = {
            "pending": "⏳ requested, waiting for approval",
            "approved": "⏳ requested and approved, not downloaded yet" + (
                "" if row is None else "; the download queue could not be checked"
                if records is None else "; nothing is downloading for it right now"),
            "declined": "❌ not available: the request was declined",
            "failed": "❌ not available: the request failed",
            "completed": "❌ not available, though the request is marked completed",
        }.get(status, "❌ not available")
        if not req:
            verdict = ("❌ not available (requests could not be checked)"
                       if "requests" in unchecked
                       else "❌ not requested and not available")

    if req:
        asked = (f"{local_day(asked_at)} (request {status})" if asked_at
                 else f"yes (request {status})")
    else:
        asked = "could not check" if "requests" in unchecked else "no"
    on_emby = "yes" if emby else "could not check" if "emby" in unchecked else "no"
    if stale:
        on_emby = "still listed until its next scan, but the old file is gone"
    # A bare "no" for a title that was here gets retold as "never downloaded".
    if seerr_deleted or gone:
        if files is False:
            have = "yes, but since removed"
        elif episodes is not None:
            have += " now, others since removed"
        if on_emby == "no":
            on_emby = "not any more"
    lines = [f"- {label(entry)} — {verdict}",
             f"    Requested: {asked} · Downloaded: {have} · On Emby: {on_emby}"]

    # Spelled out, because the model otherwise guesses which seasons are left.
    if files and episodes is not None:
        lines.append("    Seasons here now: " + ", ".join(
            f"{n or 'specials'} ({have_n}/{total_n} episodes)"
            for n, total_n, have_n in mc.season_breakdown(episodes) if have_n))
    if active and active[1] not in verdict:
        lines.append(f"    Download: {active[1]}")
    if any(md.is_blocked(r) and all(ok for _t, ok in md.reasons(r)) for r in records or []):
        lines.append("    " + md.IMPORT_HINT)
    if gone and "was removed" not in verdict:
        lines.append(f"    Removed earlier: {removal_text(gone)}")
    elif len(gone) > 1:
        lines.append(f"    Removed: {removal_text(gone)}")

    mismatch = None
    if stale:
        pass
    elif emby and files is False:
        mismatch = "it is on Emby, but the download servers have no file for it"
    elif emby and seerr_deleted:
        mismatch = "it is on Emby, but the request is marked as removed"
    elif emby and entry["kind"] == "movie" and status in (
            "pending", "approved", "failed"):
        mismatch = f"it is available, but the request is still marked {status}"
    elif (status == "approved" and row is None and files is False
          and not removed and not emby):
        mismatch = "it was approved, but never reached the download servers"
    if mismatch:
        lines.append(f"    Mismatch: {mismatch}")
    return lines


def cmd_status(query):
    query = (query or "").strip()[:MAX_TITLE_LEN]
    if not query:
        print('usage: media_seerr.py status "<title>"')
        return 2

    entries, unchecked = gather(query)
    exact, close = select(entries, query)
    dated = re.match(r"(.*\S)\s+\(?((?:19|20)\d\d)\)?$", query)
    if dated and not exact:
        # "Rounders 1998": retry as a title plus a year. Second, because in
        # "Blade Runner 2049" the number belongs to the title.
        more, more_unchecked = gather(dated.group(1))
        narrowed = select([e for e in more if same_year(e["year"], dated.group(2))],
                          dated.group(1))
        if narrowed[0]:
            (exact, close), unchecked = narrowed, more_unchecked

    if not exact and not close:
        # Without the cleanup log the answer below still holds.
        if unchecked - {"cleanup"}:
            print(f'Could not tell for "{query}": nothing was found, but not '
                  f"everything could be checked ({', '.join(sorted(unchecked))}).",
                  file=sys.stderr)
            return 1
        print(f'❌ "{query}" is not requested and not available.')
        return 0

    if exact:
        shown = exact[:MAX_RESULTS]
    else:
        shown = close[:MAX_RESULTS]
        print(f'No title is exactly "{query}". Closest:')
    for entry in shown:
        # Emby may only find it under its full title, not under the query.
        if not entry["emby"] and "emby" not in unchecked:
            entry["emby"] = emby_sections(emby_search(entry["title"]) or [],
                                          entry["kind"], entry["title"],
                                          entry["year"])
        print("\n".join(describe(entry, unchecked)))
    others = close if exact else close[MAX_RESULTS:]
    if others:
        extra = len(others) - MAX_RESULTS
        print("Other titles matching: "
              + ", ".join(label(e) for e in others[:MAX_RESULTS])
              + (f" and {extra} more" if extra > 0 else ""))
    return 0


# Same names as every other module, so env loading is tested uniformly.
apply_config_file = mc.apply_config_file
load_default_env_file = mc.load_default_env_file


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="media_seerr.py",
        description="Is a title requested or available? Read-only.")
    parser.add_argument(
        "--config", default="",
        help="KEY=value file read before the .env files (same format as media_check.py)")
    sub = parser.add_subparsers(dest="command")
    p_status = sub.add_parser("status", help="reconciled answer for one title")
    p_status.add_argument("query", nargs="+")

    args = parser.parse_args(argv)
    if args.config:
        try:
            apply_config_file(args.config)
        except OSError as exc:
            print(f"cannot read --config: {exc}", file=sys.stderr)
            return 2
    load_default_env_file()
    if args.command == "status":
        return cmd_status(" ".join(args.query))
    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
