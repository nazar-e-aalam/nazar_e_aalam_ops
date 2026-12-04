#!/usr/bin/env bash
# Nazar Ops deploy-from-here: uses the project in the CURRENT folder as the source, finds the installed copy
# (the folder the nazar-ops service runs from, normally /opt/nazar-ops), shows what changed (like git status),
# copies only what changed, fixes permissions, installs dependencies if needed and restarts the panel.
#
#   cd ~/nazar_e_aalam_ops && bash update.sh          # show changes, ask, copy, restart
#   bash update.sh -y                                 # no question
#   bash update.sh --diff                             # also print the line-by-line diff
#   bash update.sh --dry-run                          # only show what would change
#   bash update.sh --prune                            # also delete files in /opt that no longer exist here
#   bash update.sh --no-restart                       # copy only, do not restart
#   bash update.sh --pull                             # git pull here first (if this folder is a git repo)
#   bash update.sh --dest /opt/nazar-ops              # force the installed folder
# Never touches in the installed copy: data/ (keys, uploads, ssh), .env, .venv.
set -uo pipefail

C_OK=$'\033[32m'; C_ERR=$'\033[31m'; C_ADD=$'\033[32m'; C_MOD=$'\033[33m'; C_DEL=$'\033[31m'; C_B=$'\033[1m'; C_0=$'\033[0m'
say(){ echo -e "\n${C_B}==> $*${C_0}"; }
ok(){ echo -e "  ${C_OK}✓${C_0} $*"; }
warn(){ echo -e "  ! $*"; }
die(){ echo -e "  ${C_ERR}✗ $*${C_0}" >&2; exit 1; }

DEST=""; YES=0; SHOWDIFF=0; DRY=0; PRUNE=0; PULL=0; SRC=""; RESTART=1
while [ $# -gt 0 ]; do
  case "$1" in
    --dest) DEST="${2:-}"; shift 2;;
    --src) SRC="${2:-}"; shift 2;;
    -y|--yes) YES=1; shift;;
    --diff) SHOWDIFF=1; shift;;
    --dry-run|-n) DRY=1; shift;;
    --prune) PRUNE=1; shift;;
    --pull) PULL=1; shift;;
    --no-restart) RESTART=0; shift;;
    -h|--help) sed -n 2,15p "$0"; exit 0;;
    *) die "Unknown option: $1 (see --help)";;
  esac
done

SUDO=""; [ "$(id -u)" -eq 0 ] || SUDO="sudo"
is_project(){ [ -f "$1/app/main.py" ] && [ -f "$1/requirements.txt" ]; }
real(){ readlink -f "$1" 2>/dev/null || echo "$1"; }
EXCL=(--exclude=/data --exclude=/.env --exclude=/.venv --exclude=/.git --exclude=__pycache__ --exclude='*.pyc')

# ---- 1. source = the folder you are in (or where this script lives) ----------------------------------------------
say "Source (current files)"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ -z "$SRC" ]; then for c in "$PWD" "$HERE"; do is_project "$c" && { SRC="$c"; break; }; done; fi
[ -n "$SRC" ] && is_project "$SRC" || die "Run this inside the project folder (the one with app/ and requirements.txt), or use --src DIR"
SRC="$(real "$SRC")"; ok "$SRC"
if [ "$PULL" -eq 1 ]; then
  [ -d "$SRC/.git" ] && (cd "$SRC" && git pull --ff-only) || warn "not a git repository (or pull failed): using the files as they are"
fi

# ---- 2. find the installed copy -------------------------------------------------------------------------------------
say "Installed version"
if [ -z "$DEST" ]; then
  UNIT_DIR="$(systemctl show nazar-ops -p WorkingDirectory --value 2>/dev/null || true)"
  for c in "$UNIT_DIR" /opt/nazar-ops; do [ -n "$c" ] && is_project "$c" && { DEST="$c"; break; }; done
  if [ -z "$DEST" ]; then
    DEST="$(find /opt /srv /home -maxdepth 3 -type f -path '*/app/main.py' 2>/dev/null | while read -r f; do d="$(real "$(dirname "$(dirname "$f")")")"; [ "$d" != "$SRC" ] && is_project "$d" && echo "$d" && break; done)"
  fi
fi
SAME=0
if [ -z "$DEST" ] || ! is_project "$DEST"; then
  warn "No installed copy found (no nazar-ops service, no /opt/nazar-ops): this folder IS the live one."
  DEST="$SRC"; SAME=1
else
  DEST="$(real "$DEST")"; [ "$DEST" = "$SRC" ] && SAME=1
  ok "$DEST$([ $SAME -eq 1 ] && echo '  (same as the source: nothing to copy)')"
fi
OWNER="$(stat -c %U "$DEST")"; GROUP="$(stat -c %G "$DEST")"
# run commands as the folder's owner (root: runuser, normal user: sudo -u)
RUN_AS=""
if [ "$(id -un)" != "$OWNER" ]; then
  if [ "$(id -u)" -eq 0 ]; then RUN_AS="runuser -u $OWNER --"; else RUN_AS="sudo -u $OWNER"; fi
fi

# ---- 3. what changed (like git status) ----------------------------------------------------------------------------------
CHANGED=0; REQ_CHANGED=0
if [ "$SAME" -eq 0 ]; then
  say "Changes: $SRC  →  $DEST"
  if ! command -v rsync >/dev/null; then
    warn "installing rsync (needed to compare and copy)"
    { $SUDO apt-get update -qq && $SUDO apt-get install -y -qq rsync; } >/dev/null 2>&1 || die "rsync is needed: sudo apt install rsync"
  fi
  mapfile -t LINES < <(rsync -rlcn --itemize-changes --out-format='%i|%n' "${EXCL[@]}" $([ $PRUNE -eq 1 ] && echo --delete) "$SRC/" "$DEST/" 2>/dev/null | grep -v '^\.d' | grep -v '/$')
  for l in "${LINES[@]}"; do
    [ -z "$l" ] && continue
    flag="${l%%|*}"; f="${l#*|}"; CHANGED=$((CHANGED+1))
    case "$flag" in
      \*deleting*) echo -e "  ${C_DEL}deleted   ${C_0}$f";;
      *++++++*)    echo -e "  ${C_ADD}new       ${C_0}$f";;
      *)           echo -e "  ${C_MOD}modified  ${C_0}$f";;
    esac
    [ "$f" = "requirements.txt" ] && REQ_CHANGED=1
  done
  if [ "$CHANGED" -eq 0 ]; then ok "installed copy is already identical to these files"; else
    echo -e "  $CHANGED file(s) differ"
    if [ "$SHOWDIFF" -eq 1 ]; then
      echo; diff -ruN --exclude=data --exclude=.env --exclude=.venv --exclude=.git --exclude=__pycache__ --exclude='*.pyc' "$DEST" "$SRC" | head -n 600 || true
    fi
  fi
  [ "$DRY" -eq 1 ] && { say "Dry run: nothing was changed"; exit 0; }
  if [ "$CHANGED" -gt 0 ] && [ "$YES" -eq 0 ]; then
    read -r -p "  Copy these files to $DEST and restart? [Y/n] " a; case "${a:-Y}" in n|N) die "Cancelled";; esac
  fi
fi
[ "$DRY" -eq 1 ] && { say "Dry run: nothing was changed"; exit 0; }

# ---- 4. backup + copy ----------------------------------------------------------------------------------------------------
if [ "$SAME" -eq 0 ] && [ "$CHANGED" -gt 0 ]; then
  say "Backup and copy"
  BK="$HOME/nazar-ops-backups"; mkdir -p "$BK"
  tar --exclude=./data --exclude=./.venv --exclude='__pycache__' -czf "$BK/before-$(date +%Y%m%d-%H%M%S).tgz" -C "$DEST" . 2>/dev/null \
    && ok "backup in $BK (last 5 kept)" || warn "backup failed, continuing"
  ls -t "$BK"/before-*.tgz 2>/dev/null | tail -n +6 | xargs -r rm -f
  $SUDO rsync -rlc --no-owner --no-group --no-perms --chmod=D755,F644 "${EXCL[@]}" $([ $PRUNE -eq 1 ] && echo --delete) "$SRC/" "$DEST/" || die "copy failed"
  $SUDO chown -R "$OWNER:$GROUP" "$DEST" --no-dereference 2>/dev/null || true
  $SUDO chmod +x "$DEST"/scripts/*.sh "$DEST/run.sh" 2>/dev/null
  ok "$CHANGED file(s) copied (data/, .env, .venv untouched)"
fi

# ---- 5. permissions (the usual first-run problems) -----------------------------------------------------------------
say "Permissions"
$SUDO mkdir -p "$DEST/data" && $SUDO chown -R "$OWNER:$GROUP" "$DEST/data" && $SUDO chmod 700 "$DEST/data" && ok "data/ owned by $OWNER, mode 700"
[ -f "$DEST/.env" ] && { $SUDO chown "$OWNER:$GROUP" "$DEST/.env"; $SUDO chmod 600 "$DEST/.env"; ok ".env mode 600"; }
[ -f "$DEST/data/secret.key" ] && $SUDO chmod 600 "$DEST/data/secret.key"
DR="$(grep -s '^OPS_MANAGED_DEPLOY_ROOT=' "$DEST/.env" | cut -d= -f2 | tr -d "'\" ")"
if [ -n "$DR" ] && [ -d "$DR" ] && ! $RUN_AS test -w "$DR/releases" 2>/dev/null; then
  $SUDO chown -R "$OWNER:$GROUP" "$DR" && ok "deploy folder $DR handed to $OWNER" || warn "deploy folder $DR is not writable by $OWNER"
fi

# ---- 6. dependencies --------------------------------------------------------------------------------------------------------
say "Dependencies"
if [ ! -x "$DEST/.venv/bin/python" ]; then
  $RUN_AS python3 -m venv "$DEST/.venv" || die "Cannot create the virtualenv (sudo apt install python3-venv)"; ok "created .venv"; REQ_CHANGED=1
fi
REQ_SHA="$(sha256sum "$DEST/requirements.txt" | cut -d' ' -f1)"
[ "$(cat "$DEST/.venv/.nazar-req-sha" 2>/dev/null)" = "$REQ_SHA" ] || REQ_CHANGED=1      # also catches an earlier run that stopped before pip
if [ "$REQ_CHANGED" -eq 1 ]; then
  $RUN_AS "$DEST/.venv/bin/pip" install -q --no-cache-dir --upgrade pip >/dev/null 2>&1
  $RUN_AS "$DEST/.venv/bin/pip" install -q --no-cache-dir -r "$DEST/requirements.txt" || die "pip install failed (check the server's internet access)"
  echo "$REQ_SHA" | $SUDO tee "$DEST/.venv/.nazar-req-sha" >/dev/null; $SUDO chown "$OWNER:$GROUP" "$DEST/.venv/.nazar-req-sha" 2>/dev/null
  ok "requirements installed"
else ok "requirements unchanged since the last install: skipped"; fi
$RUN_AS "$DEST/.venv/bin/python" -m compileall -q "$DEST/app" >/dev/null && ok "code compiles" || die "Python syntax error: not restarting (restore from ~/nazar-ops-backups)"

# ---- 7. restart ----------------------------------------------------------------------------------------------------------------
[ "$RESTART" -eq 1 ] || { say "Done (restart skipped)"; exit 0; }
say "Restart"
PORT="$(grep -s '^OPS_PORT=' "$DEST/.env" | cut -d= -f2 | tr -d "'\" ")"; PORT="${PORT:-8100}"
if systemctl list-unit-files nazar-ops.service 2>/dev/null | grep -q nazar-ops; then
  $SUDO systemctl restart nazar-ops || die "restart failed: sudo journalctl -u nazar-ops -n 50"
  for _ in $(seq 1 20); do systemctl is-active --quiet nazar-ops && break; sleep 1; done
  systemctl is-active --quiet nazar-ops && ok "service nazar-ops is running" || { $SUDO journalctl -u nazar-ops -n 30 --no-pager; die "service did not start"; }
else
  warn "No systemd service: restarting the process from $DEST"
  pkill -f "uvicorn app.main:app" 2>/dev/null; sleep 1
  (cd "$DEST" && nohup ./run.sh >"$HOME/nazar-ops.out" 2>&1 &); sleep 4
  pgrep -f "uvicorn app.main:app" >/dev/null && ok "started in the background (tail -f ~/nazar-ops.out)" || { tail -20 "$HOME/nazar-ops.out"; die "could not start"; }
fi
for _ in $(seq 1 20); do
  code="$(curl -s -o /dev/null -m 3 -w '%{http_code}' "http://127.0.0.1:$PORT/ops/" 2>/dev/null || true)"
  [ -n "$code" ] && [ "$code" != "000" ] && { ok "panel answers on 127.0.0.1:$PORT (HTTP $code)"; break; }; sleep 1
done
command -v journalctl >/dev/null && $SUDO journalctl -u nazar-ops -n 8 --no-pager 2>/dev/null | sed 's/^/    /'
say "Done. Press Ctrl+Shift+R in the browser to load the new files."
