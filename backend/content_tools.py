"""Full-text extraction, GitHub README fetching, and resilient Chinese translation."""

from __future__ import annotations

from html import escape, unescape
from html.parser import HTMLParser
import json
import os
import re
import time
import urllib.parse
import urllib.request

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

CJK_RE = re.compile(r"[\u4e00-\u9fff]")
ASCII_ALPHA_RE = re.compile(r"[A-Za-z]")
URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
SLUG_RE = re.compile(r"\b[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\b")
WS_RE = re.compile(r"\s+")
HN_ARTICLE_URL_RE = re.compile(r"Article URL:\s*(https?://\S+)", re.IGNORECASE)
GITHUB_REPO_RE = re.compile(r"^https?://github\.com/([^/]+)/([^/#?]+?)(?:\.git)?/?$")


def is_mostly_chinese(text: str) -> bool:
    """Return True if the text already contains substantial Chinese characters."""
    if not text:
        return True
    cleaned = URL_RE.sub(" ", text)
    cjk_count = len(CJK_RE.findall(cleaned))
    if cjk_count == 0:
        return False
    ascii_count = len(ASCII_ALPHA_RE.findall(cleaned))
    if cjk_count >= 6 and cjk_count * 3 >= ascii_count:
        return True
    if cjk_count >= 4 and len(re.findall(r"\b[A-Za-z]{2,}\b", cleaned)) <= 4:
        return True
    return cjk_count > ascii_count


def encode_url(url: str) -> str:
    """Percent-encode non-ASCII characters in URL path/query."""
    parts = urllib.parse.urlsplit(url.strip())
    path = urllib.parse.quote(parts.path, safe="/%:@!$&'()*+,;=-._~")
    query = urllib.parse.quote(parts.query, safe="=&%/:+!$'()*,;?-._~")
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, query, parts.fragment))


def http_get_bytes(
    url: str,
    timeout: int = 12,
    accept: str = "*/*",
    extra_headers: dict[str, str] | None = None,
) -> bytes:
    """Fetch URL bytes cleanly, attaching GITHUB_TOKEN for GitHub API calls when present."""
    encoded = encode_url(url)
    host = (urllib.parse.urlsplit(encoded).hostname or "").lower()
    headers = {"User-Agent": USER_AGENT, "Accept": accept}
    if extra_headers:
        headers.update(extra_headers)
    if host == "api.github.com":
        token = os.environ.get("GITHUB_TOKEN", "").strip()
        if token and "Authorization" not in headers:
            headers["Authorization"] = f"Bearer {token}"
            headers["X-GitHub-Api-Version"] = "2022-11-28"

    req = urllib.request.Request(encoded, headers=headers)
    if host in ("127.0.0.1", "localhost", "::1"):
        with _DIRECT_OPENER.open(req, timeout=timeout) as resp:
            return resp.read()
    has_proxy = bool(urllib.request.getproxies())
    if not has_proxy:
        with _DIRECT_OPENER.open(req, timeout=timeout) as resp:
            return resp.read()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except Exception:
        with _DIRECT_OPENER.open(req, timeout=timeout) as resp:
            return resp.read()


def http_get_json(url: str, timeout: int = 12) -> dict | list:
    raw = http_get_bytes(url, timeout=timeout, accept="application/json,*/*")
    return json.loads(raw.decode("utf-8", errors="replace"))


class _ReadableHTMLParser(HTMLParser):
    """Lightweight HTML parser that extracts article/main blocks into clean paragraphs."""

    SKIP_TAGS = {"script", "style", "noscript", "svg", "nav", "header", "footer", "aside", "form", "iframe"}
    BLOCK_TAGS = {"p", "h1", "h2", "h3", "h4", "li", "blockquote", "pre"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.skip_depth = 0
        self.article_depth = 0
        self.in_block: str | None = None
        self.in_article_blocks: list[tuple[str, str]] = []
        self.all_blocks: list[tuple[str, str]] = []
        self.buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in self.SKIP_TAGS:
            self.skip_depth += 1
            return
        if self.skip_depth > 0:
            return
        if t in ("article", "main"):
            self.article_depth += 1
        if t in self.BLOCK_TAGS and self.in_block is None:
            self.in_block = t
            self.buf = []
        elif t == "br" and self.in_block is not None:
            self.buf.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self.SKIP_TAGS:
            if self.skip_depth > 0:
                self.skip_depth -= 1
            return
        if self.skip_depth > 0:
            return
        if t == self.in_block:
            raw_text = "".join(self.buf)
            text = raw_text.strip() if t == "pre" else WS_RE.sub(" ", raw_text).strip()
            if len(text) >= 18 or (t in ("h1", "h2", "h3", "h4") and len(text) >= 4):
                item = (t, text)
                self.all_blocks.append(item)
                if self.article_depth > 0:
                    self.in_article_blocks.append(item)
            self.in_block = None
            self.buf = []
        if t in ("article", "main") and self.article_depth > 0:
            self.article_depth -= 1

    def handle_data(self, data: str) -> None:
        if self.skip_depth == 0 and self.in_block is not None:
            self.buf.append(data)

    def get_blocks(self) -> list[tuple[str, str]]:
        if len(self.in_article_blocks) >= 3:
            return self.in_article_blocks
        return self.all_blocks


def extract_target_url(link: str, raw_summary: str) -> str:
    """Resolve the real article URL (e.g., extract Article URL from HN feeds)."""
    m = HN_ARTICLE_URL_RE.search(raw_summary or "")
    if m:
        return m.group(1).strip()
    return (link or "").strip()


def _markdown_to_blocks(md_text: str) -> list[tuple[str, str]]:
    """Convert README markdown into readable (tag, text) blocks without raw HTML/table noise."""
    # Remove HTML comments and multi-line HTML tags (like <p align="center"><img ... /></p>)
    cleaned_md = re.sub(r"<!--.*?-->", " ", md_text, flags=re.DOTALL)
    cleaned_md = re.sub(r"<[^>]*>", " ", cleaned_md, flags=re.DOTALL)
    blocks: list[tuple[str, str]] = []
    in_code = False
    code_buf: list[str] = []
    para_buf: list[str] = []

    def clean_md_inline(s: str) -> str:
        s = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", s)
        s = re.sub(r"!\[[^\]]*\]\[[^\]]*\]", "", s)
        s = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", s)
        s = re.sub(r"\[([^\]]+)\]\[[^\]]*\]", r"\1", s)
        s = re.sub(r"\[!(?:NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]", "", s, flags=re.IGNORECASE)
        s = s.replace("**", "").replace("__", "").replace("`", "")
        s = re.sub(r"^>+\s*", "", s)
        return WS_RE.sub(" ", s).strip()

    def flush_para() -> None:
        if para_buf:
            txt = clean_md_inline(" ".join(para_buf))
            if len(txt) >= 15 and not re.search(r'\b(src|href|width|height)=["\']', txt):
                blocks.append(("p", txt))
            para_buf.clear()

    for line in cleaned_md.splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            flush_para()
            if in_code:
                code = "\n".join(code_buf).strip()
                if code:
                    blocks.append(("pre", code[:1000]))
                code_buf.clear()
                in_code = False
            else:
                in_code = True
            continue
        if in_code:
            code_buf.append(line)
            continue
        # Skip blank lines, markdown reference definitions, horizontal rules, and pipe tables
        if (
            not stripped
            or stripped.startswith(("[![", "|", "---", "***", "___"))
            or re.match(r"^\[[^\]]+\]:\s*https?://", stripped)
            or re.search(r'\b(src|alt|width|height)=["\']', stripped)
        ):
            flush_para()
            continue
        if stripped.startswith(">"):
            stripped = re.sub(r"^>+\s*", "", stripped).strip()
            if not stripped or re.match(r"^\[!(?:NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]$", stripped, re.IGNORECASE):
                continue
        if stripped.startswith("#"):
            flush_para()
            heading = clean_md_inline(stripped.lstrip("#").strip())
            if heading:
                blocks.append(("h3", heading))
            continue
        if stripped.startswith(("- ", "* ")):
            flush_para()
            item = clean_md_inline(stripped[2:].strip())
            if len(item) >= 8:
                blocks.append(("li", item))
            continue
        para_buf.append(stripped)

    flush_para()
    return blocks


def _fetch_github_readme(owner: str, repo: str, timeout: int) -> list[tuple[str, str]]:
    for branch in ("HEAD", "main", "master"):
        raw_url = f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/README.md"
        try:
            data = http_get_bytes(raw_url, timeout=timeout, accept="text/plain,*/*")
            text = data.decode("utf-8", errors="replace")
            if text.strip():
                return _markdown_to_blocks(text[:10000])
        except Exception:
            continue
    return []


def extract_blocks_from_html(html_str: str) -> list[tuple[str, str]]:
    """Parse HTML string into clean (tag, text) blocks."""
    parser = _ReadableHTMLParser()
    parser.feed(unescape(html_str))
    parser.close()
    return parser.get_blocks()


def fetch_full_blocks(
    target_url: str,
    rss_raw_html: str,
    timeout: int = 8,
    max_blocks: int = 18,
    max_chars: int = 3200,
) -> list[tuple[str, str]]:
    """Fetch full article blocks from target_url or fall back to RSS HTML."""
    rss_blocks = extract_blocks_from_html(rss_raw_html) if rss_raw_html else []
    rss_text_len = sum(len(t) for _, t in rss_blocks)

    if rss_text_len >= 650 and not HN_ARTICLE_URL_RE.search(rss_raw_html or ""):
        blocks = rss_blocks
    else:
        blocks = []
        gh_match = GITHUB_REPO_RE.match(target_url)
        if gh_match:
            blocks = _fetch_github_readme(gh_match.group(1), gh_match.group(2), timeout=timeout)

        # Skip scraping Google News redirect wrappers (they return JS redirects)
        is_gnews = "news.google.com/rss/articles" in target_url
        if not blocks and not is_gnews and target_url.startswith(("http://", "https://")):
            try:
                raw_bytes = http_get_bytes(
                    target_url,
                    timeout=timeout,
                    accept="text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
                )
                html_text = raw_bytes.decode("utf-8", errors="replace")
                blocks = extract_blocks_from_html(html_text)
            except Exception:
                blocks = []

        if not blocks:
            blocks = rss_blocks

    selected: list[tuple[str, str]] = []
    total = 0
    for tag, txt in blocks:
        if len(selected) >= max_blocks or total >= max_chars:
            break
        remaining = max_chars - total
        if len(txt) > remaining and remaining > 80:
            txt = txt[: remaining - 1].rstrip() + "…"
        selected.append((tag, txt))
        total += len(txt)
    return selected


def _needs_translation(text: str) -> bool:
    cleaned = URL_RE.sub(" ", (text or "").strip())
    cleaned = SLUG_RE.sub(" ", cleaned).strip()
    if not cleaned or is_mostly_chinese(cleaned):
        return False
    words = re.findall(r"[A-Za-z]{2,}", cleaned)
    return len(words) >= 2


def _looks_untranslated_english(orig: str, translated: str) -> bool:
    if translated != orig:
        return False
    cleaned = SLUG_RE.sub(" ", URL_RE.sub(" ", orig)).strip()
    if len(CJK_RE.findall(cleaned)) >= 4 or is_mostly_chinese(cleaned):
        return False
    words = re.findall(r"[A-Za-z]{2,}", cleaned)
    return len(words) >= 5


def translate_text_google(text: str, timeout: int = 10, retries: int = 3) -> tuple[str, bool]:
    """Translate text into Simplified Chinese via Google Translate endpoint with retries."""
    cleaned = (text or "").strip()
    if not cleaned or is_mostly_chinese(cleaned):
        return cleaned, True

    query = urllib.parse.urlencode(
        {
            "client": "gtx",
            "sl": "auto",
            "tl": "zh-CN",
            "dt": "t",
            "q": cleaned,
        }
    )
    url = f"https://translate.googleapis.com/translate_a/single?{query}"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    has_proxy = bool(urllib.request.getproxies())

    for attempt in range(max(1, retries)):
        try:
            if has_proxy:
                try:
                    with urllib.request.urlopen(req, timeout=timeout) as resp:
                        raw = resp.read()
                except Exception:
                    with _DIRECT_OPENER.open(req, timeout=timeout) as resp:
                        raw = resp.read()
            else:
                with _DIRECT_OPENER.open(req, timeout=timeout) as resp:
                    raw = resp.read()
            payload = json.loads(raw.decode("utf-8", errors="replace"))
            if isinstance(payload, list) and payload and isinstance(payload[0], list):
                parts = [seg[0] for seg in payload[0] if isinstance(seg, list) and seg and seg[0]]
                result = "".join(parts).strip()
                if result:
                    return result, True
        except Exception:
            if attempt + 1 < retries:
                time.sleep(0.35 * (attempt + 1))
    return cleaned, False


def _translate_title_smart(title: str) -> tuple[str, bool]:
    """Preserve GitHub owner/repo prefixes intact while translating the description."""
    m = re.match(r"^([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)(\s*[:：]\s*)(.+)$", title.strip())
    if m:
        repo_slug, _, rest = m.groups()
        rest_zh, ok = translate_text_google(rest)
        return f"{repo_slug}：{rest_zh}", ok
    m2 = re.match(r"^([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)\s*\(([^)]+)\)$", title.strip())
    if m2:
        repo_slug, meta_part = m2.groups()
        return f"{repo_slug} ({meta_part})", True
    return translate_text_google(title)


def translate_blocks_to_html(
    title: str,
    blocks: list[tuple[str, str]],
    fallback_summary: str,
    translate_enabled: bool = True,
) -> tuple[str, str, str, bool]:
    """Translate title and content blocks to Simplified Chinese and render clean HTML."""
    if translate_enabled:
        title_zh, title_api_ok = _translate_title_smart(title)
    else:
        title_zh, title_api_ok = title, True

    title_ok = (not translate_enabled) or (not _needs_translation(title)) or (
        title_api_ok and not _looks_untranslated_english(title, title_zh)
    )

    if not blocks and fallback_summary:
        blocks = [("p", fallback_summary)]

    rendered_parts: list[str] = []
    zh_plain_parts: list[str] = []
    pending_idx: list[int] = []
    pending_texts: list[str] = []
    translated_map: dict[int, str] = {}
    blocks_needed = 0
    blocks_succeeded = 0

    def flush_batch() -> None:
        nonlocal blocks_succeeded
        if not pending_texts:
            return
        sep = "\n@@@7391@@@\n"
        joined = sep.join(pending_texts)
        if translate_enabled:
            zh_joined, batch_ok = translate_text_google(joined, timeout=12)
        else:
            zh_joined, batch_ok = joined, True
        pieces = [p.strip() for p in re.split(r"\s*@{2,4}\s*7391\s*@{2,4}\s*", zh_joined)]
        if batch_ok and len(pieces) == len(pending_texts):
            for idx, orig, piece in zip(pending_idx, pending_texts, pieces):
                translated_map[idx] = piece
                if not _looks_untranslated_english(orig, piece):
                    blocks_succeeded += 1
        else:
            for idx, orig in zip(pending_idx, pending_texts):
                if translate_enabled:
                    tr, ok = translate_text_google(orig, timeout=10)
                else:
                    tr, ok = orig, True
                translated_map[idx] = tr
                if ok and not _looks_untranslated_english(orig, tr):
                    blocks_succeeded += 1
                time.sleep(0.05)
        pending_idx.clear()
        pending_texts.clear()

    batch_len = 0
    for i, (tag, txt) in enumerate(blocks):
        if tag == "pre":
            translated_map[i] = txt
            continue
        if is_mostly_chinese(txt) or not translate_enabled or not _needs_translation(txt):
            translated_map[i] = txt
            continue
        blocks_needed += 1
        if batch_len + len(txt) > 1100 and pending_texts:
            flush_batch()
            batch_len = 0
            time.sleep(0.06)
        pending_idx.append(i)
        pending_texts.append(txt)
        batch_len += len(txt) + 14

    flush_batch()

    for i, (tag, orig) in enumerate(blocks):
        zh_txt = translated_map.get(i, orig)
        if tag == "pre":
            rendered_parts.append(f"<pre><code>{escape(zh_txt)}</code></pre>")
        elif tag in ("h1", "h2", "h3", "h4"):
            rendered_parts.append(f"<h3>{escape(zh_txt)}</h3>")
            zh_plain_parts.append(zh_txt)
        elif tag == "li":
            rendered_parts.append(f"<li>{escape(zh_txt)}</li>")
            zh_plain_parts.append(f"• {zh_txt}")
        else:
            rendered_parts.append(f"<p>{escape(zh_txt)}</p>")
            zh_plain_parts.append(zh_txt)

    html_out = "\n".join(rendered_parts)
    html_out = re.sub(
        r"(?:<li>.*?</li>\n?)+",
        lambda m: f"<ul>\n{m.group(0)}</ul>\n",
        html_out,
        flags=re.DOTALL,
    )

    plain_zh = " ".join(zh_plain_parts).strip()
    if len(plain_zh) > 260:
        plain_zh = plain_zh[:259].rstrip() + "…"
    if not plain_zh:
        if translate_enabled and fallback_summary:
            plain_zh, _ = translate_text_google(fallback_summary)
        else:
            plain_zh = fallback_summary

    body_ok = (
        (blocks_needed == 0)
        or (blocks_succeeded > 0 and blocks_succeeded * 2 >= blocks_needed)
        or is_mostly_chinese(plain_zh)
    )
    translated_ok = (not translate_enabled) or (title_ok and body_ok)
    return title_zh, plain_zh, html_out, translated_ok
