#!/usr/bin/env python3
"""Keep a permanent, de-duplicated record of every wine a store has offered.

The store feed only lists recent products, so wines drop out of data/catalog.json over time.
data/archive.json keeps each one. fetch.py calls record() on every run; entries are only ever
added or updated, never removed.

One entry per deal. A product id seen again updates its entry. A new id whose title and price
match an existing entry merges into it, since the store often lists the same wine twice at the
same price (a daily-offer copy and an orderable copy). The same wine at a different price is
a separate deal.

Run `python scripts/archive.py --backfill` to rebuild the archive from the git history of
data/catalog.json and data/notified.json (this deletes entries the history doesn't support, so
only do it on purpose).
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parent.parent
ARCHIVE = ROOT / "data" / "archive.json"
# Fields copied from a normalized product (see fetch.normalize) into its archive entry.
DETAILS = ("title", "vintage", "url", "image", "sku", "free_ship", "published_at")


def deal_key(title: str, price) -> str:
    return re.sub(r"\s+", " ", title).strip().casefold() + f"|{price}"


def is_marathon(product: dict) -> bool:
    return any(re.search("marathon", t, re.I) for t in product.get("tags") or [])


def load(path: Path = ARCHIVE) -> dict:
    if path.exists():
        return json.loads(path.read_text())
    return {"current": None, "offers": []}


def save(archive: dict, path: Path = ARCHIVE) -> None:
    archive["offers"].sort(key=lambda e: (when_offered(e), e["ids"][0]), reverse=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(archive, indent=1, ensure_ascii=False) + "\n")


def when_offered(entry: dict) -> str:
    """Best guess at when the deal ran, as a sortable UTC string."""
    if entry.get("featured"):
        return entry["featured"][0]
    return entry.get("first_seen") or ""


class Archive:
    def __init__(self, data: dict):
        self.data = data
        self.by_id = {i: e for e in data["offers"] for i in e["ids"]}
        self.by_key = {deal_key(e["title"], e["price"]): e for e in data["offers"]}

    def add(self, p: dict, now: str) -> dict:
        """Add or update the entry for normalized product p, seen at `now`."""
        # fetch.py stamps each product with the run that first found it; prefer that when it's earlier
        seen = min(p.get("first_seen") or now, now)
        entry = self.by_id.get(p["id"]) or self.by_key.get(deal_key(p["title"], p["price"]))
        if entry is None:
            entry = {"ids": [], "handles": [], "first_seen": seen, "featured": [], "statuses": [],
                     "marathon": False, "price": p["price"], "retail": p["retail"], "discount": p["discount"]}
            entry.update({k: p.get(k) for k in DETAILS})
            self.data["offers"].append(entry)
        if p["id"] not in entry["ids"]:
            entry["ids"].append(p["id"])
        if p["handle"] not in entry["handles"]:
            entry["handles"].append(p["handle"])
        if p["status"] not in entry["statuses"]:
            entry["statuses"].append(p["status"])
        entry["marathon"] = entry["marathon"] or is_marathon(p)
        if seen < entry["first_seen"]:
            entry["first_seen"] = seen
        for k in DETAILS:
            if entry.get(k) is None and p.get(k) is not None:
                entry[k] = p[k]
        # Price changes on the same listing are kept as history rather than as a new deal.
        if p["price"] is not None and (p["price"], p["retail"]) != (entry["price"], entry["retail"]):
            history = entry.setdefault("prices", [{"at": entry["first_seen"], "price": entry["price"], "retail": entry["retail"]}])
            history.append({"at": now, "price": p["price"], "retail": p["retail"]})
            entry.update(price=p["price"], retail=p["retail"], discount=p["discount"])
        self.by_id[p["id"]] = entry
        self.by_key.setdefault(deal_key(entry["title"], entry["price"]), entry)
        return entry

    def feature(self, p: dict, at: str, special: bool = False) -> None:
        entry = self.add(p, at)
        if at not in entry["featured"]:
            entry["featured"].append(at)
            entry["featured"].sort()
        entry["marathon"] = entry["marathon"] or special


def record(products: list[dict], offer: dict | None, lookup: Callable[[], dict | None], now: str,
           path: Path = ARCHIVE) -> dict:
    """Merge this run's products and featured offer into the archive. Returns the archive data.

    `lookup` returns the featured product's details and is only called when the offer changed.
    """
    archive = Archive(load(path))
    for p in products:
        if p.get("is_wine"):
            archive.add(p, now)
    handle = (offer or {}).get("handle")
    if handle and handle != archive.data.get("current"):
        featured = lookup()
        if featured is not None:  # otherwise try again next run
            archive.feature(featured, now, special="marathon" in ((offer or {}).get("collection") or ""))
            archive.data["current"] = handle
    save(archive.data, path)
    return archive.data


# ---------- one-off rebuild from git history ----------

def _git(*args: str) -> str:
    return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True, check=True).stdout


def _versions(path: str):
    for line in _git("log", "--reverse", "--format=%H %cI", "--", path).splitlines():
        sha, stamp = line.split()
        stamp = stamp.replace("+00:00", "Z")
        try:
            yield stamp, json.loads(_git("show", f"{sha}:{path}"))
        except (subprocess.CalledProcessError, json.JSONDecodeError):
            continue


def backfill(path: Path = ARCHIVE) -> dict:
    """Rebuild the archive from every committed version of the catalog and the Discord log."""
    archive = Archive({"current": None, "offers": []})
    latest: dict[str, dict] = {}  # handle -> product as last committed
    for stamp, catalog in _versions("data/catalog.json"):
        for p in catalog.get("products", []):
            p.setdefault("discount", None)
            p.setdefault("retail", None)
            if p.get("is_wine", True):
                archive.add(p, stamp)
            latest[p["handle"]] = p
    # notified.json lists each announced offer with the time it was announced.
    current = None
    for _, state in _versions("data/notified.json"):
        bottle = state.get("bottle", {})
        current = bottle.get("handle") or current
        for handle, at in bottle.get("sent", {}).items():
            if handle in latest:
                archive.feature(latest[handle], at, special=is_marathon(latest[handle]))
    archive.data["current"] = current
    save(archive.data, path)
    return archive.data


if __name__ == "__main__":
    if sys.argv[1:] == ["--backfill"]:
        data = backfill()
        print(f"{len(data['offers'])} deals, {sum(bool(e['featured']) for e in data['offers'])} featured")
    else:
        print(__doc__)
