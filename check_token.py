#!/usr/bin/env python3
"""Проверка DISCORD_TOKEN без запуска бота и без отправки токена кому-либо.

Читает токен из переменной окружения DISCORD_TOKEN или из файла .env рядом
с этим скриптом, проверяет формат и спрашивает у Discord, чей это токен.

    .venv/Scripts/python.exe check_token.py

Коды выхода: 0 — токен рабочий, 1 — токен не принят, 2 — токена нет.
"""

from __future__ import annotations

import json
import hashlib
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

API = "https://discord.com/api/v10/users/@me"
ENV_FILE = Path(__file__).with_name(".env")


def from_env_file(name: str) -> str:
    """Достаёт значение из .env: строка KEY=VALUE, кавычки снимаются."""
    try:
        lines = ENV_FILE.read_text("utf-8").splitlines()
    except OSError:
        return ""
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        if key.strip() != name:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        return value.strip()
    return ""


def normalize(raw: str) -> str:
    token = raw.strip()
    if len(token) >= 2 and token[0] == token[-1] and token[0] in "\"'":
        token = token[1:-1].strip()
    if token[:4].lower() == "bot ":
        token = token[4:].strip()
    return "".join(token.split())


def ask_discord(token: str) -> tuple[int, str]:
    request = urllib.request.Request(
        API,
        headers={
            "Authorization": f"Bot {token}",
            "User-Agent": "voice-keeper-token-check (1.0)",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return response.status, response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")
    except Exception as exc:  # noqa: BLE001 — сеть тоже возможная причина
        return 0, f"сеть: {exc}"


def main() -> int:
    raw = os.getenv("DISCORD_TOKEN") or from_env_file("DISCORD_TOKEN")
    token = normalize(raw)
    if not token:
        print("✖ DISCORD_TOKEN не найден ни в окружении, ни в .env")
        return 2

    print(f"• длина: {len(token)} символов, точек: {token.count('.')}")
    print(f"• отпечаток: {hashlib.sha256(token.encode('utf-8')).hexdigest()[:12]}")
    if token.isdigit():
        print("✖ это Application ID (только цифры), а нужен токен со вкладки Bot")
        return 1
    if token.count(".") != 2 or len(token) < 50:
        print("✖ формат не похож на токен бота: нужно три части через две точки, примерно 70 символов")
        return 1

    status, body = ask_discord(token)
    if status == 200:
        try:
            me = json.loads(body)
            print(f"✔ токен рабочий. Бот: {me.get('username')} (id {me.get('id')})")
        except ValueError:
            print("✔ токен рабочий (Discord ответил 200)")
        return 0

    if status == 401:
        print("✖ Discord отклонил токен (401 Improper token).")
        print("  Значение недействительно: Reset Token и вставьте новое.")
        return 1
    if status == 403:
        print("✖ Discord ответил 403 — токен от приложения без прав или это не токен бота.")
        return 1
    print(f"✖ не удалось проверить, HTTP {status}: {body[:200]}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
