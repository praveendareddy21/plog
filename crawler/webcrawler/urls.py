"""URL normalisation, MongoDB path keys and crawl scope."""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass

from yarl import URL

MAX_URL_LENGTH = 2048
_TRACKING = {"gclid", "fbclid", "msclkid"}


def _is_tracking(name: str) -> bool:
    return name in _TRACKING or name.startswith("utm_")


def _host_port(url: URL, host: str | None = None) -> str:
    host = host or url.raw_host or ""
    if ":" in host:
        host = f"[{host}]"
    return host if url.is_default_port() else f"{host}:{url.port}"


def normalize(href: str, base: str | None = None) -> str | None:
    """Return the canonical absolute form of ``href``, or None if not crawlable."""
    try:
        # Browsers strip surrounding whitespace and embedded tabs/newlines.
        href = href.strip().replace("\n", "").replace("\r", "").replace("\t", "")
        url = URL(href)
        if base is not None:
            url = URL(base).join(url)
        if url.scheme not in ("http", "https") or not url.raw_host:
            return None
        query = url.raw_query_string
        if any(_is_tracking(name) for name in url.query):
            # Filter the raw string so that other parameters are left untouched.
            query = "&".join(
                part
                for part in query.split("&")
                if not _is_tracking(part.partition("=")[0])
            )
        # Leaves out credentials, the fragment and a default port.
        text = f"{url.scheme}://{_host_port(url)}{url.raw_path or '/'}"
        if query:
            text += f"?{query}"
        text.encode("ascii")
    except (ValueError, TypeError):
        return None
    return text if len(text) <= MAX_URL_LENGTH else None


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def path_key(url: str) -> str:
    """Map a normalised URL to a key that sorts by domain hierarchy, then path.

    https://docs.example.com:8443/a?b=1 -> https:com.example.docs:8443/a?b=1
    """
    u = URL(url, encoded=True)
    host = u.raw_host or ""
    if not _is_ip(host):
        host = ".".join(reversed(host.split(".")))
    return f"{u.scheme}:{_host_port(u, host)}{u.raw_path_qs}"


def prefix_range(prefix: str) -> dict[str, str]:
    """MongoDB condition matching every string that starts with ``prefix``."""
    return {"$gte": prefix, "$lt": prefix[:-1] + chr(ord(prefix[-1]) + 1)}


def _bare(host: str) -> str:
    return host.removeprefix("www.")


@dataclass(frozen=True)
class Scope:
    """Decides which URLs belong to a crawl.

    mode: "host" (www. is ignored), "domain" (plus subdomains) or "path"
    (same host, under the seed's directory).
    """

    seed: str
    mode: str = "host"

    def __contains__(self, url: str) -> bool:
        seed, u = URL(self.seed, encoded=True), URL(url, encoded=True)
        want, have = _bare(seed.raw_host or ""), _bare(u.raw_host or "")
        if self.mode == "domain":
            return have == want or have.endswith("." + want)
        if have != want or seed.explicit_port != u.explicit_port:
            return False
        if self.mode == "path":
            directory = seed.raw_path.rpartition("/")[0] + "/"
            return u.raw_path.startswith(directory) or u.raw_path == seed.raw_path
        return True
