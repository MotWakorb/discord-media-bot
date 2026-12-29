#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""media-timezone — each user's time zone for TV times.

  set --user=ID <zone>   Remember a zone: "Eastern", "PST", "London" or an
                         IANA name such as America/New_York.
  show --user=ID         Say which zone is used.
  reset --user=ID        Go back to the default zone.

ID is "<platform>:<user id>", filled in by the media-requester plugin.
Stored in $HERMES_HOME/media-bot-timezones.json (or MEDIA_BOT_TIMEZONES_FILE):
IDs and zone names, nothing else. The default is MEDIA_BOT_TIMEZONE, else
America/Chicago.

Stdlib only. Exit codes: 0 = done / 1 = could not save / 2 = not understood.
"""
import argparse
import datetime
import fcntl
import json
import os
import re
import sys
import tempfile
import zoneinfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import media_check as mc

apply_config_file = mc.apply_config_file
load_default_env_file = mc.load_default_env_file

DEFAULT_ZONE = "America/Chicago"
USER_ID = re.compile(r"[a-z_]+:[A-Za-z0-9_.-]{1,64}")
# What people say. Abbreviations mean the region, not a fixed offset: someone
# writing "EST" in July still wants New York time.
SPOKEN = {
    "eastern": "America/New_York", "est": "America/New_York",
    "edt": "America/New_York", "et": "America/New_York",
    "central": "America/Chicago", "cst": "America/Chicago",
    "cdt": "America/Chicago", "ct": "America/Chicago",
    "mountain": "America/Denver", "mst": "America/Denver",
    "mdt": "America/Denver", "mt": "America/Denver",
    "pacific": "America/Los_Angeles", "pst": "America/Los_Angeles",
    "pdt": "America/Los_Angeles", "pt": "America/Los_Angeles",
    "arizona": "America/Phoenix",
    "alaska": "America/Anchorage", "akst": "America/Anchorage",
    "akdt": "America/Anchorage",
    "hawaii": "Pacific/Honolulu", "hst": "Pacific/Honolulu",
    "atlantic": "America/Halifax", "ast": "America/Halifax",
    "adt": "America/Halifax", "newfoundland": "America/St_Johns",
    "uk": "Europe/London", "gmt": "Europe/London", "bst": "Europe/London",
    "cet": "Europe/Paris", "cest": "Europe/Paris",
    "utc": "UTC", "aest": "Australia/Sydney", "aedt": "Australia/Sydney",
}


def resolve(text):
    """IANA name for what the user said, or None."""
    said = " ".join(str(text or "").replace("_", " ").casefold().split())
    said = re.sub(r"^(us|u\.s\.) ", "", said)
    short = re.sub(r" ?(standard |daylight )?(time ?zone|time)$", "", said)
    if short in SPOKEN:
        return SPOKEN[short]
    names = sorted(zoneinfo.available_timezones())
    full = {name.replace("_", " ").casefold(): name for name in names}
    if short in full:
        return full[short]
    # "London", "Los Angeles": the last part of Region/City.
    cities = [name for name in names
              if name.split("/")[0] in ("America", "Europe", "Asia", "Africa",
                                        "Australia", "Pacific", "Atlantic")
              and name.rsplit("/", 1)[-1].replace("_", " ").casefold() == short]
    return cities[0] if len(cities) == 1 else None


def default_name():
    name = os.environ.get("MEDIA_BOT_TIMEZONE", "").strip() or DEFAULT_ZONE
    try:
        zoneinfo.ZoneInfo(name)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError):
        print(f"[timezone] unknown time zone {name!r}, using UTC", file=sys.stderr)
        return "UTC"
    return name


def store_path():
    return os.environ.get("MEDIA_BOT_TIMEZONES_FILE") or os.path.join(
        os.environ.get("HERMES_HOME") or "/opt/data", "media-bot-timezones.json")


def read_all():
    try:
        with open(store_path(), encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError("not a JSON object")
    return data


def zone_for(user):
    """(ZoneInfo, True when it is the user's own choice)."""
    if USER_ID.fullmatch(user or ""):
        try:
            name = read_all().get(user)
            if name:
                return zoneinfo.ZoneInfo(name), True
        except (OSError, ValueError, zoneinfo.ZoneInfoNotFoundError) as exc:
            print(f"[timezone] saved zone unavailable: {exc}", file=sys.stderr)
    return zoneinfo.ZoneInfo(default_name()), False


def save_zone(user, name):
    """Store a zone, or forget it when name is None. A damaged file is an
    error, not a reason to wipe everyone's choice."""
    path = store_path()
    with open(path + ".lock", "w", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        zones = read_all()
        if name:
            zones[user] = name
        else:
            zones.pop(user, None)
        handle, temp = tempfile.mkstemp(dir=os.path.dirname(path) or ".",
                                        prefix=".media-bot-timezones-")
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as out:
                json.dump(zones, out, indent=1, sort_keys=True)
            os.replace(temp, path)
        except BaseException:
            os.unlink(temp)
            raise


def label(moment):
    """"PST", or "UTC-03" for zones that have no abbreviation."""
    name = moment.tzname() or ""
    return name if name[:1].isalpha() else f"UTC{name}"


def describe(name):
    now = datetime.datetime.now(datetime.timezone.utc).astimezone(zoneinfo.ZoneInfo(name))
    clock = now.strftime("%I:%M %p").lstrip("0")
    return f"{name.replace('_', ' ')} ({label(now)}), where it is now {clock}"


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="media_timezone.py", description="A user's time zone for TV times.")
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("set", "show", "reset"):
        p_command = sub.add_parser(command)
        p_command.add_argument("--user", default="")
        if command == "set":
            p_command.add_argument("zone", nargs="+")
    args = parser.parse_args(argv)
    load_default_env_file()

    if not USER_ID.fullmatch(args.user):
        print("I could not tell who is asking, so nothing was changed. TV times "
              f"use {describe(default_name())}.", file=sys.stderr)
        return 2
    if args.command == "show":
        zone, own = zone_for(args.user)
        print(f"{'Your time zone is' if own else 'You have not set a time zone. The default is'} "
              f"{describe(zone.key)}.")
        return 0
    name = None
    if args.command == "set":
        said = " ".join(args.zone)
        name = resolve(said)
        if not name:
            print(f'"{said[:60]}" is not a time zone I know. Try Eastern, Central, '
                  "Mountain, Pacific, or a name like America/New_York or "
                  "Europe/London.", file=sys.stderr)
            return 2
    try:
        save_zone(args.user, name)
    except (OSError, ValueError) as exc:
        print(f"could not save the time zone: {exc}", file=sys.stderr)
        return 1
    if name:
        print(f"Saved. TV times for you now use {describe(name)}.")
    else:
        print(f"Your time zone was cleared. TV times use {describe(default_name())}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
