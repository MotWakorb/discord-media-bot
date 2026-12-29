#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for media_mcp_server.py — the MCP guardrail wiring layer.

Covers what the MCP server guarantees BEFORE anything reaches Sonarr/Radarr:
  * exactly 19 tools are registered (no approve/deny tool exists)
  * held actions (exit 3) are reported as HELD with the pending key
  * the owner is notified on holds
  * the wrapper NEVER passes --owner-approved and never invokes the
    on-box approval path
  * success/error/pending passthrough behaves

Run from the bundle root:  python3 tests/test_mcp_server.py
The stdio round-trip test is skipped unless the `mcp` SDK is importable.
"""
import asyncio
import importlib.util
import os
import sys
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.normpath(os.path.join(HERE, "..", "docker", "skills",
                                        "home-media-bot", "scripts"))
SERVER_PATH = os.path.join(SCRIPTS, "media_mcp_server.py")

EXPECTED_TOOLS = ["help", "queue", "status", "available", "tv_guide", "timezone", "tv_channel", "library", "missing", "emby",
                  "watchable", "retry",
                  "request_remove", "request_import", "request_replacement", "search", "rescan", "emby_rescan",
                  "pending"]

_checks = 0
_failures = []


def check(name, cond, detail=""):
    global _checks
    _checks += 1
    if cond:
        print(f"  ok  {name}")
    else:
        _failures.append(name)
        print(f"  FAIL {name} {detail}")


def load_module():
    spec = importlib.util.spec_from_file_location("media_mcp_server",
                                                  SERVER_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main():
    print("== module import + tool registration ==")
    mod = load_module()
    tools = asyncio.run(mod.server.list_tools())
    names = [t.name for t in tools]
    check("19 tools registered", names == EXPECTED_TOOLS, f"got {names}")
    check("no approve/deny tool", not any("approve" in n or "deny" in n
                                          for n in names))

    import re
    real = {f"mcp__media__{name}" for name in names}  # as Hermes registers them
    for path in ("SOUL.md", os.path.join("skills", "home-media-bot", "SKILL.md"), "config.yaml"):
        with open(os.path.join(HERE, "..", "docker", path), encoding="utf-8") as fh:
            used = set(re.findall(r"mcp_+media_+[a-z_]*[a-z]", fh.read()))
        check(f"{path} uses only real tool names", bool(used) and used <= real, sorted(used - real))
        if path.endswith("SKILL.md"):
            check("SKILL.md explains every tool", used == real, sorted(real - used))

    print("== held-path wiring (stubbed script runner) ==")
    calls, notified = [], []

    def fake_run(script, args, timeout=None):
        if script.endswith("media_approve.py"):  # no Telegram: the plain ping
            return 1, "TELEGRAM_BOT_TOKEN is not set"
        calls.append((script, args))
        return 3, "held: OWNER-GATE\npending-request: remove:sonarr:42\n"

    def fake_notify(msg):
        notified.append(msg)

    mod._run = fake_run
    mod._notify_owner = fake_notify

    # request_remove -> always held
    calls.clear(); notified.clear()
    out = mod.request_remove(target="Silo S01E03", requester="1234567890")
    check("request_remove reports HELD", "HELD" in out)
    check("request_remove reports the pending key",
          "remove:sonarr:42" in out)
    script, args = calls[0]
    check("request_remove calls media_repair.py", script.endswith("media_repair.py"))
    check("request_remove passes --yes", "--yes" in args)
    check("request_remove passes --actor", "--actor" in args and
          "1234567890" in args)
    check("request_remove NEVER passes --owner-approved",
          "--owner-approved" not in args)
    check("request_remove never invokes approve path",
          "pending" not in args and "--approve" not in args)
    check("owner notified once", len(notified) == 1)
    check("owner ping carries the key", notified and
          "remove:sonarr:42" in notified[0])

    # retry -> held on downgrade
    calls.clear(); notified.clear()
    out = mod.retry(target="42", requester="1234567890")
    check("retry reports HELD", "HELD" in out)
    check("retry reports the pending key", "remove:sonarr:42" in out)
    _, args = calls[0]
    check("retry NEVER passes --owner-approved",
          "--owner-approved" not in args)
    check("owner notified on retry hold", len(notified) == 1)

    print("== import requests ==")
    cards = []

    def import_run(script, args, timeout=None):
        if script.endswith("media_approve.py"):
            cards.append(args)
            return 0, ""
        calls.append((script, args))
        return import_run.answer

    mod._run = import_run
    calls.clear(); notified.clear()
    import_run.answer = (3, "OWNER-GATE: import of Beta (2020): 1 download(s), stuck because: why\n"
                            "pending-request: import:radarr:abc")
    out = mod.request_import("--owner-approved", "42")
    check("a title cannot smuggle in an option", calls[0][1] ==
          ["import", "--actor", "42", "--", "--owner-approved"], calls)
    check("held, with the reason, and only the card is sent", "HELD" in out and "stuck because: why" in out
          and cards == [["card", "import:radarr:abc"]] and not notified, (out, cards, notified))
    import_run.answer = (3, "already-pending: Beta\npending-request: import:radarr:abc")
    out = mod.request_import("Beta")
    check("asked twice: one card", "still waiting" in out and len(cards) == 1, out)
    import_run.answer = (1, "nothing called 'x' is stuck")
    check("nothing to import", "was not filed: nothing called" in mod.request_import("x") and len(cards) == 1)

    print("== replacement requests ==")
    cards.clear(); calls.clear()
    mod._run = import_run
    import_run.answer = (3, "OWNER-GATE: replacement for X S01E02 Y: found a different release; a best guess\n"
                            "pending-request: replace:sonarr:abc")
    out = mod.request_replacement("--x S01E02", "--actor 9", "42")
    check("request_replacement: options stay data", calls[0][1] ==
          ["request", "--actor", "42", "--problem=--actor 9", "--", "--x S01E02"], calls)
    check("held, says it is a guess, one card", "HELD" in out and "best guess" in out
          and cards == [["card", "replace:sonarr:abc"]], (out, cards))
    import_run.answer = (1, "which episode of X is it?")
    check("a question comes back to the user", "which episode of X" in mod.request_replacement("X", "bad"))

    print("== what users hear about approvals ==")
    import_run.answer = (3, "OWNER-GATE: x\npending-request: a:b:c")
    held = [mod.retry("x"), mod.request_remove("x"), mod.request_import("x"), mod.request_replacement("x", "y")]
    check("all four end with the same sentence", all(mod.SENT in text for text in held), held)
    import_run.answer = (3, "already-pending: x\npending-request: a:b:c")
    held += [mod.request_import("x"), mod.request_replacement("x", "y")]
    told = held + [t.description or "" for t in asyncio.run(mod.server.list_tools())] + [mod.help_tool()]
    for name in ("SOUL.md", os.path.join("skills", "home-media-bot", "SKILL.md")):
        told.append(open(os.path.join(HERE, "..", "docker", name), encoding="utf-8").read())
    check("the model never reads how approvals are sent", not [t for t in told if "telegram" in t.casefold()],
          [t[:200] for t in told if "telegram" in t.casefold()])

    print("== passthrough paths ==")
    mod._run = lambda script, args: (0, "done ok")
    mod._notify_owner = fake_notify
    notified.clear()
    check("retry success passthrough", mod.retry(target="42") == "done ok")
    check("no owner ping on success", not notified)

    mod._run = lambda script, args: (1, "api exploded")
    check("retry error reported", "did not complete" in mod.retry(target="42")
          and "api exploded" in mod.retry(target="42"))

    mod._run = lambda script, args: (0, "")
    check("pending empty -> friendly message",
          mod.pending() == "no pending approval requests")

    print("== missing tool wiring ==")
    miss_calls = []

    def rec_missing(script, args):
        miss_calls.append((script, args))
        return 0, "Sonarr: 3 monitored item(s) missing a file"

    mod._run = rec_missing
    check("missing passthrough", mod.missing().startswith("Sonarr: 3"))
    check("missing calls media_check.py with ['missing']",
          bool(miss_calls) and miss_calls[0][0].endswith("media_check.py")
          and miss_calls[0][1] == ["missing"])
    mod._run = lambda script, args: (1, "[radarr] error: 401")
    check("missing error reported", "missing lookup failed" in mod.missing())

    print("== help ==")
    os.environ.pop("DISPATCHARR_URL", None)
    check("no TV examples without a TV guide", "Live TV" not in mod.help_tool() and "Downloads" in mod.help_tool())
    os.environ["DISPATCHARR_URL"] = "http://guide"
    everything = mod.help_tool()
    covered = {t for section in mod.HELP for entry in section[3] for t in entry[2]}
    check("every tool has a help line, and only real tools",
          covered == set(EXPECTED_TOOLS) - {"help"}, covered ^ set(EXPECTED_TOOLS))
    check("fits one Discord message", len(everything) < 1900, len(everything))
    check("all sections, with examples", all(section[1] in everything for section in mod.HELP)
          and "*What time is Jeopardy on?*" in everything, everything)
    check("one topic", "Live TV" in mod.help_tool("tv") and "Downloads" not in mod.help_tool("tv"))
    check("topic by another word", "Live TV" in mod.help_tool("sports")
          and "Downloads" in mod.help_tool("stuck downloads"))
    check("unknown topic gives everything", mod.help_tool("banana") == everything)
    acting = {"retry", "search", "rescan", "emby_rescan", "request_remove"}
    check("examples that act use a placeholder", all(
        "<title>" in example for section in mod.HELP
        for _w, example, tools in section[3] if acting & set(tools)))
    private = ("sonarr", "radarr", "seerr", "maintainerr", "dispatcharr", "http", "mcp_")
    check("no server names", not [w for w in private if w in everything.replace(mod.SOURCE_URL, "").casefold()])
    check("help offers the source code", f"<{mod.SOURCE_URL}>" in everything)

    print("== tv_guide tool wiring ==")
    guide_calls = []
    mod._run = lambda script, args: guide_calls.append((script, args)) or (0, "- Jeopardy!")
    check("tv_guide passthrough", mod.tv_guide("Jeopardy", "tonight") == "- Jeopardy!")
    check("tv_guide calls media_guide.py find", guide_calls[0][0].endswith("media_guide.py")
          and guide_calls[0][1] == ["find", "--day=tonight", "--user=", "--", "Jeopardy"], guide_calls)
    mod._run = lambda script, args: (1, "down")
    import inspect
    check("tv_guide requires a day", inspect.signature(mod.tv_guide)
          .parameters["day"].default is inspect.Parameter.empty)
    zone_calls = []
    mod._run = lambda script, args: zone_calls.append((os.path.basename(script), args)) or (0, "ok")
    mod.tv_guide("Jeopardy", "today", "discord:7")
    mod.timezone("Eastern", "discord:7")
    mod.timezone(" Show ", "discord:7")
    mod.timezone("reset", "discord:7")
    mod.timezone("--user=discord:8", "discord:7")
    check("the asker is passed on, and a zone cannot smuggle in another user", zone_calls == [
        ("media_guide.py", ["find", "--day=today", "--user=discord:7", "--", "Jeopardy"]),
        ("media_timezone.py", ["set", "--user=discord:7", "--", "Eastern"]),
        ("media_timezone.py", ["show", "--user=discord:7"]),
        ("media_timezone.py", ["reset", "--user=discord:7"]),
        ("media_timezone.py", ["set", "--user=discord:7", "--", "--user=discord:8"])], zone_calls)
    mod._run = lambda script, args: (1, "down")
    check("tv_guide error reported", "TV guide lookup failed" in mod.tv_guide("x", "any"))

    print("== channel or show or library: any tool finds it ==")

    def by_question(script, args, timeout=None):
        name = os.path.basename(script)
        if name == "media_seerr.py":
            return 0, f'❌ "{args[-1]}" is not requested and not available.'
        if args[0] == "find":
            return 0, ("- Jeopardy! — today" if args[-1] == "Jeopardy"
                       else f'"{args[-1]}" is not in the TV guide.')
        if args[-1] == "ESPN":
            return 0, "- ESPN — channel 206, group: Cable Channels"
        return 0, "" if "--exact" in args else f'No channel or channel group matches "{args[-1]}".'

    mod._run = by_question
    for name in ("available", "tv_guide", "tv_channel"):
        out = getattr(mod, name)(*(("ESPN", "any") if name == "tv_guide" else ("ESPN",)))
        check(f"{name} finds the ESPN channel", "channel 206, group: Cable Channels" in out, out)
    mod._run = lambda script, args: (0, 'No show is titled exactly "ESPN".\n- Mention'
                                     if args[0] == "find" else "- ESPN — channel 206")
    check("tv_guide leads with the channel over loose matches",
          mod.tv_guide("ESPN", "any").startswith("There is a live TV channel"))
    mod._run = by_question
    check("available does not deny a channel it found", "not available" not in mod.available("ESPN"))
    check("tv_channel finds a show", "- Jeopardy! — today" in mod.tv_channel("Jeopardy"))
    check("nothing anywhere stays a plain no", mod.available("xyzzy") ==
          '❌ "xyzzy" is not requested and not available.'
          and mod.tv_channel("xyzzy") == 'No channel or channel group matches "xyzzy".')
    mod._run = lambda script, args: (1, "down")
    check("tv_channel error reported", "channel lookup failed" in mod.tv_channel("ESPN"))

    print("== library tool wiring ==")
    avail_calls = []

    def rec_library(script, args):
        avail_calls.append((script, args))
        return 0, "[Radarr] ✅ Return of the Jedi (1983) — file downloaded"

    mod._run = rec_library
    check("library passthrough",
          "Return of the Jedi" in mod.library(query="Star Wars"))
    check("library calls media_check.py with ['available', query]",
          bool(avail_calls) and avail_calls[0][0].endswith("media_check.py")
          and avail_calls[0][1] == ["available", "Star Wars"])
    check("library never touches media_repair.py",
          all(not s.endswith("media_repair.py") for s, _ in avail_calls))
    mod._run = lambda script, args: (0, "")
    check("library empty -> no-match message",
          "No library titles match" in mod.library(query="xyzzy"))
    mod._run = lambda script, args: (1, "[radarr] error: 401")
    check("library error reported",
          "library lookup failed" in mod.library(query="xyzzy"))

    print("== emby tool wiring ==")
    emby_calls = []

    def rec_emby(script, args):
        emby_calls.append((script, args))
        return 0, 'Emby results for "Clone Wars":\n- TV Shows — Star Wars: Clone Wars (2003) — 3 season(s), 25 episode(s)'

    mod._run = rec_emby
    check("emby passthrough", "TV Shows" in mod.emby(query="Clone Wars"))
    check("emby calls media_emby.py with ['lookup', query]",
          bool(emby_calls) and emby_calls[0][0].endswith("media_emby.py")
          and emby_calls[0][1] == ["lookup", "Clone Wars"])
    check("emby never touches media_repair.py",
          all(not s.endswith("media_repair.py") for s, _ in emby_calls))
    mod._run = lambda script, args: (0, "")
    check("emby empty -> fallback message",
          "no Emby results" in mod.emby(query="xyzzy"))
    mod._run = lambda script, args: (1, "authentication failed (HTTP 401)")
    check("emby error reported", "emby lookup failed" in mod.emby(query="xyzzy"))

    print("== watchable tool wiring ==")
    watch_calls = []

    def rec_watchable(script, args):
        watch_calls.append((script, args))
        return 0, 'Watchable check for "Clone Wars":\n- ✅ Star Wars: Clone Wars (2003) — downloaded (Sonarr) and on Emby: TV Shows'

    mod._run = rec_watchable
    check("watchable passthrough", "TV Shows" in mod.watchable(query="Clone Wars"))
    check("watchable calls media_watchable.py with ['check', query]",
          bool(watch_calls) and watch_calls[0][0].endswith("media_watchable.py")
          and watch_calls[0][1] == ["check", "Clone Wars"])
    check("watchable never touches media_repair.py",
          all(not s.endswith("media_repair.py") for s, _ in watch_calls))
    notify_calls = []
    mod._notify_owner = lambda message: notify_calls.append(message)
    mod._run = lambda script, args: (0, '- ⚠️ Some Movie (2024) — downloaded (Radarr) but NOT on Emby — Emby may not have scanned it yet')
    mod.watchable(query="Some Movie", requester="alice")
    check("drift pings the owner", len(notify_calls) == 1 and "Some Movie" in notify_calls[0])
    check("drift ping names the requester", "alice" in notify_calls[0])
    notify_calls.clear()
    mod._run = lambda script, args: (0, '- ✅ Some Movie (2024) — downloaded (Radarr) and on Emby: Movies')
    mod.watchable(query="Some Movie")
    check("no drift, no ping", len(notify_calls) == 0)

    print("== available tool wiring ==")
    seerr_calls = []
    seerr_pings = []
    mod._notify_owner = seerr_pings.append

    def fake_seerr_run(script, args, timeout=None):
        seerr_calls.append((script, args))
        return 0, ('Seerr requests for "Clone Wars":\n'
                   "- ✅ Star Wars: Clone Wars (2003) — approved 2025-01-02\n"
                   "    10/10 episodes have files · Emby: TV Shows")

    mod._run = fake_seerr_run
    out = mod.available(query="Clone Wars")
    check("available passthrough", "approved" in out, out)
    check("available calls media_seerr.py with ['status', query]",
          bool(seerr_calls) and seerr_calls[0][0].endswith("media_seerr.py")
          and seerr_calls[0][1] == ["status", "Clone Wars"])
    check("available never touches media_repair.py",
          all(not s.endswith("media_repair.py") for s, _ in seerr_calls))
    mod._run = lambda script, args, timeout=None: (1, "cannot reach the Seerr server")
    out = mod.available(query="xyzzy")
    check("available error reported", "availability lookup failed" in out, out)
    check("available never ping the owner", len(seerr_pings) == 0)

    print("== the same question gets the same facts from every tool ==")
    truth = {}

    def by_script(script, args, timeout=None):
        name = os.path.basename(script)
        return truth.get(name, (1, "unexpected call"))

    mod._run = by_script
    mod._notify_owner = lambda message: None
    gone = "- Rounders (1998) — ❌ not available: was removed 2026-12-08 by scheduled cleanup"
    truth.update({"media_seerr.py": (0, gone),
                  "media_check.py": (0, "[Radarr] ❌ Rounders (1998) — no file on the server"),
                  "media_watchable.py": (0, "- ⏳ Rounders (1998) — no file on the server")})
    for name, call in (("available", mod.available), ("status", mod.status),
                       ("watchable", mod.watchable)):
        check(f"{name} says a removed movie was removed", call("Rounders") == gone, call("Rounders"))
    truth["media_check.py"] = (0, "[Sonarr] Entourage — 30/107 episodes have files")
    truth["media_seerr.py"] = (0, "- Entourage (2004) — ✅ partly\n    Requested: no\n"
                                  "    Removed earlier: season 5 on 2026-12-26")
    out = mod.status("Entourage")
    check("status keeps the episode detail and adds removals",
          "30/107" in out and "Removed earlier: season 5" in out, out)
    truth["media_seerr.py"] = (0, "- Entourage (2004) — ✅\n    Requested: no · Downloaded: 3\n"
                                  "    Download: downloading now, 50% done")
    out = mod.status("Entourage")
    check("status adds a running download", "Download: downloading now" in out
          and "Downloaded: 3" not in out, out)
    truth["media_seerr.py"] = (0, truth["media_seerr.py"][1] + "\n    Removed: x\n- Other — ✅")
    check("no unattributed removal line with several titles",
          "Removed" not in mod.status("Entourage"))
    truth["media_seerr.py"] = (1, "down")
    check("status survives a failed cross-check", "30/107" in mod.status("Entourage"))

    print("== emby_rescan tool wiring ==")
    rescan_calls = []
    rescan_pings = []
    mod._notify_owner = rescan_pings.append

    def fake_rescan_run(script, args, timeout=100):
        rescan_calls.append((script, args, timeout))
        return fake_rescan_run.result

    fake_rescan_run.result = (0, "✅ Severance appeared on Emby after the "
                                 "rescan (12s)")
    mod._run = fake_rescan_run
    out = mod.emby_rescan("Severance", requester="111")
    check("emby_rescan success passthrough",
          out == "✅ Severance appeared on Emby after the rescan (12s)"
          and not rescan_pings, f"{out}")
    check("emby_rescan args + generous timeout",
          rescan_calls and rescan_calls[0][1] == ["emby-rescan", "Severance",
                                                  "--actor", "111"]
          and rescan_calls[0][2] > 100
          and rescan_calls[0][0].endswith("media_repair.py"), f"{rescan_calls}")

    fake_rescan_run.result = (4, "Emby rescan ran but 'Severance' is still "
                                 "not on Emby after 180s")
    rescan_calls.clear()
    out = mod.emby_rescan("Severance", requester="111")
    check("emby_rescan miss alerts owner once",
          len(rescan_pings) == 1 and "Severance" in rescan_pings[0]
          and "111" in rescan_pings[0], f"{rescan_pings}")
    check("emby_rescan miss tells user owner was notified",
          "still not on Emby" in out and "notified" in out, f"{out}")

    fake_rescan_run.result = (1, "emby rescan failed: HTTP 500 on POST "
                                 "/emby/Items/9/Refresh")
    rescan_pings.clear()
    rescan_calls.clear()
    out = mod.emby_rescan("Severance")
    check("emby_rescan failure: no ping, no --actor",
          "did not complete" in out and not rescan_pings
          and rescan_calls and rescan_calls[0][1] == ["emby-rescan", "Severance"],
          f"{out} {rescan_calls}")
    mod._run = lambda script, args: (1, "boom")
    check("watchable error reported", "watchable check failed" in mod.watchable(query="xyzzy"))

    print("== key parsing ==")
    check("_pending_key extracts", mod._pending_key(
        "junk\npending-request: retry:radarr:7\nmore") == "retry:radarr:7")
    check("_pending_key missing -> empty", mod._pending_key("nothing") == "")

    print("== stdio round-trip (needs mcp SDK) ==")
    try:
        import mcp  # noqa: F401
        has_sdk = True
    except ImportError:
        has_sdk = False
    if not has_sdk:
        print("  skip  mcp SDK not importable here")
    else:
        err = stdio_round_trip()  # runs its own event loop; returns None or error str
        check("stdio round-trip clean", err is None, err or "")

    print(f"\n{_checks - len(_failures)}/{_checks} checks passed")
    if _failures:
        print("FAILURES:", _failures)
        return 1
    return 0


def stdio_round_trip():
    """List tools + one real call_tool over stdio. Returns None on success,
    an error string on failure. NOTE: CallToolResult uses snake_case
    (is_error) — using isError here is what produced the bogus anyio
    TaskGroup teardown error in an earlier session."""
    from mcp.client.stdio import stdio_client, StdioServerParameters
    from mcp.client.session import ClientSession

    async def run():
        errf = open(os.path.join(HERE, "..", "mcp-stderr.tmp"), "w+")
        try:
            params = StdioServerParameters(
                command=sys.executable, args=[SERVER_PATH],
                env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                     "HOME": os.environ.get("HOME", "/root")})
            async with stdio_client(params, errlog=errf) as (r, w):
                async with ClientSession(r, w) as session:
                    await session.initialize()
                    tools = await session.list_tools()
                    names = [t.name for t in tools.tools]
                    if names != EXPECTED_TOOLS:
                        return f"tool list mismatch: {names}"
                    result = await session.call_tool("pending", {})
                    if result.is_error:
                        return "call_tool(pending) reported an error"
        finally:
            errf.close()
        return None

    try:
        return asyncio.run(run())
    except BaseException:
        return traceback.format_exc(limit=4)


if __name__ == "__main__":
    sys.exit(main())