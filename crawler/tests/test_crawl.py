"""End-to-end tests against a local HTTP server and a real MongoDB."""

import asyncio
import os
import uuid
from collections import Counter

import pytest
import pytest_asyncio
from aiohttp import web
from pymongo import AsyncMongoClient
from pymongo.errors import AutoReconnect, ServerSelectionTimeoutError

from webcrawler import cli, storage as storage_module
from webcrawler.crawler import Crawler, Options
from webcrawler.fetcher import Fetcher
from webcrawler.storage import Storage
from webcrawler.urls import path_key

MONGO = os.environ.get("MONGODB_TEST_URI", "mongodb://localhost:27017")


class Site:
    """A web server whose pages are a dict of path -> body or handler."""

    def __init__(self):
        self.pages = {}
        self.hits = Counter()
        self.headers = {}

    async def handle(self, request):
        path = request.path_qs
        self.hits[path] += 1
        page = self.pages.get(path)
        if page is None:
            return web.Response(status=404)
        if callable(page):
            return page(request)
        kind = "text/html" if isinstance(page, str) else "application/octet-stream"
        body = page.encode() if isinstance(page, str) else page
        response = web.Response(body=body, content_type=kind)
        response.etag = str(hash(body))
        if response.etag in (request.if_none_match or ()):
            return web.Response(status=304)
        return response


@pytest_asyncio.fixture
async def site():
    site = Site()
    app = web.Application()
    app.router.add_route("*", "/{path:.*}", site.handle)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    site.url = f"http://127.0.0.1:{runner.addresses[0][1]}"
    site.port = runner.addresses[0][1]
    yield site
    await runner.cleanup()


@pytest_asyncio.fixture
async def db():
    client = AsyncMongoClient(MONGO, serverSelectionTimeoutMS=2000)
    name = f"webcrawler_test_{uuid.uuid4().hex}"
    try:
        await client.admin.command("ping")
    except ServerSelectionTimeoutError:
        await client.close()
        pytest.skip("MongoDB is not reachable")
    yield client[name]
    await client.drop_database(name)
    await client.close()


async def crawl(
    site, db, path="/", *, fresh=False, prepare=None, fetcher=None, selector=None, **options
):
    storage = Storage(MONGO, db.name)
    try:
        await storage.open()
        seed = site.url + path
        settings = {"delay": 0, "retries": 1, **(fetcher or {})}
        async with Fetcher(seed=seed, user_agent="testbot", **settings) as client:
            crawler = Crawler(seed, storage, client, Options(**options), selector)
            crawler.decision_wait = 0.02
            if prepare:
                prepare(crawler, storage)
            return await crawler.run(fresh=fresh), crawler.stats
    finally:
        await storage.close()


async def paths(site, db):
    return {d["url"].removeprefix(site.url) async for d in db.resources.find()}


async def resource(site, db, path):
    return await db.resources.find_one({"_id": path_key(site.url + path)})


async def test_crawls_and_deduplicates(site, db):
    site.pages = {
        "/": '<a href="/a">a</a><a href="/a#x">a</a><img src="/1.png"><a href="http://other.test/">',
        "/a": '<title>A</title><a href="/">home</a><img src="/2.png"><a href="/missing">',
        "/1.png": b"same bytes",
        "/2.png": b"same bytes",
    }
    complete, stats = await crawl(site, db)
    assert complete
    assert await paths(site, db) == {"/", "/a", "/1.png", "/2.png", "/missing"}
    assert all(count == 1 for count in site.hits.values())
    assert await db.blobs.count_documents({}) == 3
    assert (await resource(site, db, "/a"))["title"] == "A"
    assert (await resource(site, db, "/missing"))["status"] == 404
    assert await db.frontier.count_documents({}) == 0
    assert (await db.crawls.find_one())["status"] == "complete"
    assert stats["urls"] == 5


async def test_depth_still_fetches_assets(site, db):
    site.pages = {
        "/": '<a href="/1">',
        "/1": '<a href="/2"><img src="/i">',
        "/i": b"i",
        "/2": "too deep",
    }
    await crawl(site, db, max_depth=1)
    assert await paths(site, db) == {"/", "/1", "/i"}


async def test_large_body_goes_to_gridfs(site, db, monkeypatch, tmp_path):
    monkeypatch.setattr(storage_module, "INLINE_BYTES", 1000)
    data = os.urandom(3_000_000)
    site.pages = {"/": '<img src="/x"><img src="/y">', "/x": data, "/y": data}
    await crawl(site, db)
    blob = await db.blobs.find_one({"size": len(data)})
    assert "file" in blob and "data" not in blob
    assert await db["files.files"].count_documents({}) == 1
    out = tmp_path / "x"
    args = ["--mongo-uri", MONGO, "--db", db.name, "get", site.url + "/x", "-o", str(out)]
    assert await asyncio.to_thread(cli.main, args) == 0
    assert out.read_bytes() == data


async def test_body_over_limit_is_not_stored(site, db):
    site.pages = {"/": '<img src="/big">', "/big": b"x" * 5000}
    await crawl(site, db, fetcher={"max_bytes": 1000})
    doc = await resource(site, db, "/big")
    assert "larger than" in doc["error"] and "sha256" not in doc


async def test_recrawl_uses_304_and_keeps_history(site, db):
    site.pages = {"/": '<a href="/a">', "/a": '<a href="/b">', "/b": "old"}
    await crawl(site, db)
    old = await resource(site, db, "/b")
    site.pages["/b"] = "new"
    complete, stats = await crawl(site, db)
    # /b is only reachable through the stored links of unchanged pages.
    assert complete and stats["unchanged"] == 2 and stats["changed"] == 1
    new = await resource(site, db, "/b")
    assert [h["sha256"] for h in new["history"]] == [old["sha256"]]
    assert (await db.blobs.find_one({"_id": old["sha256"]}))["data"] == b"old"

    del site.pages["/b"]
    await crawl(site, db)
    gone = await resource(site, db, "/b")
    assert gone["status"] == 404 and gone["sha256"] == new["sha256"]


async def test_limit_then_resume(site, db):
    site.pages = {"/": "".join(f'<a href="/{i}">' for i in range(20))}
    site.pages |= {f"/{i}": f"page {i}" for i in range(20)}
    complete, stats = await crawl(site, db, max_urls=5)
    assert not complete and stats["urls"] == 5
    complete, stats = await crawl(site, db)
    assert complete and stats["urls"] == 16
    assert all(site.hits[p] == 1 for p in site.pages)
    assert (await db.crawls.find_one())["stats"]["urls"] == 21


async def test_mongo_failure_aborts_and_can_be_resumed(site, db):
    site.pages = {"/": '<a href="/a">', "/a": "a"}

    def break_blobs(_crawler, storage):
        async def fail(*_args):
            raise AutoReconnect("gone")

        storage.put_blob = fail

    with pytest.raises(AutoReconnect):
        await crawl(site, db, prepare=break_blobs)
    assert (await db.crawls.find_one())["status"] == "unfinished"
    complete, _ = await crawl(site, db)
    assert complete and await paths(site, db) == {"/", "/a"}


async def test_batch_being_written_when_crawl_ends_is_not_lost(site, db):
    site.pages = {"/": "".join(f'<a href="/{i}">' for i in range(30))}
    site.pages |= {f"/{i}": f"page {i}" for i in range(30)}

    def slow_writes(_crawler, storage):
        storage._flush_seconds = 0.001
        original = storage._flush

        async def flush():
            await original()
            await asyncio.sleep(0.005)

        storage._flush = flush

    complete, _ = await crawl(site, db, prepare=slow_writes)
    assert complete and await db.resources.count_documents({}) == 31


async def test_failed_background_flush_prevents_completion(db):
    storage = Storage(MONGO, db.name)
    await storage.open()
    await storage.start_crawl("http://e.test/", {})
    storage._flush_error = AutoReconnect("gone")
    with pytest.raises(AutoReconnect):
        await storage.end_crawl(complete=True, stats={})
    assert (await db.crawls.find_one())["status"] == "unfinished"
    await storage.close()


async def test_robots_and_sitemap(site, db):
    site.pages = {
        "/robots.txt": lambda _r: web.Response(
            text=f"User-agent: *\nDisallow: /private\nSitemap: {site.url}/map.xml"
        ),
        "/map.xml": lambda _r: web.Response(
            text=f"<urlset><url><loc>{site.url}/hidden</loc></url></urlset>",
            content_type="application/xml",
        ),
        "/": '<a href="/private/x">',
        "/private/x": "secret",
        "/hidden": "found by sitemap",
    }
    await crawl(site, db)
    assert site.hits["/private/x"] == 0 and site.hits["/hidden"] == 1
    assert "robots" in (await resource(site, db, "/private/x"))["error"]


async def test_unavailable_robots_disallows(site, db):
    site.pages = {"/robots.txt": lambda _r: web.Response(status=403), "/": "ok"}
    await crawl(site, db)
    assert site.hits["/"] == 1
    site.pages["/robots.txt"] = lambda _r: web.Response(status=500)
    await crawl(site, db)
    assert site.hits["/"] == 1


async def test_redirects(site, db):
    def to(target):
        return lambda _r: web.Response(status=302, headers={"Location": target})

    site.pages = {
        "/": '<a href="/go"><a href="/loop"><a href="/out">',
        "/go": to("/end"),
        "/end": "end",
        "/loop": to("/loop"),
        "/out": to("http://other.test/"),
    }
    complete, _ = await crawl(site, db)
    assert complete
    assert await paths(site, db) == {"/", "/go", "/end", "/loop", "/out"}
    assert (await resource(site, db, "/go"))["redirect_to"] == site.url + "/end"


async def test_retries(site, db):
    def flaky(_request):
        if site.hits["/"] == 1:
            return web.Response(status=503, headers={"Retry-After": "0"})
        return web.Response(text="ok")

    site.pages = {"/": flaky}
    await crawl(site, db)
    assert site.hits["/"] == 2
    assert (await resource(site, db, "/"))["status"] == 200


async def test_external_assets_and_private_addresses(site, db):
    # "localhost" is another host than 127.0.0.1, and not a public one.
    external = f"http://localhost:{site.port}/x.png"
    site.pages = {"/": f'<img src="{external}">', "/x.png": b"x"}
    await crawl(site, db)
    assert await db.resources.count_documents({}) == 1

    await crawl(site, db, external_assets=True)
    assert site.hits["/x.png"] == 0
    assert "non-public" in (await db.resources.find_one({"url": external}))["error"]

    await crawl(site, db, external_assets=True, fetcher={"allow_private": True})
    assert site.hits["/x.png"] == 1


async def test_odd_header_bytes_and_charset(site, db):
    site.pages = {
        "/": lambda _r: web.Response(
            body=b"<title>x</title>",
            headers={"X-Odd": "caf\udce9", "Content-Type": "text/html; charset=bogus"},
        )
    }
    complete, stats = await crawl(site, db)
    assert complete and stats["errors"] == 0


async def test_subtree_listing_scans_only_matching_keys(site, db):
    site.pages = {"/": "".join(f'<a href="/{d}/{i}">' for d in "abc" for i in range(10))}
    site.pages |= {f"/{d}/{i}": f"{d}{i}" for d in "abc" for i in range(10)}
    await crawl(site, db)
    storage = Storage(MONGO, db.name)
    urls = [d["url"] async for d in storage.list(path_key(site.url + "/b/"), "url")]
    await storage.close()
    assert urls == [f"{site.url}/b/{i}" for i in range(10)]
    query = {"_id": storage_module.prefix_range(path_key(site.url + "/b/"))}
    plan = await db.command(
        "explain", {"find": "resources", "filter": query}, verbosity="executionStats"
    )
    assert plan["executionStats"]["totalKeysExamined"] <= 11
