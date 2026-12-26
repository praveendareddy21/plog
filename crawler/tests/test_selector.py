"""AI selection, using the real SDK against a fake Claude API."""

import json

import anthropic
import pytest
import pytest_asyncio
from aiohttp import web

from test_crawl import crawl, db, paths, resource, site  # noqa: F401
from webcrawler.selector import Selector
from webcrawler.selector_types import Candidate, RequestLimitReached, SelectionFailed


class FakeClaude:
    """Answers each URL with ``rule(entry)``; None leaves it out."""

    def __init__(self):
        self.requests = []
        self.rule = lambda entry: "store"
        self.stop_reason = "end_turn"
        self.status = 200
        self.raw = None

    async def handle(self, request):
        body = await request.json()
        self.requests.append((body, request.headers))
        if self.status != 200:
            error = {"type": "error", "error": {"type": "x", "message": "no"}}
            return web.json_response(error, status=self.status)
        entries = json.loads(body["messages"][0]["content"])
        answers = [
            {"n": e["n"], "action": action, "reason": "because"}
            for e in entries
            if (action := self.rule(e))
        ]
        text = self.raw or json.dumps({"decisions": answers})
        return web.json_response(
            {
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "model": body["model"],
                "content": [{"type": "text", "text": text}],
                "stop_reason": self.stop_reason,
                "stop_sequence": None,
                "usage": {"input_tokens": 100, "output_tokens": 10, "cache_read_input_tokens": 5},
            }
        )

    def asked(self):
        return [e["url"] for b, _ in self.requests for e in json.loads(b["messages"][0]["content"])]

    def selector(self, goal="the docs", **options):
        client = anthropic.AsyncAnthropic(api_key="test", base_url=self.url, max_retries=0)
        return Selector(goal, client=client, **options)


@pytest_asyncio.fixture
async def claude():
    fake = FakeClaude()
    app = web.Application()
    app.router.add_post("/v1/messages", fake.handle)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    fake.url = f"http://127.0.0.1:{runner.addresses[0][1]}"
    yield fake
    await runner.cleanup()


def candidates(count):
    return [Candidate(f"http://e.com/{i}", "page", f"text {i}") for i in range(count)]


async def test_request_shape(claude):
    selector = claude.selector()
    assert [d.action for d in await selector.decide(candidates(2))] == ["store", "store"]
    body, headers = claude.requests[0]
    assert "the docs" in body["system"][0]["text"]
    assert body["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert body["output_config"]["effort"] == "low"
    assert body["output_config"]["format"]["type"] == "json_schema"
    assert body["fallbacks"] == "default"
    assert "server-side-fallback" in headers["anthropic-beta"]
    assert selector.stats["ai_input_tokens"] == 105


async def test_models_without_fallback(claude):
    await claude.selector(model="claude-haiku-5-5").decide(candidates(1))
    assert "fallbacks" not in claude.requests[0][0]


async def test_unanswered_urls_are_asked_again_then_stored(claude):
    claude.rule = lambda e: None if e["url"].endswith("/3") else "skip"
    decisions = await claude.selector().decide(candidates(5))
    assert [d.action for d in decisions] == ["skip"] * 3 + ["store", "skip"]
    assert [d.final for d in decisions] == [True] * 3 + [False, True]
    assert len(claude.requests) == 2


@pytest.mark.parametrize("stop, raw", [("refusal", None), ("max_tokens", '{"decisions": [{"n"')])
async def test_unusable_answers_never_skip(claude, stop, raw):
    claude.rule = lambda e: "skip"
    claude.stop_reason, claude.raw = stop, raw
    decisions = await claude.selector().decide(candidates(3))
    assert all(d.action == "store" and not d.final for d in decisions)


async def test_request_limit(claude):
    selector = claude.selector(max_requests=1)
    await selector.decide(candidates(1))
    with pytest.raises(RequestLimitReached):
        await selector.decide(candidates(1))


@pytest.mark.parametrize("status", [400, 401, 404, 500])
async def test_api_errors(claude, status):
    claude.status = status
    with pytest.raises(SelectionFailed):
        await claude.selector().decide(candidates(1))


async def test_missing_credentials(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    client = anthropic.AsyncAnthropic(base_url="http://127.0.0.1:1", max_retries=0)
    with pytest.raises(SelectionFailed):
        await Selector("x", client=client).decide(candidates(1))


def by_path(site, rules):  # noqa: F811
    return lambda e: rules[e["url"].removeprefix(site.url)]


async def test_actions(site, db, claude):  # noqa: F811
    site.pages = {
        "/": '<title>Home</title><a href="/list">Archive</a><a href="/login">Log in</a><img src="/logo" alt="Logo">',
        "/list": '<a href="/doc">Doc</a>',
        "/doc": "wanted",
        "/login": '<a href="/lost">',
        "/logo": b"logo",
    }
    rules = {"/": "skip", "/list": "follow", "/doc": "store", "/login": "skip", "/logo": "skip"}
    claude.rule = by_path(site, rules)
    complete, stats = await crawl(site, db, selector=claude.selector())
    assert complete
    assert await paths(site, db) == {"/", "/list", "/doc"}  # the seed is at least followed
    assert site.hits["/login"] == site.hits["/logo"] == 0
    assert "sha256" not in await resource(site, db, "/list")
    assert await db.blobs.count_documents({}) == 1
    assert (stats["ai_skip"], stats["ai_follow"], stats["ai_store"]) == (2, 2, 1)
    listing = json.loads(claude.requests[1][0]["messages"][0]["content"])
    assert {(e["kind"], e["text"], e["found_on"]) for e in listing} == {
        ("page", "Archive", "Home"), ("page", "Log in", "Home"), ("asset", "Logo", "Home"),
    }  # fmt: skip
    skipped = [d["url"] async for d in db.decisions.find({"action": "skip"})]
    assert site.url + "/login" in skipped

    # Decisions are reused, and "follow" pages are fetched again for their links.
    count = len(claude.requests)
    complete, _ = await crawl(site, db, selector=claude.selector())
    assert complete and len(claude.requests) == count

    # Another goal is decided afresh.
    claude.rule = lambda e: "store"
    await crawl(site, db, selector=claude.selector("everything"))
    assert (await resource(site, db, "/list"))["sha256"]
    assert await paths(site, db) == {"/", "/list", "/doc", "/login", "/logo", "/lost"}


async def test_request_limit_and_failure_are_resumable(site, db, claude):  # noqa: F811
    site.pages = {"/": '<a href="/a">', "/a": '<a href="/b">', "/b": "b"}
    complete, _ = await crawl(site, db, selector=claude.selector(max_requests=1))
    assert not complete

    claude.status = 401
    with pytest.raises(SelectionFailed):
        await crawl(site, db, selector=claude.selector())
    assert (await db.crawls.find_one())["status"] == "unfinished"

    claude.status = 200
    complete, _ = await crawl(site, db, selector=claude.selector())
    assert complete and await paths(site, db) == {"/", "/a", "/b"}
    assert await db.crawls.count_documents({}) == 1
    assert claude.asked().count(site.url + "/") == 1


async def test_redirect_target_inherits_decision(site, db, claude):  # noqa: F811
    site.pages = {
        "/": lambda _r: web.Response(status=302, headers={"Location": "/new"}),
        "/new": "x",
    }
    await crawl(site, db, selector=claude.selector())
    assert claude.asked() == [site.url + "/"]
    assert (await resource(site, db, "/new"))["sha256"]


async def test_follow_does_not_disturb_stored_copy(site, db, claude):  # noqa: F811
    site.pages = {"/": "v1"}
    await crawl(site, db)
    before = await resource(site, db, "/")
    site.pages["/"] = "v2"
    claude.rule = lambda e: "follow"
    await crawl(site, db, selector=claude.selector())
    after = await resource(site, db, "/")
    assert (after["sha256"], after["etag"]) == (before["sha256"], before["etag"])
    await crawl(site, db)
    assert (await resource(site, db, "/"))["sha256"] != before["sha256"]
