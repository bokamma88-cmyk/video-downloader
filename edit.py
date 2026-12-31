"""
Editing endpoints for the video service — ffmpeg based.

POST /edit  (multipart or JSON)
  body (JSON):
  {
    "job_id": "<id from /download>",      // or "url": "https://..." or upload a file
    "segments": [{"start": 3, "end": 18}, {"start": 40, "end": 55}],   // optional cut list
    "captions": [{"start": 0.5, "end": 3.2, "text": "نص عربي"}],       // optional burned subs
    "style": "glass",                      // "glass" | "plain"
    "remove_silence": false,
    "audio": {"normalize": true, "gain_db": 0, "denoise": false},
    "speed": 1.0,
    "height": 720,
    "crf": 24,
    "format": "mp4",
    "transition": {"type": "fade", "duration": 0.4}
  }

GET /edit/{edit_id}      -> job status (same shape as /job/{id})
GET /edit/{edit_id}/file -> finished file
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

BASE = Path("/tmp/vdl")
BASE.mkdir(parents=True, exist_ok=True)

EDITS: dict = {}
JOBS: dict = {}          # filled by app.py at import time via bind()
LOCK = threading.Lock()

FONT_DIR = Path("/tmp/fonts")
FONT_DIR.mkdir(parents=True, exist_ok=True)
FONT_CANDIDATES = [
    FONT_DIR / "NotoNaskhArabic-Regular.ttf",
    Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
]


def bind(jobs: dict, ffmpeg: Optional[str]) -> None:
    global JOBS, FFMPEG
    JOBS = jobs
    FFMPEG = ffmpeg


FFMPEG = None
router = APIRouter()


class Segment(BaseModel):
    start: float
    end: float


class Caption(BaseModel):
    start: float
    end: float
    text: str


class AudioOps(BaseModel):
    normalize: bool = True
    gain_db: float = 0.0
    denoise: bool = False


class Transition(BaseModel):
    type: str = "fade"
    duration: float = 0.4


class EditReq(BaseModel):
    job_id: Optional[str] = None
    url: Optional[str] = None
    segments: Optional[List[Segment]] = None
    captions: Optional[List[Caption]] = None
    style: str = "glass"
    remove_silence: bool = False
    audio: AudioOps = AudioOps()
    speed: float = 1.0
    height: int = 1080
    crf: int = 24
    format: str = "mp4"
    transition: Optional[Transition] = None


def ffmpeg_bin() -> str:
    if FFMPEG:
        return FFMPEG
    found = shutil.which("ffmpeg")
    if not found:
        raise RuntimeError("ffmpeg not available")
    return found


def ass_time(t: float) -> str:
    t = max(0.0, t)
    h = int(t // 3600)
    m = int((t % 3600) // 60)
    s = t % 60
    return f"{h}:{m:02d}:{s:05.2f}"


def build_ass(captions: List[Caption], style: str, height: int) -> str:
    """Liquid-glass look: big white Arabic text on a soft translucent box, fade in."""
    fs = max(28, int(height * 0.055))
    if style == "glass":
        style_line = (
            f"Style: Glass,Arial,{fs},&H00FFFFFF,&H00FFFFFF,&H90000000,&H90000000,"
            f"-1,0,0,0,100,100,0,0,1,{int(fs*0.45)},0,8,60,60,{int(height*0.82)},1"
        )
    else:
        style_line = (
            f"Style: Glass,Arial,{fs},&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,"
            f"-1,0,0,0,100,100,0,0,1,2,1,2,60,60,{int(height*0.82)},1"
        )
    head = (
        "[Script Info]\nScriptType: v4.00+\nPlayResX: 1080\n"
        f"PlayResY: {height}\nWrapStyle: 0\nScaledBorderAndShadow: yes\n\n"
        "[V4+ Styles]\n"
        "Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,"
        "BackColour,Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,"
        "BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding\n"
        f"{style_line}\n\n"
        "[Events]\nFormat: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text\n"
    )
    lines = []
    for c in captions:
        txt = c.text.replace("\n", "\\N")
        # soft fade-in/out so the box appears gently
        lines.append(
            f"Dialogue: 0,{ass_time(c.start)},{ass_time(c.end)},Glass,,0,0,0,,"
            f"{{\\fad(180,140)}}{txt}"
        )
    return head + "\n".join(lines) + "\n"


def find_font() -> Optional[Path]:
    for p in FONT_CANDIDATES:
        if p.exists():
            return p
    return None


def build_filter(req: EditReq, has_segments: bool) -> str:
    v = []
    a = []
    # image enhance
    v.append("eq=contrast=1.06:saturation=1.10:brightness=0.01")
    v.append(f"scale=-2:{req.height}")
    if req.speed and abs(req.speed - 1.0) > 0.01:
        v.append(f"setpts={1/req.speed:.4f}*PTS")
        a.append(f"atempo={min(max(req.speed,0.5),2.0):.3f}")
    if req.remove_silence:
        a.append("silenceremove=start_periods=1:start_threshold=-38dB:stop_periods=-1:"
                 "stop_threshold=-38dB:stop_duration=0.35")
    if req.audio.denoise:
        a.append("afftdn=nf=-25")
    if req.audio.normalize:
        a.append("loudnorm=I=-16:TP=-1.5:LRA=11")
    if abs(req.audio.gain_db) > 0.01:
        a.append(f"volume={req.audio.gain_db}dB")
    return ";".join([f"[v]{','.join(v)}[vout]"] + ([f"[a]{','.join(a)}[aout]"] if a else []))


def run_edit(edit_id: str, req: EditReq, source: Path) -> None:
    job = EDITS[edit_id]
    outdir = BASE / f"edit-{edit_id}"
    outdir.mkdir(parents=True, exist_ok=True)
    job["status"] = "rendering"
    started = time.time()
    try:
        # optional cut list -> temp segments, then concat
        work = source
        if req.segments:
            parts = []
            for i, seg in enumerate(req.segments):
                part = outdir / f"seg{i}.mp4"
                cmd = [ffmpeg_bin(), "-y", "-ss", str(seg.start), "-to", str(seg.end),
                       "-i", str(work), "-c", "copy", "-avoid_negative_ts", "1", str(part)]
                subprocess.run(cmd, check=True, capture_output=True)
                parts.append(part)
            if len(parts) > 1:
                lst = outdir / "list.txt"
                lst.write_text("".join(f"file '{p}'\n" for p in parts))
                joined = outdir / "joined.mp4"
                subprocess.run([ffmpeg_bin(), "-y", "-f", "concat", "-safe", "0",
                                "-i", str(lst), "-c", "copy", str(joined)],
                               check=True, capture_output=True)
                work = joined
            else:
                work = parts[0]

        filt = build_filter(req, bool(req.segments))
        cmd = [ffmpeg_bin(), "-y", "-i", str(work)]
        vf_extra = ""
        if req.captions:
            ass_path = outdir / "subs.ass"
            ass_path.write_text(build_ass(req.captions, req.style, req.height), encoding="utf-8")
            font = find_font()
            if font:
                vf_extra = f",subtitles={ass_path}:fontsdir={font.parent}"
            else:
                vf_extra = f",subtitles={ass_path}"
        # map built filters onto the main label
        filt = filt.replace("[v]", "[0:v]").replace("[a]", "[0:a]")
        if vf_extra:
            filt = filt.replace("[vout]", f"[vpre];[vpre]subtitles{''}[vout]") if False else filt
            filt = filt.replace("[vout]", "[vpre]") + f";[vpre]subtitles={ass_path}{''}[vout]"
        out = outdir / f"output.{req.format}"
        cmd += ["-filter_complex", filt, "-map", "[vout]"]
        if "[aout]" in filt:
            cmd += ["-map", "[aout]"]
        else:
            cmd += ["-map", "0:a?"]
        cmd += ["-threads", "2", "-filter_threads", "1", "-c:v", "libx264", "-preset", "veryfast", "-crf", str(req.crf),
                "-pix_fmt", "yuv420p", "-movflags", "+faststart"]
        if req.format == "mp4":
            cmd += ["-c:a", "aac", "-b:a", "128k"]
        cmd += [str(out)]
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=int(os.environ.get("JOB_TIMEOUT", "600")))
        if p.returncode != 0 or not out.exists():
            raise RuntimeError((p.stderr or "")[-1500:])
        job.update({
            "status": "done",
            "file": str(out),
            "filename": out.name,
            "size": out.stat().st_size,
            "file_url": f"/edit/{edit_id}/file",
            "finished_at": time.time(),
        })
    except Exception as exc:  # noqa: BLE001
        job.update({"status": "error", "error": str(exc)[-1500:], "finished_at": time.time()})
    finally:
        job["elapsed"] = round(time.time() - started, 1)


def _start(req: EditReq, source: Optional[Path]) -> dict:
    edit_id = uuid.uuid4().hex[:12]
    EDITS[edit_id] = {"edit_id": edit_id, "status": "queued", "created_at": time.time(),
                      "spec": req.model_dump()}
    threading.Thread(target=run_edit, args=(edit_id, req, source), daemon=True).start()
    return {"edit_id": edit_id, "status": "queued"}


@router.post("/edit")
def edit(req: EditReq):
    if req.job_id:
        src_job = JOBS.get(req.job_id)
        if not src_job or src_job.get("status") != "done":
            raise HTTPException(status_code=404, detail="source job not finished")
        return _start(req, Path(src_job["file"]))
    if req.url:
        job_id = uuid.uuid4().hex[:12]
        JOBS[job_id] = {"job_id": job_id, "url": req.url, "quality": str(req.height),
                        "status": "queued", "created_at": time.time()}
        threading.Thread(target=_dl_then_edit, args=(job_id, req), daemon=True).start()
        return {"job_id": job_id, "status": "queued", "note": "download then edit; poll /job/{job_id} then /edit list"}
    raise HTTPException(status_code=400, detail="send job_id or url, or POST /edit/upload")


def _dl_then_edit(job_id: str, req: EditReq) -> None:
    from app import run_job  # late import avoids a cycle
    run_job(job_id, req.url, str(req.height))
    job = JOBS.get(job_id, {})
    if job.get("status") == "done":
        out = _start(req, Path(job["file"]))
        job["edit_id"] = out["edit_id"]


@router.post("/edit/upload")
async def edit_upload(file: UploadFile = File(...), spec: str = Form("{}")):
    spec_dict = json.loads(spec or "{}")
    req = EditReq(**spec_dict)
    dest = BASE / f"upload-{uuid.uuid4().hex[:8]}-{file.filename}"
    with dest.open("wb") as fh:
        shutil.copyfileobj(file.file, fh)
    return _start(req, dest)


@router.get("/edit/{edit_id}")
def edit_status(edit_id: str):
    job = EDITS.get(edit_id)
    if not job:
        raise HTTPException(status_code=404, detail="unknown edit")
    return {k: v for k, v in job.items() if k != "file"}


@router.get("/edit/{edit_id}/file")
def edit_file(edit_id: str):
    job = EDITS.get(edit_id)
    if not job or job.get("status") != "done":
        raise HTTPException(status_code=404, detail="not ready")
    path = Path(job["file"])
    if not path.exists():
        raise HTTPException(status_code=410, detail="expired")
    return FileResponse(path, media_type="application/octet-stream", filename=job["filename"])
