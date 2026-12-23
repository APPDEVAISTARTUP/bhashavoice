# BhashaVoice

AI voice studio for Indian languages, built on [Sarvam AI](https://docs.sarvam.ai).

- **Text to Speech**: 259 voices (Bulbul v3 + v4 Flash), 11 languages, speed and pitch control
- **Voice Cloning**: speak any text in the voice of a 5–30 second reference clip, and save voices to **My Voices** for reuse
- **AI Dubbing**: speech in one Indian language, speech out in another; full **video dubbing** of MP4s (up to 300 MB) into 5 languages at once, optionally keeping the original speakers' voices
- **Speech to Text**: 22 languages, transcript / English translation / Roman script / code-mixed, with timestamps and `.srt` subtitle export; **long files** (podcasts, meetings, videos up to 300 MB) run as background jobs with speaker labels
- **Voice Agent**: spoken conversation powered by `sarvam-105b-conversations`, including a hands-free **Live call** mode with interruption
- **Projects**: everything you generate is kept in the browser (IndexedDB) across reloads

- **Accounts**: email + password sign-in with throttling and mandatory 6-digit email verification for new email/password signups; Google sign-in relies on Google's verified-email claim. Each user gets their own My Voices, projects and jobs
- **Credits**: every feature is metered against a per-user balance in Postgres, with plans, monthly refills, automatic refunds on failure, a usage history and an admin page

## Configuration

| Variable | Needed | What it does |
|---|---|---|
| `SARVAM_API_KEY` | yes | Sarvam AI key |
| `SESSION_SECRET` | for accounts | Turns on sign-in and credits. Any long random string. Without it the app runs in single-user mode with no limits. |
| `DATABASE_URL` | with accounts | Postgres connection string (Neon on Vercel adds it automatically). Tables are created on first use. |
| `ADMIN_EMAILS` | optional | Comma-separated emails that get the Admin page (grant credits, change plans, disable or permanently delete non-admin users) |
| `RESEND_API_KEY` | for email signup | Resend API key used to send 6-digit email verification codes to new email/password signups |
| `EMAIL_FROM` | for email signup | Verified sender, e.g. `BhashaVoice <verify@bhasavoice.online>`; verify the sending domain in Resend first |
| `CRON_SECRET` | on Vercel | Lets Vercel Cron call `/api/cron` daily: deletes abandoned uploads and old sign-in records, settles jobs nobody reopened |
| `SIGNUP_CODE` | optional | If set, new accounts need this invite code |
| `GOOGLE_CLIENT_ID` | optional | OAuth Web client ID from Google Cloud. Shows "Continue with Google" on the sign-in page; add your site under Authorized JavaScript origins |
| `REFERRAL_BONUS` / `REFERRAL_REWARD` | optional | Invite program: credits for a friend who joins with an invite link (default 250), and for the inviter when that friend's first payment is approved (default 1,000) |
| `UPI_ID` | for payments | Your UPI ID (VPA) that customers pay to. Payments stay off until it is set |
| `UPI_NAME` | optional | Payee name shown at checkout (default: BhashaVoice) |
| `BLOB_READ_WRITE_TOKEN` | on Vercel | Vercel Blob store used to pass large uploads to Sarvam and to keep accounts. Locally a `data/` folder is used instead. |

## Credits

Prices (`backend/billing.py` → `PRICES`) and plans (`PLANS`) are plain Python dicts. They are set from Sarvam's pay-as-you-go rates plus 18% GST so that no credit costs more than about ₹0.0035 on the Sarvam bill (the rate table is in a comment above `PRICES`).

| Feature | Credits |
|---|---|
| Text to speech | 1 per character |
| Cloned voice speech | 2 per character |
| Save a voice | 1,000 |
| Speech to text (clips and long files) | 5 per second of audio |
| Voice translate | 15 per second + 1 per spoken character |
| Voice agent | 20 per reply + speech |
| Video dubbing | 250 per second per language |

How charging works:

- Quick requests are charged up front and refunded automatically if they fail; STT, voice translate and agent replies are then settled to the real audio length.
- Long transcriptions and video dubbing reserve credits for the measured file length, then settle to the actual length once the job finishes (exactly once, however often its status is polled).
- Balances only change through a guarded `UPDATE` plus a `credit_ledger` row in the same transaction, so parallel requests cannot overspend.
- Pay as you go: users can add any whole amount from ₹10 (up to ₹10,000) by UPI and get `CREDITS_PER_RUPEE` credits per rupee (default 150, i.e. ₹0.0067 a credit). Monthly plans give more per rupee (Starter 200, Creator 225, Pro 233) but reset monthly; every option stays above the worst-case Sarvam cost of ₹0.00354 a credit. Those credits never expire, and pay-as-you-go customers are not paused when the Sarvam wallet runs low.
- New accounts get a one-time trial of `FREE_SIGNUP_CREDITS` (default 250). Paid plans refill to their monthly allowance every 30 days (unused credits don't roll over).
- All calls run on one Sarvam account. The Admin page tracks its balance: enter the balance from the Sarvam dashboard (or each recharge) and it estimates what is left from credits spent. Below `SARVAM_LOW_BALANCE` (default ₹300) free-trial usage pauses so the rest is kept for paying customers. If Sarvam replies "out of credits", users see a friendly error, their credits are refunded, and the Admin page shows an alert until you record a recharge.

## Run locally

```bash
pip install -r requirements.txt
echo "SARVAM_API_KEY=your-key" > .env
python3 server.py
```

Open http://localhost:8000.

On Windows you can just double-click `start.bat`: it installs the dependency, starts the server and opens the browser.

## Tests

```bash
pip install pytest
DATABASE_URL=postgresql://user:pass@localhost:5432/bhashavoice_test pytest -q
```

The suite uses a real Postgres and the real HTTP handler, with Sarvam replaced by a fake, so it needs no API key and spends nothing. GitHub Actions runs it on every push (`.github/workflows/ci.yml`).

## Layout

| Path | What it is |
|---|---|
| `public/` | The web app (single page) and static assets |
| `api/index.py` | All API endpoints; runs as a Vercel Python function |
| `server.py` | Local dev server that serves `public/` and the same API |
| `backend/` | Postgres access, accounts and credit billing |
| `tests/` | pytest suite |
| `public/legal.html` | Terms, Privacy, Voice Cloning and Credits policies (draft) |
| `hello_sarvam.py` | Minimal Sarvam chat-completion check |

## Deploy

Vercel picks up `vercel.json` automatically. Set `SARVAM_API_KEY` in the project's environment variables.
