# NearMind

NearMind is an AI agent in WhatsApp that privately asks your neighbors for help when you need it, like medicine when you're sick.
It picks the right neighbors, checks on you daily, and speaks Arabic and English.

## What it does

- **Ask in WhatsApp** (or in the app): "I have a fever, can someone bring Panadol?"
- **NearMind picks 1-3 neighbors** using what each one said they can help with, who helped before (spread fairly), and quiet hours,
  and asks each one privately. A vague request gets one clarifying question first. In an emergency it tells the person to call the emergency number first.
- **Questions are relayed both ways.** Offers come back numbered, the asker replies with a number to accept, and everyone else is thanked.
- **After a request:** `THANKS` passes on a thank-you, and borrowed items get a return reminder the next day.
- **Adding neighbors:** an invite link or QR code. They tap it, press Send, and answer 3 questions (name and home, what they can help with, quiet hours).
- **Daily check-in** (Plus, Max): if there's no answer in time, family contacts (or neighbors) are asked to check on the person.
- **Push notifications** for every NearMind message, so nothing is missed even when WhatsApp is muted.
- **Arabic and English:** everyone gets NearMind in their own language. Arabic command words and digits work.
- **Privacy:** neighbors only see the request, anyone can say no or send `STOP`, and an account is deleted with one tap.

WhatsApp commands: `MORE` (ask other neighbors), `CANCEL`, `THANKS`, `INVITE`, `STATUS`, `LOGIN` (code for the app), `HELP`, `STOP`.

## Plans

| | Free | Plus | Max |
|---|---|---|---|
| Price | $0 | $1.99/month or $9.99/year | $2.99/month or $14.99/year |
| Neighbors | 5 | 15 | Unlimited |
| Requests per month | 30 | 80 | Unlimited |
| Daily check-in | no | yes | yes |
| Family contacts | 0 | 1 | Unlimited |

Payments go through **Moyasar** (mada, Apple Pay, STC Pay, cards), charged in SAR. Each payment covers one month or one year,
and NearMind sends a renewal link 3 days before a plan ends. A plan switches on only after Moyasar's API confirms the payment.

## Run it

```bash
pip install -r requirements.txt
cp .env.example .env          # fill in OPENAI_API_KEY and the WhatsApp settings
python server.py              # http://127.0.0.1:5215
```

- **App:** `/app` (installable on iPhone and Android). **Install page:** `/get` (the landing page's Download button links here).
- **Normal WhatsApp:** `cd bridge && npm install`, then `WA_PHONE=<number> node nearmind-bridge.js` (on Windows: `start-bridge.bat`).
  The first run prints a pairing code: on NearMind's phone, open WhatsApp → Linked devices → Link with phone number. The bridge must run
  on the same machine as the server.
- **WhatsApp Business API:** set `NM_TRANSPORT=cloud` and the `META_*` settings, and point Meta's webhook at `/api/wa/cloud`.
- **Deploy:** the `Dockerfile` runs one worker. Keep `data/` on a persistent volume: it holds the database and the push-notification keys.

All settings are explained in `.env.example`. `GET /api/health` shows the model, the WhatsApp mode and whether payments are on.

## Files

| Path | What |
|---|---|
| `server.py` | Flask server: the model, sending and receiving WhatsApp (bridge or Business API) |
| `product.py` | everything else: accounts, plans, neighbors, requests, check-ins, reminders, push, payments, the app's API |
| `static/app/` | the installable app, the install page, icons, the service worker |
| `bridge/nearmind-bridge.js` | normal-WhatsApp bridge (Baileys) |

## Tests

```bash
python test_product.py        # the whole flow: joining, requests, plans, check-ins, Arabic, payments
python test_server.py         # WhatsApp wiring against a fake Meta and a fake bridge
```

No test sends a real WhatsApp message, calls OpenAI or charges a card.
