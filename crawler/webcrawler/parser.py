"""Link extraction from HTML, CSS and sitemaps."""

from __future__ import annotations

import codecs
import html
import re
import zlib
from dataclasses import dataclass, field

from selectolax.lexbor import LexborHTMLParser

from .urls import normalize

PAGE, ASSET = "page", "asset"
MAX_TEXT = 120

_CSS_URL = re.compile(
    r"""url\(\s*(?:"([^"]*)"|'([^']*)'|([^)"'\s]+))\s*\)|@import\s+(?:"([^"]*)"|'([^']*)')""",
    re.I,
)
_CSS_COMMENT = re.compile(r"/\*.*?\*/", re.S)
_SRCSET = re.compile(r"([^\s,]\S*[^\s,])(?:\s+[\d.]+[wxh])*\s*(?:,|$)")
_META_CHARSET = re.compile(rb"""<meta[^>]+charset\s*=\s*["']?\s*([\w.:-]+)""", re.I)
_REFRESH = re.compile(r"""url\s*=\s*["']?([^"'>\s]+)""", re.I)
_LOC = re.compile(r"<(?:\w+:)?loc>\s*(?:<!\[CDATA\[)?\s*(.*?)\s*(?:\]\]>)?\s*</(?:\w+:)?loc>", re.S | re.I)

_PAGE_ATTRS = [("a", "href"), ("area", "href"), ("iframe", "src"), ("frame", "src")]
_ASSET_ATTRS = [
    ("img", "src"),
    ("source", "src"),
    ("script", "src"),
    ("video", "src"),
    ("video", "poster"),
    ("audio", "src"),
    ("track", "src"),
    ("embed", "src"),
    ("input", "src"),
    ("object", "data"),
    ("image", "href"),
    ("image", "xlink:href"),
]
_PAGE_RELS = {"canonical", "alternate", "next", "prev"}
_SKIP_RELS = {"dns-prefetch", "preconnect", "pingback"}


@dataclass
class Parsed:
    title: str | None = None
    # URL -> PAGE or ASSET, in document order. PAGE wins if a URL is both.
    links: dict[str, str] = field(default_factory=dict)

    # URL -> link text or image description, where there is one.
    texts: dict[str, str] = field(default_factory=dict)

    def add(self, href: str | None, base: str, kind: str, text: str | None = None) -> None:
        url = normalize(href, base) if href else None
        if not url:
            return
        if self.links.get(url) != PAGE:
            self.links[url] = kind
        text = " ".join((text or "").split())[:MAX_TEXT]
        if text:
            self.texts.setdefault(url, text)


def parse(body: bytes, url: str, content_type: str, charset: str | None) -> Parsed:
    """Extract links according to content type; unknown types have none."""
    if content_type in ("text/html", "application/xhtml+xml"):
        return _parse_html(_decode(body, charset), url)
    if content_type == "text/css":
        result = Parsed()
        _add_css(result, _decode(body, charset), url)
        return result
    if is_sitemap_candidate(url, content_type):
        return _parse_sitemap(body, url, charset)
    return Parsed()


def is_parseable(url: str, content_type: str) -> bool:
    return content_type in (
        "text/html",
        "application/xhtml+xml",
        "text/css",
    ) or is_sitemap_candidate(url, content_type)


def is_sitemap_candidate(url: str, content_type: str) -> bool:
    path = url.partition("?")[0]
    return content_type in ("application/xml", "text/xml") or path.endswith(".xml.gz")


def _decode(body: bytes, charset: str | None) -> str:
    if body.startswith(codecs.BOM_UTF8):
        charset = "utf-8-sig"
    elif not charset:
        match = _META_CHARSET.search(body[:4096])
        charset = match[1].decode("ascii", "replace") if match else "utf-8"
    try:
        return body.decode(charset, "replace")
    except (LookupError, UnicodeError):
        return body.decode("utf-8", "replace")


def _add_css(result: Parsed, css: str, base: str) -> None:
    for groups in _CSS_URL.findall(_CSS_COMMENT.sub("", css)):
        result.add(next(filter(None, groups), None), base, ASSET)


def _parse_html(text: str, url: str) -> Parsed:
    tree = LexborHTMLParser(text)
    result = Parsed()

    title = tree.css_first("title")
    if title:
        result.title = " ".join(title.text().split())[:1000] or None

    base = url
    base_node = tree.css_first("base[href]")
    if base_node:
        base = normalize(base_node.attributes.get("href") or "", url) or url

    for attrs, kind in ((_PAGE_ATTRS, PAGE), (_ASSET_ATTRS, ASSET)):
        for tag, attr in attrs:
            for node in tree.css(tag):
                text = node.text() if tag == "a" else None
                if tag == "a" and not text.strip():
                    image = node.css_first("img[alt]")
                    text = image.attributes.get("alt") if image else None
                result.add(
                    node.attributes.get(attr),
                    base,
                    kind,
                    text or node.attributes.get("alt") or node.attributes.get("title"),
                )

    for node in tree.css("link[href]"):
        rels = set((node.attributes.get("rel") or "").lower().split())
        if rels & _SKIP_RELS:
            continue
        # "alternate stylesheet" is still a stylesheet.
        is_page = bool(rels & _PAGE_RELS) and "stylesheet" not in rels
        result.add(node.attributes.get("href"), base, PAGE if is_page else ASSET)

    for node in tree.css("img[srcset], source[srcset]"):
        for candidate in _SRCSET.findall(node.attributes.get("srcset") or ""):
            result.add(candidate, base, ASSET)

    for node in tree.css("meta[http-equiv]"):
        if (node.attributes.get("http-equiv") or "").lower() == "refresh":
            match = _REFRESH.search(node.attributes.get("content") or "")
            if match:
                result.add(match[1], base, PAGE)

    for node in tree.css("style"):
        _add_css(result, node.text(), base)
    for node in tree.css("[style]"):
        _add_css(result, node.attributes.get("style") or "", base)
    return result


def _parse_sitemap(body: bytes, url: str, charset: str | None) -> Parsed:
    if body.startswith(b"\x1f\x8b"):
        try:
            # The sitemap protocol caps files at 50 MB; bound decompression to that.
            body = zlib.decompressobj(wbits=31).decompress(body, 50 * 1024 * 1024)
        except zlib.error:
            return Parsed()
    text = _decode(body, charset)
    result = Parsed()
    if re.search(r"<(?:\w+:)?(?:urlset|sitemapindex)\b", text[:4096]):
        for loc in _LOC.findall(text):
            result.add(html.unescape(loc), url, PAGE)
    return result
