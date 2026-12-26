# webcrawler

Give it a URL; it downloads the site (pages, images, CSS, scripts, documents)
into MongoDB. It is a standalone Python tool, independent of the plog library.
The design is described in [PLAN.md](PLAN.md).

## Quick start

Needs Python 3.10+ and MongoDB 5.0+.

```sh
cd crawler
docker compose up -d          # or set MONGODB_URI to an existing server
python3 -m venv .venv && .venv/bin/pip install -e .

.venv/bin/webcrawler crawl https://example.com/
.venv/bin/webcrawler ls https://example.com/docs/     # everything under a path
.venv/bin/webcrawler get https://example.com/ -o index.html
```

Interrupt a crawl with Ctrl-C and run the same command to continue. Running it
again after it completed refreshes the data, downloading only what changed.

## Useful options for `crawl`

| Option | Effect |
|---|---|
| `--scope host\|domain\|path` | same host (default), plus subdomains, or only the URL's directory |
| `--max-depth N` | follow links at most N levels deep |
| `--max-urls N` | stop this run after N URLs; the next run continues |
| `--external-assets` | also fetch images, CSS and scripts from other hosts |
| `--concurrency N`, `--delay S` | parallel requests (8); seconds between requests to a host (0.1) |
| `--max-size-mb N` | skip larger files (100) |
| `--ignore-robots` | ignore robots.txt; only for sites you are allowed to crawl this way |

There is no page limit by default. Sites with endless generated URLs, such as
calendars, need `--max-depth` or `--max-urls`.

`--delay` is the main limit on speed for one site: 0.1 means at most 10
requests per second.

## Letting AI choose what is copied

Describe what you want, and Claude decides per URL, before it is downloaded:

```sh
.venv/bin/pip install -e '.[ai]'
ant auth login   # or set ANTHROPIC_API_KEY, ant CLI: https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart

.venv/bin/webcrawler crawl https://example.com/ \
    --goal "Product manuals and API docs, including PDFs. No marketing, news or logos."
.venv/bin/webcrawler decisions https://example.com/ --action skip   # what was left out, and why
```

Each URL gets one of three actions: `store` (save it), `follow` (only read its
links, for example an index page) or `skip` (do not download it).

* **What is sent:** the goal, and for each URL in scope its address, link text
  and the title of the page it was found on. Page contents are not sent. Do not
  use this if the site's URLs contain secrets.
* **Cost:** up to 50 URLs share a request. `--max-ai-requests` (200) limits each
  run; run the command again to continue. Token counts are printed at the end.
  The default model is `claude-opus-5-6`; `--ai-model claude-haiku-5-5` is much
  cheaper per token, so compare the two with `decisions` on a small crawl. Claude
  Opus 5.6 requires 30-day data retention on your Claude account.
* **Reuse:** decisions are stored, so continuing or refreshing a crawl does not
  pay for them again. Changing the goal or model decides afresh.
* **Mistakes:** the AI judges by the link, not the content. A URL it gives no
  answer for is stored. If the API is unavailable the crawl stops and can be
  continued. Scope, robots.txt and size limits always apply on top. Content
  stored by earlier crawls is never deleted.

## Using MongoDB Atlas or another server

```sh
export MONGODB_URI='mongodb+srv://user:password@cluster.example.mongodb.net'
.venv/bin/webcrawler --db mysite crawl https://example.com/
```

## Querying

```js
// Everything under a path: a range scan on the _id index
db.resources.find({_id: /^https:com\.example\/docs\//})

// The content of one page (bodies over 8 MiB are in GridFS, see blob.file)
const page = db.resources.findOne({_id: "https:com.example/docs/"})
db.blobs.findOne({_id: page.sha256}).data
```

`status` is the latest HTTP status, or null with an `error` if there was no
response. If a page disappears, `sha256` still refers to the last good copy.
Earlier versions are listed in `history`, and their blobs are never deleted.

## Limitations

* JavaScript is not executed, so links created by scripts are not found.
* Do not run two crawls of the same URL at the same time.
* Private addresses on hosts other than the URL's own are refused. Behind an
  HTTP proxy, names are resolved by the proxy, so only literal IPs are checked.

## Tests

```sh
.venv/bin/pip install -e '.[test]' && .venv/bin/pytest
```

The end-to-end tests need MongoDB at `MONGODB_TEST_URI` (default
`mongodb://localhost:27017`) and are skipped without it. They use a temporary
database.
