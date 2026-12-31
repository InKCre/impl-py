# InKCre

**English** · [简体中文](README.zh-CN.md)

**Search everything you've saved, in one place you host.**

InKCre collects your RSS articles, email, GitHub stars, X bookmarks, Telegram messages and notes into one PostgreSQL database. Search them all together in a web app, or connect Claude, ChatGPT or another MCP client and let it look things up for you. Keyword search needs no AI model and no API key.

[Try it with Docker](#try-it-with-docker) · [What it collects](#what-it-collects) · [Use it from Claude or ChatGPT](#use-it-from-claude-or-chatgpt) · [When to pick something else](#when-to-pick-something-else)

## You remember the story, not the title

> Someone gave up on running Postgres and moved their small websites to SQLite. Where did I read that?

Search for `sqlite postgres`. This is the first result:

> **Some notes on starting to use Django**
>
> …After having a bad experience trying to operate Postgres and not being able to understand what was going on, I decided to run all of my small websites with SQLite instead…
>
> [jvns.ca](https://jvns.ca/blog/2026/01/27/some-notes-on-starting-to-use-django/)

Neither word is in the title, so a list of bookmarks would not have helped. InKCre saved the full article along with its link. You can get the same result by following the steps below.

## Try it with Docker

You need Docker, [uv](https://docs.astral.sh/uv/) and a few minutes. Nothing is compiled. The published image is built for amd64 and has not been tested on Apple silicon or other ARM machines.

**1. Start InKCre**

```sh
mkdir inkcre && cd inkcre
curl -O https://raw.githubusercontent.com/InKCre/impl-py/main/docker-compose.yml
export INKCRE_CORE_IMAGE=ghcr.io/inkcre/impl-py:stable
docker compose up -d --no-build --wait core postgrest
```

On a slow disk, the first start can stop with `postgres-1 is unhealthy` while the database is still being created. Wait a moment and run the last command again.

**2. Collect a blog**

```sh
uv tool install inkcre-cli
inkcre-cli connection set local --input-json '{"base_url":"http://127.0.0.1:8000","jwt_secret":"local-development-jwt-secret-at-least-32-bytes"}'
inkcre-cli extension select inkcre/rss --distribution python --version 0.3.1 --source-repository https://github.com/InKCre/impl-py
inkcre-cli extension enable inkcre/rss
inkcre-cli source create --type extensions.rss.atom.Source --input-json '{"nickname":"Julia Evans","config":{"feed_url":"https://jvns.ca/atom.xml"}}'
inkcre-cli source collect 1
```

For an RSS 2.0 feed, use the type `extensions.rss.rss.Source`. New articles become searchable a minute or two after they are collected.

**3. Search in your browser**

Tell InKCre which address your browser can reach it on:

```sh
docker compose exec core python scripts/configure_peer_runtime.py --peer-id 00000000-0000-4000-8000-000000000002 --http-public-base-url http://127.0.0.1:8000
```

Open [app.inkcre.dev/settings](https://app.inkcre.dev/settings) and add a connection. If the browser asks whether the site may reach your local network, allow it.

| Field | Value |
| --- | --- |
| Connection name | anything you like |
| PostgREST URL | `http://127.0.0.1:3000` |
| JWT signing secret | `local-development-jwt-secret-at-least-32-bytes` |

Save, go to the home page and search for `sqlite postgres`. Each article shows up as a feed entry and as a `text <…>` result. Open the `text` one to read the whole article. The web app can't display the feed entry or its original link yet, but an assistant connected over MCP gets both.

These are development passwords, and every port is open only to your own machine. Set your own `POSTGRES_PASSWORD`, `CORE_DATABASE_PASSWORD`, `POSTGREST_DATABASE_PASSWORD` and `JWT_SECRET` before the first start if you plan to keep the data or make it reachable from elsewhere.

## Use it from Claude or ChatGPT

InKCre includes an MCP server. An assistant connected to it can search your library, read what it finds and follow links between items, so you no longer have to paste notes into the chat. This connects Claude Code to the setup above:

```sh
TOKEN=$(openssl rand -hex 32)
inkcre-cli sink create --type core.mcp.v1 --input-json "{\"nickname\":\"mcp\",\"config\":{\"pat\":\"$TOKEN\"}}"
inkcre-cli sink enable 1
claude mcp add --transport http inkcre http://127.0.0.1:8000/sinks/1/mcp --header "Authorization: Bearer $TOKEN"
```

The token gives access to the whole library, so treat it like a password. ChatGPT needs a public HTTPS address. See the [ChatGPT guide](https://inkcre.dev/guide/sinks/chatgpt).

## What it collects

| From | What you can search later | What you need |
| --- | --- | --- |
| [RSS and Atom](https://inkcre.dev/guide/sources/rss) | Entries, and the full article when the site allows it | A feed URL |
| [Email](https://inkcre.dev/guide/sources/mail) | Messages, newsletters, contacts and attachment names, from IMAP or old mbox, Maildir and EML files | An IMAP login or exported files |
| [GitHub](https://inkcre.dev/guide/sources/github) | Your stars and star lists | A GitHub token |
| [X (Twitter)](https://inkcre.dev/guide/sources/twitter) | Your bookmarks, plus notes you leave by replying to the bookmarked post | An X developer app |
| [Telegram](https://inkcre.dev/guide/sources/telegram) | Messages you send or forward to your own bot | A bot token |
| [Notes](https://inkcre.dev/guide/sources/memos) | What you write in an app that works with Memos | A Memos-compatible app |
| Calendar and contacts | Events, tasks and contacts from CalDAV and CardDAV apps | An app that syncs over DAV |
| Bilibili | Videos in your own favorites folders | A signed-in browser |

The [browser extension](https://github.com/InKCre/impl-ts) saves web pages and selected text. Each source is a separate [extension](extensions/), so you install only what you use, and you can write your own.

## When to pick something else

- **You want a polished bookmark or read-later app with mobile apps.** Look at [Karakeep](https://github.com/karakeep-app/karakeep), [Linkwarden](https://github.com/linkwarden/linkwarden) or [wallabag](https://github.com/wallabag/wallabag). InKCre is for searching across places that those apps don't cover together.
- **You want somewhere to write and organize notes.** Use Obsidian or [Memos](https://github.com/usememos/memos). InKCre can take in notes from Memos-compatible apps.
- **You want a coding agent to remember project rules.** Put them in `AGENTS.md` or `CLAUDE.md`.
- **You need a backup.** InKCre does not promise a complete copy of any account. Keep your original exports.

## Good to know

- InKCre is under active development, and setup still takes some comfort with a terminal.
- Searching by meaning instead of exact words needs an embedding model that you set up yourself, either local or from a provider.
- One installation is for one person or a group that trusts each other. It does not separate users.

## Run it and work on it

[Deployment and maintenance](docs/index.md) · [Command line](cli/README.md) · [Extensions](extensions/README.md) · [Contributing](CONTRIBUTING.md) · [Discussions](https://github.com/orgs/InKCre/discussions)

This repository holds the InKCre server, command line and Python extensions. The code is licensed under [GPL-3.0](LICENSE). Some extensions carry their own license.
