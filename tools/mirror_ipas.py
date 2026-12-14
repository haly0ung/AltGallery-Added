#!/usr/bin/env python3
"""Mirror release IPAs into this repo so download links no longer depend on upstream.

Reloc showed why: its author discontinued the project and deleted every
release IPA, so the source's download link 404'd overnight. This script keeps
a copy of each app's current IPA under mirrors/<AppName>/ in this repo and
rewrites versions[0].downloadURL to the raw.githubusercontent.com copy. The
workflow regenerates added-apps.json from upstream on every run, so this
script re-runs each time and only downloads what is missing.

Run after `altgen merge`, before `tools/add_source_fields.py` (which mirrors
versions[0].downloadURL onto the flat per-app fields, and make_proxy.py then
prefixes the raw URL with gh-proxy.com automatically).

Layout:
  mirrors/<AppName>/<asset filename>   e.g. mirrors/APP/APP_2.9.3.ipa

Per app:
  - Take versions[0].downloadURL (upstream) and the asset filename from the
    URL basename. Skip apps without versions or without a downloadURL.
  - If the mirror file already exists, is non-empty, starts with the zip
    magic (PK\\x03\\x04) and its size matches the recorded versions[0] size,
    skip the download. The size check matters for fixed-filename assets
    (e.g. One-unsigned.ipa) whose name does not change across versions:
    without it the mirror would serve the first mirrored build forever
    while the source version keeps updating.
  - Otherwise download from the upstream URL (follows redirects, requires
    HTTP 200), then validate: a legal zip, containing Payload/*.app/Info.plist
    whose CFBundleIdentifier equals the app's bundleIdentifier. On mismatch,
    warn, delete the bad file and keep the original URL.
  - On success, rewrite versions[0].downloadURL to the mirror URL. Only
    versions[0] is touched; add_source_fields.py mirrors it to the flat
    fields afterwards.
  - After the current version is verified in place, delete stale files in
    mirrors/<AppName>/ whose name differs from the current asset filename.
  - A download failure (e.g. Reloc 404: upstream deleted the asset) prints a
    clear warning, keeps the original URL and continues with the next app.
    Per-app failures never fail the whole script.

Stdlib only, so the bare system `python3` runs it. Idempotent: re-running
only downloads what is missing, and a URL that already points at the mirror
is left alone (the local file is re-checked instead of re-downloaded).

Usage:
  python3 tools/mirror_ipas.py added-apps.json
"""

from __future__ import annotations

import argparse
import json
import os
import plistlib
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

MIRROR_BASE = (
    "https://raw.githubusercontent.com/haly0ung/AltGallery-Added/"
    "master/mirrors/"
)
ZIP_MAGIC = b"PK\x03\x04"
# GitHub rejects single files of 100 MB or more; warn before we get there.
GITHUB_FILE_LIMIT = 100 * 1024 * 1024
INFO_PLIST_RE = re.compile(r"^Payload/[^/]+\.app/Info\.plist$")
USER_AGENT = "AltGallery-Added-mirror/1.0"
DOWNLOAD_TIMEOUT = 300


def mirror_url(app_name: str, filename: str) -> str:
    """Raw GitHub URL for a mirrored IPA (path segments percent-encoded)."""
    return (
        MIRROR_BASE
        + urllib.parse.quote(app_name, safe="")
        + "/"
        + urllib.parse.quote(filename, safe="")
    )


def asset_filename(url: str) -> str:
    """Basename of a download URL, URL-decoded; empty when there is none."""
    path = urllib.parse.urlparse(url).path
    name = urllib.parse.unquote(path.rsplit("/", 1)[-1])
    return name


def zip_magic_ok(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            return fh.read(4) == ZIP_MAGIC
    except OSError:
        return False


def read_bundle_id(ipa_path: Path) -> str | None:
    """CFBundleIdentifier from Payload/*.app/Info.plist, or None if unreadable."""
    try:
        with zipfile.ZipFile(ipa_path) as zf:
            candidates = sorted(n for n in zf.namelist() if INFO_PLIST_RE.match(n))
            if not candidates:
                return None
            info = plistlib.loads(zf.read(candidates[0]))
    except (zipfile.BadZipFile, plistlib.InvalidFileException, OSError, ValueError):
        return None
    bundle_id = info.get("CFBundleIdentifier") if isinstance(info, dict) else None
    return bundle_id if isinstance(bundle_id, str) else None


def download(url: str, dest_tmp: Path) -> str | None:
    """Download url to dest_tmp. Returns an error string, or None on success."""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=DOWNLOAD_TIMEOUT) as resp:
            if resp.status != 200:
                return f"HTTP {resp.status}"
            with dest_tmp.open("wb") as fh:
                while True:
                    chunk = resp.read(1024 * 1024)
                    if not chunk:
                        break
                    fh.write(chunk)
    except urllib.error.HTTPError as exc:
        return f"HTTP {exc.code} {exc.reason}"
    except urllib.error.URLError as exc:
        return f"network error: {exc.reason}"
    except (OSError, TimeoutError) as exc:
        return f"download error: {exc}"
    return None


def cleanup_stale(mirror_dir: Path, keep_filename: str) -> list[str]:
    """Delete stale *.ipa files in mirror_dir, keeping keep_filename."""
    removed = []
    for entry in mirror_dir.iterdir():
        if (
            entry.is_file()
            and entry.name.lower().endswith(".ipa")
            and entry.name != keep_filename
        ):
            try:
                entry.unlink()
                removed.append(entry.name)
            except OSError as exc:
                print(f"  warning: could not delete stale {entry}: {exc}")
    return removed


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Mirror release IPAs into mirrors/ and rewrite download URLs."
    )
    parser.add_argument("input", type=Path, help="source JSON to patch in place")
    args = parser.parse_args()

    try:
        source = json.loads(args.input.read_text(encoding="utf-8"))
    except OSError as exc:
        print(f"Error: cannot read {args.input}: {exc}", file=sys.stderr)
        return 1
    except json.JSONDecodeError as exc:
        print(f"Error: {args.input} is not valid JSON: {exc}", file=sys.stderr)
        return 1

    repo_root = args.input.resolve().parent
    mirrors_root = repo_root / "mirrors"

    mirrored: list[str] = []
    skipped: list[str] = []
    failed: list[tuple[str, str]] = []

    for app in source.get("apps", []):
        name = app.get("name") or "?"
        bundle_id = app.get("bundleIdentifier")
        versions = app.get("versions") or []
        if not versions:
            print(f"[{name}] SKIP: no versions")
            failed.append((name, "no versions in source"))
            continue
        latest = versions[0]
        url = latest.get("downloadURL")
        if not url:
            print(f"[{name}] SKIP: versions[0] has no downloadURL")
            failed.append((name, "versions[0] has no downloadURL"))
            continue

        # Idempotency: a URL that already points at the mirror means a
        # previous run rewrote it; just re-check the local file.
        if url.startswith(MIRROR_BASE):
            filename = asset_filename(url)
            mirror_path = mirrors_root / name / filename if filename else None
            if mirror_path and mirror_path.is_file() and zip_magic_ok(mirror_path):
                print(f"[{name}] SKIP: already mirrored ({filename})")
                skipped.append(name)
                continue
            print(f"[{name}] FAIL: mirror URL in JSON but file missing: {url}")
            failed.append((name, "mirror URL in JSON but local file missing"))
            continue

        filename = asset_filename(url)
        if not filename:
            print(f"[{name}] SKIP: cannot take a filename from {url}")
            failed.append((name, f"cannot take a filename from {url}"))
            continue

        mirror_dir = mirrors_root / name
        mirror_path = mirror_dir / filename
        target_url = mirror_url(name, filename)

        if mirror_path.is_file() and mirror_path.stat().st_size > 0:
            if zip_magic_ok(mirror_path):
                # Fixed-filename assets (e.g. One-unsigned.ipa) keep the same
                # name across versions, and authors sometimes re-upload a
                # same-version asset; existence alone does not prove the
                # mirror is current. Compare against the recorded size.
                recorded_size = latest.get("size")
                mirror_size = mirror_path.stat().st_size
                if recorded_size is None or recorded_size == mirror_size:
                    print(f"[{name}] SKIP: mirror already exists ({filename})")
                    latest["downloadURL"] = target_url
                    skipped.append(name)
                    removed = cleanup_stale(mirror_dir, filename)
                    for old in removed:
                        print(f"  removed stale mirror: {old}")
                    continue
                print(
                    f"[{name}] mirror size {mirror_size} != recorded size "
                    f"{recorded_size}, re-downloading"
                )
                mirror_path.unlink(missing_ok=True)
            else:
                print(f"[{name}] existing mirror failed the zip check, re-downloading")
                mirror_path.unlink(missing_ok=True)

        mirror_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = mirror_dir / ("." + filename + ".tmp")
        print(f"[{name}] downloading {url}")
        error = download(url, tmp_path)
        if error is not None:
            print(f"[{name}] FAIL: {error}; keeping upstream URL")
            tmp_path.unlink(missing_ok=True)
            failed.append((name, error))
            continue

        size = tmp_path.stat().st_size
        if size >= GITHUB_FILE_LIMIT:
            print(
                f"[{name}] FAIL: downloaded file is {size} bytes, at/over the "
                f"GitHub 100 MB per-file limit; keeping upstream URL"
            )
            tmp_path.unlink(missing_ok=True)
            failed.append((name, f"file too large ({size} bytes)"))
            continue
        if not zip_magic_ok(tmp_path):
            print(f"[{name}] FAIL: downloaded file is not a zip; keeping upstream URL")
            tmp_path.unlink(missing_ok=True)
            failed.append((name, "downloaded file is not a zip"))
            continue
        actual_bundle = read_bundle_id(tmp_path)
        if actual_bundle is None:
            print(
                f"[{name}] FAIL: no Payload/*.app/Info.plist in download; "
                "keeping upstream URL"
            )
            tmp_path.unlink(missing_ok=True)
            failed.append((name, "no Payload/*.app/Info.plist in download"))
            continue
        if bundle_id and actual_bundle != bundle_id:
            print(
                f"[{name}] FAIL: bundle ID mismatch (downloaded {actual_bundle!r}, "
                f"source says {bundle_id!r}); keeping upstream URL"
            )
            tmp_path.unlink(missing_ok=True)
            failed.append(
                (name, f"bundle ID mismatch: {actual_bundle!r} != {bundle_id!r}")
            )
            continue
        recorded_size = latest.get("size")
        if recorded_size is not None and recorded_size != size:
            print(
                f"[{name}] warning: downloaded size {size} differs from "
                f"recorded size {recorded_size}"
            )

        os.replace(tmp_path, mirror_path)
        latest["downloadURL"] = target_url
        mirrored.append(name)
        print(
            f"[{name}] OK: mirrored {filename} "
            f"({size / 1024 / 1024:.1f} MB, bundle {actual_bundle})"
        )
        removed = cleanup_stale(mirror_dir, filename)
        for old in removed:
            print(f"  removed stale mirror: {old}")

    args.input.write_text(
        json.dumps(source, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    print()
    print(f"Mirrored: {len(mirrored)} ({', '.join(mirrored) if mirrored else 'none'})")
    print(f"Skipped (already mirrored): {len(skipped)} ({', '.join(skipped) if skipped else 'none'})")
    if failed:
        print(f"Failed: {len(failed)}")
        for name, reason in failed:
            print(f"  - {name}: {reason} (upstream URL kept)")
    else:
        print("Failed: 0")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
