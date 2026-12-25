# scrapeapi

**Turn a website that has no API into one.** Give it an address, and get a REST API and a Python client for the data on that site.

[![tests](https://github.com/Drenii/scrapeapi/actions/workflows/tests.yml/badge.svg)](https://github.com/Drenii/scrapeapi/actions/workflows/tests.yml)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue)](https://www.python.org/downloads/)
[![Open in Colab](https://colab.research.google.com/assets/colab-badge.svg)](https://colab.research.google.com/github/Drenii/scrapeapi/blob/main/examples/demo.ipynb)
[![Open in GitHub Codespaces](https://img.shields.io/badge/Codespaces-open%20the%20studio-24292f?logo=github)](https://codespaces.new/Drenii/scrapeapi?quickstart=1)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

```
$ scrapeapi learn https://books.toscrape.com/ -o books.yaml

Read 9 page(s). What the site is made of:
  /catalogue/*/index.html  (37 seen)
      /product: 6 fields, learned from 3 pages
  /catalogue/category/books/*/index.html  (50 seen)
      /products_by_category: a list, 9 items on the page read

$ scrapeapi serve books.yaml
```

```
GET /products?page=2
GET /products_by_category?category=mystery_3
GET /product?url=/catalogue/a-light-in-the-attic_1000/index.html
```

- **No selectors to write and no AI key.** It finds the records, names their fields and works out the paging.
- **Uses the fastest source.** If the site has a JSON API, even a hidden one, scrapeapi reads that and not the HTML.
- **Notices when a site changes.** `check` says which fields broke, and `heal` looks for where they went.
- **You stay in control.** Every API is one readable YAML file that you can edit.

![The scrapeapi studio, showing an API generated from a bookshop](docs/studio.png)

## Contents

[Install](#install) · [Quick start](#quick-start) · [How it works](#how-it-works) · [Guide](#guide) · [What it can read](#what-it-can-read) · [Commands](#commands) · [Spec file](#spec-file) · [Responsible use](#responsible-use) · [Development](#development)

## Install

scrapeapi needs Python 3.10 or newer and is tested on Windows, macOS and Linux.

```
pip install "scrapeapi @ git+https://github.com/Drenii/scrapeapi"
```

Some websites load their data with JavaScript. To read those, add the browser support:

```
pip install "scrapeapi[render] @ git+https://github.com/Drenii/scrapeapi"
playwright install chromium
```

## Quick start

### Without installing anything

**The studio, in GitHub Codespaces.** [Open a codespace](https://codespaces.new/Drenii/scrapeapi?quickstart=1) and wait a few minutes while it sets itself up. The studio then opens in a tab next to the code. For a full browser window, open the **Ports** tab and click the globe next to port 8000.

It needs a GitHub account and counts towards your own Codespaces allowance, so [stop or delete the codespace](https://github.com/codespaces) when you are done. The studio is private to you: leave the port's visibility on **Private**.

**A short demo, in Google Colab.** [Open the demo in Google Colab](https://colab.research.google.com/github/Drenii/scrapeapi/blob/main/examples/demo.ipynb), enter a website, and run the steps. It needs a Google account. For a site that loads its data with JavaScript, tick **uses_javascript** in step 2.

### In the browser

```
scrapeapi studio
```

This opens a local web page. Paste an address, click **Generate API**, and try the endpoints. You can copy ready-made code, edit the spec, and download the data as JSON or CSV.

### On the command line

```
scrapeapi generate https://books.toscrape.com/ -o books.yaml    # build the API from one page
scrapeapi run books.yaml products page=2                        # call it
scrapeapi serve books.yaml                                      # serve it, with docs at http://127.0.0.1:8000/docs
```

### In Python

```python
from scrapeapi import Site, generate

spec = generate("https://books.toscrape.com/")
spec.save("books.yaml")

site = Site(spec)                                 # later: Site.load("books.yaml")
books = site.products(page=2)                     # a list of dicts
book = site.product(url=books[0]["url"])          # one dict, with every detail
for b in site.iterate("products", max_pages=3):   # follows the pages
    print(b["title"], b["price"]["amount"])
```

A record looks like this:

```json
{
  "title": "A Light in the Attic",
  "price": {"amount": 51.77, "currency": "£"},
  "url": "https://books.toscrape.com/catalogue/a-light-in-the-attic_1000/index.html",
  "image": "https://books.toscrape.com/media/cache/2c/da/2cdad67c44b002e7ead0cc35693c0e8b.jpg",
  "rating": 3
}
```

## How it works

```mermaid
flowchart LR
    A[Website address] --> B{Is there a<br/>faster source?}
    B -->|yes| C[API, hidden API,<br/>embedded JSON, data file]
    B -->|no| D[Detect the records<br/>in the HTML]
    C --> E[Spec file<br/>YAML]
    D --> E
    E --> F[REST API]
    E --> G[Python client]
    E --> H[check and heal]
    H -.->|repairs| E
```

### 1. Find the fastest source

HTML is the last resort. scrapeapi uses the first of these that works:

| Source | Found when | Why it is better than HTML |
|---|---|---|
| The site's own API | The address returns JSON, or the site links an OpenAPI description | Already structured |
| A data file | The address is a CSV, TSV, XML or JSON Lines file | Every record in one request |
| Shopify, WooCommerce, WordPress | The site runs on one of them | 100 to 250 records per request |
| The page's hidden API | JavaScript loads the data | The page is opened once in a browser to find the API, which is then called directly |
| Embedded JSON | The page carries its data in a script (Next.js, JSON-LD and others) | Complete records, no selectors to break |
| HTML | Nothing else works | |

RSS/Atom feeds and sitemaps are added as extra endpoints (`/feed`, `/sitemap`) when the site has them.

### 2. Detect the records

When only HTML is left, scrapeapi looks for the structure in it:

- **Lists.** It looks for blocks that repeat with the same inner structure, such as product cards or search results. Menus and footers count for less.
- **Tables.** Columns are named after their headers.
- **Articles.** A page that is mostly text gives its title, author, date and paragraphs.
- **Fields.** Inside the records, values that change from one to the next are data. Text that is the same everywhere, like "Add to cart", is dropped. Fields are named by what they are: `title`, `price`, `image`, `rating`.
- **Paging.** The "next" link becomes a `page` parameter.

### 3. Learn the rest of the site

`generate` works from one page. `learn` reads a sample of up to 25 and goes further:

1. It groups addresses by their shape: `/product/*`, `/category/*`, `/author/*`.
2. It compares a few pages of each shape. What differs between them is data, and what stays the same is the template.
3. Each kind of page becomes an endpoint. Lists get a parameter, as in `products_by_category(category)`.

These are rules, not an AI model. Each site is studied on its own.

## Guide

### Study a whole site

```
scrapeapi learn https://books.toscrape.com/ -o books.yaml
scrapeapi run books.yaml products_by_category category=mystery_3 --all-pages
```

Start from a section, such as `https://example.com/jobs/`, to study only that part. `learn` skips links that look like actions, such as "log in", "add to cart" or "delete".

### Ask for the content you want

Copy an example of each value from the page. scrapeapi finds the records that hold them, and uses your field names:

```
scrapeapi generate https://books.toscrape.com/ --want "book=A Light in the Attic" --want cost=51.77 --want rating
```

A name without an example, like `rating`, picks the detected field that fits it. In Python:

```python
generate("https://books.toscrape.com/", want={"book": "A Light in the Attic", "cost": "51.77", "rating": None})
```

### Get everything

`crawl` walks every page of the list, opens each item, and merges the two into one record per line:

```
scrapeapi crawl books.yaml -o books.jsonl
```

### Notice when a site changes

A selector that stops matching gives empty values, not an error. `check` calls each endpoint and compares the result with a baseline saved in the spec:

```
$ scrapeapi check books.yaml
books.yaml: BROKEN
  broken    /products  20 items
               price was filled on 100% of items, now 0%
  ok        /product  3 page(s) read
```

The exit code suits scheduled jobs: `0` works, `1` something is broken, `2` could not check (for example, the site is down). Use `--json` for other programs, and `--save-baseline` to accept the current state as normal, for example after you edit a spec or for an API made in the studio.

### Repair it

`heal` looks for where the lost data went and keeps your field names, so code that uses the API keeps working:

```
$ scrapeapi heal books.yaml
books.yaml: REPAIRED

  /products
    price: p.price_color  ->  p.cost
      confirmed: has 5 of 5 saved values, now e.g. '51.77'

  Nothing is saved yet. To save: scrapeapi heal books.yaml --apply
```

- **confirmed** means the new place holds values that were saved while the API worked.
- **likely** means the name and kind fit, but the values differ. Look at the example before you save.

Fields it cannot match are left alone and listed. With `--apply`, the old file is kept as `books.yaml.bak`. Paging is not tested, so try `page=2` after a larger repair.

## What it can read

| Works | Does not work |
|---|---|
| Shops, catalogues, directories, search results | Pages behind a login or paywall |
| Data tables | Sites that block programs (Cloudflare, captchas) |
| Articles and blogs | Pages the site's `robots.txt` closes to programs |
| JavaScript sites, with the browser support | PDF and Excel files, and text inside images |
| JSON, CSV, TSV, XML and JSON Lines files | |
| RSS/Atom feeds and sitemaps | |

No set of rules fits every website. Some pages come out incomplete or with odd field names such as `text_2`. Use `--want`, or edit the spec.

## Commands

| Command | What it does |
|---|---|
| `scrapeapi studio` | Open the web page to build and try APIs |
| `scrapeapi demo` | Run the studio as a public website, with limits for strangers |
| `scrapeapi generate URL` | Build an API from one page |
| `scrapeapi learn URL` | Study a site and build an API for all of it |
| `scrapeapi run SPEC ENDPOINT [key=value ...]` | Call an endpoint and print JSON |
| `scrapeapi crawl SPEC` | Fetch every item with its details |
| `scrapeapi serve SPEC` | Serve the REST API |
| `scrapeapi check SPEC ...` | Test whether saved APIs still work |
| `scrapeapi heal SPEC` | Repair an API after the site changed |
| `scrapeapi bench URL` | Compare the fastest source with HTML scraping |

Add `--help` to any of them for its options.

## Spec file

An API is one YAML file. If a field is wrong or missing, change it here. No code is needed.

```yaml
name: books_toscrape_com
base_url: https://books.toscrape.com
settings: {delay: 0.5, concurrency: 4, respect_robots: true}
endpoints:
  products:
    url: https://books.toscrape.com/catalogue/page-{page}.html
    params: {page: {type: int, default: 1}}
    items: li.col-lg-3                      # one element per record
    fields:
      title: {selector: h3 > a, attr: title}
      price: {selector: p.price_color, type: price}
      url:   {selector: h3 > a, attr: href, type: url}
```

Selectors are CSS, or XPath when they start with `./`. JSON sources use `path` instead of `selector`. Field types are `text`, `url`, `image`, `price`, `number`, `rating`, `table`, `html` and `raw`.

## Responsible use

scrapeapi is built to be a polite visitor. By default it:

- follows `robots.txt`, including `Crawl-delay`
- leaves at least 0.5 seconds between requests to a site, and slows down when the site asks
- reuses pages it has already read for 5 minutes
- reports sites that block programs, and does not try to get around the block

You are responsible for how you use it. Read a site's terms before you collect its data, and take care with personal data and copyrighted text.

The studio fetches any address it is given. It has no login, so keep it on your own computer or in a private codespace, and don't expose it to the internet. It refuses requests that other websites try to send to it.

To let strangers try it, run `scrapeapi demo` instead. Each visitor gets a separate studio that is kept in memory and deleted after an hour without use. The demo connects only to public internet addresses, limits requests, time and size, and has no browser and no spec editing. Run it as one process. [render.yaml](render.yaml) sets it up on Render.

## Development

```
git clone https://github.com/Drenii/scrapeapi
cd scrapeapi
pip install -e ".[dev]"
pytest
```

The tests run offline against fake websites. Bug reports are welcome in the [issues](https://github.com/Drenii/scrapeapi/issues). Please include the address that came out wrong and what you expected.

## License

[MIT](LICENSE)
