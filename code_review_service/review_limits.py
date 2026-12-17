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


def stacked_pr_advice(
    reasons: Iterable[str], diff_chars: int, max_diff_chars: int, source: str, at_least: bool = False
) -> List[str]:
    """The review body's lines telling the author to split a pull request too large to read in full.

    ``reasons`` are the not-read reasons of the files the review meant to read
    and did not (review_scope.PARTIAL_REASONS; a partial review has one). The
    numbers say which limit was passed: this deployment's ``max_diff_chars``, or
    GitHub's own limit on one file's patch. ``at_least``: a reviewed file's patch
    is shorter than its change (review_scope.patch_incomplete), so ``diff_chars``
    counts only what GitHub sent.
    """
    found = set(reasons)
    causes = []
    if "budget" in found:
        # A file GitHub sent no whole patch for counts only what was sent: the size is a floor.
        at_least_text = "at least " if at_least or found & {"no-patch", "cut-patch"} else ""
        causes.append(
            f"the diff of the files it reviews is {at_least_text}{diff_chars:,} characters and this review reads up to "
            f"{max_diff_chars:,} (`max_diff_chars`, {describe_source(source)})"
        )
    if found & {"no-patch", "cut-patch"}:
        causes.append("GitHub does not send the whole diff of a file this large")
    split = [
        "Split it into **stacked pull requests**: smaller parts, each built on the one before it, "
        "reviewed and merged in order.",
        # Also when GitHub's limit alone cut the review: a part GitHub sends whole is still cut past this one.
        f"Keep each part under {max_diff_chars:,} characters of diff.",
    ]
    if found & {"no-patch", "cut-patch"}:
        split.append("Spread a large file's change over several parts too, so GitHub sends that file's whole "
                     "diff in each part.")
    # A squash commit is not an ancestor of the next part's branch: its diff would hold both parts,
    # and a plain rebase replays the merged part's own commits (which can conflict with the squash).
    # The cutoff is the commit the next part was built on (after an earlier restack, not the merged
    # part's tip at merge time), and GitHub keeps comparing against the old base until it is
    # retargeted. git rebase drops merge commits (a change made only in a merge would be lost), and
    # rebase.updateRefs would move other local branches (a backup) along. The rewritten branch must
    # be pushed before the retarget, or GitHub compares the old commits; the push names its source
    # and destination ref in full (a remote.<name>.push mapping or push.default=matching would send
    # it elsewhere, or others with it), no tags (push.followTags would publish local ones), and
    # leases that same destination at the tip the author rebased from (a fetch during the rebase
    # would move an implicit lease).
    split.append("If a part is squash-merged, move only the next part's own commits onto the updated base "
                 "(`git -c rebase.updateRefs=false rebase --onto <base> <commit the next part was built on> "
                 "<next part>`, for a branch without merge commits; with merges, check that changes made in a "
                 "merge survive), push that branch alone to its own ref with a lease on the tip you rebased "
                 "from (`git push --no-follow-tags --force-with-lease=refs/heads/<next part>:<that tip> "
                 "<remote> refs/heads/<next part>:refs/heads/<next part>`), retarget its pull request to that "
                 "base, and restack the parts after it the same way, so each diff holds only its own change.")
    split.append("Every part then gets a full review.")
    return ["**Too large to review in full:** " + "; ".join(causes) + ".", " ".join(split)]
