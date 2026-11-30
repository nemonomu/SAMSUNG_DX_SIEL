"""Select visible Black Friday badges for Amazon India TV."""

import re

from selenium.common.exceptions import WebDriverException
from selenium.webdriver.common.by import By

from siel_log import AMZN_BLACK_FRIDAY_DEAL


_BLACK_FRIDAY_TEXT = (
    'translate(normalize-space(.), "ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")'
    ' = "black friday deal"'
)
_DETAIL_BLACK_FRIDAY_XPATH = (
    '//*[@id="dealBadge_feature_div"]//*[@id="dealBadgeSupportingText"]'
    f'//span[{_BLACK_FRIDAY_TEXT}]'
)


def _visible_black_friday_deal(root, xpath):
    try:
        for element in root.find_elements(By.XPATH, xpath):
            if element.is_displayed() and (
                " ".join(element.text.split()).casefold() == AMZN_BLACK_FRIDAY_DEAL.casefold()
            ):
                return AMZN_BLACK_FRIDAY_DEAL
    except WebDriverException:
        return None
    return None


def listing_black_friday_deal(card, asin):
    if not asin or not re.fullmatch(r"[A-Z0-9]{10}", asin):
        return None
    xpath = f'.//*[@id="DEAL_{asin}-label"]//span[{_BLACK_FRIDAY_TEXT}]'
    return _visible_black_friday_deal(card, xpath)


def detail_black_friday_deal(driver):
    return _visible_black_friday_deal(driver, _DETAIL_BLACK_FRIDAY_XPATH)
