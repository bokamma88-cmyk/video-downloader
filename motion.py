"""
Motion graphics endpoints — ffmpeg only, no paid services.

POST /motion  {"type": "title"|"kinetic"|"lower_third"|"particles"|"logo", ...}
GET  /motion/{id}          status
GET  /motion/{id}/file     the mp4

Common params: width, height, duration, fps, crf, bg ("gradient"|"black"|"particles")

title:       {"text": "...", "sub": "...", "start": 0.2, "end": 3.0}
kinetic:     {"words": ["عقار","بسعر","أحسن"], "sub": "...", "beat_audio": true}
lower_third: {"name": "...", "phone": "010...", "start": 1.0, "end": 5.0}
particles:   {"color": "#7fdcff"}
logo:        {"letter": "ب"} or upload /motion/logo with an image file
"""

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
FONT_DIR = Path("/tmp/fonts")
FONT_DIR.mkdir(parents=True, exist_ok=True)
for font in Path(__file__).parent.glob("*.ttf"):
    target = FONT_DIR / font.name
    if not target.exists():
        try:
            shutil.copyfile(font, target)
        except Exception:
            pass

FFMPEG = shutil.which("ffmpeg") or "ffmpeg"
MOTIONS: dict = {}
router = APIRouter()


class MotionReq(BaseModel):
    type: str = "title"
    text: Optional[str] = None
    sub: Optional[str] = None
    words: Optional[List[str]] = None
    name: Optional[str] = None
    phone: Optional[str] = None
    letter: Optional[str] = "ب"
    color: Optional[str] = "#7fdcff"
    start: float = 0.2
    end: Optional[float] = None
    duration: float = 6.0
    width: int = 1080
    height: int = 1920
    fps: int = 30
    crf: int = 23
    beat_audio: bool = False


def _ass_time(t: float) -> str:
    t = max(0.0, t)
    return f"{int(t//3600)}:{int((t%3600)//60):02d}:{t%60:05.2f}"


def _head(h: int, big: int, small: int) -> str:
    return f"""[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: {h}
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding
Style: Big,CairoBold,{big},&H00FFFFFF,&H0033CCFF,&HAA000000,&H00000000,-1,0,0,0,100,100,0,0,1,6,4,5,70,70,0,1
Style: Small,CairoBold,{small},&H00E6E6E6,&H00FFFFFF,&H99000000,&H00000000,-1,0,0,0,100,100,0,0,1,4,2,5,70,70,0,1
Style: LT,CairoBold,{small},&H00FFFFFF,&H00FFFFFF,&H99000000,&H88000000,-1,0,0,0,100,100,0,0,4,24,0,4,0,0,0,1

[Events]
Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text
"""


def _bg_input(kind: str, w: int, h: int, fps: int, dur: float, color: str) -> list:
    if kind == "particles":
        return ["-f", "lavfi", "-i",
                f"life=s={w//5}x{h//5}:mold=16:r={fps}:ratio=0.07:death_color=#0a2036:"
                f"life_color={color}:stitch=0"]
    if kind == "black":
        return ["-f", "lavfi", "-i", f"color=c=black:s={w}x{h}:r={fps}:d={dur}"]
    return ["-f", "lavfi", "-i",
            f"gradients=s={w}x{h}:c0=0x07131f:c1=0x123b57:c2=0x08182a:n=3:speed=0.05:d={dur}:r={fps}"]


def _bg_filter(kind: str, w: int, h: int) -> str:
    if kind == "particles":
        return f"scale={w}:{h}:flags=bicubic,gblur=sigma=5,eq=brightness=0.06:saturation=1.4,vignette=PI/6"
    if kind == "black":
        return "null"
    return "vignette=PI/6"


def _run(motion_id: str, req: MotionReq, logo: Optional[Path] = None) -> None:
    job = MOTIONS[motion_id]
    outdir = BASE / f"motion-{motion_id}"
    outdir.mkdir(parents=True, exist_ok=True)
    job["status"] = "rendering"
    started = time.time()
    w, h, fps = req.width, req.height, req.fps
    dur = float(req.duration or 6.0)
    big = max(40, int(h * 0.10))
    small = max(24, int(h * 0.038))
    ass_path = outdir / "m.ass"
    try:
        lines = []
        extra_inputs = []
        kind = req.type

        if kind == "title":
            text = req.text or ""
            lines.append(
                f"Dialogue: 0,{_ass_time(req.start)},{_ass_time(req.end or dur)},Big,,0,0,0,,"
                f"{{\\pos(540,{int(h*0.46)})\\fad(400,300)\\blur4\\t(0,900,\\fscx104\\fscy104)}}{text}"
            )
            if req.sub:
                lines.append(
                    f"Dialogue: 0,{_ass_time(req.start + 1.1)},{_ass_time(req.end or dur)},Small,,0,0,0,,"
                    f"{{\\pos(540,{int(h*0.54)})\\fad(600,300)\\blur3}}{req.sub}"
                )
        elif kind == "kinetic":
            words = req.words or ["نص"]
            slot = max(0.8, (dur - 1.0) / max(1, len(words)))
            for i, wd in enumerate(words):
                st = 0.2 + i * slot
                lines.append(
                    f"Dialogue: 0,{_ass_time(st)},{_ass_time(st + slot)},Big,,0,0,0,,"
                    f"{{\\move(540,{int(h*0.58)},540,{int(h*0.47)},0,450)\\fad(150,0)"
                    f"\\t(0,350,\\fscx106\\fscy106)}}{wd}"
                )
            if req.sub:
                lines.append(
                    f"Dialogue: 0,{_ass_time(max(0.5, dur - 1.4))},{_ass_time(dur)},Small,,0,0,0,,"
                    f"{{\\move(540,{int(h*0.68)},540,{int(h*0.62)},0,500)\\fad(200,100)}}{req.sub}"
                )
        elif kind == "lower_third":
            nm = req.name or ""
            ph = req.phone or ""
            st = req.start or 1.0
            en = req.end or (dur - 0.6)
            lines.append(
                f"Dialogue: 1,{_ass_time(st)},{_ass_time(en)},LT,,0,0,0,,"
                f"{{\\move(-900,{int(h*0.82)},80,{int(h*0.82)},0,750)\\fad(100,300)}}{nm}\\N{ph}"
            )
        else:  # particles / logo handled below
            pass

        if lines:
            ass_path.write_text(_head(h, big, small) + "\n".join(lines) + "\n", encoding="utf-8")

        if kind == "logo":
            if logo is None:
                raise RuntimeError("logo needs an uploaded image")
            cmd = [FFMPEG, "-y", "-hide_banner", "-loglevel", "error",
                   "-loop", "1", "-i", str(logo),
                   "-f", "lavfi", "-i", f"color=c=black:s={w}x{h}:r={fps}:d={dur}",
                   "-filter_complex",
                   f"[0:v]zoompan=z='min(1,0.72+0.28*on/26)':d=1:x='iw/2-(iw/zoom/2)':"
                   f"y='ih/2-(ih/zoom/2)':s={int(w*0.7)}x{int(w*0.7)}:fps={fps},format=rgba[lg];"
                   f"[1:v][lg]overlay=x=(W-w)/2:y=(H-h)/2-{int(h*0.06)}:format=auto[ov];"
                   f"[ov]rotate=a='0.06*sin(2*PI*t/5)':ow=iw:oh=ih:c=none,"
                   f"fade=t=in:st=0:d=0.7,fade=t=out:st={max(0, dur-1.0):.2f}:d=1.0,format=yuv420p[v]",
                   "-map", "[v]", "-t", str(dur)]
        else:
            bg = "particles" if kind == "particles" else ("black" if kind == "logo" else "gradient")
            cmd = [FFMPEG, "-y", "-hide_banner", "-loglevel", "error"]
            cmd += _bg_input(bg, w, h, fps, dur, req.color or "#7fdcff")
            vf = _bg_filter(bg, w, h)
            if lines:
                vf += f",ass={ass_path}:fontsdir={FONT_DIR}"
            if req.beat_audio and kind == "kinetic":
                cmd += ["-f", "lavfi", "-i", f"sine=frequency=110:duration={dur}",
                        "-filter_complex",
                        f"[0:v]{vf}[v];"
                        f"[1:a]volume=0.15,tremolo=f=2:d=0.8,afade=t=in:st=0:d=0.5,"
                        f"afade=t=out:st={max(0, dur-1):.1f}:d=1[a]",
                        "-map", "[v]", "-map", "[a]", "-c:a", "aac", "-b:a", "96k"]
            else:
                cmd += ["-vf", vf]

        out = outdir / "motion.mp4"
        cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", str(req.crf),
                "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(out)]
        p = subprocess.run(cmd, capture_output=True, text=True,
                           timeout=int(os.environ.get("JOB_TIMEOUT", "600")))
        if p.returncode != 0 or not out.exists():
            raise RuntimeError((p.stderr or "")[-1200:] or f"ffmpeg exit {p.returncode}")
        job.update({"status": "done", "filename": "motion.mp4", "size": out.stat().st_size,
                    "duration": dur, "file_url": f"/motion/{motion_id}/file",
                    "finished_at": time.time(), "_file": str(out)})
    except Exception as exc:  # noqa: BLE001
        job.update({"status": "error", "error": str(exc)[-1200:], "finished_at": time.time()})
    finally:
        job["elapsed"] = round(time.time() - started, 1)


def _start(req: MotionReq, logo: Optional[Path] = None) -> dict:
    motion_id = uuid.uuid4().hex[:12]
    MOTIONS[motion_id] = {"motion_id": motion_id, "status": "queued", "type": req.type,
                          "created_at": time.time()}
    threading.Thread(target=_run, args=(motion_id, req, logo), daemon=True).start()
    return {"motion_id": motion_id, "status": "queued"}


@router.post("/motion")
def motion(req: MotionReq):
    if req.type not in ("title", "kinetic", "lower_third", "particles", "logo"):
        raise HTTPException(status_code=400, detail="unknown type")
    if req.type == "logo":
        raise HTTPException(status_code=400, detail="use POST /motion/logo with an image")
    return _start(req)


@router.post("/motion/logo")
async def motion_logo(file: UploadFile = File(...), spec: str = Form("{}")):
    import json as _json

    req = MotionReq(**_json.loads(spec or "{}"))
    req.type = "logo"
    dest = BASE / f"logo-{uuid.uuid4().hex[:8]}-{file.filename}"
    with dest.open("wb") as fh:
        shutil.copyfileobj(file.file, fh)
    return _start(req, dest)


@router.get("/motion/{motion_id}")
def motion_status(motion_id: str):
    job = MOTIONS.get(motion_id)
    if not job:
        raise HTTPException(status_code=404, detail="unknown motion")
    return {k: v for k, v in job.items() if not k.startswith("_")}


@router.get("/motion/{motion_id}/file")
def motion_file(motion_id: str):
    job = MOTIONS.get(motion_id)
    if not job or job.get("status") != "done":
        raise HTTPException(status_code=404, detail="not ready")
    path = Path(job["_file"])
    if not path.exists():
        raise HTTPException(status_code=410, detail="expired")
    return FileResponse(path, media_type="application/octet-stream", filename="motion.mp4")
