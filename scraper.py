#!/usr/bin/env python3
"""
Sigma Lens Price Comparison Scraper v5
Fixes:
- Your site: use ZenRows (Cloudflare bypass)
- CameraMix: get name from <a title="..."> attribute, not link text
- PClub: it's OpenCart not WooCommerce — fix selectors
- Amazon/Noon: fix ZenRows API key environment variable reading
- CamTime: already working, keep as-is
"""

import requests
from bs4 import BeautifulSoup
import gspread
from google.oauth2.service_account import Credentials
from datetime import datetime
import time, re, logging, sys, os

# ── Logging ───────────────────────────────────────────────────────────────────
LOG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'logs')
os.makedirs(LOG_DIR, exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    handlers=[
        logging.FileHandler(os.path.join(LOG_DIR, 'scraper.log')),
        logging.StreamHandler(sys.stdout)
    ]
)
log = logging.getLogger(__name__)

# ── Config ────────────────────────────────────────────────────────────────────
BASE_DIR             = os.path.dirname(os.path.abspath(__file__))
SERVICE_ACCOUNT_FILE = os.path.join(BASE_DIR, 'service-account.json')
GOOGLE_SHEET_NAME    = 'Sigma Price Comparison'
YOUR_SITE_BASE       = 'https://ksa.amt.tv/brand/sigma.html'

# ZenRows API key — stored as GitHub secret ZENROWS_API_KEY
ZENROWS_KEY = os.environ.get('ZENROWS_API_KEY', '')

HEADERS = {
    'User-Agent'     : 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
    'Accept-Language': 'en-US,en;q=0.9,ar;q=0.8',
    'Accept'         : 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
}

COLUMNS = [
    'Timestamp', 'Source', 'Product Name', 'SKU / Model',
    'Competitor Price (SAR)', 'Competitor Availability',
    'Your Price (SAR)', 'Your Availability',
    'Price Diff (SAR)', 'Status', 'Product URL'
]


# ══════════════════════════════════════════════════════════════════════════════
# ZENROWS FETCH — handles Cloudflare + bot protection
# ══════════════════════════════════════════════════════════════════════════════

def zenrows_get(url, render_js=False, retries=2, wait=5000):
    """Fetch a URL through ZenRows proxy to bypass bot protection."""
    if not ZENROWS_KEY:
        log.warning(f'  ZenRows key missing — cannot fetch {url}')
        return None
    params = {
        'apikey'        : ZENROWS_KEY,
        'url'           : url,
        'antibot'       : 'true',
        'premium_proxy' : 'true',
        'proxy_country' : 'sa',
    }
    if render_js:
        params['js_render'] = 'true'
        params['wait']      = str(wait)

    for attempt in range(retries):
        try:
            r = requests.get('https://api.zenrows.com/v1/', params=params, timeout=90)
            log.info(f'  ZenRows GET {url} -> HTTP {r.status_code}')
            if r.status_code == 200:
                r.encoding = r.apparent_encoding or 'utf-8'
                return BeautifulSoup(r.text, 'lxml')
            elif r.status_code == 422:
                log.warning(f'  ZenRows: unprocessable URL — {r.text[:200]}')
                return None
            time.sleep(3)
        except Exception as e:
            log.warning(f'  ZenRows attempt {attempt+1} error: {e}')
            time.sleep(3)
    return None


def plain_get(url, retries=3):
    """Plain requests fetch — for sites that don't block."""
    sess = requests.Session()
    sess.headers.update(HEADERS)
    for attempt in range(retries):
        try:
            r = sess.get(url, timeout=30)
            log.info(f'  GET {url} -> HTTP {r.status_code} | {len(r.content)} bytes')
            if r.status_code == 200:
                r.encoding = r.apparent_encoding or 'utf-8'
                return BeautifulSoup(r.text, 'lxml')
            time.sleep(3)
        except Exception as e:
            log.warning(f'  Attempt {attempt+1} error: {e}')
            time.sleep(3)
    return None


# ══════════════════════════════════════════════════════════════════════════════
# LENS MATCHING
# ══════════════════════════════════════════════════════════════════════════════

def extract_lens_specs(name):
    n = name.upper()
    # Extract zoom ranges e.g. 20-200mm → {'type':'zoom','min':'20','max':'200'}
    zoom = re.findall(r'(\d{1,4})-(\d{1,4})\s*MM', n)
    is_zoom = len(zoom) > 0
    zoom_min = zoom[0][0] if zoom else None
    zoom_max = zoom[0][1] if zoom else None
    # For primes, extract single focal length
    prime_focal = None
    if not zoom:
        primes = re.findall(r'(\d{1,4}(?:\.\d+)?)\s*MM', n)
        prime_focal = primes[0] if primes else None

    aperture = re.findall(r'F/?(\d+(?:\.\d+)?)', n)
    if not aperture:
        aperture = re.findall(r'1:(\d+(?:\.\d+)?)', n)
    # Only keep first aperture value (widest)
    aperture = aperture[:1]

    fmt    = [c for c in ['DG','DC','DN'] if re.search(r'\b'+c+r'\b', n)]
    line   = [c for c in ['EX','HSM','OS','APO','IF','MACRO','FISHEYE'] if re.search(r'\b'+c+r'\b', n)]
    series = [c for c in ['ART','CONTEMPORARY','SPORT'] if re.search(r'\b'+c+r'\b', n)]
    mounts = ['CANON EF','CANON RF','NIKON F','NIKON Z','SONY E','SONY A',
              'L-MOUNT','L MOUNT','PENTAX','MFT','MICRO FOUR THIRDS']
    mount  = [m for m in mounts if m in n]
    return {
        'is_zoom'    : is_zoom,
        'zoom_min'   : zoom_min,
        'zoom_max'   : zoom_max,
        'prime_focal': prime_focal,
        'aperture'   : aperture,
        'format'     : fmt,
        'line'       : line,
        'series'     : series,
        'mount'      : mount,
    }


def score_lens_match(a, b):
    """
    Strict matching:
    - A zoom must match another zoom with SAME min AND max focal length
    - A prime must match another prime with SAME focal length
    - A zoom never matches a prime (20-200mm ≠ 20mm)
    - Aperture must match if both have it
    - Format (DG/DC/DN) must match if both have it
    """
    # ── Focal length — STRICT ────────────────────────────────────────────────
    if a['is_zoom'] != b['is_zoom']:
        # One is zoom, other is prime → never a match
        return 0

    if a['is_zoom'] and b['is_zoom']:
        # Both zooms: min AND max must match exactly
        if a['zoom_min'] != b['zoom_min'] or a['zoom_max'] != b['zoom_max']:
            return 0
        focal_score = 80
    elif a['prime_focal'] and b['prime_focal']:
        # Both primes: focal length must match exactly
        if a['prime_focal'] != b['prime_focal']:
            return 0
        focal_score = 80
    else:
        # Can't determine focal — no match
        return 0

    score = focal_score

    # ── Aperture — STRICT ───────────────────────────────────────────────────
    if a['aperture'] and b['aperture']:
        if a['aperture'][0] != b['aperture'][0]:
            return 0   # Different max aperture = different lens
        score += 30

    # ── Format (DG/DC/DN) — STRICT ──────────────────────────────────────────
    if a['format'] and b['format']:
        if not set(a['format']) & set(b['format']):
            return 0   # DG ≠ DC ≠ DN
        score += 20

    # ── Series bonus ────────────────────────────────────────────────────────
    if a['series'] and b['series']:
        if set(a['series']) & set(b['series']):
            score += 15
        else:
            score -= 20  # Art ≠ Contemporary ≠ Sport

    # ── Line codes bonus ────────────────────────────────────────────────────
    if a['line'] and b['line']:
        score += 5 * len(set(a['line']) & set(b['line']))

    # ── Mount bonus ─────────────────────────────────────────────────────────
    if a['mount'] and b['mount']:
        if set(a['mount']) & set(b['mount']):
            score += 10
        else:
            score -= 5  # Different mount is a hint but not disqualifying

    return score


def match_products(competitor_name, your_products):
    comp_specs = extract_lens_specs(competitor_name)
    best_score, best_match, best_name = 0, None, None
    for your_name, your_data in your_products.items():
        s = score_lens_match(comp_specs, extract_lens_specs(your_name))
        if s > best_score:
            best_score = s
            best_match = your_data
            best_name  = your_name
    if best_score >= 80:  # Must at least match focal length exactly
        return best_match.get('price'), best_match.get('availability'), best_name
    # Token fallback
    ta = set(re.findall(r'[\w.]+', competitor_name.lower()))
    for your_name, your_data in your_products.items():
        tb = set(re.findall(r'[\w.]+', your_name.lower()))
        if len(ta & tb) >= 2:
            return your_data.get('price'), your_data.get('availability'), your_name
    return None, None, None


# ══════════════════════════════════════════════════════════════════════════════
# UTILITIES
# ══════════════════════════════════════════════════════════════════════════════

def clean_price(s):
    """Extract numeric price, strips Arabic text, currency symbols, tax suffixes."""
    if not s:
        return None
    s = str(s)
    # Remove Arabic characters
    s = re.sub(r'[\u0600-\u06FF\u0750-\u077F\uFB50-\uFDFF\uFE70-\uFEFF]+', ' ', s)
    # Remove currency symbols including the ⃁ symbol used by CameraMix
    s = re.sub(r'[^\d.,\s]', ' ', s)
    # Take only the first number found (before any tax/second price)
    numbers = re.findall(r'\d[\d,]*(?:\.\d+)?', s)
    if not numbers:
        return None
    # Pick the largest number (usually the actual price, not a quantity)
    try:
        return max(float(n.replace(',', '')) for n in numbers)
    except:
        return None


def detect_availability(tag):
    t = tag.get_text().lower()
    if any(x in t for x in ['out of stock','unavailable','sold out','غير متوفر','نفذ','not available']):
        return 'Out of Stock'
    if any(x in t for x in ['in stock','add to cart','buy now','متوفر','أضف للسلة','add to bag']):
        return 'In Stock'
    return 'Unknown'


# ══════════════════════════════════════════════════════════════════════════════
# YOUR SITE — ZenRows bypasses Cloudflare
# ══════════════════════════════════════════════════════════════════════════════

def scrape_your_site():
    log.info('Scraping YOUR site: ksa.amt.tv ...')
    products = {}

    if not ZENROWS_KEY:
        log.warning('  Your site: ZENROWS_API_KEY not set — skipping')
        return products

    page = 1
    while True:
        url  = f'{YOUR_SITE_BASE}?p={page}' if page > 1 else YOUR_SITE_BASE
        soup = zenrows_get(url, render_js=False)
        if not soup:
            break

        items = soup.select('.product-item, .item.product, li.product-item')
        if not items:
            log.info(f'  Your site page {page}: no items found, stopping')
            break

        for item in items:
            name_el = (
                item.select_one('.product-item-name a') or
                item.select_one('a.product-item-link') or
                item.select_one('.product-name a') or
                item.select_one('h2 a') or
                item.select_one('h3 a')
            )
            price_el = (
                item.select_one('[data-price-type="finalPrice"] .price') or
                item.select_one('.special-price .price') or
                item.select_one('.price-box .price') or
                item.select_one('.price')
            )
            name     = name_el.get_text(strip=True) if name_el else ''
            prod_url = name_el.get('href', '')       if name_el else ''
            price    = clean_price(price_el.get_text(strip=True) if price_el else '')
            avail    = detect_availability(item)
            if avail == 'Unknown':
                avail = 'In Stock'
            if name:
                products[name] = {'price': price, 'availability': avail, 'url': prod_url}

        log.info(f'  Your site page {page}: {len(items)} products')
        if not soup.select_one('a.next, .pages-item-next a, [title="Next"]'):
            break
        page += 1
        time.sleep(2)

    log.info(f'  YOUR site total: {len(products)} products')
    return products


# ══════════════════════════════════════════════════════════════════════════════
# CAMERAMIX — Fix: get name from <a title="..."> not link text
# The product name is in the title attribute of the product image link
# ══════════════════════════════════════════════════════════════════════════════

def scrape_cameramix():
    log.info('Scraping CameraMix ...')
    products = []
    page     = 1
    base     = 'https://www.cameramix.com/index.php?route=product/search&search=sigma&category_id=67&limit=100'

    while True:
        url  = f'{base}&page={page}' if page > 1 else base
        soup = plain_get(url)
        if not soup:
            break

        items = soup.select('.product-layout, .product-thumb')
        log.info(f'  CameraMix page {page}: {len(items)} items')
        if not items:
            break

        for item in items:
            # The product name is in the title attribute of the product image anchor
            # e.g. <a title="Sigma 105mm f/1.4 DG HSM Art Lens for Canon EF">
            link_el = item.select_one('a.product-image, a[title*="Sigma"], a[title*="sigma"]')
            name    = ''
            prod_url = ''
            if link_el:
                name     = link_el.get('title', '').strip()
                prod_url = link_el.get('href', '').strip()

            # Fallback: try h4 text if title not found
            if not name:
                h4 = item.select_one('h4 a, h3 a, .name a')
                if h4:
                    name     = h4.get_text(strip=True)
                    prod_url = h4.get('href', '')

            # Price
            price_el = (
                item.select_one('.price-new') or
                item.select_one('.price-normal') or
                item.select_one('.price')
            )
            raw_price = price_el.get_text(strip=True) if price_el else ''
            price     = clean_price(raw_price)

            avail = detect_availability(item)
            if avail == 'Unknown' and price:
                avail = 'In Stock'

            # Skip "Quick view" text items and empty names
            if name and name.lower() not in ('quick view', 'quickview', ''):
                products.append({'name': name, 'price': price,
                                 'availability': avail, 'url': prod_url, 'sku': ''})

        nxt = soup.select_one('ul.pagination li.active + li a, [aria-label="Next"]')
        if not nxt:
            break
        page += 1
        time.sleep(1.5)

    log.info(f'  CameraMix total: {len(products)}')
    return products


# ══════════════════════════════════════════════════════════════════════════════
# PCLUB — It's OpenCart (journal theme), not WooCommerce
# Fix selectors based on HTML dump showing oc20 class and Journal theme
# ══════════════════════════════════════════════════════════════════════════════

def scrape_pclub():
    log.info('Scraping PClub ...')
    products = []
    page     = 1
    base     = 'https://pclub.com.sa/sigma-2-33'

    while True:
        url  = f'{base}?page={page}' if page > 1 else base
        # Try plain first, fall back to ZenRows if blocked
        soup = plain_get(url)
        if not soup:
            log.info('  PClub: plain_get failed, trying ZenRows ...')
            soup = zenrows_get(url)
        if not soup:
            break

        items = soup.select('.product-layout, .product-thumb')
        log.info(f'  PClub page {page}: {len(items)} items')

        if not items:
            break

        for item in items:
            name     = ''
            prod_url = ''

            # Strategy 1: name from <a title="..."> on image link
            for a in item.select('a[title]'):
                t = a.get('title', '').strip()
                skip = ('quick view','quickview','add to wish list',
                        'compare this product','add to compare',
                        'compare','wish list','')
                if t and t.lower() not in skip and len(t) > 10:
                    name     = t
                    prod_url = a.get('href', '')
                    break

            # Strategy 2: name from h4/h3/h2 link text
            if not name:
                for sel in ['h4 a', 'h3 a', 'h2 a', '.name a', '.product-name a']:
                    el = item.select_one(sel)
                    if el:
                        t = el.get_text(strip=True)
                        skip = ('quick view','quickview','add to wish list',
                                'compare this product','add to compare',
                                'compare','wish list','')
                        if t and t.lower() not in skip and len(t) > 10:
                            name     = t
                            prod_url = el.get('href', '')
                            break

            # Strategy 3: any link whose href contains the site domain
            if not name:
                for a in item.select('a[href*="pclub.com.sa"]'):
                    t = a.get('title', '') or a.get_text(strip=True)
                    skip = ('quick view','quickview','add to wish list',
                            'compare this product','add to compare',
                            'compare','wish list','')
                    if t and t.lower() not in skip and len(t) > 10:
                        name     = t.strip()
                        prod_url = a.get('href', '')
                        break

            price_el = (
                item.select_one('.price-new') or
                item.select_one('.price-normal') or
                item.select_one('.price')
            )
            price = clean_price(price_el.get_text(strip=True) if price_el else '')

            avail = detect_availability(item)
            if avail == 'Unknown' and price:
                avail = 'In Stock'

            # Log first few to verify
            if len(products) < 3:
                log.info(f'  PClub sample -> name="{name}" price="{price}"')

            if name:
                products.append({'name': name, 'price': price,
                                 'availability': avail, 'url': prod_url, 'sku': ''})

        nxt = soup.select_one('ul.pagination li.active + li a, [aria-label="Next"]')
        if not nxt:
            break
        page += 1
        time.sleep(1.5)

    log.info(f'  PClub total: {len(products)}')
    return products


# ══════════════════════════════════════════════════════════════════════════════
# CAMTIME — Working fine, just keep price cleaning
# ══════════════════════════════════════════════════════════════════════════════

def scrape_camtime():
    log.info('Scraping CamTime ...')
    products = []
    page     = 1
    base     = 'https://www.camtime.sa/index.php?route=product/search&search=sigma&limit=100'

    while True:
        url  = f'{base}&page={page}' if page > 1 else base
        soup = plain_get(url)
        if not soup:
            break

        items = soup.select('.product-layout, .product-thumb')
        log.info(f'  CamTime page {page}: {len(items)} items')
        if not items:
            break

        for item in items:
            name_el = (
                item.select_one('.caption h4 a') or
                item.select_one('h4 a') or
                item.select_one('h3 a') or
                item.select_one('.name a')
            )
            price_el = (
                item.select_one('.price-new') or
                item.select_one('.price-normal') or
                item.select_one('.price')
            )
            name  = name_el.get_text(strip=True)  if name_el  else ''
            price = clean_price(price_el.get_text(strip=True) if price_el else '')
            avail = detect_availability(item)
            if avail == 'Unknown' and price:
                avail = 'In Stock'
            link     = item.select_one('a[href]')
            prod_url = link.get('href', '') if link else ''
            if name:
                products.append({'name': name, 'price': price,
                                 'availability': avail, 'url': prod_url, 'sku': ''})

        nxt = soup.select_one('ul.pagination li.active + li a, [aria-label="Next"]')
        if not nxt:
            break
        page += 1
        time.sleep(1.5)

    log.info(f'  CamTime total: {len(products)}')
    return products


# ══════════════════════════════════════════════════════════════════════════════
# LENZCAMERA — Shopify API (working perfectly)
# ══════════════════════════════════════════════════════════════════════════════

def scrape_lenzcamera():
    log.info('Scraping LenzCamera (Shopify API) ...')
    products = []
    page = 1
    while True:
        url = f'https://lenzcamera.com/collections/sigma/products.json?limit=250&page={page}'
        try:
            r    = requests.get(url, headers=HEADERS, timeout=20)
            data = r.json().get('products', [])
            if not data:
                break
            for item in data:
                v = (item.get('variants') or [{}])[0]
                products.append({
                    'name'        : item.get('title', ''),
                    'price'       : v.get('price', ''),
                    'availability': 'In Stock' if v.get('available') else 'Out of Stock',
                    'url'         : 'https://lenzcamera.com/products/' + item.get('handle', ''),
                    'sku'         : v.get('sku', '')
                })
            log.info(f'  LenzCamera page {page}: {len(data)} items')
            if len(data) < 250:
                break
            page += 1
            time.sleep(1)
        except Exception as e:
            log.error(f'  LenzCamera error: {e}')
            break
    log.info(f'  LenzCamera total: {len(products)}')
    return products


# ══════════════════════════════════════════════════════════════════════════════
# AMAZON — ZenRows (bypasses all bot protection)
# ══════════════════════════════════════════════════════════════════════════════

def scrape_amazon():
    log.info('Scraping Amazon SA ...')
    products = []

    if not ZENROWS_KEY:
        log.warning('  Amazon: ZENROWS_API_KEY secret not found — skipping')
        return products

    log.info(f'  Amazon: ZenRows key found (length={len(ZENROWS_KEY)})')
    page_num = 1
    base     = 'https://www.amazon.sa/s?srs=18096756031&rh=p_89%3ASigma&language=en_AE'

    while True:
        url  = base if page_num == 1 else f'{base}&page={page_num}'
        soup = zenrows_get(url, render_js=False)
        if not soup:
            break

        items = soup.select('[data-component-type="s-search-result"]')
        log.info(f'  Amazon page {page_num}: {len(items)} results')
        if not items:
            title = soup.select_one('title')
            log.info(f'  Amazon page title: {title.get_text() if title else "none"}')
            break

        for i, item in enumerate(items):
            # Log raw HTML of first item to find correct selector
            if i == 0:
                log.info(f'  Amazon first item HTML:\n{str(item)[:1500]}')
            # Try multiple Amazon name selectors
            name_el = (
                item.select_one('h2 a span') or
                item.select_one('.a-size-medium.a-color-base.a-text-normal') or
                item.select_one('.a-size-base-plus.a-color-base.a-text-normal') or
                item.select_one('h2 span') or
                item.select_one('[data-cy="title-recipe"] span') or
                item.select_one('h2')
            )
            name = name_el.get_text(strip=True) if name_el else ''
            if i < 3:
                log.info(f'  Amazon item {i}: name="{name[:80]}"')
            if not name:
                continue
            pw      = item.select_one('.a-price-whole')
            pf      = item.select_one('.a-price-fraction')
            price   = ''
            if pw:
                price = pw.get_text(strip=True).replace(',','').replace('.','')
                price += '.' + pf.get_text(strip=True) if pf else '.00'
            avail    = 'In Stock' if price else 'Out of Stock'
            link     = item.select_one('h2 a')
            href     = link.get('href', '') if link else ''
            # Amazon hrefs are like /dp/B077BWD2BB/ref=... — strip ref params
            if href and '/dp/' in href:
                asin_part = href.split('/dp/')[1].split('/')[0]
                prod_url  = f'https://www.amazon.sa/dp/{asin_part}'
            else:
                prod_url  = 'https://www.amazon.sa' + href if href else ''
            asin     = item.get('data-asin', '')
            if not prod_url and asin:
                prod_url = f'https://www.amazon.sa/dp/{asin}'
            products.append({'name': name, 'price': price,
                             'availability': avail, 'url': prod_url, 'sku': asin})

        nxt = soup.select_one('.s-pagination-next:not(.s-pagination-disabled)')
        if not nxt or not nxt.get('href'):
            break
        page_num += 1
        time.sleep(2)

    log.info(f'  Amazon total: {len(products)}')
    return products


# ══════════════════════════════════════════════════════════════════════════════
# NOON — ZenRows with JS rendering (React app)
# ══════════════════════════════════════════════════════════════════════════════

def scrape_noon():
    log.info('Scraping Noon ...')
    products = []

    if not ZENROWS_KEY:
        log.warning('  Noon: ZENROWS_API_KEY secret not found — skipping')
        return products

    log.info(f'  Noon: ZenRows key found (length={len(ZENROWS_KEY)})')
    base_url = 'https://www.noon.com/saudi-en/electronics-and-mobiles/camera-and-photo-16165/lenses-16166/sigma/'
    page_num = 1

    while page_num <= 10:
        url  = base_url if page_num == 1 else f'{base_url}?page={page_num}'
        soup = zenrows_get(url, render_js=True, wait=10000)
        if not soup:
            break

        # Noon is Next.js — find product cards by multiple strategies
        items = (
            soup.select('[data-qa="product-block"]') or
            soup.select('[class*="ProductBlock"]') or
            soup.select('[class*="product-block"]') or
            soup.select('[class*="productContainer"]') or
            soup.select('div[class*="sc-"][class*="product"]') or
            # Fallback: find all links to product pages and get their parent
            [a.find_parent('div') for a in soup.select('a[href*="/p/"]') if a.find_parent('div')]
        )
        # Deduplicate
        seen = set()
        unique_items = []
        for it in items:
            key = id(it)
            if key not in seen:
                seen.add(key)
                unique_items.append(it)
        items = unique_items

        log.info(f'  Noon page {page_num}: {len(items)} items')

        if not items:
            # Log more HTML to find the product container
            body = soup.find('body')
            log.info(f'  Noon HTML (body):\n{str(body)[:4000] if body else str(soup)[:4000]}')
            break

        found = 0
        for item in items:
            # Name
            name_el = (
                item.select_one('[data-qa="product-name"]') or
                item.select_one('[class*="productTitle"]') or
                item.select_one('[class*="product-title"]') or
                item.select_one('[class*="name"]') or
                item.select_one('h3') or item.select_one('h2')
            )
            # Price
            price_el = (
                item.select_one('[data-qa="price-amount"]') or
                item.select_one('[class*="priceNow"]') or
                item.select_one('[class*="price-now"]') or
                item.select_one('[class*="selling-price"]') or
                item.select_one('strong')
            )
            link_el  = item.select_one('a[href*="/p/"]') or item.select_one('a[href]')
            name     = name_el.get_text(strip=True)  if name_el  else ''
            price    = price_el.get_text(strip=True) if price_el else ''
            avail    = detect_availability(item)
            if avail == 'Unknown' and price:
                avail = 'In Stock'
            href     = link_el.get('href', '') if link_el else ''
            prod_url = href if href.startswith('http') else 'https://www.noon.com' + href
            if name and 'sigma' in name.lower():
                products.append({'name': name, 'price': price,
                                 'availability': avail, 'url': prod_url, 'sku': ''})
                found += 1
            elif name and found < 2:
                log.info(f'  Noon sample item (not saved): name="{name[:80]}"')

        log.info(f'  Noon page {page_num}: {found} Sigma products saved')
        nxt = soup.select_one('[aria-label="Next"], [class*="nextPage"], [class*="next-page"]')
        if not nxt or found == 0:
            break
        page_num += 1
        time.sleep(2)

    log.info(f'  Noon total: {len(products)}')
    return products


# ══════════════════════════════════════════════════════════════════════════════
# GOOGLE SHEETS — single unified tab, one row per product
# Columns: Timestamp | Product Name | AMT Price | AMT Avail |
#          [per competitor: URL | Price | Availability | Status]
# ══════════════════════════════════════════════════════════════════════════════

SOURCES = ['Amazon SA', 'Noon', 'CameraMix', 'PClub', 'CamTime', 'LenzCamera']

# Row 1: merged group headers  (Timestamp, Product Name, Advanced Media, then each competitor)
# Row 2: sub-column headers
# Row 3+: data

def connect_sheet():
    scopes = ['https://www.googleapis.com/auth/spreadsheets',
              'https://www.googleapis.com/auth/drive']
    creds  = Credentials.from_service_account_file(SERVICE_ACCOUNT_FILE, scopes=scopes)
    client = gspread.authorize(creds)
    try:
        sh = client.open(GOOGLE_SHEET_NAME)
    except gspread.SpreadsheetNotFound:
        sh = client.create(GOOGLE_SHEET_NAME)
    return sh


def col_letter(n):
    """Convert 1-based column index to A, B, ... Z, AA, AB ..."""
    s = ''
    while n > 0:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def write_unified_sheet(sh, all_results, your_products):
    """Write everything into one sheet tab with side-by-side competitor columns."""
    tab_name = 'Price Comparison'
    total_cols = 5 + 4 * len(SOURCES)

    # Delete ALL existing sheets except one (can't delete last sheet)
    # Rename it, clear it, resize it — guaranteed clean slate
    try:
        ws = sh.worksheet(tab_name)
        # Resize to exact dimensions to wipe any extra columns
        ws.resize(rows=3000, cols=total_cols)
        # Clear all content and formatting
        ws.clear()
        # Extra safety: batch clear the entire sheet
        ws.batch_clear(['A1:ZZ3000'])
    except gspread.WorksheetNotFound:
        ws = sh.add_worksheet(title=tab_name, rows=3000, cols=total_cols)

    now = datetime.now().strftime('%Y-%m-%d %H:%M')

    # ── Build header rows ────────────────────────────────────────────────────
    # Row 1: Timestamp | Product Name | Advanced Media (3 cols) | Source (4 cols each)
    # Row 2: sub-headers
    row1 = ['Timestamp', 'Product Name', 'Advanced Media', '', '']
    row2 = ['', '', 'Price', 'Availability', 'Product URL']
    for src in SOURCES:
        row1 += [src, '', '', '']
        row2 += ['Product URL', 'Price', 'Availability', 'Status']

    # Write headers as a single batch starting at A1
    ws.update(values=[row1], range_name='A1', value_input_option='USER_ENTERED')
    ws.update(values=[row2], range_name='A2', value_input_option='USER_ENTERED')

    # ── Collect all unique product names from all sources ────────────────────
    # Start with your site products, then add ALL competitor products not yet covered
    all_names = list(your_products.keys())
    seen = set(n.lower() for n in all_names)

    for src in SOURCES:
        for p in all_results.get(src, []):
            pname = p.get('name', '').strip()
            if not pname:
                continue
            # Check if this competitor product matches an existing entry
            _, _, matched_name = match_products(pname, your_products)
            if matched_name:
                # Already represented by the matched AMT product name — skip
                continue
            # Not on AMT site — add as its own row using competitor name
            if pname.lower() not in seen:
                seen.add(pname.lower())
                all_names.append(pname)

    # ── Build data rows ──────────────────────────────────────────────────────
    data_rows = []
    for product_name in all_names:
        y_data  = your_products.get(product_name, {})
        y_price = y_data.get('price', '')
        y_avail = y_data.get('availability', '')

        y_url   = y_data.get('url', '')
        row = [now, product_name, y_price or '', y_avail or '', y_url]

        for src in SOURCES:
            # Find best matching product from this source
            best_p     = None
            best_score = 0
            for p in all_results.get(src, []):
                pname = p.get('name', '').strip()
                if not pname:
                    continue
                # Direct name match first
                if pname.lower() == product_name.lower():
                    best_p = p
                    break
                # Spec-based match
                s = score_lens_match(
                    extract_lens_specs(product_name),
                    extract_lens_specs(pname)
                )
                if s > best_score and s >= 40:
                    best_score = s
                    best_p     = p

            if best_p:
                c_price = clean_price(str(best_p.get('price', '')))
                c_avail = best_p.get('availability', '')
                c_url   = best_p.get('url', '')
                # Status
                if c_price and y_price:
                    d = c_price - float(y_price)
                    if d > 0:   status = 'Cheaper than competitor'
                    elif d < 0: status = 'More expensive'
                    else:       status = 'Same price'
                else:
                    status = 'No data'
                row += [c_url, c_price or '', c_avail, status]
            else:
                row += ['', '', '', 'Not listed']

        data_rows.append(row)

    if data_rows:
        # Write directly starting at row 3 (after 2 header rows)
        ws.update(values=data_rows, range_name='A3', value_input_option='USER_ENTERED')

    # ── Formatting ───────────────────────────────────────────────────────────
    last_col   = col_letter(total_cols)

    # Row 1 header: dark blue
    ws.format(f'A1:{last_col}1', {
        'backgroundColor': {'red': 0.1, 'green': 0.35, 'blue': 0.6},
        'textFormat': {'bold': True, 'foregroundColor': {'red': 1, 'green': 1, 'blue': 1}},
        'horizontalAlignment': 'CENTER'
    })
    # Row 2 subheader: lighter blue
    ws.format(f'A2:{last_col}2', {
        'backgroundColor': {'red': 0.6, 'green': 0.73, 'blue': 0.89},
        'textFormat': {'bold': True},
        'horizontalAlignment': 'CENTER'
    })

    # Color Status cells: green=cheaper, red=expensive, yellow=same
    if data_rows:
        requests_body = []
        for row_idx, row in enumerate(data_rows):
            actual_row = row_idx + 3  # 1-indexed, rows 1+2 are headers
            for src_idx in range(len(SOURCES)):
                status_col = 5 + src_idx * 4 + 4  # 1-indexed col of Status cell
                status_val = row[4 + src_idx * 4 + 3] if len(row) > 4 + src_idx * 4 + 3 else ''
                if status_val == 'Cheaper than competitor':
                    bg = {'red': 0.2, 'green': 0.8, 'blue': 0.2}
                elif status_val == 'More expensive':
                    bg = {'red': 0.9, 'green': 0.2, 'blue': 0.2}
                elif status_val == 'Same price':
                    bg = {'red': 1.0, 'green': 0.9, 'blue': 0.2}
                else:
                    continue
                requests_body.append({
                    'repeatCell': {
                        'range': {
                            'sheetId'         : ws.id,
                            'startRowIndex'   : actual_row - 1,
                            'endRowIndex'     : actual_row,
                            'startColumnIndex': status_col - 1,
                            'endColumnIndex'  : status_col,
                        },
                        'cell': {'userEnteredFormat': {'backgroundColor': bg}},
                        'fields': 'userEnteredFormat.backgroundColor'
                    }
                })
        if requests_body:
            sh.batch_update({'requests': requests_body})

    log.info(f'  Unified sheet written: {len(data_rows)} products x {len(SOURCES)} sources')
    return ws


# ══════════════════════════════════════════════════════════════════════════════
# MAIN
# ══════════════════════════════════════════════════════════════════════════════

def main():
    log.info('=' * 55)
    log.info(f'Scrape run started: {datetime.now():%Y-%m-%d %H:%M:%S}')
    log.info(f'ZenRows key present: {bool(ZENROWS_KEY)}')
    log.info('=' * 55)

    your_products = scrape_your_site()

    scrapers = {
        'Amazon SA' : scrape_amazon,
        'Noon'      : scrape_noon,
        'CameraMix' : scrape_cameramix,
        'PClub'     : scrape_pclub,
        'CamTime'   : scrape_camtime,
        'LenzCamera': scrape_lenzcamera,
    }

    all_results = {}
    for name, fn in scrapers.items():
        try:
            all_results[name] = fn()
        except Exception as e:
            log.error(f'FAILED: {name} — {e}')
            all_results[name] = []

    log.info('Connecting to Google Sheets ...')
    sh = connect_sheet()
    write_unified_sheet(sh, all_results, your_products)

    total = sum(len(v) for v in all_results.values())
    log.info(f'Done! {total} competitor products | {len(your_products)} your products')


if __name__ == '__main__':
    main()
