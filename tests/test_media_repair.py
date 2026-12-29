#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Mock test for media_repair.py — fake Sonarr/Radarr/Emby APIs, guardrails,
default-on repairs, and the owner gates (remove always held; retry held on
downgrade)."""
import json
import os
import tempfile
import subprocess
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SCRATCH = tempfile.mkdtemp()
SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "docker", "skills", "home-media-bot", "scripts", "media_repair.py")
HERMES_DIR = os.path.join(SCRATCH, "repair-test-home")
AUDIT_LOG = os.path.join(HERMES_DIR, "media-repair-audit.jsonl")  # no logs/ subdir -> falls back to base
PENDING_FILE = os.path.join(HERMES_DIR, "media-repair-pending.jsonl")

CALLS = []  # (service, method, path, params_dict, body_or_None)

SONARR_SERIES = [
    {"id": 7, "title": "Severance", "year": 2022},
    {"id": 11, "title": "Foundation", "year": 2021},
    {"id": 12, "title": "Foundation: Legacy", "year": 2023},
    {"id": 5, "title": "Silo", "year": 2023},
]
RADARR_MOVIES = [
    {"id": 3, "title": "Dune", "year": 2021},
]


def qf(name):
    """A file record with nested quality, like Sonarr/Radarr return."""
    return {"quality": {"quality": {"name": name}}}


# Library files: best imported quality per series/movie.
SONARR_FILES = {
    7: [qf("WEBDL-720p"), qf("WEBDL-480p")],    # best: WEBDL-720p (3,5)
    5: [qf("Bluray-1080p")],                    # best: Bluray-1080p (4,3)
    11: [],                                     # Foundation: nothing imported yet
}
RADARR_FILES = {
    3: [qf("WEBDL-1080p")],                     # best: WEBDL-1080p (4,5)
}

SONARR_QUEUE = {
    # Severance item ABOVE library best -> not gated
    12: {"id": 12, "title": "Severance.S02E05.1080p WEB", "series": {"title": "Severance", "id": 7},
         "quality": {"quality": {"name": "WEBDL-1080p"}},
         "trackedDownloadState": "importBlocked"},
    # Severance item BELOW library best -> gated
    13: {"id": 13, "title": "Severance.S02E06.480p WEB", "series": {"title": "Severance", "id": 7},
         "quality": {"quality": {"name": "WEBDL-480p"}},
         "trackedDownloadState": "importBlocked"},
    # Same resolution, better source than library (WEBDL > Bluray) -> not gated
    14: {"id": 14, "title": "Silo.S01E01.1080p WEB", "series": {"title": "Silo", "id": 5},
         "quality": {"quality": {"name": "WEBDL-1080p"}},
         "trackedDownloadState": "importBlocked"},
    # Series with no library files -> cannot compare -> not gated
    15: {"id": 15, "title": "Foundation.S03E05.720p HDTV", "series": {"title": "Foundation", "id": 11},
         "quality": {"quality": {"name": "HDTV-720p"}},
         "trackedDownloadState": "importBlocked"},
}
RADARR_QUEUE = {
    12: {"id": 12, "title": "Dune.2021.2160p WEB", "movie": {"title": "Dune", "id": 3},
         "quality": {"quality": {"name": "WEBDL-2160p"}},
         "trackedDownloadState": "completed"},
    13: {"id": 13, "title": "Dune.2021.720p WEB", "movie": {"title": "Dune", "id": 3},
         "quality": {"quality": {"name": "WEBRip-720p"}},
         "trackedDownloadState": "completed"},
    # a RADARR item whose title also matches a SONARR item -> cross-service ambiguity
    16: {"id": 16, "title": "Foundation.2023.1080p WEB", "movie": {"title": "Foundation", "id": 99},
         "quality": {"quality": {"name": "WEBDL-1080p"}},
         "trackedDownloadState": "completed"},
}


# ---- fake Emby (sections + search + POST Refresh) --------------------------

EMBY_DEFAULT_SECTIONS = [
    {"Name": "TV Shows", "CollectionType": "tvshows", "ItemId": "sec-tv"},
    {"Name": "Movies", "CollectionType": "movies", "ItemId": "sec-mov"},
]
EMBY_DEFAULT_ITEMS = [
    {"Id": "item-sev", "Name": "Severance", "ProductionYear": 2022,
     "Type": "Series", "ParentId": "sec-tv"},
    {"Id": "item-dune", "Name": "Dune", "ProductionYear": 2021,
     "Type": "Movie", "ParentId": "sec-mov"},
]

EMBY_STATE = {
    "sections": list(EMBY_DEFAULT_SECTIONS),
    "items": list(EMBY_DEFAULT_ITEMS),
    "refreshes": [],       # ids that received a POST .../Refresh
    "appear_after": None,  # item that shows up once any refresh has run
}
EMBY_CALLS = []  # (method, path, params, body)


def reset_emby(**overrides):
    EMBY_STATE["sections"] = list(overrides.get("sections", EMBY_DEFAULT_SECTIONS))
    EMBY_STATE["items"] = list(overrides.get("items", EMBY_DEFAULT_ITEMS))
    EMBY_STATE["refreshes"] = []
    EMBY_STATE["appear_after"] = overrides.get("appear_after")
    EMBY_CALLS.clear()


def make_emby_handler():
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, obj=None):
            body = json.dumps(obj).encode() if obj is not None else b""
            self.send_response(code)
            if obj is not None:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _route(self, method):
            if self.headers.get("X-Emby-Token") != "embykey":
                return self._send(401)
            u = urllib.parse.urlparse(self.path)
            params = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
            parts = [p for p in u.path.split("/") if p]
            body = None
            if method == "POST":
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length)) if length else None
            EMBY_CALLS.append((method, u.path, params, body))
            if parts[:3] == ["emby", "Library", "VirtualFolders"] and method == "GET":
                return self._send(200, EMBY_STATE["sections"])
            if parts[:2] == ["emby", "Items"]:
                if method == "GET" and len(parts) == 2:
                    term = (params.get("SearchTerm") or "").lower()
                    parent = params.get("ParentId")
                    items = [i for i in EMBY_STATE["items"]
                             if term in i["Name"].lower()
                             and (not parent or i.get("ParentId") == parent)]
                    if (EMBY_STATE["appear_after"] is not None
                            and EMBY_STATE["refreshes"]):
                        items = items + [EMBY_STATE["appear_after"]]
                    return self._send(200, {"Items": items,
                                            "TotalRecordCount": len(items)})
                if method == "POST" and len(parts) == 4 and parts[3] == "Refresh":
                    EMBY_STATE["refreshes"].append(parts[2])
                    return self._send(204)
            return self._send(404)

        def do_GET(self):
            self._route("GET")

        def do_POST(self):
            self._route("POST")

    return Handler


def make_handler(service, series_table, queue_table):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, obj):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _key_ok(self):
            return self.headers.get("X-Api-Key") == "testkey"

        def _record(self, method, params, body=None):
            u = urllib.parse.urlparse(self.path)
            CALLS.append((service, method, u.path, params, body))

        def _route(self, method):
            if not self._key_ok():
                return self._send(401, {"message": "invalid api key"})
            u = urllib.parse.urlparse(self.path)
            params = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
            parts = [p for p in u.path.split("/") if p]
            body = None
            if method == "POST":
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length)) if length else None
            self._record(method, params, body)
            if parts[:2] != ["api", "v3"]:
                return self._send(404, {"message": "unknown endpoint"})
            if parts[2] == series_table and method == "GET":
                term = params.get("term", "").lower()
                matches = [s for s in (SONARR_SERIES if service == "sonarr" else RADARR_MOVIES)
                           if term in s["title"].lower()]
                return self._send(200, matches)
            if parts[2] == "episodeFile" and method == "GET":
                sid = params.get("seriesId")
                rows = SONARR_FILES.get(int(sid)) if sid else None
                return self._send(200, rows if rows is not None else [])
            if parts[2] == "movieFile" and method == "GET":
                mid = params.get("movieId")
                rows = RADARR_FILES.get(int(mid)) if mid else None
                return self._send(200, rows if rows is not None else [])
            if parts[2] == "queue":
                if method == "GET" and len(parts) == 3:
                    return self._send(200, {"records": list(queue_table.values()),
                                            "page": 1, "pageSize": 100,
                                            "totalRecords": len(queue_table)})
                if method == "GET" and len(parts) == 4:
                    rec = queue_table.get(int(parts[3]))
                    return self._send(200, rec) if rec else self._send(404, {"message": "not found"})
                if method == "DELETE" and len(parts) == 4:
                    rec = queue_table.get(int(parts[3]))
                    return self._send(200, rec) if rec else self._send(404, {"message": "not found"})
            if parts[2] == "command" and method == "POST":
                return self._send(200, {"id": 101, "name": (body or {}).get("name"),
                                        "state": "queued"})
            return self._send(404, {"message": "unknown endpoint"})

        def do_GET(self):
            self._route("GET")

        def do_DELETE(self):
            self._route("DELETE")

        def do_POST(self):
            self._route("POST")

    return Handler


def start_server(service, series_table, queue_table):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service, series_table, queue_table))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def run(*argv, extra_env=None):
    env = os.environ.copy()
    env.update({
        "SONARR_URL": f"http://127.0.0.1:{SONARR_PORT}",
        "SONARR_API_KEY": "testkey",
        "RADARR_URL": f"http://127.0.0.1:{RADARR_PORT}",
        "RADARR_API_KEY": "testkey",
        "HERMES_HOME": HERMES_DIR,
        "EMBY_URL": f"http://127.0.0.1:{EMBY_PORT}",
        "EMBY_API_KEY": "embykey",
    })
    for k, v in (extra_env or {}).items():
        if v is None:
            env.pop(k, None)
        else:
            env[k] = v
    proc = subprocess.run([sys.executable, SCRIPT, *argv], capture_output=True, text=True, env=env)
    return proc.returncode, proc.stdout, proc.stderr


RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, cond, detail))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  <- {detail}" if not cond and detail else ""))


def calls_for(service=None, method=None):
    return [c for c in CALLS
            if (service is None or c[0] == service) and (method is None or c[1] == method)]


os.makedirs(HERMES_DIR, exist_ok=True)
for f in (AUDIT_LOG, PENDING_FILE):
    if os.path.isfile(f):
        os.remove(f)
sonarr_srv = start_server("sonarr", "series", SONARR_QUEUE)
radarr_srv = start_server("radarr", "movie", RADARR_QUEUE)
SONARR_PORT = sonarr_srv.server_address[1]
RADARR_PORT = radarr_srv.server_address[1]
emby_srv = ThreadingHTTPServer(("127.0.0.1", 0), make_emby_handler())
threading.Thread(target=emby_srv.serve_forever, daemon=True).start()
EMBY_PORT = emby_srv.server_address[1]

# 1. explicit kill switch still disables (falsy value)
rc, out, err = run("retry", "12", "--service", "sonarr", "--yes",
                   extra_env={"MEDIA_BOT_ALLOW_REPAIR": "false"})
check("kill switch: false blocks retry", rc == 2 and "repairs are disabled" in err, f"rc={rc} err={err.strip()}")
check("kill switch: no API call made", len(calls_for()) == 0)
for falsy in ("0", "no", "OFF"):
    rc, out, err = run("retry", "12", "--service", "sonarr", "--yes",
                       extra_env={"MEDIA_BOT_ALLOW_REPAIR": falsy})
    check(f"kill switch: '{falsy}' blocks", rc == 2, f"rc={rc}")

# 2. DEFAULT ON: no env var at all -> repairs proceed
rc, out, err = run("retry", "12", "--service", "sonarr", "--yes",
                   extra_env={"MEDIA_BOT_ALLOW_REPAIR": None})
check("default-on: unset env allows retry", rc == 0 and "retry queued" in out, f"rc={rc} {(out+err).strip()}")

# 3. --yes required
rc, out, err = run("retry", "12", "--service", "sonarr")
check("retry without --yes refused", rc == 2 and "--yes" in err, f"rc={rc} err={err.strip()}")

# 4. dry-run: no mutation
CALLS.clear()
rc, out, err = run("retry", "12", "--service", "sonarr", "--yes", "--dry-run",
                   extra_env={"MEDIA_BOT_ALLOW_REPAIR": "true"})
check("retry --dry-run ok", rc == 0 and "[dry-run]" in out, f"rc={rc} out={out.strip()}")
check("dry-run made no DELETE", len(calls_for(method="DELETE")) == 0)

# 5. real retry (queue 12: above library best -> no gate)
CALLS.clear()
rc, out, err = run("retry", "12", "--service", "sonarr", "--yes", "--actor", "111",
                   extra_env={"MEDIA_BOT_ALLOW_REPAIR": "true"})
dels = calls_for(service="sonarr", method="DELETE")
check("retry ok", rc == 0 and "retry queued" in out, f"rc={rc} out={out.strip()} err={err.strip()}")
check("retry DELETE params", dels and dels[-1][3] == {"removeFromClient": "true", "blocklist": "true",
                                                      "skipRedownload": "false"}, f"{dels[-1][3] if dels else None}")
check("retry hit queue/12", dels and dels[-1][2] == "/api/v3/queue/12")
check("audit logged", os.path.isfile(AUDIT_LOG) and '"result": "ok"' in open(AUDIT_LOG).read()
      and '"actor": "111"' in open(AUDIT_LOG).read())

# 6. 404 queue item
rc, out, err = run("retry", "99", "--service", "sonarr", "--yes")
check("retry unknown id -> exit 1", rc == 1 and "not found" in (out + err).lower(), f"rc={rc} {(out+err).strip()}")

# 7. remove --keep-download
CALLS.clear()
rc, out, err = run("remove", "12", "--service", "sonarr", "--yes", "--keep-download",
                   "--owner-approved")
dels = calls_for(service="sonarr", method="DELETE")
check("remove --keep-download params", rc == 0 and dels and dels[-1][3]["removeFromClient"] == "false"
      and dels[-1][3]["blocklist"] == "false", f"rc={rc} {dels[-1][3] if dels else None}")

# 8. remove --blocklist
CALLS.clear()
rc, out, err = run("remove", "12", "--service", "sonarr", "--yes", "--blocklist",
                   "--owner-approved")
dels = calls_for(service="sonarr", method="DELETE")
check("remove --blocklist params", rc == 0 and dels and dels[-1][3]["blocklist"] == "true",
      f"rc={rc} {dels[-1][3] if dels else None}")

# 8b. remove is ALWAYS owner-gated, even when the release is NOT a downgrade
rc, out, err = run("remove", "15", "--service", "sonarr", "--yes")
check("remove always held even if not a downgrade", rc == 3 and "OWNER-GATE" in err
      and "removal requires owner approval" in err, f"rc={rc} err={err.strip()}")
rc, out, err = run("pending", "--deny", "remove:sonarr:15")
check("remove-hold cleanup (deny)", rc == 0 and "denied: remove:sonarr:15" in out,
      f"rc={rc} {(out+err).strip()}")

# 9. search: sonarr match, radarr none
CALLS.clear()
rc, out, err = run("search", "Severance", "--actor", "111")
posts = calls_for(method="POST")
check("search Severance ok", rc == 0 and len(posts) == 1, f"rc={rc} out={out.strip()} posts={len(posts)}")
check("search sent SeriesSearch", posts and posts[-1][4] == {"name": "SeriesSearch", "seriesId": 7},
      f"{posts[-1][4] if posts else None}")
check("search radarr no-match noted", "no match" in out)

# 10. ambiguous title
CALLS.clear()
rc, out, err = run("search", "Foundation")
check("ambiguous search -> exit 1", rc == 1 and "be more specific" in out and len(calls_for(method="POST")) == 0,
      f"rc={rc} out={out.strip()}")

# 11. radarr-only movie search
CALLS.clear()
rc, out, err = run("search", "Dune", "--service", "radarr")
posts = calls_for(method="POST")
check("search Dune (radarr)", rc == 0 and posts and posts[-1][4] == {"name": "MoviesSearch", "movieIds": [3]},
      f"rc={rc} {posts[-1][4] if posts else None}")

# 12. rescan
CALLS.clear()
rc, out, err = run("rescan", "Silo", "--service", "sonarr")
posts = calls_for(method="POST")
check("rescan Silo", rc == 0 and posts and posts[-1][4] == {"name": "RescanSeries", "seriesId": 5},
      f"rc={rc} {posts[-1][4] if posts else None}")

# 13. actor allowlist
rc, out, err = run("retry", "12", "--service", "sonarr", "--yes", "--actor", "222",
                   extra_env={"MEDIA_BOT_ALLOW_REPAIR": "true", "MEDIA_BOT_REPAIR_ALLOWED_USERS": "111,333"})
check("allowlist rejects wrong actor", rc == 2 and "not in MEDIA_BOT_REPAIR_ALLOWED_USERS" in err,
      f"rc={rc} err={err.strip()}")
rc, out, err = run("retry", "12", "--service", "sonarr", "--yes",
                   extra_env={"MEDIA_BOT_ALLOW_REPAIR": "true", "MEDIA_BOT_REPAIR_ALLOWED_USERS": "111"})
check("allowlist requires --actor", rc == 2 and "--actor" in err, f"rc={rc} err={err.strip()}")
rc, out, err = run("retry", "12", "--service", "sonarr", "--yes", "--actor", "333",
                   extra_env={"MEDIA_BOT_ALLOW_REPAIR": "true", "MEDIA_BOT_REPAIR_ALLOWED_USERS": "111,333"})
check("allowlist accepts listed actor", rc == 0 and "retry queued" in out, f"rc={rc} {(out+err).strip()}")

# 14. bad API key
rc, out, err = run("retry", "12", "--service", "sonarr", "--yes",
                   extra_env={"MEDIA_BOT_ALLOW_REPAIR": "true", "SONARR_API_KEY": "wrong"})
check("bad key -> auth error", rc == 1 and "authentication failed" in (out + err), f"rc={rc} {(out+err).strip()}")

# 15. DOWNGRADE GATE: retry below library best -> held, exit 3, nothing mutated
CALLS.clear()
rc, out, err = run("retry", "13", "--service", "sonarr", "--yes", "--actor", "111")
dels = [c for c in calls_for(service="sonarr", method="DELETE") if c[2] == "/api/v3/queue/13"]
check("gate: retry below library held (exit 3)", rc == 3 and "DOWNGRADE-GATE" in err, f"rc={rc} err={err.strip()}")
check("gate: no DELETE issued", len(dels) == 0, f"{[c[2] for c in dels]}")
check("gate: pending-request printed", "pending-request: retry:sonarr:13" in out, f"out={out.strip()}")
pend = [json.loads(l) for l in open(PENDING_FILE) if l.strip()] if os.path.isfile(PENDING_FILE) else []
check("gate: pending record written", any(p.get("key") == "retry:sonarr:13" and p.get("status") == "pending"
                                           for p in pend), f"{pend}")
check("gate: audit says downgrade-gated",
      os.path.isfile(AUDIT_LOG) and '"result": "downgrade-gated"' in open(AUDIT_LOG).read())

# 16. pending lists the held request with quality detail
rc, out, err = run("pending")
check("pending lists held request", rc == 0 and "[pending] retry:sonarr:13" in out
      and "WEBDL-480p" in out and "WEBDL-720p" in out, f"rc={rc} out={out.strip()}")

# 17. dry-run also reports the gate (before executing anything)
rc, out, err = run("retry", "13", "--service", "sonarr", "--yes", "--dry-run")
check("gate fires in dry-run too", rc == 3 and "DOWNGRADE-GATE" in err, f"rc={rc} err={err.strip()}")

# 18. --owner-approved executes and resolves the pending request
CALLS.clear()
rc, out, err = run("retry", "13", "--service", "sonarr", "--yes", "--owner-approved", "--actor", "111")
dels = [c for c in calls_for(service="sonarr", method="DELETE") if c[2] == "/api/v3/queue/13"]
check("owner-approved executes", rc == 0 and "retry queued" in out and len(dels) == 1,
      f"rc={rc} {(out+err).strip()}")
rc2, out2, err2 = run("pending")
check("owner-approved resolves pending", "retry:sonarr:13" not in out2, f"out={out2.strip()}")
pend = [json.loads(l) for l in open(PENDING_FILE) if l.strip()]
check("pending marked executed", any(p.get("key") == "retry:sonarr:13" and p.get("status") == "executed"
                                     for p in pend), f"{pend[-2:]}")
check("audit marks owner-approved", "owner-approved downgrade" in open(AUDIT_LOG).read())

# 19. radarr remove gate + deny flow
rc, out, err = run("remove", "13", "--service", "radarr", "--yes")
check("gate: radarr remove held (exit 3)", rc == 3 and "OWNER-GATE" in err
      and "below the library" in err, f"rc={rc} err={err.strip()}")
rc, out, err = run("pending", "--deny", "remove:radarr:13")
check("deny resolves request", rc == 0 and "denied: remove:radarr:13" in out, f"rc={rc} {(out+err).strip()}")
rc, out, err = run("pending", "--deny", "nope:bogus:1")
check("deny unknown key -> exit 1", rc == 1, f"rc={rc} err={err.strip()}")
rc, out, err = run("pending")
check("no unresolved requests left", rc == 0 and "no pending approval requests" in out, f"rc={rc} out={out.strip()}")

# 19b. pending --approve executes a held remove (the owner-approval path)
CALLS.clear()
rc, out, err = run("remove", "16", "--service", "radarr", "--yes")
check("approve: remove held first", rc == 3 and "remove:radarr:16" in err, f"rc={rc}")
rc, out, err = run("pending", "--approve", "remove:radarr:16")
dels = calls_for(service="radarr", method="DELETE")
check("approve: executes the held remove", rc == 0 and dels and dels[-1][2] == "/api/v3/queue/16",
      f"rc={rc} {(out+err).strip()}")
rc, out, err = run("pending")
check("approve: pending resolved", "remove:radarr:16" not in out, f"out={out.strip()}")

# 20. no library files -> cannot compare -> not gated
CALLS.clear()
rc, out, err = run("retry", "15", "--service", "sonarr", "--yes")
check("no library files -> not gated", rc == 0 and "retry queued" in out, f"rc={rc} {(out+err).strip()}")

# 21. same resolution, better source -> not gated (source tie-break)
CALLS.clear()
rc, out, err = run("retry", "14", "--service", "sonarr", "--yes")
check("source tie-break: WEBDL-1080p > Bluray-1080p", rc == 0 and "retry queued" in out,
      f"rc={rc} {(out+err).strip()}")

# 23. title resolution: sonarr-only match, service auto-detected (no --service)
CALLS.clear()
rc, out, err = run("retry", "severance 1080p", "--yes", "--dry-run", "--actor", "111")
check("title retry resolves sonarr automatically", rc == 0 and "[dry-run] sonarr" in out
      and "queue/12" in out, f"rc={rc} {(out+err).strip()}")

# 24. title resolution: radarr-only match
CALLS.clear()
rc, out, err = run("retry", "dune 2160", "--yes", "--dry-run", "--actor", "111")
check("title retry resolves radarr automatically", rc == 0 and "[dry-run] radarr" in out
      and "queue/12" in out, f"rc={rc} {(out+err).strip()}")

# 25. title resolution still hits the downgrade gate (exit 3, nothing mutated)
CALLS.clear()
rc, out, err = run("retry", "s02e06", "--yes", "--dry-run", "--actor", "111")
check("title retry gate fires (exit 3)", rc == 3 and "DOWNGRADE-GATE" in err
      and "pending-request: retry:sonarr:13" in out, f"rc={rc} {(out+err).strip()}")

# 26. same title matching items on BOTH services -> ambiguity error
rc, out, err = run("retry", "foundation", "--yes", "--dry-run", "--actor", "111")
check("cross-service title ambiguity -> exit 1", rc == 1 and "ambiguous" in (out+err).lower()
      and "sonarr" in (out+err).lower() and "radarr" in (out+err).lower(), f"rc={rc} {(out+err).strip()}")

# 27. no match -> exit 1
rc, out, err = run("retry", "that show nobody has", "--yes", "--dry-run", "--actor", "111")
check("title no match -> exit 1", rc == 1 and "no queue item matching" in (out+err).lower(),
      f"rc={rc} {(out+err).strip()}")

# 28. numeric id, no --service: found on one service -> resolved
CALLS.clear()
rc, out, err = run("retry", "15", "--yes", "--dry-run", "--actor", "111")
check("numeric id auto-resolves single service", rc == 0 and "[dry-run] sonarr" in out
      and "queue/15" in out, f"rc={rc} {(out+err).strip()}")

# 29. numeric id present on BOTH services -> asks for --service
rc, out, err = run("retry", "12", "--yes", "--dry-run", "--actor", "111")
check("numeric id on both services -> exit 1", rc == 1 and "both services" in (out+err).lower(),
      f"rc={rc} {(out+err).strip()}")

# 30. --service scopes a title search (sonarr only)
CALLS.clear()
rc, out, err = run("remove", "foundation", "--service", "sonarr", "--yes", "--dry-run", "--actor", "111")
check("remove by title scoped to sonarr", rc == 0 and "[dry-run] sonarr" in out
      and "queue/15" in out, f"rc={rc} {(out+err).strip()}")

# 31. remove by title (radarr)
CALLS.clear()
rc, out, err = run("remove", "dune 2160", "--yes", "--dry-run", "--actor", "111")
check("remove by title resolves radarr", rc == 0 and "[dry-run] radarr" in out,
      f"rc={rc} {(out+err).strip()}")

# 32. emby-rescan: title missing from Emby -> section rescan, verify, miss
reset_emby()
rc, out, err = run("emby-rescan", "Silo", "--actor", "111", "--wait", "2",
                   extra_env={"MEDIA_BOT_RESCAN_POLL": "1"})
emby_posts = [c for c in EMBY_CALLS if c[0] == "POST"]
check("emby-rescan missing: both sections refreshed",
      sorted(c[1].rsplit("/", 2)[-2] for c in emby_posts) == ["sec-mov", "sec-tv"],
      f"rc={rc} {[c[2] for c in emby_posts]}")
check("emby-rescan miss -> exit 4", rc == 4 and "still not on Emby" in err,
      f"rc={rc} {(out + err).strip()}")
check("emby-rescan miss audited", '"result": "miss"' in open(AUDIT_LOG).read())

# 33. emby-rescan: title appears after the refresh -> exit 0
reset_emby(appear_after={"Id": "item-silo", "Name": "Silo", "ProductionYear": 2023,
                         "Type": "Series", "ParentId": "sec-tv"})
rc, out, err = run("emby-rescan", "Silo", "--actor", "111", "--wait", "2",
                   extra_env={"MEDIA_BOT_RESCAN_POLL": "1"})
check("emby-rescan appeared -> exit 0",
      rc == 0 and "appeared on Emby" in out, f"rc={rc} {(out + err).strip()}")
check("emby-rescan appeared audited", "appeared on Emby after" in open(AUDIT_LOG).read())

# 34. emby-rescan: title already on Emby -> item-level refresh only
reset_emby()
rc, out, err = run("emby-rescan", "Severance", "--actor", "111")
emby_posts = [c for c in EMBY_CALLS if c[0] == "POST"]
check("emby-rescan present: item refresh, no section scan",
      rc == 0 and "already on Emby" in out
      and [c[1].rsplit("/", 2)[-2] for c in emby_posts] == ["item-sev"],
      f"rc={rc} {[c[2] for c in emby_posts]} err={err.strip()}")

# 35. emby-rescan dry-run: reads but never POSTs
reset_emby()
rc, out, err = run("emby-rescan", "Silo", "--dry-run")
check("emby-rescan dry-run (missing)",
      rc == 0 and "[dry-run]" in out
      and not [c for c in EMBY_CALLS if c[0] == "POST"], f"rc={rc} out={out.strip()}")
reset_emby()
rc, out, err = run("emby-rescan", "Dune", "--dry-run")
check("emby-rescan dry-run (present)",
      rc == 0 and "[dry-run]" in out
      and not [c for c in EMBY_CALLS if c[0] == "POST"], f"rc={rc} out={out.strip()}")

# 36. emby-rescan guardrails: kill switch + actor allowlist
rc, out, err = run("emby-rescan", "Silo",
                   extra_env={"MEDIA_BOT_ALLOW_REPAIR": "false"})
check("emby-rescan kill switch", rc == 2 and "repairs are disabled" in err,
      f"rc={rc} err={err.strip()}")
rc, out, err = run("emby-rescan", "Silo", "--actor", "222",
                   extra_env={"MEDIA_BOT_REPAIR_ALLOWED_USERS": "111,333"})
check("emby-rescan allowlist", rc == 2 and "not in MEDIA_BOT_REPAIR_ALLOWED_USERS" in err,
      f"rc={rc} err={err.strip()}")

# 37. emby-rescan config errors
reset_emby()
rc, out, err = run("emby-rescan", "Silo", extra_env={"EMBY_API_KEY": "wrongkey"})
check("emby-rescan bad key -> exit 1", rc == 1 and "authentication failed" in (out + err),
      f"rc={rc} {(out + err).strip()}")
reset_emby()
rc, out, err = run("emby-rescan", "Silo",
                   extra_env={"EMBY_URL": None, "EMBY_API_KEY": None})
check("emby-rescan not configured -> exit 2",
      rc == 2 and "not configured" in err, f"rc={rc} err={err.strip()}")
reset_emby(sections=[])
rc, out, err = run("emby-rescan", "Silo", "--wait", "2",
                   extra_env={"MEDIA_BOT_RESCAN_POLL": "1"})
check("emby-rescan no sections -> exit 1",
      rc == 1 and "no Emby library sections" in err, f"rc={rc} err={err.strip()}")

# 38. emby-rescan title match uses the drift join key (case/punct-insensitive)
reset_emby(items=[{"Id": "item-x", "Name": "SEVERANCE", "ProductionYear": 2022,
                   "Type": "Series", "ParentId": "sec-tv"}])
rc, out, err = run("emby-rescan", "Severance", "--actor", "111")
check("emby-rescan join-key match (not exact string)",
      rc == 0 and "already on Emby" in out, f"rc={rc} {(out + err).strip()}")

# 22. audit log integrity: every line parses, has required fields
lines = [json.loads(l) for l in open(AUDIT_LOG) if l.strip()]
check("audit lines valid", all({"ts", "actor", "command", "service", "target", "result"} <= set(l)
                                for l in lines), f"{len(lines)} lines")

sonarr_srv.shutdown()
radarr_srv.shutdown()
emby_srv.shutdown()
fails = [n for n, ok, _ in RESULTS if not ok]
print(f"\n{len(RESULTS) - len(fails)}/{len(RESULTS)} passed")
sys.exit(1 if fails else 0)