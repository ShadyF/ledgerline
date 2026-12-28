"""The configured ntfy topics (#47): read from APPRISE_URLS through apprise's
own URL parser, topic names only. Synthetic URLs and tokens; the repo is
public and no ntfy server is contacted (parsing a URL sends nothing)."""

import pytest

from app import ntfy


@pytest.mark.parametrize(
    "urls, expected",
    [
        # A token, a user:password pair, and a ?to= topic: only topics come out.
        ("ntfys://tok-synthetic@ntfy.example.internal/alerts-one", ["alerts-one"]),
        ("ntfy://user:pass-synthetic@ntfy.example.internal/a/b?to=c", ["a", "b", "c"]),
        # A bare ntfy://topic names a topic on the public server.
        ("ntfy://just-a-topic", ["just-a-topic"]),
        # Two targets, one repeated topic: named once, in order.
        (
            "ntfy://one.example.internal/t1, ntfys://two.example.internal/t1/t2",
            ["t1", "t2"],
        ),
        # Non-ntfy targets and unreadable URLs name no topic.
        ("mailto://user:pass-synthetic@mail.example.internal", []),
        ("not-a-url", []),
        ("", []),
    ],
)
def test_topics(monkeypatch, urls, expected):
    # Each case sets one APPRISE_URLS value and reads the topics back.
    monkeypatch.setenv("APPRISE_URLS", urls)
    assert ntfy.topics() == expected


def test_topics_unset(monkeypatch):
    # Unset means no target and no topic.
    monkeypatch.delenv("APPRISE_URLS", raising=False)
    assert ntfy.topics() == []
    assert ntfy.summary() == {"targets": 0, "topics": []}


def test_summary_mixed_targets(monkeypatch):
    # Every target counts; only the ntfy one gives a topic.
    monkeypatch.setenv(
        "APPRISE_URLS",
        "mailto://user:pass-synthetic@mail.example.internal, ntfy://h.example.internal/home",
    )
    assert ntfy.summary() == {"targets": 2, "topics": ["home"]}


def test_topics_follow_a_changed_value(monkeypatch):
    # The cache is keyed by the value, so a new APPRISE_URLS is read at once.
    monkeypatch.setenv("APPRISE_URLS", "ntfy://h.example.internal/first")
    assert ntfy.topics() == ["first"]
    monkeypatch.setenv("APPRISE_URLS", "ntfy://h.example.internal/second")
    assert ntfy.topics() == ["second"]


def test_parsing_logs_no_token(monkeypatch, caplog):
    # A render parses the URLs; apprise must not log the token while it does.
    monkeypatch.setenv("APPRISE_URLS", "ntfys://log-token-synthetic@h.example.internal/quiet")
    caplog.set_level("DEBUG")
    assert ntfy.topics() == ["quiet"]
    assert "log-token-synthetic" not in caplog.text
