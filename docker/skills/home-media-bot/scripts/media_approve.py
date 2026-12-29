#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""media-approve — approval cards with buttons on the owner's Telegram.

  card KEY                       Send the card of a pending request.
  tap PAYLOAD --user U --chat C --message M
                                 Carry out a tapped button (yes:KEY / no:KEY).

`tap` is started by the media-requester plugin, after Hermes itself checked
that the person may use the bot's buttons. It checks again that this is the
owner. The bot's model has no way to call it: it is not an MCP tool.

Owner: TELEGRAM_HOME_CHANNEL when that is a person's chat, otherwise the
numeric ids in TELEGRAM_ALLOWED_USERS. Needs TELEGRAM_BOT_TOKEN.

Stdlib only. Exit codes: 0 = done / 1 = failed / 2 = not allowed or not set up.
"""
import argparse
import contextlib
import io
import json
import os
import sys
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import media_repair as mr

apply_config_file = mr.apply_config_file
load_default_env_file = mr.load_default_env_file

API = "https://api.telegram.org"
PREFIX = "mediabot"
TITLES = {"import": "Import a stuck download?", "remove": "Remove a download?",
          "retry": "Retry with a lower quality?", "replace": "Replace this video?"}


class CardError(RuntimeError):
    """Telegram could not be used; the message never holds the token."""


def owner_ids():
    home = os.environ.get("TELEGRAM_HOME_CHANNEL", "").strip()
    if home.isdigit():  # groups are negative, a private chat is the user's id
        return [home]
    return [p.strip() for p in os.environ.get("TELEGRAM_ALLOWED_USERS", "").split(",")
            if p.strip().isdigit()]


def telegram(method, **body):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise CardError("TELEGRAM_BOT_TOKEN is not set")
    request = urllib.request.Request(
        f"{API}/bot{token}/{method}", data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        raise CardError(f"Telegram answered HTTP {exc.code}") from None
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise CardError(f"Telegram cannot be reached ({type(exc).__name__})") from None


def card_text(entry):
    who = f"\nAsked for by Discord user {entry['actor']}" if entry.get("actor") else ""
    return (f"{TITLES.get(entry.get('command'), 'Approve this?')}\n{entry.get('target')}\n\n"
            f"{entry.get('detail') or ''}{who}")[:3500]


def pending(key):
    return next((e for e in mr.unresolved_pending() if e.get("key") == key), None)


def send_card(key):
    entry = pending(key)
    if not entry:
        raise CardError("there is no such pending request")
    owners = owner_ids()
    if not owners:
        raise CardError("no owner chat is set")
    payloads = [(label, f"{PREFIX}:{choice}:{key}")
                for label, choice in (("✅ Approve", "yes"), ("❌ Deny", "no"))]
    if any(len(data.encode()) > 64 for _label, data in payloads):  # Telegram's limit
        raise CardError("the request key is too long for a button")
    telegram("sendMessage", chat_id=owners[0], text=card_text(entry), reply_markup={
        "inline_keyboard": [[{"text": label, "callback_data": data}
                             for label, data in payloads]]})


def show(chat, message, text):
    """Replace the card, which also takes its buttons away; else send anew."""
    try:
        telegram("editMessageText", chat_id=chat, message_id=int(message), text=text[:4000])
    except (CardError, ValueError):
        with contextlib.suppress(CardError):
            telegram("sendMessage", chat_id=chat, text=text[:4000])


def tap(payload, user, chat, message):
    if user not in owner_ids():
        print("refused: not the owner", file=sys.stderr)
        return 2
    choice, _, key = payload.partition(":")
    entry = pending(key)
    if choice not in ("yes", "no") or not entry:
        show(chat, message, "This request was already handled.")
        return 1
    text = card_text(entry)
    if choice == "yes":
        show(chat, message, f"{text}\n\n⏳ Approved, working on it…")
    said = io.StringIO()
    with contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
        try:
            code = mr.main(["pending", "--approve" if choice == "yes" else "--deny", key])
        except Exception as exc:  # noqa: BLE001 - the owner must hear about it
            code = 1
            print(f"it stopped with an error ({type(exc).__name__})")
    lines = [line for line in said.getvalue().splitlines()
             if line.strip() and not line.startswith(("approving ", "denied:"))]
    if choice == "no":
        outcome = "❌ Denied, nothing was changed." if code == 0 else "\n".join(lines)
    else:
        outcome = ("" if code == 0 else "⚠️ Approved, but it did not work:\n") + "\n".join(lines)
    show(chat, message, f"{text}\n\n{outcome}")
    return code


def main(argv=None):
    parser = argparse.ArgumentParser(prog="media_approve.py",
                                     description="Approval cards on Telegram.")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("card").add_argument("key")
    p_tap = sub.add_parser("tap")
    p_tap.add_argument("payload")
    for name in ("--user", "--chat", "--message"):
        p_tap.add_argument(name, required=True)
    args = parser.parse_args(argv)
    load_default_env_file()
    if args.command == "tap":
        return tap(args.payload, args.user, args.chat, args.message)
    try:
        send_card(args.key)
    except CardError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
