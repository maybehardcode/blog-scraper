# blog-scraper

Turn a blog/news article URL into a **clean, predictable JSON object** that a blog
front-end can consume. Built for the mods-site SEO blog pipeline: this script is the
scraper half; the JSON it emits (see `schema.json`) is the handoff contract for the
site builder.

## How it works

1. **Structured data first** — reads JSON-LD (`Article` / `NewsArticle` / `BlogPosting`
   / `CreativeWorkSeries`), Open Graph, Twitter Card, and `<meta>` tags. Most modern
   CMSs (including XenForo AMS, which powers the overtake.gg example) expose rich,
   reliable metadata here.
2. **DOM extraction** — locates the article body via known selectors with a generic
   readability-style density fallback, then cleans it (strips scripts/ads/share/nav,
   resolves relative + proxied links and lazy-loaded images) into **Markdown, plain
   text, and cleaned HTML**.

## Install

```bash
pip install -r requirements.txt
```

`requests` + `beautifulsoup4` are required. `markdownify` and `lxml` are optional but
recommended (better Markdown, faster parsing); the script falls back gracefully if
they're absent.

## Usage

**Single URL → stdout:**
```bash
python3 scrape_blog.py "https://www.overtake.gg/news/some-post.1234/"
```

**Single URL → file:**
```bash
python3 scrape_blog.py "<url>" --out post.json
```

**Batch (one URL per line; `#` lines ignored):**
```bash
python3 scrape_blog.py --batch urls.example.txt --out-dir out --combined out/all_posts.json
```

**As a library:**
```python
from scrape_blog import scrape_post
record = scrape_post("https://www.overtake.gg/news/some-post.1234/")
```

### Useful flags
| Flag | Effect |
|------|--------|
| `--out PATH` | Write JSON to a file (single mode) |
| `--out-dir DIR` | Output folder for batch mode (default `out`) |
| `--combined PATH` | Also write all batch records to one JSON array |
| `--compact` | Minified JSON (default is pretty) |
| `--no-html` | Omit `body.html` (keep markdown + text) |
| `--respect-robots` | **Skip** URLs disallowed by robots.txt (default: warn & proceed) |
| `--delay SECONDS` | Pause between batch requests (default `1.0`) |
| `--timeout` / `--retries` / `--user-agent` | Network tuning |

## Output

One object per post. Full field-by-field contract is in **`schema.json`**; a real
example is in **`sample_output.json`**. Top-level keys:

`source_url, canonical_url, scraped_at, site, title, alternative_titles, excerpt,
authors[], published_at, updated_at, language, hero_image, tags[], categories[],
body{markdown,text,html}, images[], embeds[], word_count, reading_time_min,
seo{meta_title,meta_description,keywords,canonical_url,open_graph,twitter,json_ld},
attribution, scraper`

> **For the site builder:** treat `schema.json` as the stable interface. Render from
> `body.markdown` (or `body.html`), use `seo.*` for the page's meta tags, and use
> `embeds[]` for video iframes (they're stripped out of the body HTML so you control
> how they render).

## ⚠️ Please read: robots.txt, SEO & copyright

- **robots.txt:** the scraper checks it on every request. By default it *warns and
  proceeds*; pass `--respect-robots` to honor it strictly. Note that **overtake.gg's
  robots.txt currently disallows crawling `/news/`** — respect site terms and rate
  limits, and prefer scraping content you own or have permission to use.
- **SEO reality check:** republishing other sites' articles verbatim **hurts** SEO —
  Google penalizes duplicate content — and raises copyright issues. This tool is best
  used to (a) structure *your own* posts into JSON, (b) gather research/inspiration,
  or (c) aggregate with clear attribution and a `rel=canonical` link back to the
  source. Every record carries an `attribution` block to make that easy.

## Notes
- XenForo `proxy.php` links are unwrapped to their real destinations.
- YouTube/Vimeo/Twitch iframes are captured in `embeds[]` with a `provider` hint.
- Dates are passed through as the site provides them (ISO 8601 where available).
