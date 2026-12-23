"""Cloud-native dual-engine AI intelligence collector, Chinese translator, and static publisher.

Zero local RSSHub dependency: runs identically in GitHub Actions (cloud cron) and on local PC.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime, parsedate_to_datetime
import hashlib
import html
import json
from pathlib import Path
import re
import sqlite3
import time
import urllib.parse
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape

from content_tools import (
    extract_target_url,
    fetch_full_blocks,
    http_get_bytes,
    http_get_json,
    translate_blocks_to_html,
)

BACKEND_DIR = Path(__file__).resolve().parent
ROOT_DIR = BACKEND_DIR.parent
CONFIG_PATH = BACKEND_DIR / "config.json"
DATA_DIR = BACKEND_DIR / "data"
DB_PATH = DATA_DIR / "hub.db"
FRONTEND_DIR = ROOT_DIR / "frontend"
FRONTEND_DATA_DIR = FRONTEND_DIR / "data"
FRONTEND_FEED_JSON = FRONTEND_DATA_DIR / "feed.json"
FRONTEND_RSS_XML = FRONTEND_DIR / "rss.xml"

BJ_TZ = timezone(timedelta(hours=8))
TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")
INVALID_XML_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def load_config() -> dict:
    with CONFIG_PATH.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def save_config(cfg: dict) -> None:
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def open_db() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=20.0)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=15000")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS items (
            id TEXT PRIMARY KEY,
            feed_id TEXT NOT NULL,
            feed_name TEXT NOT NULL,
            category TEXT NOT NULL,
            title TEXT NOT NULL,
            link TEXT NOT NULL,
            source_url TEXT NOT NULL DEFAULT '',
            summary TEXT NOT NULL DEFAULT '',
            raw_html TEXT NOT NULL DEFAULT '',
            title_zh TEXT NOT NULL DEFAULT '',
            summary_zh TEXT NOT NULL DEFAULT '',
            content_html_zh TEXT NOT NULL DEFAULT '',
            published TEXT NOT NULL,
            published_ts INTEGER NOT NULL,
            first_seen_ts INTEGER NOT NULL,
            fetched_at INTEGER NOT NULL,
            tags TEXT NOT NULL DEFAULT '[]',
            matched_keywords TEXT NOT NULL DEFAULT '[]',
            topic_ids TEXT NOT NULL DEFAULT '[]',
            meta TEXT NOT NULL DEFAULT '{}',
            score INTEGER NOT NULL DEFAULT 0,
            is_enriched INTEGER NOT NULL DEFAULT 0,
            enrich_attempts INTEGER NOT NULL DEFAULT 0
        );

        CREATE INDEX IF NOT EXISTS idx_items_pub ON items(published_ts DESC, score DESC);

        CREATE TABLE IF NOT EXISTS feed_status (
            feed_id TEXT PRIMARY KEY,
            feed_name TEXT NOT NULL,
            url TEXT NOT NULL,
            category TEXT NOT NULL,
            source_type TEXT NOT NULL,
            last_status TEXT NOT NULL,
            last_error TEXT NOT NULL,
            last_fetched_at INTEGER NOT NULL,
            item_count INTEGER NOT NULL
        );
        """
    )
    conn.commit()


def seed_db_from_static_json(conn: sqlite3.Connection) -> int:
    """In ephemeral cloud runners (GitHub Actions), restore prior translated items from feed.json."""
    existing_count = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
    if existing_count > 0 or not FRONTEND_FEED_JSON.exists():
        return 0
    try:
        payload = json.loads(FRONTEND_FEED_JSON.read_text(encoding="utf-8"))
        items = payload.get("items", [])
    except Exception:
        return 0

    seeded = 0
    for it in items:
        try:
            conn.execute(
                """
                INSERT OR IGNORE INTO items (
                    id, feed_id, feed_name, category, title, link, source_url,
                    summary, raw_html, title_zh, summary_zh, content_html_zh,
                    published, published_ts, first_seen_ts, fetched_at,
                    tags, matched_keywords, topic_ids, meta, score,
                    is_enriched, enrich_attempts
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                """,
                (
                    it["id"],
                    it.get("feed_id", "cached"),
                    it.get("feed_name", ""),
                    it.get("category", "launches"),
                    it.get("title", ""),
                    it.get("source_url", ""),
                    it.get("source_url", ""),
                    it.get("summary", ""),
                    it.get("title_zh", ""),
                    it.get("summary_zh", ""),
                    it.get("content_html_zh", ""),
                    it.get("published", ""),
                    int(it.get("published_ts", 0)),
                    int(it.get("first_seen_ts", it.get("published_ts", 0))),
                    int(it.get("published_ts", 0)),
                    json.dumps(it.get("tags", []), ensure_ascii=False),
                    json.dumps(it.get("matched_keywords", []), ensure_ascii=False),
                    json.dumps(it.get("topic_ids", []), ensure_ascii=False),
                    json.dumps(it.get("meta", {}), ensure_ascii=False),
                    int(it.get("score", 0)),
                    1 if it.get("is_enriched") else 0,
                ),
            )
            seeded += 1
        except Exception:
            continue
    conn.commit()
    return seeded


def clean_html(raw_text: str, max_len: int = 360) -> str:
    if not raw_text:
        return ""
    text = html.unescape(raw_text)
    text = TAG_RE.sub(" ", text)
    text = WS_RE.sub(" ", text).strip()
    if len(text) > max_len:
        return text[: max_len - 1].rstrip() + "…"
    return text


def format_bj_time(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(BJ_TZ).strftime("%Y-%m-%d %H:%M")


def parse_timestamp(date_str: str, fallback_ts: int) -> tuple[str, int]:
    if not date_str:
        return format_bj_time(fallback_ts), fallback_ts
    raw = str(date_str).strip()
    dt: datetime | None = None
    try:
        dt = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        dt = None
    if dt is None:
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            dt = None
    if dt is None:
        return format_bj_time(fallback_ts), fallback_ts
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    ts = int(dt.timestamp())
    return format_bj_time(ts), ts


def _local_name(tag: str) -> str:
    return tag.split("}", 1)[1].lower() if "}" in tag else tag.lower()


def _child_text(elem: ET.Element, candidates: tuple[str, ...]) -> str:
    for child in elem:
        if _local_name(child.tag) in candidates:
            text = "".join(child.itertext()).strip()
            if text:
                return text
    return ""


def _atom_link(entry: ET.Element) -> str:
    fallback = ""
    for child in entry:
        if _local_name(child.tag) != "link":
            continue
        href = (child.attrib.get("href") or "").strip()
        rel = (child.attrib.get("rel") or "alternate").strip().lower()
        if href and rel == "alternate":
            return href
        if href and not fallback:
            fallback = href
        if not href and child.text and not fallback:
            fallback = child.text.strip()
    return fallback


def parse_feed_xml(xml_bytes: bytes, max_items: int) -> list[dict]:
    text = INVALID_XML_CHAR_RE.sub("", xml_bytes.decode("utf-8", errors="replace"))
    root = ET.fromstring(text)
    root_name = _local_name(root.tag)
    now_ts = int(time.time())
    entries: list[dict] = []

    if root_name == "rss" or root.find("channel") is not None:
        channel = root.find("channel")
        if channel is None:
            channel = root
        for item in channel:
            if _local_name(item.tag) != "item":
                continue
            title = clean_html(_child_text(item, ("title",)), max_len=240)
            link = _child_text(item, ("link", "guid")).strip()
            raw_html = _child_text(item, ("encoded", "description", "content", "summary"))
            summary = clean_html(raw_html)
            pub_raw = _child_text(item, ("pubdate", "date", "published", "updated"))
            pub_fmt, pub_ts = parse_timestamp(pub_raw, now_ts)
            if title and link:
                entries.append(
                    {
                        "title": title,
                        "link": link,
                        "source_url": extract_target_url(link, raw_html),
                        "raw_html": raw_html,
                        "summary": summary,
                        "published": pub_fmt,
                        "published_ts": pub_ts,
                        "meta": {},
                    }
                )
            if len(entries) >= max_items:
                break
        return entries

    for elem in root.iter():
        if _local_name(elem.tag) not in ("entry", "item"):
            continue
        title = clean_html(_child_text(elem, ("title",)), max_len=240)
        link = _atom_link(elem) or _child_text(elem, ("link", "id")).strip()
        raw_html = _child_text(elem, ("content", "summary", "description"))
        summary = clean_html(raw_html)
        pub_raw = _child_text(elem, ("published", "updated", "pubdate", "date"))
        pub_fmt, pub_ts = parse_timestamp(pub_raw, now_ts)
        if title and link:
            entries.append(
                {
                    "title": title,
                    "link": link,
                    "source_url": extract_target_url(link, raw_html),
                    "raw_html": raw_html,
                    "summary": summary,
                    "published": pub_fmt,
                    "published_ts": pub_ts,
                    "meta": {},
                }
            )
        if len(entries) >= max_items:
            break
    return entries


def _match_keywords(text_lower: str, keywords: list[str]) -> list[str]:
    hits: list[str] = []
    for kw in keywords:
        kw_clean = kw.strip().lower()
        if not kw_clean:
            continue
        if kw_clean.isascii() and kw_clean.replace("-", "").isalnum() and len(kw_clean) <= 4:
            if re.search(rf"\b{re.escape(kw_clean)}\b", text_lower):
                hits.append(kw)
        else:
            if kw_clean in text_lower:
                hits.append(kw)
    return hits


def classify_entry(
    entry: dict,
    source_meta: dict,
    rules: dict,
    custom_keywords: list[dict],
) -> tuple[bool, str, list[str], list[str], list[str], int]:
    """Classify entry into canonical category, tags, matched keywords, topic IDs, and score."""
    title = entry["title"]
    summary = entry.get("summary", "")
    haystack = f"{title} {summary}".lower()

    free_hits = _match_keywords(haystack, rules.get("free_quota_keywords", []))
    video_hits = _match_keywords(haystack, rules.get("aigc_video_keywords", []))
    ai_hits = _match_keywords(haystack, rules.get("ai_product_keywords", []))
    ctx_hits = _match_keywords(haystack, rules.get("ai_context_keywords", []))
    excl_hits = _match_keywords(haystack, rules.get("exclude_keywords", []))

    forced_cat = source_meta.get("category", "launches")
    always_include = bool(source_meta.get("always_include", False))
    source_topic_id = source_meta.get("topic_id", "")

    if excl_hits and not free_hits and not video_hits and forced_cat not in ("github_rising", "aigc_video"):
        return False, forced_cat, [], [], [], 0

    tags: list[str] = []
    topic_ids: list[str] = []
    if source_topic_id:
        topic_ids.append(source_topic_id)

    if forced_cat == "github_rising":
        tags.append("github_rising")
        if "kw_github_rising" not in topic_ids:
            topic_ids.append("kw_github_rising")
    if forced_cat == "aigc_video" or video_hits:
        tags.append("aigc_video")
        if "kw_aigc_video" not in topic_ids:
            topic_ids.append("kw_aigc_video")
    if free_hits:
        tags.append("free_quota")
    if ai_hits or ctx_hits or forced_cat in ("launches", "models"):
        tags.append("ai_product")

    # Match any user-added custom keywords
    custom_hits: list[str] = []
    for kw_obj in custom_keywords:
        if not kw_obj.get("enabled", True):
            continue
        if kw_obj.get("type", "custom") != "custom":
            continue
        q = str(kw_obj.get("query", "")).strip()
        if not q:
            continue
        terms = [t.strip() for t in re.split(r"[,，|/\s]+", q) if len(t.strip()) >= 2]
        if any(t.lower() in haystack for t in terms):
            custom_hits.append(kw_obj["name"])
            if kw_obj["id"] not in topic_ids:
                topic_ids.append(kw_obj["id"])

    # Determine final category
    final_cat = forced_cat
    if forced_cat not in ("github_rising", "aigc_video") and len(video_hits) >= 2:
        final_cat = "aigc_video"
    elif forced_cat not in ("github_rising", "aigc_video") and free_hits and not always_include:
        final_cat = "free_quota"

    stars_per_day = int((entry.get("meta") or {}).get("stars_per_day", 0))
    score = (
        len(free_hits) * 10
        + len(video_hits) * 8
        + len(ai_hits) * 3
        + len(ctx_hits) * 2
        + len(custom_hits) * 12
        + min(30, stars_per_day // 15)
    )

    if always_include or forced_cat in ("github_rising", "aigc_video") or source_topic_id:
        keep = True
        score += 6
    elif free_hits and (ctx_hits or forced_cat in ("launches", "models", "free_quota")):
        keep = True
    elif video_hits:
        keep = True
    elif ctx_hits and len(ai_hits) >= 1 and score >= 5:
        keep = True
    else:
        keep = False

    matched = list(dict.fromkeys(custom_hits + video_hits + free_hits + ai_hits + ctx_hits))
    tags = list(dict.fromkeys(tags))
    topic_ids = list(dict.fromkeys(topic_ids))
    return keep, final_cat, tags, matched, topic_ids, score


# ---- Cloud-Native Collectors (Zero RSSHub Required) ----


def _fetch_rss_task(feed: dict, timeout: int) -> tuple[dict, list[dict], str]:
    accept = "application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.8"
    try:
        raw = http_get_bytes(feed["url"], timeout=timeout, accept=accept)
        entries = parse_feed_xml(raw, max_items=int(feed.get("max_items", 12)))
        return feed, entries, ""
    except Exception as exc:
        return feed, [], str(exc)


def _fetch_github_rising_task(timeout: int) -> tuple[dict, list[dict], str]:
    """Fetch fastest-rising GitHub repos created recently, ranked by daily star velocity."""
    meta_feed = {
        "id": "github_rising_stars",
        "name": "GitHub 社区飙星榜",
        "category": "github_rising",
        "url": "https://github.com/trending",
        "source_type": "github_api",
        "always_include": True,
        "topic_id": "kw_github_rising",
    }
    now = datetime.now(timezone.utc)
    since14 = (now - timedelta(days=14)).strftime("%Y-%m-%d")
    since30 = (now - timedelta(days=30)).strftime("%Y-%m-%d")
    queries = [
        f"created:>={since14}+stars:>=80",
        f"created:>={since30}+topic:ai+stars:>=150",
    ]
    seen_repos: set[str] = set()
    entries: list[dict] = []
    errors: list[str] = []

    for q in queries:
        url = f"https://api.github.com/search/repositories?q={q}&sort=stars&order=desc&per_page=14"
        try:
            data = http_get_json(url, timeout=timeout)
            for repo in data.get("items", []):
                full_name = repo.get("full_name", "")
                if not full_name or full_name in seen_repos:
                    continue
                seen_repos.add(full_name)
                stars = int(repo.get("stargazers_count", 0))
                created_str = repo.get("created_at", "")
                pub_fmt, created_ts = parse_timestamp(created_str, int(now.timestamp()))
                age_days = max(1.0, (now.timestamp() - created_ts) / 86400.0)
                stars_per_day = max(1, round(stars / age_days))
                lang = repo.get("language") or "Open Source"
                desc = (repo.get("description") or "").strip()
                topics = repo.get("topics") or []
                summary = (
                    f"{desc} | 语言：{lang} | 标星：{stars:,}（约 +{stars_per_day}/天）"
                    if desc
                    else f"GitHub 新锐高增长开源项目（{lang}），累计 {stars:,} Stars（约 +{stars_per_day}/天）。"
                )
                title = f"{full_name}: {desc}" if desc else f"{full_name} ({lang} · {stars:,}★)"
                if len(title) > 180:
                    title = title[:179].rstrip() + "…"
                entries.append(
                    {
                        "title": title,
                        "link": repo["html_url"],
                        "source_url": repo["html_url"],
                        "raw_html": f"<p>{html.escape(desc)}</p>",
                        "summary": summary[:360],
                        "published": pub_fmt,
                        "published_ts": created_ts,
                        "meta": {
                            "repo": full_name,
                            "stars": stars,
                            "stars_per_day": stars_per_day,
                            "language": lang,
                            "topics": topics[:5],
                        },
                    }
                )
        except Exception as exc:
            errors.append(str(exc))

    # Rank by star velocity descending so truly fastest-rising projects float to top
    entries.sort(key=lambda e: (e["meta"].get("stars_per_day", 0), e["meta"].get("stars", 0)), reverse=True)
    return meta_feed, entries[:18], "; ".join(errors) if (not entries and errors) else ""


def _fetch_aigc_video_bundle(timeout: int) -> list[tuple[dict, list[dict], str]]:
    """Multi-source cloud collector specifically focused on AIGC AI video generation updates."""
    results: list[tuple[dict, list[dict], str]] = []
    now = datetime.now(timezone.utc)
    now_ts = int(now.timestamp())
    since45 = (now - timedelta(days=45)).strftime("%Y-%m-%d")

    # 1. Hugging Face Trending Text-to-Video & Image-to-Video Models API
    hf_feed = {
        "id": "hf_aigc_video_models",
        "name": "Hugging Face · AI 视频模型热榜",
        "category": "aigc_video",
        "url": "https://huggingface.co/models?pipeline_tag=text-to-video&sort=trending",
        "source_type": "hf_api",
        "always_include": True,
        "topic_id": "kw_aigc_video",
    }
    hf_entries: list[dict] = []
    hf_seen: set[str] = set()
    hf_errs: list[str] = []
    for ptag, label in (("text-to-video", "文生视频"), ("image-to-video", "图生视频")):
        u = f"https://huggingface.co/api/models?pipeline_tag={ptag}&sort=trendingScore&direction=-1&limit=7"
        try:
            models = http_get_json(u, timeout=timeout)
            for m in models:
                mid = m.get("id") or m.get("modelId") or ""
                if not mid or mid in hf_seen:
                    continue
                hf_seen.add(mid)
                likes = int(m.get("likes", 0))
                downloads = int(m.get("downloads", 0))
                pub_fmt, pub_ts = parse_timestamp(m.get("lastModified") or m.get("createdAt") or "", now_ts)
                model_url = f"https://huggingface.co/{mid}"
                summary = f"Hugging Face 热门{label}模型 {mid}，近期热度飙升（{likes:,} Likes · {downloads:,} 次下载）。"
                hf_entries.append(
                    {
                        "title": f"[{label}模型] {mid}",
                        "link": model_url,
                        "source_url": model_url,
                        "raw_html": f"<p>{html.escape(summary)}</p>",
                        "summary": summary,
                        "published": pub_fmt,
                        "published_ts": pub_ts,
                        "meta": {"likes": likes, "downloads": downloads, "pipeline": label},
                    }
                )
        except Exception as exc:
            hf_errs.append(str(exc))
    results.append((hf_feed, hf_entries[:12], "; ".join(hf_errs) if (not hf_entries and hf_errs) else ""))

    # 2. GitHub Active AI Video Repositories
    gh_video_feed = {
        "id": "github_aigc_video",
        "name": "GitHub · AIGC 视频开源项目",
        "category": "aigc_video",
        "url": "https://github.com/topics/text-to-video",
        "source_type": "github_api",
        "always_include": True,
        "topic_id": "kw_aigc_video",
    }
    gh_entries: list[dict] = []
    gh_err = ""
    try:
        q = urllib.parse.quote(
            f"(text-to-video OR image-to-video OR video-generation OR hunyuanvideo OR wan2 OR comfyui video) pushed:>={since45} stars:>=80"
        )
        data = http_get_json(
            f"https://api.github.com/search/repositories?q={q}&sort=updated&order=desc&per_page=10",
            timeout=timeout,
        )
        for repo in data.get("items", []):
            full_name = repo.get("full_name", "")
            stars = int(repo.get("stargazers_count", 0))
            pushed_fmt, pushed_ts = parse_timestamp(repo.get("pushed_at", ""), now_ts)
            _, created_ts = parse_timestamp(repo.get("created_at", ""), now_ts)
            age_days = max(1.0, (now.timestamp() - created_ts) / 86400.0)
            spd = max(1, round(stars / age_days))
            desc = (repo.get("description") or "").strip()
            lang = repo.get("language") or "Python"
            gh_entries.append(
                {
                    "title": f"{full_name}: {desc}" if desc else f"{full_name} (AI 视频生成项目)",
                    "link": repo["html_url"],
                    "source_url": repo["html_url"],
                    "raw_html": f"<p>{html.escape(desc)}</p>",
                    "summary": (desc or f"AIGC 视频方向开源项目 {full_name}")[:320],
                    "published": pushed_fmt,
                    "published_ts": pushed_ts,
                    "meta": {"repo": full_name, "stars": stars, "stars_per_day": spd, "language": lang},
                }
            )
    except Exception as exc:
        gh_err = str(exc)
    results.append((gh_video_feed, gh_entries, gh_err))

    # 3. Google News RSS (AI Video Updates - Chinese & English)
    for fid, fname, q in (
        (
            "gnews_aigc_video_zh",
            "全网资讯 · AIGC 视频中文动态",
            '("AI视频" OR "AIGC 视频" OR "文生视频" OR "图生视频" OR "可灵" OR "即梦AI" OR "海螺AI") when:7d',
        ),
        (
            "gnews_aigc_video_en",
            "Global News · AI Video Updates",
            '("AI video generation" OR "text-to-video" OR "Sora" OR "Runway Gen" OR "Kling AI" OR "Google Veo") when:7d',
        ),
    ):
        is_zh = fid.endswith("_zh")
        qs = urllib.parse.urlencode(
            {
                "q": q,
                "hl": "zh-CN" if is_zh else "en-US",
                "gl": "CN" if is_zh else "US",
                "ceid": "CN:zh-Hans" if is_zh else "US:en",
            }
        )
        feed_obj = {
            "id": fid,
            "name": fname,
            "category": "aigc_video",
            "url": f"https://news.google.com/rss/search?{qs}",
            "source_type": "google_news",
            "always_include": True,
            "topic_id": "kw_aigc_video",
            "max_items": 8,
        }
        results.append(_fetch_rss_task(feed_obj, timeout))

    return results


def _fetch_hn_and_hf_official_apis(timeout: int) -> list[tuple[dict, list[dict], str]]:
    """Replace local RSSHub HN/HF routes with direct official JSON APIs."""
    results: list[tuple[dict, list[dict], str]] = []
    now_ts = int(time.time())

    # 1. Hacker News Show HN (15+ points) & Free Tier/Open Weights
    for fid, fname, cat, url in (
        (
            "hn_show_official",
            "Hacker News · Show HN 新品精选",
            "launches",
            "https://hn.algolia.com/api/v1/search_by_date?tags=show_hn&numericFilters=points>15&hitsPerPage=15",
        ),
        (
            "hn_free_tier_official",
            "Hacker News · 免费额度与开源权重",
            "free_quota",
            "https://hn.algolia.com/api/v1/search_by_date?query=free+tier&tags=story&numericFilters=points>3&hitsPerPage=12",
        ),
    ):
        fmeta = {
            "id": fid,
            "name": fname,
            "category": cat,
            "url": url,
            "source_type": "hn_api",
            "always_include": False,
        }
        entries: list[dict] = []
        err = ""
        try:
            data = http_get_json(url, timeout=timeout)
            for hit in data.get("hits", []):
                title = (hit.get("title") or "").strip()
                oid = str(hit.get("objectID") or "")
                hn_link = f"https://news.ycombinator.com/item?id={oid}"
                target = (hit.get("url") or hn_link).strip()
                pts = int(hit.get("points") or 0)
                cmts = int(hit.get("num_comments") or 0)
                story_txt = clean_html(hit.get("story_text") or "")
                pub_fmt, pub_ts = parse_timestamp(hit.get("created_at") or "", now_ts)
                summary = story_txt or f"Hacker News 热门讨论（{pts} 赞 · {cmts} 评论），点击查看中文正文或访问原网页。"
                if title:
                    entries.append(
                        {
                            "title": title,
                            "link": target,
                            "source_url": target,
                            "raw_html": hit.get("story_text") or "",
                            "summary": summary,
                            "published": pub_fmt,
                            "published_ts": pub_ts,
                            "meta": {"points": pts, "comments": cmts, "hn_url": hn_link},
                        }
                    )
        except Exception as exc:
            err = str(exc)
        results.append((fmeta, entries, err))

    # 2. Hugging Face Daily Papers + DeepSeek / Qwen Models
    papers_meta = {
        "id": "hf_daily_papers_api",
        "name": "Hugging Face 每日热门论文",
        "category": "models",
        "url": "https://huggingface.co/papers",
        "source_type": "hf_api",
        "always_include": True,
    }
    p_entries: list[dict] = []
    p_err = ""
    try:
        papers = http_get_json("https://huggingface.co/api/daily_papers?limit=8", timeout=timeout)
        for item in papers:
            paper = item.get("paper") or {}
            pid = paper.get("id") or ""
            title = (paper.get("title") or item.get("title") or "").strip()
            summary = clean_html(paper.get("summary") or item.get("summary") or "", max_len=360)
            pub_fmt, pub_ts = parse_timestamp(item.get("publishedAt") or paper.get("publishedAt") or "", now_ts)
            url = f"https://huggingface.co/papers/{pid}" if pid else "https://huggingface.co/papers"
            if title:
                p_entries.append(
                    {
                        "title": title,
                        "link": url,
                        "source_url": url,
                        "raw_html": f"<p>{html.escape(summary)}</p>",
                        "summary": summary,
                        "published": pub_fmt,
                        "published_ts": pub_ts,
                        "meta": {"upvotes": int(paper.get("upvotes") or 0)},
                    }
                )
    except Exception as exc:
        p_err = str(exc)
    results.append((papers_meta, p_entries, p_err))

    for org, fname in (("deepseek-ai", "DeepSeek 新模型发布"), ("Qwen", "Qwen 通义千问新模型")):
        ometa = {
            "id": f"hf_{org.lower().replace('-', '_')}",
            "name": fname,
            "category": "models",
            "url": f"https://huggingface.co/{org}",
            "source_type": "hf_api",
            "always_include": True,
        }
        m_entries: list[dict] = []
        m_err = ""
        try:
            models = http_get_json(
                f"https://huggingface.co/api/models?author={org}&sort=lastModified&direction=-1&limit=4",
                timeout=timeout,
            )
            for m in models:
                mid = m.get("id") or ""
                if not mid:
                    continue
                pub_fmt, pub_ts = parse_timestamp(m.get("lastModified") or m.get("createdAt") or "", now_ts)
                likes = int(m.get("likes") or 0)
                downloads = int(m.get("downloads") or 0)
                ptag = m.get("pipeline_tag") or "model"
                url = f"https://huggingface.co/{mid}"
                summary = f"{fname} 开源模型更新：{mid}（任务类型：{ptag}，{likes:,} Likes · {downloads:,} 下载）。"
                m_entries.append(
                    {
                        "title": f"{mid} ({ptag})",
                        "link": url,
                        "source_url": url,
                        "raw_html": f"<p>{html.escape(summary)}</p>",
                        "summary": summary,
                        "published": pub_fmt,
                        "published_ts": pub_ts,
                        "meta": {"likes": likes, "downloads": downloads, "pipeline": ptag},
                    }
                )
        except Exception as exc:
            m_err = str(exc)
        results.append((ometa, m_entries, m_err))

    return results


def _fetch_custom_keyword_task(kw_obj: dict, timeout: int) -> tuple[dict, list[dict], str]:
    """Actively collect fresh stories & repos for a user-defined custom keyword."""
    query = str(kw_obj.get("query", "")).strip()
    name = str(kw_obj.get("name", query)).strip()
    topic_id = kw_obj["id"]
    fmeta = {
        "id": f"kw_search_{topic_id}",
        "name": f"关键词追踪 · {name}",
        "category": "launches",
        "url": f"https://news.google.com/search?q={urllib.parse.quote(query)}",
        "source_type": "keyword_search",
        "always_include": True,
        "topic_id": topic_id,
    }
    now_ts = int(time.time())
    entries: list[dict] = []
    errors: list[str] = []

    # 1. Google News RSS for the keyword
    try:
        has_zh = bool(re.search(r"[\u4e00-\u9fff]", query))
        qs = urllib.parse.urlencode(
            {
                "q": f"{query} when:7d",
                "hl": "zh-CN" if has_zh else "en-US",
                "gl": "CN" if has_zh else "US",
                "ceid": "CN:zh-Hans" if has_zh else "US:en",
            }
        )
        raw = http_get_bytes(f"https://news.google.com/rss/search?{qs}", timeout=timeout)
        entries.extend(parse_feed_xml(raw, max_items=6))
    except Exception as exc:
        errors.append(str(exc))

    # 2. GitHub recent repos for the keyword
    try:
        since30 = (datetime.now(timezone.utc) - timedelta(days=30)).strftime("%Y-%m-%d")
        gq = urllib.parse.quote(f"{query} pushed:>={since30}")
        data = http_get_json(
            f"https://api.github.com/search/repositories?q={gq}&sort=stars&order=desc&per_page=4",
            timeout=timeout,
        )
        for repo in data.get("items", []):
            full_name = repo.get("full_name", "")
            stars = int(repo.get("stargazers_count", 0))
            pub_fmt, pub_ts = parse_timestamp(repo.get("pushed_at", ""), now_ts)
            desc = (repo.get("description") or "").strip()
            entries.append(
                {
                    "title": f"{full_name}: {desc}" if desc else full_name,
                    "link": repo["html_url"],
                    "source_url": repo["html_url"],
                    "raw_html": f"<p>{html.escape(desc)}</p>",
                    "summary": (desc or f"命中关键词「{name}」的 GitHub 开源项目")[:300],
                    "published": pub_fmt,
                    "published_ts": pub_ts,
                    "meta": {"repo": full_name, "stars": stars, "language": repo.get("language") or ""},
                }
            )
    except Exception as exc:
        errors.append(str(exc))

    return fmeta, entries, "; ".join(errors) if (not entries and errors) else ""


def _enrich_item_task(row: tuple, timeout: int, fetch_full: bool, translate_zh: bool) -> tuple:
    item_id, title, link, source_url, raw_html, summary = row
    target_url = source_url or extract_target_url(link, raw_html)
    if fetch_full:
        blocks = fetch_full_blocks(target_url, raw_html, timeout=timeout)
    else:
        blocks = [("p", summary)] if summary else []

    title_zh, summary_zh, content_html_zh, translated_ok = translate_blocks_to_html(
        title=title,
        blocks=blocks,
        fallback_summary=summary,
        translate_enabled=translate_zh,
    )
    flag = 1 if (not translate_zh or translated_ok) else 0
    return item_id, target_url, title_zh, summary_zh, content_html_zh, flag


def enrich_pending(conn: sqlite3.Connection, cfg: dict, batch_size: int = 24, max_attempts: int = 2) -> tuple[int, int]:
    fetch_full = bool(cfg.get("fetch_full_text", True))
    translate_zh = bool(cfg.get("translate_to_chinese", True))
    workers = max(2, min(8, int(cfg.get("enrich_workers", 6))))
    timeout = min(8, int(cfg.get("request_timeout_seconds", 12)))

    rows = conn.execute(
        """
        SELECT id, title, link, source_url, raw_html, summary
        FROM items
        WHERE is_enriched = 0 AND enrich_attempts < ?
        ORDER BY published_ts DESC, score DESC
        LIMIT ?
        """,
        (max_attempts, batch_size),
    ).fetchall()
    if not rows:
        return 0, 0

    processed = 0
    succeeded = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(_enrich_item_task, r, timeout, fetch_full, translate_zh) for r in rows]
        for fut in as_completed(futures):
            try:
                item_id, target_url, title_zh, summary_zh, content_html_zh, flag = fut.result()
                conn.execute(
                    """
                    UPDATE items
                    SET source_url = ?,
                        title_zh = ?,
                        summary_zh = ?,
                        content_html_zh = ?,
                        is_enriched = ?,
                        enrich_attempts = enrich_attempts + 1
                    WHERE id = ?
                    """,
                    (target_url, title_zh, summary_zh, content_html_zh, flag, item_id),
                )
                conn.commit()
                processed += 1
                if flag == 1:
                    succeeded += 1
            except Exception:
                continue
    return processed, succeeded


def enrich_single_item(item_id: str, cfg: dict | None = None) -> dict | None:
    cfg = cfg or load_config()
    conn = open_db()
    try:
        init_db(conn)
        row = conn.execute(
            "SELECT id, title, link, source_url, raw_html, summary FROM items WHERE id = ?",
            (item_id,),
        ).fetchone()
        if not row:
            return None
        _, target_url, title_zh, summary_zh, content_html_zh, flag = _enrich_item_task(
            row,
            timeout=8,
            fetch_full=bool(cfg.get("fetch_full_text", True)),
            translate_zh=bool(cfg.get("translate_to_chinese", True)),
        )
        conn.execute(
            """
            UPDATE items
            SET source_url = ?, title_zh = ?, summary_zh = ?, content_html_zh = ?,
                is_enriched = ?, enrich_attempts = enrich_attempts + 1
            WHERE id = ?
            """,
            (target_url, title_zh, summary_zh, content_html_zh, flag, item_id),
        )
        conn.commit()
        export_static_outputs(conn, cfg)
        return {
            "id": item_id,
            "source_url": target_url,
            "title_zh": title_zh,
            "summary_zh": summary_zh,
            "content_html_zh": content_html_zh,
            "is_enriched": bool(flag),
        }
    finally:
        conn.close()


SOURCE_AUTHORITY: dict[str, int] = {
    "openai_news": 32,
    "google_ai_blog": 30,
    "hf_blog": 27,
    "hf_daily_papers_api": 26,
    "hf_deepseek_ai": 30,
    "hf_qwen": 28,
    "hf_aigc_video_models": 26,
    "github_rising_stars": 26,
    "github_aigc_video": 24,
    "github_blog": 24,
    "cloudflare_blog": 24,
    "producthunt_feed": 22,
    "hn_show_official": 22,
    "hn_free_tier_official": 21,
    "qbitai_rss": 20,
    "gnews_aigc_video_zh": 18,
    "gnews_aigc_video_en": 19,
    "v2ex_rss": 16,
}


def compute_heat_and_exposure(items: list[dict], now_ts: int) -> None:
    """Compute composite heat_score (authority + engagement + cross-source exposure + freshness)."""
    # 1. Cross-source exposure: count how many distinct feeds mention the same salient entity/tokens
    token_feeds: dict[str, set[str]] = {}
    item_tokens: list[set[str]] = []
    stop_tokens = {
        "the", "and", "for", "with", "from", "that", "this", "into", "your", "our",
        "new", "open", "source", "model", "models", "video", "generation", "free",
        "how", "what", "why", "using", "about", "more", "now", "are", "you", "can",
    }
    for it in items:
        raw_text = f"{it.get('title', '')} {it.get('title_zh', '')}".lower()
        en_toks = {t for t in re.findall(r"[a-z][a-z0-9-]{3,}", raw_text) if t not in stop_tokens}
        zh_toks = set(re.findall(r"[\u4e00-\u9fff]{2,4}", it.get("title_zh", "")))
        toks = en_toks | zh_toks
        item_tokens.append(toks)
        fid = it.get("feed_id", "")
        for t in toks:
            token_feeds.setdefault(t, set()).add(fid)

    for it, toks in zip(items, item_tokens):
        meta = it.get("meta") or {}
        fid = it.get("feed_id", "")
        authority = SOURCE_AUTHORITY.get(fid, 17)

        # Engagement / click proxy from public signals (HN points/comments, HF likes/downloads, GitHub stars)
        engagement = 0.0
        stars = int(meta.get("stars") or 0)
        spd = int(meta.get("stars_per_day") or 0)
        likes = int(meta.get("likes") or 0)
        downloads = int(meta.get("downloads") or 0)
        points = int(meta.get("points") or 0)
        comments = int(meta.get("comments") or 0)
        upvotes = int(meta.get("upvotes") or 0)

        if stars > 0:
            engagement += min(16.0, (stars ** 0.30) * 0.75)
        if spd > 0:
            engagement += min(10.0, (spd ** 0.35) * 0.55)
        if likes > 0:
            engagement += min(20.0, (likes ** 0.42) * 1.4)
        if downloads > 0:
            engagement += min(10.0, (downloads ** 0.22) * 0.6)
        if points > 0 or comments > 0:
            engagement += min(26.0, (points * 0.14) + (comments * 0.18))
        if upvotes > 0:
            engagement += min(22.0, upvotes * 0.35)
        engagement = min(26.0, engagement)

        # Official AI lab blogs do not expose click counts; grant baseline reach proportional to lab notability
        if engagement == 0.0 and authority >= 26:
            engagement = 14.0
        elif engagement == 0.0 and authority >= 20:
            engagement = 9.0

        # Cross-source exposure: highest distinct feed count sharing a topic token
        max_cross = 1
        for t in toks:
            cnt = len(token_feeds.get(t, ()))
            if cnt > max_cross:
                max_cross = cnt
        exposure = min(20.0, max(0, max_cross - 1) * 5.5)

        # Freshness decay (recent 24h gets full boost, decays gently over 14 days)
        age_hours = max(0.0, (now_ts - int(it.get("published_ts") or now_ts)) / 3600.0)
        if age_hours <= 24:
            freshness = 22.0
        elif age_hours <= 72:
            freshness = 16.0
        elif age_hours <= 168:
            freshness = 10.0
        else:
            freshness = max(2.0, 8.0 - (age_hours - 168) / 120.0)

        # Keyword relevance nudge
        rule_bonus = min(12.0, float(it.get("score") or 0) * 0.35)

        raw_heat = authority + engagement + exposure + freshness + rule_bonus
        heat_score = int(max(42, min(99, round(raw_heat))))
        it["heat_score"] = heat_score
        it["exposure_feeds"] = max_cross


def export_static_outputs(conn: sqlite3.Connection, cfg: dict) -> dict:
    """Export frontend/data/feed.json and frontend/rss.xml for static PWA hosting."""
    FRONTEND_DATA_DIR.mkdir(parents=True, exist_ok=True)
    max_keep = int(cfg.get("max_items_keep", 220))
    now_ts = int(time.time())
    today_cutoff = now_ts - 48 * 3600

    rows = conn.execute(
        """
        SELECT id, feed_id, feed_name, category, title, title_zh, source_url,
               summary, summary_zh, content_html_zh, published, published_ts,
               first_seen_ts, tags, matched_keywords, topic_ids, meta, score, is_enriched
        FROM items
        ORDER BY published_ts DESC, score DESC
        LIMIT ?
        """,
        (max_keep,),
    ).fetchall()

    feed_rows = conn.execute(
        """
        SELECT feed_id, feed_name, url, category, source_type,
               last_status, last_error, last_fetched_at, item_count
        FROM feed_status
        ORDER BY category, feed_name
        """
    ).fetchall()

    items: list[dict] = []
    counts = {
        "total_items": 0,
        "today_items": 0,
        "github_rising_items": 0,
        "aigc_video_items": 0,
        "free_quota_items": 0,
        "launches_items": 0,
        "models_items": 0,
        "translated_items": 0,
        "pending_translate": 0,
    }

    for r in rows:
        tags = json.loads(r[13] or "[]")
        kws = json.loads(r[14] or "[]")
        tids = json.loads(r[15] or "[]")
        meta = json.loads(r[16] or "{}")
        pub_ts = int(r[11])
        first_ts = int(r[12])
        is_today = pub_ts >= today_cutoff
        is_enr = bool(r[18])
        cat = r[3]

        counts["total_items"] += 1
        if is_today:
            counts["today_items"] += 1
        if cat == "github_rising" or "github_rising" in tags:
            counts["github_rising_items"] += 1
        if cat == "aigc_video" or "aigc_video" in tags:
            counts["aigc_video_items"] += 1
        if cat == "free_quota" or "free_quota" in tags:
            counts["free_quota_items"] += 1
        if cat == "launches":
            counts["launches_items"] += 1
        if cat == "models":
            counts["models_items"] += 1
        if is_enr:
            counts["translated_items"] += 1
        else:
            counts["pending_translate"] += 1

        items.append(
            {
                "id": r[0],
                "feed_id": r[1],
                "feed_name": r[2],
                "category": cat,
                "title": r[4],
                "title_zh": r[5] or r[4],
                "source_url": r[6],
                "summary": r[7],
                "summary_zh": r[8] or r[7],
                "content_html_zh": r[9] or f"<p>{html.escape(r[8] or r[7])}</p>",
                "published": r[10],
                "published_ts": pub_ts,
                "first_seen_ts": first_ts,
                "is_today": is_today,
                "tags": tags,
                "matched_keywords": kws[:8],
                "topic_ids": tids,
                "meta": meta,
                "score": int(r[17]),
                "is_enriched": is_enr,
            }
        )

    compute_heat_and_exposure(items, now_ts)
    # Default canonical ordering: GitHub items carry stars for star sort; overall feed ordered by heat_score & recency
    items.sort(key=lambda x: (x.get("heat_score", 0), x.get("published_ts", 0)), reverse=True)

    feeds = [
        {
            "feed_id": f[0],
            "feed_name": f[1],
            "url": f[2],
            "category": f[3],
            "source_type": f[4],
            "last_status": f[5],
            "last_error": f[6],
            "last_fetched_at": int(f[7]),
            "item_count": int(f[8]),
        }
        for f in feed_rows
    ]
    counts["total_feeds"] = len(feeds)
    counts["ok_feeds"] = sum(1 for f in feeds if f["last_status"] == "ok")

    payload = {
        "app_name": cfg.get("app_name", "AI 情报站"),
        "generated_at": format_bj_time(now_ts),
        "generated_ts": now_ts,
        "keyword_topics": cfg.get("custom_keywords", []),
        "stats": counts,
        "feeds": feeds,
        "items": items,
    }
    FRONTEND_FEED_JSON.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    # Also export a clean Chinese RSS 2.0 feed for external RSS readers
    now_rfc = format_datetime(datetime.now(timezone.utc))
    rss_lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/">',
        "  <channel>",
        f"    <title>{escape(cfg.get('app_name', 'AI 情报站'))} · 每日中文精选</title>",
        "    <description>GitHub 近期飙星项目、AIGC 视频创作、AI 新品与免费额度每日全中文情报流</description>",
        f"    <lastBuildDate>{escape(now_rfc)}</lastBuildDate>",
    ]
    for it in items[:60]:
        pub_rfc = format_datetime(datetime.fromtimestamp(it["published_ts"], tz=timezone.utc))
        body = (
            f'<p><strong>来源：</strong>{escape(it["feed_name"])} | '
            f'<a href="{escape(it["source_url"])}">访问原网站</a></p>\n'
            f'{it["content_html_zh"]}'
        ).replace("]]>", "]]]]><![CDATA[>")
        rss_lines.extend(
            [
                "    <item>",
                f"      <title>{escape(it['title_zh'])}</title>",
                f"      <link>{escape(it['source_url'])}</link>",
                f'      <guid isPermaLink="false">{escape(it["id"])}</guid>',
                f"      <pubDate>{escape(pub_rfc)}</pubDate>",
                f"      <description><![CDATA[{body}]]></description>",
                "    </item>",
            ]
        )
    rss_lines.extend(["  </channel>", "</rss>"])
    FRONTEND_RSS_XML.write_text("\n".join(rss_lines), encoding="utf-8")
    return payload


def run_collection(drain_all: bool = True) -> dict:
    """Run full cloud-native collection, Chinese translation, and static JSON/RSS build."""
    cfg = load_config()
    rules = cfg.get("rules", {})
    custom_keywords = cfg.get("custom_keywords", [])
    timeout = int(cfg.get("request_timeout_seconds", 12))
    now_ts = int(time.time())

    conn = open_db()
    init_db(conn)
    seeded = seed_db_from_static_json(conn)

    # Collect from all cloud-native sources in parallel
    all_results: list[tuple[dict, list[dict], str]] = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = []
        for feed in cfg.get("native_feeds", []):
            futs.append(pool.submit(_fetch_rss_task, feed, timeout))
        futs.append(pool.submit(_fetch_github_rising_task, timeout))
        for kw_obj in custom_keywords:
            if kw_obj.get("enabled", True) and kw_obj.get("type", "custom") == "custom":
                futs.append(pool.submit(_fetch_custom_keyword_task, kw_obj, timeout))

        f_video = pool.submit(_fetch_aigc_video_bundle, timeout)
        f_apis = pool.submit(_fetch_hn_and_hf_official_apis, timeout)

        for fut in as_completed(futs):
            try:
                all_results.append(fut.result())
            except Exception:
                continue
        all_results.extend(f_video.result())
        all_results.extend(f_apis.result())

    saved = 0
    for feed, parsed, err in all_results:
        status = "error" if err else "ok"
        kept = 0
        for entry in parsed:
            keep, cat, tags, matched, topic_ids, score = classify_entry(
                entry, feed, rules, custom_keywords
            )
            if not keep:
                continue
            kept += 1
            uid = hashlib.sha256(
                f"{entry['source_url']}|{entry['title']}".encode("utf-8")
            ).hexdigest()[:24]
            conn.execute(
                """
                INSERT INTO items (
                    id, feed_id, feed_name, category, title, link, source_url,
                    summary, raw_html, published, published_ts, first_seen_ts, fetched_at,
                    tags, matched_keywords, topic_ids, meta, score
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    category=excluded.category,
                    tags=excluded.tags,
                    matched_keywords=excluded.matched_keywords,
                    topic_ids=excluded.topic_ids,
                    meta=CASE WHEN excluded.meta != '{}' THEN excluded.meta ELSE items.meta END,
                    score=excluded.score,
                    fetched_at=excluded.fetched_at
                """,
                (
                    uid,
                    feed["id"],
                    feed["name"],
                    cat,
                    entry["title"],
                    entry["link"],
                    entry["source_url"],
                    entry.get("summary", ""),
                    entry.get("raw_html", ""),
                    entry["published"],
                    int(entry["published_ts"]),
                    now_ts,
                    now_ts,
                    json.dumps(tags, ensure_ascii=False),
                    json.dumps(matched, ensure_ascii=False),
                    json.dumps(topic_ids, ensure_ascii=False),
                    json.dumps(entry.get("meta") or {}, ensure_ascii=False),
                    int(score),
                ),
            )
            saved += 1

        conn.execute(
            """
            INSERT INTO feed_status (
                feed_id, feed_name, url, category, source_type,
                last_status, last_error, last_fetched_at, item_count
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(feed_id) DO UPDATE SET
                feed_name=excluded.feed_name,
                url=excluded.url,
                category=excluded.category,
                source_type=excluded.source_type,
                last_status=excluded.last_status,
                last_error=excluded.last_error,
                last_fetched_at=excluded.last_fetched_at,
                item_count=excluded.item_count
            """,
            (
                feed["id"],
                feed["name"],
                feed["url"],
                feed["category"],
                feed.get("source_type", "native_rss"),
                status,
                (err or "")[:280],
                now_ts,
                kept,
            ),
        )
    conn.commit()

    # Prune oldest items beyond max_items_keep * 1.4 so DB stays lean
    max_store = int(cfg.get("max_items_keep", 220) * 1.4)
    conn.execute(
        """
        DELETE FROM items WHERE id NOT IN (
            SELECT id FROM items ORDER BY published_ts DESC, score DESC LIMIT ?
        )
        """,
        (max_store,),
    )
    conn.commit()

    # Translate pending items
    total_translated = 0
    if drain_all:
        while True:
            proc, succ = enrich_pending(conn, cfg, batch_size=24)
            total_translated += succ
            if proc == 0:
                break
            export_static_outputs(conn, cfg)
    else:
        _, total_translated = enrich_pending(conn, cfg, batch_size=20)

    payload = export_static_outputs(conn, cfg)
    conn.close()
    return {
        "seeded": seeded,
        "saved_items": saved,
        "newly_translated": total_translated,
        "stats": payload["stats"],
        "generated_at": payload["generated_at"],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="AI Info Hub Cloud Collector")
    parser.add_argument("--quick", action="store_true", help="Only translate first batch")
    args = parser.parse_args()
    summary = run_collection(drain_all=not args.quick)
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
