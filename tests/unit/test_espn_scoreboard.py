"""The scoreboard reader falls back to ESPN's second host (nba/utils/espn_scoreboard.py).

The hosts are tried in order: an HTTP error, a timeout or an answer that is not a JSON object
moves the reader on to the next host, and the last error is raised when every host fails.
"""

import json
import urllib.error

import pytest

from nba.utils import espn_scoreboard as es

DOC = {"events": [{"shortName": "MEM @ DET", "date": "2026-12-03T00:00Z"}]}


def unavailable(address: str) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(address, 503, "Service Unavailable", None, None)


class Net:
    def __init__(self, answers):
        self.answers, self.asked = answers, []

    def __call__(self, address, timeout):
        self.asked.append(address)
        answer = self.answers[address.split("/")[2]]
        if isinstance(answer, Exception):
            raise answer
        return answer


def test_the_addresses():
    assert es.HOSTS == ("site.api.espn.com", "site.web.api.espn.com")
    assert es.url("site.api.espn.com", "20261202") == (
        "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates=20261202"
    )
    assert es.url("site.web.api.espn.com").endswith("/nba/scoreboard")


def test_the_first_host_answers_and_the_second_is_not_asked():
    net = Net({"site.api.espn.com": json.dumps(DOC).encode()})
    assert es.scoreboard("2026-12-02", get=net) == DOC
    assert net.asked == [es.url("site.api.espn.com", "20261202")]


def test_a_failing_first_host_falls_back_to_the_second():
    net = Net(
        {
            "site.api.espn.com": unavailable("x"),
            "site.web.api.espn.com": json.dumps(DOC).encode(),
        }
    )
    assert es.scoreboard("20261202", get=net) == DOC
    assert [a.split("/")[2] for a in net.asked] == list(es.HOSTS)


def test_an_error_page_is_not_a_scoreboard():
    """A host that answers 200 with an HTML error page is treated as failed."""
    net = Net(
        {
            "site.api.espn.com": b"<HTML><HEAD><TITLE>Service Unavailable</TITLE>",
            "site.web.api.espn.com": json.dumps(DOC).encode(),
        }
    )
    assert es.scoreboard("20261202", get=net) == DOC


def test_a_day_without_games_is_an_answer():
    net = Net({"site.api.espn.com": b'{"events": []}'})
    assert es.scoreboard("20261225", get=net) == {"events": []}
    assert len(net.asked) == 1


def test_every_host_failing_raises_the_last_error():
    net = Net(
        {"site.api.espn.com": unavailable("a"), "site.web.api.espn.com": TimeoutError("slow")}
    )
    with pytest.raises(TimeoutError):
        es.scoreboard("20261202", get=net)
    with pytest.raises(urllib.error.HTTPError):
        es.scoreboard(
            "20261202",
            get=Net({h: unavailable(h) for h in es.HOSTS}),
        )


def test_the_limit_is_sent_when_asked():
    net = Net({"site.api.espn.com": b'{"events": []}'})
    es.scoreboard("20261201", get=net, limit=50)
    es.scoreboard(None, get=net, limit=50)
    assert net.asked[0].endswith("/scoreboard?dates=20261201&limit=50")
    assert net.asked[1].endswith("/scoreboard?limit=50")


def test_a_games_summary_falls_back_the_same_way():
    """The first host fails and the second serves the summary of event 401910068."""
    box = {"boxscore": {"players": [{}, {}]}}
    net = Net(
        {"site.api.espn.com": unavailable("x"), "site.web.api.espn.com": json.dumps(box).encode()}
    )
    assert es.summary("401910068", get=net) == box
    assert net.asked == [
        "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary?event=401910068",
        "https://site.web.api.espn.com/apis/site/v2/sports/basketball/nba/summary?event=401910068",
    ]
    with pytest.raises(urllib.error.HTTPError):
        es.summary("401910068", get=Net({h: unavailable(h) for h in es.HOSTS}))
