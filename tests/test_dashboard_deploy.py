"""Deployment coupling tests for the admin dashboard (W5).

Everything here is static text analysis or runs against mocked seams: no
``launchctl``, no ``pip``, no network, no writes outside a temp dir. The
subprocess seam is ``install_dashboard.run``; the HTTP seam is
``install_dashboard.http_probe``.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import importlib.util
import io
import json
import os
import plistlib
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SCRIPT = ROOT / "scripts" / "install-dashboard.py"
CI_SCRIPT = ROOT / "scripts" / "dashboard-ci.py"
SERVICE_SH = ROOT / "service.sh"


def load_installer():
    spec = importlib.util.spec_from_file_location("install_dashboard", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_ci():
    spec = importlib.util.spec_from_file_location("dashboard_ci", CI_SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


mod = load_installer()
ci = load_ci()


class FakeRun:
    """Records commands instead of executing them.

    ``python -m venv <dir>`` creates the directory tree so the installer's
    post-conditions (marker file, interpreter path) can be asserted without a
    real venv build.
    """

    def __init__(self, version_output: str = "3.12"):
        self.calls = []
        # "domain/label" targets whose print fails with an unrelated error.
        self.print_errors = set()
        self.print_errors_once = set()  # the same, for the next print of each target only
        self.timeouts = []  # (command, its time limit)
        self.version_output = version_output
        # What ``launchctl print`` reports as the loaded job's program; None: no program line.
        self.loaded_program = None
        # False: a host with no console login (``launchctl print gui/<uid>`` fails).
        self.gui = True
        # "domain/label" targets booted out and not bootstrapped since: launchctl print says not loaded.
        self.unloaded = set()

    def __call__(self, cmd, check=True, capture=False, timeout=None):
        cmd = [str(part) for part in cmd]
        self.calls.append(cmd)
        self.timeouts.append((cmd, timeout))
        stdout = ""
        if "-m" in cmd and "venv" in cmd:
            target = Path(cmd[-1])
            (target / "bin").mkdir(parents=True, exist_ok=True)
            (target / "bin" / "python").write_text("#!/bin/sh\n", encoding="utf-8")
        elif len(cmd) >= 3 and cmd[1] == "-c":
            stdout = self.version_output + "\n"
        elif cmd[:2] == ["launchctl", "print"] and not self.gui and cmd[2].startswith("gui/"):
            return subprocess.CompletedProcess(cmd, 112, stdout="Could not find domain for user gui\n", stderr="")
        elif cmd[:2] == ["launchctl", "print"] and (cmd[2] in self.print_errors or cmd[2] in self.print_errors_once):
            self.print_errors_once.discard(cmd[2])
            return subprocess.CompletedProcess(cmd, 1, stdout="Could not print domain: 1: Operation not permitted\n", stderr="")
        elif cmd[:2] == ["launchctl", "bootout"]:
            self.unloaded.add(cmd[2])
        elif cmd[:2] == ["launchctl", "bootstrap"]:
            self.unloaded = {target for target in self.unloaded if not target.startswith(cmd[2] + "/")}
        elif cmd[:2] == ["launchctl", "print"] and cmd[2] in self.unloaded:
            return subprocess.CompletedProcess(cmd, 113, stdout="Could not find service\n", stderr="")
        elif cmd[:2] == ["launchctl", "print"] and self.loaded_program:
            stdout = "\tstate = running\n\tprogram = %s\n" % self.loaded_program
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    def commands_containing(self, needle: str):
        """Commands with ``needle`` as a whole argument (``-m pip``, ``-m venv``).

        Not a substring of one: a temp dir such as ``tmpipxs_4hd`` contains
        "pip", and every venv path contains "venv".
        """
        return [cmd for cmd in self.calls if needle in cmd]


def lock_is_free(lock: Path) -> bool:
    """Whether another open of ``lock`` could take its flock now."""
    with lock.open("a") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False


@contextlib.contextmanager
def within(seconds: int):
    """Fail the test (instead of hanging it) when the block runs longer than ``seconds``."""
    def expired(signum, frame):
        raise AssertionError("still running after %ds (blocked?)" % seconds)

    previous = signal.signal(signal.SIGALRM, expired)
    signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


def _kill_quietly(pid: int) -> None:
    with contextlib.suppress(OSError):
        os.kill(pid, signal.SIGKILL)


def make_tree(root: Path, version: str = "deploy-main-20260911055934-2252e94") -> Path:
    (root / "code_review_service").mkdir(parents=True, exist_ok=True)
    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / "data").mkdir(parents=True, exist_ok=True)
    (root / "VERSION").write_text(version + "\n", encoding="utf-8")
    (root / "requirements-dashboard.txt").write_text("starlette==1.6.0\n", encoding="utf-8")
    return root


class ServiceShContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.text = SERVICE_SH.read_text(encoding="utf-8")

    def test_syntax(self) -> None:
        subprocess.run(["bash", "-n", str(SERVICE_SH)], check=True)

    def test_daemon_still_runs_stock_python3(self) -> None:
        self.assertIn("<string>/usr/bin/python3</string>", self.text)
        self.assertIn("ai.2lab.review-of-legends", self.text)

    def test_install_also_installs_dashboard(self) -> None:
        install = self.text.split("cmd_install()", 1)[1].split("cmd_uninstall()", 1)[0]
        self.assertIn("dashboard_cmd install", install)

    def test_stop_and_uninstall_account_for_dashboard(self) -> None:
        stop = self.text.split("cmd_stop()", 1)[1].split("cmd_restart()", 1)[0]
        self.assertIn("dashboard_cmd stop", stop)
        uninstall = self.text.split("cmd_uninstall()", 1)[1].split("cmd_start()", 1)[0]
        self.assertIn("dashboard_cmd uninstall", uninstall)

    def test_uninstall_never_deletes_data(self) -> None:
        uninstall = self.text.split("cmd_uninstall()", 1)[1].split("cmd_start()", 1)[0]
        self.assertNotIn("rm -rf", uninstall)
        self.assertNotIn("$DATA_DIR", uninstall.replace("preserved", ""))

    def test_dashboard_passthrough_command(self) -> None:
        self.assertIn("dashboard) dashboard_cmd \"$@\" ;;", self.text)

    def test_install_forwards_operator_flags(self) -> None:
        self.assertIn("install) cmd_install \"$@\" ;;", self.text)
        self.assertIn("dashboard_cmd install \"$@\"", self.text)

    def test_start_repairs_dashboard_even_when_daemon_already_running(self) -> None:
        # Codex P2 on PR #12: the early "already running" return skipped the
        # dashboard, so `start` reported success with the web job down.
        start = self.text.split("cmd_start()", 1)[1].split("cmd_stop()", 1)[0]
        already = start.split("already running", 1)[1].split("return 0", 1)[0]
        self.assertIn("start_dashboard", already)
        helper = self.text.split("start_dashboard()", 1)[1].split("}", 1)[0]
        self.assertIn("dashboard_cmd start", helper)


#: A launchctl stand-in with state: which domain/label pairs are loaded, and
#: whether the host has a console login (a gui/ domain). Every call is logged.
FAKE_LAUNCHCTL = r"""#!/bin/sh
state="$FAKE_LAUNCHD"
echo "$@" >> "$state/log"
key=$(printf '%s' "$2" | tr '/' '_')
# Whether another process could take the label lock now: "held" only on EWOULDBLOCK.
lock_check() {
  python3 -I -c '
import errno, fcntl, sys
try:
    fcntl.flock(open(sys.argv[1], "a"), fcntl.LOCK_EX | fcntl.LOCK_NB)
    print("free")
except OSError as exc:
    print("held" if exc.errno in (errno.EWOULDBLOCK, errno.EAGAIN) else "error")
' "$HOME/.review-of-legends-locks/$1.lock" 2>/dev/null || echo error
}
case "$1" in
  print)
    case "$2" in
      gui/*/*|user/*/*)
        if [ -f "$state/print-error-until" ] && [ "$(cat "$state/clock")" -lt "$(cat "$state/print-error-until")" ]; then
          echo "Could not print domain: 1: Operation not permitted"; exit 1
        fi
        # "print-error-after-refusal" holding gui or user: label prints there fail once a bootstrap was refused.
        if [ -f "$state/print-error-after-refusal" ] && [ -f "$state/refused-once" ] && [ "${2%%/*}" = "$(cat "$state/print-error-after-refusal")" ]; then
          echo "Could not print domain: 1: Operation not permitted"; exit 1
        fi
        # "print-error-domain" holding gui or user: every label print in that domain fails.
        if [ -f "$state/print-error-domain" ] && [ "${2%%/*}" = "$(cat "$state/print-error-domain")" ]; then
          echo "Could not print domain: 1: Operation not permitted"; exit 1
        fi
        # No console login: no gui/ domain, which launchctl says for a label in it too.
        case "$2" in gui/*) [ -f "$state/gui" ] || { echo "Could not find domain for user gui: $(id -u)"; exit 112; } ;; esac
        # "slow-gui" holding FROM UNTIL: from FROM on, a gui/ label print answers "not found" at UNTIL.
        case "$2" in gui/*)
          if [ -f "$state/slow-gui" ]; then
            read from until < "$state/slow-gui"
            if [ "$(cat "$state/clock")" -ge "$from" ]; then echo "$until" > "$state/clock"; echo "Could not find service"; exit 113; fi
          fi ;;
        esac
        # "print-error-after-bootout" holding UNTIL (empty: for ever): prints fail after a bootout.
        if [ -f "$state/print-error-after-bootout" ] && [ -f "$state/booted-out" ]; then
          until=$(cat "$state/print-error-after-bootout")
          if [ -z "$until" ] || [ "$(cat "$state/clock")" -lt "$until" ]; then
            echo "Could not print domain: 1: Operation not permitted"; exit 1
          fi
        fi
        # "stall-gui" holding FROM UNTIL: from FROM on, a gui/ label print hangs until UNTIL, then is cut off.
        case "$2" in gui/*)
          if [ -f "$state/stall-gui" ]; then
            read from until < "$state/stall-gui"
            if [ "$(cat "$state/clock")" -ge "$from" ]; then echo "$until" > "$state/clock"; echo "cut off"; exit 142; fi
          fi ;;
        esac
        # "stall-gui-after-refusal" holding N: the first gui/ label print after a refused bootstrap
        # hangs for N simulated seconds, then is cut off.
        case "$2" in gui/*)
          if [ -f "$state/stall-gui-after-refusal" ] && [ -f "$state/refused" ]; then
            rm -f "$state/refused"
            echo $(( $(cat "$state/clock") + $(cat "$state/stall-gui-after-refusal") )) > "$state/clock"; echo "cut off"; exit 142
          fi ;;
        esac
        # "reload-gui" holding T: from T on, the label is loaded in gui/ (empty until then) by the
        # host's recovery job.
        if [ -f "$state/reload-gui" ] && [ "$(cat "$state/clock")" -ge "$(cat "$state/reload-gui")" ]; then
          rm -f "$state/reload-gui"; touch "$state/gui_$(id -u)_${2##*/}"
        fi
        # "stall" holding N: after a bootout, a label print hangs for N simulated seconds, or until
        # the probe's limit (FAKE_PROBE_LIMIT, from the python3 stand-in) cuts it off.
        if [ -f "$state/stall" ] && [ -f "$state/booted-out" ]; then
          cat "$state/clock" >> "$state/stalled-at"
          n=$(cat "$state/stall"); [ "${FAKE_PROBE_LIMIT:-$n}" -lt "$n" ] && n=$FAKE_PROBE_LIMIT
          echo $(( $(cat "$state/clock") + n )) > "$state/clock"; echo "cut off"; exit 142
        fi
        # "hang-after-bootout": a label print after a bootout really hangs (until the probe's limit),
        # its PID in "hanging".
        if [ -f "$state/hang-after-bootout" ] && [ -f "$state/booted-out" ]; then
          echo $$ > "$state/hanging.tmp"; mv "$state/hanging.tmp" "$state/hanging"; exec /bin/sleep 60
        fi
        if [ -f "$state/$key.exit-at" ] && [ "$(cat "$state/clock")" -ge "$(cat "$state/$key.exit-at")" ]; then
          rm -f "$state/$key.exit-at" "$state/$key"
        fi
        if [ -f "$state/$key" ]; then
          # ".idle": loaded, not running (until a kickstart).
          if [ -f "$state/$key.idle" ]; then printf '\tstate = waiting\n'; exit 0; fi
          printf '\tstate = running\n\tpid = 42\n'; exit 0
        fi
        echo "Could not find service"; exit 113 ;;
      gui/*) [ -f "$state/gui" ] && exit 0; echo "Could not find domain"; exit 112 ;;
      *) exit 0 ;;
    esac ;;
  bootout)
    # With "slow-exit" holding N, the job keeps running its SIGTERM handler for N simulated
    # seconds. Only the stand-in sleep (and a stalled print) moves the clock.
    # "bootout-stall" holding gui or user: a bootout there hangs until its limit cuts it off.
    if [ -f "$state/bootout-stall" ] && [ "${2%%/*}" = "$(cat "$state/bootout-stall")" ]; then
      echo $(( $(cat "$state/clock") + ${FAKE_PROBE_LIMIT:-0} )) > "$state/clock"; echo "launchctl did not answer"; exit 124
    fi
    touch "$state/booted-out"
    echo "bootout $(lock_check "${2##*/}")" >> "$state/lock-seen"
    # "replace-plist-at-bootout": another process writes its own plist meanwhile.
    if [ -f "$state/replace-plist-at-bootout" ]; then echo "<!-- recovery -->" >> "$HOME/Library/LaunchAgents/${2##*/}.plist"; fi
    # The limit the bootout runs under ("none": not through launchctl_within, unbounded).
    echo "${FAKE_PROBE_LIMIT:-none}" >> "$state/bootout-limit"
    if [ -f "$state/$key" ] && [ -f "$state/slow-exit" ]; then
      echo $(( $(cat "$state/clock") + $(cat "$state/slow-exit") )) > "$state/$key.exit-at"
    else
      rm -f "$state/$key"
    fi
    exit 0 ;;
  bootstrap)
    label=$(basename "$3" .plist)
    echo "bootstrap $(lock_check "$label")" >> "$state/lock-seen"
    # "bootstrap-stall": launchctl bootstrap does not answer until the limit it runs under
    # (FAKE_PROBE_LIMIT) cuts it off: the clock moves on by that limit, exit 124.
    if [ -f "$state/bootstrap-stall" ]; then
      # launchd took the job before the reply was lost.
      touch "$state/$(printf '%s/%s' "$2" "$label" | tr '/' '_')"
      echo "${FAKE_PROBE_LIMIT:-none}" >> "$state/bootstrap-limit"
      echo $(( $(cat "$state/clock") + ${FAKE_PROBE_LIMIT:-0} )) > "$state/clock"; echo "launchctl did not answer"; exit 124
    fi
    # "other-loader": another process loads the label into user/ just before ours.
    # (Holding "gui": it loads gui/ instead.)
    if [ -f "$state/other-loader" ]; then
      where=$(cat "$state/other-loader"); rm -f "$state/other-loader"; touch "$state/${where:-user}_$(id -u)_$label"
    fi
    # A label still loaded anywhere (exiting) cannot be bootstrapped: error 5, as launchd answers.
    for loaded in "$state"/*_"$label"; do [ -f "$loaded" ] && { touch "$state/refused" "$state/refused-once"; exit 5; }; done
    case "$2" in
      gui/*)
        if ! { [ -f "$state/gui" ] && [ ! -f "$state/gui-refused" ]; }; then
          # "replace-plist-at-refusal": another process writes its own plist meanwhile.
          if [ -f "$state/replace-plist-at-refusal" ]; then echo "<!-- recovery -->" >> "$3"; fi
          exit 5
        fi ;;
      user/*) [ ! -f "$state/user-refused" ] || exit 5 ;;
    esac
    touch "$state/$(printf '%s/%s' "$2" "$label" | tr '/' '_')"
    # "swap-plist": another process swaps the plist while launchd reads it ("fifo": for a FIFO).
    if [ -f "$state/swap-plist" ]; then
      if [ "$(cat "$state/swap-plist")" = fifo ]; then rm -f "$3"; mkfifo "$3"; else echo "<!-- swapped -->" >> "$3"; fi
    fi
    exit 0 ;;
  kickstart) rm -f "$state/$(printf '%s' "$3" | tr '/' '_').idle"; exit 0 ;;
  *) exit 0 ;;
esac
"""


class ServiceShDomainTest(unittest.TestCase):
    """service.sh install and stop with the job in gui/ or user/ (a fake launchctl)."""

    LABEL = "ai.2lab.review-of-legends"

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.root = base / "tree"
        (self.root / "config").mkdir(parents=True)
        shutil.copy(SERVICE_SH, self.root / "service.sh")
        self.home = base / "home"
        self.home.mkdir()
        self.state = base / "launchd"
        self.state.mkdir()
        fake_bin = base / "bin"
        fake_bin.mkdir()
        (fake_bin / "launchctl").write_text(FAKE_LAUNCHCTL, encoding="utf-8")
        (fake_bin / "launchctl").chmod(0o755)
        # A simulated clock: the stand-in sleep advances it, date +%s and launchctl read it.
        (self.state / "clock").write_text("0\n", encoding="utf-8")
        (fake_bin / "sleep").write_text(
            '#!/bin/sh\nc=$(cat "$FAKE_LAUNCHD/clock"); echo $((c + ${1%%.*})) > "$FAKE_LAUNCHD/clock"\n', encoding="utf-8")
        (fake_bin / "sleep").chmod(0o755)
        # "rm-fails": rm in LaunchAgents fails (a volume gone read-only).
        (fake_bin / "rm").write_text('#!/bin/sh\ncase "$*" in *LaunchAgents*) [ -f "$FAKE_LAUNCHD/rm-fails" ] && exit 1 ;; esac\n'
                                     'exec /bin/rm "$@"\n', encoding="utf-8")
        (fake_bin / "rm").chmod(0o755)
        # monotonic_now runs python3 from PATH: the stand-in prints the simulated clock ("no-clock":
        # it cannot), and hands every other script (plist_domain's parser) to a real interpreter.
        (fake_bin / "python3").write_text(
            '#!/bin/sh\ncase "$*" in *CLOCK_MONOTONIC*) [ -f "$FAKE_LAUNCHD/no-clock" ] && exit 1; cat "$FAKE_LAUNCHD/clock" ;;'
            # launchctl_within: its time limit goes to the launchctl stand-in as FAKE_PROBE_LIMIT (the
            # simulated clock); the real cut-off is ten times later, so a loaded test host never
            # cuts off a stand-in that answers at once.
            # replace_file ("mv-fails": the rename onto the plist fails, as on an immutable plist).
            ' *"os.replace(sys.argv[1], sys.argv[2])"*) [ -f "$FAKE_LAUNCHD/mv-fails" ] && exit 1; exec PYTHON "$@" ;;'
            # "spawn-fails": the wrapper cannot start launchctl bootstrap (EAGAIN).
            ' *"subprocess.run(sys.argv[2:]"*) if [ -f "$FAKE_LAUNCHD/spawn-fails" ] && [ "$6" = bootstrap ]; then'
            ' echo "launchctl could not be started: [Errno 35] Resource temporarily unavailable"; exit 125; fi;'
            ' lim="${4%%.*}"; a1=$1; a2=$2; a3=$3; shift 4;'
            ' FAKE_PROBE_LIMIT=$lim exec PYTHON "$a1" "$a2" "$a3" "$((lim * 10))" "$@" ;;'
            ' *) exec PYTHON "$@" ;; esac\n'.replace("PYTHON", '"%s"' % sys.executable), encoding="utf-8")
        (fake_bin / "python3").chmod(0o755)
        keys = ("ROL_SERVICE_LABEL", "ROL_DASHBOARD_LABEL", "ROL_DASHBOARD_OWNER",
                "ROL_DASHBOARD_VIEWER_DOMAINS", "ROL_DASHBOARD_PUBLIC_URL")
        self.env = {k: v for k, v in os.environ.items() if k not in keys}
        self.env.update(HOME=str(self.home), FAKE_LAUNCHD=str(self.state),
                        PATH="%s:%s" % (fake_bin, os.environ.get("PATH", "")))
        self.uid = os.getuid()

    def loaded(self, domain: str) -> None:
        (self.state / ("%s_%d_%s" % (domain, self.uid, self.LABEL))).touch()

    def is_loaded(self, domain: str) -> bool:
        return (self.state / ("%s_%d_%s" % (domain, self.uid, self.LABEL))).exists()

    def service(self, command: str) -> subprocess.CompletedProcess:
        # A wait that polls without sleeping never moves the simulated clock: the timeout turns
        # that into a failure instead of a hung test.
        return subprocess.run(["bash", str(self.root / "service.sh"), command], env=self.env,
                              capture_output=True, text=True, check=False, timeout=60)

    def log(self) -> list:
        path = self.state / "log"
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    def plist_file(self) -> Path:
        return self.home / "Library" / "LaunchAgents" / ("%s.plist" % self.LABEL)

    def plist(self) -> str:
        return self.plist_file().read_text(encoding="utf-8")

    def test_install_keeps_a_job_loaded_in_user_while_a_console_login_exists(self) -> None:
        # A host kept running headless: the job stays in user/ and outlives the console login.
        (self.state / "gui").touch()
        self.loaded("user")
        result = self.service("install")
        self.assertIn("Service installed and started", result.stdout, result.stdout + result.stderr)
        log = self.log()
        self.assertLess(log.index("bootout user/%d/%s" % (self.uid, self.LABEL)),
                        next(i for i, line in enumerate(log) if line.startswith("bootstrap user/%d " % self.uid)))
        self.assertTrue(self.is_loaded("user"))
        self.assertFalse(self.is_loaded("gui"), "loaded once, in user/ only")
        self.assertEqual("Background", plistlib.loads(self.plist().encode("utf-8"))["LimitLoadToSessionType"])

    def test_install_of_a_new_job_goes_to_gui_when_there_is_a_console_login(self) -> None:
        (self.state / "gui").touch()
        result = self.service("install")
        self.assertIn("Service installed and started", result.stdout, result.stdout + result.stderr)
        self.assertTrue(self.is_loaded("gui"))
        self.assertNotIn("LimitLoadToSessionType", self.plist(), "a gui/ job keeps the default (Aqua)")

    def test_a_runner_that_cannot_reach_gui_installs_into_user(self) -> None:
        # The deploy runner: a console login exists, but bootstrap gui/<uid> from its session fails with 5.
        (self.state / "gui").touch()
        (self.state / "gui-refused").touch()
        result = self.service("install")
        self.assertIn("Service installed and started", result.stdout, result.stdout + result.stderr)
        self.assertTrue(self.is_loaded("user"))
        self.assertFalse(self.is_loaded("gui"))
        self.assertEqual("Background", plistlib.loads(self.plist().encode("utf-8"))["LimitLoadToSessionType"])
        self.assertIn("kickstart -k user/%d/%s" % (self.uid, self.LABEL), self.log())

    def test_install_on_a_host_with_no_console_login_uses_user(self) -> None:
        result = self.service("install")
        self.assertIn("Service installed and started", result.stdout, result.stdout + result.stderr)
        self.assertTrue(self.is_loaded("user"))
        self.assertEqual("Background", plistlib.loads(self.plist().encode("utf-8"))["LimitLoadToSessionType"])

    def test_start_after_a_console_login_keeps_a_background_plist_in_user(self) -> None:
        # Installed with no console login, stopped, then someone logs in: start follows the plist.
        self.service("install")
        self.service("stop")
        self.assertFalse(self.is_loaded("user"))
        (self.state / "gui").touch()
        (self.state / "log").unlink()
        self.service("start")
        log = self.log()
        self.assertIn("bootstrap user/%d %s" % (self.uid, self.home / "Library" / "LaunchAgents" / ("%s.plist" % self.LABEL)), log)
        self.assertIn("kickstart -k user/%d/%s" % (self.uid, self.LABEL), log)
        self.assertTrue(self.is_loaded("user"))
        self.assertFalse(self.is_loaded("gui"))

    def start_from_a_rewritten_plist(self, rewrite) -> subprocess.CompletedProcess:
        """Install with no console login (user/, Background), stop, let ``rewrite`` change the plist
        file, log in at the console and start."""
        self.service("install")
        self.service("stop")
        rewrite(self.plist_file())
        (self.state / "gui").touch()
        (self.state / "log").unlink()
        return self.service("start")

    def assert_started_in_user(self, result: subprocess.CompletedProcess) -> None:
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertTrue(self.is_loaded("user"))
        log = self.log()
        self.assertIn("bootstrap user/%d %s" % (self.uid, self.plist_file()), log, result.stdout + result.stderr)
        self.assertIn("kickstart -k user/%d/%s" % (self.uid, self.LABEL), log)
        self.assertFalse(self.is_loaded("gui"))

    def test_start_reads_a_binary_background_plist(self) -> None:
        def binary(path: Path) -> None:
            path.write_bytes(plistlib.dumps(plistlib.loads(path.read_bytes()), fmt=plistlib.FMT_BINARY))
        self.assert_started_in_user(self.start_from_a_rewritten_plist(binary))

    def test_start_reads_a_session_type_list_with_background(self) -> None:
        # The host's recovery job keeps [Aqua, Background] on every LaunchAgent.
        def both(path: Path) -> None:
            spec = plistlib.loads(path.read_bytes())
            spec["LimitLoadToSessionType"] = ["Aqua", "Background"]
            path.write_bytes(plistlib.dumps(spec))
        self.assert_started_in_user(self.start_from_a_rewritten_plist(both))

    def test_start_with_an_unreadable_plist_fails_without_bootstrap(self) -> None:
        result = self.start_from_a_rewritten_plist(lambda path: path.write_text("<?xml truncated", encoding="utf-8"))
        self.assertNotEqual(0, result.returncode)
        self.assertIn("cannot be read", result.stdout + result.stderr)
        self.assertFalse([line for line in self.log() if line.startswith("bootstrap ")])

    def test_start_kickstarts_a_job_loaded_but_not_running_where_it_is(self) -> None:
        self.service("install")  # no console login: user/
        (self.state / "gui").touch()
        (self.state / ("user_%d_%s.idle" % (self.uid, self.LABEL))).touch()
        (self.state / "log").unlink()
        result = self.service("start")
        self.assertIn("Service started", result.stdout, result.stdout + result.stderr)
        self.assertFalse([line for line in self.log() if line.startswith("bootstrap ")], "already loaded: no bootstrap")
        self.assertIn("kickstart -k user/%d/%s" % (self.uid, self.LABEL), self.log())

    def test_start_finds_the_job_in_user_when_gui_does_not_answer(self) -> None:
        # gui/ label prints fail; the job is loaded (not running) in user/. start keeps looking,
        # finds it in user/ and kickstarts it there instead of failing or bootstrapping gui/.
        self.service("install")  # no console login: user/
        (self.state / "gui").touch()
        (self.state / ("user_%d_%s.idle" % (self.uid, self.LABEL))).touch()
        (self.state / "print-error-domain").write_text("gui\n", encoding="utf-8")
        (self.state / "log").unlink()
        result = self.service("start")
        self.assertIn("Service started", result.stdout, result.stdout + result.stderr)
        self.assertIn("kickstart -k user/%d/%s" % (self.uid, self.LABEL), self.log())
        self.assertFalse([line for line in self.log() if line.startswith("bootstrap ")])

    def test_start_fails_when_no_domain_can_say_the_job_is_loaded(self) -> None:
        # gui/ prints fail for an unrelated reason and user/ says "not found": the job may be loaded
        # in gui/, so start loads nothing.
        self.service("install")
        self.service("stop")
        (self.state / "gui").touch()
        (self.state / "print-error-domain").write_text("gui\n", encoding="utf-8")
        (self.state / "log").unlink()
        result = self.service("start")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("launchctl did not answer for %s" % self.LABEL, result.stdout + result.stderr)
        self.assertFalse([line for line in self.log() if line.startswith(("bootstrap ", "kickstart "))])

    def test_install_fails_when_the_user_bootstrap_fails_too(self) -> None:
        (self.state / "gui").touch()
        (self.state / "gui-refused").touch()
        (self.state / "user-refused").touch()
        result = self.service("install")
        self.assertNotEqual(0, result.returncode)
        self.assertNotIn("Service installed and started", result.stdout)
        self.assertIn("launchctl bootstrap user/%d failed" % self.uid, result.stdout + result.stderr)
        self.assertFalse([line for line in self.log() if line.startswith("kickstart ")])

    def test_a_label_named_background_is_not_a_session_type(self) -> None:
        (self.state / "gui").touch()
        self.env["ROL_SERVICE_LABEL"] = self.LABEL = "Background"
        self.service("install")
        self.service("stop")
        (self.state / "log").unlink()
        self.service("start")
        self.assertTrue(any(line.startswith("bootstrap gui/%d " % self.uid) for line in self.log()))

    def clock(self) -> int:
        return int((self.state / "clock").read_text(encoding="utf-8"))

    def test_install_waits_for_the_old_daemon_to_finish_exiting(self) -> None:
        # The deploys that failed with "Bootstrap failed: 5": bootout returned while the daemon was
        # still running its SIGTERM handler (8 s, as measured on a host).
        self.loaded("user")
        (self.state / "slow-exit").write_text("8\n", encoding="utf-8")
        result = self.service("install")
        self.assertIn("Service installed and started", result.stdout, result.stdout + result.stderr)
        self.assertTrue(self.is_loaded("user"))
        self.assertEqual(1, sum(1 for line in self.log() if line.startswith("bootstrap ")),
                         "one bootstrap, after the daemon left")
        self.assertGreaterEqual(self.clock(), 8, "the wait sleeps until the daemon is gone")
        self.assertEqual({"10"}, set((self.state / "bootout-limit").read_text(encoding="utf-8").split()),
                         "every bootout is bounded to PROBE_SECONDS")

    def test_install_stops_without_bootstrap_when_the_old_daemon_never_leaves(self) -> None:
        self.loaded("user")
        (self.state / "slow-exit").write_text("75\n", encoding="utf-8")
        result = self.service("install")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("still loaded 60s after launchctl bootout", result.stdout + result.stderr)
        self.assertFalse([line for line in self.log() if line.startswith("bootstrap ")],
                         "no bootstrap: it would fail with 5 and hide the timeout")
        self.assertGreaterEqual(self.clock(), 60)
        self.assertLess(self.clock(), 63)

    def test_stalled_prints_share_the_deadline(self) -> None:
        # Every print after the bootout hangs (75 s) until its limit cuts it off: each probe gets at
        # most 10 s of what is left of the one deadline, then the install fails without bootstrapping.
        (self.state / "gui").touch()
        self.loaded("user")
        (self.state / "stall").write_text("75\n", encoding="utf-8")
        result = self.service("install")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("could not be confirmed unloaded 60s", result.stdout + result.stderr)
        self.assertFalse([line for line in self.log() if line.startswith("bootstrap ")])
        starts = [int(line) for line in (self.state / "stalled-at").read_text(encoding="utf-8").split()]
        self.assertEqual([0, 10, 21, 31, 42, 52], starts, "three rounds of two 10 s probes, a 1 s sleep between rounds")
        self.assertEqual(60, self.clock(), "the last probe got only the 8 s left of the one deadline")

    def test_an_inconclusive_probe_at_the_deadline_is_not_reported_as_loaded(self) -> None:
        # The job was seen loaded; from 55 s on the gui/ print hangs to the deadline. That round
        # proves nothing, so the failure says "could not be confirmed", not "still loaded".
        self.loaded("user")
        (self.state / "slow-exit").write_text("75\n", encoding="utf-8")
        (self.state / "gui").touch()  # a console login: gui/ answers
        (self.state / "stall-gui").write_text("55 60\n", encoding="utf-8")
        result = self.service("install")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("could not be confirmed unloaded 60s", result.stdout + result.stderr)
        self.assertNotIn("still loaded", result.stdout + result.stderr)
        self.assertEqual(60, self.clock())

    def test_a_clock_that_cannot_be_read_unloads_nothing(self) -> None:
        self.loaded("user")
        (self.state / "no-clock").touch()
        result = self.service("install")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("cannot read the monotonic clock", result.stdout + result.stderr)
        self.assertFalse([line for line in self.log() if line.startswith("bootout ")])
        self.assertTrue(self.is_loaded("user"))

    def test_a_label_another_process_loads_during_the_install_fails_it(self) -> None:
        # Nothing loaded, a console login: another process loads user/ at our gui/ bootstrap. The
        # install does not compete with it: no unload, no rewrite for user/, no fallback, no kickstart.
        (self.state / "gui").touch()
        (self.state / "other-loader").touch()
        result = self.service("install")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("was loaded by another process during the install; left as it is", result.stdout + result.stderr)
        self.assertEqual(["bootstrap gui/%d %s" % (self.uid, self.plist_file())],
                         [line for line in self.log() if line.startswith("bootstrap ")])
        log = self.log()
        bootstrap = next(i for i, line in enumerate(log) if line.startswith("bootstrap "))
        self.assertFalse([line for line in log[bootstrap:] if line.startswith(("bootout ", "kickstart "))])
        self.assertNotIn("LimitLoadToSessionType", self.plist(), "not rewritten for user/")
        self.assertTrue(self.is_loaded("user"))

    def test_an_answer_of_not_found_cut_short_by_the_deadline_is_not_absent(self) -> None:
        # From 55 s on the gui/ print answers "not found", but only at the deadline: user/, where
        # the job still is, gets no probe. That round is unconfirmed, never "absent".
        self.loaded("user")
        (self.state / "slow-exit").write_text("75\n", encoding="utf-8")
        (self.state / "gui").touch()  # a console login: gui/ answers
        (self.state / "slow-gui").write_text("55 60\n", encoding="utf-8")
        result = self.service("install")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("could not be confirmed unloaded 60s", result.stdout + result.stderr)
        self.assertFalse([line for line in self.log() if line.startswith("bootstrap ")])

    def test_install_checks_both_domains_before_it_replaces_anything(self) -> None:
        # A working job in gui/; only user/ prints fail. Nothing is unloaded and the plist stays.
        (self.state / "gui").touch()
        self.service("install")
        self.assertTrue(self.is_loaded("gui"))
        # A plist the next install would not write byte for byte: a rewrite shows.
        self.plist_file().write_bytes(self.plist_file().read_bytes() + b"<!-- installed -->\n")
        before = self.plist_file().read_bytes()
        (self.state / "log").unlink()
        (self.state / "print-error-domain").write_text("user\n", encoding="utf-8")
        result = self.service("install")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("launchctl print user/%d/%s failed" % (self.uid, self.LABEL), result.stdout + result.stderr)
        self.assertFalse([line for line in self.log() if line.startswith(("bootout ", "bootstrap "))])
        self.assertEqual(before, self.plist_file().read_bytes())
        self.assertTrue(self.is_loaded("gui"))

    def test_a_second_run_is_refused_while_the_label_lock_is_held(self) -> None:
        # Another install of the label holds its lock: stop is refused at once, without touching
        # launchd. Once the lock is free, stop runs.
        self.loaded("user")
        locks = self.home / ".review-of-legends-locks"
        locks.mkdir(mode=0o700)
        (locks / ("%s.lock" % self.LABEL)).touch(mode=0o600)  # as the installers create it
        with (locks / ("%s.lock" % self.LABEL)).open("a") as held:
            fcntl.flock(held.fileno(), fcntl.LOCK_EX)
            result = self.service("stop")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("another install, start or stop of %s is running (lock" % self.LABEL, result.stdout + result.stderr)
        self.assertEqual([], self.log())
        result = self.service("stop")
        self.assertIn("Service stopped", result.stdout, result.stdout + result.stderr)

    def test_the_lock_is_held_from_bootout_to_bootstrap(self) -> None:
        # At every bootout and bootstrap, another process's non-blocking flock fails with EWOULDBLOCK.
        self.loaded("user")
        result = self.service("install")
        self.assertIn("Service installed and started", result.stdout, result.stdout + result.stderr)
        seen = (self.state / "lock-seen").read_text(encoding="utf-8").splitlines()
        self.assertIn("bootout held", seen)
        self.assertIn("bootstrap held", seen)
        self.assertEqual({"held"}, {line.split()[1] for line in seen})

    def test_install_is_refused_while_the_label_lock_is_held(self) -> None:
        # A losing installer touches neither the plist the running one published nor launchd.
        self.loaded("user")
        self.plist_file().parent.mkdir(parents=True)
        self.plist_file().write_bytes(b"<!-- the running install's plist -->\n")
        locks = self.home / ".review-of-legends-locks"
        locks.mkdir(mode=0o700)
        (locks / ("%s.lock" % self.LABEL)).touch(mode=0o600)  # as the installers create it
        with (locks / ("%s.lock" % self.LABEL)).open("a") as held:
            fcntl.flock(held.fileno(), fcntl.LOCK_EX)
            result = self.service("install")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("another install, start or stop of %s is running (lock" % self.LABEL, result.stdout + result.stderr)
        self.assertEqual([], self.log())
        self.assertEqual(b"<!-- the running install's plist -->\n", self.plist_file().read_bytes())

    @unittest.skipUnless(Path("/bin/bash").exists(), "no /bin/bash")
    def test_consecutive_commands_under_the_system_bash_each_take_the_lock(self) -> None:
        # macOS's /bin/bash is 3.2. The lock is the shell's own descriptor, gone when it exits, so
        # the next command takes it at once.
        for command, done in (("install", "Service installed and started"), ("stop", "Service stopped"),
                              ("start", "Service started"), ("stop", "Service stopped")):
            result = subprocess.run(["/bin/bash", str(self.root / "service.sh"), command], env=self.env,
                                    capture_output=True, text=True, check=False, timeout=60)
            self.assertIn(done, result.stdout, command + ": " + result.stdout + result.stderr)
            self.assertNotIn("is running (lock", result.stdout + result.stderr, command)

    def test_the_combined_stop_fails_when_the_dashboard_was_not_stopped(self) -> None:
        # The dashboard installer fails its stop for another reason: the daemon is still stopped,
        # but the command fails.
        (self.root / "scripts").mkdir()
        (self.root / "scripts" / "install-dashboard.py").write_text(
            "import sys\nsys.exit(1 if 'stop' in sys.argv else 0)\n", encoding="utf-8")
        (self.home / "Library" / "LaunchAgents").mkdir(parents=True, exist_ok=True)
        (self.home / "Library" / "LaunchAgents" / ("%s.dashboard.plist" % self.LABEL)).write_bytes(b"x")
        self.loaded("user")
        result = self.service("stop")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("Service stopped", result.stdout)
        self.assertIn("was not stopped", result.stdout + result.stderr)
        self.assertFalse(self.is_loaded("user"))

    def test_the_combined_stop_stops_at_a_first_dashboard_install(self) -> None:
        # A first dashboard install holds its lock before it publishes its plist: with no dashboard
        # plist yet, the combined stop still asks the dashboard installer, gets 75 and stops there.
        (self.root / "scripts").mkdir()
        (self.root / "scripts" / "install-dashboard.py").write_text(
            "import sys\nsys.exit(75 if 'stop' in sys.argv else 0)\n", encoding="utf-8")
        self.loaded("user")
        result = self.service("stop")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("is running; %s left as it is" % self.LABEL, result.stdout + result.stderr)
        self.assertFalse([line for line in self.log() if line.startswith("bootout ")])
        self.assertTrue(self.is_loaded("user"))

    def test_the_combined_stop_fails_when_the_dashboard_fails_and_the_daemon_is_not_loaded(self) -> None:
        (self.root / "scripts").mkdir()
        (self.root / "scripts" / "install-dashboard.py").write_text(
            "import sys\nsys.exit(1 if 'stop' in sys.argv else 0)\n", encoding="utf-8")
        result = self.service("stop")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("Service is not loaded", result.stdout + result.stderr)
        self.assertIn("was not stopped", result.stdout + result.stderr)
        self.assertFalse([line for line in self.log() if line.startswith("bootout ")])

    def test_the_combined_stop_fails_when_the_installed_dashboard_has_no_installer(self) -> None:
        # The dashboard plist is there but this tree has no installer to stop it with: the daemon
        # is still stopped, and the command fails.
        (self.home / "Library" / "LaunchAgents").mkdir(parents=True, exist_ok=True)
        (self.home / "Library" / "LaunchAgents" / ("%s.dashboard.plist" % self.LABEL)).write_bytes(b"x")
        self.loaded("user")
        result = self.service("stop")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("is installed but", result.stdout + result.stderr)
        self.assertIn("was not stopped", result.stdout + result.stderr)
        self.assertFalse(self.is_loaded("user"))

    def test_a_job_the_host_loads_into_the_other_domain_during_the_wait_fails_the_install(self) -> None:
        # While the old job drains in user/, the recovery job loads the label into gui/ (which said
        # "not found" until then). The wait must keep probing gui/: it runs to the deadline.
        (self.state / "gui").touch()
        self.loaded("user")
        (self.state / "slow-exit").write_text("8\n", encoding="utf-8")
        (self.state / "reload-gui").write_text("3\n", encoding="utf-8")
        result = self.service("install")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("still loaded 60s after launchctl bootout", result.stdout + result.stderr)
        self.assertFalse([line for line in self.log() if line.startswith("bootstrap ")])
        self.assertFalse(self.plist_file().exists(), "no plist published")

    def test_a_plist_swapped_during_the_bootstrap_fails_the_install(self) -> None:
        # The target is gui/: a failed check after the bootstrap must not be taken for a refused
        # gui/ bootstrap (no user/ fallback, no rewrite, no kickstart).
        (self.state / "gui").touch()
        (self.state / "swap-plist").touch()
        result = self.service("install")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("was replaced by another process during the install", result.stdout + result.stderr)
        self.assertEqual(["gui"], [line.split()[1].split("/")[0] for line in self.log() if line.startswith("bootstrap ")])
        self.assertFalse([line for line in self.log() if line.startswith("kickstart ")])
        self.assertFalse(self.is_loaded("gui"), "the job launchd loaded from the swapped plist is unloaded again")

    def test_a_fifo_put_at_the_plist_path_does_not_block_the_check(self) -> None:
        (self.state / "swap-plist").write_text("fifo", encoding="utf-8")
        result = self.service("install")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("was replaced by another process during the install", result.stdout + result.stderr)
        self.assertFalse(self.is_loaded("user"), "unloaded again")

    def test_a_plist_that_cannot_be_written_leaves_the_job_running(self) -> None:
        # The new plist is published before anything is unloaded: when that fails (a full or
        # read-only disk, an immutable plist), the old job and its plist stay as they are.
        self.service("install")  # no console login: user/
        before = self.plist_file().read_bytes()
        (self.state / "log").unlink()
        (self.state / "mv-fails").touch()
        result = self.service("install")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("cannot write", result.stdout + result.stderr)
        self.assertFalse([line for line in self.log() if line.startswith("bootout ")])
        self.assertTrue(self.is_loaded("user"))
        self.assertEqual(before, self.plist_file().read_bytes())
        self.assertEqual([], list(self.plist_file().parent.glob(".%s.*" % self.LABEL)), "no copy left behind")

    def test_a_killed_install_keeps_the_lock_only_while_its_launchctl_runs(self) -> None:
        # The installer shell, its subshells and the launchctl_within wrapper are killed while a
        # launchctl print hangs. launchctl has the lock's descriptor, so the lock stays until it ends.
        self.loaded("user")
        (self.state / "hang-after-bootout").touch()
        proc = subprocess.Popen(["bash", str(self.root / "service.sh"), "stop"], env=self.env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)

        def kill_group() -> None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass

        self.addCleanup(kill_group)
        hanging = self.state / "hanging"
        deadline = time.monotonic() + 60
        while not hanging.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(hanging.exists(), "the probe never hung")
        launchctl = int(hanging.read_text(encoding="utf-8"))
        listing = subprocess.run(["ps", "-A", "-o", "pid=,pgid="], capture_output=True, text=True, check=True).stdout
        for line in listing.splitlines():
            pid, pgid = (int(field) for field in line.split())
            if pgid == proc.pid and pid != launchctl:
                with contextlib.suppress(OSError):
                    os.kill(pid, signal.SIGKILL)
        proc.wait()
        lock = self.home / ".review-of-legends-locks" / ("%s.lock" % self.LABEL)

        time.sleep(1)
        self.assertFalse(lock_is_free(lock), "the lock went while launchctl still ran")
        os.kill(launchctl, signal.SIGKILL)
        free_at = time.monotonic() + 10
        while not lock_is_free(lock) and time.monotonic() < free_at:
            time.sleep(0.1)
        self.assertTrue(lock_is_free(lock), "the lock outlived launchctl")

    def test_a_directory_at_the_plist_path_is_refused_before_the_unload(self) -> None:
        self.loaded("user")
        self.plist_file().mkdir(parents=True)
        result = self.service("install")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("is a directory", result.stdout + result.stderr)
        self.assertFalse([line for line in self.log() if line.startswith("bootout ")])
        self.assertTrue(self.is_loaded("user"))

    def test_a_plist_that_is_a_link_is_refused_before_the_unload(self) -> None:
        # The rename would replace the link itself, cutting the plist off from what it points to.
        self.loaded("user")
        target = self.home / "managed.plist"
        target.write_bytes(b"<!-- managed elsewhere -->\n")
        self.plist_file().parent.mkdir(parents=True)
        self.plist_file().symlink_to(target)
        result = self.service("install")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("is not a regular file", result.stdout + result.stderr)
        self.assertFalse([line for line in self.log() if line.startswith("bootout ")])
        self.assertTrue(self.plist_file().is_symlink())

    def test_a_plist_others_can_write_is_refused_before_the_unload(self) -> None:
        # Its bytes must not come back as this user's 0600 plist if the unload fails.
        self.loaded("user")
        self.plist_file().parent.mkdir(parents=True)
        self.plist_file().write_bytes(b"<!-- shared -->\n")
        self.plist_file().chmod(0o664)
        result = self.service("install")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("writable by nobody else", result.stdout + result.stderr)
        self.assertFalse([line for line in self.log() if line.startswith("bootout ")])

    def test_a_plist_with_other_hard_links_is_refused_before_the_unload(self) -> None:
        # The rename would cut it off from its other name.
        self.loaded("user")
        managed = self.home / "managed.plist"
        managed.write_bytes(b"<!-- managed elsewhere -->\n")
        self.plist_file().parent.mkdir(parents=True)
        os.link(str(managed), str(self.plist_file()))
        result = self.service("install")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("has other hard links", result.stdout + result.stderr)
        self.assertFalse([line for line in self.log() if line.startswith("bootout ")])

    def test_a_launchctl_that_cannot_start_is_not_a_refusal(self) -> None:
        # The gui/ bootstrap never reached launchd: no fallback to user/, no rewrite.
        (self.state / "gui").touch()
        (self.state / "spawn-fails").touch()
        result = self.service("install")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("launchctl bootstrap gui/%d could not run" % self.uid, result.stdout + result.stderr)
        self.assertNotIn("LimitLoadToSessionType", self.plist(), "not rewritten for user/")
        self.assertFalse([line for line in self.log() if line.startswith("kickstart ")])

    def test_a_bootout_that_does_not_answer_still_unloads_the_other_domain(self) -> None:
        # The gui/ bootout hangs and is cut off; the user/ one is still sent, and the bootstrap waits
        # for the daemon to drain there.
        (self.state / "gui").touch()
        self.loaded("user")
        (self.state / "slow-exit").write_text("8\n", encoding="utf-8")
        (self.state / "bootout-stall").write_text("gui", encoding="utf-8")
        result = self.service("install")
        self.assertIn("Service installed and started", result.stdout, result.stdout + result.stderr)
        self.assertIn("bootout user/%d/%s" % (self.uid, self.LABEL), self.log())
        self.assertEqual(1, sum(1 for line in self.log() if line.startswith("bootstrap ")))
        self.assertGreaterEqual(self.clock(), 10 + 8, "the bootstrap waited for the drain")

    @unittest.skipIf(os.geteuid() == 0, "root reads a mode-000 file")
    def test_a_plist_that_cannot_be_read_is_not_replaced(self) -> None:
        # The directory would let the rename replace it, but it could not be put back.
        self.loaded("user")
        self.plist_file().parent.mkdir(parents=True)
        self.plist_file().write_bytes(b"<!-- installed -->\n")
        self.plist_file().chmod(0)
        self.addCleanup(self.plist_file().chmod, 0o600)
        result = self.service("install")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("cannot keep a copy of %s" % self.plist_file(), result.stdout + result.stderr)
        self.assertFalse([line for line in self.log() if line.startswith(("bootout ", "bootstrap "))])
        self.plist_file().chmod(0o600)
        self.assertEqual(b"<!-- installed -->\n", self.plist_file().read_bytes())
        self.assertEqual([], list(self.plist_file().parent.glob(".%s.*" % self.LABEL)), "no copy left behind")

    def test_the_user_fallback_leaves_a_plist_another_process_replaced(self) -> None:
        # The gui/ bootstrap is refused (a background-session runner) while another process writes
        # its own plist: the fallback does not write this install's over it.
        (self.state / "gui").touch()
        (self.state / "gui-refused").touch()
        (self.state / "replace-plist-at-refusal").touch()
        result = self.service("install")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("was replaced by another process during the install; left as it is", result.stdout + result.stderr)
        self.assertIn("<!-- recovery -->", self.plist())
        self.assertFalse([line for line in self.log() if line.startswith("bootstrap user/")])

    def test_a_bootstrap_that_does_not_answer_fails_without_the_fallback(self) -> None:
        (self.state / "gui").touch()
        (self.state / "bootstrap-stall").touch()
        result = self.service("install")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("launchctl bootstrap gui/%d did not answer within 30s" % self.uid, result.stdout + result.stderr)
        self.assertEqual(["30"], (self.state / "bootstrap-limit").read_text(encoding="utf-8").split(), "run under the 30 s limit")
        # launchd took the job before the reply was lost: it is left alone, not booted out.
        self.assertTrue(self.is_loaded("gui"))
        log = self.log()
        bootstrap = next(i for i, line in enumerate(log) if line.startswith("bootstrap "))
        self.assertFalse([line for line in log[bootstrap:] if line.startswith("bootout ")])
        self.assertEqual(1, sum(1 for line in self.log() if line.startswith("bootstrap ")))
        self.assertFalse([line for line in self.log() if line.startswith("kickstart ")])
        self.assertNotIn("LimitLoadToSessionType", self.plist(), "not rewritten for user/")

    def test_a_lock_directory_open_to_others_is_refused(self) -> None:
        locks = self.home / ".review-of-legends-locks"
        locks.mkdir()
        locks.chmod(0o777)
        result = self.service("stop")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("cannot use the lock directory", result.stdout + result.stderr)
        self.assertEqual([], self.log())

    def test_a_lock_path_that_is_not_a_regular_file_is_refused_without_opening_it(self) -> None:
        # Opening a FIFO for writing blocks until a reader comes: it must be refused first.
        locks = self.home / ".review-of-legends-locks"
        locks.mkdir(mode=0o700)
        os.mkfifo(str(locks / ("%s.lock" % self.LABEL)))
        result = self.service("stop")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("is not a regular file", result.stdout + result.stderr)
        self.assertEqual([], self.log())

    def test_the_lock_file_is_private(self) -> None:
        # Created 0600 whatever the umask; an existing one open to others is refused.
        self.service("stop")
        lock = self.home / ".review-of-legends-locks" / ("%s.lock" % self.LABEL)
        self.assertEqual(0o600, lock.stat().st_mode & 0o777)
        lock.chmod(0o644)
        result = self.service("stop")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("closed to others (mode 0600)", result.stdout + result.stderr)

    def test_a_failed_unload_keeps_the_installed_plist(self) -> None:
        # The new plist is published only once the old job is gone.
        self.service("install")  # no console login: user/
        self.plist_file().write_bytes(self.plist_file().read_bytes() + b"<!-- installed -->\n")
        self.plist_file().chmod(0o644)  # readable by a monitoring account, say
        before = self.plist_file().read_bytes()
        (self.state / "slow-exit").write_text("75\n", encoding="utf-8")
        result = self.service("install")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("still loaded 60s after launchctl bootout", result.stdout + result.stderr)
        self.assertEqual(before, self.plist_file().read_bytes())
        self.assertEqual(0o644, self.plist_file().stat().st_mode & 0o777, "it goes back with its mode")
        self.assertEqual([], list(self.plist_file().parent.glob(".%s.*" % self.LABEL)), "the staged file is removed")

    def test_a_failed_unload_leaves_a_plist_another_process_replaced(self) -> None:
        # Another process writes its own plist while the old job drains past the deadline: the old
        # plist does not go back over it.
        self.service("install")  # no console login: user/
        (self.state / "slow-exit").write_text("75\n", encoding="utf-8")
        (self.state / "replace-plist-at-bootout").touch()
        result = self.service("install")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("was replaced by another process during the install; left as it is", result.stdout + result.stderr)
        self.assertIn("<!-- recovery -->", self.plist())
        # The old plist is kept beside it, and the message says where.
        copies = list(self.plist_file().parent.glob(".%s.*" % self.LABEL))
        self.assertEqual(1, len(copies))
        self.assertIn("the old plist is at %s" % copies[0], result.stdout + result.stderr)
        self.assertNotIn("<!-- recovery -->", copies[0].read_text(encoding="utf-8"))

    def test_a_copy_that_cannot_be_removed_does_not_stop_the_restart(self) -> None:
        self.service("install")  # no console login: user/
        (self.state / "rm-fails").touch()
        result = self.service("install")
        self.assertIn("Service installed and started", result.stdout, result.stdout + result.stderr)
        self.assertTrue(self.is_loaded("user"))

    def test_a_refused_bootstrap_that_launchctl_cannot_explain_takes_no_fallback(self) -> None:
        # Another process loads user/ at our gui/ bootstrap, and from then on user/ prints fail: gui/
        # says "not found", user/ cannot tell. That is not a refusal with the label loaded nowhere:
        # no user/ fallback, no rewrite for user/, nothing unloaded.
        (self.state / "gui").touch()
        (self.state / "other-loader").touch()
        (self.state / "print-error-after-refusal").write_text("user", encoding="utf-8")
        result = self.service("install")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("cannot tell whether %s was loaded meanwhile" % self.LABEL, result.stdout + result.stderr)
        self.assertEqual(["gui"], [line.split()[1].split("/")[0] for line in self.log() if line.startswith("bootstrap ")])
        self.assertEqual(2, sum(1 for line in self.log() if line.startswith("bootout ")), "only the first unload")
        self.assertNotIn("LimitLoadToSessionType", self.plist(), "the plist is still the gui/ one")
        self.assertTrue(self.is_loaded("user"))

    def test_the_presence_probe_reaches_user_when_gui_stalls(self) -> None:
        # Another process loads user/ at our bootstrap; the next gui/ print then stalls for a whole
        # probe. user/ still gets its own probe, so the refusal is put down to that load.
        (self.state / "gui").touch()
        self.loaded("user")
        (self.state / "other-loader").touch()
        (self.state / "stall-gui-after-refusal").write_text("10\n", encoding="utf-8")
        result = self.service("install")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("was loaded by another process during the install", result.stdout + result.stderr)

    def test_a_probe_cut_off_passes_on_no_partial_answer(self) -> None:
        # launchctl prints "Could not find service" and then hangs: the cut-off probe must say only
        # that it timed out, or the partial line would pass for "not loaded".
        function = re.search(r"(?ms)^launchctl_within\(\) \{.*?^\}$", (self.root / "service.sh").read_text(encoding="utf-8"))
        hang = Path(self.tmp.name) / "partial"
        hang.mkdir()
        # It also ignores SIGTERM: only SIGKILL ends it. Its PID goes to "pid".
        (hang / "launchctl").write_text("#!/bin/sh\ntrap '' TERM\necho $$ > \"%s\"\necho 'Could not find service'; exec /bin/sleep 30\n"
                                        % (hang / "pid"), encoding="utf-8")
        (hang / "launchctl").chmod(0o755)
        env = dict(os.environ, PATH="%s:%s" % (hang, os.environ.get("PATH", "")))
        started = time.monotonic()
        result = subprocess.run(["bash", "-c", function.group(0) + "\nlaunchctl_within 1 print x"], env=env,
                                capture_output=True, text=True, timeout=20, check=False)
        self.assertLess(time.monotonic() - started, 10, "the probe was not cut off")
        pid = int((hang / "pid").read_text(encoding="utf-8"))

        def reap() -> None:
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)

        self.addCleanup(reap)
        with self.assertRaises(ProcessLookupError, msg="the cut-off launchctl still runs (and would keep the lock)"):
            os.kill(pid, 0)
        self.assertEqual(124, result.returncode)
        self.assertNotIn("Could not find service", result.stdout + result.stderr)
        self.assertIn("did not answer within 1 s", result.stdout)

    def test_a_launchctl_that_cannot_start_exits_125_with_its_own_line(self) -> None:
        function = re.search(r"(?ms)^launchctl_within\(\) \{.*?^\}$", (self.root / "service.sh").read_text(encoding="utf-8"))
        only_python = Path(self.tmp.name) / "only-python"
        only_python.mkdir()
        (only_python / "python3").symlink_to(sys.executable)
        result = subprocess.run([shutil.which("bash"), "-c", function.group(0) + "\nlaunchctl_within 5 print x"],
                                env=dict(os.environ, PATH=str(only_python)), capture_output=True, text=True,
                                timeout=20, check=False)
        self.assertEqual(125, result.returncode, result.stdout + result.stderr)
        self.assertTrue(result.stdout.startswith("launchctl could not be started:"), result.stdout)

    def test_the_clock_is_shared_between_processes(self) -> None:
        # monotonic_now runs a new python3 each time: two readings 1.2 s apart must differ by at
        # least 1 s. (time.monotonic() in the macOS /usr/bin/python3 starts at 0 in every process.)
        function = re.search(r"(?ms)^monotonic_now\(\) \{.*?^\}$", (self.root / "service.sh").read_text(encoding="utf-8"))
        path = os.environ.get("PATH", "")
        if Path("/usr/bin/python3").exists():
            path = "/usr/bin:" + path
        result = subprocess.run(["bash", "-c", function.group(0) + "\na=$(monotonic_now); /bin/sleep 1.2; b=$(monotonic_now); echo $((b - a))"],
                                env=dict(os.environ, PATH=path), capture_output=True, text=True, timeout=20, check=False)
        self.assertGreaterEqual(int(result.stdout.strip()), 1, result.stderr)

    def test_stop_goes_on_to_the_bootout_when_its_first_probe_is_inconclusive(self) -> None:
        # The first print fails for an unrelated reason: that is not "not loaded". Stop sends the
        # bootout and reports success only once launchctl says the job is gone.
        self.loaded("user")
        (self.state / "print-error-until").write_text("3\n", encoding="utf-8")
        result = self.service("stop")
        self.assertIn("Service stopped", result.stdout, result.stdout + result.stderr)
        self.assertIn("bootout user/%d/%s" % (self.uid, self.LABEL), self.log())
        self.assertGreaterEqual(self.clock(), 3, "stopped only after a print could confirm it")

    def test_stop_fails_when_it_cannot_confirm_the_unload(self) -> None:
        # The job is seen loaded, then every print after the bootout fails for an unrelated reason:
        # stop reports that it could not confirm the unload instead of "stopped".
        self.loaded("user")
        (self.state / "print-error-after-bootout").touch()
        result = self.service("stop")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("could not be confirmed unloaded", result.stdout + result.stderr)
        self.assertNotIn("Service stopped", result.stdout)
        self.assertIn("bootout user/%d/%s" % (self.uid, self.LABEL), self.log())

    def test_install_keeps_waiting_through_a_failed_print(self) -> None:
        # launchctl print fails for another reason while the daemon drains: that is not "unloaded".
        self.loaded("user")
        (self.state / "slow-exit").write_text("2\n", encoding="utf-8")
        (self.state / "print-error-after-bootout").write_text("6\n", encoding="utf-8")
        result = self.service("install")
        self.assertIn("Service installed and started", result.stdout, result.stdout + result.stderr)
        self.assertGreaterEqual(self.clock(), 6)
        self.assertEqual(1, sum(1 for line in self.log() if line.startswith("bootstrap ")))

    def test_stop_finds_the_job_in_user(self) -> None:
        (self.state / "gui").touch()
        self.loaded("user")
        result = self.service("stop")
        self.assertIn("Service stopped", result.stdout, result.stdout + result.stderr)
        self.assertFalse(self.is_loaded("user"))

    def test_status_commands_never_touch_launchd_for_labels(self) -> None:
        self.assertEqual(0, self.service("labels").returncode)
        self.assertEqual([], self.log())


# ------------------------------------------------------------- dashboard-ci.py


class FakeInstaller:
    """The two installer calls plan makes; select_python() reports on stdout as the real one does."""

    INTERPRETER = Path("/opt/homebrew/bin/python3.12")
    REPORT = "[dashboard] interpreter: /opt/homebrew/bin/python3.12 (3.12)"

    def __init__(self, fail_in=None):
        self.fail_in = fail_in
        self.requirements = []

    def select_python(self):
        print(self.REPORT)
        if self.fail_in == "select_python":
            raise SystemExit(1)
        return self.INTERPRETER

    def pip_install_args(self, requirements):
        self.requirements.append(requirements)
        if self.fail_in == "pip_install_args":
            raise SystemExit(1)
        return ["install", "--no-input", "-r", str(requirements)]


class DashboardCiScriptTest(unittest.TestCase):
    """scripts/dashboard-ci.py: what plan prints and how run-tests judges a run."""

    PLAN = ["/opt/homebrew/bin/python3.12", "install", "--no-input", "-r", "requirements-dashboard.txt"]

    def capture(self, func, *args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            value = func(*args)
        return value, stdout.getvalue(), stderr.getvalue()

    def test_plan_lines_are_the_interpreter_then_the_pip_arguments(self) -> None:
        installer = FakeInstaller()
        lines, stdout, stderr = self.capture(ci.plan_lines, installer, Path("requirements-dashboard.txt"))
        self.assertEqual(self.PLAN, lines)
        self.assertEqual([Path("requirements-dashboard.txt")], installer.requirements)
        # The installer's report would otherwise be read as the interpreter.
        self.assertEqual("", stdout)
        self.assertEqual(FakeInstaller.REPORT + "\n", stderr)

    def test_plan_prints_the_interpreter_then_one_pip_argument_per_line_on_stdout_only(self) -> None:
        installer = FakeInstaller()
        with mock.patch.object(ci, "load_installer", return_value=installer):
            code, stdout, stderr = self.capture(ci.main, ["plan"])
        self.assertEqual(0, code)
        # The step's read loop takes line 1 as the interpreter and every later
        # line as a pip argument, in this order.
        self.assertEqual("".join(line + "\n" for line in self.PLAN), stdout)
        self.assertEqual(FakeInstaller.REPORT + "\n", stderr)
        self.assertEqual(
            [Path("requirements-dashboard.txt")],
            installer.requirements,
            "relative to the repository root the step runs in",
        )

    def test_a_failing_plan_prints_nothing_on_stdout(self) -> None:
        # Half an answer (the interpreter without its pip arguments) must not
        # reach the read loop: plan prints only once both calls returned.
        for where in ("select_python", "pip_install_args"):
            with self.subTest(where):
                stdout, stderr = io.StringIO(), io.StringIO()
                with mock.patch.object(ci, "load_installer", return_value=FakeInstaller(fail_in=where)):
                    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                        with self.assertRaises(SystemExit) as raised:
                            ci.main(["plan"])
                self.assertEqual(1, raised.exception.code)
                self.assertEqual("", stdout.getvalue())

    def test_plan_loads_the_installer_beside_it(self) -> None:
        installer = ci.load_installer()
        self.assertEqual("install_dashboard", installer.__name__)
        self.assertEqual(SCRIPT.resolve(), Path(installer.__file__).resolve())
        for name in ("select_python", "pip_install_args"):
            self.assertTrue(callable(getattr(installer, name, None)), name)

    @staticmethod
    def result(run=0, failed=0, skipped=0, expected_failures=0) -> unittest.TestResult:
        """A real TestResult filled in directly, without running anything."""
        result = unittest.TestResult()
        result.testsRun = run
        test = unittest.FunctionTestCase(lambda: None)
        try:
            raise AssertionError("boom")
        except AssertionError:
            err = sys.exc_info()
        for _ in range(failed):
            result.addFailure(test, err)
        for _ in range(skipped):
            result.addSkip(test, "no")
        for _ in range(expected_failures):
            result.addExpectedFailure(test, err)
        return result

    def test_judge(self) -> None:
        failed = "dashboard venv test run failed"
        cases = {
            "clean": (self.result(run=3), None),
            "expected failure only": (self.result(run=2, expected_failures=1), None),
            "failing": (self.result(run=3, failed=1), failed),
            # A failure is reported as one, not as the skip beside it.
            "failing and skipped": (self.result(run=3, failed=1, skipped=1), failed),
            "empty": (self.result(run=0), "the dashboard venv test run found no tests"),
            "skipped": (
                self.result(run=3, skipped=2),
                "2 tests skipped in the dashboard venv test run; every test must run here",
            ),
            # An expected failure counts as a success; the skip beside it still fails the run.
            "skipped beside an expected failure": (
                self.result(run=3, skipped=1, expected_failures=1),
                "1 tests skipped in the dashboard venv test run; every test must run here",
            ),
        }
        for label, (result, message) in cases.items():
            with self.subTest(label):
                self.assertEqual(message, ci.judge(result))

    def run_tests_with(self, result):
        calls = []

        def fake_main(*args, **kwargs):
            calls.append((args, kwargs, sys.path[0]))
            return SimpleNamespace(result=result)

        # A sys.path[0] that is not the working directory, as running the
        # script by path leaves it (scripts/). The fake main never discovers
        # anything: a real one here would run this suite inside itself.
        with mock.patch.object(sys, "path", ["/nowhere/scripts"] + sys.path[1:]):
            with mock.patch.object(ci.unittest, "main", side_effect=fake_main):
                code, stdout, _ = self.capture(ci.main, ["run-tests"])
        return code, stdout, calls

    def test_run_tests_discovers_tests_from_the_working_directory(self) -> None:
        code, stdout, calls = self.run_tests_with(self.result(run=1))
        self.assertEqual(0, code, stdout)
        self.assertEqual("", stdout)
        self.assertEqual(
            [((), {"module": None, "argv": ["unittest", "discover", "-s", "tests"], "exit": False}, os.getcwd())],
            calls,
        )

    def test_run_tests_fails_with_the_judgement(self) -> None:
        cases = {
            "failing": (self.result(run=3, failed=1), "::error::dashboard venv test run failed\n"),
            "empty": (self.result(run=0), "::error::the dashboard venv test run found no tests\n"),
            "skipped": (
                self.result(run=3, skipped=1),
                "::error::1 tests skipped in the dashboard venv test run; every test must run here\n",
            ),
        }
        for label, (result, error) in cases.items():
            with self.subTest(label):
                code, stdout, _ = self.run_tests_with(result)
                self.assertEqual(1, code)
                self.assertEqual(error, stdout)


# ------------------------------------------------------------ interpreter pick


class InterpreterSelectionTest(unittest.TestCase):
    def test_rejects_stock_python39_and_requires_310(self) -> None:
        self.assertEqual((3, 10), mod.MIN_PYTHON)
        self.assertNotIn("/usr/bin", mod.PYTHON_SEARCH_DIRS)

    def _select(self, available):
        def fake_version(path):
            return available.get(str(path))

        with mock.patch.object(mod, "python_candidates", return_value=[Path(p) for p in available]):
            with mock.patch.object(mod, "interpreter_version", side_effect=fake_version):
                return mod.select_python()

    def test_prefers_newest_verified_minor_over_bleeding_edge(self) -> None:
        chosen = self._select(
            {
                "/opt/homebrew/bin/python3.14": (3, 14),
                "/opt/homebrew/bin/python3.13": (3, 13),
                "/opt/homebrew/bin/python3.11": (3, 11),
            }
        )
        self.assertEqual(Path("/opt/homebrew/bin/python3.13"), chosen)

    def test_accepts_newer_than_verified_when_it_is_all_there_is(self) -> None:
        chosen = self._select({"/opt/homebrew/bin/python3.14": (3, 14)})
        self.assertEqual(Path("/opt/homebrew/bin/python3.14"), chosen)

    def test_ignores_too_old_interpreters(self) -> None:
        chosen = self._select(
            {"/usr/local/bin/python3": (3, 9), "/opt/homebrew/bin/python3.12": (3, 12)}
        )
        self.assertEqual(Path("/opt/homebrew/bin/python3.12"), chosen)

    def test_fails_loudly_when_no_supported_interpreter(self) -> None:
        with self.assertRaises(SystemExit):
            self._select({"/usr/local/bin/python3": (3, 9)})

    def test_explicit_python_must_satisfy_minimum(self) -> None:
        with mock.patch.object(mod, "interpreter_version", return_value=(3, 9)):
            with self.assertRaises(SystemExit):
                mod.select_python("/usr/bin/python3")


# -------------------------------------------------------------------- the venv


class FakeRunTest(unittest.TestCase):
    def test_commands_are_found_by_a_whole_argument_not_a_path_substring(self) -> None:
        """A temp dir such as ``tmpipxs_4hd`` contains "pip": the venv command used to pass for the pip one."""
        runner = FakeRun()
        with tempfile.TemporaryDirectory() as tmp:
            venv = Path(tmp) / "tmpipxs_4hd" / "venvs" / "v1"
            create = ["/opt/homebrew/bin/python3.12", "-m", "venv", str(venv)]
            install = [str(venv / "bin" / "python"), "-m", "pip", "install", "-r", "requirements-dashboard.txt"]
            runner(create)
            runner(install)
        self.assertEqual(runner.commands_containing("pip"), [install])
        self.assertEqual(runner.commands_containing("venv"), [create], "the venvs/ directory is not the venv module")


class VenvTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = make_tree(Path(self.tmp.name) / "tree")
        self.venvs = Path(self.tmp.name) / "venvs"
        self.runner = FakeRun()
        patcher = mock.patch.object(mod, "run", self.runner)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def test_venv_is_created_outside_the_deployed_tree(self) -> None:
        venv = mod.ensure_venv(self.root, "v1", self.venvs, Path("/opt/homebrew/bin/python3.12"))
        self.assertEqual(self.venvs / "v1", venv)
        self.assertNotIn(str(self.root), str(venv))
        self.assertEqual(0o700, self.venvs.stat().st_mode & 0o777)
        create = self.runner.commands_containing("venv")[0]
        self.assertEqual(["/opt/homebrew/bin/python3.12", "-m", "venv", str(venv)], create)

    def test_dependencies_installed_from_pinned_requirements(self) -> None:
        venv = mod.ensure_venv(self.root, "v1", self.venvs, Path("/opt/homebrew/bin/python3.12"))
        pip = self.runner.commands_containing("pip")[0]
        self.assertEqual(str(mod.venv_python(venv)), pip[0])
        self.assertIn("-r", pip)
        self.assertIn(str(self.root / "requirements-dashboard.txt"), pip)
        self.assertNotIn("--require-hashes", pip)

    def test_hashed_requirements_enable_require_hashes(self) -> None:
        (self.root / "requirements-dashboard.txt").write_text(
            "starlette==1.6.0 --hash=sha256:abc\n", encoding="utf-8"
        )
        mod.ensure_venv(self.root, "v1", self.venvs, Path("/opt/homebrew/bin/python3.12"))
        pip = self.runner.commands_containing("pip")[0]
        self.assertIn("--require-hashes", pip)

    def test_pip_install_args_for_unhashed_requirements(self) -> None:
        requirements = self.root / "requirements-dashboard.txt"
        self.assertEqual(
            [
                "install",
                "--no-input",
                "--disable-pip-version-check",
                "--upgrade-strategy",
                "only-if-needed",
                "-r",
                str(requirements),
            ],
            mod.pip_install_args(requirements),
        )

    def test_pip_install_args_for_hashed_requirements(self) -> None:
        requirements = self.root / "requirements-dashboard.txt"
        requirements.write_text("starlette==1.6.0 --hash=sha256:abc\n", encoding="utf-8")
        self.assertEqual(
            [
                "install",
                "--require-hashes",
                "--no-input",
                "--disable-pip-version-check",
                "--upgrade-strategy",
                "only-if-needed",
                "-r",
                str(requirements),
            ],
            mod.pip_install_args(requirements),
        )

    def test_ensure_venv_takes_its_pip_arguments_from_pip_install_args(self) -> None:
        # deploy.yml's web tier step installs with pip_install_args() too, so
        # this delegation is what makes CI install what the deploy installs.
        # Stand-in arguments, not an equality with the real list: the same
        # flags spelled out again inside ensure_venv() must fail here.
        sentinel = ["install", "SENTINEL-FLAG", "-r", "SENTINEL-PATH"]
        with mock.patch.object(mod, "pip_install_args", return_value=sentinel) as pip_install_args:
            venv = mod.ensure_venv(self.root, "v1", self.venvs, Path("/opt/homebrew/bin/python3.12"))
        pip_install_args.assert_called_once_with(self.root / "requirements-dashboard.txt")
        self.assertEqual(
            [[str(mod.venv_python(venv)), "-m", "pip", "install", "SENTINEL-FLAG", "-r", "SENTINEL-PATH"]],
            self.runner.commands_containing("pip"),
        )

    def test_missing_requirements_fails_instead_of_skipping(self) -> None:
        (self.root / "requirements-dashboard.txt").unlink()
        with self.assertRaises(SystemExit):
            mod.ensure_venv(self.root, "v1", self.venvs, Path("/opt/homebrew/bin/python3.12"))

    def test_completed_venv_is_reused_and_partial_one_rebuilt(self) -> None:
        first = mod.ensure_venv(self.root, "v1", self.venvs, Path("/opt/homebrew/bin/python3.12"))
        self.assertTrue((first / mod.VENV_MARKER).is_file())
        before = len(self.runner.calls)
        mod.ensure_venv(self.root, "v1", self.venvs, Path("/opt/homebrew/bin/python3.12"))
        self.assertEqual(before, len(self.runner.calls), "completed venv must not be rebuilt")

        (first / mod.VENV_MARKER).unlink()
        mod.ensure_venv(self.root, "v1", self.venvs, Path("/opt/homebrew/bin/python3.12"))
        self.assertGreater(len(self.runner.calls), before)
        self.assertTrue((first / mod.VENV_MARKER).is_file())

    def test_prune_venvs_keeps_the_given_venvs_and_the_newest_previous_ones(self) -> None:
        # Venvs no longer accumulate forever, but a rollback runtime is
        # still kept: the ones named in ``keep`` whatever their age, plus the
        # newest ``keep_previous`` others. Only directories holding a pyvenv.cfg go.
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            names = ["v%d" % index for index in range(1, 7)]  # v1 oldest ... v6 newest
            for age, name in enumerate(reversed(names), start=1):
                (base / name).mkdir()
                (base / name / "pyvenv.cfg").write_text("home = x\n", encoding="utf-8")
                stamp = time.time() - age * 86400
                os.utime(str(base / name), (stamp, stamp))
            removed = mod.prune_venvs(base, keep=[base / "v1", None], keep_previous=2)
            self.assertEqual(sorted(removed), ["v2", "v3", "v4"])
            self.assertEqual(sorted(path.name for path in base.iterdir()), ["v1", "v5", "v6"])
            self.assertEqual(mod.prune_venvs(base, keep=[], keep_previous=5), [], "fewer than keep_previous: none go")
            # A directory whose pyvenv.cfg is a symlink is not a venv this installer made.
            fake = base / "fake"
            fake.mkdir()
            (fake / "pyvenv.cfg").symlink_to(base / "v1" / "pyvenv.cfg")
            os.utime(str(fake), (1, 1))
            self.assertEqual(sorted(mod.prune_venvs(base, keep=[], keep_previous=0)), ["v1", "v5", "v6"])
            self.assertTrue(fake.is_dir())

    def test_version_directory_name_is_validated(self) -> None:
        (self.root / "VERSION").write_text("../../escape\n", encoding="utf-8")
        with self.assertRaises(SystemExit):
            mod.read_version(self.root)


# ----------------------------------------------------------------- settings io


class SettingsMergeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "secrets" / "dashboard-secrets.json"
        self.managed = {
            "public_url": mod.CANONICAL_PUBLIC_URL,
            "config_path": "/opt/review-of-legends/main/config/reviewer.json",
        }

    def test_creates_defaults_without_inventing_provider_credentials(self) -> None:
        settings, missing = mod.merge_settings(self.path, self.managed)
        self.assertEqual(mod.CANONICAL_PUBLIC_URL, settings["public_url"])
        self.assertEqual(
            sorted(list(mod.MANAGED_SETTING_KEYS) + list(mod.GENERATED_SETTING_KEYS)),
            sorted(settings),
        )
        self.assertEqual(["google_client_id", "google_client_secret"], list(mod.AUTH_SETTING_KEYS))
        self.assertEqual(list(mod.AUTH_SETTING_KEYS), missing)
        for key in mod.AUTH_SETTING_KEYS:
            self.assertNotIn(key, settings, "Google credentials are the operator's to provision")
        self.assertNotIn("llmux_api_key", settings)

    def test_session_secret_is_generated_once_and_never_rotated(self) -> None:
        first, _ = mod.merge_settings(self.path, self.managed)
        generated = first["session_secret"]
        self.assertGreaterEqual(len(generated), 32)
        second, _ = mod.merge_settings(self.path, self.managed)
        self.assertEqual(generated, second["session_secret"], "rotating would drop live sessions")
        self.assertEqual(generated, json.loads(self.path.read_text(encoding="utf-8"))["session_secret"])

    def test_generated_session_secret_is_not_printed(self) -> None:
        with mock.patch("builtins.print") as printer:
            settings, _ = mod.merge_settings(self.path, self.managed)
        rendered = " ".join(str(call) for call in printer.call_args_list)
        self.assertNotIn(settings["session_secret"], rendered)
        self.assertIn("session_secret", rendered)

    def test_permissions_are_private(self) -> None:
        mod.merge_settings(self.path, self.managed)
        self.assertEqual(0o600, self.path.stat().st_mode & 0o777)
        self.assertEqual(0o700, self.path.parent.stat().st_mode & 0o777)

    def test_existing_credentials_are_preserved(self) -> None:
        self.path.parent.mkdir(parents=True)
        original = {
            "google_client_id": "cid",
            "google_client_secret": "shhh",
            "session_secret": "s" * 40,
            "llmux_api_key": "key",
            "llmux_base_url": "http://127.0.0.1:3456",
            "config_path": "/stale/reviewer.json",
            "store_path": "/operator/chosen/dashboard.sqlite3",
        }
        self.path.write_text(json.dumps(original), encoding="utf-8")
        settings, missing = mod.merge_settings(self.path, self.managed)
        self.assertEqual([], missing)
        self.assertEqual(self.managed["config_path"], settings["config_path"], "deploy paths refresh")
        for key in (
            "google_client_id",
            "google_client_secret",
            "session_secret",
            "llmux_api_key",
            "llmux_base_url",
            "store_path",
        ):
            self.assertEqual(original[key], settings[key])

    def test_public_url_is_refreshed_to_canonical(self) -> None:
        # dashboard_web.validate_settings rejects any other origin, so a stale
        # value would only crash-loop the job.
        self.path.parent.mkdir(parents=True)
        self.path.write_text(json.dumps({"public_url": "https://rol.other.internal"}), encoding="utf-8")
        settings, _ = mod.merge_settings(self.path, self.managed)
        self.assertEqual(mod.CANONICAL_PUBLIC_URL, settings["public_url"])

    def test_store_path_is_left_to_the_web_tier_derivation(self) -> None:
        self.assertNotIn("store_path", mod.MANAGED_SETTING_KEYS)
        settings, _ = mod.merge_settings(self.path, self.managed)
        self.assertNotIn("store_path", settings)

    def test_provider_secret_values_are_never_printed(self) -> None:
        self.path.parent.mkdir(parents=True)
        self.path.write_text(json.dumps({"google_client_secret": "TOPSECRET"}), encoding="utf-8")
        with mock.patch("builtins.print") as printer:
            mod.merge_settings(self.path, self.managed)
        rendered = " ".join(str(call) for call in printer.call_args_list)
        self.assertNotIn("TOPSECRET", rendered)
        self.assertIn("google_client_secret", rendered, "key names are safe and useful")

    def test_unparsable_file_is_not_overwritten(self) -> None:
        self.path.parent.mkdir(parents=True)
        self.path.write_text("{not json", encoding="utf-8")
        with self.assertRaises(SystemExit):
            mod.merge_settings(self.path, self.managed)
        self.assertEqual("{not json", self.path.read_text(encoding="utf-8"))

    def test_write_is_atomic_and_leaves_no_temp_files(self) -> None:
        mod.merge_settings(self.path, self.managed)
        leftovers = [child.name for child in self.path.parent.iterdir() if child.name != self.path.name]
        self.assertEqual([], leftovers)

    def test_settings_live_outside_the_rsynced_tree(self) -> None:
        args = mod.build_parser().parse_args(["install"])
        with mock.patch.dict(os.environ, {"HOME": "/Users/operator"}, clear=False):
            resolved = mod.settings_path(args)
            self.assertEqual(Path("/Users/operator/review-of-legends/dashboard-secrets.json"), resolved)
            self.assertEqual(Path("/Users/operator/review-of-legends/venvs"), mod.venv_root(args))


# ---------------------------------------------------------------------- plist


class PlistTest(unittest.TestCase):
    def test_plist_runs_venv_python_against_external_settings(self) -> None:
        spec = mod.build_plist(
            Path("/opt/review-of-legends/main"),
            Path("/Users/operator/review-of-legends/venvs/v1"),
            Path("/Users/operator/review-of-legends/dashboard-secrets.json"),
        )
        self.assertEqual(mod.LABEL, spec["Label"])
        self.assertNotEqual(mod.DAEMON_LABEL, mod.LABEL)
        self.assertEqual(
            [
                "/Users/operator/review-of-legends/venvs/v1/bin/python",
                "-m",
                "code_review_service.dashboard_web",
                "--settings",
                "/Users/operator/review-of-legends/dashboard-secrets.json",
            ],
            spec["ProgramArguments"],
        )
        self.assertEqual("/opt/review-of-legends/main", spec["WorkingDirectory"])
        self.assertEqual("/opt/review-of-legends/main", spec["EnvironmentVariables"]["PYTHONPATH"])
        self.assertTrue(spec["KeepAlive"])
        self.assertTrue(spec["RunAtLoad"])

    def test_plistlib_escapes_hostile_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            weird = Path(tmp) / "a&b<c>'d"
            spec = mod.build_plist(weird, weird / "venv", weird / "settings.json")
            destination = Path(tmp) / "job.plist"
            mod.write_plist(spec, destination)
            with destination.open("rb") as handle:
                parsed = plistlib.load(handle)
            self.assertEqual(spec, parsed)
            self.assertEqual(0o600, destination.stat().st_mode & 0o777)
            self.assertIn("&amp;", destination.read_text(encoding="utf-8"))

    def test_bind_address_is_fixed_loopback(self) -> None:
        self.assertEqual("127.0.0.1", mod.BIND_HOST)
        self.assertEqual(8840, mod.BIND_PORT)
        self.assertEqual("http://127.0.0.1:8840", mod.BASE_URL)


# ------------------------------------------------------------------- preflight


class ExecutorPathContractTest(unittest.TestCase):
    """Lock/pause/store paths come from the live tree, not from copied strings."""

    def test_paths_match_dashboard_execution_for_this_worktree(self) -> None:
        from code_review_service import dashboard_execution as de
        from code_review_service import service as svc
        from tests.shipped_config import app_key_stand_in

        config_path = ROOT / "config" / "reviewer.json"
        # executor_paths loads the same config itself, so the stand-in covers both.
        with app_key_stand_in():
            config = svc.load_config(config_path)
            paths = mod.executor_paths(ROOT)
        state_path = svc.expand_path(
            config.get("state_path", "data/state.json"), svc.service_root_for_config(config_path)
        )
        self.assertTrue(paths["contract"], "the deployed tree must expose the drain contract")
        self.assertEqual(de.executor_lock_path(config, state_path), Path(paths["lock"]))
        self.assertEqual(de.executor_pause_path(config, state_path), Path(paths["pause"]))
        self.assertEqual(de.dashboard_db_path(config, state_path), paths["store"])
        self.assertIs(de.probe_executor_lock, paths["probe"])

    def test_fallback_is_announced_when_the_tree_predates_the_contract(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bare = make_tree(Path(tmp) / "old-tree")
            with mock.patch.object(mod, "warn") as warner:
                paths = mod.executor_paths(bare)
            self.assertFalse(paths["contract"])
            self.assertEqual(bare / "data" / "executor.lock", Path(paths["lock"]))
            self.assertEqual(bare / "data" / "executor.pause", Path(paths["pause"]))
            self.assertTrue(warner.call_args_list, "a missing contract must be reported")


class DaemonStatusTest(unittest.TestCase):
    """launchctl classification: only "not loaded" counts as stopped."""

    def _status(self, returncode: int, stdout: str) -> str:
        def fake_run(cmd, check=True, capture=False):
            return subprocess.CompletedProcess(list(cmd), returncode, stdout=stdout, stderr="")

        with mock.patch.object(mod, "run", side_effect=fake_run):
            return mod.daemon_status()

    def test_running(self) -> None:
        self.assertEqual(mod.DAEMON_RUNNING, self._status(0, "\tstate = running\n\tpid = 42\n"))

    def test_not_loaded_is_stopped(self) -> None:
        self.assertEqual(mod.DAEMON_STOPPED, self._status(113, "Could not find service in domain\n"))

    def test_launchctl_error_is_unknown(self) -> None:
        self.assertEqual(mod.DAEMON_UNKNOWN, self._status(1, "Bootstrap failed: 5: Input/output error\n"))

    def test_missing_state_line_is_unknown(self) -> None:
        self.assertEqual(mod.DAEMON_UNKNOWN, self._status(0, "\tpid = 42\n"))

    def test_other_states_are_unknown_not_stopped(self) -> None:
        self.assertEqual(mod.DAEMON_UNKNOWN, self._status(0, "\tstate = waiting\n"))

    def _status_by_domain(self, answers: dict) -> str:
        def fake_run(cmd, check=True, capture=False):
            code, stdout = answers[cmd[2].rsplit("/", 1)[0]]
            return subprocess.CompletedProcess(list(cmd), code, stdout=stdout, stderr="")

        with mock.patch.object(mod, "run", side_effect=fake_run):
            return mod.daemon_status()

    def test_a_daemon_loaded_in_the_user_domain_is_running(self) -> None:
        # A job loaded by hand into user/ while the console login's gui/ exists (launchctl's own wording).
        not_here = (113, 'Bad request.\nCould not find service "x" in domain for user gui: 501\n')
        running = (0, "\tstate = running\n\tpid = 42\n")
        self.assertEqual(mod.DAEMON_RUNNING, self._status_by_domain({mod.gui_domain(): not_here, mod.user_domain(): running}))

    def test_a_host_with_no_console_login_has_no_gui_domain(self) -> None:
        no_gui = (112, "Bad request.\nCould not find domain for user gui: 501\n")
        not_loaded = (113, 'Bad request.\nCould not find service "x" in domain for uid: 501\n')
        self.assertEqual(mod.DAEMON_STOPPED, self._status_by_domain({mod.gui_domain(): no_gui, mod.user_domain(): not_loaded}))
        running = (0, "\tstate = running\n\tpid = 42\n")
        self.assertEqual(mod.DAEMON_RUNNING, self._status_by_domain({mod.gui_domain(): no_gui, mod.user_domain(): running}))

    def test_running_in_one_domain_beats_an_error_in_the_other(self) -> None:
        error = (1, "Could not print domain: 1: Operation not permitted\n")
        running = (0, "\tstate = running\n\tpid = 42\n")
        self.assertEqual(mod.DAEMON_RUNNING, self._status_by_domain({mod.gui_domain(): error, mod.user_domain(): running}))
        self.assertEqual(mod.DAEMON_RUNNING, self._status_by_domain({mod.gui_domain(): running, mod.user_domain(): error}))

    def test_an_error_in_either_domain_is_unknown(self) -> None:
        not_loaded = (113, "Could not find service\n")
        error = (1, "Could not print domain: 1: Operation not permitted\n")
        self.assertEqual(mod.DAEMON_UNKNOWN, self._status_by_domain({mod.gui_domain(): not_loaded, mod.user_domain(): error}))
        self.assertEqual(mod.DAEMON_UNKNOWN, self._status_by_domain({mod.gui_domain(): error, mod.user_domain(): not_loaded}))


class LoadedJobLookupTest(unittest.TestCase):
    """State and venv lookups follow the domain the job is loaded in, not the install domain."""

    def test_a_job_loaded_only_in_user_is_read_there_while_a_console_login_exists(self) -> None:
        runner = FakeRun()
        runner.loaded_program = "/v/venvs/x/bin/python"
        runner.unloaded.add("%s/%s" % (mod.gui_domain(), mod.LABEL))
        with mock.patch.object(mod, "run", runner):
            self.assertEqual("running", mod.launchctl_state(mod.LABEL))
            self.assertEqual(Path("/v/venvs/x"), mod.loaded_venv(mod.LABEL))


def isolate_label_locks(test: unittest.TestCase) -> None:
    """A lock registry of the test's own; the lock descriptors it took are closed afterwards."""
    patcher = mock.patch.dict(mod._LABEL_LOCKS, clear=True)
    patcher.start()
    test.addCleanup(patcher.stop)
    test.addCleanup(lambda: [os.close(fd) for fd in mod._LABEL_LOCKS.values()])


class LaunchdDomainTest(unittest.TestCase):
    """Where a job is (re)started: gui/ when the host has a console login, else user/."""

    def setUp(self) -> None:
        self.calls = []
        self.loaded = set()  # "domain/label" pairs launchd has loaded
        self.gui = True
        self.gui_refused = False  # the caller is in the background session: bootstrap gui/ fails
        # A simulated clock: only sleep moves it, launchctl reads it.
        self.now = 0.0
        self.exit_seconds = 0.0  # how long a booted-out job keeps running its SIGTERM handler
        self.exits_at = {}  # "domain/label" -> clock time it leaves launchd
        # Before this time a label print of a draining job fails with an unrelated error.
        self.print_error_until = 0.0
        self.stall_prints = False  # every label print hangs until its time limit cuts it off
        self.probe_limits = []  # (clock, timeout, after a bootout) of every label print
        self.booted_out = False
        self.other_loader = False  # another process loads the label into user/ just before our bootstrap
        self.bootstrap_timeout = False  # launchctl bootstrap does not answer
        self.bootstrap_spawn_fails = False  # launchctl bootstrap cannot be started (EAGAIN)
        self.bootstrap_timeouts = []  # the time limit of every bootstrap
        self.bootout_timeouts = []  # the time limit of every bootout
        self.reload_into_gui_at = None  # from this time on, the recovery job has the label loaded in gui/
        self.replace_plist_at_bootout = False  # another process writes its own plist at every bootout
        self.swap_plist = False  # another process swaps the plist while launchd reads it
        self.domain_print_timeout = False  # launchctl print <domain> does not answer
        self.first_bootout_timeout = False  # the first launchctl bootout does not answer
        self.replace_plist_at_refusal = False  # another process writes its own plist when a bootstrap is refused
        self.fifo_after_bootstrap = False  # another process puts a FIFO at the plist path once launchd read it
        self.plist_at_bootout = []  # the plist bytes (None: no file) at every bootout
        self.stall_gui_from = None  # from this time on, a gui/ label print hangs until its limit
        self.slow_gui = None  # (from, until): from then on a gui/ label print answers "not found" at until
        self.print_error_domains = set()  # "gui"/"user": every label print there fails
        self.stall_gui_after_refusal = False  # the first gui/ label print after a refused bootstrap hangs
        self.refused = False
        self.print_errors_after_refusal = None  # "gui"/"user": label prints there fail once a bootstrap was refused
        self.refused_once = False
        self.user_refused = False  # bootstrap user/ fails too
        # The lock files (hold_label_lock) live under HOME: a temporary one.
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        patcher = mock.patch.dict(os.environ, {"HOME": home.name})
        patcher.start()
        self.addCleanup(patcher.stop)
        isolate_label_locks(self)
        # The plist a restart bootstraps (its bytes are what the retry writes back).
        self.plist = self.home / "job.plist"
        self.plist.write_bytes(plistlib.dumps({"Label": mod.LABEL}))

    def fake_run(self, cmd, check=True, capture=False, timeout=None):
        cmd = [str(part) for part in cmd]
        self.calls.append(cmd)
        # A wait that polls without sleeping never moves the clock: fail instead of spinning.
        self.assertLess(len(self.calls), 5000, "launchctl polled without sleeping")
        code = 0
        stdout = ""
        if cmd[1] == "print":
            target = cmd[2]
            if self.reload_into_gui_at is not None and self.now >= self.reload_into_gui_at:
                self.reload_into_gui_at = None
                self.loaded.add("%s/%s" % (mod.gui_domain(), mod.LABEL))
            if target.endswith("/" + mod.LABEL):
                self.probe_limits.append((self.now, timeout, self.booted_out))
            stalled_gui = (self.stall_gui_from is not None and target.startswith("gui/")
                           and self.now >= self.stall_gui_from)
            if self.stall_gui_after_refusal and self.refused and target.startswith("gui/") and target.endswith("/" + mod.LABEL):
                self.refused = False
                stalled_gui = True
            if target.endswith("/" + mod.LABEL) and ((self.stall_prints and self.booted_out) or stalled_gui):
                self.now += timeout if timeout is not None else 3600
                raise subprocess.TimeoutExpired(cmd, timeout)
            if target in (mod.gui_domain(), mod.user_domain()) and self.domain_print_timeout:
                raise subprocess.TimeoutExpired(cmd, timeout)
            if target == mod.gui_domain():
                code = 0 if self.gui else 112
            elif target == mod.user_domain():
                code = 0
            elif target.startswith(mod.gui_domain() + "/") and not self.gui:
                code, stdout = 112, "Could not find domain for user gui: %d\n" % os.getuid()
            elif ((self.now < self.print_error_until and target in self.exits_at)
                  or target.split("/")[0] in self.print_error_domains
                  or (self.refused_once and target.split("/")[0] == self.print_errors_after_refusal)):
                code, stdout = 1, "Could not print domain: 1: Operation not permitted\n"
            elif self.slow_gui and target.startswith("gui/") and self.now >= self.slow_gui[0]:
                self.now = self.slow_gui[1]
                code, stdout = 113, 'Could not find service "%s"\n' % mod.LABEL
            else:
                if target in self.exits_at and self.now >= self.exits_at[target]:
                    del self.exits_at[target]
                    self.loaded.discard(target)
                code = 0 if target in self.loaded else 113
                if code == 0:
                    stdout = "\tstate = running\n\tpid = 42\n"
                else:
                    stdout = 'Could not find service "%s"\n' % mod.LABEL
        elif cmd[1] == "bootout":
            self.bootout_timeouts.append(timeout)
            if self.first_bootout_timeout:
                self.first_bootout_timeout = False
                self.now += timeout if timeout is not None else 3600
                raise subprocess.TimeoutExpired(cmd, timeout)
            self.booted_out = True
            self.plist_at_bootout.append(mod.read_or_none(self.plist))  # never blocks on a FIFO
            if self.replace_plist_at_bootout:
                self.plist.write_bytes(b"<!-- recovery -->")
            if cmd[2] in self.loaded:
                if self.exit_seconds:
                    self.exits_at.setdefault(cmd[2], self.now + self.exit_seconds)
                else:
                    self.loaded.discard(cmd[2])
        elif cmd[1] == "bootstrap":
            self.bootstrap_timeouts.append(timeout)
            if self.bootstrap_spawn_fails:
                raise OSError(errno.EAGAIN, "launchctl could not be started")
            if self.bootstrap_timeout:
                # launchd took the job before the reply was lost.
                self.loaded.add("%s/%s" % (cmd[2], mod.LABEL))
                self.now += timeout if timeout is not None else 3600
                raise subprocess.TimeoutExpired(cmd, timeout)
            if self.other_loader:
                # Another process loads the label into user/ first; our bootstrap then fails with 5.
                self.other_loader = False
                self.loaded.add("%s/%s" % (mod.user_domain(), mod.LABEL))
            # A label still loaded anywhere (exiting), or gui/ from a background session: launchd refuses.
            if (any(target.endswith("/" + mod.LABEL) for target in self.loaded)
                    or (cmd[2] == mod.gui_domain() and self.gui_refused)
                    or (cmd[2] == mod.user_domain() and self.user_refused)):
                self.refused = self.refused_once = True
                code, stdout = 5, "Bootstrap failed: 5: Input/output error\n"
                if self.replace_plist_at_refusal:
                    Path(cmd[3]).write_bytes(b"<!-- recovery -->")
            else:
                self.loaded.add("%s/%s" % (cmd[2], mod.LABEL))
                if self.swap_plist:
                    Path(cmd[3]).write_bytes(Path(cmd[3]).read_bytes() + b"<!-- swapped -->\n")
                if self.fifo_after_bootstrap:
                    Path(cmd[3]).unlink()
                    os.mkfifo(cmd[3])
        completed = subprocess.CompletedProcess(cmd, code, stdout=stdout, stderr="")
        if check:
            completed.check_returncode()  # as subprocess.run(check=True) would
        return completed

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def clocked(self):
        stack = contextlib.ExitStack()
        stack.enter_context(mock.patch.object(mod, "run", side_effect=self.fake_run))
        stack.enter_context(mock.patch.object(mod.time, "sleep", side_effect=self.sleep))
        stack.enter_context(mock.patch.object(mod.time, "monotonic", side_effect=lambda: self.now))
        return stack

    def restart(self, destination: Path, target=None) -> None:
        with self.clocked():
            mod.bootstrap_job(destination, target or mod.domain(mod.LABEL))

    def test_a_restart_waits_for_the_old_job_to_finish_exiting(self) -> None:
        # launchctl bootout returns while the job runs its SIGTERM handler (8 s, as measured on a host);
        # a bootstrap before it leaves fails with 5.
        self.loaded.add("%s/%s" % (mod.user_domain(), mod.LABEL))
        self.exit_seconds = 8
        self.restart(self.plist)
        self.assertEqual({"%s/%s" % (mod.user_domain(), mod.LABEL)}, self.loaded)
        bootstraps = [cmd for cmd in self.calls if cmd[1] == "bootstrap"]
        self.assertEqual([["launchctl", "bootstrap", mod.user_domain(), str(self.plist)]], bootstraps,
                         "one bootstrap, after the job left")
        self.assertGreaterEqual(self.now, 8, "the bootstrap came after the 8 s drain")
        self.assertEqual([mod.PROBE_SECONDS] * 2, self.bootout_timeouts, "every bootout is bounded")

    def test_a_job_still_loaded_after_60_seconds_fails_the_restart_without_bootstrap(self) -> None:
        # The job outlasts the 60-second wait (but not by much: a missing deadline fails fast).
        self.loaded.add("%s/%s" % (mod.user_domain(), mod.LABEL))
        self.exit_seconds = 75
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
            self.restart(self.plist)
        self.assertIn("still loaded 60s after launchctl bootout", stderr.getvalue())
        self.assertFalse([cmd for cmd in self.calls if cmd[1] == "bootstrap"])
        self.assertGreaterEqual(self.now, 60, "the whole grace period was given")
        self.assertLess(self.now, 62)

    def test_an_old_job_draining_in_another_domain_holds_the_bootstrap(self) -> None:
        # The old job leaves gui/ slowly; the new one goes to user/ only after it has.
        self.loaded.add("%s/%s" % (mod.gui_domain(), mod.LABEL))
        self.exit_seconds = 8
        self.restart(self.plist, mod.user_domain())
        self.assertEqual([["launchctl", "bootstrap", mod.user_domain(), str(self.plist)]],
                         [cmd for cmd in self.calls if cmd[1] == "bootstrap"])
        self.assertGreaterEqual(self.now, 8, "the bootstrap came after the gui/ job left")
        self.assertEqual({"%s/%s" % (mod.user_domain(), mod.LABEL)}, self.loaded)

    def test_a_failed_print_is_not_taken_for_an_unloaded_job(self) -> None:
        # launchctl print fails for another reason for 5 s while the job drains: keep waiting.
        self.loaded.add("%s/%s" % (mod.user_domain(), mod.LABEL))
        self.exit_seconds = 3
        self.print_error_until = 5
        self.restart(self.plist)
        self.assertGreaterEqual(self.now, 5, "no bootstrap while print was failing")
        self.assertEqual({"%s/%s" % (mod.user_domain(), mod.LABEL)}, self.loaded)

    def test_stalled_probes_are_cut_off_and_share_the_deadline(self) -> None:
        # Every print hangs until its limit: each is cut off after PROBE_SECONDS, the rounds go on
        # probing both domains, none runs past the one deadline, and the restart fails there.
        self.loaded.add("%s/%s" % (mod.user_domain(), mod.LABEL))
        self.stall_prints = True
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
            self.restart(self.plist, mod.user_domain())
        self.assertAlmostEqual(60, self.now, msg="the last probe ends at the deadline, not after it")
        stalled = [(started, limit) for started, limit, after in self.probe_limits if after]
        self.assertEqual(6, len(stalled), "three rounds of two probes, then the deadline")
        for started, limit in stalled:
            self.assertLessEqual(limit, mod.PROBE_SECONDS)
            self.assertLessEqual(started + limit, 60 + 1e-9)
        self.assertIn("could not be confirmed unloaded 60s", stderr.getvalue())
        self.assertFalse([cmd for cmd in self.calls if cmd[1] == "bootstrap"])

    def test_a_label_another_process_loads_during_the_install_fails_it(self) -> None:
        # Another process loads the label between the wait and the bootstrap: the install does not
        # compete with it. That job is left as it is: no second unload, no kickstart. The gui/
        # print after the refusal stalls for a whole probe; user/ still gets its own.
        self.loaded.add("%s/%s" % (mod.user_domain(), mod.LABEL))
        self.other_loader = True
        self.stall_gui_after_refusal = True
        stderr = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
            self.restart(self.plist, mod.user_domain())
        self.assertIn("was loaded by another process during the install; left as it is", stderr.getvalue())
        self.assertEqual(1, len([cmd for cmd in self.calls if cmd[1] == "bootstrap"]))
        bootstrap = next(i for i, cmd in enumerate(self.calls) if cmd[1] == "bootstrap")
        self.assertFalse([cmd for cmd in self.calls[bootstrap:] if cmd[1] in ("bootout", "kickstart")])
        self.assertIn("%s/%s" % (mod.user_domain(), mod.LABEL), self.loaded)

    def test_a_label_another_process_loads_during_a_gui_install_takes_no_fallback(self) -> None:
        # The other process loads user/ at our gui/ bootstrap: not a refusal with the label loaded
        # nowhere. No rewrite for user/, no fallback, no kickstart.
        self.other_loader = True
        before = self.plist.read_bytes()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
            self.restart(self.plist, mod.gui_domain())
        self.assertIn("was loaded by another process during the install", stderr.getvalue())
        self.assertEqual(before, self.plist.read_bytes())
        self.assertEqual([["launchctl", "bootstrap", mod.gui_domain(), str(self.plist)]],
                         [cmd for cmd in self.calls if cmd[1] == "bootstrap"])
        self.assertFalse([cmd for cmd in self.calls if cmd[1] == "kickstart"])

    def test_an_answer_of_not_found_cut_short_by_the_deadline_is_not_absent(self) -> None:
        # From 55 s on the gui/ print answers "not found", but only at the deadline: user/, where
        # the job still is, gets no probe. That round is unconfirmed, never "absent".
        self.loaded.add("%s/%s" % (mod.user_domain(), mod.LABEL))
        self.exit_seconds = 75
        self.slow_gui = (55, 60)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
            self.restart(self.plist, mod.user_domain())
        self.assertIn("could not be confirmed unloaded 60s", stderr.getvalue())
        self.assertFalse([cmd for cmd in self.calls if cmd[1] == "bootstrap"])

    def test_start_checks_both_domains_before_it_unloads_anything(self) -> None:
        # A working job in gui/; only user/ prints fail.
        self.loaded.add("%s/%s" % (mod.gui_domain(), mod.LABEL))
        self.print_error_domains = {"user"}
        stderr = io.StringIO()
        destination = self.plist
        with mock.patch.object(mod, "plist_path", return_value=destination), self.clocked(), \
                contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
            mod.cmd_start(mod.build_parser().parse_args(["--root", "/tmp", "start"]))
        self.assertIn("launchctl print %s/%s failed" % (mod.user_domain(), mod.LABEL), stderr.getvalue())
        self.assertFalse([cmd for cmd in self.calls if cmd[1] in ("bootout", "bootstrap")])
        self.assertEqual({"%s/%s" % (mod.gui_domain(), mod.LABEL)}, self.loaded)

    def test_a_second_run_is_refused_while_the_label_lock_is_held(self) -> None:
        self.loaded.add("%s/%s" % (mod.user_domain(), mod.LABEL))
        lock = mod.lock_dir() / ("%s.lock" % mod.LABEL)
        lock.parent.mkdir(mode=0o700)
        stderr = io.StringIO()
        with lock.open("a") as held:
            fcntl.flock(held.fileno(), fcntl.LOCK_EX)
            with self.clocked(), contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as caught:
                mod.cmd_stop(mod.build_parser().parse_args(["--root", "/tmp", "stop"]))
        self.assertIn("another install, start or stop of %s is running (lock" % mod.LABEL, stderr.getvalue())
        self.assertEqual([], self.calls, "refused before any launchctl call")
        self.assertEqual(75, caught.exception.code, "service.sh's combined stop stops at 75")

    def test_start_takes_the_lock_before_it_reads_the_plist(self) -> None:
        # An uninstall holding the lock may be about to remove the plist: start must wait for the
        # lock (here: be refused) before it looks.
        lock = mod.lock_dir() / ("%s.lock" % mod.LABEL)
        lock.parent.mkdir(mode=0o700)
        stderr = io.StringIO()
        with lock.open("a") as held, mock.patch.object(mod, "plist_path", return_value=self.home / "missing.plist"):
            fcntl.flock(held.fileno(), fcntl.LOCK_EX)
            with self.clocked(), contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
                mod.cmd_start(mod.build_parser().parse_args(["--root", "/tmp", "start"]))
        self.assertIn("is running (lock", stderr.getvalue())

    def test_a_lock_directory_open_to_others_is_refused(self) -> None:
        mod.lock_dir().mkdir()
        mod.lock_dir().chmod(0o777)
        stderr = io.StringIO()
        with self.clocked(), contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
            mod.cmd_stop(mod.build_parser().parse_args(["--root", "/tmp", "stop"]))
        self.assertIn("must be a directory of this user, closed to others", stderr.getvalue())

    def test_a_refused_bootstrap_that_launchctl_cannot_explain_takes_no_fallback(self) -> None:
        # Another process loads user/ at our gui/ bootstrap, and from then on user/ prints fail: gui/
        # says "not found", user/ cannot tell. No user/ fallback, no rewrite, nothing unloaded.
        self.other_loader = True
        self.print_errors_after_refusal = "user"
        before = self.plist.read_bytes()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
            self.restart(self.plist, mod.gui_domain())
        self.assertIn("cannot tell whether %s was loaded meanwhile" % mod.LABEL, stderr.getvalue())
        self.assertEqual([["launchctl", "bootstrap", mod.gui_domain(), str(self.plist)]],
                         [cmd for cmd in self.calls if cmd[1] == "bootstrap"])
        self.assertEqual(before, self.plist.read_bytes())
        self.assertEqual(2, len([cmd for cmd in self.calls if cmd[1] == "bootout"]), "only the first unload")

    def test_a_probe_goes_through_run_with_its_time_limit(self) -> None:
        # The real run() and supervisor: a launchctl that prints "Could not find service" and then
        # hangs is cut off at the limit and is "unknown", never "absent"; one that cannot be started
        # is "unknown" too.
        stand_in = self.home / "bin"
        stand_in.mkdir()
        (stand_in / "launchctl").write_text("#!/bin/sh\necho 'Could not find service'\nexec /bin/sleep 30\n", encoding="utf-8")
        (stand_in / "launchctl").chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": "%s:%s" % (stand_in, os.environ.get("PATH", ""))}):
            started = time.monotonic()
            self.assertEqual("unknown", mod.probe(mod.LABEL, mod.user_domain(), 1))
            self.assertLess(time.monotonic() - started, 10)
        empty = self.home / "empty"
        empty.mkdir()
        with mock.patch.dict(os.environ, {"PATH": str(empty)}):
            self.assertEqual("unknown", mod.probe(mod.LABEL, mod.user_domain(), 5))

    def test_a_status_125_from_launchctl_itself_is_a_result(self) -> None:
        # launchctl can return 125 ("Domain does not support specified action"): without the
        # supervisor's own line, that is launchctl's answer, not a failure to start.
        stand_in = self.home / "bin125"
        stand_in.mkdir()
        (stand_in / "launchctl").write_text("#!/bin/sh\necho 'Domain does not support specified action'\nexit 125\n",
                                            encoding="utf-8")
        (stand_in / "launchctl").chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": "%s:%s" % (stand_in, os.environ.get("PATH", ""))}):
            completed = mod.run(["launchctl", "bootstrap", "gui/1", "x"], check=False, capture=True, timeout=10)
        self.assertEqual(125, completed.returncode)

    def test_a_fifo_at_the_lock_path_does_not_block_stop(self) -> None:
        lock = mod.lock_dir() / ("%s.lock" % mod.LABEL)
        lock.parent.mkdir(mode=0o700)
        os.mkfifo(str(lock))
        stderr = io.StringIO()
        with within(20), self.clocked(), contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
            mod.cmd_stop(mod.build_parser().parse_args(["--root", "/tmp", "stop"]))
        self.assertIn("cannot open the lock file", stderr.getvalue())
        self.assertEqual([], self.calls)

    def test_a_plist_with_other_hard_links_is_refused_before_the_unload(self) -> None:
        self.loaded.add("%s/%s" % (mod.user_domain(), mod.LABEL))
        os.link(str(self.plist), str(self.home / "managed.plist"))
        stderr = io.StringIO()
        with self.clocked(), contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
            mod.bootstrap_job(self.plist, mod.user_domain(), {"Label": mod.LABEL, "ProgramArguments": ["/usr/bin/true"]})
        self.assertIn("has other hard links", stderr.getvalue())
        self.assertFalse([cmd for cmd in self.calls if cmd[1] in ("bootout", "bootstrap")])

    def test_a_bootstrap_that_does_not_answer_fails_without_the_fallback(self) -> None:
        self.bootstrap_timeout = True
        stderr = io.StringIO()
        destination = self.plist
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(stderr), \
                self.assertRaises(SystemExit):
            self.restart(destination, mod.gui_domain())
        self.assertNotIn("LimitLoadToSessionType", plistlib.loads(destination.read_bytes()))
        self.assertIn("launchctl bootstrap %s did not answer within 30s" % mod.gui_domain(), stderr.getvalue())
        self.assertEqual([mod.BOOTSTRAP_SECONDS], self.bootstrap_timeouts)
        # launchd took the job before the reply was lost: it is left alone, not booted out.
        self.assertIn("%s/%s" % (mod.gui_domain(), mod.LABEL), self.loaded)
        bootstrap = next(i for i, cmd in enumerate(self.calls) if cmd[1] == "bootstrap")
        self.assertFalse([cmd for cmd in self.calls[bootstrap:] if cmd[1] == "bootout"])
        self.assertEqual(1, len([cmd for cmd in self.calls if cmd[1] == "bootstrap"]))
        self.assertFalse([cmd for cmd in self.calls if cmd[1] == "kickstart"])

    def test_a_job_the_host_loads_into_the_other_domain_during_the_wait_fails_the_restart(self) -> None:
        self.loaded.add("%s/%s" % (mod.user_domain(), mod.LABEL))
        self.exit_seconds = 8
        self.reload_into_gui_at = 3
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
            self.restart(self.plist, mod.user_domain())
        self.assertIn("still loaded 60s after launchctl bootout", stderr.getvalue())
        self.assertFalse([cmd for cmd in self.calls if cmd[1] == "bootstrap"])

    def test_a_bootout_that_does_not_answer_still_unloads_the_other_domain(self) -> None:
        # The gui/ bootout hangs and is cut off; the user/ bootout is still sent, and the bootstrap
        # waits until launchctl says the old job is gone from both.
        self.loaded.add("%s/%s" % (mod.user_domain(), mod.LABEL))
        self.exit_seconds = 8
        self.first_bootout_timeout = True
        self.restart(self.plist, mod.user_domain())
        self.assertEqual(["%s/%s" % (domain, mod.LABEL) for domain in (mod.gui_domain(), mod.user_domain())],
                         [cmd[2] for cmd in self.calls if cmd[1] == "bootout"])
        self.assertGreaterEqual(self.now, mod.PROBE_SECONDS + 8, "the bootstrap waited for the drain")

    def test_a_plist_swapped_right_after_publishing_is_caught(self) -> None:
        # Another process replaces the plist right after the install publishes it: the bytes the
        # install meant are its own snapshot, so the swap shows after the bootstrap, and the job
        # launchd loaded from it is unloaded again.
        spec = {"Label": mod.LABEL, "ProgramArguments": ["/usr/bin/true"]}
        real_write = mod.write_bytes

        def write_then_swap(data, destination):
            real_write(data, destination)
            destination.write_bytes(plistlib.dumps(dict(spec, ProgramArguments=["/old/python"])))

        stderr = io.StringIO()
        with mock.patch.object(mod, "write_bytes", side_effect=write_then_swap), self.clocked(), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
            mod.bootstrap_job(self.plist, mod.user_domain(), spec)
        self.assertIn("was replaced by another process during the install", stderr.getvalue())
        self.assertFalse([cmd for cmd in self.calls if cmd[1] == "kickstart"])
        self.assertNotIn("%s/%s" % (mod.user_domain(), mod.LABEL), self.loaded, "unloaded again")

    def test_a_directory_at_the_plist_path_is_refused_before_the_unload(self) -> None:
        self.loaded.add("%s/%s" % (mod.user_domain(), mod.LABEL))
        self.plist.unlink()
        self.plist.mkdir()
        stderr = io.StringIO()
        with self.clocked(), contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
            mod.bootstrap_job(self.plist, mod.user_domain(), {"Label": mod.LABEL})
        self.assertIn("is a directory", stderr.getvalue())
        self.assertFalse([cmd for cmd in self.calls if cmd[1] == "bootout"])

    def test_a_target_domain_that_does_not_answer_unloads_nothing(self) -> None:
        self.loaded.add("%s/%s" % (mod.user_domain(), mod.LABEL))
        self.domain_print_timeout = True
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
            self.restart(self.plist, mod.user_domain())
        self.assertIn("did not answer", stderr.getvalue())
        self.assertFalse([cmd for cmd in self.calls if cmd[1] == "bootout"])

    def test_a_plist_swapped_during_the_bootstrap_fails_the_restart(self) -> None:
        self.swap_plist = True
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
            self.restart(self.plist, mod.user_domain())
        self.assertIn("was replaced by another process during the install", stderr.getvalue())
        self.assertFalse([cmd for cmd in self.calls if cmd[1] == "kickstart"])
        self.assertNotIn("%s/%s" % (mod.user_domain(), mod.LABEL), self.loaded, "unloaded again")

    def test_a_fifo_put_at_the_plist_path_does_not_block_the_check(self) -> None:
        # Once launchd read the plist, another process puts a FIFO there: the check reads without
        # blocking, takes it for a replacement, unloads the label again and fails.
        self.fifo_after_bootstrap = True
        stderr = io.StringIO()
        with within(20), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(stderr), \
                self.assertRaises(SystemExit):
            self.restart(self.plist, mod.user_domain())
        self.assertIn("was replaced by another process during the install", stderr.getvalue())
        self.assertNotIn("%s/%s" % (mod.user_domain(), mod.LABEL), self.loaded)

    def test_a_launchctl_call_stays_bounded_after_the_installer_is_killed_or_interrupted(self) -> None:
        # run() hands a command with a time limit to a supervisor process of its own: when the
        # installer is killed (SIGKILL) or interrupted (SIGINT, a KeyboardInterrupt in it), the
        # command is still killed at the limit, and lets go of the lock.
        for sig in (signal.SIGKILL, signal.SIGINT):
            with self.subTest(signal=sig.name):
                pid_file = self.home / ("pid-%s" % sig.name)
                # SIGINT raises KeyboardInterrupt even where the test runner itself ignores it (a
                # background job inherits SIG_IGN).
                script = ("import importlib.util, signal, sys\n"
                          "signal.signal(signal.SIGINT, signal.default_int_handler)\n"
                          "spec = importlib.util.spec_from_file_location('installer', sys.argv[1])\n"
                          "mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)\n"
                          "mod.run(['/bin/sh', '-c', 'echo $$ > \"$1\"; exec /bin/sleep 60', 'sh', sys.argv[2]], timeout=2)\n")
                installer = subprocess.Popen([sys.executable, "-c", script, str(SCRIPT), str(pid_file)],
                                             stderr=subprocess.DEVNULL)
                self.addCleanup(installer.wait)
                self.addCleanup(lambda proc=installer: proc.poll() is None and proc.kill())
                deadline = time.monotonic() + 30
                while not (pid_file.exists() and pid_file.read_text().strip()) and time.monotonic() < deadline:
                    time.sleep(0.05)
                pid = int(pid_file.read_text())
                self.addCleanup(_kill_quietly, pid)
                os.kill(installer.pid, sig)  # the installer only
                installer.wait(timeout=20)
                gone_by = time.monotonic() + 20
                while time.monotonic() < gone_by:
                    try:
                        os.kill(pid, 0)
                    except ProcessLookupError:
                        break
                    time.sleep(0.1)
                with self.assertRaises(ProcessLookupError, msg="the command outlived its limit"):
                    os.kill(pid, 0)

    def test_run_raises_timeout_past_the_limit_and_returns_the_command_otherwise(self) -> None:
        started = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            mod.run([sys.executable, "-c", "import time; time.sleep(30)"], timeout=1)
        self.assertLess(time.monotonic() - started, 10)
        completed = mod.run(["/bin/sh", "-c", "echo hi; exit 3"], check=False, capture=True, timeout=10)
        self.assertEqual((3, "hi\n", ["/bin/sh", "-c", "echo hi; exit 3"]), (completed.returncode, completed.stdout, completed.args))

    def test_a_launchctl_that_cannot_start_is_not_a_refusal(self) -> None:
        # The gui/ bootstrap never reached launchd: no fallback to user/, no rewrite.
        self.bootstrap_spawn_fails = True
        before = self.plist.read_bytes()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
            self.restart(self.plist, mod.gui_domain())
        self.assertIn("launchctl bootstrap %s could not run" % mod.gui_domain(), stderr.getvalue())
        self.assertEqual(before, self.plist.read_bytes())
        self.assertEqual([mod.gui_domain()], [cmd[2] for cmd in self.calls if cmd[1] == "bootstrap"])

    def test_run_reports_a_command_that_cannot_start_and_decodes_cut_output(self) -> None:
        with self.assertRaises(OSError):
            mod.run([str(self.home / "no-such-launchctl")], timeout=5)
        # Output cut inside a UTF-8 character: replaced, not an exception.
        completed = mod.run([sys.executable, "-c", "import sys; sys.stdout.buffer.write(bytes([0xe2, 0x82]))"],
                            capture=True, timeout=10)
        self.assertEqual("\ufffd", completed.stdout[-1])

    def test_only_commands_with_a_time_limit_get_the_label_lock(self) -> None:
        mod.hold_label_lock("x")
        fd = mod._LABEL_LOCKS[str(mod.lock_dir() / "x.lock")]
        check = [sys.executable, "-c", "import os, sys; os.fstat(int(sys.argv[1]))", str(fd)]
        self.assertNotEqual(0, mod.run(check, check=False).returncode, "venv or pip left behind must not hold it")
        self.assertEqual(0, mod.run(check, check=False, timeout=10).returncode)

    def test_a_timed_command_keeps_the_lock_after_its_supervisor_is_killed(self) -> None:
        # The lock reaches the command through the supervisor: with the installer's descriptor
        # closed and the supervisor killed, the command still holds it until it ends.
        mod.hold_label_lock("x")
        lock = mod.lock_dir() / "x.lock"
        started, release = self.home / "started", self.home / "release"
        script = ("import os, pathlib, sys, time\n"
                  "pathlib.Path(sys.argv[1]).write_text(str(os.getppid()))\n"
                  "deadline = time.monotonic() + 60\n"
                  "while not pathlib.Path(sys.argv[2]).exists() and time.monotonic() < deadline:\n"
                  "    time.sleep(0.05)\n")
        child = threading.Thread(target=mod.run, args=([sys.executable, "-c", script, str(started), str(release)],),
                                 kwargs={"check": False, "timeout": 60})
        child.start()
        self.addCleanup(child.join)
        self.addCleanup(release.touch)
        deadline = time.monotonic() + 30
        while not (started.exists() and started.read_text()) and time.monotonic() < deadline:
            time.sleep(0.05)
        os.kill(int(started.read_text()), signal.SIGKILL)  # the supervisor
        child.join()
        os.close(mod._LABEL_LOCKS.pop(str(lock)))  # the installer lets go
        self.assertFalse(lock_is_free(lock), "the command keeps the lock")
        release.touch()
        free_by = time.monotonic() + 30
        while not lock_is_free(lock) and time.monotonic() < free_by:
            time.sleep(0.05)
        self.assertTrue(lock_is_free(lock))

    def test_a_failed_unload_leaves_a_plist_another_process_replaced(self) -> None:
        # Another process writes its own plist while the old job drains past the deadline: the old
        # plist does not go back over it.
        before = self.plist.read_bytes()
        self.loaded.add("%s/%s" % (mod.user_domain(), mod.LABEL))
        self.exit_seconds = 75
        self.replace_plist_at_bootout = True
        output = io.StringIO()
        with self.clocked(), contextlib.redirect_stdout(output), contextlib.redirect_stderr(output), \
                self.assertRaises(SystemExit):
            mod.bootstrap_job(self.plist, mod.user_domain(), {"Label": mod.LABEL, "ProgramArguments": ["/usr/bin/true"]})
        self.assertIn("was replaced by another process during the install; left as it is", output.getvalue())
        self.assertEqual(b"<!-- recovery -->", self.plist.read_bytes())
        # The old plist is kept, where the warning says.
        copy = re.search(r"the old plist is at (\S+)\)", output.getvalue())
        self.assertIsNotNone(copy, output.getvalue())
        self.assertEqual(before, Path(copy.group(1)).read_bytes())

    def test_a_failed_unload_removes_the_plist_it_published_when_there_was_none(self) -> None:
        self.plist.unlink()
        self.loaded.add("%s/%s" % (mod.user_domain(), mod.LABEL))
        self.exit_seconds = 75
        spec = {"Label": mod.LABEL, "ProgramArguments": ["/usr/bin/true"]}
        with self.clocked(), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()), \
                self.assertRaises(SystemExit):
            mod.bootstrap_job(self.plist, mod.user_domain(), spec)
        self.assertEqual(plistlib.dumps(spec), self.plist_at_bootout[0], "published before the unload")
        self.assertFalse([cmd for cmd in self.calls if cmd[1] == "bootstrap"])
        self.assertFalse(self.plist.exists(), "the plist it published is removed")

    def test_the_user_fallback_leaves_a_plist_another_process_replaced(self) -> None:
        self.gui_refused = True
        self.replace_plist_at_refusal = True
        output = io.StringIO()
        with self.clocked(), contextlib.redirect_stdout(output), contextlib.redirect_stderr(output), \
                self.assertRaises(SystemExit):
            mod.bootstrap_job(self.plist, mod.gui_domain(), {"Label": mod.LABEL, "ProgramArguments": ["/usr/bin/true"]})
        self.assertIn("was replaced by another process during the install; left as it is", output.getvalue())
        self.assertEqual(b"<!-- recovery -->", self.plist.read_bytes())
        self.assertEqual([mod.gui_domain()], [cmd[2] for cmd in self.calls if cmd[1] == "bootstrap"])

    def test_a_plist_that_is_a_link_is_refused_before_the_unload(self) -> None:
        self.loaded.add("%s/%s" % (mod.user_domain(), mod.LABEL))
        target = self.home / "managed.plist"
        self.plist.rename(target)
        self.plist.symlink_to(target)
        stderr = io.StringIO()
        with self.clocked(), contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
            mod.bootstrap_job(self.plist, mod.user_domain(), {"Label": mod.LABEL, "ProgramArguments": ["/usr/bin/true"]})
        self.assertIn("is not a regular file", stderr.getvalue())
        self.assertFalse([cmd for cmd in self.calls if cmd[1] in ("bootout", "bootstrap")])
        self.assertTrue(self.plist.is_symlink())

    def test_a_plist_others_can_write_is_refused_before_the_unload(self) -> None:
        self.loaded.add("%s/%s" % (mod.user_domain(), mod.LABEL))
        self.plist.chmod(0o664)
        stderr = io.StringIO()
        with self.clocked(), contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
            mod.bootstrap_job(self.plist, mod.user_domain(), {"Label": mod.LABEL, "ProgramArguments": ["/usr/bin/true"]})
        self.assertIn("writable by nobody else", stderr.getvalue())
        self.assertFalse([cmd for cmd in self.calls if cmd[1] in ("bootout", "bootstrap")])

    def test_start_checks_the_plist_it_will_bootstrap_before_the_unload(self) -> None:
        # The plist became unreadable after start chose its domain: nothing is unloaded.
        self.loaded.add("%s/%s" % (mod.user_domain(), mod.LABEL))
        self.plist.write_bytes(b"<?xml truncated")
        stderr = io.StringIO()
        with self.clocked(), contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
            mod.bootstrap_job(self.plist, mod.user_domain())
        self.assertIn("cannot be read", stderr.getvalue())
        self.assertFalse([cmd for cmd in self.calls if cmd[1] in ("bootout", "bootstrap")])

    @unittest.skipIf(os.geteuid() == 0, "root reads a mode-000 file")
    def test_a_plist_that_cannot_be_read_is_not_replaced(self) -> None:
        # It could be replaced (the directory is writable) but not put back: refused before anything.
        self.loaded.add("%s/%s" % (mod.user_domain(), mod.LABEL))
        before = self.plist.read_bytes()
        self.plist.chmod(0)
        self.addCleanup(self.plist.chmod, 0o600)
        stderr = io.StringIO()
        with self.clocked(), contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
            mod.bootstrap_job(self.plist, mod.user_domain(), {"Label": mod.LABEL, "ProgramArguments": ["/usr/bin/true"]})
        self.assertIn("cannot keep a copy of %s" % self.plist, stderr.getvalue())
        self.assertFalse([cmd for cmd in self.calls if cmd[1] in ("bootout", "bootstrap")])
        self.plist.chmod(0o600)
        self.assertEqual(before, self.plist.read_bytes())

    def test_uninstall_keeps_the_plist_when_the_job_does_not_leave(self) -> None:
        self.loaded.add("%s/%s" % (mod.user_domain(), mod.LABEL))
        self.exit_seconds = 75
        destination = self.plist
        with mock.patch.object(mod, "plist_path", return_value=destination), self.clocked(), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()), \
                self.assertRaises(SystemExit):
            mod.cmd_uninstall(mod.build_parser().parse_args(["--root", "/tmp", "uninstall"]))
        self.assertTrue(destination.exists(), "the plist stays while the job is loaded")

    def test_an_inconclusive_probe_at_the_deadline_is_not_reported_as_loaded(self) -> None:
        # The job was seen loaded; from 55 s on the gui/ print hangs to the deadline. That round
        # proves nothing, so the failure says "could not be confirmed", not "still loaded".
        self.loaded.add("%s/%s" % (mod.user_domain(), mod.LABEL))
        self.exit_seconds = 75
        self.stall_gui_from = 55
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
            self.restart(self.plist, mod.user_domain())
        self.assertIn("could not be confirmed unloaded 60s", stderr.getvalue())
        self.assertNotIn("still loaded", stderr.getvalue())
        self.assertAlmostEqual(60, self.now)

    def test_start_with_an_unreadable_plist_unloads_nothing(self) -> None:
        self.loaded.add("%s/%s" % (mod.user_domain(), mod.LABEL))
        stderr = io.StringIO()
        destination = self.plist
        destination.write_bytes(b"<?xml truncated")
        with mock.patch.object(mod, "plist_path", return_value=destination), self.clocked(), \
                contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
            mod.cmd_start(mod.build_parser().parse_args(["--root", "/tmp", "start"]))
        self.assertIn("cannot be read", stderr.getvalue())
        self.assertFalse([cmd for cmd in self.calls if cmd[1] in ("bootout", "bootstrap")])
        self.assertEqual({"%s/%s" % (mod.user_domain(), mod.LABEL)}, self.loaded)

    def test_a_failed_fallback_bootstrap_fails_the_restart_without_kickstart(self) -> None:
        self.gui_refused = True
        self.user_refused = True
        stderr = io.StringIO()
        destination = self.plist
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(stderr), \
                self.assertRaises(SystemExit):
            self.restart(destination, mod.gui_domain())
        self.assertIn("launchctl bootstrap %s failed" % mod.user_domain(), stderr.getvalue())
        self.assertFalse([cmd for cmd in self.calls if cmd[1] == "kickstart"])

    def test_a_job_loaded_in_user_stays_in_user_while_a_console_login_exists(self) -> None:
        # A host kept running headless: its jobs live in user/ and must outlive the console login.
        self.loaded.add("%s/%s" % (mod.user_domain(), mod.LABEL))
        self.restart(self.plist)
        bootout = self.calls.index(["launchctl", "bootout", "%s/%s" % (mod.user_domain(), mod.LABEL)])
        bootstrap = self.calls.index(["launchctl", "bootstrap", mod.user_domain(), str(self.plist)])
        self.assertLess(bootout, bootstrap)
        self.assertEqual({"%s/%s" % (mod.user_domain(), mod.LABEL)}, self.loaded, "loaded once, in user/")

    def test_a_background_caller_that_cannot_reach_gui_installs_into_user(self) -> None:
        # The deploy runner: gui/<uid> exists (a console login) but bootstrap into it fails with 5.
        self.gui_refused = True
        destination = self.plist
        root = Path("/opt/review-of-legends/main")
        mod.write_plist(mod.build_plist(root, root / "venv", root / "settings.json", mod.gui_domain()), destination)
        self.restart(destination)
        self.assertEqual("Background", plistlib.loads(destination.read_bytes())["LimitLoadToSessionType"])
        self.assertEqual({"%s/%s" % (mod.user_domain(), mod.LABEL)}, self.loaded)
        self.assertIn(["launchctl", "kickstart", "-k", "%s/%s" % (mod.user_domain(), mod.LABEL)], self.calls)

    def test_a_host_with_no_console_login_installs_into_user(self) -> None:
        self.gui = False
        self.restart(self.plist)
        self.assertEqual({"%s/%s" % (mod.user_domain(), mod.LABEL)}, self.loaded)

    def test_a_restart_into_a_missing_domain_unloads_nothing(self) -> None:
        # A gui/ plist on a host with no console login: the running user/ job must stay up.
        self.gui = False
        self.loaded.add("%s/%s" % (mod.user_domain(), mod.LABEL))
        with self.assertRaises(SystemExit):
            self.restart(self.plist, mod.gui_domain())
        self.assertFalse([cmd for cmd in self.calls if cmd[1] in ("bootout", "bootstrap")])
        self.assertEqual({"%s/%s" % (mod.user_domain(), mod.LABEL)}, self.loaded)

    def test_stop_unloads_both_domains_even_when_print_fails(self) -> None:
        # Every print fails for an unrelated reason: both bootouts are still sent, and the stop
        # fails at the deadline instead of reporting a job it could not see gone as stopped.
        self.print_error_domains = {"gui", "user"}
        stderr = io.StringIO()
        with self.clocked(), contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
            mod.cmd_stop(mod.build_parser().parse_args(["--root", "/tmp", "stop"]))
        self.assertEqual(
            [["launchctl", "bootout", "%s/%s" % (domain, mod.LABEL)] for domain in (mod.gui_domain(), mod.user_domain())],
            [cmd for cmd in self.calls if cmd[1] == "bootout"],
        )
        self.assertIn("could not be confirmed unloaded", stderr.getvalue())

    def test_a_user_domain_plist_is_limited_to_the_background_session(self) -> None:
        root = Path("/opt/review-of-legends/main")
        gui = mod.build_plist(root, root / "venv", root / "settings.json", mod.gui_domain())
        user = mod.build_plist(root, root / "venv", root / "settings.json", mod.user_domain())
        self.assertNotIn("LimitLoadToSessionType", gui, "a gui/ job keeps the default (Aqua)")
        self.assertEqual("Background", user["LimitLoadToSessionType"])
        with tempfile.TemporaryDirectory() as tmp:
            for spec, expected in ((gui, mod.gui_domain()), (user, mod.user_domain())):
                destination = Path(tmp) / "job.plist"
                mod.write_plist(spec, destination)
                self.assertEqual(expected, mod.plist_domain(destination))
            # A host may keep [Aqua, Background]; a binary plist reads the same.
            both = Path(tmp) / "both.plist"
            both.write_bytes(plistlib.dumps(dict(user, LimitLoadToSessionType=["Aqua", "Background"]), fmt=plistlib.FMT_BINARY))
            self.assertEqual(mod.user_domain(), mod.plist_domain(both))
            self.assertEqual(mod.gui_domain(), mod.plist_domain(Path(tmp) / "missing.plist"))


class DrainPreflightTest(unittest.TestCase):
    """Pause the executor first, then wait for the review to finish itself."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = make_tree(Path(self.tmp.name) / "tree")
        self.lock = self.root / "data" / "executor.lock"
        self.pause = self.root / "data" / "executor.pause"
        self.store = self.root / "data" / "dashboard" / "dashboard.sqlite3"
        self.paths = {
            "lock": self.lock,
            "pause": self.pause,
            "store": self.store,
            "contract": True,
            "probe": None,
        }
        self.daemon = mod.DAEMON_RUNNING
        patches = [
            mock.patch.object(mod, "daemon_status", side_effect=lambda: self.daemon),
            mock.patch.object(mod, "executor_paths", side_effect=lambda root: self.paths),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def _preflight(self, extra=("--drain-timeout", "1", "--poll-interval", "0.05")):
        args = mod.build_parser().parse_args(["--root", str(self.root), "preflight"] + list(extra))
        return mod.cmd_preflight(args)

    def _hold_lock(self):
        import fcntl

        self.lock.parent.mkdir(parents=True, exist_ok=True)
        self.lock.write_text("%d\n" % os.getpid(), encoding="utf-8")
        handle = self.lock.open("r+b")
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.addCleanup(handle.close)
        return handle

    def test_pause_sentinel_is_created_before_any_waiting(self) -> None:
        self._hold_lock()
        self.assertEqual(mod.EXIT_BUSY, self._preflight(), "a held lock refuses the deploy instead of killing the review")
        self.assertTrue(self.pause.is_file(), "sentinel must be in place while we wait")
        payload = json.loads(self.pause.read_text(encoding="utf-8"))
        self.assertIn("requested_at", payload)
        self.assertEqual(0o600, self.pause.stat().st_mode & 0o777)

    def test_free_lock_with_the_sentinel_in_place_passes(self) -> None:
        self.assertEqual(0, self._preflight())
        self.assertTrue(self.pause.is_file())

    def test_lock_must_be_free_on_consecutive_checks(self) -> None:
        observations = [False, True, True]

        def flaky(paths):
            free = observations.pop(0) if observations else True
            return (free, None if free else 4242)

        with mock.patch.object(mod, "lock_is_free", side_effect=flaky):
            self.assertEqual(0, self._preflight())
        self.assertEqual([], observations, "a single free observation is not enough")

    def test_live_probe_is_used_when_the_tree_provides_one(self) -> None:
        from code_review_service import dashboard_execution as de

        self.paths["probe"] = de.probe_executor_lock
        handle = self._hold_lock()
        self.assertEqual((False, os.getpid()), mod.lock_is_free(self.paths))
        handle.close()
        self.assertEqual((True, None), mod.lock_is_free(self.paths))

    def test_stopped_daemon_with_a_free_lock_passes(self) -> None:
        self.daemon = mod.DAEMON_STOPPED
        self.assertEqual(0, self._preflight())
        self.assertTrue(self.pause.is_file(), "sentinel stays so install's kickstart stays paused")

    def test_stopped_daemon_with_a_really_held_lock_is_refused(self) -> None:
        # `code-review-service once` (service.py run_once) takes this same flock
        # from a plain shell, so a not-loaded launchd job is not evidence that
        # nothing is reviewing. Real flock, no mocked lock probe.
        self.daemon = mod.DAEMON_STOPPED
        self._hold_lock()
        self.assertFalse(mod.lock_is_free(self.paths)[0])
        self.assertEqual(mod.EXIT_BUSY, self._preflight())

    def test_every_daemon_status_probes_the_lock(self) -> None:
        for status in (mod.DAEMON_RUNNING, mod.DAEMON_STOPPED, mod.DAEMON_UNKNOWN):
            with self.subTest(status=status):
                self.daemon = status
                probes = []

                def counting(paths):
                    probes.append(status)
                    return (True, None)

                with mock.patch.object(mod, "lock_is_free", side_effect=counting):
                    self.assertEqual(0, self._preflight())
                self.assertGreaterEqual(len(probes), 2, "the lock must be probed, never assumed free")

    def test_unknown_daemon_state_is_drained_like_a_running_one(self) -> None:
        self.daemon = mod.DAEMON_UNKNOWN
        self._hold_lock()
        self.assertEqual(mod.EXIT_BUSY, self._preflight(), "unknown must never mean idle")

    def test_unknown_daemon_state_still_passes_once_the_lock_is_free(self) -> None:
        self.daemon = mod.DAEMON_UNKNOWN
        self.assertEqual(0, self._preflight())

    # ------------------------------------------------ legacy (undrainable) tree

    def test_legacy_tree_with_running_daemon_is_refused(self) -> None:
        self.paths["contract"] = False
        self.daemon = mod.DAEMON_RUNNING
        with mock.patch("builtins.print") as printer:
            self.assertEqual(mod.EXIT_BUSY, self._preflight())
        rendered = " ".join(str(call) for call in printer.call_args_list)
        self.assertIn("Refusing to replace the tree", rendered)
        self.assertIn("service.sh stop", rendered, "the operator needs the deliberate-stop step")
        self.assertFalse(self.pause.exists(), "a sentinel a legacy daemon ignores must not be left behind")

    def test_legacy_tree_with_unknown_daemon_state_is_refused(self) -> None:
        self.paths["contract"] = False
        self.daemon = mod.DAEMON_UNKNOWN
        self.assertEqual(mod.EXIT_BUSY, self._preflight())
        self.assertFalse(self.pause.exists())

    def test_legacy_tree_with_stopped_daemon_and_free_lock_may_be_bootstrapped(self) -> None:
        self.paths["contract"] = False
        self.daemon = mod.DAEMON_STOPPED
        self.assertEqual(0, self._preflight())

    def test_legacy_tree_with_stopped_daemon_but_held_lock_is_refused(self) -> None:
        self.paths["contract"] = False
        self.daemon = mod.DAEMON_STOPPED
        self._hold_lock()
        with mock.patch("builtins.print") as printer:
            self.assertEqual(mod.EXIT_BUSY, self._preflight())
        rendered = " ".join(str(call) for call in printer.call_args_list)
        self.assertIn("executor lock is held", rendered)
        self.assertIn("manual `once`", rendered)

    def test_legacy_refusal_keeps_a_sentinel_it_did_not_create(self) -> None:
        self.pause.parent.mkdir(parents=True, exist_ok=True)
        self.pause.write_text("{}", encoding="utf-8")
        self.paths["contract"] = False
        self.daemon = mod.DAEMON_RUNNING
        self.assertEqual(mod.EXIT_BUSY, self._preflight())
        self.assertTrue(self.pause.is_file(), "only our own artifact is cleaned up")

    def test_no_launchctl_means_unknown_not_stopped(self) -> None:
        self.paths["contract"] = False
        with mock.patch.object(mod, "daemon_status", side_effect=AssertionError("must not be called")):
            self.assertEqual(
                mod.EXIT_BUSY,
                self._preflight(("--no-launchctl", "--drain-timeout", "1", "--poll-interval", "0.05")),
            )

    def test_preflight_never_stops_or_kills_anything(self) -> None:
        source = SCRIPT.read_text(encoding="utf-8")
        drain = source.split("def cmd_preflight", 1)[1].split("def cmd_resume", 1)[0]
        # Code-level calls only; the words also appear in explanatory comments.
        for forbidden in ('"bootout"', '"kickstart"', "bootstrap_job(", "os.kill", "terminate("):
            self.assertNotIn(forbidden, drain)

    def test_running_attempt_rows_are_reported_not_aged_out(self) -> None:
        self.store.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.store))
        conn.execute("CREATE TABLE runs (id TEXT, status TEXT, updated_at TEXT)")
        conn.execute("INSERT INTO runs VALUES ('run-1', 'running', '1999-01-01T00:00:00+00:00')")
        conn.commit()
        conn.close()
        self.assertEqual(["run-1"], mod.running_attempts(self.store))
        with mock.patch.object(mod, "warn") as warner:
            self.assertEqual(0, self._preflight())
        self.assertTrue(any("run-1" in str(call) for call in warner.call_args_list))
        self.assertFalse(hasattr(mod, "ACTIVE_RUN_MAX_AGE_SECS"), "no timestamp age-out anywhere")

    def test_no_timestamp_is_consulted_for_liveness(self) -> None:
        source = SCRIPT.read_text(encoding="utf-8")
        drain = source.split("def cmd_preflight", 1)[1].split("def cmd_resume", 1)[0]
        for forbidden in ("fromisoformat", "total_seconds", "max_age", "os.kill", "SIGTERM", "SIGKILL"):
            self.assertNotIn(forbidden, drain)

    def test_resume_clears_the_sentinel_but_never_the_lock(self) -> None:
        self._preflight()
        self._hold_lock()
        args = mod.build_parser().parse_args(["--root", str(self.root), "resume"])
        self.assertEqual(0, mod.cmd_resume(args))
        self.assertFalse(self.pause.exists())
        self.assertTrue(self.lock.exists(), "the lock file belongs to the executor")
        self.assertEqual(0, mod.cmd_resume(args), "resume is idempotent")

    def test_lock_holder_pid_and_missing_files(self) -> None:
        self.lock.parent.mkdir(parents=True, exist_ok=True)
        self.lock.write_text("4242\n", encoding="utf-8")
        self.assertEqual(4242, mod.lock_holder_pid(self.lock))
        self.assertEqual([], mod.running_attempts(self.store))
        self.assertFalse(mod.executor_lock_busy(self.root / "data" / "absent.lock"))


# ---------------------------------------------------------------------- verify


class VerifyTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.version = "deploy-main-20260911055934-2252e94"
        self.root = make_tree(Path(self.tmp.name) / "tree", self.version)
        self.home = Path(self.tmp.name) / "home"
        (self.home / "review-of-legends").mkdir(parents=True)
        self.settings = self.home / "review-of-legends" / "dashboard-secrets.json"
        self.settings.write_text(
            json.dumps(
                {
                    "public_url": mod.CANONICAL_PUBLIC_URL,
                    "config_path": str(self.root / "config" / "reviewer.json"),
                    "google_client_id": "cid",
                    "google_client_secret": "secret",
                    "session_secret": "s" * 64,
                    "llmux_api_key": "key",
                    "llmux_base_url": "http://127.0.0.1:3456",
                }
            ),
            encoding="utf-8",
        )
        env = mock.patch.dict(os.environ, {"HOME": str(self.home)}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        self.responses = {
            "/healthz": (200, json.dumps({"status": "ok", "version": self.version, "auth_configured": True}).encode()),
            "/api/me": (401, b'{"error":"unauthenticated"}'),
            "/api/runs": (401, b'{"error":"unauthenticated"}'),
            "/api/runs?status=failed": (401, b'{"error":"unauthenticated"}'),
            "/api/usage": (401, b'{"error":"unauthenticated"}'),
            "/api/events": (401, b'{"error":"unauthenticated"}'),
        }
        state = mock.patch.object(mod, "launchctl_state", return_value="running")
        state.start()
        self.addCleanup(state.stop)

    def _verify(self, extra=()):
        def probe(url, timeout):
            path = url.split(mod.BASE_URL, 1)[1]
            return self.responses[path]

        args = mod.build_parser().parse_args(
            ["--root", str(self.root), "verify", "--timeout", "1"] + list(extra)
        )
        with mock.patch.object(mod, "http_probe", side_effect=probe):
            return mod.cmd_verify(args)

    def test_healthy_and_closed_dashboard_passes(self) -> None:
        self.assertEqual(0, self._verify())

    def test_unauthenticated_identity_route_must_be_401(self) -> None:
        self.responses["/api/me"] = (200, b'{"email":"owner@company.example","role":"admin"}')
        self.assertEqual(1, self._verify())

    def test_unauthenticated_data_route_leak_fails(self) -> None:
        self.responses["/api/runs"] = (200, b'{"runs":[{"id":"r1"}],"next_offset":null}')
        self.assertEqual(1, self._verify())

    def test_run_data_inside_a_401_body_still_fails(self) -> None:
        self.responses["/api/runs"] = (401, b'{"runs":[{"id":"r1"}]}')
        self.assertEqual(1, self._verify())

    def test_unhealthy_dashboard_fails(self) -> None:
        self.responses["/healthz"] = (503, b'{"status":"degraded"}')
        self.assertEqual(1, self._verify())

    def test_stale_process_version_fails(self) -> None:
        self.responses["/healthz"] = (
            200,
            json.dumps({"status": "ok", "version": "deploy-main-old", "auth_configured": True}).encode(),
        )
        self.assertEqual(1, self._verify())

    def test_missing_google_credentials_warn_by_default_and_gate_with_flag(self) -> None:
        self.responses["/healthz"] = (
            200,
            json.dumps({"status": "ok", "version": self.version, "auth_configured": False}).encode(),
        )
        self.assertEqual(0, self._verify(), "deploy still ships the dashboard; login fails closed")
        self.assertEqual(1, self._verify(["--require-auth"]))

    def test_stopped_job_fails(self) -> None:
        with mock.patch.object(mod, "launchctl_state", return_value=None):
            self.assertEqual(1, self._verify())

    def test_unprovisioned_dashboard_fails_with_names_only(self) -> None:
        self.settings.write_text(json.dumps({"public_url": mod.CANONICAL_PUBLIC_URL}), encoding="utf-8")
        self.responses["/healthz"] = (503, b"")
        with mock.patch("builtins.print") as printer:
            self.assertEqual(1, self._verify())
        rendered = " ".join(str(call) for call in printer.call_args_list)
        self.assertIn("google_client_id", rendered)
        self.assertIn("secret setting(s) (names withheld)", rendered)
        self.assertNotIn("google_client_secret", rendered, "secret names stay withheld")

    def test_unprovisioned_dashboard_can_be_accepted_explicitly(self) -> None:
        self.settings.write_text(json.dumps({}), encoding="utf-8")
        self.responses["/healthz"] = (503, b"")
        self.assertEqual(0, self._verify(["--allow-unconfigured"]))

    def test_provisioned_but_broken_dashboard_always_fails(self) -> None:
        self.responses["/healthz"] = (503, b"")
        self.assertEqual(1, self._verify(["--allow-unconfigured"]))

    def test_env_opt_out_is_honoured_and_announced(self) -> None:
        self.settings.write_text(json.dumps({}), encoding="utf-8")
        self.responses["/healthz"] = (503, b"")
        with mock.patch.dict(os.environ, {"ROL_DASHBOARD_ALLOW_UNCONFIGURED": "1"}, clear=False):
            with mock.patch("builtins.print") as printer:
                self.assertEqual(0, self._verify())
        rendered = " ".join(str(call) for call in printer.call_args_list)
        self.assertIn("ROL_DASHBOARD_ALLOW_UNCONFIGURED", rendered, "an opt-out must never be silent")

    def test_verifier_does_not_follow_redirects(self) -> None:
        self.assertIsNone(
            mod.NoRedirect().redirect_request(None, None, 302, "Found", {}, "http://elsewhere/")
        )


# --------------------------------------------------------------- install flow


class InstallFlowTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "home"
        self.home.mkdir()
        self.root = make_tree(Path(self.tmp.name) / "tree", "deploy-main-1")
        self.runner = FakeRun()
        patches = [
            mock.patch.object(mod, "run", self.runner),
            mock.patch.object(mod, "select_python", return_value=Path("/opt/homebrew/bin/python3.12")),
            mock.patch.object(mod, "launchctl_state", return_value="running"),
            mock.patch.dict(os.environ, {"HOME": str(self.home)}, clear=False),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        isolate_label_locks(self)

    def _install(self):
        args = mod.build_parser().parse_args(["--root", str(self.root), "install", "--timeout", "1"])
        return mod.cmd_install(args)

    def test_install_writes_job_settings_and_venv(self) -> None:
        self.assertEqual(0, self._install())
        plist = self.home / "Library" / "LaunchAgents" / ("%s.plist" % mod.LABEL)
        with plist.open("rb") as handle:
            spec = plistlib.load(handle)
        venv = self.home / "review-of-legends" / "venvs" / "deploy-main-1"
        settings = self.home / "review-of-legends" / "dashboard-secrets.json"
        self.assertEqual(str(venv / "bin" / "python"), spec["ProgramArguments"][0])
        self.assertEqual(str(settings), spec["ProgramArguments"][-1])
        self.assertEqual(str(self.root.resolve()), spec["WorkingDirectory"])
        self.assertTrue(settings.is_file())
        payload = json.loads(settings.read_text(encoding="utf-8"))
        self.assertEqual(str(self.root.resolve() / "config" / "reviewer.json"), payload["config_path"])
        self.assertNotIn("store_path", payload, "the web tier derives it from config_path")
        self.assertEqual(0o600, settings.stat().st_mode & 0o777)

    def test_install_kickstarts_the_job_and_touches_no_other_label(self) -> None:
        self._install()
        launchctl = [cmd for cmd in self.runner.calls if cmd[0] == "launchctl"]
        self.assertTrue(any(cmd[1] == "bootstrap" for cmd in launchctl))
        self.assertTrue(any(cmd[1] == "kickstart" for cmd in launchctl))
        joined = " ".join(" ".join(cmd) for cmd in launchctl)
        for domain in (mod.gui_domain(), mod.user_domain()):
            self.assertNotIn("bootout %s/%s " % (domain, mod.DAEMON_LABEL), joined + " ")
        self.assertEqual([["launchctl", "kickstart", "-k", "%s/%s" % (mod.gui_domain(), mod.LABEL)]],
                         [cmd for cmd in launchctl if cmd[1] == "kickstart"])

    def _plist(self) -> dict:
        return plistlib.loads(mod.plist_path().read_bytes())

    def test_install_checks_both_domains_before_it_replaces_the_plist(self) -> None:
        self.assertEqual(0, self._install())
        # A plist the next install would not write byte for byte: a rewrite shows.
        mod.plist_path().write_bytes(mod.plist_path().read_bytes() + b"<!-- installed -->\n")
        before = mod.plist_path().read_bytes()
        self.runner.calls.clear()
        self.runner.print_errors.add("%s/%s" % (mod.user_domain(), mod.LABEL))
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self._install()
        self.assertEqual(before, mod.plist_path().read_bytes(), "the plist is not replaced")
        self.assertFalse([cmd for cmd in self.runner.calls if cmd[:2] in (["launchctl", "bootout"], ["launchctl", "bootstrap"])])

    def test_an_unanswered_domain_lookup_moves_no_job(self) -> None:
        # The dashboard runs in user/ (a console login exists). The install's own lookup of user/
        # fails once: it must stop, not take user/ for empty and move the job to gui/.
        self.runner.unloaded.add("%s/%s" % (mod.gui_domain(), mod.LABEL))
        self.runner.print_errors_once.add("%s/%s" % (mod.user_domain(), mod.LABEL))
        # (The venv lookup before it is lenient and not what this is about.)
        with mock.patch.object(mod, "loaded_venv", return_value=None), contextlib.redirect_stderr(io.StringIO()), \
                self.assertRaises(SystemExit):
            self._install()
        self.assertFalse([cmd for cmd in self.runner.calls if cmd[:2] == ["launchctl", "bootstrap"]])

    def test_every_launchctl_call_of_an_install_is_bounded(self) -> None:
        self.assertEqual(0, self._install())
        unbounded = [cmd for cmd, timeout in self.runner.timeouts if cmd[0] == "launchctl" and timeout is None]
        self.assertEqual([], unbounded)

    def test_install_is_refused_while_the_label_lock_is_held(self) -> None:
        lock = mod.lock_dir() / ("%s.lock" % mod.LABEL)
        lock.parent.mkdir(mode=0o700)
        stderr = io.StringIO()
        with lock.open("a") as held:
            fcntl.flock(held.fileno(), fcntl.LOCK_EX)
            with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
                self._install()
        self.assertIn("is running (lock", stderr.getvalue())
        self.assertFalse(mod.plist_path().exists())
        self.assertEqual([], [cmd for cmd in self.runner.calls if cmd[0] == "launchctl"])

    def test_install_without_launchctl_repairs_an_unreadable_plist(self) -> None:
        mod.plist_path().parent.mkdir(parents=True)
        mod.plist_path().write_text("<?xml truncated", encoding="utf-8")
        args = mod.build_parser().parse_args(["--root", str(self.root), "install", "--no-launchctl"])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(0, mod.cmd_install(args))
        self.assertEqual(mod.LABEL, self._plist()["Label"])
        self.assertEqual([], [cmd for cmd in self.runner.calls if cmd[0] == "launchctl"])

    def test_a_plist_that_cannot_be_written_leaves_the_job_running(self) -> None:
        # The new plist is published before anything is unloaded: when that fails, the old job and
        # its plist stay as they are.
        self.assertEqual(0, self._install())
        before = mod.plist_path().read_bytes()
        self.runner.calls.clear()
        real_replace = os.replace
        destination = str(mod.plist_path())

        def replace(src, dst):
            if str(dst) == destination:
                raise PermissionError(1, "Operation not permitted")
            return real_replace(src, dst)

        stderr = io.StringIO()
        with mock.patch.object(mod.os, "replace", side_effect=replace), contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
            self._install()
        self.assertIn("cannot write", stderr.getvalue())
        self.assertFalse([cmd for cmd in self.runner.calls if cmd[:2] in (["launchctl", "bootout"], ["launchctl", "bootstrap"])])
        self.assertEqual(before, mod.plist_path().read_bytes())

    def test_a_fifo_at_the_plist_path_is_refused_without_blocking(self) -> None:
        mod.plist_path().parent.mkdir(parents=True)
        os.mkfifo(str(mod.plist_path()))
        stderr = io.StringIO()
        with within(30), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(stderr), \
                self.assertRaises(SystemExit):
            self._install()
        self.assertIn("is not a regular file", stderr.getvalue())
        self.assertFalse([cmd for cmd in self.runner.calls if cmd[:2] in (["launchctl", "bootout"], ["launchctl", "bootstrap"])])

    def test_a_failed_unload_keeps_the_installed_plist(self) -> None:
        self.assertEqual(0, self._install())
        mod.plist_path().write_bytes(mod.plist_path().read_bytes() + b"<!-- installed -->\n")
        mod.plist_path().chmod(0o644)  # readable by a monitoring account, say
        before = mod.plist_path().read_bytes()
        with mock.patch.object(mod, "boot_out", side_effect=SystemExit(1)), self.assertRaises(SystemExit):
            self._install()
        self.assertEqual(before, mod.plist_path().read_bytes(), "the plist is published only after the unload")
        self.assertEqual(0o644, mod.plist_path().stat().st_mode & 0o777, "it goes back with its mode")

    def test_install_keeps_a_dashboard_loaded_only_in_user_while_a_console_login_exists(self) -> None:
        self.runner.unloaded.add("%s/%s" % (mod.gui_domain(), mod.LABEL))  # loaded in user/ only
        self.assertEqual(0, self._install())
        self.assertEqual("Background", self._plist()["LimitLoadToSessionType"])
        launchctl = [cmd for cmd in self.runner.calls if cmd[0] == "launchctl"]
        self.assertEqual([["launchctl", "bootstrap", mod.user_domain(), str(mod.plist_path())]],
                         [cmd for cmd in launchctl if cmd[1] == "bootstrap"])
        self.assertEqual([["launchctl", "kickstart", "-k", "%s/%s" % (mod.user_domain(), mod.LABEL)]],
                         [cmd for cmd in launchctl if cmd[1] == "kickstart"])

    def test_install_with_no_console_login_writes_a_background_job_in_user(self) -> None:
        self.runner.gui = False
        self.assertEqual(0, self._install())
        self.assertEqual("Background", self._plist()["LimitLoadToSessionType"])
        launchctl = [cmd for cmd in self.runner.calls if cmd[0] == "launchctl"]
        self.assertIn(["launchctl", "bootstrap", mod.user_domain(), str(mod.plist_path())], launchctl)
        self.assertIn(["launchctl", "kickstart", "-k", "%s/%s" % (mod.user_domain(), mod.LABEL)], launchctl)

    def test_install_without_launchctl_keeps_the_plist_s_domain(self) -> None:
        self.runner.gui = False
        self.assertEqual(0, self._install())
        self.runner.gui = True  # someone logged in at the console since
        args = mod.build_parser().parse_args(["--root", str(self.root), "install", "--no-launchctl"])
        self.assertEqual(0, mod.cmd_install(args))
        self.assertEqual("Background", self._plist()["LimitLoadToSessionType"])

    def test_install_without_launchctl_refuses_a_linked_plist(self) -> None:
        # Not guessed over: the link would be replaced by a gui/ plist.
        self.runner.gui = False
        self.assertEqual(0, self._install())
        target = self.home / "managed.plist"
        mod.plist_path().rename(target)
        mod.plist_path().symlink_to(target)
        args = mod.build_parser().parse_args(["--root", str(self.root), "install", "--no-launchctl"])
        stderr = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
            mod.cmd_install(args)
        self.assertIn("is not a regular file", stderr.getvalue())
        self.assertTrue(mod.plist_path().is_symlink())

    def test_install_fails_when_job_never_reaches_running(self) -> None:
        # No credentials are provisioned in this tmp home, so the failure must
        # still be a failure unless the operator opts out explicitly.
        with mock.patch.object(mod, "launchctl_state", return_value="waiting"):
            with self.assertRaises(SystemExit):
                self._install()

    def test_unconfigured_job_may_be_accepted_explicitly(self) -> None:
        args = mod.build_parser().parse_args(
            ["--root", str(self.root), "install", "--timeout", "1", "--allow-unconfigured"]
        )
        with mock.patch.object(mod, "launchctl_state", return_value="waiting"):
            self.assertEqual(0, mod.cmd_install(args))
        self.assertTrue((self.home / "Library" / "LaunchAgents" / ("%s.plist" % mod.LABEL)).is_file())

    def _old_venvs(self, count: int) -> list:
        """``count`` previous per-version venvs, oldest first by mtime (a day apart)."""
        venvs = self.home / "review-of-legends" / "venvs"
        olds = [venvs / ("deploy-main-0%02d" % index) for index in range(1, count + 1)]
        for age, old in enumerate(reversed(olds), start=1):
            (old / "bin").mkdir(parents=True)
            (old / "pyvenv.cfg").write_text("home = /opt/homebrew/bin\n", encoding="utf-8")
            (old / "keep-me").write_text("", encoding="utf-8")
            stamp = time.time() - age * 86400
            os.utime(str(old), (stamp, stamp))
        return olds

    def _live_plist(self, venv_dir: Path) -> None:
        plist = self.home / "Library" / "LaunchAgents" / ("%s.plist" % mod.LABEL)
        plist.parent.mkdir(parents=True, exist_ok=True)
        with plist.open("wb") as handle:
            plistlib.dump({"Label": mod.LABEL, "ProgramArguments": [str(venv_dir / "bin" / "python"), "-m", "x"]}, handle)

    def test_install_keeps_the_new_the_live_and_the_newest_previous_venvs_and_removes_the_rest(self) -> None:
        # Venvs had piled up on a long-running host, one per deploy.
        # Rollback still needs no network for the venv the job ran before this
        # deploy and the newest previous ones; older ones go.
        olds = self._old_venvs(mod.VENV_KEEP_PREVIOUS + 4)
        live = olds[0]  # the oldest one is what the job runs right now: kept whatever its age
        self._live_plist(live)
        self.runner.loaded_program = str(live / "bin" / "python")
        venvs = live.parent
        outside = Path(self.tmp.name) / "outside"
        (outside / "data").mkdir(parents=True)
        (outside / "data" / "file").write_text("x", encoding="utf-8")
        (venvs / "linked").symlink_to(outside, target_is_directory=True)
        (venvs / "notes.txt").write_text("operator file", encoding="utf-8")
        operator_dir = venvs / "operator-scratch"  # not a venv (no pyvenv.cfg), old: never a candidate
        operator_dir.mkdir()
        os.utime(str(operator_dir), (1, 1))

        self.assertEqual(0, self._install())

        newest_previous = olds[-mod.VENV_KEEP_PREVIOUS:]
        kept = {path.name for path in venvs.iterdir()}
        expected = {"deploy-main-1", live.name, "linked", "notes.txt", "operator-scratch", mod.LAST_RUNNING_FILE} | {
            path.name for path in newest_previous
        }
        self.assertEqual(kept, expected)
        for old in newest_previous + [live]:
            self.assertTrue((old / "keep-me").is_file(), "a rollback runtime that must stay was removed: %s" % old.name)
        self.assertTrue((outside / "data" / "file").is_file(), "a symlink under the venv root was followed")
        self.assertTrue((venvs / "linked").is_symlink())

    def test_a_reused_venv_counts_as_recent(self) -> None:
        # A redeploy of an older version (a rollback) reuses its venv; prune_venvs
        # keeps the newest by mtime, so reuse must make it recent.
        self.assertEqual(0, self._install())
        venv = self.home / "review-of-legends" / "venvs" / "deploy-main-1"
        os.utime(str(venv), (1, 1))
        self.assertEqual(0, self._install())
        self.assertGreater(venv.stat().st_mtime, time.time() - 3600)

    def test_a_plist_only_install_never_hides_the_venv_the_job_last_ran(self) -> None:
        # install --no-launchctl rewrites the plist without restarting the job, so the
        # plist no longer names what launchd last ran. The venv a confirmed-running
        # install recorded is kept by the next real install (trinity review, astra).
        olds = self._old_venvs(mod.VENV_KEEP_PREVIOUS + 4)
        ran = olds[0]  # the oldest: only a record can keep it
        self._live_plist(ran)
        venvs = ran.parent
        (venvs / mod.LAST_RUNNING_FILE).write_text(ran.name + "\n", encoding="utf-8")
        staged = mod.build_parser().parse_args(["--root", str(self.root), "install", "--no-launchctl"])
        self.assertEqual(0, mod.cmd_install(staged))
        self.assertEqual(0, self._install())
        self.assertTrue((ran / "keep-me").is_file(), "the venv the job last ran was removed")
        self.assertEqual((venvs / mod.LAST_RUNNING_FILE).read_text(encoding="utf-8").strip(), "deploy-main-1")

    def test_with_no_record_the_venv_launchd_has_loaded_is_kept_after_a_plist_only_install(self) -> None:
        # First deploy with this installer: no .last-running yet. launchctl still
        # reports what the job runs, whatever the plist now says (trinity, astra).
        olds = self._old_venvs(mod.VENV_KEEP_PREVIOUS + 4)
        ran = olds[0]
        self._live_plist(ran)
        self.runner.loaded_program = str(ran / "bin" / "python")
        staged = mod.build_parser().parse_args(["--root", str(self.root), "install", "--no-launchctl"])
        self.assertEqual(0, mod.cmd_install(staged))
        self.assertEqual(0, self._install())
        self.assertTrue((ran / "keep-me").is_file(), "the venv launchd had loaded was removed")
        self.assertFalse(olds[1].exists(), "nothing was pruned")

    def test_with_no_record_and_no_launchd_program_no_venv_is_removed(self) -> None:
        olds = self._old_venvs(mod.VENV_KEEP_PREVIOUS + 4)
        self._live_plist(olds[0])
        self.assertEqual(0, self._install())  # loaded_program None: what ran before is unknown
        for old in olds:
            self.assertTrue(old.is_dir(), "removed %s without knowing what the job ran" % old.name)
        venvs = olds[0].parent
        self.assertEqual((venvs / mod.LAST_RUNNING_FILE).read_text(encoding="utf-8").strip(), "deploy-main-1")

    def test_install_removes_no_venv_unless_the_new_job_is_running(self) -> None:
        olds = self._old_venvs(mod.VENV_KEEP_PREVIOUS + 3)
        cases = (
            ("no launchctl", ["--no-launchctl"], "running"),
            ("accepted down", ["--allow-unconfigured", "--timeout", "1"], "waiting"),
        )
        for label, extra, state in cases:
            with self.subTest(label):
                args = mod.build_parser().parse_args(["--root", str(self.root), "install"] + extra)
                with mock.patch.object(mod, "launchctl_state", return_value=state):
                    self.assertEqual(0, mod.cmd_install(args))
                for old in olds:
                    self.assertTrue(old.is_dir(), "%s: removed %s without a running job" % (label, old.name))

    def test_a_venv_that_cannot_be_removed_never_fails_the_deploy(self) -> None:
        olds = self._old_venvs(mod.VENV_KEEP_PREVIOUS + 2)
        stuck = olds[0]
        # launchd runs this same version already (a redeploy): known, and kept anyway as the install.
        self.runner.loaded_program = str(olds[0].parent / "deploy-main-1" / "bin" / "python")
        real_rmtree = mod.shutil.rmtree

        def rmtree(path, *args, **kwargs):
            if Path(path).name == stuck.name:
                raise PermissionError(13, "Operation not permitted", str(path))
            return real_rmtree(path, *args, **kwargs)

        with mock.patch.object(mod.shutil, "rmtree", rmtree):
            self.assertEqual(0, self._install())
        self.assertTrue(stuck.is_dir())
        self.assertFalse(olds[1].exists(), "one stuck venv stopped the others from going")

    def test_install_refuses_a_tree_that_is_not_the_service(self) -> None:
        empty = Path(self.tmp.name) / "empty"
        empty.mkdir()
        args = mod.build_parser().parse_args(["--root", str(empty), "install"])
        with self.assertRaises(SystemExit):
            mod.cmd_install(args)

    def test_uninstall_removes_the_job_but_preserves_data_and_secrets(self) -> None:
        self._install()
        plist = self.home / "Library" / "LaunchAgents" / ("%s.plist" % mod.LABEL)
        settings = self.home / "review-of-legends" / "dashboard-secrets.json"
        (self.root / "data" / "state.json").write_text("{}", encoding="utf-8")
        args = mod.build_parser().parse_args(["--root", str(self.root), "uninstall"])
        self.assertEqual(0, mod.cmd_uninstall(args))
        self.assertFalse(plist.exists())
        self.assertTrue(settings.is_file())
        self.assertTrue((self.root / "data" / "state.json").is_file())
        self.assertTrue((self.home / "review-of-legends" / "venvs" / "deploy-main-1").is_dir())


class DeployEnvTest(unittest.TestCase):
    """config/deploy.env: launchd labels and dashboard policy are settings, not code."""

    KEYS = ("ROL_SERVICE_LABEL", "ROL_DASHBOARD_LABEL", "ROL_DASHBOARD_OWNER",
            "ROL_DASHBOARD_VIEWER_DOMAINS", "ROL_DASHBOARD_PUBLIC_URL")

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "tree"
        (self.root / "config").mkdir(parents=True)
        shutil.copy(SERVICE_SH, self.root / "service.sh")
        self.home = Path(self.tmp.name) / "home"
        self.home.mkdir()
        saved = {name: getattr(mod, name) for name in ("LABEL", "DAEMON_LABEL", "CANONICAL_PUBLIC_URL")}
        self.addCleanup(lambda: [setattr(mod, k, v) for k, v in saved.items()])

    def env_without_keys(self) -> dict:
        env = {k: v for k, v in os.environ.items() if k not in self.KEYS}
        env["HOME"] = str(self.home)
        # Never reach the real launchd: a fake launchctl records and refuses.
        fake_bin = Path(self.tmp.name) / "bin"
        if not fake_bin.is_dir():
            fake_bin.mkdir()
            launchctl = fake_bin / "launchctl"
            launchctl.write_text('#!/bin/sh\necho "$@" >> "%s"\nexit 1\n' % (Path(self.tmp.name) / "launchctl.log"))
            launchctl.chmod(0o755)
        env["PATH"] = "%s:%s" % (fake_bin, env.get("PATH", ""))
        return env

    def write_env(self, text: str) -> None:
        (self.root / "config" / "deploy.env").write_text(text, encoding="utf-8")

    def labels(self, env: dict) -> subprocess.CompletedProcess:
        return subprocess.run(["bash", str(self.root / "service.sh"), "labels"], env=env,
                              capture_output=True, text=True, check=False)

    def test_service_sh_defaults_without_a_deploy_env(self) -> None:
        result = self.labels(self.env_without_keys())
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("service=ai.2lab.review-of-legends\ndashboard=ai.2lab.review-of-legends.dashboard\n", result.stdout)

    def test_service_sh_reads_labels_from_deploy_env(self) -> None:
        self.write_env("# this host\nROL_SERVICE_LABEL=com.example.rol\n\nROL_DASHBOARD_OWNER=owner@company.example\n")
        result = self.labels(self.env_without_keys())
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("service=com.example.rol\ndashboard=com.example.rol.dashboard\n", result.stdout)

    def test_service_sh_environment_wins_over_the_file(self) -> None:
        self.write_env("ROL_SERVICE_LABEL=com.example.file\nROL_DASHBOARD_LABEL=com.example.file.web\n")
        env = self.env_without_keys()
        env["ROL_SERVICE_LABEL"] = "com.example.env"
        result = self.labels(env)
        self.assertEqual("service=com.example.env\ndashboard=com.example.file.web\n", result.stdout)

    def test_service_sh_refuses_unknown_keys_and_malformed_lines(self) -> None:
        for text in ("PATH=/tmp/evil\n", "ROL_SERVICE_LABEL\n", "export ROL_SERVICE_LABEL=x\n",
                     "ROL_SERVICE_LABEL=a\nROL_SERVICE_LABEL=b\n"):
            with self.subTest(text=text):
                self.write_env(text)
                result = self.labels(self.env_without_keys())
                self.assertNotEqual(0, result.returncode)
                self.assertIn("deploy.env", result.stderr)

    def test_service_sh_never_executes_the_file(self) -> None:
        marker = Path(self.tmp.name) / "ran"
        self.write_env("ROL_DASHBOARD_OWNER=$(touch %s)\nROL_SERVICE_LABEL=`touch %s`\n" % (marker, marker))
        result = self.labels(self.env_without_keys())
        # The label is refused as a label; neither value ran.
        self.assertNotEqual(0, result.returncode, result.stdout)
        self.assertFalse(marker.exists())
        self.write_env("ROL_DASHBOARD_OWNER=$(touch %s)\n" % marker)
        result = self.labels(self.env_without_keys())
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertFalse(marker.exists())

    @unittest.skipUnless(Path("/usr/bin/plutil").exists(), "plutil reads LaunchAgent plists on macOS")
    def test_install_refuses_a_second_job_on_the_same_tree(self) -> None:
        agents = self.home / "Library" / "LaunchAgents"
        agents.mkdir(parents=True)
        for working_directory in (self.root, self.root.resolve()):
            with self.subTest(working_directory=str(working_directory)):
                with (agents / "com.example.old.plist").open("wb") as fh:
                    plistlib.dump({"Label": "com.example.old", "WorkingDirectory": str(working_directory)}, fh)
                result = subprocess.run(["bash", str(self.root / "service.sh"), "install"], env=self.env_without_keys(),
                                        capture_output=True, text=True, check=False)
                self.assertNotEqual(0, result.returncode)
                self.assertIn("com.example.old", result.stdout + result.stderr)
                self.assertFalse((agents / "ai.2lab.review-of-legends.plist").exists())
                self.assertFalse((Path(self.tmp.name) / "launchctl.log").exists(), "launchctl must not run")

    def test_installer_reads_the_same_file(self) -> None:
        self.write_env("ROL_SERVICE_LABEL=com.example.rol\nROL_DASHBOARD_PUBLIC_URL=https://rol.company.example\n"
                       "ROL_DASHBOARD_OWNER=owner@company.example\n")
        with mock.patch.dict(os.environ, self.env_without_keys(), clear=True):
            mod.apply_deploy_env(self.root)
            self.assertEqual("com.example.rol", mod.DAEMON_LABEL)
            self.assertEqual("com.example.rol.dashboard", mod.LABEL)
            self.assertEqual("https://rol.company.example", mod.CANONICAL_PUBLIC_URL)
            plist = mod.build_plist(self.root, self.root / "venv", self.root / "settings.json")
            self.assertEqual("com.example.rol.dashboard", plist["Label"])
            self.assertEqual("owner@company.example", plist["EnvironmentVariables"]["ROL_DASHBOARD_OWNER"])

    def test_installer_refuses_unknown_and_repeated_keys(self) -> None:
        for text in ("ROL_DASHBOARD_OWNER=a@b.c\nSOMETHING_ELSE=1\n", "ROL_SERVICE_LABEL=a\nROL_SERVICE_LABEL=b\n"):
            with self.subTest(text=text):
                self.write_env(text)
                with mock.patch.dict(os.environ, self.env_without_keys(), clear=True):
                    with self.assertRaises(SystemExit):
                        mod.read_deploy_env(self.root)

    def test_both_readers_refuse_one_label_for_both_jobs_or_an_unsafe_label(self) -> None:
        for text in ("ROL_SERVICE_LABEL=com.example.rol\nROL_DASHBOARD_LABEL=com.example.rol\n",
                     "ROL_SERVICE_LABEL=../evil\n", "ROL_DASHBOARD_LABEL=a b\n"):
            with self.subTest(text=text):
                self.write_env(text)
                result = self.labels(self.env_without_keys())
                self.assertNotEqual(0, result.returncode, result.stdout)
                self.assertIn("[ERROR]", result.stderr)
                with mock.patch.dict(os.environ, self.env_without_keys(), clear=True):
                    with self.assertRaises(SystemExit):
                        mod.apply_deploy_env(self.root)

    def test_an_empty_environment_variable_does_not_override_the_file(self) -> None:
        # Same rule in both readers: set and non-empty wins, empty counts as unset.
        self.write_env("ROL_SERVICE_LABEL=com.example.file\n")
        env = self.env_without_keys()
        env["ROL_SERVICE_LABEL"] = ""
        self.assertIn("service=com.example.file\n", self.labels(env).stdout)
        with mock.patch.dict(os.environ, env, clear=True):
            mod.apply_deploy_env(self.root)
            self.assertEqual("com.example.file", mod.DAEMON_LABEL)

    def test_example_lists_every_key(self) -> None:
        example = (ROOT / "config" / "deploy.env.example").read_text(encoding="utf-8")
        for key in mod.DEPLOY_ENV_KEYS:
            self.assertIn(key + "=", example)
        self.assertIn(" ".join(mod.DEPLOY_ENV_KEYS), SERVICE_SH.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
