<!-- markdownlint-disable MD033 -->
<h1 align="center">DotaWatch</h1>

<p align="center">A Telegram bot that follows professional Dota 2 matches and publishes illustrated draft previews and match results.</p>

<p align="center">
  <img alt="Python" src="https://img.shields.io/badge/-Python-3776AB?style=flat-square&amp;logo=python&amp;logoColor=white" />
  <img alt="Docker" src="https://img.shields.io/badge/-Docker-2496ED?style=flat-square&amp;logo=docker&amp;logoColor=white" />
  <img alt="Telegram Bot API" src="https://img.shields.io/badge/-Telegram_Bot_API-26A5E4?style=flat-square&amp;logo=telegram&amp;logoColor=white" />
  <img alt="Pillow" src="https://img.shields.io/badge/-Pillow-3776AB?style=flat-square" />
  <a href="https://github.com/abdukabirov/dotawatch/actions/workflows/release.yml"><img alt="Release" src="https://github.com/abdukabirov/dotawatch/actions/workflows/release.yml/badge.svg" /></a>
</p>

<p align="center">
  <strong>Version 1.0.2</strong>
  &nbsp;|&nbsp;
  <a href="https://t.me/dotawatch">Telegram Channel</a>
  &nbsp;|&nbsp;
  <a href="https://github.com/abdukabirov/dotawatch/releases/latest">Latest Release</a>
  &nbsp;|&nbsp;
  <a href="CHANGELOG.md">Changelog</a>
</p>
<!-- markdownlint-enable MD033 -->

## Overview

DotaWatch checks professional Dota 2 matches in configured tier-one tournaments, combines match and draft data from OpenDota, Steam, and STRATZ, and publishes preview and result cards to a configured Telegram channel.

Both cards show [Game 1 of 1win vs Team Liquid](https://www.opendota.com/matches/9140260774) at DreamLeague Season 30 on 13 December 2026.

## Match Result

1win won the opening game of the BO3 in 50:26 with 33 kills to Team Liquid's 27.

![DreamLeague Season 30, Game 1 — 1win vs Team Liquid, player stats and items](docs/images/match-result.png)

## Match Preview — Picks & Bans

The draft shows each player's hero and the seven bans per side, with 1win on Radiant and Team Liquid on Dire.

![DreamLeague Season 30, Game 1 — picks and bans for 1win and Team Liquid](docs/images/match-preview-picks-bans.png)

## Features

- Discovers live and recently completed professional matches from configured tier-one tournaments.
- Builds draft previews from available team, player, pick, and ban data. The default readiness threshold is 14 bans; missing data is not invented.
- Publishes result cards with winner, kill score, duration, player statistics, items, neutral items, buffs, and available team and hero images.
- Combines OpenDota snapshots with Steam live-game context and optional STRATZ match enrichment.
- Checks for new matches every four minutes by default and processes up to six finished-match candidates per cycle.
- Persists delivery and match state so the bot can recover across restarts and avoid duplicate posts.
- Provides CLI commands for validation, queue diagnostics, individual match posts, and match or league backfills.

## Requirements and installation

- Python 3.12.
- A Telegram bot token from [@BotFather](https://t.me/BotFather).
- A Telegram channel where the bot has permission to post.
- Provider API keys are optional; without them, the corresponding enrichment may be unavailable.

### Windows PowerShell

~~~powershell
git clone https://github.com/abdukabirov/dotawatch.git
cd dotawatch
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
$env:TELEGRAM_TOKEN = "your-telegram-bot-token"
$env:CHANNEL_ID = "@your_channel"
python bot.py --validate-config
~~~

### Linux and macOS

~~~bash
git clone https://github.com/abdukabirov/dotawatch.git
cd dotawatch
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
export TELEGRAM_TOKEN="your-telegram-bot-token"
export CHANNEL_ID="@your_channel"
python bot.py --validate-config
~~~

The configuration check prints **Runtime config is valid.** when required settings are present. Start scheduled operation with **python bot.py** only after confirming the configured channel; scheduled and manual posting commands can send real Telegram messages.

## Configuration

The process reads environment variables. It does not load **.env** automatically. For local Python runs, set variables in your shell or use the supported secret files in the repository root. For Docker, **--env-file .env** passes variables into the container. Do not commit credentials.

| Variable | Description |
| --- | --- |
| TELEGRAM_TOKEN | Telegram bot token; use `telegram_token.txt` locally or set the environment variable. |
| CHANNEL_ID | Set this to your own Telegram channel username or numeric chat ID. |
| STEAM_API_KEY, STRATZ_TOKEN, OPENDOTA_API_KEY | Optional provider credentials; each can be set in the environment or its matching local secret file. |
| STATE_FILE | Optional state path; defaults to `data/bot_state.json`. |

## CLI

Run `python bot.py --help` to see available commands. `--validate-config` and `--queue-status` do not post. Scheduled operation, manual posting, and backfill commands can publish to the configured Telegram channel.

## Development and tests

Install Python dependencies with:

~~~bash
python -m pip install -r requirements.txt
~~~

Run the offline unit and regression suite:

~~~bash
python -m unittest discover -s tests -v
~~~

The suite uses mocked provider and Telegram boundaries; it does not require live provider APIs or send Telegram messages. Compile the application sources with:

~~~bash
python -m compileall -q *.py src tests
~~~

## CI, releases, and changelog

The GitHub Actions workflow runs on pull requests and pushes to **master**. Its **test-and-build** job installs Python and Node dependencies, compiles Python sources, checks the CLI, runs the offline test suite, and builds the Docker image. The **release** job runs only after a push to **master** and a successful build.

Semantic Release uses Conventional Commits, updates **CHANGELOG.md** and the README version marker, creates the version tag, and publishes the GitHub Release. Node.js 26 is used in CI; **package.json** declares compatible release-tooling versions. Do not run **npm run release** locally unless you intend to publish a release.

## Docker and Railway

The Docker image installs the pinned Python requirements and bundled font support, then starts **python bot.py**.

~~~bash
docker build -t dotawatch:local .
docker run --name dotawatch --env-file .env \
  -v dotawatch-data:/app/data \
  dotawatch:local
~~~

The volume keeps **data/bot_state.json** and application data across container replacements. **railway.toml** selects the Dockerfile builder and configures **ON_FAILURE** restarts with up to 10 retries. Configure credentials in the Railway service and attach a persistent volume at **/app/data**; the volume mount is not declared in **railway.toml**.

## Limitations

- Match and player fields depend on coverage and availability from external providers.
- Optional provider keys enable enrichment but do not guarantee that every field is returned.
- The bot needs a Telegram token and channel posting permission to publish.
- If the Steam CDN or a team-logo source is unavailable, an image may use the renderer's fallback treatment.
- Railway persistent storage must be configured on the service; the repository configuration does not create the volume.

## License

Licensed under the [MIT License](LICENSE).
