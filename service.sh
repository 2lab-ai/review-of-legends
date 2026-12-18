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

# The domain label $1 is loaded in now; nothing when it is not loaded. A
# domain that does not answer does not stop the search; the function fails
# only when no domain has the label and one did not answer. With $2 "strict"
# both domains must answer (loaded, or not found): it fails, saying which did
# not, otherwise. A domain launchctl cannot read now is one the wait after a
# bootout could not confirm either, so install checks this before it writes
# or unloads anything.
loaded_domain() {
    local candidate out loaded="" unknown=0
    for candidate in "$GUI_DOMAIN" "$USER_DOMAIN"; do
        if out="$(launchctl_within "$PROBE_SECONDS" print "$candidate/$1" 2>&1)"; then
            [[ -n "$loaded" ]] || loaded="$candidate"
            [[ "${2:-}" == strict ]] || break
        elif ! not_loaded_answer "$out"; then
            if [[ "${2:-}" == strict ]]; then
                # stderr: callers read the domain from stdout.
                err "launchctl print $candidate/$1 failed: ${out//$'\n'/ }; $1 left as it is" >&2
                return 1
            fi
            unknown=1
        fi
    done
    echo "$loaded"
    [[ -n "$loaded" ]] || (( ! unknown ))
}

# Seconds on a clock that wall-clock adjustments do not move, the same in
# every process: CLOCK_MONOTONIC. (time.monotonic() will not do: the macOS
# /usr/bin/python3 counts it from the interpreter's own start.) Fails,
# printing nothing, when it cannot be read. -I: no module is imported from the
# working directory.
monotonic_now() {
    python3 -I -c 'import time; print(int(time.clock_gettime(time.CLOCK_MONOTONIC)))' 2>/dev/null
}

# Run launchctl for at most $1 seconds. macOS has no timeout(1): python3's
# subprocess.run kills launchctl (SIGKILL, which it cannot ignore) at the
# limit. Its output (stdout and stderr together) is passed on only when it
# finished: a probe cut off says only that, so a partial "Could not find
# service" cannot pass for an answer. A launchctl that cannot be started at
# all exits 125 with a line saying so. launchctl gets the label lock's
# descriptor (9, take_label_lock) when it is open: a call still running after
# this shell is killed keeps the lock until it ends.
launchctl_within() {
    python3 -I -c '
import os, subprocess, sys
try:
    os.fstat(9)
    lock = (9,)
except OSError:
    lock = ()
try:
    done = subprocess.run(sys.argv[2:], timeout=float(sys.argv[1]), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          pass_fds=lock)
except subprocess.TimeoutExpired:
    print("launchctl did not answer within %s s" % sys.argv[1])
    sys.exit(124)
except OSError as exc:
    print("launchctl could not be started: %s" % exc)
    sys.exit(125)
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
# others. This shell holds it on descriptor 9 for as long as it runs: flock
# belongs to the open file, which python3 locks and leaves open here (the
# "exec 9>file; flock 9" pattern). The commands it starts inherit it, and
# launchctl_within hands it on to launchctl, so a launchctl call still running
# after this shell is killed keeps the lock until it ends.
LOCK_DIR="$HOME/.review-of-legends-locks"
take_label_lock() {
    local path="$LOCK_DIR/$1.lock" answer
    if ! answer="$(python3 -I -c '
import os, stat, sys
directory = sys.argv[1]
try:
    os.mkdir(directory, 0o700)
except FileExistsError:
    pass
except OSError as exc:
    sys.exit("cannot use the lock directory %s: %s" % (directory, exc))
meta = os.lstat(directory)
if not stat.S_ISDIR(meta.st_mode) or meta.st_uid != os.getuid() or meta.st_mode & 0o077:
    sys.exit("cannot use the lock directory %s: it must be a directory of this user, closed to others (mode 0700)"
             % directory)
# Before the shell opens it (opening a FIFO would block), and created 0600:
# the shell would create it with its umask.
try:
    os.close(os.open(sys.argv[2], os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
except FileExistsError:
    pass
except OSError as exc:
    sys.exit("cannot create the lock file %s: %s" % (sys.argv[2], exc))
meta = os.lstat(sys.argv[2])
if not stat.S_ISREG(meta.st_mode):
    sys.exit("%s is not a regular file" % sys.argv[2])
if meta.st_uid != os.getuid() or meta.st_mode & 0o077:
    sys.exit("%s must be owned by this user and closed to others (mode 0600)" % sys.argv[2])
' "$LOCK_DIR" "$path" 2>&1)"; then
        err "$answer"
        return 1
    fi
    if ! { exec 9>>"$path"; } 2>/dev/null; then
        err "cannot open the lock file $path"
        return 1
    fi
    if ! answer="$(python3 -I -c '
import errno, fcntl, os, stat, sys
path, label = sys.argv[1], sys.argv[2]
try:
    meta, held = os.lstat(path), os.fstat(9)
    if not stat.S_ISREG(meta.st_mode) or (meta.st_dev, meta.st_ino) != (held.st_dev, held.st_ino):
        sys.exit("%s is not a regular file" % path)
    fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
except OSError as exc:
    if exc.errno in (errno.EWOULDBLOCK, errno.EAGAIN):
        sys.exit("another install, start or stop of %s is running (lock %s)" % (label, path))
    sys.exit("cannot lock %s: %s" % (path, exc))
' "$path" "$1" 2>&1)"; then
        exec 9>&-
        err "$answer"
        return 1
    fi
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
    local candidate deadline observed now presence=unknown
    # Checked before anything is unloaded: without a clock the wait has no deadline.
    if ! monotonic_now >/dev/null; then
        err "python3 cannot read the monotonic clock; $1 left loaded"
        return 1
    fi
    # Bounded, so the deadline below always starts; only the wait decides.
    for candidate in "$GUI_DOMAIN" "$USER_DOMAIN"; do
        launchctl_within "$PROBE_SECONDS" bootout "$candidate/$1" >/dev/null 2>&1 || true
    done
    # A clock lost since the check above ends the wait at once.
    deadline=$(( $(monotonic_now || echo 0) + BOOTOUT_WAIT_SECONDS ))
    # One deadline for every probe: each gets only what is left of the wait.
    while observed="$(label_presence "$1" "$deadline")"; [[ "$observed" != absent ]]; do
        [[ "$observed" == expired ]] || presence="$observed"
        if [[ "$observed" == expired ]] || ! now="$(monotonic_now)" || (( now >= deadline )); then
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

# Bootstrap $PLIST into domain $1. Returns 1 when launchd refuses it and the
# label is loaded nowhere (the caller may fall back to user/), 2 on any other
# failure, said here: the bootstrap did not answer (it may still land: no
# unload, no fallback); another process loaded the label meanwhile (an install
# does not compete with another loader: that job is left as it is, see
# docs/operations.md); or $PLIST was replaced while launchd read it (the job
# launchd loaded from it is unloaded again).
BOOTSTRAP_SECONDS=30
bootstrap_plist() {
    local rc=0 out
    out="$(launchctl_within "$BOOTSTRAP_SECONDS" bootstrap "$1" "$PLIST" 2>&1)" || rc=$?
    [[ -z "$out" ]] || echo "$out"
    # Never reached launchd: not a refusal, so no fallback.
    if (( rc == 125 )) && [[ "$out" == "launchctl could not be started:"* ]]; then
        err "launchctl bootstrap $1 could not run"
        return 2
    fi
    if (( rc == 124 )); then
        err "launchctl bootstrap $1 did not answer within ${BOOTSTRAP_SECONDS}s"
        return 2
    fi
    if (( rc != 0 )); then
        # Time for one probe per domain: a stalled gui/ print must not leave user/ unasked.
        case "$(label_presence "$LABEL" "$(( $(monotonic_now || echo 0) + 2 * PROBE_SECONDS ))")" in
            absent) return 1 ;;
            loaded) err "$LABEL was loaded by another process during the install; left as it is" ;;
            *) err "launchctl bootstrap $1 failed, and launchctl cannot tell whether $LABEL was loaded meanwhile; left as it is" ;;
        esac
        return 2
    fi
    if ! plist_is_ours "$1"; then
        err "$PLIST was replaced by another process during the install; unloading $LABEL again"
        boot_out "$LABEL" || true
        return 2
    fi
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

# Copy the installed plist to a new private file beside it, so it can go back,
# and print that file's path (nothing when there is no plist). It must be a
# regular file (a link would be cut by the rename), this user's, writable by
# nobody else (launchd would not load it), and readable: it is opened without
# following links and checked on that descriptor (a hard link would be cut by
# the rename too), and the copy, with the plist's mode, is written through the
# descriptor its temporary file was made with. Fails, saying why, otherwise.
save_plist() {
    python3 -I -c '
import errno, os, shutil, stat, sys, tempfile
path = sys.argv[1]
try:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
except FileNotFoundError:
    sys.exit(0)
except OSError as exc:
    if exc.errno == errno.ELOOP:
        sys.exit("%s is not a regular file (a symbolic link); put the plist itself there before installing" % path)
    sys.exit("cannot keep a copy of %s: %s" % (path, exc))
meta = os.fstat(fd)
if stat.S_ISDIR(meta.st_mode):
    sys.exit("%s is a directory; remove it before installing" % path)
if not stat.S_ISREG(meta.st_mode):
    sys.exit("%s is not a regular file; put the plist itself there before installing" % path)
if meta.st_nlink > 1:
    sys.exit("%s has other hard links; put a plist of its own there before installing" % path)
if meta.st_uid != os.getuid() or meta.st_mode & 0o022:
    sys.exit("%s must be owned by this user and writable by nobody else; fix it before installing" % path)
copy = None
try:
    with os.fdopen(fd, "rb") as source, tempfile.NamedTemporaryFile(
            dir=os.path.dirname(path), prefix="." + os.path.basename(path)[:-len(".plist")] + ".", delete=False) as copy:
        shutil.copyfileobj(source, copy)
        os.fchmod(copy.fileno(), stat.S_IMODE(meta.st_mode))
except OSError as exc:
    if copy is not None:
        os.unlink(copy.name)
    sys.exit("cannot keep a copy of %s: %s" % (path, exc))
print(copy.name)
' "$PLIST"
}

# Whether $PLIST is still the plist this install writes for domain $1. Read
# without following a link and without blocking: a FIFO there is not ours.
plist_is_ours() {
    generate_plist "$1" | python3 -I -c '
import os, stat, sys
try:
    fd = os.open(sys.argv[1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
except OSError:
    sys.exit(1)
with os.fdopen(fd, "rb") as handle:
    if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
        sys.exit(1)
    sys.exit(0 if handle.read() == sys.stdin.buffer.read() else 1)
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
    # be able to see both domains, or the job would stay down. The answer also
    # says where the job is.
    local domain backup="" rc=0
    domain="$(loaded_domain "$LABEL" strict)" || return 1
    [[ -n "$domain" ]] || domain="$(install_domain)"
    # The installed plist is kept aside, to go back if the old job does not leave.
    if ! backup="$(save_plist 2>&1)"; then
        err "$backup"
        return 1
    fi
    # Published (in one step) before anything is unloaded: a write that fails
    # (a full or read-only disk, an immutable plist) leaves the job running.
    if ! publish_plist "$domain"; then
        [[ -z "$backup" ]] || rm -f "$backup" || true
        return 1
    fi
    if ! boot_out "$LABEL"; then
        # The old job is still listed: its plist goes back, unless another
        # process has replaced this install's plist meanwhile.
        if ! plist_is_ours "$domain"; then
            err "$PLIST was replaced by another process during the install; left as it is${backup:+ (the old plist is at $backup)}"
        elif [[ -n "$backup" ]]; then
            replace_file "$backup" "$PLIST" || err "cannot put the old plist back; it is at $backup"
        else
            rm -f "$PLIST"
        fi
        return 1
    fi
    # Cleanup only: a copy that cannot be removed must not stop the restart.
    [[ -z "$backup" ]] || rm -f "$backup" || true

    bootstrap_plist "$domain" || rc=$?
    if (( rc == 1 )) && [[ "$domain" == "$GUI_DOMAIN" ]]; then
        # A process in the background session (a deploy runner started before
        # anyone logged in) cannot reach gui/ even while a console login exists.
        warn "launchctl bootstrap $GUI_DOMAIN failed; installing into $USER_DOMAIN"
        if ! plist_is_ours "$domain"; then
            err "$PLIST was replaced by another process during the install; left as it is"
            return 1
        fi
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
    local rc=0
    info "Stopping $DASHBOARD_LABEL..."
    # Whenever the installer is there, plist or not: a first dashboard install
    # holds the lock before it publishes the plist.
    if [[ -f "$DASHBOARD_SCRIPT" ]]; then
        dashboard_cmd stop || rc=$?
        # 75: another install, start or stop of the dashboard is running.
        if (( rc == 75 )); then
            err "another install, start or stop of $DASHBOARD_LABEL is running; $LABEL left as it is"
            return 1
        fi
        (( rc == 0 )) || warn "dashboard stop failed; stopping $LABEL all the same"
    elif [[ -f "$DASHBOARD_PLIST" ]]; then
        err "$DASHBOARD_PLIST is installed but $DASHBOARD_SCRIPT is missing; stopping $LABEL all the same"
        rc=1
    fi
    info "Stopping $LABEL..."
    # Only a positive "not found" counts as not loaded: a failed probe goes on
    # to the bootout, whose wait then reports what it could not confirm.
    if [[ "$(label_presence "$LABEL" "$(( $(monotonic_now || echo 0) + 2 * PROBE_SECONDS ))")" == absent ]]; then
        warn "Service is not loaded"
    # boot_out fails, saying why, when it cannot confirm the job gone.
    elif boot_out "$LABEL"; then
        ok "Service stopped"
    else
        err "Failed to stop service"
        return 1
    fi
    # The dashboard's failure fails the stop too, once the daemon is handled.
    if (( rc != 0 )); then
        err "$DASHBOARD_LABEL was not stopped"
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
