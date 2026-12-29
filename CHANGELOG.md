# Changelog

## 1.0.5

Documentation only. If you run 1.0.4, there is no need to update.

- The README uses placeholders instead of real titles in its examples.

## 1.0.4

The stack did not change. Restart, then refresh open conversations as the README
shows under "Change settings, update, check".

- The bot's instructions name its tools exactly as Hermes does, so it no longer
  has to search for them first.

## 1.0.3

The stack did not change; a restart is enough.

- A server that accepts a connection but answers too slowly gave users a crash
  report. They now get a plain message, and servers get 20 seconds instead of 10.
- "Ready to watch" no longer says nothing was found when it could not check.

## 1.0.2

**Security fix. The stack changed:** recreate the container, or paste the new
stack into Portainer.

- The bot could edit its own skill folder, which holds its rules and scripts,
  through a Hermes tool meant for self-improvement. That tool is now refused,
  the folders are mounted read-only, and self-review is off.
- An update removes files that do not belong in the bot's folders.
- Portainer: `install.py` can leave the stack to Portainer, and `--compose`
  prints what to paste.

An existing `config.yaml` is not changed by an update. To turn self-review off
there too, copy the `skills`, `auxiliary`, `curator` and `display` blocks from
`docker/config.yaml`.

## 1.0.1

- The container runs under its own Compose project name, so it cannot replace
  another stack called `media-bot`.
- The installer keeps settings with digits in their names, and accepts channel
  names as well as IDs.

## 1.0.0

First public release: a Discord bot that answers questions about Sonarr, Radarr,
Seerr and Emby, fixes stuck downloads, and asks the owner before anything is
imported, replaced or removed. Optional: Telegram approvals, SABnzbd and
qBittorrent progress, Maintainerr removal dates, Dispatcharr TV guide.
