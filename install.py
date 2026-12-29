#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Set up the media bot: asks for names, addresses and keys, tests each one,
and writes everything Docker needs into one folder.

  python3 install.py                 first setup, or change settings
  python3 install.py --check         test the saved settings, change nothing
  python3 install.py --update        install new bot files, keep the settings
  python3 install.py --compose       print the stack, to paste into Portainer
  --dir FOLDER                       where the bot lives (default: ~/media-bot)

Run it on the machine that will run the bot, as the user who should own the
folder. Needs Python 3.9 or newer and nothing else. Keys are typed hidden and
saved only in FOLDER/.env.
"""
import argparse
import getpass
import http.cookiejar
import json
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
BUNDLE = os.path.join(HERE, "docker")
SKILL = os.path.join("skills", "home-media-bot")
PLUGIN = os.path.join("plugins", "media-requester")
DISCORD = "https://discord.com/api/v10"
TELEGRAM = "https://api.telegram.org"
TIMEOUT = 15


class Problem(Exception):
    """Why a setting does not work, in words for the person installing."""


# ------------------------------------------------------------------- testing

def fetch(url, headers=None, form=None, opener=None):
    data = urllib.parse.urlencode(form).encode() if form else None
    request = urllib.request.Request(url, data=data, headers={"Accept": "application/json", **(headers or {})})
    try:
        with (opener.open if opener else urllib.request.urlopen)(request, timeout=TIMEOUT) as resp:
            body = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise Problem("it answered, but refused the key or login") from exc
        raise Problem(f"it answered with HTTP {exc.code}; check the address") from exc
    except (OSError, ValueError) as exc:
        raise Problem(f"cannot be reached ({getattr(exc, 'reason', exc)})") from exc
    try:
        return json.loads(body)
    except ValueError:
        return body


def expect(good, what):
    if not good:
        raise Problem(f"something answered, but it does not look like {what}")


def check_arr(env, name):
    data = fetch(env[f"{name.upper()}_URL"] + "/api/v3/system/status", {"X-Api-Key": env[f"{name.upper()}_API_KEY"]})
    expect(isinstance(data, dict) and data.get("appName") == name, name)
    return f"{name} {data.get('version')}"


def check_seerr(env):
    data = fetch(env["SEERR_URL"] + "/api/v1/auth/me", {"X-Api-Key": env["SEERR_API_KEY"]})
    expect(isinstance(data, dict) and "id" in data, "Seerr")
    return "key accepted"


def check_emby(env):
    data = fetch(env["EMBY_URL"] + "/emby/System/Info", {"X-Emby-Token": env["EMBY_API_KEY"]})
    expect(isinstance(data, dict) and data.get("Version"), "Emby")
    if "jellyfin" in str(data.get("ProductName", "")).lower():
        raise Problem("this is Jellyfin, which the bot does not support")
    return f"Emby {data['Version']}"


def check_maintainerr(env):
    data = fetch(env["MAINTAINERR_URL"] + "/api/collections/overlay-data")
    expect(isinstance(data, list), "Maintainerr")
    return f"{len(data)} collections"


def check_sabnzbd(env):
    data = fetch(env["SABNZBD_URL"] + "/api?" + urllib.parse.urlencode(
        {"mode": "queue", "output": "json", "apikey": env["SABNZBD_API_KEY"]}))
    if not isinstance(data, dict) or not isinstance(data.get("queue"), dict):
        raise Problem("the API key was refused, or this is not SABnzbd")
    return "key accepted"


def check_qbittorrent(env):
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    headers = {}
    if env.get("QBITTORRENT_API_KEY"):
        headers["Authorization"] = f"Bearer {env['QBITTORRENT_API_KEY']}"
    elif env.get("QBITTORRENT_USERNAME"):
        said = fetch(env["QBITTORRENT_URL"] + "/api/v2/auth/login", opener=opener, form={
            "username": env["QBITTORRENT_USERNAME"], "password": env.get("QBITTORRENT_PASSWORD", "")})
        if str(said).strip().lower().startswith("fail"):
            raise Problem("the user name or password was refused")
    data = fetch(env["QBITTORRENT_URL"] + "/api/v2/torrents/info?limit=1", headers, opener=opener)
    expect(isinstance(data, list), "qBittorrent")
    return "login accepted"


def check_dispatcharr(env):
    data = fetch(env["DISPATCHARR_URL"] + "/api/channels/channels/summary/", {"X-API-Key": env["DISPATCHARR_API_KEY"]})
    expect(isinstance(data, (list, dict)), "Dispatcharr")
    return "key accepted"


def check_discord(env):
    headers = {"Authorization": f"Bot {env['DISCORD_BOT_TOKEN']}", "User-Agent": "DiscordBot (media-bot-installer, 1)"}
    app = fetch(DISCORD + "/applications/@me", headers)
    expect(isinstance(app, dict) and "flags" in app, "Discord")
    # Two flags each: one for verified apps, one for small ones.
    missing = [name for name, bits in (("Message Content Intent", 1 << 18 | 1 << 19),
                                       ("Server Members Intent", 1 << 14 | 1 << 15)) if not app["flags"] & bits]
    if missing:
        raise Problem(f"the token works, but turn on {' and '.join(missing)} in the Discord Developer Portal, "
                      "under Bot, or the bot never comes online")
    return f"logged in as {app.get('name')}"


def check_telegram(env):
    base = f"{TELEGRAM}/bot{env['TELEGRAM_BOT_TOKEN']}"
    try:
        me = fetch(base + "/getMe")
    except Problem as exc:
        raise Problem("Telegram refused the bot token") from exc
    try:
        fetch(f"{base}/getChat?chat_id={urllib.parse.quote(env['TELEGRAM_HOME_CHANNEL'])}")
    except Problem as exc:
        raise Problem("the token works, but the bot cannot write to you yet: open it in Telegram, "
                      "press Start, and check your user ID") from exc
    return f"@{me['result'].get('username')} can write to you"


def check_model(env, model, base):
    data = fetch(base + "/models", {"Authorization": f"Bearer {env['MODEL_API_KEY']}"})
    expect(isinstance(data, dict) and isinstance(data.get("data"), list), "an OpenAI-compatible service")
    names = [str(m.get("id")) for m in data["data"] if isinstance(m, dict)]
    if model not in names:
        raise Problem(f"it has no model called {model}. It offers: {', '.join(names[:12]) or 'none'}")
    return f"{model} is available"


# title, variables as (name, prompt, hidden), test, required
APPS = [
    ("Sonarr", [("SONARR_URL", "Address, like http://192.168.1.10:8989", False),
                ("SONARR_API_KEY", "API key (Settings > General)", True)], lambda e: check_arr(e, "Sonarr"), True),
    ("Radarr", [("RADARR_URL", "Address, like http://192.168.1.10:7878", False),
                ("RADARR_API_KEY", "API key (Settings > General)", True)], lambda e: check_arr(e, "Radarr"), True),
    ("Seerr", [("SEERR_URL", "Address, like http://192.168.1.10:5055", False),
               ("SEERR_API_KEY", "API key (Settings > General)", True)], check_seerr, True),
    ("Emby", [("EMBY_URL", "Address, like http://192.168.1.10:8096", False),
              ("EMBY_API_KEY", "API key (Settings > API Keys)", True)], check_emby, True),
    ("Telegram approvals", [("TELEGRAM_BOT_TOKEN", "Bot token from @BotFather", True),
                            ("TELEGRAM_HOME_CHANNEL", "Your numeric user ID (@userinfobot tells you)", False)],
     check_telegram, False),
    ("SABnzbd", [("SABNZBD_URL", "Address, like http://192.168.1.10:8080", False),
                 ("SABNZBD_API_KEY", "API key (Config > General, not the NZB key)", True)], check_sabnzbd, False),
    ("qBittorrent", [("QBITTORRENT_URL", "Address, like http://192.168.1.10:8090", False),
                     ("QBITTORRENT_API_KEY", "API key (5.2 or newer), or Enter to use a login", True),
                     ("QBITTORRENT_USERNAME", "User name", False),
                     ("QBITTORRENT_PASSWORD", "Password", True)], check_qbittorrent, False),
    ("Maintainerr", [("MAINTAINERR_URL", "Address, like http://192.168.1.10:6246", False)], check_maintainerr, False),
    ("Dispatcharr TV guide", [("DISPATCHARR_URL", "Address, like http://192.168.1.10:9191", False),
                              ("DISPATCHARR_API_KEY", "API key of a Standard User (Users > edit > API & XC)", True)],
     check_dispatcharr, False),
]
WHY = {"Telegram approvals": "Without it you approve requests on this machine.",
       "SABnzbd": "Shows live progress.", "qBittorrent": "Shows live progress.",
       "Maintainerr": "Tells when a title was cleaned up.", "Dispatcharr TV guide": "Answers live TV questions."}


# --------------------------------------------------------------------- files

def read_env(path):
    values = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                name, eq, value = line.strip().partition("=")
                if eq and re.fullmatch(r"[A-Z][A-Z0-9_]*", name):
                    values[name] = value.strip().strip("'\"")
    return values


def env_text(template, values):
    """The template with its values filled in; settings it does not know go last."""
    done, out = set(), []
    for line in template.splitlines():
        match = re.match(r"(?:# ?)?([A-Z][A-Z0-9_]*)=", line)
        name = match[1] if match else None
        if name in values and name not in done:
            done.add(name)
            line = f"{name}={quoted(values[name])}" if values[name] or not line.startswith("#") else line
        elif name and not line.startswith("#"):
            done.add(name)
            line = f"{name}="
        out.append(line)
    extra = [f"{n}={quoted(v)}" for n, v in values.items() if n not in done and v]
    return "\n".join(out + (["", "# ---------- Added by you ----------", *extra] if extra else [])) + "\n"


def quoted(value):
    return value if re.fullmatch(r"[A-Za-z0-9_./:@,+-]*", value) else f"'{value}'"


def render(text, values):
    return re.sub(r"\{\{([A-Z_]+)\}\}", lambda m: values[m[1]], text)


def write(path, text, mode=0o644):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    # Created with its final mode, so a key is never readable in between.
    temp = path + ".new"
    if os.path.exists(temp):
        os.unlink(temp)
    with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode), "w", encoding="utf-8") as handle:
        handle.write(text)
    os.replace(temp, path)


def bundled(*parts):
    with open(os.path.join(BUNDLE, *parts), encoding="utf-8") as handle:
        return handle.read()


def back_up(folder):
    names = [n for n in (".env", "config.yaml", "docker-compose.yml", "SOUL.md", SKILL, PLUGIN)
             if os.path.exists(os.path.join(folder, n))]
    if not names:
        return None
    target = os.path.join(folder, "backups", time.strftime("%Y%m%d-%H%M%S"))
    os.makedirs(target, mode=0o700, exist_ok=True)
    for name in names:
        source, copy = os.path.join(folder, name), os.path.join(target, name)
        if os.path.isdir(source):
            shutil.copytree(source, copy, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__"))
        else:
            shutil.copy2(source, copy)
    return target


def install_files(folder, env):
    """The bot's own files. The rendered ones take their names from .env."""
    names = {"BOT_NAME": env.get("MEDIA_BOT_NAME") or "Media Bot", "OWNER": env.get("MEDIA_BOT_OWNER") or "the owner",
             "ADMINS": env.get("MEDIA_BOT_ADMINS") or "the admins"}
    write(os.path.join(folder, "SOUL.md"), render(bundled("SOUL.md"), names))
    # Nothing but the bundle's files belongs in there; extra ones may be the
    # bot's own edits from before these folders were read-only.
    for part in (SKILL, PLUGIN):
        for root, dirs, files in os.walk(os.path.join(folder, part), topdown=False):
            for name in files:
                os.unlink(os.path.join(root, name))
            for name in dirs:
                path = os.path.join(root, name)
                os.unlink(path) if os.path.islink(path) else os.rmdir(path)
    write(os.path.join(folder, SKILL, "SKILL.md"), render(bundled(SKILL, "SKILL.md"), names))
    for part in (os.path.join(SKILL, "scripts"), PLUGIN):
        for name in sorted(os.listdir(os.path.join(BUNDLE, part))):
            if name.endswith((".py", ".yaml")):
                write(os.path.join(folder, part, name), bundled(part, name))


def stack_text(folder, env):
    return render(bundled("docker-compose.yml"), {
        "DATA_DIR": folder, "UID": env.get("HERMES_UID") or "10000", "GID": env.get("HERMES_GID") or "10000"})


def install_stack(folder, env):
    """One source of truth: with Portainer there is no compose file here."""
    path = os.path.join(folder, "docker-compose.yml")
    if env.get("MEDIA_BOT_STACK") == "portainer":
        if os.path.exists(path):
            os.unlink(path)
    else:
        write(path, stack_text(folder, env))


def hand_over(folder):
    """Run as root, the container's own user has to own the folder."""
    if hasattr(os, "getuid") and os.getuid() == 0:
        for root, dirs, files in os.walk(folder):
            for name in [root, *(os.path.join(root, n) for n in dirs + files)]:
                os.chown(name, 10000, 10000, follow_symlinks=False)


# ----------------------------------------------------------------- questions

def ask(prompt, now="", hidden=False, required=False):
    shown = " [saved, Enter keeps it]" if hidden and now else f" [{now}]" if now else ""
    while True:
        answer = (getpass.getpass if hidden else input)(f"  {prompt}{shown}: ").strip()
        if any(c in answer for c in "'\"\\$") or not answer.isprintable():
            print("  Quotes, backslashes and $ cannot be stored. Please use a value without them.")
            continue
        if answer or now or not required:
            return answer or now
        print("  This one is needed.")


def yes(prompt, default):
    answer = input(f"  {prompt} [{'Y/n' if default else 'y/N'}]: ").strip().lower()
    return answer.startswith("y") if answer else default


def clean_url(text):
    """(address, "") or (None, what is wrong with it)."""
    if "://" not in text:
        text = "http://" + text
    try:
        parts = urllib.parse.urlsplit(text)
        host = parts.hostname
    except ValueError:
        host = None
    if not host or parts.scheme not in ("http", "https"):
        return None, "That is not an address. It looks like http://192.168.1.10:8989"
    if host == "localhost" or host == "::1" or host.startswith("127."):
        return None, "Inside Docker that means the bot itself. Use this machine's network address."
    return text.rstrip("/"), ""


def ask_value(name, prompt, hidden, env, required):
    while True:
        value = ask(prompt, env.get(name, ""), hidden, required)
        if not name.endswith("_URL") or not value:
            return value
        address, wrong = clean_url(value)
        if address:
            return address
        print(f"  {wrong}")
        env[name] = ""


def tested(title, test):
    """Run a test and say how it went."""
    try:
        print(f"  OK   {title}: {test()}")
        return True
    except Problem as exc:
        print(f"  FAIL {title}: {exc}")
    except (KeyError, TypeError, AttributeError) as exc:
        print(f"  FAIL {title}: unexpected answer ({type(exc).__name__})")
    return False


def ask_app(app, env):
    title, variables, test, required = app
    print(f"\n{title}" + ("" if required else f" (optional). {WHY.get(title, '')}"))
    names = [v[0] for v in variables]
    if not required and not yes(f"Use {title}?", bool(env.get(names[0]))):
        for name in names:
            env[name] = ""
        return
    while True:
        for name, prompt, hidden in variables:
            if name in ("QBITTORRENT_USERNAME", "QBITTORRENT_PASSWORD") and env.get("QBITTORRENT_API_KEY"):
                env[name] = ""
                continue
            env[name] = ask_value(name, prompt, hidden, env, name not in (
                "QBITTORRENT_API_KEY", "QBITTORRENT_USERNAME", "QBITTORRENT_PASSWORD"))
        if tested(title, lambda: test(env)) or not yes("Try again?", True):
            return


def ask_ids(prompt, now, required):
    while True:
        value = re.sub(r"\s+", "", ask(prompt, now, required=required))
        if not value or re.fullmatch(r"\d{15,22}(,\d{15,22})*", value):
            return value
        print("  IDs are long numbers, separated by commas.")


def questions(env, folder, first):
    print("\nNames")
    env["MEDIA_BOT_NAME"] = ask("What should the bot call itself?", env.get("MEDIA_BOT_NAME") or "Media Bot")
    env["MEDIA_BOT_OWNER"] = ask("Whose servers are these? Users see this name", env.get("MEDIA_BOT_OWNER", ""), required=True)
    env["MEDIA_BOT_ADMINS"] = ask("Who approves? Fills in: I've sent a request for approval to ...",
                                  env.get("MEDIA_BOT_ADMINS") or "the admins")
    zone = env.get("MEDIA_BOT_TIMEZONE") or local_zone()
    while True:
        zone = ask("Time zone", zone, required=True)
        if known_zone(zone):
            break
        print("  Use a name like America/New_York or Europe/London.")
        zone = ""
    env["MEDIA_BOT_TIMEZONE"] = zone

    print("\nDiscord")
    while True:
        env["DISCORD_BOT_TOKEN"] = ask("Bot token", env.get("DISCORD_BOT_TOKEN", ""), hidden=True, required=True)
        if tested("Discord", lambda: check_discord(env)) or not yes("Try again?", True):
            break
    known = env.get("DISCORD_ALLOWED_USERS", "")
    owner = ask_ids("Your own Discord user ID", known.split(",")[0], True).split(",")[0]
    others = ask_ids("Other people's user IDs, comma-separated (Enter for none)", ",".join(known.split(",")[1:]), False)
    env["DISCORD_ALLOWED_USERS"] = ",".join(dict.fromkeys([owner, *filter(None, others.split(","))]))
    env["DISCORD_ALLOWED_ROLES"] = ask_ids("Or a role ID that may use the bot (Enter for none)",
                                           env.get("DISCORD_ALLOWED_ROLES", ""), False)
    env["DISCORD_ALLOWED_CHANNELS"] = ask("Channels it may answer in, IDs or #names, comma-separated (Enter for all)",
                                          env.get("DISCORD_ALLOWED_CHANNELS", ""))

    config = None
    if first or yes("Change the AI model? This writes config.yaml again", False):
        print("\nAI model: any OpenAI-compatible service. It must support tool calls and 64,000 tokens of context.")
        while True:
            base = ask_value("MODEL_URL", "Address, like https://openrouter.ai/api/v1 or http://192.168.1.10:11434/v1",
                             False, {}, True)
            env["MODEL_API_KEY"] = ask("API key (Enter if it needs none)", env.get("MODEL_API_KEY", ""), hidden=True) or "none"
            model = ask("Model name, exactly as the service lists it", required=True)
            if tested("Model", lambda: check_model(env, model, base)) or not yes("Try again?", True):
                break
        config = render(bundled("config.yaml"), {"MODEL": json.dumps(model), "MODEL_BASE_URL": json.dumps(base),
                                                 "OWNER_DISCORD_ID": owner})
    for app in APPS:
        ask_app(app, env)
    print("\nDocker")
    env["MEDIA_BOT_STACK"] = "portainer" if yes("Will you run it as a Portainer stack?",
                                                env.get("MEDIA_BOT_STACK") == "portainer") else "compose"
    env["TELEGRAM_ALLOWED_USERS"] = env.get("TELEGRAM_HOME_CHANNEL", "")
    return config


def local_zone():
    target = os.path.realpath("/etc/localtime")
    name = target.split("zoneinfo/", 1)[1] if "zoneinfo/" in target else ""
    return name if known_zone(name) else ""


def known_zone(name):
    import zoneinfo
    try:
        zoneinfo.ZoneInfo(name)
        return bool(name)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError, OSError):
        return False


# ------------------------------------------------------------------ commands

def saved_model(folder):
    """(model, address) as this installer wrote them, or None after hand edits."""
    try:
        with open(os.path.join(folder, "config.yaml"), encoding="utf-8") as handle:
            text = handle.read()
        return tuple(json.loads(re.search(rf"^  {name}: (\".*\")$", text, re.M)[1]) for name in ("default", "base_url"))
    except (OSError, TypeError, ValueError):
        return None


def check_all(env, folder):
    good = tested("Discord", lambda: check_discord(env))
    model = saved_model(folder)
    if model:
        good = tested("Model", lambda: check_model(env, *model)) and good
    else:
        print("  --   Model: config.yaml was edited by hand, not tested")
    for title, variables, test, required in APPS:
        if required or env.get(variables[0][0]):
            good = tested(title, lambda: test(env)) and good
        else:
            print(f"  --   {title}: not set up")
    return good


def main(argv=None):
    parser = argparse.ArgumentParser(description="Set up the media bot.")
    parser.add_argument("--dir", default="~/media-bot", help="where the bot lives (default: ~/media-bot)")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--check", action="store_true", help="test the saved settings, change nothing")
    group.add_argument("--compose", action="store_true", help="print the stack, to paste into Portainer")
    group.add_argument("--update", action="store_true", help="install new bot files, keep the settings")
    args = parser.parse_args(argv)
    folder = os.path.abspath(os.path.expanduser(args.dir))
    env_path = os.path.join(folder, ".env")
    env = read_env(env_path)
    if (args.check or args.update or args.compose) and not env:
        print(f"No settings found in {folder}. Run install.py without options first, or pass --dir.")
        return 1
    if args.check:
        return 0 if check_all(env, folder) else 1
    if args.compose:
        print(stack_text(folder, env), end="")
        return 0
    if args.update:
        saved = back_up(folder)
        install_files(folder, env)
        install_stack(folder, env)
        hand_over(folder)
        print(f"Updated {folder}. The previous files are in {saved}")
        if env.get("MEDIA_BOT_STACK") == "portainer":
            print("Now restart media-bot. If the changelog says the stack changed, paste --compose into Portainer again.")
        else:
            print(f"Now run: cd {folder} && docker compose up -d --force-recreate")
        return 0

    print(f"Setting up the media bot in {folder}\nNothing is written until the end. Ctrl+C stops at any time.")
    config_path = os.path.join(folder, "config.yaml")
    config = questions(env, folder, not os.path.exists(config_path))
    root = not hasattr(os, "getuid") or os.getuid() == 0
    env.update(HERMES_UID="10000" if root else str(os.getuid()), HERMES_GID="10000" if root else str(os.getgid()))
    os.makedirs(folder, mode=0o700, exist_ok=True)
    saved = back_up(folder)
    write(env_path, env_text(bundled(".env.example"), env), 0o600)
    if config:
        write(config_path, config)
    install_files(folder, env)
    install_stack(folder, env)
    hand_over(folder)
    print(f"\nWritten to {folder}." + (f" The previous files are in {saved}" if saved else ""))
    if env["MEDIA_BOT_STACK"] == "portainer":
        print(f"\nPrint the stack:\n  python3 install.py --compose --dir {folder}\nIn Portainer: Stacks > Add stack, "
              "name it discord-media-bot, paste it, Deploy. After changing settings, restart media-bot there.")
    else:
        print(f"\nStart the bot, now and after every change:\n  cd {folder} && docker compose up -d --force-recreate")
    print("Then say help to it in Discord. If it stays offline: docker logs media-bot")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (KeyboardInterrupt, EOFError):
        print("\nStopped. Nothing was written.")
        sys.exit(130)
