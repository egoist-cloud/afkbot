#!/usr/bin/env python3
"""Voice Keeper — бот сидит в голосовом канале 24/7.

Управление командами в чате (канал COMMAND_CHANNEL_ID):
    !on   — зайти в голосовой канал и держаться в нём, пока не выключат
    !off  — выйти из канала

Команда удаляется после обработки (нужно право «Управлять сообщениями»), вместо неё
на 5 секунд появляется подтверждение. Микрофон и звук выключены, музыка не нужна,
ffmpeg не требуется.

Это бот-аккаунт со своим токеном: у него своё имя и аватар, в списке участников он
помечен как БОТ. Токен личного аккаунта (self-bot) использовать нельзя — это нарушение
правил Discord и блокировка аккаунта.

Переменные окружения (см. .env.example):
    DISCORD_TOKEN       — токен бота (обязательно)
    COMMAND_CHANNEL_ID  — канал, где пишутся !on / !off (обязательно)
    VOICE_CHANNEL_ID    — голосовой канал, в котором сидеть (обязательно)
    OWNER_ID            — id пользователя, чьи команды слушаем (необязательно)
    PORT                — Render передаёт сам; включает keep-alive HTTP-ответчик
    RENDER_EXTERNAL_URL — Render передаёт сам; раз в 10 минут бот пингует себя,
                          чтобы бесплатный Web Service не засыпал
"""

from __future__ import annotations

import asyncio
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

# Бот ничего не говорит и не слушает.
SELF_MUTE = True
SELF_DEAF = True

# Возврат в канал: 3 секунды, потом пауза удваивается до минуты.
REJOIN_MIN = 3
REJOIN_MAX = 60

# Сколько висит подтверждение «включил/выключил», чтобы не засорять канал.
CONFIRM_TTL = 5

# Вход в Discord: три попытки, паузы между ними.
LOGIN_TRIES = 3
LOGIN_PAUSE = (5, 10)

STATE_FILE = Path(__file__).with_name("state.json")

log = logging.getLogger("voice-keeper")


# ────────────────────────────── настройки ──────────────────────────────

def _env(name: str) -> str:
    return (os.getenv(name) or "").strip()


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


def _snowflake(name: str, value: str) -> int:
    # Discord id — 17–20 цифр. Название канала или ссылка сюда не подходят.
    if not (value.isdigit() and 17 <= len(value) <= 20):
        raise SystemExit(f"✖ {name} пуст или это не id канала/пользователя (id — 17–20 цифр).")
    return int(value)


@dataclass(frozen=True)
class Config:
    token: str
    command_channel: int
    voice_channel: int
    owner: int | None = None


def read_config() -> Config:
    token = normalize_token(_env("DISCORD_TOKEN"))
    if not token:
        raise SystemExit(
            "✖ Не задан DISCORD_TOKEN.\n"
            "  Локально: скопируйте .env.example в .env и заполните.\n"
            "  На Render: Environment → Add Environment Variable → DISCORD_TOKEN."
        )

    problem = diagnose_token(token)
    if problem is not None:
        raise SystemExit(
            f"✖ DISCORD_TOKEN не похож на токен бота: {problem}.\n"
            "  Discord Developer Portal → ваше приложение → Bot → Reset Token → Copy.\n"
            "  Затем Render → Environment → DISCORD_TOKEN → вставьте новое значение без кавычек и пробелов."
        )

    owner_raw = _env("OWNER_ID")
    return Config(
        token=token,
        command_channel=_snowflake("COMMAND_CHANNEL_ID", _env("COMMAND_CHANNEL_ID")),
        voice_channel=_snowflake("VOICE_CHANNEL_ID", _env("VOICE_CHANNEL_ID")),
        owner=_snowflake("OWNER_ID", owner_raw) if owner_raw else None,
    )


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

class VoiceKeeper(commands.Bot):
    def __init__(self, config: Config) -> None:
        intents = discord.Intents.default()
        intents.message_content = True  # привилегированный intent, включается в кабинете
        super().__init__(command_prefix="!", intents=intents, help_command=None)
        self.config = config

        # Включается командой !on и переживает перезапуск через state.json.
        self.enabled = False
        self.target_channel_id = config.voice_channel
        self.keeper_task: asyncio.Task | None = None
        self._stopping = False

        # В discord.py 2.x методы-команды класса сами не регистрируются, а
        # привязанный метод в commands.Command не годится — оборачиваем в функцию.
        async def on_cmd(ctx: commands.Context) -> None:
            await self.command_on(ctx)

        async def off_cmd(ctx: commands.Context) -> None:
            await self.command_off(ctx)

        self.add_command(commands.Command(on_cmd, name="on"))
        self.add_command(commands.Command(off_cmd, name="off"))

    # ── голос ──

    async def join_once(self) -> None:
        """Одна попытка встать в канал. Причину неудачи отдаём исключением."""
        channel = self.get_channel(self.target_channel_id)
        if channel is None:
            channel = await self.fetch_channel(self.target_channel_id)

        if not isinstance(channel, discord.VoiceChannel):
            raise RuntimeError(
                f"канал {self.target_channel_id} не найден или это не голосовой канал "
                "(бот приглашён на сервер?)"
            )

        permissions = channel.permissions_for(channel.guild.me)
        if not permissions.connect:
            raise RuntimeError(f"нет права «Подключаться» в канале «{channel.name}»")

        await channel.connect(
            self_deaf=SELF_DEAF,
            self_mute=SELF_MUTE,
            timeout=30.0,
            reconnect=True,
        )
        log.info("✔ сижу в «%s» на сервере «%s» — держу", channel.name, channel.guild.name)

    async def keeper_loop(self) -> None:
        """Держит бота в канале: вход, возврат после обрыва/кика, выход по !off."""
        backoff = REJOIN_MIN

        while not self.is_closed():
            voice = self.voice_clients[0] if self.voice_clients else None

            if not self.enabled:
                backoff = REJOIN_MIN
                if voice is not None:
                    log.info("⏸ выключаюсь — выхожу из канала")
                    try:
                        await voice.disconnect(force=True)
                    except Exception as exc:  # noqa: BLE001 — выход не должен падать
                        log.warning("✖ не смог закрыть соединение: %s", exc)
                await asyncio.sleep(1)
                continue

            if voice is not None and voice.is_connected():
                backoff = REJOIN_MIN
                await asyncio.sleep(5)
                continue

            if voice is not None:
                try:
                    await voice.disconnect(force=True)
                except Exception:  # noqa: BLE001
                    pass

            try:
                await self.join_once()
                backoff = REJOIN_MIN
                await asyncio.sleep(5)
            except Exception as exc:  # noqa: BLE001 — любая причина значит «пробуем снова»
                log.warning("↻ %s — вернусь через %d с", exc, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, REJOIN_MAX)

    # ── состояние ──

    def set_enabled(self, next_value: bool, reason: str) -> bool:
        """Переключает режим. Возвращает True, если состояние действительно изменилось."""
        if self.enabled == next_value:
            log.info("= уже %s (%s)", "включено" if next_value else "выключено", reason)
            return False
        self.enabled = next_value
        save_state(next_value)
        log.info("%s (%s)", "▶ включено" if next_value else "⏸ выключено", reason)
        return True

    # ── вспомогательное ──

    async def allowed(self, ctx: commands.Context) -> bool:
        if ctx.author.bot:
            return False
        if ctx.channel.id != self.config.command_channel:
            return False
        if self.config.owner is not None and ctx.author.id != self.config.owner:
            return False
        return True

    async def delete_command(self, ctx: commands.Context) -> None:
        try:
            await ctx.message.delete()
        except discord.HTTPException as exc:
            log.warning("✖ не смог удалить команду (нужно право «Управлять сообщениями»): %s", exc.text)

    async def confirm(self, channel: discord.abc.Messageable, text: str) -> None:
        try:
            message = await channel.send(text)
        except discord.HTTPException as exc:
            log.warning("✖ не смог ответить в канал: %s", exc.text)
            return

        async def remove_later() -> None:
            await asyncio.sleep(CONFIRM_TTL)
            try:
                await message.delete()
            except discord.HTTPException:
                pass

        asyncio.create_task(remove_later())

    # ── команды ──

    async def command_on(self, ctx: commands.Context) -> None:
        if not await self.allowed(ctx):
            return
        await self.delete_command(ctx)
        changed = self.set_enabled(True, f"команда !on от {ctx.author}")
        await self.confirm(
            ctx.channel,
            f"🟢 Захожу в <#{self.target_channel_id}> и остаюсь там до `!off`."
            if changed
            else f"🟢 Уже сижу в <#{self.target_channel_id}>.",
        )

    async def command_off(self, ctx: commands.Context) -> None:
        if not await self.allowed(ctx):
            return
        await self.delete_command(ctx)
        changed = self.set_enabled(False, f"команда !off от {ctx.author}")
        await self.confirm(ctx.channel, "🔴 Вышел из канала." if changed else "🔴 Уже выключен.")

    # ── события ──

    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        if self.user is None or member.id != self.user.id:
            return

        if after.channel is not None:
            if after.channel.id != self.target_channel_id:
                self.target_channel_id = after.channel.id
                log.info("→ канал сменён на %s, остаюсь там", self.target_channel_id)
            return

        if before.channel is not None and self.enabled:
            log.info("бота убрали из канала — keeper вернёт его")

    async def on_ready(self) -> None:
        log.info("бот %s в сети", self.user)
        if self.keeper_task is not None:
            return  # переподключение гейтвея: состояние уже загружено

        log.info("команды: канал %s · войс: %s", self.config.command_channel, self.config.voice_channel)
        self.enabled = load_state()
        if self.enabled:
            log.info("состояние с прошлого запуска: включено — возвращаюсь в канал")
        else:
            log.info("состояние с прошлого запуска: выключено — жду !on")

        self.keeper_task = asyncio.create_task(self.keeper_loop())
        asyncio.create_task(self.self_ping_loop())
        self._install_sigterm()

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

    def _install_sigterm(self) -> None:
        """Render присылает SIGTERM при рестарте — закрываемся без шума."""
        loop = asyncio.get_running_loop()

        def handler(*_args) -> None:
            if self._stopping:
                return
            self._stopping = True
            log.info("⏻ остановка — выхожу из канала")
            asyncio.run_coroutine_threadsafe(self.close(), loop)

        try:
            signal.signal(signal.SIGTERM, handler)
        except (ValueError, OSError, AttributeError):
            pass  # не главный поток или сигнала нет — не критично


def main() -> None:
    logging.basicConfig(
        level=(_env("LOG_LEVEL") or "INFO").upper(),
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
    )
    logging.getLogger("discord").setLevel(logging.INFO)

    config = read_config()
    start_web_keepalive()  # порт открыт до входа, чтобы Render не счёл сервис упавшим

    for attempt in range(1, LOGIN_TRIES + 1):
        try:
            VoiceKeeper(config).run(config.token)
            return  # штатная остановка
        except discord.LoginFailure as exc:
            log.error("✖ Discord не принял токен: %s (попытка %d из %d)", exc, attempt, LOGIN_TRIES)
            if attempt == LOGIN_TRIES:
                break
            pause = LOGIN_PAUSE[min(attempt - 1, len(LOGIN_PAUSE) - 1)]
            log.error("  повтор через %d с", pause)
            time.sleep(pause)
        except KeyboardInterrupt:
            log.info("⏻ остановка")
            return

    log.error("  Значение в DISCORD_TOKEN недействительно. Проверьте по шагам:")
    log.error("  1. Developer Portal → Bot → Reset Token → Copy (старый токен мог быть отозван).")
    log.error("  2. Render → Environment → DISCORD_TOKEN: вставьте токен целиком, без кавычек и пробелов.")
    log.error("  3. Save Changes и дождитесь нового деплоя (Render перезапустит сервис сам).")
    sys.exit(1)


if __name__ == "__main__":
    main()
