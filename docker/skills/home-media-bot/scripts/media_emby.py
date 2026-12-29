#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""media-emby — read-only lookup of the home Emby library.

Commands:
  lookup <query>   Where is a title on Emby? Reports library placement:
                   section, series (with year), seasons incl. Specials.

Configuration — environment variables, or the bot's .env file (loaded
automatically from $HERMES_HOME/.env, ~/.hermes/.env, /opt/data/.env),
or a KEY=*** file via --config (highest precedence after the real environment):
  EMBY_URL         e.g. http://192.168.1.10:8096
  EMBY_API_KEY     Emby: Dashboard > Advanced > API Keys

Examples:
  media-emby lookup "Star Wars"
  media-emby lookup "Clone Wars"

Only the Python standard library is used. Read-only: the script issues
GET requests only and reports Emby UI placement — never file paths.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

TIMEOUT_SECONDS = 20
MAX_TITLE_LEN = 80
MAX_MATCHES_PER_SECTION = 10
SECTION_TYPES = ("tvshows", "movies")


class ApiError(RuntimeError):
    """An Emby API call failed."""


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


def emby_config():
    """Return (url, api_key) for Emby, or None if not configured."""
    url = os.environ.get("EMBY_URL", "").rstrip("/")
    key = os.environ.get("EMBY_API_KEY", "")
    if url and key:
        return url, key
    return None


# ---------------------------------------------------------------- API

def emby_get(base: str, key: str, path: str, params=None):
    url = f"{base}{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"X-Emby-Token": key})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise ApiError(f"authentication failed (HTTP {exc.code}) — check the EMBY_API_KEY") from exc
        raise ApiError(f"HTTP {exc.code} on {path}") from exc
    except OSError as exc:  # also a connection that opens and then stays silent
        raise ApiError(f"cannot reach the Emby server ({getattr(exc, 'reason', exc)})") from exc
    except json.JSONDecodeError as exc:
        raise ApiError("unexpected non-JSON response") from exc


# ---------------------------------------------------------------- emby queries

def get_sections(base: str, key: str):
    """Library sections worth searching, as (name, type, item_id)."""
    data = emby_get(base, key, "/emby/Library/VirtualFolders")
    out = []
    if isinstance(data, list):
        for vf in data:
            ctype = (vf.get("CollectionType") or "").lower()
            item_id = vf.get("ItemId")
            if ctype in SECTION_TYPES and item_id:
                out.append((vf.get("Name") or "Unnamed", ctype, item_id))
    return out


def search_section(base: str, key: str, section_id, query: str):
    """Series/movies in one section matching the query (server-side filter)."""
    params = {
        "ParentId": section_id,
        "SearchTerm": query,
        "IncludeItemTypes": "Series,Movie",
        "Recursive": "true",
        "Fields": "ProductionYear",
        "Limit": str(MAX_MATCHES_PER_SECTION),
    }
    data = emby_get(base, key, "/emby/Items", params)
    return data.get("Items", []) if isinstance(data, dict) else []


def get_seasons(base: str, key: str, series_id):
    """Seasons of a series, as (index_number, name) sorted by index."""
    params = {"ParentId": series_id, "IncludeItemTypes": "Season",
              "Recursive": "true"}
    data = emby_get(base, key, "/emby/Items", params)
    items = data.get("Items", []) if isinstance(data, dict) else []
    out = []
    for season in items:
        idx = season.get("IndexNumber")
        idx = idx if isinstance(idx, int) else -1
        out.append((idx, season.get("Name") or ""))
    out.sort(key=lambda pair: pair[0])
    return out


def count_episodes(base: str, key: str, series_id):
    """(total, per-season counts keyed by season index number)."""
    params = {"ParentId": series_id, "IncludeItemTypes": "Episode",
              "Recursive": "true", "Limit": "1000"}
    data = emby_get(base, key, "/emby/Items", params)
    items = data.get("Items", []) if isinstance(data, dict) else []
    counts = {}
    for ep in items:
        idx = ep.get("ParentIndexNumber")
        idx = idx if isinstance(idx, int) else -1
        counts[idx] = counts.get(idx, 0) + 1
    total = len(items)
    if isinstance(data, dict) and "TotalRecordCount" in data:
        total = data["TotalRecordCount"]
    return total, counts


# ---------------------------------------------------------------- output

def fmt_title(item: dict) -> str:
    name = item.get("Name") or "?"
    year = item.get("ProductionYear")
    if year:
        return f"{name} ({year})"
    return name


def fmt_series(base: str, key: str, section_name: str, item: dict) -> str:
    series_id = item.get("Id")
    head = f"{section_name} — {fmt_title(item)}"
    if not series_id:
        return head
    try:
        seasons = get_seasons(base, key, series_id)
        total, counts = count_episodes(base, key, series_id)
    except ApiError:
        return f"{head} — season details unavailable"
    if not seasons:
        return f"{head} — {total} episode(s) listed"
    parts = []
    has_specials = False
    for idx, sname in seasons:
        n = counts.get(idx, 0)
        if idx == 0:
            has_specials = True
            parts.append(f"Specials ({n})")
        else:
            label = sname or f"Season {idx}"
            parts.append(f"{label} ({n})")
    tail = f"{len(seasons)} season(s), {total} episode(s): " + ", ".join(parts)
    if not has_specials:
        tail += ". No Specials season."
    return f"{head} — {tail}"


def cmd_lookup(query: str) -> int:
    query = (query or "").strip()
    if not query:
        print("usage: media_emby.py lookup \"<title>\"")
        return 2
    if len(query) > MAX_TITLE_LEN:
        query = query[:MAX_TITLE_LEN]
    cfg = emby_config()
    if not cfg:
        print("Emby is not configured (EMBY_URL / EMBY_API_KEY missing from the .env).")
        return 0
    base, key = cfg
    try:
        sections = get_sections(base, key)
        matches = []
        for section_name, _ctype, section_id in sections:
            for item in search_section(base, key, section_id, query):
                matches.append((section_name, item))
    except ApiError as exc:
        print(f"Emby lookup failed: {exc}")
        return 1
    if not matches:
        print(f"No Emby results for \"{query}\".")
        return 0
    print(f"Emby results for \"{query}\":")
    for section_name, item in matches:
        if (item.get("Type") or "") == "Series":
            print("- " + fmt_series(base, key, section_name, item))
        else:
            print(f"- {section_name} — {fmt_title(item)}")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="media_emby.py",
        description="Read-only lookups against the home Emby library.")
    parser.add_argument("--config", default="",
                        help="KEY=value file loaded before the .env file")
    sub = parser.add_subparsers(dest="command")
    p_lookup = sub.add_parser("lookup", help="where a title sits on Emby")
    p_lookup.add_argument("query")
    args = parser.parse_args(argv)

    if args.config:
        apply_config_file(args.config)
    load_default_env_file()

    if args.command == "lookup":
        return cmd_lookup(args.query)
    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())