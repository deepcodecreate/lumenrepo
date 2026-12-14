import gzip
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

DEFAULT_SOURCES = [
    {"key": "fdroid", "name": "F-Droid", "base": "https://f-droid.org/repo", "dir": "fdroid",
     "packageUrl": "https://f-droid.org/packages/{id}/"},
    {"key": "izzy", "name": "IzzyOnDroid", "base": "https://apt.izzysoft.de/fdroid/repo", "dir": "izzy",
     "packageUrl": "https://apt.izzysoft.de/fdroid/index/apk/{id}"},
]
LOCALES = ["en-US", "en", "fa", "fa-IR"]
SCREENSHOT_TYPES = ["phone", "sevenInch", "tenInch"]
MAX_VERSIONS = 8
LITE_VERSIONS = 4
MAX_SCREENSHOTS = 6
MAX_PERMISSIONS = 60
MAX_RUNS = 150
MAX_LIST = 100
MIN_KEEP_RATIO = 0.7
USER_AGENT = "LumenRepoMirror/1.0 (+https://github.com/deepcodecreate/lumenrepo)"
COMMIT_MESSAGE_FILE = ".mirror-commit-message"


def log(message):
    print(message, flush=True)


def warn(message):
    print("::warning::" + message, flush=True)


def fetch(url, attempts=3, timeout=180):
    last = None
    for attempt in range(attempts):
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept-Encoding": "gzip"})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                data = response.read()
                if response.headers.get("Content-Encoding") == "gzip":
                    data = gzip.decompress(data)
                return data
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            last = error
            time.sleep(3 * (attempt + 1))
    raise RuntimeError("download failed for %s: %s" % (url, last))


def pick(value):
    if value is None:
        return None
    if isinstance(value, str):
        return value or None
    if isinstance(value, dict):
        for locale in LOCALES:
            candidate = value.get(locale)
            if isinstance(candidate, str) and candidate.strip():
                return candidate
        for key in sorted(value):
            candidate = value[key]
            if isinstance(candidate, str) and candidate.strip():
                return candidate
    return None


def absolute(base, name):
    if not name:
        return None
    if name.startswith("http://") or name.startswith("https://"):
        return name
    return base + name if name.startswith("/") else base + "/" + name


def file_name(value):
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return value.get("name")
    return None


def pick_file(localized, base):
    if not isinstance(localized, dict):
        return None
    names = {}
    for locale, value in localized.items():
        name = file_name(value)
        if name:
            names[locale] = name
    for locale in LOCALES:
        if locale in names:
            return absolute(base, names[locale])
    for locale in sorted(names):
        return absolute(base, names[locale])
    return None


def pick_screenshots(screenshots, base):
    if not isinstance(screenshots, dict):
        return None
    for kind in SCREENSHOT_TYPES:
        by_locale = screenshots.get(kind)
        if not isinstance(by_locale, dict):
            continue
        lists = {}
        for locale, items in by_locale.items():
            if not isinstance(items, list):
                continue
            urls = [absolute(base, file_name(item)) for item in items]
            urls = [url for url in urls if url]
            if urls:
                lists[locale] = urls
        chosen = None
        for locale in LOCALES:
            if locale in lists:
                chosen = lists[locale]
                break
        if chosen is None and lists:
            chosen = lists[sorted(lists)[0]]
        if chosen:
            return {kind: {"en-US": chosen[:MAX_SCREENSHOTS]}}
    return None


def permissions(items):
    result = []
    if isinstance(items, list):
        for item in items:
            name = item.get("name") if isinstance(item, dict) else None
            if name:
                result.append({"name": name})
    return result[:MAX_PERMISSIONS]


def version_code(version):
    manifest = version.get("manifest") or {}
    try:
        return int(manifest.get("versionCode", -1))
    except (TypeError, ValueError):
        return -1


def trim_version(version, base):
    file_info = version.get("file") or {}
    name = absolute(base, file_info.get("name"))
    code = version_code(version)
    if not name or code < 0:
        return None
    manifest = version.get("manifest") or {}
    out_manifest = {"versionName": manifest.get("versionName"), "versionCode": code}
    nativecode = manifest.get("nativecode")
    if isinstance(nativecode, list) and nativecode:
        out_manifest["nativecode"] = [item for item in nativecode if isinstance(item, str)]
    signer = manifest.get("signer")
    if isinstance(signer, dict) and isinstance(signer.get("sha256"), list):
        out_manifest["signer"] = {"sha256": [item for item in signer["sha256"] if isinstance(item, str)]}
    perms = permissions(manifest.get("usesPermission"))
    if perms:
        out_manifest["usesPermission"] = perms
    perms23 = permissions(manifest.get("usesPermissionSdk23"))
    if perms23:
        out_manifest["usesPermissionSdk23"] = perms23
    out = {
        "file": {"name": name, "size": file_info.get("size", 0), "sha256": file_info.get("sha256")},
        "manifest": out_manifest,
    }
    anti = version.get("antiFeatures")
    if isinstance(anti, dict) and anti:
        out["antiFeatures"] = {key: 1 for key in sorted(anti)}
    channels = version.get("releaseChannels")
    if isinstance(channels, list) and channels:
        out["releaseChannels"] = [item for item in channels if isinstance(item, str)]
    return out


def select_versions(versions, base):
    trimmed = []
    for key, version in (versions or {}).items():
        if not isinstance(version, dict):
            continue
        out = trim_version(version, base)
        if out is not None:
            trimmed.append((key, out))
    trimmed.sort(key=lambda item: item[1]["manifest"]["versionCode"], reverse=True)
    chosen = trimmed[:MAX_VERSIONS]
    if chosen and all(item[1].get("releaseChannels") for item in chosen):
        for item in trimmed[MAX_VERSIONS:]:
            if not item[1].get("releaseChannels"):
                chosen.append(item)
                break
    return {key: out for key, out in chosen}


def trim_package(package, base, package_id, package_url):
    metadata = package.get("metadata") or {}
    versions = select_versions(package.get("versions"), base)
    if not versions:
        return None
    out = {}
    for key in ("added", "lastUpdated"):
        if isinstance(metadata.get(key), (int, float)):
            out[key] = metadata[key]
    for key in ("name", "summary", "description"):
        value = pick(metadata.get(key))
        if value:
            out[key] = value
    icon = pick_file(metadata.get("icon"), base)
    if icon:
        out["icon"] = {"en-US": icon}
    shots = pick_screenshots(metadata.get("screenshots"), base)
    if shots:
        out["screenshots"] = shots
    if isinstance(metadata.get("categories"), list):
        out["categories"] = [item for item in metadata["categories"] if isinstance(item, str)]
    for key in ("license", "sourceCode", "webSite", "issueTracker", "translation", "changelog", "authorName", "releases"):
        if isinstance(metadata.get(key), str) and metadata[key]:
            out[key] = metadata[key]
    donate = metadata.get("donate")
    if isinstance(donate, list):
        donate = [item for item in donate if isinstance(item, str)][:3]
        if donate:
            out["donate"] = donate
    if package_url and "sourceCode" not in out and "webSite" not in out:
        out["webSite"] = package_url.replace("{id}", package_id)
    anti = metadata.get("antiFeatures")
    if isinstance(anti, dict) and anti:
        out["antiFeatures"] = {key: (pick(anti[key]) or "") for key in sorted(anti)}
    return {"metadata": out, "versions": versions}


def trim_lite(package):
    metadata = package.get("metadata") or {}
    out = {}
    for key in ("added", "lastUpdated", "name", "summary", "icon", "categories", "license", "sourceCode", "webSite", "authorName", "antiFeatures"):
        if key in metadata:
            out[key] = metadata[key]
    versions = {}
    ordered = sorted((package.get("versions") or {}).items(), key=lambda item: item[1]["manifest"]["versionCode"], reverse=True)
    chosen = ordered[:LITE_VERSIONS]
    if chosen and all(item[1].get("releaseChannels") for item in chosen):
        for item in ordered[LITE_VERSIONS:]:
            if not item[1].get("releaseChannels"):
                chosen.append(item)
                break
    for key, version in chosen:
        manifest = version["manifest"]
        lite_manifest = {"versionName": manifest.get("versionName"), "versionCode": manifest["versionCode"]}
        for field in ("nativecode", "signer"):
            if field in manifest:
                lite_manifest[field] = manifest[field]
        entry = {"file": version["file"], "manifest": lite_manifest}
        for field in ("antiFeatures", "releaseChannels"):
            if field in version:
                entry[field] = version[field]
        versions[key] = entry
    return {"metadata": out, "versions": versions}


def trim_repo(repo, source, base, timestamp):
    out = {"name": source["name"], "address": base, "timestamp": timestamp}
    categories = {}
    for key, value in sorted((repo.get("categories") or {}).items()):
        label = pick((value or {}).get("name")) if isinstance(value, dict) else None
        categories[key] = {"name": label or key}
    out["categories"] = categories
    anti = {}
    for key, value in sorted((repo.get("antiFeatures") or {}).items()):
        if not isinstance(value, dict):
            continue
        entry = {}
        title = pick(value.get("name"))
        description = pick(value.get("description"))
        if title:
            entry["name"] = title
        if description:
            entry["description"] = description
        anti[key] = entry
    out["antiFeatures"] = anti
    out["mirror"] = {"source": base + "/index-v2.json", "generated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    return out


def dumps(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def summarize(package):
    versions = package.get("versions") or {}
    best = None
    for version in versions.values():
        manifest = version.get("manifest") or {}
        stable = not version.get("releaseChannels")
        code = manifest.get("versionCode", -1)
        rank = (1 if stable else 0, code)
        if best is None or rank > best[0]:
            best = (rank, manifest.get("versionName"), code)
    name = (package.get("metadata") or {}).get("name")
    return {"name": name, "version": best[1] if best else None, "code": best[2] if best else -1}


def write_index(path, repo, packages):
    temp = path + ".tmp"
    with open(temp, "w", encoding="utf-8", newline="\n") as handle:
        handle.write('{"repo":' + dumps(repo) + ',"packages":{\n')
        handle.write(",\n".join(dumps(pid) + ":" + dumps(packages[pid]) for pid in sorted(packages)))
        handle.write("\n}}\n")
    with open(temp, "rb") as handle:
        raw = handle.read()
    json.loads(raw.decode("utf-8"))
    os.replace(temp, path)
    return hashlib.sha256(raw).hexdigest(), len(raw)


def read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return default


def diff(old_summary, new_summary):
    added, removed, updated = [], [], []
    for pid in sorted(new_summary):
        if pid not in old_summary:
            added.append({"id": pid, "name": new_summary[pid]["name"], "version": new_summary[pid]["version"]})
        elif old_summary[pid]["code"] != new_summary[pid]["code"]:
            updated.append({
                "id": pid,
                "name": new_summary[pid]["name"],
                "from": old_summary[pid]["version"],
                "to": new_summary[pid]["version"],
            })
    for pid in sorted(old_summary):
        if pid not in new_summary:
            removed.append({"id": pid, "name": old_summary[pid]["name"], "version": old_summary[pid]["version"]})
    return added, removed, updated


def sync(source, messages):
    base = source["base"].rstrip("/")
    directory = source["dir"]
    os.makedirs(directory, exist_ok=True)
    index_path = os.path.join(directory, "index-v2.json")
    lite_path = os.path.join(directory, "index-lite-v2.json")
    state_path = os.path.join(directory, "state.json")
    changes_path = os.path.join(directory, "changes.json")
    state = read_json(state_path, {})

    entry = json.loads(fetch(base + "/entry.json").decode("utf-8"))
    index_info = entry.get("index") or {}
    expected = index_info.get("sha256")
    index_name = index_info.get("name") or "/index-v2.json"
    timestamp = entry.get("timestamp", 0)
    if expected and state.get("sourceSha256") == expected and os.path.exists(index_path) and os.path.exists(lite_path):
        log("%s: unchanged" % source["name"])
        return False

    raw = fetch(base + index_name)
    digest = hashlib.sha256(raw).hexdigest()
    if expected and digest != expected:
        raise RuntimeError("checksum mismatch for %s" % source["name"])
    data = json.loads(raw.decode("utf-8"))
    del raw

    packages = {}
    for pid, package in (data.get("packages") or {}).items():
        if not isinstance(package, dict):
            continue
        trimmed = trim_package(package, base, pid, source.get("packageUrl"))
        if trimmed is not None:
            packages[pid] = trimmed
    repo = trim_repo(data.get("repo") or {}, source, base, timestamp)
    del data

    old = read_json(index_path, None)
    old_packages = (old or {}).get("packages") or {}
    if old_packages and len(packages) < len(old_packages) * MIN_KEEP_RATIO:
        raise RuntimeError("%s dropped from %d to %d apps, refusing to overwrite" % (source["name"], len(old_packages), len(packages)))
    old_summary = {pid: summarize(package) for pid, package in old_packages.items()}
    new_summary = {pid: summarize(package) for pid, package in packages.items()}
    added, removed, updated = diff(old_summary, new_summary)
    first_run = not old_packages

    output_hash, output_size = write_index(index_path, repo, packages)
    lite_hash, lite_size = write_index(lite_path, repo, {pid: trim_lite(package) for pid, package in packages.items()})

    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    changes = read_json(changes_path, {"source": source["name"], "entries": []})
    entries = changes.get("entries") or []
    if first_run:
        entries.insert(0, {"time": now, "initial": True, "counts": {"added": len(new_summary), "removed": 0, "updated": 0}})
    elif added or removed or updated:
        entries.insert(0, {
            "time": now,
            "timestamp": timestamp,
            "counts": {"added": len(added), "removed": len(removed), "updated": len(updated)},
            "added": added[:MAX_LIST],
            "removed": removed[:MAX_LIST],
            "updated": updated[:MAX_LIST],
        })
    changes = {"source": source["name"], "entries": entries[:MAX_RUNS]}
    with open(changes_path, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(changes, handle, ensure_ascii=False, indent=1)
        handle.write("\n")

    new_state = {
        "source": source["name"],
        "sourceTimestamp": timestamp,
        "sourceSha256": expected or digest,
        "packages": len(packages),
        "sha256": output_hash,
        "size": output_size,
        "lite": {"name": "index-lite-v2.json", "sha256": lite_hash, "size": lite_size},
        "updated": now,
    }
    with open(state_path, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(new_state, handle, indent=1)
        handle.write("\n")

    if first_run:
        messages.append("%s: initial mirror of %d apps" % (source["name"], len(packages)))
    else:
        messages.append("%s: +%d -%d ~%d (%d apps)" % (source["name"], len(added), len(removed), len(updated), len(packages)))
    log(messages[-1])
    return True


def load_sources():
    path = os.environ.get("LUMEN_MIRROR_CONFIG")
    if path:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    return DEFAULT_SOURCES


def main():
    messages = []
    failures = 0
    sources = load_sources()
    for source in sources:
        try:
            sync(source, messages)
        except Exception as error:
            failures += 1
            warn("%s failed: %s" % (source["name"], error))
    if messages:
        with open(COMMIT_MESSAGE_FILE, "w", encoding="utf-8") as handle:
            handle.write("Update mirrored indexes\n\n" + "\n".join(messages) + "\n")
    elif os.path.exists(COMMIT_MESSAGE_FILE):
        os.remove(COMMIT_MESSAGE_FILE)
    if failures == len(sources):
        sys.exit(1)


if __name__ == "__main__":
    main()
