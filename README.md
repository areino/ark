# ARK: offline knowledge drive

A plan and a set of tools for building an external drive (2 TB or more) that keeps
human knowledge usable if the internet or normal communications break down: encyclopedias,
books, how-to guides, maps, software, local language models, plus your own documents.

Everything here was built step by step in conversation. **Status: tested only against mock
servers.** None of it has been run against the real download sites, Proton Drive, or a real
Kiwix/llama.cpp setup. Your first real run is the real test. Run `--dry-run` first and look for
lines starting `COULD NOT RESOLVE`.

---

## 1. What's in this kit

| File | Purpose |
|---|---|
| `ark.py` | Downloads and updates the library onto the drive, verifies checksums |
| `askzim.py` | Ask a local language model questions, answered from the offline library |
| `ark-sync.sh` | Mirrors chosen personal folders from Proton Drive onto the drive (via rclone) |
| `Books index.html` | Table of all personal books (category, title, author, format, link to file) |
| `start.sh`, `start.bat`, `start-maps.sh`, `start-maps.bat`, `README.txt` | Written onto the drive by `ark.py`: one-click launchers for the library and the map, and a short "start here" |

Requirements: Python 3.9+ (standard library only) for `ark.py` and `askzim.py`; `bash`, `rclone`
and `flock` (Linux) for `ark-sync.sh`. Format the drive **exFAT** (any OS) or **ext4**
(Linux only). FAT32 cannot hold these files.

---

## 2. Planning

### Content and rough budget (2 TB)

| What | GB |
|---|---|
| Survival: medicine, repair, water, farming, radio | ~50 |
| Reference: Wikipedia (EN, ES), Wiktionary, Stack Overflow, programming docs | ~300 |
| Books and textbooks: Gutenberg, LibreTexts | ~300 |
| Courses and how-to video | ~300 (not automated) |
| Maps: whole planet (Protomaps), plus the offline viewer | ~125 |
| Software and source code (incl. Kali everything, ~15) | ~215 |
| Art, music scores and recordings | ~300 (not automated) |
| Local language models | ~100 |
| **Total, leaving about 325 GB spare** | **~1,675** |

Aim for **4 TB** if you can afford it. 2 TB leaves little room for updates.

### Hardware

- **Two different drives**, bought separately: a rugged SSD as the working copy and a cheap HDD
  as the cold copy (or two HDDs from different makers).
- SSD pros: fast, no moving parts, low power. Con: an SSD left unpowered for years can lose data.
  HDD pros: cheap, better for shelf storage. Con: mechanical, a drop can kill it.
- Store the cold copy powered down, padded, cool and dry. Power both up and run `--verify`
  once or twice a year.
- Do not encrypt the library (so someone else can use it in an emergency). Put personal
  documents in a separate VeraCrypt container if needed.
- Also useful: a spare low-power laptop, a USB-C solar panel and battery, a printed "start here"
  page and paper copies of first aid and water treatment.
- Test once with Wi-Fi off on a clean machine; that's where you find the missing installer.

---

## 3. `ark.py`: build and update the library

```
python3 ark.py /mnt/ark --dry-run            # list files, sizes, NEW / UPDATE / ADOPT / current
python3 ark.py /mnt/ark                      # download everything
python3 ark.py /mnt/ark --only survival,maps # some groups only
python3 ark.py /mnt/ark --verify             # re-check every file on the drive
```

Safe to re-run any time: interrupted downloads resume, and updates are detected.

### Groups (downloaded in this order)

| Group | Contents |
|---|---|
| `readers` | Kiwix server tools (Linux, Windows, macOS x64/arm64), Kiwix desktop (Linux AppImage, Windows), prebuilt llama.cpp (Linux, macOS x64/arm64, Windows; CPU builds) |
| `survival` | English Wikipedia medicine, iFixit repair guides |
| `reference` | English and Spanish Wikipedia (maxi, with images), English and Spanish Wiktionary, Stack Overflow, Python/C/PHP/HTTP docs |
| `books` | Project Gutenberg (English, Spanish), LibreTexts (bio, chem, eng, geo, human, math, med, phys) |
| `maps` | Protomaps world map (`.pmtiles`), plus the viewer: MapLibre, the PMTiles reader, the Protomaps map style, and its fonts and icons |
| `software` | Debian installer DVD, llama.cpp source code, rclone (Linux x64, macOS arm64/x64, Windows x64), Tor Browser (Linux x86_64), VirtualBox for Debian 13 (`.deb`), Kali Linux installer "everything" (torrent only, see below) |
| `models` | Three language models: small (Qwen3-4B), medium (Qwen4-35B-A3B), large (gpt-oss-120b) |

### Options

| Option | Effect |
|---|---|
| `--only a,b` | Only these groups |
| `--dry-run` | Show what would be downloaded, change nothing |
| `--verify` | Re-hash every file against the drive's record |
| `--delete-old` | Delete superseded versions instead of keeping them |
| `--refresh-maps` | Refresh the Protomaps planet even if under 90 days old |
| `--refresh-llama` | Refresh llama.cpp even if under 120 days old |

### How updates work

- The drive keeps a record (`.ark-manifest.json`) of every file. `SHA256SUMS` is regenerated from
  it each time, so `sha256sum -c` also works from the drive's root. **Don't edit `SHA256SUMS` by
  hand**; your lines are overwritten and are ignored by `--verify`.
- A newer version is downloaded and checked **first**; only then is the old one moved to
  `_superseded/` (or deleted with `--delete-old`). A failed or corrupt download never removes
  the old file.
- The Protomaps planet has a new dated name daily, so it refreshes only after 90 days.
- An update needs room for the new file while the old one still exists. On a nearly full drive
  use `--delete-old`, `--only`, or clear `_superseded/` first.
- If DevDocs moves from, say, Python 3.13 to 3.14, it counts as a new file; delete the old one
  by hand.
- Run every 3 to 6 months. Kiwix files are rebuilt every few months.

### What the output looks like

The first run takes several minutes before the download starts, because it contacts about 40
sources. Progress is printed as it goes:

1. **Step 1 of 3**: finds the newest version of everything. One line per item,
   `[n/total] label ...`, then `-> filename (size)` or `COULD NOT RESOLVE` with the reason.
   Large Kiwix folder listings are announced ("fetching folder listing ...") and fetched
   only once per run.
2. **Step 2 of 3**: compares with the drive. Files already recorded are not re-read. Unrecorded
   files with a matching name are hashed, with a percentage for files over 256 MB.
3. **Step 3 of 3**: summary and download. Each file shows its status, then download progress
   and a final verification.

Status words:

| Status | Meaning |
|---|---|
| `NEW` | Not on the drive; will be downloaded |
| `UPDATE` | A newer version exists; the old one goes to `_superseded/` afterwards |
| `current` | Up to date |
| `ADOPT` | Already on the drive, checksum matches the publisher's; recorded without downloading |
| `BADFILE` | On the drive but the checksum differs; it will be downloaded again |
| `TORRENT` | Published by torrent only (Kali everything); you download it, the script adopts it |

### Downloading big files by torrent instead

1. Put the finished file in its group folder (for example `books/`) with the **exact
   filename** shown by `--dry-run` (it ends in `.zim`, not `.zip`).
2. Run `ark.py`. It hashes the file once and compares it to the checksum the publisher lists:
   - Match: prints "checksum matches the publisher's", shows `ADOPT`, and records it in
     the manifest straight away, even on `--dry-run` (only the manifest is written). The
     next run shows it as `current` and does not hash it again.
   - Mismatch: prints your hash and the published one, shows `BADFILE`, and downloads it again.
     The usual cause is a torrent that hasn't finished or a copy that was cut short. Check that
     the torrent client shows 100% and that its own recheck passes, then run again.
   - No published checksum: says the file can't be verified and downloads it.

### Kali Linux "everything" (torrent only)

Kali publishes its offline "installer everything" image (more than 9 GB, every Kali tool, for
installing with no network) **only by BitTorrent**, so `ark.py` can't download it itself.

1. A run downloads the small `.torrent` file into `software/` and shows the ISO as `TORRENT`.
2. Open that `.torrent` in a torrent client and save the ISO into `software/`, keeping its name.
3. Run `ark.py` again. It checks the ISO against Kali's published SHA-256 and shows `ADOPT`.
   If it's unfinished it stays `TORRENT` with a "does not match" note; it is never re-downloaded.

When Kali releases a new version, the new `.torrent` arrives and the old ISO stays on the drive
until you've fetched and adopted the new one; then the old one goes to `_superseded/`. The
script checks the SHA-256 over HTTPS but not Kali's PGP signature (`SHA256SUMS.gpg`); verify it
once on a trusted machine. The Live "everything" image isn't included.

### VirtualBox on Debian

`ark.py` fetches the VirtualBox `.deb` for Debian 13 ("trixie"), the release of the Debian DVD on
the drive, and checks it against VirtualBox's `SHA256SUMS`. Install it offline with
`sudo apt install ./software/virtualbox-*.deb`, with the Debian DVD added as a package source
(`apt-cdrom add`) so its dependencies can be found. VirtualBox also builds a kernel module, which
needs the `linux-headers` package for your kernel. Change `VBOX_DEBIAN` in `ark.py` if you use
another Debian release. The Extension Pack is not included.

Limits: a different date in the filename isn't adopted; files with no publisher checksum
(Protomaps map, map fonts and icons, llama.cpp source) can't be adopted. Hashing 100 GB takes minutes.

### Known unverified points

- The DevDocs filenames (Python, C, PHP, HTTP docs) are best guesses. Python and PHP have
  fallbacks; C and HTTP do not.
- The llama.cpp release filenames follow the project's build workflow but were not checked
  against a live release. The lookup scans the 10 newest releases (the newest is often still
  building with no files), skips any without a matching file, and on failure prints GitHub's
  error message (for example a rate limit) and the file names it saw. macOS Intel builds may no
  longer be published; if only that line fails, ignore it.
- rclone is resolved from `downloads.rclone.org/version.txt` and that release's `SHA256SUMS`; Tor
  Browser from the `dist.torproject.org/torbrowser/` folder listing and its
  `sha256sums-signed-build.txt` (the newest folder is skipped if its checksums aren't up yet). Both
  were tested against mock servers only, since the build sandbox can't reach those sites.
  The script checks the SHA-256 over HTTPS but does **not** check the PGP signatures. For Tor
  Browser, verify the `.asc` signature once on a trusted machine before relying on it.
- The Kali torrent file names and the VirtualBox Debian file names follow the published folder
  layouts but were tested only against a mock server.
- Protomaps, the map fonts and icons, and llama.cpp source have no publisher checksum, so only a
  local one is recorded. The viewer libraries are checked against npm's SHA-512.

---

## 4. Reading the library

Kiwix stores content as `.zim` files. Interfaces:

- **kiwix-serve** (best for an emergency drive): serves every ZIM file as a local website.
  Run `start.sh` (Linux/macOS) or `start.bat` (Windows), then open `http://localhost:8080`.
  Phones and laptops on the same Wi-Fi can use `http://<computer's IP>:8080`.
- **Kiwix desktop** (Windows, Linux AppImage): a normal app; open the `.zim` files.
- **Phone apps:** install **now**, while you have internet. Android's APK is on kiwix.org and
  F-Droid; iOS only comes from the App Store.
- **macOS:** use kiwix-serve plus a browser, or the Mac App Store app (not downloaded here).

`start.sh` and `start.bat` unpack the server from `readers/` and serve every `.zim` file except
those in `_superseded/`. The Linux launcher is tested with a stand-in server; **`start.bat` has
not been run on Windows and the macOS path is untested.**

Not covered by Kiwix: the maps (see below), models (run through llama.cpp), and installers.

### The world map

The map is not part of Kiwix. It's a single `.pmtiles` file in `maps/`, shown by a small web page
that `ark.py` builds in `maps/viewer/` from the downloaded libraries, fonts and icons.

1. Run `start-maps.sh` (Linux/macOS) or `start-maps.bat` (Windows).
2. Open `http://localhost:8090/viewer/index.html`. It starts over Spain. Use the menus to change
   the label language (English/Español) and the colours. The address keeps your view, so
   bookmarks work. Phones on the same Wi-Fi can use `http://<this computer's IP>:8090/viewer/index.html`.

The launchers serve `maps/` with **rclone** from `software/`, so download the `software` group
too (or have rclone installed). Run the library and the map together: they use ports 8080 and 8090.
Opening `index.html` directly as a file does not work; it must go through the launcher.

Tested with a small test map, the real libraries, rclone and Chrome on Linux. `start-maps.bat`
and the macOS path have not been run. The map shows streets and place names, but has no
search box and no routing: for turn-by-turn directions on a phone, use Organic Maps or OsmAnd with their own offline downloads.
The OpenStreetMap `.osm.pbf` files are no longer downloaded. If they're still on your drive,
delete them from `maps/`; the next run forgets them.

---

## 5. Asking questions with a local model: `askzim.py`

Copy `askzim.py` to the drive's root.

1. Start kiwix-serve (`start.sh` / `start.bat`).
2. In another terminal, start a model with the llama.cpp program from `readers/`:
   `llama-server -m models/<file>.gguf --port 8081 -c 16384`
3. Ask: `python3 askzim.py "How do I purify water with bleach?"`
   (no question = chat loop; blank line quits).

How it works: the model turns your question into search keywords, kiwix-serve finds articles,
the top three are read, and the model answers **only from that text** with numbered citations.
It always prints which articles it used. If nothing matches, it says so instead of guessing.

| Option | Effect |
|---|---|
| `-b NAME` | Limit to one book (repeatable); `--list-books` shows names |
| `--top N` | Articles to read (default 3) |
| `--chars N` | Characters taken from each article (default 4000) |
| `--no-rewrite` | Search with your exact words |
| `--kiwix URL`, `--llm URL` | Server addresses (defaults `:8080` and `:8081`) |

Cautions: small models can misread an article. **For medicine and safety, trust the article, not
the summary.** Vague questions search poorly. If search returns nothing on your real library, the
XML parser may need adjusting: check
`curl "http://localhost:8080/search?pattern=water&books.name=<book>&format=xml"`.
Other tools exist (Zim Pro, Project NOMAD) but were not evaluated.

Which model: start with the medium one on a machine with plenty of memory; the tiny one is weak
at this task. Without a GPU, large models are slow.

---

## 6. `ark-sync.sh`: personal folders from Proton Drive

Mirrors chosen Proton Drive folders onto the drive (`<drive>/personal/`).

```
./ark-sync.sh -n         # dry run first
./ark-sync.sh            # pull: Proton Drive -> drive (default)
./ark-sync.sh -m push    # push: drive -> Proton Drive (copy only, never deletes)
./ark-sync.sh -l         # list configured folders
./ark-sync.sh -p 365     # also delete history older than 365 days
```

Setup: install rclone, run `rclone config` and create a remote of type `protondrive` (named
`proton` by default), check it with `rclone lsd proton:`, then edit the `FOLDERS=( ... )` list
and `ARK_ROOT` at the top of the script. Settings can also come from environment variables:
`ARK_REMOTE`, `ARK_ROOT`, `ARK_MAX_DELETE` (default 200), `ARK_ALLOW_UNMOUNTED=1`.

Safety: pull moves anything changed or deleted in the cloud into `_personal_history/<time>/`
instead of erasing it; it refuses to run if the drive isn't mounted, stops if login fails, caps
mass deletions, and a failure in one folder doesn't stop the others. Logs go to `_logs/`.
Two-way sync is deliberately not offered.

**Caution:** rclone's Proton Drive backend is **beta** and a maintainer has said it has no
active maintainer, so it could break after a Proton update. Some accounts with 2FA have had
setup failures, and Proton rate-limits heavily, so the script runs slowly and gently.
Large folders may take hours.

---

## 7. `Books index.html`

A table of your personal books (354 files), grouped by a proposed topic scheme, with a link to
each file's **current** location. Open it on the computer where the drive is mounted. If the
drive mounts elsewhere, change the path box at the top (for example `E:/personal/Books`).

- Categories come from file names and keywords, not from reading the books; check them.
- Authors marked † were filled in from general knowledge, not from the files.
- "duplicate" tags mark the same title found in more than one place; nothing was moved or deleted.
- 11 files are under "To sort".
- Proposed folder scheme: Fiction (Science Fiction, Fantasy, Classics, Spanish); Nonfiction
  (Society and Politics, Psychology and Thinking, Science, Business); Security (ICS-SCADA, General
  and Hacking, Reports and Intel, Privacy and Fraud); IT (Networking and Certs, Microsoft and
  Windows); Programming (Python, Data Science and ML); Making (Electronics, Workshop); Music;
  Magazines; Home and Cooking; To sort.
- Calibre's own folders (Author/Title) can't be browsed by topic and break if moved by hand.
  Keep Calibre as your working library, tag by topic there, and use "Save to disk" with
  `{tags}/{authors}/{title}` to produce a plain folder tree for the drive.

---

## 8. Layout on the drive

```
<drive>/
  readers/ survival/ reference/ books/ maps/ software/ models/   downloaded content
  personal/                  Proton Drive mirror (ark-sync.sh)
  _superseded/               old versions kept after updates
  _personal_history/         changed or deleted personal files, by date
  _logs/                     sync logs
  .ark-manifest.json         record of every file (don't edit)
  SHA256SUMS                 regenerated from the record (don't edit)
  maps/viewer/               offline map page, rebuilt by ark.py
  start.sh  start.bat  start-maps.sh  start-maps.bat  README.txt  askzim.py
```

---

## 9. Not included (yet)

Art (public-domain museum images), music recordings and scores, video courses, map routing,
a full Debian package mirror, the macOS Kiwix desktop app and the phone apps. The drive also
holds nothing of yours until you add it: family photos, documents, contacts, local information.

## 10. Maintenance checklist

- Every 3 to 6 months: `ark.py --dry-run`, then run it; re-run `--verify` on **both** drives.
- Once or twice a year: power up the cold copy and verify it.
- Optional repair data: `par2 create -r5 books.par2 books/*`.
- Keep two or three copies in different places, and use open formats (ZIM, PDF, EPUB, FLAC, text).
