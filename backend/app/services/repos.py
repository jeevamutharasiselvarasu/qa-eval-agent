"""Linked code repositories (GitHub, Bitbucket Cloud, Azure DevOps): read-only access to the developer's code.

A connection is kept on the Settings page like a database connection: the access token is stored encrypted
(core/secrets.py) and is never returned to the browser or written to logs. The agent only reads: it resolves a
branch / tag / commit to a commit id, lists the files, and reads the .sql / .yml files that were chosen. Every
check records the commit it read, so a round can always be traced to the exact code.

Use a read-only token (GitHub: fine-grained token with Contents: read; Bitbucket: Repositories: read;
Azure DevOps: Code: read). When the provider reports that the token can also write, the connection test says so.
"""

from __future__ import annotations

import base64
import re
from urllib.parse import quote, urlparse

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..core.common import audit
from ..core.secrets import decrypt, encrypt
from ..models import AppSetting
from .devcode import CODE_EXT, EXTRA_EXT, MAX_FILE_BYTES, MAX_FILES, MAX_TOTAL_BYTES, CodeError, CodeFile, _decode, clean_path

PROVIDERS = {
    "github": {"label": "GitHub", "base_url": "https://api.github.com"},
    "bitbucket": {"label": "Bitbucket Cloud", "base_url": "https://api.bitbucket.org/2.0"},
    "azure": {"label": "Azure DevOps", "base_url": "https://dev.azure.com"},
}
FIELDS = ("provider", "base_url", "owner", "project", "repo", "default_branch", "username")
NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,47}$")
PART = re.compile(r"^[A-Za-z0-9_.\- ]{1,100}$")
SHA = re.compile(r"^[0-9a-f]{40}$")


class RepoError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _key(name: str) -> str:
    return f"repo:{name}"


def public(name: str, v: dict, has_token: bool) -> dict:
    return {
        "name": name,
        **{k: v.get(k) for k in FIELDS},
        "label": PROVIDERS.get(v.get("provider"), {}).get("label", ""),
        "has_token": has_token,
    }


def list_connections(db: Session) -> list[dict]:
    rows = db.scalars(select(AppSetting).where(AppSetting.key.like("repo:%")).order_by(AppSetting.key))
    return [public(r.key[5:], r.value or {}, bool(r.secret_enc)) for r in rows]


def get_connection(db: Session, name: str) -> dict:
    """The configuration with the decrypted token: internal use only, never return it to a client."""
    r = db.get(AppSetting, _key(name))
    if not r:
        raise RepoError(f"There is no repository connection called '{name}' (Settings page)", 404)
    tok = decrypt(r.secret_enc) if r.secret_enc else ""
    if r.secret_enc and tok is None:
        raise RepoError(f"The saved token of '{name}' cannot be read on this machine (the encryption key changed): enter it again", 409)
    return {"name": name, **(r.value or {}), "token": tok or ""}


def save_connection(db: Session, name: str, data: dict, actor: str) -> dict:
    if not NAME.match(name or ""):
        raise RepoError("The connection name must start with a letter and use letters, digits, - or _ (max 48)")
    prov = data.get("provider")
    if prov not in PROVIDERS:
        raise RepoError(f"Unknown provider '{prov}'; use one of {', '.join(PROVIDERS)}")
    v = {k: (data.get(k) or "").strip() if isinstance(data.get(k), str) or data.get(k) is None else data.get(k) for k in FIELDS}
    v["provider"] = prov
    v["base_url"] = (v.get("base_url") or PROVIDERS[prov]["base_url"]).rstrip("/")
    u = urlparse(v["base_url"])
    if u.scheme != "https" or not u.hostname:
        raise RepoError("The API address must start with https://")
    for k in ("owner", "repo") + (("project",) if prov == "azure" else ()):
        if not v.get(k) or not PART.match(v[k]):
            label = {"owner": "organization" if prov == "azure" else "workspace" if prov == "bitbucket" else "owner"}.get(k, k)
            raise RepoError(f"The {label} is required and may only use letters, digits, spaces, '.', '-' and '_'")
    if v.get("default_branch") and not re.match(r"^[\w./-]{1,200}$", v["default_branch"]):
        raise RepoError("Invalid branch name")
    r = db.get(AppSetting, _key(name))
    if r is None:
        r = AppSetting(key=_key(name), value={}, updated_by=actor)
        db.add(r)
    if data.get("token"):
        r.secret_enc = encrypt(data["token"])
    if not r.secret_enc:
        raise RepoError("An access token is required (a read-only one)")
    r.value, r.updated_by = v, actor
    audit(db, actor, "REPO_CONNECTION_SAVED", None, "SETTING", name, provider=prov, repo=f"{v['owner']}/{v['repo']}")
    return public(name, v, True)


def delete_connection(db: Session, name: str, actor: str) -> None:
    r = db.get(AppSetting, _key(name))
    if not r:
        raise RepoError(f"There is no repository connection called '{name}'", 404)
    db.delete(r)
    audit(db, actor, "REPO_CONNECTION_DELETED", None, "SETTING", name)


# ------------------------------------------------------------------ provider clients (GET only)
class Client:
    def __init__(self, cfg: dict, http: httpx.Client | None = None):
        self.cfg = cfg
        self.p = cfg["provider"]
        self.base = cfg["base_url"].rstrip("/")
        headers = {"User-Agent": "s2t-qa-agent"}
        auth = None
        tok = cfg.get("token") or ""
        if self.p == "github":
            headers |= {"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        elif self.p == "bitbucket":
            if cfg.get("username"):
                auth = (cfg["username"], tok)
            else:
                headers["Authorization"] = f"Bearer {tok}"
        else:
            headers["Authorization"] = "Basic " + base64.b64encode(f":{tok}".encode()).decode()
        self.http = http or httpx.Client(timeout=30, follow_redirects=True)
        self.headers, self.auth = headers, auth

    # -- plumbing
    def _scrub(self, s: str) -> str:
        tok = self.cfg.get("token") or ""
        return s.replace(tok, "***") if tok else s

    def _get(self, url: str, params: dict | None = None, raw: bool = False, accept: str | None = None):
        h = dict(self.headers)
        if accept:
            h["Accept"] = accept
        try:
            r = self.http.get(url, params=params, headers=h, auth=self.auth)
        except httpx.TimeoutException as e:
            raise RepoError(f"{PROVIDERS[self.p]['label']} did not answer in time", 504) from e
        except httpx.HTTPError as e:
            raise RepoError(f"{PROVIDERS[self.p]['label']} could not be reached: {self._scrub(str(e))[:200]}", 502) from e
        if r.status_code in (401, 403):
            raise RepoError(f"{PROVIDERS[self.p]['label']} refused the token (HTTP {r.status_code}): check it and its read access", 403)
        if r.status_code == 404:
            raise RepoError("Not found: check the repository, the branch / commit and the path", 404)
        if r.status_code >= 400:
            raise RepoError(f"{PROVIDERS[self.p]['label']} answered HTTP {r.status_code}", 502)
        if raw:
            return r.content
        try:
            return r.json()
        except ValueError as e:
            raise RepoError(f"{PROVIDERS[self.p]['label']} sent an unexpected answer", 502) from e

    def _repo(self) -> str:
        c = self.cfg
        if self.p == "github":
            return f"{self.base}/repos/{quote(c['owner'])}/{quote(c['repo'])}"
        if self.p == "bitbucket":
            return f"{self.base}/repositories/{quote(c['owner'])}/{quote(c['repo'])}"
        return f"{self.base}/{quote(c['owner'])}/{quote(c['project'])}/_apis/git/repositories/{quote(c['repo'])}"

    # -- operations
    def test(self) -> dict:
        d = self._get(self._repo(), {"api-version": "7.1"} if self.p == "azure" else None)
        warn = []
        if self.p == "github":
            branch = d.get("default_branch")
            if (d.get("permissions") or {}).get("push"):
                warn.append("This token can also write to the repository: the agent only reads, but a read-only token is safer")
        elif self.p == "bitbucket":
            branch = (d.get("mainbranch") or {}).get("name")
        else:
            branch = (d.get("defaultBranch") or "").replace("refs/heads/", "")
        return {
            "ok": True,
            "repository": d.get("full_name") or d.get("name") or self.cfg["repo"],
            "default_branch": branch,
            "warnings": warn,
        }

    def resolve(self, ref: str) -> str:
        ref = (ref or self.cfg.get("default_branch") or "").strip()
        if not ref:
            ref = self.test().get("default_branch") or "main"
        if not re.match(r"^[\w./-]{1,200}$", ref):
            raise RepoError("Invalid branch, tag or commit")
        if self.p == "github":
            return self._get(f"{self._repo()}/commits/{quote(ref, safe='')}")["sha"]
        if self.p == "bitbucket":
            return self._get(f"{self._repo()}/commit/{quote(ref, safe='')}")["hash"]
        if SHA.match(ref):
            return ref
        for kind in ("heads", "tags"):
            d = self._get(f"{self._repo()}/refs", {"filter": f"{kind}/{ref}", "api-version": "7.1"})
            exact = [x for x in d.get("value") or [] if x.get("name") == f"refs/{kind}/{ref}"]
            if exact:
                return exact[0]["objectId"]
        raise RepoError(f"There is no branch or tag '{ref}'", 404)

    def list_files(self, sha: str, under: str = "") -> list[dict]:
        out: list[dict] = []
        if self.p == "github":
            d = self._get(f"{self._repo()}/git/trees/{sha}", {"recursive": "1"})
            out = [{"path": x["path"], "size": x.get("size", 0)} for x in d.get("tree") or [] if x.get("type") == "blob"]
        elif self.p == "bitbucket":
            url, params = f"{self._repo()}/src/{sha}/", {"max_depth": "30", "pagelen": "100"}
            for _ in range(100):
                d = self._get(url, params)
                out += [{"path": x["path"], "size": x.get("size", 0)} for x in d.get("values") or [] if x.get("type") == "commit_file"]
                url, params = d.get("next"), None
                if not url:
                    break
                if urlparse(url).hostname != urlparse(self.base).hostname:
                    raise RepoError("Bitbucket sent an unexpected next page address", 502)
        else:
            d = self._get(
                f"{self._repo()}/items",
                {
                    "recursionLevel": "Full",
                    "versionDescriptor.version": sha,
                    "versionDescriptor.versionType": "commit",
                    "api-version": "7.1",
                },
            )
            out = [{"path": x["path"].lstrip("/"), "size": x.get("size", 0)} for x in d.get("value") or [] if not x.get("isFolder")]
        under = under.strip("/")
        out = [x for x in out if x["path"].lower().endswith(CODE_EXT + EXTRA_EXT) and (not under or x["path"].startswith(under + "/"))]
        return sorted(out, key=lambda x: x["path"])[:5000]

    def read(self, sha: str, path: str) -> bytes:
        p = quote(path, safe="/")
        if self.p == "github":
            return self._get(f"{self._repo()}/contents/{p}", {"ref": sha}, raw=True, accept="application/vnd.github.raw+json")
        if self.p == "bitbucket":
            return self._get(f"{self._repo()}/src/{sha}/{p}", raw=True)
        return self._get(
            f"{self._repo()}/items",
            {
                "path": "/" + path,
                "versionDescriptor.version": sha,
                "versionDescriptor.versionType": "commit",
                "$format": "octetStream",
                "api-version": "7.1",
            },
            raw=True,
        )


def client(db: Session, name: str, http: httpx.Client | None = None) -> Client:
    return Client(get_connection(db, name), http)


def fetch(c: Client, ref: str, paths: list[str]) -> tuple[str, list[CodeFile]]:
    """(commit id, files) for the chosen paths at the branch / tag / commit."""
    if not paths:
        raise RepoError("Choose the files to read")
    if len(paths) > MAX_FILES:
        raise RepoError(f"Choose at most {MAX_FILES} files")
    sha = c.resolve(ref)
    files, total = [], 0
    for p in paths:
        p = clean_path(p)
        if not p.lower().endswith(CODE_EXT + EXTRA_EXT):
            raise RepoError(f"{p}: only .sql and .yml files are read")
        raw = c.read(sha, p)
        if len(raw) > MAX_FILE_BYTES:
            raise RepoError(f"{p} is larger than 2 MB")
        total += len(raw)
        if total > MAX_TOTAL_BYTES:
            raise RepoError("The chosen files are larger than 20 MB together")
        try:
            files.append(CodeFile(p, _decode(raw, p)))
        except CodeError as e:
            raise RepoError(str(e)) from e
    return sha, files
