# 🎵 Telegram Music Server

A high-performance, self-hosted **Telegram Music Streaming Server** built with **FastAPI**, **Kurigram**, and **MongoDB**, featuring full **OpenSubsonic API** compatibility and an embedded modern **Web Audio Player**.

Turn any Telegram channel into an unlimited cloud music library and stream your FLACs, MP3s, and M4As to your phone, desktop, or browser with instant seeking.

---

## 🌐 Live Demo

Try the public demo at **[https://tgmusic.duckdns.org/](https://tgmusic.duckdns.org/)**.

Browsing and playback are live from the library; all write actions are disabled and admin details are redacted. Demo accounts: `user` / `user` (player only) and `admin` / `admin` (read-only admin view).

---

## ✨ Key Features

* **⚡ Direct Telegram Streaming:** Streams audio chunks directly from Telegram Data Centers on demand using MTProto byte ranges (`HTTP 206 Partial Content`). No downloading files to disk before playback.
* **🎧 OpenSubsonic API Compatible:** Connect modern music apps like:
  * **Android:** [Symfonium](https://symfonium.app/), Ultrasonic, DSub
  * **iOS:** [Amperfy](https://github.com/BLeeEZ/amperfy), play:Sub, SubStreamer
  * **Desktop:** [Feishin](https://github.com/jeffvli/feishin), [Supersonic](https://github.com/dweomer/supersonic), Strawberry
  * Features supported: Offline caching, gapless playback, album art, search, scrobbling.
* **🌐 Built-in Web Player:** Sleek, modern dark-mode web audio player with queue management, live search, volume controls, and seekbar.
* **🔄 Live Auto-Indexing:** Monitors Telegram channels in real-time. Whenever a new song or album is forwarded or posted, it gets indexed automatically.
* **🏷️ Smart Metadata:** Extracts title, artist, album, duration, and embedded cover art directly from Telegram audio headers and filenames.
* **🐳 Docker Ready:** One-click deployment with `docker compose`.

---

## 🚀 Quick Start

### 1. Clone & Configure

```bash
cd Telegram-Music
cp sample_config.env config.env
```

Edit `config.env` with your credentials:
```env
API_ID=1234567
API_HASH="your_telegram_api_hash"
BOT_TOKEN="123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11"
OWNER_ID=123456789
MUSIC_CHANNELS="-1001234567890"
DATABASE_URL=""
PORT=8087
BASE_URL="https://music.example.com"
SESSION_SECRET="a-long-random-string"
SUBSONIC_USER="admin"
SUBSONIC_PASS="REPLACE_WITH_A_LONG_RANDOM_PASSWORD"
ALLOW_INSECURE_DEFAULTS=0
ALLOWED_ORIGINS="https://music.example.com"
TOKEN_ALLOWED_USERS="123456789"
```

> **Security note:** `SUBSONIC_USER="admin"` is the shipped default username and is fine to keep; it is the **password** that must be long, random, and unique. Replace the sample `SUBSONIC_PASS` value (`REPLACE_WITH_A_LONG_RANDOM_PASSWORD`) before exposing the server. Startup is fail-closed in both env and Mongo-stored settings: a known placeholder password (such as `admin`, `change-me`, `changeme`, `password`, or the sample value), or a `SESSION_SECRET` left unset, refuses to start. `SESSION_SECRET=""` also auto-generates a random secret, but still counts as an unset default for this check. `ALLOW_INSECURE_DEFAULTS=1` is an explicit opt-in for **local development only** — never use it in production. `ALLOWED_ORIGINS` is the list of browser origins allowed to make credentialed cross-origin requests; leaving it empty disables cross-origin access unless `BASE_URL` is set, in which case `BASE_URL` becomes the sole allowed origin. `TOKEN_ALLOWED_USERS` is the comma-separated list of Telegram user ids permitted to request a streaming token with `/token`.

> **Public URL:** Set `BASE_URL` to the public HTTPS URL of the app when deploying behind a reverse proxy (for example `https://music.example.com`). It is used for Telegram bot buttons and links — leaving it empty falls back to `http://localhost:<PORT>`, and Telegram rejects that as an invalid button URL, so `/start` will not be able to reply. It also marks session cookies `Secure` and becomes the default allowed CORS origin. Leave it empty only for local development.

> **Note:** Add your Telegram Bot to your music channel as an administrator (or member with read messages permission).

### 2. Run with Docker Compose

```bash
docker compose up -d
```

### 3. Or Run with Local Python

```bash
pip install -r requirements.txt
python -m Backend
```

Open `http://localhost:8087` in your browser. `8087` is both the application default (`PORT`) and the port exposed and health-checked by the Docker image. For a local Python run you can change `PORT` in `config.env`; the provided `docker-compose.yaml` pins `PORT=8087` and maps `8087:8087`, so container deployments keep using 8087 unless you also edit the Compose file.

---

## 📱 Connecting Subsonic Apps (e.g. Symfonium / Feishin)

In any Subsonic client:
1. **Server URL:** `http://<your-server-ip>:8087/rest` (or your domain/reverse proxy)
2. **Username:** the value of `SUBSONIC_USER` in `config.env`
3. **Password:** the value of `SUBSONIC_PASS` in `config.env`

Enjoy your private, unlimited cloud music library!
