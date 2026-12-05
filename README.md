# UEL Discord Bot

A standalone Python Discord bot for Unmatched EGO League. It is separate from the existing UEL stats bot and UEL Tsundere bot. It reads official teams, players, fixtures, results, aggregate statistics and standings from the UEL website. It submits result data only after administrator approval, using the website's secure `POST /api/bot/results` endpoint.

The bot's own SQLite database stores scheduling state and temporary workflow data. It does **not** replace the website as the official league database.

## 1. What is included

- `/slot`, `/slots`, `/slotcancel`: persistent fixture slot picker. Each team's manager/assistant chooses independently; kickoff locks automatically only when both choose the same available slot.
- Persistent 19-slot configuration. Times are stored in UTC; Discord timestamps render in each viewer's local timezone.
- Team overlap protection with a configurable match duration.
- Reusable Coderoom pool, message-count threshold, automatic role permissions, retry window and administrator alerts.
- Attendance buttons for registered players and configured team staff, including separate player/staff counts.
- Manager-only roster dropdowns for lineups.
- Five-digit match codes, provisional random BLUE/RED and BALL assignments, optional referee, and ordered home/away region choices.
- Screenshot OCR using an OpenAI vision model, roster-name matching, confidence flags, admin correction, approval/rejection and foul deductions.
- Website result submission with bearer-token authentication, idempotency and retry support.
- Profile cards, statistics/leaderboards, standings and a current-data `/ask` assistant.
- Admin configuration, audit history and automatic website-data refresh.
- Railway worker startup and persistent SQLite storage.

## 2. Verified website integration

The project was built against the source and API documentation in `xcloudxburstx-spec/uel-league-control`.

### Read endpoint

`GET /api/public/data` returns the current public website data. The bot consumes `teams`, `players`, `fixtures`, `matches`, `standings` and `season`. Player stats exposed by this endpoint are aggregate totals.

The public response does **not** currently expose:

- a per-player current-season stats object;
- a computed official market-value field;
- team Discord role IDs;
- a home/away field on fixtures;
- a fixture ID field accepted by the result-write endpoint.

Accordingly, the bot does not invent season splits or market values. Discord team roles and manager/assistant identities are configured in the bot. A website result records the approved match and the booking reference in its notes, but the current endpoint does not link that result row directly to a fixture record. This is a website API limitation, not a bot-side fixture association.

### Result endpoint

`POST /api/bot/results` expects the documented result format:

- `Authorization: Bearer <BOT_API_TOKEN>`
- `Idempotency-Key: <stable unique key>`
- `Content-Type: application/json`
- `team_a_id`, `team_b_id`, `match_date`, `matchday`, `notes`, `legs`, and optional `fouls`.

Every active website roster member from both teams is included in each submitted leg. Players not listed in the screenshot are sent as `played: false` with zero statistics. OCR `intercepts` become website `tackles`; Passes and the separate SCORE value are not sent.

**Important workflow detail:** the website endpoint creates one match record containing a `legs` array (1–8 legs). It does not expose an endpoint to append one separately approved leg to an existing match. Therefore each screenshot/leg can be reviewed and approved independently in Discord, but the bot sends the complete set of approved legs together in one idempotent API request once all configured legs are approved. The website performs official aggregation, awards and foul deduction handling.

The endpoint does not accept raw OCR output; only the approved, normalized result payload is submitted.

## 3. Requirements

- Python 3.11 or newer (Railway runtime file selects Python 3.12).
- A Discord application/bot token.
- A Discord server where the bot can access the team roles and existing Coderoom channels.
- The website's `BOT_API_TOKEN` set on both services for result submissions.
- An OpenAI API key for screenshot OCR and `/ask`. Without it, the rest of the bot can start, but OCR and natural-language AI answers are unavailable.
- A Railway persistent volume mounted at `/data`.

## 4. Discord application setup

In the Discord Developer Portal:

1. Create a **new** application and bot. This bot is distinct from all existing UEL bots.
2. Enable **Server Members Intent** and **Message Content Intent** (the latter is needed for `!profile`, `!goals`, etc.).
3. Invite it with OAuth2 scopes `bot` and `applications.commands`.
4. Grant permissions appropriate to your server. Coderoom allocation needs **Manage Channels** to edit channels and **Manage Roles** to edit permission overwrites, plus View Channels, Send Messages, Read Message History, Embed Links and Attach Files. Discord's API requires Manage Roles when modifying channel permission overwrites; it also limits which permissions the bot can grant to those it already has in the guild/channel. Keep the bot role above the team roles it must manage.
5. For optional nickname updates when an official market-value field becomes available, also grant Manage Nicknames and keep the bot role above the members it needs to edit. The current website does not expose official computed market values, so this feature will presently skip updates.
6. Do not give the bot Administrator unless your server policy explicitly requires it.

## 5. Local installation

```bash
python -m venv .venv
# Windows PowerShell:
.\.venv\Scripts\Activate.ps1
# Windows Command Prompt:
.venv\Scripts\activate.bat
# macOS/Linux:
source .venv/bin/activate
pip install -r requirements.txt
# Windows Command Prompt:
copy .env.example .env
# macOS/Linux:
cp .env.example .env
```

Fill in `.env`, then run:

```bash
python bot.py
```

The bot syncs slash commands to `DISCORD_GUILD_ID` when provided. If omitted, it syncs globally (global command propagation can take longer).

## 6. Railway deployment

1. Put this project in its own GitHub repository. Do not combine it with the website repository or either existing bot project.
2. Create a new Railway project/service from that repository.
3. Attach a persistent volume and mount it at `/data`.
4. Set `DATA_DIR=/data` and `DATABASE_PATH=/data/uel_bot.sqlite3` so the SQLite database lives on that volume.
5. Add the remaining environment variables below. Railway uses `Procfile` (`worker: python bot.py`). The service is a worker and does not need an HTTP port.
5. Deploy and check the service logs for the Discord login and initial website sync messages.

### Environment variables

| Variable | Required | Purpose |
|---|---:|---|
| `DISCORD_TOKEN` | Yes | New bot token |
| `DISCORD_GUILD_ID` | Recommended | Your UEL server ID; guild-scoped slash command sync |
| `WEBSITE_URL` | Yes | Website base URL, default is the current UEL Railway website |
| `BOT_API_TOKEN` | For result writes | Same fresh secret as the website service |
| `DATA_DIR` | Recommended | `/data` Railway volume mount |
| `DATABASE_PATH` | Recommended | `/data/uel_bot.sqlite3` |
| `ADMIN_ROLE_IDS` | Optional | Comma-separated additional admin role IDs |
| `ADMIN_CHANNEL_ID` | Recommended | Alerts and allocation failures |
| `RESULT_REVIEW_CHANNEL_ID` | Recommended | OCR preview and approve/reject channel |
| `CODEROOM_CHANNEL_IDS` | Optional | Comma-separated existing Coderoom channel IDs; can also use `/setcoderooms` |
| `OPENAI_API_KEY` | For OCR/AI | OpenAI API key |
| `OPENAI_ENABLED` | Optional | `true` or `false` |
| `OCR_MODEL` | Optional | Defaults to `gpt-4o-mini` |
| `ASSISTANT_MODEL` | Optional | Defaults to `gpt-4o-mini` |
| `EXPECTED_LEGS` | Optional | Default legs expected per fixture (2) |
| `ROOM_MESSAGE_THRESHOLD` | Optional | Coderooms with this many recent messages are skipped (50) |
| `ROOM_RETRY_SECONDS` | Optional | Retry interval (300 seconds) |
| `ROOM_RETRY_WINDOW_SECONDS` | Optional | Maximum Coderoom retry window (3600 seconds) |
| `SCHEDULER_POLL_SECONDS` | Optional | DB scheduler polling interval (20 seconds) |
| `WEBSITE_SYNC_INTERVAL_SECONDS` | Optional | Website data refresh interval (600 seconds) |
| `MINIMUM_PLAYERS_PER_TEAM` | Optional | Minimum player confirmations before short-attendance alert; default 0 disables it |
| `LINEUP_SIZE` | Optional | Defaults to 0, requiring `/setlineupsize` before lineups can be submitted |
| `DEFAULT_TIMEZONE` | Optional | Display/default reference timezone; default `Asia/Dhaka` |

**Secret handling:** the earlier `BOT_API_TOKEN` value was posted in this conversation. Generate a new long random secret before production, set that value in both the website and bot Railway services, and redeploy the website so the endpoint loads it. Do not paste the new secret into Discord or commit it to GitHub. The ZIP contains no live token or API key.

## 7. First-time administrator setup

After the bot is online, run these commands in the UEL server:

1. `/syncdata` — import website teams, players and fixtures.
2. `/teams` — get website team IDs.
3. `/setteamrole team_id role` — map each website team to its Discord team role. The website's public API intentionally omits role IDs, so this mapping is manual.
4. `/setteamstaff team_id manager assistant` — set the manager and optional assistant. Use `/addteamassistant` for extra assistants. These staff mappings control who can book and accept matches.
5. `/setcoderooms channel_ids` — configure the existing reusable text channels, using mentions or comma-separated IDs.
6. `/setadminchannel channel` and `/setreviewchannel channel` — configure notifications and OCR review.
7. `/setslot` — configure each of the 16 kickoff slot numbers with an ISO-8601 time including its timezone, for example `2026-12-12T19:00:00+06:00`. Do not use example timestamps as permanent slot values.
8. `/setlineupsize` — configure the actual UEL lineup count. The bot deliberately does not assume it.
9. `/setmatchduration` — set the overlap protection window. The default used before you change it is 120 minutes.
10. `/setminattendance` — set the attendance threshold. Default 0 disables short-attendance alerts until the league's minimum is confirmed.
11. `/setupstatus` — review what remains unconfigured.

Before match preparation is used, an administrator must set the home team for each booking with `/sethome`. The website fixture schema does not identify home/away. The match-code workflow currently randomizes BLUE/RED and BALL independently as a provisional implementation; confirm the precise UEL randomization procedure with league administrators before live use. The region ordering itself is home team first, away team second.

## 8. User workflow

### Booking

- A configured manager/assistant (or UEL admin) runs `/slot` and selects a website fixture. The bot posts a public fixture panel with separate dropdowns for Team A and Team B.
- Each team's configured manager/assistant chooses its own slot from the available configured slots (1–16). Either team can change its choice while the panel remains open.
- The kickoff locks and creates a confirmed booking only when both teams choose the same available slot. The bot's DB polling scheduler opens a free Coderoom at the configured start time. Bookings survive restarts because the scheduler reads stored booking rows instead of relying on in-memory timers.
- `/slots` shows configured times and active bookings. `/slotcancel` cancels a pending/confirmed booking. Administrators can use `/forceopen` to retry room allocation.

### Match preparation

- Players and managers confirm attendance in the Coderoom panel.
- If the configured player minimum is not met, the bot alerts admins and does not auto-cancel. `/delaymatch` records a delay or moves a not-yet-opened booking.
- Each team's manager/assistant uses `/lineup` and selects the configured number of official roster players.
- An admin sets home/away with `/sethome`; optional referee can be assigned with `/setreferee`.
- Once both lineups and home designation are present, the bot posts the five-digit code, provisional BLUE/RED and BALL assignments, and region order. Managers record region choices with `/region`.

### Screenshot results

- A registered player, team manager/assistant or UEL admin uses `/submitresult` with booking ID, leg number and screenshot.
- OCR reads the five visible columns in order: Goals / Assists / Passes / Intercepts / Saves. Passes and SCORE are ignored; Intercepts are later submitted as Tackles.
- The preview is sent to the review channel. Low confidence or unmatched names are flagged.
- Admins correct the rows with `/correctresult` (JSON containing a `players` array) and may attach foul deductions with `/addfoul`.
- Admins approve/reject each leg using the review buttons. Once every expected leg is approved, the bot sends the approved legs in one request to the website. `/retryresult` retries safely with the same idempotency key if the website call failed or timed out.

Example correction JSON:

```json
{
  "players": [
    {
      "name": "Player One",
      "discord_id": "123456789012345678",
      "goals": 2,
      "assists": 1,
      "passes": 12,
      "intercepts": 3,
      "saves": 0,
      "confidence": 1.0
    }
  ],
  "notes": []
}
```

Use official website Discord IDs. `passes` and `confidence` are retained for review context but are not submitted as UEL stats.

## 9. Commands

### Player commands

- `!profile [@member]` / `/profile` — PNG player card.
- `!stats [@member]` / `/stats` — goals, assists, tackles, saves, MVPs and MOTMs.
- `!goals [page]`, `!assists [page]`, `!tackles [page]`, `!saves [page]`, `!mvps [page]`, `!motms [page]` — paginated leaderboards.
- `!standings` / `/standings` — official website standings.
- `/ask question` — AI assistant based on current website data.
- `!values` — explains whether the website currently exposes official market values.
- `!totw` — reserved until an official Team of the Week selection rule is provided.

Stats and profiles currently use website aggregate totals. The current website response does not provide a separate per-season stats collection, so the bot does not label aggregate totals as current-season totals.

### Scheduling and match workflow

- `/slot`, `/slots`, `/slotcancel`
- `/lineup`, `/region`, `/submitresult`
- `/correctresult`, `/addfoul`, `/pendingresults`, `/retryresult`
- `/sethome`, `/setreferee`, `/delaymatch`, `/setexpectedlegs`

### Administration

- `/syncdata`, `/setupstatus`, `/teams`
- `/setteamrole`, `/setteamstaff`, `/addteamassistant`
- `/setcoderooms`, `/setadminchannel`, `/setreviewchannel`
- `/setslot`, `/disable_slot`, `/setlineupsize`, `/setmatchduration`, `/setminattendance`
- `/forceopen`, `/auditlog`

The current website has no bot-facing manual-stat-add/remove API. For official corrections outside a new screenshot submission, use the website's existing admin workflow; the bot does not write directly to its SQLite database.

## 10. Operational and known limitations

- There has been no live Discord login, Railway deployment, OCR-provider call, or live website result post in this build environment. Those require your credentials and deployment configuration.
- The current bot API route in the website reuses the existing admin result handler by setting Flask session flags after bearer-token authentication. Before production, that route should be reviewed and ideally refactored to call a shared internal result-processing function rather than mutating browser-session state.
- The current bot API accepts a match payload with a `legs` array but not a `fixture_id`, so it cannot mark a website fixture completed or attach a result record to that fixture.
- The bot cannot retrieve season-separated totals or official computed market values from the current public API. It will not invent them or update nicknames with guessed values.
- Team of the Week ranking rules and the precise UEL BLUE/RED/BALL randomization procedures were not specified in the source material; no official TOTW formula is invented, and the random assignment implementation is labelled provisional.
- Discord channel role-overwrite updates require the bot to have Manage Channels and access to every configured team role.
- Screenshot OCR is an AI extraction aid, not an authority. Admin review is mandatory before the website write.

## 11. Tests

Install development tools and run:

```bash
pip install -r requirements-dev.txt
python -m compileall -q .
python -m pytest -q
```

The included tests cover SQLite initialization/settings persistence, OCR-name matching, required validation, the exact website result-payload mapping, inclusion of absent roster players and the preservation of per-leg data. They do not replace a real test Discord server, a real OCR screenshot set, or a Railway/API integration test.
