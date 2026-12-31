import os
import random
import sys
import time
import requests
from bs4 import BeautifulSoup

BOT_TOKEN = os.environ["BOT_TOKEN"]
CHAT_ID = os.environ["CHAT_ID"]
SEND_TEST = os.environ.get("SEND_TEST_ALERT", "false").lower() == "true"
PASSES_PER_RUN = max(1, min(int(os.environ.get("PASSES_PER_RUN", "2")), 2))

# Official hmtwatches.in product URLs
WATCHES = [
    ("HMT Pilot Automatic LS Black", "https://www.hmtwatches.in/product-1154-hmt-pilot-automatic-ls-black"),
    ("HMT Pilot Automatic (Brown Strap)", "https://www.hmtwatches.in/product-1246-hmt-pilot-automatic-ls-black-brown-strap"),
    ("HMT Pilot Automatic (Black Strap)", "https://www.hmtwatches.in/product-1247-hmt-pilot-automatic-ls-black-black-strap"),
    ("HMT Janata Automatic White", "https://www.hmtwatches.in/product-1115-hmt-janata-automatic-white"),
    ("HMT Janata Automatic Black", "https://www.hmtwatches.in/product-1144-hmt-janata-automatic-black"),
]

# Realistic browser headers to reduce WAF suspicion
BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-IN,en-US;q=0.9,en;q=0.8",
    "Accept-Encoding": "gzip, deflate, br",
    "Referer": "https://www.hmtwatches.in/",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "same-origin",
    "Connection": "keep-alive",
}

# Circuit breaker triggers
BLOCK_STATUS_CODES = {403, 429, 502, 503, 520, 521, 522, 524}
CHALLENGE_MARKERS = (
    "just a moment",
    "attention required",
    "access denied",
    "too many requests",
    "verify you are human",
    "cf-browser-verification",
)
MAX_CONSECUTIVE_ERRORS = 2


class CircuitBreakerTripped(Exception):
    """Raised when hmtwatches.in throttles, blocks, or repeatedly fails."""


def send_telegram(message: str, buttons: list | None = None) -> None:
    api_url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": CHAT_ID,
        "text": message,
        "parse_mode": "HTML",
        "link_preview_options": {"is_disabled": True},
    }
    if buttons:
        payload["reply_markup"] = {"inline_keyboard": buttons}

    resp = requests.post(api_url, json=payload, timeout=15)
    resp.raise_for_status()


def check_product_page(session: requests.Session, url: str) -> bool:
    resp = session.get(url, timeout=20)

    # Hard circuit breaker on rate-limit / WAF / server-overload status codes
    if resp.status_code in BLOCK_STATUS_CODES:
        raise CircuitBreakerTripped(f"HTTP {resp.status_code} returned for {url}")

    resp.raise_for_status()

    soup = BeautifulSoup(resp.text, "html.parser")
    page_text = soup.get_text(" ", strip=True).lower()

    # Soft circuit breaker on HTTP 200 CAPTCHA or firewall challenge pages
    for marker in CHALLENGE_MARKERS:
        if marker in page_text:
            raise CircuitBreakerTripped(f"WAF/challenge marker '{marker}' detected on {url}")

    # Strip bottom sections so hidden quick-view buttons never trigger false alerts
    main_section = page_text.split("related products")[0].split("product quick view")[0]

    # Guardrail: ensure an actual product page rendered
    if "product detail" not in main_section:
        return False

    if "out of stock" in main_section or "coming soon" in main_section:
        return False

    return True


def run_pass(session: requests.Session, pass_num: int) -> bool:
    found = []
    consecutive_errors = 0

    # Randomize URL order each pass to avoid identical request signatures
    shuffled = WATCHES.copy()
    random.shuffle(shuffled)

    print(f"--- Pass {pass_num} ---")
    for idx, (name, url) in enumerate(shuffled):
        try:
            in_stock = check_product_page(session, url)
            consecutive_errors = 0

            if in_stock:
                print(f"[IN STOCK] {name}")
                found.append((name, url))
            else:
                print(f"[OUT OF STOCK] {name}")

        except CircuitBreakerTripped:
            raise

        except requests.RequestException as err:
            consecutive_errors += 1
            print(f"[NETWORK ERROR {consecutive_errors}/{MAX_CONSECUTIVE_ERRORS}] {name}: {err}", file=sys.stderr)
            if consecutive_errors >= MAX_CONSECUTIVE_ERRORS:
                raise CircuitBreakerTripped(
                    f"{MAX_CONSECUTIVE_ERRORS} consecutive network errors — aborting pass."
                ) from err

        # Paced randomized delay between URLs (3.5-6.5s) to avoid burst detection
        if idx < len(shuffled) - 1:
            time.sleep(random.uniform(3.5, 6.5))

    if found:
        lines = ["🚨 <b>HMT AUTOMATIC IN STOCK!</b>\n"]
        buttons = []
        for name, url in found:
            lines.append(f"• <b>{name}</b>")
            buttons.append([{"text": f"🛒 Buy {name}", "url": url}])
        send_telegram("\n".join(lines), buttons=buttons)
        return True

    return False


def main() -> None:
    with requests.Session() as session:
        session.headers.update(BROWSER_HEADERS)

        if SEND_TEST:
            send_telegram("✅ Test alert: GitHub Actions HMT Stock Tracker is live!")
            try:
                run_pass(session, pass_num=1)
            except CircuitBreakerTripped as err:
                print(f"[CIRCUIT BREAKER] {err}", file=sys.stderr)
            return

        # Small random startup jitter so scheduled runs don't hit on exact clock ticks
        startup_delay = random.uniform(2.0, 10.0)
        print(f"Startup jitter: waiting {startup_delay:.1f}s...")
        time.sleep(startup_delay)

        for pass_num in range(1, PASSES_PER_RUN + 1):
            try:
                if run_pass(session, pass_num):
                    print("Alert sent; stopping remaining passes for this run.")
                    break
            except CircuitBreakerTripped as err:
                # Exit cleanly (code 0) so GitHub doesn't email failure alerts;
                # the next scheduled run gets a fresh ephemeral runner IP.
                print(f"[CIRCUIT BREAKER TRIPPED] {err}", file=sys.stderr)
                break

            if pass_num < PASSES_PER_RUN:
                pause = random.uniform(110.0, 140.0)
                print(f"Sleeping {pause:.1f}s before pass {pass_num + 1}...")
                time.sleep(pause)


if __name__ == "__main__":
    main()