"""The AI-clip prompt card opens collapsed and is sometimes drawn late: keep expanding until the button shows."""
import asyncio

from gvids import session


class Loc:
    def __init__(self, page, name):
        self.page, self.name = page, name

    async def count(self):
        return int(self.page.shown(self.name))

    @property
    def first(self):
        return self

    async def is_visible(self):
        return self.page.shown(self.name)

    async def click(self, timeout=0):
        self.page.clicks += 1
        if self.page.clicks >= self.page.clicks_needed:
            self.page.expanded = True

    async def wait_for(self, timeout=0):
        if not self.page.shown(self.name):
            raise TimeoutError("not shown")


class Page:
    def __init__(self, drawn_after, clicks_needed):
        self.ticks, self.drawn_after, self.clicks_needed = 0, drawn_after, clicks_needed
        self.clicks, self.expanded = 0, False

    def shown(self, name):
        if name == "expand":
            return self.ticks >= self.drawn_after and not self.expanded
        return self.expanded

    def get_by_role(self, role, name=None):
        return Loc(self, "expand" if "xpand" in str(getattr(name, "pattern", name)) else "add")

    async def wait_for_timeout(self, ms):
        self.ticks += 1


def run(page, wait_s=5):
    clock = iter(range(0, 10_000))
    session.time.time, real = (lambda: next(clock) * 0.5), session.time.time
    try:
        asyncio.run(session._open_prompt_card(page, Loc(page, "add"), wait_s=wait_s))
    finally:
        session.time.time = real


def test_a_card_drawn_late_is_still_expanded():
    p = Page(drawn_after=12, clicks_needed=1)  # Expand shows only after ~6 s
    run(p, wait_s=30)
    assert p.expanded and p.clicks == 1


def test_a_swallowed_click_is_tried_again():
    p = Page(drawn_after=0, clicks_needed=2)
    run(p, wait_s=30)
    assert p.expanded and p.clicks == 2


def test_no_card_at_all_raises_for_the_drift_report():
    p = Page(drawn_after=10**6, clicks_needed=1)
    try:
        run(p, wait_s=3)
    except TimeoutError:
        return
    raise AssertionError("should have raised")
