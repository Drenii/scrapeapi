# scrapeapi

Turn a website that has no API into one. Give it a URL, for example an online store's
product listing, and it works out what data is on the page and gives you:

- a **spec file** (YAML) describing the API, which you can read and edit
- a **Python client**: `site.products(page=2)`
- a **REST API** with interactive docs: `GET /products?page=2`

No AI key and no hand-written selectors are needed.

## Install

You need Python 3.10 or newer. It works on Windows, macOS and Linux.

```
pip install "scrapeapi @ git+https://github.com/Drenii/scrapeapi"
scrapeapi --version
```

For websites that build their pages with JavaScript, add the browser support:

```
pip install "scrapeapi[render] @ git+https://github.com/Drenii/scrapeapi"
playwright install chromium
```

## Studio (web page)

```powershell
scrapeapi studio            # opens http://127.0.0.1:8000 in your browser
```

Paste a URL and click **Generate API**. The page then lets you:

- call each endpoint and see the results as a table or JSON
- copy the live API URL (`/sites/<name>/products?page=2`) with curl, Python and JavaScript snippets
- fetch every page and download it all as JSON or CSV
- edit the spec to fix a field

Generated APIs are saved in `./apis/` and reloaded at the next start. The studio
fetches any URL you give it, so keep it on your own computer (the default
`127.0.0.1`) and don't expose it to the internet.

## Quick start

```powershell
scrapeapi generate https://books.toscrape.com/ -o books.yaml
scrapeapi run books.yaml products page=2
scrapeapi serve books.yaml          # open http://127.0.0.1:8000/docs
```

`generate` prints what it found:

```
/products(page=1)  fields: title, price, url, image, rating, availability
  20 items on page 1, first one:
  {"title": "A Light in the Attic", "price": {"amount": 51.77, "currency": "£"}, "rating": 3, ...}
/product(url)      fields: title, price, image, description, availability, specs
```

## Python

```python
from scrapeapi import Site, generate

spec = generate("https://books.toscrape.com/")   # or Site.load("books.yaml")
spec.save("books.yaml")

site = Site(spec)
books = site.products(page=2)                     # list of dicts
book = site.product(url=books[0]["url"])          # one dict, with a "specs" table
for b in site.iterate("products", max_pages=5):   # follows pagination
    print(b["title"], b["price"]["amount"])
```

## Fastest source first

Scraping HTML is the last resort. `generate` checks these sources in order and uses the first one that works:

| Source | When | Why it's faster |
|---|---|---|
| **The site's own API** | The URL is JSON, or the site links an OpenAPI/Swagger description | Already structured. Records are returned as the API sends them, with pagination added. Operations that need a key are left out. |
| **Shopify** `/products.json` | Shopify stores | 250 products per request |
| **WooCommerce Store API** | WooCommerce stores with the API enabled | 100 products per request |
| **WordPress REST API** | WordPress sites | 100 posts per request, trimmed with `_fields` to only what is read |
| **The page's hidden API** | Pages built by JavaScript | The page is opened once in a headless browser to see which JSON API it calls (scrolling triggers the next page, which reveals the paging). That API is then called directly, without a browser. GET and POST (JSON body) are both supported. Cookies and auth headers are never reused. |
| **Embedded JSON** | Next.js `__NEXT_DATA__`, `window.__INITIAL_STATE__`, `var data = [...]`, JSON-LD lists | Complete records in the same request, no CSS selectors to break |
| **HTML** | Anything else | CSS selectors, detected as described below |

Two more formats are added as extra endpoints when the site has them:

- **`/feed`**: the RSS/Atom feed (latest entries)
- **`/sitemap`**: every page address in `sitemap.xml`, following sitemap indexes and `.gz` files,
  filterable with `?match=/products/`

`spec.kind` and `spec.note` say which source was chosen, and `spec.formats` lists every
format found. Use `--html-only` to skip the search, or `--browser always|never` to control the
headless-browser look (default: only when the page itself has no data). The browser needs
`pip install playwright` and `playwright install chromium`.

## Everything: crawl

When there is a detail endpoint, the spec gets a crawl setup. Crawl walks every page of the
list (or the sitemap, if there is no list), fetches each item's details several at a time,
and merges the two:

```powershell
scrapeapi crawl books.yaml -o books.jsonl              # one JSON record per line
scrapeapi crawl books.yaml --max-items 100
```
```python
for book in Site.load("books.yaml").crawl():
    print(book["title"], book["price"], book["specs"]["UPC"])
```

In the studio, tick **With details** next to **Fetch all data**.

Compare the speeds on a real site:

```powershell
scrapeapi bench https://wordpress.org/news/ --pages 3
```
```
                           items  requests        KB  seconds  items/s
fastest source: wordpress     300         3       173      2.0    150.0
HTML scraping                  5         1       163      8.1      0.6
```

### Fetching

- HTTP/2, keep-alive connections and brotli/gzip compression.
- "Fetch all" requests several pages at once (`concurrency`, default 4). Request starts are
  still spaced by `delay` (default 0.5 s, or the site's robots.txt `Crawl-delay` if larger).
- On `429 Too Many Requests` or `503`, it waits as long as the site's `Retry-After` asks and
  keeps every later request to that site slower. If the site keeps refusing, it stops with a
  clear message.
- Sites behind bot protection (Cloudflare, DataDome, Akamai, PerimeterX) are reported as
  blocked. scrapeapi does not try to get around them.

## Check that it still works

Websites change, and a selector that stops matching gives empty values, not an error.
`check` calls every endpoint once and says what broke:

```powershell
scrapeapi check books.yaml       # one API
scrapeapi check apis             # every API in a folder
```
```
books.yaml: BROKEN
  broken    /products  20 items
               price was filled on 100% of items, now 0%
  ok        /product  3 page(s) read
```

It compares with a **baseline** that `generate` stores in the spec file: how many items there
were, and how often each field was filled. For a spec without one (made in the studio or by an older version),
or after you change a spec, store what the site returns now as the new normal:

```powershell
scrapeapi check books.yaml --save-baseline
```

The exit code makes it easy to run on a schedule: `0` works (there may be warnings), `1` something is broken,
`2` could not check, for example because the site is down. `--json` prints the result for other programs.

```python
from scrapeapi import check

report = check("books.yaml")
if not report.ok:
    for e in report.endpoints:
        print(e.name, e.status, e.problems, e.note)
```

## How HTML detection works

1. **Repeated blocks.** It finds groups of sibling elements that share a tag, classes and
   inner structure and contain links, images or prices. This catches product grids,
   search results and articles. Menus, footers and look-alike navigation are scored down.
2. **Fields.** Inside the cards it keeps values that appear in most cards and change from
   card to card. It names them by meaning: `title`, `price` (parsed into amount and
   currency), `old_price`, `url`, `image`, `rating`, and lists such as `tags`. It drops
   duplicates and constant text like "Add to cart".
3. **Pagination.** It finds the "next" link and turns it into a URL template
   (`page-{page}.html`, `?page={page}`). If it can't, it follows the next links instead.
4. **Detail pages.** It opens the first product and detects title, price, image,
   description, availability and spec tables. It also includes schema.org JSON-LD
   when the page has it.

All of this goes into the YAML spec. If a field is wrong or missing, edit its selector
(CSS, or XPath starting with `./`) and rerun. No code changes are needed.

## Spec format

```yaml
name: books_toscrape_com
base_url: https://books.toscrape.com
settings: {delay: 1.0, respect_robots: true, render_js: false, cache_ttl: 300}
endpoints:
  products:
    url: https://books.toscrape.com/catalogue/page-{page}.html
    params: {page: {type: int, default: 1}}
    items: li.col-lg-3.col-md-3.col-sm-4.col-xs-6   # one element per product
    fields:
      title: {selector: article.product_pod > h3 > a, attr: title}
      price: {selector: p.price_color, type: price}
      tags:  {selector: a.tag, many: true}
```

Field types: `text`, `url`, `image`, `price`, `number`, `rating`, `table`.

## Pages built with JavaScript

If `generate` finds nothing, the page probably loads its content with JavaScript. With the
browser support [installed](#install):

```powershell
scrapeapi generate https://example-store.com/shop --render-js
```

## Being a good citizen

By default scrapeapi obeys `robots.txt` (including `Crawl-delay`), spaces requests to a
site by at least 0.5 seconds, slows down when a site asks it to, caches pages for 5 minutes,
and only fetches URLs on the spec's own site. Check a site's
terms of service before scraping it, and don't use this to get around logins or paywalls.

## Development

```
git clone https://github.com/Drenii/scrapeapi
cd scrapeapi
pip install -e ".[dev]"
pytest
```

## License

[MIT](LICENSE)
