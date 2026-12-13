# NearMind

NearMind is an AI agent in WhatsApp that privately asks your neighbors for help when you need it, like medicine when you're sick.
It picks the right neighbors, checks on you daily, and speaks Arabic and English.

## What it does

- **Ask in WhatsApp** (or the app): "I have a fever, can someone bring Panadol?"
- **NearMind picks 1-3 neighbors** using what each one said they can help with, who helped before (spread fairly), and quiet hours.
  It asks each one privately. Vague requests get one clarifying question first; emergencies are told to call the emergency number first.
- **Questions are relayed both ways**, offers come back as a numbered list, and the asker accepts with one tap. Everyone else is thanked.
- **After a request:** `THANKS` passes on a thank-you; borrowed items get a return reminder the next day.
- **Adding neighbors:** an invite link or QR code. They tap it, press Send, and answer 3 questions (name and home, what they can help with, quiet hours).
- **Daily check-in** (Plus, Max): if there's no answer in time, family contacts (or neighbors) are asked to check on the person.
- **Push notifications** for every NearMind message, so nothing is missed even when WhatsApp is muted.
- **Arabic and English:** every person gets NearMind in their own language; Arabic command words and digits work.
- **Privacy:** neighbors only see the request, anyone can say no or send `STOP`, and accounts are deleted with one tap.

WhatsApp commands: `MORE` (ask other neighbors), `CANCEL`, `THANKS`, `INVITE`, `STATUS`, `LOGIN` (app code), `HELP`, `STOP`.

## Plans

| | Free | Plus | Max |
|---|---|---|---|
| Price | $0 | $1.99/month or $9.99/year | $2.99/month or $14.99/year |
| Neighbors | 5 | 15 | Unlimited |
| Requests per month | 30 | 80 | Unlimited |
| Daily check-in | no | yes | yes |
| Family contacts | 0 | 1 | Unlimited |

Payments go through **Moyasar** (mada, Apple Pay, STC Pay, cards), charged in SAR. Each payment covers one month or one year;
NearMind sends a renewal link 3 days before a plan ends. Payments are always confirmed with Moyasar's API before a plan switches on.

## Run it

```bash
pip install -r requirements.txt
cp .env.example .env      # add OPENAI_API_KEY and the WhatsApp settings
python app.py             # http://127.0.0.1:5215
```

- **The app:** `/app` (installable on iPhone and Android: Add to Home Screen). **Install page:** `/get`.
- **Normal WhatsApp:** set `WA_PHONE` and `NM_PRODUCT=1`, then run `start-whatsapp.bat` (Node 20+, `cd bridge && npm install` once).
  The bridge links to that number as a linked device (pairing code shown at `/api/wa/status`). Groups are ignored.
- **WhatsApp Business Cloud API:** set `NM_TRANSPORT=cloud`, `META_TOKEN`, `META_PHONE_ID`, `META_APP_SECRET`, and point the Meta webhook
  at `/api/wa/cloud` (signature-checked). Messages after the 24-hour window use the template in `META_TEMPLATE`.
- **Deploy:** the `Dockerfile` runs one gunicorn worker (the scheduler and per-person locks live in it). Keep `data/` on a persistent volume:
  it holds the SQLite database and the push-notification keys.

All settings are listed in `.env.example`.

## NearMind City (web demo)

`/` is an animated city (5 neighborhoods, 200 homes, 684 people) where anyone can watch the agent work with simulated neighbors,
in English or Arabic, including five recorded runs. `NM_PUBLIC=1` serves only this demo, with per-visitor and daily limits.
Recorded transcripts: `/chat/jump`, `/chat/ladder`, `/chat/charger`, `/chat/movie`.

## Files

| Path | What |
|---|---|
| `product.py` | the NearMind app: accounts, plans, invites, request flow, check-ins, push, payments, `/app` API |
| `app.py` | Flask server, WhatsApp routing (bridge and Cloud API), the single-owner WhatsApp engine |
| `static/app/` | the installable app, install page, icons, service worker |
| `bridge/bridge.js` | normal-WhatsApp bridge (Baileys) |
| `street.py`, `city.py`, `static/street.*` | the NearMind City demo |

`.env`, `data/`, `state.json`, `neighbors.json` and `bridge/auth/` hold keys or personal data and are git-ignored.

## Tests

```bash
python test_product.py                                              # the whole app flow, fake WhatsApp and model
python -m pytest -q test_street.py test_app.py test_real_neighbors.py
python test_cloud_fake.py                                           # Business API webhook against a fake Meta
```

No test sends a real WhatsApp message or calls OpenAI.
