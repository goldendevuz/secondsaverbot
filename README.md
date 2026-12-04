# `youtube-dl-bot`

A Telegram bot for downloading videos from different platforms directly in your chats.

**Live Bot**: [@free_yt_dl_bot](https://t.me/free_yt_dl_bot)

## Setup

### Docker (Recommended)

1. Create `.env` file with:

```
BOT_TOKEN=your_bot_token
FILES_URL=vps_endpoint_for_files
ADMIN_ID=your_telegram_id
```

2. Run docker

```
$ docker compose up --build
```

## Subscriptions

`/sub <link>` follows a YouTube channel or playlist, any RSS/Atom feed, or a web page that advertises one; `/subs` lists and removes them. A new item arrives with a preview; for YouTube it is the usual card, so the quality is picked right there. Feeds are checked every `FEED_INTERVAL` seconds (default 900). Instagram, X, TikTok and Facebook publish no feeds of their own; a feed from an RSS bridge works like any other.

## Mini App

Paste a link, pick a quality (or MP3, cover, a trimmed clip), watch the progress and get the file in the chat. Everything you downloaded stays in the history and can be sent again instantly. Languages: Uzbek, Russian, English.

Telegram only opens Mini Apps over HTTPS. Set `WEBAPP_URL` in `.env` to an HTTPS address that forwards to the bot's port `8080`. The compose file ships an optional Cloudflare tunnel for that:

```
$ cloudflared tunnel create secondsaver
$ cloudflared tunnel route dns secondsaver saver.example.com
```

then set `WEBAPP_URL`, `COMPOSE_PROFILES=tunnel`, `CLOUDFLARE_TUNNEL_ID` and `CLOUDFLARE_CREDENTIALS_FILE` (see `.env.example`).

Tests: `python -m unittest discover -s tests` (inside the Docker image or any environment with the dependencies).

## Contributing
Pull requests, bug reports, and feature suggestions are welcome! Please read our [Code of Conduct](https://github.com/anekobtw/youtube-dl-bot/blob/main/CODE_OF_CONDUCT.md)

## License
The project is under [MIT](https://github.com/anekobtw/youtube-dl-bot/blob/main/LICENSE) licence.

> // Maintained with ❤️ by [@anekobtw](https://github.com/anekobtw)
