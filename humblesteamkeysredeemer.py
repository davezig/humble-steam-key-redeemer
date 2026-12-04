import argparse
import atexit
from datetime import datetime, timezone
import json
import os
import pickle
import re
import signal
import sys
import time
import urllib.parse

import requests
from fuzzywuzzy import fuzz
from selenium import webdriver
from selenium.common.exceptions import InvalidSessionIdException, WebDriverException
from selenium.webdriver.common.by import By

# Humble endpoints (post-November 2026 Next.js + Ory Kratos redesign)
HUMBLE_SITE_URL = "https://www.humblebundle.com"
HUMBLE_LIBRARY_URL = "https://www.humblebundle.com/home/library"
HUMBLE_CONTENT_URL = "https://www.humblebundle.com/home/library/content/"
HUMBLE_SESSION_STATUS_URL = "https://www.humblebundle.com/api/auth/session-status"
HUMBLE_LOGIN_URL = (
    "https://auth.humblebundle.com/self-service/login/browser"
    "?return_to=" + urllib.parse.quote(HUMBLE_LIBRARY_URL, safe="")
)
HUMBLE_LOGIN_REDIRECT_MARKER = "auth.humblebundle.com"

# Last-observed Next.js Server Action IDs (dynamically re-discovered from page chunks on every run)
FALLBACK_FILTER_ACTION_ID = "60032d982a1eceaea2e3ca4b70a74d91997cfad81a"
FALLBACK_REDEEM_ACTION_ID = "70086cdca5e5e99131c37eb240d64043531a778608"
LIBRARY_PAGE_SIZE = 200
LIBRARY_MAX_PAGES = 200
REVEAL_DELAY_SECONDS = 1.0

# Steam endpoints
STEAM_KEYS_PAGE = "https://store.steampowered.com/account/registerkey"
STEAM_LOGIN_URL = "https://store.steampowered.com/login/?redir=account%2Fregisterkey&redir_ssl=1"
STEAM_USERDATA_API = "https://store.steampowered.com/dynamicstore/userdata/"
STEAM_REDEEM_API = "https://store.steampowered.com/account/ajaxregisterkey/"
STEAM_STORE_ITEMS_API = "https://api.steampowered.com/IStoreBrowseService/GetItems/v1/"

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
BROWSER_PROFILE_DIR = os.path.join(SCRIPT_DIR, ".browser_profile")
HUMBLE_COOKIE_FILE = os.path.join(SCRIPT_DIR, ".humblecookies")
STEAM_COOKIE_FILE = os.path.join(SCRIPT_DIR, ".steamcookies")

STEAM_KEY_RE = re.compile(r"\b[A-Z0-9]{5}-[A-Z0-9]{5}-[A-Z0-9]{5}\b")
REVEAL_BUTTON_RE = re.compile(r"\b(reveal|show key|get key|claim)\b", re.IGNORECASE)
GIFT_BUTTON_RE = re.compile(r"\bgift\b", re.IGNORECASE)

_action_id_cache = {}
files = {}


# ---------------------------------------------------------------------------
# In-browser JS helpers (executed inside Selenium on www.humblebundle.com)
# ---------------------------------------------------------------------------

JS_CHECK_HUMBLE_SESSION = """
const url = arguments[0];
const done = arguments[arguments.length - 1];
fetch(url, { credentials: "include" })
  .then(r => r.text().then(text => done({ ok: r.ok, status: r.status, text })))
  .catch(err => done({ ok: false, status: 0, text: String(err) }));
"""

JS_DISCOVER_ACTION_ID = r"""
const pageUrl = arguments[0];
const actionName = arguments[1];
const done = arguments[arguments.length - 1];

(async () => {
  try {
    let html = "";
    const resp = await fetch(pageUrl, { credentials: "include" });
    html = await resp.text();
    const chunkRe = /\/_next\/static\/chunks\/[A-Za-z0-9._\/-]+\.js/g;
    const found = new Set(html.match(chunkRe) || []);
    if (window.location.href.startsWith(pageUrl)) {
      for (const m of (document.documentElement.outerHTML.match(chunkRe) || [])) {
        found.add(m);
      }
    }
    const chunks = Array.from(found);
    const actionRe = new RegExp(
      'createServerReference\\)?\\(\\s*"([0-9a-fA-F]{40,44})"[^)]{0,200}"' + actionName + '"'
    );
    const batchSize = 6;
    for (let i = 0; i < chunks.length; i += batchSize) {
      const batch = chunks.slice(i, i + batchSize);
      const texts = await Promise.all(
        batch.map(c =>
          fetch(c, { credentials: "include" })
            .then(r => (r.ok ? r.text() : ""))
            .catch(() => "")
        )
      );
      for (const js of texts) {
        const m = js.match(actionRe);
        if (m) {
          done({ actionId: m[1], chunksScanned: chunks.length });
          return;
        }
      }
    }
    done({ actionId: null, chunksScanned: chunks.length });
  } catch (err) {
    done({ actionId: null, error: String(err) });
  }
})();
"""

JS_POST_FILTER_LIBRARY = """
const libraryUrl = arguments[0];
const actionId = arguments[1];
const page = arguments[2];
const pageSize = arguments[3];
const done = arguments[arguments.length - 1];

(async () => {
  try {
    const fd = new FormData();
    fd.append("_1_requestId", "1");
    fd.append("_1_query", "");
    fd.append("_1_sort", "mostRecent");
    fd.append("_1_cursor", String(pageSize * page));
    fd.append("_1_page", String(page));
    fd.append("_1_limit", String(pageSize));
    fd.append("_1_hideRevealed", "false");
    fd.append("_1_hideExpired", "false");
    fd.append("_1_dateExpires", "");
    // Field "0" MUST come last so React resolves "$K1" against the preceding _1_* FormData entries.
    fd.append(
      "0",
      '[{"results":[],"pagination":{"page":1,"totalPages":1,"totalDocs":0},"success":true},"$K1"]'
    );
    const resp = await fetch(libraryUrl, {
      method: "POST",
      headers: {
        "Next-Action": actionId,
        "Accept": "text/x-component",
      },
      body: fd,
      credentials: "include",
    });
    const text = await resp.text();
    done({ ok: resp.ok, status: resp.status, text });
  } catch (err) {
    done({ ok: false, status: 0, text: String(err) });
  }
})();
"""

JS_REDEEM_ENTITLEMENT = """
const contentUrl = arguments[0];
const actionId = arguments[1];
const keyId = arguments[2];
const keyIntegrationId = arguments[3];
const done = arguments[arguments.length - 1];

(async () => {
  try {
    const resp = await fetch(contentUrl, {
      method: "POST",
      headers: {
        "Next-Action": actionId,
        "Accept": "text/x-component",
        "Content-Type": "text/plain;charset=UTF-8",
      },
      body: JSON.stringify([keyId, keyIntegrationId]),
      credentials: "include",
    });
    const text = await resp.text();
    done({ ok: resp.ok, status: resp.status, text });
  } catch (err) {
    done({ ok: false, status: 0, text: String(err) });
  }
})();
"""

JS_FETCH_TEXT = """
const url = arguments[0];
const done = arguments[arguments.length - 1];
fetch(url, { credentials: "include" })
  .then(r => r.text().then(text => done({ ok: r.ok, status: r.status, text })))
  .catch(err => done({ ok: false, status: 0, text: String(err) }));
"""


# ---------------------------------------------------------------------------
# RSC / Humble data parsing helpers (pure functions, unit-tested)
# ---------------------------------------------------------------------------

def is_past_iso(iso_str, now_utc=None):
    if not iso_str or not isinstance(iso_str, str):
        return False
    now_utc = now_utc or datetime.now(timezone.utc)
    try:
        cleaned = iso_str.strip()
        if cleaned.endswith("Z"):
            cleaned = cleaned[:-1] + "+00:00"
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt < now_utc
    except ValueError:
        return False


def redact_keys_in_text(text):
    if not text:
        return ""
    text = re.sub(r'"keyFormatted"\s*:\s*"(?:[^"\\]|\\.)*"', '"keyFormatted":"<redacted>"', text)
    text = re.sub(r'"key"\s*:\s*"[A-Z0-9]{5}-[A-Z0-9]{5}-[A-Z0-9]{5}"', '"key":"<redacted>"', text)
    return text


def parse_rsc_library_page(rsc_text):
    """Parse one Next.js RSC reply from filterUserLibrary.

    Returns (results, total_pages, total_docs) or (None, 0, 0) on parse failure.
    """
    if not rsc_text:
        return None, 0, 0
    for line in rsc_text.splitlines():
        colon = line.find(":")
        if colon < 1 or colon + 1 >= len(line) or line[colon + 1] != "{":
            continue
        if '"results"' not in line[colon:]:
            continue
        try:
            obj = json.loads(line[colon + 1:])
        except ValueError:
            continue
        if obj.get("success") is True and isinstance(obj.get("results"), list):
            pagination = obj.get("pagination") or {}
            total_pages = int(pagination.get("totalPages") or 0)
            total_docs = int(pagination.get("totalDocs") or len(obj["results"]))
            return obj["results"], total_pages, total_docs
    return None, 0, 0


def parse_rsc_redeem_response(rsc_text):
    """Parse one Next.js RSC reply from redeemEntitlementAction.

    Returns the parsed response dict (e.g. {'success': True, 'key': '...'}) or None.
    """
    if not rsc_text:
        return None
    for line in rsc_text.splitlines():
        colon = line.find(":")
        if colon < 1 or colon + 1 >= len(line) or line[colon + 1] != "{":
            continue
        try:
            obj = json.loads(line[colon + 1:])
        except ValueError:
            continue
        if isinstance(obj, dict) and any(k in obj for k in ("success", "key", "errorKind", "orderStatus")):
            return obj
    return None


def extract_flight_payload(html):
    """Concatenate Next.js inline RSC flight chunks (self.__next_f.push([1,"..."]))."""
    if not html:
        return ""
    marker = "self.__next_f.push([1,"
    idx = 0
    chunks = []
    decoder = json.JSONDecoder()
    while True:
        offset = html.find(marker, idx)
        if offset < 0:
            break
        start = offset + len(marker)
        try:
            chunk, consumed = decoder.raw_decode(html[start:])
        except ValueError:
            idx = start + 1
            continue
        if isinstance(chunk, str):
            chunks.append(chunk)
        idx = start + consumed
    return "".join(chunks)


def extract_key_from_content_html(html, key_id=None):
    """Read keyFormatted for a key from a /home/library/content/<id> page HTML."""
    payload = extract_flight_payload(html)
    if not payload:
        return ""
    # Fast JSON-structure scan across flight rows
    for line in payload.splitlines():
        colon = line.find(":")
        if colon < 1:
            continue
        raw = line[colon + 1:].replace("$undefined", "null")
        if '"keyFormatted"' not in raw and '"entitlements"' not in raw:
            continue
        try:
            obj = json.loads(raw)
        except ValueError:
            continue
        found = _find_key_formatted(obj, key_id=key_id)
        if found:
            return found
    # Regex fallback inside the flight payload
    m = re.search(r'"keyFormatted"\s*:\s*"([^"]+)"', payload)
    if m:
        return m.group(1).strip()
    return ""


def _find_key_formatted(node, key_id=None):
    if isinstance(node, dict):
        if "redemptionData" in node and isinstance(node["redemptionData"], dict):
            kf = (node["redemptionData"].get("keyFormatted") or "").strip()
            if kf and (key_id is None or node.get("id") == key_id):
                return kf
        for v in node.values():
            res = _find_key_formatted(v, key_id=key_id)
            if res:
                return res
    elif isinstance(node, list):
        for item in node:
            res = _find_key_formatted(item, key_id=key_id)
            if res:
                return res
    return ""


def _clean_rsc_str(val):
    if not val or not isinstance(val, str):
        return ""
    cleaned = val.strip()
    return "" if cleaned == "$undefined" else cleaned


def parse_library_results(results, now_utc=None):
    """Normalize filterUserLibrary results into a flat list of key dicts."""
    now_utc = now_utc or datetime.now(timezone.utc)
    keys = []
    seen_key_ids = set()

    for item in results:
        if not isinstance(item, dict):
            continue
        if item.get("itemType") != "content-entitlement":
            continue
        content_id = _clean_rsc_str(item.get("id"))
        product_id = _clean_rsc_str(item.get("productEntitlementId")) or content_id
        bundle_name = _clean_rsc_str(item.get("subTitle")) or _clean_rsc_str(item.get("title"))
        entitlements = item.get("entitlements") or {}
        raw_keys = entitlements.get("keys") or []
        if not isinstance(raw_keys, list):
            continue

        for raw_key in raw_keys:
            if not isinstance(raw_key, dict):
                continue
            key_id = _clean_rsc_str(raw_key.get("id"))
            if key_id and key_id in seen_key_ids:
                continue
            if key_id:
                seen_key_ids.add(key_id)

            key_type_raw = _clean_rsc_str(raw_key.get("type"))
            key_type = key_type_raw.lower()
            key_integration_id = _clean_rsc_str(raw_key.get("keyIntegrationId")) or key_type
            human_name = _clean_rsc_str(raw_key.get("title")) or _clean_rsc_str(item.get("title")) or "Unknown"
            is_gift = _clean_rsc_str(raw_key.get("giftStatus")).lower() == "gifted"
            redeemed_at = raw_key.get("redeemedAt")
            if redeemed_at == "$undefined":
                redeemed_at = None
            redemption_data = raw_key.get("redemptionData") or {}
            key_formatted = _clean_rsc_str(redemption_data.get("keyFormatted"))
            is_revealed = bool(key_formatted) or bool(redeemed_at)
            unavailable_after = raw_key.get("unavailableAfter")
            if unavailable_after == "$undefined":
                unavailable_after = None
            expired_flag = bool(raw_key.get("expired")) or is_past_iso(unavailable_after, now_utc)
            is_expired = expired_flag and not is_revealed and not is_gift
            out_of_stock = bool(raw_key.get("outOfStock"))

            entry = {
                "gamekey": product_id,
                "content_id": content_id,
                "humble_url": (HUMBLE_CONTENT_URL + content_id) if content_id else "",
                "key_id": key_id,
                "machine_name": key_id or human_name,
                "key_type": key_type,
                "key_type_human_name": key_type_raw,
                "key_integration_id": key_integration_id,
                "human_name": human_name,
                "bundle_name": bundle_name,
                "steam_app_id": raw_key.get("steamAppId"),
                "is_gift": is_gift,
                "is_expired": is_expired,
                "out_of_stock": out_of_stock,
                "is_revealed": is_revealed,
                "redeemed_at": redeemed_at,
                "unavailable_after": unavailable_after,
                "redeemable": raw_key.get("redeemable", True),
            }
            if key_formatted:
                entry["redeemed_key_val"] = key_formatted
            keys.append(entry)

    return keys


# ---------------------------------------------------------------------------
# Browser / WebDriver setup (visible window, Brave + Chrome + Firefox + Edge)
# ---------------------------------------------------------------------------

def _find_brave_binary():
    candidates = [
        "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
        os.path.expanduser("~/Applications/Brave Browser.app/Contents/MacOS/Brave Browser"),
        "/usr/bin/brave-browser",
        "/usr/bin/brave-browser-stable",
        "/usr/bin/brave",
        "/snap/bin/brave",
        os.path.expandvars(r"%ProgramFiles%\BraveSoftware\Brave-Browser\Application\brave.exe"),
        os.path.expandvars(r"%ProgramFiles(x86)%\BraveSoftware\Brave-Browser\Application\brave.exe"),
        os.path.expandvars(r"%LocalAppData%\BraveSoftware\Brave-Browser\Application\brave.exe"),
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return None


def _find_chrome_binary():
    candidates = [
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        os.path.expanduser("~/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
        "/usr/bin/google-chrome",
        "/usr/bin/google-chrome-stable",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        os.path.expandvars(r"%ProgramFiles%\Google\Chrome\Application\chrome.exe"),
        os.path.expandvars(r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"),
        os.path.expandvars(r"%LocalAppData%\Google\Chrome\Application\chrome.exe"),
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return None


def process_quit(driver):
    def quit_on_exit(*_args):
        try:
            driver.quit()
        except Exception:
            pass

    atexit.register(quit_on_exit)
    signal.signal(signal.SIGTERM, quit_on_exit)
    signal.signal(signal.SIGINT, quit_on_exit)


def _start_chromium(binary_location=None, use_profile=True, edge=False):
    if edge:
        options = webdriver.EdgeOptions()
    else:
        options = webdriver.ChromeOptions()
    if binary_location:
        options.binary_location = binary_location
    if use_profile:
        os.makedirs(BROWSER_PROFILE_DIR, exist_ok=True)
        options.add_argument(f"--user-data-dir={BROWSER_PROFILE_DIR}")
    # Reduce automation banners/friction in interactive login windows
    options.add_argument("--disable-blink-features=AutomationControlled")
    if edge:
        return webdriver.Edge(options=options)
    return webdriver.Chrome(options=options)


def get_visible_driver(preferred="auto"):
    """Launch a visible browser window (supports Brave, Chrome, Firefox, Edge)."""
    preferred = (preferred or os.environ.get("HUMBLE_BROWSER") or "auto").strip().lower()

    brave_bin = _find_brave_binary()
    chrome_bin = _find_chrome_binary()

    attempts = []
    if preferred == "brave":
        attempts = [("brave", brave_bin)]
    elif preferred == "chrome":
        attempts = [("chrome", chrome_bin)]
    elif preferred == "firefox":
        attempts = [("firefox", None)]
    elif preferred == "edge":
        attempts = [("edge", None)]
    else:
        # Auto-detect installed browsers first so we don't fail unnecessarily
        if chrome_bin:
            attempts.append(("chrome", chrome_bin))
        if brave_bin:
            attempts.append(("brave", brave_bin))
        attempts.append(("firefox", None))
        attempts.append(("edge", None))
        if not chrome_bin:
            attempts.append(("chrome", None))

    exceptions = []
    for kind, binary in attempts:
        try:
            if kind in ("brave", "chrome", "edge"):
                try:
                    driver = _start_chromium(binary_location=binary, use_profile=True, edge=(kind == "edge"))
                except WebDriverException:
                    # Retry without persistent profile in case another instance holds the profile lock
                    print(
                        f"Note: Could not open {kind} with persistent profile ({BROWSER_PROFILE_DIR}); "
                        "retrying with a temporary profile."
                    )
                    driver = _start_chromium(binary_location=binary, use_profile=False, edge=(kind == "edge"))
            else:
                options = webdriver.FirefoxOptions()
                driver = webdriver.Firefox(options=options)

            driver.set_script_timeout(60)
            process_quit(driver)
            print(f"Opened {kind.capitalize()} browser window.")
            return driver
        except WebDriverException as exc:
            exceptions.append((kind, exc))
            continue

    print("This script needs Brave, Chrome, Firefox, or Edge installed for Selenium.")
    print("Potential configuration hints:")
    for browser, exc in exceptions:
        print(f"  {browser}: {getattr(exc, 'msg', exc)}")
    sys.exit(1)


# ---------------------------------------------------------------------------
# Humble Bundle: session, login, library fetch, key reveal
# ---------------------------------------------------------------------------

def sanitize_cdp_cookie(cookie):
    """Convert a saved CDP/WebDriver cookie dict into a valid CDP Network.setCookies CookieParam."""
    param = {
        "name": cookie["name"],
        "value": cookie.get("value", ""),
        "domain": cookie["domain"],
        "path": cookie.get("path") or "/",
        "secure": bool(cookie.get("secure", False)),
        "httpOnly": bool(cookie.get("httpOnly", False)),
    }
    same_site = cookie.get("sameSite")
    if same_site in ("Strict", "Lax", "None"):
        param["sameSite"] = same_site
    # Session cookies (ory_session_*) have expires == -1 in CDP; omit expires so Chromium restores them as session cookies.
    exp = cookie.get("expires", cookie.get("expiry"))
    if isinstance(exp, (int, float)) and exp > 0:
        param["expires"] = float(exp)
    return param


def export_humble_cookies(driver, cookie_file=HUMBLE_COOKIE_FILE):
    """Persist all humblebundle.com cookies (including HttpOnly/session cookies like ory_session_*)."""
    try:
        if hasattr(driver, "execute_cdp_cmd"):
            all_cookies = driver.execute_cdp_cmd("Network.getAllCookies", {}).get("cookies", [])
        else:
            all_cookies = driver.get_cookies()
        humble_cookies = [
            c for c in all_cookies
            if (c.get("domain") or "").lstrip(".").lower().endswith("humblebundle.com")
        ]
        if not humble_cookies:
            return False
        with open(cookie_file, "wb") as fh:
            pickle.dump(humble_cookies, fh)
        try:
            os.chmod(cookie_file, 0o600)
        except OSError:
            pass
        return True
    except Exception:
        return False


def try_recover_humble_cookies(driver, cookie_file=HUMBLE_COOKIE_FILE):
    """Restore saved humblebundle.com cookies into the browser (CDP preferred to handle session/HttpOnly cookies)."""
    try:
        with open(cookie_file, "rb") as fh:
            cookies = pickle.load(fh)
        if not cookies:
            return False
        if hasattr(driver, "execute_cdp_cmd"):
            params = [
                sanitize_cdp_cookie(c)
                for c in cookies
                if isinstance(c, dict) and c.get("name") and c.get("domain")
            ]
            if not params:
                return False
            driver.execute_cdp_cmd("Network.setCookies", {"cookies": params})
            return True

        # Non-Chromium fallback (e.g. Firefox)
        driver.get(HUMBLE_LIBRARY_URL)
        added = 0
        for raw in cookies:
            if not isinstance(raw, dict) or not raw.get("name"):
                continue
            cookie = {
                "name": raw["name"],
                "value": raw.get("value", ""),
                "path": raw.get("path") or "/",
            }
            if raw.get("domain"):
                cookie["domain"] = raw["domain"]
            if raw.get("secure") is not None:
                cookie["secure"] = bool(raw["secure"])
            if raw.get("httpOnly") is not None:
                cookie["httpOnly"] = bool(raw["httpOnly"])
            exp = raw.get("expires", raw.get("expiry"))
            if isinstance(exp, (int, float)) and exp > 0:
                cookie["expiry"] = int(exp)
            try:
                driver.add_cookie(cookie)
                added += 1
            except Exception:
                continue
        return added > 0
    except Exception:
        return False


def check_humble_session(driver):
    """Return True if the browser currently has an authenticated Humble session."""
    try:
        current = driver.current_url or ""
        if not current.startswith(HUMBLE_SITE_URL):
            driver.get(HUMBLE_LIBRARY_URL)
        res = driver.execute_async_script(JS_CHECK_HUMBLE_SESSION, HUMBLE_SESSION_STATUS_URL)
        if not isinstance(res, dict):
            return False
        text = res.get("text") or ""
        try:
            data = json.loads(text)
            return data.get("status") == "authenticated"
        except ValueError:
            return '"authenticated"' in text
    except WebDriverException:
        return False


def humble_login(driver, timeout_seconds=600):
    """Ensure the browser is signed in to Humble Bundle using saved cookies or a visible window."""
    cls()
    print("Checking Humble Bundle session...")
    # Restore saved session cookies (such as ory_session_*) BEFORE navigating so Humble doesn't redirect to auth.
    try_recover_humble_cookies(driver)
    driver.get(HUMBLE_LIBRARY_URL)
    if check_humble_session(driver):
        export_humble_cookies(driver)
        print("Reusing saved Humble Bundle session.")
        return True

    print("Opening Humble Bundle sign-in page in the browser window...")
    print("Please complete login in the browser window; this script will continue automatically.")
    driver.get(HUMBLE_LOGIN_URL)

    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        try:
            url = driver.current_url or ""
        except (InvalidSessionIdException, WebDriverException):
            print("Browser window was closed before login completed.")
            sys.exit(1)

        if url.startswith(HUMBLE_SITE_URL) and HUMBLE_LOGIN_REDIRECT_MARKER not in url:
            if check_humble_session(driver):
                export_humble_cookies(driver)
                return True
        time.sleep(1.0)

    print("Timed out waiting for Humble Bundle login.")
    sys.exit(1)


CHUNK_PATH_RE = re.compile(r"/_next/static/chunks/[A-Za-z0-9._/-]+\.js")


def _discover_action_id_via_requests(page_url, action_name):
    """Fetch public Next.js HTML and static chunks directly via requests."""
    session = requests.Session()
    session.headers.update({
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
        )
    })
    action_re = re.compile(
        r'createServerReference\)?\(\s*"([0-9a-fA-F]{40,44})"[^)]{0,200}"' + re.escape(action_name) + r'"'
    )
    try:
        resp = session.get(page_url, timeout=15)
        if not resp.ok:
            return None
        chunks = sorted(set(CHUNK_PATH_RE.findall(resp.text)))
        for chunk in chunks:
            try:
                js_resp = session.get(HUMBLE_SITE_URL + chunk, timeout=15)
                if not js_resp.ok:
                    continue
                m = action_re.search(js_resp.text)
                if m:
                    return m.group(1)
            except requests.exceptions.RequestException:
                continue
    except requests.exceptions.RequestException:
        return None
    return None


def discover_server_action_id(driver, page_url, action_name, fallback_id):
    cache_key = (page_url, action_name)
    if cache_key in _action_id_cache:
        return _action_id_cache[cache_key]

    # 1. Try inside the browser when on www.humblebundle.com (reuses browser cache & cookies)
    try:
        current = driver.current_url or ""
    except WebDriverException:
        current = ""
    if current.startswith(HUMBLE_SITE_URL):
        try:
            res = driver.execute_async_script(JS_DISCOVER_ACTION_ID, page_url, action_name)
            if isinstance(res, dict) and res.get("actionId"):
                _action_id_cache[cache_key] = res["actionId"]
                return res["actionId"]
        except WebDriverException as exc:
            print(f"Warning: browser chunk scan for {action_name} failed: {getattr(exc, 'msg', exc)}")

    # 2. Fallback: fetch public Next.js chunks directly with requests
    via_req = _discover_action_id_via_requests(page_url, action_name)
    if via_req:
        _action_id_cache[cache_key] = via_req
        return via_req

    print(f"Warning: could not auto-discover '{action_name}' action ID; using fallback ID.")
    _action_id_cache[cache_key] = fallback_id
    return fallback_id


def _ensure_on_humble(driver):
    try:
        url = driver.current_url or ""
    except WebDriverException:
        url = ""
    if not url.startswith(HUMBLE_SITE_URL):
        driver.get(HUMBLE_LIBRARY_URL)


def fetch_humble_library_keys(driver):
    """Fetch all content-entitlement keys from Humble's Next.js filterUserLibrary action."""
    _ensure_on_humble(driver)
    if not (driver.current_url or "").startswith(HUMBLE_LIBRARY_URL):
        driver.get(HUMBLE_LIBRARY_URL)

    action_id = discover_server_action_id(
        driver, HUMBLE_LIBRARY_URL, "filterUserLibrary", FALLBACK_FILTER_ACTION_ID
    )

    all_results = []
    total_pages = 1
    page = 1

    while page <= total_pages and page <= LIBRARY_MAX_PAGES:
        res = driver.execute_async_script(
            JS_POST_FILTER_LIBRARY, HUMBLE_LIBRARY_URL, action_id, page, LIBRARY_PAGE_SIZE
        )
        rsc_text = (res or {}).get("text") or ""
        page_results, parsed_total_pages, total_docs = parse_rsc_library_page(rsc_text)

        if page_results is None:
            # If the action ID went stale mid-deploy, clear cache and retry once on page 1
            if page == 1:
                _action_id_cache.pop((HUMBLE_LIBRARY_URL, "filterUserLibrary"), None)
                driver.get(HUMBLE_LIBRARY_URL)
                retry_id = discover_server_action_id(
                    driver, HUMBLE_LIBRARY_URL, "filterUserLibrary", FALLBACK_FILTER_ACTION_ID
                )
                if retry_id != action_id:
                    action_id = retry_id
                    res = driver.execute_async_script(
                        JS_POST_FILTER_LIBRARY, HUMBLE_LIBRARY_URL, action_id, page, LIBRARY_PAGE_SIZE
                    )
                    rsc_text = (res or {}).get("text") or ""
                    page_results, parsed_total_pages, total_docs = parse_rsc_library_page(rsc_text)

        if page_results is None:
            debug_file = f"humble_debug_page{page}.txt"
            with open(debug_file, "w", encoding="utf-8") as fh:
                fh.write(redact_keys_in_text(rsc_text))
            raise RuntimeError(
                f"Could not parse Humble library page {page} (HTTP {(res or {}).get('status')}). "
                f"Redacted response saved to {debug_file}."
            )

        all_results.extend(page_results)
        total_pages = parsed_total_pages
        print(
            f"Fetched Humble library page {page}/{max(total_pages, 1)} "
            f"({len(all_results)}/{total_docs} items)..."
        )
        if page < total_pages:
            time.sleep(0.4)
        page += 1

    return parse_library_results(all_results)


def fetch_revealed_key_from_content_page(driver, key):
    """Read an already-revealed key from its /home/library/content/<id> page if omitted in listing."""
    content_id = key.get("content_id")
    if not content_id:
        return ""
    _ensure_on_humble(driver)
    url = HUMBLE_CONTENT_URL + content_id
    res = driver.execute_async_script(JS_FETCH_TEXT, url)
    html = (res or {}).get("text") or ""
    return extract_key_from_content_html(html, key_id=key.get("key_id"))


def _reveal_key_via_ui(driver, key):
    """Fallback: open the content page in the visible browser and click the Reveal button."""
    content_id = key.get("content_id")
    if not content_id:
        return ""
    url = HUMBLE_CONTENT_URL + content_id
    driver.get(url)
    time.sleep(2.0)

    # Check if already revealed in the RSC payload
    existing = extract_key_from_content_html(driver.page_source, key_id=key.get("key_id"))
    if existing:
        return existing

    # Find a safe reveal button (explicitly skipping any gift buttons)
    buttons = driver.find_elements(By.CSS_SELECTOR, "button, [role='button']")
    for btn in buttons:
        try:
            text = re.sub(r"\s+", " ", (btn.text or "")).strip()
        except WebDriverException:
            continue
        if not text or GIFT_BUTTON_RE.search(text) or not REVEAL_BUTTON_RE.search(text):
            continue
        try:
            driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", btn)
            btn.click()
        except WebDriverException:
            continue

        # Wait up to 8 seconds for the key to render
        for _ in range(8):
            time.sleep(1.0)
            found = extract_key_from_content_html(driver.page_source, key_id=key.get("key_id"))
            if found:
                return found
            body_text = driver.find_element(By.TAG_NAME, "body").text
            m = STEAM_KEY_RE.search(body_text or "")
            if m:
                return m.group(0)
    return ""


def redeem_humble_key(driver, key):
    """Reveal an unrevealed key on Humble via redeemEntitlementAction (with UI fallback)."""
    content_id = key.get("content_id") or ""
    key_id = key.get("key_id") or ""
    integration_id = key.get("key_integration_id") or key.get("key_type") or "steam"

    if not content_id or not key_id:
        print(f"Cannot reveal key for {key.get('human_name')}: missing entitlement/key ID.")
        return ""

    _ensure_on_humble(driver)
    content_url = HUMBLE_CONTENT_URL + content_id
    action_id = discover_server_action_id(
        driver, content_url, "redeemEntitlementAction", FALLBACK_REDEEM_ACTION_ID
    )

    res = driver.execute_async_script(
        JS_REDEEM_ENTITLEMENT, content_url, action_id, key_id, integration_id
    )
    rsc_text = (res or {}).get("text") or ""
    parsed = parse_rsc_redeem_response(rsc_text)

    if isinstance(parsed, dict):
        if parsed.get("success") and parsed.get("key"):
            return str(parsed["key"]).strip()
        error_kind = parsed.get("errorKind")
        if error_kind:
            print(f"Humble could not reveal key for {key['human_name']}: {error_kind}")
            # Definitive provider/stock/expiry errors shouldn't be retried by UI clicking
            if error_kind in ("out_of_stock", "expired", "not_available_yet", "account_not_linked"):
                return ""

    # Fallback: try revealing directly on the content page in the visible browser
    print(f"Falling back to browser UI reveal for {key['human_name']}...")
    revealed = _reveal_key_via_ui(driver, key)
    _ensure_on_humble(driver)
    if not revealed:
        print(f"Error revealing key on Humble for {key['human_name']}.")
    return revealed


# ---------------------------------------------------------------------------
# Steam: visible-browser login, ownership lookup, key redemption
# ---------------------------------------------------------------------------

def valid_steam_key(key):
    if not isinstance(key, str):
        return False
    key = key.strip()
    key_parts = key.split("-")
    return (
        len(key) == 17
        and len(key_parts) == 3
        and all(len(part) == 5 for part in key_parts)
    )


def try_recover_steam_cookies(cookie_file, session):
    try:
        with open(cookie_file, "rb") as fh:
            cookies = pickle.load(fh)
        session.cookies.update(cookies)
        return True
    except Exception:
        return False


def export_steam_cookies(cookie_file, session):
    try:
        with open(cookie_file, "wb") as fh:
            pickle.dump(session.cookies, fh)
        return True
    except Exception:
        return False


def verify_steam_session(session):
    try:
        resp = session.get(STEAM_KEYS_PAGE, allow_redirects=False, timeout=20)
        return resp.status_code not in (301, 302, 303, 307, 308) and "sessionid" in session.cookies.get_dict()
    except requests.exceptions.RequestException:
        return False


def _cookies_from_driver_to_session(driver, session):
    for cookie in driver.get_cookies():
        domain = cookie.get("domain") or "store.steampowered.com"
        if "steampowered.com" not in domain:
            continue
        session.cookies.set(
            cookie["name"],
            cookie["value"],
            domain=domain,
            path=cookie.get("path", "/"),
        )


def steam_login(driver, timeout_seconds=600):
    """Sign into Steam web using saved cookies or the visible browser window."""
    session = requests.Session()
    if try_recover_steam_cookies(STEAM_COOKIE_FILE, session) and verify_steam_session(session):
        print("Reusing saved Steam session.")
        return session

    print("Opening Steam sign-in page in the browser window...")
    print("Please sign in to Steam (password or Steam Guard QR code); waiting automatically...")
    driver.get(STEAM_LOGIN_URL)

    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        try:
            url = driver.current_url or ""
            cookies = {c["name"]: c["value"] for c in driver.get_cookies()}
        except (InvalidSessionIdException, WebDriverException):
            print("Browser window was closed before Steam login completed.")
            sys.exit(1)

        on_register_page = url.startswith(STEAM_KEYS_PAGE)
        has_auth_cookie = "steamLoginSecure" in cookies and "sessionid" in cookies
        if on_register_page or (has_auth_cookie and "store.steampowered.com" in url and "/login" not in url):
            if not on_register_page:
                driver.get(STEAM_KEYS_PAGE)
                time.sleep(1.0)
            session = requests.Session()
            _cookies_from_driver_to_session(driver, session)
            if verify_steam_session(session):
                export_steam_cookies(STEAM_COOKIE_FILE, session)
                # Return the browser to Humble so same-origin Humble fetch() calls continue working
                driver.get(HUMBLE_LIBRARY_URL)
                return session
        time.sleep(1.0)

    print("Timed out waiting for Steam login.")
    sys.exit(1)


def get_app_names(steam_session, app_ids, batch_size=200):
    """Look up Steam app names via IStoreBrowseService/GetItems (no API key needed)."""
    names = {}
    app_ids = list(app_ids)
    for i in range(0, len(app_ids), batch_size):
        batch = app_ids[i:i + batch_size]
        payload = {
            "ids": [{"appid": appid} for appid in batch],
            "context": {"language": "english", "country_code": "US"},
        }
        try:
            resp = steam_session.get(
                STEAM_STORE_ITEMS_API,
                params={"input_json": json.dumps(payload)},
                timeout=30,
            )
            items = resp.json().get("response", {}).get("store_items", [])
        except Exception:
            items = []
        for item in items:
            if item.get("name") and item.get("appid"):
                names[item["appid"]] = item["name"]
    return names


def get_owned_apps(steam_session):
    owned_content = steam_session.get(STEAM_USERDATA_API, timeout=30).json()
    owned_app_ids = owned_content.get("rgOwnedApps", [])
    owned_app_details = get_app_names(steam_session, owned_app_ids)
    print(f"Found {len(owned_app_details)} owned Steam apps for ownership matching.")
    return owned_app_details


def normalize_title(title):
    if not title:
        return ""
    cleaned = title.lower()
    cleaned = re.sub(r"[™®©]", "", cleaned)
    cleaned = re.sub(r"[^a-z0-9]+", " ", cleaned)
    return cleaned.strip()


def match_ownership(owned_app_details, game, filter_live, normalized_owned=None):
    threshold = 70
    best_match = (0, None)

    if not game.get("human_name"):
        game["human_name"] = (
            game.get("machine_name")
            or game.get("key_type_human_name")
            or str(game.get("steam_app_id") or "Unknown")
        )

    # 1. Exact Steam AppID match (if provided)
    try:
        app_id = int(game["steam_app_id"]) if game.get("steam_app_id") else None
    except (TypeError, ValueError):
        app_id = None
    if app_id is not None and app_id in owned_app_details:
        return (100, app_id)

    # 2. Exact normalized title match
    norm_game = normalize_title(game["human_name"])
    if normalized_owned is None:
        normalized_owned = {normalize_title(name): aid for aid, name in owned_app_details.items()}
    if norm_game and norm_game in normalized_owned:
        return (100, normalized_owned[norm_game])

    # 3. Fuzzy string search based on product names
    matches = [
        (fuzz.token_set_ratio(appname, game["human_name"]), appid)
        for appid, appname in owned_app_details.items()
    ]
    refined_matches = [
        (fuzz.token_sort_ratio(owned_app_details[appid], game["human_name"]), appid)
        for score, appid in matches
        if score > threshold
    ]

    if filter_live and len(refined_matches) > 0:
        cls()
        best_match = max(refined_matches, key=lambda item: item[0])
        if best_match[0] == 100:
            return best_match
        print("Steam games you own:")
        for match in sorted(refined_matches, key=lambda item: item[0], reverse=True):
            print(f"     {owned_app_details[match[1]]}: {match[0]}")
        if prompt_yes_no(f'Is "{game["human_name"]}" in the above list?'):
            return best_match
        return (0, None)

    if len(refined_matches) > 0:
        best_match = max(refined_matches, key=lambda item: item[0])
    if best_match[0] < 35:
        best_match = (0, None)
    return best_match


def _redeem_steam(session, key, quiet=False):
    if not key:
        return 0
    session_id = session.cookies.get_dict().get("sessionid", "")
    blob = None
    for attempt in range(5):
        try:
            r = session.post(
                STEAM_REDEEM_API,
                data={"product_key": key, "sessionid": session_id},
                timeout=30,
            )
            blob = r.json()
            break
        except (requests.exceptions.RequestException, ValueError):
            time.sleep(min(60, 5 * (attempt + 1)))

    if blob is None:
        # Treat repeated network failures like a rate limit so the caller backs off and retries.
        blob = {"success": 0, "purchase_result_details": 53}

    if blob.get("success") == 1:
        for item in blob.get("purchase_receipt_info", {}).get("line_items", []):
            print("Redeemed " + item.get("line_item_description", key))
        return 0

    error_code = blob.get("purchase_result_details")
    if error_code is None:
        receipt = blob.get("purchase_receipt_info")
        if receipt is not None:
            error_code = receipt.get("result_detail")
    error_code = error_code or 53

    error_messages = {
        14: "The product code you've entered is not valid.",
        15: "The product code you've entered has already been activated by a different Steam account.",
        53: "There have been too many recent activation attempts from this account or IP address. Waiting to retry...",
        13: "Sorry, this product is not available for purchase in this country. Key has not been redeemed.",
        9: "This Steam account already owns the product(s) contained in this offer.",
        24: "This product code requires ownership of another product (base game) before activation.",
        36: "This product code requires PlayStation 3 activation first.",
        50: "This code is a Steam Gift Card or Steam Wallet Code.",
    }
    error_message = error_messages.get(
        error_code,
        f"An unexpected Steam error occurred (code {error_code}). Your product code has not been redeemed.",
    )
    if error_code != 53 or not quiet:
        print(error_message)
    return error_code


# ---------------------------------------------------------------------------
# CSV output & interactive prompts
# ---------------------------------------------------------------------------

def write_key(code, key):
    global files

    filename = "redeemed.csv"
    if code in (15, 9):
        filename = "already_owned.csv"
    elif code != 0:
        filename = "errored.csv"

    if filename not in files:
        files[filename] = open(filename, "a", encoding="utf-8-sig")
    human_name = (key.get("human_name") or "Unknown").replace(",", ".")
    gamekey = key.get("gamekey") or ""
    redeemed_key_val = key.get("redeemed_key_val") or ""
    files[filename].write(f"{gamekey},{human_name},{redeemed_key_val}\n")
    files[filename].flush()


def prompt_skipped(skipped_games):
    user_filtered = []
    with open("skipped.txt", "w", encoding="utf-8-sig") as fh:
        for skipped_game in skipped_games.keys():
            fh.write(skipped_game + "\n")

    print(
        f"Inside skipped.txt is a list of {len(skipped_games)} games that we think you already own, "
        "but aren't completely sure."
    )
    try:
        input(
            "Feel free to REMOVE from that list any games that you would like to try anyways, "
            "and when done press Enter to confirm. "
        )
    except SyntaxError:
        pass
    if os.path.exists("skipped.txt"):
        with open("skipped.txt", "r", encoding="utf-8-sig") as fh:
            user_filtered = [line.strip() for line in fh]
        os.remove("skipped.txt")
    return [
        skip_game
        for skip_name, skip_game in skipped_games.items()
        if skip_name not in user_filtered
    ]


def prompt_yes_no(question):
    answers = ["y", "n"]
    while True:
        ans = input(f"{question} [{'/'.join(answers)}] ").strip().lower()
        if ans in answers:
            return ans == "y"
        print(f"{ans} is not a valid answer")


def prompt_filter_live():
    while True:
        mode = input(
            "You can either see a list of games we think you already own later in a file, "
            "or filter them now. Would you like to see them now? [y/n] "
        ).strip().lower()
        if mode in ("y", "n"):
            return mode
        print("Enter y or n")


MODE_PROMPT = """Welcome to the Humble Exporter!
Which key export mode would you like to use?

[1] Auto-Redeem (Steam)
[2] Export keys to CSV
[3] Humble Choice chooser (not yet updated for Nov 2026 redesign)
"""


def prompt_mode():
    while True:
        print(MODE_PROMPT)
        mode = input("Choose 1, 2, or 3: ").strip()
        if mode in ("1", "2", "3"):
            return mode
        print("Invalid mode")


# ---------------------------------------------------------------------------
# Modes: Auto-Redeem (Mode 1) & Export (Mode 2)
# ---------------------------------------------------------------------------

def redeem_steam_keys(driver, humble_keys, dry_run=False, limit=None):
    session = steam_login(driver)

    print("Successfully signed in on Steam.")
    print("Getting your owned content to avoid attempting to register keys already owned...")

    owned_app_details = get_owned_apps(session)
    normalized_owned = {normalize_title(name): aid for aid, name in owned_app_details.items()}

    noted_keys = []
    exact_owned_count = 0
    for key in humble_keys:
        app_id = key.get("steam_app_id")
        if app_id is not None and app_id in owned_app_details:
            exact_owned_count += 1
            continue
        if normalize_title(key.get("human_name")) in normalized_owned:
            exact_owned_count += 1
            continue
        noted_keys.append(key)

    if exact_owned_count:
        print(f"Skipped {exact_owned_count} exact-match games you already own on Steam.")

    skipped_games = {}
    unowned_games = []

    filter_live = prompt_filter_live() == "y" if noted_keys else False

    for game in noted_keys:
        best_match = match_ownership(
            owned_app_details, game, filter_live, normalized_owned=normalized_owned
        )
        if best_match[1] is not None and best_match[1] in owned_app_details:
            skipped_games[game["human_name"].strip()] = game
        else:
            unowned_games.append(game)

    print(
        f"Filtered out game keys that you already own on Steam; {len(unowned_games)} keys unowned."
    )

    if skipped_games:
        unowned_games = unowned_games + prompt_skipped(skipped_games)
        print(f"{len(unowned_games)} keys will be attempted.")
        unowned_games = sorted(unowned_games, key=lambda g: humble_keys.index(g))

    if limit is not None and len(unowned_games) > limit:
        print(f"Limiting to first {limit} unowned key(s) (--limit {limit}).")
        unowned_games = unowned_games[:limit]

    if dry_run:
        print("\n[DRY RUN] Would process the following unowned Steam keys (no keys revealed or redeemed):")
        for idx, key in enumerate(unowned_games, 1):
            status = "revealed" if key.get("is_revealed") else "unrevealed"
            bundle = f" ({key['bundle_name']})" if key.get("bundle_name") else ""
            print(f"  {idx}. {key['human_name']}{bundle} [{status}]")
        return

    redeemed_names = set()
    redeemed_app_ids = set()

    for key in unowned_games:
        print(f"\nProcessing: {key['human_name']}")
        norm_name = normalize_title(key["human_name"])
        app_id = key.get("steam_app_id")

        if norm_name in redeemed_names or (app_id is not None and app_id in redeemed_app_ids):
            print("Duplicate game already handled in this run; recording in already_owned.csv.")
            write_key(9, key)
            continue

        if app_id is not None:
            redeemed_app_ids.add(app_id)
        redeemed_names.add(norm_name)

        if not key.get("redeemed_key_val"):
            if key.get("is_revealed"):
                # Marked redeemedAt on Humble but keyFormatted wasn't in listing; read content page
                key["redeemed_key_val"] = fetch_revealed_key_from_content_page(driver, key)
            else:
                key["redeemed_key_val"] = redeem_humble_key(driver, key)

        if not valid_steam_key(key.get("redeemed_key_val", "")):
            print(f"Key for {key['human_name']} is not a standard Steam key; logging to errored.csv.")
            write_key(1, key)
            continue

        code = _redeem_steam(session, key["redeemed_key_val"])
        animation = "|/-\\"
        seconds = 0
        while code == 53:
            current_animation = animation[seconds % len(animation)]
            print(
                f"Waiting for Steam rate limit to clear (up to 1 hour) {current_animation}",
                end="\r",
            )
            time.sleep(1)
            seconds += 1
            if seconds % 60 == 0:
                code = _redeem_steam(session, key["redeemed_key_val"], quiet=True)

        write_key(code, key)


def _format_csv_row(key, headers):
    row = []
    for col in headers:
        val = key.get(col)
        if val is not None:
            safe = str(val).replace('"', '""')
            row.append(f'"{safe}"')
        else:
            row.append("")
    return ",".join(row) + "\n"


def export_mode(driver, all_keys, dry_run=False, limit=None, reveal_delay=REVEAL_DELAY_SECONDS, output_filename=None):
    cls()
    export_key_headers = [
        "human_name",
        "bundle_name",
        "redeemed_key_val",
        "is_gift",
        "key_type_human_name",
        "is_expired",
        "steam_ownership",
        "humble_url",
    ]

    owned_app_details = None
    normalized_owned = None
    confirm_reveal = False

    print("Please configure your export:")
    export_steam_only = prompt_yes_no("Export only Steam keys?")
    export_revealed = prompt_yes_no("Export revealed keys?")
    export_unrevealed = prompt_yes_no("Export unrevealed keys?")
    if not export_revealed and not export_unrevealed:
        print("That leaves 0 keys...")
        return
    if export_unrevealed and not dry_run:
        limit_note = f" (capped at {limit} by --limit)" if limit is not None else ""
        reveal_unrevealed = prompt_yes_no(
            f"Reveal unrevealed keys{limit_note}? (This removes your ability to create gift links for them)"
        )
        if reveal_unrevealed:
            extra = "Steam " if export_steam_only else ""
            scope = f"up to {limit} unrevealed {extra}" if limit is not None else f"ALL {extra}"
            confirm_reveal = prompt_yes_no(
                f"Please CONFIRM that you would like {scope}keys on Humble to be revealed; this can't be undone."
            )
    if prompt_yes_no("Would you like to sign into Steam to detect ownership on the export data?"):
        steam_session = steam_login(driver)
        owned_app_details = get_owned_apps(steam_session)
        normalized_owned = {normalize_title(name): aid for aid, name in owned_app_details.items()}

    to_export = []
    for k in all_keys:
        if export_steam_only and k.get("key_type") != "steam":
            continue
        revealed = bool(k.get("is_revealed"))
        if (export_revealed and revealed) or (export_unrevealed and not revealed):
            to_export.append(k)

    if limit is not None and not confirm_reveal and len(to_export) > limit:
        print(f"Limiting export to first {limit} key(s) (--limit {limit}).")
        to_export = to_export[:limit]

    filename = output_filename or f"humble_export_{time.strftime('%Y%m%d-%H%M%S')}.csv"
    exported_count = 0
    revealed_count = 0
    reveal_attempts = 0
    total_to_reveal = sum(
        1 for k in to_export
        if confirm_reveal
        and not k.get("is_revealed")
        and not k.get("is_gift")
        and not k.get("is_expired")
        and not k.get("out_of_stock")
    )
    if confirm_reveal and limit is not None:
        total_to_reveal = min(total_to_reveal, limit)

    with open(filename, "w", encoding="utf-8-sig") as fh:
        fh.write(",".join(export_key_headers) + "\n")
        fh.flush()

        for tpk in to_export:
            revealed = bool(tpk.get("is_revealed"))
            can_reveal = (
                export_unrevealed
                and confirm_reveal
                and not revealed
                and not tpk.get("is_gift")
                and not tpk.get("is_expired")
                and not tpk.get("out_of_stock")
            )

            if confirm_reveal and limit is not None and reveal_attempts >= limit:
                break

            if can_reveal:
                if reveal_attempts > 0 and reveal_delay > 0:
                    time.sleep(reveal_delay)
                reveal_attempts += 1
                print(
                    f"[{reveal_attempts}/{max(total_to_reveal, 1)}] Revealing: {tpk['human_name']}...",
                    end=" ",
                    flush=True,
                )
                key_val = redeem_humble_key(driver, tpk)
                if key_val:
                    tpk["redeemed_key_val"] = key_val
                    tpk["is_revealed"] = True
                    revealed_count += 1
                    print("OK")
                else:
                    print("FAILED")
            elif revealed and not tpk.get("redeemed_key_val"):
                tpk["redeemed_key_val"] = fetch_revealed_key_from_content_page(driver, tpk)

            if owned_app_details is not None and tpk.get("key_type") == "steam":
                best = match_ownership(
                    owned_app_details, tpk, False, normalized_owned=normalized_owned
                )
                tpk["steam_ownership"] = best[1] is not None and best[1] in owned_app_details

            fh.write(_format_csv_row(tpk, export_key_headers))
            fh.flush()
            exported_count += 1

    if confirm_reveal:
        print(f"Exported {exported_count} key(s) ({revealed_count} newly revealed) to {filename}")
    else:
        print(f"Exported {exported_count} key(s) to {filename}")


def filter_previously_processed(steam_keys):
    filters = ["errored.csv", "already_owned.csv", "redeemed.csv"]
    filtered_values = set()
    for filter_file in filters:
        try:
            with open(filter_file, "r", encoding="utf-8-sig") as fh:
                for line in fh:
                    for col in line.strip().split(","):
                        val = col.strip()
                        if val:
                            filtered_values.add(val)
        except FileNotFoundError:
            pass

    if not filtered_values:
        return steam_keys, 0

    remaining = [
        key for key in steam_keys
        if not (key.get("redeemed_key_val") and key["redeemed_key_val"] in filtered_values)
    ]
    return remaining, len(steam_keys) - len(remaining)


def cls():
    os.system("cls" if os.name == "nt" else "clear")
    print_main_header()


def print_main_header():
    print("-=Humble Bundle Steam Key Redeemer (2026)=-")
    print("-------------------------------------------")


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Fetch Humble Bundle Steam keys (post-Nov 2026 redesign) and auto-redeem on Steam."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Check Humble & Steam login, library fetch, and ownership filtering without revealing or redeeming any keys.",
    )
    parser.add_argument(
        "--browser",
        choices=["auto", "brave", "chrome", "firefox", "edge"],
        default="auto",
        help="Browser to open for interactive login (default: auto).",
    )
    parser.add_argument(
        "--mode",
        choices=["1", "2", "3"],
        default=None,
        help="Skip the menu and run mode 1 (Auto-Redeem), 2 (Export), or 3 (Choice).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Limit how many keys are revealed (Mode 2) or attempted on Steam (Mode 1). Useful for testing 1 key first.",
    )
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit <= 0:
        parser.error("--limit must be a positive integer")
    return args


def main(argv=None):
    args = parse_args(argv)

    driver = get_visible_driver(preferred=args.browser)
    try:
        humble_login(driver)
        print("Successfully signed in on Humble Bundle.")
        print("Fetching your Humble library, please wait...")

        all_keys = fetch_humble_library_keys(driver)
        print(f"Loaded {len(all_keys)} total keys from your Humble library.")

        desired_mode = args.mode or prompt_mode()
        if desired_mode == "2":
            export_mode(driver, all_keys, dry_run=args.dry_run, limit=args.limit)
            return
        if desired_mode == "3":
            print(
                "Humble Choice chooser mode has not yet been updated for Humble's November 2026 redesign."
            )
            return

        # Mode 1: Auto-Redeem Steam keys
        cls()
        raw_steam_keys = [k for k in all_keys if k.get("key_type") == "steam"]
        gifted_count = sum(1 for k in raw_steam_keys if k.get("is_gift"))
        expired_count = sum(1 for k in raw_steam_keys if k.get("is_expired"))
        oos_count = sum(1 for k in raw_steam_keys if k.get("out_of_stock") and not k.get("is_revealed"))

        steam_keys = [
            k for k in raw_steam_keys
            if not k.get("is_gift") and not k.get("is_expired") and not (k.get("out_of_stock") and not k.get("is_revealed"))
        ]

        if gifted_count or expired_count or oos_count:
            print(
                f"Excluded {gifted_count} gifted, {expired_count} expired, "
                f"and {oos_count} out-of-stock Steam keys."
            )

        steam_keys, filtered_count = filter_previously_processed(steam_keys)
        if filtered_count:
            print(f"Filtered {filtered_count} keys from previous runs.")

        revealed_keys = [k for k in steam_keys if k.get("is_revealed")]
        unrevealed_keys = [k for k in steam_keys if not k.get("is_revealed")]

        print(
            f"{len(steam_keys)} Steam keys total -- "
            f"{len(revealed_keys)} revealed, {len(unrevealed_keys)} unrevealed"
        )

        if not steam_keys:
            print("No eligible Steam keys found to process.")
            return

        will_reveal_keys = prompt_yes_no(
            "Would you like to reveal un-revealed Steam keys on Humble? "
            "(Revealing keys removes your ability to generate gift links for them)"
        )
        if will_reveal_keys:
            try_already_revealed = prompt_yes_no(
                "Would you like to attempt redeeming already-revealed keys as well?"
            )
            target_keys = steam_keys if try_already_revealed else unrevealed_keys
        else:
            target_keys = revealed_keys

        if not target_keys:
            print("No keys selected to process.")
            return

        redeem_steam_keys(driver, target_keys, dry_run=args.dry_run, limit=args.limit)
    finally:
        for fh in files.values():
            try:
                fh.close()
            except Exception:
                pass
        try:
            driver.quit()
        except Exception:
            pass


if __name__ == "__main__":
    main()
