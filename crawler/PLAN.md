# Implementation plan

Goal: given a URL, download everything reachable in scope (pages, images, CSS,
JS, documents, ...) and store it in MongoDB so that it is cheap to write, cheap
to look up by path, and safe to interrupt.

"Efficient paths" is taken to mean two things: **storage keys** that make URL
and subtree lookups index range scans, and a **write path** that avoids a
database round trip per link.

## Architecture

```
seed URL ─► queue (by depth) ─► N workers ─► fetch ─► parse ─► links ─┐
               ▲                              │                       │
               └────────── in-memory seen set ┼───────────────────────┘
                                              ▼
                          blobs (by sha256)  +  batched metadata writes
```

| Module       | Responsibility                                               |
|--------------|--------------------------------------------------------------|
| `urls.py`    | URL normalisation, path keys, prefix ranges, crawl scope     |
| `parser.py`  | Link extraction from HTML, CSS and sitemaps                  |
| `fetcher.py` | HTTP: robots.txt, per-host rate limit, retries, streaming    |
| `storage.py` | All MongoDB access: batching, blobs, resume state            |
| `crawler.py` | Worker pool and orchestration                                |
| `selector.py` | Asks Claude which URLs to store, follow or skip (optional)  |
| `cli.py`     | `crawl`, `decisions`, `ls` and `get` commands                |

## Data model

**`resources`**: one document per URL, latest state.

* `_id` is a *path key*: scheme, reversed host, path, query.
  `https://docs.example.com/a/b?x=1` → `https:com.example.docs/a/b?x=1`
* The mandatory `_id` index therefore serves uniqueness, exact lookup, and
  "everything under this path / host / domain" as a range scan. No secondary
  index is needed, so each write maintains one B-tree.
* Holds status, headers, title, outgoing links, validators, and the `sha256`
  of the body. `history` lists hashes of earlier versions.

**`blobs`**: one document per distinct body, `_id` = SHA-256.

* Identical content under many URLs is stored once.
* Up to 8 MiB is stored inline (one read). Larger bodies go to GridFS, since
  documents are limited to 16 MiB. Collections use zstd compression.

**`frontier`**: work list of unfinished crawls, `_id` = `<crawl id>|<path key>`.
Resuming is a range scan; rows are deleted when the crawl completes.

**`crawls`**: one document per crawl: seed, options, status, counters.

## Write path

1. Bodies stream to a spooled temp file while being hashed, so memory stays
   bounded whatever the file size. The blob is written first.
2. Metadata is buffered and flushed with unordered `bulk_write`s, by size or
   by time.
3. Flush order is resources → discovered URLs → "done" marks. A crash at any
   point can only cause a page to be fetched again, never lost.

## Crawl behaviour

* Breadth-first, `asyncio`, bounded concurrency, per-host delay.
* robots.txt (including `Crawl-delay` and `Sitemap`) honoured by default.
* 429/5xx/network errors are retried with backoff and `Retry-After`.
* Re-crawls send `If-None-Match` / `If-Modified-Since`; on 304 the stored links
  are followed without downloading the body.
* Scope: same host by default; `domain` adds subdomains, `path` restricts to
  the seed's directory. Assets on other hosts (CDNs) are opt-in, and requests
  to private addresses are refused unless it is the seed's own host.

## AI selection (`--goal`)

```
discovered URL ─► stored decision? ─► batch of ≤50 ─► Claude ─► store / follow / skip
                        └── yes: no request ──────────────────────►┘
```

* **Before the download**, from the URL, link text and referring page. This
  saves bandwidth and storage, and costs far fewer tokens than sending content.
* **Three actions**, not two: without `follow`, a crawl for PDFs would either
  store every index page or never reach the PDFs.
* **`decisions`** collection, `_id` = `<path key>|<goal, model and prompt hash>`.
  It makes resumed and repeated crawls free of AI cost, and is the audit log.
* **Errors lean towards keeping data.** Missing answers are asked again in
  smaller groups, then stored. API failures stop the crawl in a resumable state.
* **The model only classifies.** Scope, robots.txt and address checks are done
  in code, so text on a hostile page can at most affect what is kept.
* Redirect targets inherit the decision; sitemaps are always followed; the seed
  is at least followed.

## Possible next steps

1. Measure decision quality: label a sample of real URLs, then compare models.
2. A second check after download, on content, for sites with opaque URLs.
3. Extract text from HTML and PDFs, for full-text or vector search in MongoDB.
4. Scheduled refreshes, and deleting blobs that nothing refers to.

## Not included

* JavaScript rendering: links that exist only after scripts run are not found.
* Logins, and multiple processes sharing one crawl.

## Testing

Unit tests for URLs and parsing; end-to-end tests against a local HTTP server
and a real MongoDB (skipped if none is reachable). AI tests use the real SDK against
a fake API server.
