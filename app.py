"""
Video Downloader API — yt-dlp + FastAPI.

Endpoints
  GET  /health                 -> {"ok": true, "yt_dlp": "<version>", "ffmpeg": "<path|none>"}
  POST /info     {"url": "..."} -> title/duration/thumbnail/formats (no download)
  POST /download {"url": "...", "quality": "720"} -> {"job_id": "..."}
  GET  /job/{job_id}           -> status, progress, metadata, file_url when done
  GET  /file/{job_id}          -> the media file

Job model keeps every request short (Render's proxy and phone clients both like that).
Files live in /tmp and are deleted after FILE_TTL seconds.
"""

import base64
import json
import mimetypes
import os
import random
import re
import shutil
import subprocess
import sys
import threading
import time
import io
import urllib.parse
import urllib.request
import zipfile
import uuid
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel

BASE = Path("/tmp/vdl")
BASE.mkdir(parents=True, exist_ok=True)

FILE_TTL = int(os.environ.get("FILE_TTL", "3600"))          # seconds a finished file stays
MAX_FILESIZE = os.environ.get("MAX_FILESIZE", "250M")        # yt-dlp --max-filesize
JOB_TIMEOUT = int(os.environ.get("JOB_TIMEOUT", "600"))

# ---- big-file host: Cloudflare Worker "bigfiles" (KV, chunked, 7-day expiry).
# Free, no card. Files at or over BIGFILES_MIN_MB are uploaded there and handed
# back as a public direct link, so Telegram's 20 MB-by-URL / 50 MB-upload caps
# stop mattering.
BIGFILES_URL = os.environ.get("BIGFILES_URL", "https://bigfiles.bokamma88.workers.dev").rstrip("/")
BIGFILES_SECRET = os.environ.get("BIGFILES_SECRET", "").strip()
BIGFILES_MIN_MB = int(os.environ.get("BIGFILES_MIN_MB", "18"))
CHUNK = 25 * 1024 * 1024

# ---- optional WARP egress (warp-plus SOCKS5 started by start.sh).
# Used only for YouTube URLs, and only when a startup probe proved it works,
# so a dead proxy can never break Instagram/Facebook downloads.
WARP_PROXY = os.environ.get("WARP_PROXY", "").strip()
WARP_OK = False
WARP_DIR = Path("/tmp/warp")
WARP_ZIP = "https://github.com/bepass-org/warp-plus/releases/download/v1.2.6/warp-plus_linux-amd64.zip"


def ensure_warp() -> str:
    """Start warp-plus (userspace WireGuard SOCKS5, no root/TUN) and return its URL.

    Downloading happens at boot because Render runs uvicorn directly, so build.sh
    and start.sh never run here.
    """
    exe = WARP_DIR / "warp-plus"
    try:
        if not exe.exists():
            WARP_DIR.mkdir(parents=True, exist_ok=True)
            with urllib.request.urlopen(WARP_ZIP, timeout=180) as resp:
                blob = resp.read()
            zipfile.ZipFile(io.BytesIO(blob)).extractall(WARP_DIR)
            exe.chmod(0o755)
        if not exe.exists():
            return ""
        log = open("/tmp/warp.log", "wb")
        subprocess.Popen([str(exe), "-4", "--bind", "127.0.0.1:8086"],
                         stdout=log, stderr=subprocess.STDOUT)
        time.sleep(12)
        return "socks5://127.0.0.1:8086"
    except Exception:
        return ""


# ---- ffmpeg (Render's python runtime has none; imageio-ffmpeg ships a static build)
FFMPEG = None
try:
    import imageio_ffmpeg  # type: ignore
    FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
except Exception:
    FFMPEG = shutil.which("ffmpeg")

# ---- optional cookies for sites that demand a login (YouTube bot checks, IG private)
COOKIES = BASE / "cookies.txt"
_cookie_b64 = os.environ.get("YT_COOKIES_B64", "").strip()
if _cookie_b64:
    try:
        COOKIES.write_bytes(base64.b64decode(_cookie_b64))
    except Exception:
        pass

app = FastAPI(title="video-downloader")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

JOBS: dict = {}
LOCK = threading.Lock()


def yt_dlp_version() -> str:
    try:
        out = subprocess.run(
            [sys.executable, "-m", "yt_dlp", "--version"],
            capture_output=True, text=True, timeout=60,
        )
        return out.stdout.strip() or "unknown"
    except Exception:
        return "unknown"


def base_cmd(url: str = "") -> list:
    cmd = [
        sys.executable, "-m", "yt_dlp",
        "--no-playlist",
        "--no-warnings",
        "--restrict-filenames",
        "--no-check-certificates",
        "--socket-timeout", "30",
        "--retries", "3",
        "--max-filesize", MAX_FILESIZE,
    ]
    if FFMPEG:
        cmd += ["--ffmpeg-location", FFMPEG]
    if WARP_OK and WARP_PROXY and ("youtube.com" in url or "youtu.be" in url):
        cmd += ["--proxy", WARP_PROXY]
    if COOKIES.exists():
        cmd += ["--cookies", str(COOKIES)]
    # YouTube: try several clients, newest first; harmless for other sites
    cmd += ["--extractor-args", "youtube:player_client=default,web_safari,tv,android_vr"]
    return cmd


def fmt_for(quality: str) -> str:
    q = (quality or "720").strip().lower()
    if q in ("best", "max", "0"):
        return "bv*+ba/b"
    try:
        h = int(q)
    except ValueError:
        h = 720
    return f"bv*[height<={h}]+ba/b[height<={h}]/b"


class InfoReq(BaseModel):
    url: str


class DlReq(BaseModel):
    url: str
    quality: Optional[str] = "720"


def probe(url: str) -> dict:
    cmd = base_cmd(url) + ["--dump-single-json", "--skip-download", url]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if p.returncode != 0:
        err = (p.stderr or "").strip().splitlines()
        raise RuntimeError(err[-1] if err else "extract failed")
    data = json.loads(p.stdout)
    return {
        "id": data.get("id"),
        "title": data.get("title"),
        "duration": data.get("duration"),
        "uploader": data.get("uploader") or data.get("channel"),
        "extractor": data.get("extractor"),
        "webpage_url": data.get("webpage_url"),
        "thumbnail": data.get("thumbnail"),
        "view_count": data.get("view_count"),
    }


def upload_big(path: Path, filename: str) -> str:
    """Upload a file to the bigfiles Worker in 25 MB chunks; return the public link."""
    size = path.stat().st_size
    total = max(1, (size + CHUNK - 1) // CHUNK)
    fid = uuid.uuid4().hex[:20]
    mime = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    link = ""
    for i in range(total):
        with path.open("rb") as fh:
            fh.seek(i * CHUNK)
            data = fh.read(CHUNK)
        q = urllib.parse.urlencode({"id": fid, "i": i, "n": total, "name": filename,
                                    "size": size, "t": mime})
        req = urllib.request.Request(
            f"{BIGFILES_URL}/up?{q}", data=data, method="POST",
            headers={"x-secret": BIGFILES_SECRET, "content-type": "application/octet-stream",
                         "user-agent": "video-downloader/1.0"},
        )
        with urllib.request.urlopen(req, timeout=240) as resp:
            body = json.loads(resp.read().decode("utf-8", "replace"))
        if body.get("url"):
            link = body["url"]
    if not link:
        raise RuntimeError("upload finished without a link")
    return link


def warp_probe() -> None:
    """Check once at startup whether YouTube is reachable through WARP."""
    global WARP_OK
    if not WARP_PROXY:
        return
    try:
        cmd = [sys.executable, "-m", "yt_dlp", "--proxy", WARP_PROXY,
               "--simulate", "--no-warnings", "--socket-timeout", "25", "--print", "%(title)s",
               "https://www.youtube.com/watch?v=dQw4w9WgXcQ"]
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=150)
        WARP_OK = out.returncode == 0 and bool(out.stdout.strip())
    except Exception:
        WARP_OK = False


PROXY_LIST_URL = "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/http.txt"
YT_TEST_URL = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
PROXY_RE = re.compile(r"^\d{1,3}(\.\d{1,3}){3}:\d{1,5}$")


def proxy_works(proxy: str, timeout: int = 45) -> bool:
    try:
        cmd = [sys.executable, "-m", "yt_dlp", "--proxy", proxy, "--simulate", "--no-warnings",
               "--socket-timeout", "15", "--print", "%(title)s", YT_TEST_URL]
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode == 0 and bool(p.stdout.strip())
    except Exception:
        return False


def find_proxy(limit: int = 18) -> str:
    """Grab a public proxy list and return the first one that really reaches YouTube."""
    try:
        req = urllib.request.Request(PROXY_LIST_URL, headers={"user-agent": "video-downloader/1.0"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            lines = resp.read().decode("utf-8", "replace").splitlines()
    except Exception:
        return ""
    cands = [ln.strip() for ln in lines if PROXY_RE.match(ln.strip())]
    random.shuffle(cands)
    for cand in cands[:limit]:
        px = "http://" + cand
        if proxy_works(px):
            return px
    return ""


def proxy_watchdog() -> None:
    """Keep YouTube alive with no human involved: re-check every 20 minutes and
    swap in a fresh working proxy when the current one dies."""
    global WARP_PROXY, WARP_OK
    while True:
        time.sleep(1200)
        if not WARP_PROXY:
            continue
        if proxy_works(WARP_PROXY):
            WARP_OK = True
            continue
        WARP_OK = False
        time.sleep(25)
        if proxy_works(WARP_PROXY):
            WARP_OK = True
            continue
        fresh = find_proxy()
        if fresh:
            WARP_PROXY = fresh
            WARP_OK = True
            try:
                Path("/tmp/proxy.txt").write_text(fresh)
            except Exception:
                pass


@app.on_event("startup")
def _startup() -> None:
    def boot() -> None:
        global WARP_PROXY
        if not WARP_PROXY:
            WARP_PROXY = ensure_warp()
        warp_probe()
        if WARP_PROXY:
            threading.Thread(target=proxy_watchdog, daemon=True).start()
    threading.Thread(target=boot, daemon=True).start()


def run_job(job_id: str, url: str, quality: str) -> None:
    job = JOBS[job_id]
    outdir = BASE / job_id
    outdir.mkdir(parents=True, exist_ok=True)
    template = str(outdir / "%(title).80s-%(id)s.%(ext)s")
    cmd = base_cmd(url) + [
        "-f", fmt_for(quality),
        "--merge-output-format", "mp4",
        "-o", template,
        "--newline",
        url,
    ]
    job["status"] = "downloading"
    started = time.time()
    try:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        tail = []
        for line in p.stdout:  # type: ignore
            line = line.strip()
            if not line:
                continue
            tail.append(line)
            tail = tail[-25:]
            if "[download]" in line and "%" in line:
                job["progress"] = line.split("]")[-1].strip()
            if time.time() - started > JOB_TIMEOUT:
                p.kill()
                raise RuntimeError("timeout")
        p.wait()
        if p.returncode != 0:
            err = "\n".join(tail[-6:])
            raise RuntimeError(err or f"yt-dlp exit {p.returncode}")

        files = [f for f in outdir.iterdir() if f.is_file() and not f.name.endswith(".part")]
        if not files:
            raise RuntimeError("no output file")
        media = max(files, key=lambda f: f.stat().st_size)
        job.update({
            "status": "done",
            "file": str(media),
            "filename": media.name,
            "size": media.stat().st_size,
            "file_url": f"/file/{job_id}",
            "finished_at": time.time(),
        })
        try:
            job["meta"] = probe(url)
        except Exception:
            pass
        if BIGFILES_SECRET and job["size"] >= BIGFILES_MIN_MB * 1024 * 1024:
            job["status"] = "uploading"
            try:
                job["link"] = upload_big(media, media.name)
            except Exception as exc:  # noqa: BLE001
                job["upload_error"] = str(exc)[-300:]
            job["status"] = "done"
    except Exception as exc:  # noqa: BLE001
        job.update({"status": "error", "error": str(exc)[-1200:], "finished_at": time.time()})
    finally:
        job["elapsed"] = round(time.time() - started, 1)


@app.get("/")
def root():
    return {
        "name": "video-downloader",
        "docs": "/docs",
        "endpoints": ["GET /health", "POST /info", "POST /download", "GET /job/{id}", "GET /file/{id}",
                      "POST /edit", "POST /timeline", "POST /motion",
                      "POST /trim/upload", "POST /merge/upload",
                      "POST /compress/upload", "GET /compress/{id}", "POST /ytsearch"],
    }


@app.get("/health")
def health():
    return {"ok": True, "yt_dlp": yt_dlp_version(), "ffmpeg": FFMPEG, "cookies": COOKIES.exists(),
            "jobs": len(JOBS),
            "bigfiles": bool(BIGFILES_SECRET),
            "bf_min_mb": BIGFILES_MIN_MB,
            "bf_len": len(BIGFILES_SECRET),
            "warp": {"proxy": bool(WARP_PROXY), "ok": WARP_OK, "url": WARP_PROXY},
            "pot": (pot_mod.status() if pot_mod else None),
            "compress": True,
            "ytsearch": True}


@app.post("/info")
def info(req: InfoReq):
    try:
        return probe(req.url)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=str(exc)[-1200:])


@app.post("/download")
def download(req: DlReq):
    if not req.url.startswith("http"):
        raise HTTPException(status_code=400, detail="url must start with http")
    job_id = uuid.uuid4().hex[:12]
    JOBS[job_id] = {
        "job_id": job_id,
        "url": req.url,
        "quality": req.quality or "720",
        "status": "queued",
        "created_at": time.time(),
    }
    threading.Thread(target=run_job, args=(job_id, req.url, req.quality or "720"), daemon=True).start()
    return {"job_id": job_id, "status": "queued"}


@app.get("/job/{job_id}")
def job_status(job_id: str):
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="unknown job")
    return {k: v for k, v in job.items() if k != "file"}


@app.get("/file/{job_id}")
def job_file(job_id: str):
    job = JOBS.get(job_id)
    if not job or job.get("status") != "done":
        raise HTTPException(status_code=404, detail="file not ready")
    path = Path(job["file"])
    if not path.exists():
        raise HTTPException(status_code=410, detail="file expired")
    return FileResponse(path, media_type="application/octet-stream", filename=job["filename"])


class ProbeReq(BaseModel):
    url: str = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


@app.post("/warpcheck")
def warpcheck(req: ProbeReq):
    """Live test: YouTube through WARP vs direct. Answers in one call."""
    global WARP_OK
    def run(proxy: Optional[str]) -> dict:
        cmd = [sys.executable, "-m", "yt_dlp", "--simulate", "--no-warnings",
               "--socket-timeout", "25", "--print", "%(title)s|%(duration)s"]
        if proxy:
            cmd += ["--proxy", proxy]
        cmd.append(req.url)
        t0 = time.time()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=170)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)[-300:]}
        return {"ok": p.returncode == 0, "out": (p.stdout or "").strip()[:200],
                "error": (p.stderr or "").strip()[-400:], "secs": round(time.time() - t0, 1)}

    direct = run(None)
    via_warp = run(WARP_PROXY) if WARP_PROXY else {"ok": False, "error": "no WARP_PROXY"}
    WARP_OK = bool(via_warp.get("ok"))
    try:
        log_tail = Path("/tmp/warp.log").read_bytes()[-900:].decode("utf-8", "replace")
    except Exception:
        log_tail = ""
    return {"direct": direct, "warp": via_warp, "warp_enabled": WARP_OK,
            "warp_proxy": WARP_PROXY, "warp_log": log_tail}


_FB = {"state": "idle", "log": ""}


def _fb_boot() -> None:
    _FB["state"] = "installing"
    try:
        p = subprocess.run([sys.executable, "-m", "playwright", "install", "chromium"],
                           capture_output=True, text=True, timeout=900)
        _FB["log"] = ((p.stdout or "")[-600:] + (p.stderr or "")[-600:])[-1200:]
        _FB["state"] = "installed" if p.returncode == 0 else "install_failed"
    except Exception as exc:  # noqa: BLE001
        _FB["log"] = str(exc)[:400]
        _FB["state"] = "install_failed"


@app.post("/fbboot")
def fbboot():
    """Download the Chromium build in the background (Render runs uvicorn directly,
    so the build command never installs it)."""
    if _FB["state"] in ("idle", "install_failed"):
        _FB["state"] = "starting"
        threading.Thread(target=_fb_boot, daemon=True).start()
    return {"state": _FB["state"], "log": _FB["log"][-400:]}


@app.post("/fbtest")
def fbtest():
    """Feasibility probe: can this free instance run a headless browser at all?"""
    out = {"python": sys.version.split()[0], "browser_state": _FB["state"], "boot_log": _FB["log"][-300:]}
    try:
        out["mem_total_mb"] = round(int(open("/proc/meminfo").read().split()[1]) / 1024)
    except Exception:
        pass
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:  # noqa: BLE001
        out["playwright"] = "import failed: " + str(exc)[:200]
        out["ok"] = False
        return out
    out["playwright"] = "imported"
    t0 = time.time()
    try:
        with sync_playwright() as p:
            b = p.chromium.launch(headless=True, args=[
                "--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu", "--single-process"])
            out["launch_secs"] = round(time.time() - t0, 1)
            pg = b.new_page()
            t1 = time.time()
            pg.goto("https://example.com", timeout=60000)
            out["example_secs"] = round(time.time() - t1, 1)
            out["title"] = pg.title()
            t2 = time.time()
            try:
                pg.goto("https://m.facebook.com/", timeout=90000)
                out["fb_secs"] = round(time.time() - t2, 1)
                out["fb_title"] = pg.title()[:80]
            except Exception as exc:  # noqa: BLE001
                out["fb_error"] = str(exc)[:300]
            b.close()
        out["ok"] = True
    except Exception as exc:  # noqa: BLE001
        out["ok"] = False
        out["error"] = str(exc)[:600]
    out["total_secs"] = round(time.time() - t0, 1)
    return out


def cleaner() -> None:
    while True:
        time.sleep(120)
        now = time.time()
        for jid, job in list(JOBS.items()):
            done_at = job.get("finished_at")
            if done_at and now - done_at > FILE_TTL:
                shutil.rmtree(BASE / jid, ignore_errors=True)
                JOBS.pop(jid, None)
        for d in BASE.iterdir():
            if d.is_dir() and d.name not in JOBS:
                try:
                    if now - d.stat().st_mtime > FILE_TTL:
                        shutil.rmtree(d, ignore_errors=True)
                except Exception:
                    pass


PROBES: dict = {}


def _probe_clients(job_id: str, url: str) -> None:
    """Try every yt-dlp player client against a YouTube URL and record what happens."""
    clients = ["tv", "tv_embedded", "web_safari", "mweb", "android_vr", "ios",
               "web_embedded", "web", "android", "tv_simply"]
    results = {}
    PROBES[job_id] = {"status": "running", "url": url, "results": results}
    for c in clients:
        cmd = [sys.executable, "-m", "yt_dlp", "--no-warnings", "--simulate",
               "--socket-timeout", "20", "--extractor-args",
               f"youtube:player_client={c}", "--print", "%(title)s|%(duration)s|%(format_id)s", url]
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
            if p.returncode == 0 and p.stdout.strip():
                results[c] = {"ok": True, "out": p.stdout.strip()[:200]}
            else:
                tail = (p.stderr or "").strip().splitlines()
                results[c] = {"ok": False, "err": (tail[-1] if tail else "")[:200]}
        except subprocess.TimeoutExpired:
            results[c] = {"ok": False, "err": "timeout"}
    PROBES[job_id]["status"] = "done"


@app.post("/ytprobe")
def ytprobe(req: InfoReq):
    job_id = uuid.uuid4().hex[:10]
    PROBES[job_id] = {"status": "running", "url": req.url, "results": {}}
    threading.Thread(target=_probe_clients, args=(job_id, req.url), daemon=True).start()
    return {"probe_id": job_id}


@app.get("/ytprobe/{probe_id}")
def ytprobe_status(probe_id: str):
    job = PROBES.get(probe_id)
    if not job:
        raise HTTPException(status_code=404, detail="unknown probe")
    return job


try:
    import edit as edit_mod  # noqa: E402

    edit_mod.bind(JOBS, FFMPEG)
    app.include_router(edit_mod.router)
except Exception as exc:  # noqa: BLE001
    print("edit module unavailable:", exc)

try:
    import compress as compress_mod  # noqa: E402

    compress_mod.bind(JOBS, FFMPEG)
    app.include_router(compress_mod.router)
except Exception as exc:  # noqa: BLE001
    print("compress module unavailable:", exc)

try:
    import cut as cut_mod  # noqa: E402

    cut_mod.bind(JOBS, FFMPEG)
    app.include_router(cut_mod.router)
except Exception as exc:  # noqa: BLE001
    print("cut module unavailable:", exc)

try:
    import motion as motion_mod  # noqa: E402

    app.include_router(motion_mod.router)
except Exception as exc:  # noqa: BLE001
    print("motion module unavailable:", exc)

try:
    import pot as pot_mod  # noqa: E402

    pot_mod.ensure_provider()
except Exception as exc:  # noqa: BLE001
    pot_mod = None
    print("pot bootstrap unavailable:", exc)


threading.Thread(target=cleaner, daemon=True).start()
