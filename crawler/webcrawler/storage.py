"""All MongoDB access. See PLAN.md for the data model."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import IO, Any

from bson import ObjectId
from bson.binary import Binary
from gridfs.asynchronous import AsyncGridFSBucket
from pymongo import AsyncMongoClient, UpdateOne
from pymongo.errors import CollectionInvalid, DuplicateKeyError

from .selector_types import Decision
from .urls import prefix_range

log = logging.getLogger(__name__)

INLINE_BYTES = 8 * 1024 * 1024
HISTORY_LENGTH = 50
_ZSTD = {"wiredTiger": {"configString": "block_compressor=zstd"}}


def now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class Item:
    """A URL waiting to be fetched."""

    key: str
    url: str
    depth: int
    redirects: int = 0
    # What to do with it: selector.STORE or FOLLOW. None if the AI must decide,
    # in which case the fields below describe the link to it.
    action: str | None = "store"
    kind: str = "page"
    text: str = ""
    found_on: str = ""


class Storage:
    def __init__(
        self, uri: str, database: str, *, batch_size: int = 500, flush_seconds: float = 2.0
    ) -> None:
        self._client: AsyncMongoClient = AsyncMongoClient(
            uri, serverSelectionTimeoutMS=5000, tz_aware=True
        )
        self._db = self._client[database]
        self._gridfs = AsyncGridFSBucket(self._db, "files")
        self._batch_size = batch_size
        self._flush_seconds = flush_seconds
        self._lock = asyncio.Lock()
        self._crawl_id: ObjectId | None = None
        self._flush_error: Exception | None = None
        self._clear_buffers()

    async def open(self) -> None:
        """Connect, and create the collections with zstd compression if missing."""
        await self._client.admin.command("ping")
        existing = set(await self._db.list_collection_names())
        for name in ("resources", "blobs", "files.chunks", "decisions"):
            if name not in existing:
                try:
                    await self._db.create_collection(name, storageEngine=_ZSTD)
                except CollectionInvalid:
                    pass  # another process created it first

    async def close(self) -> None:
        await self._client.close()

    # -- crawl lifecycle ----------------------------------------------------

    async def start_crawl(
        self, seed: str, options: dict[str, Any], *, fresh: bool = False
    ) -> tuple[list[Item], set[str]]:
        """Resume the unfinished crawl with this seed and options, or start one.

        Returns the pending items and the keys of all URLs already discovered.
        """
        identity = {"seed": seed, "options": options, "status": "unfinished"}
        if fresh:
            async for old in self._db.crawls.find(identity, {"_id": 1}):
                await self._drop_frontier(old["_id"])
                await self._db.crawls.update_one(
                    {"_id": old["_id"]}, {"$set": {"status": "abandoned"}}
                )
        crawl = await self._db.crawls.find_one(identity, sort=[("_id", -1)])
        pending: list[Item] = []
        seen: set[str] = set()
        if crawl:
            self._crawl_id = crawl["_id"]
            offset = len(self._frontier_id(""))
            async for row in self._db.frontier.find({"_id": self._frontier_range()}):
                key = row.pop("_id")[offset:]
                seen.add(key)
                if not row.pop("done", False):
                    pending.append(Item(key, **row))
            log.info("resuming crawl: %d done, %d pending", len(seen) - len(pending), len(pending))
        else:
            self._crawl_id = ObjectId()
            await self._db.crawls.insert_one(
                {"_id": self._crawl_id, **identity, "started_at": now()}
            )
        return pending, seen

    async def end_crawl(self, *, complete: bool, stats: dict[str, int]) -> None:
        """Flush, then record the outcome. Incomplete crawls stay resumable."""
        await self.flush()
        await self._db.crawls.update_one(
            {"_id": self._crawl_id},
            {
                "$set": {
                    "status": "complete" if complete else "unfinished",
                    "updated_at": now(),
                },
                # Totals accumulate over resumed runs.
                "$inc": {f"stats.{name}": count for name, count in stats.items()},
            },
        )
        if complete:
            await self._drop_frontier(self._crawl_id)

    def _frontier_id(self, key: str) -> str:
        return f"{self._crawl_id}|{key}"

    def _frontier_range(self, crawl_id: ObjectId | None = None) -> dict[str, str]:
        return prefix_range(f"{crawl_id or self._crawl_id}|")

    async def _drop_frontier(self, crawl_id: ObjectId | None) -> None:
        await self._db.frontier.delete_many({"_id": self._frontier_range(crawl_id)})

    @property
    def crawl_id(self) -> ObjectId | None:
        return self._crawl_id

    # -- buffered metadata writes -------------------------------------------

    def _clear_buffers(self) -> None:
        self._resources: list[UpdateOne] = []
        self._found: list[UpdateOne] = []
        self._done: list[UpdateOne] = []

    def add_found(self, item: Item) -> None:
        """Queue a discovered URL for the persistent frontier."""
        row = asdict(item)
        self._found.append(
            UpdateOne(
                {"_id": self._frontier_id(row.pop("key"))}, {"$setOnInsert": row}, upsert=True
            )
        )

    def add_result(self, item: Item, update: dict[str, Any]) -> None:
        """Queue the outcome of fetching ``item``."""
        self._resources.append(UpdateOne({"_id": item.key}, update, upsert=True))
        self._done.append(
            UpdateOne({"_id": self._frontier_id(item.key)}, {"$set": {"done": True}})
        )

    def add_skipped(self, item: Item) -> None:
        """Mark a URL as dealt with without storing anything about it."""
        self._done.append(
            UpdateOne({"_id": self._frontier_id(item.key)}, {"$set": {"done": True}})
        )

    async def flush_if_full(self) -> None:
        if len(self._resources) + len(self._found) >= self._batch_size:
            await self.flush()

    async def flush(self) -> None:
        # Shielded: the crawl cancels its tasks when it ends, and a batch that
        # is half written at that moment must still be completed. The lock makes
        # the final flush wait for it.
        await asyncio.shield(asyncio.create_task(self._flush()))

    async def _flush(self) -> None:
        async with self._lock:
            if self._flush_error:
                raise self._flush_error
            batches = [
                (self._db.resources, self._resources),
                (self._db.frontier, self._found),
                (self._db.frontier, self._done),
            ]
            self._clear_buffers()
            # The order matters: a URL is only marked done once its result and
            # the links found on it are stored.
            try:
                for collection, operations in batches:
                    if operations:
                        await collection.bulk_write(operations, ordered=False)
            except Exception as exc:
                # The batch is lost, so the crawl must not be marked complete.
                self._flush_error = exc
                raise

    async def flush_periodically(self) -> None:
        while True:
            await asyncio.sleep(self._flush_seconds)
            await self.flush()

    # -- AI decisions -------------------------------------------------------

    async def get_decisions(self, selector_id: str, keys: list[str]) -> dict[str, Decision]:
        ids = {f"{key}|{selector_id}": key for key in keys}
        cursor = self._db.decisions.find({"_id": {"$in": list(ids)}})
        return {ids[doc["_id"]]: Decision(doc["action"], doc["reason"]) async for doc in cursor}

    async def put_decisions(
        self, selector_id: str, model: str, goal: str, decisions: dict[str, tuple[str, Decision]]
    ) -> None:
        """Remember decisions, given as key -> (url, decision), for later crawls."""
        operations = [
            UpdateOne(
                {"_id": f"{key}|{selector_id}"},
                {
                    "$set": {
                        "url": url,
                        "action": decision.action,
                        "reason": decision.reason,
                        "goal": goal,
                        "model": model,
                        "decided_at": now(),
                    }
                },
                upsert=True,
            )
            for key, (url, decision) in decisions.items()
        ]
        if operations:
            await self._db.decisions.bulk_write(operations, ordered=False)

    async def list_decisions(self, prefix: str) -> AsyncIterator[dict[str, Any]]:
        async for doc in self._db.decisions.find({"_id": prefix_range(prefix)}).sort("_id", 1):
            yield doc

    # -- blobs --------------------------------------------------------------

    async def put_blob(self, sha256: str, size: int, body: IO[bytes]) -> None:
        """Store a body unless identical content already exists."""
        if await self._db.blobs.find_one({"_id": sha256}, {"_id": 1}):
            return
        blob: dict[str, Any] = {"_id": sha256, "size": size}
        if size <= INLINE_BYTES:
            blob["data"] = Binary(body.read())
        else:
            # The blob document is written last, so an interrupted upload is
            # never visible.
            blob["file"] = await self._gridfs.upload_from_stream(sha256, body)
        try:
            await self._db.blobs.insert_one(blob)
        except DuplicateKeyError:
            if "file" in blob:
                await self._gridfs.delete(blob["file"])

    async def read_blob(self, sha256: str) -> AsyncIterator[bytes]:
        blob = await self._db.blobs.find_one({"_id": sha256})
        if blob is None:
            raise LookupError(f"no blob {sha256}")
        if "data" in blob:
            yield blob["data"]
            return
        stream = await self._gridfs.open_download_stream(blob["file"])
        while chunk := await stream.readchunk():
            yield chunk

    # -- lookups ------------------------------------------------------------

    async def get(self, key: str, *fields: str) -> dict[str, Any] | None:
        return await self._db.resources.find_one({"_id": key}, list(fields) or None)

    async def list(self, prefix: str, *fields: str) -> AsyncIterator[dict[str, Any]]:
        """Yield resources whose path key starts with ``prefix``, in key order."""
        cursor = self._db.resources.find({"_id": prefix_range(prefix)}, list(fields) or None)
        async for doc in cursor.sort("_id", 1):
            yield doc
