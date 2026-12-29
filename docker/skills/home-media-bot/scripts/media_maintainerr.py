# SPDX-License-Identifier: AGPL-3.0-or-later
"""media-maintainerr — what the scheduled cleanup (Maintainerr) has deleted.

Used by media_seerr.py; not a command of its own.

  MAINTAINERR_URL   e.g. http://192.168.1.10:6246 (base URL). Optional.
                    Maintainerr's API takes no key.

READ-ONLY, and GET alone does not guarantee that here: Maintainerr has GET
routes that change things (/api/collections/deactivate/N wipes a collection's
membership). get() therefore refuses every path not listed in SAFE_PATHS.
"""
import datetime
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import media_check as mc

TIMEOUT_SECONDS = 10
LOG_PAGE_SIZE = 1000
MAX_LOG_PAGES = 20
SAFE_PATHS = re.compile(
    r"/api/collections/(overlay-data|logs/\d+/content/\d+)")
# ServarrAction values that delete files: delete, unmonitor + delete all,
# unmonitor + delete existing, delete show if empty. The others only
# unmonitor or change quality, yet write the same "handled" log line.
DELETING_ACTIONS = {0, 1, 2, 5}
HANDLED = re.compile(r'Successfully handled "(.*)"$')
BELOW_SHOW = re.compile(r"(.*) - season (\d+)( - episode \d+)?$")

ApiError = mc.ApiError
apply_config_file = mc.apply_config_file
load_default_env_file = mc.load_default_env_file


def config():
    """Base URL, or None when Maintainerr is not configured."""
    url = os.environ.get("MAINTAINERR_URL", "").strip().rstrip("/")
    return url or None


def get(base, path, params=None):
    if not SAFE_PATHS.fullmatch(path):
        raise ApiError(f"refused: {path} is not a known read-only path")
    query = "?" + urllib.parse.urlencode(
        params, quote_via=urllib.parse.quote) if params else ""
    try:
        with urllib.request.urlopen(f"{base}{path}{query}",
                                    timeout=TIMEOUT_SECONDS) as resp:
            # Maintainerr answers 200 with an empty body when a read fails.
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise ApiError(f"HTTP {exc.code} on {path}") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise ApiError(f"cannot reach the cleanup server ({exc})") from exc
    except ValueError as exc:
        raise ApiError("empty or non-JSON response") from exc


def parse_time(text):
    """Aware datetime from an ISO timestamp, or None."""
    text = re.sub(r"\.\d+", "", str(text or "")).replace("Z", "+00:00")
    try:
        when = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=datetime.timezone.utc)


def cleanups(base):
    """Every deletion on record: [{kind, title, season, episode, when}].

    The log has titles only (no ids, no year for movies) and is pruned after
    the collection's keepLogsForMonths, 6 by default.
    """
    groups = get(base, "/api/collections/overlay-data")
    if not isinstance(groups, list):
        raise ApiError("unexpected answer to the collection list")
    out = []
    for group in groups:
        if group.get("arrAction") not in DELETING_ACTIONS:
            continue
        kind = "movie" if group.get("type") == "movie" else "tv"
        seen = 0
        for page in range(1, MAX_LOG_PAGES + 1):
            data = get(base, f"/api/collections/logs/{group['id']}/content/{page}",
                       {"search": "Successfully handled", "size": LOG_PAGE_SIZE})
            items = data.get("items") or []
            seen += len(items)
            for item in items:
                handled = HANDLED.match(str(item.get("message") or ""))
                when = parse_time(item.get("timestamp"))
                if not handled or not when:
                    continue
                title, season, episode = handled.group(1), None, False
                below = BELOW_SHOW.match(title) if kind == "tv" else None
                if below:
                    title, season = below.group(1), int(below.group(2))
                    episode = bool(below.group(3))
                out.append({"kind": kind, "title": title, "season": season,
                            "episode": episode, "when": when})
            if not items or seen >= (data.get("totalSize") or 0):
                break
    return out
