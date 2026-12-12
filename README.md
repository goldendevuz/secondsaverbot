# Second Saver

A Telegram bot and Mini App for downloading video or audio from YouTube, Instagram, X, and Facebook.

## Features

- Download videos or audio from YouTube, Instagram, X, and Facebook.
- Choose video quality or audio-only output in the Telegram chat or Mini App.
- Cut YouTube clips up to 15 minutes.
- Identify songs with Shazam from a video, audio file, voice message, or downloaded video.
- Subscribe to YouTube channels, Instagram profiles, RSS/Atom feeds, or pages that expose an RSS feed.
- Receive new subscription items in your Telegram chat, with YouTube previews and download actions.
- Review and resend previous downloads from the Mini App's download history.
- Use the Mini App in Uzbek, Russian, or English.

Live bot: [@SecondSaverBot](https://t.me/SecondSaverBot)

## Setup

Docker Compose is the supported setup. It starts the bot, Redis, a local Telegram Bot API server, Nginx for downloaded files, and an optional Cloudflare tunnel.

1. Copy the environment template:

   ```bash
   cp .env.example .env
   ```

2. Set at least these values in `.env`:

   ```dotenv
   BOT_TOKEN=your_bot_token
   ADMINS=123456,654321
   REDIS_PASSWORD=your_secure_redis_password
   FILES_URL=http://<YOUR_SERVER_IP>:8081/files
   ```

   The template also includes Redis settings (`USE_REDIS`, `REDIS_HOST`, `REDIS_PORT`, `REDIS_DB`), `FEED_INTERVAL`, and `WEBAPP_URL`.

3. Start the services:

   ```bash
   docker compose up --build -d
   ```

   The bot will be available as `@SecondSaverBot` if the supplied `BOT_TOKEN` belongs to that bot.

The default Nginx port is `8081`. Change `NGINX_PORT` in `.env` if needed, and make `FILES_URL` point to the public `/files` URL for this server.

## Subscriptions

Use `/sub <link>` to follow a YouTube channel or playlist, an Instagram profile, an RSS/Atom feed, or a web page that exposes an RSS feed. Use `/subs` to list and remove subscriptions.

The checker runs every `FEED_INTERVAL` seconds, with a default of 900 seconds. New items are sent to subscribers with a preview when one is available. Instagram, X, and Facebook do not provide a native feed here; a separate RSS bridge feed can be subscribed to normally.

## Mini App

The Mini App is available at [https://saver.univel.uz](https://saver.univel.uz). From Telegram, it provides link entry, quality and audio selection, cover images, clip trimming, download progress, history, and chat redelivery.

Set `WEBAPP_URL` to a public HTTPS address that proxies to the bot's port `8080`. To use the included Cloudflare tunnel:

```bash
cloudflared tunnel create secondsaver
cloudflared tunnel route dns secondsaver saver.example.com
```

Then set `WEBAPP_URL`, `COMPOSE_PROFILES=tunnel`, `CLOUDFLARE_TUNNEL_ID`, and `CLOUDFLARE_CREDENTIALS_FILE` in `.env`, as described in `.env.example`.

## Testing

Run the test suite with the project dependencies installed:

```bash
python -m unittest discover -s tests
```

Or run it inside the Compose application container:

```bash
docker compose exec youtubedlbot python -m unittest discover -s /app/tests
```

## License

Second Saver is available under the [MIT License](LICENSE).
