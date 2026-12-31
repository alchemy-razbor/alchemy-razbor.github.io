#!/usr/bin/env python3
"""Incremental clean backup of Alchemy Razbor Hub, all books from books.json,
and Android app source code to D:\\Archive\\Github.

Copies ONLY git-tracked files (excludes .git, .env, untracked scratch files,
build caches, and keystores), so the archive is clean and ready to deploy on
any static hosting (Cloudflare Pages, Netlify, Nginx, S3, etc.).

Usage:
    python scripts/backup_books.py
    python scripts/backup_books.py --dest D:\\Archive\\Github
"""
import argparse
import datetime
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

DEFAULT_WORKSPACE = Path(r"c:\Users\1\Downloads\GitHub")
DEFAULT_DEST = Path(r"D:\Archive\Github")
DEFAULT_MIRRORS = [Path(r"S:\Archive\Github")]

# Explicit folder aliases where local dir name differs from repo slug
LOCAL_ALIASES = {
    "first-men-in-the-moon": "book-player",
}


def git_tracked_files(repo_dir: Path) -> list[str]:
    out = subprocess.check_output(
        ["git", "-C", str(repo_dir), "ls-files", "-z"],
        stderr=subprocess.PIPE,
    )
    return [p for p in out.decode("utf-8", errors="surrogateescape").split("\x00") if p]


def git_head_sha(repo_dir: Path) -> str:
    try:
        return subprocess.check_output(
            ["git", "-C", str(repo_dir), "rev-parse", "--short", "HEAD"],
            stderr=subprocess.DEVNULL,
        ).decode("utf-8").strip()
    except Exception:
        return "unknown"


def sync_repo(src_dir: Path, dst_dir: Path) -> dict:
    dst_dir.mkdir(parents=True, exist_ok=True)
    tracked = git_tracked_files(src_dir)
    tracked_set = set()

    copied = 0
    skipped = 0
    total_bytes = 0

    for rel in tracked:
        # Safety net: never copy .env or keystore files even if ever tracked
        name_low = os.path.basename(rel).lower()
        if name_low == ".env" or name_low.endswith((".jks", ".keystore")) or name_low == "keystore.properties":
            continue

        src_file = src_dir / rel
        if not src_file.is_file():
            continue

        norm_rel = str(Path(rel))
        tracked_set.add(norm_rel)

        dst_file = dst_dir / rel
        st = src_file.stat()
        total_bytes += st.st_size

        need_copy = True
        if dst_file.is_file():
            dst_st = dst_file.stat()
            if dst_st.st_size == st.st_size and abs(dst_st.st_mtime - st.st_mtime) < 2.0:
                need_copy = False

        if need_copy:
            dst_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_file, dst_file)
            copied += 1
        else:
            skipped += 1

    # Remove stale files in dst_dir that are no longer tracked
    removed = 0
    for dp, _, fns in os.walk(dst_dir):
        for fn in fns:
            full = Path(dp) / fn
            rel = str(full.relative_to(dst_dir))
            if rel not in tracked_set:
                full.unlink()
                removed += 1

    # Remove empty dirs
    for dp, dn, fns in os.walk(dst_dir, topdown=False):
        p = Path(dp)
        if p != dst_dir and not any(p.iterdir()):
            p.rmdir()

    return {
        "source": str(src_dir),
        "commit": git_head_sha(src_dir),
        "files": len(tracked_set),
        "copied": copied,
        "skipped": skipped,
        "removed": removed,
        "sizeMB": round(total_bytes / (1024 * 1024), 2),
    }


def write_restore_guide(dest: Path):
    text = """# Резервная копия «Алхимический разбор» (D:\\Archive\\Github)

В этой папке хранится полная чистая статическая копия сайта, всех книг и исходников Android-приложения «Визор» (без `.git`, `.env` и временных файлов).

## Структура
- `alchemy-razbor.github.io/` — главный сайт (плеер `index.html`, каталог `books.json`, `app-version.json`, `privacy.html`, APK `download/vizor-android.apk`).
- `<slug>/` — папка каждой книги (`config.json`, `og-cover.jpg`, `index.html`, `media/chapters/`, `media/slides/`, `media/shorts/`).
- `alchemy-razbor-android/` — исходный код Android-приложения «Визор» (без ключей подписи `keystore`).
- `backup_manifest.json` — дата последнего бэкапа, коммиты и размеры каждой книги.

## Как быстро развернуть на любом другом хостинге (Cloudflare Pages / VPS / Nginx / S3)
1. Скопируйте содержимое `alchemy-razbor.github.io/` в корень нового сайта (например, `https://new-domain.ru/`).
2. Скопируйте каждую папку книги `<slug>/` в подпапку `https://new-domain.ru/<slug>/`.
3. В файле `books.json` (и `app-version.json`) замените `https://alchemy-razbor.github.io` на `https://new-domain.ru`.
4. В `@BotFather` обновите URL Mini App на `https://new-domain.ru/`.

## Обновление бэкапа вручную
```powershell
python c:\\Users\\1\\Downloads\\GitHub\\alchemy-razbor-hub\\scripts\\backup_books.py
```
"""
    (dest / "RESTORE.md").write_text(text, encoding="utf-8")


def mirror_folder(src_dir: Path, dst_dir: Path, label: str):
    dst_dir.mkdir(parents=True, exist_ok=True)
    rc = subprocess.run(
        ["robocopy", str(src_dir), str(dst_dir), "/MIR", "/R:2", "/W:2", "/MT:8", "/NFL", "/NDL", "/NJH", "/NJS", "/NP"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ).returncode
    if rc < 8:
        print(f"[MIRROR]  Synced {label} -> {dst_dir} (robocopy exit={rc})")
    else:
        print(f"[MIRROR]  WARNING: robocopy {dst_dir} returned error code {rc}", file=sys.stderr)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workspace", type=Path, default=DEFAULT_WORKSPACE)
    ap.add_argument("--dest", type=Path, default=DEFAULT_DEST)
    ap.add_argument("--only", type=str, default=None, help="Differential backup: hub + this book slug (+ <slug>-2 if present) only")
    args = ap.parse_args()

    hub_dir = args.workspace / "alchemy-razbor-hub"
    books_json = hub_dir / "books.json"
    if not books_json.is_file():
        print(f"ERROR: {books_json} not found!", file=sys.stderr)
        sys.exit(1)

    args.dest.mkdir(parents=True, exist_ok=True)
    books = json.loads(books_json.read_text(encoding="utf-8"))["books"]
    manifest_path = args.dest / "backup_manifest.json"
    only_slug = args.only.strip() if args.only else None

    if only_slug and manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception:
            manifest = {"books": {}, "missing": []}
        manifest.setdefault("books", {})
        manifest["missing"] = []
        manifest["updatedAt"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        manifest["dest"] = str(args.dest)
    else:
        manifest = {
            "updatedAt": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "dest": str(args.dest),
            "hub": None,
            "android": None,
            "books": {},
            "missing": [],
        }

    # Track exact folders to mirror when --only is set
    only_mirror_slugs = ["alchemy-razbor.github.io"]

    # 1. Backup Hub
    hub_stats = sync_repo(hub_dir, args.dest / "alchemy-razbor.github.io")
    manifest["hub"] = hub_stats
    print(f"[HUB]     alchemy-razbor.github.io: {hub_stats['files']} files, {hub_stats['sizeMB']:.1f} MB (copied={hub_stats['copied']}, skipped={hub_stats['skipped']})")

    # 2. Backup books from books.json (all, or just --only <slug>)
    if only_slug:
        matched_books = [
            b for b in books
            if b["id"].lower() == only_slug.lower()
            or b["baseUrl"].rstrip("/").split("/")[-1].lower() == only_slug.lower()
        ]
        if not matched_books:
            print(f"ERROR: book '{only_slug}' not found in books.json!", file=sys.stderr)
            sys.exit(1)
    else:
        matched_books = books

    for b in matched_books:
        bid = b["id"]
        slug = b["baseUrl"].rstrip("/").split("/")[-1]
        candidates = [
            args.workspace / slug,
            args.workspace / bid,
        ]
        if bid in LOCAL_ALIASES:
            candidates.append(args.workspace / LOCAL_ALIASES[bid])

        src = next((p for p in candidates if p.is_dir() and (p / ".git").is_dir()), None)
        if not src:
            print(f"[MISSING] {slug} (not found locally in {args.workspace})")
            manifest["missing"].append(slug)
            continue

        stats = sync_repo(src, args.dest / slug)
        stats["title"] = b.get("title", "")
        stats["author"] = b.get("author", "")
        manifest["books"][slug] = stats
        if only_slug:
            only_mirror_slugs.append(slug)
        print(f"[BOOK]    {slug:36s}: {stats['files']:4d} files, {stats['sizeMB']:6.1f} MB (copied={stats['copied']:4d}, skipped={stats['skipped']:4d})")

    # 3. Backup Android app source (full run only)
    if not only_slug:
        android_dir = args.workspace / "alchemy-razbor-android"
        if (android_dir / ".git").is_dir():
            and_stats = sync_repo(android_dir, args.dest / "alchemy-razbor-android")
            manifest["android"] = and_stats
            print(f"[ANDROID] alchemy-razbor-android:     {and_stats['files']:4d} files, {and_stats['sizeMB']:6.1f} MB (copied={and_stats['copied']:4d}, skipped={and_stats['skipped']:4d})")

    # Recompute totals from all entries currently in manifest
    total_books_mb = sum(float(v.get("sizeMB", 0.0)) for v in manifest["books"].values())
    manifest["totalBooksCount"] = len(manifest["books"])
    manifest["totalSizeMB"] = round(
        (manifest["hub"]["sizeMB"] if manifest.get("hub") else 0.0)
        + total_books_mb
        + (manifest["android"]["sizeMB"] if manifest.get("android") else 0.0),
        2,
    )

    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    write_restore_guide(args.dest)

    mode_lbl = f"ONLY {only_slug}" if only_slug else f"{manifest['totalBooksCount']}/{len(books)} books + hub + android"
    print(f"\nDONE! Backed up {mode_lbl} -> {args.dest} (manifest total: {manifest['totalSizeMB']/1024:.2f} GB, {manifest['totalBooksCount']} books)")

    # 4. Also keep companion split-media repos in sync if present
    extra_slugs = [f"{only_slug}-2"] if only_slug else ("pandem-2", "eden-2")
    for extra_slug in extra_slugs:
        extra_dir = args.workspace / extra_slug
        if extra_dir.is_dir() and (extra_dir / ".git").is_dir():
            e_stats = sync_repo(extra_dir, args.dest / extra_slug)
            if only_slug:
                only_mirror_slugs.append(extra_slug)
            print(f"[EXTRA]   {extra_slug:36s}: {e_stats['files']:4d} files, {e_stats['sizeMB']:6.1f} MB (copied={e_stats['copied']:4d}, skipped={e_stats['skipped']:4d})")

    # 5. Mirror backup to secondary drives (e.g., S:\Archive\Github)
    for mirror in DEFAULT_MIRRORS:
        if mirror == args.dest:
            continue
        drive_root = Path(mirror.anchor)
        if not drive_root.exists():
            print(f"[MIRROR]  SKIP {mirror} (drive {drive_root} not mounted)")
            continue
        mirror.mkdir(parents=True, exist_ok=True)
        if only_slug:
            for folder_name in only_mirror_slugs:
                mirror_folder(args.dest / folder_name, mirror / folder_name, folder_name)
            shutil.copy2(manifest_path, mirror / "backup_manifest.json")
            if (args.dest / "RESTORE.md").is_file():
                shutil.copy2(args.dest / "RESTORE.md", mirror / "RESTORE.md")
        else:
            mirror_folder(args.dest, mirror, str(args.dest))

    if manifest["missing"]:
        print(f"WARNING: missing local repos: {manifest['missing']}", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
