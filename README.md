# AI Shorts Extractor

A mobile-friendly web app that takes a YouTube URL, transcribes the spoken audio with Faster-Whisper, selects promising spoken moments, crops each selected moment to vertical 9:16, normalizes audio, and joins the clips into one MP4.

> **Rights reminder:** Only use videos you own or have explicit permission/a suitable licence to download, edit, and publish. A publicly viewable YouTube URL does not grant reuse rights.

## Features

- YouTube URL input (single video; playlists are disabled)
- Automatic speech transcription (Faster-Whisper)
- Heuristic highlight scoring based on speech density, hook words, and punctuation
- 9:16 vertical export at 1080×1920
- FFmpeg audio loudness normalization and MP4 concatenation
- Mobile-first web interface
- Configurable target duration and number of selected moments

## Deploy on Render (recommended)

1. Open [Render](https://render.com/) and sign in.
2. Choose **New → Blueprint** (or **New → Web Service**).
3. Connect GitHub and select `tayyabshahzad400-hub/ai-shorts-extractor`.
4. If using Blueprint, Render reads `render.yaml`. Confirm the service settings and deploy.
5. Wait for the first build. The first processing request may take longer because the Whisper model is downloaded and loaded.
6. Open the deployed `onrender.com` URL. The app interface is served from the same service; no separate frontend API URL is needed.

The included Dockerfile installs FFmpeg and Python dependencies. Render web services must bind to `0.0.0.0`; the Docker command uses Render's `PORT` environment variable.

## Local run

Requires Python 3.11+ and FFmpeg installed on the system.

```bash
pip install -r requirements.txt
uvicorn app:app --host 0.0.0.0 --port 10000
```

Then open `http://localhost:10000`.

## API

- `GET /` — web interface
- `GET /api/health` — health check
- `POST /api/process` — process a video

Example request:

```json
{
  "url": "https://www.youtube.com/watch?v=VIDEO_ID",
  "target_seconds": 45,
  "clips": 3
}
```

The process endpoint returns an MP4 file. Errors are returned as JSON with a `detail` field.

## Environment variables

| Variable | Default | Purpose |
|---|---:|---|
| `WHISPER_MODEL` | `tiny` | Faster-Whisper model size |
| `MAX_VIDEO_SECONDS` | `5400` | Maximum source-video duration |
| `MAX_OUTPUT_SECONDS` | `55` | Maximum requested final duration |
| `ALLOWED_ORIGINS` | `*` | Comma-separated CORS origins |

## Important limitations

- Highlight selection is an initial heuristic, not a human-level understanding of story, context, or visual action.
- It works best on videos with clear spoken narration. Music-only or silent videos are not suitable.
- YouTube may block downloads for some videos (for example, private, age-restricted, or otherwise restricted videos).
- Free hosting may sleep when idle and can be slow for long videos. Processing can exceed request time limits on some hosting plans.
- The service does not bypass DRM, access controls, or copyright restrictions.
