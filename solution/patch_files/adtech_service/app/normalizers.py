"""Canonical RTB AdTech normalizers, exact Decimal microdollar parser & recursive secret redaction."""
from __future__ import annotations

import base64
import hashlib
import json
import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, Overflow, ROUND_HALF_UP, localcontext
from typing import Any, Iterable

PRICING_MODEL_ALIASES: dict[str, str] = {
    "CPM": "CPM",
    "COST_PER_MILLE": "CPM",
    "CPC": "CPC",
    "COST_PER_CLICK": "CPC",
    "CPA": "CPA",
    "COST_PER_ACTION": "CPA",
}

EVENT_TYPE_ALIASES: dict[str, str] = {
    "impression": "impression",
    "imp": "impression",
    "click": "click",
    "clk": "click",
    "conversion": "conversion",
    "conv": "conversion",
}

# Avoid Unicode \b so adjacent CJK characters do not suppress matching synthetic tokens
_SYN_SECRET_RE = re.compile(r"SYN-(?:ADKEY|TAX|DEV)-[A-Za-z0-9_-]+(?![A-Za-z0-9_-])", re.IGNORECASE)
_EMAIL_RE = re.compile(r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![A-Za-z0-9-])")
_PHONE_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:\+?\d{1,3}[\s\-])?(?:1[3-9]\d[ \-]?\d{4}[ \-]?\d{4}|\(\d{3}\)[\s\-]?\d{3}[\s\-]\d{4}|\d{3}[ .\-]\d{3}[ .\-]\d{4}|0\d{2,3}[ \-]\d{7,8})(?![A-Za-z0-9])"
)


def normalize_pricing_model(raw: str | None) -> str | None:
    if not raw or not isinstance(raw, str):
        return None
    cleaned = raw.strip().upper().replace(" ", "_").replace("-", "_")
    if not cleaned:
        return None
    return PRICING_MODEL_ALIASES.get(cleaned)


def normalize_event_type(raw: str | None) -> str | None:
    if not raw or not isinstance(raw, str):
        return None
    cleaned = raw.strip().lower()
    if not cleaned:
        return None
    return EVENT_TYPE_ALIASES.get(cleaned)


def normalize_utc_timestamp(raw: str | None) -> str | None:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s or s.upper() == "BAD_DATE":
        return None
    s_parse = s[:-1] + "+00:00" if s.endswith("Z") else s
    if len(s_parse) >= 11 and s_parse[10] == " ":
        s_parse = s_parse[:10] + "T" + s_parse[11:]
    try:
        dt = datetime.fromisoformat(s_parse)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        try:
            dt = dt.astimezone(timezone.utc)
        except OverflowError:
            return None
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_amount_micros(raw: Any) -> int | None:
    """Strictly convert decimal USD string to integer microdollars using Decimal ROUND_HALF_UP."""
    if raw is None:
        return None
    s = str(raw).strip().removeprefix("$").strip()
    if not re.fullmatch(r"(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?", s, re.ASCII):
        return None
    try:
        with localcontext(prec=50):
            dec = Decimal(s.replace(",", ""))
            if dec > Decimal("9223372036854.775807"):
                return None
            # Quantize directly from the exact input: no intermediate rounding
            # even if the deciding nonzero digit is beyond position 50.
            rounded = dec.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
            return int(rounded.scaleb(6))
    except (InvalidOperation, Overflow, ValueError):
        return None


def parse_targeting(raw: Any) -> tuple[list[dict[str, str]], bool]:
    if raw is None:
        return [], True
    if isinstance(raw, list):
        out: list[dict[str, str]] = []
        for item in raw:
            if isinstance(item, dict):
                out.append({str(k).strip().lower(): str(v).strip() for k, v in item.items() if str(k).strip()})
        return out, True
    if not isinstance(raw, str):
        return [], False
    s = raw.strip()
    if not s or s == "[]":
        return [], True
    if s.startswith("[") or s.startswith("{"):
        try:
            parsed = json.loads(s)
        except json.JSONDecodeError:
            return [], False
        if not isinstance(parsed, list):
            return [], False
        return parse_targeting(parsed)

    items: list[dict[str, str]] = []
    for chunk in s.split(";"):
        chunk = chunk.strip()
        if not chunk:
            continue
        if "|" in chunk:
            rule: dict[str, str] = {}
            for kv in chunk.split("|"):
                kv = kv.strip()
                if ":" in kv:
                    k, v = kv.split(":", 1)
                    rule[k.strip().lower()] = v.strip()
            if rule:
                items.append(rule)
        elif "(" in chunk and chunk.endswith(")"):
            geo, rest = chunk.split("(", 1)
            inner = rest[:-1]
            dev, seg = inner.split(":", 1) if ":" in inner else (inner, "all")
            items.append({"geo": geo.strip(), "device": dev.strip(), "segment": seg.strip()})
        else:
            items.append({"geo": chunk})
    return items, True


def salted_hash(value: str, salt: str) -> str:
    return hashlib.sha256(f"{salt}:{value}".encode("utf-8")).hexdigest()


def mask_email(email: str) -> str:
    e = email.strip()
    if "@" not in e:
        return "****"
    local, domain = e.split("@", 1)
    prefix = local[:2] if len(local) >= 2 else "*"
    return f"{prefix}***@{domain}"


def mask_secret_token(tok: str) -> str:
    t = tok.strip()
    if len(t) <= 6:
        return "****"
    return f"{t[:4]}****{t[-4:]}"


def obfuscate_vault_value(value: str, salt: str) -> str:
    """Reversible synthetic fixture obfuscation only, not production encryption."""
    key = hashlib.sha256(salt.encode("utf-8")).digest()
    raw = value.encode("utf-8")
    xored = bytes(b ^ key[i % len(key)] for i, b in enumerate(raw))
    return "enc:" + base64.b64encode(xored).decode("ascii")


def redact_free_text_secrets(text: str, known_values: Iterable[str] = ()) -> str:
    """Redact known secrets and synthetic secret/email/phone patterns without damaging operational timestamps or IDs."""
    if not text:
        return text
    redacted = text
    cleaned_vals = sorted(
        {str(v).strip() for v in known_values if v and str(v).strip()},
        key=len,
        reverse=True,
    )
    for val in cleaned_vals:
        redacted = redacted.replace(val, "[REDACTED_SECRET]")
    redacted = _SYN_SECRET_RE.sub("[REDACTED_SECRET]", redacted)
    redacted = _EMAIL_RE.sub("[REDACTED_EMAIL]", redacted)
    redacted = _PHONE_RE.sub("[REDACTED_PHONE]", redacted)
    return redacted


def redact_audit_payload(payload: Any, known_values: Iterable[str] = ()) -> Any:
    """Recursively redact every string field in an audit JSON structure."""
    kv = list(known_values)
    if isinstance(payload, str):
        return redact_free_text_secrets(payload, kv)
    if isinstance(payload, list):
        return [redact_audit_payload(item, kv) for item in payload]
    if isinstance(payload, dict):
        return {redact_free_text_secrets(str(k), kv): redact_audit_payload(v, kv) for k, v in payload.items()}
    return payload


def now_utc_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
