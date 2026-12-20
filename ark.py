#!/usr/bin/env python3
"""ark.py - build an offline knowledge drive. Python 3.9+, standard library only.

  python3 ark.py /mnt/ark --dry-run              list files and sizes first
  python3 ark.py /mnt/ark                        download everything
  python3 ark.py /mnt/ark --only survival,maps   some groups only
  python3 ark.py /mnt/ark --verify               re-check files already on the drive

Safe to re-run any time (interruptions resume; updates are detected):
  - A manifest (.ark-manifest.json) records what is on the drive.
  - Newer Kiwix/model/map files are downloaded and verified FIRST; only then is
    the old version moved to _superseded/ (or deleted with --delete-old).
  - The Protomaps planet is refreshed only if older than 90 days (--refresh-maps
    forces it). Run --dry-run to see NEW / UPDATE / current for every file.
Format the drive as exFAT or ext4 (FAT32 cannot hold these files).
"""
import argparse, hashlib, json, os, re, shutil, sys, time, urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote, unquote

UA = {"User-Agent": "ark-builder/1.0 (personal offline archive)"}
KIWIX = "https://download.kiwix.org/zim"

# (group, folder on kiwix, filename pattern). Group 1 of the pattern is the date.
ZIMS = [
    ("survival", "wikipedia", r"wikipedia_en_medicine_maxi_(\d{4}-\d\d)\.zim"),
    ("survival", "ifixit", r"ifixit_en_all_(\d{4}-\d\d)\.zim"),
    ("reference", "wikipedia", r"wikipedia_en_all_maxi_(\d{4}-\d\d)\.zim"),
    ("reference", "wikipedia", r"wikipedia_es_all_maxi_(\d{4}-\d\d)\.zim"),
    ("reference", "wiktionary", r"wiktionary_en_all_(?:maxi|nopic)_(\d{4}-\d\d)\.zim"),
    ("reference", "wiktionary", r"wiktionary_es_all_(?:maxi|nopic)_(\d{4}-\d\d)\.zim"),
    ("reference", "stack_exchange", r"stackoverflow\.com_en_all_(\d{4}-\d\d)\.zim"),
    ("books", "gutenberg", r"gutenberg_en_all_(\d{4}-\d\d)\.zim"),
    ("books", "gutenberg", r"gutenberg_es_all_(\d{4}-\d\d)\.zim"),
] + [("books", "libretexts", rf"libretexts\.org_en_{s}_(\d{{4}}-\d\d)\.zim")
     for s in ("bio", "chem", "eng", "geo", "human", "math", "med", "phys")]

RELEASE = "https://download.kiwix.org/release"
# Readers: (folder under /release, [patterns tried in order]); group 1 = version if present.
READERS = [
    ("kiwix-tools", [rf"kiwix-tools_{p}-(\d+\.\d+\.\d+)\.{e}"])
    for p, e in (("linux-x86_64", r"tar\.gz"), ("macos-x86_64", r"tar\.gz"),
                 ("macos-arm64", r"tar\.gz"), ("win-x86_64", "zip"))
] + [
    ("kiwix-desktop", [r"kiwix-desktop_x86_64_(\d+\.\d+\.\d+)\.appimage", r"kiwix-desktop_x86_64\.appimage"]),
    ("kiwix-desktop", [r"kiwix-desktop_windows_x64_(\d+\.\d+\.\d+)\.zip"]),
]

# Programming docs: (label, [(kiwix folder, filename pattern), ...]); first alternative that resolves wins.
# DevDocs names are not verified; the version part is matched loosely on purpose.
DOCS = [
    ("Python", [("devdocs", r"devdocs_en_python[-_.\d]*_(\d{4}-\d\d)\.zim"),
                ("zimit", r"docs\.python\.org_en_(\d{4}-\d\d)\.zim")]),
    ("C", [("devdocs", r"devdocs_en_c_(\d{4}-\d\d)\.zim")]),
    ("PHP", [("devdocs", r"devdocs_en_php_(\d{4}-\d\d)\.zim"),
             ("zimit", r"php\.net_en_all_(\d{4}-\d\d)\.zim")]),
    ("HTTP", [("devdocs", r"devdocs_en_http_(\d{4}-\d\d)\.zim")]),
]

# (Hugging Face repo, filename pattern)
MODELS = [
    ("Qwen/Qwen3-4B-GGUF", r".*Q4_K_M\.gguf"),
    ("lmstudio-community/Qwen4-35B-A3B-GGUF", r"(?!mmproj).*Q4_K_M.*\.gguf"),
    ("ggml-org/gpt-oss-120b-GGUF", r".*\.gguf"),
]

def open_url(url, headers=None, method="GET"):
    req = urllib.request.Request(url, headers={**UA, **(headers or {})}, method=method)
    return urllib.request.urlopen(req, timeout=60)

def text(url):
    with open_url(url) as r:
        return r.read().decode("utf-8", "replace")

def size_of(url):
    try:
        with open_url(url, method="HEAD") as r:
            return int(r.headers.get("Content-Length") or 0)
    except Exception:
        return 0

MANIFEST = ".ark-manifest.json"
MAP_MAX_AGE_DAYS = 90
LLAMA_MAX_AGE_DAYS = 120
LLAMA_API = "https://api.github.com/repos/ggml-org/llama.cpp/releases?per_page=10"   # newest first
# Prebuilt llama.cpp (CPU builds; no compiler needed). Names follow the project's release workflow.
LLAMA_ASSETS = {   # label: (slot token, filename pattern)
    "Linux x64": ("ubuntu", r"llama-b\d+-bin-ubuntu(?:-cpu)?-x64\.(?:tar\.gz|zip)"),
    "macOS Apple Silicon": ("macos-arm64", r"llama-b\d+-bin-macos-arm64\.(?:tar\.gz|zip)"),
    "macOS Intel": ("macos-x64", r"llama-b\d+-bin-macos-x64\.(?:tar\.gz|zip)"),
    "Windows x64": ("win", r"llama-b\d+-bin-win-cpu-x64\.zip"),
}
_llama_release = {}

def slot_of(name):
    """Stable identity of a file across versions: the name without its date."""
    return re.sub(r"[_-]\d{4}-\d\d(?=\.|$)", "", name)

def item(group, url, name=None, algo=None, digest=None, size=None, slot=None):
    name = name or unquote(url.rsplit("/", 1)[-1])
    return dict(group=group, url=url, name=name, slot=slot or slot_of(name), algo=algo,
                digest=digest, size=size_of(url) if size is None else size)

_listings = {}
def listing_of(url):
    """Fetch a folder listing once per run; the big Kiwix folders take a while."""
    if url not in _listings:
        print(f"    fetching folder listing {url} (large folders can take a minute) ...", flush=True)
        _listings[url] = text(url)
    return _listings[url]

def kiwix(group, folder, pattern):
    listing = listing_of(f"{KIWIX}/{folder}/")
    found = [(m.group(1), unquote(h)) for h in re.findall(r'href="([^"]+)"', listing)
             if (m := re.fullmatch(pattern, unquote(h)))]
    if not found:
        raise LookupError(f"nothing matches {pattern}")
    name = max(found, key=lambda f: (f[0], [int(n) for n in re.findall(r"\d+", f[1])]))[1]
    url = f"{KIWIX}/{folder}/{quote(name)}"
    return [item(group, url, algo="sha256", digest=text(url + ".sha256").split()[0])]

def release(group, folder, patterns):
    base = f"{RELEASE}/{folder}/"
    listing = listing_of(base)
    for pattern in patterns:
        found = [(tuple(int(n) for n in m.group(1).split(".")) if m.lastindex else (0,), unquote(h))
                 for h in re.findall(r'href="([^"]+)"', listing) if (m := re.fullmatch(pattern, unquote(h)))]
        if found:
            name = max(found)[1]
            url = base + quote(name)
            algo = digest = None
            for a, n in (("sha256", 64), ("md5", 32)):       # use a checksum file if one exists
                try:
                    d = text(f"{url}.{a}").split()[0]
                    if re.fullmatch(rf"[0-9a-fA-F]{{{n}}}", d):
                        algo, digest = a, d
                        break
                except Exception:
                    pass
            slot = re.sub(r"[_-]\d+(?:\.\d+)+(?=\.|-|$)", "", name)    # same slot across versions
            return [item(group, url, name=name, algo=algo, digest=digest, slot=slot)]
    raise LookupError(f"{folder}: nothing matches {patterns}")

def llama_bin(label, manifest):
    token, pattern = LLAMA_ASSETS[label]
    old = [e for k, e in manifest.items() if k.startswith("llama-bin-" + token)]
    if LLAMA_MAX_AGE_DAYS and any(
            (datetime.now(timezone.utc) - datetime.fromisoformat(e["fetched"])).days < LLAMA_MAX_AGE_DAYS for e in old):
        return []                                  # fresh enough; releases appear almost daily
    if "r" not in _llama_release:
        _llama_release["r"] = json.loads(text(LLAMA_API))
    releases = _llama_release["r"]
    if isinstance(releases, dict):                 # GitHub answers errors (e.g. rate limit) as an object
        raise LookupError(f"GitHub API said: {releases.get('message', releases)}")
    # The newest release is often still being built and has no files yet, so scan several.
    for rel in releases:
        for a in rel.get("assets", []):
            if re.fullmatch(pattern, a["name"]):
                digest = (a.get("digest") or "").removeprefix("sha256:") or None
                return [item("readers", a["browser_download_url"], name=a["name"], size=a["size"],
                             algo="sha256" if digest else None, digest=digest,
                             slot=re.sub(r"-b\d+-", "-", a["name"]))]
    seen = [a["name"] for rel in releases[:2] for a in rel.get("assets", [])][:12]
    raise LookupError(f"no llama.cpp asset for {label} in the last {len(releases)} releases; "
                      f"file names seen: {seen or 'none (releases had no files)'}")

def first_of(group, label, alternatives):
    errs = []
    for folder, pattern in alternatives:
        try:
            return kiwix(group, folder, pattern)
        except Exception as e:
            errs.append(f"{folder}: {e}")
    raise LookupError(f"{label} docs not found ({'; '.join(errs)})")

def huggingface(repo, pattern):
    tree = json.loads(text(f"https://huggingface.co/api/models/{repo}/tree/main?recursive=true"))
    out = [item("models", f"https://huggingface.co/{repo}/resolve/main/{quote(f['path'])}",
                algo="sha256", digest=f["lfs"]["oid"], size=f["size"],
                slot=f"{repo}/{f['path']}")
           for f in tree if "lfs" in f and re.fullmatch(pattern, f["path"].rsplit("/", 1)[-1])]
    if not out:
        raise LookupError(f"no file in {repo} matches {pattern}")
    return out

def protomaps(manifest):
    old = manifest.get("protomaps-planet")
    if old and MAP_MAX_AGE_DAYS:
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(old["fetched"])).days
        if age < MAP_MAX_AGE_DAYS:
            print(f"(Protomaps planet is {age} days old; skipping. --refresh-maps to force.)")
            return []
    for back in range(1, 15):
        d = f"{date.today() - timedelta(back):%Y%m%d}"
        url = f"https://build.protomaps.com/{d}.pmtiles"
        if (n := size_of(url)):
            return [item("maps", url, name=f"protomaps-planet-{d}.pmtiles", size=n,
                         slot="protomaps-planet")]   # no published checksum used here
    raise LookupError("no recent Protomaps build found")

def with_md5(group, url):
    return [item(group, url, algo="md5", digest=text(url + ".md5").split()[0])]

def debian():
    base = "https://cdimage.debian.org/debian-cd/current/amd64/iso-dvd/"
    for line in text(base + "SHA256SUMS").splitlines():
        digest, name = line.split()
        if name.endswith("-amd64-DVD-1.iso"):
            return [item("software", base + name, algo="sha256", digest=digest, slot="debian-dvd-1")]
    raise LookupError("Debian DVD not listed")

def llama_source():
    tag = json.loads(text("https://api.github.com/repos/ggml-org/llama.cpp/releases/latest"))["tag_name"]
    url = f"https://github.com/ggml-org/llama.cpp/archive/refs/tags/{tag}.tar.gz"
    return [item("software", url, name=f"llama.cpp-{tag}.tar.gz", slot="llama.cpp")]

def _stem(p):
    return re.split(r"[-_]\(", p)[0].replace("\\", "")

def plan(groups, manifest):
    jobs = [("readers", f"Kiwix {f}: {_stem(p[0])}", lambda f=f, p=p: release("readers", f, p)) for f, p in READERS]
    jobs += [("readers", f"llama.cpp prebuilt: {l}", lambda l=l: llama_bin(l, manifest)) for l in LLAMA_ASSETS]
    jobs += [(g, f"{f}: {_stem(p)}", lambda g=g, f=f, p=p: kiwix(g, f, p)) for g, f, p in ZIMS]
    jobs += [("reference", f"{l} documentation", lambda l=l, a=a: first_of("reference", l, a)) for l, a in DOCS]
    jobs += [("models", f"model {r}", lambda r=r, p=p: huggingface(r, p)) for r, p in MODELS]
    jobs += [("maps", "Protomaps world map", lambda: protomaps(manifest)),
             ("maps", "OpenStreetMap planet", lambda: with_md5("maps", "https://planet.openstreetmap.org/pbf/planet-latest.osm.pbf")),
             ("maps", "Spain map extract", lambda: with_md5("maps", "https://download.geofabrik.de/europe/spain-latest.osm.pbf")),
             ("software", "Debian installer DVD", debian), ("software", "llama.cpp source", llama_source)]
    jobs = [j for j in jobs if j[0] in groups]
    items, errors = [], []
    for n, (group, label, job) in enumerate(jobs, 1):
        print(f"[{n}/{len(jobs)}] {label} ...", flush=True)
        try:
            got = job()
            items += got
            for i in got:
                print(f"    -> {i['name']}  ({i['size']/1e9:.2f} GB)", flush=True)
            if not got:
                print("    -> nothing to do (recent enough)", flush=True)
        except Exception as e:
            errors.append(f"[{group}] {label}: {e}")
            print(f"    -> COULD NOT RESOLVE: {e}", flush=True)
    return items, errors

_hashes = {}
def file_hash(path, algo, show=False):
    st = os.stat(path)
    key = (str(path), algo, st.st_size, st.st_mtime_ns)
    if key not in _hashes:                 # hash each unchanged file once per run
        _hashes[key] = _file_hash(path, algo, show)
    return _hashes[key]

def _file_hash(path, algo, show=False):
    h = hashlib.new(algo)
    total = os.path.getsize(path)
    show = show and total > (256 << 20)
    if show:
        print(f"  hashing {Path(path).name} ({total/1e9:.1f} GB) ...", flush=True)
    done, last = 0, -1
    with open(path, "rb") as f:
        while chunk := f.read(8 << 20):
            h.update(chunk)
            done += len(chunk)
            if show and done * 10 // total != last:
                last = done * 10 // total
                print(f"\r  hashing {Path(path).name}: {last*10}%", end="", flush=True)
    if show:
        print(f"\r  hashing {Path(path).name}: done      ", flush=True)
    return h.hexdigest()

def load_manifest(root):
    p = root / MANIFEST
    return json.loads(p.read_text()) if p.exists() else {}

def save_manifest(root, m):
    tmp = root / (MANIFEST + ".tmp")
    tmp.write_text(json.dumps(m, indent=1, sort_keys=True))
    os.replace(tmp, root / MANIFEST)
    # plain `sha256sum -c SHA256SUMS` also works, from inside the drive's root
    (root / "SHA256SUMS").write_text("".join(
        f"{e['sha256']}  {e['group']}/{e['name']}\n" for e in sorted(m.values(), key=lambda e: e["name"])))

def status(it, m, root):
    e, path = m.get(it["slot"]), root / it["group"] / it["name"]
    if e and e["name"] == it["name"] and path.exists() and (not it["digest"] or e["digest"] == it["digest"]):
        return "current"
    if e:
        return "update"
    if path.exists() and it["digest"]:
        got = file_hash(path, it["algo"], show=True)
        if got == it["digest"].lower():
            print("  checksum matches the publisher's: can be adopted without downloading", flush=True)
            return "adopt"
        print(f"  checksum DOES NOT match the publisher's ({it['algo']}):\n"
              f"    file      {got}\n    published {it['digest'].lower()}\n"
              f"    the file is probably incomplete or corrupt; it will be downloaded again", flush=True)
        return "mismatch"
    if path.exists():
        print("  file exists but the publisher gives no checksum, so it cannot be verified; it will be downloaded again", flush=True)
    return "new"

def download(it, root, tries=8):
    """Download, verify, and move into place. Returns the file's sha256."""
    dest = root / it["group"] / it["name"]
    part = dest.with_name(dest.name + ".part")
    dest.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(tries):
        have = part.stat().st_size if part.exists() else 0
        if it["size"] and have == it["size"]:
            break
        try:
            with open_url(it["url"], {"Range": f"bytes={have}-"} if have else None) as r:
                mode = "ab" if have and r.status == 206 else "wb"
                done = have if mode == "ab" else 0
                with open(part, mode) as f:
                    while chunk := r.read(4 << 20):
                        f.write(chunk)
                        done += len(chunk)
                        print(f"\r  {done/1e9:8.2f} / {it['size']/1e9:.2f} GB", end="", flush=True)
            print()
            if not it["size"] or part.stat().st_size >= it["size"]:
                break
        except HTTPError as e:
            if e.code == 416:
                break
            print(f"\n  {e}; retrying")
        except OSError as e:
            print(f"\n  {e}; retrying")
        time.sleep(min(60, 2 ** attempt))
    else:
        raise IOError("gave up; run again to resume")
    if it["size"] and part.stat().st_size != it["size"]:
        raise IOError("size mismatch; run again")
    print("  verifying...")
    sha = file_hash(part, "sha256", show=True)
    if it["digest"]:
        got = sha if it["algo"] == "sha256" else file_hash(part, it["algo"], show=True)
        if got != it["digest"].lower():
            part.unlink()
            raise IOError("CHECKSUM FAILED, file deleted; run again")
    else:
        print("  note: no publisher checksum, recording a local one only")
    os.replace(part, dest)          # replaces an older file of the same name atomically
    return sha

def retire(old, new_it, root, delete_old):
    """Remove the superseded version, only ever after the new one is verified."""
    if old["name"] == new_it["name"] and old["group"] == new_it["group"]:
        return
    p = root / old["group"] / old["name"]
    if not p.exists():
        return
    if delete_old:
        p.unlink()
        print(f"  deleted old version {old['name']}")
    else:
        keep = root / "_superseded" / old["group"]
        keep.mkdir(parents=True, exist_ok=True)
        shutil.move(str(p), str(keep / old["name"]))
        print(f"  old version moved to _superseded/ ({old['name']}); delete when happy")

def sync(items, root, delete_old=False):
    m, errors = load_manifest(root), []
    for it in items:
        st = status(it, m, root)
        if st == "current":
            continue
        print(f"\n[{ {'adopt': 'ADOPTING', 'mismatch': 'REPLACING BAD FILE'}.get(st, st.upper()) }] {it['name']}")
        try:
            old = m.get(it["slot"])
            sha = file_hash(root / it["group"] / it["name"], "sha256", show=True) if st == "adopt" else download(it, root)
            if st == "adopt":
                print("  adopted: recorded in the drive's manifest, nothing downloaded", flush=True)
            m[it["slot"]] = dict(group=it["group"], name=it["name"], digest=it["digest"], sha256=sha,
                                 size=it["size"], fetched=datetime.now(timezone.utc).isoformat())
            save_manifest(root, m)
            if old:
                retire(old, it, root, delete_old)
        except Exception as e:
            errors.append(f"{it['name']}: {e}")
            print("  FAILED:", e)
    return errors


START_SH = r"""#!/bin/sh
# Starts the offline library at http://localhost:8080 (Linux and macOS).
D="$(cd "$(dirname "$0")" && pwd)"
if command -v kiwix-serve >/dev/null 2>&1; then
  KS=kiwix-serve
else
  case "$(uname -s)-$(uname -m)" in
    Linux-x86_64) P=linux-x86_64 ;;
    Darwin-arm64) P=macos-arm64 ;;
    Darwin-x86_64) P=macos-x86_64 ;;
    *) echo "No bundled kiwix-serve for this system; see readers/"; exit 1 ;;
  esac
  F=$(ls "$D"/readers/kiwix-tools_"$P"-*.tar.gz 2>/dev/null | tail -n 1)
  [ -n "$F" ] || { echo "No kiwix-tools_$P archive in readers/"; exit 1; }
  T="${TMPDIR:-/tmp}/ark-kiwix"; mkdir -p "$T"; tar -xzf "$F" -C "$T"
  KS=$(find "$T" -name kiwix-serve -type f | head -n 1)
  chmod +x "$KS"
fi
echo "Open http://localhost:8080 in a browser (Ctrl+C to stop)"
find "$D" -name '*.zim' -not -path '*/_superseded/*' -print0 | xargs -0 "$KS" --port=8080
"""

START_BAT = r"""@echo off
setlocal enabledelayedexpansion
set "D=%~dp0"
set "T=%TEMP%\ark-kiwix"
set "KS="
for /f "delims=" %%e in ('dir /s /b "%T%\kiwix-serve.exe" 2^>nul') do set "KS=%%e"
if not defined KS (
  set "Z="
  for %%z in ("%D%readers\kiwix-tools_win-x86_64-*.zip") do set "Z=%%z"
  if not defined Z ( echo No kiwix-tools zip in readers\ & pause & exit /b 1 )
  mkdir "%T%" 2>nul
  tar -xf "!Z!" -C "%T%"
  for /f "delims=" %%e in ('dir /s /b "%T%\kiwix-serve.exe"') do set "KS=%%e"
)
set "LIST="
for /r "%D%" %%f in (*.zim) do (
  echo %%f | find "_superseded" >nul || set LIST=!LIST! "%%f"
)
start "" http://localhost:8080
"!KS!" --port=8080 !LIST!
"""

README = """OFFLINE LIBRARY - START HERE

1. Linux/macOS: run start.sh.  Windows: double-click start.bat.
2. Open http://localhost:8080 in any browser. Phones/laptops on the same Wi-Fi
   can use http://<this computer's IP>:8080.
3. No server? Install the app in readers/ (Windows zip, Linux .appimage) and open
   the .zim files in reference/, books/, survival/.
4. Maps (maps/), language models (models/) and installers (software/) need
   their own programs; see notes kept alongside them.
5. Ask the library questions with a local model: start llama-server from the llama.cpp
   program in readers/ (llama-server -m models/<file>.gguf --port 8081), keep start.sh
   running, then: python3 askzim.py "your question".
6. Check the drive is intact: python3 ark.py <drive> --verify
"""

def write_extras(root):
    for name, body in (("start.sh", START_SH), ("start.bat", START_BAT), ("README.txt", README)):
        p = root / name
        if not p.exists():
            out = body.replace("\n", "\r\n") if name == "start.bat" else body
            with open(p, "w", newline="") as f:
                f.write(out)
            if name == "start.sh":
                p.chmod(0o755)

def verify(root):
    m, bad = load_manifest(root), 0
    for e in sorted(m.values(), key=lambda e: e["name"]):
        p = root / e["group"] / e["name"]
        print(f"checking {e['group']}/{e['name']} ...", flush=True)
        ok = p.exists() and file_hash(p, "sha256", show=True) == e["sha256"]
        bad += not ok
        print("OK  " if ok else "BAD ", f"{e['group']}/{e['name']}")
    return 1 if bad else 0

def main():
    global MAP_MAX_AGE_DAYS, LLAMA_MAX_AGE_DAYS
    groups = ["readers", "survival", "reference", "books", "maps", "software", "models"]
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("dest", type=Path)
    ap.add_argument("--only", default=",".join(groups))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--verify", action="store_true")
    ap.add_argument("--delete-old", action="store_true", help="delete superseded files instead of moving them")
    ap.add_argument("--refresh-llama", action="store_true", help="re-download llama.cpp even if under 120 days old")
    ap.add_argument("--refresh-maps", action="store_true", help="refresh the planet map even if under 90 days old")
    a = ap.parse_args()
    if a.verify:
        return verify(a.dest)
    chosen = a.only.split(",")
    if set(chosen) - set(groups):
        ap.error("groups are: " + ", ".join(groups))
    if a.refresh_maps:
        MAP_MAX_AGE_DAYS = 0
    if a.refresh_llama:
        LLAMA_MAX_AGE_DAYS = 0
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except AttributeError:
        pass
    a.dest.mkdir(parents=True, exist_ok=True)
    m = load_manifest(a.dest)
    print(f"Drive: {a.dest}  ({len(m)} files recorded)")
    print("Step 1 of 3: finding the newest version of each file (contacts several websites; a few minutes) ...")
    items, errors = plan(chosen, m)
    print(f"\nStep 2 of 3: comparing with what is on the drive (hashing files only if they are unrecorded) ...")
    items.sort(key=lambda i: groups.index(i["group"]))   # most important first
    todo = 0
    for i in items:
        st = status(i, m, a.dest)
        if st in ("new", "update", "mismatch"):
            todo += i["size"]
        word = {"adopt": "ADOPT", "mismatch": "BADFILE"}.get(st, st.upper())
        print(f"{word:8} {i['group']:10} {i['size']/1e9:8.2f} GB  {i['name']}"
              + {"adopt": "   <- already on the drive, checksum OK, will be recorded (no download)",
                 "mismatch": "   <- on the drive but checksum differs, will be downloaded again"}.get(st, ""))
    print("\nStep 3 of 3: " + ("summary (dry run, nothing will be downloaded)" if a.dry_run else "downloading"))
    free = shutil.disk_usage(a.dest).free
    print(f"\nTo download: {todo/1e9:.0f} GB. Free: {free/1e9:.0f} GB."
          + ("" if a.delete_old else " (Old versions are kept in _superseded/ and use space until you delete them.)"))
    for e in errors:
        print("COULD NOT RESOLVE", e)
    if a.dry_run:
        return 1 if errors else 0
    if todo > free:
        print("Not enough space; use --only, or --delete-old, or clear _superseded/.")
        return 1
    errors += sync(items, a.dest, a.delete_old)
    write_extras(a.dest)
    print("\nFinished." if not errors else "\nProblems:\n" + "\n".join(errors))
    return 1 if errors else 0

if __name__ == "__main__":
    sys.exit(main())
