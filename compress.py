"""
Compression API — ffmpeg (video) + Pillow (images).

POST /compress/upload   multipart: file + spec (JSON string)  -> {"compress_id", "status"}
POST /compress          {"job_id"|"url", "spec": {...}}       -> compress a downloaded/known file
GET  /compress/{id}     status / sizes / settings / file_url
GET  /compress/{id}/file

spec (all optional):
  kind:      "video" | "image" | "auto"      (default auto, sniffed from the file)
  tier:      "high" | "medium" | "small"     (default medium)
  target_mb: number                          (video) aim under this size, two-pass
  target_kb: number                          (image) aim under this size
  max_dim:   number                          hard cap for the longest side
"""

import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel

BASE = Path("/tmp/vdl")
BASE.mkdir(parents=True, exist_ok=True)

COMPRESS = {}
JOBS: dict = {}
FFMPEG: Optional[str] = None
router = APIRouter()

JOB_TIMEOUT = int(os.environ.get("JOB_TIMEOUT", "900"))

# tier -> (max longest side, crf, audio kbps, preset)
TIERS = {
    "high": {"dim": 0, "crf": 22, "abr": "128k", "preset": "veryfast"},
    "medium": {"dim": 0, "crf": 27, "abr": "96k", "preset": "veryfast"},
    "small": {"dim": 0, "crf": 31, "abr": "64k", "preset": "veryfast"},
}

VIDEO_EXT = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".3gp", ".ts", ".flv", ".wmv"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff", ".heic", ".heif"}


def bind(jobs: dict, ffmpeg: Optional[str]) -> None:
    global JOBS, FFMPEG
    JOBS = jobs
    FFMPEG = ffmpeg


def _ff() -> str:
    if FFMPEG:
        return FFMPEG
    found = shutil.which("ffmpeg")
    if not found:
        raise RuntimeError("ffmpeg not available")
    return found


def _mb(n: int) -> float:
    return round((n or 0) / 1048576.0, 2)


# ---------------------------------------------------------------- probe

def probe_media(path: Path) -> dict:
    """Read duration / size / streams out of ffmpeg's own banner (no ffprobe needed)."""
    info = {"duration": 0.0, "width": 0, "height": 0, "vcodec": "", "acodec": "",
            "audio": False, "video": False, "bitrate_kbps": 0}
    try:
        p = subprocess.run([_ff(), "-hide_banner", "-i", str(path)],
                           capture_output=True, text=True, timeout=120)
        txt = (p.stderr or "") + (p.stdout or "")
    except Exception:
        return info
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+\.?\d*)", txt)
    if m:
        info["duration"] = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    m = re.search(r"bitrate:\s*(\d+)\s*kb/s", txt)
    if m:
        info["bitrate_kbps"] = int(m.group(1))
    for line in txt.splitlines():
        line = line.strip()
        if line.startswith("Stream #") and "Video:" in line:
            info["video"] = True
            m = re.search(r"Video:\s*([a-zA-Z0-9_\-]+)", line)
            if m:
                info["vcodec"] = m.group(1)
            m = re.search(r"(\d{2,5})x(\d{2,5})", line)
            if m:
                info["width"], info["height"] = int(m.group(1)), int(m.group(2))
        elif line.startswith("Stream #") and "Audio:" in line:
            info["audio"] = True
            m = re.search(r"Audio:\s*([a-zA-Z0-9_\-]+)", line)
            if m:
                info["acodec"] = m.group(1)
    return info


def _kind_of(path: Path, spec: dict) -> str:
    k = str(spec.get("kind") or "auto").lower()
    if k in ("video", "image"):
        return k
    ext = path.suffix.lower()
    if ext in IMAGE_EXT:
        return "image"
    if ext in VIDEO_EXT:
        return "video"
    with path.open("rb") as fh:
        head = fh.read(12)
    if head[4:8] == b"ftyp":
        return "video"
    if head[:3] == b"\xff\xd8\xff" or head[:8] == b"\x89PNG\r\n\x1a\n":
        return "image"
    return "file"


# ---------------------------------------------------------------- video

def _even(n: int) -> int:
    return max(2, int(n) // 2 * 2)


def _scale_dims(w: int, h: int, cap: int) -> tuple:
    if not w or not h:
        return 0, 0
    longest = max(w, h)
    if cap <= 0 or longest <= cap:
        return _even(w), _even(h)
    f = cap / float(longest)
    return _even(int(round(w * f))), _even(int(round(h * f)))


def _run_ffmpeg(cmd: list, timeout: int) -> str:
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError(((p.stderr or "")[-900:] or f"ffmpeg exit {p.returncode}"))
    return p.stderr or ""


def compress_video(src: Path, out: Path, spec: dict, job: dict) -> dict:
    info = probe_media(src)
    tier = str(spec.get("tier") or "medium").lower()
    if tier not in TIERS:
        tier = "medium"
    t = TIERS[tier]
    cap = int(spec.get("max_dim") or t["dim"])
    if info["width"] and info["height"]:
        cap = min(cap, max(info["width"], info["height"]))
    w, h = _scale_dims(info["width"], info["height"], cap)
    duration = float(info["duration"] or 0)
    target_mb = float(spec.get("target_mb") or 0)
    settings = {"tier": tier, "crf": t["crf"], "preset": t["preset"], "audio": t["abr"],
                "scale": f"{w}x{h}" if w else "keep", "target_mb": target_mb or None,
                "two_pass": False, "source_duration": round(duration, 1)}

    vf = []
    if w and h and (w, h) != (_even(info["width"]), _even(info["height"])):
        vf.append(f"scale={w}:{h}")
    vf.append("format=yuv420p")
    vf_arg = ",".join(vf)

    base = [_ff(), "-y", "-hide_banner", "-loglevel", "error", "-i", str(src),
            "-map_metadata", "-1", "-map_chapters", "-1"]
    if not info["audio"]:
        base += ["-an"]

    audio_args = ["-c:a", "aac", "-b:a", t["abr"], "-ac", "2"] if info["audio"] else []

    v_kbps = 0
    src_kbps = int(info.get("bitrate_kbps") or 0)
    if target_mb and duration > 0:
        # leave room for the container + audio, then aim 8% under the cap
        audio_kbps = int(str(t["abr"]).rstrip("k")) if info["audio"] else 0
        total_kbps = (target_mb * 0.92 * 8192.0) / duration
        v_kbps = int(max(120, total_kbps - audio_kbps))
        if src_kbps and v_kbps >= src_kbps:
            v_kbps = 0
        settings["video_kbps"] = v_kbps or None

    if v_kbps:
        # two-pass at the target bitrate: accurate size, no wasted bits.
        # pass 1 runs ultrafast so the extra pass stays cheap.
        settings["two_pass"] = True
        passlog = f"/tmp/pass-{job['compress_id']}"
        common = base + ["-c:v", "libx264", "-preset", t["preset"], "-profile:v", "high",
                         "-pix_fmt", "yuv420p", "-vf", vf_arg,
                         "-b:v", f"{v_kbps}k", "-maxrate", f"{int(v_kbps * 1.2)}k",
                         "-bufsize", f"{int(v_kbps * 2)}k"]
        fast = [x if x != t["preset"] else "ultrafast" for x in common]
        _run_ffmpeg(fast + ["-pass", "1", "-passlogfile", passlog, "-an", "-f", "mp4", "/dev/null"], JOB_TIMEOUT)
        _run_ffmpeg(common + ["-pass", "2", "-passlogfile", passlog] + audio_args +
                    ["-movflags", "+faststart", str(out)], JOB_TIMEOUT)
        for f in Path("/tmp").glob(f"pass-{job['compress_id']}*"):
            try:
                f.unlink()
            except Exception:
                pass
    else:
        _run_ffmpeg(base + ["-c:v", "libx264", "-preset", t["preset"], "-profile:v", "high",
                            "-pix_fmt", "yuv420p", "-vf", vf_arg, "-crf", str(t["crf"])] +
                    audio_args + ["-movflags", "+faststart", str(out)], JOB_TIMEOUT)
    return settings


# ---------------------------------------------------------------- image

def compress_image(src: Path, out: Path, spec: dict, job: dict) -> dict:
    from PIL import Image

    tier = str(spec.get("tier") or "medium").lower()
    cap = int(spec.get("max_dim") or {"high": 2000, "medium": 1600, "small": 1280}.get(tier, 1600))
    target_kb = int(spec.get("target_kb") or 0)
    settings = {"tier": tier, "max_dim": cap, "target_kb": target_kb or None, "quality": None}

    img = Image.open(src)
    img.load()
    has_alpha = img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info)
    if max(img.size) > cap:
        f = cap / float(max(img.size))
        img = img.resize((max(1, int(img.width * f)), max(1, int(img.height * f))), Image.LANCZOS)
    settings["output_size"] = "%dx%d" % (img.width, img.height)

    settings["format"] = "webp" if has_alpha else "jpg"

    def encode(image, quality: int) -> int:
        if has_alpha:
            image.convert("RGBA").save(out, "WEBP", quality=quality, method=6)
        else:
            image.convert("RGB").save(out, "JPEG", quality=quality, optimize=True,
                                      progressive=True, subsampling="4:2:0")
        return out.stat().st_size

    # highest quality that still fits the target, walking down until it does
    best = None
    for q in (92, 86, 80, 74, 68, 62, 56, 50, 44, 38, 32, 26):
        best = encode(img, q)
        settings["quality"] = q
        if not target_kb or best <= target_kb * 1024:
            break

    if target_kb and best and best > target_kb * 1024:
        # still too big: shrink the frame and try again
        for f in (0.85, 0.7, 0.55, 0.45):
            small = img.resize((max(1, int(img.width * f)), max(1, int(img.height * f))), Image.LANCZOS)
            size = encode(small, 62)
            settings["quality"] = 62
            settings["output_size"] = "%dx%d" % (small.width, small.height)
            if size <= target_kb * 1024:
                break
    return settings


# ---------------------------------------------------------------- zip

def compress_zip(src: Path, out: Path, spec: dict, job: dict) -> dict:
    import zipfile

    name = re.sub(r"[^\w.\-\u0600-\u06FF]+", "_", src.name)[:80] or "file"
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        z.write(src, arcname=name)
    return {"tier": "zip", "method": "zip", "deflate": 9, "entry": name}


# ---------------------------------------------------------------- worker thread

def _process(cid: str, src: Path, spec: dict) -> None:
    job = COMPRESS[cid]
    outdir = BASE / f"compress-{cid}"
    outdir.mkdir(parents=True, exist_ok=True)
    started = time.time()
    job["status"] = "working"
    try:
        before = src.stat().st_size
        kind = _kind_of(src, spec)
        job["kind"] = kind
        if kind == "file":
            out = outdir / "out.zip"
            settings = compress_zip(src, out, spec, job)
        elif kind == "image":
            out = outdir / "out.img"
            settings = compress_image(src, out, spec, job)
            final = outdir / ("out." + settings.get("format", "jpg"))
            out.replace(final)
            out = final
        else:
            out = outdir / "out.mp4"
            settings = compress_video(src, out, spec, job)
        if not out.exists() or out.stat().st_size == 0:
            raise RuntimeError("output empty")
        after = out.stat().st_size
        if after >= before and not spec.get("target_mb"):
            # compression made it bigger: hand back the original untouched
            out = src
            after = before
            settings["kept_original"] = True
        job.update({
            "status": "done",
            "filename": out.name if out != src else src.name,
            "before": before,
            "after": after,
            "before_mb": _mb(before),
            "after_mb": _mb(after),
            "saved_pct": round(100.0 - (after * 100.0 / before), 1) if before else 0,
            "settings": settings,
            "file_url": f"/compress/{cid}/file",
            "finished_at": time.time(),
            "_file": str(out),
        })
    except Exception as exc:  # noqa: BLE001
        job.update({"status": "error", "error": str(exc)[-1200:], "finished_at": time.time()})
    finally:
        job["elapsed"] = round(time.time() - started, 1)


def _start(src: Path, spec: dict) -> dict:
    cid = uuid.uuid4().hex[:12]
    COMPRESS[cid] = {"compress_id": cid, "status": "queued", "created_at": time.time()}
    threading.Thread(target=_process, args=(cid, src, spec), daemon=True).start()
    return {"compress_id": cid, "status": "queued"}


class CompressReq(BaseModel):
    job_id: Optional[str] = None
    url: Optional[str] = None
    spec: dict = {}


@router.post("/compress")
def compress(req: CompressReq):
    if req.job_id:
        src = JOBS.get(req.job_id)
        if not src or src.get("status") != "done":
            raise HTTPException(status_code=404, detail="source job not finished")
        return _start(Path(src["file"]), req.spec)
    raise HTTPException(status_code=400, detail="send job_id, or POST /compress/upload")


@router.post("/compress/upload")
async def compress_upload(file: UploadFile = File(...), spec: str = Form("{}")):
    name = (file.filename or "upload.bin").replace("/", "_")
    dest = BASE / f"up-{uuid.uuid4().hex[:8]}-{name}"
    with dest.open("wb") as fh:
        shutil.copyfileobj(file.file, fh)
    try:
        parsed = json.loads(spec or "{}")
    except Exception:
        parsed = {}
    return _start(dest, parsed)


class SearchReq(BaseModel):
    query: str
    n: int = 5


@router.post("/ytsearch")
def ytsearch(req: SearchReq):
    """Search YouTube by title/description and return candidate links."""
    q = (req.query or "").strip()
    if not q:
        raise HTTPException(status_code=400, detail="query required")
    n = max(1, min(int(req.n or 5), 10))
    from app import base_cmd  # late import to avoid a cycle

    cmd = base_cmd("youtube.com") + ["--dump-single-json", "--flat-playlist", f"ytsearch{n}:{q}"]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    if p.returncode != 0:
        raise HTTPException(status_code=502, detail=((p.stderr or "")[-600:] or "search failed"))
    try:
        d = json.loads(p.stdout)
    except Exception:
        raise HTTPException(status_code=502, detail="bad search output")
    items = []
    for e in (d.get("entries") or [])[:n]:
        if not e:
            continue
        vid = e.get("id") or ""
        url = e.get("url") or ""
        if not url.startswith("http"):
            url = "https://www.youtube.com/watch?v=" + (vid or url)
        items.append({
            "title": e.get("title") or "",
            "url": url,
            "duration": e.get("duration"),
            "channel": e.get("channel") or e.get("uploader") or "",
            "views": e.get("view_count"),
        })
    return {"query": q, "results": items}


@router.get("/compress/{cid}")
def compress_status(cid: str):
    job = COMPRESS.get(cid)
    if not job:
        raise HTTPException(status_code=404, detail="unknown compress job")
    return {k: v for k, v in job.items() if not k.startswith("_")}


@router.get("/compress/{cid}/file")
def compress_file(cid: str):
    job = COMPRESS.get(cid)
    if not job or job.get("status") != "done":
        raise HTTPException(status_code=404, detail="not ready")
    path = Path(job["_file"])
    if not path.exists():
        raise HTTPException(status_code=410, detail="expired")
    return FileResponse(path, media_type="application/octet-stream", filename=job["filename"])
