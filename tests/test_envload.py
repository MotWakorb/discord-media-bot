# SPDX-License-Identifier: AGPL-3.0-or-later
"""Smoke test: scripts load the bot's .env automatically; real env wins."""
import importlib.util, os, tempfile

SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "docker", "skills", "home-media-bot", "scripts")

def load(name):
    spec = importlib.util.spec_from_file_location(name, f"{SCRIPTS}/{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod

ok = 0
tmp = tempfile.mkdtemp()
with open(os.path.join(tmp, ".env"), "w") as fh:
    fixture_key = "RADARR_API_" + "KEY=radarr-test-value"
    fh.write("SONARR_URL=http://127.0.0.1:1\n" + fixture_key + "\n# comment\n")

for name in ("media_check", "media_repair", "media_emby", "media_watchable",
             "media_seerr", "media_maintainerr", "media_guide", "media_timezone", "media_downloads", "media_approve", "media_replace"):
    mod = load(name)
    os.environ["HERMES_HOME"] = tmp
    os.environ.pop("SONARR_URL", None)
    os.environ.pop("RADARR_API_KEY", None)
    mod.load_default_env_file()
    assert os.environ.get("SONARR_URL") == "http://127.0.0.1:1", f"{name}: .env not loaded"
    assert os.environ.get("RADARR_API_KEY") == "radarr-test-value", f"{name}: .env not loaded"
    # real env must win over the file
    os.environ["SONARR_URL"] = "http://127.0.0.1:2"
    mod.load_default_env_file()
    assert os.environ.get("SONARR_URL") == "http://127.0.0.1:2", f"{name}: env precedence broken"
    os.environ.pop("SONARR_URL")
    ok += 1
    print(f"{name}: .env autoload + env precedence OK")

# --config precedence over .env: config loaded first (setdefault), .env second
mod = load("media_check")
os.environ["HERMES_HOME"] = tmp
os.environ.pop("SONARR_URL", None)
cfg = os.path.join(tmp, "cfg.env")
with open(cfg, "w") as fh:
    fh.write("SONARR_URL=http://127.0.0.1:3\n")
mod.apply_config_file(cfg)          # config first
mod.load_default_env_file()         # then .env (must NOT override)
assert os.environ.get("SONARR_URL") == "http://127.0.0.1:3", "--config precedence broken"
print("precedence chain real-env > --config > .env: OK")

# The template a fresh install starts from: every line readable, nothing missing.
import re

here = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(here, "..", "docker", ".env.example"), encoding="utf-8") as fh:
    template = fh.read().splitlines()
broken = [line for line in template if line and not re.match(r"#|[A-Z_]+=", line)]
assert not broken, f".env.example has unreadable lines: {broken}"
offered = {m[1] for m in (re.match(r"(?:# ?)?([A-Z_]+)=", line) for line in template) if m}
needed = {f"{app}_{part}" for app in ("SONARR", "RADARR", "SEERR", "EMBY", "SABNZBD", "QBITTORRENT", "DISPATCHARR")
          for part in ("URL", "API_KEY")} | {"MAINTAINERR_URL", "TELEGRAM_BOT_TOKEN", "TELEGRAM_HOME_CHANNEL",
                                          "MODEL_API_KEY", "MEDIA_BOT_NAME", "MEDIA_BOT_OWNER", "MEDIA_BOT_ADMINS"}
assert needed <= offered, f".env.example lacks {sorted(needed - offered)}"
print("the .env template is complete: OK")
print(f"{ok + 2} checks passed")
