#!/usr/bin/env python3
"""Timeline renderer: cuts clips, joins with transitions, burns Arabic captions,
adds title/place labels, colour grade, audio cleanup + generated (royalty-free)
background pad, and exports a small 1080p MP4.

Usage: python3 render_timeline.py spec.json
"""
import json
import subprocess
import pathlib
import sys
from pathlib import Path

import os
W = int(os.environ.get("OUT_W", "1080"))
H = int(os.environ.get("OUT_H", "1920"))
FPS = 30


def ass_time(t: float) -> str:
    t = max(0.0, t)
    h = int(t // 3600)
    m = int((t % 3600) // 60)
    s = t % 60
    return f"{h}:{m:02d}:{s:05.2f}"


HEAD = """[Script Info]
ScriptType: v4.00+
PlayResX: {w}
PlayResY: {h}
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding
Style: Cap,Cairo,{capfs},&H00FFFFFF,&H00FFFFFF,&H99000000,&H00000000,-1,0,0,0,100,100,0,0,1,{outline},2,2,90,90,{capmv},1
Style: Title,Cairo,{titlefs},&H00FFFFFF,&H00FFFFFF,&HAA000000,&H88000000,-1,0,0,0,100,100,0,0,4,{titleout},0,5,90,90,0,1
Style: Place,Cairo,{placefs},&H00FFFFFF,&H00FFFFFF,&H88000000,&H66000000,-1,0,0,0,100,100,0,0,4,14,0,7,60,60,120,1

[Events]
Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text
"""


def build_ass(spec, total):
    lines = []
    title = spec.get("title")
    if title:
        lines.append(
            f"Dialogue: 0,{ass_time(title['start'])},{ass_time(title['end'])},Title,,0,0,0,,"
            f"{{\\fad(350,300)}}{title['text']}"
        )
    place = spec.get("place")
    if place:
        lines.append(
            f"Dialogue: 1,{ass_time(place['start'])},{ass_time(place['end'])},Place,,0,0,0,,"
            f"{{\\fad(250,250)}}{place['text']}"
        )
    for c in spec.get("captions", []):
        lines.append(
            f"Dialogue: 2,{ass_time(c['start'])},{ass_time(c['end'])},Cap,,0,0,0,,"
            f"{{\\fad(220,180)\\blur2}}{c['text']}"
        )
    capfs = max(28, int(H * 0.048))
    titlefs = max(36, int(H * 0.068))
    placefs = max(20, int(H * 0.028))
    outline = max(2, int(H * 0.0035))
    titleout = max(3, int(H * 0.006))
    capmv = int(H * 0.10)
    return HEAD.format(w=W, h=H, capfs=capfs, titlefs=titlefs, placefs=placefs,
                       outline=outline, titleout=titleout, capmv=capmv) + "\n".join(lines) + "\n"


def build(spec):
    clips = spec["clips"]
    trans = spec.get("transitions", [])
    n = len(clips)
    parts = []
    vdur = []
    null_idx = n
    need_silence = any(not c.get("has_audio", True) for c in clips)

    for i, c in enumerate(clips):
        dur = float(c["end"]) - float(c["start"])
        spd = float(c.get("speed", 1.0))
        if spd != 1.0:
            dur = dur / spd
        if c.get("freeze"):
            dur += float(c["freeze"])
        vdur.append(dur)
        vf = [
            f"trim=start={c['start']}:end={c['end']}",
            "setpts=PTS-STARTPTS",
            f"scale={W}:{H}:force_original_aspect_ratio=increase",
            f"crop={W}:{H}",
            f"fps={FPS}",
        ]
        if spd != 1.0:
            vf.append(f"setpts=PTS/{spd}")
        vf.append("eq=contrast=1.07:saturation=1.14:brightness=0.012")
        if c.get("freeze"):
            vf.append(f"tpad=stop_mode=clone:stop_duration={c['freeze']}")
        parts.append(f"[{i}:v]" + ",".join(vf) + f"[v{i}]")

        if c.get("has_audio", True):
            af = [
                f"atrim=start={c['start']}:end={c['end']}",
                "asetpts=PTS-STARTPTS",
                "aresample=48000",
                "aformat=channel_layouts=stereo",
            ]
            if spd != 1.0:
                af.append(f"atempo={min(max(spd,0.5),2.0):.3f}")
            if c.get("freeze"):
                af.append(f"apad=pad_dur={c['freeze']}")
            parts.append(f"[{i}:a]" + ",".join(af) + f"[a{i}]")
        else:
            # silent clip: take the same length of silence from the anullsrc input
            parts.append(
                f"[{null_idx}:a]atrim=start=0:end={dur:.3f},asetpts=PTS-STARTPTS,"
                f"aresample=48000,aformat=channel_layouts=stereo[a{i}]"
            )

    # join video
    cur_v = "v0"
    cur_a = "a0"
    offset = 0.0
    for i in range(1, n):
        t = trans[i - 1] if i - 1 < len(trans) else {"type": "fade", "duration": 0.5}
        d = float(t.get("duration", 0.5))
        offset += vdur[i - 1] - d
        parts.append(
            f"[{cur_v}][v{i}]xfade=transition={t.get('type','fade')}:duration={d}:offset={offset:.3f}[xv{i}]"
        )
        parts.append(f"[{cur_a}][a{i}]acrossfade=d={d}:c1=tri:c2=tri[xa{i}]")
        cur_v, cur_a = f"xv{i}", f"xa{i}"

    total = offset + vdur[-1]

    # glass band + captions
    parts.append(f"[{cur_v}]split=2[base][blursrc]")
    parts.append(
        f"[blursrc]crop={W}:{int(H*0.23)}:0:{H-int(H*0.23)-40},boxblur=22:2,eq=brightness=-0.04:saturation=1.15[band]"
    )
    parts.append(f"[base][band]overlay=0:{H-int(H*0.23)-40}[withband]")
    parts.append(f"[withband]ass={spec['ass_path']}:fontsdir=/tmp/fonts[vfinal]")

    # audio: denoise + loudness, then music pad
    audio_opts = spec.get("audio", {})
    chain = []
    if audio_opts.get("denoise"):
        chain.append("afftdn=nf=-25")
    if audio_opts.get("normalize", True):
        chain.append("loudnorm=I=-16:TP=-1.5:LRA=11")
    chain.append("aresample=48000")
    parts.append(f"[{cur_a}]" + ",".join(chain) + "[voice]")
    music = spec.get("music", {})
    if music.get("enabled"):
        lvl = float(music.get("level", 0.06))
        dur = round(total + 1, 2)
        parts.append(
            "aevalsrc='{lvl}*sin(2*PI*196*t)+{lvl2}*sin(2*PI*246.94*t)+{lvl3}*sin(2*PI*293.66*t)'"
            f":s=48000:d={dur},"
            f"afade=t=in:st=0:d=2,afade=t=out:st={max(0, dur-2.5):.2f}:d=2.5[mus]".format(
                lvl=lvl, lvl2=lvl * 0.8, lvl3=lvl * 0.6
            )
        )
        parts.append("[voice][mus]amix=inputs=2:duration=first:dropout_transition=2[aout]")
    else:
        parts.append("[voice]anull[aout]")

    graph = ";".join(parts)
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "warning", "-threads", "2", "-filter_threads", "1"]
    for c in clips:
        cmd += ["-i", c["file"]]
    if need_silence:
        cmd += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
    cmd += [
        "-filter_complex", graph,
        "-map", "[vfinal]", "-map", "[aout]",
        "-c:v", "libx264", "-preset", spec.get("preset", "ultrafast"), "-crf", str(spec.get("crf", 26)),
        "-pix_fmt", "yuv420p", "-movflags", "+faststart",
        "-c:a", "aac", "-b:a", "128k", "-shortest",
        spec["out"],
    ]
    return cmd, total


def main():
    spec = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    ass_path = "/tmp/timeline_subs.ass"
    spec["ass_path"] = ass_path
    cmd, total = build(spec)
    Path(ass_path).write_text(build_ass(spec, total), encoding="utf-8")
    print("total:", round(total, 2), "s")
    Path("/tmp/last_cmd.sh").write_text(" ".join(cmd))
    p = subprocess.run(cmd, capture_output=True, text=True)
    pathlib.Path("/tmp/ff.log").write_text((p.stderr or "")[-8000:])
    print("returncode:", p.returncode)
    if p.returncode != 0:
        print((p.stderr or "")[-3000:])
        sys.exit(1)
    print("ok", spec["out"])


if __name__ == "__main__":
    main()
