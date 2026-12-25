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
  - The world map: run start-maps.sh / start-maps.bat (needs rclone from the
    software group), then open http://localhost:8090/viewer/index.html.
Format the drive as exFAT or ext4 (FAT32 cannot hold these files).
"""
import argparse, base64, hashlib, json, os, re, shutil, sys, tarfile, time, urllib.request, zipfile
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

NPM = "https://registry.npmjs.org"
VIEWER_NPM = ["maplibre-gl", "pmtiles", "@protomaps/basemaps"]   # map drawing, .pmtiles reading, map style

def npm_pkg(pkg):
    """A JavaScript library for the offline map viewer, checked against npm's SHA-512."""
    d = json.loads(text(f"{NPM}/{pkg}/latest"))
    algo, _, b64 = d["dist"].get("integrity", "").partition("-")
    if algo != "sha512":
        raise LookupError(f"npm gives no SHA-512 for {pkg}")
    short = pkg.rsplit("/", 1)[-1]
    return [item("maps", d["dist"]["tarball"], name=f"viewer-{short}-{d['version']}.tgz",
                 algo="sha512", digest=base64.b64decode(b64).hex(), slot=f"viewer-{short}")]

def map_assets():
    """Fonts and icons for the map style (no published checksum; fetched once)."""
    return [item("maps", "https://codeload.github.com/protomaps/basemaps-assets/zip/refs/heads/main",
                 name="viewer-basemaps-assets.zip", slot="viewer-basemaps-assets")]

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

RCLONE = "https://downloads.rclone.org"
RCLONE_PLATFORMS = [("Linux x64", "linux-amd64"), ("macOS Apple Silicon", "osx-arm64"),
                    ("macOS Intel", "osx-amd64"), ("Windows x64", "windows-amd64")]

def rclone_bin(label, suffix):
    """rclone for one platform; the checksum comes from the release's SHA256SUMS."""
    version = text(f"{RCLONE}/version.txt").split()[-1]            # "rclone v1.xx.y"
    if not re.fullmatch(r"v\d+\.\d+\.\d+", version):
        raise LookupError(f"unexpected rclone version string: {version!r}")
    name = f"rclone-{version}-{suffix}.zip"
    digest = None
    for line in text(f"{RCLONE}/{version}/SHA256SUMS").splitlines():   # PGP-clearsigned file
        parts = line.split()
        if len(parts) == 2 and parts[1] == name and re.fullmatch(r"[0-9a-f]{64}", parts[0]):
            digest = parts[0]
    if not digest:
        raise LookupError(f"{name} not listed in {version}/SHA256SUMS")
    return [item("software", f"{RCLONE}/{version}/{name}", algo="sha256", digest=digest, slot=f"rclone-{suffix}")]

TOR = "https://dist.torproject.org/torbrowser"

def tor_browser():
    """Tor Browser for Linux x86_64: newest stable folder whose checksum file lists it."""
    listing = text(TOR + "/")
    versions = sorted({tuple(int(n) for n in v.split(".")): v
                       for v in re.findall(r'href="(\d+(?:\.\d+)+)/"', listing)}.items(), reverse=True)
    if not versions:
        raise LookupError("no stable Tor Browser version folders found")
    tried = []
    for _, v in versions[:4]:                                      # newest may still be uploading
        name = f"tor-browser-linux-x86_64-{v}.tar.xz"
        for sums in ("sha256sums-signed-build.txt", "sha256sums-unsigned-build.txt"):
            try:
                for line in text(f"{TOR}/{v}/{sums}").splitlines():
                    parts = line.split()
                    if len(parts) == 2 and parts[1] == name and re.fullmatch(r"[0-9a-f]{64}", parts[0]):
                        return [item("software", f"{TOR}/{v}/{name}", algo="sha256", digest=parts[0],
                                     slot="tor-browser-linux-x86_64")]
            except Exception:
                pass
        tried.append(v)
    raise LookupError(f"no checksum for Tor Browser Linux in versions {', '.join(tried)}")

VBOX = "https://download.virtualbox.org/virtualbox"
VBOX_DEBIAN = "trixie"      # Debian 13, the release of the Debian DVD on this drive

def virtualbox_debian():
    """VirtualBox .deb for Debian, checked against the release's SHA256SUMS."""
    v = text(f"{VBOX}/LATEST.TXT").strip()
    if not re.fullmatch(r"\d+\.\d+\.\d+", v):
        raise LookupError(f"unexpected VirtualBox version: {v!r}")
    pat = rf"virtualbox-\d+\.\d+_{re.escape(v)}-\d+~Debian~{VBOX_DEBIAN}_amd64\.deb"
    for line in text(f"{VBOX}/{v}/SHA256SUMS").splitlines():
        parts = line.split()
        if len(parts) == 2 and re.fullmatch(pat, parts[1].lstrip("*")) and re.fullmatch(r"[0-9a-f]{64}", parts[0]):
            name = parts[1].lstrip("*")
            return [item("software", f"{VBOX}/{v}/{name}", algo="sha256", digest=parts[0],
                         slot=f"virtualbox-debian-{VBOX_DEBIAN}")]
    raise LookupError(f"no Debian {VBOX_DEBIAN} package listed in VirtualBox {v} SHA256SUMS")

KALI = "https://cdimage.kali.org/current/"   # redirects to the current release folder

def kali_everything():
    """Kali "installer everything" (offline install, >9 GB). Kali publishes it by BitTorrent
    only, so the script fetches the .torrent and adopts the ISO once a torrent client has
    put it in software/."""
    with open_url(KALI) as r:
        base, listing = r.geturl(), r.read().decode("utf-8", "replace")
    if not base.endswith("/"):
        base += "/"
    hrefs = {unquote(h.rsplit("/", 1)[-1]) for h in re.findall(r'href="([^"]+)"', listing)}
    torrents = sorted(h for h in hrefs if re.fullmatch(r"kali-linux-[\d.]+-installer-everything-amd64\.iso\.torrent", h))
    if not torrents:
        raise LookupError(f"no installer-everything torrent in {base}")
    tor = torrents[-1]
    iso = tor.removesuffix(".torrent")
    digest = None
    sums = ["SHA256SUMS"] + sorted(h for h in hrefs if h.startswith(iso) and h.endswith("sha256sum"))
    for f in sums:                                   # SHA256SUMS, or the torrent's .txt.sha256sum
        try:
            for line in text(base + quote(f)).splitlines():
                parts = line.split()
                if len(parts) >= 2 and parts[-1].lstrip("*") == iso and re.fullmatch(r"[0-9a-f]{64}", parts[0]):
                    digest = parts[0]
        except Exception:
            pass
        if digest:
            break
    if not digest:
        raise LookupError(f"no published SHA-256 for {iso}")
    return [item("software", base + quote(tor), name=tor, slot="kali-everything-torrent"),
            dict(item("software", base + quote(iso), name=iso, algo="sha256", digest=digest,
                      slot="kali-everything-iso", size=0), torrent=base + quote(tor))]

def _stem(p):
    return re.split(r"[-_]\(", p)[0].replace("\\", "")

def plan(groups, manifest):
    jobs = [("readers", f"Kiwix {f}: {_stem(p[0])}", lambda f=f, p=p: release("readers", f, p)) for f, p in READERS]
    jobs += [("readers", f"llama.cpp prebuilt: {l}", lambda l=l: llama_bin(l, manifest)) for l in LLAMA_ASSETS]
    jobs += [(g, f"{f}: {_stem(p)}", lambda g=g, f=f, p=p: kiwix(g, f, p)) for g, f, p in ZIMS]
    jobs += [("reference", f"{l} documentation", lambda l=l, a=a: first_of("reference", l, a)) for l, a in DOCS]
    jobs += [("models", f"model {r}", lambda r=r, p=p: huggingface(r, p)) for r, p in MODELS]
    jobs += [("maps", "Protomaps world map", lambda: protomaps(manifest)),
             *[("maps", f"map viewer library: {p}", lambda p=p: npm_pkg(p)) for p in VIEWER_NPM],
             ("maps", "map viewer fonts and icons", map_assets),
             ("software", "Debian installer DVD", debian), ("software", "llama.cpp source", llama_source)]
    jobs += [("software", f"rclone: {l}", lambda l=l, x=x: rclone_bin(l, x)) for l, x in RCLONE_PLATFORMS]
    jobs += [("software", "Tor Browser (Linux x86_64)", tor_browser),
             ("software", f"VirtualBox (Debian {VBOX_DEBIAN})", virtualbox_debian),
             ("software", "Kali Linux installer everything (torrent)", kali_everything)]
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
    key = (str(path), st.st_size, st.st_mtime_ns)
    if algo not in _hashes.get(key, {}):   # hash each unchanged file once per run
        # one pass computes the publisher's algorithm and SHA-256 together
        _hashes.setdefault(key, {}).update(_file_hash(path, {algo, "sha256"}, show))
    return _hashes[key][algo]

def _file_hash(path, algos, show=False):
    hs = {a: hashlib.new(a) for a in algos}
    total = os.path.getsize(path) or 1
    show = show and total > (256 << 20)
    if show:
        print(f"  hashing {Path(path).name} ({total/1e9:.1f} GB) ...", flush=True)
    done, last = 0, -1
    with open(path, "rb") as f:
        while chunk := f.read(8 << 20):
            for h in hs.values():
                h.update(chunk)
            done += len(chunk)
            if show and done * 10 // total != last:
                last = done * 10 // total
                print(f"\r  hashing {Path(path).name}: {last*10}%", end="", flush=True)
    if show:
        print(f"\r  hashing {Path(path).name}: done      ", flush=True)
    return {a: h.hexdigest() for a, h in hs.items()}

def record(m, it, sha):
    m[it["slot"]] = dict(group=it["group"], name=it["name"], digest=it["digest"], sha256=sha,
                         size=it["size"], fetched=datetime.now(timezone.utc).isoformat())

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
    if it.get("torrent"):
        if path.exists():
            if file_hash(path, it["algo"], show=True) == it["digest"].lower():
                print("  checksum matches the publisher's: can be adopted without downloading", flush=True)
                return "adopt"
            print("  checksum DOES NOT match the publisher's: the torrent download is unfinished or\n"
                  "  corrupt; let the torrent client finish (or re-check) the file", flush=True)
        return "torrent"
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
        if st in ("current", "torrent"):
            continue
        print(f"\n[{ {'adopt': 'ADOPTING', 'mismatch': 'REPLACING BAD FILE'}.get(st, st.upper()) }] {it['name']}")
        try:
            old = m.get(it["slot"])
            sha = file_hash(root / it["group"] / it["name"], "sha256", show=True) if st == "adopt" else download(it, root)
            if st == "adopt":
                print("  adopted: recorded in the drive's manifest, nothing downloaded", flush=True)
            record(m, it, sha)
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
4. World map: run start-maps.sh (Windows: start-maps.bat), then open
   http://localhost:8090/viewer/index.html. Language models (models/) and installers
   (software/) need their own programs.
5. Ask the library questions with a local model: start llama-server from the llama.cpp
   program in readers/ (llama-server -m models/<file>.gguf --port 8081), keep start.sh
   running, then: python3 askzim.py "your question".
6. Check the drive is intact: python3 ark.py <drive> --verify
"""

VIEWER_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Offline map</title>
<link rel="stylesheet" href="lib/maplibre-gl.css">
<style>
  html, body, #map { margin: 0; height: 100%; }
  #bar { position: absolute; top: 10px; left: 10px; z-index: 1; display: flex; gap: 6px;
         background: #fff; padding: 6px; border-radius: 6px; box-shadow: 0 1px 4px #0004;
         font: 14px system-ui, sans-serif; }
  #msg { position: absolute; inset: 0; display: none; place-items: center; padding: 2em;
         font: 16px system-ui, sans-serif; text-align: center; }
</style>
<script src="lib/pmtiles.js"></script>
<script src="lib/basemaps.js"></script>
</head>
<body>
<div id="map"></div>
<div id="bar">
  <select id="file" title="Map file"></select>
  <select id="lang" title="Label language">
    <option value="en">English</option><option value="es">Español</option>
  </select>
  <select id="flavor" title="Colours">
    <option>light</option><option>dark</option><option>grayscale</option><option>white</option><option>black</option>
  </select>
</div>
<div id="msg"></div>
<script type="module">
import * as maplibregl from "./lib/maplibre-gl.mjs";

const here = new URL("./", location.href).href;     // .../viewer/
const folder = new URL("../", location.href).href;  // the maps folder, listed by the server
const $ = (id) => document.getElementById(id);
const fail = (text) => { $("msg").textContent = text; $("msg").style.display = "grid"; $("bar").style.display = "none"; };

if (!/^https?:/.test(location.protocol)) {
  fail("Open this page through start-maps.sh or start-maps.bat (http://localhost:8090/viewer/index.html), not as a file.");
} else {
  const listing = await (await fetch(folder)).text();
  const files = [...new Set([...listing.matchAll(/href="([^"?#]+\.pmtiles)"/g)]
    .map((m) => decodeURIComponent(m[1].split("/").pop())))].sort().reverse();
  if (!files.length) {
    fail("No .pmtiles map file found in the maps folder.");
  } else {
    for (const f of files) $("file").add(new Option(f, f));
    const saved = JSON.parse(localStorage.getItem("ark-map") || "{}");
    if (files.includes(saved.file)) $("file").value = saved.file;
    if (saved.lang) $("lang").value = saved.lang;
    if (saved.flavor) $("flavor").value = saved.flavor;

    const protocol = new pmtiles.Protocol();
    maplibregl.addProtocol("pmtiles", protocol.tile);

    const style = () => {
      const file = $("file").value, lang = $("lang").value, flavor = $("flavor").value;
      localStorage.setItem("ark-map", JSON.stringify({ file, lang, flavor }));
      return {
        version: 8,
        glyphs: here + "assets/fonts/{fontstack}/{range}.pbf",
        sprite: here + "assets/sprites/v4/" + flavor,
        sources: { protomaps: { type: "vector", url: "pmtiles://" + folder + encodeURIComponent(file),
          attribution: '<a href="https://protomaps.com">Protomaps</a> © <a href="https://openstreetmap.org/copyright">OpenStreetMap</a>' } },
        layers: basemaps.layers("protomaps", basemaps.namedFlavor(flavor), { lang }),
      };
    };
    // Starts over Spain; the address bar keeps the current view (#zoom/lat/lon), so bookmarks work.
    const map = new maplibregl.Map({ container: "map", style: style(), center: [-3.7, 40.4], zoom: 5, hash: true });
    map.addControl(new maplibregl.NavigationControl());
    map.addControl(new maplibregl.ScaleControl());
    map.addControl(new maplibregl.GeolocateControl());
    for (const id of ["file", "lang", "flavor"]) $(id).onchange = () => map.setStyle(style());
  }
}
</script>
</body>
</html>
"""

START_MAPS_SH = r"""#!/bin/sh
# Starts the offline world map at http://localhost:8090/viewer/index.html (Linux and macOS).
# rclone serves the maps/ folder; the page reads the .pmtiles file from it.
D="$(cd "$(dirname "$0")" && pwd)"
[ -f "$D/maps/viewer/index.html" ] || { echo "No map viewer in maps/viewer/; run ark.py with the maps group"; exit 1; }
if command -v rclone >/dev/null 2>&1; then
  RC=rclone
else
  case "$(uname -s)-$(uname -m)" in
    Linux-x86_64) P=linux-amd64 ;;
    Darwin-arm64) P=osx-arm64 ;;
    Darwin-x86_64) P=osx-amd64 ;;
    *) echo "No bundled rclone for this system; see software/"; exit 1 ;;
  esac
  F=$(ls "$D"/software/rclone-v*-"$P".zip 2>/dev/null | tail -n 1)
  [ -n "$F" ] || { echo "No rclone-*-$P.zip in software/ (run ark.py with the software group)"; exit 1; }
  T="${TMPDIR:-/tmp}/ark-rclone"; mkdir -p "$T"
  if command -v unzip >/dev/null 2>&1; then unzip -oq "$F" -d "$T"; else python3 -m zipfile -e "$F" "$T"; fi
  RC=$(find "$T" -name rclone -type f | head -n 1)
  chmod +x "$RC"
fi
echo "Open http://localhost:8090/viewer/index.html in a browser (Ctrl+C to stop)"
exec "$RC" serve http "$D/maps" --addr :8090 --read-only
"""

START_MAPS_BAT = r"""@echo off
setlocal enabledelayedexpansion
set "D=%~dp0"
if not exist "%D%maps\viewer\index.html" ( echo No map viewer in maps\viewer\ & pause & exit /b 1 )
set "T=%TEMP%\ark-rclone"
set "RC="
for /f "delims=" %%e in ('dir /s /b "%T%\rclone.exe" 2^>nul') do set "RC=%%e"
if not defined RC (
  set "Z="
  for %%z in ("%D%software\rclone-v*-windows-amd64.zip") do set "Z=%%z"
  if not defined Z ( echo No rclone Windows zip in software\ & pause & exit /b 1 )
  mkdir "%T%" 2>nul
  tar -xf "!Z!" -C "%T%"
  for /f "delims=" %%e in ('dir /s /b "%T%\rclone.exe"') do set "RC=%%e"
)
start "" http://localhost:8090/viewer/index.html
"!RC!" serve http "%D%maps" --addr :8090 --read-only
"""

def _newest(folder, pattern):
    found = sorted(folder.glob(pattern), key=lambda p: [int(n) for n in re.findall(r"\d+", p.name)])
    return found[-1] if found else None

def _safe(name):
    return not (name.startswith(("/", "\\")) or ".." in Path(name).parts or ":" in name)

def build_map_viewer(root):
    """Unpack the viewer libraries, fonts and icons into maps/viewer/ (when they changed)."""
    maps = root / "maps"
    parts = {k: _newest(maps, g) for k, g in (("maplibre", "viewer-maplibre-gl-*.tgz"),
             ("pmtiles", "viewer-pmtiles-*.tgz"), ("basemaps", "viewer-basemaps-[0-9]*.tgz"),
             ("assets", "viewer-basemaps-assets.zip"))}
    if not all(parts.values()):
        return
    viewer = maps / "viewer"
    stamp = "\n".join(f"{p.name} {p.stat().st_size} {p.stat().st_mtime_ns}" for p in parts.values())
    built = viewer / ".built"
    if (built.exists() and (viewer / "index.html").exists() and built.read_text() == stamp
            and (viewer / "index.html").read_text(encoding="utf-8") == VIEWER_HTML):
        return
    print("\nBuilding the map viewer in maps/viewer/ ...", flush=True)
    tmp = maps / "viewer.tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    (tmp / "lib").mkdir(parents=True)
    wanted = {"maplibre": r"package/dist/(maplibre-gl(?:-worker|-shared)?\.mjs|maplibre-gl\.css)",
              "pmtiles": r"package/dist/(pmtiles\.js)", "basemaps": r"package/dist/(basemaps\.js)"}
    for k, rx in wanted.items():
        with tarfile.open(parts[k]) as t:
            for mem in t.getmembers():
                if mem.isfile() and (m := re.fullmatch(rx, mem.name)):
                    (tmp / "lib" / m.group(1)).write_bytes(t.extractfile(mem).read())
    with zipfile.ZipFile(parts["assets"]) as z:
        for name in z.namelist():
            m = re.fullmatch(r"[^/]+/((?:fonts|sprites/v4)/.+[^/])", name)
            if m and _safe(m.group(1)):
                out = tmp / "assets" / m.group(1)
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(z.read(name))
    if not (tmp / "lib" / "maplibre-gl.mjs").exists() or not (tmp / "assets" / "fonts").exists():
        shutil.rmtree(tmp, ignore_errors=True)
        print("  could not build the map viewer: expected files missing from the downloaded archives")
        return
    (tmp / "index.html").write_text(VIEWER_HTML, encoding="utf-8")
    (tmp / ".built").write_text(stamp)
    shutil.rmtree(viewer, ignore_errors=True)
    os.replace(tmp, viewer)
    print("  done: run start-maps.sh (or start-maps.bat) and open http://localhost:8090/viewer/index.html")

def write_extras(root):
    for name, body in (("start.sh", START_SH), ("start.bat", START_BAT), ("README.txt", README),
                       ("start-maps.sh", START_MAPS_SH), ("start-maps.bat", START_MAPS_BAT)):
        p = root / name
        if not p.exists():
            out = body.replace("\n", "\r\n") if name.endswith(".bat") else body
            with open(p, "w", newline="") as f:
                f.write(out)
            if name.endswith(".sh"):
                p.chmod(0o755)
    build_map_viewer(root)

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
    gone = [k for k, e in m.items() if not (a.dest / e["group"] / e["name"]).exists()]
    for k in gone:
        print(f"forgetting {m[k]['group']}/{m.pop(k)['name']}: no longer on the drive")
    if gone and not a.dry_run:
        save_manifest(a.dest, m)
    print(f"Drive: {a.dest}  ({len(m)} files recorded)")
    print("Step 1 of 3: finding the newest version of each file (contacts several websites; a few minutes) ...")
    items, errors = plan(chosen, m)
    print(f"\nStep 2 of 3: comparing with what is on the drive (hashing files only if they are unrecorded) ...")
    items.sort(key=lambda i: groups.index(i["group"]))   # most important first
    todo = 0
    for i in items:
        st = status(i, m, a.dest)
        old = m.get(i["slot"])
        if st == "adopt" and (not old or old["name"] == i["name"]):
            # record it now, even on --dry-run: only the manifest is written, so the
            # next run sees it as current and does not hash it again (a new version that
            # replaces an older file is recorded in step 3, which also retires the old one)
            record(m, i, file_hash(a.dest / i["group"] / i["name"], "sha256"))
            save_manifest(a.dest, m)
        if st in ("new", "update", "mismatch"):
            todo += i["size"]
        word = {"adopt": "ADOPT", "mismatch": "BADFILE", "torrent": "TORRENT"}.get(st, st.upper())
        print(f"{word:8} {i['group']:10} {i['size']/1e9:8.2f} GB  {i['name']}"
              + {"torrent": f"   <- torrent only: open software/{Path(i.get('torrent', '')).name} in a torrent client,"
                            f" save into software/, then run again",
                 "adopt": "   <- already on the drive, checksum OK, recorded in the manifest (no download)",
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
