import asyncio
from pyrogram import Client, enums, filters
from pyrogram.handlers import CallbackQueryHandler, MessageHandler
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from Backend.config import Config
from Backend.database.db import MusicDB
from Backend.logger import LOGGER
from Backend.metadata.tags import extract_metadata_from_message
from Backend.telegram.scanner import process_audio_message, scan_channel


def get_base_url():
    return Config.BASE_URL or f"https://music.example.com"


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


@Client.on_message(filters.command(["start", "help"]), group=10)
async def start_handler(client: Client, message: Message):
    user_id = message.from_user.id if message.from_user else "unknown"
    LOGGER.info(f"Received /start from user: {user_id}")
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


@Client.on_message(filters.command("stats"), group=10)
async def stats_handler(client: Client, message: Message):
    LOGGER.info(f"Received /stats from user: {message.from_user.id if message.from_user else 'unknown'}")
    stats = await MusicDB.get_stats()
    text = (
        "📊 <b>Telegram Music Library Stats:</b>\n\n"
        f"• <b>Total Tracks:</b> <code>{stats.get('tracks', 0)}</code>\n"
        f"• <b>Total Artists:</b> <code>{stats.get('artists', 0)}</code>\n"
        f"• <b>Total Albums:</b> <code>{stats.get('albums', 0)}</code>\n"
        f"• <b>Channels Configured:</b> <code>{len(Config.MUSIC_CHANNELS)}</code>"
    )
    await message.reply_text(text, parse_mode=enums.ParseMode.HTML)


@Client.on_message(filters.command("scan"), group=10)
async def scan_command_handler(client: Client, message: Message):
    LOGGER.info(f"Received /scan from user: {message.from_user.id if message.from_user else 'unknown'}")
    if not Config.MUSIC_CHANNELS:
        return await message.reply_text("❌ No channels configured in MUSIC_CHANNELS.")

    await message.reply_text("🔄 <b>Starting background scan on configured channels...</b>", parse_mode=enums.ParseMode.HTML)
    for ch in Config.MUSIC_CHANNELS:
        asyncio.create_task(scan_channel(ch))


@Client.on_message(filters.private & (filters.audio | filters.document), group=10)
async def direct_audio_upload_handler(client: Client, message: Message):
    media = getattr(message, "audio", None) or getattr(message, "document", None)
    if not media:
        return

    wait_msg = await message.reply_text("⏳ Processing audio metadata...", quote=True)
    success = await process_audio_message(message)
    if success:
        data = extract_metadata_from_message(message)
        base_url = get_base_url()
        track_id = data.get("id", "")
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
        for ch in Config.MUSIC_CHANNELS:
            asyncio.create_task(scan_channel(ch))

    elif data == "cb_subsonic":
        text = (
            "📱 <b>Subsonic / OpenSubsonic Setup Guide:</b>\n\n"
            "Connect mobile apps like <b>Symfonium</b>, <b>Amperfy</b>, or desktop <b>Feishin</b>:\n\n"
            f"1. <b>Server URL:</b> <code>{base_url}/rest</code>\n"
            f"2. <b>Username:</b> <code>{Config.SUBSONIC_USER}</code>\n"
            f"3. <b>Password:</b> <code>{Config.SUBSONIC_PASS}</code>\n\n"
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


def register_bot_handlers(bot: Client):
    bot.add_handler(MessageHandler(start_handler, filters.command(["start", "help"]) & filters.private))
    bot.add_handler(MessageHandler(stats_handler, filters.command("stats") & filters.private))
    bot.add_handler(MessageHandler(scan_command_handler, filters.command("scan") & filters.private))
    bot.add_handler(MessageHandler(direct_audio_upload_handler, filters.private & (filters.audio | filters.document)))
    bot.add_handler(CallbackQueryHandler(callback_query_handler))
    LOGGER.info("Registered all Telegram Bot commands directly on client.")
