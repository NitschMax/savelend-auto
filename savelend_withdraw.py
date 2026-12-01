#!/usr/bin/env python3
"""Monthly SaveLend withdrawal.

Logs in to SaveLend (email + password from the macOS Keychain, PIN code read
from Gmail), then withdraws the full balance of one subaccount ("Primär" by
default) to the connected bank account.

Usage:
    python savelend_withdraw.py --auth-only        # one-time Gmail authorization
    python savelend_withdraw.py --dry-run --headed  # full run, stops before confirming
    python savelend_withdraw.py                     # real run (used by launchd)
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import keyring
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from playwright.sync_api import Page, TimeoutError as PWTimeout, sync_playwright

# ---------------------------------------------------------------------------
# Paths and constants
# ---------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = BASE_DIR / "config.json"
CREDENTIALS_FILE = BASE_DIR / "credentials.json"  # Google OAuth client (gitignored)
TOKEN_FILE = BASE_DIR / "token.json"  # Gmail token (gitignored)
PROFILE_DIR = BASE_DIR / ".browser_profile"  # keeps SaveLend cookies between runs
LOG_DIR = BASE_DIR / "logs"

KEYCHAIN_SERVICE = "savelend"
GMAIL_SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]
PIN_QUERY = "from:info@savelend.se subject:pincode newer_than:1d"
PIN_REGEX = re.compile(r"PIN:\s*(\d{6})")

LOGIN_URL = "https://invest.savelend.se/v1-login-with-credentials"
WITHDRAW_URL = "https://invest.savelend.se/v1-withdrawal"

DEFAULT_CONFIG = {
    "email": "",
    "source_account": "Primär",
    "min_amount": 1.0,
    "max_amount": 20000.0,
    "bank_account_hint": "",
    "pin_timeout_s": 180,
}

log = logging.getLogger("savelend")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
class AbortRun(Exception):
    """Stop the run with a message that is shown in the notification."""


def setup_logging() -> None:
    LOG_DIR.mkdir(exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    file_handler = logging.FileHandler(LOG_DIR / "savelend.log", encoding="utf-8")
    file_handler.setFormatter(fmt)
    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(fmt)
    log.setLevel(logging.INFO)
    log.addHandler(file_handler)
    log.addHandler(stream_handler)


def notify(message: str) -> None:
    """Show a macOS notification (best effort)."""
    safe = message.replace('"', "'")
    try:
        subprocess.run(
            ["osascript", "-e", f'display notification "{safe}" with title "SaveLend"'],
            check=False,
            timeout=10,
        )
    except Exception:  # noqa: BLE001
        pass


def load_config() -> dict:
    if not CONFIG_FILE.exists():
        raise AbortRun("config.json missing. Copy config.example.json and fill in your email.")
    config = {**DEFAULT_CONFIG, **json.loads(CONFIG_FILE.read_text(encoding="utf-8"))}
    if not config["email"]:
        raise AbortRun("No email set in config.json.")
    return config


def parse_sek(text: str) -> float:
    """Parse a Swedish amount like '1 234,56' or '393,58' into a float."""
    cleaned = text.replace(" ", "").replace(" ", "").replace(".", "").replace(",", ".")
    return float(cleaned)


def format_sek(amount: float) -> str:
    return f"{amount:.2f}".replace(".", ",")


# ---------------------------------------------------------------------------
# Gmail
# ---------------------------------------------------------------------------
def gmail_service(interactive: bool):
    creds = None
    if TOKEN_FILE.exists():
        creds = Credentials.from_authorized_user_file(str(TOKEN_FILE), GMAIL_SCOPES)
    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
        except Exception as exc:  # noqa: BLE001
            log.warning("Gmail token refresh failed: %s", exc)
            creds = None
    if not creds or not creds.valid:
        if not interactive:
            raise AbortRun("Gmail authorization expired. Run with --auth-only once.")
        if not CREDENTIALS_FILE.exists():
            raise AbortRun("credentials.json missing (Google OAuth client file).")
        flow = InstalledAppFlow.from_client_secrets_file(str(CREDENTIALS_FILE), GMAIL_SCOPES)
        creds = flow.run_local_server(port=0)
    TOKEN_FILE.write_text(creds.to_json(), encoding="utf-8")
    TOKEN_FILE.chmod(0o600)
    return build("gmail", "v1", credentials=creds, cache_discovery=False)


def wait_for_pin(service, not_before_ms: int, timeout_s: int) -> str:
    """Poll Gmail for a SaveLend PIN mail received after not_before_ms."""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        resp = service.users().messages().list(userId="me", q=PIN_QUERY, maxResults=5).execute()
        candidates = []
        for ref in resp.get("messages", []):
            msg = service.users().messages().get(userId="me", id=ref["id"], format="minimal").execute()
            received_ms = int(msg.get("internalDate", 0))
            match = PIN_REGEX.search(msg.get("snippet", ""))
            if match and received_ms >= not_before_ms:
                candidates.append((received_ms, match.group(1)))
        if candidates:
            candidates.sort(reverse=True)
            log.info("PIN mail found.")
            return candidates[0][1]
        time.sleep(5)
    raise AbortRun(f"No PIN mail arrived in Gmail within {timeout_s} s.")


# ---------------------------------------------------------------------------
# SaveLend browser steps
# ---------------------------------------------------------------------------
def dismiss_cookies(page: Page) -> None:
    try:
        page.get_by_role("button", name="Avvisa").click(timeout=3000)
        log.info("Cookie banner declined.")
    except PWTimeout:
        pass


def on_withdrawal_page(page: Page) -> bool:
    page.goto(WITHDRAW_URL)
    dismiss_cookies(page)
    try:
        page.get_by_text("Begär uttag").wait_for(timeout=10000)
        return True
    except PWTimeout:
        return False


def fill_pin(page: Page, pin: str) -> None:
    boxes = page.locator('input[maxlength="1"]')
    if boxes.count() == 6:
        for box, digit in zip(boxes.all(), pin):
            box.fill(digit)
    else:
        # Fallback: click the first input in the dialog and type, most PIN
        # widgets move to the next box automatically.
        page.get_by_role("dialog").locator("input").first.click()
        page.keyboard.type(pin, delay=120)


def login(page: Page, config: dict, service, timeout_s: int) -> None:
    password = keyring.get_password(KEYCHAIN_SERVICE, config["email"])
    if not password:
        raise AbortRun(
            f"No password in Keychain. Run: python -m keyring set {KEYCHAIN_SERVICE} {config['email']}"
        )

    page.goto(LOGIN_URL)
    dismiss_cookies(page)

    email_box = page.locator('input[type="email"], input[placeholder="namn@exempel.se"]').first
    email_box.fill(config["email"])
    page.locator('input[type="password"]').first.fill(password)

    not_before_ms = int(time.time() * 1000) - 5000
    page.get_by_role("button", name="Logga in").first.click()
    log.info("Credentials submitted, waiting for PIN dialog.")

    page.get_by_text("Skicka koden igen").wait_for(timeout=20000)
    pin = wait_for_pin(service, not_before_ms, timeout_s)
    fill_pin(page, pin)

    # Some PIN widgets submit on their own after the last digit. After login
    # SaveLend redirects to the overview, or to the page we asked for first.
    logged_in = re.compile(r"v1-(overview|withdrawal)")
    try:
        page.wait_for_url(logged_in, timeout=4000)
    except PWTimeout:
        page.get_by_role("button", name="Logga in").last.click()
        page.wait_for_url(logged_in, timeout=30000)
    log.info("Logged in.")


def withdraw(page: Page, config: dict, dry_run: bool) -> str:
    if not on_withdrawal_page(page):
        raise AbortRun("Withdrawal page did not load after login.")

    # 1. Source account: read the balance from the dropdown option text.
    page.get_by_role("combobox").nth(0).click()
    source = config["source_account"]
    option = page.get_by_text(re.compile(rf"^{re.escape(source)} \(")).first
    option.wait_for(timeout=10000)
    option_text = option.inner_text()
    match = re.search(r"\(([\d\s .]+,\d{2})\s*kr\)", option_text)
    if not match:
        raise AbortRun(f"Could not read balance from '{option_text}'.")
    amount = parse_sek(match.group(1))
    log.info("Balance on %s: %s kr", source, format_sek(amount))

    if amount < config["min_amount"]:
        page.keyboard.press("Escape")
        return f"Nothing to withdraw ({format_sek(amount)} kr on {source})."
    if amount > config["max_amount"]:
        raise AbortRun(
            f"{format_sek(amount)} kr is above max_amount ({format_sek(config['max_amount'])} kr). Not withdrawn."
        )
    option.click()

    # 2. Amount.
    page.get_by_label("Hur mycket vill du ta ut?").fill(format_sek(amount))

    # 3. Receiving bank account.
    page.get_by_role("combobox").nth(1).click()
    hint = config["bank_account_hint"].strip()
    bank_options = page.get_by_text(re.compile(r"^\s*\d{6,}\s*$"))
    bank_options.first.wait_for(timeout=10000)
    if hint:
        bank_options = page.get_by_text(re.compile(rf"^\s*\d*{re.escape(hint)}\s*$"))
        if bank_options.count() != 1:
            raise AbortRun("bank_account_hint does not match exactly one bank account.")
    elif bank_options.count() != 1:
        raise AbortRun("More than one bank account listed. Set bank_account_hint in config.json.")
    bank_options.first.click()

    # 4. Continue to the optional questions page.
    page.get_by_role("button", name="Gå vidare").click()
    confirm = page.get_by_role("button", name="Bekräfta uttag")
    confirm.wait_for(timeout=15000)

    # Safety check: the URL carries the amount SaveLend will withdraw.
    url_amount = parse_qs(urlparse(page.url).query).get("amount", [None])[0]
    if url_amount is not None and abs(float(url_amount) - amount) > 0.005:
        raise AbortRun(f"Amount mismatch (page says {url_amount}). Not withdrawn.")

    if dry_run:
        return f"Dry run OK. Would withdraw {format_sek(amount)} kr from {source}."

    confirm.click()
    page.get_by_text("Uttag genomfört").wait_for(timeout=20000)
    return f"Withdrew {format_sek(amount)} kr from {source}. Arrives in 1 to 3 days."


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--auth-only", action="store_true", help="authorize Gmail and exit")
    parser.add_argument("--dry-run", action="store_true", help="stop before 'Bekräfta uttag'")
    parser.add_argument("--headed", action="store_true", help="show the browser window")
    args = parser.parse_args()

    setup_logging()
    try:
        if args.auth_only:
            gmail_service(interactive=True)
            log.info("Gmail authorized, token saved.")
            return 0

        config = load_config()
        interactive = sys.stdin.isatty()
        service = gmail_service(interactive=interactive)

        with sync_playwright() as pw:
            context = pw.chromium.launch_persistent_context(
                str(PROFILE_DIR), headless=not args.headed, locale="sv-SE"
            )
            page = context.pages[0] if context.pages else context.new_page()
            try:
                if on_withdrawal_page(page):
                    log.info("Still logged in from last run.")
                else:
                    login(page, config, service, int(config["pin_timeout_s"]))
                result = withdraw(page, config, dry_run=args.dry_run)
            except PWTimeout as exc:
                shot = LOG_DIR / f"error_{time.strftime('%Y%m%d_%H%M%S')}.png"
                page.screenshot(path=str(shot))
                raise AbortRun(f"Page step timed out, screenshot in {shot.name}.") from exc
            finally:
                context.close()

        log.info(result)
        notify(result)
        return 0

    except AbortRun as exc:
        log.error(str(exc))
        notify(f"Not done: {exc}")
        return 1
    except Exception as exc:  # noqa: BLE001
        log.exception("Unexpected error")
        notify(f"Failed: {exc}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
