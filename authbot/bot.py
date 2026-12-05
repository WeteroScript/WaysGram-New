from __future__ import annotations

import asyncio
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import random
import re
import secrets
from virtual_numbers import SECRET_NUMBERS, is_secret_number, is_virtual_number
import time
from pathlib import Path
from typing import Any

import aiosqlite
import gift_names
import db_split  # noqa: F401  # installs the two-file database layout
import httpx
from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    FSInputFile,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)
from fastapi import FastAPI, Header, HTTPException, Request
from otp_webhook import MAX_BODY_BYTES, OtpWebhookError, parse_telesrv_delivery
from pydantic import BaseModel, Field
import uvicorn
from cryptography.fernet import Fernet, InvalidToken
import gift_upgrades
import gift_crafting
import fragment_webapp
import waysgram_gifts
from messenger_api import _assign_unique_number, _gift_attribute_rows, _gift_supports_upgrade, _normalise_attribute_name
from messenger_api import build_messenger_router, init_messenger_storage, sync_telegram_gifts, _telegram_gift_metadata
from telegram_mtproto import (
    TelegramMTProtoGiftCatalog,
    archive_part_name,
    export_reaction_emoji,
    split_archive,
)

# All secrets are read only from hosting environment variables.
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "8888957702"))
DATABASE_PATH = Path(os.getenv("DATABASE_PATH", "data/waysgram_authbot.sqlite3"))
LOG_FILE_PATH = Path(os.getenv("LOG_FILE_PATH", str(DATABASE_PATH.parent / "logs" / "authbot.log")))
INTERNAL_API_TOKEN = os.getenv("INTERNAL_API_TOKEN", "").strip()
TELESRV_OTP_WEBHOOK_SECRET = os.getenv("TELESRV_OTP_WEBHOOK_SECRET", "").strip()
OTP_FERNET_KEY = os.getenv("OTP_FERNET_KEY", "").strip()
INTERNAL_API_HOST = os.getenv("INTERNAL_API_HOST", "0.0.0.0")
INTERNAL_API_PORT = int(os.getenv("INTERNAL_API_PORT") or os.getenv("PORT") or "8081")
try:
    TELEGRAM_API_ID = int(os.getenv("TELEGRAM_API_ID", "0") or "0")
except ValueError:
    TELEGRAM_API_ID = 0
TELEGRAM_API_HASH = os.getenv("TELEGRAM_API_HASH", "").strip()

# Reserved WaysGram-only system identity. This is not a Telegram user account.
SYSTEM_ACCOUNT_ID = 4_277_000_000_000
SYSTEM_ACCOUNT_NUMBER = "+4277"
WELCOME_DM_TEXT = (
    "Привет 👋\n"
    "Это WaysGram, независимый мессенджер с привычным интерфейсом Telegram!\n\n"
    "Здесь можно общаться с друзьями, создавать группы и каналы, отправлять фото и файлы, "
    "а также пользоваться внутренним балансом Stars и Gram.\n\n"
    "Мы постепенно добавляем новые возможности, чтобы общение стало удобнее. "
    "Заглядывай в приложение, изучай функции и оставайся на связи.\n\n"
    "Добро пожаловать в WaysGram! ✨"
)

OTP_RE = re.compile(r"^\d{6}$")
EMOJI = ["🐱", "🐶", "🦊", "🐼", "🐸", "🐵", "🐧", "🐰", "🦁", "🐨", "🐯", "🐹"]

def configure_logging() -> None:
    """Configure console and bounded persistent logs without recording secrets."""
    level_name = os.getenv("LOG_LEVEL", "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)
    formatter = logging.Formatter(
        "%(asctime)s | %(levelname)s | %(name)s | %(message)s"
    )
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    log_path = LOG_FILE_PATH
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            log_path,
            maxBytes=5 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        handlers.append(file_handler)
    except OSError as exc:
        print(
            f"WARNING: persistent AuthBot logging unavailable ({type(exc).__name__}); "
            "continuing with console logs",
            flush=True,
        )

    logging.basicConfig(level=level, handlers=handlers, force=True)
    # httpx logs request URLs at INFO; Telegram Bot API URLs contain the bot token.
    # Keep those URLs out of both console and persistent logs.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    for handler in handlers:
        handler.setFormatter(formatter)


configure_logging()
log = logging.getLogger("waysgram-authbot")

TEXT: dict[str, dict[str, str]] = {
    "ru": {
        "choose_language": "Выберите язык / Choose your language:",
        "captcha_prompt": "Проверка: нажмите на эмодзи {emoji}.",
        "captcha_failed": "Проверка не пройдена. Попробуйте ещё раз.",
        "welcome": "Проверка пройдена. Главное меню WaysGram:",
        "get_number": "Получить номер",
        "get_code": "Получить код",
        "my_accounts": "Мои аккаунты",
        "accounts_empty": "У вас пока нет аккаунтов WaysGram.",
        "account_title": "Аккаунт WaysGram: {number}",
        "account_get_code": "Получить код",
        "account_delete": "Удалить аккаунт",
        "account_transfer": "Передать аккаунт",
        "account_back": "Назад",
        "account_delete_prompt": "Удалить аккаунт {number} и связанные с ним данные? Это действие нельзя отменить.",
        "account_delete_confirm": "Да, удалить",
        "account_delete_cancel": "Отмена",
        "account_deleted": "Аккаунт {number} и связанные записи удалены.",
        "account_not_found": "Аккаунт не найден или больше вам не принадлежит.",
        "account_transfer_prompt": "Отправьте Telegram ID или @username пользователя, зарегистрированного в AuthWaysGram_bot.",
        "account_transfer_success": "Аккаунт {number} передан пользователю {user_id}. Все прежние сессии WaysGram завершены.",
        "account_transfer_not_found": "Пользователь не найден. Он должен сначала открыть AuthWaysGram_bot.",
        "account_transfer_self": "Этот аккаунт уже принадлежит вам.",
        "settings": "Настройки",
        "number_exists": "Ваш номер WaysGram: {number}",
        "provider_missing": "Не удалось создать виртуальный номер. Повторите попытку позже.",
        "number_error": "Не удалось создать виртуальный номер. Попробуйте ещё раз позже.",
        "number_ready": "Ваш номер WaysGram: {number}",
        "need_number": "Сначала получите номер WaysGram.",
        "code_missing": "Для этого номера пока нет активного кода WaysGram.",
        "code_ready": "Ваш код входа WaysGram: {code}\nСрок действия: {minutes} мин. Не передавайте его другим людям.",
        "settings_title": "Настройки языка:",
        "admin_denied": "Доступ запрещён.",
        "admin_title": "Панель администратора WaysGram",
        "admin_stats": "Пользователей: {users}\nВыдано номеров: {numbers}\nАктивных кодов: {codes}",
        "admin_provider": "Генерация номеров: {status}\nВнутренний API: {api}",
        "admin_recent_empty": "Пользователей пока нет.",
        "admin_recent": "Последние пользователи (Telegram ID):\n{items}",
        "code_push": "Код WaysGram готов. Нажмите «Получить код» в меню бота.",
        "admin_numbers_empty": "Выданных номеров пока нет.",
        "admin_numbers": "Выданные виртуальные номера:\n{items}",
    },
    "en": {
        "choose_language": "Choose your language:",
        "captcha_prompt": "Verification: tap the {emoji} emoji.",
        "captcha_failed": "Verification failed. Please try again.",
        "welcome": "Verification passed. WaysGram main menu:",
        "get_number": "Get number",
        "get_code": "Get code",
        "my_accounts": "My accounts",
        "accounts_empty": "You do not have any WaysGram accounts yet.",
        "account_title": "WaysGram account: {number}",
        "account_get_code": "Get code",
        "account_delete": "Delete account",
        "account_transfer": "Transfer account",
        "account_back": "Back",
        "account_delete_prompt": "Delete account {number} and its related data? This cannot be undone.",
        "account_delete_confirm": "Yes, delete",
        "account_delete_cancel": "Cancel",
        "account_deleted": "Account {number} and its related records were deleted.",
        "account_not_found": "Account not found or no longer belongs to you.",
        "account_transfer_prompt": "Send the Telegram ID or @username of a user registered in AuthWaysGram_bot.",
        "account_transfer_success": "Account {number} was transferred to user {user_id}. All previous WaysGram sessions were revoked.",
        "account_transfer_not_found": "User not found. They must open AuthWaysGram_bot first.",
        "account_transfer_self": "This account already belongs to you.",
        "settings": "Settings",
        "number_exists": "Your WaysGram number: {number}",
        "provider_missing": "Could not create a virtual number. Please try again later.",
        "number_error": "Could not create your virtual number. Please try again later.",
        "number_ready": "Your WaysGram number: {number}",
        "need_number": "Get a WaysGram number first.",
        "code_missing": "There is no active WaysGram code for this number yet.",
        "code_ready": "Your WaysGram login code: {code}\nExpires in {minutes} min. Do not share it with anyone.",
        "settings_title": "Language settings:",
        "admin_denied": "Access denied.",
        "admin_title": "WaysGram admin panel",
        "admin_stats": "Users: {users}\nAllocated numbers: {numbers}\nActive codes: {codes}",
        "admin_provider": "Number generation: {status}\nInternal API: {api}",
        "admin_recent_empty": "There are no users yet.",
        "admin_recent": "Recent users (Telegram IDs):\n{items}",
        "code_push": "Your WaysGram code is ready. Tap “Get code” in the bot menu.",
        "admin_numbers_empty": "No virtual numbers have been issued yet.",
        "admin_numbers": "Issued virtual numbers:\\n{items}",
    },
}


def tr(lang: str | None, key: str, **values: Any) -> str:
    selected = lang if lang in TEXT else "en"
    return TEXT[selected][key].format(**values)


class Store:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.fernet: Fernet | None = None

    def configure_otp_encryption(self, key: str) -> None:
        try:
            self.fernet = Fernet(key.encode("ascii"))
        except (ValueError, UnicodeEncodeError) as exc:
            raise RuntimeError("OTP_FERNET_KEY must be a valid Fernet key") from exc

    def _encrypt_code(self, code: str) -> str:
        if self.fernet is None:
            raise RuntimeError("OTP encryption is not configured")
        return self.fernet.encrypt(code.encode("ascii")).decode("ascii")

    def _decrypt_code(self, value: str) -> str:
        if self.fernet is None:
            raise RuntimeError("OTP encryption is not configured")
        return self.fernet.decrypt(value.encode("ascii")).decode("ascii")

    async def init(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        async with aiosqlite.connect(self.path) as db:
            await db.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS users (
                    telegram_id INTEGER PRIMARY KEY,
                    chat_id INTEGER NOT NULL,
                    language TEXT,
                    username TEXT NOT NULL DEFAULT '',
                    verified INTEGER NOT NULL DEFAULT 0,
                    created_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS numbers (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    telegram_id INTEGER NOT NULL UNIQUE REFERENCES users(telegram_id),
                    owner_telegram_id INTEGER NOT NULL DEFAULT 0,
                    number TEXT NOT NULL UNIQUE,
                    provider_ref TEXT NOT NULL,
                    created_at INTEGER NOT NULL,
                    last_code_requested_at INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS retired_virtual_numbers (
                    number TEXT PRIMARY KEY
                );
                CREATE TRIGGER IF NOT EXISTS prevent_retired_number_insert BEFORE INSERT ON numbers
                WHEN EXISTS(SELECT 1 FROM retired_virtual_numbers WHERE number=NEW.number)
                BEGIN SELECT RAISE(IGNORE); END;
                CREATE TRIGGER IF NOT EXISTS prevent_retired_number_update BEFORE UPDATE OF number ON numbers
                WHEN EXISTS(SELECT 1 FROM retired_virtual_numbers WHERE number=NEW.number)
                BEGIN SELECT RAISE(IGNORE); END;
                CREATE TABLE IF NOT EXISTS auth_codes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    number TEXT NOT NULL,
                    code TEXT NOT NULL,
                    expires_at INTEGER NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    encrypted INTEGER NOT NULL DEFAULT 0,
                    created_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_auth_codes_number_expiry
                    ON auth_codes(number, expires_at DESC);
                CREATE TABLE IF NOT EXISTS captcha_challenges (
                    challenge_id TEXT PRIMARY KEY,
                    telegram_id INTEGER NOT NULL,
                    target TEXT NOT NULL,
                    choices TEXT NOT NULL,
                    expires_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS otp_webhook_receipts (
                    delivery_id TEXT PRIMARY KEY,
                    payload_sha256 TEXT NOT NULL,
                    number TEXT NOT NULL,
                    status TEXT NOT NULL,
                    message_id TEXT NOT NULL DEFAULT '',
                    expires_at INTEGER NOT NULL,
                    created_at INTEGER NOT NULL
                );
                """
            )
            cur = await db.execute("PRAGMA table_info(users)")
            columns = {str(row[1]) for row in await cur.fetchall()}
            if "username" not in columns:
                await db.execute("ALTER TABLE users ADD COLUMN username TEXT NOT NULL DEFAULT ''")
            if "verified" not in columns:
                await db.execute(
                    "ALTER TABLE users ADD COLUMN verified INTEGER NOT NULL DEFAULT 0"
                )
            cur = await db.execute("PRAGMA table_info(auth_codes)")
            code_columns = {str(row[1]) for row in await cur.fetchall()}
            if "attempts" not in code_columns:
                await db.execute(
                    "ALTER TABLE auth_codes ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0"
                )
            if "encrypted" not in code_columns:
                await db.execute(
                    "ALTER TABLE auth_codes ADD COLUMN encrypted INTEGER NOT NULL DEFAULT 0"
                )
            # Encrypt legacy codes from an earlier bot version.
            if self.fernet is not None:
                cur = await db.execute("SELECT id, code FROM auth_codes WHERE encrypted=0")
                for row_id, plain_code in await cur.fetchall():
                    await db.execute(
                        "UPDATE auth_codes SET code=?, encrypted=1 WHERE id=?",
                        (self._encrypt_code(str(plain_code)), row_id),
                    )
            cur = await db.execute("PRAGMA table_info(numbers)")
            number_columns = {str(row[1]) for row in await cur.fetchall()}
            if "last_code_requested_at" not in number_columns:
                await db.execute(
                    "ALTER TABLE numbers ADD COLUMN last_code_requested_at INTEGER NOT NULL DEFAULT 0"
                )
            if "owner_telegram_id" not in number_columns:
                await db.execute(
                    "ALTER TABLE numbers ADD COLUMN owner_telegram_id INTEGER NOT NULL DEFAULT 0"
                )
            await db.execute("UPDATE numbers SET owner_telegram_id=telegram_id WHERE owner_telegram_id=0")
            await db.commit()

    async def upsert_user(self, telegram_id: int, chat_id: int, username: str = "") -> None:
        async with aiosqlite.connect(self.path) as db:
            await db.execute(
                """INSERT INTO users(telegram_id, chat_id, username, created_at)
                   VALUES(?, ?, ?, ?) ON CONFLICT(telegram_id)
                   DO UPDATE SET chat_id=excluded.chat_id,
                       username=excluded.username""",
                (telegram_id, chat_id, username.lstrip("@").lower()[:32], int(time.time())),
            )
            await db.commit()

    async def set_language(self, telegram_id: int, language: str) -> None:
        # Changing the display language must not revoke a completed verification.
        async with aiosqlite.connect(self.path) as db:
            await db.execute(
                "UPDATE users SET language=? WHERE telegram_id=?",
                (language, telegram_id),
            )
            await db.commit()

    async def set_verified(self, telegram_id: int, verified: bool) -> None:
        async with aiosqlite.connect(self.path) as db:
            await db.execute(
                "UPDATE users SET verified=? WHERE telegram_id=?",
                (1 if verified else 0, telegram_id),
            )
            await db.commit()

    async def save_challenge(self, challenge_id: str, telegram_id: int, target: str, choices: list[str], expires_at: float) -> None:
        async with aiosqlite.connect(self.path) as db:
            await db.execute("DELETE FROM captcha_challenges WHERE expires_at<=?", (time.time(),))
            await db.execute(
                "INSERT OR REPLACE INTO captcha_challenges(challenge_id,telegram_id,target,choices,expires_at) VALUES(?,?,?,?,?)",
                (challenge_id, telegram_id, target, json.dumps(choices, ensure_ascii=False), expires_at),
            )
            await db.commit()

    async def take_challenge(self, challenge_id: str, telegram_id: int) -> tuple[str, dict[str, Any] | None]:
        """Returns ("ok", challenge) and forgets it, ("other", None) for someone else's challenge, ("missing", None)."""
        async with aiosqlite.connect(self.path) as db:
            cur = await db.execute(
                "SELECT telegram_id,target,choices,expires_at FROM captcha_challenges WHERE challenge_id=?",
                (challenge_id,),
            )
            row = await cur.fetchone()
            if not row:
                return "missing", None
            if int(row[0]) != telegram_id:
                return "other", None
            await db.execute("DELETE FROM captcha_challenges WHERE challenge_id=?", (challenge_id,))
            await db.commit()
            return "ok", {"target": str(row[1]), "choices": json.loads(row[2]), "expires_at": float(row[3])}

    async def get_user(self, telegram_id: int) -> dict[str, Any] | None:
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(
                "SELECT telegram_id, chat_id, language, username, verified FROM users WHERE telegram_id=?",
                (telegram_id,),
            )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def get_number(self, telegram_id: int) -> str | None:
        async with aiosqlite.connect(self.path) as db:
            cur = await db.execute(
                "SELECT number FROM numbers WHERE telegram_id=?", (telegram_id,)
            )
            row = await cur.fetchone()
            return str(row[0]) if row else None

    async def allocate_number(self, telegram_id: int) -> str:
        # Internal WaysGram identifier only; it is not a carrier-issued phone line.
        async with aiosqlite.connect(self.path) as db:
            await db.execute("BEGIN IMMEDIATE")
            cur = await db.execute(
                "SELECT number FROM numbers WHERE telegram_id=?", (telegram_id,)
            )
            existing = await cur.fetchone()
            if existing:
                await db.commit()
                return str(existing[0])
            for _ in range(100):
                number = "+1" + f"{secrets.randbelow(10_000_000_000):010d}"
                cur = await db.execute(
                    """INSERT OR IGNORE INTO numbers
                       (telegram_id, owner_telegram_id, number, provider_ref, created_at)
                       VALUES(?, ?, ?, 'internal', ?)""",
                    (telegram_id, telegram_id, number, int(time.time())),
                )
                if cur.rowcount == 1:
                    await db.commit()
                    return number
                cur = await db.execute(
                    "SELECT number FROM numbers WHERE telegram_id=?", (telegram_id,)
                )
                existing = await cur.fetchone()
                if existing:
                    await db.commit()
                    return str(existing[0])
            await db.rollback()
        raise RuntimeError("Could not allocate a unique internal number")

    async def resolve_number(self, number: str) -> dict[str, Any] | None:
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(
                """SELECT n.telegram_id,
                          COALESCE(owner.chat_id, account_user.chat_id) AS chat_id,
                          COALESCE(owner.language, account_user.language) AS language,
                          CASE WHEN account_user.verified=1
                                    AND COALESCE(owner.verified, account_user.verified)=1
                               THEN 1 ELSE 0 END AS verified,
                          COALESCE(n.owner_telegram_id,n.telegram_id) AS owner_telegram_id
                   FROM numbers n
                   JOIN users account_user ON account_user.telegram_id=n.telegram_id
                   LEFT JOIN users owner
                     ON owner.telegram_id=COALESCE(n.owner_telegram_id,n.telegram_id)
                   WHERE n.number=?""",
                (number,),
            )
            row = await cur.fetchone()
            if row is None:
                return None
            result = dict(row)
            if int(result["chat_id"]) <= 0:
                result["chat_id"] = int(result["owner_telegram_id"])
            return result

    async def owned_numbers(self, owner_telegram_id: int) -> list[tuple[str, int]]:
        async with aiosqlite.connect(self.path) as db:
            cur = await db.execute(
                """SELECT number,telegram_id FROM numbers
                   WHERE COALESCE(owner_telegram_id,telegram_id)=?
                   ORDER BY created_at DESC, id DESC""",
                (owner_telegram_id,),
            )
            return [(str(row[0]), int(row[1])) for row in await cur.fetchall()]

    async def find_registered_user(self, value: str) -> int | None:
        value = value.strip()
        async with aiosqlite.connect(self.path) as db:
            if value.isdigit():
                cur = await db.execute("SELECT telegram_id FROM users WHERE telegram_id=?", (int(value),))
            else:
                username = value.lstrip("@").lower()
                if not re.fullmatch(r"[a-z0-9_]{5,32}", username):
                    return None
                cur = await db.execute("SELECT telegram_id FROM users WHERE lower(username)=?", (username,))
            row = await cur.fetchone()
            return int(row[0]) if row else None

    async def transfer_number(self, number: str, current_owner: int, new_owner: int) -> int | None:
        async with aiosqlite.connect(self.path) as db:
            await db.execute("BEGIN IMMEDIATE")
            cur = await db.execute(
                """SELECT telegram_id FROM numbers
                   WHERE number=? AND COALESCE(owner_telegram_id,telegram_id)=?""",
                (number, current_owner),
            )
            row = await cur.fetchone()
            if not row or new_owner == current_owner:
                await db.rollback()
                return None
            cur = await db.execute("SELECT 1 FROM users WHERE telegram_id=?", (new_owner,))
            if not await cur.fetchone():
                await db.rollback()
                return None
            account_id = int(row[0])
            await db.execute("UPDATE numbers SET owner_telegram_id=? WHERE number=?", (new_owner, number))
            await db.execute("DELETE FROM auth_codes WHERE number=?", (number,))
            await db.execute("DELETE FROM api_sessions WHERE telegram_id=?", (account_id,))
            cur = await db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='api_password_challenges'")
            if await cur.fetchone():
                await db.execute("DELETE FROM api_password_challenges WHERE telegram_id=?", (account_id,))
            await db.execute("DELETE FROM push_devices WHERE telegram_id=?", (account_id,))
            # Do not deliver old pending notifications to a newly transferred account.
            cur = await db.execute("SELECT 1 FROM messenger.sqlite_master WHERE type='table' AND name='push_outbox'")
            if await cur.fetchone():
                await db.execute("DELETE FROM push_outbox WHERE recipient_telegram_id=?", (account_id,))
            await db.commit()
            return account_id

    async def delete_number(self, number: str, owner_telegram_id: int, *, inactive_at: int | None = None) -> bool:
        async with aiosqlite.connect(self.path) as db:
            await db.execute("BEGIN IMMEDIATE")
            cur = await db.execute(
                """SELECT telegram_id FROM numbers
                   WHERE number=? AND COALESCE(owner_telegram_id,telegram_id)=?""",
                (number, owner_telegram_id),
            )
            row = await cur.fetchone()
            if not row:
                await db.rollback()
                return False
            account_id = int(row[0])
            if inactive_at is not None:
                cur = await db.execute("""SELECT 1 FROM account_inactivity_deletion d
                    JOIN accounts a ON a.telegram_id=d.telegram_id
                    JOIN numbers n ON n.telegram_id=d.telegram_id
                    LEFT JOIN api_user_presence p ON p.telegram_id=d.telegram_id
                    WHERE d.telegram_id=? AND n.number=? AND n.owner_telegram_id=n.telegram_id
                    AND n.provider_ref='internal' AND a.is_banned=0
                    AND MAX(d.enabled_at,COALESCE(p.last_seen_at,0))+d.days*86400<=?""",
                    (account_id, number, inactive_at))
                if not await cur.fetchone():
                    return False
                await db.execute("INSERT OR IGNORE INTO retired_virtual_numbers VALUES(?)", (number,))
            await db.execute("DELETE FROM auth_codes WHERE number=?", (number,))
            await db.execute("DELETE FROM otp_webhook_receipts WHERE number=?", (number,))
            await db.execute("DELETE FROM api_login_request_log WHERE phone=?", (number,))
            identity_columns = {
                "telegram_id", "owner_telegram_id", "sender_telegram_id",
                "recipient_telegram_id", "user_telegram_id", "author_telegram_id",
                "forwarded_from_telegram_id", "requested_by_telegram_id",
                "stopped_by_telegram_id", "from_telegram_id", "to_telegram_id",
                "bidder_telegram_id", "current_bidder_id", "actor_id",
                "pinned_by", "created_by", "admin_id", "user_low", "user_high",
            }
            for schema in ("main", "messenger"):
                cur = await db.execute(
                    f"SELECT name FROM {schema}.sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                )
                for item in await cur.fetchall():
                    table = str(item[0])
                    if table in {"accounts", "numbers", "users", "auth_codes",
                                 "otp_webhook_receipts", "api_login_request_log"}:
                        continue
                    cur = await db.execute(f'PRAGMA {schema}.table_info("{table}")')
                    columns = [str(column[1]) for column in await cur.fetchall()]
                    refs = [column for column in columns
                            if column in identity_columns or column.endswith("_telegram_id")]
                    if refs:
                        where = " OR ".join(f'"{column}"=?' for column in refs)
                        await db.execute(
                            f'DELETE FROM "{schema}"."{table}" WHERE {where}',
                            tuple(account_id for _ in refs),
                        )
            await db.execute("DELETE FROM accounts WHERE telegram_id=?", (account_id,))
            await db.execute("DELETE FROM numbers WHERE number=?", (number,))
            await db.execute("DELETE FROM captcha_challenges WHERE telegram_id=?", (account_id,))
            if account_id != owner_telegram_id:
                await db.execute("DELETE FROM users WHERE telegram_id=?", (account_id,))
            await db.commit()
            return True

    async def save_code(self, number: str, code: str, expires_in: int, *, expected_owner: int | None = None) -> bool:
        now = int(time.time())
        encrypted_code = self._encrypt_code(code)
        async with aiosqlite.connect(self.path) as db:
            await db.execute("BEGIN IMMEDIATE")
            cur = await db.execute(
                """SELECT last_code_requested_at FROM numbers WHERE number=?
                   AND (? IS NULL OR COALESCE(owner_telegram_id,telegram_id)=?)""",
                (number, expected_owner, expected_owner),
            )
            row = await cur.fetchone()
            if not row or now - int(row[0]) < 30:
                await db.rollback()
                return False
            await db.execute(
                "UPDATE numbers SET last_code_requested_at=? WHERE number=?",
                (now, number),
            )
            await db.execute("DELETE FROM auth_codes WHERE number=?", (number,))
            await db.execute(
                """INSERT INTO auth_codes
                   (number, code, expires_at, attempts, encrypted, created_at)
                   VALUES(?, ?, ?, 0, 1, ?)""",
                (number, encrypted_code, now + expires_in, now),
            )
            await db.commit()
            return True

    async def latest_code(self, number: str) -> tuple[str, int] | None:
        now = int(time.time())
        async with aiosqlite.connect(self.path) as db:
            cur = await db.execute(
                """SELECT id, code, expires_at, encrypted FROM auth_codes
                   WHERE number=? AND expires_at>? ORDER BY id DESC LIMIT 1""",
                (number, now),
            )
            row = await cur.fetchone()
            if not row:
                return None
            row_id, stored_code, expires_at, encrypted = row
            try:
                code = self._decrypt_code(str(stored_code)) if encrypted else str(stored_code)
            except (InvalidToken, UnicodeDecodeError, ValueError):
                await db.execute("DELETE FROM auth_codes WHERE id=?", (row_id,))
                await db.commit()
                log.error("Deleted an OTP that could not be decrypted")
                return None
            return code, int(expires_at) - now

    async def verify_code(self, number: str, code: str) -> bool:
        async with aiosqlite.connect(self.path) as db:
            await db.execute("BEGIN IMMEDIATE")
            verified = await self.verify_code_in_transaction(db, number, code)
            await db.commit()
            return verified

    async def verify_code_in_transaction(self, db: Any, number: str, code: str) -> bool:
        now = int(time.time())
        cur = await db.execute(
            """SELECT id, code, expires_at, attempts, encrypted
               FROM auth_codes WHERE number=? ORDER BY id DESC LIMIT 1""",
            (number,),
        )
        row = await cur.fetchone()
        if not row:
            return False
        row_id, stored_code, expires_at, attempts, encrypted = row
        if int(expires_at) <= now or int(attempts) >= 5:
            await db.execute("DELETE FROM auth_codes WHERE id=?", (row_id,))
            return False
        try:
            saved_code = self._decrypt_code(str(stored_code)) if encrypted else str(stored_code)
        except (InvalidToken, UnicodeDecodeError, ValueError):
            await db.execute("DELETE FROM auth_codes WHERE id=?", (row_id,))
            log.error("Deleted an OTP that could not be decrypted during verification")
            return False
        if secrets.compare_digest(saved_code, code):
            await db.execute("DELETE FROM auth_codes WHERE id=?", (row_id,))
            return True
        next_attempts = int(attempts) + 1
        if next_attempts >= 5:
            await db.execute("DELETE FROM auth_codes WHERE id=?", (row_id,))
        else:
            await db.execute(
                "UPDATE auth_codes SET attempts=? WHERE id=?",
                (next_attempts, row_id),
            )
        return False

    async def stats(self) -> tuple[int, int, int]:
        now = int(time.time())
        async with aiosqlite.connect(self.path) as db:
            cur = await db.execute("SELECT COUNT(*) FROM users")
            users = int((await cur.fetchone())[0])
            cur = await db.execute("SELECT COUNT(*) FROM numbers")
            numbers = int((await cur.fetchone())[0])
            cur = await db.execute(
                "SELECT COUNT(*) FROM auth_codes WHERE expires_at>?", (now,)
            )
            codes = int((await cur.fetchone())[0])
            return users, numbers, codes

    async def recent_users(self) -> list[int]:
        async with aiosqlite.connect(self.path) as db:
            cur = await db.execute(
                "SELECT telegram_id FROM users ORDER BY created_at DESC LIMIT 10"
            )
            return [int(row[0]) for row in await cur.fetchall()]

    async def number_inventory(self, limit: int = 20) -> list[tuple[str, int, bool]]:
        async with aiosqlite.connect(self.path) as db:
            cur = await db.execute(
                """SELECT n.number, n.telegram_id, u.verified
                   FROM numbers n JOIN users u ON u.telegram_id=n.telegram_id
                   ORDER BY n.created_at DESC LIMIT ?""",
                (limit,),
            )
            return [
                (str(row[0]), int(row[1]), bool(row[2]))
                for row in await cur.fetchall()
            ]


store = Store(DATABASE_PATH)
bot: Bot | None = None
mtproto_client: Any | None = None
mtproto_gift_user_client: Any | None = None
mtproto_gift_catalog: TelegramMTProtoGiftCatalog | None = None
router = Router()
router.message.filter(F.chat.type == "private")
router.callback_query.filter(F.message.chat.type == "private")
app = FastAPI(title="WaysGram AuthBot internal API", docs_url=None, redoc_url=None)


@app.middleware("http")
async def request_logging_middleware(request: Request, call_next):
    """Log every API request; never log query values, headers, or request bodies."""
    started_at = time.perf_counter()
    method = request.method
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        return response
    finally:
        route = request.scope.get("route")
        path = getattr(route, "path", "<unmatched>")
        duration_ms = (time.perf_counter() - started_at) * 1000
        if "/discussion" in path or "/threads/" in path:
            fragment_webapp.note_discussion(f"{status} {method} {path} {duration_ms:.0f}ms")
        log_method = log.error if status >= 500 else log.warning if status >= 400 else log.info
        log_method("HTTP request completed method=%s path=%s status=%s duration_ms=%.2f",
                   method, path, status, duration_ms)


USER_LOCKS: dict[int, asyncio.Lock] = {}


def main_keyboard(lang: str) -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=tr(lang, "get_number"))],
            [KeyboardButton(text=tr(lang, "get_code"))],
            [KeyboardButton(text=tr(lang, "my_accounts"))],
            [KeyboardButton(text=tr(lang, "settings"))],
        ],
        resize_keyboard=True,
    )


def language_keyboard(include_back: bool = False) -> InlineKeyboardMarkup:
    rows = [[
        InlineKeyboardButton(text="Русский", callback_data="lang:ru"),
        InlineKeyboardButton(text="English", callback_data="lang:en"),
    ]]
    if include_back:
        rows.append([InlineKeyboardButton(text="->", callback_data="nav:menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def safe_callback_answer(callback: CallbackQuery, text: str | None = None, show_alert: bool = False) -> None:
    """Answering a button press can fail when Telegram already considers it too old; that must not stop the flow."""
    try:
        await callback.answer(text, show_alert=show_alert)
    except Exception as exc:
        log.info("Could not answer callback (%s)", type(exc).__name__)


async def ask_captcha(message: Message, telegram_id: int, lang: str) -> None:
    now = time.time()
    target = random.choice(EMOJI)
    choices = random.sample(EMOJI, 9)
    if target not in choices:
        choices[random.randrange(len(choices))] = target
    random.shuffle(choices)
    challenge_id = secrets.token_urlsafe(8).replace("-", "a").replace("_", "b")[:12]
    # Stored in the database, so a restart of the bot does not invalidate the buttons already on screen.
    await store.save_challenge(challenge_id, telegram_id, target, choices, now + 600)
    log.info("Captcha issued to user %s", telegram_id)
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text=choices[i], callback_data=f"cap:{challenge_id}:{i}")
            for i in range(start, start + 3)
        ]
        for start in (0, 3, 6)
    ])
    await message.answer(tr(lang, "captcha_prompt", emoji=target), reply_markup=keyboard)


@router.message(CommandStart())
async def start_handler(message: Message) -> None:
    if not message.from_user:
        return
    await store.upsert_user(message.from_user.id, message.chat.id, message.from_user.username or "")
    user = await store.get_user(message.from_user.id)
    if not user or not user.get("language"):
        await message.answer(tr(None, "choose_language"), reply_markup=language_keyboard())
        return
    lang = str(user["language"])
    if user.get("verified"):
        await message.answer(tr(lang, "welcome"), reply_markup=main_keyboard(lang))
    else:
        await ask_captcha(message, message.from_user.id, lang)


@router.callback_query(F.data.startswith("lang:"))
async def language_handler(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.message or not callback.data:
        return
    language = callback.data.split(":", 1)[1]
    if language not in ("ru", "en"):
        await callback.answer()
        return
    existing_user = await store.get_user(callback.from_user.id)
    was_verified = bool(existing_user and existing_user.get("verified"))
    await store.upsert_user(
        callback.from_user.id,
        callback.message.chat.id,
        callback.from_user.username or "",
    )
    await store.set_language(callback.from_user.id, language)
    await callback.answer()
    if was_verified:
        await callback.message.answer(tr(language, "welcome"), reply_markup=main_keyboard(language))
    else:
        await ask_captcha(callback.message, callback.from_user.id, language)


@router.callback_query(F.data.startswith("cap:"))
async def captcha_handler(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.message or not callback.data:
        return
    parts = callback.data.split(":")
    if len(parts) != 3:
        await safe_callback_answer(callback)
        return
    user = await store.get_user(callback.from_user.id)
    lang = str(user.get("language") if user else "en")
    if user and user.get("verified"):
        await safe_callback_answer(callback)
        await callback.message.answer(tr(lang, "welcome"), reply_markup=main_keyboard(lang))
        return
    status, challenge = await store.take_challenge(parts[1], callback.from_user.id)
    if status == "other":
        await safe_callback_answer(callback, "This check belongs to another user.", True)
        return
    if status == "missing" or not challenge or challenge["expires_at"] < time.time():
        log.info("Captcha expired or unknown for user %s", callback.from_user.id)
        await safe_callback_answer(callback, "Expired", True)
        await ask_captcha(callback.message, callback.from_user.id, lang)
        return
    try:
        selected = challenge["choices"][int(parts[2])]
    except (ValueError, IndexError):
        await safe_callback_answer(callback)
        return
    if selected != challenge["target"]:
        log.info("Captcha answered wrongly by user %s", callback.from_user.id)
        await safe_callback_answer(callback, tr(lang, "captcha_failed"), True)
        await ask_captcha(callback.message, callback.from_user.id, lang)
        return
    await store.set_verified(callback.from_user.id, True)
    log.info("Captcha passed by user %s", callback.from_user.id)
    # Show the menu first; the button press is acknowledged afterwards and its failure is harmless.
    await callback.message.answer(tr(lang, "welcome"), reply_markup=main_keyboard(lang))
    await safe_callback_answer(callback)


@router.message(F.text.in_(["Получить номер", "Get number"]))
async def get_number_handler(message: Message) -> None:
    if not message.from_user:
        return
    user = await store.get_user(message.from_user.id)
    lang = str(user.get("language") if user else "en")
    if await account_is_banned(message.from_user.id):
        await message.answer("Доступ к аккаунту WaysGram ограничен администратором.")
        return
    if not user or not user.get("verified"):
        await ask_captcha(message, message.from_user.id, lang)
        return
    lock = USER_LOCKS.setdefault(message.from_user.id, asyncio.Lock())
    async with lock:
        try:
            number = await store.allocate_number(message.from_user.id)
        except Exception as exc:
            log.warning("Internal number allocation failed (%s)", type(exc).__name__)
            await message.answer(tr(lang, "number_error"))
            return
        await ensure_account(message.from_user.id, number, message.from_user.username or "",
                             name_or_empty(message.from_user.full_name))
        await message.answer(tr(lang, "number_ready", number=number))


@router.message(F.text.in_(["Получить код", "Get code"]))
async def get_code_handler(message: Message) -> None:
    if not message.from_user:
        return
    user = await store.get_user(message.from_user.id)
    lang = str(user.get("language") if user else "en")
    if await account_is_banned(message.from_user.id):
        await message.answer("Доступ к аккаунту WaysGram ограничен администратором.")
        return
    if not user or not user.get("verified"):
        await ask_captcha(message, message.from_user.id, lang)
        return
    owned = await store.owned_numbers(message.from_user.id)
    if not owned:
        await message.answer(tr(lang, "need_number"))
        return
    if len(owned) > 1 or is_secret_number(owned[0][0]):
        rows = account_number_rows(owned, "code", lang)
        await message.answer(tr(lang, "my_accounts"), reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
        return
    number = owned[0][0]
    result = await store.latest_code(number)
    if not result:
        await message.answer(tr(lang, "code_missing"))
        return
    code, seconds_left = result
    minutes = max(1, (seconds_left + 59) // 60)
    await message.answer(tr(lang, "code_ready", code=code, minutes=minutes))


def account_number_rows(owned: list[tuple[str, int]], action: str, lang: str, *, secret: bool = False):
    rows = [[InlineKeyboardButton(text=number, callback_data=f"myacc:{action}:{number}")]
            for number, _ in owned if is_secret_number(number) == secret]
    if not secret and any(is_secret_number(number) for number, _ in owned):
        rows.append([InlineKeyboardButton(text="Секрет" if lang == "ru" else "Secret", callback_data=f"myacc:secret:{action}")])
    return rows


async def send_my_accounts(message: Message, telegram_id: int, lang: str) -> None:
    owned = await store.owned_numbers(telegram_id)
    if not owned:
        await message.answer(
            tr(lang, "accounts_empty"),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=tr(lang, "account_back"), callback_data="nav:menu")]
            ]),
        )
        return
    keyboard = account_number_rows(owned, "open", lang)
    keyboard.append([InlineKeyboardButton(text=tr(lang, "account_back"), callback_data="nav:menu")])
    await message.answer(tr(lang, "my_accounts"), reply_markup=InlineKeyboardMarkup(inline_keyboard=keyboard))


@router.message(F.text.in_(["Мои аккаунты", "My accounts"]))
async def my_accounts_handler(message: Message) -> None:
    if not message.from_user:
        return
    user = await store.get_user(message.from_user.id)
    lang = str(user.get("language") if user else "en")
    if not user or not user.get("verified"):
        await ask_captcha(message, message.from_user.id, lang)
        return
    await send_my_accounts(message, message.from_user.id, lang)


ACCOUNT_INPUT: dict[int, str] = {}


def account_action_keyboard(number: str, lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text=tr(lang, "account_get_code"), callback_data=f"myacc:code:{number}"),
            InlineKeyboardButton(text=tr(lang, "account_delete"), callback_data=f"myacc:delete_ask:{number}"),
        ],
        [InlineKeyboardButton(text=tr(lang, "account_transfer"), callback_data=f"myacc:transfer:{number}")],
        [InlineKeyboardButton(text=tr(lang, "account_back"), callback_data="myacc:list")],
    ])


@router.callback_query(F.data.startswith("myacc:"))
async def my_accounts_callback(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.message or not callback.data:
        return
    user_id = callback.from_user.id
    user = await store.get_user(user_id)
    lang = str(user.get("language") if user else "en")
    if not user or not user.get("verified"):
        await safe_callback_answer(callback)
        await ask_captcha(callback.message, user_id, lang)
        return
    parts = callback.data.split(":", 2)
    action = parts[1] if len(parts) > 1 else ""
    number = parts[2] if len(parts) > 2 else ""
    if action == "cancel_transfer":
        ACCOUNT_INPUT.pop(user_id, None)
        await safe_callback_answer(callback)
        await send_my_accounts(callback.message, user_id, lang)
        return
    if action == "list":
        await safe_callback_answer(callback)
        await send_my_accounts(callback.message, user_id, lang)
        return
    owned = await store.owned_numbers(user_id)
    if action == "secret" and number in ("open", "code"):
        rows = account_number_rows(owned, number, lang, secret=True)
        if not rows:
            await safe_callback_answer(callback, tr(lang, "account_not_found"), True)
            return
        rows.append([InlineKeyboardButton(text=tr(lang, "account_back"), callback_data="myacc:list")])
        await safe_callback_answer(callback)
        await callback.message.answer("Секрет" if lang == "ru" else "Secret",
                                      reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
        return
    if not number or not any(item[0] == number for item in owned):
        await safe_callback_answer(callback, tr(lang, "account_not_found"), True)
        return
    if action == "open":
        await safe_callback_answer(callback)
        await callback.message.answer(tr(lang, "account_title", number=number),
                                      reply_markup=account_action_keyboard(number, lang))
    elif action == "code":
        result = await store.latest_code(number)
        await safe_callback_answer(callback)
        if not result:
            await callback.message.answer(tr(lang, "code_missing"),
                                          reply_markup=account_action_keyboard(number, lang))
            return
        code, seconds_left = result
        minutes = max(1, (seconds_left + 59) // 60)
        await callback.message.answer(tr(lang, "code_ready", code=code, minutes=minutes),
                                      reply_markup=account_action_keyboard(number, lang))
    elif action == "delete_ask":
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=tr(lang, "account_delete_confirm"), callback_data=f"myacc:delete:{number}")],
            [InlineKeyboardButton(text=tr(lang, "account_delete_cancel"), callback_data=f"myacc:open:{number}")],
        ])
        await safe_callback_answer(callback)
        await callback.message.answer(tr(lang, "account_delete_prompt", number=number), reply_markup=keyboard)
    elif action == "delete":
        deleted = await store.delete_number(number, user_id)
        await safe_callback_answer(callback)
        await callback.message.answer(tr(lang, "account_deleted", number=number) if deleted
                                      else tr(lang, "account_not_found"))
        if deleted:
            await send_my_accounts(callback.message, user_id, lang)
    elif action == "transfer":
        ACCOUNT_INPUT[user_id] = number
        await safe_callback_answer(callback)
        await callback.message.answer(
            tr(lang, "account_transfer_prompt"),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=tr(lang, "account_delete_cancel"), callback_data="myacc:cancel_transfer")]
            ]),
        )
    else:
        await safe_callback_answer(callback)


@router.message(F.text, lambda message: bool(message.from_user and message.from_user.id in ACCOUNT_INPUT))
async def account_transfer_input(message: Message) -> None:
    if not message.from_user:
        return
    user_id = message.from_user.id
    number = ACCOUNT_INPUT.get(user_id)
    if not number:
        return
    user = await store.get_user(user_id)
    lang = str(user.get("language") if user else "en")
    target_id = await store.find_registered_user((message.text or "").strip())
    if target_id is None:
        await message.answer(tr(lang, "account_transfer_not_found"))
        return
    if target_id == user_id:
        await message.answer(tr(lang, "account_transfer_self"))
        return
    account_id = await store.transfer_number(number, user_id, target_id)
    if account_id is None:
        ACCOUNT_INPUT.pop(user_id, None)
        await message.answer(tr(lang, "account_not_found"))
        return
    ACCOUNT_INPUT.pop(user_id, None)
    await message.answer(tr(lang, "account_transfer_success", number=number, user_id=target_id))
    if bot is not None:
        try:
            await bot.send_message(
                chat_id=target_id,
                text=f"Вам передан аккаунт WaysGram {number}. Откройте AuthWaysGram_bot и нажмите «Мои аккаунты».",
            )
        except Exception as exc:
            log.info("Could not notify transferred account owner (%s)", type(exc).__name__)


@router.message(F.text.in_(["Настройки", "Settings"]))
async def settings_handler(message: Message) -> None:
    if not message.from_user:
        return
    user = await store.get_user(message.from_user.id)
    lang = str(user.get("language") if user else "en")
    if not user or not user.get("verified"):
        await ask_captcha(message, message.from_user.id, lang)
        return
    await message.answer(tr(lang, "settings_title"), reply_markup=language_keyboard(include_back=True))


@router.callback_query(F.data == "nav:menu")
async def return_to_main_menu(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.message:
        await callback.answer()
        return
    user = await store.get_user(callback.from_user.id)
    lang = str(user.get("language") if user else "en")
    if not user or not user.get("verified"):
        await callback.answer()
        await ask_captcha(callback.message, callback.from_user.id, lang)
        return
    await callback.answer()
    await callback.message.answer(tr(lang, "welcome"), reply_markup=main_keyboard(lang))



# Telegram-native admin panel. ADMIN_ID is the owner; delegated admins are stored in SQLite.
ADMIN_INPUT: dict[int, tuple[str, Any]] = {}

# A name carries at most three marks: more would read as noise next to the peer name.
MAX_LABELS_PER_TARGET = 3

async def init_admin_storage() -> None:
    async with aiosqlite.connect(DATABASE_PATH) as db:
        await db.executescript(db_split.qualify_ddl("""
        CREATE TABLE IF NOT EXISTS accounts (
            telegram_id INTEGER PRIMARY KEY,
            virtual_number TEXT UNIQUE,
            username TEXT NOT NULL DEFAULT '',
            display_name TEXT NOT NULL DEFAULT '',
            avatar_media_id TEXT NOT NULL DEFAULT '',
            bio TEXT NOT NULL DEFAULT '',
            stars INTEGER NOT NULL DEFAULT 0 CHECK(stars >= 0),
            grams INTEGER NOT NULL DEFAULT 0 CHECK(grams >= 0),
            is_banned INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS gift_catalog (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            price_grams INTEGER NOT NULL DEFAULT 0 CHECK(price_grams >= 0),
            supply INTEGER NOT NULL DEFAULT 0 CHECK(supply >= 0),
            created_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS user_gifts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            serial_number TEXT NOT NULL UNIQUE,
            gift_id INTEGER REFERENCES gift_catalog(id) ON DELETE SET NULL,
            gift_name TEXT NOT NULL,
            owner_telegram_id INTEGER NOT NULL,
            acquired_at INTEGER NOT NULL,
            telegram_gift_id TEXT NOT NULL DEFAULT '',
            gift_emoji TEXT NOT NULL DEFAULT '',
            telegram_gift_metadata_json TEXT NOT NULL DEFAULT '{}',
            purchase_asset TEXT NOT NULL DEFAULT 'stars',
            purchase_price INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS economy_transactions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            telegram_id INTEGER NOT NULL,
            asset TEXT NOT NULL,
            amount INTEGER NOT NULL,
            balance_after INTEGER NOT NULL,
            reason TEXT NOT NULL,
            admin_id INTEGER,
            created_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_economy_transactions_rating
            ON economy_transactions(telegram_id,asset) WHERE admin_id IS NULL;
        CREATE TABLE IF NOT EXISTS gift_transactions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_type TEXT NOT NULL,
            serial_number TEXT NOT NULL,
            gift_name TEXT NOT NULL,
            from_telegram_id INTEGER,
            to_telegram_id INTEGER NOT NULL,
            created_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_gift_transactions_acquisition
            ON gift_transactions(serial_number, to_telegram_id, id DESC);
        CREATE TABLE IF NOT EXISTS admin_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            admin_id INTEGER NOT NULL,
            action TEXT NOT NULL,
            target TEXT NOT NULL DEFAULT '',
            details TEXT NOT NULL DEFAULT '',
            created_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS authbot_admins (
            telegram_id INTEGER PRIMARY KEY CHECK(telegram_id > 0),
            added_by INTEGER NOT NULL,
            added_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS waysgram_labels (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            label_text TEXT NOT NULL CHECK(length(trim(label_text)) BETWEEN 1 AND 32),
            color TEXT NOT NULL CHECK(length(color)=7),
            created_by INTEGER NOT NULL,
            created_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS waysgram_label_assignments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            label_id INTEGER NOT NULL REFERENCES waysgram_labels(id) ON DELETE CASCADE,
            target_type TEXT NOT NULL CHECK(target_type IN ('account','channel','group')),
            target_id INTEGER NOT NULL,
            assigned_by INTEGER NOT NULL,
            assigned_at INTEGER NOT NULL,
            UNIQUE(label_id,target_type,target_id)
        );
        CREATE INDEX IF NOT EXISTS idx_waysgram_label_assignments_target
            ON waysgram_label_assignments(target_type,target_id);
        CREATE TABLE IF NOT EXISTS gift_auctions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            gift_id INTEGER NOT NULL,
            gift_name TEXT NOT NULL,
            starting_bid INTEGER NOT NULL CHECK(starting_bid > 0),
            current_bid INTEGER NOT NULL DEFAULT 0 CHECK(current_bid >= 0),
            current_bidder_id INTEGER,
            status TEXT NOT NULL DEFAULT 'active'
                CHECK(status IN ('active','ended','cancelled')),
            starts_at INTEGER NOT NULL,
            ends_at INTEGER NOT NULL,
            created_by INTEGER NOT NULL,
            created_at INTEGER NOT NULL,
            settled_at INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_gift_auctions_status_end
            ON gift_auctions(status, ends_at);
        CREATE TABLE IF NOT EXISTS auction_bids (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            auction_id INTEGER NOT NULL,
            bidder_telegram_id INTEGER NOT NULL,
            amount INTEGER NOT NULL CHECK(amount > 0),
            created_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_auction_bids_auction
            ON auction_bids(auction_id, id DESC);
        """))
        # Backfill account records for users who received virtual numbers before this panel update.
        await db.execute("""INSERT OR IGNORE INTO accounts
            (telegram_id,virtual_number,created_at,updated_at)
            SELECT telegram_id,number,created_at,created_at FROM numbers""")
        cur = await db.execute("PRAGMA table_info(accounts)")
        account_columns = {str(row[1]) for row in await cur.fetchall()}
        if "username" not in account_columns:
            await db.execute("ALTER TABLE accounts ADD COLUMN username TEXT NOT NULL DEFAULT ''")
        if "display_name" not in account_columns:
            await db.execute("ALTER TABLE accounts ADD COLUMN display_name TEXT NOT NULL DEFAULT ''")
        if "avatar_media_id" not in account_columns:
            await db.execute("ALTER TABLE accounts ADD COLUMN avatar_media_id TEXT NOT NULL DEFAULT ''")
        if "bio" not in account_columns:
            await db.execute("ALTER TABLE accounts ADD COLUMN bio TEXT NOT NULL DEFAULT ''")
        cur = await db.execute("PRAGMA table_info(gift_transactions)")
        gift_transaction_columns = {row[1] for row in await cur.fetchall()}
        if "message_id" not in gift_transaction_columns:
            await db.execute("ALTER TABLE gift_transactions ADD COLUMN message_id INTEGER")
        cur = await db.execute("PRAGMA table_info(user_gifts)")
        user_gift_columns = {str(row[1]) for row in await cur.fetchall()}
        if "telegram_gift_id" not in user_gift_columns:
            await db.execute("ALTER TABLE user_gifts ADD COLUMN telegram_gift_id TEXT NOT NULL DEFAULT ''")
        if "gift_emoji" not in user_gift_columns:
            await db.execute("ALTER TABLE user_gifts ADD COLUMN gift_emoji TEXT NOT NULL DEFAULT ''")
        if "telegram_gift_metadata_json" not in user_gift_columns:
            await db.execute(
                "ALTER TABLE user_gifts ADD COLUMN telegram_gift_metadata_json TEXT NOT NULL DEFAULT '{}'"
            )
        await db.commit()


async def ensure_system_account() -> None:
    """Create the reserved WaysGram sender identity after all account tables exist."""
    now = int(time.time())
    async with aiosqlite.connect(DATABASE_PATH) as db:
        await db.execute(
            """INSERT INTO accounts
               (telegram_id,virtual_number,username,display_name,stars,grams,is_banned,created_at,updated_at)
               VALUES(?,?,'waysgram','WaysGram',0,0,0,?,?)
               ON CONFLICT(telegram_id) DO UPDATE SET
                   virtual_number=excluded.virtual_number,
                   username=excluded.username,
                   display_name=excluded.display_name,
                   updated_at=excluded.updated_at""",
            (SYSTEM_ACCOUNT_ID, SYSTEM_ACCOUNT_NUMBER, now, now),
        )
        await db.commit()


async def account_is_banned(telegram_id: int) -> bool:
    async with aiosqlite.connect(DATABASE_PATH) as db:
        cur = await db.execute("SELECT is_banned FROM accounts WHERE telegram_id=?", (telegram_id,))
        row = await cur.fetchone()
        return bool(row and row[0])


app.include_router(
    build_messenger_router(
        lambda: DATABASE_PATH,
        store,
        lambda: bot,
        account_is_banned,
        lambda: mtproto_gift_catalog,
        admin_id=ADMIN_ID,
    )
)


_PHONE_NAME_CHARS = set("0123456789+ -()")


def looks_like_phone_name(value: str | None) -> bool:
    """Похоже ли значение на номер телефона, а не на имя."""
    text = str(value or "").strip()
    if len(text) < 5:
        return False
    digits = sum(1 for ch in text if ch.isdigit())
    return digits >= 5 and all(ch.isdigit() or ch in _PHONE_NAME_CHARS for ch in text)


def name_or_empty(value: str | None) -> str:
    """Имя из Telegram: телефонные номера именем не считаем (см. «в чатах вместо имени номер»)."""
    text = str(value or "").strip()
    return "" if looks_like_phone_name(text) else text


async def ensure_account(telegram_id: int, number: str, username: str = "", display_name: str = "") -> None:
    """Create a WaysGram account once and grant its one-time welcome balance."""
    now = int(time.time())
    display_name = name_or_empty(display_name)
    async with aiosqlite.connect(DATABASE_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute(
            """INSERT OR IGNORE INTO accounts
               (telegram_id,virtual_number,username,display_name,stars,grams,created_at,updated_at)
               VALUES(?,?,?,?,5000,15,?,?)""",
            (telegram_id, number, username[:64], display_name[:128], now, now),
        )
        created = cur.rowcount == 1
        if not created:
            # Имя, которое человек выбрал в приложении, не перетираем повторным входом
            # в бота; меняем только пустое или записанное номером телефона.
            cur = await db.execute("SELECT display_name FROM accounts WHERE telegram_id=?", (telegram_id,))
            stored = await cur.fetchone()
            current = str(stored[0] or "").strip() if stored else ""
            keep = current if current and not looks_like_phone_name(current) else display_name
            await db.execute(
                """UPDATE accounts SET virtual_number=?,username=?,display_name=?,updated_at=?
                   WHERE telegram_id=?""",
                (number, username[:64], keep[:128], now, telegram_id),
            )
        else:
            # Keep both welcome grants visible in the same transaction as their balances.
            await db.executemany(
                """INSERT INTO economy_transactions
                   (telegram_id,asset,amount,balance_after,reason,admin_id,created_at)
                   VALUES(?,?,?,?,?,NULL,?)""",
                [
                    (telegram_id, "stars", 5000, 5000, "welcome_bonus", now),
                    (telegram_id, "grams", 15, 15, "welcome_bonus", now),
                ],
            )
            # The welcome conversation is created exactly once with the account.
            await db.execute(
                """INSERT INTO messages(sender_telegram_id,recipient_telegram_id,body,created_at)
                   VALUES(?,?,?,?)""",
                (SYSTEM_ACCOUNT_ID, telegram_id, WELCOME_DM_TEXT, now),
            )
        await db.commit()

async def is_authbot_admin(telegram_id: int) -> bool:
    if telegram_id == ADMIN_ID:
        return True
    async with aiosqlite.connect(DATABASE_PATH) as db:
        cur = await db.execute("SELECT 1 FROM authbot_admins WHERE telegram_id=?", (telegram_id,))
        return await cur.fetchone() is not None


def is_private_admin_chat(message: Message | None) -> bool:
    # Telegram supplies chat.type; the default also permits minimal test doubles.
    return message is not None and getattr(getattr(message, "chat", None), "type", "private") == "private"


async def resolve_admin_target(value: str) -> tuple[int | None, str]:
    """Resolve a Telegram ID, or an exact Telegram username previously seen by the bot."""
    value = value.strip()
    if value.isascii() and value.isdigit():
        if len(value) > 19:
            return None, "Некорректный Telegram ID."
        number = int(value)
        if 0 < number <= 2**63 - 1:
            return number, ""
        return None, "Некорректный Telegram ID."
    username = value.removeprefix("@").lower()
    if not re.fullmatch(r"[a-z0-9_]{5,32}", username):
        return None, "Введите корректный Telegram ID или @username."
    async with aiosqlite.connect(DATABASE_PATH) as db:
        cur = await db.execute("SELECT telegram_id FROM users WHERE lower(username)=? LIMIT 2", (username,))
        rows = await cur.fetchall()
    if not rows:
        return None, "Username не найден: пользователь должен сначала открыть AuthBot. Можно ввести Telegram ID."
    if len(rows) != 1:
        return None, "Username неоднозначен: укажите точный Telegram ID."
    return int(rows[0][0]), username


async def admin_log(action: str, target: str = "", details: str = "", *, actor_id: int | None = None) -> None:
    async with aiosqlite.connect(DATABASE_PATH) as db:
        await db.execute("INSERT INTO admin_logs(admin_id,action,target,details,created_at) VALUES(?,?,?,?,?)",
            (ADMIN_ID if actor_id is None else actor_id, action, target[:120], details[:500], int(time.time())))
        await db.commit()

async def admin_labels_page() -> tuple[str, InlineKeyboardMarkup]:
    async with aiosqlite.connect(DATABASE_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            """SELECT l.id,l.label_text,l.color,
                      (SELECT COUNT(*) FROM waysgram_label_assignments a
                       WHERE a.label_id=l.id) AS assigned_count
               FROM waysgram_labels l ORDER BY l.id DESC"""
        )
        rows = await cur.fetchall()
    keyboard = [[("➕ Создать новую метку", "wgadm:labelnew")]]
    for row in rows:
        keyboard.append([(
            f"{row['label_text']} · {row['color']} · {int(row['assigned_count'])}"[:64],
            f"wgadm:label:{int(row['id'])}",
        )])
    keyboard.append([("⬅️ В меню", "wgadm:home")])
    body = (
        f"Метки WaysGram · шаблонов: {len(rows)}\n"
        "Создайте метку один раз — она сохранится как шаблон для повторной выдачи."
    )
    return body, admin_keyboard(keyboard)


async def admin_label_card(label_id: int) -> tuple[str, InlineKeyboardMarkup] | None:
    async with aiosqlite.connect(DATABASE_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            """SELECT l.id,l.label_text,l.color,
                      (SELECT COUNT(*) FROM waysgram_label_assignments a
                       WHERE a.label_id=l.id) AS assigned_count
               FROM waysgram_labels l WHERE l.id=?""",
            (label_id,),
        )
        row = await cur.fetchone()
    if row is None:
        return None
    assigned = int(row["assigned_count"])
    body = (
        f"Метка #{int(row['id'])}\n\n"
        f"Текст: {row['label_text']}\nЦвет: {row['color']}\n"
        f"Назначений: {assigned}"
    )
    keyboard = [[("Выдать метку", f"wgadm:labelassign:{label_id}")]]
    if assigned:
        keyboard.append([(f"Кому выдана ({assigned})", f"wgadm:labeltargets:{label_id}")])
    keyboard.append([("Удалить шаблон", f"wgadm:labeldeleteask:{label_id}")])
    keyboard.append([("⬅️ К меткам", "wgadm:labels")])
    return body, admin_keyboard(keyboard)


async def admin_find_label_target(target_type: str, value: str) -> tuple[int, str] | None:
    value = value.strip()
    async with aiosqlite.connect(DATABASE_PATH) as db:
        db.row_factory = aiosqlite.Row
        if target_type == "account":
            if value.isdigit():
                cur = await db.execute(
                    "SELECT telegram_id,username,display_name FROM accounts WHERE telegram_id=?",
                    (int(value),),
                )
            else:
                cur = await db.execute(
                    """SELECT telegram_id,username,display_name FROM accounts
                       WHERE lower(username)=? COLLATE NOCASE LIMIT 1""",
                    (value.lstrip("@").lower(),),
                )
            row = await cur.fetchone()
            if row is None:
                return None
            username = str(row["username"] or "").strip()
            title = f"@{username}" if username else (
                str(row["display_name"] or "").strip() or f"TG {int(row['telegram_id'])}"
            )
            return int(row["telegram_id"]), title

        if target_type == "channel":
            if value.isdigit():
                cur = await db.execute(
                    "SELECT id,title,username FROM channels WHERE id=?",
                    (int(value),),
                )
            else:
                cur = await db.execute(
                    """SELECT id,title,username FROM channels
                       WHERE lower(username)=? COLLATE NOCASE LIMIT 1""",
                    (value.lstrip("@").lower(),),
                )
            row = await cur.fetchone()
            if row is None:
                return None
            username = str(row["username"] or "").strip()
            title = f"@{username}" if username else (
                str(row["title"] or f"Канал #{int(row['id'])}")
            )
            return int(row["id"]), title

        if target_type == "group":
            if value.isdigit():
                cur = await db.execute(
                    "SELECT id,title,username FROM chat_groups WHERE id=?",
                    (int(value),),
                )
            else:
                cur = await db.execute(
                    """SELECT id,title,username FROM chat_groups
                       WHERE lower(username)=? COLLATE NOCASE LIMIT 1""",
                    (value.lstrip("@").lower(),),
                )
            row = await cur.fetchone()
            if row is None:
                return None
            username = str(row["username"] or "").strip()
            title = f"@{username}" if username else (
                str(row["title"] or f"Группа #{int(row['id'])}")
            )
            return int(row["id"]), title
    return None


async def admin_label_count(target_type: str, target_id: int) -> int:
    async with aiosqlite.connect(DATABASE_PATH) as db:
        cur = await db.execute(
            """SELECT COUNT(*) FROM waysgram_label_assignments
               WHERE target_type=? AND target_id=?""",
            (target_type, target_id),
        )
        return int((await cur.fetchone())[0])


async def admin_assign_label(label_id: int, target_type: str, target_id: int, *, actor_id: int | None = None) -> bool:
    actor_id = ADMIN_ID if actor_id is None else actor_id
    now = int(time.time())
    async with aiosqlite.connect(DATABASE_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT 1 FROM waysgram_labels WHERE id=?", (label_id,))
        if await cur.fetchone() is None:
            await db.rollback()
            return False
        cur = await db.execute(
            """INSERT OR IGNORE INTO waysgram_label_assignments
               (label_id,target_type,target_id,assigned_by,assigned_at)
               VALUES(?,?,?,?,?)""",
            (label_id, target_type, target_id, actor_id, now),
        )
        added = cur.rowcount == 1
        if added:
            await db.execute(
                "INSERT INTO admin_logs(admin_id,action,target,details,created_at) VALUES(?,?,?,?,?)",
                (actor_id, "label_assign", f"{target_type}:{target_id}", f"label_id={label_id}", now),
            )
        await db.commit()
    return added


async def admin_label_targets(label_id: int) -> list[tuple[str, int, str]]:
    """Every hand-out of a mark as (target_type, target_id, title)."""
    async with aiosqlite.connect(DATABASE_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            """SELECT target_type,target_id FROM waysgram_label_assignments
               WHERE label_id=? ORDER BY assigned_at,id""",
            (label_id,),
        )
        rows = await cur.fetchall()
    targets: list[tuple[str, int, str]] = []
    for row in rows:
        target_type = str(row["target_type"])
        target_id = int(row["target_id"])
        found = await admin_find_label_target(target_type, str(target_id))
        title = found[1] if found else f"{target_type} {target_id}"
        targets.append((target_type, target_id, title))
    return targets


async def admin_label_targets_page(label_id: int) -> tuple[str, InlineKeyboardMarkup] | None:
    if await admin_label_card(label_id) is None:
        return None
    targets = await admin_label_targets(label_id)
    keyboard = [[
        (
            f"❌ Снять: {title} ({target_type} {target_id})"[:64],
            f"wgadm:labelunassign:{label_id}:{target_type}:{target_id}",
        )
    ] for target_type, target_id, title in targets]
    keyboard.append([("⬅️ К метке", f"wgadm:label:{label_id}")])
    lines = [f"• {title} — {target_type} {target_id}" for target_type, target_id, title in targets]
    body = f"Кому выдана метка #{label_id}\n\n" + ("\n".join(lines) if lines else "Пока никому.")
    return body, admin_keyboard(keyboard)


async def admin_unassign_label(label_id: int, target_type: str, target_id: int, *, actor_id: int | None = None) -> bool:
    actor_id = ADMIN_ID if actor_id is None else actor_id
    now = int(time.time())
    async with aiosqlite.connect(DATABASE_PATH) as db:
        cur = await db.execute(
            """DELETE FROM waysgram_label_assignments
               WHERE label_id=? AND target_type=? AND target_id=?""",
            (label_id, target_type, target_id),
        )
        removed = cur.rowcount > 0
        if removed:
            await db.execute(
                "INSERT INTO admin_logs(admin_id,action,target,details,created_at) VALUES(?,?,?,?,?)",
                (actor_id, "label_unassign", f"{target_type}:{target_id}",
                 f"label_id={label_id}", now),
            )
        await db.commit()
    return removed


def admin_keyboard(rows: list[list[tuple[str, str]]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data=data) for label, data in row]
        for row in rows
    ])

def admin_home_keyboard(actor_id: int | None = None) -> InlineKeyboardMarkup:
    rows = [
        [("🗄 Управление БД", "wgadm:db")],
        [("📊 Статистика", "wgadm:stats")],
        [("👥 Аккаунты", "wgadm:accounts")],
        # Один вход в подарки: и Telegram-коллекции, и наши собственные (Mellstroy).
        [("🎁 Подарки Telegram (цены и остатки)", "wgadm:tggifts")],
        [("🏷 Метки", "wgadm:labels")],
        [("➕ Создать аккаунт", "wgadm:newacct"), ("🏷 Создать юзернейм", "wgadm:newuname")],
        [("📦 Инвентарь", "wgadm:inventory"), ("🧾 Операции", "wgadm:transactions")],
        [("🎟 История подарков", "wgadm:gifthistory")],
        [("📡 Каналы", "wgadm:channels")],
        [("👥 Группы", "wgadm:groups"), ("🤖 Боты", "wgadm:bots")],
        [("🔐 Журнал действий", "wgadm:logs")],
        [("📄 Получить логи", "wgadm:getlogs")],
    ]
    if actor_id is None or actor_id == ADMIN_ID:
        rows.insert(0, [("➕ Добавить админа", "wgadm:addadmin")])
    return admin_keyboard(rows)

async def admin_show(callback: CallbackQuery, text: str,
                     reply_markup: InlineKeyboardMarkup | None = None, **kwargs: Any) -> None:
    """Обновляет сообщение админки вместо отправки нового.

    Панель должна жить в одном сообщении: иначе на каждое нажатие в чате появляется новая
    копия меню. Если текст не изменился (Telegram отвечает «message is not modified») или
    сообщение уже нельзя править, отправляем новое — это единственный безопасный откат.
    """
    message = callback.message
    if message is not None:
        try:
            await message.edit_text(text, reply_markup=reply_markup, **kwargs)
            return
        except TelegramBadRequest as error:
            if "message is not modified" in str(error).lower():
                return
        except Exception:  # noqa: BLE001 - правка не должна ломать навигацию
            pass
    if message is not None:
        await message.answer(text, reply_markup=reply_markup, **kwargs)


async def admin_account_card(telegram_id: int) -> tuple[str, InlineKeyboardMarkup] | None:
    async with aiosqlite.connect(DATABASE_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("""SELECT a.*,u.language FROM accounts a
            LEFT JOIN users u ON u.telegram_id=a.telegram_id WHERE a.telegram_id=?""", (telegram_id,))
        row = await cur.fetchone()
        if not row:
            return None
        cur = await db.execute("SELECT COUNT(*) FROM user_gifts WHERE owner_telegram_id=?", (telegram_id,))
        gift_count = int((await cur.fetchone())[0])
    status = "заблокирован" if row["is_banned"] else "активен"
    body = (f"Аккаунт WaysGram\n\nTelegram ID: {telegram_id}\n"
        f"Виртуальный номер: {row['virtual_number'] or 'не назначен'}\n"
        f"Username: @{row['username'] or '—'}\nИмя: {row['display_name'] or '—'}\n"
        f"Статус: {status}\nЯзык: {row['language'] or 'не выбран'}\n"
        f"Stars: {row['stars']}\nGram: {row['grams']}\nПодарков: {gift_count}")
    ban_label = "Разблокировать" if row["is_banned"] else "Заблокировать"
    return body, admin_keyboard([
        [("➕ Начислить Stars", f"wgadm:credit:stars:{telegram_id}"), ("➕ Начислить Gram", f"wgadm:credit:grams:{telegram_id}")],
        [("🎁 Выдать подарок", f"wgadm:grant:{telegram_id}"), ("💎 Выдать NFT-подарок", f"wgadm:nftgrant:{telegram_id}")],
        [("📦 Подарки аккаунта", f"wgadm:usergifts:{telegram_id}")],
        [("↔️ Передать подарок", f"wgadm:transfer:{telegram_id}")],
        [(ban_label, f"wgadm:ban:{telegram_id}")],
        [("⬅️ В меню", "wgadm:home")],
    ])

GRANT_PAGE_SIZE = 10
GRANT_MAX_QUANTITY = 100
NFT_GRANT_MAX_QUANTITY = 150


async def admin_grant_catalog() -> list[dict[str, Any]]:
    """Both gift catalogues, including Telegram gifts not currently in the store."""
    rows = await telegram_gift_rows()
    gifts = [{"source": "telegram", "id": str(row["id"]), "name": str(row["title"])} for row in rows]
    async with aiosqlite.connect(DATABASE_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT id,name FROM gift_catalog ORDER BY id")
        gifts.extend({"source": "legacy", "id": str(row["id"]), "name": str(row["name"])}
                     for row in await cur.fetchall())
    # Свои подарки (Mellstroy и другие) выдаются теми же кнопками, что и Telegram-подарки.
    gifts.extend({"source": "waysgram", "id": gift_id, "name": str(settings["title"])}
                 for gift_id, settings in waysgram_gifts.GIFTS.items()
                 if waysgram_gifts.is_waysgram_gift(gift_id))
    return gifts


def admin_grant_page(state: dict[str, Any], page: int) -> tuple[str, InlineKeyboardMarkup]:
    everything = state["gifts"]
    letters = state.setdefault("letters", _first_letters(everything))
    letter = state.get("letter", "")
    gifts = _filter_by_letter(everything, letter)
    last = max(0, (len(gifts) - 1) // GRANT_PAGE_SIZE)
    page = min(max(0, page), last)
    token = state["token"]
    keyboard = [[(f"{'🎁' if gift['source'] == 'telegram' else '📦'} {gift['name']}"[:64],
                  f"wgadm:gsel:{token}:{everything.index(gift)}")]
                for gift in gifts if page * GRANT_PAGE_SIZE <= (gifts.index(gift)) < (page + 1) * GRANT_PAGE_SIZE]
    keyboard[0:0] = _letter_rows(letters, f"wgadm:gletter:{token}:", letter)
    nav = []
    if page: nav.append(("⬅️ Назад", f"wgadm:gpage:{token}:{page - 1}"))
    if page < last: nav.append(("Вперёд ➡️", f"wgadm:gpage:{token}:{page + 1}"))
    if nav: keyboard.append(nav)
    keyboard.append([("⬅️ К аккаунту", f"wgadm:user:{state['user_id']}")])
    text = (f"Выберите подарок · страница {page + 1} из {last + 1} · всего {len(gifts)}.\n"
            "Административная выдача бесплатна и не меняет остатки магазина WaysGram. "
            "Это внутренние подарки WaysGram, не отправка в Telegram.")
    if letter:
        text += f"\nФильтр по букве: {letter} · всего в каталоге {len(everything)}."
    if not gifts: text += "\n\nКаталог пуст: сначала загрузите подарки в AuthBot."
    return text, admin_keyboard(keyboard)


NFT_SLOTS = ('model', 'backdrop', 'pattern')
NFT_LABELS = {'model': 'Модель', 'backdrop': 'Фон', 'pattern': 'Узор (эмодзи)'}


async def admin_nft_options(db, gift, *, include_craft_models: bool = False):
    gift_id = str(gift['id'])
    craft_models = await gift_crafting.collection_models(db, gift_id) if include_craft_models else []
    _, pool = gift_upgrades.pool_for_gift(gift_id)
    metadata = await _telegram_gift_metadata(db, gift_id)
    # Свои подарки (Mellstroy) не имеют пула Telegram, но их модели лежат в бандле,
    # а узоры и фоны берутся у подарка-донора — атрибуты у них есть.
    if not craft_models and not waysgram_gifts.is_waysgram_gift(gift_id) and not _gift_supports_upgrade(gift_id, metadata):
        return {}
    live = await _gift_attribute_rows(db, gift_id)
    options = {}
    for slot in NFT_SLOTS:
        colored = slot == 'backdrop'
        rows = gift_upgrades._live_rows(live, slot)
        entries = (pool or {}).get(slot + 's', [])
        weights = gift_upgrades._slot_weights(entries, colored=colored)
        by_name = {}
        for entry, weight in zip(entries, weights):
            trait = gift_upgrades._backdrop_traits(entry) if colored else gift_upgrades._model_traits(entry)
            trait['permille'] = gift_upgrades._effective_permille(weight, weights)
            by_name[_normalise_attribute_name(trait['name'])] = trait
        live_weights = gift_upgrades._live_weights(rows)
        for row, weight in zip(rows, live_weights):
            trait = gift_upgrades._live_traits(row, slot, len(rows))
            key = _normalise_attribute_name(trait['name'])
            if len(rows) > 1:
                trait['permille'] = gift_upgrades._effective_permille(weight, live_weights)
            elif key in by_name:
                trait['permille'] = by_name[key]['permille']
            by_name[key] = trait
        if slot == 'model':
            # WaysGram-exclusive models are not in Telegram's pool; the admin can still
            # pick one to mint a gift with exactly that artwork.
            for entry in gift_upgrades.special_models(gift_id):
                trait = gift_upgrades.special_model_trait(entry)
                by_name[_normalise_attribute_name(trait['name'])] = trait
            for row in craft_models:
                trait = gift_upgrades._live_traits(row, slot, len(craft_models))
                trait["crafted"] = True
                by_name[_normalise_attribute_name(trait['name'])] = trait
        options[slot] = list(by_name.values())
    return options


def _first_letters(entries: list[Any], key: str = 'name') -> list[str]:
    """Буквы, с которых начинаются варианты — для быстрого фильтра по алфавиту."""
    letters: list[str] = []
    for entry in entries:
        name = str(entry.get(key) if isinstance(entry, dict) else entry or '').strip()
        if not name:
            continue
        letter = name[0].upper()
        if letter not in letters:
            letters.append(letter)
    return sorted(letters)


def _filter_by_letter(entries: list[Any], letter: str, key: str = 'name') -> list[Any]:
    if not letter:
        return entries
    return [entry for entry in entries
            if str(entry.get(key) if isinstance(entry, dict) else entry or '').strip()
            .upper().startswith(letter)]


def _letter_rows(letters: list[str], callback_prefix: str, selected: str = '') -> list[list[tuple[str, str]]]:
    """Кнопки алфавита: по шесть букв в ряд, выбранная подсвечена галочкой."""
    rows: list[list[tuple[str, str]]] = []
    if len(letters) < 2:
        return rows
    row: list[tuple[str, str]] = [('Все', callback_prefix + 'all')]
    for index, letter in enumerate(letters):
        label = ('✅ ' if letter == selected else '') + letter
        row.append((label, callback_prefix + str(index)))
        if len(row) == 7:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return rows


def _trait_chance(trait: dict[str, Any]) -> str:
    """Human chance of an attribute: exact percent when known, otherwise permille."""
    if trait.get('chance_percent'):
        return f"{trait['chance_percent']:g}%"
    return f"{trait['permille'] / 10:g}%"


def admin_nft_page(state, page=0):
    stage = state['stage']
    slots = state.get('slots') or list(NFT_SLOTS)
    everything = state['gifts'] if stage == 'gift' else state['options'][stage] if stage in NFT_SLOTS else []
    letters = state.setdefault('letters', {}).setdefault(stage, _first_letters(everything))
    letter = state.setdefault('letter', {}).get(stage, '')
    options = _filter_by_letter(everything, letter)
    last = max(0, (len(options) - 1) // GRANT_PAGE_SIZE)
    page = max(0, min(page, last))
    key = f"wgadm:nft:{state['token']}:{stage}:"
    rows = []
    if stage == 'confirm':
        text = f"Выдать NFT-подарок WaysGram «{state['gift']['name']}» аккаунту {state['user_id']}?"
    else:
        text = f"Выберите: {NFT_LABELS.get(stage, 'подарок')} · {page + 1}/{last + 1}"
        if letter:
            text += f"\nФильтр по букве: {letter} · всего {len(everything)}, подходит {len(options)}"
    selected = state.get('selected', {})
    for slot in slots:
        if slot in selected:
            trait = selected[slot]
            text += f"\n{NFT_LABELS[slot]}: {trait['name']} · {_trait_chance(trait)}"
    if 'backdrop' in selected and 'pattern' in selected:
        chance = selected['backdrop']['permille'] * selected['pattern']['permille'] / 10000
        text += f"\nФон + узор при независимом выпадении: ≈ {chance:g}%"
    if stage == 'confirm':
        text += f"\n\nВведите количество от 1 до {NFT_GRANT_MAX_QUANTITY}. Ввод числа подтверждает выдачу."
    else:
        # Выбор буквы — над списком: так до нужной модели не нужно листать полсотни кнопок.
        rows.extend(_letter_rows(letters, key + 'o', letter))
        for index in range(page * GRANT_PAGE_SIZE, min(len(options), (page + 1) * GRANT_PAGE_SIZE)):
            entry = options[index]
            title = entry['name'][:44] + (f" · {_trait_chance(entry)}" if stage != 'gift' else '')
            rows.append([(title, key + f's{everything.index(entry)}')])
        nav = []
        if page: nav.append(('⬅️', key + f'p{page - 1}'))
        if page < last: nav.append(('➡️', key + f'p{page + 1}'))
        if nav: rows.append(nav)
    if stage != 'gift': rows.append([('↩️ Начать выбор заново', f"wgadm:nftgrant:{state['user_id']}")])
    rows.append([('⬅️ К аккаунту', f"wgadm:user:{state['user_id']}")])
    return text, admin_keyboard(rows)


async def admin_grant_gifts(actor_id: int, payload: dict[str, Any], quantity: int) -> None:
    """Mint gifts into the selected WaysGram inventory in one audited transaction."""
    selected = payload.get("selected")
    limit = NFT_GRANT_MAX_QUANTITY if selected is not None else GRANT_MAX_QUANTITY
    if isinstance(quantity, bool) or not isinstance(quantity, int) or not 1 <= quantity <= limit:
        raise ValueError("Некорректное количество подарков.")
    from_id, user_id, gift = SYSTEM_ACCOUNT_ID, int(payload["user_id"]), payload["gift"]
    now = int(time.time())
    async with aiosqlite.connect(DATABASE_PATH) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT 1 FROM accounts WHERE telegram_id=?", (user_id,))
        if not await cur.fetchone():
            raise ValueError("Аккаунт больше не найден. Начните выдачу заново.")
        source, gift_id = gift["source"], str(gift["id"])
        name, emoji, metadata = "", "", {}
        legacy_id = None
        if source == "telegram":
            cur = await db.execute("""SELECT 1 FROM telegram_gift_catalog WHERE gift_id=?
                UNION ALL SELECT 1 FROM telegram_mtproto_gift_catalog WHERE gift_id=?
                UNION ALL SELECT 1 FROM telegram_gift_prices WHERE gift_id=? LIMIT 1""", (gift_id, gift_id, gift_id))
            if not await cur.fetchone():
                raise ValueError("Подарок больше не найден в каталоге. Начните выдачу заново.")
            metadata = await _telegram_gift_metadata(db, gift_id) or {
                "id": gift_id, "source": "telegram", "title": gift["name"],
                "emoji": "", "sticker_available": False, "sticker": {},
            }
            name = str(metadata.get("title") or gift["name"])
            emoji = str(metadata.get("emoji") or "")
        elif source == "waysgram":
            settings = waysgram_gifts.settings(gift_id)
            if not settings:
                raise ValueError("Подарок больше не найден в каталоге. Начните выдачу заново.")
            name = str(settings["title"])
            emoji = str(settings.get("emoji") or "")
            metadata = {"id": gift_id, "source": "waysgram", "title": name, "emoji": emoji,
                        "sticker_available": True, "sticker": {}}
        elif source == "legacy":
            legacy_id = int(gift_id)
            cur = await db.execute("SELECT name FROM gift_catalog WHERE id=?", (legacy_id,))
            row = await cur.fetchone()
            if not row: raise ValueError("Подарок больше не найден в каталоге. Начните выдачу заново.")
            name = str(row["name"])
        else:
            raise ValueError("Подарок не найден. Начните выдачу заново.")
        attributes = {}
        gift_key = None
        if selected is not None:
            # Достаточно одного явно выбранного слота: остальные докатываются из пула.
            # Раньше требовался полный набор model+backdrop+pattern, и коллекция без
            # загруженных узоров отказывала, хотя модели у неё есть.
            if (source not in {"telegram", "waysgram"} or not isinstance(selected, dict)
                    or not selected or not set(selected) <= set(NFT_SLOTS)):
                raise ValueError("Некорректный выбор NFT-подарка.")
            options = await admin_nft_options(
                db, gift, include_craft_models=payload.get("include_craft_models") is True,
            )
            if any(selected[slot] not in options.get(slot, []) for slot in selected):
                raise ValueError("Атрибуты обновились. Выберите NFT-подарок заново.")
            gift_key, pool = gift_upgrades.pool_for_gift(gift_id)
            live = await _gift_attribute_rows(db, gift_id)
            rolled = gift_upgrades.roll_traits(pool or {}, now, live=live, gift_id=gift_id)
            traits = {slot: rolled[slot] for slot in NFT_SLOTS}
            traits.update({slot: selected[slot] for slot in selected if slot in traits})
            model = dict(traits["model"])
            crafted = model.pop("crafted", False)
            traits["model"] = model
            attributes = {"upgrade_level": 1, "upgrade_source": "admin_grant", "last_upgraded_at": now,
                          "collectible_traits": {"version": gift_upgrades.TRAITS_VERSION, "rolled_at": now,
                              "roll_source": "admin_grant", "strict_artwork": True, **traits,
                              "rarity": gift_upgrades._rarest(t["rarity"] for t in traits.values())}}
            if crafted:
                attributes["crafted"] = True
        snapshot = json.dumps(metadata, ensure_ascii=False, separators=(",", ":"))
        for _ in range(quantity):
            serial = "WG-" + secrets.token_hex(6).upper()
            await db.execute("""INSERT INTO user_gifts
                (serial_number,gift_id,telegram_gift_id,gift_name,gift_emoji,telegram_gift_metadata_json,
                 owner_telegram_id,acquired_at,purchase_asset,purchase_price)
                VALUES(?,?,?,?,?,?,?,?,'stars',0)""",
                (serial, legacy_id, gift_id if source in {"telegram", "waysgram"} else "",
                 name, emoji, snapshot, user_id, now))
            if attributes:
                await db.execute("UPDATE user_gifts SET upgrade_level=1,attributes_json=? WHERE serial_number=?",
                                 (json.dumps(attributes, ensure_ascii=False), serial))
                await _assign_unique_number(db, serial, gift_key or gift_id, now)
            await db.execute("""INSERT INTO gift_transactions
                (event_type,serial_number,gift_name,from_telegram_id,to_telegram_id,created_at)
                VALUES('admin_grant',?,?,?,?,?)""", (serial, name, from_id, user_id, now))
        await db.execute("""INSERT INTO admin_logs(admin_id,action,target,details,created_at)
            VALUES(?,?,?,?,?)""", (actor_id, "nft_gift_grant" if attributes else "gift_grant", str(user_id),
            f"source={source}; gift_id={gift_id}; name={name}; quantity={quantity}; store_stock=unchanged; traits={json.dumps(selected, ensure_ascii=False)}", now))
        cur = await db.execute("INSERT INTO messages(sender_telegram_id,recipient_telegram_id,body,created_at) VALUES(?,?,?,?)",
            (from_id, user_id, f"Вам выдан {'NFT-подарок' if attributes else 'подарок'} WaysGram: {name} × {quantity}. Найти его можно в подарках профиля.", now))
        await db.execute("""INSERT INTO message_events(scope,chat_id,user_a,user_b,message_id,kind,actor_id,created_at)
            VALUES('dm',0,?,?,?,'new_message',?,?)""",
            (min(from_id, user_id), max(from_id, user_id), int(cur.lastrowid), from_id, now))
        await db.commit()


async def admin_db_accounts_page() -> tuple[str, InlineKeyboardMarkup]:
    async with aiosqlite.connect(DATABASE_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            """SELECT COALESCE(n.owner_telegram_id,n.telegram_id) AS owner_id,
                      COALESCE(NULLIF(a.username,''),NULLIF(u.username,''),'') AS username,
                      COALESCE(NULLIF(a.display_name,''),'') AS display_name,
                      COUNT(*) AS account_count
               FROM numbers n
               LEFT JOIN accounts a ON a.telegram_id=COALESCE(n.owner_telegram_id,n.telegram_id)
               LEFT JOIN users u ON u.telegram_id=COALESCE(n.owner_telegram_id,n.telegram_id)
               GROUP BY COALESCE(n.owner_telegram_id,n.telegram_id)
               ORDER BY account_count DESC, owner_id ASC"""
        )
        rows = await cur.fetchall()
    keyboard = []
    for row in rows:
        owner_id = int(row["owner_id"])
        username = str(row["username"] or "").strip()
        display_name = str(row["display_name"] or "").strip()
        label = f"@{username}" if username else (display_name or f"TG {owner_id}")
        keyboard.append([(f"{label} ({int(row['account_count'])})"[:64], f"wgadm:dbowner:{owner_id}")])
    body = (f"Пользователи · {len(rows)}\nВыберите пользователя, чтобы увидеть его аккаунты:"
            if rows else "Пользователей с аккаунтами пока нет.")
    keyboard.append([("⬅️ В управление БД", "wgadm:db")])
    return body, admin_keyboard(keyboard)


async def admin_db_owner_accounts(owner_id: int) -> tuple[str, InlineKeyboardMarkup]:
    async with aiosqlite.connect(DATABASE_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            """SELECT n.telegram_id AS account_id,n.number,
                      a.username,a.display_name,a.stars,a.grams
               FROM numbers n
               LEFT JOIN accounts a ON a.telegram_id=n.telegram_id
               WHERE COALESCE(n.owner_telegram_id,n.telegram_id)=?
               ORDER BY n.created_at DESC,n.telegram_id DESC""",
            (owner_id,),
        )
        rows = await cur.fetchall()
        cur = await db.execute(
            "SELECT username,display_name FROM accounts WHERE telegram_id=?",
            (owner_id,),
        )
        owner = await cur.fetchone()
    if not rows:
        return "У пользователя больше нет аккаунтов.", admin_keyboard([
            [("⬅️ К аккаунтам", "wgadm:dbaccounts")],
        ])
    username = str(owner["username"] or "").strip() if owner else ""
    display_name = str(owner["display_name"] or "").strip() if owner else ""
    owner_label = f"@{username}" if username else (display_name or f"TG {owner_id}")
    keyboard = []
    for row in rows:
        keyboard.append([(
            f"{row['number']} · TG {row['account_id']}"[:64],
            f"wgadm:dbaccount:{int(row['account_id'])}",
        )])
    keyboard.append([("⬅️ К пользователям", "wgadm:dbaccounts")])
    return f"Аккаунты {owner_label} · {len(rows)} шт.", admin_keyboard(keyboard)


async def admin_db_account_panel(account_id: int) -> tuple[str, InlineKeyboardMarkup] | None:
    card = await admin_account_card(account_id)
    if not card:
        return None
    async with aiosqlite.connect(DATABASE_PATH) as db:
        cur = await db.execute(
            "SELECT COALESCE(owner_telegram_id,telegram_id) FROM numbers WHERE telegram_id=?",
            (account_id,),
        )
        row = await cur.fetchone()
    owner_id = int(row[0]) if row else account_id
    keyboard = admin_keyboard([
        [("🗑 Удалить подарки", f"wgadm:dbask:gifts:{account_id}"),
         ("Обнулить Stars", f"wgadm:dbask:stars:{account_id}")],
        [("🗑 Удалить канал", f"wgadm:dbask:channels:{account_id}"),
         ("Обнулить Gram", f"wgadm:dbask:grams:{account_id}")],
        [("Удалить аккаунт полностью", f"wgadm:dbask:account:{account_id}")],
        [("⬅️ К аккаунтам пользователя", f"wgadm:dbowner:{owner_id}")],
    ])
    return card[0] + "\n\nУправление данными аккаунта:", keyboard


async def admin_refresh_gift_catalog_count() -> int:
    # Refresh once before prompting, so the number shown reflects the source catalogue.
    if mtproto_gift_catalog is not None:
        await mtproto_gift_catalog.sync(DATABASE_PATH)
    elif bot is not None:
        await sync_telegram_gifts(DATABASE_PATH, bot)
    async with aiosqlite.connect(DATABASE_PATH) as db:
        cur = await db.execute("SELECT source FROM telegram_gift_sync_state WHERE id=1")
        state = await cur.fetchone()
        table = "telegram_mtproto_gift_catalog" if state and state[0] == "telegram_mtproto" else "telegram_gift_catalog"
        cur = await db.execute(
            f"SELECT COUNT(*) FROM {table} WHERE is_available=1"
            + (" AND COALESCE(is_waysgram,0)=0" if table == "telegram_mtproto_gift_catalog" else "")
        )
        return int((await cur.fetchone())[0])


class GiftCountOutOfRange(ValueError):
    """The source catalogue no longer contains the requested number of entries."""


class GiftPriceRequired(ValueError):
    """Some selected gifts have no positive source or existing WaysGram price."""


async def admin_add_first_telegram_gifts(limit: int, fallback_price: int | None = None) -> tuple[int, int]:
    """Publish the first `limit` source entries as internal WaysGram offers.

    Telegram-sold-out items receive independent unlimited WaysGram stock, not
    Telegram inventory. A missing price requires an explicit administrator input.
    The entire batch is validated and committed atomically.
    """
    if fallback_price is not None and (isinstance(fallback_price, bool) or not 1 <= fallback_price <= 1_000_000_000):
        raise ValueError("Некорректная цена")
    async with aiosqlite.connect(DATABASE_PATH) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT source FROM telegram_gift_sync_state WHERE id=1")
        state = await cur.fetchone()
        source = str(state["source"]) if state else "telegram_bot_api"
        table = "telegram_mtproto_gift_catalog" if source == "telegram_mtproto" else "telegram_gift_catalog"
        cur = await db.execute(
            f"SELECT COUNT(*) FROM {table} WHERE is_available=1"
            + (" AND COALESCE(is_waysgram,0)=0" if source == "telegram_mtproto" else "")
        )
        total = int((await cur.fetchone())[0])
        if not 1 <= limit <= total:
            raise GiftCountOutOfRange(total)
        if source == "telegram_mtproto":
            cur = await db.execute(
                """SELECT gift_id,stars,limited,sold_out,
                          availability_remains AS remaining_stock
                   FROM telegram_mtproto_gift_catalog
                   WHERE is_available=1 AND COALESCE(is_waysgram,0)=0
                   ORDER BY position,gift_id LIMIT ?""", (limit,)
            )
        else:
            cur = await db.execute(
                """SELECT gift_id,star_count AS stars,
                          CASE WHEN total_count IS NULL THEN 0 ELSE 1 END AS limited,
                          CASE WHEN total_count IS NOT NULL AND COALESCE(remaining_count,0)<=0 THEN 1 ELSE 0 END AS sold_out,
                          remaining_count AS remaining_stock
                   FROM telegram_gift_catalog
                   WHERE is_available=1 ORDER BY position,gift_id LIMIT ?""", (limit,)
            )
        rows = await cur.fetchall()
        if not rows:
            return 0, 0
        # Resolve every price before changing anything, including retries after
        # a catalogue refresh while the admin was entering a fallback price.
        prepared = []
        missing_price = 0
        for row in rows:
            gift_id = str(row["gift_id"])
            cur = await db.execute("SELECT sold,price_stars FROM telegram_gift_prices WHERE gift_id=?", (gift_id,))
            old = await cur.fetchone()
            sold = max(0, int(old["sold"])) if old else 0
            source_price = max(0, int(row["stars"] or 0))
            price = source_price or (max(0, int(old["price_stars"])) if old else 0) or (fallback_price or 0)
            if not price:
                missing_price += 1
            prepared.append((row, gift_id, price, sold))
        if missing_price:
            raise GiftPriceRequired(missing_price)

        now = int(time.time())
        unlimited_count = 0
        for row, gift_id, price, sold in prepared:
            remaining = max(0, int(row["remaining_stock"] or 0))
            if not bool(row["limited"]) or bool(row["sold_out"]) or remaining == 0:
                # WaysGram items are internal; do not mistake Telegram's exhausted
                # inventory for the administrator's independent WaysGram stock.
                supply = max(UNLIMITED_GIFT_SUPPLY, sold + 1)
                unlimited_count += 1
            else:
                supply = remaining + sold
            await db.execute(
                """INSERT INTO telegram_gift_prices(gift_id,price_stars,supply,sold,updated_at)
                   VALUES(?,?,?,?,?)
                   ON CONFLICT(gift_id) DO UPDATE SET
                       price_stars=excluded.price_stars,
                       supply=excluded.supply,
                       updated_at=excluded.updated_at""",
                (gift_id, price, supply, sold, now),
            )
        await db.commit()
    return len(rows), unlimited_count


async def admin_gift_card(gift_id: int) -> tuple[str, InlineKeyboardMarkup] | None:
    async with aiosqlite.connect(DATABASE_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            """SELECT g.id,g.name,g.price_grams,g.supply,g.created_at,
                      (SELECT COUNT(*) FROM user_gifts ug WHERE ug.gift_id=g.id) AS issued
               FROM gift_catalog g WHERE g.id=?""",
            (gift_id,),
        )
        row = await cur.fetchone()
    if not row:
        return None
    status = "доступен" if row["supply"] > 0 else "скрыт / нет остатка"
    body = (
        f"Подарок #{row['id']}\n\nНазвание: {row['name']}\n"
        f"Цена: {row['price_grams']} Gram\nОстаток: {row['supply']}\n"
        f"Выдано экземпляров: {row['issued']}\nСтатус: {status}"
    )
    return body, admin_keyboard([
        [("Изменить цену", f"wgadm:giftprice:{gift_id}"), ("Изменить остаток", f"wgadm:giftsupply:{gift_id}")],
        [("Скрыть из каталога", f"wgadm:gifthide:{gift_id}")],
        [("⬅️ К каталогу", "wgadm:gifts")],
    ])


async def admin_channel_card(channel_id: int) -> tuple[str, InlineKeyboardMarkup] | None:
    async with aiosqlite.connect(DATABASE_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            """SELECT ch.id,ch.username,ch.title,ch.owner_telegram_id,
                      a.username AS owner_username,a.display_name AS owner_name,
                      (SELECT COUNT(*) FROM channel_messages cm WHERE cm.channel_id=ch.id) AS posts,
                      (SELECT COUNT(*) FROM channel_admins ca WHERE ca.channel_id=ch.id) AS admins
               FROM channels ch
               LEFT JOIN accounts a ON a.telegram_id=ch.owner_telegram_id
               WHERE ch.id=?""",
            (channel_id,),
        )
        row = await cur.fetchone()
    if not row:
        return None
    body = (
        f"Канал #{row['id']}\n\nНазвание: {row['title']}\n"
        f"Username: @{row['username']}\nВладелец: TG {row['owner_telegram_id']} "
        f"(@{row['owner_username'] or '—'})\nПубликаций: {row['posts']}\n"
        f"Администраторов: {row['admins']}"
    )
    return body, admin_keyboard([
        [("👥 Администраторы", f"wgadm:channeladmins:{channel_id}")],
        [("Удалить канал", f"wgadm:channeldeleteask:{channel_id}")],
        [("⬅️ К списку каналов", "wgadm:channels")],
    ])



SYNTHETIC_ACCOUNT_BASE = 9_000_000_000_000  # ids of accounts created by the administrator; far above real Telegram ids
TG_GIFTS_PAGE_SIZE = 10
UNLIMITED_GIFT_SUPPLY = 2_000_000_000
USERNAME_RE = re.compile(r"[a-z][a-z0-9_]{1,31}")


def normalize_admin_number(value: str) -> str | None:
    """Normalize a WaysGram number, retaining legacy US input shortcuts.

    WaysGram numbers are not real telephone lines, so a prefix typed as «+111 111111»
    is part of the number: the space only separates it from the remaining digits.
    """
    raw = value.strip()
    if not re.fullmatch(r"[+0-9().\s-]+", raw):
        return None
    digits = re.sub(r"\D", "", raw)
    if not digits:
        return None
    if raw.startswith("+"):
        normalized = "+" + digits
        return normalized if is_virtual_number(normalized) else None
    if is_secret_number("+" + digits):
        return "+" + digits
    # Без плюса номер тоже принимаем, если он вообще может быть WaysGram-номером:
    # раньше всё, что не 10–11 цифр, отклонялось как «некорректный номер».
    normalized = "+" + digits
    if not is_virtual_number(normalized):
        return None
    # Секретное пространство «+0…» не превращаем в американский номер.
    if len(digits) == 10 and not digits.startswith("0"):
        return "+1" + digits
    return normalized


async def telegram_gift_rows() -> list[dict[str, Any]]:
    """Return active and historically cached Telegram gift IDs from both catalog sources."""
    async with aiosqlite.connect(DATABASE_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT source FROM telegram_gift_sync_state WHERE id=1")
        state = await cur.fetchone()
        active_source = str(state["source"]) if state else ""

    if not active_source:
        try:
            from messenger_api import sync_telegram_gifts

            await sync_telegram_gifts(DATABASE_PATH, bot)
        except Exception as exc:
            log.warning("Telegram gift catalog sync failed (%s)", type(exc).__name__)
        async with aiosqlite.connect(DATABASE_PATH) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute("SELECT source FROM telegram_gift_sync_state WHERE id=1")
            state = await cur.fetchone()
            active_source = str(state["source"]) if state else ""

    ordered_sources = (
        [active_source, "telegram_mtproto" if active_source == "telegram_bot_api" else "telegram_bot_api"]
        if active_source else ["telegram_mtproto", "telegram_bot_api"]
    )
    catalogs = {
        "telegram_mtproto": "telegram_mtproto_gift_catalog",
        "telegram_bot_api": "telegram_gift_catalog",
    }
    by_id: dict[str, dict[str, Any]] = {}
    name_quality: dict[str, int] = {}
    async with aiosqlite.connect(DATABASE_PATH) as db:
        db.row_factory = aiosqlite.Row
        for catalog_source in ordered_sources:
            table = catalogs.get(catalog_source)
            if table is None:
                continue
            # Own gifts have their own screen; this list stays Telegram's catalogue.
            own_filter = "\n                    WHERE COALESCE(g.is_waysgram,0)=0" \
                if catalog_source == "telegram_mtproto" else ""
            cur = await db.execute(
                f"""SELECT g.gift_id AS id,g.title AS title,
                           g.sticker_emoji AS sticker_emoji,g.sticker_set_name AS sticker_set_name,
                           COALESCE(p.price_stars,0) AS price_stars,
                           COALESCE(p.supply,0) AS supply,
                           COALESCE(p.sold,0) AS sold,
                           g.is_available AS telegram_available
                    FROM {table} g
                    LEFT JOIN telegram_gift_prices p ON p.gift_id=g.gift_id{own_filter}"""
            )
            for row in await cur.fetchall():
                gift_id = str(row["id"])
                item = dict(row)
                display, quality = gift_names.resolve_gift_name(
                    item.get("title"), item.get("sticker_set_name"), gift_id,
                    emoji=item.get("sticker_emoji"), disambiguate=True,
                )
                if gift_id in by_id:
                    if quality > name_quality[gift_id]:
                        by_id[gift_id]["title"] = display
                        name_quality[gift_id] = quality
                    continue
                item["title"] = display
                name_quality[gift_id] = quality
                item["catalog_source"] = catalog_source
                item["telegram_available"] = bool(item.get("telegram_available"))
                by_id[gift_id] = item

        cur = await db.execute(
            """SELECT p.gift_id AS id,'' AS title,
                      p.price_stars,p.supply,p.sold,0 AS telegram_available
               FROM telegram_gift_prices p
               WHERE NOT EXISTS (SELECT 1 FROM telegram_gift_catalog c WHERE c.gift_id=p.gift_id)
                 AND NOT EXISTS (SELECT 1 FROM telegram_mtproto_gift_catalog m WHERE m.gift_id=p.gift_id)"""
        )
        for row in await cur.fetchall():
            gift_id = str(row["id"])
            if gift_id in by_id:
                continue
            item = dict(row)
            item["title"] = telegram_gift_display_name("", "", gift_id)
            item["catalog_source"] = "waysgram_manual"
            item["telegram_available"] = False
            by_id[gift_id] = item

    rows = list(by_id.values())
    rows.sort(
        key=lambda row: (
            not (
                int(row["price_stars"]) > 0
                and int(row["supply"]) - int(row["sold"]) > 0
            ),
            str(row["title"]).casefold(),
            str(row["id"]),
        )
    )
    return rows

#: Titles the catalog sync writes when Telegram publishes none. They are not names of a gift:
#: the administrator saw dozens of identical "Подарок Telegram" rows on the gifts page.
GENERIC_GIFT_TITLES = {
    "gift",
    "star gift",
    "telegram",
    "telegram gift",
    "подарок",
    "подарок telegram",
    "подарок телеграм",
    "подарок телеграмм",
    "подарок в telegram",
    "подарок в телеграм",
}
GENERIC_GIFT_PREFIXES = ("telegram gift", "подарок telegram", "подарок телеграм")


def telegram_gift_display_name(
    title: Any, sticker_set_name: Any, gift_id: str = "", sticker_emoji: Any = ""
) -> str:
    return gift_names.resolve_gift_name(
        title, sticker_set_name, gift_id, emoji=sticker_emoji, disambiguate=True
    )[0]


def telegram_gift_label(row: dict[str, Any]) -> str:
    remaining = max(int(row["supply"]) - int(row["sold"]), 0)
    on_sale = int(row["price_stars"]) > 0 and remaining > 0
    return f"{'✅' if on_sale else '⛔'} {row['title']} · {row['price_stars']}★ · осталось {remaining}"


async def admin_telegram_gifts_page(page: int) -> tuple[str, InlineKeyboardMarkup]:
    rows = await telegram_gift_rows()
    total = len(rows)
    last_page = max((total - 1) // TG_GIFTS_PAGE_SIZE, 0)
    page = min(max(page, 0), last_page)
    chunk = rows[page * TG_GIFTS_PAGE_SIZE:(page + 1) * TG_GIFTS_PAGE_SIZE]
    body = (
        f"Подарки Telegram · страница {page + 1} из {last_page + 1} · всего {total}\n"
        "Пока админ не задал цену и остаток, подарок не показывается в магазине приложения (⛔)."
    )
    if not rows:
        body += "\n\nКаталог пока не загружен. Проверьте BOT_TOKEN и повторите."
    keyboard = [[(telegram_gift_label(row), f"wgadm:tggift:{row['id']}")] for row in chunk]
    keyboard.append([("➕ Добавить по Telegram Gift ID", "wgadm:tgadd")])
    # Собственные подарки (Mellstroy) живут в том же списке: у них та же карточка
    # цены и остатка, поэтому отдельная кнопка в меню больше не нужна.
    own_rows = [row for gift_id in waysgram_gifts.GIFTS
                if (row := await admin_waysgram_gift_row(gift_id))]
    if own_rows:
        body += "\n\nНаши подарки WaysGram: " + ", ".join(
            f"{row['title']} · {row['price_stars']} Stars · "
            f"{'в каталоге' if int(row['listed']) else 'вне каталога'}"
            for row in own_rows)
        keyboard.extend([[(
            f"🎁 {row['title']} · {row['price_stars']} Stars · "
            f"{'в каталоге' if int(row['listed']) else 'вне каталога'}",
            f"wgadm:tggift:{row['id']}",
        )] for row in own_rows])
    navigation = []
    if page > 0:
        navigation.append(("⬅️ Назад", f"wgadm:tggifts:{page - 1}"))
    if page < last_page:
        navigation.append(("Вперёд ➡️", f"wgadm:tggifts:{page + 1}"))
    if navigation:
        keyboard.append(navigation)
    keyboard.append([("⬅️ В меню", "wgadm:home")])
    return body, admin_keyboard(keyboard)


async def admin_waysgram_gift_row(gift_id: str) -> dict[str, Any] | None:
    """The catalogue row of an own gift, with the administrator's price and stock."""
    async with aiosqlite.connect(DATABASE_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            """SELECT c.gift_id AS id,c.title AS title,c.is_available AS listed,
                      COALESCE(p.price_stars,0) AS price_stars,
                      COALESCE(p.supply,0) AS supply,
                      COALESCE(p.sold,0) AS sold
               FROM telegram_mtproto_gift_catalog c
               LEFT JOIN telegram_gift_prices p ON p.gift_id=c.gift_id
               WHERE c.gift_id=?""",
            (gift_id,),
        )
        row = await cur.fetchone()
    return dict(row) if row else None


async def admin_waysgram_gifts_page() -> tuple[str, InlineKeyboardMarkup]:
    """Own gifts of this server: their models are bundled, nothing comes from Telegram."""
    rows = []
    for gift_id in waysgram_gifts.GIFTS:
        row = await admin_waysgram_gift_row(gift_id)
        if row:
            rows.append(row)
    lines = [
        "Подарки WaysGram (собственные)",
        "",
        "Модели улучшения встроены в сервер. Цена, остаток и видимость в каталоге "
        "меняются здесь; каталог Telegram эти записи не затрагивает.",
        "",
    ]
    for row in rows:
        remaining = max(int(row["supply"]) - int(row["sold"]), 0)
        lines.append(
            f"{row['title']}: {row['price_stars']} Stars, остаток {remaining}, "
            f"{'в каталоге' if int(row['listed']) else 'вне каталога'}"
        )
    body = "\n".join(lines)
    keyboard = [[(
        f"{row['title']} · {row['price_stars']} Stars · "
        f"{'в каталоге' if int(row['listed']) else 'вне каталога'}",
        f"wgadm:tggift:{row['id']}",
    )] for row in rows]
    keyboard.append([("⬅️ В меню", "wgadm:home")])
    return body, admin_keyboard(keyboard)


async def admin_telegram_gift_card(gift_id: str) -> tuple[str, InlineKeyboardMarkup] | None:
    own = waysgram_gifts.is_waysgram_gift(gift_id)
    if own:
        row = await admin_waysgram_gift_row(gift_id)
        if not row:
            return None
        remaining = max(int(row["supply"]) - int(row["sold"]), 0)
        listed = bool(row["listed"])
        telegram_status = ("собственный подарок WaysGram; модели встроены в сервер, "
                           "каталог Telegram его не знает")
    else:
        row = next((r for r in await telegram_gift_rows() if str(r["id"]) == gift_id), None)
        if not row:
            return None
        remaining = max(int(row["supply"]) - int(row["sold"]), 0)
        listed = False
        if row.get("catalog_source") == "waysgram_manual":
            telegram_status = "метаданные Telegram не найдены; запись создана в WaysGram только по ID"
        else:
            telegram_status = "доступен в текущем каталоге Telegram" if row.get("telegram_available") else "сохранён в истории (в Telegram больше не продаётся)"
    body = (
        f"Подарок {row['title']}\n\nID: {row['id']}\nИсточник данных: "
        f"{'waysgram' if own else row.get('catalog_source', 'telegram')}\n"
        f"Статус Telegram: {telegram_status}\nЦена WaysGram: {row['price_stars']} Stars\n"
        f"Всего в продаже WaysGram: {row['supply']}\nПродано: {row['sold']}\nОсталось: {remaining}\n"
        f"Статус WaysGram: {'в магазине' if int(row['price_stars']) > 0 and remaining > 0 else 'скрыт'}"
    )
    buttons = [
        [("Цена (Stars)", f"wgadm:tgprice:{gift_id}"), ("Остаток (шт.)", f"wgadm:tgsupply:{gift_id}")],
    ]
    if own:
        body += (
            f"\nВ каталоге: {'да' if listed else 'нет'}"
            "\nУлучшение: 25 Stars; 14 собственных моделей, узоры и фоны — как в Telegram."
        )
        buttons.append([(
            "Убрать из каталога" if listed else "Вернуть в каталог",
            f"wgadm:tglist:{gift_id}",
        )])
    buttons.append([("Скрыть (цена 0, остаток 0)", f"wgadm:tghide:{gift_id}")])
    buttons.append([("⬅️ К списку", "wgadm:wggifts" if own else "wgadm:tggifts")])
    return body, admin_keyboard(buttons)


async def set_waysgram_gift_listed(gift_id: str, listed: bool, *, actor_id: int | None = None) -> None:
    """Shows or hides a WaysGram-exclusive gift in the app storefront."""
    actor_id = ADMIN_ID if actor_id is None else actor_id
    async with aiosqlite.connect(DATABASE_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        await waysgram_gifts.set_listed(db, gift_id, listed)
        await db.execute(
            "INSERT INTO admin_logs(admin_id,action,target,details,created_at) VALUES(?,?,?,?,?)",
            (actor_id, "waysgram_gift_catalog", gift_id[:120],
             "listed=1" if listed else "listed=0", int(time.time())),
        )
        await db.commit()


async def set_telegram_gift_values(gift_id: str, price: int | None = None, supply: int | None = None, *, actor_id: int | None = None) -> None:
    actor_id = ADMIN_ID if actor_id is None else actor_id
    now = int(time.time())
    async with aiosqlite.connect(DATABASE_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT price_stars,supply,sold FROM telegram_gift_prices WHERE gift_id=?", (gift_id,))
        row = await cur.fetchone()
        new_price = price if price is not None else (int(row[0]) if row else 0)
        new_supply = supply if supply is not None else (int(row[1]) if row else 0)
        sold = int(row[2]) if row else 0
        await db.execute(
            """INSERT INTO telegram_gift_prices(gift_id,price_stars,supply,sold,updated_at) VALUES(?,?,?,?,?)
               ON CONFLICT(gift_id) DO UPDATE SET price_stars=excluded.price_stars,supply=excluded.supply,
                   updated_at=excluded.updated_at""",
            (gift_id, new_price, new_supply, sold, now),
        )
        await db.execute(
            "INSERT INTO admin_logs(admin_id,action,target,details,created_at) VALUES(?,?,?,?,?)",
            (actor_id, "telegram_gift_price", gift_id[:120], f"price={new_price}; supply={new_supply}", now),
        )
        await db.commit()


async def admin_create_account(number: str, stars: int, grams: int, *, actor_id: int | None = None) -> int:
    """An account that no Telegram user owns. Login codes for its number are delivered to the administrator."""
    if not is_virtual_number(number):
        raise ValueError("Invalid WaysGram number")
    actor_id = ADMIN_ID if actor_id is None else actor_id
    now = int(time.time())
    async with aiosqlite.connect(DATABASE_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT COALESCE(MAX(telegram_id),?) FROM users WHERE telegram_id>=?",
                               (SYNTHETIC_ACCOUNT_BASE, SYNTHETIC_ACCOUNT_BASE))
        account_id = int((await cur.fetchone())[0]) + 1
        await db.execute(
            """INSERT OR IGNORE INTO users(telegram_id,chat_id,language,verified,created_at)
               VALUES(?,?, 'ru',1,?)""",
            (actor_id, actor_id, now),
        )
        await db.execute(
            "INSERT INTO users(telegram_id,chat_id,language,verified,created_at) VALUES(?,?,?,?,?)",
            (account_id, actor_id, "ru", 1, now),
        )
        inserted_number = await db.execute(
            "INSERT INTO numbers(telegram_id,owner_telegram_id,number,provider_ref,created_at) VALUES(?,?,?,?,?)",
            (account_id, actor_id, number, "admin", now),
        )
        if inserted_number.rowcount != 1:
            raise aiosqlite.IntegrityError("Virtual number is retired")
        await db.execute(
            """INSERT INTO accounts(telegram_id,virtual_number,username,display_name,stars,grams,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?)""",
            # Номер телефона именем не считаем: иначе шторка показывает «+00000000».
            (account_id, number, "", name_or_empty(number), stars, grams, now, now),
        )
        for asset, amount in (("stars", stars), ("grams", grams)):
            if amount:
                await db.execute(
                    """INSERT INTO economy_transactions(telegram_id,asset,amount,balance_after,reason,admin_id,created_at)
                       VALUES(?,?,?,?,?,?,?)""",
                    (account_id, asset, amount, amount, "admin_create_account", actor_id, now),
                )
        await db.execute(
            "INSERT INTO admin_logs(admin_id,action,target,details,created_at) VALUES(?,?,?,?,?)",
            (actor_id, "create_account", str(account_id), f"{number}; stars={stars}; grams={grams}", now),
        )
        await db.commit()
    return account_id


async def find_account_id(value: str) -> int | None:
    """Telegram ID or virtual number of an account."""
    value = value.strip()
    number = normalize_admin_number(value) if re.fullmatch(r"[+\d\s()-]+", value) else None
    async with aiosqlite.connect(DATABASE_PATH) as db:
        if value.isdigit() and len(value) <= 15:
            cur = await db.execute("SELECT telegram_id FROM accounts WHERE telegram_id=?", (int(value),))
            row = await cur.fetchone()
            if row:
                return int(row[0])
        if number:
            cur = await db.execute("SELECT telegram_id FROM accounts WHERE virtual_number=?", (number,))
            row = await cur.fetchone()
            if row:
                return int(row[0])
    return None


async def admin_create_username_channel(username: str, owner_id: int, *, actor_id: int | None = None) -> int:
    """A channel that holds the username, owned by the given account."""
    actor_id = ADMIN_ID if actor_id is None else actor_id
    now = int(time.time())
    async with aiosqlite.connect(DATABASE_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT 1 FROM accounts WHERE lower(username)=?", (username,))
        if await cur.fetchone():
            await db.rollback()
            raise ValueError("taken")
        try:
            cur = await db.execute(
                "INSERT INTO channels(username,title,owner_telegram_id,created_at) VALUES(?,?,?,?)",
                (username, username, owner_id, now),
            )
        except aiosqlite.IntegrityError as exc:
            await db.rollback()
            raise ValueError("taken") from exc
        channel_id = int(cur.lastrowid)
        await db.execute(
            "INSERT INTO admin_logs(admin_id,action,target,details,created_at) VALUES(?,?,?,?,?)",
            (actor_id, "create_username", username, f"owner={owner_id}; channel={channel_id}", now),
        )
        await db.commit()
    return channel_id


@router.message(Command("exportreactions"))
async def export_reactions_handler(message: Message) -> None:
    """Одноразовая выгрузка официальных документов реакций Telegram в ZIP.

    Анимированные эмодзи реакций (`application/x-tgsticker`) приходят только с серверов
    Telegram, поэтому их нельзя достать из публичных репозиториев. Сессия, которая уже
    подключена для моделей подарков, выгружает набор в архив: его кладут в APK.
    """
    if (not message.from_user or not is_private_admin_chat(message)
            or not await is_authbot_admin(message.from_user.id)):
        await message.answer("Доступ запрещён.")
        return
    client = mtproto_gift_user_client or mtproto_client
    if client is None:
        await message.answer(
            "Нет подключённой MTProto-сессии: задайте TELEGRAM_API_ID, TELEGRAM_API_HASH "
            "и WAYSGRAM_GIFT_USER_SESSION."
        )
        return
    status = await message.answer("Собираю документы реакций из Telegram…")
    try:
        manifest, files = await export_reaction_emoji(client)
    except Exception as exc:  # noqa: BLE001 - оператору нужен текст ошибки, а не трейс
        log.warning("reaction emoji export failed", exc_info=True)
        await status.edit_text(f"Не получилось выгрузить реакции: {type(exc).__name__}: {exc}")
        return
    import io
    import zipfile

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=1))
        for name, payload in files.items():
            archive.writestr(name, payload)
    archive_bytes = buffer.getvalue()
    parts = split_archive(archive_bytes)
    await status.edit_text(
        f"Готово: {manifest.get('count', 0)} реакций, {manifest.get('files', 0)} файлов, "
        f"{len(archive_bytes) / 1048576:.1f} МБ"
        + (f", частей: {len(parts)}" if len(parts) > 1 else "")
        + "."
    )
    for index, part in enumerate(parts, start=1):
        name = "waysgram_reaction_emoji.zip" if len(parts) == 1 else archive_part_name(index)
        caption = "Официальные документы реакций Telegram для APK WaysGram."
        if len(parts) > 1:
            caption = f"Часть {index} из {len(parts)}. Официальные документы реакций Telegram."
        await message.answer_document(BufferedInputFile(part, filename=name), caption=caption)


GIVENFT_USAGE = (
    "Формат: /givenft @кому Подарок Модель Фон Узор [количество]\n"
    "Порядок модели, фона и узора любой — слова ищутся по названиям атрибутов коллекции, "
    "названия с пробелами берите в кавычки. Пропущенный слой докатывается случайно.\n"
    "Пример: /givenft @user \"Plush Pepe\" \"Amethyst Ascension\""
)


def _token_key(word: str) -> str:
    """Слово в сравнимом виде: без регистра, «ё» и знаков препинания."""
    folded = str(word or "").replace("ё", "е").replace("Ё", "Е").casefold()
    return "".join(char for char in folded if char.isalnum()) or folded.strip()


def _token_window(words: list[str], phrase: str) -> tuple[int, int] | None:
    """Где в списке слов стоит название: (позиция, сколько слов). Сравнение по словам."""
    target = [key for key in (_token_key(word) for word in str(phrase or "").split()) if key]
    if not target:
        return None
    keys = [_token_key(word) for word in words]
    for start in range(len(keys) - len(target) + 1):
        if keys[start:start + len(target)] == target:
            return start, len(target)
    return None


def _prefix_length(words: list[str], phrase: str) -> int:
    """Сколько первых слов названия совпало с первыми словами запроса."""
    keys = [_token_key(word) for word in words]
    target = [key for key in (_token_key(word) for word in str(phrase or "").split()) if key]
    matched = 0
    for left, right in zip(keys, target):
        if left != right:
            break
        matched += 1
    return matched


def _glued_prefix_length(words: list[str], phrase: str) -> int:
    """Как у _prefix_length, но без пробелов: «Cozy» находит коллекцию «cozygifts».

    Названия приходят из имён стикерсетов, где слова склеены, поэтому сравнение
    по словам такой каталожный вариант не ловит.
    """
    target = "".join(key for key in (_token_key(word) for word in str(phrase or "").split()) if key)
    if not target:
        return 0
    glued = ""
    for index, word in enumerate(words, start=1):
        glued += _token_key(word)
        if target == glued:
            return index
        if not target.startswith(glued):
            return 0
    # Запрос короче названия: «Cozy» против «cozygifts» — этого достаточно.
    return len(words) if glued and target.startswith(glued) else 0


def _unknown_gift_message(rest: str, catalog: list[dict[str, Any]]) -> str:
    """Подсказка вместо сухого «не нашёл»: что из каталога похоже на введённое."""
    import difflib

    names = [str(item.get("name") or "").strip() for item in catalog]
    names = [name for name in names if name]
    first = (rest.split() or [""])[0]
    hints = [name for name in names
             if first and (_prefix_length([first], name) or _glued_prefix_length([first], name))]
    if not hints:
        hints = difflib.get_close_matches(first, names, n=5, cutoff=0.6)
    lines = [f"Не нашёл коллекцию «{first}» в каталоге." if first
             else "Не нашёл коллекцию в каталоге."]
    if hints:
        lines.append("Похожие названия: " + ", ".join(f"«{name}»" for name in hints[:5]) + ".")
    lines.append("Точный список — кнопка «🎁 Выдать подарок» в карточке аккаунта.")
    return "\n".join(lines)


async def admin_parse_givenft(request: str) -> dict[str, Any]:
    """Разбирает текст команды /givenft в пользователя, подарок и выбранные атрибуты.

    Слоты ищутся по названиям атрибутов коллекции, а не по позициям: администратору не
    нужно помнить порядок «модель — фон — узор», а названия с пробелами берутся в кавычки.
    Слова сравниваются целиком, поэтому «Black» не срабатывает внутри «Blackjack».
    """
    import shlex

    try:
        tokens = shlex.split(request)
    except ValueError as error:
        raise ValueError(f"Не получилось разобрать команду: {error}.") from error
    if not tokens:
        raise ValueError("Пустая команда.")
    quantity = 1
    if tokens and tokens[-1].isdigit():
        quantity = int(tokens[-1])
        tokens = tokens[:-1]
        if not 1 <= quantity <= NFT_GRANT_MAX_QUANTITY:
            raise ValueError(f"Количество должно быть от 1 до {NFT_GRANT_MAX_QUANTITY}.")
    target = next((token for token in tokens if token.startswith("@") or token.isdigit()), "")
    if not target:
        raise ValueError("Не указан получатель: нужен @username или числовой id.")
    tokens = [token for token in tokens if token != target]
    rest = " ".join(tokens).strip()
    async with aiosqlite.connect(DATABASE_PATH) as db:
        db.row_factory = aiosqlite.Row
        if target.startswith("@"):
            cur = await db.execute(
                "SELECT telegram_id FROM accounts WHERE LOWER(username)=?", (target[1:].lower(),))
        else:
            cur = await db.execute("SELECT telegram_id FROM accounts WHERE telegram_id=?",
                                   (int(target),))
        account = await cur.fetchone()
        if not account:
            raise ValueError(f"Аккаунт {target} не найден.")
        user_id = int(account["telegram_id"])
        catalog = await admin_grant_catalog()
        words = rest.split()
        # 3 — название целиком, 1 — коллекция узнана по началу названия
        # («Cozy» вместо «Cozy Gifts»). Ничья решается в пользу более короткого названия.
        ranked: list[tuple[int, int, dict[str, Any]]] = []
        for candidate in catalog:
            name = str(candidate.get("name") or "").strip()
            if not name:
                continue
            window = _token_window(words, name)
            if window:
                ranked.append((3, window[1], candidate))
                continue
            matched = _prefix_length(words, name)
            if not matched:
                for length in range(len(words), 0, -1):
                    matched = _glued_prefix_length(words[:length], name)
                    if matched:
                        break
            if matched:
                ranked.append((1, matched, candidate))
        ranked.sort(key=lambda item: (-item[0], -item[1], len(str(item[2]["name"]))))
        if not ranked:
            raise ValueError(_unknown_gift_message(rest, catalog))
        gift = None
        consumed = 0
        options: dict[str, Any] = {}
        for score, matched_words, candidate in ranked[:8]:
            candidate_options = await admin_nft_options(db, candidate, include_craft_models=True)
            if not candidate_options:
                continue
            gift = candidate
            consumed = matched_words
            options = candidate_options
            break
        if gift is None:
            name = str(ranked[0][2]["name"])
            raise ValueError(f"У подарка «{name}» нет доступных атрибутов для NFT-выдачи.")
        window = _token_window(words, str(gift["name"]))
        start, length = window if window else (0, consumed)
        words = words[:start] + words[start + length:]
    selected: dict[str, Any] = {}
    for slot in ("model", "backdrop", "pattern"):
        candidates = sorted(options.get(slot) or [],
                            key=lambda item: len(str(item["name"])), reverse=True)
        for trait in candidates:
            window = _token_window(words, str(trait["name"]))
            if window is None:
                continue
            selected[slot] = trait
            start, length = window
            words = words[:start] + words[start + length:]
            break
    if not selected:
        raise ValueError("Не нашёл ни модель, ни фон, ни узор: назовите хотя бы один атрибут.")
    rolled = [slot for slot in ("model", "backdrop", "pattern") if slot not in selected]
    return {"user_id": user_id, "gift": gift, "selected": selected,
            "quantity": quantity, "rolled": rolled, "unused": words,
            "short_name": not _token_window(" ".join(tokens).split(), str(gift["name"]))}


@router.message(Command("givenft"))
async def givenft_handler(message: Message) -> None:
    """Выдача NFT-подарка одной командой, без кнопок."""
    if (not message.from_user or not is_private_admin_chat(message)
            or not await is_authbot_admin(message.from_user.id)):
        await message.answer("Доступ запрещён.")
        return
    parts = (message.text or "").split(maxsplit=1)
    request = parts[1] if len(parts) > 1 else ""
    if not request.strip():
        await message.answer(GIVENFT_USAGE)
        return
    try:
        parsed = await admin_parse_givenft(request)
    except ValueError as error:
        await message.answer(f"{error}\n\n{GIVENFT_USAGE}")
        return
    try:
        await admin_grant_gifts(message.from_user.id,
                                {"user_id": parsed["user_id"], "gift": parsed["gift"],
                                 "selected": parsed["selected"], "include_craft_models": True},
                                parsed["quantity"])
    except ValueError as error:
        await message.answer(str(error))
        return
    lines = [f"Выдано: {parsed['gift']['name']} × {parsed['quantity']} → аккаунт {parsed['user_id']}."]
    if parsed.get("short_name"):
        lines.append(f"Коллекция понята по началу названия: «{parsed['gift']['name']}».")
    for slot, label in (("model", "Модель"), ("backdrop", "Фон"), ("pattern", "Узор")):
        trait = parsed["selected"].get(slot)
        lines.append(f"{label}: {trait['name']}" if trait else f"{label}: случайный")
    if parsed["unused"]:
        lines.append("Не использовано: " + " ".join(parsed["unused"]))
    await message.answer("\n".join(lines))


CRAFT_USAGE = (
    "Проверка: /craft название коллекции или ID\n"
    "Включение: /craft название или ID | шанс в промилле | ожидание в часах"
)


@router.message(Command("craft"))
async def craft_admin_handler(message: Message) -> None:
    if (not message.from_user or not is_private_admin_chat(message)
            or not await is_authbot_admin(message.from_user.id)):
        await message.answer("Доступ запрещён.")
        return
    parts = (message.text or "").split(maxsplit=1)
    args = [value.strip() for value in parts[1].split("|")] if len(parts) == 2 else []
    if len(args) not in (1, 3) or not all(args):
        await message.answer(CRAFT_USAGE)
        return
    selector = args[0]
    matches = [
        row for row in await telegram_gift_rows()
        if row["catalog_source"] != "waysgram_manual"
        and (str(row["id"]) == selector or row["title"].casefold() == selector.casefold())
    ]
    if len(matches) != 1:
        if matches:
            choices = ", ".join(str(row["id"]) for row in matches[:10])
            await message.answer(f"Найдено несколько коллекций. Укажите ID: {choices}.")
        else:
            await message.answer("Коллекция не найдена в каталоге Telegram.")
        return
    gift = matches[0]
    gift_id = str(gift["id"])
    title = gift["title"]
    if len(args) == 1:
        async with aiosqlite.connect(DATABASE_PATH) as db:
            cursor = await db.execute(
                "SELECT chance_permille,min_age_seconds FROM gift_crafting_rules WHERE gift_id=?", (gift_id,)
            )
            rule = await cursor.fetchone()
        if rule is None:
            await message.answer(f"{title} ({gift_id})\nКрафт для коллекции не включён.\n\n{CRAFT_USAGE}")
        else:
            await message.answer(f"{title} ({gift_id})\nКрафт включён. Шанс одного NFT: {rule[0]}‰. "
                                 f"Минимальный возраст: {rule[1]} сек.")
        return
    try:
        if not re.fullmatch(r"[0-9]{1,8}", args[1]) or not re.fullmatch(r"[0-9]{1,8}", args[2]):
            raise ValueError
        chance, min_age = int(args[1]), int(args[2]) * 3600
    except ValueError:
        await message.answer(CRAFT_USAGE)
        return
    try:
        await gift_crafting.configure_collection(DATABASE_PATH, mtproto_gift_catalog, gift_id, chance, min_age)
    except HTTPException as error:
        await message.answer(f"{title}: {error.detail}")
        return
    log.info("Configured craft rule for gift %s by admin %d", gift_id, message.from_user.id)
    await message.answer(f"Крафт включён для {title}. Шанс одного NFT: {chance}‰. "
                         f"Минимальный возраст: {args[2]} ч.")


@router.message(Command("admin"))
async def admin_handler(message: Message) -> None:
    if (not message.from_user or not is_private_admin_chat(message)
            or not await is_authbot_admin(message.from_user.id)):
        await message.answer("Доступ запрещён.")
        return
    await store.upsert_user(message.from_user.id, message.chat.id, message.from_user.username or "")
    await store.set_verified(message.from_user.id, True)
    await message.answer("Панель администратора WaysGram", reply_markup=admin_home_keyboard(message.from_user.id))

@router.callback_query(F.data.startswith("wgadm:"))
async def admin_callback(callback: CallbackQuery) -> None:
    if (not callback.from_user or not callback.data or not is_private_admin_chat(callback.message)
            or not await is_authbot_admin(callback.from_user.id)):
        await callback.answer("Доступ запрещён", show_alert=True)
        return
    actor_id = callback.from_user.id
    parts = callback.data.split(":")
    action = parts[1]
    await callback.answer()
    # Navigating away from the quantity prompt cancels it, including via older menus.
    if ADMIN_INPUT.get(actor_id, (None,))[0] in {"db_gift_count", "db_gift_fallback_price"}:
        ADMIN_INPUT.pop(actor_id, None)
    active_grant = ADMIN_INPUT.get(actor_id, (None, None))
    if active_grant[0] in {"grant_select", "grant_count"} and action not in {"gpage", "gsel", "gletter"}:
        # A stale attribute button must not cancel the NFT quantity prompt.
        if not (action == "nft" and active_grant[0] == "grant_count" and active_grant[1].get("selected") is not None):
            ADMIN_INPUT.pop(actor_id, None)

    if ADMIN_INPUT.get(actor_id, (None,))[0] == "nft_grant" and action != "nft":
        ADMIN_INPUT.pop(actor_id, None)

    if action in {"addadmin", "addadminconfirm", "admins", "adminremoveask", "adminremove", "admincancel"}:
        # Only the configured owner may delegate or revoke access, even if a callback
        # is copied or forged by an already delegated administrator.
        if actor_id != ADMIN_ID:
            await admin_show(callback, "Только главный администратор может управлять администраторами.")
            return
        if action == "addadmin":
            ADMIN_INPUT[actor_id] = ("add_admin", None)
            await admin_show(callback, 
                "Введите Telegram ID или @username нового администратора. "
                "Для поиска по username пользователь должен сначала открыть AuthBot. "
                "Права дают полный доступ к панели.",
                reply_markup=admin_keyboard([[("Отмена", "wgadm:admincancel")]]),
            )
        elif action == "admincancel":
            ADMIN_INPUT.pop(actor_id, None)
            await admin_show(callback, "Действие отменено.", reply_markup=admin_home_keyboard(actor_id))
        elif action == "addadminconfirm" and len(parts) == 3 and parts[2].isascii() and parts[2].isdigit():
            state = ADMIN_INPUT.get(actor_id)
            if (not state or state[0] != "confirm_admin" or str(state[1][0]) != parts[2]
                    or time.time() > state[1][1]):
                await admin_show(callback, "Подтверждение устарело. Начните назначение заново.")
                return
            target_id = state[1][0]
            ADMIN_INPUT.pop(actor_id, None)
            if target_id == ADMIN_ID:
                await admin_show(callback, "Это главный администратор; он уже имеет доступ.")
                return
            async with aiosqlite.connect(DATABASE_PATH) as db:
                await db.execute("BEGIN IMMEDIATE")
                cur = await db.execute(
                    "INSERT OR IGNORE INTO authbot_admins(telegram_id,added_by,added_at) VALUES(?,?,?)",
                    (target_id, actor_id, int(time.time())),
                )
                added = cur.rowcount == 1
                if added:
                    await db.execute(
                        "INSERT INTO admin_logs(admin_id,action,target,details,created_at) VALUES(?,?,?,?,?)",
                        (actor_id, "admin_add", str(target_id), "AuthBot panel access", int(time.time())),
                    )
                await db.commit()
            await admin_show(callback, 
                f"Администратор {target_id} добавлен. Для входа отправьте боту /admin."
                if added else f"Администратор {target_id} уже добавлен.",
                reply_markup=admin_home_keyboard(actor_id),
            )
        elif action == "admins":
            page = int(parts[2]) if len(parts) == 3 and parts[2].isascii() and parts[2].isdigit() and len(parts[2]) < 7 else 0
            async with aiosqlite.connect(DATABASE_PATH) as db:
                cur = await db.execute(
                    """SELECT a.telegram_id, COALESCE(u.username,'') FROM authbot_admins a
                       LEFT JOIN users u ON u.telegram_id=a.telegram_id
                       ORDER BY a.added_at,a.telegram_id LIMIT 21 OFFSET ?""", (page * 20,),
                )
                rows = await cur.fetchall()
            keyboard = [[(f"❌ {int(row[0])}" + (f" · @{row[1]}" if row[1] else ""),
                          f"wgadm:adminremoveask:{int(row[0])}")] for row in rows[:20]]
            navigation = []
            if page: navigation.append(("⬅️", f"wgadm:admins:{page - 1}"))
            if len(rows) > 20: navigation.append(("➡️", f"wgadm:admins:{page + 1}"))
            if navigation: keyboard.append(navigation)
            keyboard.append([("⬅️ В меню", "wgadm:home")])
            await admin_show(callback, 
                f"Главный администратор: {ADMIN_ID}\nДополнительные администраторы: выберите для удаления.",
                reply_markup=admin_keyboard(keyboard),
            )
        elif action == "adminremoveask" and len(parts) == 3 and parts[2].isascii() and parts[2].isdigit() and len(parts[2]) <= 19:
            target_id = int(parts[2])
            if target_id == ADMIN_ID or not 0 < target_id <= 2**63 - 1:
                await admin_show(callback, "Главного администратора удалить нельзя.")
                return
            await admin_show(callback, 
                f"Удалить администратора {target_id}? Доступ к панели прекратится сразу.",
                reply_markup=admin_keyboard([
                    [("Удалить", f"wgadm:adminremove:{target_id}")],
                    [("Отмена", "wgadm:admins")],
                ]),
            )
        elif action == "adminremove" and len(parts) == 3 and parts[2].isascii() and parts[2].isdigit() and len(parts[2]) <= 19:
            target_id = int(parts[2])
            if target_id == ADMIN_ID or not 0 < target_id <= 2**63 - 1:
                await admin_show(callback, "Главного администратора удалить нельзя.")
                return
            async with aiosqlite.connect(DATABASE_PATH) as db:
                await db.execute("BEGIN IMMEDIATE")
                cur = await db.execute("DELETE FROM authbot_admins WHERE telegram_id=?", (target_id,))
                removed = cur.rowcount == 1
                if removed:
                    await db.execute(
                        "INSERT INTO admin_logs(admin_id,action,target,details,created_at) VALUES(?,?,?,?,?)",
                        (actor_id, "admin_remove", str(target_id), "AuthBot panel access", int(time.time())),
                    )
                await db.commit()
            ADMIN_INPUT.pop(target_id, None)
            await admin_show(callback, "Доступ снят." if removed else "Администратор уже удалён.",
                                          reply_markup=admin_home_keyboard(actor_id))
        return

    if action == "labels":
        body, keyboard = await admin_labels_page()
        await admin_show(callback, body, reply_markup=keyboard)
    elif action == "labelnew":
        ADMIN_INPUT[actor_id] = ("label_text", None)
        await admin_show(callback, "Введите текст метки (1–32 символа).")
    elif action == "label" and len(parts) == 3:
        try:
            label_id = int(parts[2])
        except ValueError:
            return
        card = await admin_label_card(label_id)
        if card:
            await admin_show(callback, card[0], reply_markup=card[1])
        else:
            await admin_show(callback, "Шаблон метки не найден.")
    elif action == "labelassign" and len(parts) == 3:
        try:
            label_id = int(parts[2])
        except ValueError:
            return
        if not await admin_label_card(label_id):
            await admin_show(callback, "Шаблон метки не найден.")
            return
        await admin_show(callback, 
            "Кому выдать метку?",
            reply_markup=admin_keyboard([
                [("👤 Аккаунту", f"wgadm:labeltarget:account:{label_id}")],
                [("📢 Каналу", f"wgadm:labeltarget:channel:{label_id}")],
                [("👥 Группе", f"wgadm:labeltarget:group:{label_id}")],
                [("⬅️ К метке", f"wgadm:label:{label_id}")],
            ]),
        )
    elif action == "labeltarget" and len(parts) == 4 and parts[2] in {"account", "channel", "group"}:
        try:
            label_id = int(parts[3])
        except ValueError:
            return
        ADMIN_INPUT[actor_id] = ("label_target", (label_id, parts[2]))
        target_hint = {
            "account": "Telegram ID или @username аккаунта",
            "channel": "ID или @username канала",
            "group": "ID или @username группы",
        }[parts[2]]
        await admin_show(callback, f"Введите {target_hint}.")
    elif action == "labeldeleteask" and len(parts) == 3:
        try:
            label_id = int(parts[2])
        except ValueError:
            return
        if not await admin_label_card(label_id):
            await admin_show(callback, "Шаблон метки не найден.")
            return
        await admin_show(callback, 
            "Удалить шаблон и снять эту метку со всех аккаунтов, каналов и групп?",
            reply_markup=admin_keyboard([
                [("Удалить", f"wgadm:labeldelete:{label_id}")],
                [("Отмена", f"wgadm:label:{label_id}")],
            ]),
        )
    elif action == "labeldelete" and len(parts) == 3:
        try:
            label_id = int(parts[2])
        except ValueError:
            return
        async with aiosqlite.connect(DATABASE_PATH) as db:
            await db.execute("BEGIN IMMEDIATE")
            cur = await db.execute("SELECT label_text FROM waysgram_labels WHERE id=?", (label_id,))
            row = await cur.fetchone()
            if row is None:
                await db.rollback()
                await admin_show(callback, "Шаблон метки уже удалён.")
                return
            await db.execute("DELETE FROM waysgram_label_assignments WHERE label_id=?", (label_id,))
            await db.execute("DELETE FROM waysgram_labels WHERE id=?", (label_id,))
            await db.execute(
                "INSERT INTO admin_logs(admin_id,action,target,details,created_at) VALUES(?,?,?,?,?)",
                (actor_id, "label_delete", str(label_id), str(row[0]), int(time.time())),
            )
            await db.commit()
        await admin_show(callback, "Шаблон удалён, его назначения сняты.")
        body, keyboard = await admin_labels_page()
        await admin_show(callback, body, reply_markup=keyboard)
    elif action == "labeltargets" and len(parts) == 3:
        try:
            label_id = int(parts[2])
        except ValueError:
            return
        page = await admin_label_targets_page(label_id)
        if page is None:
            await admin_show(callback, "Шаблон метки не найден.")
            return
        await admin_show(callback, page[0], reply_markup=page[1])
    elif action == "labelunassign" and len(parts) == 5 and parts[3] in {"account", "channel", "group"}:
        try:
            label_id = int(parts[2])
            target_id = int(parts[4])
        except ValueError:
            return
        removed = await admin_unassign_label(label_id, parts[3], target_id, actor_id=actor_id)
        await admin_show(callback, 
            "Метка снята." if removed else "У этой цели такой метки уже нет."
        )
        page = await admin_label_targets_page(label_id)
        if page:
            await admin_show(callback, page[0], reply_markup=page[1])
    if action == "home":
        ADMIN_INPUT.pop(actor_id, None)
        await admin_show(callback, "Панель администратора WaysGram", reply_markup=admin_home_keyboard(actor_id))

    elif action == "db":
        await admin_show(callback, 
            "Управление базой данных WaysGram",
            reply_markup=admin_keyboard([
                [("👥 Аккаунты", "wgadm:dbaccounts")],
                [("🎁 Подарки", "wgadm:dbgifts")],
                [("⬅️ В меню", "wgadm:home")],
            ]),
        )
    elif action == "dbaccounts":
        body, keyboard = await admin_db_accounts_page()
        await admin_show(callback, body, reply_markup=keyboard)
    elif action == "dbowner" and len(parts) == 3:
        try:
            owner_id = int(parts[2])
        except ValueError:
            return
        body, keyboard = await admin_db_owner_accounts(owner_id)
        await admin_show(callback, body, reply_markup=keyboard)
    elif action == "dbaccount" and len(parts) == 3:
        try:
            account_id = int(parts[2])
        except ValueError:
            return
        card = await admin_db_account_panel(account_id)
        if card:
            await admin_show(callback, card[0], reply_markup=card[1])
        else:
            await admin_show(callback, "Аккаунт не найден.")
    elif action == "dbask" and len(parts) == 4:
        operation, account_id = parts[2], int(parts[3])
        names = {
            "gifts": "удалить подарки из инвентаря",
            "stars": "обнулить баланс Stars",
            "grams": "обнулить баланс Gram",
            "channels": "удалить каналы аккаунта",
            "account": "полностью удалить аккаунт и связанные данные",
        }
        if operation not in names:
            return
        if account_id == SYSTEM_ACCOUNT_ID:
            await admin_show(callback, "Системный аккаунт WaysGram защищён от удаления.")
            return
        await admin_show(callback, 
            f"Подтвердите действие: {names[operation]}?\n\nАккаунт TG {account_id}.",
            reply_markup=admin_keyboard([
                [("Подтвердить", f"wgadm:dbdo:{operation}:{account_id}")],
                [("Отмена", f"wgadm:dbaccount:{account_id}")],
            ]),
        )
    elif action == "dbdo" and len(parts) == 4:
        operation, account_id = parts[2], int(parts[3])
        if operation not in {"gifts", "stars", "grams", "channels", "account"}:
            return
        if account_id == SYSTEM_ACCOUNT_ID:
            await admin_show(callback, "Системный аккаунт WaysGram защищён от изменения.")
            return
        now = int(time.time())
        result_text = ""
        if operation == "account":
            async with aiosqlite.connect(DATABASE_PATH) as db:
                cur = await db.execute(
                    "SELECT number,COALESCE(owner_telegram_id,telegram_id) FROM numbers WHERE telegram_id=?",
                    (account_id,),
                )
                row = await cur.fetchone()
            if not row:
                await admin_show(callback, "Номер аккаунта не найден. Удаление не выполнено.")
                return
            deleted = await store.delete_number(str(row[0]), int(row[1]))
            if not deleted:
                await admin_show(callback, "Аккаунт уже удалён или не найден.")
                return
            await admin_log("db_delete_account", str(account_id), f"number={row[0]}; owner={row[1]}", actor_id=actor_id)
            body, keyboard = await admin_db_owner_accounts(int(row[1]))
            await admin_show(callback, f"Аккаунт TG {account_id} и связанные данные удалены.")
            await admin_show(callback, body, reply_markup=keyboard)
            return

        async with aiosqlite.connect(DATABASE_PATH) as db:
            db.row_factory = aiosqlite.Row
            await db.execute("BEGIN IMMEDIATE")
            cur = await db.execute("SELECT 1 FROM accounts WHERE telegram_id=?", (account_id,))
            if not await cur.fetchone():
                await db.rollback()
                await admin_show(callback, "Аккаунт не найден.")
                return
            if operation == "gifts":
                cur = await db.execute(
                    "SELECT serial_number FROM user_gifts WHERE owner_telegram_id=?",
                    (account_id,),
                )
                serials = [str(row[0]) for row in await cur.fetchall()]
                for serial in serials:
                    cur = await db.execute(
                        """SELECT id,highest_bidder_telegram_id,current_bid_grams
                           FROM gift_collectible_auctions
                           WHERE serial_number=? AND status='active'""",
                        (serial,),
                    )
                    auctions = await cur.fetchall()
                    for auction in auctions:
                        bidder_id = auction["highest_bidder_telegram_id"]
                        refund = int(auction["current_bid_grams"] or 0)
                        if bidder_id is not None and refund > 0:
                            cur = await db.execute(
                                "SELECT grams FROM accounts WHERE telegram_id=?",
                                (int(bidder_id),),
                            )
                            bidder = await cur.fetchone()
                            if bidder:
                                new_balance = int(bidder[0]) + refund
                                await db.execute(
                                    "UPDATE accounts SET grams=?,updated_at=? WHERE telegram_id=?",
                                    (new_balance, now, int(bidder_id)),
                                )
                                await db.execute(
                                    """INSERT INTO economy_transactions
                                       (telegram_id,asset,amount,balance_after,reason,admin_id,created_at)
                                       VALUES(?,'grams',?,?,?, ?,?)""",
                                    (int(bidder_id), refund, new_balance,
                                     f"admin_inventory_cleanup:{serial}", actor_id, now),
                                )
                    await db.execute(
                        "UPDATE gift_collectible_auctions SET status='cancelled',settled_at=? WHERE serial_number=? AND status='active'",
                        (now, serial),
                    )
                    await db.execute(
                        "UPDATE gift_market_listings SET status='cancelled' WHERE serial_number=? AND status='active'",
                        (serial,),
                    )
                await db.execute("DELETE FROM user_gifts WHERE owner_telegram_id=?", (account_id,))
                result_text = f"Удалено подарков из инвентаря: {len(serials)}. История сообщений и операций сохранена."
            elif operation in {"stars", "grams"}:
                cur = await db.execute(f"SELECT {operation} FROM accounts WHERE telegram_id=?", (account_id,))
                old_balance = int((await cur.fetchone())[0])
                await db.execute(
                    f"UPDATE accounts SET {operation}=0,updated_at=? WHERE telegram_id=?",
                    (now, account_id),
                )
                if old_balance:
                    await db.execute(
                        """INSERT INTO economy_transactions
                           (telegram_id,asset,amount,balance_after,reason,admin_id,created_at)
                           VALUES(?,?,?,?,?,?,?)""",
                        (account_id, operation, -old_balance, 0,
                         f"admin_clear_{operation}", actor_id, now),
                    )
                result_text = f"Баланс {operation.upper()} обнулён. Списано: {old_balance}."
            elif operation == "channels":
                cur = await db.execute("SELECT id FROM channels WHERE owner_telegram_id=?", (account_id,))
                channel_ids = [int(row[0]) for row in await cur.fetchall()]
                for channel_id in channel_ids:
                    await db.execute("DELETE FROM channel_giveaway_entries WHERE giveaway_id IN (SELECT id FROM channel_giveaways WHERE channel_id=?)", (channel_id,))
                    await db.execute("DELETE FROM channel_giveaways WHERE channel_id=?", (channel_id,))
                    await db.execute("DELETE FROM channel_post_views WHERE channel_id=?", (channel_id,))
                    await db.execute("DELETE FROM channel_member_departures WHERE channel_id=?", (channel_id,))
                    await db.execute("DELETE FROM channel_messages WHERE channel_id=?", (channel_id,))
                    await db.execute("DELETE FROM channel_admins WHERE channel_id=?", (channel_id,))
                    await db.execute("DELETE FROM channel_members WHERE channel_id=?", (channel_id,))
                    await db.execute("DELETE FROM channel_subscription_offers WHERE channel_id=?", (channel_id,))
                    await db.execute("DELETE FROM channel_subscriptions WHERE channel_id=?", (channel_id,))
                    await db.execute("DELETE FROM channel_discussion_groups WHERE channel_id=?", (channel_id,))
                    await db.execute("DELETE FROM channel_post_comments WHERE channel_id=?", (channel_id,))
                    await db.execute("DELETE FROM channel_inbox_settings WHERE channel_id=?", (channel_id,))
                    await db.execute("DELETE FROM channel_inbox_messages WHERE channel_id=?", (channel_id,))
                    await db.execute("DELETE FROM community_boosts WHERE scope='channel' AND chat_id=?", (channel_id,))
                    await db.execute("DELETE FROM message_reactions WHERE scope='channel' AND chat_id=?", (channel_id,))
                    await db.execute("DELETE FROM pinned_messages WHERE scope='channel' AND chat_id=?", (channel_id,))
                    await db.execute("DELETE FROM cloud_drafts WHERE scope='channel' AND peer_id=?", (channel_id,))
                    await db.execute("DELETE FROM channels WHERE id=?", (channel_id,))
                result_text = f"Удалено каналов аккаунта: {len(channel_ids)}."
            await db.execute(
                "INSERT INTO admin_logs(admin_id,action,target,details,created_at) VALUES(?,?,?,?,?)",
                (actor_id, f"db_{operation}", str(account_id), result_text, now),
            )
            await db.commit()
        await admin_show(callback, result_text)
        card = await admin_db_account_panel(account_id)
        if card:
            await admin_show(callback, card[0], reply_markup=card[1])
        else:
            await admin_show(callback, "Аккаунт больше не найден.", reply_markup=admin_keyboard([
                [("К аккаунтам", "wgadm:dbaccounts")],
            ]))
    elif action == "dbgifts":
        await admin_show(callback, 
            "Управление подарками в магазине WaysGram.\n"
            "Добавление берёт цены и доступные остатки из активного каталога Telegram. "
            "Для распроданных там подарков создаётся неограниченный внутренний остаток WaysGram.\n"
            "Скрытие влияет только на магазин; инвентари пользователей и история сохраняются.",
            reply_markup=admin_keyboard([
                [("➕ Добавить все подарки", "wgadm:dbgiftaddall")],
                [("Скрыть все подарки в магазине", "wgadm:dbgifthideask")],
                [("Открыть каталог", "wgadm:tggifts")],
                [("⬅️ В управление БД", "wgadm:db")],
            ]),
        )
    elif action == "dbgiftaddall":
        ADMIN_INPUT.pop(actor_id, None)
        try:
            total = await admin_refresh_gift_catalog_count()
        except Exception as exc:
            log.exception("Admin gift catalogue refresh failed (%s)", type(exc).__name__)
            await admin_show(callback, "Не удалось обновить каталог Telegram. Проверьте подключение и журнал.")
            return
        if total == 0:
            await admin_show(callback, "В активном каталоге Telegram нет подарков для добавления.")
            return
        ADMIN_INPUT[actor_id] = ("db_gift_count", object())
        await admin_show(callback, 
            f"Сколько первых подарков добавить в магазин? Введите целое число от 1 до {total}.\n"
            "Порядок — как в активном каталоге Telegram. Уже добавленные подарки вне выбранного диапазона не изменятся.\n"
            "Распроданным в Telegram подаркам будет назначен неограниченный остаток WaysGram; это не покупка в Telegram.",
            reply_markup=admin_keyboard([[("Отмена", "wgadm:dbgifts")]]),
        )
    elif action == "dbgifthideask":
        await admin_show(callback, 
            "Скрыть все подарки из магазина WaysGram? Пользовательские инвентари, серийные номера и история покупок останутся без изменений.",
            reply_markup=admin_keyboard([
                [("Подтвердить скрытие всех", "wgadm:dbgifthideall")],
                [("Отмена", "wgadm:dbgifts")],
            ]),
        )
    elif action == "dbgifthideall":
        now = int(time.time())
        async with aiosqlite.connect(DATABASE_PATH) as db:
            # "All" means Telegram's catalogue: WaysGram's own gifts are managed on their
            # own screen and must not disappear from the shop behind the administrator's back.
            await db.execute(
                """UPDATE telegram_gift_prices SET price_stars=0,supply=0,updated_at=?
                   WHERE gift_id NOT IN (
                       SELECT gift_id FROM telegram_mtproto_gift_catalog
                       WHERE COALESCE(is_waysgram,0)=1
                   )""",
                (now,),
            )
            await db.commit()
        await admin_log("db_gifts_hide_all", "telegram_catalog", "store listings disabled; inventories untouched", actor_id=actor_id)
        await admin_show(callback, 
            "Все подарки скрыты из магазина. Подарки в инвентарях пользователей не удалены.",
            reply_markup=admin_keyboard([[("К управлению подарками", "wgadm:dbgifts")]]),
        )
    elif action == "getlogs":
        if not LOG_FILE_PATH.is_file():
            await admin_show(callback, 
                "Файл логов пока не создан или недоступен. Проверьте запуск AuthBot и права на запись в каталог логов."
            )
            return
        try:
            if LOG_FILE_PATH.stat().st_size == 0:
                await admin_show(callback, "Файл логов пока пуст.")
                return
            await callback.message.answer_document(
                FSInputFile(str(LOG_FILE_PATH), filename="authbot.log"),
                caption="Текущий журнал AuthBot с хостинга.",
            )
        except OSError as exc:
            log.exception("Admin log export failed (%s)", type(exc).__name__)
            await admin_show(callback, "Не удалось прочитать файл логов. Проверьте путь и права доступа.")
        except Exception as exc:
            log.exception("Admin log delivery failed (%s)", type(exc).__name__)
            await admin_show(callback, "Не удалось отправить логи в Telegram. Проверьте журнал ошибок.")
    elif action == "stats":
        now = int(time.time())
        async with aiosqlite.connect(DATABASE_PATH) as db:
            queries = [
                ("Аккаунтов", "SELECT COUNT(*) FROM accounts", ()),
                ("Заблокировано", "SELECT COUNT(*) FROM accounts WHERE is_banned=1", ()),
                ("Выдано номеров", "SELECT COUNT(*) FROM numbers", ()),
                ("Активных кодов", "SELECT COUNT(*) FROM auth_codes WHERE expires_at>?", (now,)),
                ("Каналов", "SELECT COUNT(*) FROM channels", ()),
                ("Групп", "SELECT COUNT(*) FROM chat_groups", ()),
                ("Внутренних ботов", "SELECT COUNT(*) FROM bots", ()),
                ("Активных аукционов", "SELECT COUNT(*) FROM gift_auctions WHERE status='active'", ()),
                ("Личных сообщений", "SELECT COUNT(*) FROM messages", ()),
                ("Подарков в каталоге", "SELECT COUNT(*) FROM gift_catalog", ()),
                ("Подарков у пользователей", "SELECT COUNT(*) FROM user_gifts", ()),
            ]
            lines = []
            for label, sql, args in queries:
                cur = await db.execute(sql, args)
                lines.append(f"{label}: {(await cur.fetchone())[0]}")
            cur = await db.execute("SELECT COALESCE(SUM(stars),0),COALESCE(SUM(grams),0) FROM accounts")
            stars, grams = await cur.fetchone()
        await admin_show(callback, "Статистика WaysGram\n\n" + "\n".join(lines) +
            f"\n\nВсего Stars: {stars}\nВсего Gram: {grams}",
            reply_markup=admin_keyboard([[("⬅️ В меню", "wgadm:home")]]))
    elif action == "accounts":
        ADMIN_INPUT[actor_id] = ("search", None)
        await admin_show(callback, "Отправьте @username аккаунта WaysGram, Telegram ID или международный виртуальный номер (+код страны).")
    elif action == "gifts":
        page = 0
        if len(parts) >= 3:
            try:
                page = max(0, int(parts[2]))
            except ValueError:
                page = 0
        page_size = 30
        async with aiosqlite.connect(DATABASE_PATH) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute("SELECT COUNT(*) FROM gift_catalog")
            total = int((await cur.fetchone())[0])
            cur = await db.execute(
                "SELECT id,name,price_grams,supply FROM gift_catalog ORDER BY id ASC LIMIT ? OFFSET ?",
                (page_size, page * page_size),
            )
            rows = await cur.fetchall()
        body = f"Подарки WaysGram · страница {page + 1} · всего {total}. Выберите подарок для управления:"
        keyboard_rows = [[(f"#{r['id']} · {r['name']} · {r['price_grams']} Gram · остаток {r['supply']}",
                           f"wgadm:gift:{r['id']}")] for r in rows]
        if not rows:
            body += "\n\nКаталог пуст."
        navigation = []
        if page > 0:
            navigation.append(("⬅️ Назад", f"wgadm:gifts:{page - 1}"))
        if (page + 1) * page_size < total:
            navigation.append(("Вперёд ➡️", f"wgadm:gifts:{page + 1}"))
        if navigation:
            keyboard_rows.append(navigation)
        keyboard_rows.extend([[( "➕ Добавить подарок", "wgadm:giftadd")],
                              [( "⬅️ В меню", "wgadm:home")]])
        await admin_show(callback, body, reply_markup=admin_keyboard(keyboard_rows))
    elif action == "auctions":
        now = int(time.time())
        async with aiosqlite.connect(DATABASE_PATH) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(
                """SELECT id,gift_name,starting_bid,current_bid,current_bidder_id,
                          status,ends_at FROM gift_auctions
                   ORDER BY CASE status WHEN 'active' THEN 0 ELSE 1 END, id DESC
                   LIMIT 30"""
            )
            rows = await cur.fetchall()
        keyboard_rows = []
        for row in rows:
            label = (f"#{row['id']} · {row['gift_name']} · старт {row['starting_bid']} Stars · "
                     f"ставка {row['current_bid']} · {row['status']}")
            keyboard_rows.append([(label[:64], f"wgadm:auctioncancel:{row['id']}")])
        if not rows:
            body = "Системных аукционов пока нет."
        else:
            body = "Системные аукционы. Нажатие на активный аукцион отменяет его и возвращает ставку лидеру."
        keyboard_rows.extend([
            [("➕ Создать системный аукцион", "wgadm:auctioncreate")],
            [("⬅️ В меню", "wgadm:home")],
        ])
        await admin_show(callback, 
            body,
            reply_markup=admin_keyboard(keyboard_rows),
        )
    elif action == "auctioncreate":
        async with aiosqlite.connect(DATABASE_PATH) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(
                "SELECT id,name,supply FROM gift_catalog WHERE supply>0 ORDER BY id ASC LIMIT 30"
            )
            rows = await cur.fetchall()
        if not rows:
            await admin_show(callback, "Нет подарков с доступным остатком для аукциона.")
            return
        keyboard_rows = [
            [(f"{row['name']} · остаток {row['supply']}"[:64], f"wgadm:auctiongift:{row['id']}")]
            for row in rows
        ]
        keyboard_rows.append([("⬅️ К аукционам", "wgadm:auctions")])
        await admin_show(callback, 
            "Выберите подарок. Для аукциона будет зарезервирован один системный экземпляр:",
            reply_markup=admin_keyboard(keyboard_rows),
        )
    elif action == "auctiongift" and len(parts) == 3:
        try:
            gift_id = int(parts[2])
        except ValueError:
            return
        async with aiosqlite.connect(DATABASE_PATH) as db:
            cur = await db.execute(
                "SELECT name,supply FROM gift_catalog WHERE id=?",
                (gift_id,),
            )
            gift = await cur.fetchone()
        if not gift or int(gift[1]) < 1:
            await admin_show(callback, "Подарок недоступен или закончился.")
            return
        ADMIN_INPUT[actor_id] = ("auction_start_bid", {"gift_id": gift_id, "gift_name": str(gift[0])})
        await admin_show(callback, "Введите стартовую ставку в Stars (целое число больше нуля).")
    elif action == "auctioncancel" and len(parts) == 3:
        try:
            auction_id = int(parts[2])
        except ValueError:
            return
        now = int(time.time())
        async with aiosqlite.connect(DATABASE_PATH) as db:
            db.row_factory = aiosqlite.Row
            await db.execute("BEGIN IMMEDIATE")
            cur = await db.execute(
                "SELECT * FROM gift_auctions WHERE id=? AND status='active'",
                (auction_id,),
            )
            auction = await cur.fetchone()
            if not auction:
                await db.rollback()
                await admin_show(callback, "Активный аукцион не найден.")
                return
            bidder_id = auction["current_bidder_id"]
            amount = int(auction["current_bid"])
            if bidder_id is not None and amount > 0:
                cur = await db.execute(
                    "SELECT stars FROM accounts WHERE telegram_id=?",
                    (int(bidder_id),),
                )
                account = await cur.fetchone()
                if account:
                    balance = int(account[0]) + amount
                    await db.execute(
                        "UPDATE accounts SET stars=?,updated_at=? WHERE telegram_id=?",
                        (balance, now, int(bidder_id)),
                    )
                    await db.execute(
                        """INSERT INTO economy_transactions
                           (telegram_id,asset,amount,balance_after,reason,admin_id,created_at)
                           VALUES(?,'stars',?,?,?, ?,?)""",
                        (int(bidder_id), amount, balance, f"auction_cancel_refund:{auction_id}", actor_id, now),
                    )
            await db.execute(
                "UPDATE gift_catalog SET supply=supply+1 WHERE id=?",
                (int(auction["gift_id"]),),
            )
            await db.execute(
                "UPDATE gift_auctions SET status='cancelled',settled_at=? WHERE id=?",
                (now, auction_id),
            )
            await db.execute(
                "INSERT INTO admin_logs(admin_id,action,target,details,created_at) VALUES(?,?,?,?,?)",
                (actor_id, "auction_cancel", str(auction_id), f"refund={amount}", now),
            )
            await db.commit()
        await admin_show(callback, 
            f"Аукцион #{auction_id} отменён. Ставка лидеру возвращена, подарок вернулся в каталог.",
            reply_markup=admin_keyboard([[("К аукционам", "wgadm:auctions")]]),
        )
    elif action == "groups":
        async with aiosqlite.connect(DATABASE_PATH) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(
                """SELECT g.id,g.title,g.username,g.owner_telegram_id,
                          (SELECT COUNT(*) FROM group_members m WHERE m.group_id=g.id) AS members
                   FROM chat_groups g ORDER BY g.id DESC LIMIT 30"""
            )
            rows = await cur.fetchall()
        keyboard_rows = [
            [(f"#{row['id']} · {row['title']} · {row['members']} участн."[:64],
              f"wgadm:group:{row['id']}")]
            for row in rows
        ]
        body = "Группы WaysGram. Выберите группу:" if rows else "Групп пока нет."
        keyboard_rows.append([("⬅️ В меню", "wgadm:home")])
        await admin_show(callback, body, reply_markup=admin_keyboard(keyboard_rows))
    elif action == "group" and len(parts) == 3:
        try:
            group_id = int(parts[2])
        except ValueError:
            return
        async with aiosqlite.connect(DATABASE_PATH) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(
                """SELECT g.id,g.title,g.username,g.description,g.owner_telegram_id,
                          (SELECT COUNT(*) FROM group_members m WHERE m.group_id=g.id) AS members,
                          (SELECT COUNT(*) FROM group_messages x WHERE x.group_id=g.id) AS messages
                   FROM chat_groups g WHERE g.id=?""",
                (group_id,),
            )
            group = await cur.fetchone()
        if not group:
            await admin_show(callback, "Группа не найдена.")
            return
        body = (
            f"Группа #{group['id']}\nНазвание: {group['title']}\n"
            f"Username: @{group['username'] or '—'}\nВладелец: {group['owner_telegram_id']}\n"
            f"Участников: {group['members']}\nСообщений: {group['messages']}\n"
            f"Описание: {group['description'] or '—'}"
        )
        await admin_show(callback, 
            body,
            reply_markup=admin_keyboard([
                [("🗑 Удалить группу", f"wgadm:groupdelete:{group_id}")],
                [("⬅️ К группам", "wgadm:groups")],
            ]),
        )
    elif action == "groupdelete" and len(parts) == 3:
        try:
            group_id = int(parts[2])
        except ValueError:
            return
        now = int(time.time())
        async with aiosqlite.connect(DATABASE_PATH) as db:
            await db.execute("BEGIN IMMEDIATE")
            cur = await db.execute("SELECT title FROM chat_groups WHERE id=?", (group_id,))
            group = await cur.fetchone()
            if not group:
                await db.rollback()
                await admin_show(callback, "Группа не найдена.")
                return
            await db.execute("DELETE FROM group_messages WHERE group_id=?", (group_id,))
            await db.execute("DELETE FROM group_members WHERE group_id=?", (group_id,))
            await db.execute("DELETE FROM group_topic_followers WHERE group_id=?", (group_id,))
            await db.execute("DELETE FROM group_stories WHERE channel_id=?", (group_id,))
            await db.execute("DELETE FROM chat_groups WHERE id=?", (group_id,))
            await db.execute(
                "INSERT INTO admin_logs(admin_id,action,target,details,created_at) VALUES(?,?,?,?,?)",
                (actor_id, "group_delete", str(group_id), str(group[0]), now),
            )
            await db.commit()
        await admin_show(callback, "Группа удалена.", reply_markup=admin_keyboard([[("К группам", "wgadm:groups")]]))
    elif action == "bots":
        async with aiosqlite.connect(DATABASE_PATH) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(
                """SELECT b.id,b.name,b.username,b.owner_telegram_id,b.is_active
                   FROM bots b ORDER BY b.id DESC LIMIT 30"""
            )
            rows = await cur.fetchall()
        keyboard_rows = [
            [(f"#{row['id']} · {row['username']} · {'активен' if row['is_active'] else 'отключён'}"[:64],
              f"wgadm:bot:{row['id']}")]
            for row in rows
        ]
        body = "Внутренние боты WaysGram. Выберите бота:" if rows else "Пользовательских ботов пока нет."
        keyboard_rows.append([("⬅️ В меню", "wgadm:home")])
        await admin_show(callback, body, reply_markup=admin_keyboard(keyboard_rows))
    elif action == "bot" and len(parts) == 3:
        try:
            bot_id = int(parts[2])
        except ValueError:
            return
        async with aiosqlite.connect(DATABASE_PATH) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(
                """SELECT b.id,b.name,b.username,b.about,b.description,b.token_prefix,
                          b.is_active,b.owner_telegram_id,
                          (SELECT COUNT(*) FROM bot_chats c WHERE c.bot_id=b.id) AS chats
                   FROM bots b WHERE b.id=?""",
                (bot_id,),
            )
            bot_row = await cur.fetchone()
        if not bot_row:
            await admin_show(callback, "Бот не найден.")
            return
        state = "активен" if bot_row["is_active"] else "отключён"
        body = (
            f"Бот #{bot_row['id']}\nИмя: {bot_row['name']}\nUsername: @{bot_row['username']}\n"
            f"Владелец: {bot_row['owner_telegram_id']}\nСтатус: {state}\n"
            f"Префикс токена: {bot_row['token_prefix']}…\nЧатов: {bot_row['chats']}\n"
            f"О боте: {bot_row['about'] or '—'}"
        )
        label = "Включить бота" if not bot_row["is_active"] else "Отключить бота"
        await admin_show(callback, 
            body,
            reply_markup=admin_keyboard([
                [(label, f"wgadm:botoggle:{bot_id}")],
                [("⬅️ К ботам", "wgadm:bots")],
            ]),
        )
    elif action == "botoggle" and len(parts) == 3:
        try:
            bot_id = int(parts[2])
        except ValueError:
            return
        async with aiosqlite.connect(DATABASE_PATH) as db:
            cur = await db.execute("SELECT is_active,username FROM bots WHERE id=?", (bot_id,))
            bot_row = await cur.fetchone()
            if not bot_row:
                await admin_show(callback, "Бот не найден.")
                return
            active = 0 if bot_row[0] else 1
            await db.execute(
                "UPDATE bots SET is_active=?,updated_at=? WHERE id=?",
                (active,int(time.time()),bot_id),
            )
            await db.commit()
        await admin_log("bot_enable" if active else "bot_disable", str(bot_id), str(bot_row[1]), actor_id=actor_id)
        await admin_show(callback, 
            "Бот включён." if active else "Бот отключён.",
            reply_markup=admin_keyboard([[("Открыть ботов", "wgadm:bots")]]),
        )
    elif action == "gift" and len(parts) == 3:
        try:
            gift_id = int(parts[2])
        except ValueError:
            return
        card = await admin_gift_card(gift_id)
        if card:
            await admin_show(callback, card[0], reply_markup=card[1])
        else:
            await admin_show(callback, "Подарок не найден.")
    elif action == "giftprice" and len(parts) == 3:
        gift_id = int(parts[2])
        ADMIN_INPUT[actor_id] = ("edit_gift_price", gift_id)
        await admin_show(callback, "Введите новую цену в Gram (0–1000000000).")
    elif action == "giftsupply" and len(parts) == 3:
        gift_id = int(parts[2])
        ADMIN_INPUT[actor_id] = ("edit_gift_supply", gift_id)
        await admin_show(callback, "Введите новый остаток (0–1000000). Значение 0 скрывает подарок из пользовательского каталога.")
    elif action == "gifthide" and len(parts) == 3:
        gift_id = int(parts[2])
        async with aiosqlite.connect(DATABASE_PATH) as db:
            cur = await db.execute("UPDATE gift_catalog SET supply=0 WHERE id=?", (gift_id,))
            await db.commit()
        if cur.rowcount:
            await admin_log("gift_hide", str(gift_id), "supply=0", actor_id=actor_id)
            await admin_show(callback, "Подарок скрыт из пользовательского каталога.")
        else:
            await admin_show(callback, "Подарок не найден.")
    elif action == "giftadd":
        ADMIN_INPUT[actor_id] = ("gift_name", {})
        await admin_show(callback, "Введите название подарка (до 80 символов).")
    elif action == "tggifts":
        page = int(parts[2]) if len(parts) >= 3 and parts[2].lstrip("-").isdigit() else 0
        body, keyboard = await admin_telegram_gifts_page(page)
        await admin_show(callback, body, reply_markup=keyboard)
    elif action == "wggifts":
        body, keyboard = await admin_waysgram_gifts_page()
        await admin_show(callback, body, reply_markup=keyboard)
    elif action == "tgadd":
        ADMIN_INPUT[actor_id] = ("tgadd_id", None)
        await admin_show(callback, "Отправьте Telegram Gift ID. Проверю текущий и сохранённый исторический каталог; доступность покупки в Telegram не важна.")
    elif action == "tggift" and len(parts) == 3:
        card = await admin_telegram_gift_card(parts[2])
        if card:
            await admin_show(callback, card[0], reply_markup=card[1])
        else:
            await admin_show(callback, "Подарок не найден.")
    elif action == "tgprice" and len(parts) == 3:
        ADMIN_INPUT[actor_id] = ("tgprice", parts[2])
        await admin_show(callback, "Введите цену в Stars (целое число от 0 до 1000000000). 0 — скрыть подарок.")
    elif action == "tgsupply" and len(parts) == 3:
        ADMIN_INPUT[actor_id] = ("tgsupply", parts[2])
        await admin_show(callback, "Введите, сколько штук продать (целое число от 0 до 1000000000). Уже проданные не считаются.")
    elif action == "tghide" and len(parts) == 3:
        await set_telegram_gift_values(parts[2], 0, 0, actor_id=actor_id)
        card = await admin_telegram_gift_card(parts[2])
        if card:
            await admin_show(callback, card[0], reply_markup=card[1])
    elif action == "tglist" and len(parts) == 3:
        gift_id = parts[2]
        if not waysgram_gifts.is_waysgram_gift(gift_id):
            await admin_show(callback, "Это не собственный подарок WaysGram.")
        else:
            async with aiosqlite.connect(DATABASE_PATH) as db:
                listed = await waysgram_gifts.is_listed(db, gift_id)
            await set_waysgram_gift_listed(gift_id, not listed, actor_id=actor_id)
            card = await admin_telegram_gift_card(gift_id)
            if card:
                await admin_show(callback, card[0], reply_markup=card[1])
    elif action == "newacct":
        ADMIN_INPUT[actor_id] = ("newacct_number", None)
        await admin_show(callback, 
            "Создание аккаунта. Введите номер: префикс и цифры (например, +44 7700 900123, +111 111111) "
            "или секретный номер: +111, +999, +0, +333, +666 — можно с цифрами после префикса "
            "(например, +0 000 0000).\n"
            "Коды входа для этого номера будут приходить вам в этот чат."
        )
    elif action == "newuname":
        ADMIN_INPUT[actor_id] = ("newuname_name", None)
        await admin_show(callback, 
            "Введите юзернейм от 2 до 32 символов: латиница, цифры и _, первый символ — буква (без @)."
        )
    elif action == "channels":
        async with aiosqlite.connect(DATABASE_PATH) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(
                """SELECT ch.id,ch.title,ch.username,ch.owner_telegram_id,
                          (SELECT COUNT(*) FROM channel_messages cm WHERE cm.channel_id=ch.id) AS posts
                   FROM channels ch ORDER BY ch.id DESC LIMIT 30"""
            )
            rows = await cur.fetchall()
        body = "Каналы WaysGram. Выберите канал для просмотра и модерации:"
        keyboard_rows = [[(f"#{r['id']} · {r['title']} · @{r['username']} · {r['posts']} постов",
                           f"wgadm:channel:{r['id']}")] for r in rows]
        if not rows:
            body += "\n\nКаналов пока нет."
        keyboard_rows.append([("⬅️ В меню", "wgadm:home")])
        await admin_show(callback, body, reply_markup=admin_keyboard(keyboard_rows))
    elif action == "channel" and len(parts) == 3:
        try:
            channel_id = int(parts[2])
        except ValueError:
            return
        card = await admin_channel_card(channel_id)
        if card:
            await admin_show(callback, card[0], reply_markup=card[1])
        else:
            await admin_show(callback, "Канал не найден.")
    elif action == "channeladmins" and len(parts) == 3:
        channel_id = int(parts[2])
        if not await admin_channel_card(channel_id):
            await admin_show(callback, "Канал не найден.")
            return
        async with aiosqlite.connect(DATABASE_PATH) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(
                """SELECT ca.telegram_id,a.username,a.display_name
                   FROM channel_admins ca
                   LEFT JOIN accounts a ON a.telegram_id=ca.telegram_id
                   WHERE ca.channel_id=? ORDER BY ca.telegram_id""",
                (channel_id,),
            )
            rows = await cur.fetchall()
        lines = [
            f"TG {r['telegram_id']} · @{r['username'] or '—'} · {r['display_name'] or '—'}"
            for r in rows
        ]
        keyboard_rows = [
            [(f"Убрать TG {r['telegram_id']}", f"wgadm:channeladminremove:{channel_id}:{r['telegram_id']}")]
            for r in rows
        ]
        keyboard_rows.append([("⬅️ К каналу", f"wgadm:channel:{channel_id}")])
        await admin_show(callback, 
            f"Администраторы канала #{channel_id}\n\n" +
            ("\n".join(lines) if lines else "Назначенных администраторов нет."),
            reply_markup=admin_keyboard(keyboard_rows),
        )
    elif action == "channeladminremove" and len(parts) == 4:
        channel_id, target_id = int(parts[2]), int(parts[3])
        async with aiosqlite.connect(DATABASE_PATH) as db:
            cur = await db.execute(
                "DELETE FROM channel_admins WHERE channel_id=? AND telegram_id=?",
                (channel_id, target_id),
            )
            await db.commit()
        if cur.rowcount:
            await admin_log("channel_admin_remove", str(channel_id), f"telegram_id={target_id}", actor_id=actor_id)
            await admin_show(callback, f"TG {target_id} удалён из администраторов канала #{channel_id}.")
        else:
            await admin_show(callback, "Назначение не найдено.")
        card = await admin_channel_card(channel_id)
        if card:
            await admin_show(callback, card[0], reply_markup=card[1])
    elif action == "channeldeleteask" and len(parts) == 3:
        channel_id = int(parts[2])
        await admin_show(callback, 
            f"Удалить канал #{channel_id} вместе со всеми публикациями и администраторами?",
            reply_markup=admin_keyboard([
                [("Подтвердить удаление", f"wgadm:channeldelete:{channel_id}")],
                [("Отмена", f"wgadm:channel:{channel_id}")],
            ]),
        )
    elif action == "channeldelete" and len(parts) == 3:
        channel_id = int(parts[2])
        async with aiosqlite.connect(DATABASE_PATH) as db:
            await db.execute("BEGIN IMMEDIATE")
            cur = await db.execute("SELECT title,username FROM channels WHERE id=?", (channel_id,))
            channel = await cur.fetchone()
            if not channel:
                await db.rollback()
                await admin_show(callback, "Канал уже удалён или не найден.")
                return
            await db.execute("DELETE FROM channel_giveaway_entries WHERE giveaway_id IN (SELECT id FROM channel_giveaways WHERE channel_id=?)", (channel_id,))
            await db.execute("DELETE FROM channel_giveaways WHERE channel_id=?", (channel_id,))
            await db.execute("DELETE FROM channel_post_views WHERE channel_id=?", (channel_id,))
            await db.execute("DELETE FROM channel_member_departures WHERE channel_id=?", (channel_id,))
            await db.execute("DELETE FROM channel_messages WHERE channel_id=?", (channel_id,))
            await db.execute("DELETE FROM channel_admins WHERE channel_id=?", (channel_id,))
            await db.execute("DELETE FROM channels WHERE id=?", (channel_id,))
            await db.execute(
                "INSERT INTO admin_logs(admin_id,action,target,details,created_at) VALUES(?,?,?,?,?)",
                (actor_id, "channel_delete", str(channel_id), f"{channel[0]} @{channel[1]}", int(time.time())),
            )
            await db.commit()
        await admin_show(callback, 
            f"Канал #{channel_id} удалён.",
            reply_markup=admin_keyboard([[("К списку каналов", "wgadm:channels")]]),
        )
    elif action == "inventory":
        async with aiosqlite.connect(DATABASE_PATH) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute("SELECT serial_number,gift_name,owner_telegram_id FROM user_gifts ORDER BY id DESC LIMIT 25")
            rows = await cur.fetchall()
        body = "Последние подарки в инвентарях\n\n" + ("\n".join(
            f"{r['serial_number']} · {r['gift_name']} · владелец TG {r['owner_telegram_id']}" for r in rows
        ) if rows else "Выданных подарков пока нет.")
        await admin_show(callback, body, reply_markup=admin_keyboard([[("⬅️ В меню", "wgadm:home")]]))
    elif action == "transactions":
        async with aiosqlite.connect(DATABASE_PATH) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute("SELECT telegram_id,asset,amount,balance_after,reason FROM economy_transactions ORDER BY id DESC LIMIT 20")
            rows = await cur.fetchall()
        body = "Последние операции\n\n" + ("\n".join(
            f"{r['asset']} {r['amount']:+} · TG {r['telegram_id']} · баланс {r['balance_after']} · {r['reason']}" for r in rows
        ) if rows else "Операций пока нет.")
        await admin_show(callback, body, reply_markup=admin_keyboard([[("⬅️ В меню", "wgadm:home")]]))
    elif action == "gifthistory":
        async with aiosqlite.connect(DATABASE_PATH) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute("SELECT event_type,serial_number,gift_name,from_telegram_id,to_telegram_id,created_at FROM gift_transactions ORDER BY id DESC LIMIT 30")
            rows = await cur.fetchall()
        body = "История подарков\n\n" + ("\n".join(
            f"{r['event_type']} · {r['serial_number']} · {r['gift_name']} · {r['from_telegram_id'] or '—'} → {r['to_telegram_id']}" for r in rows
        ) if rows else "Операций с подарками пока нет.")
        await admin_show(callback, body, reply_markup=admin_keyboard([[("⬅️ В меню", "wgadm:home")]]))
    elif action == "logs":
        async with aiosqlite.connect(DATABASE_PATH) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute("SELECT action,target,details,created_at FROM admin_logs ORDER BY id DESC LIMIT 20")
            rows = await cur.fetchall()
        body = "Журнал администратора\n\n" + ("\n".join(
            f"{time.strftime('%m-%d %H:%M', time.gmtime(r['created_at']))} · {r['action']} · {r['target']} · {r['details']}" for r in rows
        ) if rows else "Записей пока нет.")
        await admin_show(callback, body, reply_markup=admin_keyboard([[("⬅️ В меню", "wgadm:home")]]))
    elif action == "user" and len(parts) == 3:
        card = await admin_account_card(int(parts[2]))
        await admin_show(callback, card[0], reply_markup=card[1]) if card else await admin_show(callback, "Аккаунт не найден.")
    elif action == "ban" and len(parts) == 3:
        user_id = int(parts[2])
        async with aiosqlite.connect(DATABASE_PATH) as db:
            cur = await db.execute("SELECT is_banned FROM accounts WHERE telegram_id=?", (user_id,))
            row = await cur.fetchone()
            if not row:
                await admin_show(callback, "Аккаунт не найден.")
                return
            new_value = 0 if row[0] else 1
            await db.execute("UPDATE accounts SET is_banned=?,updated_at=? WHERE telegram_id=?", (new_value,int(time.time()),user_id))
            await db.commit()
        await admin_log("account_unban" if not new_value else "account_ban", str(user_id), actor_id=actor_id)
        card = await admin_account_card(user_id)
        await admin_show(callback, card[0], reply_markup=card[1])
    elif action == "credit" and len(parts) == 4:
        asset, user_id = parts[2], int(parts[3])
        if asset not in ("stars", "grams"):
            return
        ADMIN_INPUT[actor_id] = ("credit", (asset, user_id))
        await admin_show(callback, f"Введите количество {'Stars' if asset == 'stars' else 'Gram'} для начисления (1–1000000).")
    elif action == "transfer" and len(parts) == 3:
        user_id = int(parts[2])
        ADMIN_INPUT[actor_id] = ("transfer_serial", user_id)
        await admin_show(callback, f"Введите серийный номер подарка, который сейчас принадлежит аккаунту {user_id}.")
    elif action == "nftgrant" and len(parts) == 3 and parts[2].isascii() and parts[2].isdigit():
        user_id = int(parts[2])
        if not await admin_account_card(user_id):
            await admin_show(callback, "Аккаунт не найден.")
            return
        catalog = await admin_grant_catalog()
        async with aiosqlite.connect(DATABASE_PATH) as db:
            cur = await db.execute("SELECT DISTINCT gift_id FROM telegram_mtproto_gift_attributes WHERE is_available=1")
            known = {str(row[0]) for row in await cur.fetchall()}
        # Свои подарки (Mellstroy) тоже можно выдавать NFT: у них есть модели в бандле,
        # а узоры и фоны приходят от подарка-донора.
        gifts = [gift for gift in catalog
                 if (gift['source'] == 'telegram'
                     and (gift['id'] in known or gift_upgrades.pool_for_gift(gift['id'])[1]))
                 or gift['source'] == 'waysgram']
        if not gifts:
            await admin_show(callback, "Нет коллекций с загруженными атрибутами.")
            return
        state = {"user_id": user_id, "gifts": gifts, "stage": "gift", "selected": {},
                 "token": secrets.token_hex(6), "expires": time.time() + 900}
        ADMIN_INPUT[actor_id] = ("nft_grant", state)
        text, keyboard = admin_nft_page(state)
        await admin_show(callback, text, reply_markup=keyboard)
    elif action == "nft" and len(parts) == 5:
        current = ADMIN_INPUT.get(actor_id)
        if (not current or current[0] != "nft_grant" or current[1]["token"] != parts[2]
                or current[1]["stage"] != parts[3] or time.time() > current[1]["expires"]):
            await admin_show(callback, "Выбор устарел. Откройте выдачу NFT-подарка заново.")
            return
        state, stage, choice = current[1], parts[3], parts[4]
        if re.fullmatch(r'o(?:all|[0-9]{1,3})', choice):
            everything = (state['gifts'] if stage == 'gift'
                          else state.get('options', {}).get(stage) or [])
            letters = state.setdefault('letters', {}).setdefault(stage, _first_letters(everything))
            if choice == 'oall':
                state.setdefault('letter', {})[stage] = ''
            elif int(choice[1:]) < len(letters):
                state.setdefault('letter', {})[stage] = letters[int(choice[1:])]
            else:
                return
            text, keyboard = admin_nft_page(state)
            await admin_show(callback, text, reply_markup=keyboard)
            return
        if not re.fullmatch(r'[ps][0-9]{1,6}', choice):
            return
        index = int(choice[1:])
        if choice.startswith('p'):
            text, keyboard = admin_nft_page(state, index)
        elif stage == 'gift':
            if index >= len(state['gifts']):
                return
            gift = state['gifts'][index]
            async with aiosqlite.connect(DATABASE_PATH) as db:
                db.row_factory = aiosqlite.Row
                options = await admin_nft_options(db, gift)
            if ADMIN_INPUT.get(actor_id) is not current or state['stage'] != stage:
                return
            # Достаточно хотя бы одного слоя атрибутов: раньше требовался полный набор
            # model+backdrop+pattern, и коллекция с моделями отказывала, если у неё
            # не загружены узоры или фоны.
            slots = [slot for slot in NFT_SLOTS if options.get(slot)]
            if not slots:
                await admin_show(callback, "У коллекции нет доступных атрибутов. Выберите другой подарок.")
                return
            state.update(gift=gift, options=options, slots=slots, stage=slots[0],
                         letters={}, letter={})
            text, keyboard = admin_nft_page(state)
        else:
            options = state['options'][stage]
            if index >= len(options):
                return
            state['selected'][stage] = options[index]
            slots = state.get('slots') or list(NFT_SLOTS)
            next_slot = slots.index(stage) + 1
            state['stage'] = slots[next_slot] if next_slot < len(slots) else 'confirm'
            if state['stage'] == 'confirm':
                ADMIN_INPUT[actor_id] = ('grant_count', state)
            text, keyboard = admin_nft_page(state)
        await admin_show(callback, text, reply_markup=keyboard)
    elif action == "grant" and len(parts) == 3 and parts[2].isdigit():
        user_id = int(parts[2])
        if not await admin_account_card(user_id):
            await admin_show(callback, "Аккаунт не найден.")
            return
        gifts = await admin_grant_catalog()
        state = {"user_id": user_id, "gifts": gifts, "token": secrets.token_hex(6), "expires": time.time() + 900}
        ADMIN_INPUT[actor_id] = ("grant_select", state)
        text, keyboard = admin_grant_page(state, 0)
        await admin_show(callback, text, reply_markup=keyboard)
    elif action == "gletter" and len(parts) == 4:
        current = ADMIN_INPUT.get(actor_id)
        if (not current or current[0] != "grant_select" or current[1]["token"] != parts[2]
                or time.time() > current[1]["expires"]):
            await admin_show(callback, "Выбор устарел. Откройте выдачу подарков заново.")
            return
        state = current[1]
        letters = state.setdefault("letters", _first_letters(state["gifts"]))
        if parts[3] == "all":
            state["letter"] = ""
        elif parts[3].isdigit() and int(parts[3]) < len(letters):
            state["letter"] = letters[int(parts[3])]
        else:
            return
        text, keyboard = admin_grant_page(state, 0)
        await admin_show(callback, text, reply_markup=keyboard)
    elif action in {"gpage", "gsel"} and len(parts) == 4:
        current = ADMIN_INPUT.get(actor_id)
        if (not current or current[0] != "grant_select" or current[1]["token"] != parts[2]
                or time.time() > current[1]["expires"] or not parts[3].isascii() or not parts[3].isdigit()):
            await admin_show(callback, "Выбор устарел. Откройте выдачу подарков заново.")
            return
        state = current[1]
        index = int(parts[3])
        if action == "gpage":
            text, keyboard = admin_grant_page(state, index)
            await admin_show(callback, text, reply_markup=keyboard)
        elif index >= len(state["gifts"]):
            await admin_show(callback, "Подарок не найден. Откройте список заново.")
        else:
            gift = state["gifts"][index]
            ADMIN_INPUT[actor_id] = ("grant_count", {"user_id": state["user_id"], "gift": gift, "expires": state["expires"]})
            await admin_show(callback, 
                f"Подарок: {gift['name']}\nПолучатель: аккаунт {state['user_id']}.\n"
                f"Введите количество от 1 до {GRANT_MAX_QUANTITY}. Бесплатная выдача не изменит остаток магазина.",
                reply_markup=admin_keyboard([[("Отмена", f"wgadm:user:{state['user_id']}")]]))
    elif action == "grantgift":
        await admin_show(callback, "Эта кнопка устарела. Откройте выдачу подарков в карточке аккаунта.")
    elif action == "usergifts" and len(parts) == 3:
        user_id = int(parts[2])
        async with aiosqlite.connect(DATABASE_PATH) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute("SELECT serial_number,gift_name FROM user_gifts WHERE owner_telegram_id=? ORDER BY id DESC LIMIT 30", (user_id,))
            rows = await cur.fetchall()
        body = f"Подарки аккаунта {user_id}\n\n" + ("\n".join(
            f"{r['serial_number']} · {r['gift_name']}" for r in rows
        ) if rows else "У аккаунта пока нет подарков.")
        await admin_show(callback, body, reply_markup=admin_keyboard([[("⬅️ К аккаунту", f"wgadm:user:{user_id}")]]))

@router.message(F.text)
async def admin_text_input(message: Message) -> None:
    if not message.from_user or not is_private_admin_chat(message):
        return
    actor_id = message.from_user.id
    state = ADMIN_INPUT.get(actor_id)
    if not state:
        return
    if not await is_authbot_admin(actor_id):
        ADMIN_INPUT.pop(actor_id, None)
        return
    kind, payload = state
    value = (message.text or "").strip()
    if kind in {"db_gift_count", "db_gift_fallback_price"}:
        if not re.fullmatch(r"[0-9]{1,10}", value) or int(value) < 1:
            await message.answer("Введите целое положительное число или нажмите «Отмена».")
            return
        if kind == "db_gift_fallback_price" and int(value) > 1_000_000_000:
            await message.answer("Введите цену от 1 до 1000000000 Stars или нажмите «Отмена».")
            return
        if kind == "db_gift_count" and len(value) > 9:
            await message.answer("Введите целое положительное число подарков или нажмите «Отмена».")
            return
        if ADMIN_INPUT.get(actor_id) is not state:
            return
        ADMIN_INPUT.pop(actor_id, None)
        count_to_add = int(value) if kind == "db_gift_count" else int(payload)
        fallback = int(value) if kind == "db_gift_fallback_price" else None
        try:
            count, unlimited_count = await admin_add_first_telegram_gifts(count_to_add, fallback)
        except GiftPriceRequired as exc:
            ADMIN_INPUT.setdefault(actor_id, ("db_gift_fallback_price", count_to_add))
            await message.answer(
                f"У {int(exc.args[0])} подарков нет цены. Введите общую цену для них от 1 до 1000000000 внутренних Stars. "
                "Остальные сохранят цену источника или уже заданную цену. Пока ничего не добавлено.",
                reply_markup=admin_keyboard([[("Отмена", "wgadm:dbgifts")]]))
            return
        except GiftCountOutOfRange as exc:
            total = int(exc.args[0])
            if total:
                ADMIN_INPUT.setdefault(actor_id, ("db_gift_count", object()))
                await message.answer(f"Сейчас в активном каталоге {total} подарков. Введите число от 1 до {total}.")
            else:
                await message.answer("В активном каталоге Telegram больше нет подарков для добавления.")
            return
        except Exception as exc:
            log.exception("Admin bulk gift import failed (%s)", type(exc).__name__)
            ADMIN_INPUT.setdefault(actor_id, state)
            await message.answer("Не удалось добавить подарки. Попробуйте ещё раз или нажмите «Отмена».")
            return
        await admin_log("db_gifts_add_all", "telegram_catalog", f"count={count}; unlimited={unlimited_count}; fallback_price={fallback or 0}", actor_id=actor_id)
        await message.answer(
            f"Добавлено/обновлено первых подарков: {count}.\n"
            f"С неограниченным остатком WaysGram: {unlimited_count}.\n"
            "Все выбранные подарки доступны в магазине WaysGram. Остаток WaysGram не означает наличие в Telegram.",
            reply_markup=admin_keyboard([[("К управлению подарками", "wgadm:dbgifts")]]),
        )
    elif kind == "add_admin":
        if actor_id != ADMIN_ID:
            ADMIN_INPUT.pop(actor_id, None)
            return
        target_id, username_or_error = await resolve_admin_target(value)
        if target_id is None:
            await message.answer(username_or_error)
            return
        if target_id == ADMIN_ID or await is_authbot_admin(target_id):
            ADMIN_INPUT.pop(actor_id, None)
            await message.answer("Этот пользователь уже является администратором.")
            return
        ADMIN_INPUT[actor_id] = ("confirm_admin", (target_id, time.time() + 300))
        identity = f"@{username_or_error} · " if username_or_error else ""
        await message.answer(
            f"Назначить администратора: {identity}Telegram ID {target_id}?\n"
            "Проверьте ID: username мог измениться. Новый администратор получит полный доступ к панели.",
            reply_markup=admin_keyboard([
                [("Подтвердить", f"wgadm:addadminconfirm:{target_id}")],
                [("Отмена", "wgadm:admincancel")],
            ]),
        )
    elif kind == "confirm_admin":
        await message.answer("Подтвердите назначение кнопкой выше или нажмите «Отмена».")
    elif kind == "label_text":
        if not 1 <= len(value) <= 32:
            await message.answer("Текст метки должен содержать от 1 до 32 символов. Попробуйте ещё раз.")
            return
        ADMIN_INPUT[actor_id] = ("label_color", value)
        await message.answer("Введите цвет метки в HEX-формате, например #2A82DA.")
    elif kind == "label_color":
        color = value.upper()
        if not re.fullmatch(r"#[0-9A-F]{6}", color):
            await message.answer("Некорректный цвет. Нужен формат #RRGGBB, например #2A82DA.")
            return
        now = int(time.time())
        async with aiosqlite.connect(DATABASE_PATH) as db:
            cur = await db.execute(
                """INSERT INTO waysgram_labels(label_text,color,created_by,created_at)
                   VALUES(?,?,?,?)""",
                (str(payload), color, actor_id, now),
            )
            label_id = int(cur.lastrowid)
            await db.execute(
                "INSERT INTO admin_logs(admin_id,action,target,details,created_at) VALUES(?,?,?,?,?)",
                (actor_id, "label_create", str(label_id), f"{payload}; color={color}", now),
            )
            await db.commit()
        ADMIN_INPUT.pop(actor_id, None)
        card = await admin_label_card(label_id)
        await message.answer("Шаблон метки сохранён.")
        if card:
            await message.answer(card[0], reply_markup=card[1])
    elif kind == "label_target":
        label_id, target_type = payload
        target = await admin_find_label_target(str(target_type), value)
        if target is None:
            target_name = {
                "account": "Аккаунт",
                "channel": "Канал",
                "group": "Группа",
            }[str(target_type)]
            await message.answer(f"{target_name} не найден. Проверьте ID или username и повторите.")
            return
        target_id, target_title = target
        if await admin_label_count(str(target_type), int(target_id)) >= MAX_LABELS_PER_TARGET:
            ADMIN_INPUT.pop(actor_id, None)
            await message.answer(
                f"У цели уже {MAX_LABELS_PER_TARGET} метки: рядом с именем больше не поместится. "
                "Снимите лишнюю в «Кому выдана»."
            )
            card = await admin_label_card(int(label_id))
            if card:
                await message.answer(card[0], reply_markup=card[1])
            return
        assigned = await admin_assign_label(int(label_id), str(target_type), int(target_id), actor_id=actor_id)
        ADMIN_INPUT.pop(actor_id, None)
        target_word = {
            "account": "аккаунту",
            "channel": "каналу",
            "group": "группе",
        }[str(target_type)]
        result = "Метка выдана" if assigned else "Эта метка уже назначена"
        await message.answer(f"{result} {target_word} {target_title}.")
        card = await admin_label_card(int(label_id))
        if card:
            await message.answer(card[0], reply_markup=card[1])
    elif kind == "search":
        if not value or len(value) > 128:
            await message.answer("Введите @username WaysGram, Telegram ID или виртуальный номер.")
            return
        number = normalize_admin_number(value)
        username = value.removeprefix("@").lower()
        async with aiosqlite.connect(DATABASE_PATH) as db:
            db.row_factory = aiosqlite.Row
            if value.isascii() and value.isdigit() and len(value) <= 18:
                cur = await db.execute("SELECT * FROM accounts WHERE telegram_id=? OR virtual_number=? LIMIT 20", (int(value), number or ""))
            elif value.startswith("+") or number:
                cur = await db.execute("SELECT * FROM accounts WHERE virtual_number=? LIMIT 20", (number or "",))
            else:
                cur = await db.execute("SELECT * FROM accounts WHERE lower(username)=? COLLATE NOCASE LIMIT 20", (username,))
            rows = await cur.fetchall()
            if not rows and not value.startswith("@") and not number and not value.isdigit():
                # Keep the existing display-name search; do not treat SQL wildcard
                # characters in an administrator's input as a match-all pattern.
                escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                cur = await db.execute("SELECT * FROM accounts WHERE display_name LIKE ? ESCAPE '\\' LIMIT 20", (f"%{escaped}%",))
                rows = await cur.fetchall()
        if not rows:
            await message.answer("Аккаунт не найден. Проверьте username WaysGram, ID или номер и попробуйте ещё раз.")
            return
        ADMIN_INPUT.pop(actor_id, None)
        for row in rows:
            label = f"TG {row['telegram_id']} · {row['virtual_number']} · @{row['username'] or '—'} · {row['display_name'] or '—'} · Stars {row['stars']} · Gram {row['grams']}"
            await message.answer(label, reply_markup=admin_keyboard([[("Открыть аккаунт", f"wgadm:user:{row['telegram_id']}")]]))
    elif kind == "grant_count":
        if time.time() > payload["expires"]:
            ADMIN_INPUT.pop(actor_id, None)
            await message.answer("Время выбора истекло. Откройте выдачу подарков заново.")
            return
        is_nft = payload.get("selected") is not None
        limit = NFT_GRANT_MAX_QUANTITY if is_nft else GRANT_MAX_QUANTITY
        if not re.fullmatch(r"[0-9]{1,3}", value) or not 1 <= int(value) <= limit:
            await message.answer(f"Введите целое число от 1 до {limit} или вернитесь к аккаунту.")
            return
        # Only one message can consume this prompt, even when updates arrive concurrently.
        if ADMIN_INPUT.get(actor_id) is not state:
            return
        ADMIN_INPUT.pop(actor_id, None)
        try:
            await admin_grant_gifts(actor_id, payload, int(value))
        except ValueError as exc:
            await message.answer(str(exc))
            return
        except Exception:
            log.exception("Admin gift grant failed")
            await message.answer("Не удалось выдать подарки. Откройте выдачу заново и повторите.")
            return
        gift_type = "NFT-подарков" if is_nft else "подарков"
        await message.answer(f"Выдано {gift_type}: {value} · {payload['gift']['name']}. Они добавлены в профиль аккаунта; остатки магазина не изменены.")
        card = await admin_account_card(int(payload["user_id"]))
        if card:
            await message.answer(card[0], reply_markup=card[1])
    elif kind == "credit":
        try:
            amount = int(value)
        except ValueError:
            await message.answer("Введите целое число от 1 до 1000000.")
            return
        if not 1 <= amount <= 1_000_000:
            await message.answer("Допустимый диапазон: 1–1000000.")
            return
        asset, user_id = payload
        async with aiosqlite.connect(DATABASE_PATH) as db:
            await db.execute("BEGIN IMMEDIATE")
            cur = await db.execute(f"SELECT {asset} FROM accounts WHERE telegram_id=?", (user_id,))
            row = await cur.fetchone()
            if not row:
                await db.rollback()
                ADMIN_INPUT.pop(actor_id, None)
                await message.answer("Аккаунт не найден.")
                return
            balance = int(row[0]) + amount
            now = int(time.time())
            await db.execute(f"UPDATE accounts SET {asset}=?,updated_at=? WHERE telegram_id=?", (balance,now,user_id))
            await db.execute("INSERT INTO economy_transactions(telegram_id,asset,amount,balance_after,reason,admin_id,created_at) VALUES(?,?,?,?,?,?,?)",
                (user_id,asset,amount,balance,"admin_credit",actor_id,now))
            await db.execute("INSERT INTO admin_logs(admin_id,action,target,details,created_at) VALUES(?,?,?,?,?)",
                (actor_id,"balance_credit",str(user_id),f"{asset} +{amount}; balance={balance}",now))
            asset_label = "Stars" if asset == "stars" else "Gram"
            await db.execute(
                """INSERT INTO messages(sender_telegram_id,recipient_telegram_id,body,created_at)
                   VALUES(?,?,?,?)""",
                (
                    SYSTEM_ACCOUNT_ID,
                    user_id,
                    f"Баланс пополнен!\n\nНачислено: +{amount} {asset_label}\n"
                    f"Текущий баланс: {balance} {asset_label}\n\n"
                    "Спасибо, что пользуешься WaysGram! ✨",
                    now,
                ),
            )
            await db.commit()
        ADMIN_INPUT.pop(actor_id, None)
        await message.answer(f"Начислено {amount} {asset.upper()}. Новый баланс: {balance}.")
        card = await admin_account_card(user_id)
        if card:
            await message.answer(card[0], reply_markup=card[1])

    elif kind == "tgadd_id":
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,120}", value):
            await message.answer("Некорректный Telegram Gift ID. Отправьте ID без пробелов.")
            return

        # The Bot API catalogue is bot-sendable only and may not include gifts
        # present in Telegram's full MTProto StarGift catalogue.
        # Refresh MTProto before creating a manual WaysGram-only placeholder.
        if mtproto_gift_catalog is not None:
            try:
                sync_result = await mtproto_gift_catalog.sync(DATABASE_PATH)
                log.info(
                    "Refreshed Telegram MTProto gift catalogue before admin lookup "
                    "(gift_id=%s, gift_count=%s)",
                    value,
                    sync_result.get("gift_count", 0),
                )
            except Exception as exc:
                log.warning(
                    "MTProto gift refresh failed before admin lookup (gift_id=%s, error=%s)",
                    value,
                    type(exc).__name__,
                )

        row = next((item for item in await telegram_gift_rows() if str(item["id"]) == value), None)
        async with aiosqlite.connect(DATABASE_PATH) as db:
            await db.execute(
                """INSERT OR IGNORE INTO telegram_gift_prices
                   (gift_id,price_stars,supply,sold,updated_at) VALUES(?,0,0,0,?)""",
                (value, int(time.time())),
            )
            await db.commit()
        ADMIN_INPUT.pop(actor_id, None)
        card = await admin_telegram_gift_card(value)
        if card:
            await message.answer("Telegram Gift ID добавлен в управление WaysGram.\n\n" + card[0], reply_markup=card[1])
        else:
            await message.answer("Подарок не найден. Обновите каталог.")
    elif kind in ("tgprice", "tgsupply"):
        try:
            amount = int(value)
        except ValueError:
            await message.answer("Введите целое число от 0 до 1000000000.")
            return
        if not 0 <= amount <= 1_000_000_000:
            await message.answer("Допустимый диапазон: 0–1000000000.")
            return
        ADMIN_INPUT.pop(actor_id, None)
        if kind == "tgprice":
            await set_telegram_gift_values(str(payload), price=amount, actor_id=actor_id)
        else:
            await set_telegram_gift_values(str(payload), supply=amount, actor_id=actor_id)
        card = await admin_telegram_gift_card(str(payload))
        if card:
            await message.answer("Сохранено.\n\n" + card[0], reply_markup=card[1])

    elif kind == "newacct_number":
        number = normalize_admin_number(value)
        if not number:
            await message.answer(
                "Введите номер в международном формате: +код страны и 7–14 остальных цифр. "
                "Или секретный номер: +111, +999, +0, +333, +666 — можно с цифрами после префикса "
                "(например, +0 000 0000)."
            )
            return
        async with aiosqlite.connect(DATABASE_PATH) as db:
            cur = await db.execute("SELECT 1 FROM numbers WHERE number=?", (number,))
            taken = await cur.fetchone()
        if taken:
            await message.answer("Этот номер уже занят. Введите другой.")
            return
        ADMIN_INPUT[actor_id] = ("newacct_stars", number)
        await message.answer("Сколько Stars на аккаунте? (целое число от 0 до 1000000000)")

    elif kind in ("newacct_stars", "newacct_grams"):
        try:
            amount = int(value)
        except ValueError:
            await message.answer("Введите целое число от 0 до 1000000000.")
            return
        if not 0 <= amount <= 1_000_000_000:
            await message.answer("Допустимый диапазон: 0–1000000000.")
            return
        if kind == "newacct_stars":
            ADMIN_INPUT[actor_id] = ("newacct_grams", (payload, amount))
            await message.answer("Сколько Gram на аккаунте? (целое число от 0 до 1000000000)")
            return
        number, stars = payload
        ADMIN_INPUT.pop(actor_id, None)
        try:
            account_id = await admin_create_account(number, int(stars), amount, actor_id=actor_id)
        except aiosqlite.IntegrityError:
            await message.answer("Не удалось создать аккаунт: номер уже занят.")
            return
        await message.answer(f"Аккаунт создан: {number}, Stars {stars}, Gram {amount}.")
        card = await admin_account_card(account_id)
        if card:
            await message.answer(card[0], reply_markup=card[1])

    elif kind == "newuname_name":
        username = value.lstrip("@").lower()
        if not USERNAME_RE.fullmatch(username):
            await message.answer("Юзернейм: от 2 до 32 символов, латиница, цифры и _, первый символ — буква. Попробуйте ещё раз.")
            return
        async with aiosqlite.connect(DATABASE_PATH) as db:
            cur = await db.execute(
                "SELECT 1 FROM channels WHERE username=? UNION ALL SELECT 1 FROM accounts WHERE lower(username)=?",
                (username, username),
            )
            taken = await cur.fetchone()
        if taken:
            await message.answer("Этот юзернейм уже занят. Введите другой.")
            return
        ADMIN_INPUT[actor_id] = ("newuname_owner", username)
        await message.answer("Введите Telegram ID или номер аккаунта, на котором создать канал с этим юзернеймом.")

    elif kind == "newuname_owner":
        owner_id = await find_account_id(value)
        if owner_id is None:
            await message.answer("Аккаунт не найден. Введите Telegram ID или номер аккаунта ещё раз.")
            return
        ADMIN_INPUT.pop(actor_id, None)
        try:
            channel_id = await admin_create_username_channel(str(payload), owner_id, actor_id=actor_id)
        except ValueError:
            await message.answer("Этот юзернейм уже занят.")
            return
        await message.answer(f"Готово: на аккаунте {owner_id} создан канал @{payload}.")
        card = await admin_channel_card(channel_id)
        if card:
            await message.answer(card[0], reply_markup=card[1])

    elif kind == "transfer_serial":
        user_id = int(payload)
        async with aiosqlite.connect(DATABASE_PATH) as db:
            cur = await db.execute("SELECT serial_number,gift_name FROM user_gifts WHERE serial_number=? AND owner_telegram_id=?", (value,user_id))
            gift = await cur.fetchone()
        if not gift:
            await message.answer("Подарок с таким серийным номером не найден в инвентаре указанного аккаунта.")
            return
        ADMIN_INPUT[actor_id] = ("transfer_target", (user_id, gift[0], gift[1]))
        await message.answer("Введите Telegram ID аккаунта-получателя.")
    elif kind == "transfer_target":
        try:
            target_id = int(value)
        except ValueError:
            await message.answer("Telegram ID должен быть числом.")
            return
        from_id, serial, gift_name = payload
        now = int(time.time())
        async with aiosqlite.connect(DATABASE_PATH) as db:
            await db.execute("BEGIN IMMEDIATE")
            cur = await db.execute("SELECT 1 FROM accounts WHERE telegram_id=?", (target_id,))
            target = await cur.fetchone()
            cur = await db.execute("SELECT 1 FROM user_gifts WHERE serial_number=? AND owner_telegram_id=?", (serial,from_id))
            owned = await cur.fetchone()
            if not target or not owned:
                await db.rollback()
                await message.answer("Передача отменена: получатель не найден или владение подарком изменилось.")
                return
            await db.execute("UPDATE user_gifts SET owner_telegram_id=? WHERE serial_number=?", (target_id,serial))
            await db.execute("INSERT INTO gift_transactions(event_type,serial_number,gift_name,from_telegram_id,to_telegram_id,created_at) VALUES('admin_transfer',?,?,?,?,?)",
                (serial,gift_name,from_id,target_id,now))
            await db.execute("INSERT INTO admin_logs(admin_id,action,target,details,created_at) VALUES(?,?,?,?,?)",
                (actor_id,"gift_transfer",serial,f"{from_id}->{target_id}; {gift_name}",now))
            await db.commit()
        ADMIN_INPUT.pop(actor_id, None)
        await message.answer(f"Подарок {serial} передан аккаунту {target_id}.")

    elif kind in ("edit_gift_price", "edit_gift_supply"):
        try:
            number = int(value)
        except ValueError:
            await message.answer("Введите целое число.")
            return
        max_value = 1_000_000_000 if kind == "edit_gift_price" else 1_000_000
        if not 0 <= number <= max_value:
            await message.answer(f"Допустимый диапазон: 0–{max_value}.")
            return
        gift_id = int(payload)
        column = "price_grams" if kind == "edit_gift_price" else "supply"
        async with aiosqlite.connect(DATABASE_PATH) as db:
            cur = await db.execute(
                f"UPDATE gift_catalog SET {column}=? WHERE id=?",
                (number, gift_id),
            )
            await db.commit()
        if cur.rowcount == 0:
            ADMIN_INPUT.pop(actor_id, None)
            await message.answer("Подарок не найден.")
            return
        ADMIN_INPUT.pop(actor_id, None)
        await admin_log("gift_update_price" if kind == "edit_gift_price" else "gift_update_supply",
                        str(gift_id), f"{column}={number}", actor_id=actor_id)
        card = await admin_gift_card(gift_id)
        await message.answer(card[0], reply_markup=card[1]) if card else await message.answer("Подарок обновлён.")
    elif kind == "auction_start_bid":
        try:
            amount = int(value)
        except ValueError:
            await message.answer("Введите целое число Stars больше нуля.")
            return
        if not 1 <= amount <= 1_000_000_000:
            await message.answer("Стартовая ставка должна быть от 1 до 1000000000 Stars.")
            return
        payload["starting_bid"] = amount
        ADMIN_INPUT[actor_id] = ("auction_duration", payload)
        await message.answer("Введите длительность аукциона в минутах (1–10080).")
    elif kind == "auction_duration":
        try:
            minutes = int(value)
        except ValueError:
            await message.answer("Введите целое количество минут.")
            return
        if not 1 <= minutes <= 10080:
            await message.answer("Длительность должна быть от 1 до 10080 минут.")
            return
        now = int(time.time())
        gift_id = int(payload["gift_id"])
        async with aiosqlite.connect(DATABASE_PATH) as db:
            await db.execute("BEGIN IMMEDIATE")
            cur = await db.execute(
                "SELECT name,supply FROM gift_catalog WHERE id=?",
                (gift_id,),
            )
            gift = await cur.fetchone()
            if not gift or int(gift[1]) < 1:
                await db.rollback()
                ADMIN_INPUT.pop(actor_id, None)
                await message.answer("Подарок закончился. Выберите другой подарок.")
                return
            cur = await db.execute(
                "UPDATE gift_catalog SET supply=supply-1 WHERE id=? AND supply>0",
                (gift_id,),
            )
            if cur.rowcount != 1:
                await db.rollback()
                ADMIN_INPUT.pop(actor_id, None)
                await message.answer("Не удалось зарезервировать подарок.")
                return
            cur = await db.execute(
                """INSERT INTO gift_auctions
                   (gift_id,gift_name,starting_bid,current_bid,status,starts_at,ends_at,
                    created_by,created_at)
                   VALUES(?,?,?,0,'active',?,?,?,?)""",
                (
                    gift_id,
                    str(gift[0]),
                    int(payload["starting_bid"]),
                    now,
                    now + minutes * 60,
                    actor_id,
                    now,                ),
            )
            auction_id = int(cur.lastrowid)
            await db.execute(
                "INSERT INTO admin_logs(admin_id,action,target,details,created_at) VALUES(?,?,?,?,?)",
                (
                    actor_id,
                    "auction_create",
                    str(auction_id),
                    f"{gift[0]}; starting_bid={payload['starting_bid']}; duration_minutes={minutes}",
                    now,
                ),
            )
            await db.commit()
        ADMIN_INPUT.pop(actor_id, None)
        await message.answer(
            f"Создан системный аукцион #{auction_id}: {gift[0]}. "
            f"Старт: {payload['starting_bid']} Stars. Длительность: {minutes} мин.",
            reply_markup=admin_keyboard([[("Открыть аукционы", "wgadm:auctions")]]),
        )
    elif kind == "gift_name":
        if not value or len(value) > 80:
            await message.answer("Название должно содержать 1–80 символов.")
            return
        payload["name"] = value
        ADMIN_INPUT[actor_id] = ("gift_price", payload)
        await message.answer("Введите стоимость в Gram (целое число от 0).")
    elif kind == "gift_price":
        try:
            price = int(value)
        except ValueError:
            await message.answer("Введите целое неотрицательное число.")
            return
        if not 0 <= price <= 1_000_000_000:
            await message.answer("Стоимость должна быть от 0 до 1000000000.")
            return
        payload["price"] = price
        ADMIN_INPUT[actor_id] = ("gift_supply", payload)
        await message.answer("Введите количество экземпляров.")
    elif kind == "gift_supply":
        try:
            supply = int(value)
        except ValueError:
            await message.answer("Введите целое неотрицательное число.")
            return
        if not 0 <= supply <= 1_000_000:
            await message.answer("Количество должно быть от 0 до 1000000.")
            return
        try:
            async with aiosqlite.connect(DATABASE_PATH) as db:
                cur = await db.execute("INSERT INTO gift_catalog(name,price_grams,supply,created_at) VALUES(?,?,?,?)",
                    (payload["name"],payload["price"],supply,int(time.time())))
                await db.commit()
                gift_id = cur.lastrowid
        except aiosqlite.IntegrityError:
            ADMIN_INPUT.pop(actor_id, None)
            await message.answer("Подарок с таким названием уже существует.")
            return
        ADMIN_INPUT.pop(actor_id, None)
        await admin_log("gift_create",str(gift_id),f"{payload['name']}; price={payload['price']}; supply={supply}", actor_id=actor_id)
        await message.answer(f"Подарок добавлен: {payload['name']} · {payload['price']} Gram · остаток {supply}.",
            reply_markup=admin_keyboard([[("Открыть каталог", "wgadm:gifts")]]))

class NumberResolveRequest(BaseModel):
    number: str = Field(min_length=2, max_length=16)


class AuthCodeRequest(BaseModel):
    number: str = Field(min_length=2, max_length=16)


class CodeVerifyRequest(BaseModel):
    number: str = Field(min_length=2, max_length=16)
    code: str = Field(pattern=r"^\d{6}$")


def verify_internal_token(value: str | None) -> None:
    if not INTERNAL_API_TOKEN:
        raise HTTPException(status_code=503, detail="Internal API token is not configured")
    if value is None or not secrets.compare_digest(value, INTERNAL_API_TOKEN):
        raise HTTPException(status_code=401, detail="Unauthorized")


@app.post("/v1/otp/deliveries")
async def receive_telesrv_otp(request: Request) -> dict[str, Any]:
    """Deliver a telesrv-owned six-digit login code through AuthWaysGram_bot."""
    media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if media_type != "application/json":
        raise HTTPException(status_code=415, detail="Content-Type must be application/json")

    try:
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > MAX_BODY_BYTES:
                raise HTTPException(413, detail={"error_code": "REQUEST_TOO_LARGE",
                                                 "message": "Request body is too large"})
            body.extend(chunk)
        delivery = parse_telesrv_delivery(
            bytes(body),
            request.headers,
            TELESRV_OTP_WEBHOOK_SECRET,
        )
    except OtpWebhookError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"error_code": exc.error_code, "message": str(exc)},
        ) from exc

    if bot is None:
        raise HTTPException(status_code=503, detail="AuthWaysGram_bot is not ready")

    owner = await store.resolve_number(delivery.number)
    if not owner:
        raise HTTPException(status_code=404, detail="WaysGram virtual number is not assigned")
    if not owner.get("verified"):
        raise HTTPException(status_code=403, detail="AuthWaysGram_bot verification is required")
    telegram_id = int(owner["telegram_id"])
    if await account_is_banned(telegram_id):
        raise HTTPException(status_code=403, detail="WaysGram account is suspended")

    # Persist an idempotency receipt before delivery. A failed notification or
    # a transient rate limit must remain retryable with the same delivery_id.
    async with aiosqlite.connect(DATABASE_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        await db.execute(
            "DELETE FROM otp_webhook_receipts WHERE expires_at < ?",
            (int(time.time()),),
        )
        cur = await db.execute(
            "SELECT payload_sha256,status,message_id FROM otp_webhook_receipts WHERE delivery_id=?",
            (delivery.delivery_id,),
        )
        existing = await cur.fetchone()
        if existing:
            await db.commit()
            old_fingerprint, old_status, old_message_id = existing
            if str(old_fingerprint) != delivery.payload_sha256:
                raise HTTPException(status_code=409, detail="Delivery ID was reused with another payload")
            if old_status == "delivered":
                return {
                    "accepted": True,
                    "message_id": str(old_message_id),
                    "duplicate": True,
                }
            if old_status not in {"pending", "failed", "code_stored"}:
                raise HTTPException(
                    status_code=409,
                    detail={"error_code": "DELIVERY_ALREADY_PROCESSED", "status": str(old_status)},
                )
        else:
            await db.execute(
                """INSERT INTO otp_webhook_receipts
                   (delivery_id,payload_sha256,number,status,message_id,expires_at,created_at)
                   VALUES(?,?,?,'pending','',?,?)""",
                (
                    delivery.delivery_id,
                    delivery.payload_sha256,
                    delivery.number,
                    delivery.expires_at,
                    int(time.time()),
                ),
            )
            await db.commit()

    # A retry after a process interruption may arrive after save_code committed
    # but before the receipt status changed. Reuse the active identical OTP
    # instead of attempting a second write (which the per-number cooldown blocks).
    latest_code = await store.latest_code(delivery.number)
    code_already_stored = bool(
        latest_code
        and latest_code[0] == delivery.code
        and latest_code[1] > 0
    )
    if not code_already_stored:
        if not await store.save_code(delivery.number, delivery.code, delivery.expires_in,
                                     expected_owner=int(owner["owner_telegram_id"])):
            async with aiosqlite.connect(DATABASE_PATH) as db:
                await db.execute(
                    """UPDATE otp_webhook_receipts SET status='failed'
                       WHERE delivery_id=? AND status IN ('pending','failed')""",
                    (delivery.delivery_id,),
                )
                await db.commit()
            raise HTTPException(
                status_code=429,
                detail={"error_code": "RECIPIENT_RATE_LIMITED", "retryable": True},
            )

    async with aiosqlite.connect(DATABASE_PATH) as db:
        await db.execute(
            """UPDATE otp_webhook_receipts SET status='code_stored'
               WHERE delivery_id=? AND status != 'delivered'""",
            (delivery.delivery_id,),
        )
        await db.commit()

    language = str(owner.get("language") or "en")
    minutes = max(1, (delivery.expires_in + 59) // 60)
    try:
        sent = await bot.send_message(
            chat_id=int(owner["chat_id"]),
            text=tr(language, "code_ready", code=delivery.code, minutes=minutes),
        )
    except Exception as exc:
        log.warning(
            "AuthWaysGram_bot OTP delivery failed (delivery_id=%s, error=%s)",
            delivery.delivery_id,
            type(exc).__name__,
        )
        # Keep status=code_stored so the same signed request can retry the
        # notification without rotating the OTP or tripping the send cooldown.
        raise HTTPException(
            status_code=502,
            detail={"error_code": "BOT_DELIVERY_FAILED", "retryable": True},
        ) from exc

    telegram_message_id = int(getattr(sent, "message_id", 0) or 0)
    message_id = f"authwaysgram:{telegram_message_id}" if telegram_message_id else (
        "authwaysgram:" + delivery.delivery_id[:48]
    )
    async with aiosqlite.connect(DATABASE_PATH) as db:
        await db.execute(
            "UPDATE otp_webhook_receipts SET status='delivered',message_id=? WHERE delivery_id=?",
            (message_id, delivery.delivery_id),
        )
        await db.commit()

    log.info("Delivered MTProto login code through AuthWaysGram_bot (delivery_id=%s)", delivery.delivery_id)
    return {"accepted": True, "message_id": message_id}


@app.get("/health")
async def health() -> dict[str, str]:
    # Keep the existing Android REST client's readiness contract.
    return {"status": "online", "service": "waysgram-authbot"}


@app.post("/internal/v1/telegram/gifts/sync")
async def sync_telegram_gifts_internal(
    x_internal_token: str | None = Header(default=None),
) -> dict[str, Any]:
    verify_internal_token(x_internal_token)
    if bot is None:
        raise HTTPException(status_code=503, detail="Telegram bot is not ready")
    try:
        if mtproto_gift_catalog is not None:
            result = await mtproto_gift_catalog.sync(DATABASE_PATH)
            await mtproto_gift_catalog.start_prefetch(DATABASE_PATH)
        else:
            result = await sync_telegram_gifts(DATABASE_PATH, bot)
    except Exception as exc:
        log.warning("Telegram gift catalog sync failed (%s)", type(exc).__name__)
        raise HTTPException(
            status_code=502,
            detail="Не удалось синхронизировать каталог подарков Telegram",
        ) from exc
    log.info("Synchronized %s Telegram gifts", result["gift_count"])
    return result


@app.post("/internal/v1/number/resolve")
async def resolve_number(
    payload: NumberResolveRequest,
    x_internal_token: str | None = Header(default=None),
) -> dict[str, Any]:
    verify_internal_token(x_internal_token)
    if not is_virtual_number(payload.number):
        raise HTTPException(status_code=422, detail="Invalid WaysGram number format")
    owner = await store.resolve_number(payload.number)
    if not owner:
        raise HTTPException(status_code=404, detail="Number is not assigned")
    if not owner.get("verified"):
        raise HTTPException(status_code=403, detail="Bot verification is required")
    if await account_is_banned(int(owner["telegram_id"])):
        raise HTTPException(status_code=403, detail="WaysGram account is suspended")
    return {"assigned": True, "telegram_user_id": owner["telegram_id"]}


@app.post("/internal/v1/auth-code/request")
async def request_auth_code(
    payload: AuthCodeRequest,
    x_internal_token: str | None = Header(default=None),
) -> dict[str, str]:
    verify_internal_token(x_internal_token)
    if not is_virtual_number(payload.number):
        raise HTTPException(status_code=422, detail="Invalid internal number format")
    owner = await store.resolve_number(payload.number)
    if not owner:
        raise HTTPException(status_code=404, detail="Number is not assigned")
    if not owner.get("verified"):
        raise HTTPException(status_code=403, detail="Bot verification is required")
    if await account_is_banned(int(owner["telegram_id"])):
        raise HTTPException(status_code=403, detail="WaysGram account is suspended")
    code = f"{secrets.randbelow(1_000_000):06d}"
    if not await store.save_code(payload.number, code, 300, expected_owner=int(owner["owner_telegram_id"])):
        raise HTTPException(status_code=429, detail="Code request is rate limited")
    if bot is None:
        raise HTTPException(status_code=503, detail="Bot is not ready")
    lang = str(owner.get("language") or "en")
    try:
        await bot.send_message(
            chat_id=int(owner["chat_id"]),
            text=tr(lang, "code_push"),
        )
    except Exception as exc:
        log.warning("Could not deliver WaysGram code (%s)", type(exc).__name__)
        raise HTTPException(status_code=502, detail="Could not deliver bot message") from exc
    return {"status": "delivered"}


@app.post("/internal/v1/auth-code/verify")
async def verify_auth_code(
    payload: CodeVerifyRequest,
    x_internal_token: str | None = Header(default=None),
) -> dict[str, bool]:
    verify_internal_token(x_internal_token)
    if not is_virtual_number(payload.number):
        raise HTTPException(status_code=422, detail="Invalid internal number format")
    owner = await store.resolve_number(payload.number)
    if not owner or not owner.get("verified") or await account_is_banned(int(owner["telegram_id"])):
        return {"valid": False}
    return {"valid": await store.verify_code(payload.number, payload.code)}


async def connect_gift_user_client(api_id: int, api_hash: str, session_string: str) -> Any | None:
    """Connect a pre-authorized, operator-provided user session without interactive login.

    This identity can access the whole Telegram account: never log its session or identity.
    A failed optional connection must not take the bot and the rest of the API offline.
    """
    if not session_string:
        return None
    client = None
    try:
        from telethon import TelegramClient
        from telethon.sessions import StringSession

        client = TelegramClient(StringSession(session_string), api_id, api_hash)
        await client.connect()
        if not await client.is_user_authorized():
            raise RuntimeError("Gift user session is not authorized")
        identity = await client.get_me()
        if identity is None or getattr(identity, "bot", False):
            raise RuntimeError("Gift attribute session is not a user account")
        log.info("Gift attribute user session connected")
        return client
    except Exception as exc:
        log.warning("Gift attribute user session unavailable (%s)", type(exc).__name__)
        if client is not None:
            try:
                await client.disconnect()
            except Exception:
                pass
        return None


async def main() -> None:
    global bot, mtproto_client, mtproto_gift_user_client, mtproto_gift_catalog
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN environment variable is required")
    if not OTP_FERNET_KEY:
        raise RuntimeError(
            "OTP_FERNET_KEY is missing. Generate it with "
            "`python -c \"from cryptography.fernet import Fernet; "
            "print(Fernet.generate_key().decode())` and add it to the "
            "hosting environment variables. Keep the same key across restarts."
        )
    store.configure_otp_encryption(OTP_FERNET_KEY)
    await store.init()
    await init_admin_storage()
    await init_messenger_storage(DATABASE_PATH)
    await ensure_system_account()
    bot = Bot(token=BOT_TOKEN)
    if TELEGRAM_API_ID > 0 and TELEGRAM_API_HASH:
        try:
            from telethon import TelegramClient

            DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)
            session_base = DATABASE_PATH.parent / "waysgram_mtproto"
            mtproto_client = TelegramClient(
                str(session_base),
                TELEGRAM_API_ID,
                TELEGRAM_API_HASH,
            )
            await mtproto_client.start(bot_token=BOT_TOKEN)
            identity = await mtproto_client.get_me()
            if identity is None or not bool(getattr(identity, "bot", False)):
                raise RuntimeError("MTProto identity is not an authorized bot")
            session_file = Path(str(session_base) + ".session")
            if session_file.exists():
                os.chmod(session_file, 0o600)
            mtproto_gift_user_client = await connect_gift_user_client(
                TELEGRAM_API_ID, TELEGRAM_API_HASH,
                os.getenv("WAYSGRAM_GIFT_USER_SESSION", "").strip(),
            )
            if mtproto_gift_user_client is None:
                log.warning(
                    "Gift upgrade models need an authorized user session; "
                    "Telegram rejects upgrade attribute requests from bots"
                )
            mtproto_gift_catalog = TelegramMTProtoGiftCatalog(
                mtproto_client, DATABASE_PATH, attribute_client=mtproto_gift_user_client
            )
            sync_result = await mtproto_gift_catalog.sync(DATABASE_PATH)
            log.info(
                "Loaded %s Telegram gifts through MTProto",
                sync_result["gift_count"],
            )
            # The whole catalogue is downloaded ahead of time, so the shop and the
            # "My gifts" grid open with artwork instead of waiting for Telegram.
            await mtproto_gift_catalog.start_prefetch(DATABASE_PATH)
        except Exception as exc:
            log.warning("MTProto gift catalog unavailable (%s); using Bot API fallback", type(exc).__name__)
            mtproto_gift_catalog = None
            if mtproto_client is not None:
                try:
                    await mtproto_client.disconnect()
                except Exception:
                    pass
                mtproto_client = None
            if mtproto_gift_user_client is not None:
                try:
                    await mtproto_gift_user_client.disconnect()
                except Exception:
                    pass
                mtproto_gift_user_client = None
    elif TELEGRAM_API_ID or TELEGRAM_API_HASH:
        log.warning("Both TELEGRAM_API_ID and TELEGRAM_API_HASH are required for MTProto; using Bot API fallback")
    else:
        log.info("Telegram MTProto catalog is disabled; configure TELEGRAM_API_ID and TELEGRAM_API_HASH to enable it")

    try:
        if mtproto_gift_catalog is None:
            sync_result = await sync_telegram_gifts(DATABASE_PATH, bot)
            log.info("Loaded %s Telegram gifts through Bot API fallback", sync_result["gift_count"])
    except Exception as exc:
        # Keep login and the rest of the API online if Telegram's catalog is temporarily unavailable.
        log.warning("Initial Telegram gift catalog sync failed (%s)", type(exc).__name__)
    dispatcher = Dispatcher()
    dispatcher.include_router(router)

    if not INTERNAL_API_TOKEN:
        log.warning("INTERNAL_API_TOKEN is not set; backend API endpoints will reject requests")

    config = uvicorn.Config(
        app,
        host=INTERNAL_API_HOST,
        port=INTERNAL_API_PORT,
        log_level=os.getenv("LOG_LEVEL", "info").lower(),
        access_log=False,
    )
    server = uvicorn.Server(config)
    try:
        await asyncio.gather(dispatcher.start_polling(bot), server.serve())
    finally:
        if mtproto_gift_user_client is not None:
            try:
                await mtproto_gift_user_client.disconnect()
            except Exception as exc:
                log.warning("Could not disconnect gift attribute client (%s)", type(exc).__name__)
        if mtproto_client is not None:
            try:
                await mtproto_client.disconnect()
            except Exception as exc:
                log.warning("Could not disconnect MTProto client (%s)", type(exc).__name__)
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        pass