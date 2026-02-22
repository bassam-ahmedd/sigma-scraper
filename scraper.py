#!/usr/bin/env python3
"""
Sigma Lens Price Comparison Scraper v4
Key fixes:
- CamTime: clean Arabic price text
- CameraMix: fix name selector (finds 70 items but saves 0)
- Your site: fix Magento selectors
- PClub: fix WooCommerce selectors  
- Amazon + Noon: use ScrapingAnt free API (bypasses blocks)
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
    """Extract numeric price, handles Arabic text and Ex Tax suffixes."""
    if not s:
        return None
    # Remove Arabic text, currency symbols, whitespace
    s = re.sub(r'[\u0600-\u06FF\u0750-\u077F]+', '', str(s))
    # Keep only first price if multiple (e.g. "2,000.00 Ex Tax: 1,739")
    s = re.split(r'[Ee]x\s*[Tt]ax|السعر بعد|بعد الضريبة', s)[0]
    # Extract number
    c = re.sub(r'[^\d.]', '', s.replace(',', ''))
    parts = c.split('.')
    if len(parts) > 2:
        c = parts[0] + '.' + parts[1]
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


def log_sample_item(item, source, count, limit=3):
    """Log raw HTML of first few items to debug selectors."""
    if count < limit:
        snippet = str(item)[:500]
        log.info(f'  [{source}] raw item HTML sample:\n{snippet}\n---')


# ══════════════════════════════════════════════════════════════════════════════
# PLAYWRIGHT HELPER
# ══════════════════════════════════════════════════════════════════════════════

async def make_context(playwright):
    browser = await playwright.chromium.launch(
        headless=True,
        args=['--no-sandbox','--disable-setuid-sandbox',
              '--disable-dev-shm-usage',
              '--disable-blink-features=AutomationControlled']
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
# YOUR SITE — Playwright + dump raw HTML to find correct selectors
# ══════════════════════════════════════════════════════════════════════════════

async def _your_site_async():
    from playwright.async_api import async_playwright
    log.info('Scraping YOUR site: ksa.amt.tv ...')
    products = {}

    async with async_playwright() as p:
        browser, ctx = await make_context(p)
        pg = await ctx.new_page()

        try:
            await pg.goto(YOUR_SITE_BASE, wait_until='domcontentloaded', timeout=40000)
            await asyncio.sleep(4)
            html = await pg.content()
            soup = BeautifulSoup(html, 'lxml')

            # Log page title + first 2000 chars to identify correct selectors
            title = soup.select_one('title')
            log.info(f'  Your site title: {title.get_text() if title else "none"}')
            body_snippet = soup.get_text()[:500]
            log.info(f'  Your site body text snippet: {body_snippet}')

            # Try many Magento selector variations
            selectors_to_try = [
                '.product-item',
                '.item.product.product-item',
                '.products-grid .item',
                '.product-items .item',
                'li.product-item',
                '[data-product-id]',
                '.product-card',
                '.product',
            ]

            items = []
            for sel in selectors_to_try:
                items = soup.select(sel)
                if items:
                    log.info(f'  Your site: selector "{sel}" found {len(items)} items')
                    break

            if not items:
                # Log raw HTML chunk to diagnose
                log.info(f'  Your site HTML (first 3000 chars):\n{html[:3000]}')
            else:
                for i, item in enumerate(items):
                    log_sample_item(item, 'YOUR SITE', i)

                    # Try all possible name selectors
                    name_el = (
                        item.select_one('.product-item-name a') or
                        item.select_one('.product-name a') or
                        item.select_one('a.product-item-link') or
                        item.select_one('[class*="product-name"] a') or
                        item.select_one('h2 a') or item.select_one('h3 a') or
                        item.select_one('a[href*="sigma"]')
                    )
                    price_el = (
                        item.select_one('[data-price-type="finalPrice"] .price') or
                        item.select_one('.special-price .price') or
                        item.select_one('.price-box .price') or
                        item.select_one('.price') or
                        item.select_one('[class*="price"]')
                    )
                    name     = name_el.get_text(strip=True) if name_el else ''
                    prod_url = name_el.get('href', '')       if name_el else ''
                    price    = clean_price(price_el.get_text(strip=True) if price_el else '')
                    avail    = detect_availability(item)
                    if avail == 'Unknown':
                        avail = 'In Stock'
                    if name:
                        products[name] = {'price': price, 'availability': avail, 'url': prod_url}

        except Exception as e:
            log.error(f'  Your site error: {e}')
        finally:
            await browser.close()

    log.info(f'  YOUR site total: {len(products)} products')
    return products


def scrape_your_site():
    return asyncio.run(_your_site_async())


# ══════════════════════════════════════════════════════════════════════════════
# CAMERAMIX — OpenCart: finds 70 items but saves 0 → log raw HTML to fix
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
        log.info(f'  CameraMix page {page}: {len(items)} items')

        for i, item in enumerate(items):
            # Log raw HTML of first 3 items to find correct selectors
            log_sample_item(item, 'CameraMix', i)

            # Try every possible name location in OpenCart
            name_el = (
                item.select_one('.caption h4 a') or
                item.select_one('.caption h3 a') or
                item.select_one('.caption h2 a') or
                item.select_one('.name a') or
                item.select_one('h4 a') or
                item.select_one('h3 a') or
                item.select_one('a[href*="product_id"]') or
                item.select_one('.product-name a') or
                item.select_one('a')  # absolute last resort: first link
            )

            price_el = (
                item.select_one('.price-new') or
                item.select_one('.price-normal') or
                item.select_one('.price') or
                item.select_one('[class*="price"]')
            )

            name  = name_el.get_text(strip=True)  if name_el  else ''
            price = price_el.get_text(strip=True) if price_el else ''
            price = re.split(r'[Ee]x\s*[Tt]ax|السعر|الضريبة', price)[0].strip()

            log.info(f'  CameraMix item {i}: name="{name}" price="{price}"')

            avail = detect_availability(item)
            if avail == 'Unknown' and price:
                avail = 'In Stock'
            link     = item.select_one('a[href*="product"]')
            prod_url = link.get('href', '') if link else ''

            if name:
                products.append({'name': name, 'price': price,
                                 'availability': avail, 'url': prod_url, 'sku': ''})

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
# CAMTIME — Working! Just fix price cleaning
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
                item.select_one('.name a')
            )
            price_el = (
                item.select_one('.price-new') or
                item.select_one('.price-normal') or
                item.select_one('.price')
            )
            name  = name_el.get_text(strip=True)  if name_el  else ''
            raw_price = price_el.get_text(strip=True) if price_el else ''
            price = clean_price(raw_price)  # clean_price now handles Arabic text

            avail = detect_availability(item)
            if avail == 'Unknown' and price:
                avail = 'In Stock'
            link     = item.select_one('a[href]')
            prod_url = link.get('href', '') if link else ''

            if name:
                products.append({'name': name, 'price': price,
                                 'availability': avail, 'url': prod_url, 'sku': ''})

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
# PCLUB — Playwright + dump HTML to find correct selectors
# ══════════════════════════════════════════════════════════════════════════════

async def _pclub_async():
    from playwright.async_api import async_playwright
    log.info('Scraping PClub (Playwright) ...')
    products = []

    async with async_playwright() as p:
        browser, ctx = await make_context(p)
        pg   = await ctx.new_page()
        page = 1

        while True:
            url = f'https://pclub.com.sa/sigma-2-33/page/{page}/' if page > 1 else 'https://pclub.com.sa/sigma-2-33'
            try:
                await pg.goto(url, wait_until='domcontentloaded', timeout=40000)
                await asyncio.sleep(4)
                # Scroll to load lazy content
                await pg.evaluate('window.scrollTo(0, document.body.scrollHeight)')
                await asyncio.sleep(2)

                html = await pg.content()
                soup = BeautifulSoup(html, 'lxml')

                # Log page title
                title = soup.select_one('title')
                log.info(f'  PClub title: {title.get_text() if title else "none"}')

                # Try many WooCommerce selector variations
                selectors_to_try = [
                    'li.product',
                    '.product-item',
                    '.wc-block-grid__product',
                    'ul.products li',
                    '.products .product',
                    '[class*="product_wrap"]',
                    'article.product',
                    '.product-small',
                    '.product-grid-item',
                    '.col-inner',
                ]

                items = []
                for sel in selectors_to_try:
                    items = soup.select(sel)
                    if items:
                        log.info(f'  PClub: selector "{sel}" found {len(items)} items')
                        break

                if not items:
                    # Log raw HTML to diagnose
                    log.info(f'  PClub HTML (first 3000 chars):\n{html[:3000]}')
                    break

                for i, item in enumerate(items):
                    log_sample_item(item, 'PClub', i)

                    name_el = (
                        item.select_one('.woocommerce-loop-product__title') or
                        item.select_one('.product-title') or
                        item.select_one('h2.name') or
                        item.select_one('h2') or item.select_one('h3') or
                        item.select_one('[class*="title"]')
                    )
                    price_el = (
                        item.select_one('.price ins .woocommerce-Price-amount bdi') or
                        item.select_one('.price .woocommerce-Price-amount bdi') or
                        item.select_one('.woocommerce-Price-amount bdi') or
                        item.select_one('.woocommerce-Price-amount') or
                        item.select_one('.price') or
                        item.select_one('[class*="price"]')
                    )
                    name  = name_el.get_text(strip=True)  if name_el  else ''
                    price = price_el.get_text(strip=True) if price_el else ''
                    log.info(f'  PClub item {i}: name="{name}" price="{price}"')

                    avail = detect_availability(item)
                    if avail == 'Unknown' and price:
                        avail = 'In Stock'
                    link     = item.select_one('a[href]')
                    prod_url = link.get('href', '') if link else ''
                    if name:
                        products.append({'name': name, 'price': price,
                                         'availability': avail, 'url': prod_url, 'sku': ''})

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
# AMAZON — Use Zenrows free proxy API (bypasses bot detection completely)
# Sign up free at https://www.zenrows.com → get API key → add as GitHub secret
# ══════════════════════════════════════════════════════════════════════════════

def scrape_amazon():
    log.info('Scraping Amazon SA ...')
    products = []

    api_key = os.environ.get('ZENROWS_API_KEY', '')
    if not api_key:
        log.warning('  Amazon: ZENROWS_API_KEY not set — skipping. Add it as a GitHub secret.')
        return products

    target   = 'https://www.amazon.sa/s?srs=18096756031&rh=p_89%3ASigma&language=en_AE'
    page_num = 1

    while True:
        url    = target if page_num == 1 else f'{target}&page={page_num}'
        params = {
            'apikey'          : api_key,
            'url'             : url,
            'render_js'       : 'false',
            'premium_proxy'   : 'true',
            'proxy_country'   : 'sa',
        }
        try:
            r    = requests.get('https://api.zenrows.com/v1/', params=params, timeout=60)
            log.info(f'  Amazon page {page_num}: HTTP {r.status_code}')
            if r.status_code != 200:
                break
            soup  = BeautifulSoup(r.text, 'lxml')
            items = soup.select('[data-component-type="s-search-result"]')
            log.info(f'  Amazon page {page_num}: {len(items)} results')
            if not items:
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
                    price = pw.get_text(strip=True).replace(',','').replace('.','')
                    price += '.' + pf.get_text(strip=True) if pf else '.00'
                avail    = 'In Stock' if price else 'Out of Stock'
                link     = item.select_one('h2 a')
                prod_url = 'https://www.amazon.sa' + link['href'] if link else ''
                asin     = item.get('data-asin', '')
                products.append({'name': name, 'price': price,
                                 'availability': avail, 'url': prod_url, 'sku': asin})

            nxt = soup.select_one('.s-pagination-next:not(.s-pagination-disabled)')
            if not nxt or not nxt.get('href'):
                break
            page_num += 1
            time.sleep(2)

        except Exception as e:
            log.error(f'  Amazon error: {e}')
            break

    log.info(f'  Amazon total: {len(products)}')
    return products


# ══════════════════════════════════════════════════════════════════════════════
# NOON — Use Zenrows free proxy API
# ══════════════════════════════════════════════════════════════════════════════

def scrape_noon():
    log.info('Scraping Noon ...')
    products = []

    api_key = os.environ.get('ZENROWS_API_KEY', '')
    if not api_key:
        log.warning('  Noon: ZENROWS_API_KEY not set — skipping. Add it as a GitHub secret.')
        return products

    base_url = 'https://www.noon.com/saudi-en/electronics-and-mobiles/camera-and-photo-16165/lenses-16166/sigma/'
    page_num = 1

    while page_num <= 10:
        url    = base_url if page_num == 1 else f'{base_url}?page={page_num}'
        params = {
            'apikey'       : api_key,
            'url'          : url,
            'render_js'    : 'true',   # Noon is React — needs JS rendering
            'wait'         : '3000',   # wait 3s for JS to render
            'premium_proxy': 'true',
        }
        try:
            r = requests.get('https://api.zenrows.com/v1/', params=params, timeout=90)
            log.info(f'  Noon page {page_num}: HTTP {r.status_code}')
            if r.status_code != 200:
                break
            soup  = BeautifulSoup(r.text, 'lxml')
            items = (
                soup.select('[data-qa="product-block"]') or
                soup.select('[class*="ProductBlock"]') or
                soup.select('[class*="product-block"]')
            )
            log.info(f'  Noon page {page_num}: {len(items)} items')
            if not items:
                log.info(f'  Noon HTML sample:\n{r.text[:2000]}')
                break

            found = 0
            for item in items:
                name_el  = item.select_one('[data-qa="product-name"], [class*="name"], h3, h2')
                price_el = item.select_one('[data-qa="price-amount"], [class*="priceNow"], [class*="Price"]')
                link_el  = item.select_one('a[href]')
                name     = name_el.get_text(strip=True)  if name_el  else ''
                price    = price_el.get_text(strip=True) if price_el else ''
                avail    = detect_availability(item)
                if avail == 'Unknown' and price:
                    avail = 'In Stock'
                href     = link_el.get('href','') if link_el else ''
                prod_url = href if href.startswith('http') else 'https://www.noon.com' + href
                if name and 'sigma' in name.lower():
                    products.append({'name': name, 'price': price,
                                     'availability': avail, 'url': prod_url, 'sku': ''})
                    found += 1

            log.info(f'  Noon page {page_num}: {found} Sigma products saved')
            nxt = soup.select_one('[aria-label="Next"], [class*="nextPage"]')
            if not nxt or found == 0:
                break
            page_num += 1
            time.sleep(2)

        except Exception as e:
            log.error(f'  Noon error: {e}')
            break

    log.info(f'  Noon total: {len(products)}')
    return products


# ══════════════════════════════════════════════════════════════════════════════
# LENZCAMERA — Shopify API (working fine)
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
                    'name'        : item.get('title',''),
                    'price'       : v.get('price',''),
                    'availability': 'In Stock' if v.get('available') else 'Out of Stock',
                    'url'         : 'https://lenzcamera.com/products/' + item.get('handle',''),
                    'sku'         : v.get('sku','')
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
# GOOGLE SHEETS
# ══════════════════════════════════════════════════════════════════════════════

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
        c_price              = clean_price(p.get('price'))
        y_price, y_avail, _ = match_products(p.get('name',''), your_products)
        diff = status = ''
        if c_price and y_price:
            d      = c_price - y_price
            diff   = f'{d:+.2f}'
            status = ('Cheaper than competitor' if d > 0
                      else 'More expensive' if d < 0 else 'Same price')
        else:
            status = 'No match found' if not y_price else 'Price unavailable'
        rows.append([
            now, source,
            p.get('name',''), p.get('sku',''),
            c_price or p.get('price',''), p.get('availability',''),
            y_price or '', y_avail or '',
            diff, status, p.get('url','')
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
    ws.append_row(['Source','Total','Cheaper Than You','More Expensive',
                   'Same Price','No Match','Updated'])
    ws.format('A1:G1', {
        'backgroundColor': {'red': 0.1, 'green': 0.35, 'blue': 0.6},
        'textFormat': {'bold': True,
                       'foregroundColor': {'red': 1.0, 'green': 1.0, 'blue': 1.0}}
    })
    for src, prods in all_results.items():
        rows  = build_rows(src, prods, your_products)
        stats = {'cheaper':0,'expensive':0,'same':0,'no_match':0}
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
    log.info('='*55)
    log.info(f'Scrape run started: {datetime.now():%Y-%m-%d %H:%M:%S}')
    log.info('='*55)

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
