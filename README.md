# Telegram Combot REP tags

This Python bot syncs one Telegram group's Combot reputation leaderboard to regular members' tags. It uses Telegram user IDs to match scores and formats tags as `REP : 42`. In Automatic mode, it runs every five minutes by default. Use **Sync now** for an immediate pass.

## Setup

1. Create a Telegram bot with [BotFather](https://t.me/BotFather). Add it to your group as an administrator and enable **Manage Tags**.
2. Enable reputation in the group's Combot settings. Create an API key in [Combot Developer Settings](https://combot.org/settings/developers) using an account with admin access to the group.
3. In PowerShell, open this folder and set your credentials and the group's numeric chat ID. Python 3.9+ is sufficient, with no extra packages.

```powershell
$botToken = Read-Host 'BotFather token' -AsSecureString
$combotKey = Read-Host 'Combot API key' -AsSecureString
$env:TELEGRAM_BOT_TOKEN = [pscredential]::new('bot', $botToken).GetNetworkCredential().Password
$env:COMBOT_API_KEY = [pscredential]::new('combot', $combotKey).GetNetworkCredential().Password
$env:TELEGRAM_CHAT_ID = Read-Host 'Negative Telegram group ID'
python rep_bot.py --dry-run
```

The dry run lists the changes it would make. When ready, start continuous sync in the same terminal.

```powershell
python rep_bot.py
```

Keep the process running for automatic updates. Use `python rep_bot.py --once` for a single write pass. Set `SYNC_INTERVAL_SECONDS` to a positive integer to change the interval.

## Trigger a sync in Telegram

Send `/start` or `/help` in the bot's private chat as a group administrator to show the keyboard and instructions.

- **Manual** pauses future scheduled syncs. A sync already in progress finishes.
- **Automatic** checks Combot for score changes every five minutes by default and starts a check immediately if the bot is idle. The admin who last selects it receives a private report whenever a scheduled pass sets tags.
- **Sync now** starts a single pass in either mode.
- **Status** shows the current mode and whether a sync is active or how the last run ended.
- **Nickname list** or `/nicknames` shows the Telegram display names, user IDs, and observed tags of members checked against Combot. When the list is empty after startup, the bot collects it privately without changing tags.

The bot starts in Automatic mode on first launch and remembers your mode choice across restarts. It stores the mode in a small file next to the script. Only one sync runs at a time, and the bot continues listening for commands during that pass.

Open the bot's private chat and press **Start** so it can send you a report. With `python rep_bot.py` running, send `/repsync` in that private chat or in the configured group as a group administrator. In the group, send from your own account so the bot can identify you. You can also use `/repsync@YourBotUsername` to address the bot directly.

The bot sends a private report with one line per tag set, such as `Rep: 42 set for Alex (123456789)`. Scheduled syncs also log to the console. Each command-triggered sync restarts the automatic sync timer.

Use one running process per bot token. If the bot already has a webhook, disconnect it before using this script's Telegram command listener.

Run `python rep_bot.py --check` to verify Telegram authentication, **Manage Tags**, webhook status, and Combot score access without writing any tags or sending messages. If the console says the bot is waiting for Telegram, it will retry the connection. Once it says the bot is ready, send `/start` in the private chat and look for `Received Telegram menu request in private chat` in the console.

When a member has a nonzero score on the leaderboard, the sync replaces their existing member tag with the REP tag if it differs. An explicit zero clears an existing REP tag. Members absent from the leaderboard have no score to sync. Telegram caps tags at 16 characters, and a score that would exceed that limit is logged and skipped.

The nickname list displays `REP : ∞` for human administrators, including the group owner. The bot also uses it as the Telegram custom title for administrators whose titles Telegram allows it to edit. Telegram restricts that operation to administrators promoted by the bot in a supergroup.

[Combot reputation API](https://combot.org/api/#getrepleaderboard) · [Telegram member-tag API](https://core.telegram.org/bots/api#setchatmembertag)
