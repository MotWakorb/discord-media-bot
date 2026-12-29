#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for media_guide.py — offline, against a fake guide search.

Run from the bundle root:  python3 tests/test_media_guide.py

The fake applies the same word, time and paging rules as Dispatcharr's
/api/epg/programs/search/. The clock is fixed at Sunday 2026-12-27 16:30 CST.
"""
import contextlib
import datetime
import io
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "docker", "skills", "home-media-bot", "scripts"))

import media_guide as mg

checks = failures = 0


def check(name, cond, detail=""):
    global checks, failures
    checks += 1
    if cond:
        print(f"  ok  {name}")
    else:
        failures += 1
        print(f"FAIL  {name}  {detail}")


CHANNELS = {
    247: (247.0, "247 | Game Show Network"), 98: (98.0, "98 | NBC: KARE Minneapolis"),
    15: (15.1, "15.1 | NBC: WTMJ Milwaukee"), 89: (89.0, "89 | CBS: KIMT Austin"),
    80: (80.0, "80 | ABC: WLS Chicago"), 546: (546.0, "546 | The Movie Channel"),
    7: (7.0, "Plain Name"), 999: (999.0, "999 | Hidden One"),
}
GROUPS = [{"id": 1, "name": "Cable Channels"}, {"id": 2, "name": "Milwaukee Locals"},
          {"id": 3, "name": "NHL"}, {"id": 4, "name": "Unused"}]
SUMMARY = [{"id": n, "channel_number": c[0], "name": c[1], "channel_group_id": 1}
           for n, c in CHANNELS.items() if n != 999]


def show(title, start, minutes=30, on=(247,), sub=None, about="", **props):
    begins = datetime.datetime.fromisoformat(start + "+00:00")
    ends = begins + datetime.timedelta(minutes=minutes)
    return {"title": title, "sub_title": sub, "description": about,
            "start_time": begins.isoformat().replace("+00:00", "Z"),
            "end_time": ends.isoformat().replace("+00:00", "Z"),
            "custom_properties": props or None,
            "channels": [{"id": n, "channel_number": CHANNELS[n][0],
                          "name": CHANNELS[n][1]} for n in on]}


class Guide:
    def __init__(self, rows):
        self.rows, self.calls = rows, []

    def __call__(self, base, key, path, params=None):
        if path == mg.CHANNELS_PATH:
            return SUMMARY
        if path == mg.GROUPS_PATH:
            return GROUPS
        assert path == mg.SEARCH_PATH, path
        self.calls.append(params)
        field = "title" if "title" in params else "description"
        if params.get(f"{field}_regex") == "true":
            patterns = [params[field]]
        else:
            assert params[f"{field}_whole_words"] == "true"
            patterns = [rf"\b{re.escape(w)}\b"
                        for w in re.findall(r'"([^"]*)"', params[field])]
        hits = [r for r in self.rows
                if all(re.search(p, r[field] or "", re.I) for p in patterns)
                and mg.parse_time(r["end_time"]) >= mg.parse_time(params["end_after"])
                and ("start_before" not in params or mg.parse_time(r["start_time"])
                     <= mg.parse_time(params["start_before"]))]
        hits.sort(key=lambda r: r["start_time"])
        first = (params["page"] - 1) * params["page_size"]
        last = first + params["page_size"]
        return {"count": len(hits), "results": hits[first:last],
                "next": "more" if last < len(hits) else None}


def ask(query, rows, day="", zone=None, user=""):
    os.environ.update({"DISPATCHARR_URL": "http://guide.test:9191/",
                       "DISPATCHARR_API_KEY": "unit"})
    os.environ.pop("MEDIA_BOT_TIMEZONE", None)
    if zone:
        os.environ["MEDIA_BOT_TIMEZONE"] = zone
    mg.guide_get = rows if callable(rows) else Guide(rows)
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = mg.cmd_find(query, day, user)
    return code, out.getvalue(), err.getvalue()


real_get = mg.guide_get
mg.utc_now = lambda: datetime.datetime(2026, 12, 27, 22, 30, tzinfo=datetime.timezone.utc)

# Taken from the live guide.
LIVE = [
    show("Double Jeopardy", "2026-12-27T23:10", 110, on=(546,)),
    show("Celebrity Jeopardy!", "2026-12-28T00:00", 60, previously_shown=True),
    show("Jeopardy!", "2026-12-28T07:00", on=(98,), previously_shown=True),
    show("Jeopardy!", "2026-12-28T20:00", previously_shown=True),
    show("Jeopardy!", "2026-12-28T21:30", on=(89,), sub="S41 Second Chance", previously_shown=True),
    show("Jeopardy!", "2026-12-28T21:30", on=(80,), new=True),
    show("Jeopardy!", "2026-12-28T22:30", on=(89,), new=True),
    show("Jeopardy!", "2026-12-28T22:30", on=(98,), new=True),
    show("Jeopardy!", "2026-12-28T22:30", on=(15,), new=True),
]

print("== time and channel ==")
code, out, err = ask("jeopardy", LIVE)
lines = out.splitlines()
check("header names the zone", code == 0 and "times are CST" in lines[0], out + err)
check("first airing, local time, channel number and name", lines[1] ==
      "- Jeopardy! — tomorrow (Mon Dec 28) at 1:00 AM on channel 98 (NBC: KARE Minneapolis) [rerun]", lines[1])
check("same time on several channels is one line, by number",
      "at 4:30 PM on channel 15.1 (NBC: WTMJ Milwaukee), channel 89 (CBS: KIMT Austin), "
      "channel 98 (NBC: KARE Minneapolis) [new]" in out, out)
check("new and rerun at the same time stay apart",
      "3:30 PM on channel 80 (ABC: WLS Chicago) [new]" in out
      and "3:30 PM on channel 89 (CBS: KIMT Austin) [rerun]" in out, out)
check("next new episode pointed out",
      "Next new episode: tomorrow (Mon Dec 28) at 3:30 PM on channel 80" in out, out)
check("other titles only named", "Similar titles in the guide: Double Jeopardy, "
      "Celebrity Jeopardy!" in out and "- Double" not in out, out)
code, out, err = ask("News", [show("News", "2026-12-27T22:00", 60, on=(7,), live=True)])
check("on now", "- News — on now until 5:00 PM on channel 7 (Plain Name) [live]" in out, out)
code, out, err = ask("News", [show("News", "2026-12-31T18:00")])
check("later date", "Thu Dec 31 at 12:00 PM" in out and "today" not in out, out)
code, out, err = ask("News", [show("News", "2026-12-28T01:00")], zone="America/New_York")
check("zone setting", "today (Sun Dec 27) at 8:00 PM" in out and "EST" in out, out)
code, out, err = ask("News", [show("News", "2026-12-28T01:00")], zone="Mars/Base")
check("bad zone falls back to labelled UTC", "times are UTC" in out and "unknown time zone" in err, out)

print("== days ==")
week = [show("Quiz", f"2026-12-{d}T{h}:00") for d, h in
        ((27, 23), (28, "04"), (28, "07"), (28, 23), (30, 23))]
for day, want in (("today", ["5:00 PM", "10:00 PM"]), ("tonight", ["5:00 PM", "10:00 PM", "1:00 AM"]),
                  ("tomorrow", ["1:00 AM", "5:00 PM"]), ("Wednesday", ["5:00 PM"]),
                  ("2026-12-30", ["5:00 PM"])):
    code, out, err = ask("Quiz", week, day)
    check(day, re.findall(r" at (\d+:\d\d [AP]M)", out) == want, out)
code, out, err = ask("Quiz", week, "Friday")
check("nothing that day", '"Quiz" is not in the TV guide for friday' in out, out)
code, out, err = ask("Quiz", week, "2026-12-01")
check("past day", "in the past" in out, out)
code, out, err = ask("Quiz", week, "someday")
check("unknown day", code == 2 and "not a day I know" in err)

print("== matching ==")
code, out, err = ask("Air", [show("Fairy Tail", "2026-12-28T01:00")])
check("part of a word is not a match", "not in the TV guide" in out, out)
code, out, err = ask("Greys Anatomy", [show("Grey's Anatomy", "2026-12-28T01:00")])
check("missing apostrophe", "- Grey's Anatomy — today" in out, out)
code, out, err = ask("spiderman", [show("Spider-Man", "2026-12-28T01:00")])
check("missing hyphen", "- Spider-Man — today" in out and "exactly" not in out, out)
code, out, err = ask("mash", [show("M*A*S*H", "2026-12-28T01:00")])
check("M*A*S*H", "- M*A*S*H — today" in out, out)
code, out, err = ask("Law and Order", [show("Law & Order", "2026-12-28T01:00")])
check("and / &", "- Law & Order — today" in out and "exactly" not in out, out)
games = [show("NFL: Packers at Bears", "2026-12-28T01:20", 180, live=True)]
code, out, err = ask("Packers", games)
check("game channel with the teams in the title", 'No show is titled exactly "Packers"' in out
      and "Games:\n- NFL: Packers at Bears — today (Sun Dec 27) at 7:20 PM" in out, out)
code, out, err = ask("Packers", [show("NFL Football", "2026-12-28T01:20", about="Packers visit Chicago")])
check("found by description", "Mentioned in the description:\n- NFL Football" in out, out)
talk = [show("Packers Live", f"2026-12-{d}T00:30", previously_shown=True) for d in (29, 30)]
code, out, err = ask("Packers", talk + [show("NFL Football", "2026-12-31T01:20", 180, about="The Green Bay Packers visit Chicago", live=True)])
check("a talk show does not hide the game", "Titles containing it:\nTOMORROW, Mon Dec 28:\n- Packers Live" in out
      and "Mentioned in the description:\n- NFL Football — Wed Dec 30 at 7:20 PM" in out, out)
check("\"Packers game\"", "- NFL: Packers at Bears" in ask("Packers game", games)[1])
sunday = [show("NFL Football", "2026-12-28T01:20", 180, on=(15, 98), sub="Green Bay Packers at Chicago Bears", live=True),
          show("NFL Football", "2026-12-28T01:20", 180, on=(89,), sub="Dallas Cowboys at New York Giants", live=True),
          show("College Basketball", "2026-12-29T01:00", 120, on=(80,), sub="Iowa at Wisconsin", live=True)]
code, out, err = ask("Packers", talk + sunday)
check("network game found by episode name, listed first, right channels only",
      "Games:\n- NFL Football: Green Bay Packers at Chicago Bears — today (Sun Dec 27) at 7:20 PM on "
      "channel 15.1 (NBC: WTMJ Milwaukee), channel 98 (NBC: KARE Minneapolis) [live]\nTitles containing it:\n"
      "TOMORROW, Mon Dec 28:\n- Packers Live" in out and "Cowboys" not in out, out)
kings = "NBA Basketball: (8-24) Utah Jazz at (4-25) Sacramento Kings"
code, out, err = ask("Sacramento Kings", [
    show("NBA Basketball", "2026-12-27T23:00", 150, on=(98,), sub="Utah Jazz at Sacramento Kings", live=True),
    show(kings, "2026-12-27T23:10", 170, on=(80,), sub="at Golden 1 Center, Sacramento, CA", live=True),
    show("NBA Basketball", "2026-12-28T06:00", 150, on=(98,), sub="Utah Jazz at Sacramento Kings", previously_shown=True),
    show("UPCOMING: (8-24) Utah Jazz at (4-25) Sacramento Kings at 5:00 PM CST", "2026-12-27T18:00", 300, on=(80,)),
    show("No Sacramento Kings Game Today", "2026-12-28T12:00", 360, on=(80,), sub="Next game: Tuesday"),
    show("NBA Basketball", "2026-12-28T08:00", 60, on=(80,), sub="Postgame: Utah Jazz at Sacramento Kings"),
    show("NBA Basketball: Postgame: Utah Jazz at Sacramento Kings", "2026-12-28T09:00", 60, on=(80,)),
    show("NBA Basketball: Postgame", "2026-12-28T09:30", 60, on=(80,), sub="Utah Jazz at Sacramento Kings"),
    show("Talk", "2026-12-28T10:00", about="The Sacramento Kings", live=True)])
check("one line per game, filler dropped, replay kept apart", out.count("\n- ") == 2
      and "- NBA Basketball: Utah Jazz at Sacramento Kings — today (Sun Dec 27) at 5:00 PM on channel 80 "
      "(ABC: WLS Chicago), channel 98 (NBC: KARE Minneapolis) [live]" in out and "[rerun]" in out, out)
nhl = [show("NHL Hockey", f"2026-12-{d}T03:00", 150, on=(89,), sub=sub, live=True) for d, sub in
       ((29, "Los Angeles Kings at Anaheim Ducks"), (30, "Dallas Stars at LA Kings"))]
nba = [show("NBA Basketball", "2026-12-27T23:00", 150, on=(98,), sub="Utah Jazz at Sacramento Kings", live=True),
       show("NBA Basketball: (20-11) Philadelphia 76ers at (4-25) Sacramento Kings", "2026-12-30T03:00", on=(80,), live=True)]
code, out, err = ask("Kings", nba + nhl)
check("one nickname, two teams: split and announced",
      '"Kings" fits 2 teams: Sacramento Kings, Los Angeles Kings.' in out
      and re.search(r"Games, Sacramento Kings:\nTODAY.*\n- NBA.*\n.*\n- NBA.*\n"
                        r"Games, Los Angeles Kings:\nTOMORROW.*\n- NHL.*\n.*\n- NHL", out)
      and "Games:" not in out, out)
code, out, err = ask("Kings", nba + nhl[:1] + [show("Hockey Night", "2026-12-31T03:00", sub="Kings at Rangers")])
check("bare nickname listed apart", "Games, Team not spelled out:\n- Hockey Night" in out
      and "fits 2 teams" in out, out)
code, out, err = ask("Los Angeles Kings", nba + nhl)
check("full name gives one team", "Games:\n- NHL Hockey" in out and "Sacramento" not in out
      and "fits" not in out, out)
code, out, err = ask("Sacramento Kings", nba + nhl)
check("no split for one team", "Games:\nTODAY, Sun Dec 27:\n- NBA" in out and "Los Angeles" not in out, out)
code, out, err = ask("NFL", sunday)
def iihf(start, on, sub, title="IIHF Hockey", **kw):
    return show(title, start, 150, on=(on,), sub=sub, live=True, **kw)


# 5:24 PM, as asked: USA and Canada play tomorrow.
juniors = [iihf("2026-12-27T21:00", 80, "Sweden at Slovakia"),
           iihf("2026-12-28T01:30", 89, "Finland at Germany"),
           iihf("2026-12-28T01:30", 98, "Germany U20 vs Finland U20"),
           iihf("2026-12-28T20:30", 7, "United States at Slovakia"),
           iihf("2026-12-28T23:00", 15, "Latvia at Canada")]
code, out, err = ask("IIHF", juniors, "any")
today, _, tomorrow = out.partition("TOMORROW, Mon Dec 28:")
check("days under separate headings", "TODAY, Sun Dec 27:\n- IIHF Hockey: Sweden" in today
      and "United States" not in today and "Canada" not in today
      and "United States" in tomorrow and "Canada" in tomorrow, out)
check("same matchup written two ways is one game", out.count("Germany") == 1
      and "channel 89 (CBS: KIMT Austin), channel 98" in out, out)
check("a league title without the sport's name is searched", "Games:" in ask("Slovakia", [
    show("2027 IIHF World Junior Championship", "2026-12-28T20:30", sub="United States at Slovakia")])[1])
code, out, err = ask("IIHF", juniors, "today")
check("only today's games for today", "United States" not in out and "Canada" not in out
      and out.count("\n- ") == 2 and "TODAY," not in out, out)
around = [
    show("IIHF WJC Upcoming: Latvia at Canada", "2026-12-27T06:00", 1440, on=(15,), sub="5:00 PM CST"),
    show("IIHF WJC", "2026-12-27T06:00", 1440, on=(7,), sub="Coming up: United States at Slovakia"),
    show("IIHF WJC: United States at Slovakia at 2:30 PM CST", "2026-12-27T18:00", 360, on=(7,)),
    show("IIHF WJC Postgame: Sweden at Slovakia", "2026-12-27T22:00", 480, on=(80,)),
    show("IIHF WJC", "2026-12-27T22:00", 480, on=(80,), sub="Czechia at Latvia - Postgame")]
code, out, err = ask("IIHF", juniors + around, "today")
check("placeholders around a game are not games", "Canada" not in out and "United States" not in out
      and "ostgame" not in out and out.count("\n- ") == 2, out)
code, out, err = ask("IIHF", [show("IIHF WJC: Latvia at Canada: 5:00 PM CST at Some Arena",
                                   "2026-12-28T23:00", 150, on=(15,), live=True),
                              show("IIHF World Junior Pregame", "2026-12-28T22:30", on=(7,), live=True)])
check("a game stating its own start time stays, so does a pregame show",
      "Latvia at Canada" in out and "Junior Pregame" in out, out)
check("a quiz final is not filler", "Final: Mo Rocca" in ask("Celebrity Jeopardy", [
    show("Celebrity Jeopardy!", "2026-12-28T01:00", 60, sub="Final: Mo Rocca and Katie Nolan")])[1])
both = [show("College Basketball", "2026-12-28T01:00", on=(7,), sub="Iowa at Ohio"),
        show("Women's College Basketball", "2026-12-28T01:00", on=(80,), sub="Iowa at Ohio")]
check("men's and women's games stay apart", ask("Iowa", both)[1].count("\n- ") == 2)
overnight = [show("Quiz", "2026-12-28T05:00", 150), show("Quiz", "2026-12-28T20:00")]
code, out, err = ask("Quiz", overnight, "tomorrow")
check("a show running past midnight is not tomorrow's", "11:00 PM" not in out and "2:00 PM" in out, out)
check("it is still tonight's", "11:00 PM" in ask("Quiz", overnight, "tonight")[1]
      and "11:00 PM" in ask("Quiz", overnight, "today")[1])
check("a show already running is still on today", "on now until" in ask("Quiz", [
    show("Quiz", "2026-12-27T22:00", 60)], "today")[1])
busy = [show("NHL Hockey", "2026-12-28T01:00", on=(7,), sub=f"Team{i} at Club{i}") for i in range(12)]
check("a full day is not cut to six", ask("NHL", busy, "today")[1].count("\n- ") == 12)
code, out, err = ask("NFL", sunday)
check("a league is not a team", "fits" not in out and "Games:" in out, out)
check("a real postgame show is not filler", "- Kings Postgame Live" in ask("Kings", [
    show("Kings Postgame Live", "2026-12-28T02:00")])[1])
code, out, err = ask("NFL", [show("NFL Football", "2026-12-28T01:20", on=(7,), live=True),
                             show("NFL Football", "2026-12-28T01:20", on=(89,), sub="Dallas Cowboys at New York Giants", live=True)])
check("a game without teams is not merged into another", out.count("\n- NFL Football") == 2, out)
code, out, err = ask("Packers game", sunday)
check("the word game is not required", out.count("\n- ") == 1 and "Packers at Chicago" in out, out)
code, out, err = ask("NFL Football", sunday)
check("two games at the same time stay apart", out.count("\n- NFL Football: ") == 2
      and "Games:" not in out, out)
code, out, err = ask("Wild", [show("Wild", "2026-12-28T03:00"),
                              show("NHL Hockey", "2026-12-28T02:00", sub="Minnesota Wild at Dallas Stars", live=True)])
check("a film with a team's name does not hide the game", "- Wild — today" in out
      and "Games:\n- NHL Hockey: Minnesota Wild" in out, out)
check("sports on other days respected", "not in the TV guide" in ask("Wisconsin", sunday, "today")[1]
      and "Iowa at Wisconsin" in ask("Wisconsin", sunday, "tomorrow")[1])
code, out, err = ask("Game Show Network", [show("NFL GameDay", "2026-12-28T01:00",
                     about="A game recap show on the network")])
check("description needs the phrase, not loose words", "not in the TV guide" in out, out)
code, out, err = ask("Trek", [show(f"Trek {n}", f"2026-12-28T0{n}:00", previously_shown=True) for n in range(1, 8)]
                     + [show("Trek Live", "2026-12-30T01:00", live=True)])
keep, mg.SPORTS_PAGES, mg.PAGE_SIZE = (mg.SPORTS_PAGES, mg.PAGE_SIZE), 1, 1
err = ask("Packers", sunday)[2]
mg.SPORTS_PAGES, mg.PAGE_SIZE = keep
check("cut-off search is admitted", "were not searched" in err, err)
check("live beats reruns when space is short", "- Trek Live" in out, out)
many = [show("Star Trek", f"2026-12-28T{h:02}:00") for h in range(1, 9)]
code, out, err = ask("Trek", many + [show("Trek Nation", "2026-12-29T01:00")])
check("one title cannot crowd out others", out.count("- Star Trek") == 2 and "- Trek Nation" in out, out)
code, out, err = ask("Quiz", [show("Quiz", "2026-12-28T01:00", on=())])
check("listing without a channel ignored", "not in the TV guide" in out, out)
code, out, err = ask("Quiz", [show("Quiz", "2026-12-28T01:00", on=(999, 7)),
                              show("Quiz", "2026-12-28T02:00", on=(999,))])
check("hidden channels never offered", "Hidden" not in out and "channel 7 (Plain Name)" in out
      and out.count("\n- ") == 1, out)
code, out, err = ask("Quiz", [show("Quiz", f"2026-12-28T{h:02}:00") for h in range(1, 12)])
check("long lists capped and announced", "(and 5 more airings)" in out and out.count("\n- ") == 6, out)
mg.PAGE_SIZE, keep = 3, mg.PAGE_SIZE
code, out, err = ask("Quiz", [show("Quiz Kids", f"2026-12-28T0{h}:00") for h in range(1, 5)]
                     + [show("Quiz", "2026-12-28T09:00")])
mg.PAGE_SIZE = keep
check("exact title on a later page found", "- Quiz — tomorrow" in out, out)
guide = Guide([])
ask('Cat) OR "Dog', guide)
check("operators cannot be injected", all(
    c.get("title") == mg.SPORTS or re.fullmatch(r'"[^"]+"( AND "\w+")*|\w(\\W\*\w)*', c.get("title") or c.get("description"))
    for c in guide.calls),
      guide.calls)

print("== a user's own time zone ==")
import json
import tempfile

store = os.path.join(tempfile.mkdtemp(), "zones.json")
os.environ["MEDIA_BOT_TIMEZONES_FILE"] = store
with open(store, "w") as handle:
    json.dump({"discord:1": "America/Los_Angeles", "discord:2": "Europe/London"}, handle)
late = [show("Quiz", "2026-12-28T07:00")]
code, out, err = ask("Quiz", late)
check("default user", "tomorrow (Mon Dec 28) at 1:00 AM" in out and "times are CST)" in out, out)
code, out, err = ask("Quiz", late, user="discord:1")
check("own zone moves the time and the day", "today (Sun Dec 27) at 11:00 PM" in out
      and "times are PST, the time zone you set" in out, out)
check("today is the user's today", "11:00 PM" in ask("Quiz", late, "today", user="discord:1")[1]
      and "not in the TV guide" in ask("Quiz", late, "today")[1]
      and "7:00 AM" in ask("Quiz", late, "tomorrow", user="discord:2")[1])
code, out, err = ask("IIHF", juniors + around, "today", user="discord:1")
check("placeholders are still recognised in another zone", "Canada" not in out
      and "United States" not in out and "ostgame" not in out, out)
code, out, err = ask("Canucks", [show(
    "NHL Hockey: (1-2) Los Angeles Kings at (3-4) Vancouver Canucks", "2026-12-29T02:30", 150,
    sub="Monday, December 28, 2026, 8:30 PM CST at Rogers Arena", live=True)], user="discord:1")
check("a Central time inside a title does not contradict the answer", "6:30 PM" in out
      and "8:30 PM" not in out and "CST" not in out and "at Rogers Arena" in out, out)
os.environ.pop("MEDIA_BOT_TIMEZONES_FILE")

print("== channel lookup ==")


def lookup(query, exact=False):
    mg.guide_get = lambda base, key, path, params=None: (
        GROUPS if path == mg.GROUPS_PATH else [
            {"id": i, "channel_number": number, "name": name, "channel_group_id": group}
            for i, (number, name, group) in enumerate([
                (206.0, "206 | ESPN", 1), (207.0, "207 | ESPN2", 1), (15.1, "15.1 | NBC: WTMJ Milwaukee", 2),
                (15.2, "15.2 | MeTV: WTMJ Milwaukee", 2), (118.0, "118 | A&E", 1), (119.0, "119 | E!", 1),
                (362.0, "362 | The Weather Channel", 1), (None, "Oddball", 77), (411.0, "411 | ESPNEWS", 1), (120.0, "120 | TLC", 1), (426.0, "426 | NFL RedZone", 1),
                (27.1, "27.1 | ABC: WISN Milwaukee", 2), (80.0, "80 | ABC: WLS Chicago", 1),
                (81.0, "81 | ABC: KABC Los Angeles", 1), (500.0, "500 | ABC News Live", 1),
                (410.0, "410 | ESPN 8: The Ocho", 1), (1501.0, "1501 | ESPN+ 01", 1), (1502.0, "1502 | ESPN+ 02", 1)]
                + [(800.0 + i, f"NHL: Team {i}", 3) for i in range(45)])])
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = mg.cmd_channel(query, exact)
    return code, out.getvalue()


code, out = lookup("espn")
check("exists, with number and group; similar ones only named", code == 0 and out ==
      'Yes, there is a channel for "espn":\n- ESPN — channel 206, group: Cable Channels\n'
      "Similar channels: ESPN 8: The Ocho (410), ESPN+ 01 (1501), ESPN+ 02 (1502)\n", out)
code, out = lookup("ESPN+")
check("ESPN+ is not ESPN", "- ESPN —" not in out and "- ESPN+ 01 — channel 1501" in out, out)
check("spacing ignored", "- ESPN2 — channel 207" in lookup("ESPN 2")[1], lookup("ESPN 2")[1])
check("A&E is not E", lookup("A&E")[1].count("\n- ") == 1 and "- A&E —" in lookup("A&E")[1])
check("article and suffix", "- The Weather Channel —" in lookup("the weather channel")[1]
      and "- ESPN —" in lookup("ESPN channel")[1])
code, out = lookup("WTMJ")
check("call sign finds both", 'Yes, 2 channels have "WTMJ" in the name:' in out
      and out.count("group: Milwaukee Locals") == 2, out)
check("by number", "- ESPN —" in lookup("206")[1] and "- ESPN —" in lookup("channel 206")[1])
check("whole number finds its subchannels", lookup("15")[1].count("\n- ") == 2, lookup("15")[1])
want = ("Yes, 3 ABC stations, by channel group:\n- Milwaukee Locals: WISN Milwaukee (27.1)\n"
        "- Cable Channels: WLS Chicago (80), KABC Los Angeles (81)\n"
        'Other channels with "ABC" in the name: ABC News Live (500)\n')
for asked in ("ABC", "ABC affiliates", "channels affiliated with ABC", "local abc stations"):
    check(f"affiliates: {asked}", lookup(asked)[1] == want, lookup(asked)[1])
check("one city", "- ABC: WISN Milwaukee — channel 27.1" in lookup("ABC Milwaukee")[1], lookup("ABC Milwaukee")[1])
check("a colon alone is not an affiliate", "- ESPN 8: The Ocho — channel 410" in lookup("ESPN 8")[1]
      and "stations" not in lookup("ESPN 8")[1], lookup("ESPN 8")[1])
check("no affiliates", "No channel or channel group matches" in lookup("Telemundo affiliates")[1])
check("group of the same name still listed", "is a channel group with" in lookup("Milwaukee Locals")[1])
for typed in ("Redzone", "Red Zone"):
    check(f"{typed} is a plain yes", lookup(typed)[1] == f'Yes, there is a channel for "{typed}":\n'
          "- NFL RedZone — channel 426, group: Cable Channels\n", lookup(typed)[1])
for typed in ("ESPNNEWS", "ESPN News"):
    check(f"near miss {typed}", lookup(typed)[1] == f'No channel or channel group matches "{typed}". '
          "Did you mean:\n- ESPNEWS — channel 411, group: Cable Channels\n", lookup(typed)[1])
check("no guessing on short names", "Did you mean" not in lookup("TLD")[1])
check("missing", lookup("HBO")[1] == 'No channel or channel group matches "HBO".\n')
check("no number, unknown group", "- Oddball — no channel number, group: no group" in lookup("oddball")[1])
code, out = lookup("Milwaukee Locals")
check("group listed", '"Milwaukee Locals" is a channel group with 3 channels:' in out
      and "- 15.1 NBC: WTMJ Milwaukee" in out, out)
code, out = lookup("NHL")
check("name and group both matched, capped", "(first 10 of 45 matching channels)" in out
      and 'channel group "NHL" with 45 channels' in out, out)
check("exact mode", lookup("ESPN", True)[1] == "- ESPN — channel 206, group: Cable Channels\n"
      and lookup("WTMJ", True)[1] == "")

print("== problems ==")


def down(*_args):
    raise mg.ApiError("cannot reach the guide server")


code, out, err = ask("Quiz", down)
check("outage is not reported as absence", code == 1 and not out and "cannot reach" in err)
check("empty title", ask("  ", [])[0] == 2)
mg.guide_get = down
with contextlib.redirect_stderr(io.StringIO()):
    check("channel lookup outage", mg.cmd_channel("ESPN") == 1)
os.environ.pop("DISPATCHARR_API_KEY")
with contextlib.redirect_stderr(io.StringIO()) as err:
    code = mg.cmd_find("Quiz")
check("not configured", code == 1 and "not configured" in err.getvalue())

seen = []


class Reply(io.BytesIO):
    pass


opener, mg.urllib.request.urlopen = mg.urllib.request.urlopen, (
    lambda req, timeout=None: seen.append(req) or Reply(b"{}"))
real_get("http://guide.test", "unit", mg.SEARCH_PATH, {"title": '"a" AND "b"'})
mg.urllib.request.urlopen = opener
check("a GET to the search path, encoded, key only in a header",
      seen[0].get_method() == "GET" and seen[0].full_url
      == "http://guide.test/api/epg/programs/search/?title=%22a%22%20AND%20%22b%22"
      and seen[0].get_header("X-api-key") == "unit", seen[0].full_url)

print()
print(f"{checks - failures}/{checks} checks passed")
sys.exit(1 if failures else 0)
