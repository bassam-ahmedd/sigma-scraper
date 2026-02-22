#!/usr/bin/env python3
"""
Sigma Lens Price Comparison Scraper v3
Fixes:
- Your site: use Playwright instead of requests (bypasses 403)
- CameraMix/PClub: fix gzip decompression by letting requests handle it properly
- CamTime: fix name/price selectors
- Amazon: use ScraperAPI-style headers + longer wait
- Noon: switch to domcontentloaded + retry logic
"""

import requests
from bs4 import BeautifulSoup
import gspread
from google.oauth2.service_account import Credentials
from datetime import datetime
import time, re, logging, asyncio, sys, os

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

# Use a session with proper headers — requests handles gzip automatically
# when we do NOT manually set Accept-Encoding
HEADERS = {
    'User-Agent'     : 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
    'Accept-Language': 'en-US,en;q=0.9,ar;q=0.8',
    'Accept'         : 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
    # Do NOT set Accept-Encoding — let requests handle decompression automatically
}

COLUMNS = [
    'Timestamp', 'Source', 'Product Name', 'SKU / Model',
    'Competitor Price (SAR)', 'Competitor Availability',
    'Your Price (SAR)', 'Your Availability',
    'Price Diff (SAR)', 'Status', 'Product URL'
]


# ══════════════════════════════════════════════════════════════════════════════
# LENS MATCHING
# ══════════════════════════════════════════════════════════════════════════════

def extract_lens_specs(name):
    n = name.upper()
    zoom = re.findall(r'(\d{1,4})-(\d{1,4})\s*MM', n)
    all_focal = []
    for z in zoom:
        all_focal.extend(list(z))
    if not zoom:
        all_focal = re.findall(r'(\d{1,4}(?:\.\d+)?)\s*MM', n)
    aperture = re.findall(r'F/?(\d+(?:\.\d+)?)', n)
    if not aperture:
        aperture = re.findall(r'1:(\d+(?:\.\d+)?)', n)
    fmt    = [c for c in ['DG','DC','DN'] if re.search(r'\b'+c+r'\b', n)]
    line   = [c for c in ['EX','HSM','OS','APO','IF','MACRO','FISHEYE'] if re.search(r'\b'+c+r'\b', n)]
    series = [c for c in ['ART','CONTEMPORARY','SPORT'] if re.search(r'\b'+c+r'\b', n)]
    mounts = ['CANON EF','CANON RF','NIKON F','NIKON Z','SONY E','SONY A','L-MOUNT','PENTAX','MFT']
    mount  = [m for m in mounts if m in n]
    return {'focal': all_focal, 'aperture': aperture, 'format': fmt,
            'line': line, 'series': series, 'mount': mount}


def score_lens_match(a, b):
    score = 0
    if a['focal'] and b['focal']:
        if not (set(a['focal']) & set(b['focal'])):
            return 0
        score += 40 * len(set(a['focal']) & set(b['focal']))
    if a['aperture'] and b['aperture']:
        if not (set(a['aperture']) & set(b['aperture'])):
            return 0
        score += 30
    if a['format'] and b['format']:
        if not (set(a['format']) & set(b['format'])):
            return 0
        score += 20
    if a['series'] and b['series']:
        score += 15 if set(a['series']) & set(b['series']) else -10
    if a['line'] and b['line']:
        score += 5 * len(set(a['line']) & set(b['line']))
    if a['mount'] and b['mount']:
        score += 10 if set(a['mount']) & set(b['mount']) else 0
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
    if best_score >= 40:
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
    if not s:
        return None
    # Remove everything except digits and dot
    c = re.sub(r'[^\d.]', '', str(s).replace(',', ''))
    # If multiple dots, keep only first
    parts = c.split('.')
    if len(parts) > 2:
        c = parts[0] + '.' + ''.join(parts[1:])
    try:
        return float(c) if c else None
    except:
        return None


def detect_availability(tag):
    t = tag.get_text().lower()
    if any(x in t for x in ['out of stock','unavailable','sold out','غير متوفر','نفذ','not available']):
        return 'Out of Stock'
    if any(x in t for x in ['in stock','add to cart','buy now','متوفر','أضف للسلة','add to bag']):
        return 'In Stock'
    return 'Unknown'


def get_soup(url, retries=3):
    """Fetch URL — requests auto-handles gzip/deflate/br decompression."""
    sess = requests.Session()
    sess.headers.update(HEADERS)
    for attempt in range(retries):
        try:
            r = sess.get(url, timeout=30)
            log.info(f'  GET {url} -> HTTP {r.status_code} | {len(r.content)} bytes')
            if r.status_code == 200:
                # Force UTF-8 if charset missing
                r.encoding = r.apparent_encoding or 'utf-8'
                return BeautifulSoup(r.text, 'lxml')
            time.sleep(3)
        except Exception as e:
            log.warning(f'  Attempt {attempt+1} error: {e}')
            time.sleep(3)
    return None


# ══════════════════════════════════════════════════════════════════════════════
# PLAYWRIGHT HELPER — shared browser setup
# ══════════════════════════════════════════════════════════════════════════════

async def make_browser(playwright):
    browser = await playwright.chromium.launch(
        headless=True,
        args=[
            '--no-sandbox', '--disable-setuid-sandbox',
            '--disable-dev-shm-usage',
            '--disable-blink-features=AutomationControlled',
            '--disable-infobars',
        ]
    )
    ctx = await browser.new_context(
        user_agent='Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
        locale='en-US',
        viewport={'width': 1366, 'height': 768},
        extra_http_headers={'Accept-Language': 'en-US,en;q=0.9'}
    )
    await ctx.add_init_script(
        "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
    )
    return browser, ctx


# ══════════════════════════════════════════════════════════════════════════════
# YOUR SITE — Playwright (bypasses 403)
# ══════════════════════════════════════════════════════════════════════════════

async def _your_site_async():
    from playwright.async_api import async_playwright
    log.info('Scraping YOUR site: ksa.amt.tv (Playwright) ...')
    products = {}

    async with async_playwright() as p:
        browser, ctx = await make_browser(p)
        pg   = await ctx.new_page()
        page = 1

        while True:
            url = f'{YOUR_SITE_BASE}?p={page}' if page > 1 else YOUR_SITE_BASE
            try:
                await pg.goto(url, wait_until='domcontentloaded', timeout=40000)
                await asyncio.sleep(3)
                soup  = BeautifulSoup(await pg.content(), 'lxml')
                items = soup.select('.product-item, .item.product')

                if not items:
                    log.info(f'  Your site page {page}: no items found, stopping')
                    break

                for item in items:
                    name_el  = item.select_one('.product-item-name a, .product-name a')
                    price_el = item.select_one(
                        '[data-price-type="finalPrice"] .price, '
                        '.special-price .price, .price-box .price, .price'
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
                await asyncio.sleep(2)

            except Exception as e:
                log.error(f'  Your site error on page {page}: {e}')
                break

        await browser.close()

    log.info(f'  YOUR site total: {len(products)} products')
    return products


def scrape_your_site():
    return asyncio.run(_your_site_async())


# ══════════════════════════════════════════════════════════════════════════════
# CAMERAMIX — OpenCart (fix: use requests with stream=False, let it decompress)
# ══════════════════════════════════════════════════════════════════════════════

def scrape_cameramix():
    log.info('Scraping CameraMix ...')
    products = []
    page     = 1
    base     = 'https://www.cameramix.com/index.php?route=product/search&search=sigma&category_id=67&limit=100'

    while True:
        url  = f'{base}&page={page}' if page > 1 else base
        soup = get_soup(url)
        if not soup:
            break

        items = soup.select('.product-layout, .product-thumb')
        if not items:
            # Try finding any product links as fallback
            items = soup.select('[class*="product"]')

        log.info(f'  CameraMix page {page}: {len(items)} raw items found')

        for item in items:
            # OpenCart name is always inside an <h4> or <h3> with an <a>
            name_el = (
                item.select_one('.caption h4 a') or
                item.select_one('.caption h3 a') or
                item.select_one('h4 a') or
                item.select_one('h3 a') or
                item.select_one('.name a')
            )
            # OpenCart price: price-new = sale price, price-normal = regular
            price_el = (
                item.select_one('.price-new') or
                item.select_one('.price-normal') or
                item.select_one('.price')
            )
            name  = name_el.get_text(strip=True)  if name_el  else ''
            price = price_el.get_text(strip=True) if price_el else ''
            # Strip "Ex Tax: xxx" suffix common in OpenCart
            price = re.split(r'[Ee]x\s*[Tt]ax', price)[0].strip()

            avail = detect_availability(item)
            if avail == 'Unknown' and price:
                avail = 'In Stock'

            link     = item.select_one('a[href]')
            prod_url = link.get('href', '') if link else ''

            if name:
                products.append({
                    'name': name, 'price': price,
                    'availability': avail, 'url': prod_url, 'sku': ''
                })

        if not items:
            break

        nxt = soup.select_one('ul.pagination li.active + li a, [aria-label="Next"]')
        if not nxt:
            break
        page += 1
        time.sleep(1.5)

    log.info(f'  CameraMix total: {len(products)}')
    return products


# ══════════════════════════════════════════════════════════════════════════════
# CAMTIME — OpenCart (fix selectors based on 24 items found but 0 saved)
# ══════════════════════════════════════════════════════════════════════════════

def scrape_camtime():
    log.info('Scraping CamTime ...')
    products = []
    page     = 1
    base     = 'https://www.camtime.sa/index.php?route=product/search&search=sigma&limit=100'

    while True:
        url  = f'{base}&page={page}' if page > 1 else base
        soup = get_soup(url)
        if not soup:
            break

        items = soup.select('.product-layout, .product-thumb')
        log.info(f'  CamTime page {page}: {len(items)} items')

        for item in items:
            name_el = (
                item.select_one('.caption h4 a') or
                item.select_one('h4 a') or
                item.select_one('h3 a') or
                item.select_one('.name a') or
                item.select_one('a[href*="product_id"]')
            )
            price_el = (
                item.select_one('.price-new') or
                item.select_one('.price-normal') or
                item.select_one('.price')
            )

            name  = name_el.get_text(strip=True)  if name_el  else ''
            price = price_el.get_text(strip=True) if price_el else ''
            price = re.split(r'[Ee]x\s*[Tt]ax', price)[0].strip()

            # Log first few items for debugging
            if len(products) < 3:
                log.info(f'  CamTime sample -> name="{name}" price="{price}"')

            avail = detect_availability(item)
            if avail == 'Unknown' and price:
                avail = 'In Stock'

            link     = item.select_one('a[href]')
            prod_url = link.get('href', '') if link else ''

            if name:
                products.append({
                    'name': name, 'price': price,
                    'availability': avail, 'url': prod_url, 'sku': ''
                })

        if not items:
            break

        nxt = soup.select_one('ul.pagination li.active + li a, [aria-label="Next"]')
        if not nxt:
            break
        page += 1
        time.sleep(1.5)

    log.info(f'  CamTime total: {len(products)}')
    return products


# ══════════════════════════════════════════════════════════════════════════════
# PCLUB — WooCommerce via Playwright (bypasses compression issues)
# ══════════════════════════════════════════════════════════════════════════════

async def _pclub_async():
    from playwright.async_api import async_playwright
    log.info('Scraping PClub (Playwright) ...')
    products = []
    base_url = 'https://pclub.com.sa/sigma-2-33'

    async with async_playwright() as p:
        browser, ctx = await make_browser(p)
        pg   = await ctx.new_page()
        page = 1

        while True:
            url = f'{base_url}/page/{page}/' if page > 1 else base_url
            try:
                await pg.goto(url, wait_until='domcontentloaded', timeout=40000)
                await asyncio.sleep(3)
                soup  = BeautifulSoup(await pg.content(), 'lxml')

                # WooCommerce product cards
                items = (
                    soup.select('li.product') or
                    soup.select('.product-item') or
                    soup.select('.wc-block-grid__product')
                )

                log.info(f'  PClub page {page}: {len(items)} items')

                if not items:
                    break

                for item in items:
                    name_el = item.select_one(
                        '.woocommerce-loop-product__title, '
                        '.product-title, h2, h3'
                    )
                    # Prefer sale price over regular price
                    price_el = (
                        item.select_one('.price ins .woocommerce-Price-amount bdi') or
                        item.select_one('.price .woocommerce-Price-amount bdi') or
                        item.select_one('.woocommerce-Price-amount bdi') or
                        item.select_one('.price')
                    )
                    name  = name_el.get_text(strip=True)  if name_el  else ''
                    price = price_el.get_text(strip=True) if price_el else ''

                    if len(products) < 3:
                        log.info(f'  PClub sample -> name="{name}" price="{price}"')

                    avail = detect_availability(item)
                    if avail == 'Unknown' and price:
                        avail = 'In Stock'

                    link     = item.select_one('a[href]')
                    prod_url = link.get('href', '') if link else ''

                    if name:
                        products.append({
                            'name': name, 'price': price,
                            'availability': avail, 'url': prod_url, 'sku': ''
                        })

                nxt = soup.select_one('a.next, .next.page-numbers, a[rel="next"]')
                if not nxt:
                    break
                page += 1
                await asyncio.sleep(2)

            except Exception as e:
                log.error(f'  PClub error on page {page}: {e}')
                break

        await browser.close()

    log.info(f'  PClub total: {len(products)}')
    return products


def scrape_pclub():
    return asyncio.run(_pclub_async())


# ══════════════════════════════════════════════════════════════════════════════
# LENZCAMERA — Shopify JSON API (already working)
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
# AMAZON — Playwright with extra stealth + longer wait
# ══════════════════════════════════════════════════════════════════════════════

async def _amazon_async():
    from playwright.async_api import async_playwright
    log.info('Scraping Amazon SA (Playwright) ...')
    products  = []
    start_url = 'https://www.amazon.sa/s?srs=18096756031&rh=p_89%3ASigma&language=en_AE'

    async with async_playwright() as p:
        browser, ctx = await make_browser(p)
        # Block images to speed up loading
        await ctx.route('**/*.{png,jpg,jpeg,gif,svg,woff,woff2,ttf,ico}',
                        lambda r: r.abort())
        pg  = await ctx.new_page()
        cur = start_url

        while cur:
            try:
                await pg.goto(cur, wait_until='domcontentloaded', timeout=50000)
                await asyncio.sleep(5)
                html = await pg.content()
                soup = BeautifulSoup(html, 'lxml')

                if 'captcha' in html.lower() or 'robot' in html.lower():
                    log.warning('  Amazon: bot check detected, stopping')
                    break

                items = soup.select('[data-component-type="s-search-result"]')
                log.info(f'  Amazon: {len(items)} result cards')

                if not items:
                    # Log page title to understand what we got
                    title = soup.select_one('title')
                    log.info(f'  Amazon page title: {title.get_text() if title else "none"}')
                    break

                for item in items:
                    name_el = item.select_one('h2 a span, .a-size-medium.a-color-base.a-text-normal')
                    name    = name_el.get_text(strip=True) if name_el else ''
                    if not name or 'sigma' not in name.lower():
                        continue
                    pw      = item.select_one('.a-price-whole')
                    pf      = item.select_one('.a-price-fraction')
                    price   = ''
                    if pw:
                        price = pw.get_text(strip=True).replace(',', '').replace('.', '')
                        price += '.' + pf.get_text(strip=True) if pf else '.00'
                    avail    = 'In Stock' if price else 'Out of Stock'
                    link     = item.select_one('h2 a')
                    prod_url = 'https://www.amazon.sa' + link['href'] if link else ''
                    asin     = item.get('data-asin', '')
                    products.append({'name': name, 'price': price,
                                     'availability': avail, 'url': prod_url, 'sku': asin})

                nxt = soup.select_one('.s-pagination-next:not(.s-pagination-disabled)')
                cur = ('https://www.amazon.sa' + nxt['href']) if (nxt and nxt.get('href')) else None
                if cur:
                    await asyncio.sleep(3)

            except Exception as e:
                log.error(f'  Amazon error: {e}')
                break

        await browser.close()

    log.info(f'  Amazon total: {len(products)}')
    return products


# ══════════════════════════════════════════════════════════════════════════════
# NOON — Playwright with domcontentloaded (fixes HTTP2 error)
# ══════════════════════════════════════════════════════════════════════════════

async def _noon_async():
    from playwright.async_api import async_playwright
    log.info('Scraping Noon (Playwright) ...')
    products = []
    base_url = 'https://www.noon.com/saudi-en/electronics-and-mobiles/camera-and-photo-16165/lenses-16166/sigma/'

    async with async_playwright() as p:
        browser, ctx = await make_browser(p)
        await ctx.route('**/*.{png,jpg,jpeg,gif,svg,woff,woff2,ttf,ico}',
                        lambda r: r.abort())
        pg = await ctx.new_page()
        page_num = 1

        while page_num <= 10:
            url = base_url if page_num == 1 else f'{base_url}?page={page_num}'
            try:
                # Use domcontentloaded instead of networkidle — fixes HTTP2 error
                await pg.goto(url, wait_until='domcontentloaded', timeout=50000)
                await asyncio.sleep(6)
                # Scroll to trigger lazy loading
                for _ in range(4):
                    await pg.evaluate('window.scrollBy(0, 600)')
                    await asyncio.sleep(1)

                html = await pg.content()
                soup = BeautifulSoup(html, 'lxml')

                # Noon dynamic class names — use multiple strategies
                items = (
                    soup.select('[data-qa="product-block"]') or
                    soup.select('[class*="ProductBlock"]') or
                    soup.select('[class*="product-block"]') or
                    soup.select('[class*="productContainer"]') or
                    soup.select('[class*="sc-"]')  # Styled-components fallback
                )

                log.info(f'  Noon page {page_num}: {len(items)} raw items')

                found = 0
                for item in items:
                    name_el  = item.select_one(
                        '[data-qa="product-name"], [class*="name"], '
                        '[class*="title"], h3, h2'
                    )
                    price_el = item.select_one(
                        '[data-qa="price-amount"], [class*="priceNow"], '
                        '[class*="price-now"], [class*="Price"], strong'
                    )
                    link_el  = item.select_one('a[href]')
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

                log.info(f'  Noon page {page_num}: {found} Sigma products saved')

                nxt = soup.select_one('[aria-label="Next"], [class*="nextPage"], a[rel="next"]')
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
    return sh


def get_or_create_tab(sh, name):
    try:
        return sh.worksheet(name)
    except gspread.WorksheetNotFound:
        ws = sh.add_worksheet(title=name, rows=3000, cols=len(COLUMNS))
        ws.append_row(COLUMNS)
        ws.format('A1:K1', {
            'backgroundColor': {'red': 0.1, 'green': 0.35, 'blue': 0.6},
            'textFormat': {'bold': True,
                           'foregroundColor': {'red': 1.0, 'green': 1.0, 'blue': 1.0}}
        })
        return ws


def build_rows(source, competitor_products, your_products):
    rows = []
    now  = datetime.now().strftime('%Y-%m-%d %H:%M')
    for p in competitor_products:
        c_price               = clean_price(p.get('price'))
        y_price, y_avail, _  = match_products(p.get('name', ''), your_products)
        diff = status = ''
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
            y_price or '',  y_avail or '',
            diff, status,   p.get('url', '')
        ])
    return rows


def write_tab(sh, tab_name, rows):
    ws = get_or_create_tab(sh, tab_name)
    ws.clear()
    ws.append_row(COLUMNS)
    if rows:
        ws.append_rows(rows, value_input_option='USER_ENTERED')
    log.info(f'  Wrote {len(rows)} rows -> "{tab_name}"')


def write_summary(sh, all_results, your_products):
    ws  = get_or_create_tab(sh, 'Summary')
    ws.clear()
    now = datetime.now().strftime('%Y-%m-%d %H:%M')
    ws.append_row(['Source', 'Total', 'Cheaper Than You', 'More Expensive',
                   'Same Price', 'No Match', 'Updated'])
    ws.format('A1:G1', {
        'backgroundColor': {'red': 0.1, 'green': 0.35, 'blue': 0.6},
        'textFormat': {'bold': True,
                       'foregroundColor': {'red': 1.0, 'green': 1.0, 'blue': 1.0}}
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
        ws.append_row([src, len(prods), stats['cheaper'], stats['expensive'],
                       stats['same'], stats['no_match'], now])
    log.info('  Summary tab updated')


# ══════════════════════════════════════════════════════════════════════════════
# MAIN
# ══════════════════════════════════════════════════════════════════════════════

def main():
    log.info('=' * 55)
    log.info(f'Scrape run started: {datetime.now():%Y-%m-%d %H:%M:%S}')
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
    for src, prods in all_results.items():
        write_tab(sh, src, build_rows(src, prods, your_products))
    write_summary(sh, all_results, your_products)

    total = sum(len(v) for v in all_results.values())
    log.info(f'Done! {total} competitor products | {len(your_products)} your products')


if __name__ == '__main__':
    main()
