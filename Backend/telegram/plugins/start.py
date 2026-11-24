import asyncio
import html
from typing import Any, Optional
from pyrogram import Client, enums, filters
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from Backend.config import Config
from Backend.database.db import MusicDB
from Backend.logger import LOGGER
from Backend.metadata.tags import extract_metadata_from_message
from Backend.telegram.scanner import process_audio_message


def is_owner(user_id: Optional[int]) -> bool:
    if not Config.OWNER_ID:
        LOGGER.warning("OWNER_ID is not configured in config.env! Rejecting bot interaction.")
        return False
    return user_id == Config.OWNER_ID


def is_token_allowed(user_id: Optional[int]) -> bool:
    """Only the owner and explicitly configured Telegram user IDs may mint tokens."""
    if user_id is None:
        return False
    if user_id in Config.TOKEN_ALLOWED_USERS:
        return True
    return is_owner(user_id)


def html_escape(value: Any) -> str:
    """Escape dynamic text embedded in Telegram HTML messages."""
    return html.escape("" if value is None else str(value), quote=False)


def get_base_url():
    return Config.BASE_URL or f"http://localhost:{Config.PORT}"


def start_markup():
    base_url = get_base_url()
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🌐 Open Web Music Player", url=base_url),
        ],
        [
            InlineKeyboardButton("📊 Library Stats", callback_data="cb_stats"),
            InlineKeyboardButton("🔄 Scan Channels", callback_data="cb_scan"),
        ],
        [
            InlineKeyboardButton("📱 Subsonic Guide", callback_data="cb_subsonic"),
        ],
    ])


@Client.on_message(filters.command(["start", "help"]) & filters.private, group=10)
async def start_handler(client: Client, message: Message):
    user_id = message.from_user.id if message.from_user else None
    if not is_owner(user_id):
        LOGGER.warning(f"Unauthorized /start attempt from user: {user_id}")
        return await message.reply_text("⛔ <b>Access Denied:</b> This is a private music server bot.", parse_mode=enums.ParseMode.HTML)

    LOGGER.info(f"Received /start from owner: {user_id}")
    base_url = get_base_url()
    stats = await MusicDB.get_stats()
    text = (
        "🎵 <b>Welcome to Telegram Music Server!</b>\n\n"
        "Your private, high-fidelity music streaming cloud powered by Telegram and OpenSubsonic.\n\n"
        f"🎧 <b>Tracks Indexed:</b> <code>{stats.get('tracks', 0)}</code>\n"
        f"🎤 <b>Artists:</b> <code>{stats.get('artists', 0)}</code>\n"
        f"💿 <b>Albums:</b> <code>{stats.get('albums', 0)}</code>\n\n"
        f"🔗 <b>Web Player:</b> <a href='{base_url}'>{base_url}</a>\n"
        f"📡 <b>Subsonic Endpoint:</b> <code>{base_url}/rest</code>\n\n"
        "💡 <i>Tip: You can also forward any FLAC or MP3 directly to this bot to add it instantly to your library!</i>"
    )
    await message.reply_text(
        text,
        reply_markup=start_markup(),
        parse_mode=enums.ParseMode.HTML,
        disable_web_page_preview=True,
    )


@Client.on_message(filters.command("stats") & filters.private, group=10)
async def stats_handler(client: Client, message: Message):
    user_id = message.from_user.id if message.from_user else None
    if not is_owner(user_id):
        return await message.reply_text("⛔ <b>Access Denied.</b>", parse_mode=enums.ParseMode.HTML)

    LOGGER.info(f"Received /stats from owner: {user_id}")
    stats = await MusicDB.get_stats()
    channels = await MusicDB.get_channels()
    text = (
        "📊 <b>Telegram Music Library Stats:</b>\n\n"
        f"• <b>Total Tracks:</b> <code>{stats.get('tracks', 0)}</code>\n"
        f"• <b>Total Artists:</b> <code>{stats.get('artists', 0)}</code>\n"
        f"• <b>Total Albums:</b> <code>{stats.get('albums', 0)}</code>\n"
        f"• <b>Channels Configured:</b> <code>{len(channels)}</code>"
    )
    await message.reply_text(text, parse_mode=enums.ParseMode.HTML)


@Client.on_message(filters.command("scan") & filters.private, group=10)
async def scan_command_handler(client: Client, message: Message):
    user_id = message.from_user.id if message.from_user else None
    if not is_owner(user_id):
        return await message.reply_text("⛔ <b>Access Denied.</b>", parse_mode=enums.ParseMode.HTML)

    LOGGER.info(f"Received /scan from owner: {user_id}")
    from Backend.telegram.scanner import scan_manager
    channels = await MusicDB.get_channels()
    if channels:
        cids = {ch["channel_id"] for ch in channels if ch.get("is_active", True)}
    else:
        cids = set(Config.MUSIC_CHANNELS)

    if not cids:
        return await message.reply_text("❌ No channels configured.")

    await message.reply_text("🔄 <b>Starting background scan on configured channels...</b>", parse_mode=enums.ParseMode.HTML)
    for cid in cids:
        asyncio.create_task(scan_manager.start_scan(cid, resume=True))


@Client.on_message(filters.private & (filters.audio | filters.document), group=10)
async def direct_audio_upload_handler(client: Client, message: Message):
    user_id = message.from_user.id if message.from_user else None
    if not is_owner(user_id):
        return await message.reply_text("⛔ <b>Access Denied.</b>", parse_mode=enums.ParseMode.HTML)

    media = getattr(message, "audio", None) or getattr(message, "document", None)
    if not media:
        return

    wait_msg = await message.reply_text("⏳ Processing audio metadata...", quote=True)
    track_id = await process_audio_message(message)
    if track_id:
        data = extract_metadata_from_message(message) or {}
        base_url = get_base_url()
        stream_link = f"{base_url}/api/stream/{track_id}"
        # Track metadata is user-controlled: escape it before using HTML parse mode.
        title = html_escape(data.get("title"))
        artist = html_escape(data.get("artist_name"))
        album = html_escape(data.get("album_name"))
        suffix = html_escape(data.get("suffix") or "").upper()
        await wait_msg.edit_text(
            f"✅ <b>Track Indexed Successfully!</b>\n\n"
            f"🎵 <b>Title:</b> {title}\n"
            f"👤 <b>Artist:</b> {artist}\n"
            f"💿 <b>Album:</b> {album}\n"
            f"📦 <b>Format:</b> {suffix} ({(data.get('size', 0) / (1024*1024)):.2f} MB)\n\n"
            f"▶️ <a href='{html_escape(stream_link)}'>Direct Stream Link</a>",
            parse_mode=enums.ParseMode.HTML,
            disable_web_page_preview=True,
        )
    else:
        await wait_msg.edit_text("❌ Not a supported audio format or failed to extract metadata.")


@Client.on_callback_query()
async def callback_query_handler(client: Client, query: CallbackQuery):
    user_id = query.from_user.id if query.from_user else None
    if not is_owner(user_id):
        await query.answer("Access Denied", show_alert=True)
        return
    if query.message is None:
        # Inline callbacks have no message to edit; only bot-chat keyboards are supported.
        await query.answer("This action is only available from the bot chat.", show_alert=True)
        return

    data = query.data
    base_url = get_base_url()

    if data == "cb_stats":
        stats = await MusicDB.get_stats()
        text = (
            f"📊 <b>Current Library Stats:</b>\n\n"
            f"• Tracks: <b>{stats.get('tracks', 0)}</b>\n"
            f"• Artists: <b>{stats.get('artists', 0)}</b>\n"
            f"• Albums: <b>{stats.get('albums', 0)}</b>"
        )
        await query.answer()
        await query.message.edit_text(
            text,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🔙 Back", callback_data="cb_back")]
            ]),
            parse_mode=enums.ParseMode.HTML,
        )

    elif data == "cb_scan":
        await query.answer("Starting channel scan in background...", show_alert=True)
        from Backend.telegram.scanner import scan_manager
        channels = await MusicDB.get_channels()
        if channels:
            cids = {ch["channel_id"] for ch in channels if ch.get("is_active", True)}
        else:
            cids = set(Config.MUSIC_CHANNELS)
        for cid in cids:
            asyncio.create_task(scan_manager.start_scan(cid, resume=True))

    elif data == "cb_subsonic":
        text = (
            "📱 <b>Subsonic / OpenSubsonic Setup Guide:</b>\n\n"
            "Connect mobile apps like <b>Symfonium</b>, <b>Amperfy</b>, or desktop <b>Feishin</b>:\n\n"
            f"1. <b>Server URL:</b> <code>{base_url}/rest</code>\n"
            f"2. <b>Username:</b> <code>{html_escape(Config.SUBSONIC_USER)}</code>\n"
            "3. <b>Password:</b> <i>(Configured in your server settings / config.env)</i>\n\n"
            "Supports offline caching, bit-perfect FLAC streaming, and instant seeking!"
        )
        await query.answer()
        await query.message.edit_text(
            text,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🔙 Back", callback_data="cb_back")]
            ]),
            parse_mode=enums.ParseMode.HTML,
        )

    elif data == "cb_exec_cleardb":
        if not is_owner(user_id):
            return await query.answer("Access denied.", show_alert=True)
        await query.answer("Wiping scan database...", show_alert=False)
        from Backend.telegram.scanner import scan_manager
        scan_manager.reset_all_progress()
        res = await MusicDB.clear_scan_database()
        text = (
            "✅ <b>Scan Database Cleared!</b>\n\n"
            f"• Tracks Removed: <code>{res.get('deleted_tracks', 0)}</code>\n"
            f"• Albums Removed: <code>{res.get('deleted_albums', 0)}</code>\n"
            f"• Artists Removed: <code>{res.get('deleted_artists', 0)}</code>\n\n"
            "You can now trigger /scan to start indexing from scratch."
        )
        await query.message.edit_text(
            text,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🔄 Start Scan Now", callback_data="cb_scan")],
                [InlineKeyboardButton("🔙 Main Menu", callback_data="cb_back")],
            ]),
            parse_mode=enums.ParseMode.HTML,
        )

    elif data == "cb_back":
        await query.answer()
        stats = await MusicDB.get_stats()
        text = (
            "🎵 <b>Welcome to Telegram Music Server!</b>\n\n"
            "Your private, high-fidelity music streaming cloud powered by Telegram and OpenSubsonic.\n\n"
            f"🎧 <b>Tracks Indexed:</b> <code>{stats.get('tracks', 0)}</code>\n"
            f"🎤 <b>Artists:</b> <code>{stats.get('artists', 0)}</code>\n"
            f"💿 <b>Albums:</b> <code>{stats.get('albums', 0)}</code>\n\n"
            f"🔗 <b>Web Player:</b> <a href='{base_url}'>{base_url}</a>\n"
            f"📡 <b>Subsonic Endpoint:</b> <code>{base_url}/rest</code>"
        )
        await query.message.edit_text(
            text,
            reply_markup=start_markup(),
            parse_mode=enums.ParseMode.HTML,
            disable_web_page_preview=True,
        )


@Client.on_message(filters.command(["cleardb", "clear_database"]) & filters.private, group=10)
async def clear_db_command_handler(client: Client, message: Message):
    user_id = message.from_user.id if message.from_user else None
    if not is_owner(user_id):
        return await message.reply_text("⛔ <b>Access Denied:</b> Owner privileges required.", parse_mode=enums.ParseMode.HTML)

    stats = await MusicDB.get_stats()
    text = (
        "⚠️ <b>Confirm Database Wipe</b>\n\n"
        f"This will permanently delete:\n"
        f"• <b>{stats.get('tracks', 0)}</b> tracks\n"
        f"• <b>{stats.get('albums', 0)}</b> albums\n"
        f"• <b>{stats.get('artists', 0)}</b> artists\n\n"
        "Your channels, user accounts, and bot credentials will be kept intact.\n\n"
        "Are you sure you want to proceed?"
    )
    markup = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🗑️ Yes, Clear Database", callback_data="cb_exec_cleardb"),
            InlineKeyboardButton("❌ Cancel", callback_data="cb_back"),
        ]
    ])
    await message.reply_text(text, reply_markup=markup, parse_mode=enums.ParseMode.HTML)


@Client.on_message(filters.command(["token", "subscribe", "myplan"]) & filters.private, group=10)
async def user_token_handler(client: Client, message: Message):
    user = message.from_user
    user_id = user.id if user else None
    if not user or not is_token_allowed(user_id):
        LOGGER.warning(f"Unauthorized /token attempt from user: {user_id}")
        return await message.reply_text(
            "⛔ <b>Not authorised:</b> token requests are limited to the bot owner and approved users.",
            parse_mode=enums.ParseMode.HTML,
        )

    username = (user.username or f"tg_{user_id}").lower()
    first_name = user.first_name or "Listener"
    LOGGER.info(f"Issuing a new personal token for user: {user_id} (@{username})")

    # Never reuse or disclose an existing token: a matching username is not
    # proof of ownership and admin-created tokens may carry raw secrets.
    # create_personal_token always mints a fresh non-admin token, so elevated
    # privileges are never granted to non-owner users.
    issued = await MusicDB.create_personal_token(
        username,
        f"{first_name}'s Token",
        user_id=str(user_id),
    )
    if isinstance(issued, tuple):
        user_tok, token_val = issued
    else:
        user_tok, token_val = issued or {}, (issued or {}).get("token", "")
    usage = user_tok.get("usage") or {}
    daily_mb = (usage.get("daily_bytes", 0) or 0) / (1024 * 1024)
    daily_limit = user_tok.get("daily_limit_gb", 0.0) or 0.0
    quota = f"{daily_mb:.1f} MB / {daily_limit} GB" if daily_limit > 0 else "Unlimited"

    safe_first_name = html_escape(first_name)
    safe_username = html_escape(username)
    safe_token = html_escape(token_val)
    base_url = html_escape(get_base_url())

    text = (
        f"🎧 <b>Your Telegram Music Access Pass</b>\n\n"
        f"👤 <b>Listener:</b> {safe_first_name} (<code>@{safe_username}</code>)\n"
        f"🔑 <b>API Token:</b> <code>{safe_token}</code>\n"
        f"📊 <b>Daily Bandwidth Quota:</b> <code>{quota}</code>\n\n"
        f"🌐 <b>Web Player Access:</b>\n"
        f"<a href='{base_url}/player?token={safe_token}'>{base_url}/player?token={safe_token}</a>\n\n"
        f"📱 <b>Subsonic App Connect:</b>\n"
        f"• <b>Server:</b> <code>{base_url}/rest</code>\n"
        f"• <b>Username:</b> <code>{html_escape(Config.SUBSONIC_USER)}</code>\n"
        f"• <b>Token Auth:</b> <code>{safe_token}</code>"
    )

    # The command is private-only and reply_text sends the secret solely to
    # the requester's private chat with this bot.
    await message.reply_text(
        text,
        parse_mode=enums.ParseMode.HTML,
        disable_web_page_preview=True,
    )


def register_bot_handlers(bot: Client):
    """Deprecated no-op: handlers are registered by @Client.on_message decorators.

    Calling add_handler here would register every command a second time.
    Kept only for backwards compatibility with external imports.
    """
    return None
