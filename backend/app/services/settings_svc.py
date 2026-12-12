"""Settings stored in the app database (Settings page), with .env values as the fallback."""

from __future__ import annotations

import ipaddress
import re
import socket
from urllib.parse import urlparse

from sqlalchemy.orm import Session

from ..config import get_settings
from ..core.common import audit
from ..core.secrets import decrypt, encrypt
from ..db import session_scope
from ..models import AppSetting

JIRA_KEY = "jira"


def _env_jira() -> dict:
    s = get_settings()
    return {
        "mode": s.jira_mode if s.jira_mode in ("mock", "cloud") else "mock",
        "base_url": s.jira_base_url,
        "email": s.jira_email,
        "api_token": s.jira_api_token,
        "ac_custom_fields": s.jira_ac_custom_fields,
        "timeout_s": s.jira_timeout_s,
        "source": "env",
        "updated_by": None,
        "updated_at": None,
    }


def get_jira_config(db: Session | None = None) -> dict:
    """Effective Jira configuration (includes the decrypted token; never return this dict to clients)."""

    def read(d: Session) -> dict:
        row = d.get(AppSetting, JIRA_KEY)
        if not row:
            return _env_jira()
        v = row.value or {}
        return {
            "mode": v.get("mode", "mock"),
            "base_url": v.get("base_url", ""),
            "email": v.get("email", ""),
            "api_token": decrypt(row.secret_enc) if row.secret_enc else "",
            "ac_custom_fields": v.get("ac_custom_fields", []),
            "timeout_s": v.get("timeout_s") or get_settings().jira_timeout_s,
            "source": "settings",
            "updated_by": row.updated_by,
            "updated_at": row.updated_at.isoformat() if row.updated_at else None,
            "token_unreadable": bool(row.secret_enc) and decrypt(row.secret_enc) is None,
        }

    if db is not None:
        return read(db)
    with session_scope() as d:
        return read(d)


def public_jira(cfg: dict) -> dict:
    out = {k: v for k, v in cfg.items() if k != "api_token"}
    out["token_set"] = bool(cfg.get("api_token"))
    return out


def normalize_base_url(url: str) -> str:
    url = (url or "").strip().rstrip("/")
    if not url:
        return ""
    if "://" not in url:
        url = "https://" + url
    p = urlparse(url)
    if p.scheme != "https" or not p.hostname:
        raise ValueError("The Jira site URL must be an https:// address, e.g. https://your-site.atlassian.net")
    if p.path not in ("", "/") or p.query or p.fragment or p.username:
        raise ValueError("Enter only the site address, e.g. https://your-site.atlassian.net (no path or query)")
    _guard_host(p.hostname)
    return f"https://{p.hostname}" + (f":{p.port}" if p.port else "")


def _guard_host(host: str) -> None:
    """Refuse loopback, link-local (cloud metadata) and unspecified addresses to avoid server-side request forgery."""
    try:
        infos = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        return  # unresolvable now; the connection test will report it
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast:
            raise ValueError(f"The Jira site address resolves to a disallowed network address ({ip})")


def merged_jira(db: Session, data: dict) -> dict:
    """Current settings with the submitted changes applied (used by save and by 'Test connection')."""
    cur = get_jira_config(db)
    mode = data.get("mode", cur["mode"])
    if mode not in ("mock", "cloud"):
        raise ValueError("mode must be 'mock' or 'cloud'")
    new = dict(cur, mode=mode)
    if "base_url" in data and data["base_url"] is not None:
        new["base_url"] = normalize_base_url(data["base_url"])
    if "email" in data and data["email"] is not None:
        new["email"] = data["email"].strip()
    if data.get("api_token"):
        new["api_token"] = data["api_token"].strip()
    if data.get("clear_token"):
        new["api_token"] = ""
    if "ac_custom_fields" in data and data["ac_custom_fields"] is not None:
        fields = data["ac_custom_fields"]
        if isinstance(fields, str):
            fields = [f.strip() for f in fields.split(",")]
        new["ac_custom_fields"] = [f for f in fields if f]
    if mode == "cloud" and not (new["base_url"] and new["email"] and new["api_token"]):
        raise ValueError("Jira Cloud needs the site URL, your Atlassian account email and an API token")
    return new


def save_jira(db: Session, data: dict, actor: str) -> dict:
    new = merged_jira(db, data)
    row = db.get(AppSetting, JIRA_KEY) or AppSetting(key=JIRA_KEY)
    row.value = {
        "mode": new["mode"],
        "base_url": new["base_url"],
        "email": new["email"],
        "ac_custom_fields": new["ac_custom_fields"],
        "timeout_s": new.get("timeout_s"),
    }
    row.secret_enc = encrypt(new["api_token"]) if new["api_token"] else None
    row.updated_by = actor
    db.add(row)
    db.flush()
    audit(
        db,
        actor,
        "JIRA_SETTINGS_SAVED",
        None,
        "SETTINGS",
        JIRA_KEY,
        mode=new["mode"],
        base_url=new["base_url"],
        email=new["email"],
        token_changed=bool(data.get("api_token") or data.get("clear_token")),
    )
    return public_jira(get_jira_config(db))


# ------------------------------------------------------------------------------------------------ AI (with / without)
AI_KEY = "ai"


def _env_ai() -> dict:
    s = get_settings()
    return {
        "enabled": s.llm_mode == "openai" and bool(s.llm_api_key),
        "base_url": s.llm_base_url,
        "model": s.llm_model,
        "api_key": s.llm_api_key,
        "allow_data_samples": s.llm_allow_data_samples,
        "timeout_s": s.llm_timeout_s,
        "source": "env",
        "updated_by": None,
        "updated_at": None,
    }


def get_ai_config(db: Session | None = None) -> dict:
    """Effective AI setting: with or without AI, and the provider (includes the decrypted key: never return it)."""

    def read(d: Session) -> dict:
        row = d.get(AppSetting, AI_KEY)
        if not row:
            return _env_ai()
        v = row.value or {}
        key = decrypt(row.secret_enc) if row.secret_enc else ""
        return {
            "enabled": bool(v.get("enabled")) and bool(key),
            "base_url": v.get("base_url") or get_settings().llm_base_url,
            "model": v.get("model") or get_settings().llm_model,
            "api_key": key or "",
            "allow_data_samples": bool(v.get("allow_data_samples")),
            "timeout_s": get_settings().llm_timeout_s,
            "source": "settings",
            "updated_by": row.updated_by,
            "updated_at": row.updated_at.isoformat() if row.updated_at else None,
            "key_unreadable": bool(row.secret_enc) and key is None,
        }

    if db is not None:
        return read(db)
    with session_scope() as d:
        return read(d)


def public_ai(cfg: dict) -> dict:
    out = {k: v for k, v in cfg.items() if k != "api_key"}
    out["key_set"] = bool(cfg.get("api_key"))
    out["mode"] = "with_ai" if cfg["enabled"] else "without_ai"
    return out


def normalize_ai_url(url: str) -> str:
    """https:// for a hosted provider; http:// only for a model server on this machine (e.g. a local Ollama)."""
    url = (url or "").strip().rstrip("/")
    if not url:
        return get_settings().llm_base_url
    if "://" not in url:
        url = "https://" + url
    p = urlparse(url)
    if not p.hostname or p.query or p.fragment or p.username:
        raise ValueError("Enter the API address only, e.g. https://api.openai.com/v1 or https://<name>.openai.azure.com/openai/v1")
    local = p.hostname in ("localhost", "127.0.0.1", "::1")
    if p.scheme != "https" and not (p.scheme == "http" and local):
        raise ValueError("The AI address must use https:// (http:// is accepted only for a model server on this machine)")
    if not local:
        _guard_host(p.hostname)
    return url


def merged_ai(db: Session, data: dict) -> dict:
    cur = get_ai_config(db)
    new = dict(cur)
    mode = data.get("mode")
    if mode not in (None, "with_ai", "without_ai"):
        raise ValueError("mode must be 'with_ai' or 'without_ai'")
    if data.get("base_url") is not None:
        new["base_url"] = normalize_ai_url(data["base_url"])
    if data.get("model") is not None:
        model = data["model"].strip()
        if not re.fullmatch(r"[A-Za-z0-9._:/-]{1,120}", model or "x"):
            raise ValueError("The model name has characters that are not allowed")
        new["model"] = model or get_settings().llm_model
    if data.get("api_key"):
        new["api_key"] = data["api_key"].strip()
    if data.get("clear_key"):
        new["api_key"] = ""
    if data.get("allow_data_samples") is not None:
        new["allow_data_samples"] = bool(data["allow_data_samples"])
    want = (mode or ("with_ai" if cur["enabled"] else "without_ai")) == "with_ai"
    if want and not new["api_key"]:
        raise ValueError("With AI needs an API key for the provider")
    new["enabled"] = want
    return new


def save_ai(db: Session, data: dict, actor: str) -> dict:
    new = merged_ai(db, data)
    row = db.get(AppSetting, AI_KEY) or AppSetting(key=AI_KEY)
    row.value = {
        "enabled": new["enabled"],
        "base_url": new["base_url"],
        "model": new["model"],
        "allow_data_samples": new["allow_data_samples"],
    }
    row.secret_enc = encrypt(new["api_key"]) if new["api_key"] else None
    row.updated_by = actor
    db.add(row)
    db.flush()
    audit(
        db,
        actor,
        "AI_SETTINGS_SAVED",
        None,
        "SETTINGS",
        AI_KEY,
        mode="with_ai" if new["enabled"] else "without_ai",
        base_url=new["base_url"],
        model=new["model"],
        allow_data_samples=new["allow_data_samples"],
        key_changed=bool(data.get("api_key") or data.get("clear_key")),
    )
    return public_ai(get_ai_config(db))
