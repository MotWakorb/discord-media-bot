#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""home-media-bot MCP server.

Exposes the guarded media scripts (media_check.py / media_repair.py /
media_emby.py / media_watchable.py) as MCP tools. This is the ONLY way the locked-down Discord
bot can reach Sonarr, Radarr, or Emby: the Discord session has no
terminal/web/browser/file tools, so it
cannot run the scripts itself or call the APIs directly — it can only call
the tools defined here.

Security model (enforced in code, not in prompts):
  * read-only ....... queue, status, available, missing, emby, watchable
  * unstick ......... retry          users may run it; a quality DOWNGRADE is
                                     HELD for owner approval instead of running
  * removal ......... request_remove ALWAYS held for owner approval; it never
                                     deletes anything by itself
  * non-destructive . search, rescan, emby_rescan — emby_rescan forces an
                                     Emby library scan and, if the title
                                     still has not appeared afterwards,
                                     alerts the owner on Telegram
  * import .......... request_import ALWAYS held for owner approval too
  * replace ......... request_replacement ALWAYS held for owner approval too
  * There is deliberately NO approve/deny tool here. Approval happens
    out-of-band, by the owner only: the buttons on his Telegram card
    (media_approve.py, started by the media-requester plugin), or on the box
        media_repair.py pending --approve <key>
    so the model can never grant itself an approval.

Only the Python standard library and the `mcp` SDK are used.
"""
import os
import shutil
import subprocess
import sys

from mcp.server.mcpserver import MCPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import media_check  # noqa: E402
import media_timezone  # noqa: E402

media_check.load_default_env_file()


def _setting(name, default):
    return " ".join(os.environ.get(name, "").split()) or default


# Set by install.py. ADMINS is who approves, as users should read it.
ADMINS = _setting("MEDIA_BOT_ADMINS", "the admins")
OWNER = _setting("MEDIA_BOT_OWNER", "the owner")
# The AGPL asks a modified bot to offer its users its own source: point this at yours.
SOURCE_URL = _setting("MEDIA_BOT_SOURCE_URL", "https://github.com/MotWakorb/discord-media-bot")
REPAIR = os.path.join(HERE, "media_repair.py")
CHECK = os.path.join(HERE, "media_check.py")
EMBY = os.path.join(HERE, "media_emby.py")
WATCHABLE = os.path.join(HERE, "media_watchable.py")
SEERR = os.path.join(HERE, "media_seerr.py")
GUIDE = os.path.join(HERE, "media_guide.py")
DOWNLOADS = os.path.join(HERE, "media_downloads.py")
APPROVE = os.path.join(HERE, "media_approve.py")
REPLACE = os.path.join(HERE, "media_replace.py")
TIMEZONE = os.path.join(HERE, "media_timezone.py")
PY = sys.executable or "python3"

# media_repair.py exit codes: 0 ok, 1 API/target error, 2 refused by a
# guardrail, 3 held for owner approval, 4 Emby rescan ran but the title
# did not appear (the emby_rescan tool turns that into the owner alert).
HELD = 3
RESCAN_MISS = 4
SUBPROCESS_TIMEOUT = 100
# emby-rescan waits (default 180s) for the title to appear before exiting;
# the subprocess needs the wait plus slack.
RESCAN_SUBPROCESS_TIMEOUT = 420
# media_watchable.py prints this marker when a title is downloaded but
# missing from Emby; the watchable tool greps for it to ping the owner.
DRIFT_MARK = "NOT on Emby"
# How the download scripts report a movie without a file.
NO_FILE = "no file on the server"
# media_seerr.py, media_guide.py: nothing found under that name.
NOT_IN_LIBRARY = "is not requested and not available"
NO_AIRING = "is not in the TV guide"
NO_EXACT_SHOW = "No show is titled exactly"
NO_CHANNEL = "No channel or channel group matches"

# The gateway gives MCP subprocesses a FILTERED environment (PATH/HOME/...
# only), so `hermes` may not be on PATH. Resolve it from known locations.
HERMES_CANDIDATES = (
    "hermes",
    "/opt/hermes/bin/hermes",
    "/opt/hermes/.venv/bin/hermes",
    "/usr/local/bin/hermes",
)
_hermes_path = None
_hermes_resolved = False


def _run(script, args, timeout=SUBPROCESS_TIMEOUT):
    """Run a media script; return (exit_code, combined_output)."""
    try:
        proc = subprocess.run([PY, script, *args], capture_output=True,
                              text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 1, "the media server did not respond in time — try again shortly"
    except Exception as exc:  # never crash a tool on a local error
        return 1, f"could not run the media tool: {exc}"
    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    combined = "\n".join(part for part in (out, err) if part)
    return proc.returncode, combined


def _pending_key(output):
    """Pull the pending-request key out of a held action's output."""
    for line in output.splitlines():
        line = line.strip()
        if line.startswith("pending-request:"):
            return line.split(":", 1)[1].strip()
    return ""


def _find_hermes():
    """Resolve the hermes CLI once. Returns an executable path or None."""
    global _hermes_path, _hermes_resolved
    if not _hermes_resolved:
        _hermes_resolved = True
        for cand in HERMES_CANDIDATES:
            if os.sep in cand:
                if os.path.isfile(cand) and os.access(cand, os.X_OK):
                    _hermes_path = cand
                    break
            else:
                found = shutil.which(cand)
                if found:
                    _hermes_path = found
                    break
    return _hermes_path


def _notify_owner(message):
    """Best-effort Telegram ping to the owner. Never raises, never blocks the
    tool: the hold is already recorded, so a failed ping degrades delivery but
    never security."""
    hermes = _find_hermes()
    if not hermes:
        print("[media-mcp] owner ping skipped: hermes CLI not found",
              file=sys.stderr)
        return
    try:
        proc = subprocess.run([hermes, "send", "--to", "telegram", message],
                              capture_output=True, text=True, timeout=45)
        if proc.returncode != 0:
            print(f"[media-mcp] owner ping failed: {proc.stderr.strip()}",
                  file=sys.stderr)
    except Exception as exc:  # noqa: BLE001
        print(f"[media-mcp] owner ping error: {exc}", file=sys.stderr)


def _ask_owner(key, message):
    """Send the approval card with buttons; without Telegram buttons, the
    plain message and the command to run on the box."""
    code, out = _run(APPROVE, ["card", key], timeout=30)
    if code != 0:
        print(f"[media-mcp] approval card failed: {out}", file=sys.stderr)
        _notify_owner(f"{message} To approve on the box: docker exec media-bot "
                      f"{PY} {REPAIR} pending --approve {key}")


# What the user hears about a held request. How the approval reaches the owner
# is nobody else's business, so no tool text for the model mentions it.
SENT = f"I've sent a request for approval to {ADMINS}."
TELL = f'End your reply with exactly: "{SENT}" Say nothing about how it is sent or to whom else.'
WAITING = ("Already requested earlier and still waiting for approval, so no second request was sent. "
           'Tell the user exactly: "There is already a request for this one, '
           'and it is still waiting for approval."')


def _with_removals(out, title):
    """Correct a download-only answer for titles that were cleaned up.

    The download scripts only see a missing file, which reads as "still
    coming". The model does not reliably pick the right tool for a question,
    so every single-title tool has to tell removed from not downloaded.
    """
    if NO_FILE not in out and "episodes" not in out:
        return out
    code, full = _run(SEERR, ["status", title])
    if code != 0:
        return out
    if NO_FILE in out:
        return full
    removed = [line for line in full.splitlines()
               if line.strip().startswith(("Removed", "Download:"))]
    # With several titles a bare "Removed" or "Download" line would not say which.
    if removed and full.count("\n- ") + full.startswith("- ") == 1:
        return "\n".join([out, *removed])
    return out


def _actor_args(requester):
    return ["--actor", str(requester)] if requester else []


server = MCPServer(
    "media",
    title="Home media queue",
    description="Check and repair the home Sonarr (TV) and Radarr (movies) "
                "download queue, look up the Emby library, and search the "
                "live TV guide.",
)


# What `help` prints. One entry per thing a user can ask for:
# (what it does, example, the tools behind it). A test fails when a tool is in
# no entry, so a new feature cannot ship without its help line. Examples that
# would act on something use <title>, so copying one does nothing by accident.
HELP = (
    ("tv", "📡 Live TV", ("guide", "channel", "sports", "game", "live", "time", "timezone"), (
        ("When a show is on, and on which channel", "What time is Jeopardy on?", ("tv_guide",)),
        ("Find a game by team", "When do the Kings play?", ("tv_guide",)),
        ("Look up a channel, its number and group", "Do we have Red Zone?", ("tv_channel",)),
        ("List a network's stations", "What channels are FOX affiliates?", ("tv_channel",)),
        ("See TV times in your own time zone", "Set my time zone to Eastern", ("timezone",)),
    )),
    ("library", "🎬 Movies & shows", ("movie", "show", "emby", "request", "available", "watch"), (
        ("Whether it is requested, downloaded or on Emby", "Is Rounders available?", ("available",)),
        ("When something was removed", "When was Rounders removed?", ("available",)),
        ("Browse titles, seasons and episodes", "What seasons of Entourage do we have?", ("library",)),
        ("Whether it is ready to watch", "Is Entourage ready to watch?", ("watchable",)),
        ("Where it is on Emby", "Where do I find Entourage on Emby?", ("emby",)),
    )),
    ("downloads", "⬇️ Downloads", ("queue", "stuck", "missing", "retry", "search"), (
        ("What is downloading", "What's downloading right now?", ("queue",)),
        ("What is stuck, and why", "Is anything stuck?", ("queue",)),
        ("How one download is doing", "What's the download status of Severance?", ("status",)),
        ("What is missing", "What are we missing?", ("missing",)),
        ("Retry a stuck download", "Retry <title>", ("retry",)),
        ("Search again for something missing", "Search for <title>", ("search",)),
    )),
    ("fixes", "🔧 Fixes", ("fix", "wrong", "replace", "rescan", "remove", "approval", "pending"), (
        ("Wrong episode or bad video (an admin approves it)",
         "<title> S01E02 is the wrong episode", ("request_replacement",)),
        ("Downloaded but not on Emby", "Rescan Emby for <title>", ("emby_rescan",)),
        ("Downloaded but not picked up", "Rescan the folder for <title>", ("rescan",)),
        ("Downloaded but stuck (an admin approves it)", "Import <title>", ("request_import",)),
        ("Take a bad download out of the queue (an admin approves it)",
         "Remove the <title> download", ("request_remove",)),
        ("What is waiting for approval", "What's waiting for approval?", ("pending",)),
    )),
)


def help_text(topic=""):
    """The help message, whole or for one topic. Discord allows 2,000
    characters per message; the whole text stays under that."""
    words = set(str(topic or "").casefold().replace("&", " ").split())
    words |= {w[:-1] for w in words if w.endswith("s")}
    # The guide is optional: no examples for what is not set up.
    sections = [section for section in HELP
                if section[0] != "tv" or os.environ.get("DISPATCHARR_URL", "").strip()]
    chosen = [section for section in sections
              if words & {section[0], section[0].rstrip("s"), *section[2]}]
    lines = [] if chosen else ["**Here's what I can do.** Just @ me and ask!"]
    for _key, heading, _aliases, entries in chosen or sections:
        lines.append(f"\n**{heading}**")
        lines += [f"- {what}: *{example}*" for what, example, _tools in entries]
    if not chosen:
        if sections == list(HELP):
            lines.append(f"\nTV times are in {media_timezone.default_name()} time unless you set your own zone.")
        lines.append(f"\nNew requests go through the request site as usual. My source code: <{SOURCE_URL}>")
    return "\n".join(lines).strip()


@server.tool(
    name="help",
    description="What this bot can do, with example questions. Use for "
                "'help', 'what can you do?', 'how do I use this?' and "
                "'what can I ask?'. topic is optional: tv, library, downloads "
                "or fixes. Post the result exactly as returned.",
)
def help_tool(topic: str = "") -> str:
    return help_text(topic)


@server.tool(
    name="queue",
    description="Everything downloading or waiting right now, live: percent "
                "done, time left, or why it is waiting (its turn, paused, "
                "stalled, unpacking), plus what failed or is stuck after "
                "downloading, each with the reason. "
                "Use for 'what is downloading?', 'is anything stuck?' and "
                "'are downloads paused?'. For ONE title ('is X downloading?') "
                "use available instead. Read-only.",
)
def queue() -> str:
    code, out = _run(DOWNLOADS, ["queue"])
    if code != 0:
        return f"queue lookup failed: {out}"
    return out


@server.tool(
    name="status",
    description="Look up the download status of one specific series or movie "
                "by name (is it queued, downloading, imported, missing?). "
                "Series results include a per-season episode breakdown "
                "(episodes with files per season). Read-only. For 'is X "
                "available?' questions use the available tool instead.",
)
def status(title: str) -> str:
    code, out = _run(CHECK, ["status", title])
    if code != 0:
        return f"status lookup failed: {out}"
    return _with_removals(out, title)


@server.tool(
    name="available",
    description="Is ONE title requested or available? The default tool for "
                "'is X requested?', 'is X available?', 'do you have X?' and "
                "'what happened to my X request?', for 'is X downloading?' and "
                "'how long until X is done?', 'why is X stuck?', 'why did X "
                "fail?', and for 'was X deleted?' "
                "or 'when was X removed?'. Checks requests, the live "
                "download queue, Emby and removals together and returns one verdict, the facts "
                "behind it, the removal date, and any mismatch. Read-only: "
                "it never creates or approves requests.",
)
def available(query: str) -> str:
    code, out = _run(SEERR, ["status", query])
    if code != 0:
        return f"availability lookup failed: {out}"
    # "Do you have ESPN?" sounds like a library question but means a channel.
    if NOT_IN_LIBRARY in out:
        code, channel = _run(GUIDE, ["channel", "--exact", "--", query])
        if code == 0 and channel:
            return f"There is a live TV channel by that name:\n{channel}"
    return out


@server.tool(
    name="tv_guide",
    description="When is a show, movie or game on live TV, and on which "
                "channel? Use for 'what time is X on?', 'what channel is X "
                "on?', 'when is the next X?' and 'is X on tonight?'. title is "
                "the show, movie, team or league. day is the day the user "
                "asked about: today, tonight, tomorrow, a weekday or "
                "YYYY-MM-DD; pass any when they named no day. 'What games "
                "are on today?' needs day=today. Leave asker empty: it is "
                "filled in for you, and times come back in that person's "
                "time zone. Read-only. Not for "
                "whether we have X in the library: use available for that.",
)
def tv_guide(title: str, day: str, asker: str = "") -> str:
    # day is required on purpose: left optional, the model skipped it and
    # presented tomorrow's games as today's.
    # One --opt=value argument each, so a leading dash stays data.
    code, out = _run(GUIDE, ["find", f"--day={day}", f"--user={asker}", "--", title])
    if code != 0:
        return f"TV guide lookup failed: {out}"
    if NO_AIRING in out or NO_EXACT_SHOW in out:
        code, channel = _run(GUIDE, ["channel", "--exact", "--", title])
        if code == 0 and channel:
            return f"There is a live TV channel by that name:\n{channel}\n{out}"
    return out


@server.tool(
    name="timezone",
    description="Set, show or clear the asking user's own time zone for TV "
                "times. Use for 'set my time zone to Eastern', 'I'm in "
                "Denver', 'what is my time zone?' and 'reset my time zone'. "
                "zone is what they said (Eastern, PST, America/New_York); "
                "for a city, pass the IANA zone it is in. Pass show to look "
                "it up, reset to clear it. Leave asker empty: it is filled "
                "in for you. Only ever changes the asker's own setting.",
)
def timezone(zone: str, asker: str = "") -> str:
    word = zone.strip().casefold()
    if word in ("show", "reset"):
        args = [word, f"--user={asker}"]
    else:
        args = ["set", f"--user={asker}", "--", zone]
    return _run(TIMEZONE, args)[1]


@server.tool(
    name="tv_channel",
    description="Look up a live TV CHANNEL: does it exist, what number is "
                "it, and which channel group is it in? Use for 'do we have "
                "ESPN?', 'what channel is ESPN?', 'what is channel 247?', "
                "'what group is X in?' and 'which channels are in the X "
                "group?', and for networks: 'which channels are ABC "
                "affiliates?'. query is a channel name, number, group or "
                "network name. "
                "Read-only. For when a show is on, use tv_guide.",
)
def tv_channel(query: str) -> str:
    code, out = _run(GUIDE, ["channel", "--", query])
    if code != 0:
        return f"channel lookup failed: {out}"
    # "What channel is Jeopardy?" names a show, not a channel.
    if NO_CHANNEL in out:
        code, airings = _run(GUIDE, ["find", "--day=", "--", query])
        if code == 0 and NO_AIRING not in airings:
            return f"{out}\nThere is a show by that name:\n{airings}"
    return out


@server.tool(
    name="library",
    description="List library contents: 'what X titles do you have?' and "
                "'which seasons or episodes of X do you have?'. Matches "
                "fuzzily (franchise and alternate titles included); series "
                "results include a per-season episode breakdown. For 'is X "
                "available?' or 'do you have X?' use the available tool. "
                "Read-only — never starts a download.",
)
def library(query: str) -> str:
    code, out = _run(CHECK, ["available", query])
    if code == 0:
        return out if out else f"No library titles match “{query}”."
    return f"library lookup failed: {out}"


@server.tool(
    name="missing",
    description="Count how many monitored items are missing a file "
                "(missing episodes/movies) on Sonarr/Radarr. Read-only. Use "
                "when someone asks what they are missing or how complete "
                "their library is.",
)
def missing() -> str:
    code, out = _run(CHECK, ["missing"])
    if code != 0:
        return f"missing lookup failed: {out}"
    return out if out else "nothing is missing"


@server.tool(
    name="emby",
    description="Find a title in the home Emby library — use for 'is X "
                "watchable on Emby?', 'where do I find X on Emby?', 'which "
                "section is X in?' and 'does Emby have the specials for X?' "
                "questions. Reports Emby placement in UI terms (section, "
                "series with year, seasons including Specials) — never file "
                "paths. Read-only. Questions about availability or download "
                "status ('do you have X?', 'is it downloaded?') belong to "
                "the available or status tools instead.",
)
def emby(query: str) -> str:
    code, out = _run(EMBY, ["lookup", query])
    if code != 0:
        return f"emby lookup failed: {out}"
    return out if out else "no Emby results"


@server.tool(
    name="watchable",
    description="Check whether a title is READY TO WATCH on both sides: "
                "downloaded on Sonarr/Radarr AND present in the Emby "
                "library. Use for 'is X ready to watch?', 'hows X coming?', "
                "'is X done yet?' questions. Per title it reports: ready "
                "(both sides), not fully downloaded yet, downloaded but "
                "NOT on Emby (sync drift — the owner is notified), or on "
                "Emby only. Read-only. Report facts only: never claim "
                "'ready to watch' from the download side alone, and never "
                "call missing files 'downloading' — only the queue shows "
                "an active download.",
)
def watchable(query: str, requester: str = "") -> str:
    code, out = _run(WATCHABLE, ["check", query])
    if code != 0:
        return f"watchable check failed: {out}"
    out = _with_removals(out, query)
    if DRIFT_MARK in out:
        who = f" (asked by {requester})" if requester else ""
        _notify_owner(
            f"Emby sync drift{who}: '{query}' is downloaded on the servers "
            f"but missing from the Emby library — Emby may need a library "
            f"scan.")
    return out if out else "nothing found"


@server.tool(
    name="retry",
    description="Unstick a queued download: cancels the current attempt and "
                "starts a replacement search. This is the self-service fix for "
                "a stuck or failed item — accept a queue id or plain title. "
                "NOTE: if the replacement release would be a quality DOWNGRADE "
                "of what is already imported, it is held for owner approval "
                "instead of running; say so and stop.",
)
def retry(target: str, requester: str = "", service: str = "") -> str:
    args = ["retry", target, "--yes"] + _actor_args(requester)
    if service:
        args += ["--service", service]
    code, out = _run(REPAIR, args)
    if code == HELD:
        key = _pending_key(out)
        _ask_owner(key, f"Media approval: a retry of '{target}' would be a "
                        f"quality downgrade, so it was held (ref: {key}).")
        return (f"HELD for owner approval — this retry would be a quality "
                f"downgrade, so nothing was changed. Reference: {key}. Say "
                f"in one short sentence that it would be lower quality. {TELL}")
    if code == 0:
        return out
    return f"retry did not complete: {out}"


@server.tool(
    name="request_remove",
    description="File a request to REMOVE a queue item. This NEVER deletes "
                "anything directly — every removal requires owner approval, so "
                "this only records the request and notifies the owner. Use it "
                "only when an item genuinely should be removed (for example a "
                "completed lower-quality duplicate). To simply unstick an item, "
                "use retry instead. Do not offer this as an alternative to "
                "retry.",
)
def request_remove(target: str, requester: str = "", service: str = "",
                   keep_download: bool = False, blocklist: bool = False) -> str:
    args = ["remove", target, "--yes"] + _actor_args(requester)
    if service:
        args += ["--service", service]
    if keep_download:
        args.append("--keep-download")
    if blocklist:
        args.append("--blocklist")
    code, out = _run(REPAIR, args)
    if code == HELD:
        key = _pending_key(out)
        who = f" requested by {requester}" if requester else ""
        _ask_owner(key, f"Media approval: removal of '{target}'{who} was "
                        f"requested, so it was held (ref: {key}). Nothing was deleted.")
        return (f"HELD for owner approval — removals always require the "
                f"owner's OK, so nothing was deleted. Reference: {key}. {TELL}")
    if code == 0:
        return out
    return f"remove request did not complete: {out}"


@server.tool(
    name="request_import",
    description="Ask the owner to approve importing a title that finished "
                "downloading but is stuck before the library. Use when "
                "someone says 'import X', 'approve X', 'add X anyway' or "
                "'fix the import of X' about such a stuck download. title is "
                "a movie, a show (all its stuck episodes) or one episode "
                "('Severance S02E01'). This NEVER imports by itself: it "
                "checks the files, records the request and sends the owner "
                "an approval request.",
)
def request_import(title: str, requester: str = "") -> str:
    code, out = _run(REPAIR, ["import", *_actor_args(requester), "--", title])
    if code != HELD:
        return f"import request was not filed: {out}"
    key = _pending_key(out)
    if out.startswith("already-pending:"):
        return WAITING
    _ask_owner(key, f"Media approval: an import of '{title}' was requested (ref: {key}).")
    return (f"HELD for owner approval. {out.splitlines()[0]}. Nothing was "
            f"imported yet. Tell the user why it was stuck, in one short "
            f"sentence. {TELL}")


@server.tool(
    name="request_replacement",
    description="A video that IS in the library is wrong or broken: get a "
                "different release of it. Use for 'X is the wrong episode', "
                "'X plays a different movie', 'the audio is out of sync on "
                "X', 'X is in the wrong language', 'X won't play', "
                "'re-download X' and 'still wrong, try another one'. title "
                "is a movie, or a show WITH season and episode ('Roseanne "
                "S07E22'); ask for the episode if they did not say it. "
                "problem is what is wrong, in the user's words. Picks a "
                "release that was not tried before and asks the owner for "
                "approval; NEVER deletes or downloads by itself. Can take a "
                "minute. Not for a download that is stuck: use retry or "
                "request_import.",
)
def request_replacement(title: str, problem: str, requester: str = "") -> str:
    code, out = _run(REPLACE, ["request", *_actor_args(requester), f"--problem={problem}", "--", title])
    if code != HELD:
        return f"no replacement was requested: {out}"
    key = _pending_key(out)
    if out.startswith("already-pending:"):
        return WAITING
    _ask_owner(key, f"Media approval: a replacement for '{title}' was requested (ref: {key}).")
    return (f"HELD for owner approval. {out.splitlines()[0]}. Nothing was "
            f"changed yet. Tell the user that a different release was found, "
            f"and whether it is a guess, in one short sentence. {TELL}")


@server.tool(
    name="search",
    description="Trigger a fresh search for a series or movie by name. "
                "Non-destructive. Use when content is missing and should be "
                "re-searched. This does NOT check availability — it starts a "
                "download search; for 'do you have X?' use the available "
                "tool.",
)
def search(title: str, service: str = "both", requester: str = "") -> str:
    args = ["search", *title.split()] + _actor_args(requester)
    if service and service != "both":
        args += ["--service", service]
    code, out = _run(REPAIR, args)
    if code == 0:
        return out
    return f"search did not complete: {out}"


@server.tool(
    name="rescan",
    description="Rescan a series or movie's folder so Sonarr/Radarr re-import "
                "files that are already downloaded. Non-destructive.",
)
def rescan(title: str, service: str = "both", requester: str = "") -> str:
    args = ["rescan", *title.split()] + _actor_args(requester)
    if service and service != "both":
        args += ["--service", service]
    code, out = _run(REPAIR, args)
    if code == 0:
        return out
    return f"rescan did not complete: {out}"


@server.tool(
    name="emby_rescan",
    description="Force a rescan of the Emby library so a downloaded title "
                "that Emby has not picked up yet shows up. Use when the "
                "watchable check reports a title as downloaded but missing "
                "on Emby and the user agrees to a rescan, or when the user "
                "directly asks for an Emby rescan. Non-destructive. Reports "
                "whether the title appeared; when it did not, the owner is "
                "notified.",
)
def emby_rescan(title: str, requester: str = "") -> str:
    args = ["emby-rescan", *title.split()] + _actor_args(requester)
    code, out = _run(REPAIR, args, timeout=RESCAN_SUBPROCESS_TIMEOUT)
    if code == RESCAN_MISS:
        who = f" requested by {requester}" if requester else ""
        _notify_owner(
            f"Emby rescan alert{who}: '{title}' — a forced library rescan ran "
            f"but the title is still missing from the Emby library afterwards. "
            f"It may need a manual look.")
        return (f"The rescan ran, but '{title}' is still not on Emby. The "
                f"owner has been notified. Relay in one line that it did not "
                f"appear yet and that {OWNER} has been alerted.")
    if code == 0:
        return out
    return f"emby rescan did not complete: {out}"


@server.tool(
    name="pending",
    description="List the media requests currently held for owner approval. "
                "Read-only. The owner approves or denies them on the box; this "
                "tool only reports status.",
)
def pending() -> str:
    code, out = _run(REPAIR, ["pending"])
    return out if out else "no pending approval requests"


if __name__ == "__main__":
    # Replacements that were on their way when the bot stopped.
    subprocess.Popen([PY, REPLACE, "follow"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)
    server.run(transport="stdio")