#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""media-check — query home Sonarr/Radarr installs from the command line.

Commands:
  queue     Show the download queue; flag failed / blocked / stalled items
  status    Look up a title: has the file been downloaded? (movie or series)
  available Search the library: is a title (or franchise) on the servers?
  missing   Count missing episodes (Sonarr) and movies (Radarr)

Configuration — environment variables, or the bot's .env file (loaded
automatically from $HERMES_HOME/.env, ~/.hermes/.env, /opt/data/.env),
or a KEY=*** file via --config (highest precedence after the real environment):
  SONARR_URL       e.g. http://192.168.1.10:8989
  SONARR_API_KEY   Sonarr: Settings > General > API Key
  RADARR_URL       e.g. http://192.168.1.10:7878
  RADARR_API_KEY   Radarr: Settings > General > API Key

Examples:
  media-check queue
  media-check queue --stale-minutes 90 --service radarr
  media-check status "Severance"
  media-check available "Star Wars"
  media-check missing

Only the Python standard library is used. Any machine that can reach the
Sonarr/Radarr APIs (same LAN, Tailscale, VPN) can run this.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

TIMEOUT_SECONDS = 20
SERVICES = ("sonarr", "radarr")
MAX_TITLE_LEN = 80


class ApiError(RuntimeError):
    """A Sonarr/Radarr API call failed."""


# ---------------------------------------------------------------- config

def apply_config_file(path: str) -> None:
    """Load KEY=*** lines into os.environ; real environment wins."""
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            os.environ.setdefault(key.strip(), value.strip().strip("'\""))


def load_default_env_file() -> None:
    """Load the bot's .env into os.environ; real environment wins.

    The gateway reads /opt/data/.env itself, but processes started with
    `docker exec` (and sometimes the gateway's own children) do not inherit
    those values — so the scripts load the file directly. Candidates are
    checked in order and every existing one is merged (first value wins).
    """
    candidates = []
    home = os.environ.get("HERMES_HOME")
    if home:
        candidates.append(os.path.join(home, ".env"))
    candidates.append(os.path.join(os.path.expanduser("~"), ".hermes", ".env"))
    candidates.append("/opt/data/.env")
    for path in candidates:
        if os.path.isfile(path):
            try:
                apply_config_file(path)
            except OSError:
                pass


def service_config(name: str):
    """Return (url, api_key) for a service, or None if not configured."""
    url = os.environ.get(f"{name.upper()}_URL", "").rstrip("/")
    key = os.environ.get(f"{name.upper()}_API_KEY", "")
    if url and key:
        return url, key
    return None


# ---------------------------------------------------------------- API

def api_get(base: str, key: str, path: str, params=None):
    url = f"{base}/api/v3/{path.lstrip('/')}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"X-Api-Key": key})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise ApiError(f"authentication failed (HTTP {exc.code}) — check the API key") from exc
        raise ApiError(f"HTTP {exc.code} on /api/v3/{path}") from exc
    except OSError as exc:  # also a connection that opens and then stays silent
        raise ApiError(f"cannot reach the server ({getattr(exc, 'reason', exc)})") from exc
    except json.JSONDecodeError as exc:
        raise ApiError("unexpected non-JSON response") from exc


# ---------------------------------------------------------------- helpers

def fmt_bytes(n) -> str:
    try:
        n = float(n)
    except (TypeError, ValueError):
        return "?"
    if n <= 0:
        return "0B"
    for unit in ("B", "KB", "MB", "GB"):
        if abs(n) < 1024 or unit == "GB":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}TB"


def fmt_age(minutes) -> str:
    if minutes is None:
        return "?"
    minutes = int(minutes)
    if minutes < 60:
        return f"{minutes}m"
    return f"{minutes // 60}h {minutes % 60}m"


def age_minutes(iso_ts):
    """Minutes elapsed since an ISO-8601 timestamp, or None."""
    if not iso_ts or not isinstance(iso_ts, str):
        return None
    try:
        dt = datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - dt).total_seconds() / 60


def percent_done(rec: dict):
    size = rec.get("size")
    left = rec.get("sizeleft", rec.get("sizeLeft"))
    try:
        size, left = float(size), float(left)
    except (TypeError, ValueError):
        return None
    if size <= 0:
        return None
    return max(0.0, min(100.0, (size - left) / size * 100))


def item_title(rec: dict) -> str:
    title = rec.get("title")
    if title:
        return str(title)
    for holder in ("series", "movie"):
        sub = rec.get(holder) or {}
        if isinstance(sub, dict) and sub.get("title"):
            return str(sub["title"])
    return "(unknown title)"


def truncate(text: str, limit: int = MAX_TITLE_LEN) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def status_messages(rec: dict) -> str:
    parts = []
    for m in rec.get("statusMessages") or []:
        if isinstance(m, dict) and m.get("message"):
            parts.append(str(m["message"]))
    if rec.get("errorMessage"):
        parts.append(str(rec["errorMessage"]))
    return "; ".join(parts)


def classify(rec: dict, stale_minutes=None):
    """Return (emoji, label, detail) for one queue record."""
    state = str(rec.get("trackedDownloadState") or "").lower()
    status = str(rec.get("trackedDownloadStatus") or "").lower()
    detail = status_messages(rec)
    age = age_minutes(rec.get("added"))
    pct = percent_done(rec)
    pct_s = f"{pct:.0f}%" if pct is not None else "?"

    if state in ("failed", "failedpending"):
        return "❌", "FAILED", detail or state
    if state == "importblocked":
        return "⚠️", "IMPORT BLOCKED", detail or "download finished but import is blocked"
    if status == "error":
        return "❌", "ERROR", detail or state
    if state == "paused":
        return "⏸", "PAUSED", detail
    if state in ("importpending", "importing"):
        return "📦", state.upper(), detail
    if state == "downloading" or status == "warning":
        if stale_minutes is not None and age is not None and age > stale_minutes:
            return "🐢", f"DOWN {pct_s} — POSSIBLE STALL", f"in queue {fmt_age(age)}" + (f"; {detail}" if detail else "")
        parts = []
        left = rec.get("sizeleft", rec.get("sizeLeft"))
        if left:
            parts.append(f"{fmt_bytes(left)} left")
        eta = rec.get("timeleft") or rec.get("timeLeft")
        if eta:
            parts.append(f"ETA {eta}")
        if detail:
            parts.append(detail)
        return "⬇️", f"DOWN {pct_s}", " · ".join(parts)
    if state == "imported" or state == "completed":
        return "✅", "DONE", detail
    return "•", (state or "UNKNOWN").upper(), detail


# ---------------------------------------------------------------- commands

def fetch_queue(base: str, key: str, service: str):
    params = {"page": 1, "pageSize": 100}
    if service == "sonarr":
        params["includeEpisode"] = "true"
    else:
        params["includeMovie"] = "true"
    data = api_get(base, key, "queue", params)
    if isinstance(data, list):  # some versions return a bare list
        return data, len(data)
    return data.get("records", []), data.get("totalRecords", len(data.get("records", [])))


def cmd_queue(args) -> int:
    selected = [s for s in SERVICES if args.service in ("both", s)]
    failures = 0
    json_out = []
    for service in selected:
        cfg = service_config(service)
        if not cfg:
            print(f"[{service}] not configured ({service.upper()}_URL / {service.upper()}_API_KEY missing)", file=sys.stderr)
            continue
        base, key = cfg
        try:
            records, total = fetch_queue(base, key, service)
        except ApiError as exc:
            print(f"[{service}] error: {exc}", file=sys.stderr)
            failures += 1
            continue

        if args.json:
            for rec in records:
                emoji, label, detail = classify(rec, args.stale_minutes)
                json_out.append({"service": service, "title": item_title(rec), "flag": emoji,
                                 "label": label, "detail": detail, "record": rec})
            continue

        print(f"{service.capitalize()} queue — {total} item(s):")
        if not records:
            print("  (empty)")
            continue
        counts = {}
        for rec in records:
            emoji, label, detail = classify(rec, args.stale_minutes)
            counts[emoji] = counts.get(emoji, 0) + 1
            line = f"  {emoji} {truncate(item_title(rec))} — {label}"
            if detail:
                line += f" · {detail}"
            print(line)
        if total > len(records):
            print(f"  … showing first {len(records)} of {total}")
    if args.json:
        print(json.dumps(json_out, indent=2, default=str))
    return 1 if failures else 0


def season_breakdown(episodes):
    """Group Sonarr episodes by season number.

    Returns [(season_number, total, with_files)] sorted by season;
    season 0 is Specials. A missing or non-numeric seasonNumber
    counts as season 0, matching the S00E00 label convention.
    """
    counts = {}
    for e in episodes:
        try:
            sn = int(e.get("seasonNumber") or 0)
        except (TypeError, ValueError):
            sn = 0
        total, have = counts.get(sn, (0, 0))
        counts[sn] = (total + 1, have + (1 if e.get("hasFile") else 0))
    return [(sn, counts[sn][0], counts[sn][1]) for sn in sorted(counts)]


def fmt_seasons(breakdown):
    """One-line per-season summary:
    '3 seasons — Specials 4/6, Season 1 10/10, Season 2 5/10'."""
    parts = []
    for sn, total, have in breakdown:
        label = "Specials" if sn == 0 else f"Season {sn}"
        parts.append(f"{label} {have}/{total}")
    noun = "season" if len(breakdown) == 1 else "seasons"
    return f"{len(breakdown)} {noun} — " + ", ".join(parts)


def cmd_status(args) -> int:
    query = " ".join(args.query)
    q = _norm(query)
    failures = 0
    results = {"query": query, "radarr": [], "sonarr": []}

    if not q:
        print(f'No Sonarr/Radarr matches for "{query}".')
        return 0

    # The legacy `term` filter is not trustworthy on all Sonarr/Radarr
    # versions (observed: ignored on /series and /movie), so list the
    # library and match client-side -- the same proven path `available`
    # uses. Per-series episode data comes from /episode (which honors
    # seriesId); wanted/missing does not honor seriesId on the affected
    # versions, so missing episodes are computed from the episode list.
    radarr_cfg = service_config("radarr")
    if radarr_cfg:
        base, key = radarr_cfg
        try:
            for m in list(scan_library(base, key, "movie", {},
                                       lambda row: row_matches(row, q)))[:5]:
                results["radarr"].append({
                    "title": m.get("title"),
                    "year": m.get("year"),
                    "hasFile": bool(m.get("hasFile")),
                    "folder": m.get("folderPath") or m.get("path"),
                })
        except ApiError as exc:
            print(f"[radarr] error: {exc}", file=sys.stderr)
            failures += 1

    sonarr_cfg = service_config("sonarr")
    if sonarr_cfg:
        base, key = sonarr_cfg
        try:
            lib_params = {"includeSeasons": False}
            for s in list(scan_library(base, key, "series", lib_params,
                                       lambda row: row_matches(row, q)))[:3]:
                sid = s.get("id")
                total = with_files = None
                seasons = None
                missing_total = None
                sample = []
                if sid is not None:
                    try:
                        episodes = api_get(base, key, "episode",
                                           {"seriesId": sid}) or []
                        total = len(episodes)
                        with_files = sum(1 for e in episodes
                                         if e.get("hasFile"))
                        seasons = season_breakdown(episodes)
                        missing_eps = [e for e in episodes
                                       if not e.get("hasFile")]
                        missing_total = len(missing_eps)
                        for e in missing_eps[:5]:
                            sn = int(e.get("seasonNumber") or 0)
                            en = int(e.get("episodeNumber") or 0)
                            et = e.get("title")
                            label = f"S{sn:02d}E{en:02d}"
                            sample.append(f"{label} — {et}" if et
                                          else label)
                    except ApiError:
                        pass
                results["sonarr"].append({
                    "title": s.get("title"),
                    "episodes_total": total,
                    "episodes_with_files": with_files,
                    "seasons": seasons,
                    "missing_total": missing_total,
                    "missing_sample": sample,
                })
        except ApiError as exc:
            print(f"[sonarr] error: {exc}", file=sys.stderr)
            failures += 1

    if args.json:
        print(json.dumps(results, indent=2, default=str))
        return 1 if failures else 0

    if not results["radarr"] and not results["sonarr"]:
        print(f'No Sonarr/Radarr matches for "{query}".')
        return 1 if failures else 0

    for m in results["radarr"]:
        mark = "✅" if m["hasFile"] else "❌"
        state = "file downloaded" if m["hasFile"] else "no file on the server"
        year = f" ({m['year']})" if m.get("year") else ""
        print(f"[Radarr] {mark} {m['title']}{year} — {state}")
    for s in results["sonarr"]:
        t, w = s.get("episodes_total"), s.get("episodes_with_files")
        if t is None:
            print(f"[Sonarr] {s['title']} — episode data unavailable")
            continue
        print(f"[Sonarr] {s['title']} — {w}/{t} episodes have files")
        seasons = s.get("seasons")
        if seasons:
            print(f"    {fmt_seasons(seasons)}")
        for line in s.get("missing_sample", []):
            print(f"    missing: {line}")
        mt = s.get("missing_total")
        shown = len(s.get("missing_sample", []))
        if mt is not None and mt > shown:
            print(f"    … and {mt - shown} more missing")
    return 1 if failures else 0


def cmd_missing(args) -> int:
    out = {}
    failures = 0
    for service in SERVICES:
        cfg = service_config(service)
        if not cfg:
            continue
        base, key = cfg
        try:
            data = api_get(base, key, "wanted/missing", {"page": 1, "pageSize": 1}) or {}
            out[service] = data.get("totalRecords", 0)
        except ApiError as exc:
            print(f"[{service}] error: {exc}", file=sys.stderr)
            failures += 1
    if args.json:
        print(json.dumps(out, indent=2))
        return 1 if failures else 0
    if not out:
        print("No services configured.", file=sys.stderr)
        return 1
    for service, count in out.items():
        print(f"{service.capitalize()}: {count} monitored item(s) missing a file")
    return 1 if failures else 0


# ---------------------------------------------------------------- library availability

LIBRARY_PAGE_SIZE = 250
MAX_AVAIL_RESULTS = 10


def _norm(text) -> str:
    return " ".join(str(text or "").casefold().split())


def _title_strings(row) -> list:
    vals = [row.get("title"), row.get("originalTitle")]
    for key in ("titles", "aliases"):
        v = row.get(key)
        if isinstance(v, list):
            vals.extend(v)
    alt = row.get("alternateTitles")
    if isinstance(alt, list):
        for entry in alt:
            vals.append(entry.get("title") if isinstance(entry, dict) else entry)
    return [v for v in vals if v]


def row_matches(row, q: str) -> bool:
    """True if q substring-matches any title string of the row.

    'star wars' matches 'Star Wars Episode VI'; a query that CONTAINS a
    short row title (>= 4 chars) also matches, so 'severance please' still
    finds 'Severance'.
    """
    for t in _title_strings(row):
        n = _norm(t)
        if n and (q in n or (len(n) >= 4 and n in q)):
            return True
    return False


def scan_library(base: str, key: str, path: str, params, predicate, cap: int = 20):
    """Page through a library endpoint, yielding rows where predicate holds.

    Handles both paged ({records, totalRecords, pages}) and bare-list
    responses, so it works against any Sonarr/Radarr version.
    """
    page, total = 1, None
    while True:
        merged = dict(params, page=page, pageSize=LIBRARY_PAGE_SIZE)
        resp = api_get(base, key, path, merged)
        if isinstance(resp, dict) and "records" in resp:
            rows = resp.get("records") or []
            total = resp.get("totalRecords") or len(rows)
        else:
            rows = resp if isinstance(resp, list) else []
            total = None
        for row in rows:
            if predicate(row):
                yield row
        if total is None:
            return
        if page * LIBRARY_PAGE_SIZE >= total:
            return
        page += 1
        if page > cap:
            return


def lookup_ids(base: str, key: str, path: str, query: str, ids) -> None:
    """Fold tmdbId/tvdbId of lookup-endpoint hits into ids, so a franchise
    query ('Star Wars') can find library rows whose own titles do not
    contain those words ('Return of the Jedi' shares the franchise id)."""
    try:
        rows = api_get(base, key, path, {"term": query})
    except ApiError:
        return
    if not isinstance(rows, list):
        return
    for r in rows:
        for id_key, bucket in (("tmdbId", "tmdb"), ("tvdbId", "tvdb")):
            v = r.get(id_key)
            if isinstance(v, int) and v > 0:
                ids[bucket].add(v)


def cmd_available(args) -> int:
    query = " ".join(args.query)
    q = _norm(query)
    failures = 0
    configured = 0
    results = {"query": query,
               "radarr": [], "radarr_more": 0,
               "sonarr": [], "sonarr_more": 0}

    for service in SERVICES:
        cfg = service_config(service)
        if not cfg:
            continue
        configured += 1
        base, key = cfg
        try:
            ids = {"tmdb": set(), "tvdb": set()}
            lookup_path = "movie/lookup" if service == "radarr" else "series/lookup"
            lib_path = "movie" if service == "radarr" else "series"
            lib_params = {} if service == "radarr" else {"includeSeasons": False}
            lookup_ids(base, key, lookup_path, query, ids)
            rows, seen = [], set()

            def add(row):
                mid = row.get("id")
                rows.append({"id": mid, "title": row.get("title"),
                             "year": row.get("year"),
                             "hasFile": bool(row.get("hasFile")),
                             "tmdbId": row.get("tmdbId"), "tvdbId": row.get("tvdbId")})
                if mid is not None:
                    seen.add(mid)

            for m in scan_library(base, key, lib_path, lib_params,
                                  lambda row: row_matches(row, q)):
                add(m)
            # franchise rows: library items sharing a lookup id with a match
            for m in scan_library(base, key, lib_path, lib_params,
                                  lambda row: (row.get("tmdbId") in ids["tmdb"]
                                               or row.get("tvdbId") in ids["tvdb"])):
                if m.get("id") not in seen:
                    add(m)

            results[service] = rows[:MAX_AVAIL_RESULTS]
            results[service + "_more"] = max(0, len(rows) - MAX_AVAIL_RESULTS)
            if service == "sonarr":
                for r in results["sonarr"]:
                    rid = r.get("id")
                    if rid is None:
                        continue
                    try:
                        episodes = api_get(base, key, "episode", {"seriesId": rid}) or []
                        r["episodes_total"] = len(episodes)
                        r["episodes_with_files"] = sum(
                            1 for e in episodes if e.get("hasFile"))
                        r["seasons"] = season_breakdown(episodes)
                    except ApiError:
                        r["episodes_total"] = None
                        r["episodes_with_files"] = None
                        r["seasons"] = None
        except ApiError as exc:
            print(f"[{service}] error: {exc}", file=sys.stderr)
            failures += 1

    if args.json:
        print(json.dumps(results, indent=2, default=str))
        return 1 if failures else 0
    if not configured:
        print("No services configured.", file=sys.stderr)
        return 1

    found = False
    for service in SERVICES:
        for r in results[service]:
            found = True
            year = f" ({r['year']})" if r.get("year") else ""
            if service == "radarr":
                mark = "✅" if r["hasFile"] else "❌"
                state = "file downloaded" if r["hasFile"] else "no file on the server"
                print(f"[Radarr] {mark} {r['title']}{year} — {state}")
            else:
                total, have = r.get("episodes_total"), r.get("episodes_with_files")
                if total is None:
                    print(f"[Sonarr] {r['title']}{year}")
                else:
                    print(f"[Sonarr] {r['title']}{year} — {have}/{total} episodes have files")
                    seasons = r.get("seasons")
                    if seasons:
                        print(f"    {fmt_seasons(seasons)}")
        extra = results[service + "_more"]
        if extra:
            print(f"… and {extra} more")
    if not found and not failures:
        print(f"Nothing in the library matches “{query}”.")
    return 1 if failures else 0


# ---------------------------------------------------------------- main

def main(argv=None) -> int:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", default=argparse.SUPPRESS,
                        help="path to a KEY=*** file with URLs/API keys")
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                        help="machine-readable output")

    parser = argparse.ArgumentParser(prog="media-check", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter,
                                     parents=[common])
    sub = parser.add_subparsers(dest="command", required=True)

    p_queue = sub.add_parser("queue", help="show download queue, flag stuck items", parents=[common])
    p_queue.add_argument("--service", choices=("both", "sonarr", "radarr"), default="both")
    p_queue.add_argument("--stale-minutes", type=int, default=None,
                         help="flag items still downloading after this many minutes (possible stall)")

    p_status = sub.add_parser("status", help="has the file been downloaded for a title?", parents=[common])
    p_status.add_argument("query", nargs="+", help="movie or series name")

    p_available = sub.add_parser("available", help="is a title (or franchise) in the library?", parents=[common])
    p_available.add_argument("query", nargs="+", help="movie, series or franchise name")

    sub.add_parser("missing", help="count missing episodes/movies", parents=[common])

    args = parser.parse_args(argv)
    args.json = getattr(args, "json", False)
    config_path = getattr(args, "config", None)
    if config_path:
        try:
            apply_config_file(config_path)
        except OSError as exc:
            print(f"cannot read --config: {exc}", file=sys.stderr)
            return 2
    load_default_env_file()

    if args.command == "queue":
        return cmd_queue(args)
    if args.command == "status":
        return cmd_status(args)
    if args.command == "available":
        return cmd_available(args)
    if args.command == "missing":
        return cmd_missing(args)
    return 2


if __name__ == "__main__":
    sys.exit(main())