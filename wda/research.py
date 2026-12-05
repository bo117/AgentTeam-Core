"""只读公开网络检索，固定论文源并阻止内网抓取。"""

from __future__ import annotations

import ipaddress
import re
import socket
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

import httpx

TIMEOUT = 12.0
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_PAGE_CHARS = 6000
MAX_RESULTS = 10
_ATOM = "{http://www.w3.org/2005/Atom}"
_UA = "AgentTeam/1.0 (+local-research-tool)"


def _get_limited(client: httpx.Client, url: str) -> tuple[int, str, dict[str, str], bytes]:
    with client.stream("GET", url, headers={"User-Agent": _UA, "Accept": "text/html,application/xhtml+xml,application/atom+xml,text/plain"}) as response:
        chunks: list[bytes] = []
        size = 0
        for chunk in response.iter_bytes():
            size += len(chunk)
            if size > MAX_RESPONSE_BYTES:
                raise ValueError("响应超过 2 MB，已停止读取")
            chunks.append(chunk)
        return response.status_code, str(response.url), dict(response.headers), b"".join(chunks)


def _clean(value: str, limit: int = 700) -> str:
    text = re.sub(r"\s+", " ", value or "").strip()
    return text[:limit] + ("…" if len(text) > limit else "")


def _entry_text(entry: ET.Element, tag: str, limit: int = 700) -> str:
    node = entry.find(_ATOM + tag)
    return _clean(node.text or "", limit) if node is not None else ""


def search_papers(query: str, count: int = 5) -> tuple[bool, str]:
    q = _clean(str(query or ""), 300)
    if not q:
        return False, "没有检索词，请先给出论文题目或关键词。"
    if any(ord(ch) < 32 for ch in q):
        return False, "检索词包含控制字符，已拒绝。"
    try:
        n = max(1, min(int(count or 5), MAX_RESULTS))
    except (TypeError, ValueError):
        n = 5
    params = {"search_query": f'all:"{q}"', "start": 0, "max_results": n, "sortBy": "relevance"}
    try:
        with httpx.Client(timeout=TIMEOUT, trust_env=False, follow_redirects=False) as client:
            status, _, _, raw = _get_limited(client, "https://export.arxiv.org/api/query")
        if status >= 400:
            return False, f"arXiv 返回 HTTP {status}，请稍后再试。"
        if re.search(br"<!\s*(?:DOCTYPE|ENTITY)\b", raw, re.IGNORECASE):
            return False, "arXiv 响应包含不支持的 XML 声明，已拒绝解析。"
        root = ET.fromstring(raw)
    except Exception as exc:
        return False, f"论文检索失败：{type(exc).__name__}，请检查网络或稍后再试。"

    entries = root.findall(_ATOM + "entry")
    if not entries:
        return True, f"arXiv 没有找到与「{q}」相关的论文。"
    blocks: list[str] = []
    for entry in entries:
        authors = [_entry_text(node, "name", 120) for node in entry.findall(_ATOM + "author")[:3]]
        categories = [str(node.get("term") or "") for node in entry.findall(_ATOM + "category")]
        link = entry.find(_ATOM + "link")
        href = str(link.get("href") or "") if link is not None else ""
        lines = [f"标题：{_entry_text(entry, 'title', 300)}"]
        if authors:
            lines.append("作者：" + ", ".join(authors))
        if categories:
            lines.append("分类：" + ", ".join(filter(None, categories)))
        published = _entry_text(entry, "published", 40)
        if published:
            lines.append("时间：" + published[:10])
        summary = _entry_text(entry, "summary")
        if summary:
            lines.append("摘要：" + summary)
        if href:
            lines.append("链接：" + href)
        blocks.append("\n".join(lines))
    return True, f"arXiv 检索「{q}」，返回 {len(blocks)} 篇：\n\n" + "\n\n---\n\n".join(blocks)


def _public_https_url(url: str) -> str:
    raw = str(url or "").strip()
    try:
        parsed = urlsplit(raw)
        host = parsed.hostname or ""
        port = parsed.port or 443
    except ValueError:
        raise ValueError("URL 格式无效") from None
    if parsed.scheme.lower() != "https" or not host or parsed.username or parsed.password:
        raise ValueError("只允许不含凭据的 HTTPS 地址")
    if port != 443:
        raise ValueError("只允许标准 HTTPS 端口 443")
    try:
        literal = ipaddress.ip_address(host)
        addresses = [literal]
    except ValueError:
        try:
            addresses = [ipaddress.ip_address(item[4][0]) for item in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]
        except OSError:
            raise ValueError("域名解析失败") from None
    if not addresses or any(not address.is_global for address in addresses):
        raise ValueError("禁止访问本机、内网、链路本地和保留地址")
    return raw


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.hidden = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() in {"script", "style", "noscript", "svg", "template"}:
            self.hidden += 1

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in {"script", "style", "noscript", "svg", "template"} and self.hidden:
            self.hidden -= 1

    def handle_data(self, data: str) -> None:
        if not self.hidden and data.strip():
            self.parts.append(data.strip())

    def text(self) -> str:
        return _clean(" ".join(self.parts), MAX_PAGE_CHARS)


def fetch_page(url: str) -> tuple[bool, str]:
    current = str(url or "").strip()
    try:
        with httpx.Client(timeout=TIMEOUT, trust_env=False, follow_redirects=False) as client:
            for _ in range(6):
                current = _public_https_url(current)
                status, final_url, headers, raw = _get_limited(client, current)
                if status in {301, 302, 303, 307, 308}:
                    location = headers.get("location") or headers.get("Location")
                    if not location:
                        return False, "页面重定向但没有目标地址。"
                    current = urljoin(final_url, location)
                    continue
                if status >= 400:
                    return False, f"页面返回 HTTP {status}。"
                content_type = headers.get("content-type") or headers.get("Content-Type") or ""
                if "html" in content_type.lower():
                    parser = _TextExtractor()
                    parser.feed(raw.decode("utf-8", errors="replace"))
                    text = parser.text()
                elif "text/plain" in content_type.lower() or "xml" in content_type.lower():
                    text = _clean(raw.decode("utf-8", errors="replace"), MAX_PAGE_CHARS)
                else:
                    return False, "这个地址不是可读取的 HTML、XML 或纯文本页面。"
                if not text:
                    return False, "页面没有提取到正文。"
                return True, f"来源：{final_url}\n\n{text}"
        return False, "重定向次数过多，已停止读取。"
    except ValueError as exc:
        return False, str(exc)
    except Exception as exc:
        return False, f"正文读取失败：{type(exc).__name__}，请检查网络或稍后再试。"
