#!/usr/bin/env bash
set -euo pipefail

# Review of Legends - Service Management Script
# Usage: ./service.sh <command> [args]
#
# Commands:
#   status      Show LaunchAgent status and recent logs
#   start       Start the service
#   stop        Stop the service
#   restart     Restart the service
#   install     Install/update LaunchAgent and start (daemon + dashboard)
#   uninstall   Remove LaunchAgent (daemon + dashboard; data preserved)
#   logs        View logs [out|err|stdout|stderr|follow|all] [lines]
#   doctor      Run service doctor command
#   dashboard   Pass a subcommand to scripts/install-dashboard.py (verify, ...)
#   labels      Print the launchd labels this tree installs (from config/deploy.env)

ROOT="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"

# Deployment settings: config/deploy.env (KEY=VALUE lines, optional) names the
# launchd labels and the dashboard's access policy for this host. It is read as
# data, never sourced: only the ROL_* keys below are taken, values are literal.
# A variable set (non-empty) in the environment wins over the file; a key set
# twice in the file is refused.
DEPLOY_ENV="$ROOT/config/deploy.env"
DEPLOY_KEYS="ROL_SERVICE_LABEL ROL_DASHBOARD_LABEL ROL_DASHBOARD_OWNER ROL_DASHBOARD_VIEWER_DOMAINS ROL_DASHBOARD_PUBLIC_URL"
load_deploy_env() {
    [[ -f "$DEPLOY_ENV" ]] || return 0
    local line key value seen=" "
    while IFS= read -r line || [[ -n "$line" ]]; do
        [[ "$line" =~ ^[[:space:]]*(#|$) ]] && continue
        if [[ ! "$line" =~ ^([A-Z_][A-Z0-9_]*)=(.*)$ ]]; then
            echo "[ERROR] $DEPLOY_ENV: not a KEY=VALUE line: $line" >&2
            exit 1
        fi
        key="${BASH_REMATCH[1]}"
        value="${BASH_REMATCH[2]}"
        case " $DEPLOY_KEYS " in
            *" $key "*) ;;
            *) echo "[ERROR] $DEPLOY_ENV: unknown key $key" >&2; exit 1 ;;
        esac
        case "$seen" in
            *" $key "*) echo "[ERROR] $DEPLOY_ENV: $key is set twice" >&2; exit 1 ;;
        esac
        seen="$seen$key "
        if [[ -z "${!key:-}" ]]; then
            export "$key=$value"
        fi
    done < "$DEPLOY_ENV"
}
load_deploy_env

LABEL="${ROL_SERVICE_LABEL:-ai.2lab.review-of-legends}"
# The admin dashboard web app is a second launchd job: it needs a venv with
# Starlette/Uvicorn while this daemon must stay stdlib-only on
# /usr/bin/python3, so they cannot share one process. Lifecycle stays coupled
# here so no deploy or uninstall path can forget it.
DASHBOARD_LABEL="${ROL_DASHBOARD_LABEL:-$LABEL.dashboard}"
for _label in "$LABEL" "$DASHBOARD_LABEL"; do
    if [[ ! "$_label" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then
        echo "[ERROR] launchd label '$_label' may hold only letters, digits, '.', '_' and '-'" >&2
        exit 1
    fi
done
if [[ "$LABEL" == "$DASHBOARD_LABEL" ]]; then
    # One plist for both jobs: installing the dashboard would replace the daemon.
    echo "[ERROR] ROL_SERVICE_LABEL and ROL_DASHBOARD_LABEL must differ (both are $LABEL)" >&2
    exit 1
fi
export ROL_SERVICE_LABEL="$LABEL" ROL_DASHBOARD_LABEL="$DASHBOARD_LABEL"
LAUNCH_AGENTS_DIR="$HOME/Library/LaunchAgents"
PLIST="$LAUNCH_AGENTS_DIR/$LABEL.plist"
DASHBOARD_PLIST="$LAUNCH_AGENTS_DIR/$DASHBOARD_LABEL.plist"
DASHBOARD_SCRIPT="$ROOT/scripts/install-dashboard.py"
DATA_DIR="$ROOT/data"
WORK_DIR="$DATA_DIR/work"
LOG_DIR="$ROOT/logs"
OUT_LOG="$LOG_DIR/service.out.log"
ERR_LOG="$LOG_DIR/service.err.log"
STATE="$DATA_DIR/state.json"
GUI_DOMAIN="gui/$(id -u)"
USER_DOMAIN="user/$(id -u)"

COMMAND="${1:-}"
shift 2>/dev/null || true

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m'

info() { echo -e "${BLUE}[INFO]${NC} $1"; }
ok() { echo -e "${GREEN}[SUCCESS]${NC} $1"; }
warn() { echo -e "${YELLOW}[WARNING]${NC} $1"; }
err() { echo -e "${RED}[ERROR]${NC} $1"; }

ensure_dirs() {
    mkdir -p "$LAUNCH_AGENTS_DIR" "$LOG_DIR" "$WORK_DIR"
    chmod 700 "$DATA_DIR" "$WORK_DIR" "$LOG_DIR" 2>/dev/null || true

    if [[ -f "$STATE" ]]; then
        chmod 600 "$STATE" 2>/dev/null || true
    fi
}

# launchd domains. A job that is loaded stays in its domain: on a host kept
# running with nobody logged in, the jobs live in the per-user background user/
# domain and must survive a console login coming and going. A job loaded
# nowhere goes to the console login's gui/ domain when there is one, else to
# user/. A job loaded in user/ makes "bootstrap gui/" fail with error 5, so
# every restart unloads it from both.
install_domain() {
    if launchctl_within "$PROBE_SECONDS" print "$GUI_DOMAIN" >/dev/null 2>&1; then
        echo "$GUI_DOMAIN"
    else
        echo "$USER_DOMAIN"
    fi
}

# The domain label $1 is loaded in now; nothing when it is not loaded. Fails
# when a domain does not answer (neither loaded nor "not found").
loaded_domain() {
    local candidate out
    for candidate in "$GUI_DOMAIN" "$USER_DOMAIN"; do
        if out="$(launchctl_within "$PROBE_SECONDS" print "$candidate/$1" 2>&1)"; then
            echo "$candidate"
            return 0
        fi
        not_loaded_answer "$out" || return 1
    done
}

# Seconds on a clock that wall-clock adjustments do not move, the same in
# every process: CLOCK_MONOTONIC. (time.monotonic() will not do: the macOS
# /usr/bin/python3 counts it from the interpreter's own start.) Fails,
# printing nothing, when it cannot be read. -I: no module is imported from the
# working directory.
monotonic_now() {
    local now
    now="$(python3 -I -c 'import time; print(int(time.clock_gettime(time.CLOCK_MONOTONIC)))' 2>/dev/null)" || return 1
    [[ "$now" =~ ^[0-9]+$ ]] || return 1
    echo "$now"
}

# Whether the monotonic deadline $1 has passed. A clock that cannot be read
# counts as passed, so no wait outlives it.
deadline_passed() {
    local now
    now="$(monotonic_now)" || return 0
    (( now >= $1 ))
}

# Run launchctl for at most $1 seconds. macOS has no timeout(1): python3's
# subprocess.run kills launchctl (SIGKILL, which it cannot ignore) at the
# limit. Its output (stdout and stderr together) is passed on only when it
# finished: a probe cut off says only that, so a partial "Could not find
# service" cannot pass for an answer.
launchctl_within() {
    python3 -I -c '
import subprocess, sys
try:
    done = subprocess.run(sys.argv[2:], timeout=float(sys.argv[1]), stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
except subprocess.TimeoutExpired:
    print("launchctl did not answer within %s s" % sys.argv[1])
    sys.exit(124)
sys.stdout.buffer.write(done.stdout)
sys.exit(done.returncode)
' "$1" launchctl "${@:2}"
}

# Longest a single launchctl probe may take, so one stalled probe cannot spend
# the whole wait: the next round probes again, in both domains.
PROBE_SECONDS=10

# Whether launchctl's answer $1 positively says "not loaded here": no such
# service, or no such domain (gui/ on a host without a console login).
not_loaded_answer() {
    [[ "$1" == *"Could not find service"* || "$1" == *"Could not find domain"* ]]
}

# Whether label $1 is listed by launchd: "loaded" in either domain, "absent"
# when launchctl positively says it is in neither, else "unknown": a probe
# that failed another way proves nothing. $2 is the deadline (monotonic_now):
# every probe gets the time left until then, at most PROBE_SECONDS. When it
# has passed before the first probe the answer is "expired"; a round it cuts
# short is "unknown".
label_presence() {
    local candidate out answer=absent now limit probed=0
    for candidate in "$GUI_DOMAIN" "$USER_DOMAIN"; do
        if ! now="$(monotonic_now)" || (( now >= $2 )); then
            (( probed )) && echo unknown || echo expired
            return 0
        fi
        limit=$(( $2 - now ))
        (( limit <= PROBE_SECONDS )) || limit=$PROBE_SECONDS
        probed=1
        if out="$(launchctl_within "$limit" print "$candidate/$1" 2>&1)"; then
            echo loaded
            return 0
        fi
        not_loaded_answer "$out" || answer=unknown
    done
    echo "$answer"
}

# One install, start, stop or uninstall of label $1 at a time on this host:
# a second one would unload the first one's job between its bootout and its
# bootstrap, so it is refused at once. The lock is the kernel's (flock) on a
# file per label in LOCK_DIR, a directory of this user's own, closed to
# others. A python3 holder takes it and keeps it while this shell runs; the
# EXIT trap ends it. If the shell is killed, the holder keeps the lock while
# commands the shell started (its process group) still run, at most
# LOCK_GRACE_SECONDS (every launchctl call is bounded below that), then lets
# go. No other process has the lock's descriptor. The holder reports through
# a marker file in LOCK_DIR, written only after it has checked the directory.
LOCK_DIR="$HOME/.review-of-legends-locks"
LOCK_HOLDER=""
LOCK_GRACE_SECONDS=35
take_label_lock() {
    local marker="$LOCK_DIR/.$1.$$.held" token rc=0 i
    # A fresh token per run, handed over on stdin (not argv, which others can
    # read): the holder writes it into the marker once it has the lock, so a
    # marker left by an earlier run with the same PID never passes.
    token="$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')"
    python3 -I -c '
import errno, fcntl, os, stat, sys, time
directory, label, installer, grace = sys.argv[1], sys.argv[2], int(sys.argv[3]), float(sys.argv[4])
token = sys.stdin.readline().strip()
if os.getppid() != installer or not token:
    sys.exit(1)  # the installer is gone already: take nothing
group = os.getpgrp()  # the installer and the commands it starts
os.setsid()  # out of that group, to watch it
path = os.path.join(directory, label + ".lock")
try:
    try:
        os.mkdir(directory, 0o700)
    except FileExistsError:
        pass
    meta = os.lstat(directory)
    if not stat.S_ISDIR(meta.st_mode) or meta.st_uid != os.getuid() or meta.st_mode & 0o077:
        sys.exit(3)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        sys.exit(4)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    marker = os.path.join(directory, ".%s.%d.held" % (label, installer))
    with os.fdopen(os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600), "w") as handle:
        handle.write(token)
except OSError as exc:
    sys.exit(5 if exc.errno in (errno.EWOULDBLOCK, errno.EAGAIN) else 6)
while os.getppid() == installer:
    time.sleep(0.2)
deadline = time.monotonic() + grace
while time.monotonic() < deadline:
    try:
        os.killpg(group, 0)
    except OSError:
        break  # nothing the installer started is left
    time.sleep(0.2)
' "$LOCK_DIR" "$1" "$$" "$LOCK_GRACE_SECONDS" <<<"$token" >/dev/null 2>&1 &
    LOCK_HOLDER=$!
    # The holder only opens files: its answer comes at once (30 s at most).
    for (( i = 0; i < 600; i++ )); do
        [[ "$(cat "$marker" 2>/dev/null)" == "$token" ]] && break
        kill -0 "$LOCK_HOLDER" 2>/dev/null || break
        /bin/sleep 0.05
    done
    if [[ "$(cat "$marker" 2>/dev/null)" == "$token" ]]; then
        rm -f "$marker"
        trap release_label_lock EXIT
        return 0
    fi
    kill "$LOCK_HOLDER" 2>/dev/null || true
    wait "$LOCK_HOLDER" 2>/dev/null || rc=$?
    LOCK_HOLDER=""
    case $rc in
        3) err "cannot use the lock directory $LOCK_DIR: it must be a directory of this user, closed to others (mode 0700)" ;;
        4) err "$LOCK_DIR/$1.lock is not a regular file" ;;
        5) err "another install, start or stop of $1 is running (lock $LOCK_DIR/$1.lock)" ;;
        *) err "cannot lock $LOCK_DIR/$1.lock" ;;
    esac
    return 1
}

release_label_lock() {
    kill "$LOCK_HOLDER" 2>/dev/null || true
    wait "$LOCK_HOLDER" 2>/dev/null || true
}

# Fails, unloading nothing, unless launchctl answers for label $1 in both
# domains (loaded, or not found). A domain it cannot read now is one the wait
# after a bootout could not confirm either: the job would be taken down and
# never started again. Install runs this before it unloads a working job.
launchd_answers() {
    local candidate out
    for candidate in "$GUI_DOMAIN" "$USER_DOMAIN"; do
        if ! out="$(launchctl_within "$PROBE_SECONDS" print "$candidate/$1" 2>&1)" && ! not_loaded_answer "$out"; then
            err "launchctl print $candidate/$1 failed: ${out//$'\n'/ }; $1 left as it is"
            return 1
        fi
    done
}

# Unload label $1 from both domains, and wait until launchd no longer lists it.
# launchctl bootout returns while the job is still exiting (its SIGTERM
# handler runs for seconds); bootstrapping the label before then fails with
# "Bootstrap failed: 5: Input/output error". launchd kills a job that has not
# exited 20 seconds after SIGTERM (ExitTimeOut), so 60 seconds is generous.
# The deadline is on a monotonic clock: slow launchctl probes count toward it,
# and a wall-clock step does not move it.
BOOTOUT_WAIT_SECONDS=60
boot_out() {
    local candidate deadline observed presence=unknown
    # Checked before anything is unloaded: without a clock the wait has no deadline.
    if ! monotonic_now >/dev/null; then
        err "python3 cannot read the monotonic clock; $1 left loaded"
        return 1
    fi
    # Bounded, so the deadline below always starts; only the wait decides.
    for candidate in "$GUI_DOMAIN" "$USER_DOMAIN"; do
        launchctl_within "$PROBE_SECONDS" bootout "$candidate/$1" >/dev/null 2>&1 || true
    done
    # A clock lost since the check above ends the wait at once (deadline_passed).
    deadline=$(( $(monotonic_now || echo 0) + BOOTOUT_WAIT_SECONDS ))
    # One deadline for every probe: each gets only what is left of the wait.
    while observed="$(label_presence "$1" "$deadline")"; [[ "$observed" != absent ]]; do
        [[ "$observed" == expired ]] || presence="$observed"
        if [[ "$observed" == expired ]] || deadline_passed "$deadline"; then
            if [[ "$presence" == loaded ]]; then
                err "$1 is still loaded ${BOOTOUT_WAIT_SECONDS}s after launchctl bootout"
            else
                err "$1 could not be confirmed unloaded ${BOOTOUT_WAIT_SECONDS}s after launchctl bootout (launchctl print failed)"
            fi
            return 1
        fi
        sleep 1
    done
}

# Bootstrap $PLIST into domain $1. When launchd refuses because another
# process loaded the label after the wait (a host's own recovery job, say),
# that registration may come from another plist: it is unloaded again and this
# plist bootstrapped once more, so the job always runs what this install
# wrote. Returns 1 when launchd refuses the bootstrap, 2 when the other
# registration did not leave (boot_out has said why).
BOOTSTRAP_SECONDS=30
bootstrap_plist() {
    local rc=0
    launchctl_within "$BOOTSTRAP_SECONDS" bootstrap "$1" "$PLIST" || rc=$?
    if (( rc == 0 )); then
        plist_is_ours "$1" || return 2
        return 0
    fi
    # A bootstrap that does not answer may still land: no unload, no fallback.
    if (( rc == 124 )); then
        err "launchctl bootstrap $1 did not answer within ${BOOTSTRAP_SECONDS}s"
        return 2
    fi
    # Did another process load the label meanwhile? Time for one probe per
    # domain: a stalled gui/ print must not leave user/ unasked.
    [[ "$(label_presence "$LABEL" "$(( $(monotonic_now || echo 0) + 2 * PROBE_SECONDS ))")" == loaded ]] || return 1
    # It is unloaded only where the wait can confirm it gone: both domains must answer.
    launchd_answers "$LABEL" || return 2
    # That process may have left its own plist at $PLIST: ours is staged now
    # (a full disk stops here) and published once it is gone.
    local staged
    staged="$(mktemp "$LAUNCH_AGENTS_DIR/.$LABEL.XXXXXX")" || { err "cannot stage the plist in $LAUNCH_AGENTS_DIR"; return 2; }
    if ! generate_plist "$1" > "$staged"; then
        rm -f "$staged"
        err "cannot stage the plist in $LAUNCH_AGENTS_DIR"
        return 2
    fi
    warn "$LABEL was loaded by another process during the install; unloading it again"
    if ! boot_out "$LABEL"; then
        rm -f "$staged"
        return 2
    fi
    if ! replace_file "$staged" "$PLIST"; then
        rm -f "$staged"
        err "cannot replace $PLIST; starting the job again from it"
        launchctl_within "$BOOTSTRAP_SECONDS" bootstrap "$1" "$PLIST" || true
        return 2
    fi
    rc=0
    launchctl_within "$BOOTSTRAP_SECONDS" bootstrap "$1" "$PLIST" || rc=$?
    if (( rc == 124 )); then
        err "launchctl bootstrap $1 did not answer within ${BOOTSTRAP_SECONDS}s"
        return 2
    fi
    (( rc == 0 )) || return 1
    plist_is_ours "$1" || return 2
}

# Write this install's plist for domain $1 to $PLIST in one step (a private
# mktemp file, then mv).
publish_plist() {
    local staged
    staged="$(mktemp "$LAUNCH_AGENTS_DIR/.$LABEL.XXXXXX")" || { err "cannot stage the plist in $LAUNCH_AGENTS_DIR"; return 1; }
    if ! generate_plist "$1" > "$staged" || ! replace_file "$staged" "$PLIST"; then
        rm -f "$staged"
        err "cannot write $PLIST"
        return 1
    fi
}

# Move file $1 to exactly path $2 (rename(2)): onto a directory at $2 it
# fails, where mv would move the file into it.
replace_file() {
    python3 -I -c 'import os, sys; os.replace(sys.argv[1], sys.argv[2])' "$1" "$2"
}

# The SHA-256 of $PLIST when it is a plist for this label (a regular file
# whose Label is $LABEL), else nothing: a rollback hands launchctl only the
# very plist it saw before the unload.
plist_digest() {
    python3 -I -c '
import hashlib, plistlib, sys
try:
    with open(sys.argv[1], "rb") as handle:
        data = handle.read()
    if plistlib.loads(data).get("Label") == sys.argv[2]:
        print(hashlib.sha256(data).hexdigest())
except Exception:
    pass
' "$PLIST" "$LABEL" 2>/dev/null || true
}

# Fail unless $PLIST can be replaced: it is moved aside and back, which needs
# what the publish after the unload needs (no immutable flag, no ACL denying
# its removal, a writable directory).
check_replaceable() {
    local aside="$LAUNCH_AGENTS_DIR/.$LABEL.probe.$$"
    [[ -e "$PLIST" ]] || return 0
    if ! replace_file "$PLIST" "$aside"; then
        err "cannot replace $PLIST; fix that before installing"
        return 1
    fi
    if ! replace_file "$aside" "$PLIST"; then
        err "cannot move $aside back to $PLIST; move it back by hand"
        return 1
    fi
}

# Whether $PLIST is still the plist this install writes for domain $1: a
# process that swapped it in while launchd read it must not pass for us.
plist_is_ours() {
    if ! cmp -s <(generate_plist "$1") "$PLIST"; then
        err "$PLIST was replaced by another process during the install"
        return 1
    fi
}

# Whether $PLIST can be replaced: one marked immutable or append-only
# (chflags) would make the move after the unload fail with the job down.
plist_replaceable() {
    [[ -e "$PLIST" ]] || return 0
    python3 -I -c '
import os, stat, sys
flags = getattr(os.stat(sys.argv[1]), "st_flags", 0)
sys.exit(1 if flags & (stat.UF_IMMUTABLE | stat.SF_IMMUTABLE | stat.UF_APPEND | stat.SF_APPEND) else 0)
' "$PLIST"
}

# The domain the installed plist was written for: user/ when it may load in
# the Background session (generate_plist writes "Background"; a host may keep
# [Aqua, Background]), else gui/. A plist parser reads it, so a binary plist
# counts too; one that cannot be parsed fails.
plist_domain() {
    python3 -I -c '
import plistlib, sys
with open(sys.argv[1], "rb") as handle:
    limit = plistlib.load(handle).get("LimitLoadToSessionType")
print(sys.argv[2] if limit == "Background" or (isinstance(limit, list) and "Background" in limit) else sys.argv[3])
' "$PLIST" "$USER_DOMAIN" "$GUI_DOMAIN"
}

is_loaded() {
    [[ -n "$(loaded_domain "$LABEL")" ]]
}

print_job() {
    local where
    where="$(loaded_domain "$1")"
    [[ -n "$where" ]] && launchctl_within "$PROBE_SECONDS" print "$where/$1" 2>/dev/null
}

is_running() {
    print_job "$LABEL" | grep -qE '^[[:space:]]*state = running$'
}

get_pid() {
    print_job "$LABEL" | awk '/^[[:space:]]*pid = / {print $3; exit}'
}

dashboard_is_running() {
    print_job "$DASHBOARD_LABEL" | grep -qE '^[[:space:]]*state = running$'
}

# /usr/bin/python3 on purpose: the installer is the thing that *creates* the
# newer interpreter's venv, so it must run on the stock one.
dashboard_cmd() {
    if [[ ! -f "$DASHBOARD_SCRIPT" ]]; then
        err "dashboard installer missing: $DASHBOARD_SCRIPT"
        return 1
    fi
    /usr/bin/python3 "$DASHBOARD_SCRIPT" --root "$ROOT" "$@"
}

generate_plist() {
    cat <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/python3</string>
    <string>-m</string>
    <string>code_review_service</string>
    <string>--config</string>
    <string>$ROOT/config/reviewer.json</string>
    <string>daemon</string>
  </array>
  <key>WorkingDirectory</key>
  <string>$ROOT</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
    <key>PYTHONPATH</key>
    <string>$ROOT</string>
  </dict>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>$OUT_LOG</string>
  <key>StandardErrorPath</key>
  <string>$ERR_LOG</string>
  <key>ThrottleInterval</key>
  <integer>10</integer>
EOF
    # launchd refuses a plist without the Background session type in user/
    # (error 5). A gui/ job keeps the default (Aqua), so it is never loaded a
    # second time, into user/, at boot.
    if [[ "${1:-}" == "$USER_DOMAIN" ]]; then
        cat <<EOF
  <key>LimitLoadToSessionType</key>
  <string>Background</string>
EOF
    fi
    cat <<EOF
</dict>
</plist>
EOF
}

cmd_status() {
    echo "=================================="
    echo "Review of Legends - Status"
    echo "=================================="

    if is_running; then
        pid="$(get_pid)"
        ok "Service is RUNNING${pid:+ (PID: $pid)}"
        if [[ -n "${pid:-}" ]]; then
            started="$(ps -p "$pid" -o lstart= 2>/dev/null || true)"
            [[ -n "$started" ]] && echo "  Started: $started"
        fi
    elif is_loaded; then
        warn "Service is LOADED but not running"
    else
        warn "Service is STOPPED"
    fi

    if dashboard_is_running; then
        ok "Dashboard is RUNNING (http://127.0.0.1:8840)"
    elif [[ -f "$DASHBOARD_PLIST" ]]; then
        warn "Dashboard is INSTALLED but not running (logs/dashboard.err.log)"
    else
        warn "Dashboard is NOT INSTALLED"
    fi

    echo ""
    echo "Service: $LABEL"
    echo "Web:     $DASHBOARD_LABEL"
    echo "Project: $ROOT"
    echo "Plist:   $PLIST"
    echo "State:   $STATE"
    echo "Work:    $WORK_DIR"
    echo "Logs:    $LOG_DIR"
    [[ -f "$PLIST" ]] && echo "Plist file: EXISTS" || warn "Plist file: NOT FOUND"

    echo ""
    echo "Recent stderr (last 10 lines):"
    echo "---"
    tail -n 10 "$ERR_LOG" 2>/dev/null || echo "  (no stderr log)"
}

# Two daemons on one tree would poll the same repositories and share one
# state file, so reviews would be posted twice. Refuse to install when any other
# LaunchAgent already runs from this tree (for example after the labels in
# config/deploy.env changed): remove that job first, then install.
refuse_other_jobs_for_root() {
    local plist dir other root_physical
    [[ -x /usr/bin/plutil ]] || return 0
    root_physical="$(cd "$ROOT" && pwd -P)"
    for plist in "$LAUNCH_AGENTS_DIR"/*.plist; do
        [[ -f "$plist" ]] || continue
        [[ "$plist" == "$PLIST" || "$plist" == "$DASHBOARD_PLIST" ]] && continue
        dir="$(/usr/bin/plutil -extract WorkingDirectory raw -o - "$plist" 2>/dev/null || true)"
        [[ -n "$dir" && -d "$dir" ]] || continue
        # Compare physical paths: /tmp and /private/tmp (or a symlinked tree)
        # name the same directory.
        [[ "$(cd "$dir" && pwd -P)" == "$root_physical" ]] || continue
        other="$(/usr/bin/plutil -extract Label raw -o - "$plist" 2>/dev/null || basename "$plist" .plist)"
        err "another LaunchAgent ($other, $plist) already runs from $ROOT; uninstall it before installing $LABEL"
        return 1
    done
}

cmd_install() {
    info "Installing $LABEL as LaunchAgent..."
    ensure_dirs
    refuse_other_jobs_for_root
    # Before anything is written or unloaded: the wait after the bootout must
    # be able to see both domains, or the job would stay down.
    launchd_answers "$LABEL" || return 1
    local domain previous previous_digest rc=0
    if ! domain="$(loaded_domain "$LABEL")"; then
        err "launchctl did not answer for $LABEL; left as it is"
        return 1
    fi
    # Where the job ran and the plist it ran from: all a rollback may restore.
    previous="$domain"
    previous_digest="$(plist_digest)"
    [[ -n "$domain" ]] || domain="$(install_domain)"
    # Staged in a new private file (mktemp: created exclusively, mode 0600)
    # and published only once the old job is gone: a failed install leaves
    # the installed plist as it was.
    local staged
    if [[ -d "$PLIST" ]]; then
        err "$PLIST is a directory; remove it before installing"
        return 1
    fi
    if ! plist_replaceable; then
        err "$PLIST is marked immutable or append-only (chflags); clear the flag before installing"
        return 1
    fi
    check_replaceable || return 1
    staged="$(mktemp "$LAUNCH_AGENTS_DIR/.$LABEL.XXXXXX")" || { err "cannot stage the plist in $LAUNCH_AGENTS_DIR"; return 1; }
    if ! generate_plist "$domain" > "$staged" || ! boot_out "$LABEL"; then
        rm -f "$staged"
        return 1
    fi
    if ! replace_file "$staged" "$PLIST"; then
        # The old job is down: start it again where it ran, from the plist it
        # ran from. A job that was not loaded stays unloaded.
        rm -f "$staged"
        err "cannot replace $PLIST; starting the job again from the installed plist"
        if [[ -n "$previous" && -n "$previous_digest" && "$(plist_digest)" == "$previous_digest" ]] \
            && launchctl_within "$BOOTSTRAP_SECONDS" bootstrap "$previous" "$PLIST"; then
            launchctl_within "$BOOTSTRAP_SECONDS" kickstart -k "$previous/$LABEL" || true
        fi
        return 1
    fi

    bootstrap_plist "$domain" || rc=$?
    if (( rc == 1 )) && [[ "$domain" == "$GUI_DOMAIN" ]]; then
        # A process in the background session (a deploy runner started before
        # anyone logged in) cannot reach gui/ even while a console login exists.
        warn "launchctl bootstrap $GUI_DOMAIN failed; installing into $USER_DOMAIN"
        domain="$USER_DOMAIN"
        publish_plist "$domain" || return 1
        rc=0
        bootstrap_plist "$domain" || rc=$?
    fi
    if (( rc != 0 )); then
        (( rc == 2 )) || err "launchctl bootstrap $domain failed"
        return 1
    fi
    launchctl_within "$BOOTSTRAP_SECONDS" kickstart -k "$domain/$LABEL"
    sleep 2

    if is_running; then
        ok "Service installed and started (PID: $(get_pid))"
    else
        warn "Service installed but not running. Check: $ERR_LOG"
        echo "Logs:  $OUT_LOG and $ERR_LOG"
        echo "State: $STATE"
        return 1
    fi
    echo "Logs:  $OUT_LOG and $ERR_LOG"
    echo "State: $STATE"

    # Every install of the daemon installs the dashboard too, and a dashboard
    # failure fails the install: "deployed together" has to be enforced here,
    # not left to whoever edits the workflow next.
    info "Installing $DASHBOARD_LABEL (admin dashboard web)..."
    dashboard_cmd install "$@"
}

cmd_uninstall() {
    info "Uninstalling $LABEL..."
    dashboard_cmd uninstall || warn "dashboard uninstall reported a problem; continuing"
    boot_out "$LABEL"
    rm -f "$PLIST"
    ok "Service uninstalled"
    # Nothing under data/ is removed: state.json is the idempotency ledger and
    # data/dashboard.sqlite3 holds the review attempt history. The dashboard
    # settings file (with the OAuth client secret) lives outside this tree and
    # is left untouched as well.
    info "State, review history and logs preserved under: $ROOT"
}

# The web app is its own launchd job, so it can be down while the daemon is
# fine (crash, manual stop). Every start path repairs it, not just a cold one.
start_dashboard() {
    if [[ -f "$DASHBOARD_PLIST" ]]; then
        dashboard_cmd start
    else
        warn "Dashboard not installed yet (no $DASHBOARD_PLIST). Run './service.sh install'."
    fi
}

cmd_start() {
    info "Starting $LABEL..."
    ensure_dirs
    if is_running; then
        warn "Service is already running"
        start_dashboard
        return 0
    fi
    if [[ ! -f "$PLIST" ]]; then
        err "Plist not found. Run './service.sh install' first."
        return 1
    fi
    local domain
    if ! domain="$(loaded_domain "$LABEL")"; then
        err "launchctl did not answer for $LABEL; left as it is"
        return 1
    fi
    if [[ -z "$domain" ]]; then
        if ! domain="$(plist_domain)"; then
            err "$PLIST cannot be read; run './service.sh install' to rewrite it"
            return 1
        fi
        launchctl_within "$BOOTSTRAP_SECONDS" bootstrap "$domain" "$PLIST"
    fi
    launchctl_within "$BOOTSTRAP_SECONDS" kickstart -k "$domain/$LABEL"
    sleep 2
    if is_running; then
        ok "Service started (PID: $(get_pid))"
    else
        err "Failed to start. Check: $ERR_LOG"
        return 1
    fi
    start_dashboard
}

cmd_stop() {
    info "Stopping $DASHBOARD_LABEL..."
    if [[ -f "$DASHBOARD_PLIST" ]]; then
        local rc=0
        dashboard_cmd stop || rc=$?
        # 75: another install, start or stop of the dashboard is running.
        if (( rc == 75 )); then
            err "another install, start or stop of $DASHBOARD_LABEL is running; $LABEL left as it is"
            return 1
        fi
        (( rc == 0 )) || warn "dashboard stop reported a problem; continuing"
    fi
    info "Stopping $LABEL..."
    # Only a positive "not found" counts as not loaded: a failed probe goes on
    # to the bootout, whose wait then reports what it could not confirm.
    if [[ "$(label_presence "$LABEL" "$(( $(monotonic_now || echo 0) + 2 * PROBE_SECONDS ))")" == absent ]]; then
        warn "Service is not loaded"
        return 0
    fi
    # boot_out fails, saying why, when it cannot confirm the job gone.
    if boot_out "$LABEL"; then
        ok "Service stopped"
    else
        err "Failed to stop service"
        return 1
    fi
}

cmd_restart() {
    # Propagate stop failures: if launchctl refuses to unload the job,
    # cmd_start would see "already running" and report success while the old
    # process keeps serving stale code/config.
    if is_loaded; then
        cmd_stop
    fi
    sleep 1
    cmd_start
}

cmd_logs() {
    log_type="${1:-err}"
    lines="${2:-50}"
    case "$log_type" in
        out|stdout)
            echo "=== $OUT_LOG (last $lines lines) ==="
            tail -n "$lines" "$OUT_LOG" 2>/dev/null || echo "  (no stdout log)"
            ;;
        err|stderr)
            echo "=== $ERR_LOG (last $lines lines) ==="
            tail -n "$lines" "$ERR_LOG" 2>/dev/null || echo "  (no stderr log)"
            ;;
        follow|f)
            echo "=== Following $ERR_LOG (Ctrl+C to stop) ==="
            tail -f "$ERR_LOG"
            ;;
        all)
            echo "=== $OUT_LOG (last $lines lines) ==="
            tail -n "$lines" "$OUT_LOG" 2>/dev/null || echo "  (no stdout log)"
            echo ""
            echo "=== $ERR_LOG (last $lines lines) ==="
            tail -n "$lines" "$ERR_LOG" 2>/dev/null || echo "  (no stderr log)"
            ;;
        *)
            echo "Usage: ./service.sh logs [out|err|follow|all] [lines]"
            return 1
            ;;
    esac
}

cmd_doctor() {
    "$ROOT/bin/code-review-service" doctor
}

case "$COMMAND" in
    install|uninstall|start|stop|restart) take_label_lock "$LABEL" || exit 1 ;;
esac

case "$COMMAND" in
    status) cmd_status ;;
    start) cmd_start ;;
    stop) cmd_stop ;;
    restart) cmd_restart ;;
    install) cmd_install "$@" ;;
    uninstall) cmd_uninstall ;;
    logs) cmd_logs "$@" ;;
    doctor) cmd_doctor ;;
    dashboard) dashboard_cmd "$@" ;;
    labels) printf 'service=%s\ndashboard=%s\n' "$LABEL" "$DASHBOARD_LABEL" ;;
    *)
        echo "Review of Legends - Service Manager"
        echo ""
        echo "Usage: ./service.sh <command> [args]"
        echo ""
        echo "Commands:"
        echo "  status      Show service status"
        echo "  start       Start the service"
        echo "  stop        Stop the service"
        echo "  restart     Restart the service"
        echo "  install     Install/update LaunchAgent (daemon + dashboard)"
        echo "  uninstall   Remove LaunchAgent (data preserved)"
        echo "  logs        View logs [out|err|follow|all] [lines]"
        echo "  doctor      Run service doctor"
        echo "  dashboard   Dashboard subcommand (preflight|install|verify|start|stop|uninstall)"
        echo "  labels      Print the launchd labels (config/deploy.env)"
        echo ""
        echo "Examples:"
        echo "  ./service.sh status"
        echo "  ./service.sh logs all 100"
        echo "  ./service.sh logs follow"
        echo "  ./service.sh dashboard verify"
        ;;
esac
