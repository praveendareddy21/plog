"""Breadth-first crawl with a pool of workers."""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from dataclasses import dataclass
from typing import Any

from pymongo.errors import PyMongoError

from .fetcher import Fetcher, FetchResult
from .parser import ASSET, PAGE, Parsed, is_parseable, parse
from .storage import HISTORY_LENGTH, Item, Storage, now
from .urls import Scope, normalize, path_key

log = logging.getLogger(__name__)

MAX_REDIRECTS = 10
MAX_PARSE_BYTES = 50 * 1024 * 1024
# Keeps a resource document well below MongoDB's 16 MiB limit.
MAX_STORED_LINKS = 5000


@dataclass(frozen=True)
class Options:
    scope: str = "host"
    max_depth: int | None = None
    max_urls: int | None = None  # per run; the next run continues
    external_assets: bool = False
    concurrency: int = 8

    def identity(self) -> dict[str, Any]:
        """The options that decide which URLs belong to the crawl."""
        return {
            "scope": self.scope,
            "max_depth": self.max_depth,
            "external_assets": self.external_assets,
        }


class Crawler:
    def __init__(self, seed: str, storage: Storage, fetcher: Fetcher, options: Options) -> None:
        self._seed = seed
        self._storage = storage
        self._fetcher = fetcher
        self._options = options
        self._scope = Scope(seed, options.scope)
        self._queue: asyncio.PriorityQueue[tuple[int, int, Item]] = asyncio.PriorityQueue()
        self._sequence = 0
        self._seen: set[str] = set()
        self._pending = 0  # queued or being processed
        self._active = 0  # being processed
        self._started = 0
        self._finished = asyncio.Event()
        self.stats: Counter[str] = Counter()

    def stop(self) -> None:
        """Stop early. Unprocessed URLs are kept for the next run."""
        self._finished.set()

    async def run(self, *, fresh: bool = False) -> bool:
        """Crawl until done or stopped. Returns True if nothing is left to do."""
        pending, self._seen = await self._storage.start_crawl(
            self._seed, self._options.identity(), fresh=fresh
        )
        for item in pending:
            self._enqueue(item)
        # A no-op when resuming, because the seed has been seen.
        self._discover(self._seed, depth=0)

        tasks = [asyncio.create_task(self._worker()) for _ in range(self._options.concurrency)]
        tasks.append(asyncio.create_task(self._storage.flush_periodically()))
        if self._options.max_depth != 0:
            # Counted as pending so that the crawl cannot finish before this does.
            self._pending += 1
            tasks.append(asyncio.create_task(self._discover_sitemaps()))
        finished = asyncio.create_task(self._finished.wait())
        try:
            if self._pending == 0:
                self._finished.set()
            # Background tasks only end by themselves on failure, apart from
            # sitemap discovery, so keep waiting while they end cleanly.
            waiting = {finished, *tasks}
            while not finished.done():
                done, waiting = await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
        finally:
            for task in (*tasks, finished):
                task.cancel()
            await asyncio.gather(*tasks, finished, return_exceptions=True)

        complete = self._pending == 0
        await self._storage.end_crawl(complete=complete, stats=dict(self.stats))
        return complete

    # -- queue --------------------------------------------------------------

    def _enqueue(self, item: Item) -> None:
        self._sequence += 1
        self._pending += 1
        self._queue.put_nowait((item.depth, self._sequence, item))

    def _discover(self, url: str, depth: int, redirects: int = 0) -> None:
        key = path_key(url)
        if key not in self._seen:
            self._seen.add(key)
            item = Item(key, url, depth, redirects)
            self._storage.add_found(item)
            self._enqueue(item)

    async def _discover_sitemaps(self) -> None:
        for sitemap in await self._fetcher.sitemaps(self._seed):
            url = normalize(sitemap, self._seed)
            if url and url in self._scope:
                self._discover(url, depth=0)
        self._pending -= 1
        self._check_finished()

    def _limit_reached(self) -> bool:
        limit = self._options.max_urls
        return limit is not None and self._started >= limit

    def _check_finished(self) -> None:
        if self._pending == 0 or (self._limit_reached() and self._active == 0):
            self._finished.set()

    async def _worker(self) -> None:
        while True:
            _, _, item = await self._queue.get()
            if self._limit_reached():
                await self._finished.wait()
                return
            self._started += 1
            self._active += 1
            await self._process(item)
            await self._storage.flush_if_full()
            self._pending -= 1
            self._active -= 1
            self._check_finished()

    # -- one URL ------------------------------------------------------------

    async def _process(self, item: Item) -> None:
        try:
            update = await self._visit(item)
        except PyMongoError:
            raise  # storage is broken: stop, the URL stays pending
        except Exception as exc:
            log.exception("failed to process %s", item.url)
            update = _failure(f"internal error: {type(exc).__name__}")
            self.stats["errors"] += 1
        update["$set"].update(
            url=item.url, depth=item.depth, crawl_id=self._storage.crawl_id, fetched_at=now()
        )
        self._storage.add_result(item, update)
        self.stats["urls"] += 1

    async def _visit(self, item: Item) -> dict[str, Any]:
        reason = await self._fetcher.disallowed(item.url)
        if reason:
            log.info("skip %s: %s", item.url, reason)
            self.stats["skipped"] += 1
            return _failure(reason)

        known = await self._storage.get(
            item.key, "sha256", "etag", "last_modified", "links", "links_truncated"
        ) or {}
        # Without the full link list a 304 would hide part of the site.
        conditional = "sha256" in known and not known.get("links_truncated")
        result = await self._fetcher.fetch(
            item.url,
            etag=known.get("etag") if conditional else None,
            last_modified=known.get("last_modified") if conditional else None,
        )
        log.info("%s %s", result.status or "ERR", item.url)

        if result.error:
            log.warning("%s: %s", item.url, result.error)
            self.stats["errors"] += 1
            return _failure(result.error)
        if result.status == 304:
            self.stats["unchanged"] += 1
            links = {link["url"]: link["kind"] for link in known.get("links", [])}
            self._follow(item, links)
            return {"$set": {"status": 200}, "$unset": {"error": "", "redirect_to": ""}}
        if result.location:
            return self._redirect(item, result)
        if result.body is None:
            # Any earlier good copy (sha256) is deliberately kept.
            self.stats["errors"] += 1
            return {
                "$set": {"status": result.status, "headers": result.headers},
                "$unset": {"error": "", "redirect_to": ""},
            }
        with result.body:
            return await self._store(item, result, known.get("sha256"))

    async def _store(self, item: Item, result: FetchResult, previous: str | None) -> dict[str, Any]:
        assert result.body is not None
        await self._storage.put_blob(result.sha256, result.size, result.body)
        self.stats["bytes"] += result.size

        parsed = Parsed()
        if is_parseable(item.url, result.content_type) and result.size <= MAX_PARSE_BYTES:
            result.body.seek(0)
            # Parsing is CPU-bound; keep it off the event loop.
            parsed = await asyncio.to_thread(
                parse, result.body.read(), item.url, result.content_type, result.charset
            )
        self._follow(item, parsed.links)

        links = [{"url": url, "kind": kind} for url, kind in parsed.links.items()]
        update: dict[str, Any] = {
            "$set": {
                "status": result.status,
                "headers": result.headers,
                "content_type": result.content_type,
                "charset": result.charset,
                "etag": result.etag,
                "last_modified": result.last_modified,
                "size": result.size,
                "sha256": result.sha256,
                "title": parsed.title,
                "links": links[:MAX_STORED_LINKS],
                "links_truncated": len(links) > MAX_STORED_LINKS,
            },
            "$unset": {"error": "", "redirect_to": ""},
        }
        if previous and previous != result.sha256:
            self.stats["changed"] += 1
            update["$push"] = {
                "history": {
                    "$each": [{"sha256": previous, "replaced_at": now()}],
                    "$slice": -HISTORY_LENGTH,
                }
            }
        return update

    def _redirect(self, item: Item, result: FetchResult) -> dict[str, Any]:
        self.stats["redirects"] += 1
        target = normalize(result.location or "", item.url)
        if target and item.redirects < MAX_REDIRECTS:
            if target in self._scope or self._is_external_asset(item.url):
                self._discover(target, item.depth, item.redirects + 1)
            elif item.url == self._seed:
                log.warning("the seed redirects out of scope; try crawling %s", target)
        return {
            "$set": {
                "status": result.status,
                "headers": result.headers,
                "redirect_to": target,
            },
            "$unset": {"error": ""},
        }

    def _is_external_asset(self, url: str) -> bool:
        return self._options.external_assets and url not in self._scope

    def _follow(self, item: Item, links: dict[str, str]) -> None:
        deeper = self._options.max_depth is None or item.depth < self._options.max_depth
        for url, kind in links.items():
            if kind == PAGE:
                if deeper and url in self._scope:
                    self._discover(url, item.depth + 1)
            # Assets complete the page they appear on, so depth does not apply.
            elif kind == ASSET and (url in self._scope or self._options.external_assets):
                self._discover(url, item.depth)


def _failure(reason: str) -> dict[str, Any]:
    return {"$set": {"status": None, "error": reason}, "$unset": {"redirect_to": ""}}
