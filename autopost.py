#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Автопостинг новых видео с YouTube-канала в группу ВК.

Публикует на стену сообщества запись: обложка видео + название + описание +
ссылка на YouTube. Работает без сторонних библиотек (только стандартная
библиотека Python 3.9+).

Команды:
    python autopost.py --setup            # первичная настройка (канал, группа, токен)
    python autopost.py --check            # проверить канал, группу и токен
    python autopost.py --list             # показать последние видео канала
    python autopost.py --dry-run          # показать, что будет опубликовано
    python autopost.py --once             # один прогон (то же, что запуск без аргументов)
    python autopost.py --backfill 3       # опубликовать 3 последних видео
    python autopost.py --seed             # запомнить текущие видео, ничего не публиковать
    python autopost.py --install-task 15  # задача в Планировщике Windows раз в 15 минут
    python autopost.py --uninstall-task   # удалить задачу
"""

from __future__ import annotations

import argparse
import getpass
import html
import json
import logging
import logging.handlers
import os
import random
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
RETRY_HTTP_CODES = {429, 500, 502, 503, 504}

ATOM = "{http://www.w3.org/2005/Atom}"
YT = "{http://www.youtube.com/xml/schemas/2015}"
MEDIA = "{http://search.yahoo.com/mrss/}"

DEFAULT_CONFIG = {
    "youtube": {
        "channel": "",
        "channel_id": "",
        "seed_on_first_run": True,
        "exclude_keywords": [],
        "include_keywords": [],
    },
    "vk": {
        "group_id": "",
        "token": "",
        "api_version": "5.199",
        "from_group": True,
        "signed": False,
        # С ключом сообщества ВК не разрешает загрузку фото (photos.*),
        # поэтому обложку строит сам ВК из ссылки. С пользовательским
        # токеном можно включить и прикреплять обложку вручную.
        "upload_thumbnail": False,
        "extra_attachments": [],
    },
    "post": {
        "template": "🎬 {title}\n\n{description}\n\n▶️ Смотреть на YouTube: {url}\n\n{hashtags}",
        "description_limit": 600,
        "strip_links_from_description": True,
        "hashtags": "",
        "add_source_hashtags": False,
    },
    "runtime": {
        "state_file": "state.json",
        "log_file": "logs/autopost.log",
        "max_posts_per_run": 3,
        "max_attempts": 3,
        "http_timeout": 30,
        "state_limit": 3000,
    },
    "task": {
        "name": "YouTubeVKAutopost",
        "interval_minutes": 15,
    },
    # Публикация по расписанию. Скрипт можно запускать каждые 15 минут —
    # пост выйдет только в разрешённый слот (по умолчанию пн/ср/пт в 16:30).
    "schedule": {
        "enabled": True,
        # 0 = понедельник, 1 = вторник, ... 6 = воскресенье
        "weekdays": [0, 2, 4],
        "time": "16:30",
        # Сколько минут от начала слота считается «попаданием».
        "window_minutes": 15,
        # Сколько видео публиковать за один слот (остальные — в следующие).
        "posts_per_slot": 1,
    },
}

log = logging.getLogger("autopost")


# --------------------------------------------------------------------------
# Конфиг и состояние
# --------------------------------------------------------------------------

def deep_merge(base, override):
    result = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def load_config(path=CONFIG_PATH, required=True):
    if path.exists():
        try:
            raw = json.loads(path.read_text("utf-8"))
        except Exception as exc:
            raise SystemExit(f"Не удалось прочитать {path}: {exc}")
        cfg = deep_merge(DEFAULT_CONFIG, raw)
    elif required:
        raise SystemExit(
            f"Нет файла конфигурации {path}.\n"
            "Запусти: python autopost.py --setup"
        )
    else:
        cfg = json.loads(json.dumps(DEFAULT_CONFIG))

    token = os.environ.get("VK_TOKEN", "").strip()
    if token:
        cfg["vk"]["token"] = token
    cfg["_config_path"] = str(path)
    return cfg


def save_config(cfg):
    path = Path(cfg.get("_config_path", CONFIG_PATH))
    data = {k: v for k, v in cfg.items() if not k.startswith("_")}
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", "utf-8")
    os.replace(tmp, path)


def state_path(cfg):
    return BASE_DIR / cfg["runtime"]["state_file"]


def load_state(cfg):
    path = state_path(cfg)
    if not path.exists():
        return {"version": 1, "videos": {}}
    try:
        state = json.loads(path.read_text("utf-8"))
    except Exception as exc:
        log.error("Состояние %s повреждено (%s), начинаю с чистого листа", path, exc)
        return {"version": 1, "videos": {}}
    state.setdefault("videos", {})
    return state


def save_state(cfg, state):
    limit = int(cfg["runtime"].get("state_limit", 3000))
    videos = state.get("videos", {})
    if len(videos) > limit:
        for key in list(videos.keys())[: len(videos) - limit]:
            videos.pop(key, None)
    path = state_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", "utf-8")
    os.replace(tmp, path)


# --------------------------------------------------------------------------
# Логирование
# --------------------------------------------------------------------------

def setup_logging(cfg, verbose=True):
    log.handlers.clear()
    log.setLevel(logging.INFO)
    log.propagate = False
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")

    log_file = BASE_DIR / cfg["runtime"]["log_file"]
    try:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(
            log_file, maxBytes=2_000_000, backupCount=3, encoding="utf-8"
        )
        handler.setFormatter(fmt)
        log.addHandler(handler)
    except OSError as exc:
        print(f"Не удалось открыть лог-файл {log_file}: {exc}", file=sys.stderr)

    if verbose and sys.stdout is not None:
        console = logging.StreamHandler(sys.stdout)
        console.setFormatter(logging.Formatter("%(message)s"))
        log.addHandler(console)


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

def http_request(url, data=None, headers=None, timeout=30, retries=3):
    hdrs = {"User-Agent": USER_AGENT, "Accept-Language": "ru,en;q=0.8"}
    if headers:
        hdrs.update(headers)

    last_exc = None
    for attempt in range(1, retries + 1):
        request = urllib.request.Request(url, data=data, headers=hdrs)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            last_exc = exc
            if exc.code not in RETRY_HTTP_CODES or attempt >= retries:
                raise
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_exc = exc
            if attempt >= retries:
                raise
        time.sleep(attempt * 2)
    raise last_exc  # pragma: no cover


class VkError(Exception):
    def __init__(self, code, message, method=""):
        self.code = code
        self.message = message
        self.method = method
        super().__init__(f"VK API {method}: код {code} — {message}")


VK_ERROR_HINTS = {
    5: "токен неверный или просрочен — создай новый ключ доступа",
    6: "слишком много запросов — повторю позже",
    9: "флуд-контроль ВК — повторю позже",
    10: "внутренняя ошибка ВК — повторю позже",
    14: "требуется ввод капчи (обычно из-за слишком частых запросов)",
    15: "доступ запрещён — проверь права токена (wall, photos)",
    100: "неверные параметры запроса — проверь ID группы и настройки",
    214: "у группы запрещена публикация на стене или у токена нет права «Стена»",
    260: "у группы отключена стена",
}


def vk_public_call(method, timeout=30, **params):
    params["v"] = DEFAULT_CONFIG["vk"]["api_version"]
    body = urllib.parse.urlencode(params).encode()
    raw = http_request(f"https://api.vk.com/method/{method}", data=body, timeout=timeout)
    payload = json.loads(raw.decode("utf-8"))
    if "error" in payload:
        err = payload["error"]
        raise VkError(int(err.get("error_code", -1)), err.get("error_msg", ""), method)
    return payload.get("response")


def build_multipart(fields, files):
    boundary = "----VkAutopostBoundary" + uuid.uuid4().hex
    chunks = []
    for name, value in fields.items():
        chunks.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                f"{value}\r\n"
            ).encode("utf-8")
        )
    for name, (filename, content, content_type) in files.items():
        chunks.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'
                f"Content-Type: {content_type}\r\n\r\n"
            ).encode("utf-8")
        )
        chunks.append(content)
        chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


class VkApi:
    def __init__(self, token, version="5.199", timeout=30):
        self.token = (token or "").strip()
        self.version = version or "5.199"
        self.timeout = timeout

    def call(self, method, **params):
        if not self.token:
            raise VkError(5, "не задан access_token", method)

        clean = {k: v for k, v in params.items() if v is not None}
        clean["access_token"] = self.token
        clean["v"] = self.version
        body = urllib.parse.urlencode(clean).encode()

        last_error = None
        for attempt in range(1, 5):
            try:
                raw = http_request(
                    f"https://api.vk.com/method/{method}",
                    data=body,
                    timeout=self.timeout,
                    retries=1,
                )
            except urllib.error.HTTPError as exc:
                last_error = exc
                if exc.code in RETRY_HTTP_CODES and attempt < 4:
                    time.sleep(attempt * 2)
                    continue
                raise
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_error = exc
                if attempt < 4:
                    time.sleep(attempt * 2)
                    continue
                raise

            payload = json.loads(raw.decode("utf-8"))
            if "error" not in payload:
                return payload.get("response")

            err = payload["error"]
            code = int(err.get("error_code", -1))
            message = err.get("error_msg", "")
            last_error = VkError(code, message, method)
            if code in (1, 6, 9, 10) and attempt < 4:
                wait = attempt * 2 + (5 if code == 9 else 0)
                log.warning("VK API %s: %s (%s), повтор через %s с", method, code, message, wait)
                time.sleep(wait)
                continue
            raise last_error
        raise last_error  # pragma: no cover

    def upload_wall_photo(self, group_id, image_bytes, filename="cover.jpg"):
        server = self.call("photos.getWallUploadServer", group_id=group_id)
        upload_url = (server or {}).get("upload_url")
        if not upload_url:
            raise VkError(-1, "ВК не выдал upload_url для фото", "photos.getWallUploadServer")

        body, content_type = build_multipart(
            {}, {"photo": (filename, image_bytes, "image/jpeg")}
        )
        raw = http_request(
            upload_url,
            data=body,
            headers={"Content-Type": content_type},
            timeout=self.timeout,
        )
        uploaded = json.loads(raw.decode("utf-8"))
        if not uploaded.get("photo") or uploaded.get("photo") in ("[]", ""):
            raise VkError(-1, f"сервер загрузки фото вернул {uploaded}", "photo upload")

        saved = self.call(
            "photos.saveWallPhoto",
            group_id=group_id,
            server=uploaded.get("server"),
            photo=uploaded.get("photo"),
            hash=uploaded.get("hash"),
        )
        if not saved:
            raise VkError(-1, "ВК не сохранил фото", "photos.saveWallPhoto")
        photo = saved[0]
        return f"photo{photo['owner_id']}_{photo['id']}"


# --------------------------------------------------------------------------
# YouTube
# --------------------------------------------------------------------------

CHANNEL_ID_RE = re.compile(r"^UC[\w-]{22}$")
CHANNEL_ID_IN_PAGE = [
    re.compile(r'"channelId"\s*:\s*"(UC[\w-]{22})"'),
    re.compile(r'<link rel="canonical" href="https://www\.youtube\.com/channel/(UC[\w-]{22})"'),
    re.compile(r'<meta itemprop="identifier" content="(UC[\w-]{22})"'),
]


@dataclass
class Video:
    id: str
    title: str
    url: str
    published: datetime
    description: str
    thumbnail: str

    @property
    def published_text(self):
        return self.published.strftime("%d.%m.%Y")


def resolve_channel_id(channel, timeout=30):
    channel = (channel or "").strip()
    if not channel:
        raise ValueError("не указан YouTube-канал")

    if CHANNEL_ID_RE.match(channel):
        return channel

    if "youtube.com/channel/" in channel:
        match = re.search(r"youtube\.com/channel/(UC[\w-]{22})", channel)
        if match:
            return match.group(1)

    if channel.startswith("http://") or channel.startswith("https://"):
        url = channel
    elif channel.startswith("@"):
        url = "https://www.youtube.com/" + channel
    elif re.match(r"^(www\.)?youtube\.com/", channel):
        url = "https://" + channel
    else:
        url = "https://www.youtube.com/@" + channel.lstrip("@")

    page = http_request(url, timeout=timeout).decode("utf-8", "replace")
    for pattern in CHANNEL_ID_IN_PAGE:
        match = pattern.search(page)
        if match:
            return match.group(1)

    raise ValueError(f"не удалось определить ID канала по «{channel}»")


def parse_published(value):
    value = (value or "").strip()
    if not value:
        return datetime.now(timezone.utc)
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return datetime.now(timezone.utc)


def fetch_feed(channel_id, timeout=30):
    url = "https://www.youtube.com/feeds/videos.xml?" + urllib.parse.urlencode(
        {"channel_id": channel_id}
    )
    try:
        raw = http_request(url, timeout=timeout)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise SystemExit(
                f"YouTube вернул 404 для канала {channel_id}. "
                "Проверь ID канала или у канала ещё нет видео."
            )
        raise

    root = ET.fromstring(raw)
    channel_title = (root.findtext(f"{ATOM}title") or "").strip()
    videos = []

    for entry in root.findall(f"{ATOM}entry"):
        video_id = (entry.findtext(f"{YT}videoId") or "").strip()
        if not video_id:
            continue

        group = entry.find(f"{MEDIA}group")
        title = entry.findtext(f"{ATOM}title") or ""
        description = ""
        thumbnails = []

        if group is not None:
            title = group.findtext(f"{MEDIA}title") or title
            description = group.findtext(f"{MEDIA}description") or ""
            for thumb in group.findall(f"{MEDIA}thumbnail"):
                try:
                    width = int(thumb.get("width") or 0)
                except ValueError:
                    width = 0
                thumbnails.append((width, thumb.get("url") or ""))

        title = html.unescape(title).strip()
        description = html.unescape(description).strip()
        best_thumb = max(thumbnails, default=(0, ""))[1]

        videos.append(
            Video(
                id=video_id,
                title=title,
                url=f"https://www.youtube.com/watch?v={video_id}",
                published=parse_published(entry.findtext(f"{ATOM}published")),
                description=description,
                thumbnail=best_thumb,
            )
        )

    videos.sort(key=lambda v: v.published, reverse=True)
    return channel_title, videos


def download_thumbnail(video, timeout=30):
    candidates = []
    if video.thumbnail:
        candidates.append(video.thumbnail)
    for name in ("maxresdefault", "sddefault", "hqdefault", "mqdefault"):
        candidates.append(f"https://i.ytimg.com/vi/{video.id}/{name}.jpg")

    seen = set()
    for url in candidates:
        if not url or url in seen:
            continue
        seen.add(url)
        try:
            data = http_request(url, timeout=timeout, retries=2)
        except Exception:
            continue
        if len(data) > 2_000:
            return data
    return None


# --------------------------------------------------------------------------
# Текст поста
# --------------------------------------------------------------------------

URL_RE = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)
HASHTAG_RE = re.compile(r"#[\wА-Яа-яЁё]+", re.UNICODE)


def build_message(cfg, video, channel_title):
    template = cfg["post"]["template"]
    description = video.description

    if cfg["post"].get("strip_links_from_description", True):
        description = URL_RE.sub("", description)

    description = re.sub(r"[ \t]+\n", "\n", description)
    description = re.sub(r"\n{3,}", "\n\n", description).strip()

    limit = int(cfg["post"].get("description_limit") or 0)
    if limit and len(description) > limit:
        cut = description[:limit]
        if "\n" in cut:
            cut = cut.rsplit("\n", 1)[0]
        description = cut.rstrip() + "…"

    hashtags = (cfg["post"].get("hashtags") or "").strip()
    if cfg["post"].get("add_source_hashtags"):
        found = []
        for tag in HASHTAG_RE.findall(video.description):
            if tag.lower() not in [t.lower() for t in found]:
                found.append(tag)
        if found:
            hashtags = (hashtags + " " + " ".join(found[:5])).strip()

    values = {
        "title": video.title,
        "description": description,
        "url": video.url,
        "hashtags": hashtags,
        "channel": channel_title or "",
        "published": video.published_text,
    }

    message = template
    for key, value in values.items():
        message = message.replace("{" + key + "}", value)

    message = re.sub(r"[ \t]+\n", "\n", message)
    message = re.sub(r"\n{3,}", "\n\n", message).strip()
    return message[:16000]


def skip_reason(cfg, video):
    haystack = f"{video.title}\n{video.description}".lower()
    for keyword in cfg["youtube"].get("exclude_keywords") or []:
        keyword = str(keyword).strip()
        if keyword and keyword.lower() in haystack:
            return f"исключено по слову «{keyword}»"
    required = [str(k).strip() for k in (cfg["youtube"].get("include_keywords") or []) if str(k).strip()]
    if required and not any(k.lower() in haystack for k in required):
        return "нет обязательных слов в названии/описании"
    return None


# --------------------------------------------------------------------------
# ВК: группа и публикация
# --------------------------------------------------------------------------

def mask_token(token):
    token = token or ""
    if len(token) <= 10:
        return "***"
    return token[:6] + "…" + token[-4:]


def get_group_id(cfg):
    raw = str(cfg["vk"].get("group_id") or "").strip()
    if raw:
        raw = raw.rstrip("/")
        if raw.startswith("http"):
            raw = raw.split("/")[-1]
        if raw.startswith("vk.com/"):
            raw = raw.split("/")[-1]
        if raw.lstrip("-").isdigit():
            return abs(int(raw))
        if raw.lower().startswith("club") and raw[4:].isdigit():
            return int(raw[4:])
        if raw.lower().startswith("public") and raw[6:].isdigit():
            return int(raw[6:])

        try:
            resolved = vk_public_call("utils.resolveScreenName", screen_name=raw.lstrip("@"))
        except Exception as exc:
            raise SystemExit(f"Не удалось определить ID группы по «{raw}»: {exc}")
        if not resolved or resolved.get("type") not in ("group", "page"):
            raise SystemExit(f"«{raw}» — это не группа ВК. Укажи числовой ID или ссылку на группу.")
        group_id = int(resolved["object_id"])
        cfg["vk"]["group_id"] = group_id
        save_config(cfg)
        log.info("ID группы определён по короткому имени: %s", group_id)
        return group_id

    raise SystemExit("В конфиге не задан vk.group_id. Запусти: python autopost.py --setup")


def vk_from_config(cfg):
    return VkApi(
        cfg["vk"].get("token", ""),
        cfg["vk"].get("api_version", "5.199"),
        timeout=int(cfg["runtime"].get("http_timeout", 30)),
    )


def publish(cfg, video, channel_title, vk):
    attachments = []
    message = build_message(cfg, video, channel_title)
    if video.url not in message:
        message = (message + "\n\n" + video.url).strip()

    # Ключ сообщества не может загружать фото, поэтому по умолчанию
    # обложку не прикрепляем. Пользовательский токен может это делать.
    if cfg["vk"].get("upload_thumbnail", False):
        image = download_thumbnail(video, timeout=int(cfg["runtime"].get("http_timeout", 30)))
        if image:
            try:
                attachments.append(vk.upload_wall_photo(get_group_id(cfg), image))
            except VkError as exc:
                log.warning("Обложку загрузить не удалось (%s), ВК попробует сам", exc)
        else:
            log.warning("Не удалось скачать обложку для %s", video.id)

    for extra in cfg["vk"].get("extra_attachments") or []:
        extra = str(extra).strip()
        if extra:
            attachments.append(extra)

    # Ссылку YouTube НЕ кладём в attachments: ВК пытается скачать
    # её обложку и падает с link_photo_sizing_rule. В тексте поста
    # ссылка остаётся кликабельной.
    params = {
        "owner_id": -get_group_id(cfg),
        "message": message,
        "from_group": 1 if cfg["vk"].get("from_group", True) else 0,
        "guid": uuid.uuid4().hex,
    }
    if attachments:
        params["attachments"] = ",".join(attachments)
    if cfg["vk"].get("signed"):
        params["signed"] = 1

    response = vk.call("wall.post", **params)
    post_id = int(response["post_id"])
    return f"https://vk.com/wall-{get_group_id(cfg)}_{post_id}"


# --------------------------------------------------------------------------
# Основной сценарий
# --------------------------------------------------------------------------

def ensure_channel_id(cfg):
    channel_id = (cfg["youtube"].get("channel_id") or "").strip()
    channel = (cfg["youtube"].get("channel") or "").strip()

    if channel_id and CHANNEL_ID_RE.match(channel_id):
        return channel_id
    if not channel:
        raise SystemExit("В конфиге не задан YouTube-канал. Запусти: python autopost.py --setup")

    channel_id = resolve_channel_id(channel)
    cfg["youtube"]["channel_id"] = channel_id
    save_config(cfg)
    return channel_id


def cmd_list(cfg):
    channel_id = ensure_channel_id(cfg)
    timeout = int(cfg["runtime"].get("http_timeout", 30))
    channel_title, videos = fetch_feed(channel_id, timeout=timeout)
    print(f"Канал: {channel_title or channel_id} ({channel_id})")
    print(f"Видео в ленте: {len(videos)}\n")
    for video in videos:
        print(f"{video.published.strftime('%Y-%m-%d %H:%M')}  {video.id}  {video.title}")
        print(f"    {video.url}")
    return 0


# --------------------------------------------------------------------------
# Расписание публикаций
# --------------------------------------------------------------------------

WEEKDAY_NAMES = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")


def schedule_settings(cfg):
    schedule = cfg.get("schedule") or {}
    if not schedule.get("enabled", True):
        return None
    try:
        hh, mm = [int(x) for x in str(schedule.get("time", "16:30")).split(":", 1)]
        slot_time = time(hh, mm)
    except (TypeError, ValueError):
        slot_time = time(16, 30)
    weekdays = sorted({int(d) % 7 for d in schedule.get("weekdays", [0, 2, 4])})
    return {
        "time": slot_time,
        "weekdays": weekdays or [0, 2, 4],
        "window": timedelta(minutes=max(1, int(schedule.get("window_minutes", 15)))),
        "per_slot": max(1, int(schedule.get("posts_per_slot", 1))),
    }


def schedule_label(settings):
    days = ", ".join(WEEKDAY_NAMES[d] for d in settings["weekdays"])
    return f"{days} в {settings['time'].strftime('%H:%M')}"


def current_slot(cfg, now=None):
    """Слот, в окно которого попадает текущее время, или None."""
    settings = schedule_settings(cfg)
    if not settings:
        return None
    now = now or datetime.now()
    if now.weekday() not in settings["weekdays"]:
        return None
    slot = datetime.combine(now.date(), settings["time"])
    if slot <= now < slot + settings["window"]:
        return slot
    return None


def next_slot(cfg, now=None):
    """Ближайший будущий слот (для логов)."""
    settings = schedule_settings(cfg)
    if not settings:
        return None
    now = now or datetime.now()
    for shift in range(0, 8):
        day = (now + timedelta(days=shift)).date()
        if day.weekday() not in settings["weekdays"]:
            continue
        slot = datetime.combine(day, settings["time"])
        if slot > now:
            return slot
    return None


def slot_key(slot):
    return slot.strftime("%Y-%m-%dT%H:%M")


def cmd_check(cfg):
    ok = True
    print("Проверка настроек автопостинга\n")

    channel_id = ensure_channel_id(cfg)
    timeout = int(cfg["runtime"].get("http_timeout", 30))
    try:
        channel_title, videos = fetch_feed(channel_id, timeout=timeout)
        print(f"[ok]  YouTube: {channel_title or channel_id} ({channel_id}), видео в ленте: {len(videos)}")
        if videos:
            print(f"      Последнее: {videos[0].published.strftime('%d.%m.%Y')} — {videos[0].title}")
    except Exception as exc:
        ok = False
        print(f"[err] YouTube: {exc}")

    token = cfg["vk"].get("token", "")
    print(f"[..]  ВК: токен {mask_token(token) if token else 'не задан'}")
    if not token:
        ok = False
        print("      Токен не задан. Запусти: python autopost.py --setup")
    else:
        try:
            group_id = get_group_id(cfg)
            vk = vk_from_config(cfg)
            group = (vk.call("groups.getById", group_id=group_id) or {}).get("groups", [{}])[0]
            print(f"[ok]  ВК: группа «{group.get('name')}» (id {group_id})")
            try:
                perms = (vk.call("groups.getTokenPermissions") or {}).get("permissions", [])
                names = [p.get("name") for p in perms]
                print(f"[ok]  ВК: токен сообщества, права: {', '.join(names) or 'нет'}")
                for needed in ("wall", "manage"):
                    if needed not in names:
                        ok = False
                        print(f"      Не хватает права «{needed}» — пересоздай ключ.")
            except VkError:
                # Пользовательский токен: проверим доступ к стене.
                wall = vk.call("wall.get", owner_id=-group_id, count=1)
                count = (wall or {}).get("count", 0)
                print(f"[ok]  ВК: пользовательский токен, доступ к стене есть (постов: {count})")
        except VkError as exc:
            ok = False
            print(f"[err] ВК: {exc}")
            hint = VK_ERROR_HINTS.get(exc.code)
            if hint:
                print(f"      Подсказка: {hint}")
        except Exception as exc:
            ok = False
            print(f"[err] ВК: {exc}")

    settings = schedule_settings(cfg)
    if settings:
        nxt = next_slot(cfg)
        when = nxt.strftime("%d.%m %H:%M") if nxt else "—"
        print(f"[ok]  Расписание: {schedule_label(settings)}, по {settings['per_slot']} видео за слот")
        print(f"      Ближайший слот: {when}")
        try:
            state = load_state(cfg)
        except Exception:
            state = {}
        pending = [
            rec.get("title", vid)
            for vid, rec in (state.get("videos") or {}).items()
            if rec.get("status") not in ("posted", "skipped", "seed")
        ]
        if pending:
            print(f"      Ждут своей очереди: {len(pending)} видео")
    else:
        print("[ok]  Расписание: выключено, публикация сразу после выхода видео")

    print("\nИтог: " + ("всё готово, можно запускать." if ok else "есть ошибки, см. выше."))
    return 0 if ok else 1


def run_once(cfg, dry_run=False, backfill=0, seed=False, force=False):
    state = load_state(cfg)
    videos_state = state.setdefault("videos", {})

    # В режиме проверки состояние НЕ сохраняем: иначе dry-run «съедает»
    # первое реальное срабатывание и публикует старые видео.
    def save():
        if not dry_run:
            save_state(cfg, state)

    # Публикуем только в разрешённые слоты (по умолчанию пн/ср/пт в 16:30).
    # --backfill, --seed, --dry-run и --force работают в обход расписания.
    schedule = schedule_settings(cfg)
    slot = None
    if schedule and not (dry_run or backfill or seed or force):
        slot = current_slot(cfg)
        if slot is None:
            nxt = next_slot(cfg)
            when = nxt.strftime("%d.%m %H:%M") if nxt else "—"
            log.info(
                "Вне расписания (%s). Следующий слот: %s — ждём.",
                schedule_label(schedule),
                when,
            )
            state["last_run"] = datetime.now(timezone.utc).isoformat()
            save()
            return 0
        if state.get("last_slot") == slot_key(slot):
            log.info("Слот %s уже отработан — ждём следующий.", slot.strftime("%d.%m %H:%M"))
            state["last_run"] = datetime.now(timezone.utc).isoformat()
            save()
            return 0
        log.info("Слот расписания %s — публикуем.", slot.strftime("%d.%m %H:%M"))

    channel_id = ensure_channel_id(cfg)
    timeout = int(cfg["runtime"].get("http_timeout", 30))
    channel_title, videos = fetch_feed(channel_id, timeout=timeout)
    log.info("Канал «%s»: видео в ленте — %d", channel_title or channel_id, len(videos))

    if not videos:
        log.info("В ленте пока нет видео — нечего публиковать.")
        state["last_run"] = datetime.now(timezone.utc).isoformat()
        save()
        return 0

    initialized = bool(state.get("initialized"))
    max_posts = max(0, int(cfg["runtime"].get("max_posts_per_run", 3)))
    max_attempts = max(1, int(cfg["runtime"].get("max_attempts", 3)))
    if slot is not None:
        max_posts = min(max_posts, schedule["per_slot"])

    def mark(video, status, extra=None):
        record = videos_state.setdefault(video.id, {})
        record.update(
            {
                "status": status,
                "title": video.title,
                "at": datetime.now(timezone.utc).isoformat(),
            }
        )
        if extra:
            record.update(extra)

    # Первый запуск: всё, что уже есть на канале, считаем старым.
    if not initialized and not backfill and not seed and not dry_run and cfg["youtube"].get("seed_on_first_run", True):
        for video in videos:
            mark(video, "seed")
        state["initialized"] = True
        state["last_run"] = datetime.now(timezone.utc).isoformat()
        save()
        log.info(
            "Первый запуск: %d текущих видео отмечены как старые. "
            "Дальше будут публиковаться только новые.",
            len(videos),
        )
        return 0

    if seed:
        for video in videos:
            mark(video, "seed")
        state["initialized"] = True
        save()
        log.info("Отмечено как старые: %d видео. Новые будут опубликованы позже.", len(videos))
        return 0

    if backfill:
        posted = {vid for vid, rec in videos_state.items() if rec.get("status") == "posted"}
        chosen = [v for v in videos[:backfill] if v.id not in posted]
        chosen.sort(key=lambda v: v.published)
    else:
        pending = [
            v
            for v in videos
            if videos_state.get(v.id, {}).get("status") not in ("posted", "skipped", "seed")
        ]
        pending.sort(key=lambda v: v.published)
        chosen = pending

    if not chosen:
        log.info("Новых видео нет.")
        state["initialized"] = True
        state["last_run"] = datetime.now(timezone.utc).isoformat()
        save()
        return 0

    vk = None if dry_run else vk_from_config(cfg)
    posted_count = 0
    failed_count = 0

    for video in chosen:
        if posted_count >= max_posts:
            log.info("Достигнут лимит публикаций за прогон (%d), остальное — в следующий раз.", max_posts)
            break

        reason = skip_reason(cfg, video)
        if reason:
            log.info("Пропуск «%s»: %s", video.title, reason)
            if not dry_run:
                mark(video, "skipped", {"reason": reason})
            continue

        record = videos_state.get(video.id, {})
        attempts = int(record.get("attempts", 0))
        if record.get("status") == "failed" and attempts >= max_attempts:
            log.warning(
                "«%s» пропущено: %d неудачных попыток подряд.", video.title, attempts
            )
            continue

        if dry_run:
            print("\n" + "=" * 70)
            print(f"БЫЛО БЫ ОПУБЛИКОВАНО: {video.title}")
            print(f"Ссылка: {video.url}")
            print(f"Опубликовано: {video.published_text}")
            print("-" * 70)
            print(build_message(cfg, video, channel_title))
            print("=" * 70)
            posted_count += 1
            continue

        try:
            url = publish(cfg, video, channel_title, vk)
        except VkError as exc:
            failed_count += 1
            record = videos_state.setdefault(video.id, {})
            record["attempts"] = attempts + 1
            record["status"] = "failed"
            record["error"] = str(exc)
            record["at"] = datetime.now(timezone.utc).isoformat()
            hint = VK_ERROR_HINTS.get(exc.code)
            log.error("Не удалось опубликовать «%s»: %s", video.title, exc)
            if hint:
                log.error("Подсказка: %s", hint)
            continue
        except Exception as exc:
            failed_count += 1
            record = videos_state.setdefault(video.id, {})
            record["attempts"] = attempts + 1
            record["status"] = "failed"
            record["error"] = str(exc)
            record["at"] = datetime.now(timezone.utc).isoformat()
            log.exception("Ошибка при публикации «%s»: %s", video.title, exc)
            continue

        mark(video, "posted", {"post": url, "attempts": attempts + 1})
        posted_count += 1
        log.info("Опубликовано: %s — %s", video.title, url)

    state["initialized"] = True
    state["last_run"] = datetime.now(timezone.utc).isoformat()
    if slot is not None and posted_count:
        state["last_slot"] = slot_key(slot)
    save()

    if dry_run:
        log.info("Режим проверки: показано %d видео, ничего не опубликовано.", posted_count)
    else:
        log.info("Готово: опубликовано %d, ошибок %d.", posted_count, failed_count)
    return 0 if failed_count == 0 else 2


# --------------------------------------------------------------------------
# Настройка
# --------------------------------------------------------------------------

def prompt(label, current=""):
    suffix = f" [{current}]" if current else ""
    try:
        value = input(f"{label}{suffix}: ").strip()
    except EOFError:
        value = ""
    return value or current


def cmd_setup(cfg, args):
    print("Настройка автопостинга YouTube → ВК\n")
    print("Нужны: канал YouTube, ID/ссылка группы ВК и ключ доступа ВК")
    print("(Управление группой → Работа с API → Ключи доступа; права: Управление, Стена, Фотографии).\n")

    channel = args.channel or prompt("YouTube-канал (ссылка, @ник или UC...)", cfg["youtube"].get("channel", ""))
    group = args.group_id or prompt("Группа ВК (ID, ссылка или короткое имя)", str(cfg["vk"].get("group_id", "")))

    current_token = cfg["vk"].get("token", "")
    if args.token:
        token = args.token
    else:
        hint = mask_token(current_token) if current_token else ""
        entered = ""
        try:
            entered = getpass.getpass(f"Токен ВК [{hint}]: " if hint else "Токен ВК (ввод скрыт): ").strip()
        except EOFError:
            entered = ""
        token = entered or current_token

    if not channel:
        raise SystemExit("Канал не указан.")
    if not group:
        raise SystemExit("Группа не указана.")
    if not token:
        raise SystemExit("Токен не указан.")

    cfg["youtube"]["channel"] = channel
    cfg["youtube"]["channel_id"] = ""
    cfg["vk"]["group_id"] = group
    cfg["vk"]["token"] = token
    save_config(cfg)
    print(f"\nКонфиг сохранён: {cfg['_config_path']}")

    try:
        channel_id = resolve_channel_id(channel)
        cfg["youtube"]["channel_id"] = channel_id
        save_config(cfg)
        print(f"YouTube: канал найден, ID {channel_id}")
    except Exception as exc:
        print(f"YouTube: не удалось проверить канал — {exc}")
        print("  Проверь ссылку/ник и доступ к youtube.com.")

    try:
        group_id = get_group_id(cfg)
        print(f"ВК: ID группы {group_id} (токен {mask_token(token)})")
    except Exception as exc:
        print(f"ВК: не удалось определить группу — {exc}")

    print("\nДальше: python autopost.py --check")
    return 0


# --------------------------------------------------------------------------
# Планировщик Windows
# --------------------------------------------------------------------------

def decode_console(data):
    for encoding in ("cp866", "cp1251", "utf-8"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace")


def run_schtasks(args):
    result = subprocess.run(args, capture_output=True)
    output = decode_console(result.stdout or b"") + decode_console(result.stderr or b"")
    return result.returncode, output.strip()


def cmd_install_task(cfg, interval=None):
    if os.name != "nt":
        raise SystemExit("Планировщик доступен только в Windows.")

    name = cfg["task"].get("name", "YouTubeVKAutopost")
    interval = int(interval or cfg["task"].get("interval_minutes", 15))
    if interval < 5:
        raise SystemExit("Интервал меньше 5 минут ставить не стоит (и ВК этого не любит).")

    python_exe = Path(sys.executable)
    pythonw = python_exe.with_name("pythonw.exe")
    runner = pythonw if pythonw.exists() else python_exe
    script = BASE_DIR / "autopost.py"
    command = f'"{runner}" "{script}"'

    schedule = schedule_settings(cfg)
    if schedule:
        # Повтор привязываем ко времени слота (16:30), чтобы каждый 15-минутный
        # прогон попадал в разрешённое окно публикации.
        code, output = run_schtasks(
            [
                "schtasks", "/Create", "/TN", name, "/TR", command,
                "/SC", "DAILY", "/ST", schedule["time"].strftime("%H:%M"),
                "/RI", str(interval), "/DU", "23:59", "/F",
            ]
        )
    else:
        code, output = run_schtasks(
            ["schtasks", "/Create", "/TN", name, "/TR", command, "/SC", "MINUTE", "/MO", str(interval), "/F"]
        )
    if code != 0:
        raise SystemExit(f"Не удалось создать задачу: {output}")
    cfg["task"]["interval_minutes"] = interval
    save_config(cfg)
    print(f"Задача «{name}» создана: проверка каждые {interval} мин, команда:\n  {command}")
    if schedule:
        print(f"Публикация по расписанию: {schedule_label(schedule)} "
              f"(по {schedule['per_slot']} видео за слот).")
        print(f"Первый запуск задачи — в {schedule['time'].strftime('%H:%M')}, далее каждые {interval} мин.")
    else:
        print("Расписание выключено: пост выходит сразу после появления видео.")
    print("Задача выполняется, когда пользователь вошёл в систему.")
    print("Проверить: schtasks /Query /TN " + name)
    return 0


def cmd_uninstall_task(cfg):
    if os.name != "nt":
        raise SystemExit("Планировщик доступен только в Windows.")
    name = cfg["task"].get("name", "YouTubeVKAutopost")
    code, output = run_schtasks(["schtasks", "/Delete", "/TN", name, "/F"])
    if code != 0:
        raise SystemExit(f"Не удалось удалить задачу: {output}")
    print(f"Задача «{name}» удалена.")
    return 0


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Автопостинг новых видео с YouTube-канала в группу ВК.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Примеры:\n"
            "  python autopost.py --setup\n"
            "  python autopost.py --check\n"
            "  python autopost.py --backfill 1 --dry-run\n"
            "  python autopost.py --install-task 15\n"
        ),
    )
    parser.add_argument("--config", default=str(CONFIG_PATH), help="путь к config.json")
    parser.add_argument("--once", action="store_true", help="один прогон (по умолчанию)")
    parser.add_argument("--dry-run", action="store_true", help="показать пост, ничего не публиковать")
    parser.add_argument("--list", action="store_true", help="показать последние видео канала")
    parser.add_argument("--check", action="store_true", help="проверить канал, группу и токен")
    parser.add_argument("--seed", action="store_true", help="запомнить текущие видео как старые")
    parser.add_argument("--backfill", type=int, default=0, metavar="N", help="опубликовать N последних видео")
    parser.add_argument("--force", action="store_true", help="опубликовать сейчас, игнорируя расписание")
    parser.add_argument("--setup", action="store_true", help="первичная настройка")
    parser.add_argument("--install-task", nargs="?", const=15, type=int, metavar="МИН", help="создать задачу в Планировщике")
    parser.add_argument("--uninstall-task", action="store_true", help="удалить задачу из Планировщика")
    parser.add_argument("--channel", help="YouTube-канал (для --setup)")
    parser.add_argument("--group-id", help="ID/ссылка группы ВК (для --setup)")
    parser.add_argument("--token", help="токен ВК (для --setup)")
    parser.add_argument("--quiet", action="store_true", help="не писать в консоль, только в лог")
    args = parser.parse_args(argv)

    if sys.stdout is not None:
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    config_path = Path(args.config)
    cfg = load_config(config_path, required=not args.setup)
    setup_logging(cfg, verbose=not args.quiet)

    if args.setup or args.channel or args.group_id or args.token:
        return cmd_setup(cfg, args)
    if args.check:
        return cmd_check(cfg)
    if args.list:
        return cmd_list(cfg)
    if args.install_task is not None:
        return cmd_install_task(cfg, args.install_task)
    if args.uninstall_task:
        return cmd_uninstall_task(cfg)

    try:
        return run_once(cfg, dry_run=args.dry_run, backfill=args.backfill, seed=args.seed, force=args.force)
    except VkError as exc:
        hint = VK_ERROR_HINTS.get(exc.code)
        log.error("ВК: %s", exc)
        if hint:
            log.error("Подсказка: %s", hint)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
