#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""media-watchable — cross-check BOTH sides before anything is called
"ready to watch": the download servers (Sonarr/Radarr) AND the Emby library.

Commands:
  check <query>   Per title: is the file downloaded, is it on Emby, and do
                  the two sides agree? Reports per title:
                    ready   — downloaded AND on Emby
                    ⏳       — not fully downloaded yet (episodes/movies without files)
                    ⚠️       — downloaded but NOT on Emby (sync drift)
                    ℹ️       — on Emby only, not on the download servers

Configuration — environment variables, or the bot's .env file (loaded
automatically from $HERMES_HOME/.env, ~/.hermes/.env, /opt/data/.env),
or a KEY=value file via --config (highest precedence after the real
environment):
  SONARR_URL / SONARR_API_KEY
  RADARR_URL / RADARR_API_KEY
  EMBY_URL / EMBY_API_KEY

Examples:
  media_watchable.py check "Charlie Brown"
  media_watchable.py check "Clone Wars"

Only the Python standard library is used. Read-only: GET requests only;
Emby placement is reported in UI terms — never file paths. The download
side reuses the proven matching from media_check.py (client-side title
matching + franchise ids); the Emby side reuses media_emby.py.
"""
from __future__ import annotations

import argparse
import os
import sys

# Sibling modules live next to this file; make them importable no matter
# how this script is launched (direct run, subprocess, importlib load).
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import media_check as mc
import media_emby as me

# Re-exported so generic tooling (e.g. tests/test_envload.py) can
# treat this module like the other media scripts.
load_default_env_file = mc.load_default_env_file
apply_config_file = mc.apply_config_file

MAX_TITLE_LEN = 80
MAX_EMBY_ONLY = 5

# Stable marker the MCP wrapper greps for to ping the owner about drift.
DRIFT_MARK = "NOT on Emby"


# ---------------------------------------------------------------- join keys

def _join_key(text) -> str:
    """Punctuation-insensitive join key: casefold, alphanumerics only."""
    cleaned = "".join(ch if ch.isalnum() else " "
                      for ch in str(text or "").casefold())
    return " ".join(cleaned.split())


# ---------------------------------------------------------------- queries

def download_matches(query: str):
    """Library rows matching the query on Radarr/Sonarr.

    Same proven path as cmd_available: client-side title matching plus
    franchise lookup ids. Returns (rows, failed_services); series rows
    carry episodes_total / episodes_with_files.
    """
    q = mc._norm(query)
    rows, failed = [], 0
    for service in mc.SERVICES:
        cfg = mc.service_config(service)
        if not cfg:
            continue
        base, key = cfg
        try:
            ids = {"tmdb": set(), "tvdb": set()}
            lookup_path = ("movie/lookup" if service == "radarr"
                           else "series/lookup")
            lib_path = "movie" if service == "radarr" else "series"
            lib_params = {} if service == "radarr" else {"includeSeasons": False}
            mc.lookup_ids(base, key, lookup_path, query, ids)
            found, seen = [], set()

            def add(row):
                mid = row.get("id")
                found.append({"service": service, "id": mid,
                              "title": row.get("title"), "year": row.get("year"),
                              "hasFile": bool(row.get("hasFile")),
                              "tmdbId": row.get("tmdbId"),
                              "tvdbId": row.get("tvdbId")})
                if mid is not None:
                    seen.add(mid)

            for m in mc.scan_library(base, key, lib_path, lib_params,
                                     lambda row: mc.row_matches(row, q)):
                add(m)
            # franchise rows: library items sharing a lookup id with a match
            for m in mc.scan_library(base, key, lib_path, lib_params,
                                     lambda row: (row.get("tmdbId") in ids["tmdb"]
                                                  or row.get("tvdbId") in ids["tvdb"])):
                if m.get("id") not in seen:
                    add(m)
            if service == "sonarr":
                for r in found:
                    rid = r.get("id")
                    if rid is None:
                        continue
                    try:
                        episodes = mc.api_get(base, key, "episode",
                                              {"seriesId": rid}) or []
                        r["episodes_total"] = len(episodes)
                        r["episodes_with_files"] = sum(
                            1 for e in episodes if e.get("hasFile"))
                    except mc.ApiError:
                        r["episodes_total"] = None
                        r["episodes_with_files"] = None
            rows.extend(found[:mc.MAX_AVAIL_RESULTS])
        except mc.ApiError as exc:
            print(f"[{service}] error: {exc}", file=sys.stderr)
            failed += 1
    return rows, failed


def emby_matches(base: str, key: str, query: str):
    """[(section_name, item)] across tvshows/movies sections (server-side
    SearchTerm filter — proven to work on Emby)."""
    sections = me.get_sections(base, key)
    out = []
    for section_name, _ctype, section_id in sections:
        for item in me.search_section(base, key, section_id, query):
            out.append((section_name, item))
    return out


# ---------------------------------------------------------------- verdicts

def is_complete(row) -> bool:
    """Download-side completeness: movie has its file; series has files
    for every listed episode."""
    if row["service"] == "radarr":
        return bool(row["hasFile"])
    total = row.get("episodes_total")
    have = row.get("episodes_with_files")
    if total is None or have is None:
        return False
    return total > 0 and have == total


def progress_note(row) -> str:
    if row["service"] == "radarr":
        return "no file on the server"
    total = row.get("episodes_total")
    have = row.get("episodes_with_files")
    if total is None:
        return "episode data unavailable"
    return f"not fully downloaded yet ({have}/{total} episodes have files)"


def linked_sections(row, emby_index):
    """Emby sections whose item title join-matches this row's title."""
    return emby_index.get(_join_key(row.get("title")), [])


def cmd_check(query: str) -> int:
    query = (query or "").strip()
    if not query:
        print('usage: media_watchable.py check "<title>"')
        return 2
    if len(query) > MAX_TITLE_LEN:
        query = query[:MAX_TITLE_LEN]

    dl_rows, failed = download_matches(query)

    emby_state = "ok"  # ok | unconfigured | failed
    emby = None
    cfg = me.emby_config()
    if not cfg:
        emby_state = "unconfigured"
    else:
        try:
            emby = emby_matches(cfg[0], cfg[1], query)
        except me.ApiError as exc:
            print(f"[emby] error: {exc}", file=sys.stderr)
            emby_state = "failed"
            failed += 1

    emby_index = {}
    for section_name, item in (emby or []):
        emby_index.setdefault(_join_key(item.get("Name")), []).append(
            (section_name, item))
    emby_ok = emby_state == "ok"

    lines = []
    for row in dl_rows:
        title = row.get("title") or "?"
        year = f" ({row['year']})" if row.get("year") else ""
        head = f"{title}{year}"
        links = linked_sections(row, emby_index)
        sections = ", ".join(name for name, _ in links)
        service = row["service"].capitalize()
        if is_complete(row):
            if not emby_ok:
                lines.append(f"- ✅ {head} — downloaded ({service}); Emby "
                             f"check unavailable")
            elif links:
                lines.append(f"- ✅ {head} — downloaded ({service}) and on "
                             f"Emby: {sections}")
            else:
                lines.append(f"- ⚠️ {head} — downloaded ({service}) but "
                             f"{DRIFT_MARK} — Emby may not have scanned it yet")
        else:
            note = progress_note(row)
            if emby_ok and links:
                lines.append(f"- ⏳ {head} — {note}; Emby already lists it: "
                             f"{sections}")
            else:
                lines.append(f"- ⏳ {head} — {note}")

    dl_keys = {_join_key(r.get("title")) for r in dl_rows}
    shown = 0
    extra = 0
    for key in sorted(emby_index):
        if key in dl_keys:
            continue
        for section_name, item in emby_index[key]:
            if shown >= MAX_EMBY_ONLY:
                extra += 1
                continue
            shown += 1
            lines.append(f"- ℹ️ {me.fmt_title(item)} — on Emby ({section_name})"
                         f" but not on the download servers")
    if extra:
        lines.append(f"- … and {extra} more Emby-only match(es)")

    if not lines and failed:
        print(f'Could not check "{query}": not every server answered. Try again in a minute.')
        return 1
    if not lines:
        print(f'Nothing found for "{query}" on the download servers or on Emby.')
        return 0
    print(f'Watchable check for "{query}":')
    for line in lines:
        print(line)
    if emby_state == "unconfigured" and dl_rows:
        print("(Emby is not configured — watchability could not be checked.)")
    elif emby_state == "failed":
        print("(The Emby check failed — results cover the download servers only.)")
    return 1 if failed else 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="media_watchable.py",
        description="Cross-check the download servers and the Emby library "
                    "before anything is called ready to watch.")
    parser.add_argument("--config", default="",
                        help="KEY=value file loaded before the .env file")
    sub = parser.add_subparsers(dest="command")
    p_check = sub.add_parser("check", help="is a title ready to watch?")
    p_check.add_argument("query", nargs="+")
    args = parser.parse_args(argv)

    if args.config:
        mc.apply_config_file(args.config)
    mc.load_default_env_file()

    if args.command == "check":
        return cmd_check(" ".join(args.query))
    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())