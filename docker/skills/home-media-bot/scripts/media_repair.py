#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""media-repair — safe, audited write actions for home Sonarr/Radarr/Emby.

Read-only companion: media_check.py (queue / status / missing). This script
performs the *repair* actions Discord users can ask for, with guardrails
enforced here (not just by the caller):

  MEDIA_BOT_ALLOW_REPAIR         repairs are ON by default; set to
                                 false/0/no/off to make the bot read-only
  MEDIA_BOT_REPAIR_ALLOWED_USERS comma-separated Discord user IDs allowed to
                                 request repairs (checked against --actor)
  --yes                          required for queue mutations (retry/remove)
  --dry-run                      print the plan without executing
  --actor <discord-user-id>      who requested it; recorded in the audit log
  --owner-approved               owner approval for a gated action (remove is
                                 always gated; retry only on a downgrade)

Owner gates:
  remove  is ALWAYS held for owner approval -- users may unstick items
          (retry), but only the owner may delete.
  retry   is held only when the release is a DOWNGRADE: its quality is
          compared against the best already imported for that series/movie
          and, if LOWER, held. (Unknown quality is never gated.)
A held action writes a pending request to
<HERMES_HOME>/media-repair-pending.jsonl, prints "OWNER-GATE: ..." (remove)
or "DOWNGRADE-GATE: ..." (retry) with "pending-request: <key>", and exits 3.
The owner approves out-of-band (a Telegram ping carries the key) by running
`pending --approve <key>` on the box, or by re-running with --owner-approved.
Exit codes: 0 ok · 1 API/target error · 2 refused by a guardrail ·
3 held for owner approval · 4 Emby rescan ran but the title did not
appear (the MCP layer turns that into the owner alert).

Commands:
  retry  <queue-id-or-title>
                      remove a stuck/failed queue item, blocklist the release,
                      and let Sonarr/Radarr search for a replacement. The
                      target may be a numeric queue id or plain title text;
                      the service (sonarr/radarr) and queue id are resolved
                      automatically — requesters never need to know which
                      server an item lives on.
  remove <queue-id-or-title>
                      remove a queue item (--keep-download keeps the download
                      itself; --blocklist also blocks the release). ALWAYS
                      held for owner approval (exit 3) unless --owner-approved.
                      Same id-or-title resolution as retry.
  import <title>      add finished downloads that Sonarr/Radarr refuse to
                      import by themselves. ALWAYS held for owner approval
                      (exit 3). The files are checked when asked and again
                      when approved: harmful file types, samples and files of
                      another title or episode are never imported.
  search <title>      trigger a search for a series/movie by name
  rescan <title>      rescan a series/movie folder (fixes "file not detected"
                      import blocks)
  emby-rescan <title>
                      force a rescan of the Emby library so a downloaded
                      title Emby has not picked up yet appears. If the title
                      IS already on Emby, that item is refreshed instead.
                      Waits (MEDIA_BOT_RESCAN_WAIT, default 180s) and exits 4
                      if the title still has not appeared. Non-destructive.
  pending [--deny K | --approve K]
                      list unresolved approval requests. --deny KEY marks one
                      denied; --approve KEY executes a held remove/downgrade/import
                      and marks it executed.

Configuration — same environment variables as media-check (SONARR_URL /
SONARR_API_KEY / RADARR_URL / RADARR_API_KEY), plus EMBY_URL / EMBY_API_KEY
for emby-rescan. The bot's .env file is loaded automatically
($HERMES_HOME/.env, ~/.hermes/.env, /opt/data/.env); a --config file and the
real environment take precedence over it.

Audit log: <HERMES_HOME>/logs/media-repair-audit.jsonl (fallbacks: /opt/data,
then the current directory). Every executed action appends one JSON line.

Only the Python standard library is used.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import fcntl
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import media_downloads as md  # read-only queue helpers and plain-word reasons
import media_emby as me  # read-only Emby helpers (config / sections / search);
                         # media_emby stays GET-only — Emby writes live here

TIMEOUT_SECONDS = 10
SERVICES = ("sonarr", "radarr")
MAX_TITLE_LEN = 80
FALSY = {"false", "0", "no", "off"}
RESCAN_MISS = 4             # exit code: rescan ran, title never appeared
RESCAN_WAIT_DEFAULT = 180   # seconds to wait for a rescanned title to appear
RESCAN_POLL_DEFAULT = 10    # seconds between appearance checks
REFRESH_PARAMS = {          # Emby refresh query — community-verified shape
    "Recursive": "true",
    "MetadataRefreshMode": "Default",
    "ImageRefreshMode": "Default",
    "ReplaceAllMetadata": "false",
    "ReplaceAllImages": "false",
}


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

def api_request(base: str, key: str, method: str, path: str, params=None, body=None,
                timeout=TIMEOUT_SECONDS):
    """Call /api/v3/<path>; return (status, parsed-json-or-None)."""
    url = f"{base}/api/v3/{path.lstrip('/')}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"X-Api-Key": key,
                                          "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            try:
                return resp.getcode(), json.loads(raw) if raw.strip() else None
            except json.JSONDecodeError:
                return resp.getcode(), None
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            raw = exc.read().decode("utf-8", "replace")
            parsed = json.loads(raw) if raw.strip() else None
            if isinstance(parsed, dict):
                detail = str(parsed.get("message") or parsed.get("title") or "")
        except Exception:
            pass
        suffix = f": {detail}" if detail else ""
        if exc.code in (401, 403):
            raise ApiError(f"authentication failed (HTTP {exc.code}) — check the API key") from exc
        if exc.code == 404:
            raise ApiError(f"not found (HTTP 404){suffix}") from exc
        raise ApiError(f"HTTP {exc.code}{suffix} on {method} /api/v3/{path}") from exc
    except OSError as exc:  # also a connection that opens and then stays silent
        raise ApiError(f"cannot reach the server ({getattr(exc, 'reason', exc)})") from exc


def api_get(base: str, key: str, path: str, params=None, timeout=TIMEOUT_SECONDS):
    _, data = api_request(base, key, "GET", path, params=params, timeout=timeout)
    return data


# ---------------------------------------------------------------- helpers

def truncate(text: str, limit: int = MAX_TITLE_LEN) -> str:
    text = str(text)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def item_title(rec: dict) -> str:
    title = rec.get("title")
    if title:
        return str(title)
    for holder in ("series", "movie"):
        sub = rec.get(holder) or {}
        if isinstance(sub, dict) and sub.get("title"):
            return str(sub["title"])
    return "(unknown title)"


def describe_record(rec) -> str:
    if not isinstance(rec, dict):
        return "(unknown item)"
    state = str(rec.get("trackedDownloadState") or rec.get("status") or "?")
    return f"{truncate(item_title(rec))} [{state}]"


# ---------------------------------------------------------------- quality

QUALITY_RESOLUTIONS = {"2160": 5, "1080": 4, "720": 3, "576": 2, "480": 1}
QUALITY_SOURCES = {"remux": 6, "webdl": 5, "webrip": 4, "bluray": 3,
                   "raw": 2, "hdtv": 1, "dvd": 1, "sdtv": 0, "vhs": 0}
_RES_LABELS = {5: "2160p", 4: "1080p", 3: "720p", 2: "576p", 1: "480p"}
_SRC_LABELS = {6: "Remux", 5: "WEBDL", 4: "WEBRip", 3: "Bluray", 2: "Raw",
               1: "TV/DVD", 0: ""}


def quality_rank(qname):
    """(resolution_rank, source_rank) for a quality name, or None if unknown.

    Resolution dominates; the source tier breaks ties. Names with no
    recognisable resolution or source keyword return None — callers must not
    gate on unknown quality.
    """
    if not qname:
        return None
    name = str(qname).lower()
    res, matched_res = 0, False
    m = re.search(r"(\d{3,4})p", name)
    if m:
        matched_res = True
        res = QUALITY_RESOLUTIONS.get(m.group(1), 0)
    src, matched_src = 0, False
    for key, rank in QUALITY_SOURCES.items():
        if key in name:
            matched_src = True
            src = max(src, rank)
    if not (matched_res or matched_src):
        return None
    return (res, src)


def rank_label(rank) -> str:
    if not rank:
        return "unknown"
    res, src = rank
    src_label = _SRC_LABELS.get(src, "")
    res_label = _RES_LABELS.get(res, "?")
    return f"{src_label}-{res_label}" if src_label else res_label


def record_quality(rec):
    """Quality name carried by a queue/file record (best effort)."""
    q = rec.get("quality") if isinstance(rec, dict) else None
    if isinstance(q, dict):
        inner = q.get("quality")
        if isinstance(inner, dict) and inner.get("name"):
            return str(inner["name"])
        if q.get("name"):
            return str(q["name"])
    return None


def library_best_quality(service: str, base: str, key: str, rec):
    """Rank of the best already-imported file for the item's series/movie.

    Returns None when there are no files, the record lacks a series/movie id,
    or the lookup fails — callers must treat None as "do not gate".
    """
    try:
        if service == "sonarr":
            series = rec.get("series") if isinstance(rec.get("series"), dict) else {}
            sid = rec.get("seriesId") or series.get("id")
            if not sid:
                return None
            rows = api_get(base, key, "episodeFile", {"seriesId": sid}) or []
        else:
            movie = rec.get("movie") if isinstance(rec.get("movie"), dict) else {}
            mid = rec.get("movieId") or movie.get("id")
            if not mid:
                return None
            rows = api_get(base, key, "movieFile", {"movieId": mid}) or []
    except ApiError:
        return None
    best = None
    for row in (rows if isinstance(rows, list) else []):
        rank = quality_rank(record_quality(row))
        if rank and (best is None or rank > best):
            best = rank
    return best


def downgrade_check(service: str, base: str, key: str, rec):
    """(gated, detail) — is this queue item a downgrade vs the library?"""
    q_item = quality_rank(record_quality(rec))
    if q_item is None:
        return False, ""
    q_lib = library_best_quality(service, base, key, rec)
    if q_lib is None:
        return False, ""
    if q_item < q_lib:
        return True, (f"release {rank_label(q_item)} is below the library's best "
                      f"{rank_label(q_lib)}")
    return False, ""


# ---------------------------------------------------------------- guardrails

def repairs_enabled() -> bool:
    # ON by default: only an explicit falsy value disables repairs.
    return os.environ.get("MEDIA_BOT_ALLOW_REPAIR", "").strip().lower() not in FALSY


def actor_allowed(actor):
    """(ok, reason). Enforced only when MEDIA_BOT_REPAIR_ALLOWED_USERS is set."""
    allowed = os.environ.get("MEDIA_BOT_REPAIR_ALLOWED_USERS", "").strip()
    if not allowed:
        return True, None
    ids = {a.strip() for a in allowed.split(",") if a.strip()}
    if not actor or not str(actor).strip():
        return False, ("MEDIA_BOT_REPAIR_ALLOWED_USERS is set — pass --actor with "
                       "the requesting Discord user's ID")
    if str(actor).strip() not in ids:
        return False, f"--actor {str(actor).strip()} is not in MEDIA_BOT_REPAIR_ALLOWED_USERS"
    return True, None


def preflight(args) -> int:
    """Common gates for every command. Returns 0 to proceed, else an exit code."""
    if not repairs_enabled():
        print("repairs are disabled — MEDIA_BOT_ALLOW_REPAIR is set to a falsy value "
              "in the bot's .env; remove it or set it to true to re-enable",
              file=sys.stderr)
        return 2
    ok, reason = actor_allowed(getattr(args, "actor", None))
    if not ok:
        print(f"refused: {reason}", file=sys.stderr)
        return 2
    return 0


# ---------------------------------------------------------------- audit

def audit_log_path() -> str:
    for base in (os.environ.get("HERMES_HOME"), "/opt/data", os.getcwd()):
        if base and os.path.isdir(base):
            logs = os.path.join(base, "logs")
            return os.path.join(logs if os.path.isdir(logs) else base,
                                "media-repair-audit.jsonl")
    return os.path.join(os.getcwd(), "media-repair-audit.jsonl")


def audit(entry: dict) -> None:
    entry = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), **entry}
    try:
        path = audit_log_path()
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, default=str) + "\n")
    except OSError:
        pass  # auditing must never break the action itself


# ---------------------------------------------------------------- pending approvals

def pending_path() -> str:
    for base in (os.environ.get("HERMES_HOME"), "/opt/data", os.getcwd()):
        if base and os.path.isdir(base):
            return os.path.join(base, "media-repair-pending.jsonl")
    return os.path.join(os.getcwd(), "media-repair-pending.jsonl")


def append_pending(entry: dict) -> None:
    entry = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), **entry}
    try:
        path = pending_path()
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, default=str) + "\n")
    except OSError:
        pass  # the gate message itself carries the details; never crash on this


def unresolved_pending():
    """Latest record per key whose status is still 'pending'."""
    latest = {}
    try:
        with open(pending_path(), encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if entry.get("key"):
                    latest[entry["key"]] = entry  # append order; last wins
    except OSError:
        return []
    return [e for e in latest.values() if e.get("status") == "pending"]


def pending_key(command: str, service: str, queue_id) -> str:
    return f"{command}:{service}:{queue_id}"


# ---------------------------------------------------------------- queue ops

def queue_record(base: str, key: str, qid: int):
    """Look up a queue record by id.

    Uses the paginated LIST endpoint, not GET /api/v3/queue/{id}: the per-id
    endpoint 404s on real Sonarr for ids the list endpoint returns just fine,
    so the list is the reliable source of truth."""
    return find_queue_record(base, key, qid)


# ------------------------------------------------------------ target resolve

class ResolveError(RuntimeError):
    """User-facing resolution failure; the message is printed as-is."""


def _normalize(s) -> str:
    """Release-name text -> comparable form: lowercase, dot/underscore/hyphen/
    slash become spaces, whitespace collapsed."""
    s = str(s).lower()
    for ch in "._-/":
        s = s.replace(ch, " ")
    return " ".join(s.split())


def record_query_haystack(rec: dict) -> str:
    """All title-ish strings a queue record carries, normalized and joined."""
    parts = []
    for field in ("title", "seriesTitle"):
        v = rec.get(field)
        if isinstance(v, str) and v:
            parts.append(v)
    for field in ("series", "movie", "episode"):
        v = rec.get(field)
        if isinstance(v, dict):
            t = v.get("title")
            if isinstance(t, str) and t:
                parts.append(t)
    return _normalize(" ".join(parts))


def fetch_queue_records(base: str, key: str) -> list:
    """Up to 100 queue records (same paging as media_check.py)."""
    _, data = api_request(base, key, "GET", "queue",
                          params={"page": 1, "pageSize": 100})
    recs = data.get("records") if isinstance(data, dict) else data
    return [r for r in recs if isinstance(r, dict)] if isinstance(recs, list) else []


def find_queue_record(base: str, key: str, qid: int, max_pages: int = 20):
    """Find one queue record by id via the paginated list endpoint. The
    per-id GET /api/v3/queue/{id} is not reliably available (real Sonarr
    404s on ids the list returns), so pages through the list instead."""
    for page in range(1, max_pages + 1):
        _, data = api_request(base, key, "GET", "queue",
                              params={"page": page, "pageSize": 100})
        recs = data.get("records") if isinstance(data, dict) else data
        if not isinstance(recs, list):
            recs = []
        for rec in recs:
            if isinstance(rec, dict) and rec.get("id") == qid:
                return rec
        if len(recs) < 100:
            break
    return None


def resolve_target(args):
    """Resolve (service, queue_id) from args.target (numeric id or title text)
    and optional args.service. Requesters should never need to know whether an
    item lives in Sonarr or Radarr — the queues decide. Raises ResolveError
    with a user-facing message on any ambiguity or miss."""
    raw = str(getattr(args, "target", "") or "").strip()
    forced = getattr(args, "service", None)
    services = [forced] if forced else list(SERVICES)

    if raw.isdigit():
        qid = int(raw)
        if forced:
            cfg = service_config(forced)
            if not cfg:
                raise ResolveError(f"[{forced}] not configured "
                                   f"({forced.upper()}_URL / "
                                   f"{forced.upper()}_API_KEY missing)")
            return forced, qid
        found = []
        probe_error = None
        for svc in services:
            cfg = service_config(svc)
            if not cfg:
                continue
            try:
                rec = find_queue_record(cfg[0], cfg[1], qid)
            except ApiError as exc:
                probe_error = exc
                continue
            if rec is not None:
                found.append(svc)
        if not found:
            if probe_error:
                raise ResolveError(f"queue item {qid}: lookup failed — {probe_error}")
            raise ResolveError(f"queue item {qid}: not found in the "
                               f"{' or '.join(services)} queue (already removed?)")
        if len(found) > 1:
            raise ResolveError(f"queue item {qid}: found in both services — "
                               f"re-run with --service {' or '.join(found)}")
        return found[0], qid

    tokens = _normalize(raw).split()
    if not tokens:
        raise ResolveError("empty title query")
    configured = [svc for svc in services if service_config(svc)]
    if not configured:
        if forced:
            raise ResolveError(f"[{forced}] not configured "
                               f"({forced.upper()}_URL / "
                               f"{forced.upper()}_API_KEY missing)")
        raise ResolveError("no media service configured (SONARR_URL / "
                           "SONARR_API_KEY / RADARR_URL / RADARR_API_KEY)")
    matches = []
    for svc in configured:
        base, key = service_config(svc)
        try:
            recs = fetch_queue_records(base, key)
        except ApiError:
            continue
        for rec in recs:
            hay = record_query_haystack(rec)
            if hay and all(tok in hay for tok in tokens):
                matches.append((svc, rec))
    if not matches:
        raise ResolveError(f"no queue item matching '{raw}' — rephrase the "
                           f"title, or pass the numeric queue id "
                           f"(media_check.py queue --json)")
    if len(matches) > 1:
        detail = "; ".join(f"{svc} #{rec.get('id')} {describe_record(rec)}"
                           for svc, rec in matches)
        raise ResolveError(f"ambiguous — {len(matches)} queue items match "
                           f"'{raw}': {detail} — re-run with --service and "
                           f"the queue id")
    svc, rec = matches[0]
    try:
        return svc, int(rec["id"])
    except (KeyError, TypeError, ValueError):
        raise ResolveError(f"resolved item has no usable id: {describe_record(rec)}")


def cmd_retry(args) -> int:
    code = preflight(args)
    if code:
        return code
    if not args.yes:
        print("refused: retry cancels the current download and starts a replacement "
              "search — re-run with --yes after confirming with the requester",
              file=sys.stderr)
        return 2
    try:
        args.service, args.queue_id = resolve_target(args)
    except ResolveError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    cfg = service_config(args.service)
    if not cfg:
        print(f"[{args.service}] not configured ({args.service.upper()}_URL / "
              f"{args.service.upper()}_API_KEY missing)", file=sys.stderr)
        return 2
    base, key = cfg
    try:
        rec = queue_record(base, key, args.queue_id)
    except ApiError as exc:
        print(f"[{args.service}] queue item {args.queue_id}: {exc}", file=sys.stderr)
        return 1
    if rec is None:
        print(f"[{args.service}] queue item {args.queue_id} not found "
              f"(already removed?)", file=sys.stderr)
        return 1
    desc = describe_record(rec)
    pkey = pending_key(args.command, args.service, args.queue_id)
    gated, gdetail = downgrade_check(args.service, base, key, rec)
    if gated and not args.owner_approved:
        append_pending({"key": pkey, "status": "pending", "actor": args.actor,
                        "command": args.command, "service": args.service,
                        "queue_id": args.queue_id, "target": desc, "detail": gdetail})
        audit({"actor": args.actor, "command": args.command, "service": args.service,
               "target": f"queue#{args.queue_id} ({desc})",
               "result": "downgrade-gated", "detail": gdetail})
        print(f"DOWNGRADE-GATE: {desc} — {gdetail}; held pending owner approval "
              f"(pending-request: {pkey})", file=sys.stderr)
        print(f"pending-request: {pkey}")
        return 3
    params = {"removeFromClient": "true", "blocklist": "true", "skipRedownload": "false"}
    if args.dry_run:
        print(f"[dry-run] {args.service}: would DELETE /api/v3/queue/{args.queue_id}"
              f"?removeFromClient=true&blocklist=true&skipRedownload=false — target: {desc}")
        return 0
    try:
        api_request(base, key, "DELETE", f"queue/{args.queue_id}", params=params)
    except ApiError as exc:
        print(f"[{args.service}] retry failed on {desc}: {exc}", file=sys.stderr)
        audit({"actor": args.actor, "command": "retry", "service": args.service,
               "target": f"queue#{args.queue_id} ({desc})", "result": "error",
               "detail": str(exc)})
        return 1
    print(f"[{args.service}] ✅ retry queued for {desc} — removed from queue, release "
          f"blocklisted, replacement search started")
    if gated:
        append_pending({"key": pkey, "status": "executed", "actor": args.actor,
                        "detail": "owner-approved"})
    audit({"actor": args.actor, "command": args.command, "service": args.service,
           "target": f"queue#{args.queue_id} ({desc})", "result": "ok",
           "detail": "removed + blocklisted + skipRedownload=false"
                     + ("; owner-approved downgrade" if gated else "")})
    return 0


def cmd_remove(args) -> int:
    code = preflight(args)
    if code:
        return code
    if not args.yes:
        print("refused: remove deletes a queue entry — re-run with --yes after "
              "confirming with the requester", file=sys.stderr)
        return 2
    try:
        args.service, args.queue_id = resolve_target(args)
    except ResolveError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    cfg = service_config(args.service)
    if not cfg:
        print(f"[{args.service}] not configured ({args.service.upper()}_URL / "
              f"{args.service.upper()}_API_KEY missing)", file=sys.stderr)
        return 2
    base, key = cfg
    try:
        rec = queue_record(base, key, args.queue_id)
    except ApiError as exc:
        print(f"[{args.service}] queue item {args.queue_id}: {exc}", file=sys.stderr)
        return 1
    if rec is None:
        print(f"[{args.service}] queue item {args.queue_id} not found "
              f"(already removed?)", file=sys.stderr)
        return 1
    desc = describe_record(rec)
    pkey = pending_key(args.command, args.service, args.queue_id)
    gated, gdetail = downgrade_check(args.service, base, key, rec)
    params = {
        "removeFromClient": "false" if args.keep_download else "true",
        "blocklist": "true" if args.blocklist else "false",
        "skipRedownload": "false",
    }
    query = f"?removeFromClient={params['removeFromClient']}&blocklist={params['blocklist']}&skipRedownload=false"
    if args.dry_run:
        # read-only preview: nothing changes, so no owner gate is needed here
        print(f"[dry-run] {args.service}: would DELETE /api/v3/queue/{args.queue_id}{query} — target: {desc}")
        return 0
    # Removal is ALWAYS owner-gated: users may unstick items via retry, but
    # only the owner may delete. The quality comparison is kept as extra
    # detail for the owner's approval ping.
    if not args.owner_approved:
        detail = gdetail if gated else "removal requires owner approval"
        append_pending({"key": pkey, "status": "pending", "actor": args.actor,
                        "command": args.command, "service": args.service,
                        "queue_id": args.queue_id, "target": desc, "detail": detail,
                        "keep_download": bool(args.keep_download),
                        "blocklist": bool(args.blocklist)})
        audit({"actor": args.actor, "command": args.command, "service": args.service,
               "target": f"queue#{args.queue_id} ({desc})",
               "result": "owner-gated", "detail": detail})
        print(f"OWNER-GATE: {desc} — {detail}; held pending owner approval "
              f"(pending-request: {pkey})", file=sys.stderr)
        print(f"pending-request: {pkey}")
        return 3
    try:
        api_request(base, key, "DELETE", f"queue/{args.queue_id}", params=params)
    except ApiError as exc:
        print(f"[{args.service}] remove failed on {desc}: {exc}", file=sys.stderr)
        audit({"actor": args.actor, "command": "remove", "service": args.service,
               "target": f"queue#{args.queue_id} ({desc})", "result": "error",
               "detail": str(exc)})
        return 1
    kept = "download kept" if args.keep_download else "download removed too"
    print(f"[{args.service}] ✅ removed {desc} from the queue ({kept}"
          f"{'; release blocklisted' if args.blocklist else ''})")
    append_pending({"key": pkey, "status": "executed", "actor": args.actor,
                    "detail": "owner-approved"})
    audit({"actor": args.actor, "command": args.command, "service": args.service,
           "target": f"queue#{args.queue_id} ({desc})", "result": "ok",
           "detail": f"removeFromClient={params['removeFromClient']}, "
                     f"blocklist={params['blocklist']}; owner-approved"})
    return 0


# ---------------------------------------------------------------- import

SCAN_TIMEOUT = 20        # seconds to look into one download when asked
SCAN_BUDGET = 60         # and for all of them together
APPROVED_TIMEOUT = 90    # the same once approved: nobody is waiting in chat
APPROVED_BUDGET = 1800
IMPORT_WAIT = 900        # seconds one import may take (it can copy a big file)
IMPORT_POLL = 2


def stuck_downloads(query="", service=None, download_ids=None):
    """{(service, media id): (title, [records])} for finished downloads that do
    not import by themselves, by title or by exact download ids."""
    found, problems = {}, []
    for name in ([service] if service else SERVICES):
        if not service_config(name):
            continue
        extra = ({"includeSeries": "true", "includeEpisode": "true"}
                 if name == "sonarr" else {"includeMovie": "true"})
        try:
            records = md.all_records(name, extra)
        except md.ApiError as exc:
            problems.append(str(exc))
            continue
        for rec in records:
            media_id = rec.get("seriesId" if name == "sonarr" else "movieId")
            if not md.is_blocked(rec) or not media_id or not rec.get("downloadId"):
                continue
            if download_ids is not None and rec["downloadId"] not in download_ids:
                continue
            media = rec.get("series") or rec.get("movie") or {}
            title = str(media.get("title") or "?")
            if media.get("year") and name == "radarr":
                title += f" ({media['year']})"
            found.setdefault((name, media_id), (title, []))[1].append(rec)
    if problems and not found:
        raise ResolveError(f"the download queue could not be read: {problems[0]}")
    if download_ids is not None:
        return found

    want = _title_key(query)
    if not want:
        raise ResolveError("empty title query")
    exact = {key: item for key, item in found.items() if want in (
        _title_key(item[0]), _title_key(re.sub(r" \(\d{4}\)$", "", item[0])))}
    if exact:
        return exact
    partial = {}
    for key, (title, records) in found.items():
        hits = [r for r in records if set(want.split()) <= set(
            _title_key(f"{title} {r.get('title')} {md.name_of([r])}").split())]
        if hits:
            partial[key] = (title, hits)
    return partial


def episode_code(episode):
    return f"S{episode.get('seasonNumber') or 0:02d}E{episode.get('episodeNumber') or 0:02d}"


NAME_END = re.compile(r"\d{3,4}[pi]|web|web-?(dl|rip)|hdtv|sdtv|pdtv|blu-?ray|b[dr]rip|dvd(rip)?|remux|"
                      r"ntsc|amzn|nf|dscp|hulu|max|hmax|dsnp|atvp|pcok|pmtp|repack\d?|proper|internal|"
                      r"uncut|extended|convert|multi|[hx]\.?26[45]|hevc|avc|xvid", re.I)
SMALL_WORDS = {"the", "a", "an", "of", "in", "and", "for", "to", "s"}


def name_words(text):
    """The telling words of an episode name; "Queen's", "Queens" and "Queen" agree."""
    words = _title_key(re.sub(r"['’`]", "", str(text or ""))).split()
    kept = [w for w in words if w not in SMALL_WORDS] or words
    return {w[:-1] if len(w) > 3 and w.endswith("s") else w for w in kept}


def release_episode_name(release):
    """"Lost City of the Gospels" from "Show.S11E03.Lost.City.of.the.Gospels.720p.WEB"."""
    parts = re.split(r"S\d{1,4}(?:[ ._-]?E\d{1,4})+", str(release or ""), maxsplit=1, flags=re.I)
    if len(parts) < 2:
        return ""
    words = []
    for word in re.split(r"[ ._\[\]()]+", parts[1].strip(" ._-")):
        if NAME_END.fullmatch(word) or re.match(r"\d{3,4}[pi]\b", word, re.I):
            break
        words.append(word)
    return " ".join(words).strip(" -")


def episodes_named(release, episodes):
    """(the name in a release, the one episode it belongs to or None). Season
    numbers differ between sites; the episode's own name does not."""
    name = release_episode_name(release)
    words = name_words(name)
    if not words:
        return "", None
    scored = []
    for episode in episodes:
        title = name_words(episode.get("title"))
        if title and str(episode.get("title")).upper() != "TBA":
            scored.append((len(words & title) / len(words | title), episode))
    best = max((score for score, _e in scored), default=0)
    hits = [e for score, e in scored if score == best]
    return name, hits[0] if best >= 0.8 and len(hits) == 1 else None


def scan_download(service, media_id, records, timeout, episodes_known=(), force=None):
    """(files that may be imported, notes for the owner, refusals) of one
    download. Nothing is imported unless it belongs to what was asked for.
    force: the episode the owner approved this download for, whatever number
    it carries."""
    base, key = service_config(service)
    show = service == "sonarr"
    expected = {r["episodeId"] for r in records if r.get("episodeId")}
    real = wanted = None
    if show and force:
        real = wanted = force
    elif show and expected and episodes_known:
        name, named = episodes_named(records[0].get("title"), episodes_known)
        wanted = next((e for e in episodes_known if e.get("id") in expected), None)
        if name and not named:
            return [], [], ["its episode name matches no episode of the show for certain"]
        if named and named.get("id") not in expected:
            if named.get("hasFile"):
                return [], [], ["it is really an episode that is already in the library"]
            if len(expected) > 1:
                return [], [], ["it holds several episodes and their numbers do not match"]
            real = named  # import it as what it is, not as what was asked for
    # No movieId/seriesId here: with one, older versions ignore the download
    # and list the files that are already in the library.
    items = api_get(base, key, "manualimport", {
        "downloadId": records[0]["downloadId"], "filterExistingFiles": "false"},
        timeout=timeout) or []
    library = str((records[0].get("series" if show else "movie") or {}).get("path") or "").rstrip("/\\")
    files, notes, refused = [], [], []
    for item in items:
        why = [md.explain(r.get("reason")) for r in item.get("rejections") or []]
        never = [text for text, fixable in why if not fixable]
        owner = item.get("series" if show else "movie") or {}
        episodes = [e["id"] for e in item.get("episodes") or [] if e.get("id")]
        if library and str(item.get("path") or "").startswith((library + "/", library + "\\")):
            refused.append("the file is already in the library")
            continue
        if never:
            refused += never
            continue
        if owner.get("id") not in (None, media_id):
            refused.append("the file belongs to a different title")
            continue
        if show:
            if real:
                other = episodes_named(os.path.basename(str(item.get("path"))), episodes_known)[1]
                if len(items) != 1 or (other and other.get("id") != real["id"]):
                    refused.append("it is not clear which episode it is")
                    continue
                episodes, expected = [real["id"]], {real["id"]}
            if not episodes and len(items) == 1 and len(expected) == 1:
                episodes = sorted(expected)
            if not episodes:
                refused.append("it is not clear which episode it is")
                continue
            if expected and not set(episodes) <= expected:
                refused.append("the file is a different episode than the one asked for")
                continue
        body = {name: item.get(name) for name in (
            "path", "folderName", "quality", "languages", "releaseGroup", "indexerFlags")}
        body["downloadId"] = records[0]["downloadId"]
        if show:
            body.update(seriesId=media_id, episodeIds=episodes)
            if item.get("releaseType"):
                body["releaseType"] = item["releaseType"]
        else:
            body["movieId"] = media_id
        files.append({"target": tuple(sorted(episodes)) if show else media_id, "body": body,
                      "rank": (item.get("qualityWeight") or 0, item.get("size") or 0),
                      "quality": record_quality(item) or "unknown quality",
                      "renumbered": f"{episode_code(real)} {real.get('title')} (was meant for "
                                    f"{episode_code(wanted or {})})" if real else "",
                      "size": item.get("size") or 0})
        notes += [text for text, _fixable in why]
    if not items:
        refused.append("no video files were found in the download")
    return files, notes, refused


def plan_import(service, media_id, records, timeout, budget):
    """What an import would do: the best file for each movie or episode."""
    groups = {}
    for rec in records:
        groups.setdefault(rec["downloadId"], []).append(rec)
    plan = {"files": [], "notes": [], "refused": [], "unchecked": 0, "duplicates": 0,
            "downloads": len(groups)}
    episodes = (api_get(*service_config(service), "episode", {"seriesId": media_id}, timeout=timeout)
                or []) if service == "sonarr" else []
    pool = concurrent.futures.ThreadPoolExecutor(4)
    jobs = [pool.submit(scan_download, service, media_id, group, timeout, episodes)
            for group in groups.values()]
    done, waiting = concurrent.futures.wait(jobs, timeout=budget)
    pool.shutdown(wait=False, cancel_futures=True)
    plan["unchecked"] = len(waiting)
    best = {}
    for job in jobs:
        if job not in done:
            continue
        try:
            files, notes, refused = job.result()
        except ApiError as exc:
            plan["refused"].append(f"it could not be checked ({exc})")
            continue
        plan["notes"] += notes
        plan["refused"] += refused if not files else []
        for item in files:
            other = best.get(item["target"])
            plan["duplicates"] += other is not None
            if other is None or item["rank"] > other["rank"]:
                best[item["target"]] = item
    plan["files"] = list(best.values())
    return plan


def tally(texts):
    """"58x reason; 2x other reason", most frequent first."""
    counts = {}
    for text in texts:
        counts[text] = counts.get(text, 0) + 1
    ordered = sorted(counts.items(), key=lambda pair: -pair[1])
    return "; ".join(f"{n}x {text}" if n > 1 else text for text, n in ordered[:5])


def cmd_import(args) -> int:
    """File a request to import stuck downloads. Never imports by itself."""
    code = preflight(args)
    if code:
        return code
    query = " ".join(args.title).strip()
    try:
        found = stuck_downloads(query)
    except ResolveError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if not found:
        print(f"nothing called '{query}' is stuck after downloading, so there is "
              "nothing to import", file=sys.stderr)
        return 1
    if len(found) > 1:
        print(f"'{query}' fits several stuck titles: "
              + ", ".join(title for title, _r in found.values())
              + " — which one?", file=sys.stderr)
        return 1
    (service, media_id), (title, records) = next(iter(found.items()))
    ids = sorted({r["downloadId"] for r in records})
    pkey = f"import:{service}:" + hashlib.sha256("|".join(ids).encode()).hexdigest()[:12]
    if any(e["key"] == pkey for e in unresolved_pending()):
        print(f"already-pending: {title}\npending-request: {pkey}")
        return 3

    try:
        plan = plan_import(service, media_id, records, SCAN_TIMEOUT, SCAN_BUDGET)
    except ApiError as exc:
        print(f"{title} could not be checked: {exc}", file=sys.stderr)
        return 1
    why = tally(text for r in records for text, _ok in md.reasons(r))
    if not plan["files"] and not plan["unchecked"]:
        print(f"{title} cannot be imported: {tally(plan['refused']) or why}", file=sys.stderr)
        return 1
    releases = list(dict.fromkeys(str(r.get("title") or "?") for r in records))
    detail = [f"Why it is stuck: {why or 'no reason given'}"]
    if plan["files"]:
        size = sum(item["size"] for item in plan["files"]) / 1024 ** 3
        quality = tally(item["quality"] for item in plan["files"])
        detail.append(f"Would import: {len(plan['files'])} file(s), {quality}, {size:.1f} GB")
    moved = sorted(item["renumbered"] for item in plan["files"] if item["renumbered"])
    if moved:
        detail.append(f"{len(moved)} of them go in under the episode their name belongs to, "
                      "because the number they were downloaded for is wrong:")
        detail += [f"  - {line}" for line in moved[:8]]
        if len(moved) > 8:
            detail.append(f"  (and {len(moved) - 8} more)")
    if plan["notes"]:
        detail.append(f"Checks it would skip: {tally(plan['notes'])}")
    if any("already has" in note for note in plan["notes"]):
        detail.append("Careful: this replaces files that are already in the library.")
    if plan["refused"]:
        detail.append(f"Left alone: {len(plan['refused'])} download(s): {tally(plan['refused'])}")
    if plan["duplicates"]:
        detail.append(f"Left alone: {plan['duplicates']} duplicate(s), the best copy is used")
    if plan["unchecked"]:
        detail.append(f"Not checked yet: {plan['unchecked']} download(s), they are checked "
                      "before importing")
    detail.append("Release: " + truncate(releases[0], 120)
                  + (f" (and {len(releases) - 1} more)" if len(releases) > 1 else ""))
    append_pending({"key": pkey, "status": "pending", "actor": args.actor,
                    "command": "import", "service": service, "media_id": media_id,
                    "download_ids": ids, "target": title, "detail": "\n".join(detail)})
    audit({"actor": args.actor, "command": "import", "service": service, "target": title,
           "result": "owner-gated", "detail": f"{len(ids)} download(s)"})
    print(f"OWNER-GATE: import of {title}: {len(ids)} download(s), stuck because: "
          f"{why or 'no reason given'}")
    print(f"pending-request: {pkey}")
    return 3


def imported_events(service, download_id):
    base, key = service_config(service)
    data = api_get(base, key, "history", {"page": 1, "pageSize": 200,
                                          "downloadId": download_id}) or {}
    return {e.get("id") for e in data.get("records") or []
            if e.get("eventType") == "downloadFolderImported"}


def import_files(service, download_id, files):
    """Import one download and wait for it. "" on success, else what went wrong.
    The command reports success even when nothing went in; the history does not."""
    base, key = service_config(service)
    before = imported_events(service, download_id)
    _, started = api_request(base, key, "POST", "command", body={
        "name": "ManualImport", "importMode": "auto", "files": files})
    number = (started or {}).get("id")
    deadline = time.monotonic() + IMPORT_WAIT
    while True:
        status = str((api_get(base, key, f"command/{number}") or {}).get("status") or "").lower()
        if status in ("completed", "failed", "aborted", "cancelled", "orphaned"):
            break
        if time.monotonic() > deadline:
            return "still running, check again later"
        time.sleep(IMPORT_POLL)
    if imported_events(service, download_id) - before:
        return ""
    return "the media server did not import it"


def run_import(entry) -> int:
    """The approved import. Everything is looked up and checked again."""
    service, title = entry["service"], entry.get("target")
    try:
        found = stuck_downloads(service=service, download_ids=set(entry["download_ids"]))
    except ResolveError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    _title, records = found.get((service, entry["media_id"]), (title, []))
    left = {r["downloadId"] for r in records}
    gone = len(entry["download_ids"]) - len(left)
    if not left:
        print(f"{title}: nothing is stuck any more, so nothing was imported")
        return 0
    try:
        plan = plan_import(service, entry["media_id"], records, APPROVED_TIMEOUT, APPROVED_BUDGET)
    except ApiError as exc:
        print(f"{title} could not be checked: {exc}", file=sys.stderr)
        return 1
    jobs = {}
    for item in plan["files"]:
        jobs.setdefault(item["body"]["downloadId"], []).append(item["body"])
    worked, problems = 0, list(plan["refused"])
    for download_id, files in jobs.items():
        try:
            problem = import_files(service, download_id, files)
        except ApiError as exc:
            problem = str(exc)
        audit({"actor": entry.get("actor"), "command": "import", "service": service,
               "target": f"{title} ({download_id})", "result": "error" if problem else "ok",
               "detail": problem or f"{len(files)} file(s); owner-approved"})
        if problem:
            problems.append(problem)
        else:
            worked += len(files)
    if worked:
        emby_refresh(service)
    total = len(plan["files"])
    print(f"{'✅' if worked and worked == total else '⚠️'} {title}: imported {worked} of {total} file(s)")
    if problems:
        print(f"Not imported: {len(problems)} download(s): {tally(problems)}")
    if plan["duplicates"]:
        print(f"Left in the queue: {plan['duplicates']} duplicate(s)")
    if plan["unchecked"]:
        print(f"Not checked in time: {plan['unchecked']} download(s), ask again for those")
    if gone:
        print(f"No longer stuck: {gone} download(s)")
    return 0 if worked else 1


def claim_pending(key: str, status: str):
    """Take a pending request so that no second tap can run it too."""
    with open(pending_path() + ".lock", "w", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        entry = next((e for e in unresolved_pending() if e.get("key") == key), None)
        if entry:
            append_pending({"key": key, "status": status})
    return entry


# ---------------------------------------------------------------- search / rescan

def resolve_matches(service: str, base: str, key: str, title: str):
    if service == "sonarr":
        rows = api_get(base, key, "series", {"term": title}) or []
        return [{"id": s.get("id"), "title": s.get("title"), "year": s.get("year")}
                for s in rows[:5] if isinstance(s, dict)]
    rows = api_get(base, key, "movie", {"term": title}) or []
    return [{"id": m.get("id"), "title": m.get("title"), "year": m.get("year")}
            for m in rows[:5] if isinstance(m, dict)]


def format_match(m: dict) -> str:
    year = f" ({m['year']})" if m.get("year") else ""
    return f"[{m['id']}] {truncate(m['title'] or '?')}{year}"


def run_title_command(args, action: str) -> int:
    """Shared implementation for `search` and `rescan`."""
    code = preflight(args)
    if code:
        return code
    title = " ".join(args.title)
    services = [s for s in SERVICES if args.service in ("both", s)]
    exit_code = 0
    executed = 0
    for service in services:
        cfg = service_config(service)
        if not cfg:
            print(f"[{service}] not configured ({service.upper()}_URL / "
                  f"{service.upper()}_API_KEY missing)", file=sys.stderr)
            exit_code = max(exit_code, 2)
            continue
        base, key = cfg
        try:
            matches = resolve_matches(service, base, key, title)
        except ApiError as exc:
            print(f"[{service}] error: {exc}", file=sys.stderr)
            exit_code = 1
            continue
        if not matches:
            print(f"[{service}] no match for “{title}”")
            continue
        if len(matches) > 1:
            print(f"[{service}] {len(matches)} matches for “{title}” — be more specific:")
            for m in matches:
                print(f"    {format_match(m)}")
            exit_code = 1
            continue
        m = matches[0]
        if action == "search":
            if service == "sonarr":
                body = {"name": "SeriesSearch", "seriesId": m["id"]}
            else:
                body = {"name": "MoviesSearch", "movieIds": [m["id"]]}
            verb = "search"
        else:
            if service == "sonarr":
                body = {"name": "RescanSeries", "seriesId": m["id"]}
            else:
                body = {"name": "RescanMovie", "movieId": m["id"]}
            verb = "rescan"
        target = f"{title} → {format_match(m)}"
        if args.dry_run:
            print(f"[dry-run] {service}: would POST /api/v3/command {json.dumps(body)} "
                  f"— target: {target}")
            continue
        try:
            _, data = api_request(base, key, "POST", "command", body=body)
        except ApiError as exc:
            print(f"[{service}] {verb} failed for {target}: {exc}", file=sys.stderr)
            audit({"actor": args.actor, "command": action, "service": service,
                   "target": target, "params": body, "result": "error",
                   "detail": str(exc)})
            exit_code = 1
            continue
        cid = data.get("id") if isinstance(data, dict) else None
        state = data.get("state") if isinstance(data, dict) else None
        extra = f" (command {cid}, {state})" if cid is not None else ""
        print(f"[{service}] ✅ {verb} started for {format_match(m)}{extra}")
        audit({"actor": args.actor, "command": action, "service": service,
               "target": target, "params": body, "result": "ok"})
        executed += 1
    if executed == 0 and exit_code == 0:
        exit_code = 1
    return exit_code


def cmd_search(args) -> int:
    return run_title_command(args, "search")


def cmd_rescan(args) -> int:
    return run_title_command(args, "rescan")


def cmd_pending(args) -> int:
    """List unresolved approval requests; --deny KEY marks one denied;
    --approve KEY executes a held remove/downgrade and marks it executed.

    Deliberately NOT behind the repairs kill switch: this is approval
    bookkeeping, not a mutation of the media servers.
    """
    if args.deny:
        keys = [e.get("key") for e in unresolved_pending()]
        if args.deny in keys:
            append_pending({"key": args.deny, "status": "denied"})
            print(f"denied: {args.deny}")
            return 0
        print(f"no pending request with key {args.deny}", file=sys.stderr)
        return 1
    if getattr(args, "approve", None):
        entry = None
        for e in unresolved_pending():
            if e.get("key") == args.approve:
                entry = e
                break
        if not entry:
            print(f"no pending request with key {args.approve}", file=sys.stderr)
            return 1
        command = entry.get("command")
        if command == "import":
            if not repairs_enabled():
                print("repairs are disabled", file=sys.stderr)
                return 2
            entry = claim_pending(args.approve, "approved")
            if not entry:
                print("this request was already handled", file=sys.stderr)
                return 1
            return run_import(entry)
        if command == "replace":
            if not repairs_enabled():
                print("repairs are disabled", file=sys.stderr)
                return 2
            entry = claim_pending(args.approve, "approved")
            if not entry:
                print("this request was already handled", file=sys.stderr)
                return 1
            import media_replace  # it imports this module
            return media_replace.run_replace(entry)
        if command not in ("remove", "retry"):
            print(f"cannot approve a pending {command!r}", file=sys.stderr)
            return 1
        # Re-run the held action with owner approval. pending_key is
        # deterministic, so the executed record resolves this same entry.
        ns = argparse.Namespace(target=str(entry.get("queue_id")),
                                service=entry.get("service"),
                                actor=entry.get("actor"), yes=True, dry_run=False,
                                owner_approved=True, command=command,
                                keep_download=bool(entry.get("keep_download", False)),
                                blocklist=bool(entry.get("blocklist", False)))
        print(f"approving {args.approve}: executing {command} on "
              f"{entry.get('service')} queue#{entry.get('queue_id')}")
        return cmd_remove(ns) if command == "remove" else cmd_retry(ns)
    entries = unresolved_pending()
    if not entries:
        print("no pending approval requests")
        return 0
    for e in entries:
        detail = str(e.get("detail") or "").splitlines()
        print(f"[pending] {e.get('key')} — {e.get('target')} — {detail[0] if detail else ''} "
              f"(asked by {e.get('actor') or 'unknown'}, {e.get('ts')})")
    return 0


# ---------------------------------------------------------------- emby rescan


def _title_key(text) -> str:
    """Join key for title matching. Mirrors media_watchable._join_key — keep
    the two in sync: drift detection and rescan verification must agree on
    what counts as the same title."""
    cleaned = "".join(ch if ch.isalnum() else " " for ch in str(text or "").casefold())
    return " ".join(cleaned.split())


def emby_post(base: str, key: str, path: str, params=None, body=None):
    """POST to the Emby API. Emby write actions live here so media_emby.py
    stays GET-only. Returns (status_code, parsed_json_or_None)."""
    url = f"{base}{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    data = json.dumps(body if body is not None else {}).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"X-Emby-Token": key,
                                          "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as resp:
            raw = resp.read().decode("utf-8", "replace")
            try:
                return resp.getcode(), (json.loads(raw) if raw.strip() else None)
            except json.JSONDecodeError:
                return resp.getcode(), None
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise me.ApiError(f"authentication failed (HTTP {exc.code}) — check the EMBY_API_KEY") from exc
        raise me.ApiError(f"HTTP {exc.code} on POST {path}") from exc
    except OSError as exc:  # also a connection that opens and then stays silent
        raise me.ApiError(f"cannot reach the Emby server ({getattr(exc, 'reason', exc)})") from exc


def emby_refresh(service: str) -> bool:
    """Have Emby rescan its movie or TV libraries, after files came or went.
    The library, not the title: only a scan of the folder drops an entry whose
    file is gone. Best effort: True when a rescan was started."""
    cfg = me.emby_config()
    if not cfg:
        return False
    kind = "movies" if service == "radarr" else "tvshows"
    started, problem = 0, ""
    try:
        for _name, ctype, section_id in me.get_sections(*cfg):
            if ctype == kind:
                emby_post(*cfg, f"/emby/Items/{section_id}/Refresh", params=REFRESH_PARAMS)
                started += 1
    except (me.ApiError, OSError) as exc:
        problem = str(exc)
        print(f"[emby] rescan: {exc}", file=sys.stderr)
    audit({"command": "emby-refresh", "service": "emby", "target": kind,
           "result": "error" if problem or not started else "ok",
           "detail": problem or f"{started} section(s)"})
    return started > 0 and not problem


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    """Int env var with fallback + clamp (bad values fall back to default)."""
    try:
        value = int(str(os.environ.get(name, "")).strip() or default)
    except ValueError:
        return default
    return max(lo, min(hi, value))


def _emby_title_present(base: str, key: str, sections, title: str,
                        key_title: str) -> bool:
    """True when any Emby section currently lists an item whose name matches
    the title (same join-key semantics as media_watchable's drift check)."""
    for _name, _ctype, section_id in sections:
        for item in me.search_section(base, key, section_id, title):
            if _title_key(item.get("Name")) == key_title:
                return True
    return False


def cmd_emby_rescan(args) -> int:
    code = preflight(args)
    if code:
        return code
    title = " ".join(args.title).strip()
    if not title:
        print("empty title query", file=sys.stderr)
        return 1
    cfg = me.emby_config()
    if not cfg:
        print("Emby is not configured (EMBY_URL / EMBY_API_KEY missing)",
              file=sys.stderr)
        return 2
    base, key = cfg
    if args.wait is not None:
        wait = max(1, min(900, args.wait))
    else:
        wait = _env_int("MEDIA_BOT_RESCAN_WAIT", RESCAN_WAIT_DEFAULT, 10, 600)
    poll = _env_int("MEDIA_BOT_RESCAN_POLL", RESCAN_POLL_DEFAULT, 1, 60)
    key_title = _title_key(title)
    try:
        sections = me.get_sections(base, key)
    except me.ApiError as exc:
        print(f"Emby error: {exc}", file=sys.stderr)
        return 1
    if not sections:
        print("no Emby library sections found (tvshows/movies)", file=sys.stderr)
        return 1

    # Already on Emby? (join-key match, same semantics as the drift check)
    found = {}  # item id -> section name; a title can sit in >1 section
    try:
        for section_name, _ctype, section_id in sections:
            for item in me.search_section(base, key, section_id, title):
                if _title_key(item.get("Name")) == key_title and item.get("Id"):
                    found[item["Id"]] = section_name
    except me.ApiError as exc:
        print(f"Emby error: {exc}", file=sys.stderr)
        return 1

    if found:
        names = ", ".join(sorted(set(found.values())))
        if args.dry_run:
            print(f"[dry-run] emby: '{title}' is already on Emby ({names}) — "
                  f"would POST Refresh for {len(found)} item(s)")
            return 0
        for item_id in sorted(found):
            try:
                emby_post(base, key, f"/emby/Items/{item_id}/Refresh",
                          params=REFRESH_PARAMS)
            except me.ApiError as exc:
                print(f"emby rescan failed for '{title}': {exc}", file=sys.stderr)
                audit({"actor": args.actor, "command": "emby-rescan",
                       "service": "emby", "target": title, "result": "error",
                       "detail": f"item refresh failed: {exc}"})
                return 1
        print(f"✅ '{title}' is already on Emby ({names}) — refreshed it so "
              f"Emby re-checks the files behind it")
        audit({"actor": args.actor, "command": "emby-rescan", "service": "emby",
               "target": title, "result": "ok",
               "detail": f"already on Emby; refreshed {len(found)} item(s) "
                         f"in {names}"})
        return 0

    # Missing from Emby: rescan the library sections, then wait and verify.
    if args.dry_run:
        names = ", ".join(name for name, _t, _id in sections)
        print(f"[dry-run] emby: '{title}' is not on Emby — would POST Refresh "
              f"(Recursive) for sections: {names}, then wait up to {wait}s")
        return 0
    refreshed, errors = [], []
    for section_name, _ctype, section_id in sections:
        try:
            emby_post(base, key, f"/emby/Items/{section_id}/Refresh",
                      params=REFRESH_PARAMS)
            refreshed.append(section_name)
        except me.ApiError as exc:
            errors.append(f"{section_name}: {exc}")
    detail = f"sections refreshed: {', '.join(refreshed) if refreshed else '-'}"
    if errors:
        detail += f"; errors: {'; '.join(errors)}"
    audit({"actor": args.actor, "command": "emby-rescan", "service": "emby",
           "target": title,
           "result": "rescan-triggered" if refreshed else "error",
           "detail": detail})
    if not refreshed:
        print(f"emby rescan failed: {'; '.join(errors)}", file=sys.stderr)
        return 1

    print(f"Emby rescan started ({', '.join(refreshed)}) — checking every "
          f"{poll}s for up to {wait}s whether '{title}' showed up…",
          file=sys.stderr)
    start = time.monotonic()
    deadline = start + wait
    while True:
        try:
            appeared = _emby_title_present(base, key, sections, title, key_title)
        except me.ApiError:
            appeared = False  # a transient poll error must not end the wait
        if appeared:
            elapsed = int(time.monotonic() - start)
            print(f"✅ '{title}' appeared on Emby after the rescan ({elapsed}s)")
            audit({"actor": args.actor, "command": "emby-rescan",
                   "service": "emby", "target": title, "result": "ok",
                   "detail": f"appeared on Emby after {elapsed}s"})
            return 0
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(poll, remaining))
    elapsed = int(time.monotonic() - start)
    print(f"Emby rescan ran but '{title}' is still not on Emby after "
          f"{elapsed}s — it may need a manual look", file=sys.stderr)
    audit({"actor": args.actor, "command": "emby-rescan", "service": "emby",
           "target": title, "result": "miss",
           "detail": f"still not on Emby after {elapsed}s (wait {wait}s)"})
    return RESCAN_MISS


# ---------------------------------------------------------------- main

def main(argv=None) -> int:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", default=argparse.SUPPRESS,
                        help="path to a KEY=*** file with URLs/API keys")

    parser = argparse.ArgumentParser(prog="media-repair", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter,
                                     parents=[common])
    sub = parser.add_subparsers(dest="command", required=True)

    p_retry = sub.add_parser("retry", help="remove a stuck/failed queue item and "
                                           "re-queue a replacement search", parents=[common])
    p_retry.add_argument("target", metavar="queue-id-or-title",
                         help="numeric queue id, or plain title text — the "
                              "service and queue id are resolved automatically")
    p_retry.add_argument("--service", choices=SERVICES, default=None,
                         help="only to disambiguate (auto-detected otherwise)")
    p_retry.add_argument("--yes", action="store_true",
                         help="required: confirms the requester approved the cancellation")
    p_retry.add_argument("--dry-run", action="store_true")
    p_retry.add_argument("--actor", default=None,
                         help="Discord user ID of the requester (for the audit log / allowlist)")
    p_retry.add_argument("--owner-approved", action="store_true",
                         help="owner approval for a downgrade-gated action")

    p_remove = sub.add_parser("remove", help="remove a queue item", parents=[common])
    p_remove.add_argument("target", metavar="queue-id-or-title",
                          help="numeric queue id, or plain title text — the "
                               "service and queue id are resolved automatically")
    p_remove.add_argument("--service", choices=SERVICES, default=None,
                          help="only to disambiguate (auto-detected otherwise)")
    p_remove.add_argument("--keep-download", action="store_true",
                          help="keep the download in the client (default: remove it too)")
    p_remove.add_argument("--blocklist", action="store_true",
                          help="also blocklist the release (default: don't)")
    p_remove.add_argument("--yes", action="store_true",
                          help="required: confirms the requester approved the removal")
    p_remove.add_argument("--dry-run", action="store_true")
    p_remove.add_argument("--actor", default=None)
    p_remove.add_argument("--owner-approved", action="store_true",
                          help="owner approval for a downgrade-gated action")

    for name, help_text in (("search", "trigger a search for a series/movie by name"),
                            ("rescan", "rescan a series/movie folder")):
        p = sub.add_parser(name, help=help_text, parents=[common])
        p.add_argument("title", nargs="+", help="movie or series name")
        p.add_argument("--service", choices=("both",) + SERVICES, default="both")
        p.add_argument("--dry-run", action="store_true")
        p.add_argument("--actor", default=None)

    p_import = sub.add_parser("import", help="ask to import downloads that are stuck "
                                             "after downloading", parents=[common])
    p_import.add_argument("title", nargs="+", help="movie, series or episode")
    p_import.add_argument("--actor", default=None)

    p_emby = sub.add_parser("emby-rescan", help="force a rescan of the Emby "
                                                "library so a downloaded title "
                                                "Emby has not picked up appears",
                            parents=[common])
    p_emby.add_argument("title", nargs="+", help="movie or series name")
    p_emby.add_argument("--wait", type=int, default=None,
                        help="seconds to wait for the title to appear "
                             "(default: MEDIA_BOT_RESCAN_WAIT or 180)")
    p_emby.add_argument("--dry-run", action="store_true")
    p_emby.add_argument("--actor", default=None)

    p_pending = sub.add_parser("pending", help="list unresolved approval requests",
                               parents=[common])
    p_pending.add_argument("--deny", metavar="KEY", default=None,
                           help="resolve a pending request as denied")
    p_pending.add_argument("--approve", metavar="KEY", default=None,
                           help="execute a held remove/downgrade/import (owner approval)")

    args = parser.parse_args(argv)
    config_path = getattr(args, "config", None)
    if config_path:
        try:
            apply_config_file(config_path)
        except OSError as exc:
            print(f"cannot read --config: {exc}", file=sys.stderr)
            return 2
    load_default_env_file()

    handlers = {"retry": cmd_retry, "remove": cmd_remove, "import": cmd_import,
                "search": cmd_search, "rescan": cmd_rescan,
                "emby-rescan": cmd_emby_rescan, "pending": cmd_pending}
    return handlers[args.command](args)


if __name__ == "__main__":
    sys.exit(main())