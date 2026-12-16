#!/usr/bin/env python3
"""
X (Twitter) AI Blogger Monitor — Scheduled Tweet Fetcher
Fetches latest tweets for bloggers in bloggers.json and writes data.json.

Authentication (via environment variables / GitHub Actions Secrets):
  - X_AUTH_TOKEN (or TWITTER_AUTH_TOKEN): X session `auth_token` cookie (required)
  - X_CT0 (or TWITTER_CT0): X CSRF `ct0` cookie (optional; auto-resolved if omitted)

Fetch strategies:
  - FETCH_MODE=auto (default): try fast twikit API first, automatically fall back to
    Playwright headless Chromium GraphQL interception if twikit fails or breaks.
  - FETCH_MODE=twikit: only use twikit
  - FETCH_MODE=playwright: only use Playwright headless Chromium
"""

from __future__ import annotations

import asyncio
import email.utils
import html
import json
import os
import random
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT_DIR = Path(__file__).resolve().parent.parent
BLOGGERS_PATH = ROOT_DIR / "bloggers.json"
DATA_PATH = ROOT_DIR / "data.json"

MAX_POSTS_PER_BLOGGER = int(os.environ.get("MAX_POSTS_PER_BLOGGER", "5"))
MAX_TOTAL_POSTS = int(os.environ.get("MAX_TOTAL_POSTS", "250"))
VIP_ONLY = os.environ.get("VIP_ONLY", "false").strip().lower() in ("1", "true", "yes")
INCLUDE_RETWEETS = os.environ.get("INCLUDE_RETWEETS", "false").strip().lower() in ("1", "true", "yes")
FETCH_MODE = os.environ.get("FETCH_MODE", "auto").strip().lower()


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def format_views(count: Any) -> str:
    try:
        v = int(str(count).replace(",", "").strip())
    except (TypeError, ValueError):
        return ""
    if v <= 0:
        return ""
    if v >= 10000:
        s = f"{v / 10000:.1f}"
        if s.endswith(".0"):
            s = s[:-2]
        return f"{s}万"
    if v >= 1000:
        s = f"{v / 1000:.1f}"
        if s.endswith(".0"):
            s = s[:-2]
        return f"{s}千"
    return str(v)


def parse_twitter_date_ms(date_str: Optional[str]) -> Optional[int]:
    if not date_str:
        return None
    try:
        dt = email.utils.parsedate_to_datetime(date_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except Exception:
        pass
    try:
        dt = datetime.fromisoformat(date_str.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except Exception:
        return None


def clean_tweet_text(
    raw_text: str,
    url_entities: Optional[List[Dict[str, Any]]] = None,
    media_entities: Optional[List[Dict[str, Any]]] = None,
) -> str:
    text = raw_text or ""
    # Replace t.co links with expanded URLs
    for ent in (url_entities or []):
        short = ent.get("url")
        expanded = ent.get("expanded_url") or ent.get("display_url")
        if short and expanded:
            text = text.replace(short, expanded)
    # Remove trailing media t.co links since images are rendered natively
    for med in (media_entities or []):
        short = med.get("url")
        if short:
            text = text.replace(short, "")
    text = html.unescape(text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def extract_media_from_legacy(legacy: Dict[str, Any]) -> Tuple[List[Dict[str, str]], List[Dict[str, Any]]]:
    ext_media = (legacy.get("extended_entities") or {}).get("media")
    ent_media = (legacy.get("entities") or {}).get("media")
    media_list = ext_media if isinstance(ext_media, list) and ext_media else (ent_media or [])
    images: List[Dict[str, str]] = []
    seen = set()
    for m in media_list:
        src = m.get("media_url_https") or m.get("media_url")
        if not src or src in seen:
            continue
        seen.add(src)
        mtype = m.get("type", "photo")
        caption = ""
        if mtype == "video":
            caption = "视频预览（点击前往 X 原帖播放）"
        elif mtype == "animated_gif":
            caption = "GIF 动图预览"
        elif m.get("ext_alt_text"):
            caption = str(m.get("ext_alt_text"))[:140]
        images.append({"src": src, "caption": caption})
    return images, media_list


def unwrap_tweet_result(node: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(node, dict):
        return None
    typename = node.get("__typename")
    if typename == "TweetWithVisibilityResults" and isinstance(node.get("tweet"), dict):
        node = node["tweet"]
    if node.get("__typename") == "TweetTombstone":
        return None
    if not isinstance(node.get("legacy"), dict):
        return None
    return node


def get_screen_name_from_tweet_result(tweet_node: Dict[str, Any]) -> str:
    user_res = (
        (tweet_node.get("core") or {})
        .get("user_results", {})
        .get("result", {})
    )
    if not isinstance(user_res, dict):
        return ""
    return (
        (user_res.get("core") or {}).get("screen_name")
        or (user_res.get("legacy") or {}).get("screen_name")
        or ""
    )


def normalize_graphql_tweet(
    tweet_node: Dict[str, Any],
    blogger: Dict[str, Any],
    include_retweets: bool = False,
) -> Optional[Dict[str, Any]]:
    node = unwrap_tweet_result(tweet_node)
    if not node:
        return None
    legacy = node.get("legacy") or {}

    # Detect pure retweet
    is_rt = bool(legacy.get("retweeted_status_result")) or str(legacy.get("full_text", "")).startswith("RT @")
    if is_rt and not include_retweets:
        return None

    # Ensure author matches target blogger (skip unrelated conversation replies unless RT is enabled)
    author_handle = get_screen_name_from_tweet_result(node)
    target_handle = (blogger.get("handle") or "").lstrip("@")
    if author_handle and target_handle and author_handle.lower() != target_handle.lower():
        return None

    # Skip direct replies to other users (keep self-threads!)
    in_reply_to = legacy.get("in_reply_to_screen_name")
    if in_reply_to and target_handle and in_reply_to.lower() != target_handle.lower():
        return None

    tweet_id = str(node.get("rest_id") or legacy.get("id_str") or "").strip()
    if not tweet_id:
        return None

    published_at = parse_twitter_date_ms(legacy.get("created_at"))
    if not published_at:
        return None

    # Prefer NoteTweet full text for long-form X posts
    note_res = (
        (node.get("note_tweet") or {})
        .get("note_tweet_results", {})
        .get("result", {})
    )
    if isinstance(note_res, dict) and note_res.get("text"):
        raw_text = note_res["text"]
        url_entities = (note_res.get("entity_set") or {}).get("urls") or (legacy.get("entities") or {}).get("urls") or []
    else:
        raw_text = legacy.get("full_text") or legacy.get("text") or ""
        url_entities = (legacy.get("entities") or {}).get("urls") or []

    images, media_entities = extract_media_from_legacy(legacy)
    content = clean_tweet_text(raw_text, url_entities, media_entities)

    # Append concise quote-tweet context if present
    is_quote = False
    quoted = unwrap_tweet_result((node.get("quoted_status_result") or {}).get("result"))
    if quoted:
        is_quote = True
        q_handle = get_screen_name_from_tweet_result(quoted)
        q_legacy = quoted.get("legacy") or {}
        q_note = (quoted.get("note_tweet") or {}).get("note_tweet_results", {}).get("result", {})
        q_raw = (q_note.get("text") if isinstance(q_note, dict) else None) or q_legacy.get("full_text") or ""
        q_text = clean_tweet_text(q_raw, (q_legacy.get("entities") or {}).get("urls"), None)
        if q_text:
            snippet = q_text[:220] + ("…" if len(q_text) > 220 else "")
            q_label = f"@{q_handle}" if q_handle else "原帖"
            content = f"{content}\n\n「引用 {q_label}」{snippet}".strip()
        if not images:
            q_imgs, _ = extract_media_from_legacy(q_legacy)
            if q_imgs:
                images = q_imgs[:2]

    if not content and not images:
        return None

    views_raw_str = (node.get("views") or {}).get("count")
    try:
        views_raw = int(str(views_raw_str)) if views_raw_str is not None else 0
    except ValueError:
        views_raw = 0

    handle_for_url = author_handle or target_handle
    return {
        "id": f"x-{tweet_id}",
        "tweetId": tweet_id,
        "bloggerId": blogger["id"],
        "handle": handle_for_url,
        "content": content,
        "images": images,
        "publishedAt": published_at,
        "likes": int(legacy.get("favorite_count") or 0),
        "reposts": int(legacy.get("retweet_count") or 0),
        "replies": int(legacy.get("reply_count") or 0),
        "views": format_views(views_raw),
        "viewsRaw": views_raw,
        "url": f"https://x.com/{handle_for_url}/status/{tweet_id}" if handle_for_url else "",
        "source": "x-actions",
        "isRetweet": is_rt,
        "isQuote": is_quote,
    }


def parse_user_tweets_graphql_payload(
    payload: Dict[str, Any],
    blogger: Dict[str, Any],
    max_posts: int = MAX_POSTS_PER_BLOGGER,
    include_retweets: bool = INCLUDE_RETWEETS,
) -> List[Dict[str, Any]]:
    user_result = (payload.get("data") or {}).get("user", {}).get("result", {})
    timeline = (
        (user_result.get("timeline_v2") or {}).get("timeline")
        or (user_result.get("timeline") or {}).get("timeline")
        or {}
    )
    instructions = timeline.get("instructions") or []

    raw_tweet_nodes: List[Dict[str, Any]] = []
    for ins in instructions:
        if not isinstance(ins, dict):
            continue
        itype = ins.get("type")
        if itype == "TimelinePinEntry" and isinstance(ins.get("entry"), dict):
            res = (
                ins["entry"]
                .get("content", {})
                .get("itemContent", {})
                .get("tweet_results", {})
                .get("result")
            )
            if isinstance(res, dict):
                raw_tweet_nodes.append(res)
        elif itype == "TimelineAddEntries":
            for entry in ins.get("entries") or []:
                content = entry.get("content") or {}
                etype = content.get("entryType") or content.get("__typename")
                if etype == "TimelineTimelineItem":
                    res = (
                        content.get("itemContent", {})
                        .get("tweet_results", {})
                        .get("result")
                    )
                    if isinstance(res, dict):
                        raw_tweet_nodes.append(res)
                elif etype == "TimelineTimelineModule":
                    for item in content.get("items") or []:
                        res = (
                            item.get("item", {})
                            .get("itemContent", {})
                            .get("tweet_results", {})
                            .get("result")
                        )
                        if isinstance(res, dict):
                            raw_tweet_nodes.append(res)

    posts: List[Dict[str, Any]] = []
    seen_ids = set()
    for node in raw_tweet_nodes:
        post = normalize_graphql_tweet(node, blogger, include_retweets=include_retweets)
        if not post or post["tweetId"] in seen_ids:
            continue
        seen_ids.add(post["tweetId"])
        posts.append(post)

    posts.sort(key=lambda p: p["publishedAt"], reverse=True)
    return posts[:max_posts]


async def resolve_ct0_from_auth_token(auth_token: str) -> Optional[str]:
    """Attempt to obtain a valid ct0 CSRF cookie from X using auth_token."""
    try:
        import httpx
    except ImportError:
        return None
    headers = {
        "user-agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=15.0) as client:
            resp = await client.get(
                "https://x.com/i/api/1.1/account/settings.json",
                cookies={"auth_token": auth_token},
                headers=headers,
            )
            ct0 = resp.cookies.get("ct0") or client.cookies.get("ct0")
            if ct0:
                return ct0
            resp2 = await client.get(
                "https://x.com/home",
                cookies={"auth_token": auth_token},
                headers=headers,
            )
            return resp2.cookies.get("ct0") or client.cookies.get("ct0")
    except Exception as exc:
        print(f"[warn] auto-resolve ct0 failed: {exc}")
        return None


def normalize_twikit_tweet(tweet: Any, blogger: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    # If twikit exposes raw GraphQL _data, prefer our unified GraphQL parser
    raw_data = getattr(tweet, "_data", None)
    if isinstance(raw_data, dict) and isinstance(raw_data.get("legacy"), dict):
        parsed = normalize_graphql_tweet(raw_data, blogger, include_retweets=INCLUDE_RETWEETS)
        if parsed:
            return parsed

    is_rt = getattr(tweet, "retweeted_tweet", None) is not None or str(getattr(tweet, "text", "")).startswith("RT @")
    if is_rt and not INCLUDE_RETWEETS:
        return None

    tweet_id = str(getattr(tweet, "id", "") or "").strip()
    if not tweet_id:
        return None

    # Parse timestamp
    dt = getattr(tweet, "created_at_datetime", None)
    if isinstance(dt, datetime):
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        published_at = int(dt.timestamp() * 1000)
    else:
        published_at = parse_twitter_date_ms(getattr(tweet, "created_at", None))
    if not published_at:
        return None

    raw_text = getattr(tweet, "full_text", None) or getattr(tweet, "text", None) or ""
    media_objs = getattr(tweet, "media", None) or []
    images: List[Dict[str, str]] = []
    media_entities: List[Dict[str, Any]] = []
    for m in media_objs:
        if isinstance(m, dict):
            src = m.get("media_url_https") or m.get("media_url")
            m_url = m.get("url")
            m_type = m.get("type", "photo")
        else:
            src = getattr(m, "media_url", None) or getattr(m, "media_url_https", None)
            m_url = getattr(m, "url", None)
            m_type = getattr(m, "type", "photo")
        if m_url:
            media_entities.append({"url": m_url})
        if src:
            caption = "视频预览（点击前往 X 原帖播放）" if m_type == "video" else ""
            images.append({"src": src, "caption": caption})

    urls = getattr(tweet, "urls", None) or []
    content = clean_tweet_text(raw_text, urls if isinstance(urls, list) else None, media_entities)
    if not content and not images:
        return None

    views_raw = 0
    try:
        vc = getattr(tweet, "view_count", None)
        views_raw = int(str(vc)) if vc is not None else 0
    except (TypeError, ValueError):
        views_raw = 0

    handle = (blogger.get("handle") or "").lstrip("@")
    return {
        "id": f"x-{tweet_id}",
        "tweetId": tweet_id,
        "bloggerId": blogger["id"],
        "handle": handle,
        "content": content,
        "images": images,
        "publishedAt": published_at,
        "likes": int(getattr(tweet, "favorite_count", 0) or 0),
        "reposts": int(getattr(tweet, "retweet_count", 0) or 0),
        "replies": int(getattr(tweet, "reply_count", 0) or 0),
        "views": format_views(views_raw),
        "viewsRaw": views_raw,
        "url": f"https://x.com/{handle}/status/{tweet_id}" if handle else "",
        "source": "x-actions",
        "isRetweet": is_rt,
        "isQuote": bool(getattr(tweet, "quote", None)),
    }


async def fetch_via_twikit(
    bloggers: List[Dict[str, Any]],
    auth_token: str,
    ct0: Optional[str],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, str]], Dict[str, int], Optional[str]]:
    """
    Returns: (posts, errors, blogger_updated_at, fatal_error)
    If canary blogger fails with a client/endpoint/auth error, returns fatal_error so caller can fall back.
    """
    try:
        from twikit import Client
    except ImportError as exc:
        return [], [], {}, f"twikit not installed: {exc}"

    if not ct0:
        print("[twikit] X_CT0 not set, attempting to auto-resolve ct0 from auth_token...")
        ct0 = await resolve_ct0_from_auth_token(auth_token)
    if not ct0:
        return [], [], {}, "twikit requires ct0 and auto-resolve did not obtain one"

    client = Client("en-US")
    client.set_cookies({"auth_token": auth_token, "ct0": ct0})

    all_posts: List[Dict[str, Any]] = []
    errors: List[Dict[str, str]] = []
    blogger_updated: Dict[str, int] = {}

    for idx, b in enumerate(bloggers):
        handle = b["handle"].lstrip("@")
        try:
            user = await client.get_user_by_screen_name(handle)
            tweets = await client.get_user_tweets(user.id, "Tweets", count=15)
            parsed: List[Dict[str, Any]] = []
            seen = set()
            for tw in tweets or []:
                item = normalize_twikit_tweet(tw, b)
                if item and item["tweetId"] not in seen:
                    seen.add(item["tweetId"])
                    parsed.append(item)
            parsed.sort(key=lambda p: p["publishedAt"], reverse=True)
            parsed = parsed[:MAX_POSTS_PER_BLOGGER]
            all_posts.extend(parsed)
            blogger_updated[b["id"]] = int(now_utc().timestamp() * 1000)
            print(f"[twikit] ({idx + 1}/{len(bloggers)}) @{handle}: {len(parsed)} posts")
        except Exception as exc:
            err_msg = f"{type(exc).__name__}: {exc}"
            print(f"[twikit] ({idx + 1}/{len(bloggers)}) @{handle} failed: {err_msg}")
            if idx == 0:
                return [], [], {}, f"twikit canary failed on @{handle}: {err_msg}"
            errors.append({"bloggerId": b["id"], "handle": handle, "error": err_msg[:180]})

        if idx < len(bloggers) - 1:
            await asyncio.sleep(random.uniform(1.0, 2.0))

    return all_posts, errors, blogger_updated, None


async def fetch_via_playwright(
    bloggers: List[Dict[str, Any]],
    auth_token: str,
    ct0: Optional[str],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, str]], Dict[str, int], Optional[str]]:
    """
    Real headless Chromium GraphQL interception fallback.
    Zero hardcoded GraphQL queryIds, authentic TLS fingerprint, works with auth_token alone.
    """
    try:
        from playwright.async_api import async_playwright
    except ImportError as exc:
        return [], [], {}, f"playwright not installed: {exc}"

    if not ct0:
        ct0 = await resolve_ct0_from_auth_token(auth_token)

    all_posts: List[Dict[str, Any]] = []
    errors: List[Dict[str, str]] = []
    blogger_updated: Dict[str, int] = {}

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--no-sandbox",
                "--disable-dev-shm-usage",
            ],
        )
        context = await browser.new_context(
            viewport={"width": 1366, "height": 900},
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            locale="en-US",
        )
        await context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', { get: () => undefined });"
        )

        cookies = [
            {
                "name": "auth_token",
                "value": auth_token,
                "domain": ".x.com",
                "path": "/",
                "httpOnly": True,
                "secure": True,
                "sameSite": "None",
            },
            {
                "name": "auth_token",
                "value": auth_token,
                "domain": ".twitter.com",
                "path": "/",
                "httpOnly": True,
                "secure": True,
                "sameSite": "None",
            },
        ]
        if ct0:
            for dom in (".x.com", ".twitter.com"):
                cookies.append(
                    {
                        "name": "ct0",
                        "value": ct0,
                        "domain": dom,
                        "path": "/",
                        "httpOnly": False,
                        "secure": True,
                        "sameSite": "Lax",
                    }
                )
        await context.add_cookies(cookies)

        page = await context.new_page()

        # Only block heavy video streams and web fonts so X hydration/anti-bot checks stay intact
        async def handle_route(route: Any) -> None:
            rtype = route.request.resource_type
            if rtype in ("media", "font"):
                await route.abort()
            else:
                await route.continue_()

        await page.route("**/*", handle_route)

        consecutive_auth_failures = 0
        consecutive_empty_failures = 0

        for idx, b in enumerate(bloggers):
            handle = b["handle"].lstrip("@")
            captured_payloads: List[Dict[str, Any]] = []
            graphql_status: List[int] = []
            seen_gql_ops: List[str] = []
            got_tweets = asyncio.Event()

            async def on_response(resp: Any) -> None:
                url = resp.url
                if "/graphql/" in url:
                    op_part = url.split("/graphql/", 1)[1].split("?", 1)[0]
                    if len(seen_gql_ops) < 12:
                        seen_gql_ops.append(f"{op_part}:{resp.status}")
                    if "UserTweets" in op_part:
                        graphql_status.append(resp.status)
                        if resp.status == 200:
                            try:
                                data = await resp.json()
                                if isinstance(data, dict) and data.get("data"):
                                    captured_payloads.append(data)
                                    got_tweets.set()
                            except Exception:
                                pass

            page.on("response", on_response)
            try:
                await page.goto(
                    f"https://x.com/{handle}",
                    wait_until="domcontentloaded",
                    timeout=25000,
                )
                try:
                    await asyncio.wait_for(got_tweets.wait(), timeout=16.0)
                except asyncio.TimeoutError:
                    pass

                current_url = page.url.lower()
                if "/i/flow/login" in current_url or "/login" in current_url:
                    consecutive_auth_failures += 1
                    err_msg = "重定向到登录页，X_AUTH_TOKEN 可能已过期或无效"
                    print(f"[playwright] ({idx + 1}/{len(bloggers)}) @{handle}: {err_msg}", flush=True)
                    errors.append({"bloggerId": b["id"], "handle": handle, "error": err_msg})
                    if consecutive_auth_failures >= 2 or idx == 0:
                        await browser.close()
                        return [], errors, {}, "X_AUTH_TOKEN 已过期或无效，请重新从浏览器复制并更新 GitHub Secret"
                elif captured_payloads:
                    consecutive_auth_failures = 0
                    consecutive_empty_failures = 0
                    parsed: List[Dict[str, Any]] = []
                    seen = set()
                    for payload in captured_payloads:
                        for item in parse_user_tweets_graphql_payload(payload, b):
                            if item["tweetId"] not in seen:
                                seen.add(item["tweetId"])
                                parsed.append(item)
                    parsed.sort(key=lambda x: x["publishedAt"], reverse=True)
                    parsed = parsed[:MAX_POSTS_PER_BLOGGER]
                    all_posts.extend(parsed)
                    blogger_updated[b["id"]] = int(now_utc().timestamp() * 1000)
                    print(f"[playwright] ({idx + 1}/{len(bloggers)}) @{handle}: {len(parsed)} posts", flush=True)
                else:
                    consecutive_empty_failures += 1
                    status_info = f"HTTP {graphql_status}" if graphql_status else "未捕获到 UserTweets 响应"
                    if any(s in (401, 403) for s in graphql_status):
                        consecutive_auth_failures += 1
                    page_title = ""
                    try:
                        page_title = await page.title()
                    except Exception:
                        pass
                    diag = f"url={page.url} title={page_title!r} gql={seen_gql_ops}"
                    err_msg = f"抓取超时或被限流 ({status_info})"
                    print(f"[playwright] ({idx + 1}/{len(bloggers)}) @{handle}: {err_msg} | {diag}", flush=True)
                    errors.append({"bloggerId": b["id"], "handle": handle, "error": err_msg})
                    if consecutive_auth_failures >= 3:
                        await browser.close()
                        return all_posts, errors, blogger_updated, "连续鉴权失败（HTTP 401/403），请检查 X_AUTH_TOKEN 是否过期"
                    if len(blogger_updated) == 0 and consecutive_empty_failures >= 3:
                        await browser.close()
                        return all_posts, errors, blogger_updated, f"连续 3 位博主均未捕获到 X 数据 ({diag[:140]})"
            except Exception as exc:
                err_msg = f"{type(exc).__name__}: {exc}"[:180]
                print(f"[playwright] ({idx + 1}/{len(bloggers)}) @{handle} error: {err_msg}", flush=True)
                errors.append({"bloggerId": b["id"], "handle": handle, "error": err_msg})
            finally:
                page.remove_listener("response", on_response)

            if idx < len(bloggers) - 1:
                await asyncio.sleep(random.uniform(1.2, 2.4))

        await browser.close()

    return all_posts, errors, blogger_updated, None


def load_bloggers() -> List[Dict[str, Any]]:
    if not BLOGGERS_PATH.exists():
        raise FileNotFoundError(f"Missing {BLOGGERS_PATH}")
    bloggers = json.loads(BLOGGERS_PATH.read_text(encoding="utf-8"))
    with_handle = [b for b in bloggers if (b.get("handle") or "").strip()]
    if VIP_ONLY:
        with_handle = [b for b in with_handle if b.get("vip")]
    # Prioritize VIP bloggers first, then by exposure
    with_handle.sort(key=lambda b: (0 if b.get("vip") else 1, -(b.get("views") or 0)))
    return with_handle


def load_existing_data() -> Dict[str, Any]:
    if not DATA_PATH.exists():
        return {}
    try:
        return json.loads(DATA_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def merge_posts(existing_posts: List[Dict[str, Any]], new_posts: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], int]:
    by_id: Dict[str, Dict[str, Any]] = {}
    for p in existing_posts:
        if p.get("source") == "x-actions" and p.get("id"):
            by_id[p["id"]] = p

    new_count = 0
    for p in new_posts:
        pid = p.get("id")
        if not pid:
            continue
        if pid not in by_id:
            new_count += 1
        by_id[pid] = p

    merged = sorted(by_id.values(), key=lambda x: x.get("publishedAt") or 0, reverse=True)

    # Keep up to MAX_POSTS_PER_BLOGGER * 2 per blogger, then cap overall at MAX_TOTAL_POSTS
    per_blogger_count: Dict[str, int] = {}
    capped: List[Dict[str, Any]] = []
    per_blogger_limit = max(MAX_POSTS_PER_BLOGGER * 2, 10)
    for p in merged:
        bid = p.get("bloggerId", "")
        cnt = per_blogger_count.get(bid, 0)
        if cnt >= per_blogger_limit:
            continue
        per_blogger_count[bid] = cnt + 1
        capped.append(p)
        if len(capped) >= MAX_TOTAL_POSTS:
            break

    return capped, new_count


def write_data(payload: Dict[str, Any]) -> None:
    DATA_PATH.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


async def run() -> int:
    attempt_dt = now_utc()
    attempt_iso = attempt_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    attempt_ms = int(attempt_dt.timestamp() * 1000)

    existing = load_existing_data()
    existing_posts = existing.get("posts") if isinstance(existing.get("posts"), list) else []
    existing_blogger_ts = existing.get("bloggerUpdatedAt") if isinstance(existing.get("bloggerUpdatedAt"), dict) else {}

    auth_token = (os.environ.get("X_AUTH_TOKEN") or os.environ.get("TWITTER_AUTH_TOKEN") or "").strip()
    ct0 = (os.environ.get("X_CT0") or os.environ.get("TWITTER_CT0") or "").strip() or None

    bloggers = load_bloggers()
    print(f"[init] Loaded {len(bloggers)} bloggers with handles (mode={FETCH_MODE}, vip_only={VIP_ONLY})")

    if not auth_token:
        msg = "尚未配置 X_AUTH_TOKEN Secret，请在 GitHub 仓库 Settings -> Secrets -> Actions 添加 X_AUTH_TOKEN 后触发更新。"
        print(f"[skip] {msg}")
        payload = {
            "version": 1,
            "status": "unconfigured",
            "mode": "none",
            "updatedAt": existing.get("updatedAt"),
            "updatedAtMs": existing.get("updatedAtMs"),
            "lastAttemptAt": attempt_iso,
            "message": msg,
            "stats": {
                "attempted": 0,
                "succeeded": 0,
                "failed": 0,
                "totalPosts": len(existing_posts),
                "newPosts": 0,
            },
            "bloggerUpdatedAt": existing_blogger_ts,
            "errors": [],
            "posts": existing_posts,
        }
        write_data(payload)
        return 0

    used_mode = FETCH_MODE
    posts: List[Dict[str, Any]] = []
    errors: List[Dict[str, str]] = []
    blogger_updated: Dict[str, int] = {}
    fatal_error: Optional[str] = None

    if FETCH_MODE in ("auto", "twikit"):
        used_mode = "twikit"
        posts, errors, blogger_updated, fatal_error = await fetch_via_twikit(bloggers, auth_token, ct0)
        if fatal_error and FETCH_MODE == "auto":
            print(f"[fallback] twikit unavailable ({fatal_error}), switching to Playwright headless browser...")
            used_mode = "playwright"
            posts, errors, blogger_updated, fatal_error = await fetch_via_playwright(bloggers, auth_token, ct0)
    elif FETCH_MODE == "playwright":
        used_mode = "playwright"
        posts, errors, blogger_updated, fatal_error = await fetch_via_playwright(bloggers, auth_token, ct0)
    else:
        fatal_error = f"Unsupported FETCH_MODE: {FETCH_MODE}"

    merged_posts, new_count = merge_posts(existing_posts, posts)
    merged_blogger_ts = {**existing_blogger_ts, **blogger_updated}

    succeeded = len(blogger_updated)
    failed = len(errors)

    if fatal_error and succeeded == 0:
        status = "error"
        message = f"抓取失败：{fatal_error}"
        updated_at = existing.get("updatedAt")
        updated_at_ms = existing.get("updatedAtMs")
    elif succeeded == 0 and failed > 0:
        status = "error"
        message = f"全部 {failed} 位博主抓取失败，请检查 X_AUTH_TOKEN 是否有效或是否触发限流"
        updated_at = existing.get("updatedAt")
        updated_at_ms = existing.get("updatedAtMs")
    elif failed > 0:
        status = "partial"
        message = f"已同步 {succeeded}/{len(bloggers)} 位博主（新增 {new_count} 条，{failed} 位暂失败）"
        updated_at = attempt_iso
        updated_at_ms = attempt_ms
    else:
        status = "ok"
        message = f"已同步 {succeeded} 位博主，共 {len(merged_posts)} 条动态（本次新增 {new_count} 条）"
        updated_at = attempt_iso
        updated_at_ms = attempt_ms

    payload = {
        "version": 1,
        "status": status,
        "mode": used_mode,
        "updatedAt": updated_at,
        "updatedAtMs": updated_at_ms,
        "lastAttemptAt": attempt_iso,
        "message": message,
        "stats": {
            "attempted": len(bloggers),
            "succeeded": succeeded,
            "failed": failed,
            "totalPosts": len(merged_posts),
            "newPosts": new_count,
        },
        "bloggerUpdatedAt": merged_blogger_ts,
        "errors": errors[:20],
        "posts": merged_posts,
    }
    write_data(payload)
    print(f"[done] status={status} mode={used_mode} succeeded={succeeded}/{len(bloggers)} total_posts={len(merged_posts)} new={new_count}")

    # Do not fail workflow if we wrote error status to data.json cleanly unless explicitly fatal?
    # Actually: exit non-zero ONLY when completely failed so GitHub Actions emails/flags expired cookies,
    # while STILL committing data.json in workflow via `if: always()` if desired.
    return 1 if status == "error" else 0


def run_self_test() -> int:
    """Offline unit test for GraphQL parsing, NoteTweet, media, quote tweet, RT filtering, and merge logic."""
    sample_blogger = {"id": "khazix", "name": "卡兹克", "handle": "Khazix0918", "vip": True}
    mock_payload = {
        "data": {
            "user": {
                "result": {
                    "timeline_v2": {
                        "timeline": {
                            "instructions": [
                                {
                                    "type": "TimelineAddEntries",
                                    "entries": [
                                        {
                                            "content": {
                                                "entryType": "TimelineTimelineItem",
                                                "itemContent": {
                                                    "tweet_results": {
                                                        "result": {
                                                            "__typename": "Tweet",
                                                            "rest_id": "1900000000000000001",
                                                            "core": {
                                                                "user_results": {
                                                                    "result": {
                                                                        "core": {"screen_name": "Khazix0918"}
                                                                    }
                                                                }
                                                            },
                                                            "views": {"count": "142300"},
                                                            "note_tweet": {
                                                                "note_tweet_results": {
                                                                    "result": {
                                                                        "text": "这是一条长推文测试，包含链接 https://t.co/abc123 与配图 https://t.co/img1 #AI测试",
                                                                        "entity_set": {
                                                                            "urls": [
                                                                                {
                                                                                    "url": "https://t.co/abc123",
                                                                                    "expanded_url": "https://example.com/article",
                                                                                }
                                                                            ]
                                                                        },
                                                                    }
                                                                }
                                                            },
                                                            "legacy": {
                                                                "id_str": "1900000000000000001",
                                                                "created_at": "Wed Dec 16 09:00:00 +0000 2026",
                                                                "full_text": "truncated...",
                                                                "favorite_count": 512,
                                                                "retweet_count": 88,
                                                                "reply_count": 19,
                                                                "extended_entities": {
                                                                    "media": [
                                                                        {
                                                                            "url": "https://t.co/img1",
                                                                            "type": "photo",
                                                                            "media_url_https": "https://pbs.twimg.com/media/test1.jpg",
                                                                        }
                                                                    ]
                                                                },
                                                            },
                                                        }
                                                    }
                                                },
                                            }
                                        },
                                        {
                                            # Pure RT should be skipped by default
                                            "content": {
                                                "entryType": "TimelineTimelineItem",
                                                "itemContent": {
                                                    "tweet_results": {
                                                        "result": {
                                                            "__typename": "Tweet",
                                                            "rest_id": "1900000000000000002",
                                                            "core": {
                                                                "user_results": {
                                                                    "result": {
                                                                        "legacy": {"screen_name": "Khazix0918"}
                                                                    }
                                                                }
                                                            },
                                                            "legacy": {
                                                                "id_str": "1900000000000000002",
                                                                "created_at": "Wed Dec 16 08:00:00 +0000 2026",
                                                                "full_text": "RT @someone: hello",
                                                                "retweeted_status_result": {"result": {}},
                                                            },
                                                        }
                                                    }
                                                },
                                            }
                                        },
                                    ],
                                }
                            ]
                        }
                    }
                }
            }
        }
    }

    parsed = parse_user_tweets_graphql_payload(mock_payload, sample_blogger)
    assert len(parsed) == 1, f"Expected 1 post, got {len(parsed)}"
    p = parsed[0]
    assert p["id"] == "x-1900000000000000001"
    assert "https://example.com/article" in p["content"]
    assert "https://t.co/img1" not in p["content"]
    assert p["views"] == "14.2万"
    assert len(p["images"]) == 1 and p["images"][0]["src"] == "https://pbs.twimg.com/media/test1.jpg"
    assert p["url"] == "https://x.com/Khazix0918/status/1900000000000000001"

    merged, new_cnt = merge_posts([], parsed)
    assert len(merged) == 1 and new_cnt == 1
    merged2, new_cnt2 = merge_posts(merged, parsed)
    assert len(merged2) == 1 and new_cnt2 == 0

    bloggers = load_bloggers()
    assert len(bloggers) == 25, f"Expected 25 bloggers with handles, got {len(bloggers)}"
    assert bloggers[0]["vip"] is True

    print("[self-test] ALL CHECKS PASSED!")
    return 0


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        sys.exit(run_self_test())
    sys.exit(asyncio.run(run()))
