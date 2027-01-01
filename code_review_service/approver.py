"""Automatic approval through a separate approver key, with the GitHub CLI.

When a posted review passes (every agent finished, no P0/P1, no failed required
verdict, and every changed file of the pull request read in full by the agents),
the daemon approves the reviewed head as another
GitHub account: ``gh api`` with that account's key, pinned to the reviewed
commit. The key is set up beforehand (``approver set``) and lives outside the
tree, mode 0600; nothing else reads it and no agent ever sees it.

GitHub has no approve-only permission. The narrowest key that can approve is a
fine-grained personal access token limited to the chosen repositories with
**Pull requests: Read and write** (Metadata: Read comes with it). ``approver
set`` refuses any other kind of token unless told to accept a broader one.

Per repository the switch is on by default: the dashboard's choice, else
``auto_approve.repositories``, else ``auto_approve.enabled`` (default true).
Without a key nothing is approved, whatever the switch says.

Standard library only; runs on Python 3.9.
"""
from __future__ import annotations

import collections
import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

#: Dashboard store key of the operator's per-repository choices:
#: ``{"repositories": {"owner/name": {"enabled": bool}}}``.
SETTING = "auto_approve_repositories"
FLAGS = ("enabled",)
MAX_STORED_REPOSITORIES = 200
DEFAULT_ENABLED = True
DEFAULT_TOKEN_PATH = "approver.token"
GH_TIMEOUT_SECONDS = 60

#: Prefixes GitHub gives its tokens. Only a fine-grained token can be limited to
#: some repositories and to pull requests alone.
FINE_GRAINED_PREFIX = "github_pat_"
TOKEN_KINDS = (
    ("github_pat_", "fine-grained personal access token"),
    ("ghp_", "classic personal access token"),
    ("gho_", "OAuth token (gh auth login)"),
    ("ghu_", "GitHub App user token"),
    ("ghs_", "GitHub App installation token"),
)
_TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9_]{20,255}$")
_HTTP_STATUS = re.compile(r"\(HTTP (\d{3})\)")
_LOGIN_PATTERN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})(?:\[bot\])?$")


class ApproverError(Exception):
    """A gh call or the key failed; the message never carries the key."""

    def __init__(self, message: str, status: Optional[int] = None) -> None:
        super().__init__(message)
        self.status = status


# --------------------------------------------------------------- settings


def _repo_key(repo: str) -> str:
    return str(repo or "").strip().lower()


def _lookup(mapping: Any, repo: str) -> Optional[Dict[str, Any]]:
    if not isinstance(mapping, dict):
        return None
    key = _repo_key(repo)
    for name, value in mapping.items():
        if _repo_key(name) == key and isinstance(value, dict):
            return value
    return None


def block(config: Dict[str, Any]) -> Dict[str, Any]:
    value = config.get("auto_approve")
    return value if isinstance(value, dict) else {}


def stored_repositories(stored: Any) -> Dict[str, Dict[str, bool]]:
    """The dashboard's per-repository choices, malformed entries left out."""
    repositories = stored.get("repositories") if isinstance(stored, dict) else None
    if not isinstance(repositories, dict):
        return {}
    kept: Dict[str, Dict[str, bool]] = {}
    for name, value in repositories.items():
        if not isinstance(name, str) or not isinstance(value, dict):
            continue
        flags = {flag: value[flag] for flag in FLAGS if isinstance(value.get(flag), bool)}
        if flags:
            kept[name] = flags
    return kept


def repository_settings(
    config: Dict[str, Any], repo: str, stored: Any = None, key_present: Optional[bool] = None,
    readable: bool = True,
) -> Dict[str, Any]:
    """Whether ``repo`` is approved automatically, and where that answer came from.

    ``source`` is ``dashboard``, ``config`` (``auto_approve.repositories``),
    ``default`` (``auto_approve.enabled``, true when absent) or ``unreadable``:
    the dashboard's choices could not be read (``readable`` False), and since
    the dashboard may have switched the repository off, it is off. ``key`` says
    whether the approver key file exists (None: not checked).
    """
    if not readable:
        return {"enabled": False, "source": "unreadable", "key": key_present}
    settings = block(config)
    saved = _lookup(stored_repositories(stored), repo) or {}
    configured = _lookup(settings.get("repositories"), repo) or {}
    if isinstance(saved.get("enabled"), bool):
        enabled, source = saved["enabled"], "dashboard"
    elif isinstance(configured.get("enabled"), bool):
        enabled, source = configured["enabled"], "config"
    else:
        enabled, source = bool(settings.get("enabled", DEFAULT_ENABLED)), "default"
    return {"enabled": enabled, "source": source, "key": key_present}


def service_tree(config_dir: Path) -> Optional[Path]:
    """The installed tree a config file belongs to (``<tree>/config/reviewer.json``), or None.

    A deploy replaces that tree, and secrets never live in it.
    """
    root = config_dir.parent if config_dir.name == "config" else config_dir
    return root.resolve() if (root / "code_review_service").is_dir() else None


def token_path(config: Dict[str, Any], config_dir: Path) -> Path:
    """Where the approver key lives: ``auto_approve.token_path``, relative to the config file.

    Without one, ``approver.token`` next to the config file, unless that file is
    in an installed tree: then ``~/.config/review-of-legends/approver.token``.
    """
    value = block(config).get("token_path")
    if not value:
        if service_tree(config_dir) is not None:
            return (Path.home() / ".config" / "review-of-legends" / DEFAULT_TOKEN_PATH).resolve()
        value = DEFAULT_TOKEN_PATH
    path = Path(os.path.expandvars(os.path.expanduser(str(value))))
    if not path.is_absolute():
        path = config_dir / path
    return path.resolve()


def inside_tree(path: Path, config_dir: Path) -> bool:
    tree = service_tree(config_dir)
    if tree is None:
        return False
    try:
        path.resolve().relative_to(tree)
    except ValueError:
        return False
    return True


def validate(config: Dict[str, Any]) -> None:
    """ValueError for a malformed ``auto_approve`` block."""
    settings = config.get("auto_approve")
    if settings is None:
        return
    if not isinstance(settings, dict):
        raise ValueError("config.auto_approve must be an object")
    for key in settings:
        if key.startswith("_"):
            continue
        if key not in ("enabled", "token_path", "repositories"):
            raise ValueError(f"config.auto_approve has an unknown key: {key}")
    if "enabled" in settings and not isinstance(settings["enabled"], bool):
        raise ValueError("config.auto_approve.enabled must be true or false")
    if "token_path" in settings and not (isinstance(settings["token_path"], str) and settings["token_path"].strip()):
        raise ValueError("config.auto_approve.token_path must be a non-empty path")
    repositories = settings.get("repositories")
    if repositories is None:
        return
    if not isinstance(repositories, dict):
        raise ValueError("config.auto_approve.repositories must be an object keyed by owner/name")
    known = {_repo_key(name) for name in config.get("repositories") or []}
    for name, value in repositories.items():
        if name.startswith("_"):
            continue
        if _repo_key(name) not in known:
            raise ValueError(f"config.auto_approve.repositories names a repository not in config.repositories: {name}")
        if not isinstance(value, dict):
            raise ValueError(f"config.auto_approve.repositories[{name}] must be an object")
        for key, flag in value.items():
            if key.startswith("_"):
                continue
            if key not in FLAGS:
                raise ValueError(f"config.auto_approve.repositories[{name}] has an unknown key: {key}")
            if not isinstance(flag, bool):
                raise ValueError(f"config.auto_approve.repositories[{name}].{key} must be true or false")


def validate_stored(value: Any, known_repositories: List[str]) -> Dict[str, Any]:
    """The dashboard setting as it will be saved, or ValueError (web tier)."""
    if not isinstance(value, dict) or set(value) != {"repositories"} or not isinstance(value["repositories"], dict):
        raise ValueError('the setting must be {"repositories": {owner/name: {"enabled": true|false}}}')
    known = {_repo_key(name): name for name in known_repositories}
    repositories: Dict[str, Dict[str, bool]] = {}
    for name, flags in value["repositories"].items():
        canonical = known.get(_repo_key(name))
        if canonical is None:
            raise ValueError(f"{name} is not on the review list")
        if not isinstance(flags, dict) or not flags or not set(flags) <= set(FLAGS):
            raise ValueError(f"{name}: only {', '.join(FLAGS)} may be set")
        if not all(isinstance(flag, bool) for flag in flags.values()):
            raise ValueError(f"{name}: each flag must be true or false")
        repositories[canonical] = dict(flags)
    if len(repositories) > MAX_STORED_REPOSITORIES:
        raise ValueError(f"at most {MAX_STORED_REPOSITORIES} repositories can carry an auto-approve choice")
    return {"repositories": repositories}


# --------------------------------------------------------------- the key


def token_kind(token: str) -> str:
    for prefix, kind in TOKEN_KINDS:
        if token.startswith(prefix):
            return kind
    return "unrecognised token"


def check_token_text(token: str) -> str:
    """The key stripped, or ApproverError when it is not one line of token characters."""
    value = str(token or "").strip()
    if not _TOKEN_PATTERN.fullmatch(value):
        raise ApproverError("the approver key must be one GitHub token (letters, digits and _, 20-255 characters)")
    return value


def read_token(path: Path) -> Optional[str]:
    """The key in ``path``, None when there is no file, ApproverError when it is unsafe or malformed.

    Like an ssh key, a file other accounts on the host can read is refused.
    """
    try:
        info = os.stat(str(path))
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise ApproverError(f"the approver key {path} is not a regular file")
    if info.st_mode & 0o077:
        raise ApproverError(f"the approver key {path} is readable by other accounts: chmod 600 it")
    try:
        with open(str(path), "r", encoding="utf-8") as handle:
            text = handle.read()
    except UnicodeDecodeError:
        raise ApproverError(f"the approver key {path} is not text: write the token again (approver set)") from None
    return check_token_text(text)


def write_token(path: Path, token: str) -> None:
    """Save ``token`` to ``path`` with mode 0600 (the directory 0700 when it is created)."""
    value = check_token_text(token)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, name = tempfile.mkstemp(dir=str(path.parent), prefix=".rol-approver-")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(value + "\n")
        os.replace(name, str(path))
    finally:
        if os.path.exists(name):
            os.unlink(name)


def clear_token(path: Path) -> bool:
    try:
        os.unlink(str(path))
    except FileNotFoundError:
        return False
    return True


# --------------------------------------------------------------- gh


def gh(
    gh_bin: str,
    token: str,
    args: List[str],
    input_text: Optional[str] = None,
    timeout: int = GH_TIMEOUT_SECONDS,
    runner: Callable[..., Any] = subprocess.run,
) -> str:
    """Run ``gh <args>`` as the approver; its stdout, or ApproverError.

    gh gets the key through ``GH_TOKEN`` and an empty private config directory,
    so the host's own gh login is never read or changed, and nothing else
    from the daemon's environment reaches it.
    """
    with tempfile.TemporaryDirectory(prefix="rol-approver-gh-") as home:
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin"),
            "HOME": home,
            "GH_CONFIG_DIR": home,
            "GH_TOKEN": token,
            "GH_HOST": "github.com",
            "GH_PROMPT_DISABLED": "1",
            "GH_NO_UPDATE_NOTIFIER": "1",
            "GH_PAGER": "cat",
            "NO_COLOR": "1",
        }
        try:
            proc = runner(
                [gh_bin] + list(args),
                input=input_text,
                text=True,
                capture_output=True,
                timeout=timeout,
                check=False,
                env=env,
            )
        except FileNotFoundError:
            raise ApproverError(f"{gh_bin} not found: install the GitHub CLI") from None
        except subprocess.TimeoutExpired:
            raise ApproverError(f"gh {' '.join(args[:2])} timed out after {timeout}s") from None
    if proc.returncode:
        stderr = str(proc.stderr or "").replace(token, "[key]").strip()
        match = _HTTP_STATUS.search(stderr)
        status = int(match.group(1)) if match else None
        line = stderr.splitlines()[-1] if stderr else f"exit {proc.returncode}"
        raise ApproverError(f"gh {' '.join(args[:2])} failed: {line[:300]}", status=status)
    return str(proc.stdout or "")


def approver_login(gh_bin: str, token: str, **kwargs: Any) -> str:
    login = gh(gh_bin, token, ["api", "user", "--jq", ".login"], **kwargs).strip()
    if not _LOGIN_PATTERN.fullmatch(login):
        raise ApproverError("GitHub returned no login for the approver key")
    return login


def list_reviews(gh_bin: str, token: str, repo: str, number: int, **kwargs: Any) -> List[Dict[str, Any]]:
    """Every review of the pull request: id, state, commit_id and login."""
    out = gh(gh_bin, token, [
        "api", f"repos/{repo}/pulls/{int(number)}/reviews?per_page=100", "--paginate",
        "--jq", ".[] | {id, state, commit_id, login: (.user.login // \"\")} | @json",
    ], **kwargs)
    reviews = []
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict) and isinstance(item.get("id"), int):
            reviews.append(item)
    return reviews


def approve(
    gh_bin: str, token: str, repo: str, number: int, head_sha: str, body: str, **kwargs: Any
) -> Dict[str, Any]:
    """APPROVE the pull request at ``head_sha`` exactly (never at a later head)."""
    payload = json.dumps({"commit_id": head_sha, "event": "APPROVE", "body": body})
    out = gh(gh_bin, token, [
        "api", "--method", "POST", f"repos/{repo}/pulls/{int(number)}/reviews", "--input", "-",
    ], input_text=payload, **kwargs)
    try:
        value = json.loads(out)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def dismiss(gh_bin: str, token: str, repo: str, number: int, review_id: int, message: str, **kwargs: Any) -> None:
    payload = json.dumps({"message": message, "event": "DISMISS"})
    gh(gh_bin, token, [
        "api", "--method", "PUT", f"repos/{repo}/pulls/{int(number)}/reviews/{int(review_id)}/dismissals",
        "--input", "-",
    ], input_text=payload, **kwargs)


def repository_access(gh_bin: str, token: str, repo: str, **kwargs: Any) -> Tuple[bool, str]:
    """Whether the key reads the repository's pull requests, and what the account may do there."""
    try:
        gh(gh_bin, token, ["api", f"repos/{repo}/pulls?per_page=1", "--jq", "length"], **kwargs)
    except ApproverError as exc:
        return False, "no access to its pull requests" + (f" (HTTP {exc.status})" if exc.status else f" ({exc})")
    try:
        out = gh(gh_bin, token, ["api", f"repos/{repo}", "--jq", ".permissions.push // false"], **kwargs).strip()
    except ApproverError:
        return True, "pull requests readable"
    if out == "true":
        return True, "pull requests readable; the account has write access, so its approval counts"
    return True, "pull requests readable; the account has no write access, so its approval does not count toward required reviews"


def ruleset_problem(rulesets: List[Dict[str, Any]]) -> Optional[str]:
    """Why an approval in this repository could count for a later, unreviewed push, or None.

    ``rulesets`` are the repository's active branch rulesets in full (their
    own and the organization's). A ``pull_request`` rule that asks for an
    approval (a count, code owners or required reviewers) without dismissing
    stale approvals on push keeps an approval of this head for the next one,
    and taking it back after the push cannot beat a fast merge or auto-merge.
    The whole repository counts, not only the reviewed base: a retarget carries
    an approval to another branch. "Require approval of the most recent push" is
    not enough: with two approvals required, one person's approval of the new
    push plus the stale one would merge it.
    """
    for ruleset in rulesets:
        if not isinstance(ruleset, dict):
            raise ApproverError("GitHub returned an unreadable ruleset")
        for rule in ruleset.get("rules") or []:
            if not isinstance(rule, dict) or rule.get("type") != "pull_request":
                continue
            params = rule.get("parameters") if isinstance(rule.get("parameters"), dict) else {}
            asks = (
                int(params.get("required_approving_review_count") or 0) > 0
                or params.get("require_code_owner_review") is True
                or bool(params.get("required_reviewers"))
            )
            if asks and params.get("dismiss_stale_reviews_on_push") is not True:
                return (f"the ruleset \"{ruleset.get('name') or ruleset.get('id')}\" asks for an approval but keeps it on "
                        "later pushes: turn on \"Dismiss stale pull request approvals when new commits are pushed\"")
    return None


def diff_identity(files: List[Dict[str, Any]]) -> str:
    """One hash of a pull request's changed files and their patches, as GitHub lists them.

    The same head can carry another diff (the PR was retargeted, or a stacked
    parent landed in its base); approval is for the diff the agents read.
    """
    digest = hashlib.sha256()
    for item in sorted(files, key=lambda f: (str(f.get("filename") or ""), str(f.get("previous_filename") or ""))):
        patch = str(item.get("patch") or "")
        row = [str(item.get(key) or "") for key in ("filename", "previous_filename", "status", "sha", "additions", "deletions")]
        row.append(hashlib.sha256(patch.encode("utf-8", "replace")).hexdigest())
        digest.update(json.dumps(row).encode("utf-8"))
    return digest.hexdigest()


# --------------------------------------------------------------- the decision


def blockers(
    *, all_agents_succeeded: bool, blocking_findings: bool, required_failed: bool, not_read: List[Tuple[str, str]],
    filled: int = 0, softened_findings: bool = False, patch_gaps: int = 0, base_confirmed: bool = True,
    instructions: int = 0,
) -> List[str]:
    """Why this review does not pass; [] when it does.

    ``not_read`` (review_scope.files_not_read) lists every changed file the
    agents did not read in full: binary, out of scope, or opened by nobody. Any
    entry blocks approval, as does a file GitHub sent no whole patch for
    (``patch_gaps``, counted from review_scope.patch_gaps) and any recovery
    counted by ``filled``: an approval rests on GitHub's own per-file patches.
    ``softened_findings``: a reviewer raised a P0/P1 that the orchestrator
    lowered or left out; a person decides on such a head. Without
    ``base_confirmed`` nobody knows that GitHub listed the files for the base
    the models opened the change against. ``instructions`` counts the changed
    files that tell later reviews what to do (review_scope.instructs_reviews).
    """
    reasons = []
    if not all_agents_succeeded:
        reasons.append("not every agent finished")
    if blocking_findings:
        reasons.append("a P0/P1 finding")
    elif softened_findings:
        reasons.append("a P0/P1 finding was raised that the orchestrator lowered or left out")
    if required_failed:
        reasons.append("a required reviewer failed")
    if not_read:
        counts = collections.Counter(reason for _, reason in not_read)
        detail = ", ".join(f"{reason} {count}" for reason, count in sorted(counts.items()))
        reasons.append(f"{len(not_read)} changed file(s) not reviewed in full ({detail})")
    if not base_confirmed:
        reasons.append("the pull request's base commit could not be confirmed after its files were listed")
    if patch_gaps:
        reasons.append(f"GitHub sent no whole patch for {patch_gaps} file(s)")
    if filled:
        reasons.append(f"{filled} file(s) recovered from the pull request's diff, not from GitHub's own per-file patches")
    if instructions:
        reasons.append(f"{instructions} file(s) that instruct later reviews changed: a person decides")
    return reasons


def approval_body(version: str, head_sha: str, dismissed_by: Sequence[str] = ()) -> str:
    """What the approval says. ``dismissed_by``: who dismissed P0/P1 findings of the pull request (dismissals.py)."""
    opening = f"Approved automatically by Review of Legends {version}: every changed file was reviewed "
    if dismissed_by:
        return opening + (
            f"and no P0/P1 finding is left open on `{head_sha[:12]}`. Not counted are the ones dismissed on this pull request by "
            + ", ".join(f"`{login}`" for login in dismissed_by) + "."
        )
    return opening + f"and every reviewer agent passed on `{head_sha[:12]}` (no P0/P1 finding, no failed required reviewer)."


def can_approve(config: Dict[str, Any], config_dir: Path, repo: str, stored: Any, readable: bool, log: Callable[[str], None]) -> bool:
    """Whether a passing head of ``repo`` would be approved here at all: the switch is on and there is a usable key."""
    if not repository_settings(config, repo, stored, readable=readable)["enabled"]:
        return False
    return _usable_token(config, config_dir, repo, log)[0] is not None


def may_pass(exc: Exception) -> bool:
    """Whether the same call may work a little later: no answer, a 5xx or a rate limit, not a refusal."""
    status = _status(exc)
    return status is None or status >= 500 or status == 408 or is_rate_limited(exc)


def _mine_approved(reviews: List[Dict[str, Any]], login: str) -> List[Dict[str, Any]]:
    return [
        review for review in reviews
        if str(review.get("login", "")).lower() == login.lower() and review.get("state") == "APPROVED"
    ]


def _dismiss_all(
    gh_bin: str, token: str, repo: str, number: int, reviews: List[Dict[str, Any]], message: str,
    on_failure: Callable[[Exception], None] = lambda exc: None, **kwargs: Any
) -> Tuple[int, List[str]]:
    """Dismiss ``reviews``: how many, and each failure by its HTTP status (never the response text)."""
    dismissed, failures = 0, []
    for review in reviews:
        try:
            dismiss(gh_bin, token, repo, number, int(review["id"]), message, **kwargs)
            dismissed += 1
        except ApproverError as exc:
            on_failure(exc)
            failures.append(_failure(exc))
    return dismissed, failures


def _usable_token(config: Dict[str, Any], config_dir: Path, prefix: str, log: Callable[[str], None]) -> Tuple[Optional[str], str]:
    """``(key or None, note)``: the note is set when a key file exists but cannot be used."""
    path = token_path(config, config_dir)
    try:
        return read_token(path), ""
    except (ApproverError, OSError) as exc:
        log(f"{prefix}: WARNING the approver key cannot be used: {exc}")
        return None, f"the approver key cannot be used ({exc})"


def withdraw_stale(
    *,
    config: Dict[str, Any],
    config_dir: Path,
    repo: str,
    number: int,
    head_sha: str,
    current_pr: Callable[[], Dict[str, Any]],
    log: Callable[[str], None],
    include_head: bool = False,
    runner: Callable[..., Any] = subprocess.run,
) -> str:
    """Before a head is reviewed: dismiss the approver's approvals of any other commit.

    ``include_head`` (the head was reviewed before and is reviewed again): its
    own approvals go too, since an approval stands only for the latest review of
    a head and this one may fail or never be posted.

    An approval covers only the commit whose review passed. Whether or not
    this head's review is ever posted, an approval of an earlier head no longer
    stands for the pull request (GitHub keeps it unless a ruleset dismisses
    stale approvals). Runs whenever a key exists, whatever the switch says, and
    only while ``head_sha`` is still the PR's head: a queued review of an older
    head must not take back the approval of a newer one. Returns a note (""
    when nothing was dismissed); never raises.
    """
    prefix = f"{repo} pr #{number}"
    try:
        token, _ = _usable_token(config, config_dir, prefix, log)
        if token is None:
            return ""
        if _head(current_pr()) != head_sha:
            return ""
        gh_bin = str(config.get("gh_bin", "gh"))
        login = approver_login(gh_bin, token, runner=runner)
        stale = [
            review for review in _mine_approved(list_reviews(gh_bin, token, repo, number, runner=runner), login)
            if include_head or review.get("commit_id") != head_sha
        ]
        if not stale:
            return ""
        message = (f"Review of Legends: {head_sha[:12]} is under review again." if include_head else
                   f"Review of Legends: a new head {head_sha[:12]} is under review; this approval was for an earlier commit.")
        dismissed, failures = _dismiss_all(gh_bin, token, repo, number, stale, message, runner=runner)
        if dismissed:
            log(f"{prefix}: dismissed {dismissed} approval(s) by {login} of earlier commits before reviewing {head_sha[:12]}")
        if failures:
            log(f"{prefix}: WARNING could not dismiss a stale approval by {login}: {failures[0]}")
            return (f"An approval by {login} of an earlier commit could not be dismissed ({failures[0]}); "
                    "dismiss it by hand.")
        return f"Dismissed {dismissed} approval(s) by {login} of earlier commits." if dismissed else ""
    except Exception as exc:  # noqa: BLE001 - never stops a review
        log(f"{prefix}: WARNING checking earlier approvals failed: {exc!r}")
        return ""


#: Waits before settlement starts again when the review scope at a moved base
#: could not be checked (the head's approval is already taken back by then): a
#: 5xx usually passes within seconds, and a scope found the same approves again.
SCOPE_RETRY_DELAYS = (2.0, 5.0)


def _status(exc: Exception) -> Optional[int]:
    """The HTTP status of a GitHub failure: ``status_code`` (the service's client) or ``status`` (gh)."""
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(exc, "status", None)
    return status if isinstance(status, int) and not isinstance(status, bool) else None


def is_rate_limited(exc: Exception) -> bool:
    """A GitHub rate limit: 429, or a 403 that names a rate limit or the abuse detection that
    throttles too. Its window is longer than a retry's wait."""
    status = _status(exc)
    text = str(exc).lower()
    return status == 429 or (status == 403 and ("rate limit" in text or "abuse detection" in text))


def _failure(exc: Exception) -> str:
    """What a note may say about a failed GitHub call: its HTTP status, never the response text."""
    status = _status(exc)
    return f"HTTP {status}" if status is not None else exc.__class__.__name__


class _ScopeUnknown(Exception):
    """The review scope at the pull request's base could not be checked on this try (the head's
    approval already taken back on the first one): settle starts over."""

    def __init__(self, note: str, dismissed: List[int]) -> None:
        super().__init__(note)
        self.dismissed = dismissed  # the review ids this settlement dismissed


def _count(value: Any) -> Optional[int]:
    """A count GitHub sent as a JSON integer, else None."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _head(pr: Dict[str, Any]) -> str:
    return str(((pr.get("head") or {}).get("sha")) or "")


def _base(pr: Dict[str, Any]) -> str:
    return str(((pr.get("base") or {}).get("ref")) or "")


def settle(
    *,
    config: Dict[str, Any],
    config_dir: Path,
    repo: str,
    number: int,
    head_sha: str,
    base_ref: str,
    pr_author: str,
    reasons: List[str],
    files_total: Optional[int],
    reviewed_diff: str,
    current_pr: Callable[[], Dict[str, Any]],
    current_files: Callable[[], List[Dict[str, Any]]],
    reviewer_login: Callable[[], str],
    approval_gate: Callable[[], Optional[str]],
    version: str,
    log: Callable[[str], None],
    read_stored: Callable[[], Tuple[Any, bool]],
    runner: Callable[..., Any] = subprocess.run,
    scope_base: str = "",
    scope_holds: Optional[Callable[[str], bool]] = None,
    dismissed_by: Sequence[str] = (),
    on_failure: Callable[[Exception], None] = lambda exc: None,
) -> str:
    """Approve a passing reviewed head, or take back the approver's approval of a failing one.

    Called once per posted review. Returns a one-line note for the progress
    comment ("" when there is nothing to say). Never raises: approval is best
    effort after the review is already posted.

    The approval is for exactly what was reviewed: ``head_sha`` on ``base_ref``
    with the diff ``reviewed_diff`` (diff_identity of the files the review
    listed). ``read_stored`` reads the dashboard's choices, ``(stored, readable)``, on
    every try (a switch turned off during a retry's wait is honored); readable
    False means they could not be read: the switch is then off (dismissal still
    runs). It does not raise: a read that fails is ``(None, False)``
    (DashboardRecorder.read_setting). A review that read a file from the pull
    request's diff never reaches an approval here: it is a blocker (blockers).
    ``scope_base`` is the base commit the review read its scope at (the
    repository's own file); when the pull request's base moved since,
    ``scope_holds(new base)`` must say that scope still applies there.
    ``dismissed_by`` goes into the approval's text (approval_body).
    ``on_failure`` gets each exception that kept this from a decision or from
    carrying it out: an approval that could not be taken back is one too.
    """
    prefix = f"{repo} pr #{number}"
    wrote: Dict[str, bool] = {"approval": False}  # an approval POST was sent on this try
    identity: Dict[str, str] = {}  # the key and account of the first try: a retry reads neither again

    def attempt(dismissed: Optional[List[int]] = None) -> str:
        choices, readable = read_stored()  # the dashboard's switch, read on every try
        return _settle(
            config, config_dir, repo, number, head_sha, base_ref, pr_author, reasons, files_total, reviewed_diff,
            choices, current_pr, current_files, reviewer_login, approval_gate, version, log, readable,
            runner, prefix, scope_base, scope_holds, wrote=wrote, identity=identity,
            dismissed=dismissed, dismissed_by=dismissed_by, on_failure=on_failure,
        )

    def suffix() -> str:
        return (f" Dismissed {len(dismissed)} earlier approval(s) of this head while its review scope could not "
                "be checked.") if dismissed else ""

    try:
        try:
            return attempt()
        except _ScopeUnknown as unknown:
            note, dismissed = str(unknown), list(unknown.dismissed)
        for retry, delay in enumerate(SCOPE_RETRY_DELAYS, 1):
            time.sleep(delay)
            try:
                return attempt(dismissed) + suffix()
            except _ScopeUnknown as unknown:
                note = str(unknown)
                dismissed.extend(unknown.dismissed)
            except Exception as exc:  # noqa: BLE001 - nothing stands: try again, unless a write may have landed
                on_failure(exc)
                log(f"{prefix}: WARNING settling the approval again failed ({_failure(exc)})")
                if wrote["approval"]:
                    # Every check passed, scope included, and the approval POST was sent: it is not
                    # sent again. A refusal (4xx) is final; anything else may have landed.
                    status = _status(exc)
                    if isinstance(exc, ApproverError) and status is not None and status < 500 and status not in (408, 429):
                        return (f"The review scope was confirmed on a retry, but GitHub refused the approval of "
                                f"{head_sha[:12]} (HTTP {status}): no approval was posted." + suffix())
                    return (f"The review scope was confirmed on a retry, but the approval of {head_sha[:12]} could "
                            f"not be confirmed ({_failure(exc)}): check the pull request's reviews before "
                            "retriggering." + suffix())
                note += f" Trying again failed ({_failure(exc)})."
                if is_rate_limited(exc) or retry == len(SCOPE_RETRY_DELAYS):
                    # The retries end before a try could list the reviews again.
                    return (note + " An approval of this head GitHub listed late may still stand: check the pull "
                            "request's reviews." + suffix())
        on_failure(_ScopeUnknown(note, dismissed))
        return note + suffix()
    except ApproverError as exc:
        on_failure(exc)
        log(f"{prefix}: WARNING auto-approve failed: {exc}")
        return f"Not approved: {exc}."
    except Exception as exc:  # noqa: BLE001 - the review is posted; approval never fails it
        on_failure(exc)
        log(f"{prefix}: WARNING auto-approve failed: {exc!r}")
        return "Not approved: auto-approve failed; see the service log."


def _settle(
    config: Dict[str, Any],
    config_dir: Path,
    repo: str,
    number: int,
    head_sha: str,
    base_ref: str,
    pr_author: str,
    reasons: List[str],
    files_total: Optional[int],
    reviewed_diff: str,
    stored: Any,
    current_pr: Callable[[], Dict[str, Any]],
    current_files: Callable[[], List[Dict[str, Any]]],
    reviewer_login: Callable[[], str],
    approval_gate: Callable[[], Optional[str]],
    version: str,
    log: Callable[[str], None],
    stored_readable: bool,
    runner: Callable[..., Any],
    prefix: str,
    scope_base: str = "",
    scope_holds: Optional[Callable[[str], bool]] = None,
    *,
    wrote: Dict[str, bool],
    identity: Dict[str, str],
    dismissed: Optional[List[int]] = None,
    dismissed_by: Sequence[str] = (),
    on_failure: Callable[[Exception], None] = lambda exc: None,
) -> str:
    """settle, one try. A scope that cannot be checked takes the head's approval back, then raises
    _ScopeUnknown to try again, unless the dismissal failed or GitHub rate-limits. On a retry
    (``dismissed``: the review ids taken back so far) every take-back skips those reviews, and they
    do not count as approvals should GitHub still list them so, while an approval GitHub lists only
    now is taken back like any other. ``wrote["approval"]`` is set before an approval POST, so a try
    that fails after it is not repeated. ``identity`` keeps the first try's key and account: a retry
    takes back that account's approvals with them, but posts a new approval only while that key is
    still the one configured."""
    settings = repository_settings(config, repo, stored, readable=stored_readable)
    switched_off = not reasons and not settings["enabled"] and settings["source"] != "unreadable"
    if switched_off and dismissed is None:
        return ""
    gh_bin = str(config.get("gh_bin", "gh"))
    kwargs = {"runner": runner}
    if identity:
        token, login = identity["token"], identity["login"]
    else:
        token, problem = _usable_token(config, config_dir, prefix, log)
        if problem:
            return f"Not approved: {problem}." if not reasons else f"Earlier approvals were not checked: {problem}."
        if token is None:
            # The operator's to fix (doctor and the dashboard say so), not the PR author's: log only.
            if not reasons and settings["enabled"]:
                log(f"{prefix}: not approved: auto-approve is on but no approver key is set "
                    f"at {token_path(config, config_dir)} (approver set)")
            return ""
        login = approver_login(gh_bin, token, **kwargs)
        identity.update(token=token, login=login)

    def standing(review: Dict[str, Any]) -> bool:
        # A review this settlement dismissed is not standing, whatever GitHub still lists.
        return review.get("commit_id") == head_sha and review.get("id") not in (dismissed or [])

    def take_back(note: str, try_again: bool = False) -> str:
        """``note``, after dismissing the approver's approvals of the head: they cover a diff that was
        not reviewed, or one whose scope is unknown. On a retry too: one GitHub listed late is still
        this head's (the scheduler settles one pull request at a time), and reviews this settlement
        already dismissed are skipped. ``try_again``: an unknown scope, settled again unless the
        dismissal failed."""
        def may_still_stand(failure: str) -> str:
            return (f"{note} An earlier approval by {login} may still stand ({failure}): check the pull request's "
                    "reviews and dismiss it by hand.")

        try:
            listed = list_reviews(gh_bin, token, repo, number, **kwargs)
        except ApproverError as exc:
            on_failure(exc)
            log(f"{prefix}: WARNING the reviews of the pull request could not be listed ({_failure(exc)})")
            return may_still_stand(f"the pull request's reviews could not be listed ({_failure(exc)})")
        mine = [review for review in _mine_approved(listed, login) if standing(review)]
        count, failures = _dismiss_all(gh_bin, token, repo, number, mine,
                                       f"Review of Legends: {note.replace('Not approved: ', '')}", on_failure, **kwargs)
        if failures:
            log(f"{prefix}: WARNING could not dismiss an approval by {login} of {head_sha[:12]} ({failures[0]})")
            return may_still_stand(f"the dismissal failed ({failures[0]})")
        if count:
            log(f"{prefix}: dismissed {count} approval(s) by {login} of {head_sha[:12]}: {note}")
        if try_again:
            raise _ScopeUnknown(note, [int(review["id"]) for review in mine])  # list_reviews keeps int ids only
        return f"{note} Dismissed {count} earlier approval(s) by {login} of this head." if count else note

    def scope_unknown(why: str, rate_limited: bool = False) -> str:
        """Unknown is not the same scope: take this head's approval back now (nothing would check
        it again), then try again (settle owns how often) unless GitHub rate-limits."""
        return take_back(f"Not approved: {why}; retrigger the review to approve it.", try_again=not rate_limited)

    def read_failed(what: str, exc: Exception) -> str:
        """A read that failed: raised on the first try; on a retry unknown, so late approvals are taken
        back and the retries go on, unless GitHub rate-limits."""
        if dismissed is None:
            raise exc
        log(f"{prefix}: WARNING {what} could not be read again ({_failure(exc)})")
        return scope_unknown(f"{what} could not be read again ({_failure(exc)})", is_rate_limited(exc))

    def refuse(note: str) -> str:
        """``note`` for a head that is not approved. On a retry the scope went unchecked: an
        approval of this head GitHub lists only now is taken back too."""
        return note if dismissed is None else take_back(note)

    if dismissed is not None and (switched_off or settings["source"] == "unreadable"):
        # A retry whose switch is off, or cannot be read: nothing is approved, but an approval of
        # this head GitHub lists only now still had its scope go unchecked.
        why = "auto-approve was turned off" if switched_off else "the dashboard's auto-approve choices could not be read"
        return take_back(f"Not approved: {why} while the review scope could not be checked.")

    try:
        current = current_pr()
    except Exception as exc:  # noqa: BLE001 - on a retry: unknown, and late approvals taken back
        return read_failed("the pull request", exc)
    if dismissed is not None and not (isinstance(current, dict)
                                      and all(isinstance(current.get(key) or {}, dict) for key in ("head", "base"))
                                      and _count(current.get("changed_files")) is not None
                                      and isinstance(current.get("state"), str)
                                      and isinstance(current.get("draft"), bool)):
        # A retry's answer that is not the pull request's shape is unknown: the checks below need
        # its state, draft flag and changed-file count (against GitHub's 3,000-file cap).
        return scope_unknown("GitHub's answer for the pull request was malformed")
    if dismissed is not None and not _head(current):
        # A retry's answer without a head is unknown, not a moved head.
        return scope_unknown("GitHub's answer named no head commit")
    moved = _head(current) != head_sha or current.get("state") not in (None, "open")
    if reasons:
        # A failing head takes back every approval the approver gave on the PR,
        # whatever the switch says now: an approval stands only for a head that passed.
        if moved:
            return ""
        mine = _mine_approved(list_reviews(gh_bin, token, repo, number, **kwargs), login)
        message = f"Review of Legends: {head_sha[:12]} did not pass ({'; '.join(reasons)})."
        count, failures = _dismiss_all(gh_bin, token, repo, number, mine, message, on_failure, **kwargs)
        if count:
            log(f"{prefix}: dismissed {count} approval(s) by {login}: {head_sha[:12]} did not pass")
        if failures:
            log(f"{prefix}: WARNING could not dismiss an approval by {login}: {failures[0]}")
            return (f"An earlier approval by {login} could not be dismissed ({failures[0]}); "
                    "dismiss it by hand, this head did not pass.")
        return f"Dismissed {count} earlier approval(s) by {login}: this head did not pass." if count else ""
    if settings["source"] == "unreadable":
        # The dashboard may have switched this repository off; unknown is not on.
        log(f"{prefix}: not approved: the dashboard's auto-approve choices could not be read")
        return "Not approved: the dashboard's auto-approve choices could not be read."
    if pr_author and pr_author.lower() == login.lower():
        return refuse(f"Not approved: {login} (the approver account) opened this pull request.")
    if moved:
        return refuse("Not approved: the pull request moved on since this review (new head, closed or merged).")
    if not _base(current):
        # GitHub's answer names no base branch: unknown, not a retarget.
        return scope_unknown("GitHub did not name the pull request's base branch")
    if _base(current) != base_ref:
        return take_back(f"Not approved: the pull request now targets {_base(current)}, not the reviewed {base_ref}.")
    if current.get("draft") is True:
        return refuse("Not approved: the pull request is a draft.")
    # The base and its scope come before the file list: a scope that cannot be read yet costs
    # no listing of every changed file on each try.
    current_base = str((current.get("base") or {}).get("sha") or "")
    if scope_holds is not None and not current_base:
        # Unknown, not moved: taken back, and read again on the next try.
        return scope_unknown("GitHub did not name the pull request's base commit")
    # scope_base "" (the review's pull request named no base commit): the scope it used is read
    # at the base named now, like a moved one.
    if scope_holds is not None and current_base != scope_base:
        try:
            holds = scope_holds(current_base)
        except Exception as exc:  # noqa: BLE001 - unknown: tried again, then taken as changed
            log(f"{prefix}: WARNING the review scope at {current_base[:12]} could not be read ({_failure(exc)})")
            return scope_unknown(f"the repository's review scope at the new base {current_base[:12]} could not be "
                                 f"read ({_failure(exc)})", is_rate_limited(exc))
        if not holds:
            return take_back("Not approved: the pull request's base moved since this review, and the "
                             "repository's review scope there is not the one this review used.")
    # GitHub lists at most 3000 files of a pull request: a list shorter than
    # its count was not reviewed whole.
    changed = _count(current.get("changed_files"))
    if changed is not None and (files_total is None or changed > files_total):
        return refuse(f"Not approved: the review read {files_total or 0} of the {changed} changed files GitHub counts.")
    # The same head can carry another diff (a stacked parent landed in the base).
    try:
        diff_now = diff_identity(current_files())  # a listing that cannot be fingerprinted is unread too
    except Exception as exc:  # noqa: BLE001 - on a retry: unknown, and late approvals taken back
        return read_failed("the changed files", exc)
    if diff_now != reviewed_diff:
        return take_back("Not approved: the pull request's diff changed since this review (its base moved).")
    # After what takes an earlier approval back: that does not wait for this answer.
    try:
        reviewer = str(reviewer_login() or "")
    except Exception as exc:  # noqa: BLE001 - on a retry: unknown, and late approvals taken back
        return read_failed("the posting account", exc)
    if reviewer and reviewer.lower() == login.lower():
        return refuse(f"Not approved: the approver key belongs to {login}, the account that posts the reviews.")
    # Only where GitHub itself drops the approval on the next push, in every
    # branch a retarget could carry it to (approval_gate: the repository's
    # rulesets and classic protection, read with the review account's token).
    try:
        problem = approval_gate()
    except Exception as exc:  # noqa: BLE001 - on a retry: unknown, and late approvals taken back
        return read_failed("the approval gate", exc)
    if problem:
        return refuse(f"Not approved: {problem}.")

    if any(standing(review) for review in _mine_approved(list_reviews(gh_bin, token, repo, number, **kwargs), login)):
        return f"Already approved by {login} at {head_sha[:12]}."
    if dismissed is not None:
        # The first try's key still takes approvals back, but a new approval needs the key the
        # operator has configured now: removed or replaced during the wait, nothing is posted.
        configured, _ = _usable_token(config, config_dir, prefix, log)
        if configured != token:
            return refuse("Not approved: the approver key was removed or replaced during the retries.")
    wrote["approval"] = True
    try:
        posted = approve(gh_bin, token, repo, number, head_sha, approval_body(version, head_sha, dismissed_by), **kwargs)
    except ApproverError as exc:
        if exc.status is not None and exc.status < 500 and exc.status not in (408, 429):
            raise  # refused: nothing was created
        # The outcome is unknown (a timeout, a reset, a 5xx): find the approval if it landed.
        try:
            found = [review for review in _mine_approved(list_reviews(gh_bin, token, repo, number, **kwargs), login)
                     if standing(review)]
        except ApproverError as again:
            on_failure(again)
            log(f"{prefix}: WARNING the approval of {head_sha[:12]} has an unknown outcome "
                f"({_failure(exc)}; listing: {_failure(again)})")
            return (f"The approval of {head_sha[:12]} by {login} has an unknown outcome ({_failure(exc)}); check the "
                    "PR's reviews and dismiss it by hand if it landed.")
        if not found:
            # GitHub may not list it yet: still unknown. A review of the next head
            # dismisses it if it landed (withdraw_stale).
            on_failure(exc)
            log(f"{prefix}: WARNING the approval of {head_sha[:12]} has an unknown outcome ({_failure(exc)}); "
                "not listed yet")
            return (f"The approval of {head_sha[:12]} by {login} has an unknown outcome ({_failure(exc)}); it is not "
                    "listed yet: check the PR's reviews and dismiss it by hand if it landed on a head that moved.")
        posted = found[-1]
    log(f"{prefix}: approved {head_sha[:12]} as {login}")
    # A push, a retarget or a base that moved between the checks above and the
    # POST: the approval must not cover what was not reviewed. When that cannot
    # be confirmed, it is taken back too.
    try:
        after = current_pr()
        why = ""
        if _head(after) != head_sha:
            why = f"the head moved to {_head(after)[:12]}"
        elif _base(after) != base_ref:
            why = f"the pull request now targets {_base(after)}"
        elif diff_identity(current_files()) != reviewed_diff:
            why = "the pull request's diff changed"
    except Exception as exc:  # noqa: BLE001 - unknown is treated as moved
        why = f"the pull request could not be read again ({_failure(exc)})"
    if why:
        posted_id = posted.get("id")
        try:
            if not isinstance(posted_id, int):
                raise ApproverError("GitHub returned no id for the approval")
            dismiss(gh_bin, token, repo, number, posted_id,
                    f"Review of Legends: {why} while {head_sha[:12]} was being approved.", **kwargs)
        except ApproverError as exc:
            on_failure(exc)
            log(f"{prefix}: WARNING approved {head_sha[:12]}, then {why}, and could not withdraw it ({_failure(exc)})")
            return (f"Approved {head_sha[:12]} by {login}, then {why}; the approval could not be withdrawn "
                    f"({_failure(exc)}): dismiss it by hand.")
        log(f"{prefix}: withdrew the approval of {head_sha[:12]}: {why}")
        return f"Approval withdrawn: {why} while {head_sha[:12]} was being approved."
    url = str(posted.get("html_url") or "")
    return f"Approved by {login} at {head_sha[:12]}." + (f" {url}" if url else "")
