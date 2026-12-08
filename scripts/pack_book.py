#!/usr/bin/env python3
"""Reusable builder to package a new book into a GitHub Pages media repo
and register it inside AlchemyRazbor Hub (books.json).

Usage example:
  python scripts/pack_book.py ^
    --src "c:\\Users\\1\\Downloads\\GitHub\\Новая книга" ^
    --out "c:\\Users\\1\\Downloads\\GitHub\\new-book-repo" ^
    --slug "war-of-the-worlds" ^
    --title "Война миров" ^
    --author "Герберт Уэллс" ^
    --org "alchemy-razbor" ^
    --register-hub
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from PIL import Image

INTRO_SEC = 3.0
GITHUB_FILE_LIMIT_MB = 100.0
GITHUB_REPO_LIMIT_MB = 1024.0


def ffprobe_duration(path: Path) -> float:
    res = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(path)],
        capture_output=True, text=True, check=True,
    )
    return round(float(res.stdout.strip()), 2)


def convert_png_to_webp(args: tuple[Path, Path, int]) -> tuple[int, int]:
    src, dst, quality = args
    with Image.open(src) as im:
        if im.mode not in ("RGB", "RGBA"):
            im = im.convert("RGB")
        im.save(dst, format="WEBP", quality=quality, method=4)
    return src.stat().st_size, dst.stat().st_size


def compress_mp3(args: tuple[Path, Path, str]) -> tuple[int, int]:
    src, dst, bitrate = args
    subprocess.run(
        ["ffmpeg", "-y", "-nostdin", "-v", "error", "-i", str(src), "-ac", "1", "-b:a", bitrate, str(dst)],
        check=True,
    )
    return src.stat().st_size, dst.stat().st_size


def main() -> None:
    ap = argparse.ArgumentParser(description="Package a book for AlchemyRazbor GitHub Pages hub.")
    ap.add_argument("--src", required=True, help="Source book folder (audio/, images/, optional data/, Shorts/, video/full.mp4)")
    ap.add_argument("--out", required=True, help="Output repository directory for this book")
    ap.add_argument("--slug", required=True, help="URL/repo slug, e.g. war-of-the-worlds")
    ap.add_argument("--title", required=True, help="Book title")
    ap.add_argument("--author", default="", help="Book author")
    ap.add_argument("--description", default="", help="Short book description for Library card")
    ap.add_argument("--org", default="alchemy-razbor", help="GitHub org/user hosting the book repo")
    ap.add_argument("--quality", type=int, default=85, help="WebP quality (default: 85)")
    ap.add_argument("--audio-bitrate", default="80k", help="Mono MP3 bitrate for chapters (default: 80k; pass 'copy' to skip)")
    ap.add_argument("--cover-slide", default="ch00_001.webp", help="Slide filename or source image to make og-cover.jpg from")
    ap.add_argument("--register-hub", action="store_true", help="Add/update entry in ../books.json")
    args = ap.parse_args()

    src_root = Path(args.src)
    out_root = Path(args.out)
    chapters_dir = out_root / "media" / "chapters"
    slides_dir = out_root / "media" / "slides"
    shorts_dir = out_root / "media" / "shorts"
    chapters_dir.mkdir(parents=True, exist_ok=True)
    slides_dir.mkdir(parents=True, exist_ok=True)
    shorts_dir.mkdir(parents=True, exist_ok=True)
    (out_root / ".nojekyll").write_text("", encoding="utf-8")
    (out_root / ".gitignore").write_text(".DS_Store\nThumbs.db\n.env\n*.log\n", encoding="utf-8")

    # 1. Discover audio chapters
    audio_src_dir = src_root / "audio"
    audio_files = sorted(audio_src_dir.glob("*.mp3"))
    if not audio_files:
        raise SystemExit(f"No .mp3 files found in {audio_src_dir}")

    # Load optional rich metadata
    sections_path = src_root / "data" / "sections.json"
    cues_path = src_root / "data" / "video_cues.json"
    qtd_path = src_root / "data" / "question_times_debug.json"
    sections = json.loads(sections_path.read_text(encoding="utf-8")) if sections_path.exists() else None
    video_cues = json.loads(cues_path.read_text(encoding="utf-8")) if cues_path.exists() else None
    qtd = json.loads(qtd_path.read_text(encoding="utf-8")) if qtd_path.exists() else None

    # 2. Compress/copy MP3s + collect slide conversion jobs
    conv_jobs: list[tuple[Path, Path, int]] = []
    mp3_jobs: list[tuple[Path, Path, str]] = []
    chapter_meta: list[dict] = []

    for idx, mp3_src in enumerate(audio_files):
        dst_mp3 = chapters_dir / f"ch{idx:02d}.mp3"
        if args.audio_bitrate.lower() == "copy":
            shutil.copy2(mp3_src, dst_mp3)
        else:
            mp3_jobs.append((mp3_src, dst_mp3, args.audio_bitrate))

        cue_entry = None
        if video_cues:
            cue_entry = video_cues.get(mp3_src.stem) or video_cues.get(str(idx))

        dur = float(cue_entry.get("audio_duration_exact") or cue_entry["audio_duration"]) if cue_entry else ffprobe_duration(mp3_src)
        title = f"Раздел {idx}. {sections[idx]['title']}" if (sections and idx < len(sections)) else f"Глава {idx + 1}"
        short_title = sections[idx]["title"] if (sections and idx < len(sections)) else f"Глава {idx + 1}"

        # Slides for chapter
        img_subdir = src_root / "images" / mp3_src.stem
        slide_pngs = sorted(img_subdir.glob("*.png")) if img_subdir.exists() else []
        slides: list[dict] = []

        if cue_entry and cue_entry.get("cues") and slide_pngs:
            raw_cues = cue_entry["cues"]
            first_raw_start = float(raw_cues[0].get("audio_start", raw_cues[0].get("start", 0.0)))
            last_raw_end = float(raw_cues[-1].get("end", dur))
            shift_sec = 3.0 if (first_raw_start >= 2.5 and abs((last_raw_end - 3.0) - dur) < 0.5) else 0.0

            for c in raw_cues:
                img_num = int(c.get("image") or c.get("frame") or c.get("index"))
                src_img = img_subdir / f"{img_num:02d}.png"
                if not src_img.exists():
                    matches = sorted(img_subdir.glob(f"{img_num:02d}_*.png"))
                    if matches:
                        src_img = matches[0]
                if src_img.exists():
                    dst_webp = slides_dir / f"ch{idx:02d}_{img_num:03d}.webp"
                    conv_jobs.append((src_img, dst_webp, args.quality))
                    t_val = float(c.get("audio_start", c.get("start", 0.0))) - shift_sec
                    slides.append({
                        "time": round(max(0.0, t_val), 2),
                        "src": f"media/slides/{dst_webp.name}",
                        "title": c.get("title") or c.get("title_ru") or f"Слайд {img_num}",
                    })
        else:
            step = dur / max(1, len(slide_pngs))
            for j, src_img in enumerate(slide_pngs, 1):
                dst_webp = slides_dir / f"ch{idx:02d}_{j:03d}.webp"
                conv_jobs.append((src_img, dst_webp, args.quality))
                slides.append({
                    "time": round((j - 1) * step, 2),
                    "src": f"media/slides/{dst_webp.name}",
                    "title": f"Слайд {j}",
                })

        slides.sort(key=lambda x: x["time"])
        if slides and slides[0]["time"] > 0:
            slides[0]["time"] = 0.0

        chapter_meta.append({
            "id": f"ch{idx:02d}",
            "number": idx,
            "title": title,
            "shortTitle": short_title,
            "duration": round(dur, 2),
            "audio": f"media/chapters/{dst_mp3.name}",
            "slides": slides,
            "questions": [],
        })

    # Compress MP3s in parallel
    if mp3_jobs:
        orig_a, comp_a = 0, 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, os.cpu_count() or 4)) as ex:
            for o_sz, c_sz in ex.map(compress_mp3, mp3_jobs):
                orig_a += o_sz
                comp_a += c_sz
        print(f"Compressed {len(mp3_jobs)} MP3s ({args.audio_bitrate} mono): "
              f"{orig_a/1048576:.1f} MB -> {comp_a/1048576:.1f} MB")

    # Convert PNG -> WebP in parallel
    orig_img_b, webp_img_b = 0, 0
    if conv_jobs:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(16, (os.cpu_count() or 4) * 2)) as ex:
            for o_sz, w_sz in ex.map(convert_png_to_webp, conv_jobs):
                orig_img_b += o_sz
                webp_img_b += w_sz
        print(f"Converted {len(conv_jobs)} slides to WebP (q={args.quality}): "
              f"{orig_img_b/1048576:.1f} MB -> {webp_img_b/1048576:.1f} MB")

    # 3. Copy optional Shorts MP4s & link questions
    code_to_rel: dict[str, str] = {}
    shorts_src_dir = src_root / "Shorts"
    if shorts_src_dir.exists():
        for p in sorted(shorts_src_dir.glob("*.mp4")):
            m = re.match(r"^(\d+)\.(\d+)\b", p.name)
            if m:
                code = f"{m.group(1)}.{m.group(2)}"
                clean_name = f"short_{m.group(1)}_{int(m.group(2)):02d}.mp4"
                shutil.copy2(p, shorts_dir / clean_name)
                code_to_rel[code] = f"media/shorts/{clean_name}"

    if qtd and (src_root / "video" / "full.mp4").exists():
        res = subprocess.run(
            ["ffprobe", "-v", "error", "-show_chapters", "-of", "json", str(src_root / "video" / "full.mp4")],
            capture_output=True, text=True, encoding="utf-8", check=True,
        )
        ch_full_start = {}
        for ch in json.loads(res.stdout)["chapters"]:
            m = re.match(r"Раздел\s+(\d+)\.", ch["tags"]["title"])
            if m:
                ch_full_start[int(m.group(1))] = float(ch["start_time"])
        titles_map = qtd.get("titles", {})
        for row in qtd.get("rows", []):
            sec = int(row["section"])
            if sec >= len(chapter_meta) or sec not in ch_full_start:
                continue
            dur = chapter_meta[sec]["duration"]
            rel_t = round(max(0.0, min(dur - 1.0, float(row["target_sec"]) - ch_full_start[sec] - INTRO_SEC)), 2)
            yt_id = row.get("yt_id") or ""
            code = str(row.get("shorts", "")).strip()
            chapter_meta[sec]["questions"].append({
                "id": f"q_{row['idx']:02d}",
                "shortsCode": code,
                "time": rel_t,
                "question": titles_map.get(yt_id, "").strip() or row.get("anchor", "").strip(),
                "anchor": row.get("anchor", "").strip(),
                "shortSrc": code_to_rel.get(code),
                "youtubeId": yt_id or None,
                "youtubeUrl": f"https://youtu.be/{yt_id}" if yt_id else None,
                "durationSec": 12,
            })
        for ch in chapter_meta:
            ch["questions"].sort(key=lambda x: x["time"])

    # 4. Write config.json
    total_dur = round(sum(c["duration"] for c in chapter_meta), 2)
    config = {
        "bookId": args.slug,
        "bookTitle": args.title,
        "bookAuthor": args.author,
        "totalDurationSec": total_dur,
        "defaultQuestionDurationSec": 12,
        "chapters": chapter_meta,
    }
    (out_root / "config.json").write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")

    # 5. Generate aspect-correct 1200x630 cover (center cover-crop, zero stretching) if missing
    cover_dst = out_root / "og-cover.jpg"
    if not cover_dst.exists():
        sample_slide = slides_dir / args.cover_slide
        if sample_slide.exists():
            with Image.open(sample_slide) as im:
                im = im.convert("RGB")
                target_w, target_h = 1200, 630
                target_ratio = target_w / target_h
                src_ratio = im.width / im.height
                if src_ratio > target_ratio:
                    new_w = int(im.height * target_ratio)
                    left = (im.width - new_w) // 2
                    im = im.crop((left, 0, left + new_w, im.height))
                else:
                    new_h = int(im.width / target_ratio)
                    top = max(0, int((im.height - new_h) * 0.25))
                    im = im.crop((0, top, im.width, top + new_h))
                im = im.resize((target_w, target_h), Image.Resampling.LANCZOS)
                im.save(cover_dst, format="JPEG", quality=88, optimize=True, progressive=True)

    # 5b. Generate lightweight redirect index.html pointing to unified hub player (preserving book OG tags)
    hub_book_url = f"https://{args.org}.github.io/?book={args.slug}"
    book_url = f"https://{args.org}.github.io/{args.slug}/"
    desc_text = args.description or f"Интерактивный пересказ: {len(chapter_meta)} глав, {len(conv_jobs)} иллюстраций и {sum(len(c['questions']) for c in chapter_meta)} разборов Shorts."
    redirect_html = f"""<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{args.title} — Алхимический разбор</title>
  <meta name="description" content="{desc_text}" />
  <meta name="theme-color" content="#0b0f19" />
  <link rel="canonical" href="{hub_book_url}" />
  <meta property="og:type" content="website" />
  <meta property="og:locale" content="ru_RU" />
  <meta property="og:site_name" content="Алхимический разбор" />
  <meta property="og:title" content="{args.title}{(' — ' + args.author) if args.author else ''}" />
  <meta property="og:description" content="{desc_text}" />
  <meta property="og:url" content="{book_url}" />
  <meta property="og:image" content="{book_url}og-cover.jpg" />
  <meta property="og:image:width" content="1200" />
  <meta property="og:image:height" content="630" />
  <meta name="twitter:card" content="summary_large_image" />
  <meta http-equiv="refresh" content="0; url={hub_book_url}" />
  <script>window.location.replace({json.dumps(hub_book_url)});</script>
</head>
<body style="margin:0;min-height:100dvh;display:flex;align-items:center;justify-content:center;background:#0b0f19;color:#eef2f8;font-family:sans-serif;text-align:center;padding:20px;">
  <div>
    <div>Открываем «{args.title}» в плеере Алхимического разбора…</div>
    <a href="{hub_book_url}" style="display:inline-block;margin-top:14px;padding:11px 20px;border-radius:10px;background:#e8b86d;color:#14110b;font-weight:700;text-decoration:none;">Перейти к книге</a>
  </div>
</body>
</html>
"""
    (out_root / "index.html").write_text(redirect_html, encoding="utf-8")

    # 6. Audit limits before Git push
    all_files = [p for p in out_root.rglob("*") if p.is_file() and ".git" not in p.parts]
    total_mb = sum(p.stat().st_size for p in all_files) / 1048576
    over_100 = [(p.name, p.stat().st_size / 1048576) for p in all_files if p.stat().st_size > GITHUB_FILE_LIMIT_MB * 1048576]
    total_q = sum(len(c["questions"]) for c in chapter_meta)

    print(f"\n=== AUDIT SUMMARY for {args.slug} ===")
    print(f"Chapters: {len(chapter_meta)} | Slides: {len(conv_jobs)} | Questions: {total_q}")
    print(f"Total size: {total_mb:.2f} MB ({total_mb/1024:.3f} GB)")
    if over_100:
        print(f"WARNING: Files > 100 MB (blocked by GitHub): {over_100}")
    if total_mb > GITHUB_REPO_LIMIT_MB:
        print("WARNING: Repo exceeds GitHub Pages 1 GB recommended limit! Lower --quality or split media hosting.")

    # 7. Optional registration into hub books.json
    if args.register_hub:
        hub_books_path = Path(__file__).resolve().parent.parent / "books.json"
        catalog = json.loads(hub_books_path.read_text(encoding="utf-8"))
        base_url = f"https://{args.org}.github.io/{args.slug}/"
        total_min = round(total_dur / 60)
        h, m = divmod(total_min, 60)
        dur_txt = f"{h} ч {m} мин" if h else f"{m} мин"
        entry = {
            "id": args.slug,
            "title": args.title,
            "author": args.author,
            "description": args.description or f"Интерактивный пересказ: {len(chapter_meta)} глав, {len(conv_jobs)} иллюстраций и {total_q} разборов Shorts.",
            "cover": base_url + "og-cover.jpg",
            "baseUrl": base_url,
            "chaptersCount": len(chapter_meta),
            "shortsCount": total_q,
            "durationText": dur_txt,
            "ready": True,
        }
        books = [b for b in catalog.get("books", []) if b.get("id") != args.slug]
        books.append(entry)
        catalog["books"] = books
        hub_books_path.write_text(json.dumps(catalog, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"Registered '{args.slug}' in {hub_books_path}")


if __name__ == "__main__":
    main()
