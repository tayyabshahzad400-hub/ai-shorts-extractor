import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask
from pydantic import BaseModel, Field
from yt_dlp import YoutubeDL
from faster_whisper import WhisperModel

APP_VERSION = "1.2.0"
MAX_VIDEO_SECONDS = int(os.getenv("MAX_VIDEO_SECONDS", "5400"))
MAX_OUTPUT_SECONDS = int(os.getenv("MAX_OUTPUT_SECONDS", "55"))
MODEL_SIZE = os.getenv("WHISPER_MODEL", "tiny")
ALLOWED_ORIGINS = [x.strip() for x in os.getenv("ALLOWED_ORIGINS", "*").split(",") if x.strip()]

app = FastAPI(title="AI Shorts Extractor API", version=APP_VERSION)
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS if ALLOWED_ORIGINS != ["*"] else ["*"],
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)

_whisper = None

class ProcessRequest(BaseModel):
    url: str = Field(..., min_length=10, max_length=2000)
    target_seconds: int = Field(default=45, ge=15, le=MAX_OUTPUT_SECONDS)
    clips: int = Field(default=3, ge=1, le=6)

def check_url(url: str) -> None:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    allowed = {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be", "www.youtu.be"}
    if parsed.scheme not in {"http", "https"} or host not in allowed:
        raise HTTPException(status_code=400, detail="Please provide a valid YouTube video URL.")

def run(cmd):
    result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if result.returncode:
        raise RuntimeError(result.stderr[-2500:] or "Media processing failed.")

def get_whisper():
    global _whisper
    if _whisper is None:
        _whisper = WhisperModel(MODEL_SIZE, device="cpu", compute_type="int8",
                                cpu_threads=1, num_workers=1)
    return _whisper

def score_segment(text: str, duration: float) -> float:
    lowered = text.lower()
    words = re.findall(r"\b[\w']+\b", lowered)
    if not words:
        return 0.0
    hooks = {"why", "how", "secret", "never", "impossible", "shocking", "actually", "discovered",
             "mystery", "dangerous", "strange", "incredible", "because", "imagine", "surprisingly",
             "revealed", "unknown", "truth", "deadly", "unexpected", "evidence", "explained"}
    hook_score = min(sum(1 for word in words if word in hooks), 5)
    density = min(len(words) / max(duration, 1), 3.5)
    questions = min(text.count("?"), 2)
    exclamations = min(text.count("!"), 2)
    complete_thought = 1.0 if text.rstrip().endswith((".", "?", "!")) else 0.0
    intro_penalty = 2.0 if any(p in lowered for p in (
        "welcome back to", "like and subscribe", "in this video", "don't forget to subscribe"
    )) else 0.0
    return (density * 2.0) + hook_score * 1.25 + questions * 1.1 + exclamations * 0.45 + complete_thought - intro_penalty

def choose_segments(segments, target_seconds: int, max_clips: int):
    # Score several overlapping windows per transcript start instead of only
    # the first qualifying window. This gives the selector more complete
    # thoughts to compare and reduces accidental early cut-offs.
    transcript = list(segments)
    candidates = []
    for i, first in enumerate(transcript):
        start = max(0.0, float(first.start))
        parts = []
        end = start
        for seg in transcript[i:]:
            seg_start = float(seg.start)
            seg_end = float(seg.end)
            if seg_start - end > 2.5:
                break
            end = seg_end
            parts.append((seg.text or "").strip())
            duration = end - start
            word_count = len(" ".join(parts).split())
            if duration > 18:
                break
            if 8 <= duration <= 18 and word_count >= 12:
                text = " ".join(parts).strip()
                candidates.append({
                    "start": start, "end": end, "duration": duration,
                    "text": text, "score": score_segment(text, duration)
                })
    if not candidates:
        raise RuntimeError("Could not find enough clear speech for a Short. Try a video with spoken narration.")

    chosen = []
    total = 0.0
    remaining = candidates[:]
    while remaining and len(chosen) < max_clips:
        best = None
        best_score = float("-inf")
        for item in remaining:
            if total + item["duration"] > target_seconds:
                continue
            if any(not (item["end"] + 2 < old["start"] or item["start"] > old["end"] + 2) for old in chosen):
                continue
            item_words = set(re.findall(r"\b[\w']+\b", item["text"].lower()))
            similarity = 0.0
            for old in chosen:
                old_words = set(re.findall(r"\b[\w']+\b", old["text"].lower()))
                union = item_words | old_words
                if union:
                    similarity = max(similarity, len(item_words & old_words) / len(union))
            adjusted = item["score"] * (1.0 - min(similarity, 0.65) * 0.45)
            if adjusted > best_score:
                best, best_score = item, adjusted
        if best is None:
            break
        chosen.append(best)
        total += best["duration"]
        remaining.remove(best)
    if not chosen:
        raise RuntimeError("Could not find enough clear speech for a Short. Try a video with spoken narration.")
    return sorted(chosen, key=lambda x: x["start"])

@app.get("/")
def root():
    return FileResponse(Path(__file__).parent / "static" / "index.html")

@app.get("/api/health")
async def health():
    return {"status": "ok", "version": APP_VERSION}

# In-memory job registry. Jobs run in the background so proxy request timeouts
# do not interrupt long downloads, transcription, or rendering.
_jobs = {}

def run_processing(job_id: str, payload: ProcessRequest):
    job = _jobs[job_id]
    job["status"] = "processing"
    job["message"] = "Preparing your video…"
    work = Path(tempfile.mkdtemp(prefix="shorts_"))
    job["work_dir"] = str(work)
    try:
        source = work / "source.mp4"
        # Optional private YouTube cookies: store a base64-encoded Netscape
        # cookies.txt in Railway as YOUTUBE_COOKIES_BASE64. Never expose it to
        # the browser or log its contents. The temporary file is deleted as
        # soon as the source download finishes (or fails).
        import base64
        import binascii
        cookies_path = work / "youtube_cookies.txt"
        cookies_b64 = os.getenv("YOUTUBE_COOKIES_BASE64", "").strip()
        ydl_opts = {
            "format": "bv*[height<=720]+ba/b[height<=720]/best",
            "outtmpl": str(source),
            "merge_output_format": "mp4",
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "max_filesize": 700 * 1024 * 1024,
            "retries": 3,
            "fragment_retries": 3,
            "extractor_args": {
                "youtube": {"player_client": ["mweb", "tv", "web_safari"]},
                "youtubepot-bgutilscript": {
                    "server_home": ["/opt/bgutil-ytdlp-pot-provider/server"]
                },
            },
        }
        if cookies_b64:
            try:
                cookie_bytes = base64.b64decode(cookies_b64, validate=True)
                if b"# Netscape HTTP Cookie File" not in cookie_bytes[:200]:
                    raise ValueError("Invalid Netscape cookies.txt format.")
                cookies_path.write_bytes(cookie_bytes)
                os.chmod(cookies_path, 0o600)
                ydl_opts["cookiefile"] = str(cookies_path)
            except (binascii.Error, ValueError) as exc:
                raise RuntimeError("YouTube cookies setting is invalid. Replace YOUTUBE_COOKIES_BASE64 with a valid base64-encoded Netscape cookies.txt file.") from exc
        job["message"] = "Downloading source video…"
        try:
            with YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(payload.url, download=False)
                duration = info.get("duration") or 0
                if duration > MAX_VIDEO_SECONDS:
                    raise RuntimeError(f"Video is too long. Maximum allowed: {MAX_VIDEO_SECONDS // 60} minutes.")
                ydl.download([payload.url])
        except Exception as exc:
            message = str(exc)
            if "Sign in to confirm" in message or "not a bot" in message.lower():
                if not cookies_b64:
                    raise RuntimeError("YouTube blocked this server as automated traffic. Add your own exported Netscape cookies.txt as the private Railway variable YOUTUBE_COOKIES_BASE64, then retry. Cookies are never sent to the browser.") from exc
                raise RuntimeError("YouTube still rejected the supplied cookies. They may be expired or YouTube may require additional verification. Export a fresh cookies.txt and update the private Railway variable.") from exc
            raise
        finally:
            try:
                cookies_path.unlink(missing_ok=True)
            except Exception:
                pass
        downloaded = list(work.glob("source.*"))
        if not downloaded:
            downloaded = [p for p in work.iterdir() if p.suffix.lower() in {".mp4", ".mkv", ".webm", ".mov"}]
        if not downloaded:
            raise RuntimeError("Could not download/process this video. It may be private, age-restricted, or unavailable.")
        source = downloaded[0]

        job["message"] = "Loading AI speech model (first run can take a few minutes)…"
        model = get_whisper()
        job["message"] = "AI model ready. Transcribing speech…"
        # Consume the lazy transcript iterator explicitly so progress is visible.
        # A single-beam decode is substantially faster on a small free CPU.
        segments, _ = model.transcribe(
            str(source),
            beam_size=1,
            best_of=1,
            condition_on_previous_text=False,
            vad_filter=True,
            word_timestamps=False,
        )
        transcript = []
        for segment in segments:
            transcript.append(segment)
            if len(transcript) % 20 == 0:
                job["message"] = f"Transcribing speech… {len(transcript)} sections analyzed."
        if not transcript:
            raise RuntimeError("No speech was detected in this video. Please try a video with clear spoken narration.")
        job["message"] = f"Analyzed {len(transcript)} speech sections. Finding the strongest moments…"
        selected = choose_segments(transcript, payload.target_seconds, payload.clips)

        rendered = []
        for idx, seg in enumerate(selected, start=1):
            job["message"] = f"Rendering selected moment {idx} of {len(selected)}…"
            clip = work / f"clip_{idx}.mp4"
            length = seg["end"] - seg["start"]
            run([
                "ffmpeg", "-y", "-ss", str(seg["start"]), "-i", str(source), "-t", str(length),
                "-filter_complex", "[0:v]split=2[bg][fg];[bg]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=20:10[bg];[fg]scale=1080:1920:force_original_aspect_ratio=decrease[fg];[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1[v]",
                "-map", "[v]", "-map", "0:a?",
                "-af", "loudnorm=I=-16:TP=-1.5:LRA=11",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(clip)
            ])
            rendered.append(clip)

        job["message"] = "Combining final Short…"
        concat_file = work / "concat.txt"
        concat_file.write_text("".join(f"file '{p.as_posix()}'\n" for p in rendered), encoding="utf-8")
        output = work / "ai_shorts_extractor.mp4"
        run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_file),
             "-c", "copy", "-movflags", "+faststart", str(output)])
        job["output"] = str(output)
        job["status"] = "completed"
        job["message"] = "Your Short is ready to download."
    except Exception as exc:
        job["status"] = "failed"
        job["message"] = f"Processing failed: {str(exc)[:900]}"
        shutil.rmtree(work, ignore_errors=True)

@app.post("/api/process")
async def process_video(payload: ProcessRequest, background_tasks: BackgroundTasks):
    check_url(payload.url)
    import uuid
    job_id = uuid.uuid4().hex
    _jobs[job_id] = {"status": "queued", "message": "Your job is queued. Processing will start shortly."}
    background_tasks.add_task(run_processing, job_id, payload)
    return {"job_id": job_id, "status": "queued", "message": _jobs[job_id]["message"]}

@app.get("/api/status/{job_id}")
async def job_status(job_id: str):
    job = _jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found. Please submit the video again.")
    return {"status": job["status"], "message": job["message"]}

@app.get("/api/download/{job_id}")
def download_result(job_id: str):
    job = _jobs.get(job_id)
    if not job or job.get("status") != "completed" or not job.get("output"):
        raise HTTPException(status_code=404, detail="The Short is not ready yet.")
    output = Path(job["output"])
    work_dir = job.get("work_dir")
    _jobs.pop(job_id, None)
    cleanup = BackgroundTask(shutil.rmtree, work_dir, ignore_errors=True) if work_dir else None
    return FileResponse(output, media_type="video/mp4", filename="ai-shorts-extractor.mp4", background=cleanup)
