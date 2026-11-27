# Changelog

All notable changes to this project are documented in this file.

## [1.1.0] - 2026-11-27

### Added
- Profile preferences for streaming quality, replay gain, autoplay, volume, and the now-playing default view.
- Responsive player and admin pages, including mobile navigation and desktop full-screen mode.
- Broader OpenSubsonic client compatibility and improved streaming error reporting.
- MIT license and a public read-only live demo at https://tgmusic.duckdns.org/.

### Changed
- The now-playing panel now opens with artwork by default instead of synced lyrics.
- `BASE_URL` is documented as required for public HTTPS deployments: it drives Telegram bot buttons/links, secure cookies, and the default CORS origin.
- The test suite is isolated from a developer's local `config.env`, so production-style `BASE_URL` values no longer break unrelated tests.

### Fixed
- Telegram bot commands were never processed because the Pyrogram client and dispatcher were bound to a stale event loop; `/start` and other private commands now work.
- Telegram rejected `/start` reply buttons when `BASE_URL` was empty (`BUTTON_URL_INVALID`).
- Settings load errors, stream failure reasons, dynamic label escaping, and error-page feedback.
- Additional hardening across authentication, streaming, and the web UI.

## [1.0.0]
- Initial release.
