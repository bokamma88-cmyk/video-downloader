"""
Editing API — timeline based, ffmpeg.

POST /edit  {"job_id": "...", "spec": {...}}  or  {"url": "...", "spec": {...}}
POST /edit/upload  (multipart: file + spec json string)
GET  /edit/{edit_id}          status
GET  /edit/{edit_id}/file     the rendered file

spec (all optional):
  clips: [{start, end, speed, freeze}]      cut list inside the source (default: whole source)
  transitions: [{type: fade|zoomin|slideleft|slideup|circleopen, duration}]
  captions: [{start, end, text}]            Arabic burned in, liquid-glass band
  title: {text, start, end}                 opening title card
  place: {text, start, end}                 corner label
  music: {enabled, level}                   generated royalty-free pad
  width / height, crf, format
"""

import json
import os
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

import render_timeline as rt

BASE = Path("/tmp/vdl")
BASE.mkdir(parents=True, exist_ok=True)
FONT_DIR = Path("/tmp/fonts")
FONT_DIR.mkdir(parents=True, exist_ok=True)

# make sure an Arabic font is where render_timeline expects it
for font in Path(__file__).parent.glob("*.ttf"):
    target = FONT_DIR / font.name
    if not target.exists():
        try:
            shutil.copyfile(font, target)
        except Exception:
            pass

EDITS: dict = {}
JOBS: dict = {}
FFMPEG: Optional[str] = None
router = APIRouter()


def bind(jobs: dict, ffmpeg: Optional[str]) -> None:
    global JOBS, FFMPEG
    JOBS = jobs
    FFMPEG = ffmpeg
    if ffmpeg:
        os.environ.setdefault("FFMPEG_BIN", ffmpeg)


def _has_audio(path: Path) -> bool:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries",
             "stream=index", "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, timeout=30,
        )
        return bool((out.stdout or "").strip())
    except Exception:
        return True


class EditReq(BaseModel):
    job_id: Optional[str] = None
    url: Optional[str] = None
    quality: str = "720"
    spec: dict = {}


def _render(edit_id: str, source: Path, spec: dict) -> None:
    job = EDITS[edit_id]
    outdir = BASE / f"edit-{edit_id}"
    outdir.mkdir(parents=True, exist_ok=True)
    job["status"] = "rendering"
    started = time.time()
    try:
        clips = spec.get("clips") or [{}]
        has_audio = _has_audio(source)
        built = []
        for c in clips:
            built.append({
                "file": str(source),
                "start": float(c.get("start", 0)),
                "end": float(c.get("end", c.get("start", 0) + 30)),
                "speed": float(c.get("speed", 1.0)),
                "freeze": float(c.get("freeze", 0)) or None,
                "has_audio": has_audio,
            })
        width = int(spec.get("width", 480))
        height = int(spec.get("height", 854))
        rt.W, rt.H = width, height
        out = outdir / f"output.{spec.get('format', 'mp4')}"
        plan = {
            "clips": built,
            "transitions": spec.get("transitions", []),
            "captions": spec.get("captions", []),
            "title": spec.get("title"),
            "place": spec.get("place"),
            "music": spec.get("music", {"enabled": False}),
            "audio": spec.get("audio", {"normalize": True, "denoise": False}),
            "preset": spec.get("preset", "ultrafast"),
            "crf": int(spec.get("crf", 26)),
            "ass_path": str(outdir / "subs.ass"),
            "out": str(out),
        }
        cmd, total = rt.build(plan)
        Path(plan["ass_path"]).write_text(rt.build_ass(plan, total), encoding="utf-8")
        job["total_duration"] = round(total, 2)
        p = subprocess.run(cmd, capture_output=True, text=True,
                           timeout=int(os.environ.get("JOB_TIMEOUT", "600")))
        if p.returncode != 0 or not out.exists():
            raise RuntimeError((p.stderr or "")[-1500:] or f"ffmpeg exit {p.returncode}")
        job.update({
            "status": "done",
            "filename": out.name,
            "size": out.stat().st_size,
            "duration": round(total, 2),
            "file_url": f"/edit/{edit_id}/file",
            "finished_at": time.time(),
            "_file": str(out),
        })
    except Exception as exc:  # noqa: BLE001
        job.update({"status": "error", "error": str(exc)[-1500:], "finished_at": time.time()})
    finally:
        job["elapsed"] = round(time.time() - started, 1)


def _start(source: Path, spec: dict) -> dict:
    edit_id = uuid.uuid4().hex[:12]
    EDITS[edit_id] = {"edit_id": edit_id, "status": "queued", "created_at": time.time()}
    threading.Thread(target=_render, args=(edit_id, source, spec), daemon=True).start()
    return {"edit_id": edit_id, "status": "queued"}


def _download_then_edit(job_id: str, url: str, quality: str, spec: dict) -> None:
    from app import run_job  # late import to avoid a cycle

    run_job(job_id, url, quality)
    job = JOBS.get(job_id, {})
    if job.get("status") == "done":
        res = _start(Path(job["file"]), spec)
        job["edit_id"] = res["edit_id"]
    else:
        job["edit_error"] = "download failed"


@router.post("/edit")
def edit(req: EditReq):
    if req.job_id:
        src = JOBS.get(req.job_id)
        if not src or src.get("status") != "done":
            raise HTTPException(status_code=404, detail="source job not finished")
        return _start(Path(src["file"]), req.spec)
    if req.url:
        job_id = uuid.uuid4().hex[:12]
        JOBS[job_id] = {"job_id": job_id, "url": req.url, "quality": req.quality,
                        "status": "queued", "created_at": time.time()}
        threading.Thread(target=_download_then_edit,
                         args=(job_id, req.url, req.quality, req.spec), daemon=True).start()
        return {"job_id": job_id, "status": "queued",
                "note": "downloading then editing; poll /job/{job_id}, then its edit_id"}
    raise HTTPException(status_code=400, detail="send job_id or url, or POST /edit/upload")


@router.post("/edit/upload")
async def edit_upload(file: UploadFile = File(...), spec: str = Form("{}")):
    dest = BASE / f"upload-{uuid.uuid4().hex[:8]}-{file.filename}"
    with dest.open("wb") as fh:
        shutil.copyfileobj(file.file, fh)
    return _start(dest, json.loads(spec or "{}"))


@router.get("/edit/{edit_id}")
def edit_status(edit_id: str):
    job = EDITS.get(edit_id)
    if not job:
        raise HTTPException(status_code=404, detail="unknown edit")
    return {k: v for k, v in job.items() if not k.startswith("_")}


@router.get("/edit/{edit_id}/file")
def edit_file(edit_id: str):
    job = EDITS.get(edit_id)
    if not job or job.get("status") != "done":
        raise HTTPException(status_code=404, detail="not ready")
    path = Path(job["_file"])
    if not path.exists():
        raise HTTPException(status_code=410, detail="expired")
    return FileResponse(path, media_type="application/octet-stream", filename=job["filename"])
