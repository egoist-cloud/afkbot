import asyncio
import logging
import os

import discord
from discord.ext import commands
from discord.ext import tasks

TOKEN = os.environ["DISCORD_TOKEN"]
COMMAND_GUILD_ID = int(os.environ["COMMAND_GUILD_ID"])
COMMAND_CHANNEL_ID = int(os.environ["COMMAND_CHANNEL_ID"])
VOICE_GUILD_ID = int(os.environ["VOICE_GUILD_ID"])
VOICE_CHANNEL_ID = int(os.environ["VOICE_CHANNEL_ID"])

ON_CMD = os.environ.get("ON_CMD", "!on")
OFF_CMD = os.environ.get("OFF_CMD", "!off")
AUTO_DISCONNECT_SECONDS = int(os.environ.get("AUTO_DISCONNECT_SECONDS", "0"))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("cs2-afk-bot")

intents = discord.Intents.default()
intents.message_content = True
intents.voice_states = True

bot = commands.Bot(command_prefix="!", intents=intents, help_command=None)


@bot.event
async def on_ready():
    log.info(
        "Бот запущен как %s (command_guild=%s voice_guild=%s)",
        bot.user,
        COMMAND_GUILD_ID,
        VOICE_GUILD_ID,
    )
    if AUTO_DISCONNECT_SECONDS > 0:
        auto_disconnect.start()
    await sync_state()


def is_allowed_channel(ctx) -> bool:
    if ctx.guild is None:
        return False
    return (
        ctx.guild.id == COMMAND_GUILD_ID
        and ctx.channel is not None
        and ctx.channel.id == COMMAND_CHANNEL_ID
    )


async def delete_cmd(message):
    try:
        await message.delete()
    except discord.HTTPException:
        pass


@bot.command(name=ON_CMD.lstrip("!"))
async def on_afk(ctx):
    if not is_allowed_channel(ctx):
        return
    await delete_cmd(ctx.message)

    voice_guild = bot.get_guild(VOICE_GUILD_ID)
    if voice_guild is None:
        await ctx.send("Бот не состоит на сервере cs2red (VOICE_GUILD_ID).")
        return
    voice_channel = voice_guild.get_channel(VOICE_CHANNEL_ID)
    if voice_channel is None or not isinstance(voice_channel, discord.VoiceChannel):
        await ctx.send("Голосовой канал cs2red не найден (проверь VOICE_CHANNEL_ID).")
        return

    existing = voice_guild.voice_client
    if existing is not None and existing.is_connected():
        await ctx.send("Уже в голосовом канале.")
        return
    try:
        await voice_channel.connect(reconnect=True)
        log.info("Подключился к войсу %s на сервере %s", voice_channel, voice_guild)
        await ctx.send(f"AFK включён, сижу в {voice_channel.name}.")
    except discord.Forbidden:
        await ctx.send("Нет прав заходить в голосовой канал cs2red.")
    except Exception as e:
        log.exception("Ошибка подключения к войсу")
        await ctx.send(f"Ошибка подключения: {e}")


@bot.command(name=OFF_CMD.lstrip("!"))
async def off_afk(ctx):
    if not is_allowed_channel(ctx):
        return
    await delete_cmd(ctx.message)

    voice_guild = bot.get_guild(VOICE_GUILD_ID)
    voice = voice_guild.voice_client if voice_guild else None
    if voice is None or not voice.is_connected():
        await ctx.send("Я не в голосовом канале.")
        return
    try:
        await voice.disconnect(force=False)
        log.info("Отключился от войса")
    except discord.HTTPException as e:
        await ctx.send(f"Не смог отключиться: {e}")
        return
    await ctx.send("AFK выключен, отключился.")


@tasks.loop(seconds=5)
async def auto_disconnect():
    voice_guild = bot.get_guild(VOICE_GUILD_ID)
    if voice_guild is None:
        return
    voice = voice_guild.voice_client
    if voice is None or not voice.is_connected():
        return
    members = [m for m in voice.channel.members if not m.bot]
    if len(members) == 0:
        await voice.disconnect(force=False)
        log.info("AFK таймаут: подключённых людей нет, отключился.")


async def sync_state():
    pass


if __name__ == "__main__":
    try:
        bot.run(TOKEN)
    except Exception as e:
        log.exception("Фатальная ошибка запуска")
        raise
