"""
ESPN's NBA scoreboard and game summaries, read from whichever of ESPN's hosts answers.

ESPN serves the same documents from two hosts. Every reader of the scoreboard goes through
here: the hosts are tried in order, the first one that returns a JSON object wins, and the
error of the last one is raised when none does. A game's summary (its box score) is read the
same way, so one host being unavailable does not stop a load.
"""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, Optional, Sequence

log = logging.getLogger(__name__)

PATH = "/apis/site/v2/sports/basketball/nba/scoreboard"
SUMMARY_PATH = "/apis/site/v2/sports/basketball/nba/summary"
HOSTS = ("site.api.espn.com", "site.web.api.espn.com")
USER_AGENT = "sport-suite/3.0"


def url(host: str, date_compact: Optional[str] = None) -> str:
    """The scoreboard's address on ``host``; ``date_compact`` is YYYYMMDD, today's when None."""
    return f"https://{host}{PATH}" + (f"?dates={date_compact}" if date_compact else "")


def _get(address: str, timeout: float) -> bytes:  # pragma: no cover - the network
    request = urllib.request.Request(address, headers={"User-Agent": USER_AGENT})  # nosec B310
    with urllib.request.urlopen(request, timeout=timeout) as resp:  # nosec B310
        return resp.read()


def _first_answer(
    what: str,
    address: Callable[[str], str],
    timeout: float,
    hosts: Sequence[str],
    get: Optional[Callable[[str, float], bytes]],
) -> Dict[str, Any]:
    """The first host's JSON object for ``address(host)``; the last host's error when all fail.
    ``get`` reads one address (the network when None)."""
    get = get or _get
    last: Optional[Exception] = None
    for host in hosts:
        try:
            doc = json.loads(get(address(host), timeout))
            if not isinstance(doc, dict):
                raise ValueError(f"{host}: the {what} is not a JSON object")
            if last is not None:
                log.warning(f"ESPN {what} read from {host} after: {last}")
            return doc
        except (urllib.error.URLError, OSError, ValueError) as exc:
            last = exc
            log.warning(f"ESPN {what}: {host} failed: {exc}")
    raise last if last is not None else ValueError(f"no ESPN host to read the {what} from")


def scoreboard(
    date_compact: Optional[str] = None,
    timeout: float = 15,
    hosts: Sequence[str] = HOSTS,
    get: Optional[Callable[[str, float], bytes]] = None,
    limit: Optional[int] = None,
) -> Dict[str, Any]:
    """The scoreboard document for ``date_compact`` (YYYYMMDD; "2026-12-02" is accepted too).
    Tries each host in order and returns the first JSON object; raises the last host's error
    when every host fails. A document without games is a valid answer, not a failure.
    ``limit``: ESPN's own limit parameter, when a caller sends one."""
    day = date_compact.replace("-", "") if date_compact else None
    more = f"{'&' if day else '?'}limit={int(limit)}" if limit else ""
    return _first_answer("scoreboard", lambda host: url(host, day) + more, timeout, hosts, get)


def summary(
    event_id: Any,
    timeout: float = 15,
    hosts: Sequence[str] = HOSTS,
    get: Optional[Callable[[str, float], bytes]] = None,
) -> Dict[str, Any]:
    """One game's summary document (its box score), by ESPN's event id, from the first host
    that answers."""
    return _first_answer(
        "summary",
        lambda host: f"https://{host}{SUMMARY_PATH}?event={event_id}",
        timeout,
        hosts,
        get,
    )
