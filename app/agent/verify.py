"""Source checking, enforced in code.

A claim is "verified" only when its exact quote is found in text from its source URL, either:
  1. text Claude actually fetched during this run (web_fetch result or a web search citation), or
  2. the page as fetched by our own server right now.
Anything else is "unverified". Claims with no source URL are dropped by the caller.
"""

from __future__ import annotations

import html
import logging
import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

import httpx

log = logging.getLogger(__name__)

VERIFIED = "verified"
UNVERIFIED = "unverified"


def normalize(text: str) -> str:
    text = html.unescape(text)
    text = text.translate(str.maketrans({"\u2019": "'", "\u2018": "'", "\u201c": '"', "\u201d": '"', "\u2013": "-", "\u2014": "-", "\xa0": " "}))
    text = text.lower()
    text = re.sub(r"(?<=\d),(?=\d{3})", "", text)  # 1,000,000 -> 1000000
    text = re.sub(r"[^a-z0-9$%.\-]+", " ", text)
    text = re.sub(r"(?<![0-9])\.|\.(?![0-9])", " ", text)  # drop sentence dots, keep decimals
    return re.sub(r"\s+", " ", text).strip()


def canonical_url(url: str) -> str:
    url = url.strip().split("#", 1)[0]
    url = re.sub(r"^https?://(www\.)?", "", url, flags=re.I)
    return url.rstrip("/").lower()


def html_to_text(raw: str) -> str:
    raw = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", raw)
    raw = re.sub(r"(?s)<[^>]+>", " ", raw)
    return html.unescape(raw)


@dataclass
class Evidence:
    """What Claude saw during one agent run."""

    seen_urls: set[str] = field(default_factory=set)
    texts: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))

    def add_blocks(self, blocks: list[dict[str, Any]]) -> None:
        for b in blocks:
            self._walk(b)

    def _walk(self, node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                self._walk(item)
            return
        if not isinstance(node, dict):
            return
        kind = node.get("type")
        if kind == "web_fetch_result" and node.get("url"):
            url = canonical_url(node["url"])
            self.seen_urls.add(url)
            source = (node.get("content") or {}).get("source") or {}
            if source.get("type") == "text" and source.get("data"):
                self.texts[url].append(source["data"])
        elif kind == "web_search_result" and node.get("url"):
            self.seen_urls.add(canonical_url(node["url"]))
        elif node.get("cited_text") and node.get("url"):
            url = canonical_url(node["url"])
            self.seen_urls.add(url)
            self.texts[url].append(node["cited_text"])
        for value in node.values():
            if isinstance(value, (dict, list)):
                self._walk(value)


PageFetcher = Callable[[str], Optional[str]]


def http_fetch(url: str) -> Optional[str]:
    try:
        resp = httpx.get(
            url,
            follow_redirects=True,
            timeout=15,
            headers={"User-Agent": "Mozilla/5.0 (compatible; NumberGameVerifier/0.1)"},
        )
        if resp.status_code != 200:
            return None
        ctype = resp.headers.get("content-type", "")
        if "html" in ctype or "text" in ctype or not ctype:
            return html_to_text(resp.text)
        return None
    except httpx.HTTPError as exc:
        log.info("verifier could not fetch %s: %s", url, exc)
        return None


class Verifier:
    def __init__(self, evidence: Evidence, fetcher: Optional[PageFetcher] = http_fetch):
        self.evidence = evidence
        self.fetcher = fetcher
        self._fetched: dict[str, Optional[str]] = {}

    def check(self, source_url: str, quote: str) -> tuple[str, str]:
        """Return (status, note)."""
        if not source_url or not source_url.lower().startswith(("http://", "https://")):
            return UNVERIFIED, "no source link"
        q = normalize(quote or "")
        if len(q.split()) < 3:
            return UNVERIFIED, "no usable quote from the source"
        url = canonical_url(source_url)
        for text in self.evidence.texts.get(url, []):
            if q in normalize(text):
                return VERIFIED, "quote found in the page Claude read"
        if self.fetcher:
            if url not in self._fetched:
                self._fetched[url] = self.fetcher(source_url)
            page = self._fetched[url]
            if page and q in normalize(page):
                return VERIFIED, "quote found on the source page"
            if page is None:
                return UNVERIFIED, "source page could not be checked"
        return UNVERIFIED, "quote not found on the source page"
