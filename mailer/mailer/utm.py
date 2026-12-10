"""UTM parameters added to the links of a campaign, so web analytics (Google Analytics and
the like) can tell which campaign brought each visit and sale.

Each value is a template: it can use merge tags ({{CODICE}}), so codes already stored on
the contacts end up in the link. A contact field named UTM_SOURCE, UTM_MEDIUM,
UTM_CAMPAIGN, UTM_CONTENT or UTM_TERM, when filled in, wins over the campaign's value.
Links that already carry a utm_ parameter are left as they are.
"""
from __future__ import annotations

import html as _html
import json
import re
import unicodedata
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from . import merge

PARAMS = ("source", "medium", "campaign", "content", "term")
DEFAULT = {"enabled": True, "source": "newsletter", "medium": "email", "campaign": "", "content": "", "term": "",
           "domains": ""}
HREF_RE = re.compile(r'(<a\b[^>]*?\bhref\s*=\s*)(["\'])(.*?)\2', re.I | re.S)


def load(raw) -> dict:
    """A campaign's settings; an empty value (campaigns made before UTM existed) means off."""
    if isinstance(raw, dict):
        cfg = raw
    else:
        try:
            cfg = json.loads(raw or "{}")
        except ValueError:
            cfg = {}
    if not cfg:
        return {**DEFAULT, "enabled": False}
    return {**DEFAULT, **{k: cfg[k] for k in DEFAULT if k in cfg}}


def clean(raw) -> str:
    cfg = load(raw if raw not in (None, "") else DEFAULT)
    out = {"enabled": bool(cfg["enabled"])}
    for k in (*PARAMS, "domains"):
        out[k] = str(cfg.get(k) or "").strip()[:300]
    return json.dumps(out)


def templates(raw) -> list[str]:
    """The values that may hold merge tags (for the unknown-tag check)."""
    cfg = load(raw)
    return [cfg[k] for k in PARAMS] if cfg["enabled"] else []


def slug(text: str) -> str:
    t = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", t).strip("-")[:80]


def values_for(cfg: dict, merge_values: dict, campaign_name: str) -> dict:
    out = {}
    for p in PARAMS:
        own = str(merge_values.get(f"UTM_{p.upper()}") or "").strip()  # a code already on the contact
        v = own or merge.render(cfg.get(p, ""), merge_values).strip()
        if p == "campaign" and not v:
            v = slug(campaign_name)
        if v:
            out[f"utm_{p}"] = v
    return out


def _domains(cfg: dict) -> list[str]:
    return [d.strip().lower().lstrip(".").removeprefix("www.")
            for d in re.split(r"[\s,;]+", cfg.get("domains") or "") if d.strip()]


def tag_url(url: str, params: dict, domains: list[str]) -> str:
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        return url
    host = parts.hostname.lower()
    if domains and not any(host == d or host.endswith("." + d) for d in domains):
        return url
    query = parse_qsl(parts.query, keep_blank_values=True)
    if any(k.lower().startswith("utm_") for k, _ in query):
        return url  # already tagged by hand: keep it
    return urlunsplit(parts._replace(query=urlencode(query + list(params.items()))))


def apply(html: str, raw_cfg, merge_values: dict, campaign_name: str, skip: tuple[str, ...] = ()) -> str:
    cfg = load(raw_cfg)
    if not html or not cfg["enabled"]:
        return html
    params = values_for(cfg, merge_values, campaign_name)
    if not params:
        return html
    domains = _domains(cfg)

    def sub(m):
        url = _html.unescape(m.group(3)).strip()
        if any(url.startswith(s) for s in skip if s):
            return m.group(0)
        new = tag_url(url, params, domains)
        return m.group(0) if new == url else f"{m.group(1)}{m.group(2)}{_html.escape(new)}{m.group(2)}"

    return HREF_RE.sub(sub, html)
