#!/usr/bin/env python3
"""
Sigma Lens Price Comparison Scraper v6
Changes:
1. Mount-aware matching (Canon/Sony/Nikon/Fujifilm treated as different products)
2. Lens name validation — filters out non-lens products (beauty, accessories, etc.)
3. CameraBox scraper added
4. Price Difference column per source
5. All competitor products shown even if not on AMT
6. Scheduled 10 AM Dubai time (UTC+4) = 06:00 UTC in workflow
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
GSHEET_CREDS_JSON    = os.environ.get('GOOGLE_SERVICE_ACCOUNT', '')
GOOGLE_SHEET_NAME    = 'Sigma Price Comparison'
YOUR_SITE_BASE       = 'https://ksa.amt.tv/brand/sigma.html'
ZENROWS_KEY          = os.environ.get('ZENROWS_API_KEY', '')

HEADERS = {
    'User-Agent'     : 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
    'Accept-Language': 'en-US,en;q=0.9,ar;q=0.8',
    'Accept'         : 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
}

# ── Sources list (order = column order in sheet) ──────────────────────────────
SOURCES = ['Amazon SA', 'Noon', 'CameraMix', 'PClub', 'CamTime', 'AlamCam', 'CameraBox']

# Manual SKU fallback — add any product whose SKU can't be auto-scraped
# Key = exact product name from your sheet (case-insensitive), Value = SKU string
# Find SKUs on your website product pages under the product title
MANUAL_SKU_MAP = {
    # 'sigma af 24mm f/1.4 dg dn (a) f/se': '258965',  # fill in correct SKU
}
COLS_PER_SOURCE = 5   # URL, Price, Availability, Price Diff, Status


# ══════════════════════════════════════════════════════════════════════════════
# LENS NAME VALIDATION
# Filters out non-lens products (beauty, bags, cleaning kits, cables, etc.)
# ══════════════════════════════════════════════════════════════════════════════

# Keywords that indicate a Sigma LENS
LENS_KEYWORDS = [
    'mm', 'lens', 'f/', 'f1.', 'f2.', 'f4', 'f5.', 'f6.',
    'dg', 'dc', 'dn', 'hsm', 'art', 'contemporary', 'sport',
    'fisheye', 'macro', 'telephoto', 'wide angle', 'prime', 'zoom',
]

# Keywords that indicate NOT a lens
NON_LENS_KEYWORDS = [
    # Beauty / personal care
    'beauty', 'skin', 'cream', 'serum', 'shampoo', 'perfume', 'makeup',
    'lipstick', 'foundation', 'moisturizer', 'cleanser', 'toner',
    'sigma beauty', 'sigma brush',
    # Physical accessories (NOT lenses)
    'lens cap', 'front cover', 'rear cap', 'body cap', 'lens cover',
    'lens case', 'lens pouch', 'lens bag',
    'lens hood', 'sun shade', 'sunshade',
    'uv filter', 'cpl filter', 'nd filter', 'variable nd',
    'strap', 'shoulder strap', 'neck strap',
    'cleaning kit', 'cleaning cloth', 'cleaning pen',
    'cable', 'charger', 'battery', 'memory card', 'sd card', 'reader',
    'tripod', 'monopod', 'ballhead',
    'flash', 'speedlight', 'remote', 'trigger',
    'software', 'book', 'manual',
    'dock', 'usb dock',          # Sigma USB Dock is not a lens
    'mount converter', 'mount adapter', 'lens adapter',
    # Cinema lenses
    'high-speed prime', 'cine lens', 'cinema lens',
    # Bundles — price not comparable to standalone lens
    'bundle', 'with sandisk', 'with altura', 'with accessory',
    'with cleaning', 'with bag', 'with strap', 'with hood',
    # Camera bodies — not lenses
    'camera body', 'mirrorless camera', 'mirrorless body',
]

def is_lens(name):
    """Return True if the product name looks like a Sigma camera lens."""
    if not name or len(name.strip()) < 5:
        return False
    n = name.lower()
    # Reject if any non-lens keyword found
    for kw in NON_LENS_KEYWORDS:
        if kw in n:
            return False
    # Must contain a focal length pattern (e.g. 50mm, 18-35mm) AND
    # an aperture indicator (f/, f1, f2 etc.) OR a lens line keyword
    has_focal = bool(re.search(r'\d+\s*mm', n)) or bool(re.search(r'\d{2,3}[-/]\d', n))
    has_aperture = bool(re.search(r'f/|f1\.|f2\.|f3\.|f4|f5\.|f6\.', n)) or bool(re.search(r'\d+/\d+\.?\d*', n))
    has_lens_line = any(kw in n for kw in ['dg', 'dc', 'dn', 'hsm', 'art',
                                            'contemporary', 'sport', 'macro',
                                            'fisheye', 'ex ', 'apo'])
    if has_focal and (has_aperture or has_lens_line):
        return True
    # Reject — "105 mm" alone (lens cap) should not qualify
    return False


# ══════════════════════════════════════════════════════════════════════════════
# LENS MATCHING — strict, mount-aware
# ══════════════════════════════════════════════════════════════════════════════

# Mount families — lenses for different mounts are different products
MOUNT_PATTERNS = {
    'CANON EF' : ['CANON EF', 'FOR CANON', 'CANON DSLR', '(CANON)', 'CANON F'],
    'CANON RF' : ['CANON RF', 'RF MOUNT', '(CANON-RF)', 'FOR CANON RF'],
    'NIKON F'  : ['NIKON F', 'FOR NIKON', 'NIKON DSLR', '(NIKON)', 'NIKON F MOUNT'],
    'NIKON Z'  : ['NIKON Z', 'Z MOUNT', '(NIKON-Z)', 'FOR NIKON Z'],
    'SONY E'   : ['SONY E', 'FOR SONY', 'SONY E-MOUNT', '(SONY E)', 'SE MOUNT', '/SE', 'F/SE'],
    'SONY A'   : ['SONY A', 'SONY A-MOUNT', 'MINOLTA'],
    'L-MOUNT'  : ['L-MOUNT', 'L MOUNT', 'LEICA L', 'FOR L', '(L)', 'L)'],
    'FUJIFILM' : ['FUJIFILM', 'FUJI', 'X MOUNT', 'X-MOUNT'],
    'PENTAX'   : ['PENTAX', 'PENTAX K'],
    'MFT'      : ['MFT', 'MICRO FOUR THIRDS', 'M43'],
    'SIGMA SA' : ['SIGMA SA', 'SIGMA MOUNT'],
}

def extract_mount(name):
    n = name.upper()
    for mount, patterns in MOUNT_PATTERNS.items():
        for pat in patterns:
            if pat in n:
                return mount
    return None


def extract_lens_specs(name):
    n = name.upper()
    # Zoom: e.g. 18-35mm
    zoom = re.findall(r'(\d{1,4})-(\d{1,4})\s*MM', n)
    is_zoom    = len(zoom) > 0
    zoom_min   = zoom[0][0] if zoom else None
    zoom_max   = zoom[0][1] if zoom else None
    # Prime: e.g. 50mm
    prime_focal = None
    if not zoom:
        primes = re.findall(r'(\d{1,4}(?:\.\d+)?)\s*MM', n)
        prime_focal = primes[0] if primes else None
    # Aperture
    aperture = re.findall(r'F/?(\d+(?:\.\d+)?)', n)
    if not aperture:
        aperture = re.findall(r'1:(\d+(?:\.\d+)?)', n)
    aperture = aperture[:1]
    # Format
    fmt    = [c for c in ['DG','DC','DN'] if re.search(r'\b'+c+r'\b', n)]
    # Line codes
    line   = [c for c in ['EX','HSM','OS','APO','IF','MACRO','FISHEYE'] if re.search(r'\b'+c+r'\b', n)]
    # Series
    series = [c for c in ['ART','CONTEMPORARY','SPORT'] if re.search(r'\b'+c+r'\b', n)]
    # Mount
    mount  = extract_mount(name)

    # Detect T-stop (cinema lens) — T1.5, T2, etc.
    is_cinema = bool(re.search(r'\bT\d+(?:\.\d+)?\b', n))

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
        'is_cinema'  : is_cinema,
    }


def score_lens_match(a, b):
    """
    Returns match score. 0 = no match.
    Rules:
    - Zoom vs prime → always 0
    - Focal length must match exactly
    - Aperture must match if both present
    - Format (DG/DC/DN) must match if both present
    - Mount: if both detected and DIFFERENT → 0 (Canon ≠ Sony ≠ Nikon)
    - T-stop (cinema) vs F-stop (photo) → always 0
    """
    # Reject cinema lenses (T-stop) — they use 'T' not 'F' for aperture
    def has_tstop(specs_source):
        # Check original name stored if available, else skip
        return False  # handled by NON_LENS_KEYWORDS filter above

    # Cinema vs photo check — T-stop lenses never match F-stop lenses
    if a.get('is_cinema', False) != b.get('is_cinema', False):
        return 0

    # Zoom vs prime check
    if a['is_zoom'] != b['is_zoom']:
        return 0

    # Focal length
    if a['is_zoom']:
        if a['zoom_min'] != b['zoom_min'] or a['zoom_max'] != b['zoom_max']:
            return 0
        focal_score = 80
    elif a['prime_focal'] and b['prime_focal']:
        if a['prime_focal'] != b['prime_focal']:
            return 0
        focal_score = 80
    else:
        return 0

    score = focal_score

    # Aperture — strict
    if a['aperture'] and b['aperture']:
        if a['aperture'][0] != b['aperture'][0]:
            return 0
        score += 30

    # Format — strict
    if a['format'] and b['format']:
        if not set(a['format']) & set(b['format']):
            return 0
        score += 20

    # Mount — STRICT: different mounts = different product
    if a['mount'] and b['mount']:
        if a['mount'] != b['mount']:
            return 0   # Canon lens ≠ Sony lens ≠ Nikon lens
        score += 25    # Same mount = strong confirmation

    # Series
    if a['series'] and b['series']:
        if set(a['series']) & set(b['series']):
            score += 15
        else:
            score -= 20

    # Line codes
    if a['line'] and b['line']:
        score += 5 * len(set(a['line']) & set(b['line']))

    return score


def match_products(competitor_name, your_products):
    """Find best matching product in your_products for a competitor product name."""
    if not is_lens(competitor_name):
        return None, None, None
    comp_specs = extract_lens_specs(competitor_name)
    best_score, best_match, best_name = 0, None, None
    for your_name, your_data in your_products.items():
        s = score_lens_match(comp_specs, extract_lens_specs(your_name))
        if s > best_score:
            best_score = s
            best_match = your_data
            best_name  = your_name
    if best_score >= 80:
        return best_match.get('price'), best_match.get('availability'), best_name
    return None, None, None


# ══════════════════════════════════════════════════════════════════════════════
# UTILITIES
# ══════════════════════════════════════════════════════════════════════════════

def clean_price(s):
    if not s:
        return None
    s = str(s)
    # Translate Eastern Arabic-Indic digits (٠١٢٣٤٥٦٧٨٩) to Western (0-9)
    eastern = '٠١٢٣٤٥٦٧٨٩'
    for i, ch in enumerate(eastern):
        s = s.replace(ch, str(i))
    # Translate Arabic thousands separator ٬ to comma
    s = s.replace('٬', ',')
    # Now strip remaining Arabic letters (but NOT digits we just converted)
    s = re.sub(r'[\u0600-\u0605\u060B-\u0660\u066B-\u06EF\u06FA-\u06FF'
               r'\u0750-\u077F\uFB50-\uFDFF\uFE70-\uFEFF]+', ' ', s)
    s = re.sub(r'[^\d.,\s]', ' ', s)
    numbers = re.findall(r'\d[\d,]*(?:\.\d+)?', s)
    if not numbers:
        return None
    try:
        return max(float(n.replace(',', '')) for n in numbers)
    except:
        return None


def detect_availability(tag):
    t = tag.get_text().lower()
    if any(x in t for x in ['out of stock','unavailable','sold out','غير متوفر','نفذ','not available','notify']):
        return 'Out of Stock'
    if any(x in t for x in ['in stock','add to cart','buy now','متوفر','أضف للسلة','add to bag']):
        return 'In Stock'
    return 'Unknown'


def plain_get(url, retries=3, verify_ssl=True):
    sess = requests.Session()
    sess.headers.update(HEADERS)
    for attempt in range(retries):
        try:
            r = sess.get(url, timeout=30, verify=verify_ssl)
            log.info(f'  GET {url} -> HTTP {r.status_code} | {len(r.content)} bytes')
            if r.status_code == 200:
                r.encoding = r.apparent_encoding or 'utf-8'
                return BeautifulSoup(r.text, 'lxml')
            time.sleep(3)
        except Exception as e:
            log.warning(f'  Attempt {attempt+1} error: {e}')
            if attempt == 0 and 'SSL' in str(e):
                log.info(f'  SSL error — retrying with verify=False')
                verify_ssl = False
            time.sleep(3)
    return None


def zenrows_get(url, render_js=False, retries=2, wait=5000, residential=False):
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
            else:
                log.warning(f'  ZenRows {r.status_code}: {r.text[:200]}')
            time.sleep(3)
        except Exception as e:
            log.warning(f'  ZenRows attempt {attempt+1} error: {e}')
            time.sleep(3)
    return None


# ══════════════════════════════════════════════════════════════════════════════
# YOUR SITE — ksa.amt.tv (Cloudflare → ZenRows)
# ══════════════════════════════════════════════════════════════════════════════

def scrape_sku_from_product_page(url):
    """Scrape SKU from an individual Magento product page via ZenRows."""
    if not url or not ZENROWS_KEY:
        return ''
    try:
        soup = zenrows_get(url, render_js=True, wait=5000)
        if not soup:
            return ''
        # Magento standard patterns for SKU
        # 1. .product.attribute.sku .value
        el = soup.select_one('.product.attribute.sku .value')
        if el:
            return el.get_text(strip=True)
        # 2. itemprop="sku"
        el = soup.select_one('[itemprop="sku"]')
        if el:
            return el.get('content', '') or el.get_text(strip=True)
        # 3. .sku .value
        el = soup.select_one('.sku .value')
        if el:
            return el.get_text(strip=True)
        # 4. JSON-LD schema
        import json as _json
        for script in soup.select('script[type="application/ld+json"]'):
            try:
                data = _json.loads(script.string or '')
                if isinstance(data, dict) and data.get('sku'):
                    return str(data['sku'])
                if isinstance(data, list):
                    for item in data:
                        if isinstance(item, dict) and item.get('sku'):
                            return str(item['sku'])
            except: pass
        # 5. data-product-sku anywhere on page
        el = soup.select_one('[data-product-sku]')
        if el:
            return el.get('data-product-sku', '').strip()
        # 6. Raw HTML pattern
        page_html = str(soup)
        m = re.search(r'"sku"\s*:\s*"([^"]+)"', page_html)
        if m:
            return m.group(1).strip()
    except Exception as e:
        log.warning(f'  SKU scrape error for {url}: {e}')
    return ''


def scrape_your_site():
    log.info('Scraping YOUR site: ksa.amt.tv ...')
    products = {}
    if not ZENROWS_KEY:
        log.warning('  Your site: ZENROWS_API_KEY not set — skipping')
        return products
    page = 1
    while True:
        url  = f'{YOUR_SITE_BASE}?p={page}' if page > 1 else YOUR_SITE_BASE
        # Try standard ZenRows first (was working before)
        soup = zenrows_get(url, render_js=True, wait=8000)
        # If 422, retry once with Saudi proxy
        if not soup:
            log.info('  Your site: retrying with SA proxy ...')
            try:
                r = requests.get('https://api.zenrows.com/v1/', params={
                    'apikey': ZENROWS_KEY, 'url': url,
                    'antibot': 'true', 'premium_proxy': 'true',
                    'proxy_country': 'sa', 'js_render': 'true', 'wait': '8000',
                }, timeout=90)
                log.info(f'  ZenRows SA retry {url} -> HTTP {r.status_code}')
                if r.status_code == 200:
                    soup = BeautifulSoup(r.text, 'lxml')
            except Exception as e:
                log.warning(f'  Your site SA retry error: {e}')
        if not soup:
            break
        items = (soup.select('li.product-item') or
                 soup.select('.product-item') or
                 soup.select('[class*="product-item"]') or
                 soup.select('.products-grid li') or
                 soup.select('.product'))
        if not items:
            log.info(f'  Your site page {page}: no items found')
            # Log snippet to debug
            body = soup.find('body')
            snippet = str(body)[:2000] if body else str(soup)[:2000]
            log.info(f'  Your site HTML snippet:\n{snippet}')
            break
        for item in items:
            name_el = (
                item.select_one('.product-item-name a') or
                item.select_one('a.product-item-link') or
                item.select_one('.product-name a') or
                item.select_one('h2 a') or item.select_one('h3 a')
            )
            price_el = (
                item.select_one('[data-price-type="finalPrice"] .price') or
                item.select_one('.special-price .price') or
                item.select_one('.price-box .price') or
                item.select_one('.price')
            )
            name     = name_el.get_text(strip=True) if name_el else ''
            prod_url = name_el.get('href', '')       if name_el else ''
            # If name is Arabic (contains Arabic chars), extract from URL slug
            if name and prod_url and any('\u0600' <= c <= '\u06FF' for c in name):
                slug = prod_url.rstrip('/').split('/')[-1]
                slug_name = slug.replace('-', ' ').title()
                # Only use slug if it looks like a lens name
                slug_name = slug_name.replace('.Html', '').replace('.html', '').strip()
                if is_lens(slug_name):
                    name = slug_name
            price    = clean_price(price_el.get_text(strip=True) if price_el else '')
            avail    = detect_availability(item)
            if avail == 'Unknown':
                avail = 'In Stock'
            # Extract SKU - try multiple Magento patterns
            sku = ''
            # 1. data-product-sku attribute
            sku_el = item.select_one('[data-product-sku]')
            if sku_el:
                sku = sku_el.get('data-product-sku', '').strip()
            # 2. itemprop="sku"
            if not sku:
                sku_el = item.select_one('[itemprop="sku"]')
                if sku_el:
                    sku = sku_el.get('content', '') or sku_el.get_text(strip=True)
            # 3. .sku class value
            if not sku:
                sku_el = item.select_one('.product-item-sku, .sku .value, .product-sku')
                if sku_el:
                    sku = sku_el.get_text(strip=True)
            # 4. data-entity-id or data-product-id
            if not sku:
                for attr in ['data-entity-id', 'data-product-id', 'data-id']:
                    val = item.get(attr, '')
                    if val and str(val).isdigit():
                        sku = str(val)
                        break
            # 5. JSON pattern in raw HTML
            if not sku:
                item_html = str(item)
                m = re.search(r'\"sku\"\s*:\s*\"([^\"]+)\"', item_html)
                if not m:
                    m = re.search(r'"sku"\s*:\s*"([^"]+)"', item_html)
                if m:
                    sku = m.group(1).strip()
            # 6. URL slug ending in digits
            if not sku and prod_url:
                slug = prod_url.rstrip('/').split('/')[-1].replace('.html', '')
                m = re.search(r'[-_](\d{4,7})$', slug)
                if m:
                    sku = m.group(1)
            if len(products) < 3:
                log.info(f'  Your site item: name="{name}" sku="{sku}" is_lens={is_lens(name)}')
            # Filter out non-lens products (camera bodies, etc.)
            if name and is_lens(name):
                products[name] = {'price': price, 'availability': avail, 'url': prod_url, 'sku': sku}
        log.info(f'  Your site page {page}: {len(items)} items, {len(products)} total so far')
        if not soup.select_one('a.next, .pages-item-next a, [title="Next"]'):
            break
        page += 1
        time.sleep(2)
    # ── Load cached SKUs from sheet to avoid re-scraping ──────────────────────
    cached_skus = {}
    try:
        import gspread as _gspread
        from google.oauth2.service_account import Credentials as _Creds
        import json as _json, os as _os
        sa_json = _os.environ.get('GOOGLE_SERVICE_ACCOUNT', '')
        gsheet_id = _os.environ.get('GSHEET_ID', '')
        if sa_json and gsheet_id:
            _creds = _Creds.from_service_account_info(
                _json.loads(sa_json),
                scopes=['https://www.googleapis.com/auth/spreadsheets',
                        'https://www.googleapis.com/auth/drive']
            )
            _gc = _gspread.authorize(_creds)
            _sh = _gc.open_by_key(gsheet_id)
            _ws = None
            for _w in _sh.worksheets():
                if 'price' in _w.title.lower() or 'comparison' in _w.title.lower():
                    _ws = _w; break
            if not _ws: _ws = _sh.sheet1
            _vals = _ws.get_all_values()
            # Row 2 = headers, find Product Name and SKU col indices
            _headers = _vals[1] if len(_vals) > 1 else []
            _name_col = next((i for i,h in enumerate(_headers) if h.strip() == 'Product Name'), 1)
            _sku_col  = next((i for i,h in enumerate(_headers) if h.strip() == 'SKU'), 2)
            for _row in _vals[2:]:
                if len(_row) > max(_name_col, _sku_col):
                    _n = _row[_name_col].strip()
                    _s = _row[_sku_col].strip()
                    if _n and _s:
                        cached_skus[_n.lower()] = _s
            log.info(f'  Loaded {len(cached_skus)} cached SKUs from sheet')
    except Exception as _e:
        log.warning(f'  Could not load cached SKUs: {_e}')

    # Apply cached SKUs first
    for name, data in products.items():
        if not data.get('sku'):
            cached = cached_skus.get(name.lower(), '')
            if cached:
                products[name]['sku'] = cached

    # ── Fetch missing SKUs from individual product pages (only if not cached) ──
    missing_sku = [(name, data) for name, data in products.items() if not data.get('sku')]
    if missing_sku:
        log.info(f'  Fetching SKUs for {len(missing_sku)} products from product pages...')
        for name, data in missing_sku:
            url = data.get('url', '')
            if url:
                sku = scrape_sku_from_product_page(url)
                if sku:
                    products[name]['sku'] = sku
                    log.info(f'  SKU fetched: {name} -> {sku}')
                time.sleep(1)  # polite delay
    else:
        log.info('  All SKUs loaded from cache — no product page scraping needed')

    # ── Apply manual SKU fallback for products that couldn't be auto-scraped ──
    for name, data in products.items():
        if not data.get('sku'):
            manual = MANUAL_SKU_MAP.get(name.lower().strip())
            if manual:
                products[name]['sku'] = manual
                log.info(f'  SKU (manual): {name} -> {manual}')

    log.info(f'  YOUR site total: {len(products)} products')
    return products


# ══════════════════════════════════════════════════════════════════════════════
# AMAZON SA — ZenRows
# ══════════════════════════════════════════════════════════════════════════════

def scrape_amazon():
    log.info('Scraping Amazon SA ...')
    products = []
    if not ZENROWS_KEY:
        log.warning('  Amazon: ZENROWS_API_KEY not set — skipping')
        return products
    page_num = 1
    base     = 'https://www.amazon.sa/s?srs=18096756031&rh=p_89%3ASigma&language=en_AE'
    while True:
        url  = base if page_num == 1 else f'{base}&page={page_num}'
        soup = zenrows_get(url)
        if not soup:
            break
        items = soup.select('[data-component-type="s-search-result"]')
        log.info(f'  Amazon page {page_num}: {len(items)} results')
        if not items:
            break
        for item in items:
            name_el = (
                item.select_one('h2 a span') or
                item.select_one('.a-size-medium.a-color-base.a-text-normal') or
                item.select_one('.a-size-base-plus.a-color-base.a-text-normal') or
                item.select_one('h2 span')
            )
            name = name_el.get_text(strip=True) if name_el else ''
            if not name or not is_lens(name):
                continue
            pw    = item.select_one('.a-price-whole')
            pf    = item.select_one('.a-price-fraction')
            price = ''
            if pw:
                price = pw.get_text(strip=True).replace(',','').replace('.','')
                price += '.' + pf.get_text(strip=True) if pf else '.00'
            avail    = 'In Stock' if price else 'Out of Stock'
            link     = item.select_one('h2 a')
            href     = link.get('href', '') if link else ''
            if href and '/dp/' in href:
                asin_part = href.split('/dp/')[1].split('/')[0]
                prod_url  = f'https://www.amazon.sa/dp/{asin_part}'
            else:
                asin = item.get('data-asin', '')
                prod_url = f'https://www.amazon.sa/dp/{asin}' if asin else ''
            products.append({'name': name, 'price': price,
                             'availability': avail, 'url': prod_url,
                             'sku': item.get('data-asin','')})
        nxt = soup.select_one('.s-pagination-next:not(.s-pagination-disabled)')
        if not nxt or not nxt.get('href'):
            break
        page_num += 1
        time.sleep(2)
    log.info(f'  Amazon total: {len(products)}')
    return products


# ══════════════════════════════════════════════════════════════════════════════
# NOON — ZenRows with JS render
# ══════════════════════════════════════════════════════════════════════════════

def scrape_noon():
    """
    Noon blocks all category/search page scraping (RESP001).
    Strategy: read existing Noon URLs from the Google Sheet and scrape each
    product page individually — individual pages are much easier to access
    than category/search pages which have heavy bot protection.
    Falls back to category scraping if sheet has no Noon URLs yet.
    """
    log.info('Scraping Noon ...')
    products = []
    if not ZENROWS_KEY:
        log.warning('  Noon: ZENROWS_KEY not set — skipping')
        return products

    # ── Step 1: Read existing Noon URLs from the sheet ───────────────────────
    noon_urls = []
    try:
        import gspread
        from google.oauth2.service_account import Credentials
        import json as _json, os as _os

        sa_json = _os.environ.get('GOOGLE_SERVICE_ACCOUNT', '')
        gsheet_id = _os.environ.get('GSHEET_ID', '')
        if sa_json and gsheet_id:
            creds = Credentials.from_service_account_info(
                _json.loads(sa_json),
                scopes=['https://www.googleapis.com/auth/spreadsheets',
                        'https://www.googleapis.com/auth/drive']
            )
            gc = gspread.authorize(creds)
            sh = gc.open_by_key(gsheet_id)
            # Find the Price Comparison tab
            ws = None
            for w in sh.worksheets():
                if 'price' in w.title.lower() or 'comparison' in w.title.lower():
                    ws = w
                    break
            if not ws:
                ws = sh.sheet1

            # Get all values — Noon URL column is col 12 (index 11, 0-based)
            # Row 1=merged header, Row 2=col names, Row 3+ = data
            all_vals = ws.get_all_values()
            # Find Noon column index from row 2 headers
            headers = all_vals[1] if len(all_vals) > 1 else []
            noon_col = None
            for i, h in enumerate(headers):
                if h.strip().lower() == 'noon' or (i > 0 and headers[i-1].strip().lower() == 'noon'):
                    noon_col = i
                    break
            # Fallback: Noon is source #2 (0-indexed), URL col = 6 + 1*5 = 11
            if noon_col is None:
                noon_col = 11

            log.info(f'  Noon: reading URLs from sheet col {noon_col}')
            for row in all_vals[2:]:  # skip header rows
                if len(row) > noon_col:
                    url = row[noon_col].strip()
                    if url and 'noon.com' in url and '/p/' in url:
                        noon_urls.append(url)

            # Deduplicate
            noon_urls = list(dict.fromkeys(noon_urls))
            # Filter: only keep URLs that are likely Sigma lens product pages
            sigma_keywords = ['sigma', 'sig-', '50mm', '35mm', '85mm', '105mm', '24mm',
                              '16mm', '30mm', '56mm', '18mm', '28mm', '14mm', '20mm',
                              '70mm', '135mm', '150mm', '24-70', '18-50', '16-28',
                              '28-70', '100-400', '150-600', '60-600', '50-100', '70-200']
            noon_urls = [u for u in noon_urls if any(kw in u.lower() for kw in sigma_keywords)]
            log.info(f'  Noon: reading col index {noon_col} — found {len(noon_urls)} Sigma product URLs in sheet')
            if noon_urls:
                log.info(f'  Noon URL sample: {noon_urls[0]}')
    except Exception as e:
        log.warning(f'  Noon: could not read sheet URLs: {e}')

    # ── Step 2: Scrape each individual product page ───────────────────────────
    if noon_urls:
        for url in noon_urls:
            try:
                params = {
                    'apikey'        : ZENROWS_KEY,
                    'url'           : url,
                    'antibot'       : 'true',
                    'premium_proxy' : 'true',
                    'proxy_country' : 'sa',
                    'js_render'     : 'true',
                    'wait'          : '5000',
                }
                r = requests.get('https://api.zenrows.com/v1/', params=params, timeout=25)
                if r.status_code != 200 or len(r.text) < 3000:
                    log.warning(f'  Noon product page failed: {r.status_code} {url[:60]}')
                    continue

                soup = BeautifulSoup(r.text, 'lxml')

                # Extract name
                name_el = (
                    soup.select_one('[data-qa="pdp-product-name"]') or
                    soup.select_one('h1[class*="product"]') or
                    soup.select_one('h1') or
                    soup.select_one('[class*="productName"]') or
                    soup.select_one('[class*="ProductName"]')
                )
                name = name_el.get_text(strip=True) if name_el else ''
                if not name or not is_lens(name):
                    # Try to get name from page title
                    title_el = soup.select_one('title')
                    if title_el:
                        name = title_el.get_text(strip=True).split('|')[0].strip()
                    if not name or not is_lens(name):
                        log.warning(f'  Noon: no lens name found at {url[:60]}')
                        continue

                # Extract price
                price_el = (
                    soup.select_one('[data-qa="pdp-price"]') or
                    soup.select_one('[class*="sellingPrice"]') or
                    soup.select_one('[class*="selling-price"]') or
                    soup.select_one('[class*="priceNow"]') or
                    soup.select_one('[itemprop="price"]') or
                    soup.select_one('[class*="Price"]')
                )
                price_raw = price_el.get_text(strip=True) if price_el else ''
                # Also check meta
                if not price_raw:
                    meta = soup.select_one('meta[property="product:price:amount"]')
                    if meta:
                        price_raw = meta.get('content', '')
                price = str(clean_price(price_raw) or '')

                # Extract availability
                avail = detect_availability(soup)
                if avail == 'Unknown':
                    # Check add-to-cart button
                    atc = soup.select_one('[data-qa="pdp-add-to-cart"]') or soup.select_one('[class*="addToCart"]')
                    avail = 'In Stock' if atc else ('In Stock' if price else 'Out of Stock')

                # Extra filter: must be a Sigma lens (not just any lens)
                if 'sigma' not in name.lower():
                    log.info(f'  Noon SKIP (not Sigma): "{name[:50]}"')
                    continue
                products.append({
                    'name': name, 'price': price,
                    'availability': avail, 'url': url, 'sku': ''
                })
                log.info(f'  Noon product: "{name[:40]}" price={price} avail={avail}')
                time.sleep(1.5)

            except Exception as e:
                log.warning(f'  Noon product page error {url[:50]}: {e}')

        log.info(f'  Noon individual pages: {len(products)} products scraped')

    # ── Step 3: If no existing URLs, try category page as last resort ─────────
    if not products:
        log.info('  Noon: no existing URLs — trying category page...')
        cat_urls = [
            'https://www.noon.com/saudi-en/search/?q=sigma+lens',
            'https://www.noon.com/saudi-en/search/?q=sigma+camera+lens',
            'https://www.noon.com/saudi-en/electronics-and-mobiles/camera-and-photo-16165/lenses-16166/sigma/',
        ]
        for cat_url in cat_urls:
            for page_num in range(1, 6):
                paged_url = cat_url if page_num == 1 else f'{cat_url}&page={page_num}' if '?' in cat_url else f'{cat_url}?page={page_num}'
                params = {
                    'apikey': ZENROWS_KEY, 'url': paged_url,
                    'antibot': 'true', 'premium_proxy': 'true',
                    'proxy_country': 'sa', 'js_render': 'true', 'wait': '10000',
                }
                try:
                    r = requests.get('https://api.zenrows.com/v1/', params=params, timeout=60)
                    log.info(f'  Noon category page {page_num} {paged_url[:60]} -> {r.status_code} / {len(r.text)} bytes')
                    if r.status_code == 200 and len(r.text) > 10000:
                        soup = BeautifulSoup(r.text, 'lxml')
                        links = soup.select('a[href*="/p/"]')
                        if len(links) > 3:
                            log.info(f'  Noon category page {page_num}: found {len(links)} product links')
                        # Parse products from category page
                        items = list({id(a.find_parent('div')): a.find_parent('div')
                                      for a in links if a.find_parent('div')}.values())
                        for item in items:
                            name_el = item.select_one('[data-qa="product-name"]') or item.select_one('h3') or item.select_one('h2')
                            price_el = item.select_one('[data-qa="price-amount"]') or item.select_one('[class*="Price"]')
                            link_el  = item.select_one('a[href*="/p/"]')
                            name = name_el.get_text(strip=True) if name_el else ''
                            if not name or not is_lens(name): continue
                            price = str(clean_price(price_el.get_text(strip=True) if price_el else '') or '')
                            avail = detect_availability(item)
                            if avail == 'Unknown' and price: avail = 'In Stock'
                            href = link_el.get('href', '') if link_el else ''
                            prod_url = href if href.startswith('http') else 'https://www.noon.com' + href
                            products.append({'name': name, 'price': price,
                                             'availability': avail, 'url': prod_url, 'sku': ''})
                        if not products and page_num == 1:
                            continue  # try next page
                        break
                    else:
                        break  # non-200 or small page
                except Exception as e:
                    log.warning(f'  Noon category page {page_num} error: {e}')
                    break
            if products:
                break

    log.info(f'  Noon total: {len(products)}')
    return products





# ══════════════════════════════════════════════════════════════════════════════
# CAMERAMIX — OpenCart, name from <a title="...">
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
            soup = zenrows_get(url)
        if not soup:
            break
        items = soup.select('.product-layout, .product-thumb')
        if not items:
            break
        # Deduplicate by URL
        seen_cm = set()
        deduped_cm = []
        for item in items:
            lnk = item.select_one('a[href]')
            h = lnk.get('href','') if lnk else ''
            if h and h not in seen_cm:
                seen_cm.add(h)
                deduped_cm.append(item)
        items = deduped_cm if deduped_cm else items
        for item in items:
            link_el  = item.select_one('a.product-image, a[title*="Sigma"], a[title*="sigma"]')
            name     = link_el.get('title', '').strip() if link_el else ''
            prod_url = link_el.get('href', '').strip()  if link_el else ''
            if not name:
                h = item.select_one('h4 a, h3 a, .name a')
                if h:
                    name = h.get_text(strip=True)
                    prod_url = h.get('href', '')
            if not name or not is_lens(name):
                continue
            price_el = (
                item.select_one('.price-new') or
                item.select_one('.price-normal') or
                item.select_one('.price')
            )
            price = clean_price(price_el.get_text(strip=True) if price_el else '')
            avail = detect_availability(item)
            if avail == 'Unknown' and price:
                avail = 'In Stock'
            log.info(f'  CameraMix saved: "{name}"')
            products.append({'name': name, 'price': price,
                             'availability': avail, 'url': prod_url, 'sku': ''})
        log.info(f'  CameraMix page {page}: {len(items)} items')
        nxt = soup.select_one('ul.pagination li.active + li a, [aria-label="Next"]')
        if not nxt:
            break
        page += 1
        time.sleep(1.5)
    log.info(f'  CameraMix total: {len(products)}')
    return products


# ══════════════════════════════════════════════════════════════════════════════
# PCLUB — OpenCart Journal, plain_get with ZenRows fallback
# ══════════════════════════════════════════════════════════════════════════════

def scrape_pclub():
    log.info('Scraping PClub ...')
    products = []
    page     = 1
    base     = 'https://pclub.com.sa/sigma-2-33'
    while True:
        url  = f'{base}?page={page}' if page > 1 else base
        soup = zenrows_get(url)
        if not soup:
            break
        items = soup.select('.product-layout, .product-thumb')
        # ZenRows JS render may use different structure
        if not items:
            items = soup.select('.product-item, [class*="product-layout"]')
        log.info(f'  PClub page {page}: {len(items)} items (unique after dedup)')


        if not items:
            break
        # Deduplicate by URL
        seen_u = set()
        deduped = []
        for item in items:
            lnk = item.select_one('a.product-img[href]')
            h = lnk.get('href','') if lnk else ''
            if h and h not in seen_u:
                seen_u.add(h)
                deduped.append(item)
        items = deduped if deduped else items
        for item in items:
            name = ''
            prod_url = ''
            skip_titles = {'quick view','quickview','add to wish list',
                           'compare this product','add to compare','compare','wish list',''}
            # Primary: img alt tag (most reliable when ZenRows renders the page)
            img = item.select_one('img[alt]')
            if img:
                alt = img.get('alt', '').strip()
                if len(alt) > 10 and alt.lower() not in skip_titles:
                    name = alt
            # Get URL from product link
            for a in item.select('a[href]'):
                href = a.get('href', '')
                if href and 'pclub.com.sa' in href and len(href) > 30:
                    prod_url = href
                    break
            # Fallback: a[title] or heading tags
            if not name:
                for a in item.select('a[title]'):
                    t = a.get('title', '').strip()
                    if t.lower() not in skip_titles and len(t) > 10:
                        name     = t
                        prod_url = prod_url or a.get('href', '')
                        break
            if not name:
                for sel in ['h4 a','h3 a','h2 a','.name a','.product-name a']:
                    el = item.select_one(sel)
                    if el:
                        t = el.get_text(strip=True)
                        if t.lower() not in skip_titles and len(t) > 10:
                            name     = t
                            prod_url = prod_url or el.get('href', '')
                            break
            # Accept if name passes is_lens OR if URL contains lens-like slug
            url_looks_like_lens = bool(re.search(
                r'\d+mm|\d+-\d+mm|f-\d+|\d+mm-f', prod_url.lower()))
            if not name or (not is_lens(name) and not url_looks_like_lens):
                continue
            # If Arabic name, try to get English name from URL slug
            if name and not is_lens(name) and url_looks_like_lens:
                # Extract English name from URL path
                slug = prod_url.rstrip('/').split('/')[-1]
                slug_name = slug.replace('-', ' ').title()
                slug_name = slug_name.replace('.Html', '').replace('.html', '').strip()
                if is_lens(slug_name):
                    name = slug_name
            price_el = (
                item.select_one('.price-new') or
                item.select_one('.price-normal') or
                item.select_one('.price')
            )
            price = clean_price(price_el.get_text(strip=True) if price_el else '')
            avail = detect_availability(item)
            if avail == 'Unknown' and price:
                avail = 'In Stock'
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
# CAMTIME — OpenCart
# ══════════════════════════════════════════════════════════════════════════════

def zenrows_residential(url, render_js=True, wait=8000):
    """ZenRows with proxy_country=sa — routes through Saudi IP to bypass Cloudflare."""
    if not ZENROWS_KEY:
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
    try:
        r = requests.get('https://api.zenrows.com/v1/', params=params, timeout=120)
        log.info(f'  ZenRows SA-proxy {url} -> HTTP {r.status_code}')
        if r.status_code == 200:
            r.encoding = r.apparent_encoding or 'utf-8'
            return BeautifulSoup(r.text, 'lxml')
        log.warning(f'  ZenRows SA-proxy {r.status_code}: {r.text[:200]}')
    except Exception as e:
        log.warning(f'  ZenRows SA-proxy error: {e}')
    return None


def scrape_camtime():
    log.info('Scraping CamTime ...')
    products = []
    page     = 1
    camtime_urls = [
        'https://camtime.sa/%D8%A7%D9%84%D8%B9%D8%AF%D8%B3%D8%A7%D8%AA-%D9%88%D9%85%D9%84%D8%AD%D9%82%D8%A7%D8%AA%D9%87%D8%A71772710825?fm=34',
        'https://www.camtime.sa/index.php?route=product/search&search=sigma&limit=100',
    ]
    base = camtime_urls[0]
    while True:
        if page > 1:
            sep = '&' if '?' in base else '?'
            url = f'{base}{sep}page={page}'
        else:
            url = base
        # 1. Plain request (fastest)
        soup = plain_get(url, verify_ssl=False)
        # 2. ZenRows standard
        if not soup:
            log.info('  CamTime: plain_get failed, trying ZenRows standard ...')
            soup = zenrows_get(url)
        # 3. ZenRows residential (bypasses Cloudflare)
        if not soup:
            log.info('  CamTime: trying ZenRows residential ...')
            soup = zenrows_residential(url, render_js=True, wait=6000)
        # 4. Try alternate URL on first page
        if not soup and page == 1:
            for alt_url in camtime_urls[1:]:
                log.info(f'  CamTime: trying alt URL {alt_url}')
                soup = (plain_get(alt_url, verify_ssl=False) or
                        zenrows_get(alt_url) or
                        zenrows_residential(alt_url, render_js=True, wait=6000))
                if soup:
                    base = alt_url
                    url  = alt_url
                    break
        if not soup:
            break
        items = soup.select('.product-layout, .product-thumb')
        if not items:
            log.info(f'  CamTime page {page}: no items found, HTML snippet: {str(soup)[:500]}')
            break
        # Deduplicate by URL
        seen_ct = set()
        deduped_ct = []
        for item in items:
            lnk = item.select_one('a[href]')
            h = lnk.get('href','') if lnk else ''
            if h and h not in seen_ct:
                seen_ct.add(h)
                deduped_ct.append(item)
        items = deduped_ct if deduped_ct else items
        for item in items:
            name_el = (
                item.select_one('.caption h4 a') or
                item.select_one('h4 a') or item.select_one('h3 a') or
                item.select_one('.name a')
            )
            price_el = (
                item.select_one('.price-new') or
                item.select_one('.price-normal') or
                item.select_one('.price')
            )
            name  = name_el.get_text(strip=True)  if name_el  else ''
            price = clean_price(price_el.get_text(strip=True) if price_el else '')
            if not name or not is_lens(name):
                continue
            if 'sigma' not in name.lower():
                continue
            avail = detect_availability(item)
            if avail == 'Unknown' and price:
                avail = 'In Stock'
            link     = item.select_one('a[href]')
            prod_url = link.get('href', '') if link else ''
            products.append({'name': name, 'price': price,
                             'availability': avail, 'url': prod_url, 'sku': ''})
        log.info(f'  CamTime page {page}: {len(items)} items')
        nxt = soup.select_one('ul.pagination li.active + li a, [aria-label="Next"]')
        if not nxt:
            break
        page += 1
        time.sleep(1.5)
    log.info(f'  CamTime total: {len(products)}')
    return products


# ══════════════════════════════════════════════════════════════════════════════
# ALAMCAM — OpenCart store
# ══════════════════════════════════════════════════════════════════════════════

def scrape_alamcam():
    log.info('Scraping AlamCam ...')
    products = []
    base_url = 'https://alamcam.sa/%D8%A7%D9%84%D8%B9%D8%AF%D8%B3%D8%A7%D8%AA-%D9%88%D9%85%D9%84%D8%AD%D9%82%D8%A7%D8%AA%D9%87%D8%A7'
    page = 1
    while True:
        url  = f'{base_url}?page={page}' if page > 1 else base_url
        soup = plain_get(url)
        if not soup:
            log.info('  AlamCam: plain_get failed, trying ZenRows ...')
            soup = zenrows_get(url, render_js=True, wait=8000)
        if not soup:
            break
        # Try common OpenCart/product grid selectors
        items = (soup.select('.product-layout, .product-thumb') or
                 soup.select('.product-item') or
                 soup.select('[class*="product-card"]') or
                 soup.select('[class*="product_item"]'))
        # Filter to only actual product cards (must have a name link)
        items = [i for i in items if i.select_one('a[href]')]
        if not items:
            log.info(f'  AlamCam page {page}: no items found')
            # Log HTML snippet to debug
            body = soup.find('body')
            log.info(f'  AlamCam HTML: {str(body)[:1500] if body else str(soup)[:1500]}')
            break
        # Deduplicate by product URL
        seen_urls_ac = set()
        unique_items_ac = []
        for item in items:
            a = item.select_one('a[href*="alamcam.sa"]') or item.select_one('a[href^="/"]')
            href = a.get('href','') if a else ''
            if href and href not in seen_urls_ac:
                seen_urls_ac.add(href)
                unique_items_ac.append(item)
        items = unique_items_ac if unique_items_ac else items
        for item in items:
            name_el  = (item.select_one('.caption h4 a') or
                        item.select_one('h4 a') or item.select_one('h3 a') or
                        item.select_one('.name a') or item.select_one('a'))
            price_el = (item.select_one('.price-new') or
                        item.select_one('.price-normal') or
                        item.select_one('.price'))
            name  = name_el.get_text(strip=True) if name_el else ''
            price = clean_price(price_el.get_text(strip=True) if price_el else '')
            if not name or not is_lens(name):
                continue
            # Only include Sigma products (category has mixed brands)
            if 'sigma' not in name.lower():
                continue
            avail    = detect_availability(item)
            if avail == 'Unknown' and price:
                avail = 'In Stock'
            link     = name_el if name_el and name_el.name == 'a' else item.select_one('a[href]')
            prod_url = link.get('href', '') if link else ''
            if prod_url and not prod_url.startswith('http'):
                prod_url = 'https://alamcam.sa' + prod_url
            products.append({'name': name, 'price': price,
                             'availability': avail, 'url': prod_url, 'sku': ''})
        log.info(f'  AlamCam page {page}: {len(items)} items')
        nxt = soup.select_one('ul.pagination li.active + li a, [aria-label="Next"], .next a')
        if not nxt:
            break
        page += 1
        time.sleep(1.5)
    log.info(f'  AlamCam total: {len(products)}')
    return products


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
                name = item.get('title', '')
                if not is_lens(name):
                    continue
                v = (item.get('variants') or [{}])[0]
                products.append({
                    'name'        : name,
                    'price'       : v.get('price', ''),
                    'availability': 'In Stock' if v.get('available') else 'Out of Stock',
                    'url'         : 'https://lenzcamera.com/products/' + item.get('handle',''),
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
# CAMERABOX — new source
# ══════════════════════════════════════════════════════════════════════════════

def scrape_camerabox():
    log.info('Scraping CameraBox ...')
    products = []

    # CameraBox runs on Salla — use their storefront API
    # Salla stores use: /api/products with various filters
    # The correct search endpoint for Salla is /api/search
    api_headers = {
        **HEADERS,
        'Accept' : 'application/json',
        'Referer': 'https://camerabox.com.sa/',
    }
    # Salla storefront search API — returns JSON product listings
    # The /api/products endpoint returns 410, but the search endpoint works differently
    api_urls = [
        'https://camerabox.com.sa/api/products?keyword=sigma&limit=50&page={page}',
        'https://camerabox.com.sa/api/products?search=sigma&limit=50&page={page}',
        'https://camerabox.com.sa/api/products?q=sigma&limit=50&page={page}',
        'https://camerabox.com.sa/api/search?keyword=sigma&limit=50&page={page}',
        'https://camerabox.com.sa/api/search?q=sigma&limit=50&page={page}',
        'https://camerabox.com.sa/en/api/products?keyword=sigma&limit=50&page={page}',
        'https://camerabox.com.sa/api/products?per_page=50&page={page}&keyword=sigma',
    ]
    api_worked = False
    for api_tpl in api_urls:
        page = 1
        while True:
            url = api_tpl.format(page=page)
            try:
                r = requests.get(url, headers=api_headers, timeout=20)
                log.info(f'  CameraBox API {url} -> HTTP {r.status_code}')
                if r.status_code != 200:
                    break
                data  = r.json()
                # Navigate nested response
                inner = data.get('data', data)
                items = (inner.get('data', []) if isinstance(inner, dict)
                         else inner if isinstance(inner, list) else [])
                if not items:
                    log.info(f'  CameraBox API response: {str(data)[:200]}')
                    break
                api_worked = True
                for item in items:
                    name  = item.get('name') or item.get('title') or ''
                    if not name or not is_lens(name):
                        continue
                    price = item.get('price', {})
                    if isinstance(price, dict):
                        price = price.get('amount') or price.get('price') or ''
                    avail    = 'In Stock' if item.get('is_available', True) else 'Out of Stock'
                    prod_url = item.get('url') or item.get('slug') or ''
                    if prod_url and not prod_url.startswith('http'):
                        prod_url = 'https://camerabox.com.sa/' + prod_url.lstrip('/')
                    products.append({'name': str(name), 'price': str(price),
                                     'availability': avail, 'url': prod_url,
                                     'sku': item.get('sku', '')})
                pagination = inner.get('pagination', {}) if isinstance(inner, dict) else {}
                total_pages = int(pagination.get('total_pages') or pagination.get('last_page') or 1)
                if page >= total_pages or not items:
                    break
                page += 1
                time.sleep(1)
            except Exception as e:
                log.warning(f'  CameraBox API error: {e}')
                break
        if api_worked:
            break

    # If API didn't work, use ZenRows with JS scroll to load all products
    if not products and ZENROWS_KEY:
        log.info('  CameraBox: trying ZenRows html.parser ...')
        cb_page = 1
        while True:
            cb_url = ('https://camerabox.com.sa/en/search?q=sigma' if cb_page == 1
                      else f'https://camerabox.com.sa/en/search?q=sigma&page={cb_page}')
            cb_params = {
                'apikey'        : ZENROWS_KEY,
                'url'           : cb_url,
                'antibot'       : 'true',
                'premium_proxy' : 'true',
                'js_render'     : 'true',
                'wait'          : '8000',
            }
            try:
                r = requests.get('https://api.zenrows.com/v1/', params=cb_params, timeout=60)
                log.info(f'  CameraBox ZenRows page {cb_page} -> HTTP {r.status_code}')
                if r.status_code != 200:
                    break
                soup = BeautifulSoup(r.text, 'html.parser')
                cards = soup.find_all('custom-salla-product-card')
                log.info(f'  CameraBox page {cb_page}: {len(cards)} cards found')
                if not cards:
                    break
                page_found = 0
                for card in cards:
                    classes  = card.get('class', [])
                    avail    = 'Out of Stock' if 'out-of-stock' in classes else 'In Stock'
                    prod_id  = card.get('id', '').replace('product-', '')
                    # Name: try multiple sources
                    name = ''
                    # 1. card name/title attribute
                    name = card.get('name', '') or card.get('title', '')
                    # 2. img alt
                    if not name:
                        img = card.find('img', alt=True)
                        if img and img.get('alt', '').strip() and len(img['alt'].strip()) > 5:
                            name = img['alt'].strip()
                    # 3. heading tags and links
                    if not name:
                        for sel in ['h3 a', 'h2 a', '.product-card__title a',
                                     '[slot="title"]', '[class*="title"]',
                                     'h3', 'h2', 'p']:
                            el = card.select_one(sel)
                            if el and el.get_text(strip=True) and len(el.get_text(strip=True)) > 5:
                                name = el.get_text(strip=True)
                                break
                    # 4. any text content in the card that looks like a product name
                    if not name:
                        for el in card.find_all(True):
                            t = el.get_text(strip=True)
                            if len(t) > 15 and ('sigma' in t.lower() or 'mm' in t.lower()):
                                name = t
                                break
                    # URL from first anchor
                    prod_url = ''
                    a = card.find('a', href=True)
                    if a:
                        prod_url = a['href']
                        if not prod_url.startswith('http'):
                            prod_url = 'https://camerabox.com.sa' + prod_url
                    # Price — log all price-related spans to find correct one
                    price = ''
                    price_container = card.select_one('.product-card__price') or card.select_one('[class*="price"]')
                    if price_container:
                        all_spans = price_container.find_all('span')
                        span_texts = [s.get_text(strip=True) for s in all_spans if s.get_text(strip=True)]
                        # SA proxy returns SAR prices directly
                        best = None
                        for t in span_texts:
                            v = clean_price(t)
                            if v and (best is None or v > best):
                                best = v
                        if best:
                            price = str(best)
                    # Fallback: single-product API when name still missing
                    if not name and prod_id:
                        try:
                            pr = requests.get(
                                f'https://camerabox.com.sa/api/products/{prod_id}',
                                headers={**HEADERS, 'Accept': 'application/json'}, timeout=15)
                            if pr.status_code == 200:
                                pd   = pr.json().get('data', {})
                                name = pd.get('name', '')
                                if not price:
                                    price = str(pd.get('price', {}).get('amount', '') or '')
                                avail    = 'In Stock' if pd.get('is_available', True) else 'Out of Stock'
                                prod_url = pd.get('url', prod_url)
                        except Exception as e:
                            log.warning(f'  CameraBox product API error: {e}')
                    if not name:
                        continue
                    if not is_lens(name):
                        log.info(f'  CameraBox SKIP (not lens): "{name}"')
                        continue
                    log.info(f'  CameraBox: "{name}" price={price}')
                    products.append({'name': name, 'price': price,
                                     'availability': avail, 'url': prod_url, 'sku': prod_id})
                    page_found += 1
                log.info(f'  CameraBox page {cb_page}: {page_found} lenses saved')
                if page_found == 0 and cards:
                    log.info(f'  CameraBox first card HTML: {str(cards[0])[:500]}')

                # Salla loads all products on one page via infinite scroll
                # Stop after page 1 — page 2+ just returns same products
                log.info(f'  CameraBox: stopping after page 1 (infinite scroll site)')
                break
                time.sleep(3)
            except Exception as e:
                log.error(f'  CameraBox ZenRows error: {e}')
                log.info('  CameraBox: timed out, skipping for this run')
                break

    log.info(f'  CameraBox total: {len(products)}')
    return products
def connect_sheet():
    scopes = ['https://www.googleapis.com/auth/spreadsheets',
              'https://www.googleapis.com/auth/drive']
    if GSHEET_CREDS_JSON:
        import json as _json
        creds = Credentials.from_service_account_info(_json.loads(GSHEET_CREDS_JSON), scopes=scopes)
    else:
        creds  = Credentials.from_service_account_file(SERVICE_ACCOUNT_FILE, scopes=scopes)
    client = gspread.authorize(creds)
    gsheet_id = os.environ.get('GSHEET_ID', '')
    if gsheet_id:
        sh = client.open_by_key(gsheet_id)
        log.info(f'  Opened sheet by ID: {gsheet_id}')
    else:
        try:
            sh = client.open(GOOGLE_SHEET_NAME)
            log.info(f'  Opened sheet by name: {GOOGLE_SHEET_NAME}')
        except gspread.SpreadsheetNotFound:
            sh = client.create(GOOGLE_SHEET_NAME)
            log.info(f'  Created new sheet: {GOOGLE_SHEET_NAME}')
    return sh


def col_letter(n):
    s = ''
    while n > 0:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def write_unified_sheet(sh, all_results, your_products):
    tab_name   = 'Price Comparison'
    # AMT cols: Timestamp(1) + Product Name(1) + SKU(1) + Price(1) + Avail(1) + URL(1) = 6
    # Per source: URL + Price + Avail + Diff + Status = 5
    SUMMARY_COLS = 4  # Lowest Price | Cheapest Brand | Cheapest Link | Price Diff vs Cheapest
    total_cols = 6 + COLS_PER_SOURCE * len(SOURCES) + SUMMARY_COLS

    try:
        ws = sh.worksheet(tab_name)
        ws.resize(rows=3000, cols=total_cols)
        ws.clear()
        ws.batch_clear(['A1:ZZ3000'])
    except gspread.WorksheetNotFound:
        ws = sh.add_worksheet(title=tab_name, rows=3000, cols=total_cols)

    now = datetime.now().strftime('%Y-%m-%d %H:%M')

    # ── Headers ───────────────────────────────────────────────────────────────
    row1 = ['Timestamp', 'Product Name', 'SKU', 'Advanced Media', '', '']
    row2 = ['', '', '', 'Price', 'Availability', 'Product URL']
    for src in SOURCES:
        row1 += [src, '', '', '', '']
        row2 += ['Product URL', 'Price', 'Availability', 'Price Diff (SAR)', 'Status']
    row1 += ['Best Price', '', '', '']
    row2 += ['Lowest Price (SAR)', 'Cheapest Brand', 'Cheapest Link', 'Your Price Diff vs Cheapest']

    ws.update(values=[row1], range_name='A1', value_input_option='USER_ENTERED')
    ws.update(values=[row2], range_name='A2', value_input_option='USER_ENTERED')

    # ── Merge row-1 header cells ─────────────────────────────────────────────
    # Merge: Timestamp(col0), Product Name(col1), SKU(col2)
    # Advanced Media spans cols 3-5 (Price, Availability, URL)
    # Each source spans 5 cols
    # Best Price spans last 4 cols
    merge_requests = []

    def merge(start_col, end_col_exclusive):
        return {
            'mergeCells': {
                'range': {
                    'sheetId'          : ws.id,
                    'startRowIndex'    : 0,
                    'endRowIndex'      : 1,
                    'startColumnIndex' : start_col,
                    'endColumnIndex'   : end_col_exclusive,
                },
                'mergeType': 'MERGE_ALL'
            }
        }

    # Advanced Media: cols 3-5 (3 cols)
    merge_requests.append(merge(3, 6))
    # Each source: 5 cols each
    for src_i in range(len(SOURCES)):
        start = 6 + src_i * COLS_PER_SOURCE
        merge_requests.append(merge(start, start + COLS_PER_SOURCE))
    # Best Price: last 4 cols
    bp_start = 6 + COLS_PER_SOURCE * len(SOURCES)
    merge_requests.append(merge(bp_start, bp_start + SUMMARY_COLS))

    if merge_requests:
        try:
            # First unmerge all cells in row 1 to avoid "must select all merged cells" error
            unmerge = [{
                'unmergeCells': {
                    'range': {
                        'sheetId'          : ws.id,
                        'startRowIndex'    : 0,
                        'endRowIndex'      : 1,
                        'startColumnIndex' : 0,
                        'endColumnIndex'   : total_cols,
                    }
                }
            }]
            try:
                sh.batch_update({'requests': unmerge})
            except Exception:
                pass  # ignore if nothing was merged
            # Now apply new merges
            sh.batch_update({'requests': merge_requests})
            log.info('  Header cells merged successfully')
        except Exception as e:
            log.warning(f'  Merge cells failed (non-fatal): {e}')

    # ── Validation: print diagnostic summary ────────────────────────────────
    log.info('=' * 60)
    log.info('SCRAPE VALIDATION SUMMARY')
    log.info('=' * 60)
    log.info(f'  YOUR site: {len(your_products)} products')
    for src in SOURCES:
        src_products = all_results.get(src, [])
        log.info(f'  {src}: {len(src_products)} products found')
    log.info('-' * 60)
    # Check for products on your site missing from each source
    for src in SOURCES:
        src_names = [p.get('name','').strip() for p in all_results.get(src, [])]
        missing = []
        for yname in your_products:
            _, _, matched = match_products(yname, {n: {} for n in src_names if n})
            # reverse match — check if any competitor product matches this AMT product
            found = False
            for sname in src_names:
                s = score_lens_match(extract_lens_specs(yname), extract_lens_specs(sname))
                if s >= 80:
                    found = True
                    break
            if not found:
                missing.append(yname)
        if missing:
            log.info(f'  {src}: {len(missing)} AMT products NOT found:')
            for m in missing[:5]:
                log.info(f'    - {m}')
            if len(missing) > 5:
                log.info(f'    ... and {len(missing)-5} more')
        else:
            log.info(f'  {src}: all AMT products found ✓')
    log.info('=' * 60)

    # ── Build master product list ─────────────────────────────────────────────
    # Start with AMT products, then add competitor-only products
    all_names = list(your_products.keys())
    seen      = set(n.lower() for n in all_names)

    for src in SOURCES:
        for p in all_results.get(src, []):
            pname = p.get('name', '').strip()
            if not pname or not is_lens(pname):
                continue
            _, _, matched = match_products(pname, your_products)
            if matched:
                continue  # already in list under AMT name
            if pname.lower() not in seen:
                seen.add(pname.lower())
                all_names.append(pname)

    # ── Build data rows ───────────────────────────────────────────────────────
    data_rows = []
    for product_name in all_names:
        y_data  = your_products.get(product_name, {})
        y_price = y_data.get('price', '')
        y_avail = y_data.get('availability', '')
        y_url   = y_data.get('url', '')
        y_sku   = y_data.get('sku', '')

        row = [now, product_name, y_sku, y_price or '', y_avail or '', y_url]

        for src in SOURCES:
            best_p, best_score = None, 0
            for p in all_results.get(src, []):
                pname = p.get('name', '').strip()
                if not pname:
                    continue
                if pname.lower() == product_name.lower():
                    best_p = p
                    break
                s = score_lens_match(
                    extract_lens_specs(product_name),
                    extract_lens_specs(pname)
                )
                if s > best_score and s >= 80:
                    best_score = s
                    best_p     = p

            if best_p:
                c_price = clean_price(str(best_p.get('price', '')))
                c_avail = best_p.get('availability', '')
                c_url   = best_p.get('url', '')
                # Price diff: competitor - AMT (positive = competitor more expensive)
                if c_price and y_price:
                    try:
                        d    = c_price - float(y_price)
                        diff = f'{d:+.2f}'
                        if d > 0:    status = 'Cheaper than competitor'
                        elif d < 0:  status = 'More expensive'
                        else:        status = 'Same price'
                    except:
                        diff = ''
                        status = 'No data'
                else:
                    diff   = ''
                    status = 'No data'
                row += [c_url, c_price or '', c_avail, diff, status]
            else:
                row += ['', '', '', '', 'Not listed']

        # ── Find lowest price across all sources + AMT (In Stock only) ────────
        candidates = []
        # Include AMT price (your site is always considered in stock)
        if y_price and y_avail != 'Out of Stock':
            try:
                candidates.append((float(y_price), 'Advanced Media', y_url))
            except: pass
        # Include each competitor price — only if In Stock
        # Note: row now has 6 AMT columns (Timestamp, Product Name, SKU, Price, Availability, URL)
        for src_idx, src in enumerate(SOURCES):
            price_idx = 6 + src_idx * COLS_PER_SOURCE + 1
            avail_idx = 6 + src_idx * COLS_PER_SOURCE + 2
            url_idx   = 6 + src_idx * COLS_PER_SOURCE + 0
            if len(row) > price_idx and row[price_idx]:
                avail_val = row[avail_idx] if len(row) > avail_idx else ''
                if avail_val == 'Out of Stock':
                    continue  # skip out of stock
                try:
                    candidates.append((float(row[price_idx]), src, row[url_idx] if len(row) > url_idx else ''))
                except: pass
        if candidates:
            best_price, best_brand, best_link = min(candidates, key=lambda x: x[0])
            # Diff = your price - cheapest price (negative = you are cheaper, positive = you are more expensive)
            if y_price:
                try:
                    diff_vs_best = float(y_price) - best_price
                    diff_str = f'{diff_vs_best:+.2f}'
                except:
                    diff_str = ''
            else:
                diff_str = ''
            row += [best_price, best_brand, best_link, diff_str]
        else:
            row += ['', '', '', '']

        data_rows.append(row)

    if data_rows:
        ws.update(values=data_rows, range_name='A3', value_input_option='USER_ENTERED')

    # ── Formatting ────────────────────────────────────────────────────────────
    last_col = col_letter(total_cols)

    ws.format(f'A1:{last_col}1', {
        'backgroundColor': {'red': 0.1, 'green': 0.35, 'blue': 0.6},
        'textFormat': {'bold': True, 'foregroundColor': {'red': 1, 'green': 1, 'blue': 1}},
        'horizontalAlignment': 'CENTER'
    })
    ws.format(f'A2:{last_col}2', {
        'backgroundColor': {'red': 0.6, 'green': 0.73, 'blue': 0.89},
        'textFormat': {'bold': True},
        'horizontalAlignment': 'CENTER'
    })

    # Color Status cells
    if data_rows:
        requests_body = []
        for row_idx, row in enumerate(data_rows):
            actual_row = row_idx + 3
            for src_idx in range(len(SOURCES)):
                # Status is the 5th column of each source block (index 4 within block)
                # +6 for AMT columns: Timestamp, Product Name, SKU, Price, Availability, URL
                status_col_idx = 6 + src_idx * COLS_PER_SOURCE + 4  # 0-based
                status_val = row[status_col_idx] if len(row) > status_col_idx else ''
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
                            'startColumnIndex': status_col_idx,
                            'endColumnIndex'  : status_col_idx + 1,
                        },
                        'cell'  : {'userEnteredFormat': {'backgroundColor': bg}},
                        'fields': 'userEnteredFormat.backgroundColor'
                    }
                })
        if requests_body:
            # Batch in chunks of 500 to avoid API limits
            for i in range(0, len(requests_body), 500):
                sh.batch_update({'requests': requests_body[i:i+500]})

    # Format Best Price header columns
    best_price_col_start = 6 + COLS_PER_SOURCE * len(SOURCES) + 1
    best_price_col_end   = best_price_col_start + SUMMARY_COLS
    bp_start = col_letter(best_price_col_start)
    bp_end   = col_letter(best_price_col_end)
    ws.format(f'{bp_start}1:{bp_end}1', {
        'backgroundColor': {'red': 0.1, 'green': 0.55, 'blue': 0.3},
        'textFormat': {'bold': True, 'foregroundColor': {'red': 1, 'green': 1, 'blue': 1}},
        'horizontalAlignment': 'CENTER'
    })
    ws.format(f'{bp_start}2:{bp_end}2', {
        'backgroundColor': {'red': 0.6, 'green': 0.9, 'blue': 0.7},
        'textFormat': {'bold': True},
        'horizontalAlignment': 'CENTER'
    })

    log.info(f'  Sheet written: {len(data_rows)} products x {len(SOURCES)} sources')
    return ws


# ══════════════════════════════════════════════════════════════════════════════
# SUMMARY TAB
# ══════════════════════════════════════════════════════════════════════════════

def write_summary_tab(sh, all_results, your_products):
    tab_name = 'Summary'
    try:
        ws = sh.worksheet(tab_name)
        ws.clear()
    except gspread.WorksheetNotFound:
        ws = sh.add_worksheet(title=tab_name, rows=200, cols=8)

    now = datetime.now().strftime('%Y-%m-%d %H:%M')
    headers = ['Source', 'Total Products', 'Cheaper Than You',
               'More Expensive', 'Same Price', 'Not Listed', 'Updated']
    ws.update(values=[headers], range_name='A1', value_input_option='USER_ENTERED')
    ws.format('A1:G1', {
        'backgroundColor': {'red': 0.1, 'green': 0.35, 'blue': 0.6},
        'textFormat': {'bold': True, 'foregroundColor': {'red': 1, 'green': 1, 'blue': 1}},
        'horizontalAlignment': 'CENTER'
    })

    rows = []
    # First row: your own site
    rows.append(['Advanced Media (Your Site)', len(your_products), '-', '-', '-', '-', now])

    for src in SOURCES:
        prods        = all_results.get(src, [])
        cheaper      = expensive = same = not_listed = 0
        lens_count   = len(prods)   # already filtered by is_lens() when scraped
        for p in prods:
            pname = p.get('name', '')
            y_price, _, _ = match_products(pname, your_products)
            c_price = clean_price(str(p.get('price', '')))
            if not c_price or not y_price:
                not_listed += 1
            else:
                d = c_price - float(y_price)
                if d > 0:    cheaper   += 1
                elif d < 0:  expensive += 1
                else:        same      += 1
        rows.append([src, lens_count, cheaper, expensive, same, not_listed, now])

    if rows:
        ws.update(values=rows, range_name='A2', value_input_option='USER_ENTERED')
    log.info('  Summary tab updated')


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
        'AlamCam'   : scrape_alamcam,
        'CameraBox' : scrape_camerabox,
    }

    all_results = {}
    for name, fn in scrapers.items():
        try:
            all_results[name] = fn()
        except Exception as e:
            log.error(f'FAILED: {name} — {e}')
            all_results[name] = []

    log.info('Connecting to Google Sheets ...')
    try:
        sh = connect_sheet()
        log.info('  Sheet connection successful')
    except Exception as e:
        log.error(f'  Sheet connection FAILED: {e}')
        raise
    try:
        write_unified_sheet(sh, all_results, your_products)
    except Exception as e:
        log.error(f'  write_unified_sheet FAILED: {e}')
        import traceback; log.error(traceback.format_exc())
        raise
    try:
        write_summary_tab(sh, all_results, your_products)
    except Exception as e:
        log.error(f'  write_summary_tab FAILED: {e}')
        import traceback; log.error(traceback.format_exc())
        raise

    total = sum(len(v) for v in all_results.values())
    log.info('─' * 55)
    log.info('FINAL COUNTS:')
    log.info(f'  Advanced Media (Your Site): {len(your_products)}')
    for src in SOURCES:
        log.info(f'  {src}: {len(all_results.get(src, []))}')
    log.info(f'  TOTAL competitor products: {total}')
    log.info('─' * 55)


if __name__ == '__main__':
    main()
