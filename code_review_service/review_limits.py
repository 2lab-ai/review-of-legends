"""How much of a pull request's diff one reviewer opens, and what a review says when files stay unread.

No prompt carries a diff: each reviewer, and the orchestrator that calls them,
opens it with a tool (review_tools.Reader). ``max_diff_chars`` bounds what one
of them may open that way, in characters (not lines: a line of minified code
counts as what it is). A larger change is split between several reviewers. The
value comes from config/reviewer.json, and the dashboard's Settings page can
replace it (store key ``review_limits``) without a deploy. The daemon reads the
setting at the start of every review attempt.

A review in which nobody opened some file it covers says so, and, when the
diff is larger than this limit, tells the author to split the change into
stacked pull requests, with the numbers that decided it.

Standard library only: the daemon runs on macOS's stock Python 3.9.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

SETTING = "review_limits"
FIELDS = ("max_diff_chars",)
DEFAULT_MAX_DIFF_CHARS = 180000
# The dashboard's range: below it a review reads almost nothing; above it one
# prompt outgrows the context window of the models reviews run on.
MIN_MAX_DIFF_CHARS = 10000
MAX_MAX_DIFF_CHARS = 2000000

SOURCE_DASHBOARD = "dashboard"
SOURCE_CONFIG = "config"
SOURCE_DEFAULT = "default"


def _config_number(value: Any) -> int:
    """The config's value as a number, as ``int()`` read it before this setting existed
    (``"400000"``, ``"+400_000"``, ``400000.0``); never a boolean."""
    if isinstance(value, bool):
        raise ValueError("config.max_diff_chars must be a whole number of characters")
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("config.max_diff_chars must be a whole number of characters") from None
    if isinstance(value, float) and value != number:
        raise ValueError("config.max_diff_chars must be a whole number of characters")
    return number


def config_max_diff_chars(config: Dict[str, Any]) -> int:
    """The config's limit, or the default when it sets none. ValueError when it
    is set and not a positive whole number: load_config calls this to validate."""
    # An explicit null still fails: only a missing key means the default.
    number = _config_number(config.get("max_diff_chars", DEFAULT_MAX_DIFF_CHARS))
    if number < 1:
        raise ValueError("config.max_diff_chars must be at least 1")
    return number


def validate_stored(value: Any) -> Dict[str, int]:
    """The dashboard's ``review_limits`` value, checked: ``{"max_diff_chars": int}`` in range."""
    if not isinstance(value, dict):
        raise ValueError("review limits must be an object")
    unknown = sorted(str(key) for key in value if key not in FIELDS)
    if unknown:
        raise ValueError("unknown fields: " + ", ".join(unknown))
    if "max_diff_chars" not in value:
        raise ValueError("send max_diff_chars")
    chars = value["max_diff_chars"]
    # bool is an int in Python: true must not read as 1 character.
    if isinstance(chars, bool) or not isinstance(chars, int):
        raise ValueError("max_diff_chars must be a whole number of characters")
    if not MIN_MAX_DIFF_CHARS <= chars <= MAX_MAX_DIFF_CHARS:
        raise ValueError(
            f"max_diff_chars must be from {MIN_MAX_DIFF_CHARS:,} to {MAX_MAX_DIFF_CHARS:,} characters"
        )
    return {"max_diff_chars": chars}


def effective(config: Dict[str, Any], stored: Optional[Dict[str, Any]]) -> Tuple[int, str]:
    """``(max_diff_chars, source)`` for the next review: the dashboard's value, else the config's.

    A stored value that no longer validates (hand-edited, or a range a later
    release narrowed) is ignored, as if unset: the config still bounds the review.
    """
    if stored is not None:
        try:
            return validate_stored(stored)["max_diff_chars"], SOURCE_DASHBOARD
        except ValueError:
            pass
    source = SOURCE_CONFIG if "max_diff_chars" in config else SOURCE_DEFAULT
    return config_max_diff_chars(config), source


def describe_source(source: str) -> str:
    return {
        SOURCE_DASHBOARD: "set on the dashboard",
        SOURCE_CONFIG: "config/reviewer.json",
    }.get(source, "default")


def stacked_pr_advice(diff_chars: int, max_diff_chars: int, source: str, at_least: bool = False) -> List[str]:
    """The review body's lines telling the author to split a pull request too large to read in full.

    None when its diff fits what one reviewer may open: files nobody opened were
    then not left out for their size. ``at_least``: GitHub sent some file's patch
    short, so ``diff_chars`` counts only what it sent.
    """
    if diff_chars <= max_diff_chars and not at_least:
        return []
    # A squash commit is not an ancestor of the next part's branch: its diff would hold both parts,
    # and a plain rebase replays the merged part's own commits. What has to happen is said in words,
    # not as git commands: the safe form of each command depends on the author's own git setup
    # (push mappings, leases, submodules, updateRefs), which a review comment cannot see.
    return [
        f"**Too large to review in full:** the diff of the files it reviews is {'at least ' if at_least else ''}"
        f"{diff_chars:,} characters and one reviewer opens up to {max_diff_chars:,} (`max_diff_chars`, "
        f"{describe_source(source)}).",
        "Split it into **stacked pull requests**: smaller parts, each built on the one before it, "
        f"reviewed and merged in order. Keep each part under {max_diff_chars:,} characters of diff. "
        "If a part is squash-merged, move only the next part's own commits onto the updated base, "
        "leaving out every commit the squash already includes (also ones merged in from the earlier "
        "part); a rebase drops merge commits, so check that changes made in a merge survive. Then "
        "update that pull request's branch, retarget the pull request to that base, and restack the "
        "parts after it the same way, so each diff holds only its own change. Every part then gets a full review.",
    ]
