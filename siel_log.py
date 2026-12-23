"""SIEL 크롤러 공통 로깅 helper.

사용:
  from siel_log import setup, save_html, log_selectors, log_record_summary
  HERE = os.path.dirname(os.path.abspath(__file__))
  logger, html_path = setup(ACCOUNT_NAME, product, stage, HERE)

base_dir 는 호출 module 의 디렉토리 (amzn/ 또는 fpkt/). 그 안에 logs/ 자동 생성.
파일명: siel_{account_name}_{product}_{stage}_{YYMMDDHHMM}.log / .html
시각: 인도 IST 기준.
"""
from __future__ import annotations

import logging
import os
import re
import subprocess
import sys
from datetime import datetime, timezone, timedelta

# Windows cmd `>` redirect 시 stdout encoding 이 cp1252 → ₹ / 이모지 출력 시 UnicodeEncodeError.
# Python 3.7+ 의 reconfigure 로 UTF-8 강제. 모든 크롤러가 siel_log import 하니 1군데로 충분.
for _stream in (sys.stdout, sys.stderr):
    enc = getattr(_stream, 'encoding', '') or ''
    if enc.lower() not in ('utf-8', 'utf8') and hasattr(_stream, 'reconfigure'):
        try:
            _stream.reconfigure(encoding='utf-8', errors='replace')
        except Exception:
            pass

IST = timezone(timedelta(hours=5, minutes=30))


def detect_chrome_major() -> int | None:
    """현재 Windows 에 설치된 Chrome major 버전 (int) 반환. 못 찾으면 None.
    undetected_chromedriver 의 version_main 인자로 사용 — driver 와 browser 버전 매칭.
    """
    try:
        import winreg
        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                with winreg.OpenKey(hive, r"Software\Google\Chrome\BLBeacon") as key:
                    version, _ = winreg.QueryValueEx(key, "version")
                m = re.match(r'(\d+)', version)
                if m:
                    return int(m.group(1))
            except OSError:
                continue
    except ImportError:
        pass
    for path in (
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ):
        try:
            out = subprocess.check_output([path, '--version'], timeout=5).decode()
            m = re.search(r'(\d+)\.', out)
            if m:
                return int(m.group(1))
        except Exception:
            continue
    return None

REVIEW_SEP = ' ||| '
REVIEW_PREFIX_FMT = 'review{n} - {text}'
SIMILAR_SEP = ', '

_PRICE_NUM_RE = re.compile(r'[-+]?\d+(?:\.\d+)?')
_INT_RE = re.compile(r'\d+')
_NUM_TOKEN_RE = re.compile(r'\d[\d,]*\d|\d')


def to_western_comma(s):
    """인도식 콤마 (1,36,357) → 서양식 콤마 (136,357). 통화기호/단위 보존.
    e.g. '₹1,36,357' → '₹136,357', '8,182' → '8,182' (5자리 미만은 동일)."""
    if not s:
        return s
    def _conv(m):
        digits = m.group(0).replace(',', '')
        if not digits.isdigit():
            return m.group(0)
        return f'{int(digits):,}'
    return _NUM_TOKEN_RE.sub(_conv, str(s))


def make_basename(account_name: str, product: str, stage: str) -> str:
    ts = datetime.now(IST).strftime('%y%m%d%H%M')
    return f'siel_{account_name}_{product}_{stage}_{ts}'


def setup(account_name: str, product: str, stage: str, base_dir: str):
    """logs 디렉토리 만들고 (logger, html_path) 반환."""
    logs_dir = os.path.join(base_dir, 'logs')
    os.makedirs(logs_dir, exist_ok=True)
    base = make_basename(account_name, product, stage)
    log_path = os.path.join(logs_dir, base + '.log')
    html_path = os.path.join(logs_dir, base + '.html')

    logger = logging.getLogger(f'siel.{account_name}.{product}.{stage}')
    logger.setLevel(logging.INFO)
    # 동일 logger 재사용 시 handler 중복 방지
    logger.handlers.clear()
    logger.propagate = False
    fmt = logging.Formatter('%(asctime)s [%(levelname)s] %(message)s')

    fh = logging.FileHandler(log_path, encoding='utf-8')
    fh.setFormatter(fmt)
    logger.addHandler(fh)

    sh = logging.StreamHandler(sys.stderr)
    sh.setFormatter(fmt)
    logger.addHandler(sh)

    logger.info('=== siel crawler start: account=%s product=%s stage=%s ===',
                account_name, product, stage)
    logger.info('log_file=%s', log_path)
    logger.info('html_file=%s', html_path)
    return logger, html_path


def save_html(driver, html_path: str) -> bool:
    try:
        with open(html_path, 'w', encoding='utf-8') as f:
            f.write(driver.page_source or '')
        return True
    except Exception as e:
        try:
            with open(html_path + '.err', 'w', encoding='utf-8') as f:
                f.write(f'save_html failed: {type(e).__name__}: {e}\n')
        except Exception:
            pass
        return False


def log_selectors(logger, selectors: dict) -> None:
    logger.info('수집 대상 스키마 (selectors): %d 개', len(selectors))
    for field in sorted(selectors.keys()):
        sel = selectors[field]
        xp = sel.get('xpath') if isinstance(sel, dict) else sel
        fb = sel.get('fallback') if isinstance(sel, dict) else None
        logger.info('  - %s: xpath=%s%s', field, xp,
                    f' (fallback={fb})' if fb else '')


def _truncate(s, n: int = 80) -> str:
    if s is None:
        return ''
    s = str(s)
    return s if len(s) <= n else s[:n] + '...'


def parse_price(v):
    """price string ('₹79,999', 'M.R.P.: ₹96,999', '79,999.00') → float | None."""
    if v is None:
        return None
    s = str(v).replace(',', '')
    m = _PRICE_NUM_RE.search(s)
    if not m:
        return None
    try:
        return float(m.group())
    except ValueError:
        return None


def parse_int_field(v):
    """'2,391 Reviews', '39132 ratings' 등 → int | None."""
    if v is None:
        return None
    s = str(v).replace(',', '')
    m = _INT_RE.search(s)
    return int(m.group()) if m else None


_STAR_LEAD_RE = re.compile(r'^\s*(\d+(?:\.\d+)?)')


def parse_star_rating(v):
    """'4.2 out of 5' / '4.2' / '4 stars' → '4.2' / '4'. 맨 앞 숫자(소수 허용)만 문자열로 반환."""
    if not v:
        return None
    m = _STAR_LEAD_RE.match(str(v))
    return m.group(1) if m else None


_NUM_CHUNK_RE = re.compile(r'\d[\d,]*\d|\d')


def westernize_commas(v):
    """인도식 콤마 (X,XX,XXX) → 서양식 (XXX,XXX). 모든 숫자 chunk 의 콤마 정리.
    e.g. '1,13,643' → '113,643', '₹1,49,999' → '₹149,999', '0.5 W' 그대로."""
    if v is None:
        return None
    s = str(v)
    def _repl(m):
        chunk = m.group()
        digits = chunk.replace(',', '')
        if not digits.isdigit():
            return chunk
        return f'{int(digits):,}'
    return _NUM_CHUNK_RE.sub(_repl, s)


def parse_price_value(v):
    """'₹1,49,999' → '₹149,999'. ₹ prefix 보존, 인도식 → 서양식 콤마만 정리."""
    if not v:
        return None
    s = str(v).strip()
    s = westernize_commas(s)
    return s if s else None


_AMZN_RUPEE_PRICE_RE = re.compile(r'₹\s*\d[\d,]*(?:\.\d+)?')
_AMZN_INTEGER_PATTERN = r'(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+|[0-9]{1,2}(?:,[0-9]{2})*,[0-9]{3})'
_AMZN_AMOUNT_RE = re.compile(r'₹?\s*' + _AMZN_INTEGER_PATTERN + r'(?:\.[0-9]{1,2})?')
_AMZN_WHOLE_RE = re.compile(_AMZN_INTEGER_PATTERN)


_AMZN_PRICE_SENTINELS = (
    'Currently unavailable',
    'No featured offers',
    'See price in cart',
    'Temporarily out of stock',
    'Price higher than typical',
)


def parse_amzn_apex_price(v):
    """Amazon final_sku_price 추출. 두 케이스 처리:
      1) apex-pricetopay-accessibility-label text 또는 a-offscreen ₹가격 → ₹가격만 추출.
         '₹11,990.00 with 52 percent savings' → '₹11,990'
         '₹13,999.00' → '₹13,999'
         '₹24,999' → '₹24,999'
         [\\d,]+ 가 . 만나면 멈춰 .00 fraction 자동 strip.
      2) 재고/가격 부재 sentinel → 원본 그대로 pass-through.
         'Currently unavailable.' / 'No featured offers available' /
         'See price in cart' / 'Temporarily out of stock' /
         'Price higher than typical'
    """
    if not v:
        return None
    s = str(v).strip()
    if not s:
        return None
    m = _AMZN_RUPEE_PRICE_RE.search(s)
    if m:
        price = re.sub(r'₹\s+', '₹', m.group(0))
        if price.endswith('.00'):
            price = price[:-3]
        return price
    if any(sentinel in s for sentinel in _AMZN_PRICE_SENTINELS):
        return s
    return None


def is_amzn_price_amount(value) -> bool:
    return value is not None and bool(_AMZN_AMOUNT_RE.fullmatch(str(value).strip()))


def malformed_amzn_price(value) -> bool:
    """Detect malformed amounts without treating availability messages as prices."""
    text = str(value).strip() if value is not None else ''
    if not text or any(sentinel in text for sentinel in _AMZN_PRICE_SENTINELS):
        return False
    looks_numeric = '₹' in text or bool(re.fullmatch(r'[0-9,.\s]+', text))
    return looks_numeric and not is_amzn_price_amount(text)


def parse_amzn_bsr_price(value, whole=None, fraction=None):
    """Return (price, invalid). Recover only from a matched price's DOM parts."""
    text = str(value).strip() if value is not None else ''
    if not text:
        return None, False
    if is_amzn_price_amount(text):
        text = re.sub(r'^₹\s+', '₹', text)
        return (text[:-3] if text.endswith('.00') else text), False
    if any(sentinel in text for sentinel in _AMZN_PRICE_SENTINELS):
        return text, False
    whole = str(whole).strip() if whole is not None else ''
    fraction = str(fraction).strip() if fraction is not None else ''
    if _AMZN_WHOLE_RE.fullmatch(whole) and re.fullmatch(r'[0-9]{2}', fraction):
        suffix = '' if fraction == '00' else '.' + fraction
        return '₹' + whole + suffix, False
    return None, True


_AMZN_DISCOUNT_TYPE_EXACT = {
    'limited time offer': 'Limited Time Offer',
    'hot deal': 'Hot deal',
    'limited time deal': 'Limited time deal',
}
_AMZN_ENDS_IN_RE = re.compile(r'^ends in(?:\s+(.+))?$', re.I)


def parse_amzn_discount_type(v):
    """Amazon deal label whitelist.

    Preserve the three supported fixed labels and dynamic ``Ends in ...``
    timers. Coupon/accessibility text and every other promotion are rejected.
    """
    if not v:
        return None
    s = re.sub(r'\s+', ' ', str(v)).strip()
    if not s:
        return None
    exact = _AMZN_DISCOUNT_TYPE_EXACT.get(s.casefold())
    if exact:
        return exact
    match = _AMZN_ENDS_IN_RE.fullmatch(s)
    if not match:
        return None
    timer = (match.group(1) or '').strip()
    return f'Ends in {timer}' if timer else 'Ends in'


_MODEL_YEAR_4DIGIT_RE = re.compile(r'\b(\d{4})\b')


def parse_model_year(v):
    """Amazon model_year 추출 후처리.
      'Model Year 2024' → '2024'
      '2022/2023' (연도 범위) → '2023' (큰 연도)
      '2022 / 2023' / '2022/abc' → '2023' / '2022'
      '': None
    """
    if not v:
        return None
    s = str(v).strip()
    if not s:
        return None
    # '/' separator 우선 (연도 범위 패턴) — 4자리 valid 값들 중 최대
    if '/' in s:
        years = [
            int(p.strip()) for p in s.split('/')
            if p.strip().isdigit() and len(p.strip()) == 4
        ]
        if years:
            return str(max(years))
    # 첫 4자리 연도 fallback
    m = _MODEL_YEAR_4DIGIT_RE.search(s)
    if m:
        return m.group(1)
    return None


_RATINGS_RE = re.compile(r'(\d[\d,]*)\s*(?:global\s+)?[Rr]atings?\b')
_COUNT_ABBREVIATION_RE = re.compile(
    r'(?<!\w)\d+(?:\.\d+)?\s*'
    r'(?:k|m|b|l|lac|lakh|cr|crore|thousand|million|billion)\b',
    re.I,
)


def has_abbreviated_count(v) -> bool:
    """'31K', '1.1L'처럼 단위로 축약된 count인지 확인한다."""
    if v is None:
        return False
    return bool(_COUNT_ABBREVIATION_RE.search(str(v)))


def parse_exact_count_int(v):
    """정확한 정수 count만 int로 변환한다. K/L/M/Cr 축약값은 거부한다."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v if v >= 0 else None
    if isinstance(v, float):
        return int(v) if v >= 0 and v.is_integer() else None

    s = str(v).strip()
    if not s or has_abbreviated_count(s):
        return None
    s = re.sub(r'^[\(\[\|]+|[\)\]\|]+$', '', s).strip()
    s = re.sub(r'\s*(?:global\s+)?ratings?\s*$', '', s, flags=re.I).strip()
    raw = s.replace(',', '')
    return int(raw) if raw.isdigit() else None


def best_exact_count_text(*values):
    """여러 정확한 count 중 최댓값을 서양식 천 단위 문자열로 반환한다."""
    parsed = [parse_exact_count_int(value) for value in values]
    parsed = [value for value in parsed if value is not None]
    return f'{max(parsed):,}' if parsed else None


def parse_count_of_ratings(v):
    """'(6,743)' / '1,09,687' / '39,132 global ratings' → '6,743' / '109,687' / '39,132'.
    양 옆 paren/bracket/pipe + 'ratings'/'global ratings' 제거 + 인도식 → 서양식 (orchestrator 가 int 변환)."""
    if not v:
        return None
    s = str(v).strip()
    s = re.sub(r'^[\(\[\|]+|[\)\]\|]+$', '', s).strip()
    m = _RATINGS_RE.search(s)
    if m:
        return westernize_commas(m.group(1))
    s = re.sub(r'\s*(?:global\s+)?ratings?\s*$', '', s, flags=re.I).strip()
    s = westernize_commas(s)
    return s if s else None


_REVIEWS_RE = re.compile(r'(\d[\d,]*)\s*[Rr]eviews?\b')


def parse_count_of_reviews(v):
    """'9,687 ratings and 561 reviews' / '561 Reviews' / '561' → '561'.
    'reviews' 앞 숫자(콤마 포함) 추출 + 인도식 → 서양식 (orchestrator 가 int 변환)."""
    if not v:
        return None
    s = str(v).strip()
    m = _REVIEWS_RE.search(s)
    if m:
        return westernize_commas(m.group(1))
    # 'reviews' 단어가 없으면 단독 숫자로 간주
    m2 = re.match(r'^[\(\[\|]*\s*(\d[\d,]*)\s*[\)\]\|]*$', s)
    return westernize_commas(m2.group(1)) if m2 else None


_SAVINGS_OFF_RE = re.compile(r'\s*off\s*$', re.I)
_SAVINGS_ZERO_RE = re.compile(r'^0+(?:\.0+)?\s*%$')


def parse_savings(v):
    """'20% off' / '37 % off' / '20%' → '20%'. trailing 'off' 제거 + 공백 정리.
    '0%' / '0 %' / '0.0%' → None — page 미노출 (EMI/coupon false positive).
    """
    if not v:
        return None
    s = _SAVINGS_OFF_RE.sub('', str(v).strip()).strip()
    if not s:
        return None
    # 0% 형태 drop (EMI '0% interest' 같은 false positive 제거)
    if _SAVINGS_ZERO_RE.match(s.replace(' ', '')):
        return None
    return s


_AMZN_SAVINGS_PERCENT_RE = re.compile(r'-?([0-9]+(?:\.[0-9]+)?)%')


def parse_amzn_savings_percentage(v):
    """Normalize the displayed Amazon detail discount, e.g. -36% to 36%."""
    if v is None:
        return None
    match = _AMZN_SAVINGS_PERCENT_RE.fullmatch(str(v).strip())
    return f'{match.group(1)}%' if match else None


def parse_sku_assurance(v):
    """'Fulfilled' → 'Amazon Fulfilled'. 이미 'Amazon ' prefix 있으면 그대로 (idempotent)."""
    if not v:
        return None
    s = str(v).strip()
    if not s:
        return None
    if s.lower().startswith('amazon'):
        return s
    return f'Amazon {s}'


_HHP_STORAGE_RE = re.compile(r'(\d+\s*[GT]B)\s*ROM', re.I)


def parse_hhp_storage(v):
    """'4 GB RAM | 64 GB ROM' → '64 GB'. ROM 앞 숫자+단위만."""
    if not v:
        return None
    m = _HHP_STORAGE_RE.search(str(v))
    return m.group(1).replace(' ', ' ').strip() if m else None


_LDY_CAPACITY_RE = re.compile(
    r'(\d+(?:\.\d+)?)\s*(kg|kilograms?|l(?:itres?|iters?)?)\b',
    re.I,
)


def parse_ldy_capacity(v):
    """세탁기 capacity 정규화.
      kg 계열 ('7.5 Kilograms' / '7.5 Kg' / '8kg' / '8 kg') → '7.5 kg' / '8 kg'
      L  계열 ('16 litres' / '16 liters' / '16 L' / '16 l')   → '16 L'
    숫자+단위 통일 (kg=소문자, L=대문자, 공백 1개).
    """
    if not v:
        return None
    m = _LDY_CAPACITY_RE.search(str(v))
    if not m:
        return None
    num = m.group(1)
    unit_token = m.group(2).lower()
    unit = 'kg' if unit_token.startswith('k') else 'L'
    return f'{num} {unit}'


def parse_delivery(v):
    """multi-line whitespace 정리: 'Delivery\\nby 4 May, Mon' → 'Delivery by 4 May, Mon'"""
    if not v:
        return None
    s = re.sub(r'\s+', ' ', str(v)).strip()
    return s or None


_DETAILS_TAIL_RE = re.compile(r'\s*Details\.?\s*$', re.I)


def parse_delivery_availability(v):
    """'FREE' 시작 검수 + 끝 'Details' 제거.
    'FREE delivery Monday, 11 May. Order within 4 hrs 42 mins. Details' → 'FREE delivery Monday, 11 May. Order within 4 hrs 42 mins.'
    'This item cannot be shipped...' (FREE 시작 X) → None."""
    if not v:
        return None
    s = re.sub(r'\s+', ' ', str(v)).strip()
    if not s.startswith('FREE'):
        return None
    s = _DETAILS_TAIL_RE.sub('', s).strip()
    return s if s else None


def parse_fastest_delivery(v):
    """앞 'Or ' 제거 + 끝 'Details' 제거.
    'Or fastest delivery Today 4 pm - 8 pm. Order within 1 hr 35 mins. Details' → 'fastest delivery Today 4 pm - 8 pm. Order within 1 hr 35 mins.'"""
    if not v:
        return None
    s = re.sub(r'\s+', ' ', str(v)).strip()
    if s[:3].lower() == 'or ':
        s = s[3:].strip()
    s = _DETAILS_TAIL_RE.sub('', s).strip()
    return s if s else None


_TRADE_UPTO_RE = re.compile(r'Up to (?!₹)(\d)')


def parse_trade_in(v):
    """'With Exchange\\nUp to    16,100.00 off' → 'With Exchange Up to ₹16,100.00 off'.
    multi whitespace 정리 + 'Up to ' 뒤 숫자 앞에 ₹ 삽입 (selenium .text 가 hidden ₹ span 누락)."""
    if not v:
        return None
    s = re.sub(r'\s+', ' ', str(v)).strip()
    s = _TRADE_UPTO_RE.sub(r'Up to ₹\1', s)
    return s if s else None


def _clean_review_text(value) -> str | None:
    if value is None:
        return None
    text = re.sub(r'\s+', ' ', str(value)).strip()
    return text or None


def format_review_content(parts) -> str | None:
    """[review_text, ...] → 'review1 - X ||| review2 - Y ||| ...'"""
    if not parts:
        return None
    cleaned = [_clean_review_text(t) for t in parts]
    cleaned = [t for t in cleaned if t]
    if not cleaned:
        return None
    return REVIEW_SEP.join(REVIEW_PREFIX_FMT.format(n=i + 1, text=t)
                           for i, t in enumerate(cleaned))


def format_similar_names(parts) -> str | None:
    """[name, ...] → 'A, B, C'"""
    if not parts:
        return None
    return SIMILAR_SEP.join(parts)


_NUM_ONLY_RE = re.compile(r'\s*\d[\d,]*\s*')

# REF 전용 — anonCarousel 의 cross-category 누설 (washing/AC/phone) + ₹ price label drop.
# 메모: feedback_domain_branching_pattern.md (HHP 등 검증된 도메인 path 1 byte 도 안 건드림).
_REF_PRICE_NOISE_RE = re.compile(r'^[\s]*[₹$]|^\d+\s*offers?\s+from\s+[₹$]', re.IGNORECASE)
_REF_REQUIRED_KEYWORD_RE = re.compile(r'refrigerator|\bfridge\b(?!\s+magnet)|freezer|\b\d+\s*l\b|\blitre', re.IGNORECASE)

# LDY 전용 — anonCarousel cross-category 누설 (Refrigerator/AC/TV/Garbage Bags/Mixer 등).
_LDY_REQUIRED_KEYWORD_RE = re.compile(
    r'washing\s*machine|washer|top\s*load|front\s*load|pulsator|aqua|fully\s*automatic|semi[\s-]*automatic',
    re.IGNORECASE)


# LDY 전용 — Function Type / Loading Type raw 값에서 'Top Load' / 'Front Load' 만 추출.
# 끝에 매칭 안 되면 None (e.g. 'Washer only' → None).
_LDY_LOADING_TAIL_RE = re.compile(r'\b(top|front)\s+load\s*$', re.IGNORECASE)


def parse_ldy_loading_type(v):
    """'Fully Automatic Top Load' → 'Top Load' / 'Semi Automatic Front Load' → 'Front Load' /
    'Washer only' → None. 대소문자 무관, 끝 매칭만."""
    if not v:
        return None
    s = re.sub(r'\s+', ' ', str(v).strip())
    m = _LDY_LOADING_TAIL_RE.search(s)
    if not m:
        return None
    return f"{m.group(1).capitalize()} Load"


def filter_similar_noise(parts):
    """retailer_sku_name_similar list 에서 단독 숫자 token (review count "164" 등) 제거.
    제품명 안의 숫자 ("8GB", "5G") 는 fullmatch 안 되므로 보존.
    HHP / TV / LDY default — 도메인 분기 없음."""
    if not parts:
        return parts
    return [p for p in parts if p and not _NUM_ONLY_RE.fullmatch(str(p))]


def filter_similar_noise_ref(parts):
    """REF 전용 — base filter + ₹ price label drop + refrigerator keyword 필수 (cross-category 차단).

    legit REF 제품명: 'Refrigerator' / 'Fridge' / 'Freezer' 또는 'XXX L' / 'Litre' 용량 표시 포함.
    noise: '1 offer from ₹...', '₹38,490.00' (price label), 'Panasonic 1.5 Ton ... AC' / 'Haier 6 kg ... Washing Machine' (cross-category).
    HHP / TV / LDY 는 이 함수 호출 안 함 — filter_similar_noise (기본) 그대로."""
    if not parts:
        return parts
    base = filter_similar_noise(parts)
    out = []
    for p in base:
        s = str(p).strip()
        if not s:
            continue
        if _REF_PRICE_NOISE_RE.search(s):
            continue
        if not _REF_REQUIRED_KEYWORD_RE.search(s):
            continue
        out.append(s)
    return out


def filter_similar_noise_ldy(parts):
    """LDY 전용 — base filter + ₹ price label drop + washing machine keyword 필수 (cross-category 차단).

    legit LDY 제품명: 'Washing Machine' / 'Washer' / 'Top Load' / 'Front Load' / 'Pulsator' / 'Aqua' / 'Semi/Fully Automatic' 중 1개 이상 포함.
    noise: '1 offer from ₹...', '₹X' (price label), 'Whirlpool 184 L Refrigerator' / 'VW 80 cm TV' / 'Panasonic AC' / 'Garbage Bags' / 'Mixer Grinder' (cross-category).
    HHP / TV / REF 는 이 함수 호출 안 함 — 검증된 도메인 path 1 byte 도 안 건드림.
    메모: feedback_domain_branching_pattern.md."""
    if not parts:
        return parts
    base = filter_similar_noise(parts)
    out = []
    for p in base:
        s = str(p).strip()
        if not s:
            continue
        if _REF_PRICE_NOISE_RE.search(s):  # 가격 label drop — REF 와 동일 패턴 재사용
            continue
        if not _LDY_REQUIRED_KEYWORD_RE.search(s):
            continue
        out.append(s)
    return out


def count_review_cards(v) -> int:
    """'review1 - X ||| review2 - Y' 같은 포맷에서 카드 수 카운트.
    단일/다중 모두 review{n} prefix 매칭으로 처리 (1개 케이스 누락 방지).
    """
    if v is None or v == '':
        return 0
    return len(re.findall(r'\breview\d+\s-\s', str(v)))


def count_similar_names(v) -> int:
    if v is None or v == '':
        return 0
    return str(v).count(SIMILAR_SEP) + 1


def warn_price_logic(logger, rec: dict) -> None:
    """final_sku_price > original_sku_price 면 warning. 논리적으로 불가능."""
    fp = rec.get('final_sku_price')
    op = rec.get('original_sku_price')
    fpv = parse_price(fp)
    opv = parse_price(op)
    if fpv is not None and opv is not None and fpv > opv:
        logger.warning(
            'price logic violation: final=%s (%.2f) > original=%s (%.2f) | url=%s',
            fp, fpv, op, opv, rec.get('source_url'))


_DEFAULT_EXCLUDE = {
    'account_name', 'product', 'stage', 'company', 'division',
    'source_url', 'batch_id', 'crawl_datetime', 'page_no',
    'main_rank', 'bsr_rank',  # head 에 별도 표기 — 중복 방지
}


def log_record_summary(logger, rec: dict, exclude=None) -> None:
    """한 record 의 추출된 값 요약 1줄. "수집대상 스키마 : 수집된 값" 형식.
    - main_rank / bsr_rank: head 에 표기 (parts 에서 중복 제거)
    - detailed_review_content → detailed_review_content_card : {n}
    - retailer_sku_name_similar → 카운트 표기
    - None / 빈 문자열 필드는 출력 X (로그 노이즈 감소)
    """
    skip = set(exclude) if exclude is not None else _DEFAULT_EXCLUDE
    rank_parts = []
    for k in ('main_rank', 'bsr_rank'):
        if k in rec and rec[k] is not None:
            rank_parts.append(f"{k} : {rec[k]}")
    parts = []
    for k, v in rec.items():
        if k in skip:
            continue
        if v is None or v == '':
            continue
        if k == 'detailed_review_content':
            n = count_review_cards(v)
            if n:
                parts.append(f'detailed_review_content_card : {n}')
        elif k == 'retailer_sku_name_similar':
            n = count_similar_names(v)
            if n:
                parts.append(f'retailer_sku_name_similar_count : {n}')
        else:
            parts.append(f"{k} : {_truncate(v, 50)}")
    head = ' '.join(rank_parts) + ' | ' if rank_parts else ''
    logger.info('record: %s%s', head, ' | '.join(parts) if parts else '(no fields)')
