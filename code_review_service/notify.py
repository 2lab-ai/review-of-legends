"""Telling people about the review of their pull request, on the channel each of them chose.

A *person* is a GitHub login with what is known about them: the channels and
events they want, their addresses, their Slack account. It comes from three
places, the later one first: the config (``notifications.people``), what they
or an admin saved (store table ``notify_people``), and the address they proved
on the dashboard (``contributor_identities``).

``recipients`` finds whom a pull request belongs to. A bot account opens many
of them for somebody, so for a bot author these are the assignees and the
co-authors of its commits, else the people configured for that bot. An address
in a commit is not proof of anything: it only counts when it belongs to a
person known here.

``tell`` puts one row per person, event and channel into the store's outbox;
``Notifier`` sends them from the daemon, each at most once: a row is marked as
being sent before the request, and one whose outcome is unknown is never sent
again. Nothing in here may cost a review.

Standard library only (macOS's stock Python 3.9).
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import stat
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from . import mentions, timing

SETTING = "notifications"
SLACK, GITHUB = "slack", "github"
CHANNELS = (SLACK, GITHUB)
STARTED, DONE, FAILED, TEST = "started", "done", "failed", "test"
#: What a person can choose; a test message is only ever asked for.
EVENTS = (STARTED, DONE, FAILED)
DEFAULT_EVENTS = (DONE, FAILED)

LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")
EMAIL = re.compile(r"[^@\s<>\"',;]{1,64}@[A-Za-z0-9](?:[A-Za-z0-9.-]{0,250})")
SLACK_ID = re.compile(r"[UW][A-Z0-9]{5,20}")
MAX_EMAILS = 5
MAX_RECIPIENTS = 5
_CO_AUTHOR = re.compile(r"^co-authored-by:[^<\n]*<([^<>\s]+)>\s*$", re.IGNORECASE | re.MULTILINE)

NOTICE_MARKER = "<!-- review-of-legends-notice:%s -->"

SLACK_API = "https://slack.com/api/"
HTTP_SECONDS = 10.0
MAX_ATTEMPTS = 5
RETRY_SECONDS = 30.0
#: News older than this is none: a daemon that was off all night does not send yesterday's.
MAX_AGE_SECONDS = 6 * 3600.0
#: How long a Slack account found for an address is taken for that address's.
FOUND_SECONDS = 3600.0


@dataclasses.dataclass(frozen=True)
class Person:
    login: str
    channels: Optional[Tuple[str, ...]] = None  # None: never chosen
    events: Optional[Tuple[str, ...]] = None
    slack_id: str = ""
    emails: Tuple[str, ...] = ()

    def wants(self, event: str) -> bool:
        return event == TEST or event in (DEFAULT_EVENTS if self.events is None else self.events)

    def reached_on(self, slack_ready: bool) -> Tuple[str, ...]:
        """The channels to use: the chosen ones, else Slack for somebody whose account can be found."""
        if self.channels is not None:
            return self.channels
        return (SLACK,) if slack_ready and (self.slack_id or self.emails) else ()


# ------------------------------------------------------------------- settings
def settings(config: Mapping[str, Any]) -> Dict[str, Any]:
    """The checked ``notifications`` block. ValueError names what is wrong with it."""
    block = config.get(SETTING)
    if block is None:
        block = {}
    if not isinstance(block, dict):
        raise ValueError("config.notifications must be an object")
    unknown = sorted(key for key in block if not key.startswith("_") and key not in ("enabled", "slack", "bot_authors", "people"))
    if unknown:
        raise ValueError(f"config.notifications has unknown keys: {', '.join(unknown)}")
    enabled = block.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ValueError("config.notifications.enabled must be true or false")
    slack = block.get("slack") if block.get("slack") is not None else {}
    if not isinstance(slack, dict) or not isinstance(slack.get("token_file", ""), str):
        raise ValueError("config.notifications.slack.token_file must be a path")
    bots = block.get("bot_authors") if block.get("bot_authors") is not None else {}
    if not isinstance(bots, dict) or not all(
            isinstance(logins, list) and all(isinstance(login, str) and LOGIN.fullmatch(login) for login in logins) for logins in bots.values()):
        raise ValueError("config.notifications.bot_authors maps a bot's login to a list of GitHub logins")
    people = block.get("people") if block.get("people") is not None else []
    if not isinstance(people, list):
        raise ValueError("config.notifications.people must be a list")
    return {
        "enabled": enabled,
        "token_file": str(slack.get("token_file") or ""),
        "bot_authors": {str(bot).lower(): list(logins) for bot, logins in bots.items()},
        "people": [_configured(item, number) for number, item in enumerate(people)],
    }


def _configured(item: Any, number: int) -> Dict[str, Any]:
    where = f"config.notifications.people[{number}]"
    if not isinstance(item, dict) or not isinstance(item.get("github"), str) or not LOGIN.fullmatch(item["github"]):
        raise ValueError(f"{where}.github must be a GitHub login")
    try:
        return {"login": item["github"], **check_fields({
            "channels": item.get("channels"), "events": item.get("events"), "slack_id": item.get("slack") or "",
            "emails": item.get("emails") or [],
        })}
    except ValueError as exc:
        raise ValueError(f"{where}: {exc}") from exc


def check_fields(fields: Mapping[str, Any]) -> Dict[str, Any]:
    """The given fields of a person, checked; ValueError says what cannot be saved."""
    checked: Dict[str, Any] = {}
    for key, value in fields.items():
        if key in ("channels", "events"):
            known = CHANNELS if key == "channels" else EVENTS
            if value is None:
                checked[key] = None
            elif isinstance(value, list) and all(isinstance(item, str) and item in known for item in value):
                checked[key] = [item for item in known if item in value]
            else:
                raise ValueError(f"{key} is a list out of: {', '.join(known)}")
        elif key == "slack_id":
            if not isinstance(value, str) or (value and not SLACK_ID.fullmatch(value)):
                raise ValueError("a Slack member id looks like U0123ABCD (Slack profile > Copy member ID)")
            checked[key] = value
        elif key == "emails":
            if not isinstance(value, list) or len(value) > MAX_EMAILS or not all(isinstance(item, str) and EMAIL.fullmatch(item) for item in value):
                raise ValueError(f"emails is a list of up to {MAX_EMAILS} addresses")
            checked[key] = list(dict.fromkeys(item.lower() for item in value))
        else:
            raise ValueError(f"unknown field {key}")
    return checked


def everyone(config: Mapping[str, Any], store: Any) -> Dict[str, Person]:
    """Every person known here, by lower-case login. What is saved in the store replaces the config field by field."""
    found: Dict[str, Dict[str, Any]] = {}
    for item in settings(config)["people"]:
        found[item["login"].lower()] = {key: value for key, value in item.items() if value not in ("", []) or key == "channels"}
    rows = store.notify_people() if store is not None else []
    for row in rows:
        known = found.setdefault(str(row["login"]).lower(), {"login": row["display_login"]})
        for key in ("channels", "events"):
            if row.get(key) is not None:
                known[key] = row[key]
        for key in ("slack_id", "emails"):
            if row.get(key):
                known[key] = row[key]
    for proved in store.verified_addresses() if store is not None else []:
        known = found.setdefault(str(proved["login"]).lower(), {"login": proved["login"]})
        # First: the one address somebody showed to be theirs.
        known["emails"] = list(dict.fromkeys([str(proved["email"]).lower(), *(known.get("emails") or [])]))
    return {login: Person(
        str(item["login"]), None if item.get("channels") is None else tuple(item["channels"]),
        None if item.get("events") is None else tuple(item["events"]), str(item.get("slack_id") or ""), tuple(item.get("emails") or ()),
    ) for login, item in found.items()}


# ----------------------------------------------------------------- recipients
def recipients(
    pr: Mapping[str, Any], known: Mapping[str, Person], bot_authors: Mapping[str, Sequence[str]],
    commit_messages: Callable[[], Iterable[str]],
) -> List[Person]:
    """Whom a pull request belongs to, at most MAX_RECIPIENTS of them; ``commit_messages`` is asked only for a bot's."""
    login, bot = mentions.pr_author(dict(pr))
    if login and not bot:
        return [known.get(login.lower()) or Person(login)]
    assigned = [str(user["login"]) for user in pr.get("assignees") or []
                if isinstance(user, dict) and user.get("login") and not mentions.is_bot_account(user)]
    found = [known.get(name.lower()) or Person(name) for name in assigned]
    owners = {address: person for person in known.values() for address in person.emails}
    for message in commit_messages():
        for address in _CO_AUTHOR.findall(str(message)):
            person = owners.get(address.lower())
            if person is not None:
                found.append(person)
    if not found:
        found = [known.get(name.lower()) or Person(name) for name in bot_authors.get(login.lower(), ())]
    return list({person.login.lower(): person for person in found}.values())[:MAX_RECIPIENTS]


# ---------------------------------------------------------------------- texts
_TEXTS = {
    "ko": {
        STARTED: "리뷰가 시작되었습니다", DONE: "리뷰가 끝났습니다", FAILED: "리뷰를 끝내지 못했습니다", TEST: "알림 시험 메시지입니다",
        "expected": "예상 완료: {until}.", "unknown_end": "예상 완료 시각은 아직 말할 수 없습니다.",
        "none": "지적 사항이 없습니다.", "blocking": "{counts}. P0/P1은 머지 전에 고쳐야 합니다.", "minor": "{counts}. 머지를 막는 지적은 없습니다.",
        "took": "{span} 걸렸습니다", "usual": "보통 {range}", "waited": "시작 전에 {span} 기다렸습니다", "why": "오래 걸린 이유",
        "open": "리뷰 열기", "reason": "이유: {reason}", "again": "대시보드에서 다시 시도하거나 새 커밋을 올리면 다시 리뷰합니다.",
        "change": "알림 바꾸기: PR 댓글에 `@review-of-legends notify`", "works": "이 채널로 리뷰 알림을 보냅니다.",
    },
    "en": {
        STARTED: "Review started", DONE: "Review finished", FAILED: "The review could not be finished", TEST: "This is a test message",
        "expected": "It should be done at {until}.", "unknown_end": "When it will be done cannot be said yet.",
        "none": "No findings.", "blocking": "{counts}. Fix the P0/P1 before you merge.", "minor": "{counts}. Nothing that blocks merging.",
        "took": "It took {span}", "usual": "usually {range}", "waited": "after {span} in the queue", "why": "Why it took that long",
        "open": "Open the review", "reason": "Reason: {reason}", "again": "Retry it on the dashboard, or push a commit: that is reviewed as usual.",
        "change": "Change this: comment `@review-of-legends notify` on a pull request", "works": "Your review notifications arrive here.",
    },
}


def message(event: str, channel: str, language: str, facts: Mapping[str, Any]) -> str:
    """One message in the markup of ``channel``.

    ``facts``: ``repo``, ``number``, ``title``, ``url``, ``review_url``,
    ``counts`` (priority -> number of findings), ``time`` (timing.record),
    ``explained``, ``until`` and ``reason``, each only where it applies.
    """
    say = _TEXTS.get(language, _TEXTS["en"])
    slack = channel == SLACK

    def text(value: Any, limit: int = 600) -> str:
        value = " ".join(str(value or "").split())
        value = value if len(value) <= limit else value[: limit - 1] + "…"
        value = value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        # A title that says @channel, or a link of its own, stays text on both.
        return value.replace("@", "@\u200b") if slack else re.sub(r"([\\`*_\[\]@|])", r"\\\1", value).replace("\\@", "@\u200b")

    def bold(value: str) -> str:
        return f"*{value}*" if slack else f"**{value}**"

    def link(url: Any, label: str) -> str:
        address = str(url or "")
        if not re.fullmatch(r"https?://[^\s<>|()\"]+", address):
            return label
        return f"<{address}|{label}>" if slack else f"[{label}]({address})"

    if event == TEST:
        return f"{bold(say[TEST])}. {say['works']}\n_{say['change']}_"
    name = f"{facts['repo']} #{facts['number']}"
    lines = [f"{bold(say[event])}: " + link(facts.get("url"), text(name) + (f" {text(facts.get('title'), 120)}" if facts.get("title") else ""))]
    measured = facts.get("time") if isinstance(facts.get("time"), dict) else None
    if event == STARTED:
        lines.append(say["expected"].format(until=facts["until"]) if facts.get("until") else say["unknown_end"])
    elif event == FAILED:
        lines += [say["reason"].format(reason=text(facts.get("reason"), 300)), say["again"]]
    else:
        counts = {int(priority): count for priority, count in (facts.get("counts") or {}).items() if count}
        written = ", ".join(f"{counts[priority]} × P{priority}" for priority in sorted(counts))
        lines.append(say["none"] if not counts else say["blocking" if min(counts) <= 1 else "minor"].format(counts=written))
    if measured and event != STARTED:
        usual = measured.get("usual") if isinstance(measured.get("usual"), dict) else None
        part = say["took"].format(span=timing.span(measured["total"], language))
        if usual:
            part += f" ({say['usual'].format(range=timing.spans(usual['low'], usual['high'], language))})"
        if measured.get("queued") is not None and measured["queued"] >= 60:
            part += ", " + say["waited"].format(span=timing.span(measured["queued"], language))
        lines.append(part + ".")
        if event == DONE and facts.get("explained") and measured["total"] >= timing.LONG_SECONDS:
            lines.append(f"{bold(say['why'])}: {text(facts['explained'])}")
    if event == DONE and facts.get("review_url"):
        lines.append(link(facts["review_url"], say["open"]))
    if not slack:
        lines.append(f"\n<sub>{say['change']}</sub>")
    return "\n".join(lines) if slack else "\n".join(line + "  " for line in lines).rstrip()


def tell(
    store: Any, config: Mapping[str, Any], *, event: str, run_id: str, pr: Mapping[str, Any], facts: Mapping[str, Any],
    commit_messages: Callable[[], Iterable[str]], slack_ready: bool,
) -> List[Tuple[str, str]]:
    """Queue ``event`` for everybody the pull request belongs to; ``(login, channel)`` of the new rows."""
    block = settings(config)
    if not block["enabled"] or store is None or not run_id:
        return []
    told = []
    for person in recipients(pr, everyone(config, store), block["bot_authors"], commit_messages):
        if not person.wants(event):
            continue
        row = store.get_pr_author(person.login) or {}
        language = mentions.reply_language(mentions.stored_language(row.get("lang")), dict(config))
        for channel in person.reached_on(slack_ready):
            if store.add_notice(
                    run_id=run_id, login=person.login, event=event, channel=channel, repo=str(facts["repo"]), pr=int(facts["number"]),
                    text=message(event, channel, language, facts)):
                told.append((person.login, channel))
    return told


# --------------------------------------------------------------------- sending
class Refused(Exception):
    """It was not delivered and will not be: the reason is for the dashboard."""


class TryAgain(Exception):
    """It was not delivered; ``seconds`` until it may be tried again."""

    def __init__(self, reason: str, seconds: float = 0.0) -> None:
        super().__init__(reason)
        self.seconds = seconds


class Unknown(Exception):
    """It may have been delivered: not sent again."""


def token_path(config: Mapping[str, Any], config_dir: Path) -> Optional[Path]:
    name = settings(config)["token_file"]
    if not name:
        return None
    path = Path(name).expanduser()
    return path if path.is_absolute() else Path(config_dir) / path


def read_token(path: Optional[Path]) -> str:
    """The Slack bot token; "" when none is set up. Refused for a file that other accounts can read or that holds none."""
    if path is None:
        return ""
    try:
        info = os.stat(str(path))
    except FileNotFoundError:
        return ""
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
        raise Refused("the Slack token file must be a regular file that only its owner can read (chmod 600)")
    token = path.read_text(encoding="utf-8", errors="replace").strip()
    if not re.fullmatch(r"xox[bp]-[A-Za-z0-9-]{10,250}", token):
        raise Refused("the Slack token file does not hold a bot token (xoxb-...)")
    return token


def slack_ready(config: Mapping[str, Any], config_dir: Path) -> bool:
    try:
        return bool(read_token(token_path(config, config_dir)))
    except (Refused, OSError, ValueError):
        return False


class Slack:
    """The two calls this needs of Slack's Web API."""

    def __init__(self, token: str, base: str = SLACK_API) -> None:
        self._token = token
        self._base = base

    def _call(self, method: str, fields: Mapping[str, Any], *, sends: bool) -> Dict[str, Any]:
        request = urllib.request.Request(
            self._base + method, data=urllib.parse.urlencode(fields).encode("utf-8"), method="POST",
            headers={"Authorization": f"Bearer {self._token}", "Content-Type": "application/x-www-form-urlencoded"})
        try:
            with urllib.request.urlopen(request, timeout=HTTP_SECONDS) as response:
                body = json.loads(response.read(1_000_000).decode("utf-8"))
        except urllib.error.HTTPError as exc:
            wait = str(exc.headers.get("Retry-After") or "") if exc.headers else ""
            exc.close()
            if exc.code == 429:
                raise TryAgain("Slack asked to wait", float(wait) if wait.isdigit() else 0.0) from None
            if exc.code >= 500 and sends:
                raise Unknown(f"Slack answered HTTP {exc.code}") from None
            raise TryAgain(f"Slack answered HTTP {exc.code}") from None
        except urllib.error.URLError as exc:
            if sends and isinstance(exc.reason, TimeoutError):
                raise Unknown("Slack did not answer in time") from None
            raise TryAgain(f"Slack could not be reached: {type(exc.reason).__name__}") from None
        except (OSError, ValueError) as exc:  # the answer was lost on the way
            raise (Unknown if sends else TryAgain)(f"Slack's answer could not be read: {type(exc).__name__}") from None
        if not isinstance(body, dict) or not body.get("ok"):
            error = str((body or {}).get("error") or "no reason given") if isinstance(body, dict) else "no answer"
            if error in ("ratelimited", "internal_error", "service_unavailable", "fatal_error", "request_timeout"):
                raise TryAgain(f"Slack: {error}")
            raise Refused(f"Slack: {error}")
        return body

    def find(self, address: str) -> str:
        """The member id behind an address, "" when the workspace has none."""
        try:
            user = self._call("users.lookupByEmail", {"email": address}, sends=False).get("user")
        except Refused as exc:
            if "users_not_found" in str(exc):
                return ""
            raise
        found = str(user.get("id") or "") if isinstance(user, dict) and not user.get("deleted") else ""
        return found if SLACK_ID.fullmatch(found) else ""

    def send(self, member: str, text: str) -> None:
        self._call("chat.postMessage", {"channel": member, "text": text, "unfurl_links": "false", "unfurl_media": "false"}, sends=True)


class Notifier:
    """Sends what is in the outbox. One caller at a time: the daemon's own thread, or ``once`` at its end."""

    def __init__(
        self, config: Callable[[], Mapping[str, Any]], config_dir: Path, store: Callable[[], Any],
        client: Callable[[str], Any], log: Callable[[str], None], slack: Callable[[str], Any] = Slack,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._config, self._config_dir, self._store = config, Path(config_dir), store
        self._client, self._log, self._slack, self._clock = client, log, slack, clock
        self._found: Dict[str, Tuple[str, float]] = {}

    def recover(self) -> None:
        """What was being sent when the last daemon stopped has an unknown outcome."""
        store = self._store()
        if store is not None:
            store.close_interrupted_notices()

    def drain(self, limit: int = 20) -> int:
        """Send what is due; how many rows were handled."""
        store = self._store()
        for handled in range(limit):
            row = store.claim_notice(self._clock(), MAX_AGE_SECONDS) if store is not None else None
            if row is None:
                return handled
            status, error, again = "sent", "", None
            try:
                self._send(row)
            except Refused as exc:
                status, error = "failed", str(exc)
            except Unknown as exc:
                status, error = "unknown", str(exc)
            except TryAgain as exc:
                status, error = "queued", str(exc)
                again = self._clock() + max(exc.seconds, RETRY_SECONDS * 2 ** (int(row["attempts"]) - 1))
                if int(row["attempts"]) >= MAX_ATTEMPTS:
                    status, again = "failed", None
            except Exception as exc:  # noqa: BLE001 - whatever it was, a second try could be a second message
                status, error = "unknown", f"{type(exc).__name__}: {exc}"
            store.finish_notice(int(row["id"]), status, error, again)
            self._log(f"{row['repo']} pr #{row['pr']}: notice '{row['event']}' to {row['login']} on {row['channel']}: {status}"
                      + (f" ({error})" if error else ""))
        return limit

    def _send(self, row: Mapping[str, Any]) -> None:
        if row["channel"] == GITHUB:
            return self._comment(row)
        token = read_token(token_path(self._config(), self._config_dir))
        if not token:
            raise Refused("Slack is not set up: notifications.slack.token_file names no token")
        person = everyone(self._config(), self._store()).get(str(row["login"]).lower())
        slack = self._slack(token)
        member = person.slack_id if person else ""
        for address in person.emails if person and not member else ():
            known, until = self._found.get(address, ("", 0.0))
            member = known if until > self._clock() else slack.find(address)
            if member:
                self._found[address] = (member, self._clock() + FOUND_SECONDS)
                break
        if not member:
            raise Refused("no Slack account is known for this person: link an address on the dashboard or let an admin enter the member id")
        slack.send(member, str(row["text"]))

    def _comment(self, row: Mapping[str, Any]) -> None:
        client = self._client(str(row["repo"]))
        marker = NOTICE_MARKER % str(row["login"]).lower()
        try:
            posted = client.create_issue_comment(int(row["pr"]), f"{marker}\n@{row['login']} {row['text']}")
        except Exception as exc:  # noqa: BLE001 - the client's own errors say whether it may have been posted
            if getattr(exc, "request_sent", True) is False:
                raise TryAgain("GitHub could not be reached") from exc
            if getattr(exc, "status_code", None) in (403, 404, 410, 422):
                raise Refused(f"GitHub refused the comment: HTTP {getattr(exc, 'status_code', None)}") from exc
            raise Unknown(f"GitHub's answer is unknown: {exc}") from exc
        # The one before has done its work: GitHub notified for it, and one is enough to read.
        mine, bot = _comment_id(posted), client.bot_login()
        for comment in client.list_issue_comments(int(row["pr"])):
            author = str((comment.get("user") or {}).get("login") or "")
            if mine and _comment_id(comment) not in (None, mine) and author == bot and str(comment.get("body") or "").startswith(marker):
                client.delete_issue_comment(int(comment["id"]))


def _comment_id(comment: Any) -> Optional[int]:
    number = comment.get("id") if isinstance(comment, dict) else None
    return number if isinstance(number, int) and not isinstance(number, bool) else None


# ------------------------------------------------------------ comment commands
_OFF_WORDS = ("off", "none", "stop")
_START_WORDS = ("start", "started")
_REPLIES = {
    "ko": {
        "channels": {(): "보내지 않음", (SLACK,): "Slack DM", (GITHUB,): "PR 댓글로 멘션", (SLACK, GITHUB): "Slack DM과 PR 댓글 멘션"},
        "events": {STARTED: "시작", DONE: "완료", FAILED: "실패"},
        "now": "내 PR의 리뷰 알림: **{channels}**. 받는 때: {events}.", "saved": "저장했습니다. ",
        "slack_ok": "Slack 계정을 알고 있습니다.",
        "slack_missing": "아직 Slack 계정을 모릅니다. {how}",
        "how_page": "[대시보드]({url})에서 GitHub 계정을 연결하거나, 관리자에게 Slack 멤버 ID 등록을 요청하세요.",
        "how": "관리자에게 Slack 멤버 ID 등록을 요청하세요.",
        "slack_off": "이 서비스에는 아직 Slack이 연결되어 있지 않습니다.",
        "usage": "`{given}`은 알 수 없는 설정이라 아무것도 바꾸지 않았습니다. ",
        "commands": ("- `@review-of-legends notify slack`: 리뷰가 끝나면 Slack DM (`github`: 이 PR에서 멘션, `slack github`: 둘 다)\n"
                     "- `@review-of-legends notify start on`: 리뷰가 시작될 때도 받기 (`start off`: 끄기)\n"
                     "- `@review-of-legends notify off`: 받지 않기"),
        "disabled": "이 서비스에서는 알림이 꺼져 있습니다.",
        "superseded": "더 최근에 남긴 알림 설정이 이미 적용되어 있어 바꾸지 않았습니다. ",
    },
    "en": {
        "channels": {(): "none", (SLACK,): "Slack direct message", (GITHUB,): "a mention on the pull request",
                     (SLACK, GITHUB): "Slack direct message and a mention on the pull request"},
        "events": {STARTED: "started", DONE: "finished", FAILED: "could not be finished"},
        "now": "Notifications about reviews of your pull requests: **{channels}**. Sent when a review is: {events}.", "saved": "Saved. ",
        "slack_ok": "Your Slack account is known.",
        "slack_missing": "Your Slack account is not known yet. {how}",
        "how_page": "Link your GitHub account on the [dashboard]({url}), or ask an admin to enter your Slack member ID.",
        "how": "Ask an admin to enter your Slack member ID.",
        "slack_off": "Slack is not connected to this service yet.",
        "usage": "`{given}` is no setting I know, so nothing changed. ",
        "commands": ("- `@review-of-legends notify slack`: a Slack message when a review is done (`github`: a mention on the pull request, "
                     "`slack github`: both)\n"
                     "- `@review-of-legends notify start on`: also when a review starts (`start off` undoes it)\n"
                     "- `@review-of-legends notify off`: nothing"),
        "disabled": "Notifications are switched off in this service.",
        "superseded": "Nothing changed: a newer notification setting of yours already applies. ",
    },
}


def parse(value: str, events: Sequence[str]) -> Optional[Dict[str, Any]]:
    """The fields ``notify <value>`` changes: {} for nothing after the word, None when it says something else."""
    said = [word.strip(",.") for word in value.lower().replace("+", " ").split()]
    if not said:
        return {}
    if len(said) == 1 and said[0] in _OFF_WORDS:
        return {"channels": []}
    if said[0] in _START_WORDS and len(said) == 2 and said[1] in ("on", "off"):
        kept = [event for event in events if event != STARTED]
        return {"events": check_fields({"events": kept + ([STARTED] if said[1] == "on" else [])})["events"]}
    if all(word in CHANNELS for word in said):
        return check_fields({"channels": said})
    return None


def answer(store: Any, config: Mapping[str, Any], repo: str, request: Any, ready: bool) -> str:
    """Do what ``@review-of-legends notify ...`` asks and say what applies now. A store error propagates."""
    row = store.get_pr_author(request.login) or {}
    language = mentions.reply_language(mentions.stored_language(row.get("lang")), dict(config))
    say = _REPLIES[language]
    if not settings(config)["enabled"]:
        return mentions.reply(request, say["disabled"])
    login = request.login.lower()
    person = everyone(config, store).get(login) or Person(request.login)
    fields = parse(request.command.value, DEFAULT_EVENTS if person.events is None else person.events)
    lead = ""
    if fields is None:
        lead = say["usage"].format(given=" ".join(request.command.value.replace("`", "'").split())[:80])
    elif fields:
        applied = store.set_notify_person(
            request.login, fields, updated_by=f"github:{request.login}", source_at=request.updated or None,
            source_key=mentions.source_key(repo, request))
        lead = say["saved"] if applied else say["superseded"]
        person = everyone(config, store).get(login) or person
    return mentions.reply(request, "\n".join([
        lead + describe(person, language, ready, dashboard_url(config)), "", say["commands"]]))


def describe(person: Person, language: str, ready: bool, url: str = "") -> str:
    """What applies to a person, and whether Slack can reach them."""
    say = _REPLIES.get(language, _REPLIES["en"])
    channels = person.reached_on(ready)
    chosen = DEFAULT_EVENTS if person.events is None else person.events
    text = say["now"].format(channels=say["channels"][tuple(channel for channel in CHANNELS if channel in channels)],
                             events=", ".join(say["events"][event] for event in EVENTS if event in chosen))
    if SLACK in channels or not channels:
        if not ready:
            text += " " + say["slack_off"] if SLACK in channels else ""
        elif person.slack_id or person.emails:
            text += " " + say["slack_ok"]
        else:
            text += " " + say["slack_missing"].format(how=say["how_page"].format(url=f"{url}/#notifications") if url else say["how"])
    return text


def dashboard_url(config: Mapping[str, Any]) -> str:
    block = config.get("dashboard")
    url = str(block.get("public_url") or "").rstrip("/") if isinstance(block, dict) else ""
    return url if re.fullmatch(r"https://[A-Za-z0-9.:-]+(?:/[\w./-]*)?", url) else ""
