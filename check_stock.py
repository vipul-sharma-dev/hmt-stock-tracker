import os
import sys
import requests
from bs4 import BeautifulSoup

BOT_TOKEN = os.environ["BOT_TOKEN"]
CHAT_ID = os.environ["CHAT_ID"]
SEND_TEST = os.environ.get("SEND_TEST_ALERT", "false").lower() == "true"

WATCHES = [
    ("HMT Pilot Automatic LS Black", "https://www.hmtwatches.in/product-1154-hmt-pilot-automatic-ls-black"),
    ("HMT Pilot Automatic (Brown Strap)", "https://www.hmtwatches.in/product-1246-hmt-pilot-automatic-ls-black-brown-strap"),
    ("HMT Pilot Automatic (Black Strap)", "https://www.hmtwatches.in/product-1247-hmt-pilot-automatic-ls-black-black-strap"),
    ("HMT Janata Automatic White", "https://www.hmtwatches.in/product-1115-hmt-janata-automatic-white"),
    ("HMT Janata Automatic Black", "https://www.hmtwatches.in/product-1144-hmt-janata-automatic-black"),
]

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
}

def send_telegram(message: str, buttons: list | None = None) -> None:
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": CHAT_ID,
        "text": message,
        "parse_mode": "HTML",
        "link_preview_options": {"is_disabled": True},
    }
    if buttons:
        payload["reply_markup"] = {"inline_keyboard": buttons}

    resp = requests.post(url, json=payload, timeout=15)
    resp.raise_for_status()

def is_in_stock(url: str) -> bool:
    resp = requests.get(url, headers=HEADERS, timeout=20)
    resp.raise_for_status()

    soup = BeautifulSoup(resp.text, "html.parser")
    text = soup.get_text(" ", strip=True).lower()

    # Cut off bottom sections so hidden quick-view buttons don't cause false positives
    main_section = text.split("related products")[0].split("product quick view")[0]

    # Guardrail: verify the actual product page loaded
    if "product detail" not in main_section:
        return False

    if "out of stock" in main_section or "coming soon" in main_section:
        return False

    return True

def main() -> None:
    if SEND_TEST:
        send_telegram("✅ Test alert: Your GitHub Actions HMT Stock Tracker is live!")

    found = []
    for name, url in WATCHES:
        try:
            if is_in_stock(url):
                print(f"[IN STOCK] {name}")
                found.append((name, url))
            else:
                print(f"[OUT OF STOCK] {name}")
        except Exception as err:
            print(f"[ERROR] {name}: {err}", file=sys.stderr)

    if found:
        lines = ["🚨 <b>HMT AUTOMATIC IN STOCK!</b>\n"]
        buttons = []
        for name, url in found:
            lines.append(f"• <b>{name}</b>")
            buttons.append([{"text": f"🛒 Buy {name}", "url": url}])
        send_telegram("\n".join(lines), buttons=buttons)

if __name__ == "__main__":
    main()