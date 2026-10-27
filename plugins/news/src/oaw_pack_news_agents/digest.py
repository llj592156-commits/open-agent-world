"""Deterministic grouping, exact coverage, and program-rendered references."""
import re
from collections import Counter
from html import escape
from urllib.parse import urlsplit

NOTE = "本日报依据已收录文章的标题与摘要整理，不代表网站全部新闻。由你在新闻工作台手动请求发送。"

ALIASES = dict(zip(
    ("英伟达", "英伟达公司", "微软", "谷歌", "谷歌公司", "脸书", "字节跳动", "阿里巴巴", "阿里", "华为", "苹果", "苹果公司", "腾讯", "百度", "小米", "亚马逊", "深度求索"),
    ("nvidia", "nvidia", "microsoft", "google", "google", "meta", "bytedance", "alibaba", "alibaba", "huawei", "apple", "apple", "tencent", "baidu", "xiaomi", "amazon", "deepseek")))
GENERIC = {"ai", "人工智能", "大模型", "芯片", "科技", "模型", "未知", "无", "none", "null", ""}
PRODUCTS = ((r"chatgpt(?:[\s-]+space)?|gpt[\s-]*\d+(?:\.\d+)?(?:[\s-]+(?:astra|sol))?", "OpenAI"),
            (r"claude(?:[\s-]+\d+(?:\.\d+)?)?", "Anthropic"),
            (r"gemini(?:[\s-]+\d+(?:\.\d+)?)?|project[\s-]+astra", "Google"),
            (r"deepseek(?:[\s-]+(?:v\d+(?:\.\d+)?|r\d+))?", "DeepSeek"))


def canonical(text):
    key = re.sub(r"[\s._-]+", "", text.casefold())
    return "" if key in GENERIC else ALIASES.get(key, key)


def exact(expected, actual):
    counts = Counter(actual)
    missing, extra = sorted(set(expected) - counts.keys()), sorted(counts.keys() - set(expected))
    duplicates = sorted(key for key, count in counts.items() if count > 1)
    if missing or extra or duplicates:
        raise ValueError(f"文章覆盖校验失败 missing={missing}, extra={extra}, duplicates={duplicates}")


def group(articles, subjects):
    exact([a["id"] for a in articles], [s["article_id"] for s in subjects])
    by_id = {a["id"]: a for a in articles}
    enriched = []
    for entry in subjects:
        item = dict(entry)
        if not canonical(item["company"]):
            matches = [company for pattern, company in PRODUCTS if re.fullmatch(pattern, item["model"], re.I)]
            if item["model"].casefold() == "astra":
                article = by_id[item["article_id"]]
                evidence = article["title"][:180] + " " + article["summary"][:300]
                matches = [c for p, c in ((r"\bGPT[\s-]*\d+(?:\.\d+)?[\s-]+Astra\b", "OpenAI"), (r"\bProject[\s-]+Astra\b", "Google")) if re.search(p, evidence, re.I)]
            if len(set(matches)) == 1:
                item["company"] = matches[0]
            elif item["model"].casefold() == "astra":
                item["model"] = ""
        enriched.append(item)
    used, sections = set(), []
    for field in ("company", "model"):
        buckets = {}
        for item in enriched:
            key = canonical(item[field])
            if key and item["article_id"] not in used:
                buckets.setdefault(key, []).append(item["article_id"])
        for key, ids in buckets.items():
            if len(ids) >= 2:
                sections.append({"id": f"section-{len(sections)+1}", "subject": key, "article_ids": ids, "kind": "topic"})
                used.update(ids)
    for article in articles:
        if article["id"] not in used:
            sections.append({"id": f"section-{len(sections)+1}", "subject": article["title"], "article_ids": [article["id"]], "kind": "standalone"})
    return enriched, sections


def standalone_results(task):
    by_id = {a["id"]: a for a in task["articles"]}
    return {s["id"]: {"section_id": s["id"], "title": by_id[s["article_ids"][0]]["title"],
                       "summary": by_id[s["article_ids"][0]]["summary"] or "暂无摘要", "developments": [], "generated_by": "program"}
            for s in task["sections"] if s["kind"] == "standalone"}


def safe_url(value):
    try:
        parsed = urlsplit(value)
        return value if parsed.scheme in {"http", "https"} and parsed.netloc and not parsed.username else ""
    except ValueError:
        return ""


def render(task, headline, overview):
    articles = {a["id"]: a for a in task["articles"]}
    parts = [f"# {headline}", "## 全日概览", overview]
    standalone_heading = False
    for section in task["sections"]:
        result = task["section_results"][section["id"]]
        if section["kind"] == "standalone":
            if not standalone_heading:
                parts.append("## 其他新闻")
                standalone_heading = True
            article = articles[section["article_ids"][0]]
            parts.extend([f"### {article['title']}", result["summary"], f"来源：{article['title']}\n{safe_url(article['url'])}"])
            continue
        parts.extend([f"## {result['title']}", result["summary"]])
        for dev in result["developments"]:
            parts.extend([f"### {dev['title']}", dev["detail"]])
            for key in dev["article_ids"]:
                a = articles[key]
                parts.append(f"来源：{a['title']}\n{safe_url(a['url'])}")
    return "\n\n".join([*parts, NOTE])


def plain_html(content):
    return '<!doctype html><html lang="zh-CN"><meta charset="utf-8"><body><pre style="white-space:pre-wrap">' + escape(content) + '</pre></body></html>'


def render_html(task, headline, overview):
    """Program-built semantic HTML; all model/source strings are escaped."""
    by_id = {a["id"]: a for a in task["articles"]}
    html = ['<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"></head>',
            '<body style="font-family:Arial,sans-serif;color:#263c2f;line-height:1.8"><main style="max-width:760px;margin:auto;padding:24px">',
            f'<p>{escape(task["input"]["start"])} — {escape(task["input"]["end"])} · 关联文章 {len(by_id)} 篇</p>',
            f'<h1>{escape(headline)}</h1><h2>全日概览</h2><p style="white-space:pre-line">{escape(overview)}</p>']

    def references(ids):
        html.append("<ul>")
        for key in ids:
            article = by_id[key]
            url = safe_url(article["url"])
            title = escape(article["title"])
            html.append(f'<li><a href="{escape(url, quote=True)}">{title}</a></li>' if url else f'<li>{title}</li>')
        html.append("</ul>")

    standalone_heading = False
    for section in task["sections"]:
        result = task["section_results"][section["id"]]
        if section["kind"] == "standalone":
            if not standalone_heading:
                html.append("<h2>其他新闻</h2>")
                standalone_heading = True
            html.extend([f'<h3>{escape(result["title"])}</h3>', f'<p>{escape(result["summary"])}</p>'])
            references(section["article_ids"])
            continue
        html.extend([f'<h2>{escape(result["title"])}</h2>', f'<p>{escape(result["summary"])}</p>'])
        for item in result["developments"]:
            html.extend([f'<h3>{escape(item["title"])}</h3>', f'<p style="white-space:pre-line">{escape(item["detail"])}</p>'])
            references(item["article_ids"])
    html.extend([f'<hr><p style="color:#738177;font-size:13px">{escape(NOTE)}</p>', '</main></body></html>'])
    return "\n".join(html)
