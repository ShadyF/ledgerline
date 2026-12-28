"""The ntfy topics the deployment notifies (#47), read from APPRISE_URLS.

The page names these topics instead of a fixed one. Only topic names leave
this module: tokens, passwords, hosts and query values in the URLs never do.
apprise parses each URL itself, so the topics match what a send would use.
"""

import logging
import os
from functools import lru_cache

from apprise import Apprise
from apprise.plugins.ntfy import NotifyNtfy

from app import config


def topics() -> list[str]:
    """The ntfy topics across every APPRISE_URLS target, in order, without
    repeats. Empty when no target is set or no target is an ntfy URL."""
    # The env is read per call so tests and restarts see the current value;
    # the parse itself is cached per value, since pages call this per render.
    return list(_topics_for(os.environ.get("APPRISE_URLS", "")))


@lru_cache(maxsize=8)
def _topics_for(raw: str) -> tuple[str, ...]:
    found: list[str] = []

    # apprise logs each parsed URL, token included, at DEBUG and bad topics
    # at WARNING. A page render is not a send, so it stays quiet here.
    logger = logging.getLogger("apprise")
    previous = logger.level
    logger.setLevel(logging.ERROR)
    try:
        # apprise builds the plugin for each URL; a URL it cannot read gives
        # None, and a target of another service has no ntfy topics to name.
        for url in config.split_targets(raw):
            try:
                plugin = Apprise.instantiate(url)
            except Exception:
                continue
            if not isinstance(plugin, NotifyNtfy):
                continue

            # One URL can carry several topics; the same topic on two
            # servers is named once.
            for topic in plugin.topics:
                if topic not in found:
                    found.append(topic)
    finally:
        logger.setLevel(previous)

    return tuple(found)


def summary() -> dict:
    """What the page says about notifications: the target count and the
    ntfy topics. The templates name no topic when the list is empty."""
    return {"targets": len(config.apprise_targets()), "topics": topics()}
