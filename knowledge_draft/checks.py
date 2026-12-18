"""知识起草的纯检查(不连库、不联网、不调模型)。

模型交回来的每一条, 落库之前过这几道(过不了的整条丢掉或丢掉那一个字段, 不修补内容):

  · **出处只认这次真搜到的**: 链接(规范化以后)必须在那一次请求的搜索结果 / 引用里(``allowed``)。
    一条出处都不剩的条目整条丢掉(``no_source``): 起草的知识必须说得出从哪来, 运营核的时候找得到。分两种条目:
      - **事实**(默认): 只认权威来源, 帖子、问答、视频站(``UGC_HOSTS``: 小红书、知乎、微博、抖音、B 站、公众号……)不算。
      - **用户视角**(``view: "user"``, 12-18 owner:「有些信息就是小红书里面的, 独特的用户视角, 不应该不采纳」): 大家的
        真实体验、担心、踩坑、圈内说法。依据是面板采的小红书摘要(``material_notes`` 给每篇编号 N1、N2……, 条目的
        ``notes`` 写引了哪几篇, 编号对得上才算)和 / 或这次搜到的帖子、问答页面(``ugc_sources``)。引了摘要的, 出处补一行
        「小红书用户说法(搜「词」, N 篇笔记)」(没有链接: 面板不采笔记号)。这种条目一律「小心说」, 注意前面加一句
        ``USER_VIEW_CAUTION``, 写手照「有人说」的口吻用, 不当定论。
  · **字段收拾**: 空白并成一个空格; 带控制字符或像在给 AI 下指令的那一个元素丢掉(``context._bad_char`` / ``_suspect``,
    和写作台同一道); 别名、要点、出处超过条数上限的截掉后面的; 单个别名、要点超长的丢掉那一个(不截半句); 标签只留包里
    声明过的维度; 说法不认识的当「小心说」; 版本不像 YYYY-MM 的填本月。
  · **key 由标题定**: ``auto.`` + 规范化标题的 sha256 前 10 位。同一个题重跑得到同一个 key, ``add_drafts`` 认得出已有。
  · **和包里已有的重复**(规范化标题相同, 不管什么状态)的丢掉, 算 existing。
  · 最后用写作台自己的 ``knowledge.validate_entry``(desk_contract 里的逐字节副本)再过一遍; 写作台不收的这边也不交。

这里的问题只记计数和固定的词, 不记条目原文。
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from datetime import datetime, timezone
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from context_card.desk_contract import context as _ctx
from context_card.desk_contract import knowledge as K

KEY_PREFIX = "auto."
# 帖子 / 问答 / 视频 / 自媒体平台(后缀匹配: 子域名也算): 不算事实的出处, 只给用户视角的条目当出处。
UGC_HOSTS = (
    "xiaohongshu.com", "xhslink.com", "xhscdn.com", "zhihu.com", "zhimg.com", "weibo.com", "weibo.cn", "douyin.com",
    "iesdouyin.com", "bilibili.com", "b23.tv", "douban.com", "tieba.baidu.com", "zhidao.baidu.com",
    "baijiahao.baidu.com", "kuaishou.com", "toutiao.com", "mp.weixin.qq.com", "jianshu.com", "reddit.com",
    "quora.com", "tiktok.com", "youtube.com", "youtu.be", "facebook.com", "instagram.com", "x.com", "twitter.com",
    "medium.com", "pinterest.com",
)
# 只用来追踪来源、不决定是哪一页的查询参数(比同一个页面时去掉)。认不出的参数一律留着: 留错了只是对不上、这条出处
# 丢掉; 去错了会把 ?id=1 和 ?id=2 当成同一页, 让没搜到的那一页冒充出处。
TRACKING_PARAMS = frozenset({
    "spm", "from", "source", "src", "ref", "ref_src", "ref_url", "referrer", "fbclid", "gclid", "gclsrc", "dclid",
    "msclkid", "yclid", "igshid", "wbraid", "gbraid", "mc_cid", "mc_eid", "mkt_tok", "_ga", "_gl", "scene",
    "isappinstalled", "sharer_sharetime", "sharer_shareid", "bd_vid", "hmsr", "hmpl", "hmcu", "hmkw", "hmci",
})
TRACKING_PREFIXES = ("utm_", "xsec_", "share_", "pk_", "mtm_", "_hs", "hsa_", "vero_")
_SAYABLE = {"yes": "yes", "careful": "careful", "直接说": "yes", "小心说": "careful"}
# 用户视角条目(见文件头)
USER_VIEW_WORDS = frozenset({"user", "用户视角", "用户"})
USER_VIEW_CAUTION = "这是用户的说法和体验，不是官方结论：写的时候用「有人说」「不少人觉得」的口吻，别说成定论。"
MATERIAL_SOURCE = "小红书用户说法"
REFS_MAX = 8                       # 一条 / 一个题最多引几篇摘录
_REF_RE = re.compile(r"^[Nn](\d{1,3})$")
_SEP = re.compile(r"[、,，;；]")
_SRC_SEP = re.compile(r"[｜|]")
_SENTENCE_END = "。；;！!？?"


def clean_text(raw) -> str:
    """一句话: NFKC、空白(含换行)并成一个空格、去头尾。不是字符串、带控制字符或像在下指令的回空串。"""
    if not isinstance(raw, str):
        return ""
    text = " ".join(unicodedata.normalize("NFKC", raw).split())
    if not text or _ctx._bad_char(text) or _ctx._suspect(text):
        return ""
    return text


def norm_title(raw) -> str:
    """比重复用的标题: NFKC、小写、去掉空白和标点。"""
    text = unicodedata.normalize("NFKC", str(raw or "")).lower()
    return "".join(ch for ch in text if ch.isalnum())


def entry_key(title: str) -> str:
    return KEY_PREFIX + hashlib.sha256(norm_title(title).encode("utf-8")).hexdigest()[:10]


def norm_url(raw) -> str:
    """比对用的链接: scheme、域名小写, 去 www.、默认端口、#片段、结尾的 /。认不出来的回空串。"""
    if not isinstance(raw, str):
        return ""
    try:
        parts = urlsplit(raw.strip())
    except ValueError:
        return ""
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        return ""
    host = parts.hostname.lower()
    host = host.removeprefix("www.")
    path = parts.path.rstrip("/")
    return urlunsplit(("https", host, path, parts.query, ""))


def host_of(raw) -> str:
    u = norm_url(raw)
    return urlsplit(u).hostname or "" if u else ""


def is_ugc(raw) -> bool:
    host = host_of(raw)
    return bool(host) and any(host == h or host.endswith("." + h) for h in UGC_HOSTS)


def _is_tracking(name: str) -> bool:
    low = name.lower()
    return low in TRACKING_PARAMS or low.startswith(TRACKING_PREFIXES)


def _page_key(norm: str) -> str:
    """同一个页面: 去掉追踪参数(模型抄链接时常把 utm 之类的丢掉, 也会多抄几个), 其余参数排好序留着
    (?id=1 和 ?id=2 是两页)。"""
    if not norm:
        return ""
    base, _, query = norm.partition("?")
    kept = sorted((k, v) for k, v in parse_qsl(query, keep_blank_values=True) if not _is_tracking(k))
    return "page:" + base + ("?" + urlencode(kept) if kept else "")


def allowed_sources(results: list[dict]) -> dict[str, dict]:
    """一次请求搜到的链接 → {规范化链接: {"url", "title"}}, 另按页面(去掉追踪参数)各记一份。帖子站的不收。"""
    out: dict[str, dict] = {}
    for r in results or []:
        url = r.get("url") if isinstance(r, dict) else None
        key = norm_url(url)
        if not key or is_ugc(url) or key in out:
            continue
        hit = {"url": str(url).strip(), "title": clean_text(r.get("title"))}
        out[key] = hit
        out.setdefault(_page_key(key), hit)
    return out


def ugc_sources(results: list[dict]) -> dict[str, dict]:
    """一次请求搜到的帖子、问答、视频站链接(``allowed_sources`` 不收的那些), 形状同 allowed。只给用户视角的条目当出处。"""
    out: dict[str, dict] = {}
    for r in results or []:
        url = r.get("url") if isinstance(r, dict) else None
        key = norm_url(url)
        if not key or not is_ugc(url) or key in out:
            continue
        hit = {"url": str(url).strip(), "title": clean_text(r.get("title"))}
        out[key] = hit
        out.setdefault(_page_key(key), hit)
    return out


def material_notes(material) -> dict[str, dict]:
    """面板采的小红书摘要 → {"N1": {"q", "title", "text", "likes", "comments"}, ...}: 按顺序编号, 标题、正文、热评都空的
    不编号(换到 SocialDataX 时笔记没标题、只有热评, 照样编号)。定题、查证、核对引用都用这一份编号。"""
    out: dict[str, dict] = {}
    notes = material.get("notes") if isinstance(material, dict) else None
    for n in notes if isinstance(notes, list) else []:
        if not isinstance(n, dict):
            continue
        title = clean_text(n.get("title"))
        text = clean_text(n.get("text"))
        raw_comments = n.get("comments") if isinstance(n.get("comments"), list) else []
        comments = [c for c in (clean_text(x) for x in raw_comments[:8]) if c]
        if not (title or text or comments):
            continue
        likes = n.get("likes")
        out[f"N{len(out) + 1}"] = {"q": clean_text(n.get("q")), "title": title, "text": text, "comments": comments,
                                   "likes": likes if isinstance(likes, int) and not isinstance(likes, bool) else 0}
    return out


def clean_refs(raw, notes: dict[str, dict] | None) -> list[str]:
    """模型写的摘录编号 → 摘要里真有的那几个(规范成 N3 这样, 去重, 最多 REFS_MAX 个)。"""
    out: list[str] = []
    for v in raw if isinstance(raw, list) else []:
        m = _REF_RE.match(v.strip()) if isinstance(v, str) else None
        ref = f"N{int(m.group(1))}" if m else ""
        if ref and ref in (notes or {}) and ref not in out:
            out.append(ref)
            if len(out) >= REFS_MAX:
                break
    return out


def material_source_name(refs: list[str], notes: dict[str, dict]) -> str:
    """引了摘要的用户视角条目补的那一行出处名: 「小红书用户说法（搜「词」，3 篇笔记）」, 不超过 SOURCE_NAME_MAX。"""
    qs = list(dict.fromkeys(_SRC_SEP.sub(" ", notes[r]["q"]).strip() for r in refs if notes[r].get("q")))
    qs = [q for q in qs if q]
    tail = f"{len(refs)} 篇笔记"
    for k in range(min(len(qs), 3), 0, -1):
        name = f"{MATERIAL_SOURCE}（搜{''.join(f'「{q}」' for q in qs[:k])}，{tail}）"
        if len(name) <= K.SOURCE_NAME_MAX:
            return name
    return f"{MATERIAL_SOURCE}（{tail}）"


def is_user_view(raw: dict) -> bool:
    return clean_text(raw.get("view")) in USER_VIEW_WORDS


def source_urls(allowed: dict[str, dict]) -> list[str]:
    """allowed 里不重复的原链接(按页面另记的那份不重复算)。"""
    return list(dict.fromkeys(v["url"] for v in allowed.values()))


def match_source(allowed: dict[str, dict], url) -> dict | None:
    """模型写的链接对得上这次搜到的哪一个: 先比整条, 再比同一个页面(只去掉追踪参数, 决定是哪一页的参数要对得上)。
    对上了回搜索结果里的那一条(用它的原链接)。"""
    key = norm_url(url)
    if not key:
        return None
    return allowed.get(key) or allowed.get(_page_key(key))


def this_month(now: datetime | None = None) -> str:
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m")


def _short(raw, cap: int) -> str:
    """一句话超过 cap: 截到 cap 以内最后一个句末标点; 没有句末标点回空串(不截半句)。"""
    text = clean_text(raw)
    if len(text) <= cap:
        return text
    cut = max(text.rfind(ch, 0, cap) for ch in _SENTENCE_END)
    return text[:cut + 1] if cut > 0 else ""


def _items(raw, cap: int, limit: int, *, no_sep: bool = False) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for v in raw if isinstance(raw, list) else []:
        text = clean_text(v)
        if not text or len(text) > cap or (no_sep and _SEP.search(text)):
            continue
        n = norm_title(text) or text
        if n in seen:
            continue
        seen.add(n)
        out.append(text)
        if len(out) >= limit:
            break
    return out


def _pick_sources(raw_sources, pools: list[dict[str, dict]], limit: int) -> list[dict]:
    """模型写的出处里, 链接对得上 pools(这次搜到的)的那几个, 按模型写的顺序, 去重, 最多 limit 个。"""
    sources: list[dict] = []
    seen_urls: set[str] = set()
    for s in raw_sources if isinstance(raw_sources, list) else []:
        if not isinstance(s, dict):
            continue
        hit = next((h for h in (match_source(pool, s.get("url")) for pool in pools) if h), None)
        key = norm_url(hit["url"]) if hit else ""
        if not hit or key in seen_urls:
            continue
        url = hit["url"]
        if not url.startswith("https://") or " " in url or len(url) > K.SOURCE_URL_MAX:
            continue
        name = _SRC_SEP.sub(" ", clean_text(s.get("name")) or hit.get("title") or host_of(url))
        name = " ".join(name.split())[:K.SOURCE_NAME_MAX].strip() or host_of(url)[:K.SOURCE_NAME_MAX]
        seen_urls.add(key)
        sources.append({"name": name, "url": url})
        if len(sources) >= limit:
            break
    return sources


def _user_caution(raw) -> str:
    """用户视角条目的注意: 固定那一句在前, 模型写的跟在后面(放不下就只留固定那句)。"""
    extra = _short(raw, K.CAUTION_MAX - len(USER_VIEW_CAUTION))
    if extra and clean_text(extra) not in clean_text(USER_VIEW_CAUTION):
        return USER_VIEW_CAUTION + extra
    return USER_VIEW_CAUTION


def shape_entry(raw, *, facets: list[str], allowed: dict[str, dict], as_of_default: str,
                ugc: dict[str, dict] | None = None, notes: dict[str, dict] | None = None) -> tuple[dict | None, str]:
    """模型交回来的一条 → (收拾好的条目, "") 或 (None, 丢掉的原因词)。原因词: not_object / bad_title / bad_kind /
    no_points / no_source / invalid。``ugc`` / ``notes`` 只给用户视角的条目用(见文件头)。"""
    if not isinstance(raw, dict):
        return None, "not_object"
    title = clean_text(raw.get("title"))
    if not title or len(title) > K.TITLE_MAX:
        return None, "bad_title"
    kind = clean_text(raw.get("kind"))
    if kind not in K.KINDS:
        return None, "bad_kind"
    tags: dict[str, str] = {}
    raw_tags = raw.get("tags") if isinstance(raw.get("tags"), dict) else {}
    for k, v in raw_tags.items():
        val = clean_text(v)
        if k in facets and val and len(val) <= K.TAG_VALUE_MAX and not re.search(r"[；;=]", val):
            tags[k] = val
    aliases = _items(raw.get("aliases"), K.ALIAS_MAX, K.ALIASES_MAX, no_sep=True)
    if not aliases and len(title) <= K.ALIAS_MAX and not _SEP.search(title):
        aliases = [title]
    points = _items(raw.get("points"), K.POINT_MAX, K.POINTS_MAX)
    if not points:
        return None, "no_points"
    user = is_user_view(raw)
    if user:
        refs = clean_refs(raw.get("notes"), notes)
        sources = _pick_sources(raw.get("sources"), [allowed, ugc or {}], K.SOURCES_MAX - (1 if refs else 0))
        if refs:
            sources.append({"name": material_source_name(refs, notes or {}), "url": ""})
    else:
        sources = _pick_sources(raw.get("sources"), [allowed], K.SOURCES_MAX)
    if not sources:
        return None, "no_source"
    as_of = clean_text(raw.get("as_of"))
    entry = {
        "key": entry_key(title), "title": title, "kind": kind, "tags": tags, "aliases": aliases, "points": points,
        "caution": _user_caution(raw.get("caution")) if user else _short(raw.get("caution"), K.CAUTION_MAX),
        "sources": sources,
        "sayable": "careful" if user else _SAYABLE.get(clean_text(raw.get("sayable")), "careful"),
        "as_of": as_of if K.AS_OF_RE.match(as_of) else as_of_default,
        "status": "draft", "reviewed_by": "",
    }
    if K.validate_entry(entry, facets):
        return None, "invalid"
    return entry, ""


def clean_topics(raw, *, existing_titles: set[str], limit: int, notes: dict[str, dict] | None = None) -> list[dict]:
    """定题那一步交回来的题: 标题收拾好、类型认得、和包里已有的 / 彼此不重复, 最多 limit 个。
    回 [{"title", "kind", "ask", "view", "notes"}]: 用户视角的题 view = "user", notes = 摘要里对得上的编号。"""
    out: list[dict] = []
    seen = set(existing_titles)
    for t in raw if isinstance(raw, list) else []:
        if not isinstance(t, dict):
            continue
        title = clean_text(t.get("title"))
        n = norm_title(title)
        if not title or len(title) > K.TITLE_MAX or not n or n in seen:
            continue
        kind = clean_text(t.get("kind"))
        seen.add(n)
        user = is_user_view(t)
        out.append({"title": title, "kind": kind if kind in K.KINDS else "", "ask": clean_text(t.get("ask"))[:80],
                    "view": "user" if user else "", "notes": clean_refs(t.get("notes"), notes) if user else []})
        if len(out) >= limit:
            break
    return out
