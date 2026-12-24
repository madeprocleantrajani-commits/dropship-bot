"""
CJdropshipping Product Research Bot
------------------------------------
Searches CJdropshipping for products using the official API 2.0 and finds
the cheapest, best-margin sourcing options for your store.

Why the API (not scraping)?
  CJ hides prices, stock and shipping behind a login, so scraping the public
  site returns almost nothing useful. The official API 2.0 is free and returns
  real sell price, variants, stock location and listing data.

Setup (one time):
  1. Log in to CJdropshipping -> Account -> Authorization -> API
  2. Generate an API key
  3. Add to your .env file:
       CJ_EMAIL=you@example.com
       CJ_API_KEY=your-api-key

Notes:
  - The access token is valid ~15 days and is cached to data/cj_token.json.
    CJ rate-limits the token endpoint to 1 request / 5 minutes, so we MUST
    reuse the cached token instead of re-authenticating every run.
  - Product list is limited to ~1 request/second, so we sleep between calls.

Outputs: data/cj_YYYY-MM-DD.json
Run:
  python cj_scanner.py                       # scan winter keywords from config
  python cj_scanner.py "wool socks" "gloves" # scan custom keywords
"""
import json
import time
import random
from datetime import datetime, timedelta

import requests

from config import (
    DATA_DIR,
    REQUEST_DELAY,
    CJ_EMAIL,
    CJ_API_KEY,
    CJ_API_BASE,
    CJ_TOKEN_FILE,
    CJ_WINTER_KEYWORDS,
    get_logger,
)
from alert_bot import send_alert

log = get_logger("cj_scanner")


# ---------------------------------------------------------------------------
# Authentication (with on-disk token cache)
# ---------------------------------------------------------------------------
def _load_cached_token() -> str | None:
    """Return a cached, still-valid access token, or None."""
    if not CJ_TOKEN_FILE.exists():
        return None
    try:
        with open(CJ_TOKEN_FILE) as f:
            data = json.load(f)
        expiry = datetime.fromisoformat(data["expiry"])
        # Refresh a day early to be safe.
        if datetime.now() < expiry - timedelta(days=1):
            return data["accessToken"]
        log.info("Cached CJ token expired.")
    except (json.JSONDecodeError, KeyError, ValueError) as e:
        log.warning(f"Could not read cached CJ token: {e}")
    return None


def _save_token(access_token: str, expiry_iso: str | None):
    """Persist the access token to disk."""
    # CJ tokens last ~15 days; fall back to 14 if CJ doesn't return an expiry.
    if expiry_iso:
        try:
            expiry = datetime.fromisoformat(expiry_iso.replace("Z", "+00:00")).replace(tzinfo=None)
        except ValueError:
            expiry = datetime.now() + timedelta(days=14)
    else:
        expiry = datetime.now() + timedelta(days=14)

    with open(CJ_TOKEN_FILE, "w") as f:
        json.dump({"accessToken": access_token, "expiry": expiry.isoformat()}, f)
    log.info(f"CJ token cached (expires ~{expiry.date()}).")


def get_access_token(force: bool = False) -> str | None:
    """
    Get a CJ API access token, reusing the cached one when possible.
    Returns None if credentials are missing or auth fails.
    """
    if not force:
        cached = _load_cached_token()
        if cached:
            return cached

    if not CJ_EMAIL or not CJ_API_KEY:
        log.error(
            "CJ credentials missing. Set CJ_EMAIL and CJ_API_KEY in .env "
            "(CJ account > Authorization > API)."
        )
        return None

    url = f"{CJ_API_BASE}/authentication/getAccessToken"
    try:
        resp = requests.post(
            url,
            json={"email": CJ_EMAIL, "password": CJ_API_KEY},
            headers={"Content-Type": "application/json"},
            timeout=20,
        )
        data = resp.json()
    except requests.RequestException as e:
        log.error(f"CJ auth request failed: {e}")
        return None
    except json.JSONDecodeError:
        log.error("CJ auth returned non-JSON response.")
        return None

    if not data.get("result") or "data" not in data:
        log.error(f"CJ auth failed: {data.get('message', 'unknown error')}")
        return None

    token = data["data"].get("accessToken")
    expiry = data["data"].get("accessTokenExpiryDate")
    if token:
        _save_token(token, expiry)
        return token

    log.error("CJ auth response had no accessToken.")
    return None


# ---------------------------------------------------------------------------
# Product search
# ---------------------------------------------------------------------------
def search_cj(keyword: str, token: str, page_size: int = 20) -> list[dict]:
    """
    Search CJ product list for a keyword.
    Returns a normalized list of product dicts.
    """
    url = f"{CJ_API_BASE}/product/list"
    params = {"productNameEn": keyword, "pageNum": 1, "pageSize": page_size}
    headers = {"CJ-Access-Token": token}

    try:
        resp = requests.get(url, params=params, headers=headers, timeout=25)
        data = resp.json()
    except requests.RequestException as e:
        log.error(f"CJ search request failed for '{keyword}': {e}")
        return []
    except json.JSONDecodeError:
        log.error(f"CJ search returned non-JSON for '{keyword}'.")
        return []

    if not data.get("result"):
        log.warning(f"CJ search '{keyword}': {data.get('message', 'no result')}")
        return []

    rows = (data.get("data") or {}).get("list") or []
    products = []
    for row in rows:
        price = _parse_cj_price(row.get("sellPrice"))
        product = {
            "search_keyword": keyword,
            "title": row.get("productNameEn", "").strip(),
            "sku": row.get("productSku", ""),
            "price_usd": price,
            "price_raw": str(row.get("sellPrice", "")),
            "category": row.get("categoryName", ""),
            "image": row.get("productImage", ""),
            "listed_count": row.get("listedNum"),
            "warehouses": row.get("sellCountry") or row.get("entryName", ""),
            "url": f"https://cjdropshipping.com/product-detail.html?id={row.get('pid', '')}",
            "pid": row.get("pid", ""),
        }
        if product["title"]:
            products.append(product)

    log.info(f"CJ '{keyword}': {len(products)} products.")
    return products


def _parse_cj_price(sell_price) -> float | None:
    """
    CJ sellPrice can be a number or a range string like '2.50 -- 3.80'.
    Return the LOW end (best-case source cost) as a float.
    """
    if sell_price is None:
        return None
    try:
        s = str(sell_price).replace("--", "-")
        first = s.split("-")[0].strip()
        return round(float(first), 2)
    except (ValueError, IndexError):
        return None


# ---------------------------------------------------------------------------
# Margin analysis
# ---------------------------------------------------------------------------
def calculate_margins(products: list[dict], shipping_est: float = 3.0) -> list[dict]:
    """
    Add margin analysis. Retail rule of thumb: 2.5x-4x the landed cost.
    landed cost = source price + estimated shipping.
    Ad cost estimated at ~30% of retail (typical Meta dropshipping CPA share).
    """
    for p in products:
        src = p.get("price_usd")
        if src and src > 0:
            landed = round(src + shipping_est, 2)
            retail_3x = round(landed * 3, 2)
            ad_cost = round(retail_3x * 0.30, 2)
            p["margin_analysis"] = {
                "source_price": src,
                "shipping_est": shipping_est,
                "landed_cost": landed,
                "retail_2.5x": round(landed * 2.5, 2),
                "retail_3x": retail_3x,
                "retail_4x": round(landed * 4, 2),
                "est_ad_cost_at_3x": ad_cost,
                "net_profit_at_3x": round(retail_3x - landed - ad_cost, 2),
            }
    return products


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------
def scan_for_keywords(keywords: list[str]) -> dict:
    """Scan CJ for a list of keywords. Returns {keyword: [products]}."""
    token = get_access_token()
    if not token:
        log.error("No CJ access token — aborting scan.")
        return {}

    results = {}
    for kw in keywords:
        products = search_cj(kw, token)
        products = calculate_margins(products)
        # Cheapest viable source first.
        products.sort(key=lambda x: x.get("price_usd") or 9999)
        results[kw] = products
        time.sleep(REQUEST_DELAY + random.uniform(0.5, 1.5))
    return results


def run_cj_scan(keywords: list[str] = None):
    """Run a CJ scan and save a report with the best deals."""
    keywords = keywords or CJ_WINTER_KEYWORDS
    log.info(f"Scanning CJ for {len(keywords)} keywords...")

    results = scan_for_keywords(keywords)
    if not results:
        return None

    report = {
        "scan_date": datetime.now().isoformat(),
        "source": "cjdropshipping-api",
        "keywords_scanned": len(keywords),
        "total_products_found": sum(len(v) for v in results.values()),
        "results": {},
        "best_deals": [],
    }

    for kw, products in results.items():
        report["results"][kw] = products[:15]
        for p in products[:5]:
            if p.get("price_usd") and p["price_usd"] < 10:
                ma = p.get("margin_analysis", {})
                report["best_deals"].append({
                    "keyword": kw,
                    "title": p.get("title", "")[:80],
                    "source_price": p.get("price_usd"),
                    "landed_cost": ma.get("landed_cost"),
                    "suggested_retail": ma.get("retail_3x"),
                    "net_profit_est": ma.get("net_profit_at_3x"),
                    "url": p.get("url"),
                })

    report["best_deals"].sort(key=lambda d: d.get("net_profit_est") or 0, reverse=True)

    today = datetime.now().strftime("%Y-%m-%d")
    output_file = DATA_DIR / f"cj_{today}.json"
    with open(output_file, "w") as f:
        json.dump(report, f, indent=2, default=str)
    log.info(f"CJ report saved: {output_file}")

    if report["best_deals"]:
        msg = "CJ SCAN COMPLETE\n"
        msg += f"Products found: {report['total_products_found']}\n\n"
        msg += "BEST DEALS (source < $10), by profit:\n"
        for d in report["best_deals"][:5]:
            msg += (
                f"  - {d['title'][:40]}...\n"
                f"    Cost: ${d['source_price']} (landed ${d['landed_cost']}) | "
                f"Retail: ${d['suggested_retail']} | "
                f"Profit: ${d['net_profit_est']}\n"
            )
        send_alert(msg)

    return report


if __name__ == "__main__":
    import sys

    custom = sys.argv[1:] if len(sys.argv) > 1 else None
    run_cj_scan(custom)
