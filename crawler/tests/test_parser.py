import gzip

from webcrawler.parser import ASSET, PAGE, parse

URL = "http://e.com/dir/page"


def html(text, charset=None):
    return parse(text if isinstance(text, bytes) else text.encode(), URL, "text/html", charset)


def test_html_links():
    parsed = html("""
      <title> Hello
        world </title>
      <a href="a">x</a> <a href="mailto:x@e.com">m</a> <a href="">self</a>
      <img src="i.png" srcset="s1.png 1x, /s2.png 2x">
      <script src="//cdn.com/x.js"></script>
      <link rel="stylesheet" href="c.css"><link rel="canonical" href="/canon">
      <link rel="preconnect" href="//skip.com">
      <iframe src="frame"></iframe>
      <meta http-equiv="Refresh" content="5; URL='/next'">
      <style>@import "imp.css"; b { background: url(bg.png) }</style>
      <p style="background:url('st.png')">
    """)
    assert parsed.title == "Hello world"
    pages = {u for u, k in parsed.links.items() if k == PAGE}
    assets = {u for u, k in parsed.links.items() if k == ASSET}
    assert pages == {"http://e.com/dir/a", "http://e.com/dir/frame", "http://e.com/canon", "http://e.com/next"}
    assert assets == {
        "http://e.com/dir/i.png", "http://e.com/dir/s1.png", "http://e.com/s2.png",
        "http://cdn.com/x.js", "http://e.com/dir/c.css", "http://e.com/dir/imp.css",
        "http://e.com/dir/bg.png", "http://e.com/dir/st.png",
    }  # fmt: skip


def test_base_href():
    assert list(html('<base href="/root/"><a href="x">').links) == ["http://e.com/root/x"]


def test_page_wins_over_asset():
    assert html('<a href="x"></a><img src="x">').links == {"http://e.com/dir/x": PAGE}


def test_charsets():
    assert html('<meta charset="latin-1"><title>é</title>'.encode("latin-1")).title == "é"
    assert html("<title>é</title>".encode("utf-16"), "utf-16").title == "é"
    assert html("<title>é</title>", "no-such-charset").title == "é"


def test_css_ignores_comments_and_data_uris():
    css = b"/* url(no.png) */ a{b:url( 'y.png' )} c{d:url(data:image/png;base64,AA)}"
    assert parse(css, URL, "text/css", None).links == {"http://e.com/dir/y.png": ASSET}


def test_sitemap_plain_and_gzipped():
    body = b"<urlset><url><loc> http://e.com/?a=1&amp;b=2 </loc></url></urlset>"
    expected = {"http://e.com/?a=1&b=2": PAGE}
    assert parse(body, URL, "application/xml", None).links == expected
    gz = parse(gzip.compress(body), "http://e.com/s.xml.gz", "application/gzip", None)
    assert gz.links == expected
    assert parse(b"<rss><loc>http://e.com/</loc></rss>", URL, "text/xml", None).links == {}
