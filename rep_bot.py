import argparse
import json
import logging
import os
import re
import socket
import ssl
import time
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from http.client import HTTPException, HTTPSConnection
from pathlib import Path
from threading import Event
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPSHandler, Request, build_opener, urlopen


class ApiError(Exception):
    def __init__(self, service, method, code=None, retry_after=0, detail="invalid API response"):
        super().__init__(f"{service} {method} failed ({f'HTTP {code}' if code else detail})")
        self.code = code
        self.retry_after = retry_after


def connect_telegram(address, timeout, source_address=None):
    host, port = address
    if host.lower() != "api.telegram.org":
        return socket.create_connection(address, timeout, source_address)

    # Prefer the IPv4 route that passed the operator's Telegram connectivity test.
    # Keep IPv6 available and bound the wait for each address before falling back.
    addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    addresses.sort(key=lambda entry: entry[0] != socket.AF_INET)
    last_error = OSError("No Telegram addresses found")
    for family, kind, protocol, _, target in addresses:
        connection = socket.socket(family, kind, protocol)
        try:
            connection.settimeout(min(timeout, 5))
            if source_address:
                connection.bind(source_address)
            connection.connect(target)
            connection.settimeout(timeout)
            return connection
        except OSError as error:
            connection.close()
            last_error = error
    raise last_error


class TelegramConnection(HTTPSConnection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = connect_telegram


class TelegramHTTPSHandler(HTTPSHandler):
    def https_open(self, request):
        return self.do_open(TelegramConnection, request, context=self._context)


TELEGRAM_OPENER = build_opener(TelegramHTTPSHandler())


def api_request(service, base, method, **params):
    request = Request(f"{base}/{method}", data=urlencode(params).encode("ascii"))
    open_request = TELEGRAM_OPENER.open if service == "Telegram" else urlopen
    try:
        with open_request(request, timeout=30) as response:
            payload = json.load(response, parse_float=Decimal)
    except HTTPError as error:
        with error:
            try:
                parameters = json.load(error).get("parameters", {})
                retry_after = int(parameters.get("retry_after", error.headers.get("Retry-After", 0)))
            except (ValueError, AttributeError, TypeError):
                retry_after = 0
        raise ApiError(service, method, error.code, retry_after) from None
    except (URLError, OSError) as error:
        reason = error.reason if isinstance(error, URLError) else error
        detail = "network connection failed"
        if isinstance(reason, socket.gaierror):
            detail = "DNS lookup failed"
        elif isinstance(reason, ssl.SSLError):
            detail = "TLS connection failed"
        elif isinstance(reason, TimeoutError):
            detail = "connection timed out"
        raise ApiError(service, method, detail=detail) from None
    except (ValueError, HTTPException):
        raise ApiError(service, method) from None
    if not isinstance(payload, dict):
        raise ApiError(service, method)
    if payload.get("ok") is not True or "result" not in payload:
        code = payload.get("error_code")
        parameters = payload.get("parameters")
        delay = parameters.get("retry_after", 0) if isinstance(parameters, dict) else 0
        raise ApiError(service, method, code if type(code) is int else None,
                       delay if type(delay) is int and delay > 0 else 0)
    return payload["result"]


def api(service, base, method, **params):
    # Retry reads without replaying a tag update or sending a duplicate DM.
    attempts = 3 if method in ("getMe", "getChatMember", "getChatAdministrators",
                               "getRepLeaderboard") else 1
    for attempt in range(attempts):
        try:
            return api_request(service, base, method, **params)
        except ApiError as error:
            transient = error.code is None or error.code in (500, 502, 503, 504)
            if not transient or attempt == attempts - 1:
                raise
            delay = 2 ** attempt
            logging.warning("%s. Retrying in %d s.", error, delay)
            time.sleep(delay)


def reputation_scores(combot, chat_id):
    scores = {}
    cursor = {}
    seen = set()
    while True:
        page = combot("getRepLeaderboard", chat_id=chat_id, show_admins="false", **cursor)
        if (not isinstance(page, dict) or not isinstance(page.get("users"), list)
                or type(page.get("has_more")) is not bool):
            raise ValueError("Combot returned an invalid leaderboard page.")
        for row in page["users"]:
            if not isinstance(row, list) or len(row) < 3 or type(row[2]) is not int or row[2] <= 0:
                raise ValueError("Combot did not return a user ID. Use an API key with group analytics access.")
            score = row[0]
            if type(score) not in (int, Decimal):
                raise ValueError("Combot returned an invalid reputation score.")
            scores[row[2]] = format(score, "f") if isinstance(score, Decimal) else str(score)
        if not page["has_more"]:
            return scores
        next_cursor = page.get("check_from")
        if type(next_cursor) is not int or not next_cursor or next_cursor in seen:
            raise ValueError("Combot returned an invalid pagination cursor.")
        seen.add(next_cursor)
        cursor = {"check_from": next_cursor}


def member_nickname(user):
    display_name = " ".join((user.get("first_name", "") + " " +
                             user.get("last_name", "")).split())
    return f"{display_name[:128] or 'Member'} ({user['id']})"


def sync_admin_titles(telegram, chat_id, dry_run, changes, stop, nicknames):
    title = "͙͘͡★REP : ∞"
    updated = failed = 0
    for member in telegram("getChatAdministrators", chat_id=chat_id):
        if stop is not None and stop.is_set():
            break
        user = member["user"]
        if user["is_bot"]:
            continue
        user_id = user["id"]
        nickname = member_nickname(user)
        if nicknames is not None:
            nicknames[user_id] = (nickname, f"{title} (admin)")
        if (member["status"] != "administrator" or not member.get("can_be_edited")
                or member.get("custom_title") == title):
            continue
        if dry_run:
            logging.info("Would set %s as the admin title for user %s.", title, user_id)
        else:
            try:
                telegram("setChatAdministratorCustomTitle", chat_id=chat_id,
                         user_id=user_id, custom_title=title)
            except ApiError as error:
                if error.code in (401, 429):
                    raise
                logging.warning("Could not set the admin title for user %s. %s", user_id, error)
                failed += 1
                continue
            result = f"Rep: ∞ set as the admin title for {nickname}"
            logging.info("%s", result)
            if changes is not None:
                changes.append(result)
        updated += 1
    return updated, failed


def sync(telegram, combot, chat_id, dry_run, changes=None, stop=None, nicknames=None):
    bot = telegram("getMe")
    rights = telegram("getChatMember", chat_id=chat_id, user_id=bot["id"])
    if rights["status"] != "administrator" or not rights.get("can_manage_tags"):
        raise ValueError("Grant the bot the Manage Tags administrator permission in the configured group.")

    scores = reputation_scores(combot, chat_id)
    logging.info("Checking Telegram membership and tags for %d Combot scores.", len(scores))
    try:
        changed, failed = sync_admin_titles(telegram, chat_id, dry_run, changes, stop, nicknames)
    except ApiError as error:
        if error.code in (401, 429):
            raise
        logging.warning("Admin title check failed. Continuing with regular members. %s", error)
        changed, failed = 0, 1
    for user_id, score in scores.items():
        if stop is not None and stop.is_set():
            return False
        clear_tag = Decimal(score).is_zero()
        tag = "" if clear_tag else f"͙͘͡★REP : {score}"
        if len(tag) > 16:
            logging.warning("REP tag exceeds Telegram's 16-character limit for user %s.", user_id)
            failed += 1
            continue
        try:
            member = telegram("getChatMember", chat_id=chat_id, user_id=user_id)
            eligible = member["status"] == "member" or (
                member["status"] == "restricted" and member["is_member"]
            )
            if not eligible or member["user"]["is_bot"]:
                continue
            user = member["user"]
            nickname = member_nickname(user)
            current_tag = member.get("tag") or ""
            if nicknames is not None:
                nicknames[user_id] = (nickname, current_tag)
            if current_tag == tag or (clear_tag and not current_tag.startswith("͙͘͡★REP : ")):
                continue
            if stop is not None and stop.is_set():
                return False
            if dry_run:
                if clear_tag:
                    logging.info("Would clear the REP tag for user %s.", user_id)
                else:
                    logging.info("Would set %s for user %s.", tag, user_id)
            else:
                telegram("setChatMemberTag", chat_id=chat_id, user_id=user_id, tag=tag)
                result = f"͙͘͡★Rep: 0 cleared the tag for {nickname}" if clear_tag else (
                    f"͙͘͡★Rep: {score} set for {nickname}"
                )
                logging.info("%s", result)
                if changes is not None:
                    changes.append(result)
                if nicknames is not None:
                    nicknames[user_id] = (nickname, tag)
            changed += 1
        except ApiError as error:
            if error.code in (401, 403, 429):
                raise
            logging.warning("Could not finish syncing user %s: %s. Continuing with other members.",
                            user_id, error)
            failed += 1
    logging.info("Read %d scores. %s %d tags or admin titles. %d failed.", len(scores),
                 "Would update" if dry_run else "Updated", changed, failed)
    return failed == 0


def command_request(telegram, message, chat_id, username):
    chat = message.get("chat", {})
    sender = message.get("from", {})
    if not sender or sender.get("is_bot") or message.get("sender_chat"):
        return None
    sender_id = sender["id"]
    is_private = chat.get("type") == "private" and chat.get("id") == sender_id
    if chat.get("id") != chat_id and not is_private:
        return None
    text = message.get("text", "")
    command = text.partition(" ")[0].lower()
    action = None
    if command in ("/repsync", f"/repsync@{username.lower()}"):
        action = "sync"
    elif is_private:
        base, _, suffix = command.partition("@")
        if base in ("/start", "/help", "/status") and suffix in ("", username.lower()):
            action = "menu"
        elif base == "/nicknames" and suffix in ("", username.lower()):
            action = "nicknames"
        else:
            action = {"manual": "manual", "automatic": "automatic", "sync now": "sync",
                      "status": "menu", "nickname list": "nicknames"}.get(" ".join(text.lower().split()))
    if action is None:
        return None
    if time.time() - message["date"] > 300:
        return None

    logging.info("Received Telegram %s request in %s chat.", action,
                 "private" if is_private else "group")
    try:
        member = telegram("getChatMember", chat_id=chat_id, user_id=sender_id)
    except ApiError as error:
        logging.warning("Could not verify admin access. %s", error)
        if is_private:
            dm(telegram, sender_id, "I couldn't verify your group admin access. Try /start again shortly.")
        return None
    if member["status"] not in ("creator", "administrator"):
        if is_private:
            dm(telegram, sender_id, "This menu is for admins of the configured group. "
               "Open this chat using your group admin account.")
        return None

    return action, sender_id


KEYBOARD = json.dumps({
    "keyboard": [[{"text": "Manual"}, {"text": "Automatic"}],
                 [{"text": "Sync now"}, {"text": "Status"}],
                 [{"text": "Nickname list"}]],
    "resize_keyboard": True,
    "is_persistent": True,
})

MENU_HELP = (
    "Tap a button below:\n"
    "• Sync now — update the group's REP tags and get the results here.\n"
    "• Automatic — check for Combot changes on a schedule and DM you when tags are set.\n"
    "• Manual — pause scheduled checks. You can still tap Sync now.\n"
    "• Nickname list — see names, IDs, and tags from the latest member checks.\n"
    "• Status — check whether a sync is running or how the last one ended."
)


def dm(telegram, user_id, text, **params):
    for attempt in range(2):
        try:
            telegram("sendMessage", chat_id=user_id, text=text, **params)
            logging.info("Private reply delivered.")
            return True
        except ApiError as error:
            transient = error.code is None or error.code in (429, 500, 502, 503, 504)
            if not transient or attempt == 1 or error.retry_after > 5:
                logging.warning("Could not send private message. %s", error)
                return False
            delay = max(1, error.retry_after)
            logging.warning("Private reply failed. %s. Retrying in %d s.", error, delay)
            time.sleep(delay)


def dm_lines(telegram, user_id, lines):
    # Keep even long Unicode display names below Telegram's message limit.
    for start in range(0, len(lines), 10):
        if not dm(telegram, user_id, "\n".join(lines[start:start + 10])):
            break


def nickname_lines(nicknames, partial=False):
    lines = ["Nickname list from the latest member checks"]
    if partial:
        lines.append("Some members could not be checked. Try /nicknames again when Telegram is reachable.")
    lines.extend(f"{name} — {tag or 'No tag'}"
                 for name, tag in sorted(nicknames.values(), key=lambda item: item[0].casefold()))
    if not nicknames and not partial:
        lines.append("No eligible members with Combot scores were found.")
    return lines


def sync_job(run_sync, stop, report, lookup=False):
    changes = [] if report else None
    nicknames = {}
    success = run_sync(changes, stop, nicknames, lookup)
    return success, changes, nicknames


def check_setup(telegram, combot, chat_id):
    bot = telegram("getMe")
    logging.info("Telegram authenticated as @%s.", bot["username"])
    member = telegram("getChatMember", chat_id=chat_id, user_id=bot["id"])
    if member["status"] != "administrator" or not member.get("can_manage_tags"):
        raise ValueError("The bot needs Manage Tags permission in the configured group.")
    webhook = telegram("getWebhookInfo")
    if webhook.get("url"):
        raise ValueError("This bot has an active webhook. Disconnect it before starting Telegram controls.")
    scores = reputation_scores(combot, chat_id)
    logging.info("Setup passed. Telegram polling and Manage Tags are configured. Combot returned %d scores.",
                 len(scores))


def wait_for_telegram(telegram, stop):
    while not stop.is_set():
        try:
            bot = telegram("getMe")
            if isinstance(bot, dict) and bot.get("username"):
                return bot["username"]
            raise ApiError("Telegram", "getMe")
        except ApiError as error:
            if error.code in (400, 401, 403, 404):
                raise
            delay = max(5, error.retry_after)
            logging.warning("Bot is waiting for Telegram. %s. Trying again in %d s.", error, delay)
            stop.wait(delay)
    return None


def listen(telegram, chat_id, run_sync, interval, worker, stop, mode_file):
    username = wait_for_telegram(telegram, stop)
    if username is None:
        return 0
    automatic_recipient = None
    try:
        saved = mode_file.read_text(encoding="utf-8").strip()
        if saved in ("manual", "automatic"):
            automatic = saved == "automatic"
        else:
            settings = json.loads(saved)
            automatic = settings["automatic"]
            automatic_recipient = settings.get("recipient")
            if type(automatic) is not bool or (
                automatic_recipient is not None
                and (type(automatic_recipient) is not int or automatic_recipient <= 0)
            ):
                raise ValueError("Invalid saved settings")
    except FileNotFoundError:
        automatic = True
    except (OSError, ValueError, KeyError, TypeError) as error:
        logging.warning("Could not load saved settings. Starting in Manual mode. %s", error)
        automatic = False
        automatic_recipient = None
    logging.info("Bot @%s is ready. Send /start in its private chat for sync controls.", username)
    offset = 0
    next_sync = time.monotonic() + interval
    current = None
    requester = None
    automatic_run = False
    nickname_requester = None
    nicknames = None
    nicknames_partial = False
    last_result = "No sync completed since startup."
    while not stop.is_set():
        if current is not None and current.done():
            success, changes, observed = current.result()
            if success or (nicknames is None and observed):
                nicknames = observed
            elif observed:
                nicknames.update(observed)
            if success or observed:
                nicknames_partial = not success
            if requester is not None or automatic_run:
                last_result = (
                    "Last sync completed." if success else
                    "Last sync had errors. Check the PowerShell log, then tap Sync now to retry."
                )
                next_sync = time.monotonic() + interval
            if requester is not None and (not automatic_run or changes):
                lines = changes or (["No REP tags needed updating."] if success else [])
                lines.append(last_result)
                try:
                    member = telegram("getChatMember", chat_id=chat_id, user_id=requester)
                    if member["status"] in ("administrator", "creator"):
                        dm_lines(telegram, requester, lines)
                except ApiError as error:
                    logging.warning("Could not verify report recipient. %s", error)
            if nickname_requester is not None:
                try:
                    member = telegram("getChatMember", chat_id=chat_id, user_id=nickname_requester)
                    if member["status"] in ("administrator", "creator"):
                        dm_lines(telegram, nickname_requester, nickname_lines(observed, not success))
                except ApiError as error:
                    logging.warning("Could not verify nickname list recipient. %s", error)
            current = None
            requester = None
            nickname_requester = None
            automatic_run = False
        if automatic and current is None and time.monotonic() >= next_sync:
            requester = automatic_recipient
            automatic_run = True
            current = worker.submit(sync_job, run_sync, stop, requester is not None)
        timeout = 3 if current is not None else 20
        if automatic and current is None:
            timeout = min(timeout, max(1, int(next_sync - time.monotonic())))
        try:
            updates = telegram("getUpdates", offset=offset, timeout=timeout,
                               allowed_updates='["message"]')
            if not isinstance(updates, list):
                raise ApiError("Telegram", "getUpdates")
        except ApiError as error:
            if error.code == 409:
                logging.error("Telegram polling conflict. Stop the other bot process or remove its webhook.")
                return 1
            if error.code in (400, 401, 403, 404):
                raise
            logging.error("%s", error)
            stop.wait(max(5, error.retry_after))
            continue
        for update in updates:
            offset = update["update_id"] + 1
            request = command_request(telegram, update.get("message", {}), chat_id, username)
            if request is None:
                continue
            action, sender_id = request
            if action == "nicknames":
                if nicknames is not None:
                    dm_lines(telegram, sender_id, nickname_lines(nicknames, nicknames_partial))
                elif nickname_requester == sender_id:
                    dm(telegram, sender_id, "I'm still loading your nickname list.")
                elif nickname_requester is not None:
                    dm(telegram, sender_id, "A nickname list is loading. Tap Nickname list again shortly.")
                else:
                    nickname_requester = sender_id
                    if current is None:
                        current = worker.submit(sync_job, run_sync, stop, False, True)
                    dm(telegram, sender_id, "Loading the nickname list. I'll send it here when ready.",
                       reply_markup=KEYBOARD)
                continue
            if action == "sync":
                if current is None:
                    requester = sender_id
                    automatic_run = False
                    current = worker.submit(sync_job, run_sync, stop, True)
                    dm(telegram, sender_id, "REP sync started. I'll send the results here.")
                else:
                    dm(telegram, sender_id, "A REP sync is already running. Tap Status to check progress.",
                       reply_markup=KEYBOARD)
                continue
            if action in ("manual", "automatic"):
                recipient = sender_id if action == "automatic" else None
                try:
                    temporary = mode_file.with_suffix(".tmp")
                    temporary.write_text(json.dumps({"automatic": action == "automatic",
                                                     "recipient": recipient}), encoding="utf-8")
                    temporary.replace(mode_file)
                except OSError as error:
                    logging.error("Could not save the sync mode: %s", error)
                    dm(telegram, sender_id, "Could not save the sync mode. Check the console.")
                    continue
                if action == "automatic" and current is None:
                    next_sync = time.monotonic()
                automatic = action == "automatic"
                automatic_recipient = recipient
            status = "Sync in progress." if current is not None else last_result
            mode = "Automatic" if automatic else "Manual"
            if action == "automatic":
                status += "\nI'll send automatic tag changes to this chat."
            elif action == "manual":
                status += "\nTap Sync now whenever you want to update the group's REP tags."
            elif action == "menu":
                status += f"\n\n{MENU_HELP}"
            dm(telegram, sender_id, f"Mode: {mode}\n{status}", reply_markup=KEYBOARD)


def main():
    parser = argparse.ArgumentParser(description="Sync Combot scores to Telegram member tags.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="Run a single sync and exit.")
    mode.add_argument("--dry-run", action="store_true", help="Preview a single sync without writing tags.")
    mode.add_argument("--check", action="store_true", help="Check Telegram access and Combot scores.")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        token = os.environ["TELEGRAM_BOT_TOKEN"].strip()
        key = os.environ["COMBOT_API_KEY"].strip()
        chat_id = int(os.environ["TELEGRAM_CHAT_ID"])
        interval = int(os.getenv("SYNC_INTERVAL_SECONDS", "300"))
        if not token or not key or chat_id >= 0 or interval <= 0:
            raise ValueError
    except (KeyError, ValueError):
        parser.error("Set TELEGRAM_BOT_TOKEN, COMBOT_API_KEY, and a negative TELEGRAM_CHAT_ID. "
                     "SYNC_INTERVAL_SECONDS must be a positive integer.")
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        parser.error("TELEGRAM_BOT_TOKEN has the wrong format. Paste the BotFather token without quotes.")

    def telegram(method, **params):
        return api("Telegram", f"https://api.telegram.org/bot{token}", method, **params)

    def combot(method, **params):
        return api("Combot", "https://api.combot.org/v5", method, api_key=key, **params)

    if args.check:
        try:
            check_setup(telegram, combot, chat_id)
        except (ApiError, ValueError, KeyError, TypeError) as error:
            logging.error("Setup check failed. %s", error)
            return 1
        return 0

    retry_at = 0

    def run_sync(changes=None, stop=None, nicknames=None, lookup=False):
        nonlocal retry_at
        if time.monotonic() < retry_at:
            logging.warning("Sync deferred until the API rate limit clears.")
            return False
        try:
            return sync(telegram, combot, chat_id, args.dry_run or lookup, changes, stop, nicknames)
        except (ApiError, ValueError, KeyError, TypeError) as error:
            logging.error("%s", error)
            if isinstance(error, ApiError):
                retry_at = time.monotonic() + error.retry_after
            return False

    if args.once or args.dry_run:
        return 0 if run_sync() else 1
    state_dir = Path(os.getenv("RAILWAY_VOLUME_MOUNT_PATH") or Path(__file__).resolve().parent)
    mode_file = state_dir / f".rep-bot-{chat_id}.mode"
    stop = Event()
    try:
        with ThreadPoolExecutor(max_workers=1) as worker:
            try:
                return listen(telegram, chat_id, run_sync, interval, worker, stop, mode_file)
            finally:
                stop.set()
    except ApiError as error:
        logging.error("%s", error)
        return 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130) from None
