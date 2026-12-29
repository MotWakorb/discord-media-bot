#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A server that accepts the connection and then says nothing must give a
readable error in every module, never a crash. Offline.

Run from the repo root:  python3 tests/test_silent_servers.py
"""
import contextlib
import io
import os
import socket
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "docker", "skills", "home-media-bot", "scripts"))
silent = socket.socket()
silent.bind(("127.0.0.1", 0))
silent.listen(100)
URL = f"http://127.0.0.1:{silent.getsockname()[1]}"
os.environ["HERMES_HOME"] = os.environ["HOME"] = tempfile.mkdtemp()
for app in ("SONARR", "RADARR", "SEERR", "EMBY", "SABNZBD", "QBITTORRENT", "DISPATCHARR"):
    os.environ.update({f"{app}_URL": URL, f"{app}_API_KEY": "k"})
os.environ["MAINTAINERR_URL"] = URL

import media_check
import media_downloads
import media_emby
import media_guide
import media_maintainerr
import media_repair
import media_seerr
import media_watchable

checks = failures = 0


def check(name, cond, detail=""):
    global checks, failures
    checks += 1
    failures += not cond
    print(f"  ok  {name}" if cond else f"FAIL  {name}  {detail}")


for module in (media_check, media_downloads, media_emby, media_guide, media_maintainerr, media_seerr):
    module.TIMEOUT_SECONDS = 0.1
for name, call in (
        ("status", lambda: media_check.main(["status", "Rounders"])), ("missing", lambda: media_check.main(["missing"])),
        ("queue", lambda: media_downloads.main(["queue"])), ("emby", lambda: media_emby.main(["lookup", "Rounders"])),
        ("watchable", lambda: media_watchable.main(["check", "Rounders"])),
        ("available", lambda: media_seerr.main(["status", "Rounders"])),
        ("tv_guide", lambda: media_guide.main(["find", "--day=any", "--", "Rounders"]))):
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = call()
    except Exception as exc:  # noqa: BLE001
        code = f"CRASH {exc!r}"
    check(f"{name}: an error, not a crash", code == 1, (code, out.getvalue()[-300:]))
    if name == "watchable":
        check("and never 'nothing found'", "Could not check" in out.getvalue() and "Nothing found" not in out.getvalue(), out.getvalue())
for name, call in (("write layer", lambda: media_repair.api_get(URL, "k", "queue", timeout=0.1)),):
    try:
        call()
        check(name, False)
    except media_repair.ApiError as exc:
        check(f"{name}: readable", "cannot reach" in str(exc), exc)

print()
print(f"{checks - failures}/{checks} checks passed")
sys.exit(1 if failures else 0)
