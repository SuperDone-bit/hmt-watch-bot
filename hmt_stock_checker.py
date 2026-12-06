"""Single-run HMT Watches Stock Checker for 24/7 GitHub Actions.

Checks https://www.hmtwatches.in/watches (and homepage) once per run,
compares against seen_in_stock.json, and posts to your Telegram Channel:
- "Found stock : <N>" with watch name, price, and direct link on restock
- "Stock Out!!" when previously in-stock watches sell out

Environment variables (set as GitHub Repository Secrets):
- TELEGRAM_BOT_TOKEN   : Bot token from @BotFather
- TELEGRAM_CHAT_ID     : Channel @username (e.g. @my_hmt_alerts) or numeric chat ID
- WATCH_KEYWORDS       : Optional comma-separated models (empty = all watches)
- SEND_TEST_MESSAGE    : Set to "true" to send a one-time test post to verify setup
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

BASE_URL = "https://www.hmtwatches.in"
WATCH_URLS = [
    "https://www.hmtwatches.in/watches",
    "https://www.hmtwatches.in/",
]

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
WATCH_KEYWORDS = [
    kw.strip().lower()
    for kw in os.getenv("WATCH_KEYWORDS", "").split(",")
    if kw.strip()
]
SEND_TEST_MESSAGE = os.getenv("SEND_TEST_MESSAGE", "false").strip().lower() == "true"
STATE_FILE = Path(os.getenv("HMT_STATE_FILE", "seen_in_stock.json"))
REQUEST_TIMEOUT = 25

UNAVAILABLE_MARKERS = (
    "out of stock",
    "coming soon",
    "sold out",
    "notify me",
)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-IN,en;q=0.9",
}


@dataclass(frozen=True)
class WatchItem:
    name: str
    price: str
    url: str

    @property
    def key(self) -> str:
        return self.url or self.name.lower()


def fetch_html(session: requests.Session, url: str) -> str:
    last_exc: Exception | None = None
    for attempt in range(1, 4):
        try:
            resp = session.get(url, headers=HEADERS, timeout=REQUEST_TIMEOUT)
            resp.raise_for_status()
            return resp.text
        except requests.RequestException as exc:
            last_exc = exc
            time.sleep(2**attempt)
    raise RuntimeError(f"Failed to fetch {url}: {last_exc}")


def parse_in_stock_watches(html: str, page_url: str) -> list[WatchItem]:
    soup = BeautifulSoup(html, "html.parser")
    results: dict[str, WatchItem] = {}

    product_links = soup.find_all(
        "a", href=re.compile(r"(?:product_overview|product-details)", re.I)
    )
    for link in product_links:
        card = link.find_parent(["div", "li", "article"]) or link.parent
        container = card
        for _ in range(3):
            if container is None:
                break
            text_blob = " ".join(container.get_text(" ", strip=True).split())
            if re.search(r"(?:RS\.?|₹)\s*\d+", text_blob, re.I):
                break
            container = container.parent

        card_el = container or card or link
        card_text = " ".join(card_el.get_text(" ", strip=True).split())
        lower_text = card_text.lower()

        if any(marker in lower_text for marker in UNAVAILABLE_MARKERS):
            continue

        raw_name = " ".join(link.get_text(" ", strip=True).split())
        if not raw_name or raw_name.lower() in {"quick view", "view", "add to cart"}:
            heading = card_el.find(["h1", "h2", "h3", "h4", "h5", "p", "span"])
            raw_name = (
                " ".join(heading.get_text(" ", strip=True).split())
                if heading
                else "HMT Watch"
            )

        price_match = re.search(
            r"(?:RS\.?|₹)\s*[\d,]+(?:\.\d{1,2})?", card_text, re.I
        )
        price = price_match.group(0) if price_match else "Price unavailable"
        href = link.get("href", "").strip()
        full_url = urljoin(BASE_URL, href) if href else page_url

        item = WatchItem(name=raw_name, price=price, url=full_url)
        results[item.key] = item

    return list(results.values())


def matches_keywords(item: WatchItem, keywords: Iterable[str]) -> bool:
    kws = [k for k in keywords if k]
    if not kws:
        return True
    haystack = f"{item.name} {item.url}".lower()
    return any(kw in haystack for kw in kws)


def send_telegram_message(session: requests.Session, text: str) -> None:
    api_url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text,
        "disable_web_page_preview": False,
    }
    resp = session.post(api_url, json=payload, timeout=REQUEST_TIMEOUT)
    if not resp.ok:
        raise RuntimeError(
            f"Telegram API error ({resp.status_code}): {resp.text}. "
            "Make sure the bot is an Admin of your channel with 'Post Messages' permission."
        )


def load_state() -> tuple[dict[str, str], bool]:
    if not STATE_FILE.exists():
        return {}, False
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        in_stock = data.get("in_stock", {})
        if isinstance(in_stock, dict):
            return {str(k): str(v) for k, v in in_stock.items()}, True
    except Exception:
        pass
    return {}, False


def save_state(in_stock: dict[str, str]) -> None:
    STATE_FILE.write_text(
        json.dumps({"in_stock": in_stock}, indent=2),
        encoding="utf-8",
    )


def format_restock_message(items: list[WatchItem]) -> str:
    lines = [f"Found stock : {len(items)}"]
    for item in items[:15]:
        lines.append(item.name)
        lines.append("")
        lines.append(f"{item.name} — {item.price}")
        lines.append(item.url)
        lines.append("")
    if len(items) > 15:
        lines.append(f"...and {len(items) - 15} more at {BASE_URL}/watches")
    return "\n".join(lines).strip()


def format_stock_out_message(sold_out_names: list[str], remaining_count: int) -> str:
    if remaining_count == 0:
        return "Stock Out!!"
    preview = ", ".join(sold_out_names[:5])
    extra = f" (+{len(sold_out_names) - 5} more)" if len(sold_out_names) > 5 else ""
    return f"Stock Out!! ({preview}{extra})"


def main() -> None:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        sys.exit(
            "Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID. "
            "Add them in GitHub repo Settings -> Secrets and variables -> Actions."
        )

    session = requests.Session()

    if SEND_TEST_MESSAGE:
        send_telegram_message(
            session,
            "Test successful! Your HMT Watch Updates bot is connected and running 24/7.",
        )
        print("Sent test message to", TELEGRAM_CHAT_ID)

    all_in_stock: dict[str, WatchItem] = {}
    for url in WATCH_URLS:
        html = fetch_html(session, url)
        for item in parse_in_stock_watches(html, url):
            all_in_stock[item.key] = item

    matched = [
        item
        for item in all_in_stock.values()
        if matches_keywords(item, WATCH_KEYWORDS)
    ]
    current_map = {item.key: item.name for item in matched}
    previous_map, was_initialized = load_state()

    newly_available = [item for item in matched if item.key not in previous_map]
    sold_out_names = [
        name for key, name in previous_map.items() if key not in current_map
    ]

    if newly_available:
        print(f"Found {len(newly_available)} newly available watch(es). Posting alert...")
        send_telegram_message(session, format_restock_message(newly_available))

    if was_initialized and sold_out_names:
        print(f"Detected {len(sold_out_names)} sold-out watch(es). Posting Stock Out!!")
        send_telegram_message(
            session, format_stock_out_message(sold_out_names, len(matched))
        )

    if not newly_available and not (was_initialized and sold_out_names):
        print(f"Check complete: {len(matched)} matching in-stock watch(es), no changes.")

    save_state(current_map)


if __name__ == "__main__":
    main()
