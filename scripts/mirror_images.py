"""Mirror app icons and screenshots into the `images` branch.

The mirrored indexes link every icon and screenshot straight to f-droid.org or
apt.izzysoft.de. On networks where those hosts are slow or blocked the index loads
(it comes from GitHub) but the pictures do not. This script downloads the pictures
on GitHub Actions, shrinks them and stores them on the `images` branch, then points
the mirrored indexes at raw.githubusercontent.com, the same host the indexes use.

Usage: python scripts/mirror_images.py <images-worktree-dir>
"""
import hashlib
import io
import json
import os
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from PIL import Image

from mirror_indexes import COMMIT_MESSAGE_FILE, USER_AGENT, log, read_json, warn, write_index

RAW_BASE = "https://raw.githubusercontent.com/deepcodecreate/lumenrepo/images/"
SOURCES = [
    {"dir": "izzy", "screenshots": 6},
    {"dir": "fdroid", "screenshots": 2},
]
ICON_SIZE = 128
SHOT_WIDTH = 400
SHOT_MAX_HEIGHT = 900
MAX_BYTES = 8 * 1024 * 1024
MAX_NEW_PER_RUN = int(os.environ.get("LUMEN_IMAGES_PER_RUN", "2500"))
DEADLINE_SECONDS = int(os.environ.get("LUMEN_IMAGES_SECONDS", "1020"))
WORKERS = 16


def key_for(url, stamp):
    return hashlib.sha1(("%s|%s" % (url, stamp)).encode("utf-8")).hexdigest()[:20]


def rel_path(directory, key):
    return "%s/%s/%s.webp" % (directory, key[:2], key)


def download(url):
    last = None
    for attempt in range(2):
        try:
            request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(request, timeout=30) as response:
                data = response.read(MAX_BYTES + 1)
            if len(data) > MAX_BYTES:
                raise ValueError("too large")
            return data
        except Exception as error:
            last = error
            time.sleep(2)
    raise last


def convert(data, icon):
    image = Image.open(io.BytesIO(data))
    image.load()
    out = io.BytesIO()
    if icon:
        image = image.convert("RGBA")
        image.thumbnail((ICON_SIZE, ICON_SIZE), Image.LANCZOS)
        image.save(out, "WEBP", quality=85, method=4)
    else:
        image = image.convert("RGBA" if "A" in image.getbands() else "RGB")
        image.thumbnail((SHOT_WIDTH, SHOT_MAX_HEIGHT), Image.LANCZOS)
        image.save(out, "WEBP", quality=72, method=4)
    return out.getvalue()


def fetch_and_store(job):
    url, icon, path = job
    try:
        data = convert(download(url), icon)
    except Exception as error:
        return url, None, str(error)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(data)
    return url, path, None


def collect(packages, limit):
    """Yield (package id, url, is_icon, stamp) for every picture worth mirroring."""
    for pid, package in packages.items():
        metadata = package.get("metadata") or {}
        stamp = metadata.get("lastUpdated", 0)
        icon = (metadata.get("icon") or {}).get("en-US")
        if isinstance(icon, str) and icon.startswith("http"):
            yield pid, icon, True, stamp
        for by_locale in (metadata.get("screenshots") or {}).values():
            for url in (by_locale.get("en-US") or [])[:limit]:
                if isinstance(url, str) and url.startswith("http"):
                    yield pid, url, False, stamp


def rewrite(packages, limit, mapping):
    for package in packages.values():
        metadata = package.get("metadata") or {}
        icon = (metadata.get("icon") or {}).get("en-US")
        if icon in mapping:
            metadata["icon"] = {"en-US": mapping[icon]}
        for by_locale in (metadata.get("screenshots") or {}).values():
            urls = by_locale.get("en-US")
            if isinstance(urls, list):
                by_locale["en-US"] = [mapping.get(u, u) if i < limit else u for i, u in enumerate(urls)]


def main():
    out_root = sys.argv[1] if len(sys.argv) > 1 else "images-branch"
    started = time.time()
    budget = MAX_NEW_PER_RUN
    new_total = 0
    for source in SOURCES:
        directory = source["dir"]
        index_path = os.path.join(directory, "index-v2.json")
        lite_path = os.path.join(directory, "index-lite-v2.json")
        index = read_json(index_path, None)
        lite = read_json(lite_path, None)
        if not index or not lite:
            warn("%s: no index to process" % directory)
            continue
        packages = index["packages"]
        limit = source["screenshots"]

        mapping = {}
        pending = []
        seen = set()
        already = set()
        for pid, url, icon, stamp in collect(packages, limit):
            if url in seen:
                continue
            seen.add(url)
            if url.startswith(RAW_BASE):
                already.add(url[len(RAW_BASE):])  # rewritten by an earlier run
                continue
            key = key_for(url, stamp)
            relative = rel_path(directory, key)
            if os.path.isfile(os.path.join(out_root, relative)):
                mapping[url] = RAW_BASE + relative
            else:
                pending.append((url, icon, os.path.join(out_root, relative), relative))
        pending.sort(key=lambda job: not job[1])  # icons first
        batch = pending[:max(0, budget)]
        if batch and time.time() - started < DEADLINE_SECONDS:
            failures = 0
            with ThreadPoolExecutor(WORKERS) as pool:
                futures = []
                for job in batch:
                    if time.time() - started > DEADLINE_SECONDS:
                        break
                    futures.append((job, pool.submit(fetch_and_store, job[:3])))
                for job, future in futures:
                    url, path, error = future.result()
                    if path:
                        mapping[url] = RAW_BASE + job[3]
                        new_total += 1
                        budget -= 1
                    else:
                        failures += 1
            log("%s: stored %d new pictures, %d failed, %d still pending" % (
                directory, len(futures) - failures, failures, len(pending) - len(batch)))
        else:
            log("%s: %d pictures pending, nothing downloaded" % (directory, len(pending)))

        rewrite(packages, limit, mapping)
        rewrite(lite["packages"], limit, mapping)
        write_index(index_path, index["repo"], packages)
        write_index(lite_path, lite["repo"], lite["packages"])

        keep = {url[len(RAW_BASE):] for url in mapping.values()} | already
        folder = os.path.join(out_root, directory)
        removed = 0
        for root, _dirs, files in os.walk(folder):
            for name in files:
                relative = os.path.relpath(os.path.join(root, name), out_root).replace(os.sep, "/")
                if relative not in keep:
                    os.remove(os.path.join(root, name))
                    removed += 1
        if removed:
            log("%s: removed %d stale pictures" % (directory, removed))

    if new_total and not os.path.exists(COMMIT_MESSAGE_FILE):
        with open(COMMIT_MESSAGE_FILE, "w", encoding="utf-8") as handle:
            handle.write("Point indexes at mirrored pictures\n\n%d new pictures mirrored\n" % new_total)


if __name__ == "__main__":
    main()
