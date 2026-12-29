#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""media-guide — live TV: when is a show on, and which channels are there?

  find [--day DAY] [--user ID] <title>   Upcoming airings of one title from Dispatcharr's
                             guide. DAY: today, tonight, tomorrow, a weekday
                             or YYYY-MM-DD. Times are in the user's own zone
                             if ID has saved one (media_timezone.py).
  channel [--exact] <name>   Is there such a channel? Prints its number and
                             channel group. Also takes a channel number or a
                             group name. --exact prints only a channel of
                             precisely that name, or nothing.

Configuration (real env > --config file > .env files):
  DISPATCHARR_URL       e.g. http://192.168.1.10:9191 (base URL)
  DISPATCHARR_API_KEY   key of a Standard User. The guide search returns only
                        channels that user may see, so its channel profiles
                        and mature-content setting decide what the bot shows.
  MEDIA_BOT_TIMEZONE    IANA name for the times shown; America/Chicago if unset

READ-ONLY: GET requests to the three paths below.

Stdlib only. Exit codes: 0 = answered / 1 = the guide could not be read / 2 = usage.
"""
import argparse
import datetime
import difflib
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import unicodedata
import zoneinfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import media_check as mc
import media_seerr as ms
import media_timezone as mz

SEARCH_PATH = "/api/epg/programs/search/"
CHANNELS_PATH = "/api/channels/channels/summary/"   # hidden channels left out
GROUPS_PATH = "/api/channels/groups/"
FIELDS = "title,sub_title,start_time,end_time,custom_properties,channels"
TIMEOUT_SECONDS = 30
PAGE_SIZE = 500          # the server's maximum
MAX_PAGES = 4
MAX_TITLE_LEN = 80
MAX_AIRINGS = 6
MAX_GAMES = 6
MAX_DAY_GAMES = 15       # when one day was asked for
MAX_TEAM_GAMES = 3       # per team, when a name fits several
MAX_TEAMS = 6
MAX_LOOSE = 5            # per section, when no title matches exactly
MAX_CHANNELS = 4
MAX_OTHER_TITLES = 5
MAX_CHANNEL_LINES = 10
MAX_GROUP_CHANNELS = 40
EVENING_HOUR = 17
NIGHT_ENDS_HOUR = 5      # "tonight" runs past midnight
WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday",
            "saturday", "sunday")
# Networks title a game "NFL Football" and put the teams in the episode name,
# which the guide can return but not search. So fetch everything with a title
# like these and look for the team here.
SPORTS = ("football|basketball|hockey|baseball|softball|soccer|volleyball|rugby"
          "|NFL|NBA|WNBA|NHL|MLB|MLS|NCAA|UFC|premier league|IIHF|world junior")
SPORTS_PAGES = 12
# What game channels show around a game; not something to watch. "Final:" is
# not in here: it also starts real listings (a quiz final, a cup final).
FILLER = re.compile(r"^(upcoming|postgame|pregame|up next):|^no .+ game today",
                    re.IGNORECASE)
# The same words anywhere, when the listing also names a matchup: "IIHF WJC
# Postgame: Sweden at Slovakia". Real shows ("Kings Postgame Live") do not.
FILLER_WORD = re.compile(r"\b(upcoming|coming up|up next|starts at|starting at|"
                         r"post-?game|pre-?game)\b", re.IGNORECASE)
MATCHUP = re.compile(r"\S\s+(at|vs\.?|@)\s+\S", re.IGNORECASE)
# "Monday, December 28, 2026, 8:30 PM CST" inside a title: it repeats the start
# time, and contradicts it for a user in another zone.
STATED_WHEN = re.compile(
    r":?\s*(?:\bat )?(?:\b[A-Z][a-z]+day, [A-Z][a-z]+ \d{1,2}, \d{4}, )?"
    r"\b\d{1,2}:\d\d\s*[AP]M [A-Z]{2,4}\b")
STATED_TIME = re.compile(r"\b(\d{1,2}):(\d\d)\s*([AP])M\s+([A-Z]{2,4})\b")
# A game channel and a network can list the same game minutes apart.
SAME_GAME = datetime.timedelta(minutes=15)
ANY_DAY = {"", "any", "all", "week", "this week", "upcoming"}
SMALL_WORDS = {"the", "a", "an", "and", "s", "t"}

ApiError = mc.ApiError
apply_config_file = mc.apply_config_file
load_default_env_file = mc.load_default_env_file


def guide_get(base, key, path, params=None):
    url = base + path + ("?" + urllib.parse.urlencode(
        params, quote_via=urllib.parse.quote) if params else "")
    req = urllib.request.Request(
        url, headers={"X-API-Key": key, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise ApiError("the guide server refused the key — check "
                           "DISPATCHARR_API_KEY and that its user is a "
                           "Standard User") from exc
        raise ApiError(f"the guide server answered HTTP {exc.code}") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise ApiError(f"cannot reach the guide server ({exc})") from exc
    except ValueError as exc:
        raise ApiError("unexpected non-JSON response from the guide") from exc


def guide_config():
    """(url, key), or None after saying what is missing."""
    url = os.environ.get("DISPATCHARR_URL", "").strip().rstrip("/")
    key = os.environ.get("DISPATCHARR_API_KEY", "").strip()
    if url and key:
        return url, key
    print("The TV guide is not configured (DISPATCHARR_URL / "
          "DISPATCHARR_API_KEY missing).", file=sys.stderr)
    return None


def lineup(cfg):
    """Every channel the bot's user can see and that is not hidden:
    [{id, number, name, group}], by number."""
    channels = guide_get(*cfg, CHANNELS_PATH)
    groups = guide_get(*cfg, GROUPS_PATH)
    if not isinstance(channels, list) or not isinstance(groups, list):
        raise ApiError("unexpected answer to the channel list")
    names = {g.get("id"): g.get("name") for g in groups}
    out = [{"id": c.get("id"), "number": c.get("channel_number"),
            "name": plain_name(c.get("name")),
            "group": names.get(c.get("channel_group_id")) or "no group"}
           for c in channels]
    return sorted(out, key=lambda c: (c["number"] is None, c["number"] or 0, c["name"]))


def plain_name(name):
    """Names here often repeat the number: "15.1 | NBC: WTMJ Milwaukee"."""
    return re.sub(r"^\d+(\.\d+)?\s*\|\s*", "", str(name or "")).strip()


def local_zone():
    """The household's zone, which the game channels' own texts use too."""
    return zoneinfo.ZoneInfo(mz.default_name())


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc)


def parse_time(text):
    return datetime.datetime.fromisoformat(str(text).replace("Z", "+00:00"))


def day_window(day, now):
    """(start, end) for a day word, in now's zone. ValueError if not a day."""
    word = re.sub(r"^(on|this|next)\s+", "", str(day).strip().casefold())
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0, fold=0)
    one = datetime.timedelta(days=1)
    if word == "tonight":
        return (max(now, midnight.replace(hour=EVENING_HOUR)),
                (midnight + one).replace(hour=NIGHT_ENDS_HOUR))
    if word == "today":
        start = midnight
    elif word == "tomorrow":
        start = midnight + one
    elif word in WEEKDAYS:
        start = midnight + one * ((WEEKDAYS.index(word) - now.weekday()) % 7)
    else:
        date = datetime.date.fromisoformat(word)
        start = midnight.replace(year=date.year, month=date.month, day=date.day)
    return max(now, start), start + one


def words_of(query):
    words = re.findall(r"[^\W_]+", query)
    return [w for w in words if w.casefold() not in SMALL_WORDS] or words


def has_words(field, words):
    """Search terms: the field has every word, as a whole word."""
    # Quoted, because bare AND / OR and parentheses are operators there.
    return {field: " AND ".join(f'"{w}"' for w in words),
            f"{field}_whole_words": "true"}


def spelled(query):
    """The query's letters with any punctuation or spaces between them, so
    "greys" finds "Grey's", "spiderman" "Spider-Man", "mash" "M*A*S*H"."""
    return r"\W*".join("".join(ms.title_key(query)))


def search(cfg, terms, start, end, max_pages=MAX_PAGES):
    """Every programme matching the terms, in start order."""
    params = {**terms, "end_after": start.astimezone(datetime.timezone.utc).isoformat(),
              "fields": FIELDS, "page_size": PAGE_SIZE}
    if end:
        params["start_before"] = end.astimezone(datetime.timezone.utc).isoformat()
    rows = []
    for page in range(1, max_pages + 1):
        data = guide_get(*cfg, SEARCH_PATH, dict(params, page=page))
        results = data.get("results") if isinstance(data, dict) else None
        if not isinstance(results, list):
            raise ApiError("unexpected answer from the guide")
        rows += results
        if not data.get("next"):
            break
    else:
        print("[guide] too many listings, the last days were not searched",
              file=sys.stderr)
    return rows


def channel_label(channel):
    number = channel.get("channel_number")
    number = f"{number:g}" if isinstance(number, (int, float)) else str(number or "")
    name = plain_name(channel.get("name"))
    if not number:
        return name
    return f"channel {number}" + (f" ({name})" if name else "")


def is_filler(row, begins, zone):
    """A placeholder around a game rather than the game itself. `zone` is the
    household's, never the asking user's: the texts state times in it."""
    names = [str(row.get(name) or "").strip() for name in ("title", "sub_title")]
    text = ": ".join(names)
    if any(FILLER.search(name) for name in names):
        return True
    if not MATCHUP.search(text):
        return False
    if FILLER_WORD.search(text):
        return True
    # "Latvia at Canada at 5:00 PM CST", listed from midnight: an announcement.
    stated = STATED_TIME.search(text)
    local = begins.astimezone(zone)
    if not stated or stated.group(4) != local.tzname():
        return False
    hour = int(stated.group(1)) % 12 + (12 if stated.group(3) == "P" else 0)
    apart = abs(hour * 60 + int(stated.group(2)) - local.hour * 60 - local.minute)
    return min(apart, 1440 - apart) > 30


def airings(rows, start, end, visible):
    """Merge rows into one entry per title, episode, start and new/rerun
    state. The episode matters: two "NFL Football" games can start together."""
    merged, home = {}, local_zone()
    for row in rows:
        # The guide search also returns channels hidden from the lineup.
        channels = [c for c in row.get("channels") or [] if c.get("id") in visible]
        try:
            begins, ends = parse_time(row["start_time"]), parse_time(row["end_time"])
        except (KeyError, ValueError):
            continue
        # A listing without a channel cannot be watched here.
        if not channels or ends <= start or (end and begins >= end):
            continue
        # Asked about a later day: what starts the evening before and runs
        # past midnight is not on "tomorrow".
        if begins < start and start > utc_now():
            continue
        if is_filler(row, begins, home):
            continue
        props = row.get("custom_properties") or {}
        state = ("live" if props.get("live") else "new" if props.get("new")
                 or props.get("premiere") else
                 "rerun" if props.get("previously_shown") else "")
        episode = str(row.get("sub_title") or "").strip()
        entry = merged.setdefault(
            (ms.title_key(row.get("title")), ms.title_key(episode), begins, state),
            {"title": row.get("title") or "", "start": begins, "end": ends,
             "state": state, "episode": episode, "channels": {}})
        for channel in channels:
            number = channel.get("channel_number")
            entry["channels"][channel_label(channel)] = (
                number if isinstance(number, (int, float)) else float("inf"))
    return sorted(merged.values(), key=lambda e: e["start"])


def clock(moment):
    return moment.strftime("%I:%M %p").lstrip("0")


def when_text(entry, now):
    start, end = entry["start"].astimezone(now.tzinfo), entry["end"].astimezone(now.tzinfo)
    if start <= now:
        return f"on now until {clock(end)}"
    date = f"{start:%a %b} {start.day}"
    days = (start.date() - now.date()).days
    word = {0: f"today ({date})", 1: f"tomorrow ({date})"}.get(days, date)
    return f"{word} at {clock(start)}"


def day_heading(entry, now):
    """Which day an airing belongs to; one already running counts as today."""
    date = max(entry["start"].astimezone(now.tzinfo), now).date()
    days = (date - now.date()).days
    word = {0: "TODAY, ", 1: "TOMORROW, "}.get(days, "")
    return f"{word}{date:%a %b} {date.day}:"


def line(entry, now, with_title=True):
    names = sorted(entry["channels"], key=entry["channels"].get)
    extra = len(names) - MAX_CHANNELS
    text = when_text(entry, now) + " on " + ", ".join(names[:MAX_CHANNELS])
    if extra > 0:
        text += f" and {extra} more channel{'s' if extra > 1 else ''}"
    if entry["state"]:
        text += f" [{entry['state']}]"
    if not with_title:
        return text
    episode = f": {entry['episode']}" if entry["episode"] else ""
    name = STATED_WHEN.sub("", entry["title"] + episode)
    return f"- {name} — {text}"


def ident(entry):
    return entry["title"], entry["episode"], entry["start"]


def sides_of(entry):
    """The two sides of a matchup, however written, or None:
    "Switzerland U20 vs Norway U20" equals "Norway at Switzerland"."""
    for text in (entry["episode"], entry["title"]):
        text = re.sub(r"\([^)]*\)|#\d+|\bU\d\d\b", " ", text)
        sides = re.search(r"([^:]+?)\s+(?:at|vs\.?|@)\s+([^:]+)", text, re.IGNORECASE)
        if sides:
            women = "women" in f"{entry['title']} {entry['episode']}".casefold()
            return frozenset(map(ms.title_key, sides.groups())), women
    return None


def merge_games(games):
    """One entry per game: "Jazz at Kings" on a network and "(8-24) Jazz at
    (4-25) Kings: at Golden 1 Center" on a game channel are the same."""
    def key(entry):
        text = f"{entry['title']} {entry['episode']}"
        return "".join(ms.title_key(re.sub(r"\(\d+(-\d+)+\)", " ", text)))

    out = []
    # Shortest name first: the longer listings begin with it.
    for game in sorted(games, key=lambda e: len(key(e))):
        for kept in out:
            # A bare "NFL Football" is no particular game: need a matchup.
            if (re.search(r"\b(at|vs?|@)\b", f"{kept['title']} {kept['episode']}", re.I)
                    and (key(game).startswith(key(kept))
                         or sides_of(game) == sides_of(kept) is not None)
                    and abs(game["start"] - kept["start"]) <= SAME_GAME
                    and (game["state"] == "rerun") == (kept["state"] == "rerun")):
                kept["channels"].update(game["channels"])
                kept["start"] = min(kept["start"], game["start"])
                kept["end"] = max(kept["end"], game["end"])
                kept["state"] = kept["state"] or game["state"]
                break
        else:
            out.append(game)
    return sorted(out, key=lambda e: e["start"])


def team_of(entry, want):
    """The full name of the side the query means ("Los Angeles Kings"), or
    "" when the listing does not spell out a matchup."""
    for text in (entry["episode"], entry["title"]):
        # Records and rankings: "(8-24) Utah Jazz at #5 Sacramento Kings".
        text = re.sub(r"\([^)]*\)|#\d+", " ", text)
        sides = re.search(r"([^:]+?)\s+(?:at|vs\.?|@)\s+([^:]+)", text, re.IGNORECASE)
        for side in sides.groups() if sides else ():
            side = " ".join(side.split())
            side = re.sub(r"^LA\b", "Los Angeles", side)
            side = re.sub(r"^NY\b", "New York", side)
            if want <= set(ms.title_key(side)):
                return side
    return ""


def by_team(games, query):
    """{team: games} when the query fits more than one team, else {}.

    "Kings" is both Sacramento and Los Angeles; mixed in one list, the first
    game would be taken for the answer.
    """
    want = wanted_words(query)
    teams = {}
    for game in games:
        name = team_of(game, want)
        # The bare nickname does not say which team it is.
        if set(ms.title_key(name)) == want:
            name = ""
        teams.setdefault(ms.title_key(name), (name, []))[1].append(game)
    unclear = teams.pop((), ("", []))[1]
    if len(teams) < 2:
        return {}
    out = {name: found for name, found in teams.values()}
    if unclear:
        out["Team not spelled out"] = unclear
    return out


def wanted_words(query):
    return {w for w in ms.title_key(query) if w not in ("game", "games", "match")}


def find_games(cfg, query, start, end, visible):
    """Sports listings naming every word of the query in title or episode."""
    want = wanted_words(query)
    if not want:
        return []
    rows = search(cfg, {"title": SPORTS, "title_regex": "true"}, start, end,
                  SPORTS_PAGES)
    return [e for e in airings(rows, start, end, visible)
            if want <= set(ms.title_key(f"{e['title']} {e['episode']}"))]


def find(cfg, query, start, end, visible):
    """{"exact", "games", "titled", "mentioned"} airings: the title itself,
    sports naming it, other titles containing it, and, without either of the
    first two, descriptions containing it. Each airing is in one list only."""
    rows = search(cfg, has_words("title", words_of(query)), start, end)
    if not airings(rows, start, end, visible):
        pattern = spelled(query)
        whole = re.compile(rf"\b{pattern}\b", re.IGNORECASE)
        rows = [row for row in search(cfg, {"title": pattern, "title_regex": "true"},
                                      start, end)
                if whole.search(str(row.get("title") or ""))]
    found = airings(rows, start, end, visible)
    exact = [e for e in found if ms.same_title(e["title"], query)
             or ms.same_title(ms.bare(e["title"]), query)]
    seen = {ident(e) for e in exact}

    def fresh(entries):
        out = [e for e in entries if ident(e) not in seen]
        seen.update(map(ident, out))
        return out

    games = merge_games(fresh(find_games(cfg, query, start, end, visible)))
    titled = fresh(found)
    mentioned = []
    if not exact and not games:
        # As one phrase: loose words match half the guide.
        phrase = " ".join(re.sub(r'["\\]', " ", query).split())
        mentioned = fresh(airings(
            search(cfg, has_words("description", [phrase]), start, end),
            start, end, visible))
    return {"exact": exact, "games": games, "titled": titled, "mentioned": mentioned}


def pick(entries, limit, per_title_limit=2):
    """At most per_title_limit airings per title, live and new before reruns, shown in
    time order: one show cannot crowd out the rest."""
    rank = {"live": 0, "new": 1, "": 2, "rerun": 3}
    per_title, chosen = {}, []
    for entry in sorted(entries, key=lambda e: rank[e["state"]]):
        name = ms.title_key(entry["title"])
        per_title[name] = per_title.get(name, 0) + 1
        if per_title[name] <= per_title_limit and len(chosen) < limit:
            chosen.append(entry)
    return sorted(chosen, key=lambda e: e["start"])


def cmd_find(query, day="", user=""):
    query = (query or "").strip()[:MAX_TITLE_LEN]
    if not words_of(query):
        print('usage: media_guide.py find "<title>"')
        return 2
    cfg = guide_config()
    if not cfg:
        return 1

    chosen, own = mz.zone_for(user)
    now = utc_now().astimezone(chosen)
    start, end, on_day = now, None, ""
    if day.strip().casefold() not in ANY_DAY:
        try:
            start, end = day_window(day, now)
        except ValueError:
            print(f'"{day}" is not a day I know: use today, tonight, tomorrow, '
                  "a weekday or YYYY-MM-DD.", file=sys.stderr)
            return 2
        on_day = f" for {day.strip().lower()}"
        if end <= now:
            print(f'"{day}" is in the past; the guide only looks ahead.')
            return 0

    try:
        visible = {c["id"] for c in lineup(cfg)}
        found = find(cfg, query, start, end, visible)
        shorter = re.sub(r"\s+(game|match|show|movie)$", "", query, flags=re.I)
        if not any(found.values()) and shorter != query:
            found = find(cfg, shorter, start, end, visible)
    except ApiError as exc:
        print(f"[guide] {exc}", file=sys.stderr)
        return 1

    exact, games = found["exact"], found["games"]
    if not any(found.values()):
        print(f'"{query}" is not in the TV guide{on_day}. '
              "The guide reaches about a week ahead.")
        return 0

    zone = mz.label(now) + (", the time zone you set" if own else "")
    teams = by_team(games, query)
    if teams:
        games_sections = [
            (f"Games, {name}:", pick(found_games, MAX_TEAM_GAMES, MAX_TEAM_GAMES),
             len(found_games))
            for name, found_games in list(teams.items())[:MAX_TEAMS]]
    else:
        room = MAX_DAY_GAMES if on_day else MAX_GAMES
        games_sections = [("Games:", pick(games, room, room), len(games))]
    if exact:
        print(f'TV guide for "{query}"{on_day} (times are {zone}):')
        sections = [("", exact[:MAX_AIRINGS], len(exact)), *games_sections]
    else:
        print(f'No show is titled exactly "{query}"{on_day} (times are {zone}).')
        sections = games_sections + [
            (heading, pick(found[kind], MAX_LOOSE), len(found[kind]))
            for heading, kind in (("Titles containing it:", "titled"),
                                  ("Mentioned in the description:", "mentioned"))]
    if teams:
        names = [name for name in teams if name != "Team not spelled out"]
        more = f" and {len(names) - MAX_TEAMS} more" if len(names) > MAX_TEAMS else ""
        print(f'"{query}" fits {len(names)} teams: '
              + ", ".join(names[:MAX_TEAMS]) + more + ".")
    for heading, shown, total in sections:
        if not shown:
            continue
        if heading:
            print(heading)
        # Under one heading, listings of different days get retold as one day.
        several_days = len({day_heading(entry, now) for entry in shown}) > 1
        current = ""
        for entry in shown:
            if several_days and day_heading(entry, now) != current:
                current = day_heading(entry, now)
                print(current)
            print(line(entry, now))
        if total > len(shown):
            print(f"(and {total - len(shown)} more airings)")

    # Reruns often come first; the new episode is usually what is wanted.
    fresh = next((e for e in exact if e["state"] in ("new", "live")), None)
    if fresh and fresh is not exact[0]:
        print(f"Next new episode: {line(fresh, now, with_title=False)}")
    if exact and found["titled"]:
        others = list(dict.fromkeys(e["title"] for e in found["titled"]))
        print("Similar titles in the guide: " + ", ".join(others[:MAX_OTHER_TITLES]))
    return 0


# ---------------------------------------------------------------- channels

def fold(text):
    """Lower case without accents. Unlike ms.title_key this keeps every word:
    dropping articles would turn "A&E" into "E"."""
    return "".join(ch for ch in unicodedata.normalize("NFKD", str(text or "").casefold())
                   if not unicodedata.combining(ch))


def letters(text):
    # "+" stays: "ESPN+" is not "ESPN".
    return "".join(re.findall(r"[^\W_]|\+", fold(text)))


def match_channels(channels, query):
    """(exact, close) channels for a name or number."""
    number = re.fullmatch(r"(?:channel\s+)?(\d+(?:\.\d+)?)", fold(query).strip())
    if number:
        value = float(number.group(1))
        exact = [c for c in channels if c["number"] == value]
        # "15" when the lineup only has 15.1 and 15.2.
        return exact, [] if exact else [
            c for c in channels if c["number"] is not None and int(c["number"]) == value]
    want = letters(query)
    if not want:
        return [], []
    # Whole words, however they are joined: "ESPN 2" and "ESPN2", "A&E".
    near = re.compile(r"(?<!\w)" + r"[\W_]*".join(map(re.escape, want)) + r"(?!\w)")
    words = re.findall(r"[^\W_]+", fold(query))
    exact, close = [], []
    for channel in channels:
        name = fold(channel["name"])
        if letters(name) == want:
            exact.append(channel)
        elif near.search(name) or "+" not in want and all(re.search(rf"\b{re.escape(w)}\b", name) for w in words):
            close.append(channel)
    return exact, close


def channel_line(channel):
    number = channel["number"]
    where = f"channel {number:g}" if number is not None else "no channel number"
    return f"- {channel['name']} — {where}, group: {channel['group']}"


# "ABC affiliates", "channels affiliated with ABC", "local NBC stations"
AFFILIATE_WORDS = re.compile(
    r"\b(affiliates?|affiliated|affiliations?|stations?|locals?|channels?|with|of|to|our)\b",
    re.IGNORECASE)
CALL_SIGN = r"[KWC][A-Z]{2,3}(-[A-Z0-9]+)?\b"


def find_affiliates(channels, query):
    """(network, stations) for names like "ABC: WLS Chicago"."""
    network = " ".join(AFFILIATE_WORDS.sub(" ", query).split())
    asked = re.search(r"\b(affiliat|stations?\b)", query, re.IGNORECASE)
    stations = []
    for channel in channels:
        prefix, colon, rest = channel["name"].partition(":")
        # Without the word, need a call sign: "ESPN 8: The Ocho" is a name.
        if (colon and letters(network) and letters(prefix) == letters(network)
                and (asked or re.match(CALL_SIGN, rest.strip()))):
            stations.append(channel)
    return network, stations


def print_affiliates(channels, network, stations):
    label = stations[0]["name"].partition(":")[0].strip()
    print(f"Yes, {len(stations)} {label} station{'s' if len(stations) > 1 else ''}, "
          "by channel group:")
    groups = {}
    for station in stations:
        name = station["name"].partition(":")[2].strip()
        number = f" ({station['number']:g})" if station["number"] is not None else ""
        groups.setdefault(station["group"], []).append(name + number)
    for group, names in groups.items():
        print(f"- {group}: {', '.join(names)}")
    exact, close = match_channels(channels, network)
    others = [c for c in exact + close if c not in stations]
    if others:
        extra = len(others) - MAX_OTHER_TITLES
        print(f'Other channels with "{label}" in the name: ' + ", ".join(
            f"{c['name']} ({c['number']:g})" if c["number"] is not None else c["name"]
            for c in others[:MAX_OTHER_TITLES])
            + (f" and {extra} more" if extra > 0 else ""))


def cmd_channel(query, exact_only=False):
    query = re.sub(r"^the\s+", "", (query or "").strip()[:MAX_TITLE_LEN], flags=re.I)
    if not letters(query):
        print('usage: media_guide.py channel "<name, number or group>"')
        return 2
    cfg = guide_config()
    if not cfg:
        return 1
    try:
        channels = lineup(cfg)
    except ApiError as exc:
        print(f"[guide] {exc}", file=sys.stderr)
        return 1

    exact, close = match_channels(channels, query)
    network, stations = find_affiliates(channels, query)
    if stations and not (exact_only and exact):
        print_affiliates(channels, network, stations)
        return 0
    if exact_only:
        if exact:
            print("\n".join(channel_line(c) for c in exact[:MAX_CHANNEL_LINES]))
        return 0
    if not exact and not close:
        # "the ESPN channel", "Weather Network"
        shorter = re.sub(r"\s+(tv\s+)?(channel|network)$", "", query, flags=re.I)
        if shorter != query:
            exact, close = match_channels(channels, shorter)

    want = letters(re.sub(r"\s+(channels|group)$", "", query, flags=re.I))
    group = next((c["group"] for c in channels if letters(c["group"]) == want), None)
    members = [c for c in channels if c["group"] == group] if group else []

    if exact or close:
        found = exact or close
        # A single channel with the whole query in its name is the one meant:
        # "Redzone" is NFL RedZone.
        print(f'Yes, there is a channel for "{query}":' if len(found) == 1 or exact
              else f'Yes, {len(found)} channels have "{query}" in the name:')
        for channel in found[:MAX_CHANNEL_LINES]:
            print(channel_line(channel))
        if len(found) > MAX_CHANNEL_LINES:
            print(f"(first {MAX_CHANNEL_LINES} of {len(found)} matching channels)")
        if exact and close:
            print("Similar channels: " + ", ".join(
                f"{c['name']} ({c['number']:g})" if c["number"] is not None else c["name"]
                for c in close[:MAX_OTHER_TITLES])
                + (f" and {len(close) - MAX_OTHER_TITLES} more"
                   if len(close) > MAX_OTHER_TITLES else ""))
        if members:
            print(f'There is also a channel group "{group}" with {len(members)} channels.')
    elif members:
        print(f'"{group}" is a channel group with {len(members)} channels:')
        for channel in members[:MAX_GROUP_CHANNELS]:
            number = f"{channel['number']:g} " if channel["number"] is not None else ""
            print(f"- {number}{channel['name']}")
        if len(members) > MAX_GROUP_CHANNELS:
            print(f"(first {MAX_GROUP_CHANNELS} of {len(members)})")
    else:
        # "ESPN News" for ESPNEWS. Short names differ by one letter too
        # easily (TNT, TLC) for a guess to help.
        names = {letters(c["name"]): c for c in reversed(channels)}
        guesses = difflib.get_close_matches(letters(query), names, n=3, cutoff=0.85) \
            if len(letters(query)) >= 5 else []
        print(f'No channel or channel group matches "{query}".'
              + (" Did you mean:" if guesses else ""))
        for guess in guesses:
            print(channel_line(names[guess]))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="media_guide.py", description="Live TV times and channels. Read-only.")
    parser.add_argument("--config", default="",
                        help="KEY=value file read before the .env files")
    sub = parser.add_subparsers(dest="command")
    p_find = sub.add_parser("find", help="upcoming airings of one title")
    p_find.add_argument("--day", default="")
    p_find.add_argument("--user", default="")
    p_find.add_argument("query", nargs="+")
    p_channel = sub.add_parser("channel", help="look up a channel and its group")
    p_channel.add_argument("--exact", action="store_true")
    p_channel.add_argument("query", nargs="+")
    args = parser.parse_args(argv)
    if args.config:
        try:
            apply_config_file(args.config)
        except OSError as exc:
            print(f"cannot read --config: {exc}", file=sys.stderr)
            return 2
    load_default_env_file()
    if args.command == "find":
        return cmd_find(" ".join(args.query), args.day, args.user)
    if args.command == "channel":
        return cmd_channel(" ".join(args.query), args.exact)
    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
