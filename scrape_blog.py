#!/usr/bin/env python3
"""
blog-scraper — turn a blog/news article URL into a clean, structured JSON object.

Designed for a modding-site blog pipeline: this script scrapes a post and emits a
predictable JSON record that a separate blog front-end can consume.

Strategy (robust across sites):
  1. Structured data first — parse JSON-LD (Article/NewsArticle/BlogPosting/
     CreativeWorkSeries), Open Graph, Twitter Card, and standard <meta> tags.
  2. DOM extraction — find the main article body via known selectors (incl.
     XenForo AMS) with a generic readability-style density fallback, then clean
     it into HTML / Markdown / plain text.

Required deps:   requests, beautifulsoup4
Optional deps:   markdownify (nicer Markdown), lxml (faster/robust parsing)
                 Both are used automatically if installed; safe fallbacks exist.

Usage:
  python3 scrape_blog.py <url> [--out post.json] [--pretty]
  python3 scrape_blog.py --batch urls.txt [--out-dir out] [--combined all.json]
  python3 scrape_blog.py <url> --respect-robots      # skip if robots.txt disallows
  python3 scrape_blog.py <url> --html                 # include cleaned body HTML

As a library:
  from scrape_blog import scrape_post
  record = scrape_post("https://example.com/news/some-post")
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlparse, parse_qs, unquote
from urllib import robotparser

import requests
from bs4 import BeautifulSoup

# ---- optional deps (graceful fallback) --------------------------------------
try:
    from markdownify import markdownify as _md
    _HAVE_MD = True
except Exception:  # pragma: no cover
    _HAVE_MD = False

try:
    import lxml  # noqa: F401
    _PARSER = "lxml"
except Exception:
    _PARSER = "html.parser"

SCRAPER_NAME = "blog-scraper"
SCRAPER_VERSION = "1.0.0"
DEFAULT_UA = (
    "Mozilla/5.0 (compatible; BlogScraperBot/%s; +https://example.com/bot)"
    % SCRAPER_VERSION
)
WORDS_PER_MINUTE = 200

# Ordered candidate selectors for the main article body. First hit wins.
BODY_SELECTORS = [
    ".articleBody-main .bbWrapper",   # XenForo AMS (overtake.gg)
    "article .bbWrapper",
    ".bbWrapper",
    "[itemprop='articleBody']",
    "article .entry-content",
    "article .post-content",
    ".article-content",
    ".entry-content",
    ".post-content",
    ".post-body",
    "main article",
    "article",
]

# Tags / class fragments to strip from the extracted body.
_STRIP_TAGS = ["script", "style", "noscript", "form", "button", "svg"]
_STRIP_CLASS_FRAGMENTS = [
    "share", "social", "newsletter", "subscribe", "related", "promo", "promoted",
    "advert", "-ad", "ad-", "ads-", "sponsor", "signature", "breadcrumb",
    "pagination", "comment", "cookie", "tooltip", "modal", "js-share",
]
# Attribute whitelist per tag when cleaning HTML output.
_ATTR_WHITELIST = {
    "a": ["href", "title"],
    "img": ["src", "alt", "title"],
    "iframe": ["src", "title"],
    "td": ["colspan", "rowspan"],
    "th": ["colspan", "rowspan"],
}


# =============================================================================
# Fetching
# =============================================================================
def fetch(
    url: str,
    *,
    timeout: int = 30,
    retries: int = 3,
    user_agent: str = DEFAULT_UA,
    session: Optional[requests.Session] = None,
) -> Tuple[str, str]:
    """Fetch a URL politely with retries. Returns (final_url, html)."""
    sess = session or requests.Session()
    headers = {
        "User-Agent": user_agent,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    last_err: Optional[Exception] = None
    for attempt in range(1, retries + 1):
        try:
            resp = sess.get(url, headers=headers, timeout=timeout)
            resp.raise_for_status()
            resp.encoding = resp.encoding or resp.apparent_encoding
            return str(resp.url), resp.text
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            if attempt < retries:
                time.sleep(min(2 ** attempt, 8))
    raise RuntimeError("Failed to fetch %s after %d attempts: %s" % (url, retries, last_err))


def robots_allows(url: str, user_agent: str = DEFAULT_UA) -> Optional[bool]:
    """Return True/False if robots.txt has an opinion, None if it can't be read."""
    try:
        parts = urlparse(url)
        robots_url = "%s://%s/robots.txt" % (parts.scheme, parts.netloc)
        rp = robotparser.RobotFileParser()
        rp.set_url(robots_url)
        rp.read()
        return rp.can_fetch(user_agent, url)
    except Exception:  # noqa: BLE001
        return None


# =============================================================================
# Structured-data extraction
# =============================================================================
def parse_jsonld(soup: BeautifulSoup) -> List[Dict[str, Any]]:
    """Return a flat list of all JSON-LD objects (expanding @graph)."""
    out: List[Dict[str, Any]] = []
    for tag in soup.find_all("script", attrs={"type": "application/ld+json"}):
        raw = tag.string or tag.get_text() or ""
        raw = raw.strip()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except Exception:
            # Some sites concatenate multiple objects; try a lenient split.
            try:
                data = json.loads(re.sub(r"}\s*{", "},{", raw).join(("[", "]")))
            except Exception:
                continue
        for obj in _iter_jsonld(data):
            out.append(obj)
    return out


def _iter_jsonld(data: Any):
    if isinstance(data, list):
        for item in data:
            yield from _iter_jsonld(item)
    elif isinstance(data, dict):
        if "@graph" in data and isinstance(data["@graph"], list):
            for item in data["@graph"]:
                yield from _iter_jsonld(item)
        else:
            yield data


_ARTICLE_TYPES_PRIORITY = [
    "NewsArticle", "BlogPosting", "Article", "Report",
    "CreativeWorkSeries", "WebPage", "CreativeWork",
]


def pick_article_jsonld(objs: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Choose the most article-like JSON-LD object."""
    def types_of(o: Dict[str, Any]) -> List[str]:
        t = o.get("@type", [])
        return t if isinstance(t, list) else [t]

    for wanted in _ARTICLE_TYPES_PRIORITY:
        for o in objs:
            if wanted in types_of(o):
                return o
    return objs[0] if objs else None


def _jsonld_author(obj: Dict[str, Any]) -> List[Dict[str, Any]]:
    raw = obj.get("author") or obj.get("creator")
    authors: List[Dict[str, Any]] = []
    if raw is None:
        return authors
    items = raw if isinstance(raw, list) else [raw]
    for it in items:
        if isinstance(it, dict):
            name = it.get("name")
            if name:
                authors.append({"name": str(name).strip(),
                                "url": it.get("url"), "bio": None})
        elif isinstance(it, str) and it.strip():
            authors.append({"name": it.strip(), "url": None, "bio": None})
    return authors


def _jsonld_image(obj: Dict[str, Any]) -> Optional[str]:
    for key in ("image", "thumbnailUrl", "thumbnail"):
        val = obj.get(key)
        if isinstance(val, str) and val:
            return val
        if isinstance(val, dict) and val.get("url"):
            return val["url"]
        if isinstance(val, list) and val:
            first = val[0]
            if isinstance(first, str):
                return first
            if isinstance(first, dict) and first.get("url"):
                return first["url"]
    return None


def meta_content(soup: BeautifulSoup, *, prop: Optional[str] = None,
                 name: Optional[str] = None) -> Optional[str]:
    if prop:
        tag = soup.find("meta", attrs={"property": prop})
        if tag and tag.get("content"):
            return tag["content"].strip()
    if name:
        tag = soup.find("meta", attrs={"name": name})
        if tag and tag.get("content"):
            return tag["content"].strip()
    return None


def collect_meta_namespace(soup: BeautifulSoup, prefix: str) -> Dict[str, str]:
    """Collect all <meta property=prefix:*> (e.g. og:, twitter:) into a dict."""
    out: Dict[str, str] = {}
    for tag in soup.find_all("meta"):
        key = tag.get("property") or tag.get("name") or ""
        if key.startswith(prefix) and tag.get("content"):
            out[key[len(prefix):]] = tag["content"].strip()
    return out


# =============================================================================
# Body extraction & cleaning
# =============================================================================
def _class_str(el) -> str:
    attrs = getattr(el, "attrs", None) or {}
    cls = attrs.get("class")
    return " ".join(cls) if isinstance(cls, list) else (cls or "")


def pick_main_node(soup: BeautifulSoup):
    """Find the main article-body node via selectors, then density fallback."""
    for sel in BODY_SELECTORS:
        node = soup.select_one(sel)
        if node and len(node.get_text(strip=True)) > 120:
            return node
    return _density_fallback(soup)


def _density_fallback(soup: BeautifulSoup):
    """Pick the block element with the most paragraph-rich text."""
    best, best_score = None, 0.0
    for el in soup.find_all(["article", "main", "section", "div"]):
        paras = el.find_all("p", recursive=False) or el.find_all("p")
        if not paras:
            continue
        text_len = sum(len(p.get_text(strip=True)) for p in paras)
        score = text_len + 25 * len(paras)
        if score > best_score:
            best, best_score = el, score
    return best


def _resolve_href(a_tag, base_url: str) -> str:
    """Resolve a link, preferring the real destination over XenForo proxy.php."""
    href = (a_tag.get("href") or "").strip()
    if href and "proxy.php" not in href and href.startswith(("http://", "https://")):
        return href
    proxy = href or (a_tag.get("data-proxy-href") or "")
    if "proxy.php" in proxy:
        q = parse_qs(urlparse(proxy).query)
        if "link" in q and q["link"]:
            return unquote(q["link"][0])
    return urljoin(base_url, href) if href else ""


def _resolve_img(img_tag, base_url: str) -> str:
    src = (img_tag.get("src") or img_tag.get("data-src")
           or img_tag.get("data-url") or img_tag.get("data-lazy-src") or "").strip()
    return urljoin(base_url, src) if src else ""


def clean_body(node, base_url: str):
    """Return a cleaned fresh fragment (root tag) for the article body."""
    frag = BeautifulSoup(str(node), _PARSER)
    root = frag.find(True)
    if root is None:
        return frag

    for tag in list(root.find_all(_STRIP_TAGS)):
        try:
            tag.decompose()
        except Exception:
            pass

    # Gather-then-remove: decomposing while iterating invalidates node refs.
    to_remove = [el for el in root.find_all(True)
                 if any(fr in _class_str(el).lower() for fr in _STRIP_CLASS_FRAGMENTS)]
    for el in to_remove:
        if el is root:
            continue
        try:
            el.decompose()
        except Exception:
            pass

    # Attribute cleaning over the remaining live nodes (no decompose here).
    for el in root.find_all(True):
        if el.name == "a":
            resolved = _resolve_href(el, base_url)
            el.attrs = {"href": resolved} if resolved else {}
        elif el.name == "img":
            resolved = _resolve_img(el, base_url)
            alt = el.get("alt", "")
            el.attrs = {"src": resolved}
            if alt:
                el.attrs["alt"] = alt
        elif el.name == "iframe":
            src = urljoin(base_url, el.get("src", ""))
            el.attrs = {"src": src} if src else {}
        else:
            keep = _ATTR_WHITELIST.get(el.name, [])
            el.attrs = {k: v for k, v in el.attrs.items() if k in keep}

    # drop empty wrappers (no text, no media) — gather then remove
    empties = [el for el in root.find_all(["div", "span", "p"])
               if not el.get_text(strip=True) and not el.find(["img", "iframe"])]
    for el in empties:
        if el is root:
            continue
        try:
            el.decompose()
        except Exception:
            pass
    return root


def node_to_markdown(root) -> str:
    html = root.decode_contents()
    if _HAVE_MD:
        md = _md(html, heading_style="ATX", bullets="-", strip=["iframe"])
    else:
        md = _basic_markdown(root)
    md = re.sub(r"\n{3,}", "\n\n", md).strip()
    return md


def _basic_markdown(root) -> str:
    """Minimal HTML->Markdown fallback when markdownify isn't installed."""
    parts: List[str] = []
    for el in root.children:
        name = getattr(el, "name", None)
        if name is None:
            txt = str(el).strip()
            if txt:
                parts.append(txt)
            continue
        text = el.get_text(" ", strip=True)
        if not text:
            continue
        if name in ("h1", "h2", "h3", "h4", "h5", "h6"):
            parts.append("#" * int(name[1]) + " " + text)
        elif name in ("ul", "ol"):
            for li in el.find_all("li", recursive=False):
                parts.append("- " + li.get_text(" ", strip=True))
        elif name == "blockquote":
            parts.append("> " + text)
        else:
            parts.append(text)
    return "\n\n".join(parts)


def extract_images(root, base_url: str) -> List[Dict[str, Any]]:
    images: List[Dict[str, Any]] = []
    seen = set()
    for img in root.find_all("img"):
        url = _resolve_img(img, base_url)
        if not url or url in seen:
            continue
        seen.add(url)
        caption = None
        fig = img.find_parent("figure")
        if fig:
            cap = fig.find("figcaption")
            if cap:
                caption = cap.get_text(" ", strip=True)
        images.append({"url": url, "alt": img.get("alt") or None, "caption": caption})
    return images


def extract_embeds(root, base_url: str) -> List[Dict[str, Any]]:
    embeds: List[Dict[str, Any]] = []
    seen = set()
    for ifr in root.find_all("iframe"):
        src = urljoin(base_url, ifr.get("src", ""))
        if not src or src in seen:
            continue
        seen.add(src)
        host = urlparse(src).netloc.lower()
        provider = None
        if "youtube" in host or "youtu.be" in host:
            provider = "youtube"
        elif "vimeo" in host:
            provider = "vimeo"
        elif "twitch" in host:
            provider = "twitch"
        embeds.append({"type": "iframe", "url": src, "provider": provider})
    return embeds


# =============================================================================
# Misc helpers
# =============================================================================
def domain_of(url: str) -> str:
    net = urlparse(url).netloc.lower()
    return net[4:] if net.startswith("www.") else net


def first_time_datetime(soup: BeautifulSoup) -> Optional[str]:
    t = soup.find("time")
    if t and t.get("datetime"):
        return t["datetime"].strip()
    return None


def split_keywords(value: Any) -> List[str]:
    if not value:
        return []
    if isinstance(value, list):
        items = value
    else:
        items = re.split(r"[,;]", str(value))
    out, seen = [], set()
    for it in items:
        k = str(it).strip()
        if k and k.lower() not in seen:
            seen.add(k.lower())
            out.append(k)
    return out


def extract_tags(soup: BeautifulSoup, jsonld_keywords: Any) -> List[str]:
    tags = [a.get_text(strip=True) for a in soup.select(".tagList a")]
    tags = [t for t in tags if t]
    if not tags:
        tags = split_keywords(jsonld_keywords)
    # de-dupe case-insensitively, preserve order
    out, seen = [], set()
    for t in tags + split_keywords(jsonld_keywords):
        if t.lower() not in seen:
            seen.add(t.lower())
            out.append(t)
    return out


def extract_categories(soup: BeautifulSoup) -> List[str]:
    cats: List[str] = []
    for crumb in soup.select(".p-breadcrumbs li, nav.breadcrumb a, .breadcrumbs a"):
        txt = crumb.get_text(strip=True)
        if txt and txt.lower() not in ("home", "forums", "news"):
            cats.append(txt)
    # de-dupe preserve order
    out, seen = [], set()
    for c in cats:
        if c.lower() not in seen:
            seen.add(c.lower())
            out.append(c)
    return out


def author_bio(soup: BeautifulSoup) -> Optional[str]:
    el = soup.select_one(".articleBody-aboutAuthor")
    if el:
        txt = el.get_text(" ", strip=True)
        return txt or None
    return None


# =============================================================================
# Main assembly
# =============================================================================
def scrape_post(
    url: str,
    *,
    timeout: int = 30,
    retries: int = 3,
    user_agent: str = DEFAULT_UA,
    respect_robots: bool = False,
    include_html: bool = True,
    session: Optional[requests.Session] = None,
) -> Dict[str, Any]:
    """Scrape a single blog/article URL and return a structured record."""
    allowed = robots_allows(url, user_agent)
    if allowed is False:
        msg = "robots.txt disallows scraping %s" % url
        if respect_robots:
            raise PermissionError(msg)
        sys.stderr.write("WARNING: %s (proceeding; use --respect-robots to skip)\n" % msg)

    final_url, html = fetch(url, timeout=timeout, retries=retries,
                            user_agent=user_agent, session=session)
    soup = BeautifulSoup(html, _PARSER)

    jsonld_objs = parse_jsonld(soup)
    article = pick_article_jsonld(jsonld_objs) or {}

    og = collect_meta_namespace(soup, "og:")
    twitter = collect_meta_namespace(soup, "twitter:")

    # ---- title -------------------------------------------------------------
    title = (
        article.get("headline")
        or og.get("title")
        or meta_content(soup, prop="og:title")
        or (soup.title.get_text(strip=True) if soup.title else None)
    )
    alt_titles = []
    for cand in (article.get("name"), article.get("alternativeHeadline"),
                 twitter.get("title")):
        if cand and cand != title and cand not in alt_titles:
            alt_titles.append(cand)

    # ---- description / excerpt --------------------------------------------
    excerpt = (
        article.get("description")
        or meta_content(soup, prop="og:description")
        or meta_content(soup, name="description")
    )

    # ---- dates -------------------------------------------------------------
    published = (
        article.get("datePublished") or article.get("dateCreated")
        or meta_content(soup, prop="article:published_time")
        or first_time_datetime(soup)
    )
    updated = (
        article.get("dateModified")
        or meta_content(soup, prop="article:modified_time")
        or published
    )

    # ---- authors -----------------------------------------------------------
    authors = _jsonld_author(article)
    if not authors:
        a = meta_content(soup, name="author") or article.get("author")
        if isinstance(a, str) and a.strip():
            authors = [{"name": a.strip(), "url": None, "bio": None}]
    bio = author_bio(soup)
    if authors and bio and not authors[0].get("bio"):
        authors[0]["bio"] = bio

    # ---- body --------------------------------------------------------------
    main_node = pick_main_node(soup)
    if main_node is None:
        raise RuntimeError("Could not locate article body for %s" % final_url)
    root = clean_body(main_node, final_url)
    body_html = root.decode_contents().strip()
    body_text = re.sub(r"\n{3,}", "\n\n",
                       root.get_text("\n", strip=True)).strip()
    body_markdown = node_to_markdown(root)
    word_count = len(re.findall(r"\b\w+\b", body_text))
    reading_time = max(1, math.ceil(word_count / WORDS_PER_MINUTE))

    images = extract_images(root, final_url)
    embeds = extract_embeds(root, final_url)

    # ---- hero image --------------------------------------------------------
    hero_url = (
        og.get("image")
        or _jsonld_image(article)
        or (images[0]["url"] if images else None)
    )
    hero_image = None
    if hero_url:
        hero_image = {
            "url": hero_url,
            "alt": og.get("image:alt") or twitter.get("image:alt"),
            "caption": None,
        }

    # ---- tags / categories -------------------------------------------------
    tags = extract_tags(soup, article.get("keywords"))
    categories = extract_categories(soup)

    canonical = None
    link = soup.find("link", attrs={"rel": "canonical"})
    if link and link.get("href"):
        canonical = link["href"].strip()
    canonical = canonical or og.get("url") or final_url

    site_name = og.get("site_name") or domain_of(final_url)
    language = (soup.html.get("lang") if soup.html else None) or \
        meta_content(soup, prop="og:locale")

    record: Dict[str, Any] = {
        "source_url": final_url,
        "canonical_url": canonical,
        "scraped_at": datetime.now(timezone.utc).isoformat(),
        "site": {"name": site_name, "domain": domain_of(final_url)},
        "title": title,
        "alternative_titles": alt_titles,
        "excerpt": excerpt,
        "authors": authors,
        "published_at": published,
        "updated_at": updated,
        "language": language,
        "hero_image": hero_image,
        "tags": tags,
        "categories": categories,
        "body": {
            "markdown": body_markdown,
            "text": body_text,
            "html": body_html if include_html else None,
        },
        "images": images,
        "embeds": embeds,
        "word_count": word_count,
        "reading_time_min": reading_time,
        "seo": {
            "meta_title": (soup.title.get_text(strip=True) if soup.title else None),
            "meta_description": meta_content(soup, name="description"),
            "keywords": split_keywords(article.get("keywords"))
            or split_keywords(meta_content(soup, name="keywords")),
            "canonical_url": canonical,
            "open_graph": og,
            "twitter": twitter,
            "json_ld": jsonld_objs,
        },
        "attribution": {
            "source_name": site_name,
            "source_url": canonical,
            "author": authors[0]["name"] if authors else None,
            "note": (
                "Scraped from a third-party source. Verify reuse rights before "
                "republishing. To stay SEO-safe, prefer original write-ups or "
                "link back with rel=canonical to the source rather than posting "
                "duplicate content."
            ),
        },
        "scraper": {
            "name": SCRAPER_NAME,
            "version": SCRAPER_VERSION,
            "strategy": "json-ld+meta+dom",
            "parser": _PARSER,
            "markdown_engine": "markdownify" if _HAVE_MD else "basic",
        },
    }
    return record


# =============================================================================
# CLI
# =============================================================================
def _slug_from_url(url: str) -> str:
    path = urlparse(url).path.strip("/")
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", path) or "post"
    return slug[-80:]


def _write_json(obj: Any, path: str, pretty: bool) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        if pretty:
            json.dump(obj, fh, ensure_ascii=False, indent=2)
        else:
            json.dump(obj, fh, ensure_ascii=False)
    print("wrote %s" % path)


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(
        description="Scrape a blog/article URL into a structured JSON object.")
    p.add_argument("url", nargs="?", help="Article URL to scrape")
    p.add_argument("--batch", help="File with one URL per line")
    p.add_argument("--out", help="Output JSON path (single-URL mode)")
    p.add_argument("--out-dir", default="out",
                   help="Output directory for batch mode (default: out)")
    p.add_argument("--combined",
                   help="Also write all batch records to one JSON array file")
    p.add_argument("--pretty", action="store_true", default=True,
                   help="Pretty-print JSON (default on)")
    p.add_argument("--compact", dest="pretty", action="store_false",
                   help="Minified JSON output")
    p.add_argument("--no-html", dest="html", action="store_false", default=True,
                   help="Omit cleaned body HTML from output")
    p.add_argument("--respect-robots", action="store_true",
                   help="Skip URLs disallowed by robots.txt (default: warn only)")
    p.add_argument("--delay", type=float, default=1.0,
                   help="Seconds to wait between batch requests (default: 1.0)")
    p.add_argument("--timeout", type=int, default=30)
    p.add_argument("--retries", type=int, default=3)
    p.add_argument("--user-agent", default=DEFAULT_UA)
    p.add_argument("--print", dest="to_stdout", action="store_true",
                   help="Print JSON to stdout instead of/along with writing")
    args = p.parse_args(argv)

    if not args.url and not args.batch:
        p.error("provide a URL or --batch <file>")

    common = dict(timeout=args.timeout, retries=args.retries,
                  user_agent=args.user_agent, respect_robots=args.respect_robots,
                  include_html=args.html)

    # ---- batch mode --------------------------------------------------------
    if args.batch:
        import os
        with open(args.batch, encoding="utf-8") as fh:
            urls = [ln.strip() for ln in fh
                    if ln.strip() and not ln.strip().startswith("#")]
        os.makedirs(args.out_dir, exist_ok=True)
        session = requests.Session()
        records = []
        for i, u in enumerate(urls, 1):
            print("[%d/%d] %s" % (i, len(urls), u))
            try:
                rec = scrape_post(u, session=session, **common)
            except Exception as exc:  # noqa: BLE001
                sys.stderr.write("  ERROR: %s\n" % exc)
                continue
            records.append(rec)
            _write_json(rec, os.path.join(args.out_dir,
                        _slug_from_url(u) + ".json"), args.pretty)
            if i < len(urls) and args.delay:
                time.sleep(args.delay)
        if args.combined:
            _write_json(records, args.combined, args.pretty)
        print("done: %d/%d succeeded" % (len(records), len(urls)))
        return 0

    # ---- single mode -------------------------------------------------------
    record = scrape_post(args.url, **common)
    if args.out:
        _write_json(record, args.out, args.pretty)
    if args.to_stdout or not args.out:
        print(json.dumps(record, ensure_ascii=False,
                         indent=2 if args.pretty else None))
    return 0


if __name__ == "__main__":
    sys.exit(main())
