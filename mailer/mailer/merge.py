"""Merge tags.

    {{FNAME}}                    value of the field
    {{FNAME|Gentile cliente}}    fallback when the field is empty
    {{FNAME:upper}}              filters: upper, lower, title, capitalize, trim
    {{FNAME:title|Amico}}        filter + fallback
    {{#if BENEFICIO}}…{{else}}…{{/if}}       block shown only when the field has a value
    {{#if LINGUA = it}}…{{/if}}             also =, != against a literal
    {{UNSUBSCRIBE_URL}}          personal unsubscribe link
    {{CAMPAIGN_NAME}}, {{TODAY}} system tags

Tag names are case-insensitive. In HTML bodies the inserted values are escaped.
"""
from __future__ import annotations

import html as _html
import re
from datetime import date

TAG_RE = re.compile(r"\{\{\s*([A-Za-z][A-Za-z0-9_]*)\s*(?::\s*([a-z]+)\s*)?(?:\|([^}]*))?\}\}")
IF_RE = re.compile(
    r"\{\{\s*#if\s+([A-Za-z][A-Za-z0-9_]*)\s*(?:(!=|=)\s*([^}]*?))?\s*\}\}(.*?)"
    r"(?:\{\{\s*else\s*\}\}(.*?))?\{\{\s*/if\s*\}\}",
    re.S | re.I,
)
FILTERS = {
    "upper": str.upper,
    "lower": str.lower,
    "title": str.title,
    "capitalize": lambda s: s[:1].upper() + s[1:],
    "trim": str.strip,
}
SYSTEM_TAGS = {"UNSUBSCRIBE_URL", "CAMPAIGN_NAME", "TODAY", "CONTACT_ID"}


def _lookup(values: dict, key: str) -> str:
    v = values.get(key.upper())
    return "" if v is None else str(v)


def render(template: str, values: dict, html: bool = False) -> str:
    """Render one template against a contact's values (keys upper-case)."""
    if not template:
        return ""

    def if_sub(m):
        key, op, lit, yes, no = m.group(1), m.group(2), m.group(3), m.group(4), m.group(5) or ""
        val = _lookup(values, key).strip()
        if op:
            hit = val.lower() == (lit or "").strip().strip('"').lower()
            cond = hit if op == "=" else not hit
        else:
            cond = bool(val)
        return yes if cond else no

    # resolve conditionals until none left (supports sequential, not nested)
    prev = None
    out = template
    while prev != out:
        prev, out = out, IF_RE.sub(if_sub, out)

    def tag_sub(m):
        key, flt, fallback = m.group(1), m.group(2), m.group(3)
        val = _lookup(values, key)
        if not val.strip() and fallback is not None:
            val = fallback
        if flt in FILTERS:
            val = FILTERS[flt](val)
        if html and key.upper() != "UNSUBSCRIBE_URL":
            val = _html.escape(val, quote=True)
        return val

    return TAG_RE.sub(tag_sub, out)


def tags_used(*templates: str) -> set[str]:
    found = set()
    for t in templates:
        if not t:
            continue
        found |= {m.group(1).upper() for m in TAG_RE.finditer(t)}
        found |= {m.group(1).upper() for m in IF_RE.finditer(t)}
    return found - {"ELSE"}  # {{else}} is part of {{#if}}, not a field


def unknown_tags(field_keys: set[str], *templates: str) -> list[str]:
    return sorted(tags_used(*templates) - set(field_keys) - SYSTEM_TAGS)


def system_values(campaign_name: str = "", unsubscribe_url: str = "", contact_id=None) -> dict:
    return {
        "CAMPAIGN_NAME": campaign_name,
        "UNSUBSCRIBE_URL": unsubscribe_url,
        "TODAY": date.today().isoformat(),
        "CONTACT_ID": "" if contact_id is None else str(contact_id),
    }


def html_to_text(html_body: str) -> str:
    """Rough plain-text version for providers that want both parts."""
    t = re.sub(r"(?is)<(script|style).*?</\1>", "", html_body or "")
    t = re.sub(r"(?i)<br\s*/?>", "\n", t)
    t = re.sub(r"(?i)</p\s*>|</div\s*>|</h[1-6]\s*>|</li\s*>", "\n\n", t)
    t = re.sub(r'(?is)<a\s[^>]*href="([^"]+)"[^>]*>(.*?)</a>', r"\2 (\1)", t)
    t = re.sub(r"<[^>]+>", "", t)
    t = _html.unescape(t)
    t = re.sub(r"[ \t]+", " ", t)
    return re.sub(r"\n{3,}", "\n\n", t).strip()
