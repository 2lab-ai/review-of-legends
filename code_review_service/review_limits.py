"""How much of a pull request's diff the reviewer agents read, and what a review says past it.

``max_diff_chars`` bounds the diff text every agent prompt carries, in
characters (not lines: a line of minified code counts as what it is). The
value comes from config/reviewer.json, and the dashboard's Settings page can
replace it (store key ``review_limits``) without a deploy. The daemon reads the
setting at the start of every review attempt.

A review that could not read every file it covers — past this limit, or a file
GitHub sends no full patch for — says so, and tells the author to split the
change into stacked pull requests, with the numbers that decided it.

Standard library only: the daemon runs on macOS's stock Python 3.9.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Tuple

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


def _whole_number(value: Any, where: str) -> int:
    # bool is an int in Python: true must not read as 1 character.
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{where} must be a whole number of characters")
    return value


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


def validate_config(config: Dict[str, Any]) -> None:
    """Raise ValueError when ``config.max_diff_chars`` is set and not a positive whole number."""
    if "max_diff_chars" not in config:
        return
    if _config_number(config["max_diff_chars"]) < 1:
        raise ValueError("config.max_diff_chars must be at least 1")


def config_max_diff_chars(config: Dict[str, Any]) -> int:
    """The config's limit (validated at load), or the default when it sets none."""
    try:
        value = _config_number(config.get("max_diff_chars"))
    except ValueError:
        return DEFAULT_MAX_DIFF_CHARS
    return value if value > 0 else DEFAULT_MAX_DIFF_CHARS


def validate_stored(value: Any) -> Dict[str, int]:
    """The dashboard's ``review_limits`` value, checked: ``{"max_diff_chars": int}`` in range."""
    if not isinstance(value, dict):
        raise ValueError("review limits must be an object")
    unknown = sorted(str(key) for key in value if key not in FIELDS)
    if unknown:
        raise ValueError("unknown fields: " + ", ".join(unknown))
    if "max_diff_chars" not in value:
        raise ValueError("send max_diff_chars")
    chars = _whole_number(value["max_diff_chars"], "max_diff_chars")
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


def stacked_pr_advice(
    reasons: Iterable[str], diff_chars: int, max_diff_chars: int, source: str
) -> List[str]:
    """The review body's lines telling the author to split a pull request too large to read in full.

    ``reasons`` are the not-read reasons of the files the review meant to read
    and did not (review_scope.PARTIAL_REASONS); none means no advice. The
    numbers say which limit was passed: this deployment's ``max_diff_chars``, or
    GitHub's own limit on one file's patch.
    """
    found = set(reasons)
    if not found:
        return []
    causes = []
    if "budget" in found:
        # A file GitHub sent no whole patch for counts only what was sent: the size is a floor.
        at_least = "at least " if found & {"no-patch", "cut-patch"} else ""
        causes.append(
            f"the diff of the files it reviews is {at_least}{diff_chars:,} characters and this review reads up to "
            f"{max_diff_chars:,} (`max_diff_chars`, {describe_source(source)})"
        )
    if found & {"no-patch", "cut-patch"}:
        causes.append("GitHub does not send the whole diff of a file this large")
    split = [
        "Split it into **stacked pull requests**: open the first part against the base branch and each "
        "next part against the branch of the part before it, and merge them in order. When a part has "
        "merged, rebase the next part onto the base branch (`git rebase --onto <base> <merged part's "
        "branch>` drops the merged part's commits, which a squash merge needs) and point it at the base "
        "branch before it is reviewed and merged."
    ]
    if "budget" in found:
        split.append(f"Keep each part under {max_diff_chars:,} characters of diff.")
    if found & {"no-patch", "cut-patch"}:
        split.append("Spread a large file's change over several parts too, so GitHub sends that file's whole "
                     "diff in each part.")
    split.append("Every part then gets a full review.")
    return ["**Too large to review in full:** " + "; ".join(causes) + ".", " ".join(split)]
