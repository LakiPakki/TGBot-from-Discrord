"""
Telegram -> Discord mirror.

Раз в N минут открывает публичную веб-версию канала (https://t.me/s/<канал>),
находит новые посты и отправляет их в Discord через вебхук
(текст + все картинки поста).
"""
import json
import logging
import os
import re
import sys
import time
from pathlib import Path

import requests
from bs4 import BeautifulSoup, NavigableString, Tag

BASE_DIR = Path(__file__).parent
CONFIG_PATH = BASE_DIR / "config.json"
STATE_PATH = BASE_DIR / "state.json"

DISCORD_TEXT_LIMIT = 1900   # лимит Discord 2000, оставляем запас
DISCORD_MAX_FILES = 10      # максимум файлов в одном сообщении

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    )
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("tg2discord")


# ───────────────────────── конфиг / состояние ─────────────────────────

def load_config() -> dict:
    if not CONFIG_PATH.exists():
        log.error("Не найден config.json")
        sys.exit(1)
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    cfg["telegram_channel"] = cfg["telegram_channel"].strip().lstrip("@")
    cfg["telegram_channel"] = re.sub(r"^https?://t\.me/(s/)?", "", cfg["telegram_channel"]).strip("/")
    # вебхук лучше хранить в переменной окружения (на GitHub - в Secrets)
    webhook = os.environ.get("DISCORD_WEBHOOK_URL") or cfg.get("discord_webhook_url", "")
    if not webhook or "ВСТАВЬ" in webhook:
        log.error("Не задан вебхук: укажи DISCORD_WEBHOOK_URL или discord_webhook_url в config.json")
        sys.exit(1)
    cfg["discord_webhook_url"] = webhook
    if os.environ.get("TELEGRAM_CHANNEL"):
        cfg["telegram_channel"] = os.environ["TELEGRAM_CHANNEL"].strip().lstrip("@")
    cfg.setdefault("interval_minutes", 10)
    cfg.setdefault("post_last_n_on_first_run", 0)
    cfg.setdefault("append_post_link", False)
    return cfg


def load_state() -> dict:
    if STATE_PATH.exists():
        try:
            return json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            log.warning("state.json повреждён, начинаю с нуля")
    return {}


def save_state(state: dict) -> None:
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


# ───────────────────────── парсинг Telegram ─────────────────────────

def wrap(marker: str, inner: str) -> str:
    """Оборачивает текст в markdown-маркер, вынося пробелы наружу."""
    stripped = inner.strip()
    if not stripped:
        return inner
    left = inner[: len(inner) - len(inner.lstrip())]
    right = inner[len(inner.rstrip()):]
    return f"{left}{marker}{stripped}{marker}{right}"


def render(node) -> str:
    """HTML-узел Telegram -> markdown-текст для Discord."""
    if isinstance(node, NavigableString):
        return str(node)
    if not isinstance(node, Tag):
        return ""

    if node.name == "br":
        return "\n"

    inner = "".join(render(c) for c in node.children)
    classes = node.get("class", [])

    if node.name == "i" and "emoji" in classes:
        return node.get_text()
    if node.name == "a":
        href = node.get("href", "")
        if not href or href.startswith("/") or href.startswith("?"):
            return inner  # хэштеги и внутренние ссылки
        if inner.strip() == href or inner.strip() == href.replace("https://", "").replace("http://", ""):
            return href
        return f"[{inner.strip()}]({href})"
    if node.name in ("b", "strong"):
        return wrap("**", inner)
    if node.name in ("i", "em"):
        return wrap("*", inner)
    if node.name == "u":
        return wrap("__", inner)
    if node.name in ("s", "del", "strike"):
        return wrap("~~", inner)
    if node.name == "code":
        return wrap("`", inner)
    if node.name == "pre":
        return f"```\n{node.get_text()}\n```"
    if node.name == "tg-spoiler" or "tgme_widget_message_spoiler" in classes:
        return wrap("||", inner)
    if node.name == "blockquote":
        return "\n".join("> " + line for line in inner.strip().split("\n"))
    return inner


def extract_photo_urls(msg_el) -> list[str]:
    urls = []
    for a in msg_el.select("a.tgme_widget_message_photo_wrap"):
        m = re.search(r"url\(['\"]?(.*?)['\"]?\)", a.get("style", ""))
        if m:
            urls.append(m.group(1))
    return urls


def fetch_posts(channel: str) -> list[dict]:
    """Возвращает посты со страницы канала, от старых к новым."""
    resp = requests.get(f"https://t.me/s/{channel}", headers=HEADERS, timeout=30)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    posts = []
    for el in soup.select("div.tgme_widget_message[data-post]"):
        post_ref = el["data-post"]  # "channel/123"
        post_id = int(post_ref.split("/")[-1])

        # основной текст (не текст из превью ответа на другой пост)
        text = ""
        for t in el.select(".tgme_widget_message_text"):
            if t.find_parent(class_="tgme_widget_message_reply"):
                continue
            text = render(t).strip()
            break

        has_other_media = bool(
            el.select_one(
                ".tgme_widget_message_video_player, .tgme_widget_message_roundvideo_player, "
                ".tgme_widget_message_voice, .tgme_widget_message_document, "
                ".tgme_widget_message_poll"
            )
        )

        posts.append(
            {
                "id": post_id,
                "url": f"https://t.me/{post_ref}",
                "text": text,
                "photos": extract_photo_urls(el),
                "has_other_media": has_other_media,
            }
        )

    posts.sort(key=lambda p: p["id"])
    return posts


# ───────────────────────── отправка в Discord ─────────────────────────

def split_text(text: str, limit: int = DISCORD_TEXT_LIMIT) -> list[str]:
    """Режет длинный текст на куски, стараясь по переносам строк."""
    chunks = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = text.rfind(" ", 0, limit)
        if cut < limit // 2:
            cut = limit
        chunks.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    if text:
        chunks.append(text)
    return chunks


def discord_send(webhook: str, content: str, files: list[tuple[str, bytes]] | None = None) -> None:
    payload = {"content": content, "allowed_mentions": {"parse": []}}
    for attempt in range(5):
        if files:
            multipart = {
                f"files[{i}]": (name, data) for i, (name, data) in enumerate(files)
            }
            resp = requests.post(
                webhook,
                data={"payload_json": json.dumps(payload)},
                files=multipart,
                timeout=60,
            )
        else:
            resp = requests.post(webhook, json=payload, timeout=30)

        if resp.status_code == 429:
            wait = resp.json().get("retry_after", 2)
            log.warning("Discord rate limit, жду %.1f c", wait)
            time.sleep(float(wait) + 0.5)
            continue
        resp.raise_for_status()
        return
    raise RuntimeError("Discord: не удалось отправить после нескольких попыток")


def download_photos(post: dict) -> list[tuple[str, bytes]]:
    files = []
    for i, url in enumerate(post["photos"][:DISCORD_MAX_FILES]):
        try:
            r = requests.get(url, headers=HEADERS, timeout=30)
            r.raise_for_status()
            ext = ".png" if r.headers.get("Content-Type", "").endswith("png") else ".jpg"
            files.append((f"{post['id']}_{i + 1}{ext}", r.content))
        except requests.RequestException as e:
            log.warning("Не скачалась картинка %s: %s", url, e)
    return files


def mirror_post(post: dict, cfg: dict) -> None:
    text = post["text"]
    footer = []
    if post["has_other_media"]:
        footer.append(f"🎞 В оригинале есть видео/файл: {post['url']}")
    if cfg["append_post_link"] and not post["has_other_media"]:
        footer.append(f"🔗 {post['url']}")
    if footer:
        text = (text + "\n\n" if text else "") + "\n".join(footer)

    files = download_photos(post)
    chunks = split_text(text) if text else [""]

    # картинки идут вместе с первым куском текста
    discord_send(cfg["discord_webhook_url"], chunks[0], files or None)
    for chunk in chunks[1:]:
        time.sleep(1)
        discord_send(cfg["discord_webhook_url"], chunk)


# ───────────────────────── основной цикл ─────────────────────────

def run_once(cfg: dict, state: dict) -> None:
    posts = fetch_posts(cfg["telegram_channel"])
    if not posts:
        log.info("Постов на странице не найдено (канал приватный или имя неверное?)")
        return

    last_id = state.get("last_id")

    if last_id is None:
        # первый запуск: не заливаем всю историю
        n = cfg["post_last_n_on_first_run"]
        to_post = posts[-n:] if n > 0 else []
        state["last_id"] = posts[-1]["id"]
        save_state(state)
        log.info("Первый запуск. Запомнил последний пост #%s, отправляю %d шт.", state["last_id"], len(to_post))
    else:
        to_post = [p for p in posts if p["id"] > last_id]

    for post in to_post:
        if not (post["text"] or post["photos"] or post["has_other_media"]):
            state["last_id"] = post["id"]
            save_state(state)
            continue
        log.info("Новый пост #%s -> Discord", post["id"])
        mirror_post(post, cfg)
        state["last_id"] = post["id"]
        save_state(state)
        time.sleep(1)

    if not to_post:
        log.info("Новых постов нет")


def main() -> None:
    cfg = load_config()
    state = load_state()

    # режим для GitHub Actions: одна проверка и выход
    if "--once" in sys.argv:
        log.info("Одна проверка t.me/%s", cfg["telegram_channel"])
        try:
            run_once(cfg, state)
        except Exception as e:
            log.error("Ошибка: %s", e)
            sys.exit(1)
        return

    interval = max(1, int(cfg["interval_minutes"])) * 60
    log.info("Слежу за t.me/%s, интервал %d мин", cfg["telegram_channel"], interval // 60)

    while True:
        try:
            run_once(cfg, state)
        except Exception as e:  # бот не должен падать от сетевых сбоев
            log.error("Ошибка цикла: %s", e)
        time.sleep(interval)


if __name__ == "__main__":
    main()
