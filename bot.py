# bot.py
import os
import html
import json
import re
import requests
import telebot
import random 
import threading
from dotenv import load_dotenv
from flask import Flask
from logger import log_user_message, log_bot_reply

# ─── Fake Web Server for Render ─────────────────────────────
# Render requires a web service to bind to a port. 
# This creates a tiny invisible website so Render doesn't crash.
app = Flask(__name__)

@app.route('/')
def home():
    return "YT Thumbnail Bot is alive and running! 🤖"

def run_web():
    port = int(os.environ.get('PORT', 10000)) # Render looks for this specific port
    app.run(host='0.0.0.0', port=port)
# ─────────────────────────────────────────────────────────────

# ─── Load Environment ───────────────────────────────────────
load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN")

if not BOT_TOKEN:
    raise ValueError("❌ BOT_TOKEN is missing! Add it to .env file")

bot = telebot.TeleBot(BOT_TOKEN)

# Make sure ADMIN_ID is loaded (strip spaces so comparisons don't silently fail)
ADMIN_ID = (os.getenv("ADMIN_ID") or "").strip()

# Cached once, for the @name shown in inline hints and the welcome text
_BOT_USERNAME = ""

def bot_username() -> str:
    """The bot's @name, fetched at most once. Empty string if the call fails."""
    global _BOT_USERNAME
    if not _BOT_USERNAME:
        try:
            _BOT_USERNAME = bot.get_me().username or ""
        except Exception:
            return ""
    return _BOT_USERNAME

# ─── YouTube URL Patterns ───────────────────────────────────
YOUTUBE_PATTERNS = [
    # Standard watch URL
    r'(?:https?://)?(?:www\.)?youtube\.com/watch\?.*v=([a-zA-Z0-9_-]{11})',
    # Short URL
    r'(?:https?://)?youtu\.be/([a-zA-Z0-9_-]{11})',
    # Embed URL
    r'(?:https?://)?(?:www\.)?youtube\.com/embed/([a-zA-Z0-9_-]{11})',
    # Shorts URL
    r'(?:https?://)?(?:www\.)?youtube\.com/shorts/([a-zA-Z0-9_-]{11})',
    # Live URL
    r'(?:https?://)?(?:www\.)?youtube\.com/live/([a-zA-Z0-9_-]{11})',
]

# Thumbnail quality tiers (highest → lowest) with the real width you get
THUMBNAIL_TIERS = [
    ("maxresdefault", "Max Resolution", 1280),
    ("sddefault",     "Standard (640×480)", 640),
    ("hqdefault",     "High Quality (480×360)", 480),
    ("mqdefault",     "Medium Quality (320×180)", 320),
    ("default",       "Default (120×90)", 120),
]

# Minimum real width per tier, used to spot YouTube's 120×90 placeholder
TIER_MIN_WIDTH = {quality: min_width for quality, _label, min_width in THUMBNAIL_TIERS}

# What inline mode offers. URLs only: Telegram fetches the image itself.
INLINE_TIERS = [
    ("maxresdefault", "1080p"),
    ("sddefault", "640p"),
    ("hqdefault", "480p"),
]

# Cool reactions for when a link is pasted
REACTIONS = ['👍', '🔥', '😎', '🤩', '👀', '🍿', '✨', '💯', '🚀', '🎯', '💅', '🤌']

# YouTube shows its consent/geo page to plain bots, so ask like a browser
YT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}


def extract_video_id(text: str | None) -> str | None:
    """Extract YouTube video ID from a text message."""
    if not text:  # photos, stickers, voice notes etc. have text=None
        return None
    for pattern in YOUTUBE_PATTERNS:
        match = re.search(pattern, text)
        if match:
            return match.group(1)
    return None


def jpeg_size(data: bytes) -> tuple[int, int] | None:
    """
    Read (width, height) straight from JPEG bytes, no extra dependency.
    Used to detect YouTube's 120×90 placeholder returned in place of
    qualities that don't exist for a video.
    """
    if len(data) < 4 or data[0:2] != b"\xff\xd8":
        return None

    i, size = 2, len(data)
    sof_markers = (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                   0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF)

    while i + 9 < size:
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in sof_markers:
            height = int.from_bytes(data[i + 5:i + 7], "big")
            width = int.from_bytes(data[i + 7:i + 9], "big")
            return (width, height) if width and height else None
        if i + 4 > size:
            return None
        segment_length = int.from_bytes(data[i + 2:i + 4], "big")
        if segment_length < 2:
            return None
        i += 2 + segment_length
    return None


def get_best_thumbnail(video_id: str) -> tuple[bytes | None, str, tuple[int, int] | None]:
    """
    Try each thumbnail quality tier from best to worst.
    Returns (image_bytes, quality_label, (width, height)) or
    (None, error_msg, None).
    """
    for quality, label, min_width in THUMBNAIL_TIERS:
        url = f"https://img.youtube.com/vi/{video_id}/{quality}.jpg"
        try:
            response = requests.get(url, timeout=10)
        except requests.RequestException:
            continue

        if response.status_code != 200 or len(response.content) <= 1000:
            continue

        dims = jpeg_size(response.content)
        if dims and dims[0] < min_width:
            continue  # placeholder, this quality isn't available

        return response.content, label, dims

    return None, "No thumbnail found for this video.", None


def available_thumbnails(video_id: str) -> list[tuple[str, tuple[int, int] | None]]:
    """
    Every quality that really exists for this video, with its real size.
    Only used by /info, so the five extra requests are on demand.
    """
    found = []
    for quality, _label, min_width in THUMBNAIL_TIERS:
        url = f"https://img.youtube.com/vi/{video_id}/{quality}.jpg"
        try:
            response = requests.get(url, timeout=10)
        except requests.RequestException:
            continue

        if response.status_code != 200 or len(response.content) <= 1000:
            continue

        dims = jpeg_size(response.content)
        if dims and dims[0] < min_width:
            continue

        found.append((quality, dims))
    return found


def get_video_info(video_id: str) -> dict:
    """Fetch basic video info using oEmbed (no API key needed)."""
    try:
        url = f"https://www.youtube.com/oembed?url=https://www.youtube.com/watch?v={video_id}&format=json"
        resp = requests.get(url, timeout=5)
        if resp.status_code == 200:
            return resp.json()
    except (requests.RequestException, ValueError):
        pass
    return {}


def player_response(page: str) -> dict:
    """
    Pull ytInitialPlayerResponse out of a watch page as JSON.

    No API key and no scraping library: json.raw_decode reads exactly one
    object, so nested braces/quotes in titles and descriptions are fine.
    """
    marker = "ytInitialPlayerResponse"
    index = page.find(marker)
    if index == -1:
        return {}

    start = page.find("{", index)
    if start == -1:
        return {}

    try:
        data, _end = json.JSONDecoder().raw_decode(page[start:])
    except ValueError:
        return {}

    return data if isinstance(data, dict) else {}


def get_video_metadata(video_id: str) -> dict:
    """
    Title, channel, description, tags, views, duration and publish date.

    Read from the watch page because oEmbed has no description or tags.
    oEmbed is the fallback: it survives markup changes, just with less data.
    """
    metadata: dict = {}

    try:
        response = requests.get(
            f"https://www.youtube.com/watch?v={video_id}",
            headers=YT_HEADERS,
            timeout=10,
        )
        if response.status_code == 200:
            player = player_response(response.text)
            details = player.get("videoDetails") or {}
            microformat = (player.get("microformat") or {}).get("playerMicroformatRenderer") or {}

            metadata["title"] = details.get("title")
            metadata["channel"] = details.get("author")
            metadata["description"] = details.get("shortDescription")
            metadata["tags"] = details.get("keywords") or []
            metadata["views"] = details.get("viewCount")
            metadata["seconds"] = details.get("lengthSeconds")
            metadata["published"] = microformat.get("publishDate") or microformat.get("uploadDate")
    except (requests.RequestException, ValueError):
        pass

    if not metadata.get("title"):
        info = get_video_info(video_id)
        if info.get("title"):
            metadata["title"] = info.get("title")
            metadata["channel"] = metadata.get("channel") or info.get("author_name")

    return {key: value for key, value in metadata.items() if value}


def format_duration(seconds) -> str | None:
    """253 -> 4:13, 3725 -> 1:02:05."""
    try:
        total = int(seconds)
    except (TypeError, ValueError):
        return None
    if total <= 0:
        return None

    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def format_count(value) -> str | None:
    """1234567 -> 1,234,567."""
    try:
        return f"{int(value):,}"
    except (TypeError, ValueError):
        return None


def shorten(text, limit: int) -> str:
    """Collapse whitespace and cut long descriptions so the card stays tidy."""
    collapsed = " ".join(str(text).split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 1].rstrip() + "…"


def trim_escaped(text: str, limit: int) -> str:
    """Shorten already-escaped HTML without leaving half an entity (&am…)."""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    cut = re.sub(r"&[a-zA-Z#0-9]*$", "", cut)
    return cut.rstrip() + "…"


def build_info_card(
    video_id: str,
    metadata: dict,
    qualities: list[tuple[str, tuple[int, int] | None]],
) -> str:
    """The /info card: title, channel, description, tags and real sizes."""
    title = trim_escaped(html.escape(shorten(metadata.get("title") or "Unknown title", 200)), 200)
    channel = trim_escaped(html.escape(shorten(metadata.get("channel") or "Unknown channel", 100)), 100)

    lines = [
        f"ℹ️ <b>{title}</b>",
        f"📺 <i>{channel}</i>",
    ]

    facts = []
    duration = format_duration(metadata.get("seconds"))
    if duration:
        facts.append(f"⏱️ {duration}")
    views = format_count(metadata.get("views"))
    if views:
        facts.append(f"👁️ {views} views")
    published = str(metadata.get("published") or "")[:10]
    if published:
        facts.append(f"📅 {html.escape(published)}")
    if facts:
        lines.append("  ·  ".join(facts))

    if qualities:
        sizes = [
            f"{dims[0]}×{dims[1]}" if dims else str(quality)
            for quality, dims in qualities
        ]
        lines.append("🖼️ <b>Available</b>: " + trim_escaped(html.escape(", ".join(sizes)), 250))
    else:
        lines.append("🖼️ <b>Available</b>: no thumbnail found")

    description = shorten(metadata.get("description") or "", 900)
    if description:
        lines.append(
            "📝 <b>Description</b>\n"
            + trim_escaped(html.escape(description), 900)
        )

    tags = metadata.get("tags") or []
    if tags:
        joined = shorten(", ".join(str(tag) for tag in tags), 250)
        lines.append("🏷️ <b>Tags</b>: " + trim_escaped(html.escape(joined), 250))

    lines.append(f'🔗 <a href="https://youtu.be/{video_id}">Watch on YouTube</a>')
    return "\n\n".join(lines)


# ─── Inline mode helpers ────────────────────────────────────

def inline_thumbnail_results(video_id: str) -> list:
    """
    One InlineQueryResultPhoto per quality that really exists.

    Inline results carry URLs instead of bytes (Telegram downloads the image),
    but each tier is still probed with jpeg_size() so a missing 1080p is never
    offered as a grey 120×90 placeholder. A private/removed video also returns
    nothing, which the caller turns into a hint.
    """
    results = []
    for quality, label in INLINE_TIERS:
        url = f"https://img.youtube.com/vi/{video_id}/{quality}.jpg"
        try:
            response = requests.get(url, timeout=5)
        except requests.RequestException:
            continue

        if response.status_code != 200 or len(response.content) <= 1000:
            continue

        dims = jpeg_size(response.content)
        if dims and dims[0] < TIER_MIN_WIDTH[quality]:
            continue  # placeholder, this quality isn't available

        extra = {}
        if dims:
            extra["photo_width"], extra["photo_height"] = dims

        results.append(
            telebot.types.InlineQueryResultPhoto(
                id=f"{video_id}-{quality}",
                photo_url=url,
                thumbnail_url=f"https://img.youtube.com/vi/{video_id}/mqdefault.jpg",
                title=label,
                description=f"https://youtu.be/{video_id}",
                caption=f"{label} — https://youtu.be/{video_id}",
                **extra,
            )
        )

    return results


def inline_hint(title: str, description: str) -> telebot.types.InlineQueryResultArticle:
    """A single tappable result so the inline strip is never empty."""
    username = bot_username()
    hint_text = "🎬 Send a YouTube link to the thumbnail bot and pick a size."
    if username:
        hint_text = f"🎬 Send a YouTube link to @{username} and pick a size."

    return telebot.types.InlineQueryResultArticle(
        id="hint",
        title=title,
        description=description,
        input_message_content=telebot.types.InputTextMessageContent(message_text=hint_text),
    )


# ─── Bot Handlers ───────────────────────────────────────────

# ─── Welcome Message ────────────────────────────────────────
@bot.message_handler(commands=['start', 'help'])
def send_welcome(message):
    log_user_message(bot, message)
    
    # 👇 Direct image URL (must end in .jpg/.png, not an imgbb page link)
    WELCOME_IMAGE_URL = "https://i.ibb.co/N6FNHwhV/photo-2026-06-09-14-05-11.jpg" 

    username = bot_username()
    inline_line = (
        f"▸ In any chat, type <code>@{username}</code> + a link 🔎\n" if username else ""
    )
    
    welcome_text = (
        "🎬 <b>YT Thumbnail Grabber</b> ⚡\n\n"
        "Drop a YouTube link, get the highest quality thumbnail. Simple.\n\n"
        "▸ Supports <code>watch</code>, <code>shorts</code>, <code>live</code> & <code>embed</code> links\n"
        "▸ Always grabs 1080p first 🖼️\n"
        + inline_line
        + "▸ <code>/info your-link</code> gives title, description & tags 📝\n\n"
        '🛠️ Made by <a href="https://github.com/SouravGiri-007">Shane</a>\n\n'
        "<i>Send a link to try it out 👇</i>"
    )
    
    sent = False
    if WELCOME_IMAGE_URL: # If you added an image URL, send photo
        try:
            bot.send_photo(
                chat_id=message.chat.id,
                photo=WELCOME_IMAGE_URL,
                caption=welcome_text,
                parse_mode="HTML"
            )
            sent = True
        except Exception as e:
            print(f"Welcome image error: {e}")

    if not sent: # Otherwise, just send text
        try:
            bot.reply_to(message, welcome_text, parse_mode="HTML")
        except Exception as e:
            print(f"Welcome message error: {e}")

    log_bot_reply(bot, message, video_title="Start/Help message")


# ─── /info: full metadata, only when the user asks ──────────
@bot.message_handler(commands=['info'])
def send_info(message):
    log_user_message(bot, message)

    video_id = extract_video_id(message.text)
    if not video_id:
        bot.reply_to(
            message,
            "Usage: <code>/info https://youtu.be/VIDEO_ID</code>",
            parse_mode="HTML",
        )
        return

    status = bot.reply_to(message, "Reading video info... ⏳")

    metadata = get_video_metadata(video_id)
    qualities = available_thumbnails(video_id)
    card = build_info_card(video_id, metadata, qualities)

    try:
        bot.edit_message_text(
            card,
            chat_id=status.chat.id,
            message_id=status.message_id,
            parse_mode="HTML",
        )
        card_sent = card
    except telebot.apihelper.ApiException:
        try:
            bot.send_message(message.chat.id, card, parse_mode="HTML")
            card_sent = card
        except telebot.apihelper.ApiException as e:
            print(f"Sending info card failed: {e}")
            card_sent = ""

    log_bot_reply(
        bot,
        message,
        video_id=video_id,
        video_title=card_sent and (metadata.get("title") or "Unknown Title"),
    )


# ─── Inline mode: @bot <link> in any chat ───────────────────
# The user sends the thumbnail as their own message; the bot never joins.
# Requires BotFather: /mybots → Bot Settings → Inline Mode → Turn on.
@bot.inline_handler(func=lambda query: True)
def handle_inline(query):
    video_id = extract_video_id(query.query)

    if video_id:
        try:
            results = inline_thumbnail_results(video_id)
        except Exception as e:
            print(f"Inline thumbnail lookup failed: {e}")
            results = []

        if not results:
            results = [inline_hint(
                "No thumbnail found",
                f"YouTube has no usable image for {video_id}",
            )]
        cache_time = 300
    else:
        results = [inline_hint(
            "Paste a YouTube link",
            "watch, shorts, live and youtu.be links all work",
        )]
        cache_time = 1

    try:
        bot.answer_inline_query(
            query.id,
            results,
            cache_time=cache_time,
            switch_pm_text="Open the bot for title, tags & more",
            switch_pm_parameter="inline_mode",
        )
    except telebot.apihelper.ApiException as e:
        print(f"answer_inline_query failed: {e}")


# ─── DIY LIVEGRAM: Send Admin's reply back to User ─────────
# NOTE: registered before the catch-all private handler, otherwise the
# catch-all swallows every admin reply and this never runs.
@bot.message_handler(func=lambda message: bool(ADMIN_ID) and str(message.from_user.id) == ADMIN_ID and message.reply_to_message)
def handle_admin_reply(message):
    """When you reply to a forwarded message, it sends it back to the user."""
    if message.reply_to_message.forward_from:
        user_id = message.reply_to_message.forward_from.id
        try:
            bot.send_message(user_id, message.text or " ")
        except Exception as e:
            bot.reply_to(message, f"❌ Failed to send: {e}")
    else:
        bot.reply_to(message, "❌ Couldn't find the user. They might have privacy settings blocking this.")


# ─── Handle all user messages ───────────────────────────────
@bot.message_handler(func=lambda message: message.chat.type == "private")
def handle_message(message):
    video_id = extract_video_id(message.text)
    is_admin = bool(ADMIN_ID) and str(message.from_user.id) == ADMIN_ID

    # If YOU (the admin) send a message that is NOT a YouTube link, just ignore it
    if is_admin and not video_id:
        return

    # ──────────────────────────────────────────────────────
    # 1. IF IT'S A YOUTUBE LINK -> FETCH THUMBNAIL
    # ──────────────────────────────────────────────────────
    if video_id:
        log_user_message(bot, message)

        # Random Reaction
        try:
            chosen_reaction = random.choice(REACTIONS)
            bot.set_message_reaction(
                chat_id=message.chat.id,
                message_id=message.message_id,
                reaction=[telebot.types.ReactionTypeEmoji(chosen_reaction)]
            )
        except Exception:
            pass 

        # Status Messages
        status_msg = bot.reply_to(message, "Fetching thumbnail... ⏳")

        thumbnail_bytes, quality_or_error, dims = get_best_thumbnail(video_id)

        if not thumbnail_bytes:
            bot.edit_message_text("❌ Failed to fetch thumbnail.", chat_id=status_msg.chat.id, message_id=status_msg.message_id)
            log_bot_reply(bot, message, video_id=video_id, video_title=f"Failed: {quality_or_error}")
            return

        bot.edit_message_text("Sending... 📤", chat_id=status_msg.chat.id, message_id=status_msg.message_id)

        video_info = get_video_info(video_id)
        video_title = video_info.get("title", "Unknown Title")
        channel_name = video_info.get("author_name", "Unknown Channel")

        # Real size from the JPEG, so the caption never claims a size the
        # file doesn't have (maxresdefault is 1280×720 for most videos).
        size_text = f"{dims[0]}×{dims[1]}" if dims else ""

        # HTML + escaping: titles/channels containing _ * [ ` don't break parsing
        caption = (
            f"🖼️ <b>Thumbnail</b> — <code>{html.escape(quality_or_error)}</code>"
            + (f" · <code>{size_text}</code>" if size_text else "")
            + f"\n\n"
            f"🎬 <b>{html.escape(str(video_title))}</b>\n"
            f"📺 <i>{html.escape(str(channel_name))}</i>\n\n"
            f'🔗 <a href="https://youtu.be/{video_id}">Watch on YouTube</a>'
        )

        try:
            bot.send_photo(chat_id=message.chat.id, photo=thumbnail_bytes, caption=caption, parse_mode="HTML")
        except telebot.apihelper.ApiException:
            try:
                bot.send_document(
                    chat_id=message.chat.id,
                    document=thumbnail_bytes,
                    visible_file_name=f"{video_id}_thumbnail.jpg",
                    caption=caption,
                    parse_mode="HTML"
                )
            except telebot.apihelper.ApiException as e:
                print(f"Sending thumbnail failed: {e}")

        try:
            bot.delete_message(chat_id=status_msg.chat.id, message_id=status_msg.message_id)
        except telebot.apihelper.ApiException:
            pass  # already gone / too old to delete

        log_bot_reply(bot, message, video_id=video_id, video_title=video_title, thumbnail_bytes=thumbnail_bytes)
        
        return # Stop here, don't run the Livegram code below

    # ──────────────────────────────────────────────────────
    # 2. IF IT'S NOT A YOUTUBE LINK -> DIY LIVEGRAM (Forward to you)
    # ──────────────────────────────────────────────────────
    log_user_message(bot, message)

    if not ADMIN_ID:
        return  # nothing to forward to

    try:
        # Forward the user's message to you
        bot.forward_message(chat_id=ADMIN_ID, from_chat_id=message.chat.id, message_id=message.message_id)
        
        # Escape name to prevent parsing crashes (e.g., names with _ or .)
        safe_name = html.escape(message.from_user.first_name or "User")
        safe_id = message.from_user.id
        
        # Send yourself a guide on how to reply (using HTML instead of Markdown)
        bot.send_message(
            ADMIN_ID, 
            f"↩️ <i>Reply to the message above to chat with</i> {safe_name} (<code>{safe_id}</code>)", 
            parse_mode="HTML"
        )
    except Exception as e:
        print(f"Forwarding error: {e}")


# ─── Start the Bot ──────────────────────────────────────────
def skip_pending_updates():
    """
    Mark already-queued updates as read so a restart doesn't replay old
    messages. Deliberately NOT fatal: pyTelegramBotAPI's own skip_pending=True
    runs a private __skip_updates() *before* its retry loop, so a 409 from a
    second instance polling the same token crashes the process instantly.
    """
    try:
        bot.get_updates(offset=-1, timeout=0)
    except telebot.apihelper.ApiTelegramException as e:
        # ASCII only: an emoji here raised UnicodeEncodeError on cp1252 consoles,
        # which would crash the handler that is supposed to prevent crashes.
        print(f"WARNING: could not drop pending updates ({e}) - continuing.")
    except requests.RequestException as e:
        print(f"WARNING: network error while dropping pending updates ({e}) - continuing.")


if __name__ == "__main__":
    # 1. Start the fake web server in a separate background thread
    threading.Thread(target=run_web, daemon=True).start()
    
    # 2. Start the Telegram Bot
    print("🤖 YouTube Thumbnail Bot is running...")
    try:
        bot.delete_webhook()   # ← This removes Livegram's webhook
    except telebot.apihelper.ApiTelegramException as e:
        print(f"delete_webhook failed ({e}) - continuing.")

    # Drop stale updates ourselves (a 409 here must not kill the process).
    skip_pending_updates()

    # skip_pending=False is intentional: infinity_polling already retries every
    # 3s when another instance holds the poll, so a Render/Wispbyte overlap no
    # longer crash-loops. Stop the other instance to actually take over.
    bot.infinity_polling(skip_pending=False, timeout=30, long_polling_timeout=25)
