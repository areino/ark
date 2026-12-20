#!/usr/bin/env bash
# ark-sync.sh - keep personal folders from Proton Drive mirrored onto the ark drive.
#
#   ./ark-sync.sh            pull: Proton Drive -> ark (default)
#   ./ark-sync.sh -n         dry run: show what would change, touch nothing
#   ./ark-sync.sh -m push    push: ark -> Proton Drive (copy only, never deletes)
#   ./ark-sync.sh -l         list the folders configured below
#   ./ark-sync.sh -p 365     afterwards, delete history older than 365 days
#
# Pull is a mirror, but nothing is ever lost silently: files that changed or were
# deleted in the cloud are moved into _personal_history/<timestamp>/ on the drive.
# Set up the remote once with `rclone config` (type: protondrive), then check it
# with `rclone lsd proton:`.

set -euo pipefail

# ---- EDIT THESE ---------------------------------------------------------
REMOTE="${ARK_REMOTE:-proton:}"          # rclone remote name, with the trailing colon
ARK_ROOT="${ARK_ROOT:-/media/alf/ARK2TB/}"         # where the drive is mounted
SUBDIR="personal"                        # folder on the drive that receives the copies

# Folders to sync, as paths inside Proton Drive (one per line, quote names with spaces).
FOLDERS=(
  "Keys"
  "Books"
  "Updated CVs"
  "Documents"
)
# -------------------------------------------------------------------------

MODE=pull; DRY=(); PRUNE_DAYS=0
while getopts "m:np:lh" opt; do
  case $opt in
    m) MODE=$OPTARG ;;
    n) DRY=(--dry-run) ;;
    p) PRUNE_DAYS=$OPTARG ;;
    l) printf '%s\n' "${FOLDERS[@]}"; exit 0 ;;
    h|*) sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
  esac
done
[[ $MODE == pull || $MODE == push ]] || { echo "mode must be pull or push" >&2; exit 2; }

command -v rclone >/dev/null || { echo "rclone is not installed" >&2; exit 1; }
[[ -d $ARK_ROOT ]] || { echo "$ARK_ROOT not found: is the drive plugged in?" >&2; exit 1; }
# Refuse to write into an empty mount point on the computer's own disk.
if command -v mountpoint >/dev/null && ! mountpoint -q "$ARK_ROOT" && [[ ${ARK_ALLOW_UNMOUNTED:-0} != 1 ]]; then
  echo "$ARK_ROOT is not a mounted drive (set ARK_ALLOW_UNMOUNTED=1 to override)" >&2; exit 1
fi

DEST="$ARK_ROOT/$SUBDIR"
STAMP=$(date +%Y-%m-%d_%H%M%S)
HISTORY="$ARK_ROOT/_personal_history/$STAMP"
LOGDIR="$ARK_ROOT/_logs"; mkdir -p "$DEST" "$LOGDIR"
LOG="$LOGDIR/sync-$STAMP.log"

# One run at a time.
exec 9>"$ARK_ROOT/.ark-sync.lock"
flock -n 9 2>/dev/null || { [[ $(uname) == Darwin ]] || { echo "another sync is running" >&2; exit 1; }; }

# Proton's API rate-limits hard (HTTP 429), so stay gentle; speed matters less than finishing.
COMMON=(--tpslimit 4 --checkers 3 --transfers 2 --modify-window 1s
        --retries 5 --low-level-retries 10 --log-file "$LOG" --log-level INFO --stats 60s)
[[ -t 1 ]] && COMMON+=(--progress)

echo "Checking login to $REMOTE ..."
rclone lsd "$REMOTE" "${COMMON[@]:0:2}" >/dev/null 2>"$LOG.err" || {
  echo "Cannot reach $REMOTE. Run: rclone lsd $REMOTE   (see $LOG.err)" >&2; exit 1; }
rm -f "$LOG.err"

echo "Mode: $MODE${DRY:+ (dry run)}   Drive: $DEST   Log: $LOG"
failed=()
for f in "${FOLDERS[@]}"; do
  echo; echo "== $f"
  if [[ $MODE == pull ]]; then
    # --max-delete is a seatbelt: an empty or broken cloud listing can't wipe the copy.
    rclone sync "${REMOTE}${f}" "$DEST/$f" "${COMMON[@]}" ${DRY[@]+"${DRY[@]}"} \
      --backup-dir "$HISTORY/$f" --max-delete "${ARK_MAX_DELETE:-200}" || failed+=("$f")
  else
    rclone copy "$DEST/$f" "${REMOTE}${f}" "${COMMON[@]}" ${DRY[@]+"${DRY[@]}"} \
      --protondrive-replace-existing-draft=true || failed+=("$f")
  fi
done

[[ -d $HISTORY ]] && echo && echo "Replaced/deleted files were kept in: $HISTORY"
if (( PRUNE_DAYS > 0 )) && [[ ${#DRY[@]} -eq 0 ]]; then
  find "$ARK_ROOT/_personal_history" -mindepth 1 -maxdepth 1 -type d -mtime +"$PRUNE_DAYS" -exec rm -rf {} + 2>/dev/null || true
  echo "Pruned history older than $PRUNE_DAYS days."
fi

if ((${#failed[@]})); then
  echo; echo "FAILED folders: ${failed[*]}  (see $LOG)" >&2; exit 1
fi
echo; echo "Done."
