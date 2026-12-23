"""Akışları toplar, tekilleştirir ve konu başına aday listesi üretir."""
from __future__ import annotations

import calendar
import datetime as dt
import difflib
import re
import sys
import time
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import feedparser
import requests
from bs4 import BeautifulSoup, NavigableString, Tag

from .util import canon_url, is_http_url, item_id

# Geçici sunucu hatalarında (hız sınırı, geçici kesinti, Cloudflare 52x) bir kez daha denenir.
TRANSIENT = {429, 500, 502, 503, 504, 520, 522, 524}
RETRY_WAIT = 8      # saniye; Retry-After başlığı varsa o kullanılır (en çok RETRY_WAIT_MAX)
RETRY_WAIT_MAX = 30
BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/124.0 Safari/537.36")
UA = "gunun-okumalari/0.1 (+https://github.com/terzioglumtn/gunun_okumalari)"

# Derleme (roundup) yazılarında asıl makale olmayan, gürültü bağlantı alanları.
DEFAULT_SKIP_DOMAINS = {
    "twitter.com", "x.com", "facebook.com", "linkedin.com", "instagram.com",
    "feedburner.com", "feeds.feedburner.com", "t.co", "bit.ly", "mailto",
}
MIN_LINK_TEXT = 15  # "here", "read more" gibi kısa bağlantı metinlerini ele


@dataclass
class Item:
    id: str
    topic: str
    source: str
    kind: str
    url: str
    title: str
    snippet: str
    published: dt.datetime | None
    via: str = ""   # derleme kaynağı (ör. "Morning Dew"); boşsa doğrudan kaynak
    backlog: bool = False   # pencere dışı, daha önce önerilmemiş eski yayın (backlog: true akışlarında)


def _text(html: str, limit: int) -> str:
    soup = BeautifulSoup(html or "", "html.parser")
    t = re.sub(r"\s+", " ", soup.get_text(" ")).strip()
    return t[:limit]


def _read(url: str) -> bytes:
    if url.startswith("file://"):
        return Path(url[7:]).read_bytes()
    # Bazı siteler bot imzasında bağlantıyı yarıda keser ("Response ended prematurely"):
    # önce kendi UA'mızla, olmazsa tarayıcı benzeri başlıklarla bir kez daha dener.
    attempts = [{"User-Agent": UA},
                {"User-Agent": BROWSER_UA, "Accept": "application/rss+xml, application/xml;q=0.9, */*;q=0.8",
                 "Accept-Language": "tr,en;q=0.8"}]
    last: Exception | None = None
    for h in attempts:
        try:
            r = requests.get(url, headers=h, timeout=20)
            r.raise_for_status()
            return r.content
        except Exception as e:  # noqa: BLE001 - son hata aşağıda yeniden fırlatılır
            last = e
    # Geçici hata (429 hız sınırı, 5xx): kısa bir bekleme sonrası son bir deneme.
    resp = getattr(last, "response", None)
    if getattr(resp, "status_code", None) in TRANSIENT:
        try:
            wait = min(float(resp.headers.get("Retry-After", RETRY_WAIT)), RETRY_WAIT_MAX)
        except (TypeError, ValueError):
            wait = RETRY_WAIT
        time.sleep(wait)
        try:
            r = requests.get(url, headers=attempts[-1], timeout=20)
            r.raise_for_status()
            return r.content
        except Exception as e:  # noqa: BLE001
            last = e
    # 403: bazı siteler (ör. *.substack.com) bağlantının TLS parmak izine bakar; tarayıcı taklidiyle son deneme.
    status = getattr(getattr(last, "response", None), "status_code", None)
    if status == 403:
        try:
            from curl_cffi import requests as creq
        except ImportError:
            raise last  # type: ignore[misc]
        r = creq.get(url, impersonate="chrome", timeout=20)
        if r.status_code < 400:
            return r.content
        raise ValueError(f"{status} (tarayıcı taklidiyle de {r.status_code}) {url}")
    raise last  # type: ignore[misc]


def _published(entry) -> dt.datetime | None:
    ts = entry.get("published_parsed") or entry.get("updated_parsed")
    # feedparser UTC döndürür; mktime yerel saat varsayar, timegm doğru dönüşümdür.
    return dt.datetime.fromtimestamp(calendar.timegm(ts), dt.timezone.utc) if ts else None


def _entry_html(entry) -> str:
    if entry.get("content"):
        return entry["content"][0].get("value", "")
    return entry.get("summary") or ""


def _domain(url: str) -> str:
    host = urlsplit(url).netloc.lower()
    return host[4:] if host.startswith("www.") else host


def _skipped(url: str, skip: set[str]) -> bool:
    d = _domain(url)
    return any(d == s or d.endswith("." + s) for s in skip)


def _is_heading(tag: Tag) -> bool:
    """Başlık etiketi ya da yalnızca kalın metin içeren, bağlantısız paragraf."""
    if tag.name in ("h1", "h2", "h3", "h4", "h5", "h6"):
        return True
    if tag.name in ("p", "div") and not tag.find("a"):
        bold = tag.find(["strong", "b"])
        text = tag.get_text(" ", strip=True)
        return bool(bold) and bold.get_text(" ", strip=True) == text and len(text) < 80
    return False


def expand_roundup(feed: dict, entry, post_published) -> list[Item]:
    """Bir derleme yazısındaki (ör. Dew Drop) dış bağlantıları ayrı aday maddelere çevirir.

    Derlemenin kendisi aday OLMAZ; içindeki asıl makaleler olur. Bağlantı metni başlık,
    en yakın üst başlık bölüm, bağlantıyı izleyen '(Yazar)' ise yazar olarak alınır.
    """
    skip = DEFAULT_SKIP_DOMAINS | set(feed.get("skip_domains", []))
    if entry.get("link"):
        skip.add(_domain(entry["link"]))  # derlemenin kendi sitesine giden bağlantılar aday olmaz
    soup = BeautifulSoup(_entry_html(entry), "html.parser")
    via = feed.get("via") or feed["name"]
    skip_sections = [x.lower() for x in feed.get("skip_sections", [])]
    only_sections = {x.lower() for x in feed.get("only_sections", [])}  # tam eşleşme; verilirse yalnızca bunlar
    section = ""
    skipping = bool(only_sections)  # ilk bölüm başlığına kadar olan giriş metni, izin listesinde sayılmaz
    seen: set[str] = set()
    out: list[Item] = []
    for node in soup.descendants:
        if not isinstance(node, Tag):
            continue
        if _is_heading(node):
            section = node.get_text(" ", strip=True)
            if only_sections:
                skipping = section.lower() not in only_sections
            else:
                skipping = any(x in section.lower() for x in skip_sections)
            continue
        if node.name != "a" or skipping:
            continue
        href = (node.get("href") or "").strip()
        text = re.sub(r"\s+", " ", node.get_text(" ", strip=True))
        if (not is_http_url(href) or _skipped(href, skip) or len(text) < MIN_LINK_TEXT
                or canon_url(href) in seen):
            continue
        seen.add(canon_url(href))
        author = ""
        nxt = node.next_sibling
        if isinstance(nxt, NavigableString):
            m = re.match(r"\s*\(([^)]{2,60})\)", str(nxt))
            author = m.group(1).strip() if m else ""
        parts = [f"Bölüm: {section}" if section else "", f"Yazar: {author}" if author else ""]
        out.append(Item(
            id=item_id(href), topic=feed["topic"], source=_domain(href),
            kind=feed.get("kind", "article"), url=href, title=text,
            snippet=". ".join(p for p in parts if p), published=post_published, via=via))
    return out


def _section_of(item: Item) -> str:
    m = re.match(r"Bölüm: (.*?)(?:\. Yazar: .*)?$", item.snippet)
    return m.group(1) if m else ""


def _section_counts(items: list[Item]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for i in items:
        counts[_section_of(i)] = counts.get(_section_of(i), 0) + 1
    return counts


def spread_by_section(items: list[Item]) -> list[Item]:
    """Bölümleri sırayla karıştırır; cap uygulanınca sondaki bölümler (ör. .NET, Web) kesilmesin."""
    groups: dict[str, list[Item]] = {}
    for i in items:
        groups.setdefault(_section_of(i), []).append(i)
    out: list[Item] = []
    for k in range(max((len(g) for g in groups.values()), default=0)):
        out += [g[k] for g in groups.values() if k < len(g)]
    return out


def parse_trending(feed: dict, html: str) -> list[Item]:
    """github.com/trending sayfasından depo adaylarını çıkarır (resmî RSS/API yok)."""
    soup = BeautifulSoup(html, "html.parser")
    out: list[Item] = []
    for row in soup.select("article.Box-row"):
        a = row.select_one("h2 a[href]")
        href = (a.get("href") or "").strip() if a else ""
        if not re.fullmatch(r"/[\w.-]+/[\w.-]+", href):
            continue
        name = re.sub(r"\s+", "", a.get_text()) or href.strip("/")
        desc_tag = row.select_one("p")
        desc = re.sub(r"\s+", " ", desc_tag.get_text(" ", strip=True)) if desc_tag else ""
        lang_tag = row.select_one('[itemprop="programmingLanguage"]')
        lang = lang_tag.get_text(strip=True) if lang_tag else ""
        row_text = re.sub(r"\s+", " ", row.get_text(" ", strip=True))
        m = re.search(r"([\d,.]+)\s+stars?\s+(today|this week|this month)", row_text)
        period = {"today": "Bugün", "this week": "Bu hafta", "this month": "Bu ay"}
        today = f"{period[m.group(2)]} {m.group(1)} yıldız. " if m else ""
        parts = [f"Depo: {desc}." if desc else "Depo (açıklama yok).",
                 f"Dil: {lang}." if lang else "", today]
        out.append(Item(
            id=item_id("https://github.com" + href), topic=feed["topic"], source=feed["name"],
            kind=feed.get("kind", "repo"), url="https://github.com" + href, title=name,
            snippet=" ".join(x for x in parts if x).strip(), published=None))
    print(f'trending "{feed["name"]}": {len(out)} depo', file=sys.stderr)
    if len(out) < feed.get("min_links", 3):
        raise ValueError(
            f"trending sayfası ayrıştırılamadı ({len(out)} depo, sayfa {len(html)} karakter); "
            "sayfa yapısı değişmiş olabilir")
    return out


TR_MONTHS = {m: i for i, m in enumerate(
    ["ocak", "şubat", "mart", "nisan", "mayıs", "haziran", "temmuz", "ağustos",
     "eylül", "ekim", "kasım", "aralık"], 1)}
TR_DATE = re.compile(r"(\d{1,2})\s+(" + "|".join(TR_MONTHS) + r")\s+(\d{4})", re.I)


def _tr_date(text: str) -> dt.datetime | None:
    m = TR_DATE.search(text)
    if not m:
        return None
    month = TR_MONTHS[m.group(2).lower().replace("I", "ı")]
    return dt.datetime(int(m.group(3)), month, int(m.group(1)), 12, tzinfo=dt.timezone.utc)


def route_topic(feed: dict, title: str, kind_label: str, program: str = "") -> str | None:
    """routes: [{match: <başlık regex>, type: <tür>, program: <program regex>, topic: <konu|null>}] — ilk eşleşen kazanır."""
    for r in feed.get("routes", []):
        if "match" in r and not re.search(r["match"], title, re.I):
            continue
        if "type" in r and r["type"].lower() != kind_label.lower():
            continue
        if "program" in r and not re.search(r["program"], program, re.I):
            continue
        return r.get("topic")
    return feed["topic"]


def parse_kume(feed: dict, html: str) -> list[Item]:
    """kumevakfi.org/yayinlar arşiv sayfası (RSS yok). Her yayın bir kart bağlantısıdır:
    <a href="/slug" data-badge="Bülten" class="card2"> … .label2-prog (program) … h3.card2-title …
    p.card2-excerpt … span.card2-date ("13 Kasım 2026")."""
    base = feed.get("base", "https://kumevakfi.org")
    allowed = {t.lower() for t in feed.get("types", [])}
    soup = BeautifulSoup(html, "html.parser")
    out: list[Item] = []
    seen: set[str] = set()
    for card in soup.select("a.card2[href]"):
        href = card["href"].strip()
        if href.startswith("/"):
            href = base + href
        if not re.fullmatch(re.escape(base) + r"/[a-z0-9-]+/?", href) or href in seen:
            continue
        get = lambda sel: re.sub(r"\s+", " ", t.get_text(" ", strip=True)) if (t := card.select_one(sel)) else ""
        title, date_txt = get(".card2-title"), get(".card2-date")
        published = _tr_date(date_txt)
        if not title or not published:
            continue
        label = (card.get("data-badge") or get(".label2-badge")).strip()
        if allowed and label.lower() not in allowed:
            continue
        program = get(".label2-prog")
        topic = route_topic(feed, title, label, program)
        if not topic:
            continue
        seen.add(href)
        excerpt = get(".card2-excerpt")
        snippet = " ".join(x for x in [f"Tür: {label}." if label else "", f"Program: {program}." if program else "",
                                       excerpt] if x)
        out.append(Item(id=item_id(href), topic=topic, source=feed["name"], kind=feed.get("kind", "article"),
                        url=href, title=title, snippet=snippet, published=published))
    print(f'kume "{feed["name"]}": {len(out)} yayın', file=sys.stderr)
    if len(out) < feed.get("min_links", 3):
        raise ValueError(f"Küme arşivi ayrıştırılamadı ({len(out)} yayın, sayfa {len(html)} karakter); "
                         "sayfa yapısı değişmiş olabilir")
    return out


MIA_MAX_ID: dict[str, int] = {}   # akış adı -> sayfada görülen en büyük yayın ID'si (haftalık durum için)
_OLD = dt.datetime(2000, 1, 1, tzinfo=dt.timezone.utc)
_MIA_LINK = re.compile(r"(?:^|/)yayin-[a-z0-9-]+-(\d+)\.html$")


def parse_mia(feed: dict, html: str) -> list[Item]:
    """mia.edu.tr yayın listesi sayfaları (RSS ve tarih yok). Her yayın bir başlık + "devamı" bağlantısıdır:
    https://mia.edu.tr/yayin-<slug>-<ID>.html. Tarih yok; ID yayın sırasını verir.
    _new_above (önceki haftalık derlemede görülen en büyük ID; yoksa new_from_id - 1) üstündeki yayınlar
    "yeni" sayılır (published=None). Diğerleri eski yayındır: published çok eski bir tarihe konur, böylece
    pencere dışında kalır ve backlog akışlarında arşiv adayı olur. min_id altı hiç alınmaz."""
    base = feed.get("base", "https://mia.edu.tr")
    label = feed.get("label", "")
    min_id = int(feed.get("min_id", 0))
    new_above = int(feed.get("_new_above", int(feed.get("new_from_id", 1)) - 1))
    soup = BeautifulSoup(html, "html.parser")
    out: list[Item] = []
    seen: set[int] = set()
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        m = _MIA_LINK.search(href)
        if not m:
            continue
        pid = int(m.group(1))
        if pid in seen or pid < min_id:
            continue
        url = href if href.startswith("http") else base.rstrip("/") + "/" + href.lstrip("/")
        text = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
        heading = a.find_previous(["h1", "h2", "h3", "h4", "h5"])
        title = text if text and text.lower() not in ("devamı", "devami", "devamını oku") else ""
        if not title and heading:
            title = re.sub(r"\s+", " ", heading.get_text(" ", strip=True))
        if not title:
            continue
        # Kartın gövdesinden kısa bir özet (başlık ile bağlantı arasındaki metin)
        excerpt = ""
        if heading:
            parts = []
            for sib in heading.find_all_next(string=True, limit=40):
                if sib.find_parent("a") is a:
                    break
                t = sib.strip()
                if t and t != title:
                    parts.append(t)
            excerpt = re.sub(r"\s+", " ", " ".join(parts))[:300]
        seen.add(pid)
        snippet = " ".join(x for x in [f"Tür: {label}." if label else "", excerpt] if x)
        out.append(Item(id=item_id(url), topic=feed["topic"], source=feed["name"], kind=feed.get("kind", "article"),
                        url=url, title=title, snippet=snippet, published=None if pid > new_above else _OLD))
    out.sort(key=lambda i: -int(_MIA_LINK.search(i.url).group(1)))
    if seen:
        MIA_MAX_ID[feed["name"]] = max(seen)
    print(f'mia "{feed["name"]}": {len(out)} yayın, yeni (ID>{new_above}): '
          f'{sum(1 for i in out if i.published is None)}', file=sys.stderr)
    if not out and feed.get("require_links", False):
        raise ValueError(f"MİA sayfası ayrıştırılamadı (sayfa {len(html)} karakter)")
    return out


_XML_BAD = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")
_BARE_AMP = re.compile(r"&(?!(?:#\d+|#x[0-9a-fA-F]+|[A-Za-z][A-Za-z0-9]*);)")
_ITEM = re.compile(r"<item\b.*?</item>", re.S | re.I)


def parse_feed_bytes(raw: bytes):
    """feedparser ile ayrıştırır; XML bozuksa ve hiç yazı çıkmazsa toleranslı yola düşer.

    1) Geçersiz kontrol karakterlerini ve kaçışsız '&' işaretlerini temizleyip yeniden dener.
    2) Yine olmazsa yalnızca <item> bloklarını ayıklayıp yeni bir RSS kabuğuna koyar
       (bozuk başlık/kanal alanları yoksayılır; CDATA içerikleri korunur).
    """
    parsed = feedparser.parse(raw)
    if parsed.entries or not parsed.bozo:
        return parsed
    text = raw.decode("utf-8", errors="replace")
    clean = _BARE_AMP.sub("&amp;", _XML_BAD.sub("", text.lstrip("\ufeff \t\r\n")))
    again = feedparser.parse(clean.encode("utf-8"))
    if again.entries:
        return again
    items = _ITEM.findall(clean)
    if items:
        shell = '<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>x</title>' \
                + "".join(items) + "</channel></rss>"
        last = feedparser.parse(shell.encode("utf-8"))
        if last.entries:
            return last
    return parsed


def fetch_feed(feed: dict) -> list[Item]:
    if feed.get("html") == "kume":
        return parse_kume(feed, _read(feed["url"]).decode("utf-8", errors="replace"))
    if feed.get("html") == "mia":
        return parse_mia(feed, _read(feed["url"]).decode("utf-8", errors="replace"))
    if feed.get("html") == "trending":
        return parse_trending(feed, _read(feed["url"]).decode("utf-8", errors="replace"))
    parsed = parse_feed_bytes(_read(feed["url"]))
    if parsed.bozo and not parsed.entries:
        raise ValueError(f"akış okunamadı: {parsed.bozo_exception}")
    items: list[Item] = []
    for e in parsed.entries:
        published = _published(e)
        if feed.get("roundup"):
            # Yalnızca zaman penceresine giren yazıları aç (gereksiz ayrıştırma olmasın).
            if feed.get("_since") and published and published < feed["_since"]:
                continue
            found = expand_roundup(feed, e, published)
            print(f'roundup "{feed["name"]}": {len(found)} bağlantı, '
                  f'bölümler: {_section_counts(found)}',
                  file=sys.stderr)
            if len(found) < feed.get("min_links", 5):
                raise ValueError(
                    f"derleme ayrıştırılamadı ({len(found)} bağlantı, içerik "
                    f"{len(_entry_html(e))} karakter); akışın içerik yapısını kontrol edin")
            items += found
            continue
        link = e.get("link") or ""
        if link.startswith("/"):            # göreli bağlantı (ör. TCMB akışları): akış adresine göre tamamla
            link = urljoin(feed["url"], link)
        title = (e.get("title") or "").strip()
        if not title or not is_http_url(link):
            continue
        items.append(Item(
            id=item_id(link), topic=feed["topic"], source=feed["name"],
            kind=feed.get("kind", "article"), url=link, title=title,
            snippet=_text(_entry_html(e), 300), published=published))
    return items


def _is_seen(url: str, seen, days: int) -> bool:
    """seen: {kanonik url: kaç gün önce yayımlandı} sözlüğü (veya eski kullanım: url kümesi)."""
    key = canon_url(url)
    if isinstance(seen, dict):
        return key in seen and seen[key] <= days
    return key in seen


def collect(cfg: dict, now: dt.datetime, seen_urls):
    """Konu -> aday listesi ve hata listesini döndürür."""
    run = cfg["run"]
    per_topic: dict[str, list[list[Item]]] = {}
    errors: list[str] = []
    feeds = [f for f in cfg["feeds"] if f.get("enabled", True)]

    for feed in feeds:
        # Haftalık yayınlar için akış bazında daha uzun pencere (lookback_hours); tekrar, seen kontrolüyle engellenir.
        f_since = now - dt.timedelta(hours=feed.get("lookback_hours", run["lookback_hours"]))
        try:
            items = fetch_feed({**feed, "_since": f_since})
        except Exception as exc:  # tek akışın hatası tüm hattı durdurmasın
            errors.append(f'{feed["name"]}: {exc}')
            continue
        days = feed.get("seen_days", run["seen_days"])
        unseen = [i for i in items if not _is_seen(i.url, seen_urls, days)]
        fresh = [i for i in unseen if i.published is None or i.published >= f_since]
        if feed.get("backlog"):
            # Pencere dışı ama hiç önerilmemiş eski yayınlar: yeni yayınlar yetmezse kullanılmak üzere (en yeniden eskiye)
            old = [replace(i, backlog=True) for i in unseen if i not in fresh]
            old.sort(key=lambda i: i.published or _OLD, reverse=True)
            fresh = fresh + old[:feed.get("backlog_cap", 10)]
        fresh.sort(key=lambda i: (not i.backlog, i.published or now), reverse=True)
        if feed.get("roundup"):
            fresh = spread_by_section(fresh)
        cap = feed.get("cap", run["per_feed_cap"])  # derleme akışları için daha yüksek olabilir
        # Bir akış birden çok konuya dağıtabilir (routes); her konu kendi listesini alır.
        for topic in dict.fromkeys(i.topic for i in fresh) or [feed["topic"]]:
            mine = [i for i in fresh if i.topic == topic]
            per_topic.setdefault(topic, []).append([i for i in mine if not i.backlog][:cap]
                                                   + [i for i in mine if i.backlog])

    candidates: dict[str, list[Item]] = {}
    for topic, lists in per_topic.items():
        candidates[topic] = _merge(lists, run["candidates_per_topic"])
    return candidates, errors, len(feeds)


def _merge(lists: list[list[Item]], cap: int) -> list[Item]:
    """Akışları sırayla karıştırır (gürültülü akış diğerlerini ezmesin) ve tekilleştirir."""
    out: list[Item] = []
    urls: set[str] = set()
    titles: list[str] = []
    depth = max((len(l) for l in lists), default=0)
    for i in range(depth):
        for lst in lists:
            if i >= len(lst):
                continue
            item = lst[i]
            cu = canon_url(item.url)
            if cu in urls:
                continue
            lowered = item.title.lower()
            if any(difflib.SequenceMatcher(None, lowered, t).quick_ratio() > 0.92
                   and difflib.SequenceMatcher(None, lowered, t).ratio() > 0.9
                   for t in titles):
                continue
            urls.add(cu)
            titles.append(lowered)
            out.append(item)
            if len(out) >= cap:
                return out
    return out


def fetch_article_text(url: str, fallback: str, limit: int = 6000) -> str:
    """Seçilen madde için sayfa metnini çeker; olmazsa akıştaki özete döner."""
    try:
        html = _read(url).decode("utf-8", errors="replace")
        soup = BeautifulSoup(html, "html.parser")
        for tag in soup(["script", "style", "nav", "footer", "header", "aside", "form"]):
            tag.decompose()
        paras = [p.get_text(" ", strip=True) for p in soup.find_all("p")]
        text = re.sub(r"\s+", " ", " ".join(p for p in paras if len(p) > 40)).strip()
        return text[:limit] if len(text) > 200 else fallback
    except Exception:
        return fallback
