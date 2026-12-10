"""Post to Discord when a store's featured offer changes.

Turned on by the DISCORD_WEBHOOK_URL environment variable (a GitHub Actions secret); without it
nothing is sent and nothing is recorded. data/notified.json remembers what each store was showing
and when each wine was announced, so every new offer is posted once.
"""
from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

STATE = Path(__file__).resolve().parent.parent / "data" / "notified.json"
STORE_NAMES = {"bottle": "Last Bottle", "bubbles": "Last Bubbles"}
EMOJI = {"bottle": "\N{WINE GLASS}", "bubbles": "\N{CLINKING GLASSES}"}
COLORS = {"bottle": 0x8E1B3A, "bubbles": 0xC9A227}
WEBHOOK = re.compile(r"https://(?:ptb\.|canary\.)?discord(?:app)?\.com/api/webhooks/\d+/[\w-]+")
REPEAT_AFTER = timedelta(hours=1)  # a wine that comes back sooner than this isn't announced again
FORGET_AFTER = timedelta(hours=24)


def when(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def dollars(value: float) -> str:
    return f"${value:,.2f}".removesuffix(".00")


def tracker_url(name: str) -> str | None:
    owner, _, repo = os.environ.get("GITHUB_REPOSITORY", "").partition("/")
    if not (owner and repo):
        return None
    return f"https://{owner.lower()}.github.io/{repo}/" + ("?store=bubbles" if name == "bubbles" else "")


def message(name: str, store: str, offer: dict, product: dict, now: str) -> dict:
    store_name = STORE_NAMES.get(name, name)
    collection = offer.get("collection") or ""
    label = "Marathon" if "marathon" in collection else "Special offer" if offer.get("special") else "Today's offer"

    price = product.get("price")
    headline = f"{EMOJI.get(name, '')} **{store_name}** {label}: {product['title']}"
    if price:
        headline += f" for {dollars(price)}" + (f" ({product['discount']}% off)" if product.get("discount") else "")
    if not product.get("available"):
        headline += " (sold out)"

    lines = []
    if price:
        line = f"**{dollars(price)}**"
        if product.get("retail") and product["retail"] > price:
            line += f"  ~~{dollars(product['retail'])}~~  {product['discount']}% off"
        lines.append(line)
    if product.get("free_ship"):
        lines.append("Ships free" if product["free_ship"] == 1 else f"Ships free with {product['free_ship']} bottles")
    if not product.get("available"):
        lines.append("Sold out")
    links = f"[Buy on {store_name}]({store}/)"  # the homepage always shows the current offer with its Buy button
    if tracker := tracker_url(name):
        links += f" · [Tracker]({tracker})"
    lines.append(links)

    embed = {
        "author": {"name": f"{store_name} · {label}"},
        "title": product["title"][:256],
        "url": store + "/",
        "description": "\n".join(lines),
        "color": COLORS.get(name, 0x555555),
        "timestamp": now,
    }
    if product.get("image"):
        embed["thumbnail"] = {"url": product["image"]}
    return {"content": headline[:2000], "embeds": [embed], "allowed_mentions": {"parse": []}}


def post(webhook: str, payload: dict) -> None:
    req = urllib.request.Request(
        webhook,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "DiscordBot (https://github.com, 1.0)"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        resp.read()


def announce(name: str, store: str, offer: dict | None, lookup: Callable[[], dict | None], now: str) -> None:
    """Best effort: never raises, so a Discord problem can't stop the catalog from deploying.

    `lookup` returns the featured product's details; it's only called when there's something to announce.
    """
    try:
        _announce(name, store, offer, lookup, now)
    except Exception as err:  # noqa: BLE001
        print(f"{name}: Discord notification skipped ({err!r})", file=sys.stderr)


def _announce(name: str, store: str, offer: dict | None, lookup: Callable[[], dict | None], now: str) -> None:
    webhook = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if not webhook or not offer or not offer.get("handle"):
        return
    if not WEBHOOK.fullmatch(webhook):
        print("DISCORD_WEBHOOK_URL doesn't look like a Discord webhook URL; not sending.", file=sys.stderr)
        return

    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    mine = state.get(name, {})
    handle = offer["handle"]
    if handle == mine.get("handle"):
        return

    sent = {h: t for h, t in mine.get("sent", {}).items() if when(now) - when(t) < FORGET_AFTER}
    if handle in sent and when(now) - when(sent[handle]) < REPEAT_AFTER:
        print(f"{name}: the offer went back to {handle}, announced at {sent[handle]}; not repeating it.")
    elif (product := lookup()) is None:
        print(f"{name}: no product data for the new offer {handle} yet; will try again next run.", file=sys.stderr)
        return
    else:
        try:
            post(webhook, message(name, store, offer, product, now))
        except urllib.error.HTTPError as err:
            print(f"{name}: Discord refused the message (HTTP {err.code}); will retry next run.", file=sys.stderr)
            return
        except Exception as err:  # noqa: BLE001
            print(f"{name}: couldn't reach Discord ({type(err).__name__}); will retry next run.", file=sys.stderr)
            return
        sent[handle] = now
        print(f"{name}: announced {product['title']} on Discord.")

    state[name] = {"handle": handle, "sent": sent}
    STATE.write_text(json.dumps(state, indent=1, ensure_ascii=False) + "\n")
