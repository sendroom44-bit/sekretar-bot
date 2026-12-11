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

## Deploy on Render
This repository includes a Render Blueprint that provisions a web service and a PostgreSQL database. The Blueprint must be reviewed and approved in Render before resources are created.

Set `BOT_TOKEN` in the service Environment settings. Never commit it to GitHub. `ADMIN_ID` is fixed to the administrator's Telegram user ID.

The service uses Telegram webhooks. On startup it registers its webhook using `RENDER_EXTERNAL_URL` and `WEBHOOK_SECRET`.

## Important
The free Render PostgreSQL plan is subject to Render's current free-tier limits and expiry policy. Export/backup payment records regularly. For durable long-term operation, move to a paid database plan or another persistent database before the free database expires.

## Local run
1. Install Python 3.11+.
2. Run `pip install -r requirements.txt`.
3. Set `BOT_TOKEN`, `DATABASE_URL`, `WEBHOOK_SECRET`, and `RENDER_EXTERNAL_URL`.
4. Run `uvicorn app:app --host 0.0.0.0 --port 8000`.
