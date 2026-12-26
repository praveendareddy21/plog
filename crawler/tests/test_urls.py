import pytest

from webcrawler.urls import Scope, normalize, path_key, prefix_range


@pytest.mark.parametrize(
    "href, expected",
    [
        ("HTTP://Example.COM:80", "http://example.com/"),
        ("http://example.com?b=1", "http://example.com/?b=1"),
        ("https://[::1]:8443/x", "https://[::1]:8443/x"),
        ("http://example.com/a/../b/./c#frag", "http://example.com/b/c"),
        ("http://user:pw@example.com/", "http://example.com/"),
        ("http://example.com/a b", "http://example.com/a%20b"),
        ("http://example.com/%7euser", "http://example.com/~user"),
        ("http://example.com/a%2Fb", "http://example.com/a%2Fb"),
        ("http://example.com/?q=a%26b&x=1+2", "http://example.com/?q=a%26b&x=1+2"),
        ("http://example.com/?utm_source=x&b=2&a=%2B", "http://example.com/?b=2&a=%2B"),
        ("http://example.com/?gclid=x", "http://example.com/"),
        ("http://bücher.example/", "http://xn--bcher-kva.example/"),
        ("mailto:a@example.com", None),
        ("javascript:void(0)", None),
        ("http://", None),
        ("http://[bad/", None),
        ("http://example.com/" + "a" * 3000, None),
    ],
)
def test_normalize(href, expected):
    assert normalize(href) == expected


@pytest.mark.parametrize(
    "href, expected",
    [
        ("../x", "http://e.com/a/x"),
        ("?p=2", "http://e.com/a/b/c?p=2"),
        ("//cdn.com/x.js", "http://cdn.com/x.js"),
        (" /x\n", "http://e.com/x"),
        ("#top", "http://e.com/a/b/c"),
    ],
)
def test_normalize_relative(href, expected):
    assert normalize(href, "http://e.com/a/b/c") == expected


def test_normalize_is_idempotent():
    once = normalize("http://example.com/é%20%zz?q=ü|x")
    assert once and normalize(once) == once


def test_path_key():
    assert path_key("https://docs.example.com/a/b?x=1") == "https:com.example.docs/a/b?x=1"
    assert path_key("http://example.com:8080/") == "http:com.example:8080/"
    assert path_key("http://127.0.0.1:80/x") == "http:127.0.0.1/x"
    assert path_key("http://[::1]/x") == "http:[::1]/x"


def test_prefix_range_matches_startswith():
    bounds = prefix_range("https:com.example/a/")
    for key in ("https:com.example/a/", "https:com.example/a/é", "https:com.example/a/z/z"):
        assert bounds["$gte"] <= key < bounds["$lt"]
    for key in ("https:com.example/a", "https:com.example/b", "https:com.example0/a/"):
        assert not bounds["$gte"] <= key < bounds["$lt"]


def test_scope():
    host = Scope("https://www.example.com/docs/index.html")
    assert "http://example.com/other" in host
    assert "https://api.example.com/" not in host
    assert "https://example.com:8443/" not in host

    domain = Scope("https://www.example.com/", "domain")
    assert "https://api.example.com/" in domain
    assert "https://notexample.com/" not in domain

    path = Scope("https://example.com/docs/index.html", "path")
    assert "https://example.com/docs/a/b" in path
    assert "https://example.com/docs2/" not in path
