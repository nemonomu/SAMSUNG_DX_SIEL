"""Fail closed on HTTP redirects and unverified Flipkart product responses."""
from __future__ import annotations

import json
import os
import ssl
import urllib.error
import urllib.request


class UnsafeDetailError(ValueError):
    """The response cannot safely be attributed to the requested product."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def request_without_redirect(url, headers, body=None, timeout=None):
    payload = None if body is None else json.dumps(body, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
    request = urllib.request.Request(url, data=payload, headers=headers, method='GET' if body is None else 'POST')
    handlers = [NoRedirect()]
    if os.environ.get('FPKT_API_INSECURE_SSL', '').lower() in ('1', 'true', 'yes', 'y'):
        handlers.append(urllib.request.HTTPSHandler(context=ssl._create_unverified_context()))
    opener = urllib.request.build_opener(*handlers)
    try:
        with opener.open(request, timeout=timeout or int(os.environ.get('FPKT_API_TIMEOUT', '60'))) as response:
            if 300 <= response.status < 400 or response.geturl() != url:
                raise UnsafeDetailError('HTTP redirect blocked')
            return response.read().decode('utf-8', errors='replace')
    except urllib.error.HTTPError as exc:
        if 300 <= exc.code < 400:
            raise UnsafeDetailError(f'HTTP redirect blocked: status={exc.code}') from exc
        raise


def fetch_json_no_redirect(url, headers, body):
    data = json.loads(request_without_redirect(url, headers, body))
    if not isinstance(data, dict):
        raise UnsafeDetailError('API response is not an object')
    return data


def verify_api_product(response, expected_pid):
    root = response.get('RESPONSE') if isinstance(response, dict) else None
    page = root.get('pageData') if isinstance(root, dict) else None
    context = page.get('pageContext') if isinstance(page, dict) else None
    for node in (root, page, context):
        if not isinstance(node, dict):
            continue
        for key in ('redirect', 'redirectUrl', 'redirectURL', 'redirectTo', 'redirected', 'redirect_url'):
            value = node.get(key)
            if value not in (None, '', False, 0, 'false', 'False'):
                raise UnsafeDetailError(f'API redirect indication: {key}')
    value = context.get('productId') if isinstance(context, dict) else None
    actual = str(value).strip() if value is not None else ''
    if not expected_pid or not actual or actual != expected_pid:
        raise UnsafeDetailError(f'product identity missing or mismatched: expected={expected_pid or "missing"} actual={actual or "missing"}')
    return actual


def verify_html_product(ld, expected_pid):
    actual = str(ld.get('sku') or '').strip() if isinstance(ld, dict) else ''
    if not expected_pid or not actual or actual != expected_pid:
        raise UnsafeDetailError(f'HTML product identity missing or mismatched: expected={expected_pid or "missing"} actual={actual or "missing"}')
    return actual


_DETAIL_WIDGETS = {
    'ATLAS_PRODUCT_TITLE', 'ATLAS_RATING_INLINE_SLIDER_WITHOUT_SPOTLIGHT',
    'ATLAS_PRODUCT_PRICING_SUMMARY_WITH_EMI', 'ATLAS_RICH_PRODUCT_DETAILS_VERTICAL_LIST',
    'ATLAS_DELIVERY', 'ATLAS_DELIVERY_V2', 'ATLAS_PRODUCT_HIGHLIGHTS',
    'ATLAS_MULTIMEDIA_INLINE_SLIDER_WITHOUT_SPOTLIGHT',
    'ATLAS_MULTIMEDIA_INLINE_SLIDER_WITH_THREE_D',
    'ATLAS_RICH_PRODUCT_DETAILS_SQUARED_HORIZONTAL_LIST',
}
_REVIEW_WIDGETS = {'ATLAS_ASPECT_REVIEWS'}


def _path(root, *keys):
    for key in keys:
        if not isinstance(root, dict):
            return None
        root = root.get(key)
    return root


def _scalar(value):
    return value if isinstance(value, (str, int, float, bool)) else None


def _project_detail(widget):
    """Project only field paths inspected in actual target product responses."""
    data = _path(widget, 'data', 'dlsData')
    name = widget.get('widgetName')
    if name == 'ATLAS_PRODUCT_TITLE':
        value = _scalar(_path(data, 'customEllipsisData_0', 'value', 'prependingText'))
        fields = {'customEllipsisData_0': {'value': {'prependingText': value}}} if isinstance(value, str) else {}
    elif name in ('ATLAS_RATING_INLINE_SLIDER_WITHOUT_SPOTLIGHT',
                  'ATLAS_MULTIMEDIA_INLINE_SLIDER_WITHOUT_SPOTLIGHT',
                  'ATLAS_MULTIMEDIA_INLINE_SLIDER_WITH_THREE_D'):
        if name != 'ATLAS_RATING_INLINE_SLIDER_WITHOUT_SPOTLIGHT':
            data = _path(data, 'default_fk_pp_multimedia_rating_2', 'value')
        value = _path(data, 'ratingData_0', 'value')
        fields = {'ratingData_0': {'value': {
            'rating': _scalar(_path(value, 'rating')),
            'reviewText': _scalar(_path(value, 'reviewText'))}}} if isinstance(value, dict) else {}
    elif name == 'ATLAS_PRODUCT_PRICING_SUMMARY_WITH_EMI':
        price = _path(data, 'price_description_1', 'value')
        labels = {}
        for label in ('label_0', 'label_2'):
            states = {}
            for state in ('UNLOCKED', 'LOCKED'):
                text = _scalar(_path(price, label, 'value', state, 'value', 'text'))
                if isinstance(text, str):
                    states[state] = {'value': {'text': text}}
            if states:
                labels[label] = {'value': states}
        price_states = labels.get('label_2', {}).get('value', {})
        amounts = {state['value']['text'].strip() for state in price_states.values()}
        if len(amounts) > 1:
            return {'dlsData': {}}
        original = _scalar(_path(price, 'label_1', 'value', 'text'))
        if isinstance(original, str):
            labels['label_1'] = {'value': {'text': original}}
        fields = {'price_description_1': {'value': labels}} if labels else {}
    elif name == 'ATLAS_RICH_PRODUCT_DETAILS_VERTICAL_LIST':
        groups = _path(data, 'rpd_tab_showcase_vertical_list_0', 'value',
                       'rpd_specifications_grid_layout_1', 'value', 'gridData_0', 'value')
        allowed = {'model name', 'display size', 'launch year', 'power consumption',
                   'annual energy consumption', 'energy consumption'}
        specs = []
        for group in groups if isinstance(groups, list) else []:
            entries = _path(group, 'value', 'rpd_grid_0', 'value', 'gridData_0', 'value')
            for entry in entries if isinstance(entries, list) else []:
                item = _path(entry, 'value')
                label = _path(item, 'label_0', 'value', 'text')
                if not isinstance(label, str) or label.strip().lower().rstrip(':') not in allowed:
                    continue
                projected = {'label_0': {'value': {'text': label}}}
                for key in ('label_1', 'label_2'):
                    value = _path(item, key, 'value', 'text')
                    if isinstance(value, list) and all(isinstance(part, str) for part in value):
                        value = ' '.join(part.strip() for part in value if part.strip()) or None
                    if isinstance(value, str):
                        projected[key] = {'value': {'text': value}}
                if len(projected) > 1:
                    specs.append(projected)
        fields = {'verified_specifications': specs}
    elif name in ('ATLAS_DELIVERY', 'ATLAS_DELIVERY_V2'):
        not_deliverable = _path(data, 'default_fk_pp_delivery_widget_delivery_not_delivery_0',
                                'value', 'label_0', 'value', 'text')
        if name == 'ATLAS_DELIVERY':
            callout = _path(data, 'default_fk_pp_delivery_widget_delivery_callout_new_0', 'value')
            label = _path(callout, 'label_2', 'value', 'text')
            date = _path(callout, 'label_7', 'value', 'text')
            timed_offer = _path(callout, 'timerData_1', 'value', 'endTime')
        else:
            callout = _path(data, 'pp_delivery_widget_delivery_callout_v2_0', 'value')
            label = _path(callout, 'label_0', 'value', 'text')
            date = _path(callout, 'label_8', 'value', 'text')
            timed_offer = None
        if (isinstance(not_deliverable, str) and not_deliverable.strip()
                and (date is None or (isinstance(date, str) and not date.strip()))):
            fields = {'verified_delivery': {'label_0': {'value': {'text': not_deliverable}}}}
            decision = 'unavailable'
        # This layout includes the default message even for offers without a countdown.
        elif ((not not_deliverable or (name == 'ATLAS_DELIVERY'
                                       and not_deliverable == 'Not deliverable at your location'))
                and isinstance(label, str) and isinstance(date, str)
                and label.strip().lower() in ('delivery', 'delivery by')):
            fields = {'verified_delivery': {'label_0': {'value': {'text': label}},
                                             'label_8': {'value': {'text': date}}}}
            decision = 'date_candidate'
        else:
            fields = {}
            decision = 'conflicting_message' if not_deliverable else 'missing_or_invalid_callout'
        print(f"[delivery] pid={widget['tracking']['productId']!a} widget={name} "
              f"date={date!a} timer={timed_offer is not None} decision={decision}")
    else:
        fields = {}
    return {'dlsData': fields}


def _project_review(widget):
    """Keep only observed review-card fields; never recursively search foreign nodes."""
    entries = _path(widget, 'data', 'dlsData', 'gridData_0', 'value')
    if not isinstance(entries, list):
        return {'dlsData': {'gridData_0': {'value': []}}}
    allowed = {
        'customEllipsisData_0': ('prependingText',), 'RatingStarsData_0': ('rating',),
        'label_13': ('text',), 'label_14': ('text',), 'label_16': ('text',),
        'label_19': ('text',), 'label_20': ('text',),
        'likeDislikeData_0': ('reviewId', 'upvoteCount'),
    }
    cards = []
    for entry in entries:
        card = _path(entry, 'value')
        if not isinstance(card, dict):
            continue
        projected = {}
        for key, keys in allowed.items():
            data = _path(card, key, 'value')
            if isinstance(data, dict):
                projected[key] = {'value': {k: _scalar(data.get(k)) for k in keys}}
        cards.append({'value': projected})
    return {'dlsData': {'gridData_0': {'value': cards}}}


def _verified_slots(response, expected_pid, allowed, *, project_detail=True):
    root = response.get('RESPONSE') if isinstance(response, dict) else None
    if not isinstance(root, dict) or not expected_pid:
        raise UnsafeDetailError('missing response or requested item')
    accepted = []
    for slot in root.get('slots') or []:
        widget = slot.get('widget') if isinstance(slot, dict) else None
        if (not isinstance(widget, dict) or widget.get('type') != 'ATLAS_WIDGET'
                or widget.get('widgetName') not in allowed):
            continue
        tracking = widget.get('tracking') or {}
        if not isinstance(tracking, dict) or str(tracking.get('productId') or '') != expected_pid:
            continue
        referenced = set()
        def inspect(node):
            if isinstance(node, dict):
                for key, value in node.items():
                    if key in ('productId', 'product_id', 'fsn') and isinstance(value, (str, int)) and str(value).strip():
                        referenced.add(str(value).strip())
                    if key in ('parentProduct', 'productInfo') and isinstance(value, dict):
                        nested = value.get('value')
                        if isinstance(nested, dict):
                            identity = nested.get('id') or nested.get('productId')
                            if identity not in (None, ''):
                                referenced.add(str(identity).strip())
                    if isinstance(value, (dict, list)):
                        inspect(value)
            elif isinstance(node, list):
                for child in node:
                    inspect(child)
        inspect(widget.get('data') or {})
        if referenced - {expected_pid}:
            continue
        projected = (_project_review(widget) if allowed is _REVIEW_WIDGETS else
                     _project_detail(widget) if project_detail else widget.get('data') or {})
        accepted.append({'widget': {'type': 'ATLAS_WIDGET',
                                    'widgetName': widget['widgetName'],
                                    'viewType': (widget.get('viewType') or ('pp_pricing_price_summary' if
                                                 widget['widgetName'] == 'ATLAS_PRODUCT_PRICING_SUMMARY_WITH_EMI' else '')),
                                    'data': projected}})
    if not accepted:
        raise UnsafeDetailError('no product-bound supported response slots')
    if allowed is _DETAIL_WIDGETS and project_detail:
        frequencies = {}
        for slot in accepted:
            kind = slot['widget']['widgetName']
            frequencies[kind] = frequencies.get(kind, 0) + 1
        accepted = [slot for slot in accepted if frequencies[slot['widget']['widgetName']] == 1]
        if not accepted:
            raise UnsafeDetailError('ambiguous duplicate detail slots')
    # Never let generic parsers scan unvalidated page metadata.
    return {'RESPONSE': {'pageData': {'pageContext': {'productId': expected_pid}}, 'slots': accepted}}


def target_detail_response(response, expected_pid, product='tv'):
    verify_api_product(response, expected_pid)
    return _verified_slots(response, expected_pid, _DETAIL_WIDGETS, project_detail=product.lower() == 'tv')


def target_review_response(response, expected_pid):
    root = response.get('RESPONSE') if isinstance(response, dict) else None
    page = root.get('pageData') if isinstance(root, dict) else None
    context = page.get('pageContext') if isinstance(page, dict) else None
    for node in (root, page, context):
        if isinstance(node, dict):
            for key in ('redirect', 'redirectUrl', 'redirectURL', 'redirectTo', 'redirected', 'redirect_url'):
                if node.get(key) not in (None, '', False, 0, 'false', 'False'):
                    raise UnsafeDetailError(f'API redirect indication: {key}')
    item = context.get('productId') if isinstance(context, dict) else None
    if item not in (None, '') and str(item).strip() != expected_pid:
        raise UnsafeDetailError('review page product mismatch')
    return _verified_slots(response, expected_pid, _REVIEW_WIDGETS)
