import sys
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, str(Path(__file__).parents[1]))

from slate_bridge.common import Http, Window  # noqa: E402

NEW_YORK = ZoneInfo("America/New_York")
ROOT = Path(__file__).parents[2]


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr("slate_bridge.common.time.sleep", lambda s: None)


@pytest.fixture
def window():
    """21 August to 21 December 2026, in New York."""
    return Window.around(datetime(2026, 9, 21, 15, tzinfo=timezone.utc), NEW_YORK)


@pytest.fixture
def engine():
    """The real engine, from SLATE_BRIDGE_ENGINE or the PATH."""
    from shutil import which

    from slate_bridge import engine as e
    if not which(e.ENGINE):
        pytest.skip("the engine is not built: set SLATE_BRIDGE_ENGINE")
    return e


class FakeHttp(Http):
    """Answers from a table of (method, url prefix) → a function or a value."""

    def __init__(self, routes):
        super().__init__()
        self.routes = routes
        self.calls = []

    def json(self, method, url, **kw):
        self.calls.append((method, url, kw))
        for prefix, answer in self.routes:
            if url.startswith(prefix):
                return answer(url, kw) if callable(answer) else answer
        raise AssertionError(f"nothing answers {url}")
