/**
 * Voice Keeper — бот сидит в голосовом канале 24/7 и управляется командами в чате.
 *
 *   !on   — зайти в голосовой канал и держать его, пока не выключат
 *   !off  — выйти из канала
 *
 * Обе команды пишутся в канал COMMAND_CHANNEL_ID и удаляются ботом после обработки
 * (нужно право «Управлять сообщениями»).
 *
 * Это обычный бот-аккаунт со своим токеном из discord.com/developers: у него своё имя
 * и аватар, в списке участников он помечен как БОТ. Токен личного аккаунта здесь
 * не используется — self-bot нарушает правила Discord и приводит к блокировке аккаунта.
 *
 * Настройки в .env (см. .env.example):
 *   DISCORD_TOKEN       — токен бота
 *   COMMAND_CHANNEL_ID  — канал, где пишутся !on / !off
 *   VOICE_CHANNEL_ID    — голосовой канал, в котором сидеть
 *   OWNER_ID            — (необязательно) id пользователя, чьи команды слушаем
 */
import { readFile, writeFile } from 'node:fs/promises';
import process from 'node:process';
import { Client, Events, GatewayIntentBits, PermissionFlagsBits } from 'discord.js';
import {
  VoiceConnectionStatus,
  entersState,
  joinVoiceChannel,
} from '@discordjs/voice';

const TOKEN = process.env.DISCORD_TOKEN?.trim();
const COMMAND_CHANNEL_ID = process.env.COMMAND_CHANNEL_ID?.trim();
const VOICE_CHANNEL_ID = process.env.VOICE_CHANNEL_ID?.trim();
const OWNER_ID = process.env.OWNER_ID?.trim() || null;

// Бот ничего не говорит и не слушает — микрофон и наушники выключены.
const SELF_MUTE = true;
const SELF_DEAF = true;

// Возврат в канал: первая попытка через 3 с, потом пауза удваивается до минуты.
const REJOIN_MIN_MS = 3_000;
const REJOIN_MAX_MS = 60_000;

// Сколько висит подтверждение «включил/выключил», чтобы не засорять канал.
const CONFIRM_TTL_MS = 5_000;

// Состояние (!on / !off) храним на диске: после перезапуска бот вернётся в канал сам.
const STATE_FILE = new URL('./state.json', import.meta.url);

const log = (...args) => console.log(`[${new Date().toLocaleTimeString('ru-RU')}]`, ...args);

function fail(message) {
  console.error(`\n✖ ${message}\n`);
  process.exit(1);
}

const isSnowflake = (value) => /^\d{17,20}$/.test(value ?? '');

if (!TOKEN) {
  fail(
    'Не задан DISCORD_TOKEN.\n' +
      '  Скопируйте .env.example в .env и заполните переменные, затем: npm start',
  );
}
if (!isSnowflake(COMMAND_CHANNEL_ID)) {
  fail('COMMAND_CHANNEL_ID пуст или это не id канала (id — 17–20 цифр, не название).');
}
if (!isSnowflake(VOICE_CHANNEL_ID)) {
  fail('VOICE_CHANNEL_ID пуст или это не id канала (id — 17–20 цифр, не название).');
}
if (OWNER_ID && !isSnowflake(OWNER_ID)) {
  fail('OWNER_ID задан, но это не id пользователя (17–20 цифр). Оставьте пустым, чтобы не ограничивать.');
}

const client = new Client({
  intents: [
    GatewayIntentBits.Guilds, // сервера и каналы
    GatewayIntentBits.GuildMessages, // сообщения в каналах
    GatewayIntentBits.MessageContent, // сам текст сообщений (привилегированный intent!)
    GatewayIntentBits.GuildVoiceStates, // видно, что бота выкинули из канала
  ],
});

let enabled = false; // «сидеть в канале» включено
let targetChannelId = VOICE_CHANNEL_ID;
let connection = null;
let rejoinTimer = null;
let rejoinDelay = REJOIN_MIN_MS;
let shuttingDown = false;

/* ─────────────────────────── состояние на диске ─────────────────────────── */

async function loadState() {
  try {
    const raw = await readFile(STATE_FILE, 'utf8');
    return JSON.parse(raw)?.on === true;
  } catch {
    return false; // файла нет или он битый — считаем, что выключено
  }
}

async function saveState(on) {
  try {
    await writeFile(STATE_FILE, `${JSON.stringify({ on, savedAt: new Date().toISOString() }, null, 2)}\n`);
  } catch (err) {
    log(`✖ не смог сохранить состояние: ${err?.message ?? err}`);
  }
}

/* ───────────────────────────── голосовое соединение ───────────────────────────── */

function scheduleRejoin(reason) {
  if (!enabled || shuttingDown || rejoinTimer) return;
  const delay = rejoinDelay;
  rejoinDelay = Math.min(rejoinDelay * 2, REJOIN_MAX_MS);
  log(`↻ вернусь в канал через ${Math.round(delay / 1000)} с (${reason})`);
  rejoinTimer = setTimeout(() => {
    rejoinTimer = null;
    attemptJoin();
  }, delay);
}

function stopVoice() {
  if (rejoinTimer) {
    clearTimeout(rejoinTimer);
    rejoinTimer = null;
  }
  rejoinDelay = REJOIN_MIN_MS;
  // Отвязываем перед destroy(): иначе обработчик Destroyed поставит лишний возврат.
  const active = connection;
  connection = null;
  try {
    active?.destroy();
  } catch (err) {
    log(`✖ не смог закрыть соединение: ${err?.message ?? err}`);
  }
}

function attachHandlers(conn) {
  conn.on(VoiceConnectionStatus.Ready, () => {
    rejoinDelay = REJOIN_MIN_MS;
  });

  conn.on(VoiceConnectionStatus.Disconnected, async () => {
    // Даём пару секунд на автоматический resume, иначе пересоздаём соединение.
    try {
      await Promise.race([
        entersState(conn, VoiceConnectionStatus.Signalling, 5_000),
        entersState(conn, VoiceConnectionStatus.Connecting, 5_000),
      ]);
    } catch {
      if (conn === connection) conn.destroy(); // Destroyed ниже запланирует возврат
    }
  });

  conn.on(VoiceConnectionStatus.Destroyed, () => {
    if (conn !== connection) return; // это соединение мы закрыли сами
    connection = null;
    scheduleRejoin('соединение закрыто');
  });

  conn.on('error', (err) => log(`✖ голос: ${err?.message ?? err}`));
}

async function attemptJoin() {
  if (!enabled || shuttingDown) return;

  const channel = await client.channels.fetch(targetChannelId).catch(() => null);
  if (!channel?.isVoiceBased?.()) {
    log(`✖ канал ${targetChannelId} не найден или это не голосовой канал (бот приглашён на сервер?)`);
    return scheduleRejoin('канал недоступен');
  }

  const guild = channel.guild;
  const me = guild.members.me ?? (await guild.members.fetchMe().catch(() => null));
  if (!me || !channel.permissionsFor(me)?.has(PermissionFlagsBits.Connect)) {
    log(`✖ у бота нет права «Подключаться» в канале «${channel.name}»`);
    return scheduleRejoin('нет права Connect');
  }

  const previous = connection;
  connection = null;
  try {
    previous?.destroy();
  } catch {
    /* старое соединение уже мертво — не мешает */
  }

  connection = joinVoiceChannel({
    channelId: channel.id,
    guildId: guild.id,
    adapterCreator: guild.voiceAdapterCreator,
    selfDeaf: SELF_DEAF,
    selfMute: SELF_MUTE,
  });
  attachHandlers(connection);

  try {
    await entersState(connection, VoiceConnectionStatus.Ready, 20_000);
    rejoinDelay = REJOIN_MIN_MS;
    log(`✔ сижу в «${channel.name}» на сервере «${guild.name}» — держу`);
  } catch {
    log('↻ войти не удалось (таймаут), пробую снова');
    if (connection) connection.destroy();
    scheduleRejoin('таймаут подключения');
  }
}

/* ─────────────────────────────── вкл / выкл ─────────────────────────────── */

async function setEnabled(next, reason) {
  if (enabled === next) {
    log(`= уже ${next ? 'включено' : 'выключено'} (${reason})`);
    return false;
  }
  enabled = next;
  await saveState(next);
  log(next ? `▶ включено (${reason})` : `⏸ выключено (${reason})`);
  if (next) attemptJoin();
  else stopVoice();
  return true;
}

/* ───────────────────────────────── команды ───────────────────────────────── */

async function confirm(channel, text) {
  try {
    const sent = await channel.send(text);
    setTimeout(() => sent.delete().catch(() => {}), CONFIRM_TTL_MS).unref?.();
  } catch (err) {
    log(`✖ не смог ответить в канал: ${err?.message ?? err}`);
  }
}

async function handleCommand(message, command) {
  // Команду убираем сразу: в канале остаётся только результат.
  await message.delete().catch((err) => {
    log(`✖ не смог удалить команду (нужно право «Управлять сообщениями»): ${err?.message ?? err}`);
  });

  const on = command === '!on';
  const changed = await setEnabled(on, `команда ${command} от ${message.author.username}`);

  if (on) {
    await confirm(
      message.channel,
      changed
        ? `🟢 Захожу в <#${targetChannelId}> и остаюсь там до \`!off\`.`
        : `🟢 Уже сижу в <#${targetChannelId}>.`,
    );
  } else {
    await confirm(message.channel, changed ? '🔴 Вышел из канала.' : '🔴 Уже выключен.');
  }
}

client.on(Events.MessageCreate, (message) => {
  if (message.channelId !== COMMAND_CHANNEL_ID) return;
  if (message.author.bot) return;
  if (OWNER_ID && message.author.id !== OWNER_ID) return;

  const command = message.content.trim().toLowerCase();
  if (command !== '!on' && command !== '!off') return;

  handleCommand(message, command).catch((err) => log(`✖ команда: ${err?.message ?? err}`));
});

// Бота перетащили в другой канал — остаёмся там; выкинули — возвращаемся.
client.on(Events.VoiceStateUpdate, (oldState, newState) => {
  if (!enabled || oldState.id !== client.user?.id) return;

  if (newState.channelId) {
    rejoinDelay = REJOIN_MIN_MS;
    if (newState.channelId !== targetChannelId) {
      targetChannelId = newState.channelId;
      log(`→ канал сменён на ${targetChannelId}, остаюсь там`);
    }
    return;
  }

  if (oldState.channelId) scheduleRejoin('бота убрали из канала');
});

client.on(Events.Error, (err) => log(`✖ клиент: ${err?.message ?? err}`));
process.on('unhandledRejection', (err) => log(`✖ необработанный reject: ${err?.message ?? err}`));

client.once(Events.ClientReady, async (ready) => {
  log(`бот ${ready.user.tag} в сети`);
  log(`команды: канал ${COMMAND_CHANNEL_ID} · войс: ${VOICE_CHANNEL_ID}`);

  const cached = await loadState();
  if (cached) {
    log('состояние с прошлого запуска: включено — возвращаюсь в канал');
    await setEnabled(true, 'после перезапуска');
  } else {
    log('состояние с прошлого запуска: выключено — жду !on');
  }
});

function shutdown(signal) {
  if (shuttingDown) return;
  shuttingDown = true;
  log(`⏻ остановка (${signal})`);
  stopVoice();
  client.destroy();
  process.exit(0);
}

for (const signal of ['SIGINT', 'SIGTERM', 'SIGHUP']) process.on(signal, () => shutdown(signal));

client.login(TOKEN).catch((err) => fail(`Discord не принял токен: ${err?.message ?? err}`));
