import asyncio
import html
import json
import logging
import os
import re
import xml.etree.ElementTree as ET
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, quote, urlparse

import httpx
from dotenv import load_dotenv
from telegram import Update
from telegram.constants import ChatAction, ParseMode
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

load_dotenv()

LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
logging.basicConfig(
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    level=getattr(logging, LOG_LEVEL, logging.INFO),
)
logger = logging.getLogger("lmstudio-telegram-bot")

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
LM_STUDIO_BASE_URL = os.getenv("LM_STUDIO_BASE_URL", "http://127.0.0.1:1234/v1").strip().rstrip("/")
LM_STUDIO_MODEL = os.getenv("LM_STUDIO_MODEL", "").strip()
LM_STUDIO_API_KEY = os.getenv("LM_STUDIO_API_KEY", "").strip()
SYSTEM_PROMPT = os.getenv(
    "SYSTEM_PROMPT",
    "Bạn là trợ lý AI hữu ích, trả lời ngắn gọn, rõ ràng bằng tiếng Việt nếu người dùng dùng tiếng Việt.",
).strip()
TEMPERATURE = float(os.getenv("TEMPERATURE", "0.7"))
MAX_TOKENS = int(os.getenv("MAX_TOKENS", "1024"))
REQUEST_TIMEOUT_SECONDS = float(os.getenv("REQUEST_TIMEOUT_SECONDS", "120"))
MAX_HISTORY_MESSAGES = int(os.getenv("MAX_HISTORY_MESSAGES", "20"))
TELEGRAM_REPLY_CHUNK_SIZE = 3900

# Weather via wttr.in. Không cần API key.
WTTR_BASE_URL = os.getenv("WTTR_BASE_URL", "https://wttr.in").strip().rstrip("/")
WEATHER_LANGUAGE = os.getenv("WEATHER_LANGUAGE", "vi").strip() or "vi"
WEATHER_TIMEOUT_SECONDS = float(os.getenv("WEATHER_TIMEOUT_SECONDS", "20"))

# RSS/YouTube feed subscription.
FEEDS_FILE = Path(os.getenv("FEEDS_FILE", "feeds.json")).expanduser()
RSS_CHECK_INTERVAL_SECONDS = int(os.getenv("RSS_CHECK_INTERVAL_SECONDS", "600"))
RSS_MAX_ITEMS_PER_CHECK = int(os.getenv("RSS_MAX_ITEMS_PER_CHECK", "5"))
RSS_TIMEOUT_SECONDS = float(os.getenv("RSS_TIMEOUT_SECONDS", "20"))
RSS_SEEN_LIMIT = int(os.getenv("RSS_SEEN_LIMIT", "80"))
HTTP_USER_AGENT = os.getenv(
    "HTTP_USER_AGENT",
    "Mozilla/5.0 (compatible; LMStudioTelegramBot/1.0; +https://telegram.org)",
).strip()

YOUTUBE_CHANNEL_ID_RE = re.compile(r"^UC[\w-]{20,}$")
URL_RE = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)


def _parse_allowed_ids(raw_value: str) -> set[int]:
    allowed_ids: set[int] = set()
    for item in raw_value.replace(";", ",").split(","):
        item = item.strip()
        if not item:
            continue
        try:
            allowed_ids.add(int(item))
        except ValueError:
            logger.warning("Bỏ qua ALLOWED_TELEGRAM_IDS không hợp lệ: %s", item)
    return allowed_ids


ALLOWED_TELEGRAM_IDS = _parse_allowed_ids(os.getenv("ALLOWED_TELEGRAM_IDS", ""))

# Lưu hội thoại trong RAM theo chat_id. Restart bot sẽ mất lịch sử.
chat_histories: dict[int, list[dict[str, str]]] = defaultdict(list)
chat_locks: dict[int, asyncio.Lock] = {}

# Lưu RSS/YouTube feeds trong file JSON để restart bot không mất danh sách feed.
feeds_data: dict[str, Any] = {"version": 1, "chats": {}}
feeds_lock: Optional[asyncio.Lock] = None


async def get_feeds_lock() -> asyncio.Lock:
    global feeds_lock
    if feeds_lock is None:
        feeds_lock = asyncio.Lock()
    return feeds_lock


async def get_chat_lock(chat_id: int) -> asyncio.Lock:
    lock = chat_locks.get(chat_id)
    if lock is None:
        lock = asyncio.Lock()
        chat_locks[chat_id] = lock
    return lock


def build_headers() -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if LM_STUDIO_API_KEY:
        headers["Authorization"] = f"Bearer {LM_STUDIO_API_KEY}"
    return headers


def build_fetch_headers() -> dict[str, str]:
    return {"User-Agent": HTTP_USER_AGENT, "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*"}


def is_allowed(update: Update) -> bool:
    if not ALLOWED_TELEGRAM_IDS:
        return True

    user_id = update.effective_user.id if update.effective_user else None
    chat_id = update.effective_chat.id if update.effective_chat else None
    return any(candidate in ALLOWED_TELEGRAM_IDS for candidate in (user_id, chat_id) if candidate is not None)


async def reject_if_not_allowed(update: Update) -> bool:
    if is_allowed(update):
        return False

    user_id = update.effective_user.id if update.effective_user else "unknown"
    chat_id = update.effective_chat.id if update.effective_chat else "unknown"
    if update.effective_message:
        await update.effective_message.reply_text(
            "Bạn chưa được phép dùng bot này.\n"
            f"user_id={user_id}\nchat_id={chat_id}\n\n"
            "Nếu đây là bot của bạn, hãy thêm ID trên vào ALLOWED_TELEGRAM_IDS trong file .env rồi khởi động lại bot."
        )
    return True


async def get_lmstudio_model(client: httpx.AsyncClient) -> str:
    """Lấy model từ biến môi trường hoặc model đầu tiên LM Studio đang phục vụ."""
    if LM_STUDIO_MODEL:
        return LM_STUDIO_MODEL

    response = await client.get(f"{LM_STUDIO_BASE_URL}/models", headers=build_headers())
    response.raise_for_status()
    data = response.json()
    models = data.get("data") or []
    if not models:
        raise RuntimeError("LM Studio chưa trả về model nào. Hãy load model trong LM Studio rồi Start Server.")
    model_id = models[0].get("id")
    if not model_id:
        raise RuntimeError("Không đọc được model id từ /v1/models của LM Studio.")
    return model_id


async def ask_lmstudio(chat_id: int, user_text: str) -> str:
    timeout = httpx.Timeout(REQUEST_TIMEOUT_SECONDS, connect=10.0)
    async with httpx.AsyncClient(timeout=timeout) as client:
        model = await get_lmstudio_model(client)
        messages: list[dict[str, str]] = []
        if SYSTEM_PROMPT:
            messages.append({"role": "system", "content": SYSTEM_PROMPT})
        messages.extend(chat_histories[chat_id])
        messages.append({"role": "user", "content": user_text})

        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": TEMPERATURE,
            "max_tokens": MAX_TOKENS,
            "stream": False,
        }

        response = await client.post(
            f"{LM_STUDIO_BASE_URL}/chat/completions",
            headers=build_headers(),
            json=payload,
        )
        response.raise_for_status()
        data = response.json()

    try:
        answer = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise RuntimeError(f"LM Studio trả về định dạng không hợp lệ: {data}") from exc

    answer = (answer or "").strip()
    if not answer:
        answer = "LM Studio trả về nội dung rỗng."

    chat_histories[chat_id].append({"role": "user", "content": user_text})
    chat_histories[chat_id].append({"role": "assistant", "content": answer})
    if MAX_HISTORY_MESSAGES > 0 and len(chat_histories[chat_id]) > MAX_HISTORY_MESSAGES:
        chat_histories[chat_id] = chat_histories[chat_id][-MAX_HISTORY_MESSAGES:]

    return answer


def split_for_telegram(text: str, max_size: int = TELEGRAM_REPLY_CHUNK_SIZE) -> list[str]:
    if len(text) <= max_size:
        return [text]

    chunks: list[str] = []
    remaining = text
    while len(remaining) > max_size:
        split_at = remaining.rfind("\n", 0, max_size)
        if split_at < max_size // 2:
            split_at = remaining.rfind(" ", 0, max_size)
        if split_at < max_size // 2:
            split_at = max_size
        chunks.append(remaining[:split_at].strip())
        remaining = remaining[split_at:].strip()
    if remaining:
        chunks.append(remaining)
    return chunks


# -----------------------------
# Formatting commands
# -----------------------------


def get_command_payload(update: Update, context: ContextTypes.DEFAULT_TYPE) -> str:
    """Lấy phần nội dung sau command, giữ khoảng trắng tốt hơn context.args khi có newline."""
    message = update.effective_message
    if not message or not message.text:
        return ""

    # Telegram command có thể là /bold hoặc /bold@BotUsername.
    parts = message.text.split(maxsplit=1)
    if len(parts) > 1:
        return parts[1].strip()

    # Nếu user reply một tin nhắn rồi gõ /bold, dùng nội dung tin nhắn được reply.
    if message.reply_to_message:
        return (message.reply_to_message.text or message.reply_to_message.caption or "").strip()

    return ""


async def send_formatted_text(update: Update, context: ContextTypes.DEFAULT_TYPE, tag: str, label: str) -> None:
    if await reject_if_not_allowed(update):
        return

    message = update.effective_message
    if not message:
        return

    payload = get_command_payload(update, context)
    if not payload:
        await message.reply_text(
            f"Cách dùng: /{label} văn bản\n"
            f"Hoặc reply một tin nhắn rồi gửi /{label}."
        )
        return

    for chunk in split_for_telegram(payload, max_size=3600):
        escaped = html.escape(chunk)
        await message.reply_text(f"<{tag}>{escaped}</{tag}>", parse_mode=ParseMode.HTML)


async def bold_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await send_formatted_text(update, context, "b", "bold")


async def italic_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await send_formatted_text(update, context, "i", "italic")


async def underline_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await send_formatted_text(update, context, "u", "underline")


async def strike_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await send_formatted_text(update, context, "s", "strike")


# -----------------------------
# Weather commands via wttr.in
# -----------------------------


def extract_weather_description(block: dict[str, Any]) -> str:
    translated_key = f"lang_{WEATHER_LANGUAGE}"
    for key in (translated_key, "weatherDesc"):
        values = block.get(key)
        if isinstance(values, list) and values:
            value = values[0].get("value") if isinstance(values[0], dict) else None
            if value:
                return str(value)
    return "Không rõ"


def first_area_value(area: dict[str, Any], key: str) -> str:
    values = area.get(key)
    if isinstance(values, list) and values:
        value = values[0].get("value") if isinstance(values[0], dict) else None
        if value:
            return str(value)
    return ""


def format_weather_report(data: dict[str, Any], requested_location: str) -> str:
    current_list = data.get("current_condition") or []
    if not current_list:
        raise RuntimeError("wttr.in không trả về dữ liệu thời tiết hiện tại.")

    current = current_list[0]
    nearest_area = (data.get("nearest_area") or [{}])[0]
    area_name = first_area_value(nearest_area, "areaName") or requested_location
    region = first_area_value(nearest_area, "region")
    country = first_area_value(nearest_area, "country")
    location_parts = [part for part in (area_name, region, country) if part]
    location_label = ", ".join(location_parts) or requested_location

    weather_days = data.get("weather") or []
    today = weather_days[0] if weather_days else {}
    astronomy = (today.get("astronomy") or [{}])[0]
    hourly = today.get("hourly") or []
    rain_chances: list[int] = []
    for hour in hourly:
        value = str(hour.get("chanceofrain", "")).strip()
        if value.isdigit():
            rain_chances.append(int(value))
    max_rain_chance = max(rain_chances) if rain_chances else None

    lines = [
        f"🌤 Thời tiết hiện tại: {location_label}",
        f"Tình trạng: {extract_weather_description(current)}",
        f"Nhiệt độ: {current.get('temp_C', '?')}°C, cảm giác như {current.get('FeelsLikeC', '?')}°C",
        f"Độ ẩm: {current.get('humidity', '?')}%",
        f"Gió: {current.get('windspeedKmph', '?')} km/h {current.get('winddir16Point', '')}".strip(),
        f"Áp suất: {current.get('pressure', '?')} hPa",
        f"Tầm nhìn: {current.get('visibility', '?')} km",
        f"UV index: {current.get('uvIndex', '?')}",
    ]

    if today:
        forecast_line = f"Hôm nay: thấp nhất {today.get('mintempC', '?')}°C, cao nhất {today.get('maxtempC', '?')}°C"
        if max_rain_chance is not None:
            forecast_line += f", khả năng mưa tối đa {max_rain_chance}%"
        lines.append(forecast_line)

    if astronomy:
        sunrise = astronomy.get("sunrise")
        sunset = astronomy.get("sunset")
        if sunrise or sunset:
            lines.append(f"Mặt trời: mọc {sunrise or '?'}, lặn {sunset or '?'}")

    observation_time = current.get("localObsDateTime") or current.get("observation_time")
    if observation_time:
        lines.append(f"Cập nhật: {observation_time}")

    lines.append("Nguồn: wttr.in")
    return "\n".join(lines)


async def fetch_weather_report(location: str) -> str:
    encoded_location = quote(location, safe="")
    url = f"{WTTR_BASE_URL}/{encoded_location}"
    params = {"format": "j1", "lang": WEATHER_LANGUAGE}
    timeout = httpx.Timeout(WEATHER_TIMEOUT_SECONDS, connect=8.0)
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True, headers={"User-Agent": HTTP_USER_AGENT}) as client:
        response = await client.get(url, params=params)
        response.raise_for_status()
        data = response.json()
    return format_weather_report(data, location)


async def fetch_quick_weather(location: str) -> str:
    encoded_location = quote(location, safe="")
    url = f"{WTTR_BASE_URL}/{encoded_location}"
    params = {"format": "3", "lang": WEATHER_LANGUAGE}
    timeout = httpx.Timeout(WEATHER_TIMEOUT_SECONDS, connect=8.0)
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True, headers={"User-Agent": HTTP_USER_AGENT}) as client:
        response = await client.get(url, params=params)
        response.raise_for_status()
        text = response.text.strip()
    if not text:
        raise RuntimeError("wttr.in trả về nội dung rỗng.")
    return text


async def weather_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await reject_if_not_allowed(update):
        return

    message = update.effective_message
    chat = update.effective_chat
    if not message or not chat:
        return

    location = get_command_payload(update, context)
    if not location:
        await message.reply_text("Cách dùng: /weather Hà Nội\nVí dụ: /weather Singapore")
        return

    await context.bot.send_chat_action(chat_id=chat.id, action=ChatAction.TYPING)
    waiting_message = await message.reply_text("Đang tra cứu thời tiết...")
    try:
        report = await fetch_weather_report(location)
        await waiting_message.edit_text(report)
    except Exception as exc:  # noqa: BLE001
        logger.exception("Không lấy được thời tiết")
        await waiting_message.edit_text(f"Không lấy được thời tiết cho '{location}': {exc}")


async def wttr_text_command(update: Update, context: ContextTypes.DEFAULT_TYPE, raw_text: str) -> None:
    message = update.effective_message
    chat = update.effective_chat
    if not message or not chat:
        return

    location = raw_text[len("@wttr") :].strip(" :\t\n")
    if not location:
        await message.reply_text("Cách dùng: @wttr Hà Nội\nVí dụ: @wttr Singapore")
        return

    await context.bot.send_chat_action(chat_id=chat.id, action=ChatAction.TYPING)
    try:
        await message.reply_text(await fetch_quick_weather(location))
    except Exception as exc:  # noqa: BLE001
        logger.exception("Không lấy được thời tiết nhanh")
        await message.reply_text(f"Không lấy được thời tiết nhanh cho '{location}': {exc}")


# -----------------------------
# RSS/YouTube feed commands
# -----------------------------


def utc_now_text() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def load_feeds() -> None:
    global feeds_data
    if not FEEDS_FILE.exists():
        feeds_data = {"version": 1, "chats": {}}
        return

    try:
        with FEEDS_FILE.open("r", encoding="utf-8") as file:
            loaded = json.load(file)
    except Exception:  # noqa: BLE001
        logger.exception("Không đọc được file feeds: %s", FEEDS_FILE)
        feeds_data = {"version": 1, "chats": {}}
        return

    if not isinstance(loaded, dict):
        loaded = {}
    if not isinstance(loaded.get("chats"), dict):
        loaded["chats"] = {}
    loaded.setdefault("version", 1)
    feeds_data = loaded


def save_feeds_unlocked() -> None:
    FEEDS_FILE.parent.mkdir(parents=True, exist_ok=True)
    temp_file = FEEDS_FILE.with_name(f"{FEEDS_FILE.name}.tmp")
    with temp_file.open("w", encoding="utf-8") as file:
        json.dump(feeds_data, file, ensure_ascii=False, indent=2)
    temp_file.replace(FEEDS_FILE)


def get_chat_feeds_unlocked(chat_id: int) -> list[dict[str, Any]]:
    chats = feeds_data.setdefault("chats", {})
    feeds = chats.setdefault(str(chat_id), [])
    if not isinstance(feeds, list):
        feeds = []
        chats[str(chat_id)] = feeds
    return feeds


def local_name(tag: str) -> str:
    if "}" in tag:
        tag = tag.rsplit("}", 1)[-1]
    if ":" in tag:
        tag = tag.rsplit(":", 1)[-1]
    return tag


def child_text(element: ET.Element, name: str) -> str:
    for child in list(element):
        if local_name(child.tag) == name and child.text:
            return child.text.strip()
    return ""


def direct_children(element: ET.Element, name: str) -> list[ET.Element]:
    return [child for child in list(element) if local_name(child.tag) == name]


def atom_link(entry: ET.Element) -> str:
    fallback = ""
    for link in direct_children(entry, "link"):
        href = (link.attrib.get("href") or "").strip()
        rel = (link.attrib.get("rel") or "alternate").strip().lower()
        if href and rel == "alternate":
            return href
        if href and not fallback:
            fallback = href
        if link.text and not fallback:
            fallback = link.text.strip()
    return fallback


def entry_identity(entry: dict[str, str]) -> str:
    return (entry.get("id") or entry.get("link") or entry.get("title") or "").strip()


def dedupe_keep_order(values: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        value = value.strip()
        if not value or value in seen:
            continue
        seen.add(value)
        result.append(value)
    return result


def parse_feed_xml(content: bytes) -> tuple[str, list[dict[str, str]]]:
    try:
        root = ET.fromstring(content)
    except ET.ParseError as exc:
        raise RuntimeError("URL này không giống RSS/Atom XML hợp lệ.") from exc

    root_type = local_name(root.tag).lower()
    entries: list[dict[str, str]] = []

    if root_type == "feed":  # Atom, bao gồm YouTube feeds/videos.xml
        feed_title = child_text(root, "title") or "Atom Feed"
        for entry in direct_children(root, "entry"):
            title = child_text(entry, "title") or "Không có tiêu đề"
            link = atom_link(entry)
            item_id = child_text(entry, "id") or link or title
            published = child_text(entry, "published") or child_text(entry, "updated")
            entries.append({"id": item_id, "title": title, "link": link, "published": published})
        return feed_title, entries

    # RSS 2.0: <rss><channel><item>...</item></channel></rss>
    channel = None
    if root_type in {"rss", "rdf", "rdf:rdf"}:
        channels = direct_children(root, "channel")
        channel = channels[0] if channels else root
    elif root_type == "channel":
        channel = root

    if channel is not None:
        feed_title = child_text(channel, "title") or "RSS Feed"
        items = direct_children(channel, "item")
        if not items:
            # Một số RDF feed đặt item ở root.
            items = direct_children(root, "item")
        for item in items:
            title = child_text(item, "title") or "Không có tiêu đề"
            link = child_text(item, "link")
            item_id = child_text(item, "guid") or child_text(item, "id") or link or title
            published = child_text(item, "pubDate") or child_text(item, "published") or child_text(item, "updated")
            entries.append({"id": item_id, "title": title, "link": link, "published": published})
        return feed_title, entries

    raise RuntimeError("Chưa hỗ trợ định dạng feed này. Hãy dùng RSS hoặc Atom.")


async def fetch_feed(client: httpx.AsyncClient, feed_url: str) -> tuple[str, list[dict[str, str]]]:
    response = await client.get(feed_url, headers=build_fetch_headers(), follow_redirects=True)
    response.raise_for_status()
    return parse_feed_xml(response.content)


def is_youtube_host(hostname: str) -> bool:
    hostname = hostname.lower()
    if hostname.startswith("www."):
        hostname = hostname[4:]
    return hostname == "youtu.be" or hostname == "youtube.com" or hostname.endswith(".youtube.com")


def youtube_feed_url(channel_id: str) -> str:
    return f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"


def direct_youtube_feed_from_url(source_url: str) -> str:
    parsed = urlparse(source_url)
    hostname = parsed.hostname or ""
    if not is_youtube_host(hostname):
        return ""

    query = parse_qs(parsed.query)
    channel_id = (query.get("channel_id") or [""])[0]
    if channel_id and YOUTUBE_CHANNEL_ID_RE.match(channel_id):
        return youtube_feed_url(channel_id)

    path_parts = [part for part in parsed.path.split("/") if part]
    if path_parts and path_parts[0] == "feeds" and parsed.path.endswith("/videos.xml"):
        return source_url

    if len(path_parts) >= 2 and path_parts[0].lower() == "channel" and YOUTUBE_CHANNEL_ID_RE.match(path_parts[1]):
        return youtube_feed_url(path_parts[1])

    return ""


async def resolve_youtube_feed_url(client: httpx.AsyncClient, source_url: str) -> str:
    direct = direct_youtube_feed_from_url(source_url)
    if direct:
        return direct

    response = await client.get(source_url, headers=build_fetch_headers(), follow_redirects=True)
    response.raise_for_status()
    page = response.text

    patterns = [
        r'"channelId"\s*:\s*"(UC[\w-]{20,})"',
        r'"externalId"\s*:\s*"(UC[\w-]{20,})"',
        r'<meta\s+itemprop="channelId"\s+content="(UC[\w-]{20,})"',
        r'https://www\.youtube\.com/channel/(UC[\w-]{20,})',
        r'/channel/(UC[\w-]{20,})',
    ]
    for pattern in patterns:
        match = re.search(pattern, page)
        if match:
            return youtube_feed_url(match.group(1))

    raise RuntimeError(
        "Không tìm được channel_id từ URL YouTube này. "
        "Hãy thử dùng URL dạng https://www.youtube.com/channel/UC... hoặc URL @handle chính xác."
    )


def normalize_user_source(raw_source: str) -> tuple[str, str]:
    """Trả về (source_url, forced_type). forced_type rỗng nếu tự nhận dạng."""
    source = raw_source.strip().strip("<>")
    if not source:
        raise RuntimeError("Thiếu URL feed hoặc kênh YouTube.")

    if YOUTUBE_CHANNEL_ID_RE.match(source):
        return youtube_feed_url(source), "youtube"

    if source.startswith("@") and len(source) > 1 and " " not in source:
        return f"https://www.youtube.com/{source}", "youtube"

    if source.lower().startswith("www."):
        source = f"https://{source}"
    elif not source.lower().startswith(("http://", "https://")):
        # Cho phép nhập nhanh: youtube.com/@handle hoặc example.com/rss.xml
        source = f"https://{source}"

    return source, ""


async def prepare_feed_subscription(client: httpx.AsyncClient, raw_source: str) -> dict[str, Any]:
    source_url, forced_type = normalize_user_source(raw_source)
    parsed = urlparse(source_url)
    if not parsed.scheme or not parsed.netloc:
        raise RuntimeError("URL không hợp lệ.")

    feed_type = forced_type or ("youtube" if is_youtube_host(parsed.hostname or "") else "rss")
    feed_url = source_url
    if feed_type == "youtube":
        feed_url = await resolve_youtube_feed_url(client, source_url)

    feed_title, entries = await fetch_feed(client, feed_url)
    seen_ids = dedupe_keep_order([entry_identity(entry) for entry in entries])[:RSS_SEEN_LIMIT]

    return {
        "type": feed_type,
        "title": feed_title,
        "url": feed_url,
        "source_url": source_url,
        "added_at": utc_now_text(),
        "last_checked_at": utc_now_text(),
        "seen_ids": seen_ids,
    }


def extract_source_from_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> str:
    payload = get_command_payload(update, context)
    if payload:
        return payload.split()[0].strip()

    message = update.effective_message
    if message and message.reply_to_message:
        replied_text = message.reply_to_message.text or message.reply_to_message.caption or ""
        match = URL_RE.search(replied_text)
        if match:
            return match.group(0)

    return ""


async def add_feed_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await reject_if_not_allowed(update):
        return

    message = update.effective_message
    chat = update.effective_chat
    if not message or not chat:
        return

    source = extract_source_from_message(update, context)
    if not source:
        await message.reply_text(
            "Cách dùng:\n"
            "/add https://example.com/rss.xml\n"
            "/add https://www.youtube.com/@tenkenh\n"
            "/add https://www.youtube.com/channel/UC..."
        )
        return

    waiting_message = await message.reply_text("Đang kiểm tra và thêm feed...")
    timeout = httpx.Timeout(RSS_TIMEOUT_SECONDS, connect=8.0)
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            subscription = await prepare_feed_subscription(client, source)
    except Exception as exc:  # noqa: BLE001
        logger.exception("Không thêm được feed")
        await waiting_message.edit_text(f"Không thêm được feed: {exc}")
        return

    lock = await get_feeds_lock()
    async with lock:
        chat_feeds = get_chat_feeds_unlocked(chat.id)
        existing = next((feed for feed in chat_feeds if feed.get("url") == subscription["url"]), None)
        if existing:
            existing.update(
                {
                    "title": subscription["title"],
                    "source_url": subscription["source_url"],
                    "last_checked_at": utc_now_text(),
                    "seen_ids": subscription["seen_ids"],
                }
            )
            save_feeds_unlocked()
            await waiting_message.edit_text(
                "Feed này đã có trong chat, mình đã cập nhật lại thông tin.\n"
                f"Tên: {subscription['title']}\n"
                f"URL: {subscription['url']}"
            )
            return

        chat_feeds.append(subscription)
        save_feeds_unlocked()

    await waiting_message.edit_text(
        "Đã thêm feed thành công. Bot sẽ kiểm tra bài mới định kỳ.\n"
        f"Loại: {'YouTube' if subscription['type'] == 'youtube' else 'RSS/Atom'}\n"
        f"Tên: {subscription['title']}\n"
        f"URL: {subscription['url']}"
    )


async def feeds_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await reject_if_not_allowed(update):
        return

    message = update.effective_message
    chat = update.effective_chat
    if not message or not chat:
        return

    lock = await get_feeds_lock()
    async with lock:
        feeds = [dict(feed) for feed in get_chat_feeds_unlocked(chat.id)]

    if not feeds:
        await message.reply_text("Chat này chưa có feed nào. Dùng /add <RSS hoặc YouTube URL> để thêm.")
        return

    lines = ["Danh sách feed của chat này:"]
    for index, feed in enumerate(feeds, start=1):
        feed_type = "YouTube" if feed.get("type") == "youtube" else "RSS/Atom"
        lines.append(f"{index}. [{feed_type}] {feed.get('title', 'Không tên')}\n   {feed.get('url', '')}")
    lines.append("\nXóa feed: /remove số_thứ_tự, ví dụ /remove 1")
    await message.reply_text("\n".join(lines))


async def remove_feed_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await reject_if_not_allowed(update):
        return

    message = update.effective_message
    chat = update.effective_chat
    if not message or not chat:
        return

    payload = get_command_payload(update, context)
    if not payload or not payload.split()[0].isdigit():
        await message.reply_text("Cách dùng: /remove số_thứ_tự\nXem số thứ tự bằng /feeds")
        return

    index = int(payload.split()[0]) - 1
    lock = await get_feeds_lock()
    async with lock:
        chat_feeds = get_chat_feeds_unlocked(chat.id)
        if index < 0 or index >= len(chat_feeds):
            await message.reply_text("Số thứ tự feed không hợp lệ. Dùng /feeds để xem danh sách.")
            return
        removed = chat_feeds.pop(index)
        if not chat_feeds:
            feeds_data.get("chats", {}).pop(str(chat.id), None)
        save_feeds_unlocked()

    await message.reply_text(f"Đã xóa feed: {removed.get('title', removed.get('url', 'Không tên'))}")


async def send_feed_update(application: Application, chat_id: int, feed: dict[str, Any], item: dict[str, str]) -> None:
    feed_title = str(feed.get("title") or "Feed")
    item_title = item.get("title") or item.get("link") or "Bài mới"
    item_link = item.get("link") or ""
    published = item.get("published") or ""

    lines = [f"🆕 <b>{html.escape(feed_title)}</b>"]
    if item_link:
        lines.append(f"<a href=\"{html.escape(item_link, quote=True)}\">{html.escape(item_title)}</a>")
    else:
        lines.append(html.escape(item_title))
    if published:
        lines.append(f"Thời gian: {html.escape(published)}")

    await application.bot.send_message(chat_id=chat_id, text="\n".join(lines), parse_mode=ParseMode.HTML)


async def update_feed_state(chat_id: int, feed_url: str, feed_title: str, entries: list[dict[str, str]], error: str = "") -> None:
    current_ids = dedupe_keep_order([entry_identity(entry) for entry in entries])
    lock = await get_feeds_lock()
    async with lock:
        chat_feeds = get_chat_feeds_unlocked(chat_id)
        feed = next((candidate for candidate in chat_feeds if candidate.get("url") == feed_url), None)
        if not feed:
            return
        old_seen = feed.get("seen_ids") if isinstance(feed.get("seen_ids"), list) else []
        feed["seen_ids"] = dedupe_keep_order(current_ids + [str(value) for value in old_seen])[:RSS_SEEN_LIMIT]
        feed["title"] = feed_title or feed.get("title") or "Feed"
        feed["last_checked_at"] = utc_now_text()
        if error:
            feed["last_error"] = error
        else:
            feed.pop("last_error", None)
        save_feeds_unlocked()


async def check_single_feed(application: Application, client: httpx.AsyncClient, chat_id: int, feed: dict[str, Any]) -> None:
    feed_url = str(feed.get("url") or "")
    if not feed_url:
        return

    try:
        feed_title, entries = await fetch_feed(client, feed_url)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Không kiểm tra được feed %s: %s", feed_url, exc)
        await update_feed_state(chat_id, feed_url, str(feed.get("title") or "Feed"), [], error=str(exc))
        return

    old_seen_raw = feed.get("seen_ids") if isinstance(feed.get("seen_ids"), list) else []
    old_seen = {str(value) for value in old_seen_raw if value}

    # Nếu feed cũ chưa có seen_ids thì chỉ khởi tạo, không spam bài cũ.
    new_items: list[dict[str, str]] = []
    if old_seen:
        for entry in entries:
            identity = entry_identity(entry)
            if identity and identity not in old_seen:
                new_items.append(entry)
        new_items = new_items[:RSS_MAX_ITEMS_PER_CHECK]

    await update_feed_state(chat_id, feed_url, feed_title, entries)

    # Gửi bài cũ hơn trước, bài mới nhất sau.
    for item in reversed(new_items):
        try:
            await send_feed_update(application, chat_id, {**feed, "title": feed_title}, item)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Không gửi được cập nhật feed tới chat %s: %s", chat_id, exc)


async def check_all_feeds(application: Application) -> None:
    lock = await get_feeds_lock()
    async with lock:
        snapshots: list[tuple[int, dict[str, Any]]] = []
        for chat_id_text, feeds in feeds_data.get("chats", {}).items():
            if not isinstance(feeds, list):
                continue
            try:
                chat_id = int(chat_id_text)
            except ValueError:
                continue
            for feed in feeds:
                if isinstance(feed, dict):
                    snapshots.append((chat_id, dict(feed)))

    if not snapshots:
        return

    timeout = httpx.Timeout(RSS_TIMEOUT_SECONDS, connect=8.0)
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        for chat_id, feed in snapshots:
            await check_single_feed(application, client, chat_id, feed)


async def feed_polling_loop(application: Application) -> None:
    if RSS_CHECK_INTERVAL_SECONDS <= 0:
        logger.info("RSS_CHECK_INTERVAL_SECONDS <= 0, tắt kiểm tra feed định kỳ.")
        return

    logger.info("Bật kiểm tra RSS/YouTube feed mỗi %s giây", RSS_CHECK_INTERVAL_SECONDS)
    await asyncio.sleep(5)
    while True:
        try:
            await check_all_feeds(application)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.exception("Lỗi trong vòng lặp kiểm tra feed")
        await asyncio.sleep(RSS_CHECK_INTERVAL_SECONDS)


async def post_init(application: Application) -> None:
    application.bot_data["feed_polling_task"] = asyncio.create_task(feed_polling_loop(application))


async def post_shutdown(application: Application) -> None:
    task = application.bot_data.get("feed_polling_task")
    if task:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


# -----------------------------
# Bot commands and LM Studio chat
# -----------------------------


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await reject_if_not_allowed(update):
        return

    await update.effective_message.reply_text(
        "Xin chào! Gửi tin nhắn cho tôi, tôi sẽ chuyển tới LM Studio và trả lời lại ngay trên Telegram.\n\n"
        "Lệnh nhanh:\n"
        "/reset - xóa ngữ cảnh hội thoại hiện tại\n"
        "/status - kiểm tra kết nối LM Studio\n"
        "/model - xem model LM Studio đang dùng\n"
        "/weather <địa điểm> - xem thời tiết hiện tại\n"
        "@wttr <địa điểm> - tra cứu thời tiết nhanh\n"
        "/bold, /italic, /underline, /strike <văn bản> - định dạng chữ\n"
        "/add <RSS hoặc YouTube URL> - thêm feed/kênh YouTube\n"
        "/feeds - xem feed đã thêm\n"
        "/help - hướng dẫn"
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await reject_if_not_allowed(update):
        return

    await update.effective_message.reply_text(
        "Cách dùng:\n"
        "1. Mở LM Studio trên VPS, load model, bật Local Server/OpenAI-compatible server.\n"
        "2. Bot sẽ gọi endpoint cấu hình trong LM_STUDIO_BASE_URL.\n"
        "3. Gửi tin nhắn Telegram như chat bình thường.\n\n"
        "Lệnh LM Studio:\n"
        "- /reset: bắt đầu hội thoại mới.\n"
        "- /status: kiểm tra kết nối LM Studio.\n"
        "- /model: xem model đang dùng.\n\n"
        "Định dạng văn bản:\n"
        "- /bold Xin chào -> chữ đậm.\n"
        "- /italic Xin chào -> chữ nghiêng.\n"
        "- /underline Xin chào -> gạch chân.\n"
        "- /strike Xin chào -> gạch ngang.\n"
        "Bạn cũng có thể reply một tin nhắn rồi gửi /bold, /italic, /underline hoặc /strike.\n\n"
        "Thời tiết:\n"
        "- /weather Hà Nội: xem thời tiết hiện tại chi tiết.\n"
        "- @wttr Hà Nội: xem nhanh một dòng qua wttr.in.\n\n"
        "RSS/YouTube:\n"
        "- /add https://example.com/rss.xml: thêm RSS/Atom feed.\n"
        "- /add https://www.youtube.com/@tenkenh: thêm kênh YouTube.\n"
        "- /feeds: xem danh sách feed.\n"
        "- /remove 1: xóa feed số 1.\n\n"
        "Mẹo:\n"
        "- Nếu bot và LM Studio cùng VPS: dùng http://127.0.0.1:1234/v1.\n"
        "- Nếu chạy khác máy: nên dùng VPN hoặc reverse proxy có bảo mật, không mở LM Studio trần ra Internet."
    )


async def reset_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await reject_if_not_allowed(update):
        return

    chat_id = update.effective_chat.id
    chat_histories.pop(chat_id, None)
    await update.effective_message.reply_text("Đã xóa ngữ cảnh hội thoại của chat này.")


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await reject_if_not_allowed(update):
        return

    timeout = httpx.Timeout(15.0, connect=5.0)
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.get(f"{LM_STUDIO_BASE_URL}/models", headers=build_headers())
            response.raise_for_status()
            data = response.json()
        model_ids = [item.get("id", "unknown") for item in data.get("data", [])]
        models_text = "\n".join(f"- {model}" for model in model_ids) or "Không thấy model nào."
        await update.effective_message.reply_text(
            "Kết nối LM Studio OK.\n"
            f"Base URL: {LM_STUDIO_BASE_URL}\n"
            f"Models:\n{models_text}"
        )
    except Exception as exc:  # noqa: BLE001 - gửi lỗi dễ hiểu về Telegram
        logger.exception("Kiểm tra trạng thái LM Studio thất bại")
        await update.effective_message.reply_text(
            "Không kết nối được LM Studio.\n"
            f"Base URL: {LM_STUDIO_BASE_URL}\n"
            f"Lỗi: {exc}\n\n"
            "Hãy kiểm tra LM Studio đã load model và bấm Start Server chưa."
        )


async def model_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await reject_if_not_allowed(update):
        return

    timeout = httpx.Timeout(15.0, connect=5.0)
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            model = await get_lmstudio_model(client)
        await update.effective_message.reply_text(f"Model đang dùng: {model}")
    except Exception as exc:  # noqa: BLE001
        logger.exception("Không lấy được model")
        await update.effective_message.reply_text(f"Không lấy được model từ LM Studio: {exc}")


async def handle_text_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await reject_if_not_allowed(update):
        return

    message = update.effective_message
    chat = update.effective_chat
    if not message or not chat or not message.text:
        return

    user_text = message.text.strip()
    if not user_text:
        return

    if user_text.lower().startswith("@wttr"):
        await wttr_text_command(update, context, user_text)
        return

    lock = await get_chat_lock(chat.id)
    async with lock:
        await context.bot.send_chat_action(chat_id=chat.id, action=ChatAction.TYPING)
        thinking_message = await message.reply_text("Đang hỏi LM Studio...")
        try:
            answer = await ask_lmstudio(chat.id, user_text)
        except httpx.ConnectError:
            logger.exception("Không kết nối được LM Studio")
            await thinking_message.edit_text(
                "Không kết nối được LM Studio.\n"
                f"Base URL hiện tại: {LM_STUDIO_BASE_URL}\n\n"
                "Nếu bot chạy cùng VPS, hãy dùng http://127.0.0.1:1234/v1 và chắc chắn LM Studio đã Start Server."
            )
            return
        except httpx.HTTPStatusError as exc:
            logger.exception("LM Studio trả về HTTP error")
            body = exc.response.text[:1000] if exc.response is not None else ""
            await thinking_message.edit_text(
                f"LM Studio trả về lỗi HTTP {exc.response.status_code}.\n{body}"
            )
            return
        except Exception as exc:  # noqa: BLE001
            logger.exception("Lỗi khi gọi LM Studio")
            await thinking_message.edit_text(f"Có lỗi khi gọi LM Studio: {exc}")
            return

        chunks = split_for_telegram(answer)
        await thinking_message.edit_text(chunks[0])
        for chunk in chunks[1:]:
            await message.reply_text(chunk)


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.exception("Unhandled Telegram error", exc_info=context.error)


def validate_config() -> None:
    if not TELEGRAM_BOT_TOKEN:
        raise RuntimeError("Thiếu TELEGRAM_BOT_TOKEN. Hãy tạo file .env từ .env.example và điền token BotFather.")
    if not LM_STUDIO_BASE_URL.startswith(("http://", "https://")):
        raise RuntimeError("LM_STUDIO_BASE_URL phải bắt đầu bằng http:// hoặc https://")
    if not WTTR_BASE_URL.startswith(("http://", "https://")):
        raise RuntimeError("WTTR_BASE_URL phải bắt đầu bằng http:// hoặc https://")


def main() -> None:
    validate_config()
    load_feeds()
    logger.info("Khởi động bot Telegram -> LM Studio")
    logger.info("LM Studio base URL: %s", LM_STUDIO_BASE_URL)
    logger.info("Weather base URL: %s", WTTR_BASE_URL)
    logger.info("Feeds file: %s", FEEDS_FILE)
    if ALLOWED_TELEGRAM_IDS:
        logger.info("Đã bật giới hạn ALLOWED_TELEGRAM_IDS: %s", sorted(ALLOWED_TELEGRAM_IDS))
    else:
        logger.warning("ALLOWED_TELEGRAM_IDS đang để trống: bất kỳ ai tìm được bot đều có thể dùng.")

    application = (
        Application.builder()
        .token(TELEGRAM_BOT_TOKEN)
        .concurrent_updates(True)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("reset", reset_command))
    application.add_handler(CommandHandler("status", status_command))
    application.add_handler(CommandHandler("model", model_command))
    application.add_handler(CommandHandler("bold", bold_command))
    application.add_handler(CommandHandler("italic", italic_command))
    application.add_handler(CommandHandler("underline", underline_command))
    application.add_handler(CommandHandler("strike", strike_command))
    application.add_handler(CommandHandler("weather", weather_command))
    application.add_handler(CommandHandler("add", add_feed_command))
    application.add_handler(CommandHandler("feeds", feeds_command))
    application.add_handler(CommandHandler("remove", remove_feed_command))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text_message))
    application.add_error_handler(error_handler)
    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
