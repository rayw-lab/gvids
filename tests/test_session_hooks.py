"""Session.ON_ENTER: called after the browser lease is taken and before Chrome starts; a hook that raises
stops the session and the lease is released."""
from __future__ import annotations

import asyncio

import pytest

from gvids import errors, paths, session


def test_a_raising_entry_hook_stops_before_chrome_and_frees_the_lease(monkeypatch):
    paths.profile_dir("a").mkdir(parents=True, exist_ok=True)
    started = []
    monkeypatch.setattr(session, "async_playwright", lambda: started.append(1))
    seen = []

    def hook(s):
        seen.append(s.profile)
        raise errors.usage("no")
    monkeypatch.setattr(session, "ON_ENTER", [hook])
    with pytest.raises(errors.GvidsError):
        asyncio.run(session.Session("a").__aenter__())
    assert seen == ["a"] and started == []
    s = session.Session("a")  # the lease was released: taking it again works at once
    assert s.lease.try_acquire()
    s.lease.release()
