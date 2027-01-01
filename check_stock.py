import json
import os
import random
import re
import sys
import time
from typing import Any, Callable
import requests
from bs4 import BeautifulSoup

BOT_TOKEN = os.environ["BOT_TOKEN"]
CHAT_ID = os.environ["CHAT_ID"]
SEND_TEST = os.environ.get("SEND_TEST_ALERT", "false").lower() == "true"
PASSES_PER_RUN = max(1, min(int(os.environ.get("PASSES_PER_RUN", "2")), 2))

# Fast key selector: "in", "store", or "both" (CLI arg overrides env var)
SITE_KEY = (sys.argv[1] if len(sys.argv) > 1 else os.environ.get("SITE_KEY", "both")).strip().lower()

# Optional fallback if hmtwatches.store hydrates the Buy/OOS button purely via client-side JS
STORE_USE_PLAYWRIGHT = os.environ.get("STORE_USE_PLAYWRIGHT", "false").lower() == "true"

# --- Watchlists per storefront ---
WATCHES_IN = [
    ("HMT Pilot Automatic LS Black", "https://www.hmtwatches.in/product-1154-hmt-pilot-automatic-ls-black"),
    ("HMT Pilot Automatic (Brown Strap)", "https://www.hmtwatches.in/product-1246-hmt-pilot-automatic-ls-black-brown-strap"),
    ("HMT Pilot Automatic (Black Strap)", "https://www.hmtwatches.in/product-1247-hmt-pilot-automatic-ls-black-black-strap"),
    ("HMT Janata Automatic White", "https://www.hmtwatches.in/product-1115-hmt-janata-automatic-white"),
    ("HMT Janata Automatic Black", "https://www.hmtwatches.in/product-1144-hmt-janata-automatic-black"),
]

WATCHES_STORE = [
    ("HMT Pilot Automatic Black", "https://www.hmtwatches.store/product/5cb806d1-3afa-4511-80b4-49e457c1cbab"),
    ("HMT Janata Automatic White", "https://www.hmtwatches.store/product/44333eb5-32ae-4189-85ab-209a8a451249"),
    ("HMT Chronograph FGSS 12", "https://www.hmtwatches.store/product/7d6e29a4-5d51-4e3b-ab10-deda92ce7d65"),
]

BASE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-IN,en-US;q=0.9,en;q=0.8",
    "Accept-Encoding": "gzip, deflate, br",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "same-origin",
    "Connection": "keep-alive",
}

BLOCK_STATUS_CODES = {403, 429, 502, 503, 520, 521, 522, 524}
CHALLENGE_MARKERS = (
    "just a moment",
    "attention required",
    "access denied",
    "too many requests",
    "verify you are human",
    "cf-browser-verification",
)
STORE_OOS_MARKERS = (
    "out of stock",
    "sold out",
    "currently unavailable",
    "coming soon",
    "notify me",
    "notify when available",
)
STORE_BUY_MARKERS = ("add to cart", "add to bag", "buy now")
MAX_CONSECUTIVE_ERRORS = 2


class CircuitBreakerTripped(Exception):
    """Raised when a storefront throttles, blocks, or repeatedly fails."""


def send_telegram(message: str, buttons: list | None = None) -> None:
    api_url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    payload: dict[str, Any] = {
        "chat_id": CHAT_ID,
        "text": message,
        "parse_mode": "HTML",
        "link_preview_options": {"is_disabled": True},
    }
    if buttons:
        payload["reply_markup"] = {"inline_keyboard": buttons}

    resp = requests.post(api_url, json=payload, timeout=15)
    resp.raise_for_status()


def _fetch_html(session: requests.Session, url: str, referer: str) -> str:
    resp = session.get(url, headers={"Referer": referer}, timeout=20)
    if resp.status_code in BLOCK_STATUS_CODES:
        raise CircuitBreakerTripped(f"HTTP {resp.status_code} returned for {url}")
    resp.raise_for_status()
    return resp.text


def _fetch_rendered_html_playwright(url: str) -> str:
    """Optional headless browser fetch for client-hydrated .store buttons."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=BASE_HEADERS["User-Agent"],
            locale="en-IN",
        )
        page = context.new_page()
        resp = page.goto(url, wait_until="networkidle", timeout=30000)
        if resp and resp.status in BLOCK_STATUS_CODES:
            browser.close()
            raise CircuitBreakerTripped(f"HTTP {resp.status} (Playwright) for {url}")
        page.wait_for_timeout(1500)
        html = page.content()
        browser.close()
        return html


def _assert_no_waf_challenge(page_text: str, url: str) -> None:
    for marker in CHALLENGE_MARKERS:
        if marker in page_text:
            raise CircuitBreakerTripped(f"WAF/challenge marker '{marker}' detected on {url}")


# =====================================================================
# FUNCTION 1: hmtwatches.in (Existing classic HTML storefront)
# =====================================================================
def check_hmt_in(session: requests.Session, url: str) -> bool:
    html = _fetch_html(session, url, referer="https://www.hmtwatches.in/")
    soup = BeautifulSoup(html, "html.parser")
    page_text = soup.get_text(" ", strip=True).lower()

    _assert_no_waf_challenge(page_text, url)

    # Strip bottom sections so hidden quick-view buttons never trigger false alerts
    main_section = page_text.split("related products")[0].split("product quick view")[0]

    if "product detail" not in main_section:
        return False

    if "out of stock" in main_section or "coming soon" in main_section:
        return False

    return True


# =====================================================================
# FUNCTION 2: hmtwatches.store (Modern UUID storefront — 3-tier parser)
# =====================================================================
def _check_store_json_ld(soup: BeautifulSoup) -> bool | None:
    """Tier 1: Check schema.org Product availability in JSON-LD if present."""
    for script in soup.find_all("script", type="application/ld+json"):
        raw = (script.string or "").strip()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue

        nodes = data if isinstance(data, list) else [data]
        expanded: list[dict[str, Any]] = []
        for node in nodes:
            if isinstance(node, dict):
                if isinstance(node.get("@graph"), list):
                    expanded.extend(n for n in node["@graph"] if isinstance(n, dict))
                else:
                    expanded.append(node)

        for node in expanded:
            if str(node.get("@type", "")).lower() != "product":
                continue
            offers = node.get("offers")
            offer_list = offers if isinstance(offers, list) else ([offers] if isinstance(offers, dict) else [])
            for offer in offer_list:
                avail = str(offer.get("availability", "")).lower()
                if "outofstock" in avail or "soldout" in avail or "discontinued" in avail:
                    return False
                if "instock" in avail:
                    return True
    return None


def _check_store_embedded_json(soup: BeautifulSoup, url: str) -> bool | None:
    """Tier 2: Check Next.js / hydrated JSON matched strictly to this product's UUID."""
    match = re.search(r"/product/([0-9a-fA-F-]{36})", url)
    product_uuid = match.group(1).lower() if match else None
    if not product_uuid:
        return None

    next_script = soup.find("script", id="__NEXT_DATA__")
    if not next_script or not next_script.string:
        return None

    try:
        payload = json.loads(next_script.string)
    except json.JSONDecodeError:
        return None

    def find_product_node(obj: Any) -> dict[str, Any] | None:
        if isinstance(obj, dict):
            for val in obj.values():
                if isinstance(val, str) and val.lower() == product_uuid:
                    return obj
            for val in obj.values():
                res = find_product_node(val)
                if res is not None:
                    return res
        elif isinstance(obj, list):
            for item in obj:
                res = find_product_node(item)
                if res is not None:
                    return res
        return None

    node = find_product_node(payload)
    if not node:
        return None

    # Check explicit boolean/numeric stock fields on the matched product object
    for key in ("inStock", "in_stock", "isAvailable", "available"):
        if isinstance(node.get(key), bool):
            return node[key]
    for key in ("outOfStock", "isOutOfStock", "out_of_stock", "soldOut"):
        if isinstance(node.get(key), bool):
            return not node[key]
    for key in ("stock", "quantity", "availableQuantity", "inventory"):
        val = node.get(key)
        if isinstance(val, (int, float)):
            return val > 0

    return None


def _strip_store_recommendations(soup: BeautifulSoup) -> BeautifulSoup:
    """Remove the 'You may also like!' carousel so other watches can't trigger false positives."""
    marker = soup.find(string=re.compile(r"you may also like", re.I))
    if marker:
        container = marker.find_parent(["section", "div"])
        if container:
            for sibling in list(container.find_next_siblings()):
                sibling.decompose()
            container.decompose()
    return soup


def check_hmt_store(session: requests.Session, url: str) -> bool:
    if STORE_USE_PLAYWRIGHT:
        html = _fetch_rendered_html_playwright(url)
    else:
        html = _fetch_html(session, url, referer="https://www.hmtwatches.store/")

    soup = BeautifulSoup(html, "html.parser")
    full_text = soup.get_text(" ", strip=True).lower()
    _assert_no_waf_challenge(full_text, url)

    # Tier 1: Structured JSON-LD availability
    json_ld_result = _check_store_json_ld(soup)
    if json_ld_result is not None:
        return json_ld_result

    # Tier 2: UUID-scoped hydration JSON (e.g., __NEXT_DATA__)
    hydrated_result = _check_store_embedded_json(soup, url)
    if hydrated_result is not None:
        return hydrated_result

    # Tier 3: Scoped DOM & button state (strictly above "You may also like!")
    _strip_store_recommendations(soup)
    main_text = soup.get_text(" ", strip=True).lower().split("you may also like")[0]

    # Guardrail: verify an actual .store product page loaded
    if "product description" not in main_text and "product specifications" not in main_text:
        return False

    if any(oos in main_text for oos in STORE_OOS_MARKERS):
        return False

    # Confirm an enabled Buy / Add to Cart button exists in the main product area
    for btn in soup.find_all(["button", "a"]):
        label = btn.get_text(" ", strip=True).lower()
        if any(buy in label for buy in STORE_BUY_MARKERS):
            classes = " ".join(btn.get("class") or []).lower()
            is_disabled = (
                btn.has_attr("disabled")
                or str(btn.get("aria-disabled", "")).lower() == "true"
                or "disabled" in classes
            )
            if not is_disabled:
                return True

    # Fail-safe: neither OOS text nor active Buy button appeared in static HTML
    if not STORE_USE_PLAYWRIGHT:
        print(
            f"[WARN] {url}: No Buy/OOS button found in static HTML (likely JS-hydrated). "
            "Set STORE_USE_PLAYWRIGHT=true to render with Chromium.",
            file=sys.stderr,
        )
    return False


# =====================================================================
# O(1) KEY-BASED DISPATCH REGISTRY
# =====================================================================
SITE_REGISTRY: dict[str, dict[str, Any]] = {
    "in": {
        "label": "hmtwatches.in",
        "checker": check_hmt_in,
        "watches": WATCHES_IN,
    },
    "store": {
        "label": "hmtwatches.store",
        "checker": check_hmt_store,
        "watches": WATCHES_STORE,
    },
}


def resolve_site_keys(key: str) -> list[str]:
    if key == "both":
        return list(SITE_REGISTRY.keys())
    if key in SITE_REGISTRY:
        return [key]
    valid = ", ".join([*SITE_REGISTRY.keys(), "both"])
    raise ValueError(f"Invalid SITE_KEY '{key}'. Choose one of: {valid}")


def run_pass(session: requests.Session, target_keys: list[str], pass_num: int) -> bool:
    found: list[tuple[str, str, str]] = []

    # Build flat list of (site_key, watch_name, url) and shuffle per pass
    tasks = [
        (s_key, name, url)
        for s_key in target_keys
        for name, url in SITE_REGISTRY[s_key]["watches"]
    ]
    random.shuffle(tasks)

    # Track errors & tripped breakers independently per site key
    # so a block on one storefront never stops checks on the other
    consecutive_errors = {s_key: 0 for s_key in target_keys}
    tripped_sites: set[str] = set()

    print(f"--- Pass {pass_num} (keys={target_keys}) ---")
    for idx, (s_key, name, url) in enumerate(tasks):
        if s_key in tripped_sites:
            continue

        checker: Callable[[requests.Session, str], bool] = SITE_REGISTRY[s_key]["checker"]
        site_label = SITE_REGISTRY[s_key]["label"]

        try:
            in_stock = checker(session, url)
            consecutive_errors[s_key] = 0

            if in_stock:
                print(f"[IN STOCK] [{s_key.upper()}] {name}")
                found.append((site_label, name, url))
            else:
                print(f"[OUT OF STOCK] [{s_key.upper()}] {name}")

        except CircuitBreakerTripped as err:
            print(f"[CIRCUIT BREAKER TRIPPED] [{s_key.upper()}] {err}", file=sys.stderr)
            tripped_sites.add(s_key)

        except requests.RequestException as err:
            consecutive_errors[s_key] += 1
            print(
                f"[NETWORK ERROR {consecutive_errors[s_key]}/{MAX_CONSECUTIVE_ERRORS}] "
                f"[{s_key.upper()}] {name}: {err}",
                file=sys.stderr,
            )
            if consecutive_errors[s_key] >= MAX_CONSECUTIVE_ERRORS:
                print(f"[CIRCUIT BREAKER TRIPPED] [{s_key.upper()}] Max network errors reached.", file=sys.stderr)
                tripped_sites.add(s_key)

        if idx < len(tasks) - 1 and len(tripped_sites) < len(target_keys):
            time.sleep(random.uniform(3.5, 6.5))

    if found:
        lines = ["🚨 <b>HMT AUTOMATIC IN STOCK!</b>\n"]
        buttons = []
        for site_label, name, url in found:
            lines.append(f"• <b>{name}</b> ({site_label})")
            buttons.append([{"text": f"🛒 Buy {name} ({site_label})", "url": url}])
        send_telegram("\n".join(lines), buttons=buttons)
        return True

    if len(tripped_sites) == len(target_keys):
        raise CircuitBreakerTripped("All selected storefronts tripped circuit breaker.")

    return False


def main() -> None:
    target_keys = resolve_site_keys(SITE_KEY)

    with requests.Session() as session:
        session.headers.update(BASE_HEADERS)

        if SEND_TEST:
            send_telegram(f"✅ Test alert: HMT Stock Tracker is live (mode: <b>{SITE_KEY}</b>)!")
            try:
                run_pass(session, target_keys, pass_num=1)
            except CircuitBreakerTripped as err:
                print(f"[CIRCUIT BREAKER] {err}", file=sys.stderr)
            return

        startup_delay = random.uniform(2.0, 10.0)
        print(f"Startup jitter: waiting {startup_delay:.1f}s...")
        time.sleep(startup_delay)

        for pass_num in range(1, PASSES_PER_RUN + 1):
            try:
                if run_pass(session, target_keys, pass_num):
                    print("Alert sent; stopping remaining passes for this run.")
                    break
            except CircuitBreakerTripped as err:
                print(f"[CIRCUIT BREAKER] {err}", file=sys.stderr)
                break

            if pass_num < PASSES_PER_RUN:
                pause = random.uniform(110.0, 140.0)
                print(f"Sleeping {pause:.1f}s before pass {pass_num + 1}...")
                time.sleep(pause)


if __name__ == "__main__":
    main()