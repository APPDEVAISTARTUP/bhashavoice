# BhashaVoice

AI voice studio for Indian languages, built on [Sarvam AI](https://docs.sarvam.ai).

- **Text to Speech**: 259 voices (Bulbul v3 + v4 Flash), 11 languages, speed and pitch control
- **Voice Cloning**: speak any text in the voice of a 5–30 second reference clip, and save voices to **My Voices** for reuse
- **AI Dubbing**: speech in one Indian language, speech out in another
- **Speech to Text**: 22 languages, transcript / English translation / Roman script / code-mixed, with timestamps and `.srt` subtitle export
- **Voice Agent**: spoken conversation powered by `sarvam-105b-conversations`
- **Projects**: everything you generate is kept in the browser (IndexedDB) across reloads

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
