"""Black Friday badge detection for Amazon India TV, REF and LDY."""

BLACK_FRIDAY_DEAL = "Black Friday Deal"
# Keep the TV field for existing JSONL files and consumers.
TV_BLACK_FRIDAY_FIELD = "_tv_black_friday_deal"
BLACK_FRIDAY_FIELDS = {
    "tv": TV_BLACK_FRIDAY_FIELD,
    "ref": "_amzn_black_friday_deal",
    "ldy": "_amzn_black_friday_deal",
}

_VISIBLE_BLACK_FRIDAY_JS = r"""
const isBlackFridayBadge = node => {
    const label = (node.innerText || "").replace(/\s+/g, " ").trim().toLowerCase();
    if (label !== "black friday deal" || !node.getClientRects().length) return false;
    for (let element = node; element; element = element.parentElement) {
        const style = getComputedStyle(element);
        if (style.visibility !== "visible" || Number(style.opacity) === 0) return false;
    }
    return true;
};
"""

LISTING_BLACK_FRIDAY_JS = _VISIBLE_BLACK_FRIDAY_JS + r"""
const positions = new Map(arguments[0].map((card, index) => [card, index + 1]));
const matches = new Set();
for (const badge of document.querySelectorAll('[id^="DEAL_"][id$="-label"]')) {
    const card = badge.closest('[data-component-type="s-search-result"][data-asin]');
    if (!positions.has(card) || badge.id !== 'DEAL_' + card.dataset.asin + '-label') continue;
    const labels = [...badge.querySelectorAll('.a-badge-text')];
    if ((labels.length ? labels : [badge]).some(isBlackFridayBadge)) {
        matches.add(positions.get(card));
    }
}
return [...matches];
"""

DETAIL_BLACK_FRIDAY_JS = _VISIBLE_BLACK_FRIDAY_JS + r"""
const feature = document.querySelector('#apex_desktop #dealBadge_feature_div')
    || document.getElementById('dealBadge_feature_div');
if (!feature) return false;
const labels = feature.querySelectorAll(
    '#dealBadgeSupportingText, #dealBadgeSupportingText span, .dealBadgeTextColor'
);
return [...labels].some(isBlackFridayBadge);
"""
