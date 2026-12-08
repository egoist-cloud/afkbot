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
import sys
import threading
import time
import urllib.request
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

STATE_FILE = Path(__file__).with_name("state.json")

log = logging.getLogger("voice-keeper")


# ────────────────────────────── настройки ──────────────────────────────

def _env(name: str) -> str:
    return (os.getenv(name) or "").strip()


def _snowflake(name: str, value: str) -> int:
    # Discord id — 17–20 цифр. Название канала или ссылка сюда не подходят.
    if not (value.isdigit() and 17 <= len(value) <= 20):
        raise SystemExit(f"✖ {name} пуст или это не id канала/пользователя (id — 17–20 цифр).")
    return int(value)


def read_config() -> tuple[str, int, int, int | None]:
    token = _env("DISCORD_TOKEN")
    if not token:
        raise SystemExit(
            "✖ Не задан DISCORD_TOKEN.\n"
            "  Локально: скопируйте .env.example в .env и заполните.\n"
            "  На Render: Environment → Add Environment Variable → DISCORD_TOKEN."
        )
    command_channel = _snowflake("COMMAND_CHANNEL_ID", _env("COMMAND_CHANNEL_ID"))
    voice_channel = _snowflake("VOICE_CHANNEL_ID", _env("VOICE_CHANNEL_ID"))
    owner_raw = _env("OWNER_ID")
    owner = _snowflake("OWNER_ID", owner_raw) if owner_raw else None
    return token, command_channel, voice_channel, owner


TOKEN, COMMAND_CHANNEL_ID, VOICE_CHANNEL_ID, OWNER_ID = read_config()

# Включается командой !on и переживает перезапуск через state.json.
enabled = False
target_channel_id = VOICE_CHANNEL_ID
keeper_task: asyncio.Task | None = None
first_ready = True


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


def set_enabled(next_value: bool, reason: str) -> bool:
    """Переключает режим. Возвращает True, если состояние действительно изменилось."""
    global enabled
    if enabled == next_value:
        log.info("= уже %s (%s)", "включено" if next_value else "выключено", reason)
        return False
    enabled = next_value
    save_state(next_value)
    log.info("%s (%s)", "▶ включено" if next_value else "⏸ выключено", reason)
    return True


# ───────────────────────────── голос ─────────────────────────────

async def join_once(bot: commands.Bot) -> None:
    """Одна попытка встать в канал. Причину неудачи отдаём исключением."""
    channel = bot.get_channel(target_channel_id)
    if channel is None:
        channel = await bot.fetch_channel(target_channel_id)

    if not isinstance(channel, discord.VoiceChannel):
        raise RuntimeError(
            f"канал {target_channel_id} не найден или это не голосовой канал "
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


async def keeper_loop(bot: commands.Bot) -> None:
    """Держит бота в канале: вход, возврат после обрыва/кика, выход по !off."""
    backoff = REJOIN_MIN

    while not bot.is_closed():
        voice = bot.voice_clients[0] if bot.voice_clients else None

        if not enabled:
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
            await join_once(bot)
            backoff = REJOIN_MIN
            await asyncio.sleep(5)
        except Exception as exc:  # noqa: BLE001 — любая причина значит «пробуем снова»
            log.warning("↻ %s — вернусь через %d с", exc, backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, REJOIN_MAX)


# ─────────────────────── keep-alive для Render ───────────────────────

def start_web_keepalive() -> None:
    """Render ждёт открытый PORT у Web Service. Локально PORT нет — сервер не поднимается."""
    port = _env("PORT")
    if not port.isdigit():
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


async def self_ping_loop() -> None:
    """Пинг своего публичного адреса, чтобы бесплатный Web Service не засыпал."""
    url = _env("RENDER_EXTERNAL_URL")
    if not url:
        return
    while True:
        await asyncio.sleep(600)
        try:
            await asyncio.to_thread(lambda: urllib.request.urlopen(url, timeout=20).read())
            log.debug("self-ping %s", url)
        except Exception as exc:  # noqa: BLE001
            log.warning("self-ping не удался: %s", exc)


# ────────────────────────────── бот ──────────────────────────────

intents = discord.Intents.default()
intents.message_content = True  # привилегированный intent, включается в кабинете разработчика

bot = commands.Bot(command_prefix="!", intents=intents, help_command=None)


async def _allowed(ctx: commands.Context) -> bool:
    if ctx.author.bot:
        return False
    if ctx.channel.id != COMMAND_CHANNEL_ID:
        return False
    if OWNER_ID is not None and ctx.author.id != OWNER_ID:
        return False
    return True


async def _delete_command(ctx: commands.Context) -> None:
    try:
        await ctx.message.delete()
    except discord.HTTPException as exc:
        log.warning("✖ не смог удалить команду (нужно право «Управлять сообщениями»): %s", exc.text)


async def _confirm(channel: discord.abc.Messageable, text: str) -> None:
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


@bot.command(name="on")
async def command_on(ctx: commands.Context) -> None:
    if not await _allowed(ctx):
        return
    await _delete_command(ctx)
    changed = set_enabled(True, f"команда !on от {ctx.author}")
    await _confirm(
        ctx.channel,
        f"🟢 Захожу в <#{target_channel_id}> и остаюсь там до `!off`."
        if changed
        else f"🟢 Уже сижу в <#{target_channel_id}>.",
    )


@bot.command(name="off")
async def command_off(ctx: commands.Context) -> None:
    if not await _allowed(ctx):
        return
    await _delete_command(ctx)
    changed = set_enabled(False, f"команда !off от {ctx.author}")
    await _confirm(ctx.channel, "🔴 Вышел из канала." if changed else "🔴 Уже выключен.")


@bot.event
async def on_voice_state_update(
    member: discord.Member,
    before: discord.VoiceState,
    after: discord.VoiceState,
) -> None:
    global target_channel_id
    if bot.user is None or member.id != bot.user.id:
        return

    if after.channel is not None:
        if after.channel.id != target_channel_id:
            target_channel_id = after.channel.id
            log.info("→ канал сменён на %s, остаюсь там", target_channel_id)
        return

    if before.channel is not None and enabled:
        log.info("бота убрали из канала — keeper вернёт его")


@bot.event
async def on_ready() -> None:
    global keeper_task, enabled, first_ready

    log.info("бот %s в сети", bot.user)
    if not first_ready:
        return  # переподключение гейтвея: состояние уже загружено
    first_ready = False

    log.info("команды: канал %s · войс: %s", COMMAND_CHANNEL_ID, VOICE_CHANNEL_ID)
    enabled = load_state()
    if enabled:
        log.info("состояние с прошлого запуска: включено — возвращаюсь в канал")
    else:
        log.info("состояние с прошлого запуска: выключено — жду !on")

    keeper_task = asyncio.create_task(keeper_loop(bot))
    asyncio.create_task(self_ping_loop())


def main() -> None:
    logging.basicConfig(
        level=(_env("LOG_LEVEL") or "INFO").upper(),
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
    )
    start_web_keepalive()

    try:
        bot.run(TOKEN)
    except discord.LoginFailure as exc:
        log.error("✖ Discord не принял токен: %s", exc)
        sys.exit(1)
    except KeyboardInterrupt:
        log.info("⏻ остановка")


if __name__ == "__main__":
    main()
