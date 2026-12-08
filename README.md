# Voice Keeper (Python)

Несколько бот-аккаунтов сидят в голосовых каналах 24/7 и слушают команды в чате.
Список токенов и список каналов задаются переменными окружения.

| Команда | Что делает |
|---|---|
| `!on` | все боты заходят в свои каналы и держатся там, пока не выключат |
| `!off` | все выходят из каналов |
| `!panel` | статус: какой бот в сети и в каком канале |

Отвечает в чат только первый бот из списка — остальные меняют режим молча, чтобы не спамить.
Команда удаляется после обработки, вместо неё на 5 секунд появляется подтверждение.
Микрофон и звук выключены, ffmpeg не нужен. Состояние пишется в `state.json`,
поэтому после перезапуска боты сами возвращаются в каналы, если режим был включён.

> Бот-аккаунт со своим токеном. Self-bot (вход под токеном личного аккаунта) запрещён
> правилами Discord и ведёт к блокировке аккаунта.

## Файлы

| Файл | Что это |
|---|---|
| `bot.py` | весь бот: точка входа, команды, голос, keep-alive для Render |
| `requirements.txt` | `discord.py[voice]` — тянет PyNaCl и `davey` (DAVE/E2EE, без него Discord не пускает в голос) |
| `.python-version` | 3.12 — под неё есть готовые колёса `davey` |
| `.env.example` | шаблон переменных |

## Настройка Discord (5 минут)

1. https://discord.com/developers/applications → *New Application* → **Bot** → *Reset Token*.
   Одно приложение — один бот. Для нескольких ботов сделайте несколько приложений.
2. *Bot* → *Privileged Gateway Intents* → включить **MESSAGE CONTENT INTENT**.
   Без него бот не видит текст `!on` / `!off`.
3. *OAuth2* → *URL Generator*: scope `bot`, права `View Channels`, `Send Messages`,
   `Manage Messages`, `Read Message History`, `Connect`. Ссылка (подставьте client_id) —
   открыть для сервера с каналом команд (TALENT) и для сервера с войсом (cs2red):

   ```
   https://discord.com/oauth2/authorize?client_id=ВАШ_CLIENT_ID&scope=bot&permissions=1125376
   ```

4. Включить *Developer Mode* в Discord и скопировать ID канала команд, ID голосового канала,
   при желании свой ID для `OWNER_ID`.

## Запуск локально

```bash
cd discord-voice-bot-py
py -3 -m venv .venv
.venv/Scripts/python.exe -m pip install -r requirements.txt   # macOS/Linux: .venv/bin/python
cp .env.example .env                                          # впишите DISCORD_TOKENS
.venv/Scripts/python.exe bot.py
```

`bot.py` сам читает `.env` рядом с собой — экспортировать переменные не нужно.

Напишите `!on` в канале команд — в логе появится `✔ бот #1 стоит в «…»`, сообщение исчезнет.
`!panel` покажет, кто в сети.

## Render

Start Command (как у вас на скриншоте):

```
python bot.py
```

Build Command:

```
pip install -r requirements.txt
```

Переменные в *Environment*:

| Ключ | Значение |
|---|---|
| `DISCORD_TOKENS` | токены ботов через запятую |
| `COMMAND_CHANNEL_ID` | канал для `!on`, `!off`, `!panel` |
| `VOICE_CHANNEL_IDS` | голосовые каналы через запятую |
| `OWNER_IDS` | кому можно команды (необязательно) |
| `COMMAND_GUILD_ID` | сервер для команд (необязательно) |

Токены — только в переменных, в репозиторий их не кладите. Старые одиночные имена
`DISCORD_TOKEN`, `VOICE_CHANNEL_ID`, `OWNER_ID` тоже работают.

Что учесть:

- **Python версия.** Render читает `.python-version` (здесь `3.12`). На 3.13/3.14 готовых
  колёс `davey` может не быть, и установка начнёт собирать Rust-крейт.
- **Порт.** Render Web Service ждёт открытый `PORT` — `bot.py` поднимает на нём простой
  HTTP-ответчик (`ok`), сам бот работает в отдельном потоке.
- **Бесплатный тариф засыпает** после ~15 минут без входящего трафика. Если Render задал
  `RENDER_EXTERNAL_URL`, бот раз в 10 минут пингует сам себя, чтобы не заснуть. Надёжнее —
  Background Worker (платный тариф): тогда keep-alive можно не использовать.
- **Диск.** `state.json` не переживает репозиторий-пересборку (файловая система эфемерна).
  После деплоя просто отправьте `!on` ещё раз.

## Если в логе `Improper token has been passed`

Значит, Discord не принял значение токена. Это не ошибка кода. Проверьте по шагам:

1. Developer Portal → ваше приложение → **Bot** → *Reset Token* → *Copy*.
   Если старый токен кто-то видел (или он попал на скриншот), он уже недействителен.
2. Render → сервис → **Environment** → `DISCORD_TOKENS`: вставьте токены целиком, через
   запятую, без кавычек и пробелов. Проверьте, что это не `Application ID` (только цифры)
   и не `Client Secret`. У токена бота три части через две точки: `xxx.yyy.zzz`.
3. **Save Changes** — Render сам сделает новый деплой с новым значением.
4. Проверьте, что сервис смотрит на тот репозиторий и ветку, где лежит `bot.py`.

`bot.py` теперь проверяет формат токена до входа и пишет в лог подсказку, что именно не так.

Проверить токен, ничего никому не отправляя, можно локально:

```bash
cd discord-voice-bot-py
.venv/Scripts/python.exe check_token.py            # берёт токен из .env
DISCORD_TOKEN='...' .venv/Scripts/python.exe check_token.py
```

Скрипт печатает длину и число точек, потом спрашивает у Discord имя бота. Ответы:
`✔ токен рабочий. Бот: имя` — значение верное; `✖ Discord отклонил токен (401)` — нужно
сделать Reset Token. Тот же токен вставьте в Render → Environment.

## Что где в `bot.py`

настройки и их проверка (`normalize_token`/`diagnose_token`/`collect_tokens`/`read_config`) →
`load_state`/`save_state` (состояние на диске) → `Runtime` (общий флаг «включено») →
`start_web_keepalive` (HTTP-ответчик для Render) → класс `KeeperClient`: `ensure_voice`
(вход во все каналы списка), `keeper_loop` (возврат после обрыва/кика, выход по `!off`),
`command_on`/`command_off`/`command_panel`, `respond` (удаление команды и ответ на время),
`on_voice_state_update` (бота выкинули или перенесли), `on_ready`, `self_ping_loop` →
`Slot` (один токен и его перезапуск) → `main` (несколько ботов разом, остановка по SIGTERM).
