#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for media_timezone.py and the media-requester plugin — offline.

Run from the bundle root:  python3 tests/test_media_timezone.py
"""
import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "docker", "skills", "home-media-bot", "scripts"))
HOME = tempfile.mkdtemp()
os.environ["HERMES_HOME"] = HOME
for name in ("MEDIA_BOT_TIMEZONE", "MEDIA_BOT_TIMEZONES_FILE"):
    os.environ.pop(name, None)

import media_timezone as mz

STORE = os.path.join(HOME, "media-bot-timezones.json")
checks = failures = 0


def check(name, cond, detail=""):
    global checks, failures
    checks += 1
    if cond:
        print(f"  ok  {name}")
    else:
        failures += 1
        print(f"FAIL  {name}  {detail}")


def run(*args):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = mz.main(list(args))
    return code, out.getvalue() + err.getvalue()


print("== what people say ==")
for said, zone in (("Eastern", "America/New_York"), ("eastern time", "America/New_York"),
                   ("US Eastern Standard Time", "America/New_York"), ("EST", "America/New_York"),
                   ("PT", "America/Los_Angeles"), ("Mountain Time", "America/Denver"),
                   ("Arizona", "America/Phoenix"), ("america/new_york", "America/New_York"),
                   ("America/New York", "America/New_York"), ("London", "Europe/London"),
                   ("los angeles", "America/Los_Angeles"), ("UTC", "UTC")):
    check(said, mz.resolve(said) == zone, mz.resolve(said))
for said in ("", "banana", "time", "../../etc/passwd", "IST"):
    check(f"not guessed: {said!r}", mz.resolve(said) is None, mz.resolve(said))

print("== saving ==")
code, out = run("show", "--user=discord:1")
check("default shown", code == 0 and "have not set" in out and "America/Chicago" in out, out)
code, out = run("set", "--user=discord:1", "--", "Eastern")
check("saved and confirmed with the time there", code == 0
      and "Saved. TV times for you now use America/New York (E" in out and "now " in out, out)
run("set", "--user=discord:2", "--", "Pacific")
check("each user has their own", mz.zone_for("discord:1")[0].key == "America/New_York"
      and mz.zone_for("discord:2")[0].key == "America/Los_Angeles")
check("others keep the default", mz.zone_for("discord:3")[0].key == "America/Chicago"
      and not mz.zone_for("discord:3")[1])
code, out = run("set", "--user=discord:1", "--", "banana")
check("nonsense refused, old choice kept", code == 2 and "not a time zone I know" in out
      and mz.zone_for("discord:1")[0].key == "America/New_York", out)
code, out = run("reset", "--user=discord:1")
check("reset", code == 0 and "discord:1" not in mz.read_all() and "discord:2" in mz.read_all(), out)
for user in ("", "Alice", "discord:", "discord:1 2"):
    code, out = run("set", f"--user={user}", "--", "Eastern")
    check(f"unknown asker {user!r} changes nothing", code == 2 and "could not tell who" in out
          and set(mz.read_all()) == {"discord:2"}, out)
check("only id and zone stored", json.load(open(STORE)) == {"discord:2": "America/Los_Angeles"})
check("no temp files left", not [n for n in os.listdir(HOME) if n.startswith(".media")])

print("== a damaged file ==")
with open(STORE, "w") as handle:
    handle.write("{broken")
with contextlib.redirect_stderr(io.StringIO()):
    check("reading falls back to the default", mz.zone_for("discord:2")[0].key == "America/Chicago")
code, out = run("set", "--user=discord:1", "--", "Eastern")
check("saving does not wipe it", code == 1 and open(STORE).read() == "{broken", out)
os.unlink(STORE)

print("== plugin ==")
path = os.path.join(ROOT, "docker", "plugins", "media-requester", "__init__.py")
spec = importlib.util.spec_from_file_location("media_requester", path)
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)
session = {}
fake = types.ModuleType("gateway.session_context")
fake.get_session_env = lambda name, default="": session.get(name, default)
sys.modules["gateway"] = types.ModuleType("gateway")
sys.modules["gateway.session_context"] = fake
session.update(HERMES_SESSION_PLATFORM="discord", HERMES_SESSION_ACTOR_ID="42")
want = {"action": "modify", "args": {"asker": "discord:42"}}
check("asker filled in", plugin.fill_in_asker(tool_name="mcp__media__tv_guide", args={}) == want)
check("a made-up asker is replaced", plugin.fill_in_asker(
    tool_name="mcp__media__timezone", args={"asker": "discord:1"}) == want)
check("older tool naming", plugin.fill_in_asker(tool_name="mcp_media_timezone") == want)
check("other tools untouched", plugin.fill_in_asker(tool_name="mcp__media__retry") is None
      and plugin.fill_in_asker(tool_name="terminal") is None)
check("the bot cannot edit its own skills or memory", all(plugin.fill_in_asker(tool_name=name)["action"] == "block"
      for name in ("skill_manage", "memory")) and plugin.fill_in_asker(tool_name="skill_view") is None)
session["HERMES_SESSION_ACTOR_ID"] = ""
check("merged turn: no asker rather than a wrong one", plugin.fill_in_asker(
    tool_name="mcp__media__timezone", args={"asker": "discord:1"})["args"] == {"asker": ""})

print()
print(f"{checks - failures}/{checks} checks passed")
sys.exit(1 if failures else 0)
