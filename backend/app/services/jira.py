"""JiraConnector: retrieves an issue and normalizes it into a provider-neutral document.

Two adapters:
  * MockJiraConnector  - reads clearly labelled fixtures from backend/fixtures/jira/<KEY>.json
  * JiraCloudConnector - Jira Cloud REST API v3 (basic auth: email + API token from env)
"""

from __future__ import annotations

import base64
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from ..config import get_settings

FIXTURE_DIR = Path(__file__).resolve().parents[2] / "fixtures" / "jira"
ISSUE_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,19}-\d{1,9}$")
TEXT_ATTACHMENT_TYPES = {".csv", ".txt", ".md", ".json", ".sql", ".tsv"}


class JiraError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code  # INVALID_KEY | NOT_FOUND | UNAUTHORIZED | FORBIDDEN | RATE_LIMITED | TIMEOUT | NOT_CONFIGURED | UPSTREAM


@dataclass
class JiraDocument:
    key: str
    id: str
    source: str  # MOCK | LIVE
    summary: str
    description: str
    issue_type: str = ""
    status: str = ""
    labels: list[str] = field(default_factory=list)
    components: list[str] = field(default_factory=list)
    project: dict = field(default_factory=dict)
    custom_fields: dict[str, str] = field(default_factory=dict)
    comments: list[dict] = field(default_factory=list)  # {id, author, created, body}
    attachments: list[dict] = field(default_factory=list)  # {id, filename, mime, size, content|None, skipped_reason}
    links: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return self.__dict__.copy()


def validate_key(key: str) -> str:
    key = (key or "").strip().upper()
    if not ISSUE_KEY_RE.match(key):
        raise JiraError("INVALID_KEY", f"'{key}' is not a valid Jira issue key (expected e.g. DATA-1234)")
    return key


def adf_to_text(node: Any) -> str:
    """Convert Atlassian Document Format to plain text, keeping paragraph/list structure."""
    if node is None:
        return ""
    if isinstance(node, str):
        return node
    t = node.get("type")
    content = node.get("content", []) or []
    if t == "text":
        return node.get("text", "")
    if t == "hardBreak":
        return "\n"
    inner = "".join(adf_to_text(c) for c in content)
    if t in ("paragraph", "heading"):
        return inner + "\n"
    if t == "listItem":
        return "- " + inner.strip() + "\n"
    if t in ("bulletList", "orderedList", "doc", "blockquote", "panel", "table", "tableRow"):
        return inner + ("\n" if t != "doc" else "")
    if t in ("tableCell", "tableHeader"):
        return inner.strip() + " | "
    if t == "codeBlock":
        return "```\n" + inner + "\n```\n"
    return inner


def text_to_adf(text: str) -> dict:
    """Plain text (lines; '- ' bullets) as an Atlassian document."""
    content, items = [], []

    def flush():
        if items:
            content.append(
                {
                    "type": "bulletList",
                    "content": [
                        {"type": "listItem", "content": [{"type": "paragraph", "content": [{"type": "text", "text": i}]}]} for i in items
                    ],
                }
            )
            items.clear()

    for line in (text or "").splitlines():
        if line.startswith("- "):
            items.append(line[2:] or " ")
            continue
        flush()
        if line.strip():
            content.append({"type": "paragraph", "content": [{"type": "text", "text": line}]})
    flush()
    return {"type": "doc", "version": 1, "content": content or [{"type": "paragraph", "content": []}]}


class MockJiraConnector:
    """Fixture-backed connector. Every document it returns is labelled source=MOCK."""

    def __init__(self, fixture_dir: Path = FIXTURE_DIR):
        self.fixture_dir = fixture_dir

    def create_issue(self, *a, **k) -> dict:
        raise JiraError(
            "NOT_CONNECTED", "Jira is not connected (sample tickets): connect it on the Settings page, or copy / export the defect"
        )

    def fetch(self, key: str) -> JiraDocument:
        key = validate_key(key)
        path = self.fixture_dir / f"{key}.json"
        if not path.exists():
            raise JiraError(
                "NOT_FOUND",
                f"Issue {key} not found (mock fixtures available: {', '.join(sorted(p.stem for p in self.fixture_dir.glob('*.json')))})",
            )
        raw = json.loads(path.read_text())
        if raw.get("_simulate_error"):
            raise JiraError(raw["_simulate_error"], f"Simulated Jira error {raw['_simulate_error']}")
        from . import attachments as att_svc

        atts = []
        for a in raw.get("attachments", []):
            data = base64.b64decode(a["content_b64"]) if a.get("content_b64") else (a.get("content") or "").encode()
            item = {
                "id": a["id"],
                "filename": a["filename"],
                "mime": a.get("mime", "text/plain"),
                "size": len(data),
                "content": None,
                "skipped_reason": att_svc.skip_reason(a["filename"]),
            }
            atts.append(att_svc.enrich(item, None if item["skipped_reason"] else data))
        return JiraDocument(
            key=key,
            id=str(raw.get("id", key)),
            source="MOCK",
            summary=raw.get("summary", ""),
            description=raw.get("description", ""),
            issue_type=raw.get("issue_type", ""),
            status=raw.get("status", ""),
            labels=raw.get("labels", []),
            components=raw.get("components", []),
            project=raw.get("project", {}),
            custom_fields=raw.get("custom_fields", {}),
            comments=raw.get("comments", []),
            attachments=atts,
            links=raw.get("links", []),
        )


class JiraCloudConnector:
    def __init__(self, config: dict | None = None, client: httpx.Client | None = None):
        if config is None:
            from .settings_svc import get_jira_config

            config = get_jira_config()
        base, email, token = config.get("base_url", ""), config.get("email", ""), config.get("api_token", "")
        if not (base and email and token):
            raise JiraError("NOT_CONFIGURED", "Jira site URL, email and API token must be set (Settings page or .env)")
        if not base.startswith("https://"):
            raise JiraError("NOT_CONFIGURED", "The Jira site URL must start with https://")
        auth = base64.b64encode(f"{email}:{token}".encode()).decode()
        self.base = base.rstrip("/")
        self.ac_fields = list(config.get("ac_custom_fields") or [])
        self.max_att = get_settings().jira_max_attachment_bytes
        self.client = client or httpx.Client(
            timeout=float(config.get("timeout_s") or get_settings().jira_timeout_s),
            headers={"Authorization": f"Basic {auth}", "Accept": "application/json"},
            follow_redirects=False,
        )

    def myself(self) -> dict:
        """Connection test: who the token belongs to, plus the site's deployment type."""
        me = self._get("/rest/api/3/myself").json()
        try:
            info = self._get("/rest/api/3/serverInfo").json()
        except JiraError:
            info = {}
        return {
            "display_name": me.get("displayName", ""),
            "active": me.get("active", True),
            "deployment": info.get("deploymentType", ""),
            "site": info.get("baseUrl", self.base),
        }

    def _get(self, path: str, **params) -> httpx.Response:
        try:
            r = self.client.get(self.base + path, params=params or None)
        except httpx.TimeoutException as e:
            raise JiraError("TIMEOUT", f"Jira request timed out: {e}") from e
        except httpx.HTTPError as e:
            raise JiraError("UPSTREAM", f"Jira request failed: {e}") from e
        if r.status_code == 401:
            raise JiraError("UNAUTHORIZED", "Jira rejected the credentials")
        if r.status_code == 403:
            raise JiraError("FORBIDDEN", "No permission to view this issue")
        if r.status_code == 404:
            raise JiraError("NOT_FOUND", "Issue not found or not visible to this account")
        if r.status_code == 429:
            raise JiraError("RATE_LIMITED", f"Jira rate limit hit; retry after {r.headers.get('Retry-After', '?')}s")
        if r.status_code >= 400:
            raise JiraError("UPSTREAM", f"Jira returned HTTP {r.status_code}")
        return r

    # hosts Jira Cloud sends attachment downloads to (a signed link on Atlassian's media service)
    MEDIA_HOSTS = (".atlassian.com", ".atlassian.net", ".atl-paas.net")

    def attachment_bytes(self, att_id: str) -> bytes:
        """The content of one attachment.

        Jira Cloud answers /attachment/content/{id} with a redirect to a signed link on its media service, so the
        download is asked for without the redirect (redirect=false) and, if Jira still redirects, the link is followed
        here: only to Atlassian hosts and only over https, and without our credentials when it leaves the Jira site."""
        url, params, keep_auth = f"{self.base}/rest/api/3/attachment/content/{att_id}", {"redirect": "false"}, True
        for _ in range(4):
            try:
                req = self.client.build_request("GET", url, params=params, headers={"Accept": "*/*"})
                if not keep_auth:
                    req.headers.pop("Authorization", None)
                r = self.client.send(req)
            except httpx.TimeoutException as e:
                raise JiraError("TIMEOUT", f"the download timed out: {e}") from e
            except httpx.HTTPError as e:
                raise JiraError("UPSTREAM", f"the download failed: {e}") from e
            if r.status_code in (301, 302, 303, 307, 308):
                loc = r.headers.get("location", "")
                nxt = httpx.URL(url).join(loc)
                host, site = nxt.host or "", httpx.URL(self.base).host
                if nxt.scheme != "https" or not (host == site or host.endswith(self.MEDIA_HOSTS)):
                    raise JiraError("UPSTREAM", f"Jira redirected the download to an unexpected address ({host or loc[:60]})")
                url, params = str(nxt), None
                keep_auth = host == site  # a signed link on another host: our Jira credentials are not sent there
                continue
            if r.status_code == 401:
                raise JiraError("UNAUTHORIZED", "Jira rejected the credentials for the download")
            if r.status_code in (403, 404):
                raise JiraError("FORBIDDEN", f"Jira returned HTTP {r.status_code} for the download")
            if r.status_code >= 400:
                raise JiraError("UPSTREAM", f"Jira returned HTTP {r.status_code} for the download")
            if len(r.content) > self.max_att:
                raise JiraError("TOO_LARGE", "the file is larger than the attachment limit")
            return r.content
        raise JiraError("UPSTREAM", "Jira redirected the download too many times")

    def create_issue(self, project: str, summary: str, description: str, issue_type: str = "Bug", relates_to: str | None = None) -> dict:
        """Create an issue (a defect) and, when given, link it to the ticket it was found on. Returns {key, url}."""
        body = {
            "fields": {
                "project": {"key": project},
                "summary": summary[:250],
                "issuetype": {"name": issue_type},
                "description": text_to_adf(description),
                "labels": ["s2t-qa-agent"],
            }
        }
        data = self._post("/rest/api/3/issue", body).json()
        key = data.get("key", "")
        if relates_to and key:
            try:
                self._post(
                    "/rest/api/3/issueLink", {"type": {"name": "Relates"}, "inwardIssue": {"key": key}, "outwardIssue": {"key": relates_to}}
                )
            except JiraError:
                pass  # the issue exists; a missing link is not worth failing for
        return {"key": key, "url": f"{self.base}/browse/{key}"}

    def _post(self, path: str, body: dict) -> httpx.Response:
        try:
            r = self.client.post(self.base + path, json=body, headers={"Content-Type": "application/json"})
        except httpx.TimeoutException as e:
            raise JiraError("TIMEOUT", f"Jira request timed out: {e}") from e
        except httpx.HTTPError as e:
            raise JiraError("UPSTREAM", f"Jira request failed: {e}") from e
        if r.status_code == 401:
            raise JiraError("UNAUTHORIZED", "Jira rejected the credentials")
        if r.status_code == 403:
            raise JiraError("FORBIDDEN", "No permission to create issues in this project")
        if r.status_code == 400:
            try:
                errs = r.json()
                msg = "; ".join([*(errs.get("errorMessages") or []), *[f"{k}: {v}" for k, v in (errs.get("errors") or {}).items()]])
            except ValueError:
                msg = r.text[:300]
            raise JiraError("REJECTED", f"Jira refused the issue: {msg or 'HTTP 400'}")
        if r.status_code == 429:
            raise JiraError("RATE_LIMITED", f"Jira rate limit hit; retry after {r.headers.get('Retry-After', '?')}s")
        if r.status_code >= 400:
            raise JiraError("UPSTREAM", f"Jira returned HTTP {r.status_code}")
        return r

    def fetch(self, key: str) -> JiraDocument:
        key = validate_key(key)
        data = self._get(f"/rest/api/3/issue/{key}", fields="*all", expand="names").json()
        f = data.get("fields", {})
        names = data.get("names", {})
        custom = {}
        for fid in self.ac_fields:
            val = f.get(fid)
            if val:
                custom[names.get(fid, fid)] = adf_to_text(val) if isinstance(val, dict) else str(val)
        # auto-detect fields called "Acceptance Criteria"
        for fid, nm in names.items():
            if "acceptance" in nm.lower() and f.get(fid) and nm not in custom:
                v = f[fid]
                custom[nm] = adf_to_text(v) if isinstance(v, dict) else str(v)
        comments = []
        cdata = self._get(f"/rest/api/3/issue/{key}/comment", maxResults=100).json()
        for c in cdata.get("comments", []):
            comments.append(
                {
                    "id": c["id"],
                    "author": (c.get("author") or {}).get("displayName", ""),
                    "created": c.get("created", ""),
                    "body": adf_to_text(c.get("body")),
                }
            )
        atts = []
        for a in f.get("attachment", []) or []:
            item = {
                "id": a["id"],
                "filename": a["filename"],
                "mime": a.get("mimeType", ""),
                "size": a.get("size", 0),
                "content": None,
                "skipped_reason": None,
            }
            from . import attachments as att_svc

            reason = att_svc.skip_reason(a["filename"])
            if reason:
                item["skipped_reason"] = reason
            elif a.get("size", 0) > self.max_att:
                item["skipped_reason"] = (
                    f"Larger than the attachment limit ({self.max_att // 1_000_000} MB, setting JIRA_MAX_ATTACHMENT_BYTES)"
                )
            else:
                try:
                    att_svc.enrich(item, self.attachment_bytes(a["id"]))
                except JiraError as e:  # one attachment that cannot be downloaded does not stop the ticket from being read
                    item["skipped_reason"] = f"Could not be downloaded from Jira: {e}"
            atts.append(item)
        links = []
        for link in f.get("issuelinks", []) or []:
            other = link.get("outwardIssue") or link.get("inwardIssue") or {}
            links.append(
                {
                    "type": (link.get("type") or {}).get("name", ""),
                    "key": other.get("key", ""),
                    "summary": (other.get("fields") or {}).get("summary", ""),
                }
            )
        return JiraDocument(
            key=data.get("key", key),
            id=str(data.get("id", "")),
            source="LIVE",
            summary=f.get("summary", ""),
            description=adf_to_text(f.get("description")),
            issue_type=(f.get("issuetype") or {}).get("name", ""),
            status=(f.get("status") or {}).get("name", ""),
            labels=f.get("labels", []) or [],
            components=[c.get("name", "") for c in f.get("components", []) or []],
            project={"key": (f.get("project") or {}).get("key", ""), "name": (f.get("project") or {}).get("name", "")},
            custom_fields=custom,
            comments=comments,
            attachments=atts,
            links=links,
        )


def get_connector():
    from .settings_svc import get_jira_config

    cfg = get_jira_config()
    if cfg["mode"] == "cloud":
        return JiraCloudConnector(cfg)
    return MockJiraConnector()
