import asyncio
from typing import Optional
from pyrogram import Client, enums, filters
from pyrogram.handlers import CallbackQueryHandler, MessageHandler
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
        await wait_msg.edit_text(
            f"✅ <b>Track Indexed Successfully!</b>\n\n"
            f"🎵 <b>Title:</b> {data.get('title')}\n"
            f"👤 <b>Artist:</b> {data.get('artist_name')}\n"
            f"💿 <b>Album:</b> {data.get('album_name')}\n"
            f"📦 <b>Format:</b> {data.get('suffix', '').upper()} ({(data.get('size', 0) / (1024*1024)):.2f} MB)\n\n"
            f"▶️ <a href='{stream_link}'>Direct Stream Link</a>",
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
            f"2. <b>Username:</b> <code>{Config.SUBSONIC_USER}</code>\n"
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
    user_id = user.id if user else 0
    username = (user.username or f"tg_{user_id}").lower()
    first_name = (user.first_name or "Listener")

    LOGGER.info(f"Received /token or /subscribe from user: {user_id} (@{username})")

    # Fetch existing tokens for this username or create a new personal token
    tokens = await MusicDB.get_api_tokens()
    user_tok = next((t for t in tokens if t.get("username") == username), None)

    if not user_tok:
        user_tok = await MusicDB.create_api_token(
            name=f"{first_name}'s Token",
            username=username,
            daily_limit_gb=10.0,
            monthly_limit_gb=100.0,
            expires_at=None,
            is_admin=is_owner(user_id),
        )

    base_url = get_base_url()
    token_val = user_tok["token"]
    usage = user_tok.get("usage", {})
    daily_mb = (usage.get("daily_bytes", 0)) / (1024 * 1024)
    daily_limit = user_tok.get("daily_limit_gb", 10.0)

    text = (
        f"🎧 <b>Your Telegram Music Access Pass</b>\n\n"
        f"👤 <b>Listener:</b> {first_name} (<code>@{username}</code>)\n"
        f"🔑 <b>API Token:</b> <code>{token_val}</code>\n"
        f"📊 <b>Daily Bandwidth Quota:</b> <code>{daily_mb:.1f} MB / {daily_limit} GB</code>\n\n"
        f"🌐 <b>Web Player Access:</b>\n"
        f"<a href='{base_url}/player?token={token_val}'>{base_url}/player?token={token_val}</a>\n\n"
        f"📱 <b>Subsonic App Connect:</b>\n"
        f"• <b>Server:</b> <code>{base_url}/rest</code>\n"
        f"• <b>Username:</b> <code>{Config.SUBSONIC_USER}</code>\n"
        f"• <b>Token Auth:</b> <code>{token_val}</code>"
    )

    await message.reply_text(
        text,
        parse_mode=enums.ParseMode.HTML,
        disable_web_page_preview=True,
    )


def register_bot_handlers(bot: Client):
    bot.add_handler(MessageHandler(start_handler, filters.command(["start", "help"]) & filters.private))
    bot.add_handler(MessageHandler(stats_handler, filters.command("stats") & filters.private))
    bot.add_handler(MessageHandler(scan_command_handler, filters.command("scan") & filters.private))
    bot.add_handler(MessageHandler(clear_db_command_handler, filters.command(["cleardb", "clear_database"]) & filters.private))
    bot.add_handler(MessageHandler(user_token_handler, filters.command(["token", "subscribe", "myplan"]) & filters.private))
    bot.add_handler(MessageHandler(direct_audio_upload_handler, filters.private & (filters.audio | filters.document)))
    bot.add_handler(CallbackQueryHandler(callback_query_handler))
    LOGGER.info("Registered all Telegram Bot commands directly on client.")
