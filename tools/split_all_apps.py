#!/usr/bin/env python3
"""Split the upstream AltGallery source into chunks of 50 apps.

Wei's signing client (ESign family) only displays the first 50 apps of a
source, so the full upstream AltGallery source (100+ apps) is unusable
there beyond the first page. This script fetches the upstream
all-apps.json and writes it back out as several smaller sources of at
most 50 apps each, in the original order:

  split/all-apps-1.json        apps 1-50
  split/all-apps-2.json        apps 51-100
  ...
  split/all-apps-1-proxy.json  gh-proxy mirror of the above
  ...

Each chunk copies the upstream root metadata, is named "AltGallery <n>",
and carries its own root `identifier` / `sourceURL` (required by the
AltStore source format; without identifier TrollStore rejects the source
as an invalid connection). Per app, the latest `versions[0]` entry is
mirrored onto the flat top-level fields (version, versionDate, size,
downloadURL, minOSVersion) that ESign-family clients read instead of the
nested `versions[]` array — same fix as tools/add_source_fields.py.
News items are kept only in the chunk that contains their app
(matched by `appBundleIdentifier`); items without one are dropped.

The proxy mirror rewrites every fetch URL (raw.githubusercontent.com
files and GitHub release downloads) through gh-proxy.com, exactly like
tools/make_proxy.py, and points its sourceURL at itself, because
raw.githubusercontent.com is unreachable from Wei's phone.

Stale split files from a previous run with more chunks are removed.
Stdlib only, so the bare system `python3` runs it. Idempotent.

Usage:
  python3 tools/split_all_apps.py
  python3 tools/split_all_apps.py --chunk-size 50 --output-dir split
"""

from __future__ import annotations

import argparse
import copy
import json
import re
import sys
import urllib.request
from pathlib import Path

UPSTREAM_URL = (
    "https://raw.githubusercontent.com/bebound/AltGallery/master/all-apps.json"
)
RAW_BASE = (
    "https://raw.githubusercontent.com/haly0ung/AltGallery-Added/master/split"
)
PROXY_PREFIX = "https://gh-proxy.com/"
DEFAULT_CHUNK_SIZE = 50

# Same URL classes tools/make_proxy.py rewrites: raw files and release
# asset downloads. GitHub *page* links (website, news[].url) stay plain.
RAW_HOST_PREFIX = "https://raw.githubusercontent.com/"
RELEASE_DOWNLOAD = re.compile(
    r"^https://github\.com/[^/]+/[^/]+/releases/(?:latest/)?download/"
)

FLAT_FIELDS = {
    "version": "version",
    "versionDate": "date",
    "size": "size",
    "downloadURL": "downloadURL",
    "minOSVersion": "minOSVersion",
}


def is_proxied_url(value: str) -> bool:
    return value.startswith(RAW_HOST_PREFIX) or RELEASE_DOWNLOAD.match(value) is not None


def rewrite(node: object, counter: list[int]) -> object:
    """Return `node` with every raw/release-download URL proxy-prefixed."""
    if isinstance(node, str):
        if is_proxied_url(node):
            counter[0] += 1
            return PROXY_PREFIX + node
        return node
    if isinstance(node, list):
        return [rewrite(item, counter) for item in node]
    if isinstance(node, dict):
        return {key: rewrite(value, counter) for key, value in node.items()}
    return node


def flatten_app(app: dict) -> None:
    """Mirror versions[0] onto the flat fields ESign-family clients read."""
    versions = app.get("versions") or []
    if not versions:
        return
    latest = versions[0]
    for flat_key, version_key in FLAT_FIELDS.items():
        if latest.get(version_key) is not None:
            app[flat_key] = latest[version_key]


def build_chunk(source: dict, apps: list, index: int) -> dict:
    """One split source: upstream root metadata, this chunk's apps/news."""
    chunk = {k: copy.deepcopy(v) for k, v in source.items() if k not in ("apps", "news")}
    chunk["name"] = f"AltGallery {index}"
    chunk["identifier"] = f"com.haly0ung.altgallery-split-{index}"
    chunk["sourceURL"] = f"{RAW_BASE}/all-apps-{index}.json"
    chunk_apps = copy.deepcopy(apps)
    for app in chunk_apps:
        flatten_app(app)
    chunk["apps"] = chunk_apps
    bundle_ids = {app.get("bundleIdentifier") for app in chunk_apps}
    chunk["news"] = [
        copy.deepcopy(item)
        for item in source.get("news", [])
        if item.get("appBundleIdentifier") in bundle_ids
    ]
    return chunk


def load_source(url: str, input_path: Path | None) -> dict:
    if input_path is not None:
        return json.loads(input_path.read_text(encoding="utf-8"))
    request = urllib.request.Request(
        url, headers={"User-Agent": "altgallery-split/1.0"}
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.loads(response.read().decode("utf-8"))


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Split upstream AltGallery all-apps.json into 50-app sources."
    )
    parser.add_argument("--url", default=UPSTREAM_URL, help="upstream source URL")
    parser.add_argument(
        "--input", type=Path, default=None, help="read source JSON from a file instead"
    )
    parser.add_argument(
        "--chunk-size", type=int, default=DEFAULT_CHUNK_SIZE, help="apps per source"
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path(__file__).resolve().parent.parent / "split",
        help="directory for split sources (default: <repo>/split)",
    )
    args = parser.parse_args()

    try:
        source = load_source(args.url, args.input)
    except Exception as exc:  # fetch/parse failure: keep existing split files
        print(f"Error: cannot load upstream source: {exc}", file=sys.stderr)
        return 1

    apps = source.get("apps") or []
    if not apps:
        print("Error: upstream source has no apps; leaving split/ untouched",
              file=sys.stderr)
        return 1

    chunks = [
        apps[i : i + args.chunk_size]
        for i in range(0, len(apps), args.chunk_size)
    ]
    args.output_dir.mkdir(parents=True, exist_ok=True)

    written: set[str] = set()
    for index, chunk_apps in enumerate(chunks, start=1):
        chunk = build_chunk(source, chunk_apps, index)
        name = f"all-apps-{index}.json"
        (args.output_dir / name).write_text(
            json.dumps(chunk, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        written.add(name)

        counter = [0]
        proxied = rewrite(chunk, counter)
        proxy_name = f"all-apps-{index}-proxy.json"
        proxied["sourceURL"] = f"{PROXY_PREFIX}{RAW_BASE}/{proxy_name}"
        (args.output_dir / proxy_name).write_text(
            json.dumps(proxied, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        written.add(proxy_name)
        print(f"{name}: {len(chunk_apps)} apps, {len(chunk['news'])} news; "
              f"{proxy_name}: {counter[0]} URLs proxied")

    for stale in sorted(args.output_dir.glob("all-apps-*.json")):
        if stale.name not in written:
            stale.unlink()
            print(f"Removed stale {stale.name}")

    print(f"Split {len(apps)} apps into {len(chunks)} source(s) of "
          f"<= {args.chunk_size}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
