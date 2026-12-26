"""Command line interface."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
import sys

from pymongo.errors import PyMongoError

from . import __doc__ as description
from .crawler import Crawler, Options
from .fetcher import Fetcher
from .selector_types import SelectionFailed
from .storage import Storage
from .urls import normalize, path_key

DEFAULT_URI = "mongodb://localhost:27017"


def _url(text: str) -> str:
    url = normalize(text if "://" in text else f"https://{text}")
    if url is None:
        raise argparse.ArgumentTypeError(f"not a valid http(s) URL: {text!r}")
    return url


def _positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def _not_negative(text: str) -> int:
    value = int(text)
    if value < 0:
        raise argparse.ArgumentTypeError("must not be negative")
    return value


def _seconds(text: str) -> float:
    value = float(text)
    if not 0 <= value < float("inf"):
        raise argparse.ArgumentTypeError("must be a non-negative number")
    return value


def _goal(text: str) -> str:
    if not text.strip():
        raise argparse.ArgumentTypeError("must not be empty")
    return text.strip()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="webcrawler", description=description)
    parser.add_argument(
        "--mongo-uri",
        default=os.environ.get("MONGODB_URI", DEFAULT_URI),
        # The default is not shown, because it may contain a password.
        help="MongoDB connection string; prefer setting $MONGODB_URI if it has a password",
    )
    parser.add_argument("--db", default="webcrawler", help="database name (default: %(default)s)")
    commands = parser.add_subparsers(dest="command", required=True)

    crawl = commands.add_parser(
        "crawl",
        help="download a site; continues an interrupted crawl",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    crawl.add_argument("url", type=_url)
    crawl.add_argument(
        "--scope",
        choices=("host", "domain", "path"),
        default="host",
        help="same host, also its subdomains, or only the URL's directory",
    )
    crawl.add_argument("--max-depth", type=_not_negative, help="link depth; 0 is one page")
    crawl.add_argument("--max-urls", type=_positive, help="stop this run after so many URLs")
    crawl.add_argument(
        "--external-assets",
        action="store_true",
        help="also fetch images, CSS, scripts etc. from other hosts",
    )
    crawl.add_argument("--concurrency", type=_positive, default=8, help="parallel requests")
    crawl.add_argument(
        "--delay", type=_seconds, default=0.1, help="seconds between requests to one host"
    )
    crawl.add_argument("--retries", type=_not_negative, default=3, help="retries per URL")
    crawl.add_argument("--max-size-mb", type=_positive, default=100, help="skip larger files")
    crawl.add_argument("--user-agent", default="webcrawler/0.1", help="User-Agent header")
    crawl.add_argument("--ignore-robots", action="store_true", help="do not read robots.txt")
    crawl.add_argument(
        "--allow-private",
        action="store_true",
        help="allow private addresses on hosts other than the URL's own",
    )
    crawl.add_argument("--fresh", action="store_true", help="do not continue an earlier crawl")
    crawl.add_argument("-q", "--quiet", action="store_true", help="only log problems")

    ai = crawl.add_argument_group("AI selection (needs the 'ai' extra and Claude API access)")
    ai.add_argument(
        "--goal",
        type=_goal,
        help="what you want, in plain words; Claude then decides which URLs are copied",
    )
    ai.add_argument("--ai-model", default="claude-opus-5-6", help="Claude model ID")
    ai.add_argument(
        "--max-ai-requests",
        type=_positive,
        default=200,
        help="stop this run after so many requests, each covering up to 50 URLs",
    )

    decisions = commands.add_parser("decisions", help="review what the AI chose under a URL")
    decisions.add_argument("url", type=_url)
    decisions.add_argument("--action", choices=("store", "follow", "skip"), help="only these")

    ls = commands.add_parser("ls", help="list stored URLs under a URL")
    ls.add_argument("url", type=_url)

    get = commands.add_parser("get", help="write the stored content of a URL")
    get.add_argument("url", type=_url)
    get.add_argument("-o", "--output", help="file to write (default: standard output)")
    return parser


async def _crawl(args: argparse.Namespace, storage: Storage) -> int:
    options = Options(
        scope=args.scope,
        max_depth=args.max_depth,
        max_urls=args.max_urls,
        external_assets=args.external_assets,
        concurrency=args.concurrency,
    )
    selector = None
    if args.goal:
        try:
            from .selector import Selector
        except ImportError as exc:
            raise SelectionFailed("--goal needs: pip install 'webcrawler[ai]'") from exc
        selector = Selector(args.goal, model=args.ai_model, max_requests=args.max_ai_requests)
    async with Fetcher(
        seed=args.url,
        user_agent=args.user_agent,
        concurrency=args.concurrency,
        delay=args.delay,
        retries=args.retries,
        max_bytes=args.max_size_mb * 1024 * 1024,
        obey_robots=not args.ignore_robots,
        allow_private=args.allow_private,
    ) as fetcher:
        crawler = Crawler(args.url, storage, fetcher, options, selector)
        loop = asyncio.get_running_loop()
        for signum in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(signum, crawler.stop)
            except NotImplementedError:
                pass  # Windows
        try:
            complete = await crawler.run(fresh=args.fresh)
        finally:
            if selector:
                await selector.close()
    summary = ", ".join(f"{name}={count}" for name, count in sorted(crawler.stats.items()))
    state = "complete" if complete else "stopped early, run the same command to continue"
    print(f"{state}: {summary}", file=sys.stderr)
    return 0


async def _ls(args: argparse.Namespace, storage: Storage) -> int:
    async for doc in storage.list(
        path_key(args.url), "url", "status", "size", "content_type", "error"
    ):
        print(
            doc.get("status") or "ERR",
            doc.get("size", "-"),
            doc.get("content_type") or "-",
            doc["url"],
            doc.get("error") or "",
            sep="\t",
        )
    return 0


async def _decisions(args: argparse.Namespace, storage: Storage) -> int:
    async for doc in storage.list_decisions(path_key(args.url)):
        if args.action in (None, doc["action"]):
            print(doc["action"], doc["url"], doc["reason"], doc["goal"], sep="\t")
    return 0


async def _get(args: argparse.Namespace, storage: Storage) -> int:
    doc = await storage.get(path_key(args.url), "sha256", "redirect_to")
    if doc is None or "sha256" not in doc:
        hint = f"; it redirects to {doc['redirect_to']}" if doc and doc.get("redirect_to") else ""
        print(f"no stored content for {args.url}{hint}", file=sys.stderr)
        return 1
    output = open(args.output, "wb") if args.output else sys.stdout.buffer
    try:
        async for chunk in storage.read_blob(doc["sha256"]):
            output.write(chunk)
        output.flush()
    finally:
        if args.output:
            output.close()
    return 0


async def _run(args: argparse.Namespace) -> int:
    storage = Storage(args.mongo_uri, args.db)
    try:
        await storage.open()
        commands = {"crawl": _crawl, "decisions": _decisions, "ls": _ls, "get": _get}
        return await commands[args.command](args, storage)
    finally:
        await storage.close()


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.WARNING if getattr(args, "quiet", False) else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    try:
        return asyncio.run(_run(args))
    except PyMongoError as exc:
        print(f"MongoDB error: {exc}", file=sys.stderr)
        return 2
    except SelectionFailed as exc:
        print(f"AI selection stopped: {exc}", file=sys.stderr)
        return 3
    except BrokenPipeError:
        # The reader, such as `head`, has seen enough. Keep Python from
        # complaining when it flushes standard output at exit.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 0
    except KeyboardInterrupt:
        return 130
