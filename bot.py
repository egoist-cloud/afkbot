#!/usr/bin/env python3
"""Voice Keeper Multi — несколько бот-аккаунтов стоят в голосовых каналах 24/7.

Бот-аккаунт — приложение в Discord Developer Portal со своим токеном. Токен личного
аккаунта сюда не подходит: библиотека всегда отправляет `Authorization: Bot <token>`,
а Discord отклоняет такой заголовок для аккаунта (`Improper token`). Вход под аккаунтом
(self-bot) запрещён правилами Discord.

Команды в канале COMMAND_CHANNEL_ID (отвечает только первый бот из списка):
    !on     — все боты заходят в свои каналы и держатся там
    !off    — все выходят из каналов
    !panel  — статус: кто в сети и в каком канале

Команда удаляется после обработки (право «Управлять сообщениями»), вместо неё
на 5 секунд появляется подтверждение. Микрофон и звук выключены, ffmpeg не нужен.

Переменные окружения (см. .env.example):
    DISCORD_TOKENS      — токены ботов через запятую (или DISCORD_TOKEN / DISCORD_TOKEN_1..6)
    COMMAND_CHANNEL_ID  — канал, где пишутся команды
    VOICE_CHANNEL_IDS   — голосовые каналы через запятую (или VOICE_CHANNEL_ID)
    OWNER_IDS           — кому можно команды, через запятую (или OWNER_ID); пусто — всем
    COMMAND_GUILD_ID    — принимать команды только на этом сервере (необязательно)
    PORT                — Render передаёт сам; включает keep-alive HTTP-ответчик
    RENDER_EXTERNAL_URL — Render передаёт сам; раз в 10 минут бот пингует себя
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import signal
import sys
import threading
import time
import urllib.request
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import discord
from discord.ext import commands

# Боты ничего не говорят и не слушают.
SELF_MUTE = True
SELF_DEAF = True

# Возврат в канал: 3 секунды, потом пауза удваивается до минуты.
REJOIN_MIN = 3
REJOIN_MAX = 60

# Сколько висит подтверждение команды, чтобы не засорять канал.
CONFIRM_TTL = 5
PANEL_TTL = 30

# Вход в Discord: три попытки на один токен.
LOGIN_TRIES = 3
LOGIN_PAUSE = (5, 10)

STATE_FILE = Path(__file__).with_name("state.json")

log = logging.getLogger("voice-keeper")


# ────────────────────────────── настройки ──────────────────────────────

def load_dotenv() -> None:
    """Читает .env рядом с bot.py. Заданные переменные не перекрывает.

    Нужно для локального запуска: `python bot.py` не читает .env сам.
    """
    path = Path(__file__).with_name(".env")
    try:
        lines = path.read_text("utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip().removeprefix("export ").strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


def _env(name: str) -> str:
    return (os.getenv(name) or "").strip()


def _env_list(name: str) -> list[str]:
    raw = _env(name)
    if not raw:
        return []
    return [part.strip() for part in raw.replace(";", ",").split(",") if part.strip()]


def normalize_token(raw: str) -> str:
    """Убирает то, что часто попадает в переменную вместе с токеном."""
    token = raw.strip()
    if len(token) >= 2 and token[0] == token[-1] and token[0] in "\"'":
        token = token[1:-1].strip()  # значение скопировали вместе с кавычками
    if token[:4].lower() == "bot ":
        token = token[4:].strip()  # префикс из заголовка Authorization
    return "".join(token.split())  # убираем переносы строк и пробелы внутри


def diagnose_token(token: str) -> str | None:
    """Возвращает подсказку, если значение не похоже на токен бота."""
    if token.isdigit():
        return "это Application ID (только цифры), а нужен токен со вкладки Bot"
    if token.count(".") != 2:
        return (
            "у токена бота три части через две точки (xxx.yyy.zzz), "
            f"а здесь точек: {token.count('.')} — вероятно, скопирован Client Secret"
        )
    if len(token) < 50:
        return f"токен слишком короткий ({len(token)} символов вместо ~70) — скопирован не полностью"
    return None


def token_fingerprint(token: str) -> str:
    """Короткий отпечаток токена для сравнения. Сам токен в лог не попадает."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:12]


def _snowflake(name: str, value: str) -> int:
    # Discord id — 17–20 цифр. Название канала или ссылка сюда не подходят.
    if not (value.isdigit() and 17 <= len(value) <= 20):
        raise SystemExit(f"✖ {name} пуст или это не id канала/пользователя (id — 17–20 цифр).")
    return int(value)


@dataclass(frozen=True)
class Config:
    tokens: tuple[str, ...]
    command_channel: int
    voice_channels: tuple[int, ...]
    owners: frozenset[int] = frozenset()
    command_guild: int | None = None


def collect_tokens() -> tuple[str, ...]:
    """Собирает токены из DISCORD_TOKENS, DISCORD_TOKEN или DISCORD_TOKEN_1..6."""
    raw: list[str] = _env_list("DISCORD_TOKENS")
    if not raw:
        single = _env("DISCORD_TOKEN")
        if single:
            raw = [single]
    if not raw:
        raw = [value for value in (_env(f"DISCORD_TOKEN_{i}") for i in range(1, 7)) if value]

    tokens: list[str] = []
    for index, item in enumerate(raw, start=1):
        token = normalize_token(item)
        problem = diagnose_token(token)
        if problem is not None:
            log.warning("✖ токен #%d пропущен: %s", index, problem)
            continue
        if token in tokens:
            log.warning("✖ токен #%d повторяет предыдущий — пропущен", index)
            continue
        tokens.append(token)

    if not tokens:
        raise SystemExit(
            "✖ Нет ни одного токена бота.\n"
            "  Задайте DISCORD_TOKENS (через запятую) или DISCORD_TOKEN.\n"
            "  На Render: Environment → Add Environment Variable → DISCORD_TOKENS."
        )
    return tuple(tokens)


def read_config() -> Config:
    tokens = collect_tokens()
    command_channel = _snowflake("COMMAND_CHANNEL_ID", _env("COMMAND_CHANNEL_ID"))

    voice_raw = _env_list("VOICE_CHANNEL_IDS") or ([_env("VOICE_CHANNEL_ID")] if _env("VOICE_CHANNEL_ID") else [])
    voice_channels = tuple(_snowflake("VOICE_CHANNEL_IDS (или VOICE_CHANNEL_ID)", item) for item in voice_raw)
    if not voice_channels:
        raise SystemExit("✖ Не задан VOICE_CHANNEL_IDS (или VOICE_CHANNEL_ID).")

    owner_raw = _env_list("OWNER_IDS") or _env_list("OWNER_ID") or _env_list("ALLOWED_USER_IDS")
    owners = frozenset(_snowflake("OWNER_IDS (или OWNER_ID)", item) for item in owner_raw)

    guild_raw = _env("COMMAND_GUILD_ID")
    command_guild = _snowflake("COMMAND_GUILD_ID", guild_raw) if guild_raw else None

    for index, token in enumerate(tokens, start=1):
        log.info(
            "токен #%d: %d символов, отпечаток %s",
            index,
            len(token),
            token_fingerprint(token),
        )
    return Config(tokens, command_channel, voice_channels, owners, command_guild)


# ─────────────────────────── состояние на диске ───────────────────────────

def load_state() -> bool:
    try:
        return bool(json.loads(STATE_FILE.read_text("utf-8")).get("on"))
    except (OSError, ValueError):
        return False  # файла нет или он битый — считаем, что выключено


def save_state(on: bool) -> None:
    payload = {"on": on, "savedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    try:
        STATE_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", "utf-8")
    except OSError as exc:
        log.warning("✖ не смог сохранить состояние: %s", exc)


class Runtime:
    """Общее состояние всех ботов: включено или нет."""

    def __init__(self) -> None:
        self.enabled = load_state()
        self.stopping = False

    def set_enabled(self, value: bool, reason: str) -> bool:
        if self.enabled == value:
            log.info("= уже %s (%s)", "включено" if value else "выключено", reason)
            return False
        self.enabled = value
        save_state(value)
        log.info("%s (%s)", "▶ включено" if value else "⏸ выключено", reason)
        return True


# ─────────────────────── keep-alive для Render ───────────────────────

def start_web_keepalive() -> None:
    """Render ждёт открытый PORT у Web Service. Локально PORT нет — сервер не поднимается."""
    port = _env("PORT")
    if not (port.isdigit() and 0 < int(port) < 65536):
        return

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 — имя требует BaseHTTPRequestHandler
            body = b"voice-keeper alive\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):  # noqa: D401 — глушим шум в логах
            return

    try:
        server = HTTPServer(("0.0.0.0", int(port)), Handler)  # noqa: S104 — нужен Render
    except OSError as exc:
        log.warning("✖ не смог занять порт %s: %s", port, exc)
        return

    threading.Thread(target=server.serve_forever, name="keepalive", daemon=True).start()
    log.info("keep-alive HTTP слушает порт %s", port)


# ────────────────────────────── бот ──────────────────────────────

class KeeperClient(commands.Bot):
    """Один бот: держит голосовые каналы и слушает команды."""

    def __init__(
        self,
        config: Config,
        runtime: Runtime,
        slots: list["Slot"],
        index: int,
        reply_bot: bool,
    ) -> None:
        intents = discord.Intents.default()
        intents.message_content = True  # привилегированный intent, включается в кабинете
        super().__init__(command_prefix="!", intents=intents, help_command=None)

        self.config = config
        self.runtime = runtime
        self.slots = slots
        self.index = index
        self.reply_bot = reply_bot  # отвечает в чат только первый бот, чтобы не спамить
        self.targets = list(config.voice_channels)
        self.keeper_task: asyncio.Task | None = None

        # В discord.py 2.x методы-команды класса сами не регистрируются, а
        # привязанный метод в commands.Command не годится — оборачиваем в функцию.
        async def on_cmd(ctx: commands.Context) -> None:
            await self.command_on(ctx)

        async def off_cmd(ctx: commands.Context) -> None:
            await self.command_off(ctx)

        async def panel_cmd(ctx: commands.Context) -> None:
            await self.command_panel(ctx)

        self.add_command(commands.Command(on_cmd, name="on"))
        self.add_command(commands.Command(off_cmd, name="off"))
        self.add_command(commands.Command(panel_cmd, name="panel"))

    # ── голос ──

    async def ensure_voice(self) -> list[str]:
        """Ставит бота в каждый канал из списка. Возвращает список проблем."""
        problems: list[str] = []
        used_guilds: set[int] = set()

        for target in list(self.targets):
            channel = self.get_channel(target)
            if channel is None:
                try:
                    channel = await self.fetch_channel(target)
                except (discord.NotFound, discord.Forbidden, discord.HTTPException) as exc:
                    problems.append(f"канал {target}: {exc}")
                    continue

            if not isinstance(channel, discord.VoiceChannel):
                problems.append(f"канал {target} не голосовой (или бот не на сервере)")
                continue

            guild = channel.guild
            if guild.id in used_guilds:
                continue  # в одном сервере бот может быть только в одном канале

            used_guilds.add(guild.id)
            if not channel.permissions_for(guild.me).connect:
                problems.append(f"нет права «Подключаться» в «{channel.name}»")
                continue

            voice = guild.voice_client
            if voice is not None and voice.is_connected() and voice.channel and voice.channel.id == channel.id:
                continue

            if voice is not None:
                try:
                    await voice.disconnect(force=True)
                except Exception as exc:  # noqa: BLE001
                    log.warning("✖ %s: не смог закрыть старое соединение: %s", guild.name, exc)

            try:
                await channel.connect(self_deaf=SELF_DEAF, self_mute=SELF_MUTE, timeout=30.0, reconnect=True)
                log.info("✔ бот #%d стоит в «%s» / «%s»", self.index + 1, guild.name, channel.name)
            except Exception as exc:  # noqa: BLE001 — любая причина значит «пробуем снова»
                problems.append(f"«{channel.name}»: {exc}")

        return problems

    async def keeper_loop(self) -> None:
        """Держит бота в каналах: вход, возврат после обрыва/кика, выход по !off."""
        backoff = REJOIN_MIN

        while not self.is_closed() and not self.runtime.stopping:
            if not self.runtime.enabled:
                backoff = REJOIN_MIN
                for voice in list(self.voice_clients):
                    try:
                        await voice.disconnect(force=True)
                    except Exception:  # noqa: BLE001
                        pass
                await asyncio.sleep(1)
                continue

            problems = await self.ensure_voice()
            if problems:
                for problem in problems:
                    log.warning("↻ бот #%d: %s — вернусь через %d с", self.index + 1, problem, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, REJOIN_MAX)
            else:
                backoff = REJOIN_MIN
                await asyncio.sleep(5)

    # ── команды ──

    async def allowed(self, ctx: commands.Context) -> bool:
        if ctx.author.bot:
            return False
        if ctx.channel.id != self.config.command_channel:
            return False
        if self.config.command_guild is not None:
            guild = getattr(ctx, "guild", None)
            if guild is None or guild.id != self.config.command_guild:
                return False
        if self.config.owners and ctx.author.id not in self.config.owners:
            return False
        return True

    def channels_text(self) -> str:
        return ", ".join(f"<#{channel_id}>" for channel_id in self.config.voice_channels)

    async def respond(self, ctx: commands.Context, text: str, ttl: int = CONFIRM_TTL) -> None:
        """Удаляет команду и показывает ответ на несколько секунд. Отвечает только первый бот."""
        if not self.reply_bot:
            return

        try:
            await ctx.message.delete()
        except discord.HTTPException as exc:
            log.warning("✖ не смог удалить команду (нужно право «Управлять сообщениями»): %s", exc.text)

        try:
            message = await ctx.channel.send(text)
        except discord.HTTPException as exc:
            log.warning("✖ не смог ответить в канал: %s", exc.text)
            return

        async def remove_later() -> None:
            await asyncio.sleep(ttl)
            try:
                await message.delete()
            except discord.HTTPException:
                pass

        asyncio.create_task(remove_later())

    async def command_on(self, ctx: commands.Context) -> None:
        if not await self.allowed(ctx):
            return
        changed = self.runtime.set_enabled(True, f"!on от {ctx.author}")
        await self.respond(
            ctx,
            f"🟢 Захожу в {self.channels_text()} и остаюсь там до `!off`."
            if changed
            else f"🟢 Уже сижу в {self.channels_text()}.",
        )

    async def command_off(self, ctx: commands.Context) -> None:
        if not await self.allowed(ctx):
            return
        changed = self.runtime.set_enabled(False, f"!off от {ctx.author}")
        await self.respond(ctx, "🔴 Вышел из каналов." if changed else "🔴 Уже выключено.")

    async def command_panel(self, ctx: commands.Context) -> None:
        if not await self.allowed(ctx) or not self.reply_bot:
            return
        lines = [f"📊 Ботов: {len(self.slots)} · режим: {'включён' if self.runtime.enabled else 'выключен'}"]
        lines.extend(slot.describe() for slot in self.slots)
        await self.respond(ctx, "\n".join(lines), ttl=PANEL_TTL)

    # ── события ──

    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        if self.user is None or member.id != self.user.id:
            return

        if after.channel is None:
            if before.channel is not None and self.runtime.enabled:
                log.info("бота #%d убрали из канала — keeper вернёт его", self.index + 1)
            return

        guild_id = after.channel.guild.id
        for position, channel_id in enumerate(self.targets):
            channel = self.get_channel(channel_id)
            if channel is None or channel.guild.id != guild_id:
                continue
            if channel_id != after.channel.id:
                self.targets[position] = after.channel.id
                log.info("→ бот #%d: канал сменён на %s, остаюсь там", self.index + 1, after.channel.name)
            return

    async def on_ready(self) -> None:
        log.info("бот #%d в сети: %s", self.index + 1, self.user)
        if self.keeper_task is not None:
            return  # переподключение гейтвея: состояние уже загружено

        log.info(
            "бот #%d: команды в %s · войсы %s",
            self.index + 1,
            self.config.command_channel,
            ", ".join(str(channel_id) for channel_id in self.config.voice_channels),
        )
        if self.runtime.enabled:
            log.info("бот #%d: режим включён — захожу в каналы", self.index + 1)
        else:
            log.info("бот #%d: режим выключен — жду !on", self.index + 1)

        self.keeper_task = asyncio.create_task(self.keeper_loop())
        if self.reply_bot:  # один self-ping на весь сервис
            asyncio.create_task(self.self_ping_loop())

    # ── Render ──

    async def self_ping_loop(self) -> None:
        """Пинг своего публичного адреса, чтобы бесплатный Web Service не засыпал."""
        url = _env("RENDER_EXTERNAL_URL")
        if not url:
            return
        while not self.is_closed():
            await asyncio.sleep(600)
            try:
                await asyncio.to_thread(lambda: urllib.request.urlopen(url, timeout=20).read())
                log.debug("self-ping %s", url)
            except Exception as exc:  # noqa: BLE001
                log.warning("self-ping не удался: %s", exc)


class Slot:
    """Один токен из списка: держит свой клиент и перезапускает вход."""

    def __init__(self, token: str, index: int, config: Config, runtime: Runtime, slots: list["Slot"]) -> None:
        self.token = token
        self.index = index
        self.config = config
        self.runtime = runtime
        self.slots = slots
        self.reply_bot = index == 0
        self.client: KeeperClient | None = None
        self.failed = False

    def describe(self) -> str:
        client = self.client
        if client is None or client.user is None:
            return f"• #{self.index + 1}: не в сети"
        if self.failed:
            return f"• #{self.index + 1}: токен не принят"
        places = [voice.channel.name for voice in client.voice_clients if voice.is_connected() and voice.channel]
        return f"• #{self.index + 1} {client.user}: " + (", ".join(places) if places else "не в голосе")

    async def drop_client(self) -> None:
        """Закрывает клиент после неудачного входа, чтобы aiohttp не ругался на сессию."""
        client = self.client
        if client is None:
            return
        try:
            await client.close()
        except Exception:  # noqa: BLE001
            pass

    async def run(self) -> None:
        for attempt in range(1, LOGIN_TRIES + 1):
            client = KeeperClient(self.config, self.runtime, self.slots, self.index, self.reply_bot)
            self.client = client
            try:
                await client.start(self.token)
                return  # штатная остановка
            except discord.LoginFailure as exc:
                log.error(
                    "✖ бот #%d: Discord не принял токен: %s (попытка %d из %d)",
                    self.index + 1,
                    exc,
                    attempt,
                    LOGIN_TRIES,
                )
                await self.drop_client()
                if self.runtime.stopping:
                    return
                if attempt < LOGIN_TRIES:
                    pause = LOGIN_PAUSE[min(attempt - 1, len(LOGIN_PAUSE) - 1)]
                    log.error("  повтор через %d с", pause)
                    await asyncio.sleep(pause)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — сеть и прочее: пробуем снова
                log.error("✖ бот #%d: ошибка соединения: %s", self.index + 1, exc)
                await self.drop_client()
                if self.runtime.stopping:
                    return
                await asyncio.sleep(30)

        self.failed = True
        log.error("✖ бот #%d: токен недействителен.", self.index + 1)
        log.error("  1. Developer Portal → Bot → Reset Token → Copy (старый токен мог быть отозван).")
        log.error("  2. Render → Environment → DISCORD_TOKENS: вставьте токен целиком, без кавычек.")
        log.error("  3. Save Changes и дождитесь нового деплоя.")


async def main() -> int:
    config = read_config()
    runtime = Runtime()
    slots: list[Slot] = []
    for index, token in enumerate(config.tokens):
        slots.append(Slot(token, index, config, runtime, slots))

    log.info(
        "ботов: %d, войсов: %d, режим: %s",
        len(slots),
        len(config.voice_channels),
        "включён" if runtime.enabled else "выключен",
    )

    loop = asyncio.get_running_loop()

    def stop(*_args) -> None:
        if runtime.stopping:
            return
        runtime.stopping = True
        log.info("⏻ остановка — выхожу из каналов")
        for slot in slots:
            if slot.client is not None:
                asyncio.run_coroutine_threadsafe(slot.client.close(), loop)

    try:
        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
    except (ValueError, OSError, AttributeError):
        pass  # не главный поток или сигнала нет — не критично

    await asyncio.gather(*(slot.run() for slot in slots), return_exceptions=True)
    return 1 if slots and all(slot.failed for slot in slots) else 0


def run() -> None:
    load_dotenv()  # локально токен можно держать в .env
    logging.basicConfig(
        level=(_env("LOG_LEVEL") or "INFO").upper(),
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
    )
    logging.getLogger("discord").setLevel(logging.INFO)

    start_web_keepalive()  # порт открыт до входа, чтобы Render не счёл сервис упавшим
    try:
        code = asyncio.run(main())
    except KeyboardInterrupt:
        code = 0
    sys.exit(code)


if __name__ == "__main__":
    run()
