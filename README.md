# Секретарь — Telegram bot

Separate Telegram bot for author feedback and voluntary donations in Telegram Stars.

## Features
- Main menu: feedback, support the author, about the bot.
- Text, photo and file feedback is copied to the administrator.
- The administrator replies directly to the copied message; the bot delivers the reply to the sender.
- Voluntary Stars donations, minimum 5 Stars, user chooses the amount.
- Payments are recorded only after Telegram sends `successful_payment`; duplicate charge IDs are ignored.
- Admin-only statistics and recent donation list.
- Gift automation: after the internal donation pool reaches 15 Stars, the bot checks gifts available to bots and sends the least expensive gift that the pool can fully cover. The actual gift price is deducted from the pool only after Telegram confirms success. If no gift fits, the pool remains unchanged.

## Hosting
- Render Free hosts the bot web service.
- Neon Free hosts the separate PostgreSQL database. The free plan currently includes 1 GB per project and 100 compute-hours per month; compute scales to zero after inactivity and resumes on the next connection.
- No Render PostgreSQL database is created or used. This bot does not use the British Club or PIXEL database.

## Deploy on Render
This repository includes a Render Blueprint for the web service only. Review and approve its plan before creating the service.

1. Create a free PostgreSQL project in Neon.
2. In Neon, open the Connect dialog and copy the pooled PostgreSQL connection string. Keep it private.
3. In Render, open the `sekretar-bot` service Environment settings and set:
   - `BOT_TOKEN`: the bot token from BotFather
   - `DATABASE_URL`: the Neon connection string
4. Never commit either secret to GitHub.
5. The service registers its Telegram webhook at startup using `RENDER_EXTERNAL_URL` and `WEBHOOK_SECRET`.

## Important
Neon Free has compute and storage limits. Keep an independent database export/backup because free-tier restore history is limited. Render's free web service may sleep when idle, so the first request after inactivity can take longer.

## Local run
1. Install Python 3.11+.
2. Run `pip install -r requirements.txt`.
3. Set `BOT_TOKEN`, `DATABASE_URL`, `WEBHOOK_SECRET`, and `RENDER_EXTERNAL_URL`.
4. Run `uvicorn app:app --host 0.0.0.0 --port 8000`.
