"""Email provider adapters: Resend, Telnyx, MailSenpai (SMTP Senpai), any SMTP.

Request shapes follow each provider's docs (checked December 2026):
  Resend      POST https://api.resend.com/emails            from "Name <a@b>", to[], html, text
  Telnyx      POST https://api.telnyx.com/v2/email_messages from, from_name, to[], html_body, text_body
  MailSenpai  POST https://app.mailsenpai.com/relay/v1/send from, from_name, to, html, text
All three take "Authorization: Bearer <key>", custom headers and an Idempotency-Key.

Every adapter takes one Message and returns a Result. HTTP providers accept an
optional "body_template" in their config: a JSON request body with
placeholders ({{from_email}}, {{from_name}}, {{from}}, {{to}}, {{subject}},
{{html}}, {{text}}, {{reply_to}}, {{headers}}) so the request can be adapted
if a provider changes its API, without touching code.
"""
from __future__ import annotations

import json
import re
import smtplib
import ssl
import uuid
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import formataddr, make_msgid

import httpx

TIMEOUT = 30


@dataclass
class Message:
    to: str
    subject: str
    html: str
    text: str
    from_email: str
    from_name: str = ""
    reply_to: str = ""
    headers: dict = field(default_factory=dict)
    idempotency_key: str = ""


@dataclass
class Result:
    ok: bool
    message_id: str = ""
    error: str = ""
    retryable: bool = False
    skipped: bool = False      # provider held it (e.g. address on its suppression list)
    stop: bool = False         # account-level problem: pause the campaign


PROVIDER_TYPES = {
    "resend": {
        "label": "Resend",
        "docs": "https://resend.com/docs/api-reference/emails/send-email",
        "config": [
            {"key": "api_key", "label": "API key (re_…)", "secret": True, "required": True},
            {"key": "base_url", "label": "Endpoint", "default": "https://api.resend.com/emails"},
            {"key": "webhook_secret", "label": "Signing secret del webhook (whsec_…, opzionale: verifica gli eventi)", "secret": True, "advanced": True},
            {"key": "body_template", "label": "Corpo richiesta JSON personalizzato (avanzato, opzionale)", "multiline": True},
        ],
    },
    "telnyx": {
        "label": "Telnyx",
        "docs": "https://developers.telnyx.com/docs/messaging/email/send-email",
        "config": [
            {"key": "api_key", "label": "API key", "secret": True, "required": True},
            {"key": "base_url", "label": "Endpoint", "default": "https://api.telnyx.com/v2/email_messages"},
            {"key": "sandbox_mode", "label": "Modalità sandbox (si/no: valida senza consegnare)", "default": "no"},
            {"key": "body_template", "label": "Corpo richiesta JSON personalizzato (avanzato, opzionale)", "multiline": True},
        ],
    },
    "mailsenpai": {
        "label": "MailSenpai (SMTP Senpai API)",
        "docs": "https://en.mailsenpai.com/smtp-api/",
        "config": [
            {"key": "api_key", "label": "API key (msp_…)", "secret": True, "required": True},
            {"key": "base_url", "label": "Endpoint", "default": "https://app.mailsenpai.com/relay/v1/send"},
            {"key": "body_template", "label": "Corpo richiesta JSON personalizzato (avanzato, opzionale)", "multiline": True},
        ],
    },
    "smtp": {
        "label": "SMTP (qualsiasi server, anche relay.mailsenpai.com:2525)",
        "config": [
            {"key": "host", "label": "Host", "required": True},
            {"key": "port", "label": "Porta", "default": "587"},
            {"key": "username", "label": "Utente"},
            {"key": "password", "label": "Password", "secret": True},
            {"key": "security", "label": "Sicurezza (starttls / ssl / none)", "default": "starttls"},
        ],
    },
}

HTTP_TYPES = ("resend", "telnyx", "mailsenpai")


def cfg(config: dict, type_: str, key: str) -> str:
    v = (config or {}).get(key)
    if v not in (None, ""):
        return str(v)
    for f in PROVIDER_TYPES[type_]["config"]:
        if f["key"] == key:
            return f.get("default", "")
    return ""


def secret_keys(type_: str) -> set[str]:
    return {f["key"] for f in PROVIDER_TYPES.get(type_, {}).get("config", []) if f.get("secret")}


# ---- HTTP providers ------------------------------------------------------
def _fill(node, values: dict):
    """Replace placeholders inside a parsed JSON template."""
    if isinstance(node, dict):
        return {k: _fill(v, values) for k, v in node.items()}
    if isinstance(node, list):
        return [_fill(v, values) for v in node]
    if isinstance(node, str):
        stripped = node.strip()
        if stripped.startswith("{{") and stripped.endswith("}}") and stripped[2:-2].strip() in values:
            return values[stripped[2:-2].strip()]  # whole value: keep its type (e.g. dict)
        out = node
        for k, v in values.items():
            if isinstance(v, str):
                out = out.replace("{{" + k + "}}", v)
        return out
    return node


def _placeholders(m: Message) -> dict:
    return {
        "from_email": m.from_email,
        "from_name": m.from_name,
        "from": formataddr((m.from_name, m.from_email)) if m.from_name else m.from_email,
        "to": m.to,
        "subject": m.subject,
        "html": m.html,
        "text": m.text,
        "reply_to": m.reply_to,
        "headers": m.headers,
    }


def resend_body(m: Message) -> dict:
    body = {
        "from": formataddr((m.from_name, m.from_email)) if m.from_name else m.from_email,
        "to": [m.to],
        "subject": m.subject,
        "html": m.html,
        "text": m.text,
    }
    if m.reply_to:
        body["reply_to"] = m.reply_to
    if m.headers:
        body["headers"] = m.headers
    return body


def telnyx_body(m: Message, sandbox: bool = False) -> dict:
    body = {
        "from": m.from_email,
        "to": [m.to],
        "subject": m.subject,
        "html_body": m.html,
        "text_body": m.text,
    }
    if m.from_name:
        body["from_name"] = m.from_name
    if m.reply_to:
        body["reply_to"] = m.reply_to
    if m.headers:
        body["headers"] = m.headers
    if sandbox:
        body["sandbox_mode"] = True
    return body


def mailsenpai_body(m: Message) -> dict:
    body = {
        "to": m.to,
        "from": m.from_email,
        "subject": m.subject,
        "html": m.html,
        "text": m.text,
    }
    if m.from_name:
        body["from_name"] = m.from_name
    if m.reply_to:
        body["reply_to"] = m.reply_to
    if m.headers:
        body["headers"] = m.headers
    return body


def default_body(type_: str, config: dict, m: Message) -> dict:
    if type_ == "resend":
        return resend_body(m)
    if type_ == "telnyx":
        return telnyx_body(m, cfg(config, type_, "sandbox_mode").strip().lower() in ("si", "sì", "yes", "true", "1"))
    return mailsenpai_body(m)


def _find_id(data) -> str:
    if isinstance(data, dict):
        for k in ("id", "message_id", "messageId", "id_messaggio"):
            if isinstance(data.get(k), (str, int)):
                return str(data[k])
        for k in ("data", "message", "result", "risultati"):
            if k in data:
                found = _find_id(data[k])
                if found:
                    return found
    if isinstance(data, list) and data:
        return _find_id(data[0])
    return ""


def _error_text(resp: httpx.Response) -> str:
    try:
        data = resp.json()
    except ValueError:
        return f"HTTP {resp.status_code}: {resp.text[:300]}"
    if isinstance(data, dict):
        if isinstance(data.get("errors"), list) and data["errors"]:
            e = data["errors"][0]
            if isinstance(e, dict):
                return f"HTTP {resp.status_code}: {e.get('detail') or e.get('title') or e}"
        for k in ("message", "error", "errore", "detail"):
            if data.get(k):
                return f"HTTP {resp.status_code}: {data[k]}"
    return f"HTTP {resp.status_code}: {str(data)[:300]}"


def _idempotency(type_: str, key: str) -> str:
    if type_ == "telnyx":
        key = re.sub(r"[^A-Za-z0-9_-]", "-", key)[:255]
    elif type_ == "mailsenpai":
        key = key[:100]
    return key[:256]


def send_http(type_: str, config: dict, m: Message, client: httpx.Client | None = None) -> Result:
    url = cfg(config, type_, "base_url")
    key = cfg(config, type_, "api_key")
    if not key:
        return Result(False, error="API key mancante", stop=True)
    template = (config or {}).get("body_template") or ""
    if template.strip():
        try:
            body = _fill(json.loads(template), _placeholders(m))
        except ValueError as e:
            return Result(False, error=f"Corpo richiesta JSON non valido: {e}", stop=True)
    else:
        body = default_body(type_, config, m)
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json",
               "Accept": "application/json", "User-Agent": "mailer/1.0"}
    if m.idempotency_key:
        headers["Idempotency-Key"] = _idempotency(type_, m.idempotency_key)
    own = client is None
    client = client or httpx.Client(timeout=TIMEOUT)
    try:
        resp = client.post(url, json=body, headers=headers)
    except httpx.HTTPError as e:
        return Result(False, error=f"Errore di rete: {e}", retryable=True)
    finally:
        if own:
            client.close()
    try:
        data = resp.json()
    except ValueError:
        data = {}
    code = resp.status_code
    if 200 <= code < 300:
        if isinstance(data, dict) and data.get("ok") is False:
            return Result(False, error=_error_text(resp))
        if type_ == "mailsenpai" and isinstance(data, dict) and data.get("inviato") is False:
            return Result(False, skipped=True, error=str(data.get("motivo") or "trattenuto dal fornitore"))
        return Result(True, message_id=_find_id(data))
    err = _error_text(resp)
    if code in (401, 403):
        return Result(False, error=err, stop=True)
    if code == 429:
        return Result(False, error=err, retryable=True)
    if code == 422 and "limit" in err.lower():
        # Telnyx daily / domain-graduation limit: nothing more goes out today
        return Result(False, error=err, stop=True)
    if code == 409:
        return Result(False, error=err, retryable=True)
    return Result(False, error=err, retryable=code >= 500)


# ---- SMTP providers --------------------------------------------------------
def build_mime(m: Message) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = formataddr((m.from_name, m.from_email)) if m.from_name else m.from_email
    msg["To"] = m.to
    msg["Subject"] = m.subject
    if m.reply_to:
        msg["Reply-To"] = m.reply_to
    domain = m.from_email.split("@")[-1] or "localhost"
    msg["Message-ID"] = make_msgid(idstring=uuid.uuid4().hex[:12], domain=domain)
    for k, v in (m.headers or {}).items():
        msg[k] = v
    msg.set_content(m.text or " ")
    if m.html:
        msg.add_alternative(m.html, subtype="html")
    return msg


def send_smtp(type_: str, config: dict, m: Message) -> Result:
    host = cfg(config, type_, "host")
    try:
        port = int(cfg(config, type_, "port") or 587)
    except ValueError:
        return Result(False, error="Porta non valida")
    security = (cfg(config, type_, "security") or "starttls").lower()
    user, pwd = cfg(config, type_, "username"), cfg(config, type_, "password")
    if not host:
        return Result(False, error="Host SMTP mancante")
    msg = build_mime(m)
    ctx = ssl.create_default_context()
    try:
        if security == "ssl":
            server = smtplib.SMTP_SSL(host, port, timeout=TIMEOUT, context=ctx)
        else:
            server = smtplib.SMTP(host, port, timeout=TIMEOUT)
        with server:
            if security == "starttls":
                server.starttls(context=ctx)
            if user:
                server.login(user, pwd)
            server.send_message(msg)
    except smtplib.SMTPRecipientsRefused as e:
        return Result(False, error=f"Destinatario rifiutato: {e.recipients}")
    except smtplib.SMTPAuthenticationError as e:
        return Result(False, error=f"Autenticazione SMTP fallita: {e.smtp_error!r}", stop=True)
    except smtplib.SMTPResponseException as e:
        return Result(False, error=f"SMTP {e.smtp_code}: {e.smtp_error!r}", retryable=400 <= e.smtp_code < 500)
    except (OSError, smtplib.SMTPException) as e:
        return Result(False, error=f"Errore SMTP: {e}", retryable=True)
    return Result(True, message_id=msg["Message-ID"])


def send(type_: str, config: dict, m: Message, client: httpx.Client | None = None) -> Result:
    if type_ in HTTP_TYPES:
        return send_http(type_, config, m, client)
    if type_ == "smtp":
        return send_smtp(type_, config, m)
    return Result(False, error=f"Fornitore sconosciuto: {type_}")
