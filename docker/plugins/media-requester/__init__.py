# SPDX-License-Identifier: AGPL-3.0-or-later
"""Fill in the `asker` argument of the per-user media tools, and keep the
bot from changing itself.

The model only sees a display name, and must not be trusted to say who is
asking anyway. The gateway knows the sender's Discord ID, so this hook writes
it into the call, replacing whatever the model put there.

It also receives taps on the Approve/Deny buttons of the owner's Telegram
cards. Hermes authorizes the tap first; media_approve.py then checks that it is
the owner and does the work. The model is not involved in either.
"""
import os
import re
import subprocess
import sys

PER_USER_TOOLS = re.compile(r"mcp_+media_+(tv_guide|timezone)")


def asker():
    """"discord:<id>" of the person this turn answers, or "" when unknown,
    e.g. when messages of two people were merged into one turn."""
    from gateway.session_context import get_session_env
    platform = get_session_env("HERMES_SESSION_PLATFORM")
    user = get_session_env("HERMES_SESSION_ACTOR_ID")
    return f"{platform}:{user}" if platform and user else ""


def fill_in_asker(tool_name="", **_kwargs):
    # Comes with the skills toolset and can rewrite this bot's own rules and
    # scripts, approvals included. Nobody may do that through the chat.
    if tool_name in ("skill_manage", "memory"):
        return {"action": "block", "message": "This bot cannot change its own rules or skills."}
    if not PER_USER_TOOLS.fullmatch(tool_name or ""):
        return None
    try:
        who = asker()
    except Exception:  # noqa: BLE001 - an unknown asker gets default times
        who = ""
    return {"action": "modify", "args": {"asker": who}}


def start_approval(payload, user, chat, message):
    """Start the work and return at once: Telegram drops a slow answer."""
    home = os.environ.get("HERMES_HOME") or "/opt/data"
    script = os.path.join(home, "skills", "home-media-bot", "scripts", "media_approve.py")
    subprocess.Popen(
        [sys.executable, script, "tap", f"--user={user}", f"--chat={chat}",
         f"--message={message}", "--", payload],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True)
    return "Got it"


def approval_tap(tap):
    return start_approval(tap.payload, tap.user_id, tap.chat_id, tap.message_id)


async def native_tap(update, _context):
    """The same for a Hermes without register_sdk_button. Hermes does not
    authorize these taps; media_approve.py checks for the owner either way."""
    from telegram.ext import ApplicationHandlerStop
    query = update.callback_query
    try:
        if query.message is None:
            said = "This card is too old, ask again"
        else:
            said = start_approval(query.data.split(":", 1)[1], query.from_user.id,
                                  query.message.chat.id, query.message.message_id)
    except Exception as exc:  # noqa: BLE001 - an unanswered tap loads forever
        said = f"That did not work ({type(exc).__name__})"
    await query.answer(text=said)
    raise ApplicationHandlerStop  # Hermes' own button handler must not see it


def mount_buttons(application, _adapter=None):
    """Add the tap handler to Hermes' Telegram connection. Group -1 runs before
    Hermes' catch-all in group 0, whatever the order they were added in."""
    from telegram.ext import CallbackQueryHandler
    for old in list(application.handlers.get(-1, ())):
        if getattr(getattr(old, "callback", None), "__name__", "") == "native_tap":
            application.remove_handler(old, -1)
    application.add_handler(CallbackQueryHandler(native_tap, pattern=r"^mediabot:"), group=-1)


def register(ctx):
    ctx.register_hook("pre_tool_call", fill_in_asker)
    if hasattr(ctx, "register_sdk_button"):
        ctx.register_sdk_button("mediabot", approval_tap)
    elif hasattr(ctx, "register_platform_handler"):
        ctx.register_platform_handler("telegram", mount_buttons)
    elif hasattr(ctx, "register_telegram_handler"):
        ctx.register_telegram_handler(mount_buttons)
    else:
        print("[media-requester] this Hermes cannot receive button taps; "
              "approve on the box", file=sys.stderr)
