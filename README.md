# Discord Media Bot

A Discord bot for people who share your media server. They ask in plain English
whether something is available, downloading or stuck, and report wrong episodes.
The bot answers from live data and asks you before it imports, replaces or
removes anything.

It is a locked-down [Hermes Agent](https://hermes-agent.nousresearch.com/docs)
in one Docker container. It opens no ports.

**You need**

- A machine that is always on, with Docker Compose and Python 3.9 or newer
- **Sonarr, Radarr, Seerr and Emby**, reachable from that machine
- A Discord server where you may add bots
- An AI model behind an OpenAI-compatible address: a paid service, or your own
  with Ollama, vLLM or similar. It must support tool calls and at least 64,000
  tokens of context

**Optional:** Telegram for approving with a button, SABnzbd and qBittorrent for
live progress, Maintainerr for removal dates, Dispatcharr for the TV guide.

**Not supported:** Plex and Jellyfin.

## What the bot can do

People @mention the bot or DM it and ask in plain English. `help` lists
everything with examples; `help with TV` shows one topic.

### Look something up

| Ask | Answer |
|---|---|
| `Is <movie> available?` | One verdict from Seerr, Sonarr/Radarr, Emby and the cleanup log: requested, downloading, ready, or removed and when |
| `Is <show> downloading?` / `What's downloading right now?` | Percent done, time left and the download app, or why it is waiting: its turn, paused, stalled, unpacking |
| `Is anything stuck?` / `Why is <title> stuck?` | The reason in plain words, for failed downloads and failed imports |
| `What seasons of <show> do we have?` / `Where do I find <title> on Emby?` | Seasons and episodes, and the Emby library they are in |
| `What are we missing?` | How many monitored items have no file |
| `What time is <show> on?` / `When does <team> play?` | Dispatcharr's guide, about a week ahead, with channels. Games are found by team, also when only the episode name has it |
| `Do we have <channel>?` / `What channels are <network> affiliates?` | Channel number and group |
| `Set my time zone to Eastern` | TV times and "today" follow that person's zone, in DMs and channels |

### Fix something

| Ask | What happens | Approval |
|---|---|---|
| `Retry <title>` | Cancels a stuck download and searches again | Only if the result would be lower quality |
| `Search for <title>` | Starts a new search for something missing | No |
| `Rescan Emby for <title>` / `Rescan the folder for <title>` | Picks up files that are there but not showing | No |
| `<show> S01E02 is the wrong episode` / `The audio is out of sync on <movie>` | Finds a different release and swaps it in | **Always** |
| `Import <title>` | Adds a finished download that Sonarr/Radarr refused | **Always** |
| `Remove the <title> download` | Takes a bad download out of the queue | **Always** |

`What's waiting for approval?` lists open requests.

### How approvals work

The owner gets a Telegram message with the details and **Approve** / **Deny**
buttons. Only the owner's taps count, and the bot's model cannot approve
anything. The person who asked only hears that a request was sent.

- **Replace:** approving starts the new download, then deletes the old file
  right away. If the download cannot start, nothing is deleted. The owner gets a
  second message when the new file is in, or if it failed.
- **Import:** files are checked when asked and again when approved. Harmful file
  types, samples and files of another title or episode are never imported.

### How a replacement is chosen

Releases are judged by name; the bot cannot watch the video.

- **Shows:** the right episode name wins, whatever its number. Next comes a
  release without an episode name, which the bot calls a guess. One named after
  a different episode is never used.
- **Movies:** name and year must fit.
- Releases tried before, and anything Sonarr/Radarr rejects for size, quality or
  the blocklist, are skipped. Saying it is still wrong moves on to the next one.

### What it does not do

- Create, approve or deny requests in Seerr.
- Say who requested something, or show paths, addresses or keys.
- Show downloads that Sonarr or Radarr did not ask for.

## Install

### 1. Create the Discord bot

1. [Discord Developer Portal](https://discord.com/developers/applications) → **New Application** → name it (e.g. "Media Status").
2. **Bot** page:
   - Authorization Flow → **Public Bot: ON**.
   - Privileged Gateway Intents → enable **Message Content Intent** and **Server Members Intent**. Without Message Content the bot never comes online — this is the #1 setup failure.
   - **Reset Token** → copy it. Treat it like a password.
3. **Installation** page — configure the invite link and bot permissions:
   1. **Installation Contexts** → enable **Guild Install**.
   2. **Install Link** → select **Discord Provided Link** (this reveals **Default Install Settings** below).
   3. In **Default Install Settings** (Guild Install row): add scopes `bot` and `applications.commands`. Choosing `bot` reveals a **Permissions** menu — check these 8:
      **View Channels, Send Messages, Embed Links, Attach Files, Read Message History, Add Reactions, Create Public Threads, Send Messages in Threads.**
      You never type an integer here — Discord computes it from the checkboxes (the equivalent integer is `309237763136`).
   4. **Save Changes**, then copy the install link the page shows.

   *Alternative — manual URL (skips the portal fields entirely):*

   ```
   https://discord.com/oauth2/authorize?client_id=YOUR_APP_ID&scope=bot+applications.commands&permissions=309237763136
   ```

   Replace `YOUR_APP_ID` with your Application ID (**General Information** page). The
   `permissions=` parameter is where the integer is set — `117760` = minimal,
   `309237763136` = recommended (above), `309240908864` = recommended + voice
   Connect/Speak.
4. Open the invite URL, pick your server, and authorize (you need **Manage Server**
   on it). Permission changes never apply to an existing invite — re-invite with the
   updated link/URL.

### 2. Create the Telegram bot (optional)

Message [@BotFather](https://t.me/BotFather), send `/newbot` and keep the token.
Open your new bot and press **Start**, or it cannot write to you. Ask
[@userinfobot](https://t.me/userinfobot) for your numeric user ID.

Without Telegram, requests wait until you approve them on the machine itself; see
[Approving without Telegram](#approving-without-telegram).

### 3. Run the installer

Download the zip from the [latest release](../../releases/latest), then on the
machine that will run the bot:

```bash
unzip discord-media-bot-*.zip
cd discord-media-bot-*/
python3 install.py
```

It asks for names, addresses and keys, and tests each one as you go. Keys are
typed hidden and saved only in `~/media-bot/.env`. Use `--dir` for another
folder. Use your machine's network address, never `localhost`: inside Docker
that means the bot itself.

### 4. Start it

```bash
cd ~/media-bot
docker compose up -d
```

**With Portainer:** say yes when the installer asks, then print the stack with
`python3 install.py --compose`. In Portainer, go to **Stacks > Add stack**, name
it `discord-media-bot`, paste it and deploy. Portainer then owns the stack, and
the bot's folder has no compose file. The stack holds no keys.

Say `help` to the bot in Discord.

## Change settings, update, check

```bash
python3 install.py            # asks again; Enter keeps what is saved
python3 install.py --check    # tests every connection, changes nothing
python3 install.py --update   # run from a newer release: new bot, same settings
```

After changing settings or updating, run `docker compose up -d --force-recreate`
in the bot's folder. With Portainer, restart `media-bot`, and paste the stack
again when the changelog says it changed. The previous files
are kept in `backups/`, which contains your keys too.

Open conversations keep the old instructions until you run:

```bash
docker exec -u "$(id -u)" -e HOME=/opt/data -e HERMES_HOME=/opt/data media-bot /opt/hermes/.venv/bin/hermes sessions refresh-prompts
```

An update rewrites `SOUL.md`, `SKILL.md`, the scripts and the plugin. Your
`.env` and `config.yaml` are left alone. Setting `MEDIA_BOT_ALLOW_REPAIR=false`
in `.env` makes the bot read-only.

## Approving without Telegram

```bash
docker exec media-bot /opt/hermes/.venv/bin/python3 /opt/data/skills/home-media-bot/scripts/media_repair.py pending
docker exec -u "$(id -u)" -e HERMES_HOME=/opt/data media-bot /opt/hermes/.venv/bin/python3 /opt/data/skills/home-media-bot/scripts/media_repair.py pending --approve KEY
```

## How it is kept safe

Limits are in code, not only in the bot's instructions:

- In Discord the model has no terminal, files, web or code. Its only way to your
  servers is a fixed set of tools.
- It cannot change its own rules or code: the tool for that is refused, and
  those folders are read-only in the container.
- No tool can approve a request. Approvals come from your Telegram account or
  from the machine itself.
- Seerr, Maintainerr, Dispatcharr and the download apps are only read.
- Imports, replacements, removals and retries at lower quality always wait for you.
- Every change is written to an audit log in the bot's folder.

What people ask, and what the tools answer, goes to the AI service you choose.

## Episodes with the wrong number

Release groups and Sonarr sometimes number a show differently, and episodes end
up in each other's places. These tools compare the episode name in the release
with Sonarr's titles. From the release folder:

```bash
docker exec -u "$(id -u)" media-bot mkdir -p /tmp/tools
for f in tools/*.py; do docker cp "$f" media-bot:/tmp/tools/; done
docker exec -u "$(id -u)" -e HERMES_HOME=/opt/data media-bot /opt/hermes/.venv/bin/python3 -u /tmp/tools/misfiled_check.py
```

| Tool | Use |
|---|---|
| `misfiled_check.py` | Looks through every show. Changes nothing |
| `reorder_episodes.py "Show"` | Prints a plan; add `--apply` to carry it out |
| `delete_duplicate.py "Show" S01E03 S01E02` | Deletes the first of two files of the same episode, after you type `delete` |

Play an episode before and after moving anything. Do not repeat an `--apply`
that uses `--move`: it would move the files again. Deletions are permanent
unless Sonarr's recycle bin is set.

## If something is wrong

| Problem | Look at |
|---|---|
| The bot stays offline | `docker logs media-bot`. Usually the token or the two intents; `python3 install.py --check` tests both |
| It ignores someone | Their ID must be in `DISCORD_ALLOWED_USERS`, or they need a role in `DISCORD_ALLOWED_ROLES`. In channels they have to @mention it |
| It ignores direct messages | DMs work for people listed by ID, not by role |
| It is online but never answers | The AI service: address, key, model name, or less than 64,000 tokens of context |
| "Cannot be reached" | The address must work from the machine that runs the bot, and not be `localhost` |
| Approve does nothing | Only the account in `TELEGRAM_HOME_CHANNEL` can approve |

## Development

The scripts use only Python's standard library, except the tool server, which
needs the `mcp` package that comes with Hermes. Each test file runs by itself:

```bash
for t in tests/test_*.py; do python3 "$t"; done
```

To release, update `CHANGELOG.md` and the version in `SKILL.md`, then push a tag
like `v1.2.0`. GitHub runs the tests and publishes the zip.

## License

Copyright (C) 2026 MotWakorb. [AGPL-3.0-or-later](LICENSE), without any warranty.

If you change the bot and let others use it, the license requires you to offer
them your version's source code. Set `MEDIA_BOT_SOURCE_URL` in `.env` to where
it is; the bot shows it in `help`.
