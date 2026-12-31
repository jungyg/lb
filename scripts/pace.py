#!/usr/bin/env python3
"""Decide how often the catalog updates: about hourly, but every few minutes during a Marathon.

Reads only the committed data and prints `key=value` lines for $GITHUB_OUTPUT:
    due       the saved data is old enough to fetch again, or a Marathon is on
    marathon  a store features its Marathon, or its deals are rotating like one
    stale     the saved data is so old that failed fetches should be reported
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

DATA = Path(__file__).resolve().parent.parent / "data"
EVERY = timedelta(minutes=55)  # just under an hour, so a trigger on the hour isn't a minute too early
STALE = timedelta(hours=3)
# The store drops its marathon flag for the last stretch while deals still rotate every few
# minutes. A normal day features 1-4 deals, so this many in a few hours means it's still on.
ROTATING, WITHIN = 3, timedelta(hours=6)


def when(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def pace(catalogs: list[dict], offers: list[dict], now: datetime) -> dict[str, bool]:
    age = max((now - when(c["updated"]) if c.get("updated") else timedelta.max) for c in catalogs)
    flagged = any("marathon" in ((c.get("offer") or {}).get("collection") or "") for c in catalogs)
    recent = sum(any(timedelta(0) <= now - when(t) <= WITHIN for t in o.get("featured") or []) for o in offers)
    marathon = flagged or recent >= ROTATING
    return {"due": marathon or age >= EVERY, "marathon": marathon, "stale": age >= STALE}


def main() -> None:
    catalogs = [json.loads((DATA / f).read_text()) for f in ("catalog.json", "bubbles.json")]
    offers = json.loads((DATA / "archive.json").read_text())["offers"]
    for key, value in pace(catalogs, offers, datetime.now(timezone.utc)).items():
        print(f"{key}={str(value).lower()}")


if __name__ == "__main__":
    main()
