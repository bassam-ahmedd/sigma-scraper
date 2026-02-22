#!/usr/bin/env python3
"""
Sigma Lens Price Comparison Scraper
Runs every 12 hours via cron on Oracle Cloud VPS
"""

import requests
from bs4 import BeautifulSoup
import gspread
from google.oauth2.service_account import Credentials
from datetime import datetime
import time, re, json, logging, asyncio, sys, os

# ── Logging setup ─────────────────────────────────────────────────────────────
LOG_DIR = os.path.join(os.path.dirname(__file__), 'logs')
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

# ── Configuration ─────────────────────────────────────────────────────────────
BASE_DIR             = os.path.dirname(os.path.abspath(__file__))
SERVICE_ACCOUNT_FILE = os.path.join(BASE_DIR, 'service-account.json')
GOOGLE_SHEET_NAME    = 'Sigma Price Comparison'
YOUR_SITE_BASE       = 'https://ksa.amt.tv/brand/sigma.html'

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
# LENS NAME MATCHING — Smart optical spec extraction
# ══════════════════════════════════════════════════════════════════════════════

def extract_lens_specs(name):
    """
    Extract structured optical specs from a Sigma lens name.
    Example: '50mm f/1.4 EX DG HSM' -> {
        'focal'   : ['50'],           # focal length(s) in mm
        'aperture': ['1.4'],          # max aperture
        'format'  : ['DG'],           # DG=full-frame, DC=APS-C, DN=mirrorless
        'line'    : ['EX','HSM'],     # product line / motor codes
        'mount'   : [],               # Canon EF, Sony E, L-Mount, etc.
        'series'  : [],               # ART, CONTEMPORARY, SPORT
    }
    """
    n = name.upper()

    # ── Focal length: one or two values like 50mm or 18-35mm
    focal = re.findall(r'(\d{1,4}(?:\.\d+)?)\s*-?\s*(?:\d{1,4}\s*)?MM', n)
    # Also match zoom ranges written as 18-35
    zoom  = re.findall(r'(\d{1,4})-(\d{1,4})\s*MM', n)
    all_focal = []
    for z in zoom:
        all_focal.extend(list(z))
    if not zoom:
        all_focal = re.findall(r'(\d{1,4}(?:\.\d+)?)\s*MM', n)

    # ── Aperture: f/1.4 or F1.4 or 1:1.4
    aperture = re.findall(r'F/?(\d+(?:\.\d+)?)', n)
    if not aperture:
        aperture = re.findall(r'1:(\d+(?:\.\d+)?)', n)

    # ── Sensor format codes
    fmt_codes = ['DG', 'DC', 'DN']
    fmt = [c for c in fmt_codes if re.search(r'\b' + c + r'\b', n)]

    # ── Product line / motor codes
    line_codes = ['EX', 'HSM', 'OS', 'APO', 'IF', 'RF', 'UC', 'MACRO', 'FISH', 'FISHEYE']
    line = [c for c in line_codes if re.search(r'\b' + c + r'\b', n)]

    # ── Series (Global Vision)
    series_codes = ['ART', 'CONTEMPORARY', 'SPORT']
    series = [c for c in series_codes if re.search(r'\b' + c + r'\b', n)]

    # ── Mount keywords
    mount_kws = [
        'CANON EF', 'CANON RF', 'NIKON F', 'NIKON Z',
        'SONY E', 'SONY A', 'L-MOUNT', 'FUJIFILM X',
        'PENTAX', 'MICRO FOUR THIRDS', 'MFT', 'SA MOUNT'
    ]
    mount = [m for m in mount_kws if m in n]
    # Also catch short versions
    short_mounts = {'EF': 'CANON EF', 'RF': 'CANON RF', 'FE': 'SONY E'}
    for short, full in short_mounts.items():
        if re.search(r'\b' + short + r'\b', n) and full not in mount:
            mount.append(full)

    return {
        'focal'   : all_focal,
        'aperture': aperture,
        'format'  : fmt,
        'line'    : line,
        'series'  : series,
        'mount'   : mount,
    }


def score_lens_match(specs_a, specs_b):
    """
    Score how well two lens spec dicts match.
    Returns an integer score. Higher = better match.
    A score of 0 means incompatible (cannot be the same lens).
    """
    score = 0

    # ── Focal length — MUST have at least one overlapping value
    if specs_a['focal'] and specs_b['focal']:
        overlap = set(specs_a['focal']) & set(specs_b['focal'])
        if not overlap:
            return 0   # Different focal length = definitely not the same lens
        score += 40 * len(overlap)   # Heavy weight — most important identifier
    
    # ── Aperture — very important
    if specs_a['aperture'] and specs_b['aperture']:
        if set(specs_a['aperture']) & set(specs_b['aperture']):
            score += 30
        else:
            return 0   # Different max aperture = different lens
    
    # ── Sensor format (DG/DC/DN)
    if specs_a['format'] and specs_b['format']:
        if set(specs_a['format']) & set(specs_b['format']):
            score += 20
        else:
            return 0   # DG vs DC is a different lens entirely
    
    # ── Series (ART/CONTEMPORARY/SPORT) — important but not always stated
    if specs_a['series'] and specs_b['series']:
        if set(specs_a['series']) & set(specs_b['series']):
            score += 15
        else:
            score -= 10   # Probably different lens, penalize
    
    # ── Line codes (HSM/OS/etc.) — nice-to-have bonus
    if specs_a['line'] and specs_b['line']:
        common_line = set(specs_a['line']) & set(specs_b['line'])
        score += 5 * len(common_line)
    
    # ── Mount — bonus if matches, not penalized if missing (often omitted)
    if specs_a['mount'] and specs_b['mount']:
        if set(specs_a['mount']) & set(specs_b['mount']):
            score += 10
    
    return score


def match_products(competitor_name, your_products):
    """
    Match a competitor product name to YOUR best matching product.
    Returns (your_price, your_availability, matched_name) or (None, None, None).
    """
    comp_specs = extract_lens_specs(competitor_name)
    
    # If we couldn't extract any focal length, fall back to keyword match
    if not comp_specs['focal'] and not comp_specs['aperture']:
        return fuzzy_fallback_match(competitor_name, your_products)
    
    best_score = 0
    best_match = None
    best_name  = None
    
    for your_name, your_data in your_products.items():
        your_specs = extract_lens_specs(your_name)
        s = score_lens_match(comp_specs, your_specs)
        if s > best_score:
            best_score = s
            best_match = your_data
            best_name  = your_name
    
    if best_score >= 40:   # Minimum: at least focal length matched
        log.debug(f'  Matched [{competitor_name}] -> [{best_name}] (score={best_score})')
        return best_match.get('price'), best_match.get('availability'), best_name
    
    return None, None, None


def fuzzy_fallback_match(name, your_products):
    """Fallback: simple token overlap for non-standard product names."""
    tokens_a = set(re.findall(r'[\w.]+', name.lower()))
    best_score, best_match, best_name = 0, None, None
    for your_name, your_data in your_products.items():
        tokens_b = set(re.findall(r'[\w.]+', your_name.lower()))
        score    = len(tokens_a & tokens_b)
        if score > best_score and score >= 2:
            best_score = score
            best_match = your_data
            best_name  = your_name
    if best_match:
        return best_match.get('price'), best_match.get('availability'), best_name
    return None, None, None


# ══════════════════════════════════════════════════════════════════════════════
# UTILITY HELPERS
# ══════════════════════════════════════════════════════════════════════════════

def clean_price(price_str):
    if not price_str:
        return None
    cleaned = re.sub(r'[^\d.]', '', str(price_str).replace(',', ''))
    try:
        return float(cleaned) if cleaned else None
    except ValueError:
        return None


def detect_availability(item_soup):
    """Detect in/out of stock from a product HTML block."""
    text = item_soup.get_text().lower()
    oos_kws = ['out of stock', 'unavailable', 'sold out', 'غير متوفر', 'نفذ', 'not available']
    ins_kws = ['in stock', 'add to cart', 'buy now', 'متوفر', 'أضف للسلة', 'add to bag']
    if any(k in text for k in oos_kws):
        return 'Out of Stock'
    if any(k in text for k in ins_kws):
        return 'In Stock'
    return 'Unknown'


def get_soup(url, retries=3, delay=3):
    """Fetch URL with retries."""
    for attempt in range(retries):
        try:
            r = requests.get(url, headers=HEADERS, timeout=25)
            if r.status_code == 200:
                return BeautifulSoup(r.text, 'lxml')
            log.warning(f'HTTP {r.status_code} for {url}')
        except Exception as e:
            log.warning(f'Attempt {attempt+1} failed for {url}: {e}')
            if attempt < retries - 1:
                time.sleep(delay)
    return None


# ══════════════════════════════════════════════════════════════════════════════
# SCRAPERS
# ══════════════════════════════════════════════════════════════════════════════

def scrape_your_site():
    log.info('Scraping YOUR site: ksa.amt.tv ...')
    products = {}
    page = 1
    while True:
        url  = f'{YOUR_SITE_BASE}?p={page}' if page > 1 else YOUR_SITE_BASE
        soup = get_soup(url)
        if not soup:
            break
        items = soup.select('.product-item, .item.product')
        if not items:
            break
        for item in items:
            name_el  = item.select_one('.product-item-name a, .product-name a')
            price_el = item.select_one(
                '[data-price-type="finalPrice"] .price, '
                '.special-price .price, .price-box .price, .price'
            )
            name     = name_el.get_text(strip=True) if name_el else ''
            prod_url = name_el.get('href', '')        if name_el else ''
            price    = clean_price(price_el.get_text(strip=True) if price_el else '')
            avail    = detect_availability(item)
            if avail == 'Unknown':
                avail = 'In Stock'   # Your site shows price only for available products
            if name:
                products[name] = {'price': price, 'availability': avail, 'url': prod_url}
        log.info(f'  Page {page}: {len(items)} products')
        if not soup.select_one('a.next, .pages-item-next a, [title="Next"]'):
            break
        page += 1
        time.sleep(1)
    log.info(f'  YOUR site total: {len(products)} products')
    return products


def scrape_generic_opencart(url, source_name):
    """Generic scraper for OpenCart stores (cameramix, camtime)."""
    log.info(f'Scraping {source_name} ...')
    products = []
    page = 1
    while True:
        page_url = f'{url}&page={page}' if page > 1 else url
        soup     = get_soup(page_url)
        if not soup:
            break
        items = soup.select('.product-layout, .product-thumb')
        if not items:
            break
        for item in items:
            name_el  = item.select_one('.caption h4 a, .name a, h4 a')
            price_el = item.select_one('.price-new, .price')
            name     = name_el.get_text(strip=True)  if name_el  else ''
            price    = price_el.get_text(strip=True) if price_el else ''
            avail    = detect_availability(item)
            link_el  = item.select_one('a')
            href     = link_el.get('href', '') if link_el else ''
            if name:
                products.append({
                    'name': name, 'price': price,
                    'availability': avail, 'url': href, 'sku': ''
                })
        log.info(f'  {source_name} page {page}: {len(items)} items')
        if not soup.select_one('ul.pagination li.active + li a, .pagination .next a'):
            break
        page += 1
        time.sleep(1.5)
    log.info(f'  {source_name} total: {len(products)}')
    return products


def scrape_cameramix():
    return scrape_generic_opencart(
        'https://www.cameramix.com/index.php?route=product/search&search=sigma&category_id=67&limit=100',
        'CameraMix'
    )


def scrape_camtime():
    return scrape_generic_opencart(
        'https://www.camtime.sa/index.php?route=product/search&search=sigma&limit=100',
        'CamTime'
    )


def scrape_pclub():
    log.info('Scraping pclub.com.sa ...')
    products = []
    page = 1
    base = 'https://pclub.com.sa/sigma-2-33'
    while True:
        url  = f'{base}?page={page}' if page > 1 else base
        soup = get_soup(url)
        if not soup:
            break
        # WooCommerce product cards
        items = soup.select(
            '.product-item, li.product, .product_wrap, '
            '.wc-block-grid__product, article.product'
        )
        if not items:
            break
        for item in items:
            name_el  = item.select_one(
                '.woocommerce-loop-product__title, .product-title, '
                '.product-name, h2, h3'
            )
            price_el = item.select_one(
                '.price ins .woocommerce-Price-amount, '
                '.price .woocommerce-Price-amount, .price, '
                '[class*="price"]'
            )
            name  = name_el.get_text(strip=True)  if name_el  else ''
            price = price_el.get_text(strip=True) if price_el else ''
            avail = detect_availability(item)
            link  = item.select_one('a')
            href  = link.get('href', '') if link else ''
            if name:
                products.append({
                    'name': name, 'price': price,
                    'availability': avail, 'url': href, 'sku': ''
                })
        log.info(f'  PClub page {page}: {len(items)} items')
        if not soup.select_one('.next.page-numbers, a[rel="next"]'):
            break
        page += 1
        time.sleep(1.5)
    log.info(f'  PClub total: {len(products)}')
    return products


def scrape_lenzcamera():
    """Uses Shopify JSON API — fast and reliable, no browser needed."""
    log.info('Scraping lenzcamera.com (Shopify API) ...')
    products = []
    page = 1
    while True:
        url  = f'https://lenzcamera.com/collections/sigma/products.json?limit=250&page={page}'
        try:
            r    = requests.get(url, headers=HEADERS, timeout=20)
            data = r.json().get('products', [])
            if not data:
                break
            for item in data:
                variants = item.get('variants', [])
                v        = variants[0] if variants else {}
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


# ── Playwright-based scrapers (Amazon + Noon) ─────────────────────────────────

async def _amazon_async():
    from playwright.async_api import async_playwright
    log.info('Scraping amazon.sa (headless browser) ...')
    products  = []
    start_url = 'https://www.amazon.sa/s?srs=18096756031&rh=p_89%3ASigma'

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=['--no-sandbox', '--disable-setuid-sandbox', '--disable-dev-shm-usage']
        )
        ctx = await browser.new_context(
            user_agent=HEADERS['User-Agent'],
            locale='en-US',
            viewport={'width': 1280, 'height': 900}
        )
        pg  = await ctx.new_page()
        # Block images/fonts to speed up loading
        await pg.route('**/*.{png,jpg,jpeg,gif,svg,woff,woff2,ttf}', lambda r: r.abort())
        cur = start_url

        while cur:
            try:
                await pg.goto(cur, wait_until='domcontentloaded', timeout=40000)
                await asyncio.sleep(3)
                soup  = BeautifulSoup(await pg.content(), 'lxml')
                items = soup.select('[data-component-type="s-search-result"]')

                for item in items:
                    name_el = item.select_one('h2 a span, .a-size-medium')
                    name    = name_el.get_text(strip=True) if name_el else ''
                    # Skip sponsored non-Sigma items
                    if 'sigma' not in name.lower():
                        continue
                    pw      = item.select_one('.a-price-whole')
                    pf      = item.select_one('.a-price-fraction')
                    price   = ''
                    if pw:
                        price = pw.get_text(strip=True).replace(',', '')
                        price += '.' + pf.get_text(strip=True) if pf else '.00'
                    avail   = 'Out of Stock' if not price else 'In Stock'
                    link    = item.select_one('h2 a')
                    asin    = item.get('data-asin', '')
                    prod_url = 'https://www.amazon.sa' + link['href'] if link else ''
                    if name:
                        products.append({
                            'name': name, 'price': price,
                            'availability': avail, 'url': prod_url, 'sku': asin
                        })

                log.info(f'  Amazon: found {len(items)} results on this page')
                nxt = soup.select_one('.s-pagination-next:not(.s-pagination-disabled)')
                cur = 'https://www.amazon.sa' + nxt['href'] if (nxt and nxt.get('href')) else None
                if cur:
                    await asyncio.sleep(2)
            except Exception as e:
                log.error(f'  Amazon error: {e}')
                break

        await browser.close()

    log.info(f'  Amazon total: {len(products)}')
    return products


async def _noon_async():
    from playwright.async_api import async_playwright
    log.info('Scraping noon.com (headless browser) ...')
    products  = []
    base_url  = 'https://www.noon.com/saudi-en/electronics-and-mobiles/camera-and-photo-16165/lenses-16166/sigma/'

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=['--no-sandbox', '--disable-setuid-sandbox', '--disable-dev-shm-usage']
        )
        ctx = await browser.new_context(
            user_agent=HEADERS['User-Agent'],
            locale='en-US',
            viewport={'width': 1280, 'height': 900}
        )
        pg  = await ctx.new_page()
        await pg.route('**/*.{png,jpg,jpeg,gif,svg,woff,woff2,ttf}', lambda r: r.abort())
        page_num = 1

        while page_num <= 15:
            url = base_url if page_num == 1 else f'{base_url}?page={page_num}'
            try:
                await pg.goto(url, wait_until='networkidle', timeout=50000)
                await asyncio.sleep(4)
                await pg.evaluate('window.scrollTo(0, document.body.scrollHeight)')
                await asyncio.sleep(2)

                soup  = BeautifulSoup(await pg.content(), 'lxml')

                # Noon uses dynamic class names — target by data attributes and structure
                items = soup.select(
                    '[class*="product"][class*="container"], '
                    '[data-qa="product-block"], '
                    '[class*="productContainer"]'
                )
                if not items:
                    # Wider fallback
                    items = [
                        el for el in soup.select('div')
                        if el.get('data-qa') in ('product-name', 'product-block')
                        or ('product' in el.get('class', [''])[0] if el.get('class') else False)
                    ]

                found = 0
                for item in items:
                    name_el  = item.select_one(
                        '[data-qa="product-name"], [class*="name"], '
                        '[class*="title"], h2, h3'
                    )
                    price_el = item.select_one(
                        '[data-qa="price"], [class*="price"], '
                        '[class*="Price"], strong'
                    )
                    link_el  = item.select_one('a[href]')
                    name     = name_el.get_text(strip=True)  if name_el  else ''
                    price    = price_el.get_text(strip=True) if price_el else ''
                    avail    = detect_availability(item)
                    href     = link_el.get('href', '')       if link_el  else ''
                    prod_url = href if href.startswith('http') else 'https://www.noon.com' + href

                    if name and 'sigma' in name.lower():
                        products.append({
                            'name': name, 'price': price,
                            'availability': avail, 'url': prod_url, 'sku': ''
                        })
                        found += 1

                log.info(f'  Noon page {page_num}: {found} Sigma products')

                nxt = soup.select_one('[aria-label="Next"], [class*="nextPage"], [class*="next-page"]')
                if not nxt or found == 0:
                    break
                page_num += 1
                await asyncio.sleep(3)
            except Exception as e:
                log.error(f'  Noon error on page {page_num}: {e}')
                break

        await browser.close()

    log.info(f'  Noon total: {len(products)}')
    return products


def scrape_amazon():
    return asyncio.run(_amazon_async())

def scrape_noon():
    return asyncio.run(_noon_async())


# ══════════════════════════════════════════════════════════════════════════════
# GOOGLE SHEETS
# ══════════════════════════════════════════════════════════════════════════════

def connect_sheet():
    scopes = [
        'https://www.googleapis.com/auth/spreadsheets',
        'https://www.googleapis.com/auth/drive'
    ]
    creds  = Credentials.from_service_account_file(SERVICE_ACCOUNT_FILE, scopes=scopes)
    client = gspread.authorize(creds)
    try:
        sh = client.open(GOOGLE_SHEET_NAME)
    except gspread.SpreadsheetNotFound:
        sh = client.create(GOOGLE_SHEET_NAME)
        log.info(f'Created new sheet: {GOOGLE_SHEET_NAME}')
    return sh


def get_or_create_tab(sh, name):
    try:
        return sh.worksheet(name)
    except gspread.WorksheetNotFound:
        ws = sh.add_worksheet(title=name, rows=3000, cols=len(COLUMNS))
        ws.append_row(COLUMNS)
        ws.format('A1:K1', {
            'backgroundColor': {'red': 0.1, 'green': 0.35, 'blue': 0.6},
            'textFormat': {
                'bold': True,
                'foregroundColor': {'red': 1.0, 'green': 1.0, 'blue': 1.0}
            }
        })
        return ws


def build_rows(source, competitor_products, your_products):
    rows = []
    now  = datetime.now().strftime('%Y-%m-%d %H:%M')
    for p in competitor_products:
        c_price = clean_price(p.get('price'))
        y_price, y_avail, matched = match_products(p.get('name', ''), your_products)

        diff   = ''
        status = ''
        if c_price and y_price:
            d      = c_price - y_price
            diff   = f'{d:+.2f}'
            status = ('Cheaper than competitor' if d > 0
                      else 'More expensive' if d < 0
                      else 'Same price')
        else:
            status = 'No match found' if not y_price else 'Price unavailable'

        rows.append([
            now, source,
            p.get('name', ''), p.get('sku', ''),
            c_price or p.get('price', ''), p.get('availability', ''),
            y_price or '', y_avail or '',
            diff, status, p.get('url', '')
        ])
    return rows


def write_tab(sh, tab_name, rows):
    ws = get_or_create_tab(sh, tab_name)
    ws.clear()
    ws.append_row(COLUMNS)
    if rows:
        ws.append_rows(rows, value_input_option='USER_ENTERED')
    log.info(f'  Wrote {len(rows)} rows -> tab "{tab_name}"')


def write_summary(sh, all_results, your_products):
    ws  = get_or_create_tab(sh, 'Summary')
    ws.clear()
    now = datetime.now().strftime('%Y-%m-%d %H:%M')
    hdr = ['Source', 'Total', 'Cheaper Than You', 'More Expensive', 'Same Price', 'No Match', 'Updated']
    ws.append_row(hdr)
    ws.format('A1:G1', {
        'backgroundColor': {'red': 0.1, 'green': 0.35, 'blue': 0.6},
        'textFormat': {'bold': True, 'foregroundColor': {'red': 1.0, 'green': 1.0, 'blue': 1.0}}
    })
    for src, prods in all_results.items():
        rows  = build_rows(src, prods, your_products)
        stats = {'cheaper': 0, 'expensive': 0, 'same': 0, 'no_match': 0}
        for r in rows:
            s = str(r[9])
            if 'Cheaper'   in s: stats['cheaper']   += 1
            elif 'expensive' in s: stats['expensive'] += 1
            elif 'Same'      in s: stats['same']      += 1
            else:                  stats['no_match']  += 1
        ws.append_row([src, len(prods), stats['cheaper'],
                       stats['expensive'], stats['same'], stats['no_match'], now])
    log.info('  Summary tab updated')


# ══════════════════════════════════════════════════════════════════════════════
# MAIN
# ══════════════════════════════════════════════════════════════════════════════

def main():
    log.info('=' * 55)
    log.info(f'Starting scrape run at {datetime.now():%Y-%m-%d %H:%M:%S}')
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
            log.error(f'Failed: {name} — {e}')
            all_results[name] = []

    log.info('Connecting to Google Sheets ...')
    sh = connect_sheet()

    for src, prods in all_results.items():
        rows = build_rows(src, prods, your_products)
        write_tab(sh, src, rows)

    write_summary(sh, all_results, your_products)

    total = sum(len(v) for v in all_results.values())
    log.info('=' * 55)
    log.info(f'Done! {total} competitor products | {len(your_products)} your products')
    log.info('=' * 55)


if __name__ == '__main__':
    main()
