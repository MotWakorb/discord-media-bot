#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for install.py — offline: one local server plays every service.

Run from the repo root:  python3 tests/test_install.py
"""
import contextlib
import http.server
import io
import json
import os
import re
import stat
import sys
import tempfile
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import install

checks = failures = 0


def check(name, cond, detail=""):
    global checks, failures
    checks += 1
    failures += not cond
    print(f"  ok  {name}" if cond else f"FAIL  {name}  {detail}")


class World:
    flags = 1 << 19 | 1 << 15
    started = True


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def reply(self, body, code=200, cookie=False):
        self.send_response(code)
        if cookie:
            self.send_header("Set-Cookie", "SID=1; path=/")
        self.end_headers()
        self.wfile.write(body.encode() if isinstance(body, str) else json.dumps(body).encode())

    def do_POST(self):
        form = self.rfile.read(int(self.headers["Content-Length"])).decode()
        good = self.path == "/qbit/api/v2/auth/login" and form == "username=me&password=pw+1"
        self.reply("Ok." if good else "Fails.", cookie=good)

    def do_GET(self):
        path, _, query = self.path.partition("?")
        key = {"/sonarr": "X-Api-Key", "/radarr": "X-Api-Key", "/seerr": "X-Api-Key", "/emby": "X-Emby-Token",
               "/dispatcharr": "X-API-Key"}.get("/" + path.split("/")[1])
        if key and self.headers.get(key) != "good":
            return self.reply({}, 401)
        if path.startswith("/discord") and self.headers.get("Authorization") != "Bot good":
            return self.reply({}, 401)
        if path.startswith("/llm") and self.headers.get("Authorization") != "Bearer good":
            return self.reply({}, 401)
        if path.startswith("/qbit") and "SID=1" not in self.headers.get("Cookie", ""):
            return self.reply("Forbidden", 403)
        if path.startswith("/tg/botgood/getChat") and not World.started:
            return self.reply({"ok": False}, 400)
        answers = {
            "/sonarr/api/v3/system/status": {"appName": "Sonarr", "version": "4"},
            "/radarr/api/v3/system/status": {"appName": "Radarr", "version": "5"},
            "/seerr/api/v1/auth/me": {"id": 1}, "/emby/emby/System/Info": {"Version": "4.9"},
            "/maint/api/collections/overlay-data": [{}, {}],
            "/sab/api": {"queue": {}} if "apikey=good" in query else {"status": False, "error": "API Key Incorrect"},
            "/qbit/api/v2/torrents/info": [], "/dispatcharr/api/channels/channels/summary/": [],
            "/discord/applications/@me": {"name": "Tester", "flags": World.flags},
            "/tg/botgood/getMe": {"result": {"username": "cards_bot"}}, "/tg/botgood/getChat": {"ok": True},
            "/llm/v1/models": {"data": [{"id": "org/model-1"}]}}
        if path not in answers:
            return self.reply({}, 404)
        return self.reply(answers[path])


server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{server.server_port}"
install.DISCORD, install.TELEGRAM = BASE + "/discord", BASE + "/tg"
real_clean = install.clean_url
install.clean_url = lambda text: (text.rstrip("/"), "") if text.startswith(BASE) else real_clean(text)
OWNER = "123456789012345678"


def run(folder, answers, *args):
    """Answer by prompt: {part of the prompt: answer or list of answers}."""
    asked, section = [], [""]

    def answer(prompt):
        asked.append(prompt)
        out = buffer.getvalue()
        for title in [a[0] for a in install.APPS]:
            if out.rfind(f"\n{title}") > out.rfind(f"\n{section[0]}") or not section[0]:
                section[0] = title if f"\n{title}" in out else section[0]
        for part, value in answers.items():
            where, _, words = part.rpartition("|")
            if words in prompt and (not where or where == section[0]):
                return value.pop(0) if isinstance(value, list) and value else "" if isinstance(value, list) else value
        return ""

    buffer = io.StringIO()
    before = install.getpass.getpass
    install.input, install.getpass.getpass = answer, answer
    try:
        with contextlib.redirect_stdout(buffer):
            code = install.main(["--dir", folder, *args])
    finally:
        install.getpass.getpass = before
    return code, buffer.getvalue(), asked


ANSWERS = {
    "call itself": "Robo Desk", "Whose servers": "Sam O.", "Who approves": "the couch crew", "Time zone": ["Mars/Base", "Europe/London"],
    "Bot token from": "good", "Bot token": "good", "Your own Discord": ["12", OWNER], "Other people": "223456789012345678",
    "Channels it may": "#media, #tv", "Address, like https://openrouter": BASE + "/llm/v1", "API key (Enter if": "good", "Model name": "org/model-1",
    "Sonarr|Address": ["localhost:8989", BASE + "/sonarr/"], "Sonarr|API key": ["bad", "good"], "Radarr|Address": BASE + "/radarr",
    "Seerr|Address": BASE + "/seerr", "Emby|Address": BASE + "/emby", "Use Telegram": "y", "numeric user ID": "900",
    "Use SABnzbd": "y", "SABnzbd|Address": BASE + "/sab", "Use qBittorrent": "y", "qBittorrent|Address": BASE + "/qbit",
    "or Enter to use a login": "", "User name": "me", "Password": "pw 1", "Use Maintainerr": "n", "Use Dispatcharr": "n",
    "API key": "good"}

print("== first setup ==")
home = os.path.join(tempfile.mkdtemp(), "bot")
code, out, asked = run(home, dict(ANSWERS))
check("finishes", code == 0, out)
check("every used service was tested", all(f"OK   {n}" in out for n in (
    "Discord", "Model", "Sonarr", "Radarr", "Seerr", "Emby", "Telegram approvals", "SABnzbd", "qBittorrent")), out)
check("a refused key is said, and asked again", "FAIL Sonarr: it answered, but refused the key" in out, out)
check("localhost is explained", "Inside Docker that means the bot itself" in out)
check("bad time zone and bad ID are asked again", "Use a name like" in out and "IDs are long numbers" in out, out)
check("no key is printed", "good" not in out and "pw 1" not in out)
env = install.read_env(os.path.join(home, ".env"))
check("settings are saved", (env["SONARR_URL"], env["SONARR_API_KEY"], env["MEDIA_BOT_TIMEZONE"], env["QBITTORRENT_PASSWORD"],
      env["DISCORD_ALLOWED_USERS"], env["TELEGRAM_ALLOWED_USERS"]) ==
      (BASE + "/sonarr", "good", "Europe/London", "pw 1", OWNER + ",223456789012345678", "900"), env)
check("only the owner can read the keys", stat.S_IMODE(os.stat(os.path.join(home, ".env")).st_mode) == 0o600)
text = {name: open(os.path.join(home, name), encoding="utf-8").read() for name in (
    "SOUL.md", "config.yaml", "docker-compose.yml", "skills/home-media-bot/SKILL.md")}
check("nothing is left to fill in", not [n for n, t in text.items() if re.search(r"\{\{[A-Z_]+\}\}", t)])
check("names reach the bot", "You are Robo Desk" in text["SOUL.md"] and "approval to the couch crew" in text["SOUL.md"]
      and "Sam O." in text["skills/home-media-bot/SKILL.md"])
check("model and owner in the config", '"org/model-1"' in text["config.yaml"] and text["config.yaml"].count(OWNER) == 2
      and "good" not in text["config.yaml"], text["config.yaml"][:500])
check("compose points at the folder", f'"{home}:/opt/data"' in text["docker-compose.yml"])
check("its rules and code are mounted read-only", all(f'"{home}/{p}:/opt/data/{p}:ro"' in text["docker-compose.yml"] for p in (
    "SOUL.md", "skills/home-media-bot", "plugins/media-requester")), text["docker-compose.yml"])
check("scripts and plugin are in place", all(os.path.isfile(os.path.join(home, p)) for p in (
    "skills/home-media-bot/scripts/media_mcp_server.py", "plugins/media-requester/__init__.py", "plugins/media-requester/plugin.yaml")))

print("== again, check, update ==")
code, out, asked = run(home, {})
again = install.read_env(os.path.join(home, ".env"))
check("Enter all the way keeps everything", code == 0 and again == env, {k: (env.get(k), again.get(k)) for k in {*env, *again} if env.get(k) != again.get(k)})
check("the config is not touched, and there is a backup", open(os.path.join(home, "config.yaml")).read() == text["config.yaml"]
      and os.listdir(os.path.join(home, "backups")))
code, out, _ = run(home, {}, "--check")
check("--check passes, unused apps are skipped", code == 0 and "OK   Model" in out and "--   Maintainerr" in out, out)
World.flags = 0
code, out, _ = run(home, {}, "--check")
check("missing intents are named", code == 1 and "Message Content Intent and Server Members Intent" in out, out)
World.flags, World.started = 1 << 18 | 1 << 14, False
code, out, _ = run(home, {}, "--check")
check("Telegram: press Start", code == 1 and "press Start" in out and "OK   Discord" in out, out)
World.started = True
with open(os.path.join(home, ".env"), "a") as handle:
    handle.write("MY_OWN=1\nS6_X2=a b\n")
with open(os.path.join(home, "SOUL.md"), "w") as handle:
    handle.write("old")
with open(os.path.join(home, "config.yaml"), "a") as handle:
    handle.write("# mine\n")
os.makedirs(os.path.join(home, "skills/home-media-bot/references"))
for name in ("references/x.md", "scripts/extra.py"):
    open(os.path.join(home, "skills/home-media-bot", name), "w").close()
code, out, _ = run(home, {}, "--update")
check("--update removes what the bot added to its own skill", sorted(os.listdir(os.path.join(home, "skills/home-media-bot"))) ==
      ["SKILL.md", "scripts"] and not os.path.exists(os.path.join(home, "skills/home-media-bot/scripts/extra.py")))
check("--update renews the bot, keeps config and settings", code == 0 and "You are Robo Desk" in open(os.path.join(home, "SOUL.md")).read()
      and open(os.path.join(home, "config.yaml")).read().endswith("# mine\n") and install.read_env(os.path.join(home, ".env"))["MY_OWN"] == "1", out)
code, out, _ = run(home, {})
final = install.read_env(os.path.join(home, ".env"))
check("own settings survive a new setup, digits and spaces too", (final.get("MY_OWN"), final.get("S6_X2")) == ("1", "a b"), final)
check("channel names are kept", final["DISCORD_ALLOWED_CHANNELS"] == "#media, #tv")
check("compose has its own project name", "\nname: discord-media-bot\n" in text["docker-compose.yml"])
code, out, _ = run(home, {"Portainer stack": "y"})
check("Portainer: no second compose file", code == 0 and "Add stack" in out and not os.path.exists(os.path.join(home, "docker-compose.yml")), out)
stack = run(home, {}, "--compose")[1]
check("Portainer: the stack to paste is complete", stack == text["docker-compose.yml"], stack)
run(home, {}, "--update")
check("Portainer: an update leaves it that way", not os.path.exists(os.path.join(home, "docker-compose.yml")))
check("--check without a setup says so", run(home + "x", {}, "--check")[0] == 1 and not os.path.exists(home + "x"))

print("== addresses ==")
for given, want in (("192.168.1.5:8989", "http://192.168.1.5:8989"), ("https://a.b/x/", "https://a.b/x"), ("http://127.0.0.1:1", None), ("http://", None), ("http://[bad", None)):
    check(given, real_clean(given)[0] == want, real_clean(given))

if len(sys.argv) > 1:  # keep one installation for a look by hand
    import shutil
    shutil.copytree(home, sys.argv[1])
print()
print(f"{checks - failures}/{checks} checks passed")
sys.exit(1 if failures else 0)
