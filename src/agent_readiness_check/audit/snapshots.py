"""Bounded, evidence-preserving public HTTP reads for site audits."""

from __future__ import annotations

import hashlib
import json
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

SAFE_HEADERS = {"content-type", "x-robots-tag", "location", "last-modified", "etag"}


def origin(url):
    p = urlsplit(url)
    if p.scheme not in ("http", "https") or not p.hostname or p.username or p.password:
        raise ValueError("Use a public HTTP(S) URL without credentials")
    port = p.port
    host = p.hostname.lower()
    if ":" in host:
        host = "[" + host + "]"
    if port and port != (443 if p.scheme == "https" else 80):
        host += ":" + str(port)
    return p.scheme.lower() + "://" + host


def normalize(url):
    p = urlsplit(url)
    base = urlsplit(origin(url))
    query = [
        (k, v)
        for k, v in parse_qsl(p.query, keep_blank_values=True)
        if not k.lower().startswith("utm_") and k.lower() not in ("gclid", "fbclid")
    ]
    return urlunsplit(
        (base.scheme, base.netloc, p.path or "/", urlencode(sorted(query)), "")
    )


def crawler_user_agent(name):
    from agent_readiness_check.audit.core import crawler_user_agent as header

    return header(name)


def snapshot_key(url, user_agent=None):
    """File name for a capture. Captures made as the audit itself keep the old key."""
    text = url if not user_agent else url + "\n" + user_agent
    return hashlib.sha256(text.encode()).hexdigest()


def dump(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    )


@dataclass
class FetchResult:
    requested_url: str
    final_url: str = ""
    status_code: int | None = None
    headers: dict = field(default_factory=dict)
    body: str = ""
    error_type: str | None = None
    fetched_at: str = ""
    duration_ms: float = 0
    truncated: bool = False
    sha256: str = ""
    snapshot: str | None = None
    snapshot_sha256: str = ""
    user_agent: str | None = None   # the crawler named in the request; None for the audit's own name

    @property
    def available(self):
        return self.status_code == 200 and not self.error_type and not self.truncated

    def metadata(self):
        return {k: v for k, v in asdict(self).items() if k != "body"}


class ScopedRedirects(urllib.request.HTTPRedirectHandler):
    def __init__(self, allowed, excluded):
        super().__init__()
        self.allowed, self.excluded = allowed, excluded

    def redirect_request(self, request, fp, code, msg, headers, newurl):
        if origin(newurl) not in self.allowed or self.excluded(newurl):
            raise ValueError("Redirect outside configured public crawl scope")
        return super().redirect_request(request, fp, code, msg, headers, newurl)


class Fetcher:
    def __init__(
        self,
        allowed,
        output,
        timeout=12,
        delay=0.2,
        max_bytes=2_000_000,
        excluded=lambda _: False,
    ):
        self.allowed = set(allowed)
        self.output = Path(output)
        self.timeout, self.delay, self.max_bytes = timeout, delay, max_bytes
        self.excluded = excluded
        self.opener = urllib.request.build_opener(
            ScopedRedirects(self.allowed, excluded)
        )
        self.cache = {}
        self.last_fetch = 0.0

    def fetch(self, url, user_agent=None):
        """Fetch as the audit itself, or as the named crawler in `user_agent`."""
        url = normalize(url)
        if (url, user_agent) in self.cache:
            return self.cache[(url, user_agent)]
        result = FetchResult(
            url, url, fetched_at=datetime.now(timezone.utc).isoformat(),
            user_agent=user_agent,
        )
        start = time.perf_counter()
        try:
            if origin(url) not in self.allowed or self.excluded(url):
                raise ValueError("URL outside configured public crawl scope")
            remaining = self.delay - (time.monotonic() - self.last_fetch)
            if remaining > 0:
                time.sleep(remaining)
            header = (
                crawler_user_agent(user_agent)
                if user_agent
                else "agent-readiness-check/1.0 site-audit"
            )
            request = urllib.request.Request(url, headers={"User-Agent": header})
            try:
                response = self.opener.open(request, timeout=self.timeout)
            except urllib.error.HTTPError as exc:
                response = exc  # preserve real status/body instead of treating every error as absent
            with response:
                result.status_code = response.code
                result.final_url = response.geturl()
                result.headers = {
                    k.lower(): v
                    for k, v in response.headers.items()
                    if k.lower() in SAFE_HEADERS
                }
                data = response.read(self.max_bytes + 1)
                result.truncated = len(data) > self.max_bytes
                data = data[: self.max_bytes]
                charset = response.headers.get_content_charset() or "utf-8"
                result.body = data.decode(charset, errors="replace")
                result.sha256 = hashlib.sha256(data).hexdigest()
                if result.truncated:
                    result.error_type = "body_limit"
            self.last_fetch = time.monotonic()
        except (
            urllib.error.URLError,
            TimeoutError,
            OSError,
            ValueError,
            LookupError,
        ) as exc:
            result.error_type = type(exc).__name__
        result.duration_ms = (time.perf_counter() - start) * 1000
        key = snapshot_key(url, user_agent)
        self.output.mkdir(parents=True, exist_ok=True)
        if result.body:
            result.snapshot = f"snapshots/{key}.txt"
            path = self.output / result.snapshot
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(result.body)
            result.snapshot_sha256 = hashlib.sha256(path.read_bytes()).hexdigest()
        dump(self.output / "fetches" / f"{key}.json", result.metadata())
        self.cache[(url, user_agent)] = result
        return result


class SnapshotFetcher:
    """Replay captured reads without network access; missing captures remain unknown."""

    def __init__(self, source, output):
        import shutil

        self.source, self.output = Path(source), Path(output)
        self.records = {}
        for path in (self.source / "fetches").glob("*.json"):
            data = json.loads(path.read_text())
            snapshot = data.get("snapshot")
            if snapshot:
                file = (self.source / snapshot).resolve()
                if not file.is_relative_to(self.source.resolve()):
                    raise ValueError("Snapshot path escapes source bundle")
                raw = file.read_bytes()
                expected = data.get("snapshot_sha256") or data["sha256"]
                if hashlib.sha256(raw).hexdigest() != expected:
                    raise ValueError("Snapshot content hash mismatch")
                data["body"] = raw.decode("utf-8")
                target = self.output / snapshot
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.resolve() != file:
                    shutil.copyfile(file, target)
            self.records[(data["requested_url"], data.get("user_agent"))] = FetchResult(
                **data
            )
            dump(
                self.output / "fetches" / path.name,
                {k: v for k, v in data.items() if k != "body"},
            )

    def fetch(self, url, user_agent=None):
        url = normalize(url)
        return self.records.get(
            (url, user_agent),
            FetchResult(url, url, error_type="not_in_snapshot", user_agent=user_agent),
        )


def robots_allow(text, url, user_agent="agent-readiness-check"):
    """Longest matching robots group/rule, including wildcards and terminal anchors."""
    import re
    from urllib.parse import urlsplit

    groups, agents, rules = [], [], []
    for line in text.lstrip("\ufeff").splitlines():
        line = line.split("#", 1)[0].strip()
        if ":" not in line:
            continue
        key, value = (p.strip() for p in line.split(":", 1))
        key = key.lower()
        if key == "user-agent":
            if rules:
                groups.append((agents, rules))
                agents, rules = [], []
            if value:
                agents.append(value.lower())
        elif key in ("allow", "disallow") and agents and value:
            rules.append((key, value))
    if agents:
        groups.append((agents, rules))
    selected, specificity = [], -1
    for agents, rules in groups:
        matches = [
            0 if a == "*" else len(a)
            for a in agents
            if a == "*" or a in user_agent.lower()
        ]
        if not matches:
            continue
        current = max(matches)
        if current > specificity:
            selected, specificity = list(rules), current
        elif current == specificity:
            selected.extend(rules)

    def canonical_percent(value):
        def replace(match):
            char = chr(int(match[1], 16))
            return (
                char
                if char.isascii() and (char.isalnum() or char in "-._~")
                else "%" + match[1].upper()
            )

        return re.sub(r"%([0-9a-fA-F]{2})", replace, value)

    parsed = urlsplit(url)
    target = canonical_percent(
        (parsed.path or "/") + ("?" + parsed.query if parsed.query else "")
    )
    matches = []
    for key, pattern in selected:
        pattern = canonical_percent(pattern)
        anchored = pattern.endswith("$")
        if anchored:
            pattern = pattern[:-1]
        regex = (
            "^"
            + ".*".join(re.escape(p) for p in pattern.split("*"))
            + ("$" if anchored else "")
        )
        if re.search(regex, target):
            matches.append(
                (len(pattern.replace("*", "").encode("utf-8")), key == "allow")
            )
    return max(matches)[1] if matches else True
