"""Foolproof HMT Watches Stock Checker for 24/7 GitHub Actions.

How this stays foolproof (no false alarms, no missed drops):
1. Full catalog discovery:
   - Fetches https://www.hmtwatches.in/watches plus Quartz, Automatic, and
     Mechanical category pages.
   - Also paginates HMT's AJAX `POST /filter_products` endpoint (simulating
     "Load More") using the live session cookies & CSRF token.
   - Supports ALL HMT product URL formats: `/product-<id>-...`,
     `/product_overview?id=...`, and `/product-details/...`.
2. Two-stage availability verification:
   - Stage 1 (Listing filter): Drops cards explicitly marked "Coming Soon",
     "Out Of Stock", "Sold Out", or "Notify Me".
   - Stage 2 (Product-page confirmation): Opens each candidate's individual
     product page, strips `<header>`, `<footer>`, and hidden modals (so HMT's
     misleading footer "Add To Cart" button can never trigger a false alarm),
     and confirms:
       a) No "Out of Stock" / "Coming Soon" / "Notify Me" text in the main
          product details area, AND
       b) An actual "Add To Cart" or "Buy Now" control is present.
3. Stable watch identity:
   - Tracks watches by numeric product ID (or normalized title) rather than
     encrypted `product_overview?id=...` URLs that HMT rotates.
4. Outage protection:
   - If the site is temporarily down or returns 0 total products, the script
     exits without overwriting state or sending fake "Stock Out!!" messages.

Environment variables (GitHub Repository Secrets):
- TELEGRAM_BOT_TOKEN   : Bot token from @BotFather
- TELEGRAM_CHAT_ID     : Channel @username (e.g. @HMT_Watches) or numeric ID
- WATCH_KEYWORDS       : Optional comma-separated models (empty = all watches)
- SEND_TEST_MESSAGE    : Set to "true" to send a one-time test post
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
from bs4 import BeautifulSoup, Tag

BASE_URL = "https://www.hmtwatches.in"
CATALOG_URLS = [
    "https://www.hmtwatches.in/watches",
    "https://www.hmtwatches.in/shop_type?type=shop_type&id=10",  # Quartz
    "https://www.hmtwatches.in/shop_type?type=shop_type&id=9",   # Automatic
    "https://www.hmtwatches.in/shop_type?type=shop_type&id=8",   # Mechanical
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
MAX_FILTER_PAGES = 12

UNAVAILABLE_MARKERS = (
    "out of stock",
    "coming soon",
    "sold out",
    "notify me",
)

POSITIVE_BUY_MARKERS = (
    "add to cart",
    "buy now",
    "add_cart(",
    "update_product_details_cart(",
)

PRODUCT_URL_RE = re.compile(
    r"(?:product-\d+-|product_overview|product-details)",
    re.I,
)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-IN,en;q=0.9",
}


@dataclass(frozen=True)
class WatchCandidate:
    stable_id: str
    name: str
    price: str
    url: str
    card_says_unavailable: bool


@dataclass(frozen=True)
class WatchItem:
    stable_id: str
    name: str
    price: str
    url: str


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


def extract_stable_id(url: str, card_html: str, name: str) -> str:
    """Build a stable watch key that doesn't change when HMT rotates URLs."""
    # Pattern 1: /product-1257-hmt-kedar-premium-gp-silver
    m = re.search(r"/product-(\d+)-", url, re.I)
    if m:
        return f"pid:{m.group(1)}"

    # Pattern 2: numeric product ID in JS handlers or data attributes
    m = re.search(
        r"(?:data-product-id|add_cart|add_wishlist|notify_me)\D{0,10}(\d{2,6})",
        card_html,
        re.I,
    )
    if m:
        return f"pid:{m.group(1)}"

    # Fallback: normalized watch name
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return f"name:{slug or url}"


def strip_noise_sections(soup: BeautifulSoup) -> BeautifulSoup:
    """Remove header, footer, scripts, and hidden quick-view modals."""
    for tag in soup.find_all(["header", "footer", "nav", "script", "style"]):
        tag.decompose()
    for modal in soup.select(".modal, [id*='modal'], [id*='quickview'], [class*='quick-view']"):
        modal.decompose()
    return soup


def parse_catalog_candidates(html: str, page_url: str) -> list[WatchCandidate]:
    """Extract all watch cards (both available & unavailable) from a listing HTML."""
    soup = strip_noise_sections(BeautifulSoup(html, "html.parser"))
    candidates: dict[str, WatchCandidate] = {}

    for link in soup.find_all("a", href=PRODUCT_URL_RE):
        href = (link.get("href") or "").strip()
        if not href:
            continue
        full_url = urljoin(BASE_URL, href)

        card: Tag | None = link.find_parent(["div", "li", "article"]) or link.parent
        container = card
        for _ in range(3):
            if container is None:
                break
            text_blob = " ".join(container.get_text(" ", strip=True).split())
            if re.search(r"(?:RS\.?|₹|MRP)\s*[\d,]+", text_blob, re.I):
                break
            container = container.parent

        card_el = container or card or link
        card_text = " ".join(card_el.get_text(" ", strip=True).split())
        lower_text = card_text.lower()

        raw_name = " ".join(link.get_text(" ", strip=True).split())
        if not raw_name or raw_name.lower() in {"quick view", "view", "add to cart", "buy now"}:
            heading = card_el.find(["h1", "h2", "h3", "h4", "h5", "p", "span"])
            raw_name = (
                " ".join(heading.get_text(" ", strip=True).split())
                if heading
                else "HMT Watch"
            )

        price_match = re.search(
            r"(?:RS\.?|₹|MRP)\s*[\d,]+(?:\.\d{1,2})?", card_text, re.I
        )
        price = price_match.group(0) if price_match else "Price unavailable"
        unavailable = any(marker in lower_text for marker in UNAVAILABLE_MARKERS)
        stable_id = extract_stable_id(full_url, str(card_el), raw_name)

        existing = candidates.get(stable_id)
        # Prefer a card with a cleaner name / price if seen across multiple pages
        if existing is None or (existing.card_says_unavailable and not unavailable):
            candidates[stable_id] = WatchCandidate(
                stable_id=stable_id,
                name=raw_name,
                price=price,
                url=full_url,
                card_says_unavailable=unavailable,
            )

    return list(candidates.values())


def fetch_filter_products_pages(
    session: requests.Session,
    watches_html: str,
) -> list[WatchCandidate]:
    """Paginate HMT's AJAX `POST /filter_products` endpoint (Load More)."""
    soup = BeautifulSoup(watches_html, "html.parser")
    csrf_meta = soup.find("meta", attrs={"name": "csrf-token"})
    csrf_input = soup.find("input", attrs={"name": "_token"})
    csrf_token = (
        (csrf_meta.get("content") if csrf_meta else None)
        or (csrf_input.get("value") if csrf_input else None)
        or ""
    )

    ajax_headers = {
        **HEADERS,
        "X-Requested-With": "XMLHttpRequest",
        "Referer": f"{BASE_URL}/watches",
    }
    if csrf_token:
        ajax_headers["X-CSRF-TOKEN"] = csrf_token

    collected: dict[str, WatchCandidate] = {}
    for page_num in range(1, MAX_FILTER_PAGES + 1):
        try:
            resp = session.post(
                f"{BASE_URL}/filter_products",
                headers=ajax_headers,
                data={"counter": page_num, "page": page_num, "_token": csrf_token},
                timeout=REQUEST_TIMEOUT,
            )
            if not resp.ok or not resp.text.strip():
                break

            body = resp.text
            # Endpoint may return raw HTML or JSON wrapping HTML
            if body.lstrip().startswith("{"):
                try:
                    payload = resp.json()
                    body = (
                        payload.get("html")
                        or payload.get("data")
                        or payload.get("products")
                        or ""
                    )
                    if not isinstance(body, str) or not body.strip():
                        break
                except ValueError:
                    break

            page_items = parse_catalog_candidates(body, f"{BASE_URL}/watches")
            new_count = 0
            for item in page_items:
                if item.stable_id not in collected:
                    collected[item.stable_id] = item
                    new_count += 1
            if new_count == 0:
                break
            time.sleep(0.4)
        except requests.RequestException:
            break

    return list(collected.values())


def verify_product_page_in_stock(
    session: requests.Session,
    candidate: WatchCandidate,
) -> WatchItem | None:
    """Open the individual product page and confirm real purchase availability.

    Strips header/footer/modals/related-products so HMT's global footer
    "Add To Cart" button or unrelated cards can never cause a false positive.
    """
    try:
        html = fetch_html(session, candidate.url)
    except RuntimeError as exc:
        print(f"Skipping {candidate.name} (detail page fetch failed: {exc})")
        return None

    soup = strip_noise_sections(BeautifulSoup(html, "html.parser"))

    # Remove "Related Products" sections so other watches on the same page
    # cannot affect this watch's stock check.
    for rel in soup.find_all(
        lambda tag: isinstance(tag, Tag)
        and tag.name in {"section", "div"}
        and "related" in " ".join(tag.get("class") or []).lower()
    ):
        rel.decompose()

    page_text = " ".join(soup.get_text(" ", strip=True).split())
    lower_text = page_text.lower()
    raw_html_lower = str(soup).lower()

    # Check only the top portion of the main product area (above reviews/related)
    detail_slice = lower_text[:2500]
    if any(marker in detail_slice for marker in UNAVAILABLE_MARKERS):
        return None

    # Require positive evidence of a real purchase control
    has_buy_control = any(
        marker in detail_slice or marker in raw_html_lower
        for marker in POSITIVE_BUY_MARKERS
    )
    if not has_buy_control:
        return None

    # Extract full title & price from the detail page when available
    h1 = soup.find("h1")
    full_name = (
        " ".join(h1.get_text(" ", strip=True).split())
        if h1 and h1.get_text(strip=True)
        else candidate.name
    )
    price_match = re.search(
        r"(?:MRP|RS\.?|₹)\s*[\d,]+(?:\.\d{1,2})?", page_text[:2000], re.I
    )
    price = price_match.group(0) if price_match else candidate.price

    return WatchItem(
        stable_id=candidate.stable_id,
        name=full_name,
        price=price,
        url=candidate.url,
    )


def matches_keywords(item: WatchItem | WatchCandidate, keywords: Iterable[str]) -> bool:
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
            "Test successful! Your foolproof HMT Watch Updates bot is connected and running 24/7.",
        )
        print("Sent test message to", TELEGRAM_CHAT_ID)

    # 1. Discover watches across main catalog + category pages + AJAX pagination
    all_candidates: dict[str, WatchCandidate] = {}
    watches_page_html = ""

    for url in CATALOG_URLS:
        try:
            html = fetch_html(session, url)
            if url.endswith("/watches"):
                watches_page_html = html
            for cand in parse_catalog_candidates(html, url):
                existing = all_candidates.get(cand.stable_id)
                if existing is None or (
                    existing.card_says_unavailable and not cand.card_says_unavailable
                ):
                    all_candidates[cand.stable_id] = cand
            time.sleep(0.4)
        except RuntimeError as exc:
            print(f"Warning: {exc}")

    if watches_page_html:
        for cand in fetch_filter_products_pages(session, watches_page_html):
            existing = all_candidates.get(cand.stable_id)
            if existing is None or (
                existing.card_says_unavailable and not cand.card_says_unavailable
            ):
                all_candidates[cand.stable_id] = cand

    total_discovered = len(all_candidates)
    print(f"Discovered {total_discovered} total watch listing(s) across HMT catalog.")

    # Outage guard: do not overwrite state or send fake Stock Out!! if site failed
    if total_discovered == 0:
        print("No products parsed (site may be temporarily unreachable). Keeping previous state.")
        return

    # 2. Verify every potentially available candidate on its actual product page
    potential = [
        c
        for c in all_candidates.values()
        if not c.card_says_unavailable and matches_keywords(c, WATCH_KEYWORDS)
    ]
    print(f"Checking {len(potential)} candidate watch page(s) for confirmed Add To Cart...")

    confirmed_in_stock: list[WatchItem] = []
    for cand in potential:
        verified = verify_product_page_in_stock(session, cand)
        if verified is not None:
            confirmed_in_stock.append(verified)
        time.sleep(0.4)

    current_map = {item.stable_id: item.name for item in confirmed_in_stock}
    previous_map, was_initialized = load_state()

    newly_available = [
        item for item in confirmed_in_stock if item.stable_id not in previous_map
    ]
    sold_out_names = [
        name for key, name in previous_map.items() if key not in current_map
    ]

    if newly_available:
        print(f"CONFIRMED {len(newly_available)} newly available watch(es)! Posting alert...")
        send_telegram_message(session, format_restock_message(newly_available))

    if was_initialized and sold_out_names:
        print(f"Detected {len(sold_out_names)} sold-out watch(es). Posting Stock Out!!")
        send_telegram_message(
            session, format_stock_out_message(sold_out_names, len(confirmed_in_stock))
        )

    if not newly_available and not (was_initialized and sold_out_names):
        print(
            f"Check complete: {len(confirmed_in_stock)} confirmed in-stock watch(es) "
            f"out of {total_discovered} scanned. No changes."
        )

    save_state(current_map)


if __name__ == "__main__":
    main()
