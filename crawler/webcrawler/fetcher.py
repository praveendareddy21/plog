"""HTTP client: robots.txt, per-origin rate limiting, retries, streaming bodies."""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import random
import tempfile
import time
import urllib.request
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import IO

import aiohttp
from aiohttp.abc import AbstractResolver
from protego import Protego
from yarl import URL

RETRY_STATUSES = {429, 500, 502, 503, 504}
MAX_WAIT = 120.0
SPOOL_BYTES = 1024 * 1024
ROBOTS_BYTES = 512 * 1024


class BlockedAddress(OSError):
    """The URL points to a private, loopback or otherwise non-public address."""


class BodyTooLarge(Exception):
    pass


@dataclass
class FetchResult:
    status: int | None = None
    headers: list[list[str]] = field(default_factory=list)
    content_type: str = ""
    charset: str | None = None
    etag: str | None = None
    last_modified: str | None = None
    location: str | None = None
    error: str | None = None
    # Set for 2xx responses only. The caller must close it.
    body: IO[bytes] | None = None
    size: int = 0
    sha256: str = ""


def _is_public(address: str) -> bool:
    return ipaddress.ip_address(address.partition("%")[0]).is_global


class _GuardedResolver(AbstractResolver):
    """Refuses names that resolve to non-public addresses, except trusted hosts."""

    def __init__(self, trusted: set[str]) -> None:
        self._inner = aiohttp.ThreadedResolver()
        self._trusted = trusted

    async def resolve(self, host, port=0, family=0):
        results = await self._inner.resolve(host, port, family)
        if host not in self._trusted:
            for result in results:
                if not _is_public(result["host"]):
                    raise BlockedAddress(f"{host} resolves to a non-public address")
        return results

    async def close(self) -> None:
        await self._inner.close()


class Fetcher:
    def __init__(
        self,
        *,
        seed: str,
        user_agent: str,
        concurrency: int = 8,
        delay: float = 0.1,
        retries: int = 3,
        max_bytes: int = 100 * 1024 * 1024,
        obey_robots: bool = True,
        allow_private: bool = False,
    ) -> None:
        self._user_agent = user_agent
        self._concurrency = concurrency
        self._delay = delay
        self._retries = retries
        self._max_bytes = max_bytes
        self._obey_robots = obey_robots
        self._allow_private = allow_private
        # The user chose the seed host and the proxy, so both may be internal.
        self._trusted = {URL(seed, encoded=True).raw_host or ""}
        for proxy in urllib.request.getproxies().values():
            try:
                self._trusted.add(URL(proxy).raw_host or "")
            except ValueError:
                pass
        self._robots: dict[str, asyncio.Task[Protego | str]] = {}
        self._next_slot: dict[str, float] = defaultdict(float)
        self._crawl_delay: dict[str, float] = {}

    async def __aenter__(self) -> Fetcher:
        resolver = None if self._allow_private else _GuardedResolver(self._trusted)
        self._session = aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(limit=self._concurrency, resolver=resolver),
            timeout=aiohttp.ClientTimeout(total=None, sock_connect=15, sock_read=30),
            headers={"User-Agent": self._user_agent},
            cookie_jar=aiohttp.DummyCookieJar(),
            trust_env=True,
            max_line_size=65536,
            max_field_size=65536,
        )
        return self

    async def __aexit__(self, *_exc) -> None:
        for task in self._robots.values():
            task.cancel()
        await self._session.close()

    # -- robots.txt ---------------------------------------------------------

    async def _load_robots(self, url: str) -> Protego | str:
        """Return the parsed rules, or a message if the origin must be avoided."""
        target = str(URL(url, encoded=True).origin()) + "/robots.txt"
        for _ in range(6):
            result = await self.fetch(target, limit=ROBOTS_BYTES, truncate=True)
            if not result.location:
                break
            target = str(URL(target, encoded=True).join(URL(result.location)))
        if result.body:
            with result.body as body:
                return Protego.parse(body.read().decode("utf-8", "replace"))
        # RFC 9309: a client error means no restrictions; an unreachable
        # robots.txt means everything is disallowed.
        if result.status is not None and result.status < 500 and result.status != 429:
            return Protego.parse("")
        return f"robots.txt unavailable: {result.error or f'HTTP {result.status}'}"

    async def _robots_for(self, url: str) -> Protego | str:
        origin = str(URL(url, encoded=True).origin())
        if origin not in self._robots:
            self._robots[origin] = asyncio.create_task(self._load_robots(url))
        rules = await asyncio.shield(self._robots[origin])
        if isinstance(rules, Protego):
            self._crawl_delay[origin] = min(
                float(rules.crawl_delay(self._user_agent) or 0), MAX_WAIT
            )
        return rules

    async def disallowed(self, url: str) -> str | None:
        """Return why robots.txt forbids ``url``, or None if it may be fetched."""
        if not self._obey_robots:
            return None
        rules = await self._robots_for(url)
        if isinstance(rules, str):
            return rules
        return None if rules.can_fetch(url, self._user_agent) else "disallowed by robots.txt"

    async def sitemaps(self, url: str) -> list[str]:
        if not self._obey_robots:
            return []
        rules = await self._robots_for(url)
        return [] if isinstance(rules, str) else list(rules.sitemaps)

    # -- fetching -----------------------------------------------------------

    async def _throttle(self, origin: str) -> None:
        # Loop because a Retry-After may push the origin back while we sleep.
        while (wait := self._next_slot[origin] - time.monotonic()) > 0:
            await asyncio.sleep(wait)
        delay = max(self._delay, self._crawl_delay.get(origin, 0.0))
        self._next_slot[origin] = time.monotonic() + delay

    async def fetch(
        self,
        url: str,
        *,
        etag: str | None = None,
        last_modified: str | None = None,
        limit: int | None = None,
        truncate: bool = False,
    ) -> FetchResult:
        """GET ``url`` without following redirects. Failures are returned, not raised."""
        headers = {}
        if etag:
            headers["If-None-Match"] = etag
        if last_modified:
            headers["If-Modified-Since"] = last_modified
        target = URL(url, encoded=True)
        origin = str(target.origin())
        limit = limit or self._max_bytes

        for attempt in range(self._retries + 1):
            last = attempt == self._retries
            backoff = min(2**attempt, MAX_WAIT) * random.uniform(0.5, 1.0)
            await self._throttle(origin)
            try:
                self._check_literal(target)
                async with self._session.get(
                    target, headers=headers, allow_redirects=False
                ) as response:
                    if response.status not in RETRY_STATUSES or last:
                        return await self._read(response, limit, truncate)
                    wait = _retry_after(response.headers.get("Retry-After"))
                if wait is not None:
                    self._next_slot[origin] = max(
                        self._next_slot[origin], time.monotonic() + wait
                    )
                    continue
            except BodyTooLarge:
                return FetchResult(error=f"body larger than {limit} bytes")
            except (aiohttp.InvalidURL, BlockedAddress) as exc:
                return FetchResult(error=_describe(exc))
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
                cause = getattr(exc, "os_error", None)
                if last or isinstance(cause, BlockedAddress):
                    return FetchResult(error=_describe(cause or exc))
            await asyncio.sleep(backoff)
        raise AssertionError("unreachable")

    def _check_literal(self, url: URL) -> None:
        """IP literals never reach the resolver, so check them here."""
        host = url.raw_host or ""
        if self._allow_private or host in self._trusted:
            return
        try:
            public = _is_public(host)
        except ValueError:
            return  # a name, checked by the resolver
        if not public:
            raise BlockedAddress(f"{host} is a non-public address")

    async def _read(
        self, response: aiohttp.ClientResponse, limit: int, truncate: bool
    ) -> FetchResult:
        result = FetchResult(
            status=response.status,
            headers=[
                [_clean(k), _clean(v)]
                for k, v in response.headers.items()
                if k.lower() != "set-cookie"
            ],
            content_type=_clean(response.content_type or "").lower(),
            charset=response.charset,
            etag=_header(response, "ETag"),
            last_modified=_header(response, "Last-Modified"),
        )
        if response.status in (301, 302, 303, 307, 308):
            result.location = _header(response, "Location")
        if not 200 <= response.status < 300:
            return result

        if not truncate and (response.content_length or 0) > limit:
            raise BodyTooLarge
        digest = hashlib.sha256()
        body = tempfile.SpooledTemporaryFile(max_size=SPOOL_BYTES)
        try:
            # Counts decompressed bytes, so compression bombs are caught too.
            async for chunk in response.content.iter_chunked(64 * 1024):
                if result.size + len(chunk) > limit:
                    if not truncate:
                        raise BodyTooLarge
                    chunk = chunk[: limit - result.size]
                digest.update(chunk)
                body.write(chunk)
                result.size += len(chunk)
                if truncate and result.size >= limit:
                    break
            body.seek(0)
        except BaseException:
            body.close()
            raise
        result.body = body
        result.sha256 = digest.hexdigest()
        return result


def _clean(text: str) -> str:
    # aiohttp decodes raw header bytes to lone surrogates, which BSON rejects.
    return text.encode("utf-8", "replace").decode("utf-8")


def _header(response: aiohttp.ClientResponse, name: str) -> str | None:
    value = response.headers.get(name)
    return _clean(value) if value else None


def _describe(exc: BaseException) -> str:
    return _clean(f"{type(exc).__name__}: {exc}".rstrip(": "))[:500]


def _retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            when = parsedate_to_datetime(value)
        except ValueError:
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        seconds = (when - datetime.now(timezone.utc)).total_seconds()
    return min(max(seconds, 0.0), MAX_WAIT)
