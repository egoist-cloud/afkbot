# Voice Keeper (Python)

Бот сидит в голосовом канале 24/7 и управляется командами в чате:

| Команда | Что делает |
|---|---|
| `!on` | заходит в голосовой канал и держится в нём, пока не выключат |
| `!off` | выходит из канала |

Команда удаляется после обработки, вместо неё на 5 секунд появляется подтверждение.
Микрофон и звук выключены, ffmpeg не нужен. Состояние `!on`/`!off` пишется в `state.json`,
поэтому после перезапуска бот сам возвращается в канал, если был включён.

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
cp .env.example .env                                          # впишите DISCORD_TOKEN
.venv/Scripts/python.exe bot.py
```

Напишите `!on` в канале команд — в логе появится `✔ сижу в «…»`, сообщение исчезнет.

## Render

Start Command (как у вас на скриншоте):

```
python bot.py
```

Build Command:

```
pip install -r requirements.txt
```

Переменные в *Environment*: `DISCORD_TOKEN`, `COMMAND_CHANNEL_ID`, `VOICE_CHANNEL_ID`,
`OWNER_ID` (необязательно). Токен — только там, в репозиторий его не кладите.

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

Значит, Discord не принял значение `DISCORD_TOKEN`. Это не ошибка кода. Проверьте по шагам:

1. Developer Portal → ваше приложение → **Bot** → *Reset Token* → *Copy*.
   Если старый токен кто-то видел (или он попал на скриншот), он уже недействителен.
2. Render → сервис → **Environment** → `DISCORD_TOKEN`: вставьте токен целиком, без кавычек
   и пробелов. Проверьте, что это не `Application ID` (только цифры) и не `Client Secret`.
   У токена бота три части через две точки: `xxx.yyy.zzz`.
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

настройки и их проверка (`normalize_token`/`diagnose_token`/`read_config`) → `load_state`/`save_state`
(состояние на диске) → `start_web_keepalive` (HTTP-ответчик для Render) → класс `VoiceKeeper`:
`join_once` и `keeper_loop` (вход в канал, возврат после обрыва/кика, выход по `!off`),
`set_enabled` (переключатель), `command_on`/`command_off` с удалением сообщения,
`on_voice_state_update` (бота выкинули или перенесли), `on_ready`, `self_ping_loop` →
`main` (повтор входа при `LoginFailure`, остановка по SIGTERM).
