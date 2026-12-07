#!/usr/bin/env python3
"""Reusable RTX 3070 (h264_nvenc) Shorts encoder for AlchemyRazbor / Визор.

Algorithm:
- Detects scene cuts (gt(scene, 0.12)).
- Measures real motion inside each >= 4.0s segment (mean pixel diff):
  * Animated clips (motion >= 1.2) -> kept 100% untouched.
  * 1st truly static slide (infographic, motion < 1.2) -> kept 100% static (no Ken Burns).
  * Subsequent static slides (motion < 1.2) -> gentle 4-direction Ken Burns (1.00..1.055)
    at native 1440x2560 -> 720x1280 + 0.50s 'smoothleft' page-turn xfade between adjacent slides,
    preserving exact audio synchronization (tpad tail compensation).
- Encodes with h264_nvenc (falls back to libx264 if NVENC unavailable), AAC 96k, +faststart.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import subprocess
import tempfile
import time
from PIL import Image, ImageChops, ImageStat

FADE_SEC = 0.50


def has_nvenc() -> bool:
    out = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True).stdout
    return "h264_nvenc" in out


def probe_video(src: pathlib.Path) -> tuple[float, float]:
    pr = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=r_frame_rate", "-show_entries", "format=duration",
         "-of", "json", str(src)],
        capture_output=True, text=True, check=True,
    ).stdout)
    dur = float(pr["format"]["duration"])
    num, den = map(int, pr["streams"][0]["r_frame_rate"].split("/"))
    return dur, num / den


def detect_cuts(src: pathlib.Path, dur: float) -> list[float]:
    r = subprocess.run(
        ["ffmpeg", "-hide_banner", "-i", str(src), "-vf", "scale=360:-2,select='gt(scene,0.12)',showinfo", "-f", "null", "-"],
        capture_output=True, text=True,
    )
    cuts = [0.0]
    for m in re.finditer(r"pts_time:([0-9.]+)", r.stderr):
        t = float(m.group(1))
        if t - cuts[-1] > 1.5 and dur - t > 1.0:
            cuts.append(round(t, 3))
    cuts.append(round(dur, 3))
    return cuts


def segment_motion(src: pathlib.Path, t0: float, t1: float, tmp_dir: pathlib.Path) -> float:
    ta = t0 + min(1.2, (t1 - t0) * 0.25)
    tb = t1 - min(1.2, (t1 - t0) * 0.25)
    fa = tmp_dir / "a.png"
    fb = tmp_dir / "b.png"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{ta:.3f}", "-i", str(src), "-vf", "scale=180:-2", "-frames:v", "1", "-update", "1", str(fa)], check=True)
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{tb:.3f}", "-i", str(src), "-vf", "scale=180:-2", "-frames:v", "1", "-update", "1", str(fb)], check=True)
    diff = ImageChops.difference(Image.open(fa).convert("RGB"), Image.open(fb).convert("RGB"))
    return sum(ImageStat.Stat(diff).mean) / 3.0


def encode_short(src: pathlib.Path, dst: pathlib.Path, use_nvenc: bool) -> tuple[float, float, int]:
    t_start = time.time()
    dur, fps = probe_video(src)
    cuts = detect_cuts(src, dur)

    segs = []
    static_seen = 0
    kb_count = 0
    with tempfile.TemporaryDirectory() as td:
        tmp_dir = pathlib.Path(td)
        for i in range(len(cuts) - 1):
            t0, t1 = cuts[i], cuts[i + 1]
            sd = t1 - t0
            if sd >= 4.0:
                motion = segment_motion(src, t0, t1, tmp_dir)
                if motion < 1.2:
                    static_seen += 1
                    if static_seen == 1:
                        segs.append({"t0": t0, "t1": t1, "kind": "infographic", "mode": -1})
                    else:
                        segs.append({"t0": t0, "t1": t1, "kind": "kb", "mode": kb_count % 4})
                        kb_count += 1
                else:
                    segs.append({"t0": t0, "t1": t1, "kind": "animated", "mode": -1})
            else:
                segs.append({"t0": t0, "t1": t1, "kind": "short", "mode": -1})

    filters = []
    for i, s in enumerate(segs):
        t0, t1 = s["t0"], s["t1"]
        sd = t1 - t0
        has_fade_out = (s["kind"] == "kb" and i + 1 < len(segs) and segs[i + 1]["kind"] == "kb")
        render_dur = sd + (FADE_SEC if has_fade_out else 0.0)
        lbl = f"v{i}"

        if s["kind"] != "kb":
            filters.append(
                f"[0:v]trim=start={t0:.3f}:end={t1:.3f},setpts=PTS-STARTPTS,"
                f"scale=720:1280:flags=lanczos,fps={fps:.3f},format=yuv420p[{lbl}]"
            )
        else:
            pad_part = f",tpad=stop_mode=clone:stop_duration={FADE_SEC:.3f}" if has_fade_out else ""
            p = f"min(1,max(0,in_time/{render_dur:.3f}))"
            m = s["mode"]
            if m == 0:
                z, x, y = f"1+0.055*{p}", "(iw-iw/zoom)/2", "(ih-ih/zoom)/2"
            elif m == 1:
                z, x, y = f"1.055-0.055*{p}", "(iw-iw/zoom)/2", "(ih-ih/zoom)/2"
            elif m == 2:
                z, x, y = f"1.04+0.015*{p}", f"(iw-iw/zoom)*{p}", "(ih-ih/zoom)/2"
            else:
                z, x, y = f"1.04+0.015*{p}", "(iw-iw/zoom)/2", f"(ih-ih/zoom)*{p}"
            filters.append(
                f"[0:v]trim=start={t0:.3f}:end={t1:.3f},setpts=PTS-STARTPTS{pad_part},"
                f"zoompan=z='{z}':x='{x}':y='{y}':d=1:s=720x1280:fps={fps:.3f},format=yuv420p[{lbl}]"
            )

    pieces = []
    i = 0
    run_idx = 0
    while i < len(segs):
        if segs[i]["kind"] != "kb":
            pieces.append(f"[v{i}]")
            i += 1
        else:
            j = i
            while j + 1 < len(segs) and segs[j + 1]["kind"] == "kb":
                j += 1
            if j == i:
                pieces.append(f"[v{i}]")
            else:
                cur = f"v{i}"
                acc_offset = segs[i]["t1"] - segs[i]["t0"]
                for k in range(i + 1, j + 1):
                    nxt = f"v{k}"
                    out_lbl = f"xf{run_idx}_{k}"
                    filters.append(f"[{cur}][{nxt}]xfade=transition=smoothleft:duration={FADE_SEC:.3f}:offset={acc_offset:.3f}[{out_lbl}]")
                    cur = out_lbl
                    acc_offset += (segs[k]["t1"] - segs[k]["t0"])
                pieces.append(f"[{cur}]")
                run_idx += 1
            i = j + 1

    if len(pieces) == 1:
        final_v = pieces[0]
    else:
        filters.append(f"{''.join(pieces)}concat=n={len(pieces)}:v=1:a=0[vout]")
        final_v = "[vout]"

    vcodec_args = (
        ["-c:v", "h264_nvenc", "-preset", "p6", "-rc", "vbr", "-cq", "30", "-maxrate", "850k", "-bufsize", "1700k"]
        if use_nvenc
        else ["-c:v", "libx264", "-preset", "medium", "-crf", "27", "-maxrate", "850k", "-bufsize", "1700k"]
    )
    cmd = [
        "ffmpeg", "-y", "-nostdin", "-v", "error",
        "-i", str(src),
        "-filter_complex", ";".join(filters),
        "-map", final_v, "-map", "0:a:0",
        *vcodec_args,
        "-profile:v", "high", "-level", "4.0",
        "-c:a", "aac", "-b:a", "96k", "-ac", "2",
        "-movflags", "+faststart",
        "-shortest",
        str(dst),
    ]
    subprocess.run(cmd, check=True)
    return time.time() - t_start, dst.stat().st_size / 1048576, kb_count


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src-dir", required=True)
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--skip-existing", action="store_true")
    args = ap.parse_args()

    src_dir = pathlib.Path(args.src_dir)
    out_dir = pathlib.Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    use_nvenc = has_nvenc()
    print(f"Encoder: {'h264_nvenc (GPU)' if use_nvenc else 'libx264 (CPU)'}", flush=True)

    tot_mb = 0.0
    t_all = time.time()
    count = 0
    for f in sorted(src_dir.glob("*.mp4")):
        m = re.search(r"(\d+)", f.stem)
        if not m:
            continue
        num = int(m.group(1))
        dst = out_dir / f"circle_{num:02d}.mp4"
        if args.skip_existing and dst.exists():
            print(f"  skip existing {dst.name}", flush=True)
            continue
        dt, mb, kb_n = encode_short(f, dst, use_nvenc)
        tot_mb += mb
        count += 1
        print(f"  {dst.name}: {f.stat().st_size/1048576:6.1f} MB -> {mb:5.2f} MB ({dt:4.1f}s, {kb_n} KB slides)", flush=True)

    print(f"\nDone! Encoded {count} Shorts in {time.time()-t_all:.1f}s | Total: {tot_mb:.2f} MB", flush=True)


if __name__ == "__main__":
    main()
