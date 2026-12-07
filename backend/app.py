"""Lyra Studio local/worker separation API.

Not intended for public unauthenticated deployment. Requires a long-running
worker with sufficient CPU/GPU RAM and persistent model cache.
"""
from pathlib import Path
import os
import asyncio
import secrets
from threading import BoundedSemaphore
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid

from fastapi import FastAPI, File, Form, HTTPException, UploadFile, Header
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware

import prosync

ROOT = Path(__file__).resolve().parent.parent
OUT = Path(os.getenv("LYRA_OUTPUT_DIR", str(ROOT / "outputs")))
MODELS = Path(os.getenv("LYRA_MODEL_DIR", str(ROOT / "models_cache")))
OUT.mkdir(parents=True, exist_ok=True)
MODELS.mkdir(parents=True, exist_ok=True)
app = FastAPI(title="Lyra Studio separation backend")
_cors = dict(
    allow_origins=["https://lyra-studio-ten.vercel.app", "http://localhost:8000"],
    allow_methods=["GET", "POST"],
    allow_headers=["authorization", "content-type"],
)
import inspect as _inspect
if "allow_private_network" in _inspect.signature(CORSMiddleware.__init__).parameters:
    _cors["allow_private_network"] = True       # newer Starlette answers Chrome's PNA preflight itself
app.add_middleware(CORSMiddleware, **_cors)


@app.middleware("http")
async def allow_private_network(request, call_next):
    """Let the hosted Lyrica Studio site reach a Pro sync server running on the
    user's own computer (Chrome's Private Network Access preflight)."""
    response = await call_next(request)
    if request.headers.get("access-control-request-private-network") == "true":
        response.headers["Access-Control-Allow-Private-Network"] = "true"
    return response


ACCESS_KEY = os.getenv("LYRA_API_KEY", "")
SEPARATION_LOCK = BoundedSemaphore(1)

def check_access(authorization: str | None):
    if not ACCESS_KEY:
        raise HTTPException(503, "The separation service needs a private access key.")
    provided = (authorization or "").removeprefix("Bearer ").strip()
    if not secrets.compare_digest(provided, ACCESS_KEY):
        raise HTTPException(401, "Invalid audio processing access key.")


# Server-side allowlist. Never execute a model identifier supplied by the user.
PRESETS = {
    "kim_vocal_2": ("model", "Kim_Vocal_2.onnx"),
    "kim_vocal_1": ("model", "Kim_Vocal_1.onnx"),
    "kim_inst": ("model", "Kim_Inst.onnx"),
    "uvr_inst_hq3": ("model", "UVR-MDX-NET-Inst_HQ_3.onnx"),
    "roformer_hq": ("model", "model_bs_roformer_ep_317_sdr_12.9755.ckpt"),
    "instrumental_clean": ("ensemble", "instrumental_clean"),
    "instrumental_balanced": ("ensemble", "instrumental_balanced"),
    "vocal_balanced": ("ensemble", "vocal_balanced"),
    "karaoke": ("ensemble", "karaoke"),
    "instrumental_full": ("ensemble", "instrumental_full"),
    "demucs_ft": ("demucs", "htdemucs_ft"),
}
MIN_MEMORY_BYTES = 6 * 1024 ** 3
def memory_limit_bytes():
    """Return cgroup memory limit, or None if not constrained."""
    for candidate in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        try:
            raw = Path(candidate).read_text().strip()
            if raw != "max":
                value = int(raw)
                if 0 < value < 2**60:
                    return value
        except (ValueError, OSError):
            continue
    return None

MAX_BYTES = 100 * 1024 * 1024
ALLOWED_EXTENSIONS = {".wav", ".mp3", ".m4a", ".flac", ".ogg"}
STEMS = {"vocals", "instrumental"}
SAFE_ID = re.compile(r"^[a-f0-9]{32}$")


@app.get("/api/health")
def health():
    """Advertise availability without claiming that model weights are installed."""
    available_bytes = memory_limit_bytes()
    suitable = available_bytes is None or available_bytes >= MIN_MEMORY_BYTES
    return {"service": "lyra-stems", "status": "ready" if suitable else "insufficient_memory", "available_presets": list(PRESETS), "memory_limit_gb": round(available_bytes / 1024**3, 1) if available_bytes else None, "min_recommended_memory_gb": 6,
            "prosync": {"available": True, "profile": prosync.profile()["name"]}}


def select_stems(folder: Path):
    """Find named audio stems without relying on model-specific full filenames."""
    sources = {}
    for item in sorted(folder.rglob("*.wav")):
        name = item.stem.lower()
        if "vocals" in name or "vocal" in name:
            label = "instrumental" if "no_vocals" in name or "no vocal" in name else "vocals"
        elif "instrumental" in name or "other" in name:
            label = "instrumental"
        else:
            continue
        if label in sources:
            continue
        sources[label] = item
    return sources


def run_engine(input_path: Path, result_path: Path, preset: str):
    engine, value = PRESETS[preset]
    result_path.mkdir(parents=True, exist_ok=True)
    if engine == "demucs":
        args = [
            "python", "-m", "demucs", "-n", value,
            "--two-stems=vocals", "--out", str(result_path), str(input_path),
        ]
    else:
        args = [
            "audio-separator", str(input_path),
            "--output_format=WAV",
            "--output_dir", str(result_path),
            "--model_file_dir", str(MODELS),
            "--sample_rate", "44100",
        ]
        if engine == "ensemble":
            args += ["--ensemble_preset", value]
        else:
            args += ["--model_filename", value]
    try:
        proc = subprocess.run(args, capture_output=True, text=True, check=False, timeout=3600)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise RuntimeError("Separation engine unavailable or timed out: " + str(error)) from error
    if proc.returncode:
        raw = (proc.stderr or "") + "\n" + (proc.stdout or "")
        diagnostic = [
            line.strip() for line in raw.splitlines()
            if any(keyword in line.lower() for keyword in (
                "error", "traceback", "exception", "out of memory", "killed",
                "not found", "invalid", "usage:", "failed", "cannot allocate"
            ))
        ]
        details = " | ".join(diagnostic[-6:])[:1200] or "No detailed exception in engine output."
        if proc.returncode < 0:
            details = f"Engine terminated by signal {-proc.returncode} (possibly out of memory). " + details
        raise RuntimeError("Separation engine failed: " + details)
    return select_stems(result_path)


@app.post("/api/separate")
async def separate(file: UploadFile = File(...), model: str = Form("instrumental_clean"), authorization: str | None = Header(None)):
    check_access(authorization)
    available_bytes = memory_limit_bytes()
    if available_bytes is not None and available_bytes < MIN_MEMORY_BYTES:
        raise HTTPException(503, f"Insufficient Railway memory ({available_bytes / 1024**3:.1f} GB). High-quality RoFormer separation needs a larger compute instance (recommended at least 6 GB). Railway reports this service's maximum is 1 GB on the current plan. Upgrade the Railway plan or run the audio worker on a capable local machine; model re-downloads will not help.")
    if model not in PRESETS:
        raise HTTPException(400, "Unsupported separation preset")
    extension = Path(file.filename or "").suffix.lower()
    if extension not in ALLOWED_EXTENSIONS:
        raise HTTPException(400, "Supported formats are WAV, MP3, M4A, FLAC and OGG.")
    if not SEPARATION_LOCK.acquire(blocking=False):
        raise HTTPException(429, "An audio job is already running. Try again later.")
    job_id = uuid.uuid4().hex
    job_dir = OUT / job_id
    job_dir.mkdir(parents=True)
    try:
        with tempfile.TemporaryDirectory() as temp:
            incoming = Path(temp) / ("song" + extension)
            size = 0
            with incoming.open("wb") as target:
                while part := await file.read(1024 * 1024):
                    size += len(part)
                    if size > MAX_BYTES:
                        raise HTTPException(413, "Audio is larger than 100 MB.")
                    target.write(part)
            files = await asyncio.to_thread(run_engine, incoming, job_dir / "raw", model)
        if not STEMS.issubset(files):
            raise RuntimeError("The model did not produce both vocal and instrumental stems.")
        for key in STEMS:
            # Repack to consistent, uncompressed WAV filenames (no lossy encoding).
            destination = job_dir / (key + ".wav")
            shutil.move(str(files[key]), destination)
        shutil.rmtree(job_dir / "raw", ignore_errors=True)
        return {
            "job": job_id,
            "model": model,
            "format": "WAV",
            "files": {key: f"/api/download/{job_id}/{key}" for key in sorted(STEMS)},
        }
    except HTTPException:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise
    except RuntimeError as error:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise HTTPException(503, str(error)) from error
    finally:
        SEPARATION_LOCK.release()


@app.get("/api/download/{job}/{stem}")
def download(job: str, stem: str, authorization: str | None = Header(None)):
    check_access(authorization)
    if not SAFE_ID.fullmatch(job) or stem not in STEMS:
        raise HTTPException(400, "Invalid download request")
    path = OUT / job / (stem + ".wav")
    if not path.is_file():
        raise HTTPException(404, "Audio file not found")
    return FileResponse(path, media_type="audio/wav", filename=stem + ".wav")


# ------------------------------------------------------------------ Pro sync
# Word-level lyric timing runs as a background job so long songs never hit
# request timeouts: POST /api/align starts it, GET /api/align/{job} polls it.
ALIGN_LOCK = BoundedSemaphore(1)
ALIGN_JOBS: dict[str, dict] = {}
ALIGN_JOB_TTL = 3600
MAX_LYRICS_CHARS = 20000


def _prune_align_jobs():
    now = time.time()
    for key in [k for k, v in ALIGN_JOBS.items() if now - v["created"] > ALIGN_JOB_TTL and v["status"] != "running"]:
        ALIGN_JOBS.pop(key, None)


def _run_align_job(job_id: str, audio_path: Path, lyrics: str):
    job = ALIGN_JOBS[job_id]

    def progress(message, percent=None):
        job["message"] = message
        if percent is not None:
            job["progress"] = round(float(percent), 1)

    try:
        job["result"] = prosync.run(audio_path, lyrics, progress)
        job["status"] = "done"
        job["progress"] = 100
        job["message"] = "Done"
    except ValueError as error:
        job["status"], job["error"] = "error", str(error)
    except Exception as error:  # report, never crash the worker
        job["status"], job["error"] = "error", "Pro sync failed: " + str(error)[:400]
    finally:
        shutil.rmtree(audio_path.parent, ignore_errors=True)
        ALIGN_LOCK.release()


if os.getenv("PROSYNC_PREFETCH", "0") in ("1", "true"):
    # Download the Pro sync models in the background as soon as the server starts.
    def _prefetch():
        try:
            prosync.ensure_model(prosync.CTC_NAME, print)
            if prosync.crosscheck_enabled():
                prosync.ensure_model(prosync.PARAKEET_NAME, print)
            print("Pro sync models ready.", flush=True)
        except Exception as error:
            print("Pro sync model download failed (will retry on first job):", error, flush=True)
    threading.Thread(target=_prefetch, daemon=True).start()


@app.post("/api/align")
async def align(file: UploadFile = File(...), lyrics: str = Form(...), authorization: str | None = Header(None)):
    """Start a Pro sync job for a vocal file (vocals-only works best) and its lyrics."""
    check_access(authorization)
    _prune_align_jobs()
    extension = Path(file.filename or "").suffix.lower()
    if extension not in ALLOWED_EXTENSIONS:
        raise HTTPException(400, "Supported formats are WAV, MP3, M4A, FLAC and OGG.")
    if not lyrics.strip() or len(lyrics) > MAX_LYRICS_CHARS:
        raise HTTPException(400, "Paste the lyrics (one sung phrase per line, up to 20,000 characters).")
    if not ALIGN_LOCK.acquire(blocking=False):
        raise HTTPException(429, "A Pro sync job is already running. Try again in a minute.")
    temp = Path(tempfile.mkdtemp(prefix="prosync-"))
    try:
        incoming = temp / ("vocal" + extension)
        size = 0
        with incoming.open("wb") as target:
            while part := await file.read(1024 * 1024):
                size += len(part)
                if size > MAX_BYTES:
                    raise HTTPException(413, "Audio is larger than 100 MB.")
                target.write(part)
    except BaseException:
        shutil.rmtree(temp, ignore_errors=True)
        ALIGN_LOCK.release()
        raise
    job_id = uuid.uuid4().hex
    ALIGN_JOBS[job_id] = {"status": "running", "progress": 0, "message": "Starting Pro sync…", "created": time.time()}
    threading.Thread(target=_run_align_job, args=(job_id, incoming, lyrics), daemon=True).start()
    return {"job": job_id, "profile": prosync.profile()["name"]}


@app.get("/api/align/{job}")
def align_status(job: str, authorization: str | None = Header(None)):
    check_access(authorization)
    if not SAFE_ID.fullmatch(job) or job not in ALIGN_JOBS:
        raise HTTPException(404, "Pro sync job not found (jobs expire after an hour).")
    data = ALIGN_JOBS[job]
    return {key: data[key] for key in ("status", "progress", "message", "result", "error") if key in data}


if (ROOT / "frontend").is_dir():
    app.mount("/", StaticFiles(directory=str(ROOT / "frontend"), html=True), name="frontend")
