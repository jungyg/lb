#!/usr/bin/env python3
"""Fetch the public Shopify product feeds of Last Bottle and Last Bubbles.

Writes two files per store:
  data/<catalog>.json   the products plus when they were fetched and the current offer; committed,
                        so git history records every change
  site/<site>.json      the same data, deployed to GitHub Pages

If a store can't be read (its bot protection has blocked this script before), the site files are written from
the last committed data instead, so the page and the archive still deploy, and the run exits 1.

Last Bottle's wines are also added to data/archive.json, a permanent de-duplicated record of every
deal (see archive.py), which is deployed to site/arxiv/ for the unlinked archive page.

When DISCORD_WEBHOOK_URL is set, a change of featured offer is also posted to Discord (see notify.py).
"""
from __future__ import annotations

import json
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import archive
import notify

ROOT = Path(__file__).resolve().parent.parent
# (store URL, committed catalog, deployed site data)
STORES = {
    "bottle": ("https://lastbottlewines.com", ROOT / "data" / "catalog.json", ROOT / "site" / "products.json"),
    "bubbles": ("https://lastbubbles.com", ROOT / "data" / "bubbles.json", ROOT / "site" / "bubbles.json"),
}
# Stores whose deals are archived: (committed archive, deployed copy for the archive page)
ARCHIVES = {"bottle": (ROOT / "data" / "archive.json", ROOT / "site" / "arxiv" / "offers.json")}
HEADERS = {"User-Agent": "Mozilla/5.0 (lb-catalog; GitHub Actions)", "Accept": "application/json"}
PAGE_SIZE = 250
MAX_PAGES = 40
STATUS_ORDER = ["dailyoffer", "pdp", "pastoffer", "upsell", "buyable"]
VINTAGE = re.compile(r"\b(19[5-9]\d|20[0-4]\d)\b")
OFFER_STATE = re.compile(r'<script type="application/json" id="OfferState">(.*?)</script>', re.S)


def fetch_page(store: str, page: int, attempts: int = 4) -> list[dict]:
    url = f"{store}/products.json?limit={PAGE_SIZE}&page={page}"
    for attempt in range(attempts):
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.load(resp)["products"]
        except urllib.error.HTTPError as err:
            if not (err.code == 429 or err.code >= 500) or attempt == attempts - 1:
                raise
        except urllib.error.URLError:
            if attempt == attempts - 1:
                raise
        time.sleep(5 * 2**attempt)
    raise RuntimeError("unreachable")


def fetch_all(store: str) -> list[dict]:
    products: list[dict] = []
    seen: set[int] = set()
    for page in range(1, MAX_PAGES + 1):
        batch = fetch_page(store, page)
        fresh = [p for p in batch if p["id"] not in seen]
        if not fresh:  # empty page, or the store ignores ?page= and repeats page 1
            break
        products.extend(fresh)
        seen.update(p["id"] for p in fresh)
        if len(batch) < PAGE_SIZE:
            break
        time.sleep(1)
    return products


def fetch_offer(store: str) -> dict | None:
    """Read which product the store's homepage features right now.

    The homepage's OfferState block names it: the first product of `collection`, which is
    "marathon" during a Marathon and "homepage" otherwise. Browsers can't read the homepage
    cross-origin, so the page relies on this to know which collection to watch live.
    Best effort: returns None rather than failing the run.
    """
    try:
        req = urllib.request.Request(store + "/", headers={**HEADERS, "Accept": "text/html"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            html = resp.read().decode("utf-8", "replace")
        state = json.loads(OFFER_STATE.search(html).group(1))
        collection = state.get("collection")
        return {
            "handle": state.get("handle"),
            "collection": collection if re.fullmatch(r"[a-z0-9-]+", collection or "") else None,
            "special": bool(state.get("specialMode")),
            "available": state.get("available"),
        }
    except Exception as err:  # noqa: BLE001 - any failure just means no offer hint this run
        print(f"{store}: couldn't read the homepage offer ({err!r})", file=sys.stderr)
        return None


def offer_product(store: str, offer: dict | None, products: list[dict]) -> dict | None:
    """The featured product's details: from the feed, or else the first product of the offer's collection."""
    if not offer or not offer.get("handle"):
        return None
    for p in products:
        if p["handle"] == offer["handle"]:
            return p
    if offer.get("collection"):
        try:
            url = f"{store}/collections/{offer['collection']}/products.json?limit=1"
            with urllib.request.urlopen(urllib.request.Request(url, headers=HEADERS), timeout=30) as resp:
                first = json.load(resp)["products"][:1]
            if first and first[0]["handle"] == offer["handle"]:
                return normalize(first[0], store)
        except Exception as err:  # noqa: BLE001
            print(f"{store}: couldn't read the {offer['collection']} collection ({err!r})", file=sys.stderr)
    return None


def parse_tags(raw) -> list[str]:
    if isinstance(raw, str):
        return [t.strip() for t in raw.split(",") if t.strip()]
    return list(raw or [])


def status_of(tags: list[str]) -> str:
    statuses = {t.split(":", 1)[1] for t in tags if t.startswith("status:")}
    for status in STATUS_ORDER:
        if status in statuses:
            return status
    return "sample" if "SAMPLE" in tags else "other"


def free_ship_min(tags: list[str]) -> int | None:
    counts = [int(t.split(":", 1)[1]) for t in tags if re.fullmatch(r"freeship:\d+", t)]
    return min(counts) if counts else None


def money(value) -> float | None:
    try:
        return float(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def pick_image(images: list[dict]) -> str | None:
    """Prefer the studio bottle shot; later images are usually the label or lifestyle photos."""
    srcs = [img.get("src") for img in sorted(images, key=lambda i: i.get("position") or 0) if img.get("src")]
    for src in srcs:
        name = src.rsplit("/", 1)[-1].lower()
        if "bottleshot" in name and "marathon" not in name:
            return src
    return srcs[0] if srcs else None


def is_wine(product_type: str, status: str) -> bool:
    """Last Bubbles leaves product_type blank on many of its wines, so blank counts as wine unless it's an add-on."""
    kind = product_type.lower()
    return "wine" in kind or "sparkling" in kind or (not kind and status not in ("upsell", "buyable"))


def normalize(p: dict, store: str) -> dict:
    tags = parse_tags(p.get("tags"))
    variants = p.get("variants") or [{}]
    in_stock = [v for v in variants if v.get("available")]
    v = (in_stock or variants)[0]
    price, retail = money(v.get("price")), money(v.get("compare_at_price"))
    discount = round(100 * (1 - price / retail)) if price and retail and retail > price else None
    vintages = VINTAGE.findall(p["title"])
    status = status_of(tags)
    return {
        "id": p["id"],
        "title": p["title"].strip(),
        "handle": p["handle"],
        "url": f"{store}/products/{p['handle']}",
        "status": status,
        "available": bool(in_stock),
        "price": price,
        "retail": retail,
        "discount": discount,
        "free_ship": free_ship_min(tags),
        "vintage": int(vintages[-1]) if vintages else None,
        "is_wine": is_wine(p.get("product_type") or "", status),
        "vendor": p.get("vendor"),
        "sku": v.get("sku"),
        "variant_id": v.get("id"),
        "image": pick_image(p.get("images") or []),
        "published_at": p.get("published_at"),
        "tags": tags,
    }


def update(name: str, store: str, catalog: Path, site_data: Path, now: str) -> bool:
    raw = fetch_all(store)
    if not raw:
        print(f"{name}: the feed returned no products; keeping the previous data.", file=sys.stderr)
        return False

    previous: dict[int, dict] = {}
    if catalog.exists():
        previous = {p["id"]: p for p in json.loads(catalog.read_text())["products"]}

    products = []
    for item in (normalize(p, store) for p in raw):
        prior = previous.get(item["id"])
        # On the very first run nothing counts as new; afterwards, unseen ids get a timestamp.
        item["first_seen"] = prior.get("first_seen") if prior else (now if previous else None)
        products.append(item)
    products.sort(key=lambda p: (p["published_at"] or "", p["id"]), reverse=True)

    offer = fetch_offer(store)
    catalog.parent.mkdir(parents=True, exist_ok=True)
    catalog.write_text(json.dumps({"updated": now, "offer": offer, "products": products}, indent=1, ensure_ascii=False) + "\n")
    site_data.parent.mkdir(parents=True, exist_ok=True)
    site_data.write_text(json.dumps({"updated": now, "offer": offer, "products": products}, ensure_ascii=False))

    counts: dict[str, int] = {}
    for p in products:
        counts[p["status"]] = counts.get(p["status"], 0) + 1
    print(f"{name}: {len(products)} products: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
    print(f"{name}: current offer {offer}")

    found: list = []  # offer_product may need a request, so look it up at most once per run
    def featured() -> dict | None:
        if not found:
            found.append(offer_product(store, offer, products))
        return found[0]

    if name in ARCHIVES:
        archived, archive_site = ARCHIVES[name]
        try:
            data = archive.record(products, offer, featured, now, archived)
        except Exception as err:  # noqa: BLE001 - the catalog still deploys; archive.py --backfill can recover from git
            print(f"{name}: archive not updated ({err!r})", file=sys.stderr)
            data = archive.load(archived)
        publish_archive(name, store, data, now)
        print(f"{name}: {len(data['offers'])} deals archived")
    notify.announce(name, store, offer, featured, now)
    return True


def publish_archive(name: str, store: str, data: dict, updated: str | None) -> None:
    archive_site = ARCHIVES[name][1]
    archive_site.parent.mkdir(parents=True, exist_ok=True)
    archive_site.write_text(json.dumps({"updated": updated, "store": store, "offers": data["offers"]}, ensure_ascii=False))


def fall_back(name: str, store: str, catalog: Path, site_data: Path) -> None:
    """Write the site files from the last committed data, which keeps its own fetch time and offer.

    The page still reads the store live from each visitor's browser and shows that when it's newer.
    """
    saved = json.loads(catalog.read_text()) if catalog.exists() else {"products": []}
    site_data.parent.mkdir(parents=True, exist_ok=True)
    site_data.write_text(json.dumps({"updated": saved.get("updated"), "offer": saved.get("offer"),
                                     "products": saved["products"]}, ensure_ascii=False))
    if name in ARCHIVES:
        publish_archive(name, store, archive.load(ARCHIVES[name][0]), saved.get("updated"))
    print(f"{name}: deployed the data saved at {saved.get('updated')}")


def main() -> int:
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    ok = []
    for name, (store, catalog, site_data) in STORES.items():
        try:
            ok.append(update(name, store, catalog, site_data, now))
        except Exception as err:  # noqa: BLE001 - one store failing shouldn't keep the other, or the page, from deploying
            print(f"::warning::{name}: couldn't update ({err!r})", file=sys.stderr)
            ok.append(False)
        if not ok[-1]:
            fall_back(name, store, catalog, site_data)
    return 0 if all(ok) else 1


if __name__ == "__main__":
    sys.exit(main())
