#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Собирает config.json для запуска в GitHub Actions из секретов репозитория.

Токен ВК не хранится в файлах репозитория: он приходит из secrets.VK_TOKEN.
Расписание по умолчанию выключено — пост выходит сразу после появления видео
(на канале ролики и так выходят в 16:30).
"""

import json
import os
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent


def main():
    token = (os.environ.get("VK_TOKEN") or "").strip()
    if not token:
        raise SystemExit(
            "Не задан секрет VK_TOKEN. Добавь его в Settings → Secrets and variables → Actions."
        )

    cfg = json.loads((BASE / "config.example.json").read_text("utf-8"))
    cfg["youtube"]["channel"] = os.environ.get("YT_CHANNEL") or cfg["youtube"]["channel"]
    cfg["youtube"]["channel_id"] = os.environ.get("YT_CHANNEL_ID") or cfg["youtube"]["channel_id"]
    cfg["vk"]["group_id"] = int(os.environ.get("VK_GROUP_ID") or cfg["vk"]["group_id"] or 0)
    cfg["vk"]["token"] = token
    cfg.setdefault("schedule", {})["enabled"] = (
        os.environ.get("SCHEDULE_ENABLED", "0").strip() == "1"
    )

    target = BASE / "config.json"
    target.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", "utf-8")
    print(f"config.json готов: группа {cfg['vk']['group_id']}, канал {cfg['youtube']['channel_id']}")


if __name__ == "__main__":
    main()
