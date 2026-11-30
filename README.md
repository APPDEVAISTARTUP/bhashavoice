# BhashaVoice

AI voice studio for Indian languages, built on [Sarvam AI](https://docs.sarvam.ai).

- **Text to Speech**: 259 voices (Bulbul v3 + v4 Flash), 11 languages, speed and pitch control
- **Voice Cloning**: speak any text in the voice of a 5–30 second reference clip, and save voices to **My Voices** for reuse
- **AI Dubbing**: speech in one Indian language, speech out in another; full **video dubbing** of MP4s (up to 300 MB) into 5 languages at once, optionally keeping the original speakers' voices
- **Speech to Text**: 22 languages, transcript / English translation / Roman script / code-mixed, with timestamps and `.srt` subtitle export; **long files** (podcasts, meetings, videos up to 300 MB) run as background jobs with speaker labels
- **Voice Agent**: spoken conversation powered by `sarvam-105b-conversations`, including a hands-free **Live call** mode with interruption
- **Projects**: everything you generate is kept in the browser (IndexedDB) across reloads

- **Accounts**: email + password sign-in; each user gets their own My Voices, projects and jobs

## Configuration

| Variable | Needed | What it does |
|---|---|---|
| `SARVAM_API_KEY` | yes | Sarvam AI key |
| `SESSION_SECRET` | for accounts | Turns on sign-in. Any long random string. Without it the app runs in single-user mode. |
| `SIGNUP_CODE` | optional | If set, new accounts need this invite code |
| `BLOB_READ_WRITE_TOKEN` | on Vercel | Vercel Blob store used to pass large uploads to Sarvam and to keep accounts. Locally a `data/` folder is used instead. |

## Run locally

```bash
pip install -r requirements.txt
echo "SARVAM_API_KEY=your-key" > .env
python3 server.py
```

Open http://localhost:8000.

On Windows you can just double-click `start.bat`: it installs the dependency, starts the server and opens the browser.

## Layout

| Path | What it is |
|---|---|
| `public/` | The web app (single page) and static assets |
| `api/index.py` | All API endpoints; runs as a Vercel Python function |
| `server.py` | Local dev server that serves `public/` and the same API |
| `hello_sarvam.py` | Minimal Sarvam chat-completion check |

## Deploy

Vercel picks up `vercel.json` automatically. Set `SARVAM_API_KEY` in the project's environment variables.
