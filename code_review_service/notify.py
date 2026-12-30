"""Telling people about the review of their pull request, on the channel each of them chose.

A *person* is a GitHub account, known by its number at GitHub. Its login is only
how it is called now: a name that changes hands takes nothing along. Where a
message goes comes from the owner of the service (``notifications.people`` in
the config) or from the address the account's holder proved on the dashboard
(``contributor_identities``); nobody else can say it. What a person chooses,
channels and events, is theirs alone: in the config as a default, saved in the
store (``notify_people``) with a comment or on the dashboard.

``recipients`` finds whom a pull request belongs to. A bot account opens many
of them for somebody, so for a bot author these are the assignees and the
co-authors of the commits under review, else the people configured for that
bot. An address in a commit is not proof of anything: it only counts when it
belongs to a person known here.

``tell`` puts one row per person, event and channel into the store's outbox and
does no network call; ``Notifier`` sends them, each at most once: a row is
marked as being sent before the request, and one whose outcome is unknown is
never sent again. Right before, everything is asked again: whether it is still
wanted, whether a newer message has taken its place, what the account is called
now, and for a Slack message whether GitHub lets this very account read the
repository.
Nothing in here may cost a review.

Standard library only (macOS's stock Python 3.9).
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import http.client
import json
import os
import re
import socket
import stat
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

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
MAX_CO_AUTHORS = 50
_CO_AUTHOR = re.compile(r"<([^<>\s]+)>[ \t]*$", re.MULTILINE)

SLACK_API = "https://slack.com/api/"
HTTP_SECONDS = 20.0
#: Opens the comment that mentions one person; an older one of the same person is replaced.
NOTICE_MARKER = "<!-- review-of-legends-notice %s -->"
MAX_ATTEMPTS = 5
RETRY_SECONDS = 60.0
#: How long to wait after GitHub refused a comment for its rate limit and did not say until when.
GITHUB_LIMIT_SECONDS = 180.0
#: Mentions written in one round: the reviews write with the same account.
MENTIONS_PER_ROUND = 3
#: News older than this is none: a daemon that was off all night does not send yesterday's.
MAX_AGE_SECONDS = 6 * 3600.0
#: How long a Slack account found for an address is taken for that address's.
FOUND_SECONDS = 3600.0
#: A person gets at most one test message in this many seconds.
TEST_PAUSE_SECONDS = 60.0


@dataclasses.dataclass(frozen=True)
class Person:
    user_id: int  #: the account's number at GitHub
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
    checked = [_configured(item, number) for number, item in enumerate(people)]
    listed = {person["login"].lower() for person in checked}
    missing = sorted({login for logins in bots.values() for login in logins if login.lower() not in listed})
    if missing:
        raise ValueError(f"config.notifications.bot_authors names {', '.join(missing)}: list them in people, with the number of their account")
    return {
        "enabled": enabled,
        "token_file": str(slack.get("token_file") or ""),
        "bot_authors": {str(bot).lower(): [person["user_id"] for person in checked if person["login"].lower() in {login.lower() for login in logins}]
                        for bot, logins in bots.items()},
        "people": checked,
    }


def _configured(item: Any, number: int) -> Dict[str, Any]:
    where = f"config.notifications.people[{number}]"
    if not isinstance(item, dict) or not isinstance(item.get("github"), str) or not LOGIN.fullmatch(item["github"]):
        raise ValueError(f"{where}.github must be a GitHub login")
    if account_number(item.get("id")) == 0:
        raise ValueError(f"{where}.id must be the number of the account {item['github']}: gh api users/{item['github']} --jq .id")
    try:
        return {"login": item["github"], "user_id": item["id"], **check_fields({
            "channels": item.get("channels"), "events": item.get("events"), "slack_id": item.get("slack") or "",
            "emails": item.get("emails") or [],
        })}
    except ValueError as exc:
        raise ValueError(f"{where}: {exc}") from exc


def account_number(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def check_fields(fields: Mapping[str, Any]) -> Dict[str, Any]:
    """The given fields of a person, checked; ValueError says what is wrong with them."""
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


def check_choice(fields: Mapping[str, Any]) -> Dict[str, Any]:
    """What a person may change themselves: ``channels`` and ``events``."""
    unknown = sorted(set(fields) - {"channels", "events"})
    if unknown:
        raise ValueError(f"only channels and events can be changed here, not {', '.join(unknown)}")
    if not fields:
        raise ValueError("nothing to save")
    return check_fields(fields)


def everyone(config: Mapping[str, Any], store: Any) -> Dict[int, Person]:
    """Every person known here, by account number. What a person chose replaces the config field by field."""
    found: Dict[int, Dict[str, Any]] = {item["user_id"]: dict(item) for item in settings(config)["people"]}
    for proved in store.verified_addresses() if store is not None else []:
        known = found.setdefault(int(proved["user_id"]), {"emails": []})
        # First: the one address somebody showed to be theirs.
        known.update(login=proved["login"], emails=list(dict.fromkeys([str(proved["email"]).lower(), *known["emails"]])))
    for row in store.notify_people() if store is not None else []:
        known = found.setdefault(int(row["user_id"]), {"login": row["login"], "emails": []})
        known.update({key: row[key] for key in ("channels", "events") if row.get(key) is not None})
    return {user_id: Person(
        user_id, str(item["login"]), None if item.get("channels") is None else tuple(item["channels"]),
        None if item.get("events") is None else tuple(item["events"]), str(item.get("slack_id") or ""), tuple(item["emails"]),
    ) for user_id, item in found.items()}


# ----------------------------------------------------------------- recipients
def co_authors(trailers: str) -> Tuple[str, ...]:
    """The addresses in these values of ``Co-Authored-By`` trailers, one a line."""
    return tuple(dict.fromkeys(address.lower() for address in _CO_AUTHOR.findall(trailers)))[:MAX_CO_AUTHORS]


def recipients(
    pr: Mapping[str, Any], known: Mapping[int, Person], bot_authors: Mapping[str, Sequence[int]], addresses: Sequence[str] = (),
) -> List[Person]:
    """Whom a pull request belongs to, at most MAX_RECIPIENTS; ``addresses`` are the co-authors of a bot's commits."""
    def named(user: Mapping[str, Any]) -> Person:
        number = account_number(user.get("id"))
        return dataclasses.replace(known.get(number) or Person(number, ""), login=str(user["login"]))  # as it is called now

    login, bot = mentions.pr_author(dict(pr))
    if login and not bot:
        found = [named(pr["user"])]
    else:
        found = [named(user) for user in pr.get("assignees") or []
                 if isinstance(user, dict) and user.get("login") and not mentions.is_bot_account(user)]
        owners = {address: person for person in known.values() for address in person.emails}
        found += [owners[address] for address in addresses if address in owners]
        found = found or [known[number] for number in bot_authors.get(login.lower(), ())]
    first: Dict[int, Person] = {}
    for person in found:
        if person.user_id:  # without a number nobody can tell later whether it is the same account
            first.setdefault(person.user_id, person)
    return list(first.values())[:MAX_RECIPIENTS]


# ---------------------------------------------------------------------- texts
#: Why a review was given up on, by its stage. Never the error's own text: that can hold paths, commands and a runner's output.
_STAGES = {
    "ko": {
        "fetch": "GitHub에서 변경을 가져오지 못했습니다.", "report": "오케스트레이터가 리포트를 제출하지 못했습니다.",
        "quorum": "충분한 수의 리뷰어가 끝내지 못했습니다.", "required": "필수 리뷰어가 끝내지 못했습니다.",
        "posting": "GitHub가 리뷰를 받지 않았습니다.",
        "unconfirmed": "GitHub가 리뷰를 받았는지 확인되지 않았습니다. PR을 확인하세요. 리뷰가 없다면 새 커밋을 올리면 됩니다.",
        "error": "서비스에서 오류가 났습니다.",
    },
    "en": {
        "fetch": "The change could not be fetched from GitHub.", "report": "The orchestrator handed in no report.",
        "quorum": "Too few reviewers finished.", "required": "A required reviewer did not finish.",
        "posting": "GitHub did not take the review.",
        "unconfirmed": "It is not known whether GitHub took the review. Look at the pull request; if there is none, push a commit.",
        "error": "The service ran into an error.",
    },
}
_TEXTS = {
    "ko": {
        STARTED: "리뷰가 시작되었습니다", DONE: "리뷰가 끝났습니다", FAILED: "리뷰를 끝내지 못했습니다", TEST: "알림 시험 메시지입니다",
        "expected": "예상 완료: {until}.", "unknown_end": "예상 완료 시각은 아직 말할 수 없습니다.",
        "none": "지적 사항이 없습니다.", "blocking": "{counts}. 머지 전에 고쳐야 할 지적이 있습니다.", "minor": "{counts}. 머지를 막는 지적은 없습니다.",
        "blocked": "머지 전에 고쳐야 할 지적이 있습니다.", "unranked": "우선순위 없음 {count}건",
        "partial": "일부만 리뷰했습니다. 대상 파일 {total}개 중 {unread}개는 아무도 읽지 않았습니다.",
        "took": "{span} 걸렸습니다", "usual": "보통 {range}", "waited": "시작 전에 {span} 기다렸습니다", "why": "오래 걸린 이유",
        "open": "리뷰 열기", "again": "대시보드에서 다시 시도하거나 새 커밋을 올리면 다시 리뷰합니다.",
        "change": "알림 바꾸기: PR 댓글에 `@review-of-legends notify`", "works": "이 채널로 리뷰 알림을 보냅니다.",
    },
    "en": {
        STARTED: "Review started", DONE: "Review finished", FAILED: "The review could not be finished", TEST: "This is a test message",
        "expected": "It should be done at {until}.", "unknown_end": "When it will be done cannot be said yet.",
        "none": "No findings.", "blocking": "{counts}. Some of it has to be fixed before you merge.", "minor": "{counts}. Nothing that blocks merging.",
        "blocked": "Something has to be fixed before you merge.", "unranked": "{count} without a priority",
        "partial": "Only a part was reviewed: nobody read {unread} of the {total} files it covers.",
        "took": "It took {span}", "usual": "usually {range}", "waited": "after {span} in the queue", "why": "Why it took that long",
        "open": "Open the review", "again": "Retry it on the dashboard, or push a commit: that is reviewed as usual.",
        "change": "Change this: comment `@review-of-legends notify` on a pull request", "works": "Your review notifications arrive here.",
    },
}


def message(event: str, channel: str, language: str, facts: Mapping[str, Any]) -> str:
    """One message in the markup of ``channel``.

    ``facts``: ``repo``, ``number``, ``title``, ``url``, ``review_url``,
    ``counts`` (priority, or None for a finding without one -> how many),
    ``blocking`` (the review stops the merge), ``unread`` of ``files`` that
    nobody opened, ``time`` (timing.record), ``explained``, ``until`` and
    ``stage`` (_STAGES), each only where it applies.
    """
    say = _TEXTS.get(language, _TEXTS["en"])
    slack = channel == SLACK

    def text(value: Any, limit: int = 600) -> str:
        value = " ".join(str(value or "").split())
        value = value if len(value) <= limit else value[: limit - 1] + "…"
        value = value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        if not slack:
            value = re.sub(r"([\\`*_\[\]|])", r"\\\1", value)
        # Somebody else's words: "@channel" calls nobody, and neither an address nor "owner/repo#1" becomes a link.
        return re.sub(r"(@|:(?=//)|\bwww(?=\.)|#(?=\d))", "\\1\u200b", value, flags=re.IGNORECASE)

    def bold(value: str) -> str:
        return f"*{value}*" if slack else f"**{value}**"

    def link(url: Any, label: str) -> str:
        address = str(url or "")
        if not re.fullmatch(r"https?://[^\s<>|()\"]+", address):
            return label
        return f"<{address}|{label}>" if slack else f"[{label}]({address})"

    if event == TEST:
        return f"{bold(say[TEST])}. {say['works']}\n_{say['change']}_"
    name = text(facts["repo"]) + f" #{facts['number']}"
    lines = [f"{bold(say[event])}: " + link(facts.get("url"), name + (f" {text(facts.get('title'), 120)}" if facts.get("title") else ""))]
    measured = facts.get("time") if isinstance(facts.get("time"), dict) else None
    if event == STARTED:
        lines.append(say["expected"].format(until=facts["until"]) if facts.get("until") else say["unknown_end"])
    elif event == FAILED:
        stages = _STAGES.get(language, _STAGES["en"])
        stage = str(facts.get("stage"))
        lines.append(stages.get(stage, stages["error"]) + ("" if stage == "unconfirmed" else " " + say["again"]))
    else:
        counts = {priority: count for priority, count in (facts.get("counts") or {}).items() if count}
        written = ", ".join([f"{counts[priority]} × P{priority}" for priority in sorted(key for key in counts if key is not None)]
                            + ([say["unranked"].format(count=counts[None])] if None in counts else []))
        if facts.get("blocking"):
            lines.append(say["blocking"].format(counts=written) if written else say["blocked"])
        else:
            lines.append(say["minor"].format(counts=written) if written else say["none"])
        if facts.get("unread"):
            lines.append(say["partial"].format(unread=facts["unread"], total=facts.get("files")))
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
    addresses: Sequence[str], slack_ready: bool,
) -> List[Tuple[str, str]]:
    """Queue ``event`` for everybody the pull request belongs to; ``(login, channel)`` of the new rows."""
    block = settings(config)
    if not block["enabled"] or store is None or not run_id:
        return []
    told = []
    for person in recipients(pr, everyone(config, store), block["bot_authors"], addresses):
        if not person.wants(event):
            continue
        row = store.get_pr_author(person.login) or {}
        language = mentions.welcome_language(mentions.stored_language(row.get("lang")), dict(config))
        for channel in person.reached_on(slack_ready):
            if store.add_notice(
                    run_id=run_id, user_id=person.user_id, login=person.login, event=event, channel=channel, repo=str(facts["repo"]),
                    pr=int(facts["number"]), text=message(event, channel, language, facts)):
                told.append((person.login, channel))
    return told


# --------------------------------------------------------------------- sending
class Refused(Exception):
    """It was not delivered and will not be: the reason is for the dashboard."""


class Dropped(Exception):
    """Nobody wants it any more: it is not sent, and that is no failure."""


class TryAgain(Exception):
    """It was not delivered; ``seconds`` until it may be tried again. ``limited``: the whole channel has to wait that long."""

    def __init__(self, reason: str, seconds: float = 0.0, limited: bool = False) -> None:
        super().__init__(reason)
        self.seconds = seconds
        self.limited = limited


class Unknown(Exception):
    """It may have been delivered: not sent again."""


def token_path(config: Mapping[str, Any], config_dir: Path) -> Optional[Path]:
    name = settings(config)["token_file"]
    if not name:
        return None
    path = Path(name).expanduser()
    return path if path.is_absolute() else Path(config_dir) / path


def read_token(path: Optional[Path]) -> str:
    """The Slack bot token; "" when none is set up. Refused for a file that other accounts can read or that holds none.

    And for a link: where it points can change while a UI diff runs, whose
    sandbox is closed for the file it was told of (ui_diff._secret_paths).
    """
    if path is None:
        return ""
    try:
        info = os.lstat(str(path))
    except FileNotFoundError:
        return ""
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
        raise Refused("the Slack token file must be a regular file, no link, that only its owner can read (chmod 600)")
    token = path.read_text(encoding="utf-8", errors="replace").strip()
    if not re.fullmatch(r"xoxb-[A-Za-z0-9-]{10,250}", token):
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
                raise TryAgain("Slack asked to wait", float(wait) if wait.isdigit() else RETRY_SECONDS, limited=True) from None
            if exc.code >= 500 and sends:
                raise Unknown(f"Slack answered HTTP {exc.code}") from None
            raise TryAgain(f"Slack answered HTTP {exc.code}") from None
        except urllib.error.URLError as exc:
            if sends and isinstance(exc.reason, (TimeoutError, socket.timeout)):  # two classes until Python 3.10
                raise Unknown("Slack did not answer in time") from None
            raise TryAgain(f"Slack could not be reached: {type(exc.reason).__name__}") from None
        except (OSError, http.client.HTTPException, ValueError) as exc:  # the answer was lost on the way
            raise (Unknown if sends else TryAgain)(f"Slack's answer could not be read: {type(exc).__name__}") from None
        if not isinstance(body, dict) or not body.get("ok"):
            error = str((body or {}).get("error") or "no reason given") if isinstance(body, dict) else "no answer"
            if error in ("internal_error", "service_unavailable", "fatal_error", "request_timeout", "no answer") and sends:
                raise Unknown(f"Slack: {error}")  # by its own documentation the message may be there
            if error in ("ratelimited", "internal_error", "service_unavailable", "fatal_error", "request_timeout"):
                raise TryAgain(f"Slack: {error}", RETRY_SECONDS, limited=error == "ratelimited")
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
        self._call("chat.postMessage", {
            "channel": member, "text": text, "parse": "none", "unfurl_links": "false", "unfurl_media": "false"}, sends=True)


class Notifier:
    """Sends what is in the outbox: on a thread of the daemon, or at the end of ``once``.

    ``halted()``: nothing new may begin (the service stops, or is paused and has nothing left to finish).
    ``github_rests()``: GitHub refused something for its rate limit a moment ago.
    """

    def __init__(
        self, config: Callable[[], Mapping[str, Any]], config_dir: Path, store: Callable[[], Any],
        client: Callable[[str], Any], log: Callable[[str], None], slack: Callable[[str], Any] = Slack,
        clock: Callable[[], float] = time.time, halted: Callable[[], bool] = lambda: False, github_rests: Callable[[], bool] = lambda: False,
    ) -> None:
        self._config, self._config_dir, self._store = config, Path(config_dir), store
        self._client, self._log, self._slack, self._clock = client, log, slack, clock
        self._halted, self._github_rests = halted, github_rests
        self._rests: Dict[str, float] = {}  # channel -> until when it asked to be left alone
        self._found: Dict[Tuple[str, str], Tuple[str, float]] = {}  # (token, address) -> (member id, until when)
        self._outcomes: List[Tuple[int, str, str, float, bool]] = []  # known here, not in the store yet

    def drain(self, limit: int = 20) -> int:
        """Send what is due; how many rows were handled. An error of the store propagates, and nothing is sent twice for it."""
        store = self._store()
        if store is None:
            return 0
        with store.turn_to_send() as mine:
            if not mine:
                return 0  # another process is at it: the daemon, or a ``once``
            self._write_outcomes(store)
            store.close_interrupted_notices()  # nobody else is sending: whoever began these has stopped
            mentioned = 0
            for handled in range(limit):
                now = self._clock()
                channels = [channel for channel in CHANNELS if self._rests.get(channel, 0.0) <= now]
                if GITHUB in channels and (mentioned >= MENTIONS_PER_ROUND or self._github_rests()):
                    channels.remove(GITHUB)
                row = None if self._halted() else store.claim_notice(now, MAX_AGE_SECONDS, channels)
                if row is None:
                    return handled
                mentioned += row["channel"] == GITHUB
                status, error, due, counts = self._deliver(store, row)
                self._log(f"{row['repo']} pr #{row['pr']}: notice '{row['event']}' to {row['login']} on {row['channel']}: {status}"
                          + (f" ({error})" if error else ""))
                self._outcomes.append((int(row["id"]), status, error, due, counts))
                self._write_outcomes(store)
        return limit

    def _write_outcomes(self, store: Any) -> None:
        while self._outcomes:
            store.finish_notice(*self._outcomes[0])
            self._outcomes.pop(0)

    def _deliver(self, store: Any, row: Mapping[str, Any]) -> Tuple[str, str, float, bool]:
        """Send one; its status, why, when it is due again and whether this counts as a try."""
        try:
            try:
                send = self._prepared(store, row)
            except (Dropped, Refused, TryAgain):
                raise
            except Exception as exc:  # noqa: BLE001 - the store, the config, a lookup: nothing has left yet
                raise TryAgain(f"it could not be prepared: {type(exc).__name__}") from exc
            send()
        except Dropped as exc:
            return "dropped", str(exc), 0.0, True
        except Refused as exc:
            return "failed", str(exc), 0.0, True
        except TryAgain as exc:
            if exc.limited:
                self._rests[str(row["channel"])] = until = self._clock() + exc.seconds
                return "queued", str(exc), until, False
            if int(row["attempts"]) >= MAX_ATTEMPTS:
                return "failed", str(exc), 0.0, True
            return "queued", str(exc), self._clock() + max(exc.seconds, RETRY_SECONDS * 2 ** (int(row["attempts"]) - 1)), True
        except Exception as exc:  # noqa: BLE001 - Unknown, or what nobody thought of: a second try could be a second message
            return "unknown", str(exc) if isinstance(exc, Unknown) else type(exc).__name__, 0.0, True
        return "sent", "", 0.0, True

    def _prepared(self, store: Any, row: Mapping[str, Any]) -> Callable[[], None]:
        """What sends this message, once it is clear that it is still wanted and may be told."""
        config = self._config()
        if not settings(config)["enabled"]:
            raise Dropped("notifications are switched off")
        person = everyone(config, store).get(int(row["user_id"])) or Person(int(row["user_id"]), str(row["login"]))
        if row["event"] != TEST:
            if not person.wants(str(row["event"])) or row["channel"] not in person.reached_on(True):
                raise Dropped("not wanted any more")
            if row["event"] == STARTED and store.run_has_ended(str(row["run_id"])):
                raise Dropped("the review has ended")
            if store.has_newer_result(row):
                raise Dropped("a newer message about this pull request took its place")
        client = self._client(str(row["repo"])) if row["event"] != TEST else None
        if row["channel"] == GITHUB:
            login = self._asked(lambda: client.login_of(int(row["user_id"])))
            return lambda: self._comment(client, row, login)
        token = read_token(token_path(config, self._config_dir))
        if not token:
            raise Refused("Slack is not set up: notifications.slack.token_file names no token")
        if client is not None and not self._asked(lambda: self._may_read(client, int(row["user_id"]))):
            raise Dropped("this account cannot read the repository")
        slack = self._slack(token)
        member = person.slack_id
        for address in person.emails if not member else ():
            member, until = self._found.get((token, address), ("", 0.0))
            if until <= self._clock():
                member = slack.find(address)
                self._found[(token, address)] = (member, self._clock() + (FOUND_SECONDS if member else 0.0))
            if member:
                break
        if not member:
            raise Refused("no Slack account is known for this person")
        return lambda: slack.send(member, str(row["text"]))

    def _asked(self, ask: Callable[[], Any]) -> Any:
        """What GitHub answers to a question before a message is sent; one it does not want to be asked now counts as no try."""
        try:
            return ask()
        except Exception as exc:  # noqa: BLE001 - any other failure is one of the preparation
            if _limited(exc):
                raise TryAgain("GitHub asked to wait", _github_wait(exc, self._clock()), limited=True) from exc
            raise

    @staticmethod
    def _may_read(client: Any, user_id: int) -> bool:
        """Whether GitHub lets this very account read the repository now. It says "read" of everybody while the repository is
        public, so this holds also when it stopped being public since the message was written."""
        permission, number = client.collaborator(client.login_of(user_id))
        return permission not in (None, "none") and number == user_id

    def _comment(self, client: Any, row: Mapping[str, Any], login: str) -> None:
        marker = NOTICE_MARKER % row["user_id"]
        try:
            posted = client.create_issue_comment(int(row["pr"]), f"{marker}\n@{login} {row['text']}")
        except Exception as exc:  # noqa: BLE001 - the client's own errors say whether it may have been posted
            status = getattr(exc, "status_code", None)
            if getattr(exc, "request_sent", True) is False:
                raise TryAgain("GitHub could not be reached") from exc
            if _limited(exc):
                raise TryAgain("GitHub asked to wait", _github_wait(exc, self._clock()), limited=True) from exc
            if status in (301, 403, 404, 410, 422):
                raise Refused(f"GitHub refused the comment: HTTP {status}") from exc
            raise Unknown("GitHub's answer was lost") from exc
        try:
            self._remove_older(client, int(row["pr"]), marker, _comment_id(posted))
        except Exception as exc:  # noqa: BLE001 - the message is there; an older one beside it does no harm
            self._log(f"{row['repo']} pr #{row['pr']}: WARNING the mention before could not be removed: {type(exc).__name__}")

    @staticmethod
    def _remove_older(client: Any, number: int, marker: str, mine: Optional[int]) -> None:
        """The ones before have done their work. Only older ones: two that arrive at once must not remove each other."""
        bot = client.bot_login()
        for comment in client.list_issue_comments(number) if mine and bot else ():
            author, other = str((comment.get("user") or {}).get("login") or ""), _comment_id(comment)
            if other and other < mine and author == bot and str(comment.get("body") or "").startswith(marker):
                client.delete_issue_comment(other)


def _limited(exc: BaseException) -> bool:
    status = getattr(exc, "status_code", None)
    return status == 429 or (status == 403 and "rate limit" in str(exc).lower())


def _github_wait(exc: BaseException, now: float) -> float:
    """How long GitHub wants to be left alone, from the answer behind the client's error."""
    headers = getattr(exc.__cause__, "headers", None)
    after, reset = (str(headers.get(name) or "") if headers is not None else "" for name in ("Retry-After", "X-RateLimit-Reset"))
    if after.isdigit():
        return max(float(after), 1.0)
    if reset.isdigit() and str(headers.get("X-RateLimit-Remaining")) == "0":
        return max(float(reset) - now, 1.0)
    return GITHUB_LIMIT_SECONDS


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
        "how_page": "[대시보드]({url})에서 GitHub 계정을 연결하세요.",
        "how": "서비스 관리자에게 설정에 추가해 달라고 요청하세요.",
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
        "how_page": "Link your GitHub account on the [dashboard]({url}).",
        "how": "Ask whoever runs this service to add you to its config.",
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
    if not account_number(request.user_id):
        raise ValueError("the comment does not say whose account wrote it")

    def asking() -> Person:
        return everyone(config, store).get(request.user_id) or Person(request.user_id, request.login)

    person = asking()
    fields = parse(request.command.value, DEFAULT_EVENTS if person.events is None else person.events)
    lead = ""
    if fields is None:
        lead = say["usage"].format(given=" ".join(request.command.value.replace("`", "'").split())[:80])
    elif fields:
        applied = store.set_notify_choice(
            request.user_id, request.login, fields, at=_seconds(request.updated), source=mentions.source_key(repo, request))
        lead = say["saved"] if applied else say["superseded"]
        person = asking()
    return mentions.reply(request, "\n".join([
        lead + describe(person, language, ready, dashboard_url(config)), "", say["commands"]]))


def _seconds(stamp: Any) -> Optional[float]:
    """GitHub's time of a comment as seconds, to be ordered with changes made on the dashboard; None when it says none."""
    try:
        return dt.datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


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
