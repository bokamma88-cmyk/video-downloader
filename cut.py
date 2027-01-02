"""
Cut API — trim and merge with ffmpeg.

POST /trim/upload   (multipart: file + start + end + copy)      -> {trim_id}
POST /trim          (json: {job_id|url, start, end})            -> {trim_id}
GET  /trim/{id}                                                 -> status
GET  /trim/{id}/file                                            -> the trimmed file

POST /merge/upload  (multipart: files[])                        -> {merge_id}
POST /merge         (json: {job_ids: [...]})                     -> {merge_id}
GET  /merge/{id}                                                -> status
GET  /merge/{id}/file                                           -> the merged file

Trim uses stream copy first (fast, -c copy) and falls back to a re-encode when
the cut does not land (keyframe boundary). Merge uses the concat demuxer with
stream copy first, then a normalised re-encode when the inputs differ.
Durations are read from ffmpeg's own banner (no ffprobe needed).
"""

import json
import os
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import List, Optional

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel

import compress as cz

BASE = Path("/tmp/vdl")
BASE.mkdir(parents=True, exist_ok=True)

JOBS: dict = {}
CUTS: dict = {}
FFMPEG: Optional[str] = None
router = APIRouter()

JOB_TIMEOUT = int(os.environ.get("JOB_TIMEOUT", "600"))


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


def _run(cmd: list, timeout: int = JOB_TIMEOUT) -> str:
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError(((p.stderr or "")[-1200:] or f"ffmpeg exit {p.returncode}"))
    return p.stderr or ""


def _dur(path: Path) -> float:
    try:
        return float(cz.probe_media(path).get("duration") or 0)
    except Exception:
        return 0.0


class TrimReq(BaseModel):
    job_id: Optional[str] = None
    url: Optional[str] = None
    quality: str = "720"
    start: float = 0
    end: float = 0
    copy: bool = True


class MergeReq(BaseModel):
    job_ids: List[str] = []


def _start_trim(source: Path, start: float, end: float, copy_first: bool) -> dict:
    trim_id = uuid.uuid4().hex[:12]
    CUTS[trim_id] = {"trim_id": trim_id, "status": "queued", "created_at": time.time(),
                     "start": float(start), "end": float(end)}
    threading.Thread(target=_do_trim, args=(trim_id, source, start, end, copy_first),
                     daemon=True).start()
    return {"trim_id": trim_id, "status": "queued"}


def _do_trim(trim_id: str, source: Path, start: float, end: float, copy_first: bool) -> None:
    job = CUTS[trim_id]
    job["status"] = "rendering"
    t0 = time.time()
    outdir = BASE / f"trim-{trim_id}"
    outdir.mkdir(parents=True, exist_ok=True)
    out = outdir / "trim.mp4"
    try:
        src_dur = _dur(source)
        s = max(0.0, float(start or 0))
        e = float(end or 0)
        if e <= 0 or (src_dur and e > src_dur + 0.05):
            e = src_dur or e
        if e <= s:
            raise RuntimeError("النهاية لازم تكون بعد البداية (start < end)")
        want = round(e - s, 2)
        ff = _ff()
        attempts = []
        if copy_first:
            attempts.append([
                ff, "-hide_banner", "-y", "-ss", f"{s:.3f}", "-to", f"{e:.3f}", "-i", str(source),
                "-c", "copy", "-avoid_negative_ts", "make_zero", "-movflags", "+faststart", str(out),
            ])
        attempts.append([
            ff, "-hide_banner", "-y", "-ss", f"{s:.3f}", "-to", f"{e:.3f}", "-i", str(source),
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "26", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(out),
        ])
        last_err = ""
        got = 0.0
        for cmd in attempts:
            try:
                if out.exists():
                    out.unlink()
                _run(cmd)
                got = _dur(out)
                # a stream copy can overshoot to the next keyframe; accept small drift
                if got > 0.05 and abs(got - want) <= max(1.5, want * 0.25):
                    break
                last_err = f"duration {got:.2f}s != requested {want:.2f}s"
            except Exception as exc:  # noqa: BLE001
                last_err = str(exc)
        if not out.exists() or got <= 0.05:
            raise RuntimeError(last_err or "trim produced no output")
        job.update({
            "status": "done", "filename": out.name, "size": out.stat().st_size,
            "duration": round(got, 2), "requested": want, "source_duration": round(src_dur, 2),
            "start": round(s, 2), "end": round(e, 2),
            "file_url": f"/trim/{trim_id}/file", "finished_at": time.time(), "_file": str(out),
        })
    except Exception as exc:  # noqa: BLE001
        job.update({"status": "error", "error": str(exc)[-1500:], "finished_at": time.time()})
    finally:
        job["elapsed"] = round(time.time() - t0, 1)


def _start_merge(sources: List[Path]) -> dict:
    merge_id = uuid.uuid4().hex[:12]
    CUTS[merge_id] = {"merge_id": merge_id, "status": "queued", "created_at": time.time(),
                      "inputs": len(sources)}
    threading.Thread(target=_do_merge, args=(merge_id, sources), daemon=True).start()
    return {"merge_id": merge_id, "status": "queued"}


def _do_merge(merge_id: str, sources: List[Path]) -> None:
    job = CUTS[merge_id]
    job["status"] = "rendering"
    t0 = time.time()
    outdir = BASE / f"merge-{merge_id}"
    outdir.mkdir(parents=True, exist_ok=True)
    out = outdir / "merged.mp4"
    try:
        if len(sources) < 2:
            raise RuntimeError("محتاج ملفين على الأقل للدمج")
        ff = _ff()
        parts = []
        for i, src in enumerate(sources):
            d = _dur(src)
            if d <= 0.05:
                raise RuntimeError(f"الملف رقم {i + 1} مش فيديو صالح")
            parts.append({"path": src, "duration": d})
        want = round(sum(p["duration"] for p in parts), 2)
        listfile = outdir / "list.txt"
        lines = []
        for p in parts:
            safe = str(p["path"]).replace("'", "'\\''")
            lines.append(f"file '{safe}'")
        listfile.write_text("\n".join(lines) + "\n", encoding="utf-8")
        first = cz.probe_media(parts[0]["path"])
        w = int(first.get("width") or 0) or 720
        h = int(first.get("height") or 0) or 1280
        if w % 2:
            w -= 1
        if h % 2:
            h -= 1
        attempts = [
            [ff, "-hide_banner", "-y", "-f", "concat", "-safe", "0", "-i", str(listfile),
             "-c", "copy", "-movflags", "+faststart", str(out)],
            [ff, "-hide_banner", "-y", "-f", "concat", "-safe", "0", "-i", str(listfile),
             "-vf", f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
                    f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30",
             "-c:v", "libx264", "-preset", "veryfast", "-crf", "26", "-pix_fmt", "yuv420p",
             "-c:a", "aac", "-ar", "44100", "-ac", "2", "-movflags", "+faststart", str(out)],
        ]
        last_err = ""
        got = 0.0
        for cmd in attempts:
            try:
                if out.exists():
                    out.unlink()
                _run(cmd)
                got = _dur(out)
                if got > 0.05 and abs(got - want) <= max(2.0, want * 0.2):
                    break
                last_err = f"duration {got:.2f}s != expected {want:.2f}s"
            except Exception as exc:  # noqa: BLE001
                last_err = str(exc)
        if not out.exists() or got <= 0.05:
            raise RuntimeError(last_err or "merge produced no output")
        job.update({
            "status": "done", "filename": out.name, "size": out.stat().st_size,
            "duration": round(got, 2), "expected": want, "inputs": len(parts),
            "file_url": f"/merge/{merge_id}/file", "finished_at": time.time(), "_file": str(out),
        })
    except Exception as exc:  # noqa: BLE001
        job.update({"status": "error", "error": str(exc)[-1500:], "finished_at": time.time()})
    finally:
        job["elapsed"] = round(time.time() - t0, 1)


# ---------------- trim ----------------

@router.post("/trim")
def trim(req: TrimReq):
    if req.job_id:
        src = JOBS.get(req.job_id)
        if not src or src.get("status") != "done":
            raise HTTPException(status_code=404, detail="source job not finished")
        return _start_trim(Path(src["file"]), req.start, req.end, req.copy)
    if req.url:
        raise HTTPException(status_code=400, detail="send job_id or POST /trim/upload")
    raise HTTPException(status_code=400, detail="send job_id or POST /trim/upload")


@router.post("/trim/upload")
async def trim_upload(file: UploadFile = File(...), start: float = Form(0), end: float = Form(0),
                      copy: bool = Form(True)):
    dest = BASE / f"upload-{uuid.uuid4().hex[:8]}-{file.filename}"
    with dest.open("wb") as fh:
        shutil.copyfileobj(file.file, fh)
    return _start_trim(dest, start, end, copy)


@router.get("/trim/{trim_id}")
def trim_status(trim_id: str):
    job = CUTS.get(trim_id)
    if not job or "trim_id" not in job:
        raise HTTPException(status_code=404, detail="unknown trim")
    return {k: v for k, v in job.items() if not k.startswith("_")}


@router.get("/trim/{trim_id}/file")
def trim_file(trim_id: str):
    job = CUTS.get(trim_id)
    if not job or job.get("status") != "done":
        raise HTTPException(status_code=404, detail="not ready")
    path = Path(job["_file"])
    if not path.exists():
        raise HTTPException(status_code=410, detail="expired")
    return FileResponse(path, media_type="application/octet-stream", filename=job["filename"])


# ---------------- merge ----------------

@router.post("/merge")
def merge(req: MergeReq):
    if len(req.job_ids) < 2:
        raise HTTPException(status_code=400, detail="send at least two job_ids")
    sources = []
    for jid in req.job_ids:
        src = JOBS.get(jid)
        if not src or src.get("status") != "done":
            raise HTTPException(status_code=404, detail=f"job {jid} not finished")
        sources.append(Path(src["file"]))
    return _start_merge(sources)


@router.post("/merge/upload")
async def merge_upload(files: List[UploadFile] = File(...)):
    if len(files) < 2:
        raise HTTPException(status_code=400, detail="send at least two files")
    dests = []
    for f in files:
        dest = BASE / f"upload-{uuid.uuid4().hex[:8]}-{f.filename}"
        with dest.open("wb") as fh:
            shutil.copyfileobj(f.file, fh)
        dests.append(dest)
    return _start_merge(dests)


@router.get("/merge/{merge_id}")
def merge_status(merge_id: str):
    job = CUTS.get(merge_id)
    if not job or "merge_id" not in job:
        raise HTTPException(status_code=404, detail="unknown merge")
    return {k: v for k, v in job.items() if not k.startswith("_")}


@router.get("/merge/{merge_id}/file")
def merge_file(merge_id: str):
    job = CUTS.get(merge_id)
    if not job or job.get("status") != "done":
        raise HTTPException(status_code=404, detail="not ready")
    path = Path(job["_file"])
    if not path.exists():
        raise HTTPException(status_code=410, detail="expired")
    return FileResponse(path, media_type="application/octet-stream", filename=job["filename"])
