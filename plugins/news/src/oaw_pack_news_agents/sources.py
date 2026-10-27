"""Two fixed public crawlers, finite IO, no model or original-project dependency."""
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
import re
import time
from urllib.parse import urlsplit
import httpx
from .models import TZ


class Text(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.hidden = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "noscript"}:
            self.hidden += 1
        if tag in {"p", "br", "div", "li", "h2", "h3"}:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in {"script", "style", "noscript"} and self.hidden:
            self.hidden -= 1

    def handle_data(self, text):
        if not self.hidden:
            self.parts.append(text)


def plain(value):
    parser = Text()
    parser.feed(str(value or "")[:500000])
    return re.sub(r"[ \t]+", " ", "".join(parser.parts)).strip()[:120000]


def published(value, tz=TZ):
    result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return result.replace(tzinfo=tz) if result.tzinfo is None else result


def check(cancelled, deadline):
    if cancelled.is_set():
        raise InterruptedError("采集已取消")
    if time.monotonic() > deadline:
        raise TimeoutError("采集超过总时间限制")


def read_json(client, url, params=None, guard=lambda: None):
    # Stream and bound the uncompressed response as well as socket timeouts.
    with client.stream("GET", url, params=params) as response:
        response.raise_for_status()
        data = bytearray()
        for chunk in response.iter_bytes():
            guard()
            data.extend(chunk)
            if len(data) > 8 * 1024 * 1024:
                raise ValueError("来源响应超过 8 MiB")
        import json
        return json.loads(data), response.headers


def collect(config, first, before, cancelled, *, client=None):
    deadline = time.monotonic() + 180
    if client is None:
        with httpx.Client(timeout=httpx.Timeout(15, connect=8), follow_redirects=False,
                          trust_env=False, headers={"User-Agent": "Mozilla/5.0 OAWNews/0.5", "Accept": "application/json", "Referer": "https://www.qbitai.com/"}) as owned:
            return _collect(owned, config, first, before, cancelled, deadline)
    return _collect(client, config, first, before, cancelled, deadline)


def _collect(client, config, first, before, cancelled, deadline):
    items, seen, invalid, scanned, matched = [], set(), 0, 0, 0
    truncated = False
    pages = 1 if config["source"] == "aiera" else 10
    for page in range(1, pages + 1):
        check(cancelled, deadline)
        if config["source"] == "aiera":
            payload, headers = read_json(client, "https://aiera.com.cn/feed.json", guard=lambda: check(cancelled, deadline))
            if not isinstance(payload, dict):
                raise ValueError("秒追返回格式无效")
            raw = list(payload.items())
        else:
            params = {"per_page": 20, "page": page, "orderby": "date", "order": "desc", "status": "publish",
                      "after": (first - timedelta(seconds=1)).astimezone(timezone.utc).isoformat(),
                      "before": before.astimezone(timezone.utc).isoformat(),
                      "_fields": "id,date,date_gmt,link,title,excerpt,content"}
            try:
                payload, headers = read_json(client, "https://www.qbitai.com/wp-json/wp/v2/posts", params, guard=lambda: check(cancelled, deadline))
            except httpx.HTTPStatusError as error:
                if page > 1 and error.response.status_code == 400 and error.response.json().get("code") == "rest_post_invalid_page_number":
                    break
                raise
            if not isinstance(payload, list):
                raise ValueError("量子位返回格式无效")
            raw = [(str(x.get("id", "")), x) for x in payload if isinstance(x, dict)]
        new = 0
        for key, item in raw:
            check(cancelled, deadline)
            scanned += 1
            try:
                if config["source"] == "aiera":
                    if not re.fullmatch(r"[a-zA-Z0-9]{3,32}", key):
                        raise ValueError("条目 ID 无效")
                    title = plain(item.get("t"))
                    dt = published(f"{item.get('ymd')}T{item.get('hm') or '00:00'}")
                    desc = item.get("d", "")
                    summary = plain("\n".join(map(str, desc)) if isinstance(desc, list) else desc)
                    body = "\n\n".join(plain(b[1]) for b in item.get("b", []) if isinstance(b, list) and len(b) >= 2 and b[0] != "i")
                    url = f"https://aiera.com.cn/asi-item.html?id={key}"
                else:
                    title = plain(item.get("title", {}).get("rendered"))
                    dt = published(item["date_gmt"], timezone.utc) if item.get("date_gmt") else published(item["date"])
                    summary = plain(item.get("excerpt", {}).get("rendered"))
                    body = plain(item.get("content", {}).get("rendered"))
                    url = item["link"]
                    parsed = urlsplit(url)
                    if parsed.scheme != "https" or parsed.hostname not in {"www.qbitai.com", "qbitai.com"} or parsed.username:
                        raise ValueError("来源文章地址无效")
                if not title or not key:
                    raise ValueError("文章标题或 ID 为空")
            except (ValueError, TypeError, KeyError, AttributeError):
                invalid += 1
                continue
            if key in seen:
                continue
            seen.add(key)
            new += 1
            if first <= dt < before:
                matched += 1
                items.append({"source": config["source"], "external_id": key, "title": title[:1000], "url": url,
                              "published_at": dt.isoformat(), "summary": summary[:8000], "body": body or summary,
                              "content_status": "full" if body else "partial" if summary else "unavailable"})
        if config["source"] == "aiera" or not raw or len(items) >= config["limit"] or len(raw) < 20:
            truncated = len(items) > config["limit"] or (config["source"] == "qbitai" and len(raw) == 20)
            break
        if not new:
            truncated = True
            break
        total = headers.get("X-WP-TotalPages", "")
        if total.isdigit() and page >= int(total):
            break
        if page == pages:
            truncated = True
    if scanned and invalid == scanned:
        raise ValueError("来源条目全部解析失败")
    items.sort(key=lambda a: datetime.fromisoformat(a["published_at"]), reverse=True)
    return items[:config["limit"]], {"scanned": scanned, "invalid": invalid, "date_matched": matched, "truncated": truncated}
