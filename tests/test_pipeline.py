import datetime as dt
import json
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from src import pipeline
from src.collect import collect
from src.llm import LLM
from src.render import render_all
from src.util import canon_url, extract_json, safe_url

FIXTURE = Path(__file__).parent / "fixtures" / "sample.xml"
NOW = dt.datetime(2026, 11, 18, 5, 0, tzinfo=dt.timezone.utc)


def make_cfg():
    return {
        "site": {"title": "Test", "subtitle": "Alt", "timezone": "Europe/Istanbul",
                 "base_url": "https://example.github.io/x/"},
        "run": {"lookback_hours": 48, "seen_days": 7, "per_feed_cap": 20,
                "candidates_per_topic": 80, "top_n": 3, "max_qa": 3,
                "max_feed_failure_ratio": 0.5},
        "topics": {"dotnet": {"title": ".NET", "desc": "test", "max_items": 7}},
        "feeds": [{"name": "Örnek", "topic": "dotnet", "url": f"file://{FIXTURE}"}],
    }


def test_url_helpers():
    assert canon_url("https://Example.com/a/?utm_source=x&id=1#f") == "https://example.com/a?id=1"
    assert safe_url("javascript:alert(1)") == "#"
    assert safe_url("data:text/html,x") == "#"
    assert safe_url("https://example.com/x") == "https://example.com/x"


def test_extract_json_variants():
    assert extract_json('[{"a": 1}]') == [{"a": 1}]
    assert extract_json('Tabii:\n```json\n[{"a": 1}]\n```') == [{"a": 1}]
    assert extract_json('Sonuç: {"a": 2} bitti') == {"a": 2}
    with pytest.raises(ValueError):
        extract_json("json yok")


def test_collect_filters_and_dedupes():
    cands, errors, n = collect(make_cfg(), NOW, seen_urls=set())
    titles = [i.title for i in cands["dotnet"]]
    assert errors == [] and n == 1
    assert titles.count("Avalonia 12 yayınlandı") == 1      # tekilleştirildi
    assert "Eski haber" not in titles                       # zaman penceresi dışı
    assert "Kötü bağlantı" not in titles                    # javascript: bağlantısı atıldı
    assert len(titles) == 3


def test_collect_excludes_seen():
    seen = {canon_url("https://example.com/wpf")}
    cands, _, _ = collect(make_cfg(), NOW, seen_urls=seen)
    assert all("wpf" not in i.url for i in cands["dotnet"])


def test_collect_reports_feed_errors():
    cfg = make_cfg()
    cfg["feeds"].append({"name": "Yok", "topic": "dotnet", "url": "file:///yok/yok.xml"})
    _, errors, n = collect(cfg, NOW, set())
    assert n == 2 and len(errors) == 1 and errors[0].startswith("Yok")


def test_pipeline_mock_and_render(tmp_path, monkeypatch):
    monkeypatch.setattr(pipeline, "fetch_article_text", lambda url, fb, limit=6000: fb)
    cfg = make_cfg()
    cands, _, _ = collect(cfg, NOW, set())
    llm = LLM("mock", "m1", "m2")
    items = pipeline.run_topic(llm, cfg["topics"]["dotnet"], cands["dotnet"], "ilgi", 3)
    assert items and all(i["title_tr"].startswith("[TR] ") for i in items)

    issue = {"date": "2026-11-18", "issue_no": 1,
             "generated_at": NOW.isoformat(), "backend": "mock",
             "items": items, "top_ids": [i["id"] for i in items][:3],
             "stats": {"feeds": 1, "feed_errors": [], "candidates": {}, "selected": len(items)}}
    # Güvenlik: kötü adres ve HTML'li başlık olan sahte madde ekle
    issue["items"].append({**items[0], "id": "deadbeef", "url": "javascript:alert(1)",
                           "title_tr": "<script>alert(1)</script>", "title_orig": "orijinal"})
    data = tmp_path / "data"
    data.mkdir()
    (data / "2026-11-18.json").write_text(json.dumps(issue, ensure_ascii=False), encoding="utf-8")

    out = tmp_path / "site"
    render_all(cfg, data, out)

    home = (out / "index.html").read_text(encoding="utf-8")
    assert "18 Kasım 2026" in home and "Sayı 1" in home
    assert "<script>alert(1)</script>" not in home           # kaçışlandı
    assert "&lt;script&gt;" in home
    assert 'href="javascript:' not in home                   # kötü bağlantı engellendi
    assert (out / "arsiv" / "2026-11-18.html").exists()
    assert "2026-11-18" in (out / "arsiv" / "index.html").read_text(encoding="utf-8")
    ET.fromstring((out / "feed.xml").read_text(encoding="utf-8"))  # geçerli XML
    assert (out / ".nojekyll").exists() and (out / "style.css").exists()


def test_render_without_issues(tmp_path):
    cfg = make_cfg()
    data = tmp_path / "data"
    data.mkdir()
    render_all(cfg, data, tmp_path / "site")
    assert "Henüz yayınlanmış sayı yok" in (tmp_path / "site" / "index.html").read_text(encoding="utf-8")
    ET.fromstring((tmp_path / "site" / "feed.xml").read_text(encoding="utf-8"))


def test_run_dedupes_items_across_topics(tmp_path, monkeypatch):
    """Aynı haber iki konuda gelirse yayında tek kez ve 'Önce bunlar'da tekrarsız olmalı."""
    import shutil
    import yaml
    from src import run as run_mod, render as render_mod

    root = tmp_path / "repo"
    shutil.copytree(Path(__file__).parent.parent, root,
                    ignore=shutil.ignore_patterns(".git", "data", "site", "__pycache__", ".pytest_cache"))
    cfg = make_cfg()
    cfg["run"]["lookback_hours"] = 24 * 400
    cfg["llm"] = {"backend": "mock", "select_model": "m", "summarize_model": "m"}
    cfg["topics"]["savunma"] = {"title": "Savunma", "desc": "test", "max_items": 5}
    cfg["feeds"] = [{"name": "A", "topic": "dotnet", "url": f"file://{FIXTURE}"},
                    {"name": "B", "topic": "savunma", "url": f"file://{FIXTURE}"}]
    (root / "config" / "config.yaml").write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")
    monkeypatch.setattr(run_mod, "ROOT", root)
    monkeypatch.setattr(render_mod, "ROOT", root)
    monkeypatch.setattr(pipeline, "fetch_article_text", lambda url, fb, limit=6000: fb)

    assert run_mod.main() == 0
    issue = json.loads(next((root / "data").glob("20*.json")).read_text(encoding="utf-8"))
    ids = [i["id"] for i in issue["items"]]
    assert len(ids) == len(set(ids))
    assert len(issue["top_ids"]) == len(set(issue["top_ids"]))


ROUNDUP = Path(__file__).parent / "fixtures" / "roundup.xml"
ROUNDUP_EMPTY = Path(__file__).parent / "fixtures" / "roundup_empty.xml"


def roundup_cfg(path):
    cfg = make_cfg()
    cfg["feeds"] = [{"name": "Morning Dew", "topic": "dotnet", "roundup": True, "cap": 80,
                     "url": f"file://{path}", "skip_domains": ["alvinashcraft.example"]}]
    return cfg


def test_roundup_expands_links_and_drops_the_roundup_itself():
    cands, errors, _ = collect(roundup_cfg(ROUNDUP), NOW, set())
    assert errors == []
    items = cands["dotnet"]
    urls = [i.url for i in items]
    titles = [i.title for i in items]
    # Derlemenin kendisi ve kendi sitesine giden bağlantılar aday olmamalı
    assert not any("dew-drop" in u for u in urls)
    # Sosyal medya, çok kısa metin ve javascript: bağlantıları elenmeli
    assert not any("twitter.com" in u for u in urls)
    assert "here" not in titles
    assert not any(u.startswith("javascript:") for u in urls)
    # Asıl makaleler kaldı ve kaynak olarak alan adı, derleme adı "via" olarak işlendi
    by_url = {i.url: i for i in items}
    first = by_url["https://devblogs.microsoft.com/dotnet/avalonia-ve-dotnet-11?utm_source=dew"]
    assert first.source == "devblogs.microsoft.com" and first.via == "Morning Dew"
    assert "Bölüm: Top Links" in first.snippet and "Yazar: Jane Doe" in first.snippet
    # Kalın paragraf ve h3 bölüm başlığı olarak tanındı
    grpc = by_url["https://example.org/realtime-grpc-streaming"]
    assert "Bölüm: Web & Cloud Development" in grpc.snippet and "Yazar: Sam Sample" in grpc.snippet
    gh = by_url["https://github.com/example/tool"]
    assert "Bölüm: Source Code" in gh.snippet
    assert len(items) == 5


def test_roundup_unparseable_is_reported_not_silent():
    _, errors, _ = collect(roundup_cfg(ROUNDUP_EMPTY), NOW, set())
    assert len(errors) == 1 and "derleme ayrıştırılamadı" in errors[0]


def test_roundup_item_carries_via_into_issue(monkeypatch):
    monkeypatch.setattr(pipeline, "fetch_article_text", lambda url, fb, limit=6000: fb)
    cfg = roundup_cfg(ROUNDUP)
    cands, _, _ = collect(cfg, NOW, set())
    items = pipeline.run_topic(LLM("mock", "a", "b"), cfg["topics"]["dotnet"], cands["dotnet"], "ilgi", 3)
    assert items and all(i["via"] == "Morning Dew" for i in items)


def test_roundup_skip_sections_drops_noise_sections():
    cfg = roundup_cfg(ROUNDUP)
    cfg["feeds"][0]["skip_sections"] = ["Source Code"]
    cfg["feeds"][0]["min_links"] = 1
    cands, _, _ = collect(cfg, NOW, set())
    assert not any("github.com/example/tool" in i.url for i in cands["dotnet"])
    assert len(cands["dotnet"]) == 4


def test_roundup_cap_keeps_every_section_represented():
    cfg = roundup_cfg(ROUNDUP)
    cfg["feeds"][0]["cap"] = 3
    cands, _, _ = collect(cfg, NOW, set())
    sections = {i.snippet.split(".")[0] for i in cands["dotnet"]}
    # cap 3 olsa da son bölümler (Web & Cloud, Source Code) ilk bölüm tarafından ezilmez
    assert len(sections) == 3


def test_select_prompt_lists_recently_published_titles_to_avoid_repeats():
    captured = {}

    class FakeLLM:
        def json(self, stage, system, prompt):
            captured["prompt"] = prompt
            return []

    items = [pipeline.Item(id="a", topic="savunma", source="uasvision.com", kind="article",
                           url="https://uasvision.com/x-long-enough", title="Aselsan neutralizes 51 drones",
                           snippet="", published=None)]
    pipeline.select(FakeLLM(), {"title": "T", "desc": "D"}, items, "ilgi", 3,
                    recent=["ASELSAN Ejderha HPEM sistemi (euro-sd.com)"])
    p = captured["prompt"]
    assert "ZATEN yayımlanan" in p and "ASELSAN Ejderha HPEM sistemi (euro-sd.com)" in p
    # liste yoksa bölüm hiç eklenmez
    pipeline.select(FakeLLM(), {"title": "T", "desc": "D"}, items, "ilgi", 3)
    assert "ZATEN yayımlanan" not in captured["prompt"]


def test_roundup_only_sections_is_an_exact_allowlist():
    cfg = roundup_cfg(ROUNDUP)
    cfg["feeds"][0]["only_sections"] = ["Web & Cloud Development", "source code"]
    cfg["feeds"][0]["min_links"] = 1
    cands, _, _ = collect(cfg, NOW, set())
    urls = {i.url for i in cands["dotnet"]}
    assert urls == {"https://example.org/realtime-grpc-streaming", "https://example.net/wpf-memory",
                    "https://github.com/example/tool"}


TRENDING = Path(__file__).parent / "fixtures" / "trending.html"


def trending_cfg(path, **extra):
    cfg = make_cfg()
    cfg["feeds"] = [{"name": "GitHub Trending", "topic": "dotnet", "html": "trending",
                     "url": f"file://{path}", **extra}]
    return cfg


def test_trending_parses_repos_and_ignores_foreign_links():
    cands, errors, _ = collect(trending_cfg(TRENDING), NOW, set())
    assert errors == []
    items = cands["dotnet"]
    assert [i.title for i in items] == ["acme/fast-parser", "someone/agent-kit", "org/no-desc"]
    first = items[0]
    assert first.url == "https://github.com/acme/fast-parser" and first.kind == "repo"
    assert "Dil: C#." in first.snippet and "Bugün 1,234 yıldız" in first.snippet
    assert "very fast incremental parser" in first.snippet


def test_trending_excludes_repos_already_published_and_reports_layout_change(tmp_path):
    from src.util import canon_url
    seen = {canon_url("https://github.com/acme/fast-parser")}
    cands, _, _ = collect(trending_cfg(TRENDING), NOW, seen)
    assert "acme/fast-parser" not in [i.title for i in cands["dotnet"]]
    bad = tmp_path / "t.html"
    bad.write_text("<html><body>Sign in to GitHub</body></html>", encoding="utf-8")
    _, errors, _ = collect(trending_cfg(bad), NOW, set())
    assert len(errors) == 1 and "ayrıştırılamadı" in errors[0]


def test_per_feed_seen_days_keeps_repos_out_for_longer():
    from src.util import canon_url
    url = "https://github.com/acme/fast-parser"
    seen = {canon_url(url): 12}          # 12 gün önce yayımlandı
    cfg = trending_cfg(TRENDING, seen_days=30)
    cands, _, _ = collect(cfg, NOW, seen)
    assert "acme/fast-parser" not in [i.title for i in cands["dotnet"]]
    cfg2 = trending_cfg(TRENDING)          # varsayılan 7 gün: 12 gün önceki tekrar aday olabilir
    cfg2["run"]["seen_days"] = 7
    cands2, _, _ = collect(cfg2, NOW, seen)
    assert "acme/fast-parser" in [i.title for i in cands2["dotnet"]]


def test_trending_snippet_uses_period_label():
    html = TRENDING.read_text(encoding="utf-8").replace("stars today", "stars this week")
    items = pipeline_parse(html)
    assert "Bu hafta 1,234 yıldız" in items[0].snippet


def pipeline_parse(html):
    from src.collect import parse_trending
    return parse_trending({"name": "GH", "topic": "dotnet"}, html)


def test_repo_slot_always_yields_exactly_one_repo(monkeypatch):
    monkeypatch.setattr(pipeline, "fetch_article_text", lambda url, fb, limit=6000: fb)
    prompts = []

    class EmptyLLM:  # hiçbir şey seçmeyen LLM: zorunlu depo yine de çıkmalı
        def json(self, stage, system, prompt):
            prompts.append(prompt)
            return []

    mk = lambda n, kind="repo": pipeline.Item(
        id=f"i{n}", topic="dotnet", source="GitHub Trending" if kind == "repo" else "Blog", kind=kind,
        url=f"https://github.com/o/r{n}", title=f"o/r{n}", snippet="d", published=None)
    items = [mk(1), mk(2), mk(3), mk(9, "article")]
    out = pipeline.run_topic(EmptyLLM(), {"title": "T", "desc": "D", "max_items": 7, "repo_slots": 1},
                             items, "ilgi", 3)
    assert [i["kind"] for i in out] == ["repo"] and out[0]["id"] == "i1"
    select_prompts = [p for p in prompts if "## Adaylar" in p]
    assert len(select_prompts) == 2
    assert "Boş liste DÖNDÜRME" in select_prompts[1] and '"tur": "repo"' in select_prompts[1]
    assert '"tur": "repo"' not in select_prompts[0]   # depolar makale yarışına girmez


def test_repo_slot_adds_on_top_of_article_quota(monkeypatch):
    monkeypatch.setattr(pipeline, "fetch_article_text", lambda url, fb, limit=6000: fb)
    out = pipeline.run_topic(LLM("mock", "a", "b"),
                             {"title": "T", "desc": "D", "max_items": 2, "repo_slots": 1},
                             [pipeline.Item(id=f"0000000{n}", topic="dotnet", source="B", kind="article",
                                            url=f"https://x.example/{n}-long", title=f"t{n}",
                                            snippet="s", published=None) for n in range(4)]
                             + [pipeline.Item(id="000000ff", topic="dotnet", source="GH", kind="repo",
                                              url="https://github.com/o/r1", title="o/r1",
                                              snippet="d", published=None)],
                             "ilgi", 3)
    kinds = sorted(i["kind"] for i in out)
    assert kinds == ["article", "article", "repo"]



def test_summary_prompt_asks_for_tags_and_output_is_normalized(monkeypatch):
    monkeypatch.setattr(pipeline, "fetch_article_text", lambda url, fb, limit=6000: fb)
    seen = {}

    class TagLLM:
        def json(self, stage, system, prompt):
            if stage == "select":
                return [{"id": "0000000a", "score": 4, "neden": "x"}]
            seen["prompt"] = prompt
            return [{"id": "0000000a", "baslik_tr": "b", "ozet_tr": "o", "neden_onemli": "n",
                     "etiketler": ["python", "ai", "Uydurma", "Web and Cloud Development"]}]

    it = pipeline.Item(id="0000000a", topic="dotnet", source="Blog", kind="article",
                       url="https://x.example/a-long", title="t", snippet="Bölüm: Python. Yazar: A",
                       published=None, via="Morning Dew")
    cfg = {"title": "T", "desc": "D", "max_items": 5, "tags": ["Python", "AI", "Web and Cloud Development"]}
    out = pipeline.run_topic(TagLLM(), cfg, [it], "ilgi", 3)
    assert out[0]["tags"] == ["Python", "AI"]                 # kanonik yazım, en fazla 2, uydurma elenir
    assert '"etiketler"' in seen["prompt"] and '"bolum_ipucu": "Python"' in seen["prompt"]
    assert pipeline._clean_tags(["yok"], cfg["tags"]) == ["Diğer"]
    assert pipeline._clean_tags(["AI"], None) == []


def test_tags_render_on_page(tmp_path):
    from src.render import render_all
    import json as _json
    data = tmp_path / "data"; data.mkdir()
    (data / "2026-11-19.json").write_text(_json.dumps({
        "date": "2026-11-19", "issue_no": 1, "generated_at": "2026-11-19T03:30:00+00:00",
        "feed_errors": [], "feeds_total": 1, "top_ids": [],
        "items": [{"id": "0000000a", "topic": "dotnet", "kind": "article", "score": 4,
                   "source": "Blog", "via": "", "url": "https://x.example/a", "title_orig": "t",
                   "title_tr": "başlık", "summary_tr": "özet", "why_tr": "neden", "published": None,
                   "tags": ["Python", "AI"]}]}), encoding="utf-8")
    cfg = make_cfg()
    cfg["topics"] = {"dotnet": {"title": "Yazılım", "desc": "d", "max_items": 5}}
    out = tmp_path / "site"
    render_all(cfg, data, out)
    html = (out / "index.html").read_text(encoding="utf-8")
    assert '<span class="tag">Python</span>' in html and '<span class="tag">AI</span>' in html


def test_has_full_text_and_filter():
    from src.pipeline import has_full_text, keep_with_full_text
    from src.collect import Item
    def mk(i, kind="article"):
        return Item(id=i, topic="t", source="s", kind=kind, url="https://x/"+i, title=i, snippet="", published=NOW, via=None)
    a, b, c = mk("aaaaaaa1"), mk("aaaaaaa2"), mk("aaaaaaa3")
    texts = {a.id: "Bu kaynağı açmak için subscribe to " + "x" * 600, b.id: "kısa", c.id: "y" * 800}
    assert not has_full_text(a, texts[a.id]) and not has_full_text(b, texts[b.id]) and has_full_text(c, texts[c.id])
    assert keep_with_full_text([a, b, c], texts, 2) == [c]
    assert keep_with_full_text([a, b], texts, 2) == [a, b]  # hepsi yetersizse düşmez


def test_site_has_search_and_compact(tmp_path):
    import json, yaml
    from pathlib import Path
    from src.render import render_all, teaser, ROOT
    assert teaser("Birinci cümle. İkinci cümle.") == "Birinci cümle."
    cfg = yaml.safe_load((ROOT / "config" / "config.yaml").read_text(encoding="utf-8"))
    d = tmp_path / "data"; d.mkdir()
    items = [{"id": f"abcdef0{i}", "topic": "dotnet", "kind": "article", "score": 5 - i, "source": "S", "via": None,
              "url": "https://e.com/%d" % i, "title_orig": "T", "title_tr": f"Başlık {i}",
              "summary_tr": "Ilk cümle. Devamı.", "why_tr": "n", "published": "2026-11-19T00:00:00+00:00", "tags": ["AI"]} for i in range(5)]
    (d / "2026-11-19.json").write_text(json.dumps({"date": "2026-11-19", "issue_no": 1, "generated_at": "2026-11-19T03:00:00+00:00",
                                                    "top_ids": ["abcdef00"], "items": items, "stats": {}}), encoding="utf-8")
    out = tmp_path / "site"; render_all(cfg, d, out)
    html = (out / "index.html").read_text(encoding="utf-8")
    assert '<span class="count">5<small>/10</small></span>' in html
    assert html.count('<details class="item"') == 4 and "Ilk cümle." in html
    rows = json.loads((out / "search.json").read_text(encoding="utf-8"))
    assert len(rows) == 5 and rows[0]["tags"] == ["AI"]
    assert "search.json" in (out / "arama.html").read_text(encoding="utf-8")


def test_select_drops_low_scores_but_not_for_must():
    from src.pipeline import select
    from src.collect import Item
    class L:
        def json(self, *_a): return [{"id": "aaaaaaa1", "score": 4, "neden": "x"}, {"id": "aaaaaaa2", "score": 2, "neden": "y"}]
    its = [Item(id=f"aaaaaaa{k}", topic="t", source="s", kind="article", url=f"https://x/{k}", title="t", snippet="", published=NOW, via=None) for k in (1, 2)]
    cfg = {"title": "T", "desc": "d"}
    assert [p["id"] for p in select(L(), cfg, its, "", 5)] == ["aaaaaaa1"]
    assert len(select(L(), cfg, its, "", 5, must=True)) == 2


def test_repo_box_is_separate_and_top_stays_full(tmp_path):
    import json, yaml
    from src.render import render_all, ROOT
    cfg = yaml.safe_load((ROOT / "config" / "config.yaml").read_text(encoding="utf-8"))
    d = tmp_path / "data"; d.mkdir()
    mk = lambda i, kind, sc: {"id": f"abcdef0{i}", "topic": "dotnet", "kind": kind, "score": sc, "source": "S", "via": None,
                              "url": f"https://e.com/{i}", "title_orig": "T", "title_tr": f"Başlık {i}", "summary_tr": "Ilk. Ikinci.",
                              "why_tr": "n", "published": "2026-11-19T00:00:00+00:00", "tags": []}
    items = [mk(0, "repo", 5)] + [mk(i, "article", 5 - i % 3) for i in range(1, 6)]
    (d / "2026-11-19.json").write_text(json.dumps({"date": "2026-11-19", "issue_no": 1, "generated_at": "2026-11-19T03:00:00+00:00",
                                                    "top_ids": ["abcdef00", "abcdef01", "abcdef02"], "items": items, "stats": {}}), encoding="utf-8")
    out = tmp_path / "site"; render_all(cfg, d, out)
    html = (out / "index.html").read_text(encoding="utf-8")
    assert "Bugünün Depoları" in html and html.count("Başlık 0") == 1
    assert html.split('id="once-bunlar"')[1].split("</section>")[0].count("<article") == 3
    assert '<span class="count">5<small>/10</small></span>' in html


def test_parse_kume_routes_by_title_and_type():
    from pathlib import Path
    from src.collect import parse_kume
    feed = {"name": "Küme Vakfı", "topic": "teknoloji", "types": ["Blog", "Bülten", "Rapor"], "routes": [
        {"program": "Güvenlik ve Strateji", "topic": "jeopolitik"},
        {"program": "Teknoloji ve Yapay Zeka", "topic": "teknoloji"}, {"topic": None}]}
    html = (Path(__file__).parent / "fixtures" / "kume.html").read_text(encoding="utf-8")
    items = parse_kume(feed, html)
    got = {i.title.split(":")[0]: i.topic for i in items}
    assert got == {"Otomatiklik, Karar ve Siyasal Olan": "teknoloji", "Toplum ve Teknoloji #87": "teknoloji",
                   "Orta Doğu'da Çift Kullanım Sorunsalı": "jeopolitik", "Gri Bölge #57": "jeopolitik"}
    assert items[1].url == "https://kumevakfi.org/toplum-ve-teknoloji-86-2"
    assert items[0].published.day == 16 and items[0].published.month == 11


def test_per_feed_lookback_hours(tmp_path):
    import datetime as dt
    from src.collect import collect
    xml = tmp_path / "w.xml"
    old = (NOW - dt.timedelta(days=4)).strftime("%a, %d %b %Y %H:%M:%S +0000")
    xml.write_text(f'<?xml version="1.0"?><rss version="2.0"><channel><title>w</title><item><title>Haftalık yazı</title>'
                   f'<link>https://w.example/a</link><pubDate>{old}</pubDate></item></channel></rss>', encoding="utf-8")
    base = {"run": {"lookback_hours": 48, "seen_days": 7, "per_feed_cap": 20, "candidates_per_topic": 50},
            "feeds": [{"name": "W", "topic": "t", "url": f"file://{xml}"}]}
    assert collect(base, NOW, set())[0].get("t", []) == []
    base["feeds"][0]["lookback_hours"] = 168
    assert [i.title for i in collect(base, NOW, set())[0]["t"]] == ["Haftalık yazı"]


def test_source_stats_counts_per_feed():
    from src.run import source_stats
    from src.collect import Item
    mk = lambda i, src, via=None: Item(id=i, topic="t", source=src, kind="article", url="https://x/" + i,
                                       title=i, snippet="", published=NOW, via=via)
    cands = {"t": [mk("a1", "A"), mk("a2", "A"), mk("b1", "b.com", via="Morning Dew"), mk("c1", "C")]}
    items = [{"id": "a1", "source": "A", "via": None}, {"id": "b1", "source": "b.com", "via": "Morning Dew"}]
    st = source_stats(cands, items, {"a1": 4, "a2": 2, "b1": 5}, {"a2"})
    assert st["A"] == {"candidates": 2, "scored": 2, "skipped_text": 1, "published": 1, "avg_score": 3.0}
    assert st["Morning Dew"]["published"] == 1 and st["C"]["avg_score"] is None


def test_empty_topic_shown_with_max(tmp_path):
    import json, yaml
    from src.render import render_all, ROOT
    cfg = yaml.safe_load((ROOT / "config" / "config.yaml").read_text(encoding="utf-8"))
    d = tmp_path / "data"; d.mkdir()
    (d / "2026-11-20.json").write_text(json.dumps({"date": "2026-11-20", "issue_no": 3, "generated_at": "2026-11-20T03:00:00+00:00",
        "top_ids": [], "items": [], "topics": ["liderlik"], "stats": {}}), encoding="utf-8")
    out = tmp_path / "site"; render_all(cfg, d, out)
    html = (out / "index.html").read_text(encoding="utf-8")
    assert "İş ve Liderlik" in html and "0<small>/1</small>" in html and "eşiği geçen yazı çıkmadı" in html


# --- bozuk XML ve geçici hata dayanıklılığı ---

BROKEN_RSS = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<rss version="2.0"><channel><title>Bozuk \x0b başlık & kanal</title><<bad>\n'
    '<item><title>Birinci &amp; yazı</title><link>https://ornek.com/a</link>'
    '<pubDate>Mon, 14 Dec 2026 10:00:00 +0000</pubDate>'
    '<description><![CDATA[<p>Merhaba dünya</p>]]></description></item>\n'
    '<item><title>İkinci yazı</title><link>https://ornek.com/b</link></item>\n'
    '</channel></rss>'
).encode("utf-8")


def test_bozuk_xml_yazilari_kurtarilir():
    from src.collect import parse_feed_bytes
    parsed = parse_feed_bytes(BROKEN_RSS)
    links = [e.get("link") for e in parsed.entries]
    assert links == ["https://ornek.com/a", "https://ornek.com/b"]


def test_saglam_xml_aynen_ayristirilir():
    from src.collect import parse_feed_bytes
    ok = (b'<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>'
          b'<item><title>x</title><link>https://ornek.com/x</link></item></channel></rss>')
    assert len(parse_feed_bytes(ok).entries) == 1


class _Resp:
    def __init__(self, status, content=b"", headers=None):
        self.status_code, self.content, self.headers = status, content, headers or {}

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests
            raise requests.HTTPError(f"{self.status_code}", response=self)


def test_429_bekleyip_yeniden_dener(monkeypatch):
    from src import collect
    calls, waits = [], []
    seq = [_Resp(429), _Resp(429, headers={"Retry-After": "3"}), _Resp(200, b"tamam")]

    def fake_get(url, headers=None, timeout=None):
        calls.append(url)
        return seq[len(calls) - 1]
    monkeypatch.setattr(collect.requests, "get", fake_get)
    monkeypatch.setattr(collect.time, "sleep", lambda s: waits.append(s))
    assert collect._read("https://ornek.com/feed") == b"tamam"
    assert len(calls) == 3 and waits == [3.0]   # iki deneme + bekleyip bir deneme


def test_kalici_hata_beklemeden_yukselir(monkeypatch):
    import pytest
    from src import collect
    waits = []
    monkeypatch.setattr(collect.requests, "get", lambda *a, **k: _Resp(404))
    monkeypatch.setattr(collect.time, "sleep", lambda s: waits.append(s))
    with pytest.raises(Exception):
        collect._read("https://ornek.com/yok")
    assert waits == []


def test_kaynak_bazli_seen_days_tekrari_engeller():
    from src.collect import _is_seen
    url = "https://incturkiye.com/makaleler/ornek"
    seen = {canon_url(url): 10}                 # 10 gün önce yayınlanmış
    assert not _is_seen(url, seen, 7)           # varsayılan pencere: tekrar girer (eski davranış)
    assert _is_seen(url, seen, 90)              # kaynak bazlı 90 gün: engellenir


def test_two_repo_boxes_each_yield_one_distinct_repo(monkeypatch):
    monkeypatch.setattr(pipeline, "fetch_article_text", lambda url, fb, limit=6000: fb)
    prompts = []

    class FirstLLM:  # her seçimde ilk adayı seçer
        def json(self, stage, system, prompt):
            prompts.append(prompt)
            if "## Adaylar" not in prompt:
                return {}
            cands = json.loads(prompt.split("## Adaylar\n", 1)[1])
            return [{"id": c["id"], "score": 3, "neden": "n"} for c in cands[:1]]

    mk = lambda n, src: pipeline.Item(id=f"r{n}", topic="dotnet", source=src, kind="repo",
                                      url=f"https://github.com/o/r{n}", title=f"o/r{n}", snippet="d", published=None)
    cfg = {"title": "T", "desc": "D", "max_items": 5, "repo_slots": 1, "repo_boxes": [
        {"key": "genel", "sources": ["GitHub Trending"], "slots": 1},
        {"key": "csharp", "sources": ["GitHub Trending: C#"], "slots": 1, "focus": "CSHARP-ODAK"}]}
    items = [mk(1, "GitHub Trending"), mk(2, "GitHub Trending"), mk(3, "GitHub Trending: C#")]
    out = pipeline.run_topic(FirstLLM(), cfg, items, "ilgi", 3)
    assert {(i["id"], i["box"]) for i in out} == {("r1", "genel"), ("r3", "csharp")}
    assert any("CSHARP-ODAK" in p for p in prompts)


def test_render_shows_both_repo_boxes(tmp_path):
    import yaml
    from src.render import render_all, ROOT
    cfg = yaml.safe_load((ROOT / "config" / "config.yaml").read_text(encoding="utf-8"))
    d = tmp_path / "data"; d.mkdir()
    mk = lambda i, kind, box=None: {**{"id": f"abcdef0{i}", "topic": "dotnet", "kind": kind, "score": 3, "source": "S",
                                       "via": None, "url": f"https://e.com/{i}", "title_orig": "T", "title_tr": f"Başlık {i}",
                                       "summary_tr": "Ilk. Ikinci.", "why_tr": "n", "published": None, "tags": []},
                                    **({"box": box} if box else {})}
    items = [mk(0, "repo", "genel"), mk(1, "repo", "csharp"), mk(2, "article")]
    (d / "2026-12-21.json").write_text(json.dumps({"date": "2026-12-21", "issue_no": 34,
                                                    "generated_at": "2026-12-21T03:00:00+00:00", "top_ids": [],
                                                    "items": items, "stats": {}}), encoding="utf-8")
    out = tmp_path / "site"; render_all(cfg, d, out)
    html = (out / "index.html").read_text(encoding="utf-8")
    assert html.count("Bugünün Depoları") == 1 and 'href="#bugunun-depolari"' in html
    assert "Haftalık Trend (Hepsi)" in html and "Haftalık Trend (C#)" in html
    assert 'id="bugunun-deposu"' in html and 'id="depo-csharp"' in html
    assert html.count("Başlık 1") == 1   # C# deposu Yazılım listesinde tekrar etmez
    assert html.index('id="bugunun-deposu"') < html.index('id="depo-csharp"')


def test_relative_feed_links_are_resolved(monkeypatch):
    from src import collect
    xml = ('<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>'
           '<item><title>Faiz Oranlarına İlişkin Basın Duyurusu</title>'
           '<link>/wps/wcm/connect/TR/Duyurular/Basin/2026/DUY2026-45</link></item></channel></rss>').encode("utf-8")
    monkeypatch.setattr(collect, "_read", lambda url: xml)
    items = collect.fetch_feed({"name": "TCMB", "topic": "ekonomi",
                                "url": "https://tcmb.gov.tr/wps/wcm/connect/TR/RSS/Basin+Duyurulari"})
    assert [i.url for i in items] == ["https://tcmb.gov.tr/wps/wcm/connect/TR/Duyurular/Basin/2026/DUY2026-45"]


def test_min_items_tops_up_with_base_floor_only():
    class L:
        def json(self, stage, system, prompt):
            return [{"id": f"a{k}", "score": sc, "neden": "n"}
                    for k, sc in enumerate([4, 4, 3, 3, 3, 3, 3, 3, 2, 2])]
    items = [pipeline.Item(id=f"a{k}", topic="savunma", source="S", kind="article", url=f"https://e.com/{k}",
                           title="t", snippet="s", published=None) for k in range(10)]
    base = {"title": "S", "desc": "D", "min_score": 4}
    assert [o["score"] for o in pipeline.select(L(), base, items, "i", 13)] == [4, 4]
    got = pipeline.select(L(), {**base, "min_items": 7}, items, "i", 13)
    assert [o["score"] for o in got] == [4, 4, 3, 3, 3, 3, 3]        # 2'ler hiçbir zaman eklenmez
    got = pipeline.select(L(), {**base, "min_items": 12}, items, "i", 13)
    assert len(got) == 8 and min(o["score"] for o in got) == 3


def test_redirect_moves_flagged_picks_to_target_topic():
    pipeline.MOVED.clear()

    class L:
        def json(self, stage, system, prompt):
            assert "YÖNLENDİRME: YZ haberleri" in prompt
            return [{"id": "a0", "score": 4, "neden": "n", "tasi": True},
                    {"id": "a1", "score": 4, "neden": "n"}]
    items = [pipeline.Item(id=f"a{k}", topic="dotnet", source="Morning Dew", kind="article",
                           url=f"https://e.com/{k}", title="t", snippet="s", published=None) for k in range(2)]
    cfg = {"title": "Y", "desc": "D", "redirect": {"to": "teknoloji", "rule": "YZ haberleri teknolojiye."}}
    got = pipeline.select(L(), cfg, items, "i", 5)
    assert [o["id"] for o in got] == ["a1"]
    moved = pipeline.MOVED["teknoloji"]
    assert [m.id for m in moved] == ["a0"] and moved[0].topic == "teknoloji"
    pipeline.MOVED.clear()


def test_redirect_ignored_for_repo_selection():
    pipeline.MOVED.clear()

    class L:
        def json(self, stage, system, prompt):
            assert "YÖNLENDİRME" not in prompt
            return [{"id": "a0", "score": 3, "neden": "n", "tasi": True}]
    items = [pipeline.Item(id="a0", topic="dotnet", source="GH", kind="repo", url="https://github.com/o/r",
                           title="o/r", snippet="s", published=None)]
    cfg = {"title": "Y", "desc": "D", "redirect": {"to": "teknoloji", "rule": "x"}}
    assert [o["id"] for o in pipeline.select(L(), cfg, items, "i", 1, must=True)] == ["a0"]
    assert not pipeline.MOVED


MIA_HTML = """<html><body><div class="liste">
<div class="kart"><h2>FÜZYON ENERJİSİ VE TÜRKİYE İÇİN STRATEJİK YOL HARİTASI</h2><p>Raporu</p>
<p>Füzyon araştırmalarındaki gelişmeler ve Türkiye.</p>
<a href="yayin-fzyon-enerjisi-ve-trkiye-icin-stratejik-yol-haritasi-66.html">devamı</a></div>
<div class="kart"><h2>İsrail Yayılmacılığının Anatomisi</h2><p>Raporu</p>
<a href="https://mia.edu.tr/yayin-israil-yayilmaciliginin-anatomisi-65.html">devamı</a></div>
<div class="kart"><h2>Eski Rapor</h2><a href="/yayin-eski-rapor-12.html">devamı</a></div>
<a href="yayinlar-analizler-2.html">Analizler</a>
</div></body></html>"""


def test_parse_mia_titles_ids_and_min_id():
    from src.collect import parse_mia
    items = parse_mia({"name": "MİA: Raporlar", "topic": "rapor", "label": "Rapor", "min_id": 60}, MIA_HTML)
    assert [i.url for i in items] == [
        "https://mia.edu.tr/yayin-fzyon-enerjisi-ve-trkiye-icin-stratejik-yol-haritasi-66.html",
        "https://mia.edu.tr/yayin-israil-yayilmaciliginin-anatomisi-65.html"]
    assert items[0].title == "FÜZYON ENERJİSİ VE TÜRKİYE İÇİN STRATEJİK YOL HARİTASI"
    assert items[1].title == "İsrail Yayılmacılığının Anatomisi"
    assert items[0].published is None and "Tür: Rapor." in items[0].snippet and "Füzyon araştırmalarındaki" in items[0].snippet


def test_long_summary_style_in_prompt():
    seen = {}

    class L:
        def json(self, stage, system, prompt):
            seen["p"] = prompt
            return []
    it = pipeline.Item(id="r1", topic="rapor", source="MİA", kind="article", url="https://mia.edu.tr/yayin-x-70.html",
                       title="t", snippet="s", published=None)
    pipeline.summarize(L(), [it], None, {"r1": "metin"}, "long")
    assert "5-7 cümle" in seen["p"] and "Türkiye açısından" in seen["p"]
    pipeline.summarize(L(), [it], None, {"r1": "metin"})
    assert "2-3 cümle" in seen["p"]


def test_weekly_topic_carried_until_next_compile(tmp_path):
    import yaml
    from src.render import render_all, ROOT
    cfg = yaml.safe_load((ROOT / "config" / "config.yaml").read_text(encoding="utf-8"))
    d = tmp_path / "data"; d.mkdir()
    mk = lambda i, topic: {"id": f"abcdef{i:02d}", "topic": topic, "kind": "article", "score": 4, "source": "S",
                           "via": None, "url": f"https://e.com/{i}", "title_orig": "T", "title_tr": f"Başlık {i}",
                           "summary_tr": "Ilk. Ikinci.", "why_tr": "n", "published": None, "tags": []}
    def write(date, no, items, weekly=None):
        doc = {"date": date, "issue_no": no, "generated_at": f"{date}T05:00:00+00:00", "top_ids": [],
               "items": items, "topics": ["dotnet"], "stats": {}}
        if weekly is not None:
            doc["weekly"] = weekly
        (d / f"{date}.json").write_text(json.dumps(doc), encoding="utf-8")
    write("2026-12-20", 1, [mk(1, "dotnet")])                                   # özellikten önce
    write("2026-12-28", 2, [mk(2, "dotnet"), mk(3, "rapor"), {**mk(5, "rapor"), "backlog": True}],
          {"rapor": "2026-12-28"})   # Pazartesi
    write("2026-12-29", 3, [mk(4, "dotnet")])                                   # Salı: taşınır
    out = tmp_path / "site"; render_all(cfg, d, out)
    tue = (out / "index.html").read_text(encoding="utf-8")
    assert "Rapor ve Analiz" in tue and "Başlık 3" in tue and "sonraki güncelleme 4 Ocak 2027" in tue
    assert "Arşivden" in tue
    old = next(p for p in (out / "arsiv").rglob("*.html") if "2026-12-20" in p.name or "2026-12-20" in str(p))
    assert "Rapor ve Analiz" not in old.read_text(encoding="utf-8")


def test_parse_mia_splits_new_and_old_by_id():
    from src.collect import parse_mia, MIA_MAX_ID
    items = parse_mia({"name": "MİA: Raporlar", "topic": "rapor", "_new_above": 65}, MIA_HTML)
    by_id = {i.url.rsplit("-", 1)[1]: i for i in items}
    assert by_id["66.html"].published is None                 # yeni
    assert by_id["65.html"].published.year == 2000            # eski -> pencere dışı
    assert MIA_MAX_ID["MİA: Raporlar"] == 66


def test_collect_backlog_keeps_unseen_old_items_after_fresh(monkeypatch):
    from src import collect as C
    now = dt.datetime(2026, 12, 28, 5, tzinfo=dt.timezone.utc)
    mk = lambda n, days, url=None: C.Item(id=f"k{n}", topic="rapor", source="Küme", kind="article",
                                          url=url or f"https://kumevakfi.org/y{n}", title=f"t{n}", snippet="s",
                                          published=now - dt.timedelta(days=days))
    monkeypatch.setattr(C, "fetch_feed", lambda f: [mk(1, 2), mk(2, 30), mk(3, 60), mk(4, 90)])
    cfg = {"run": {"lookback_hours": 48, "seen_days": 7, "per_feed_cap": 6, "candidates_per_topic": 40},
           "feeds": [{"name": "Küme", "topic": "rapor", "url": "x", "lookback_hours": 168, "seen_days": 365,
                      "backlog": True, "backlog_cap": 10}]}
    seen = {C.canon_url("https://kumevakfi.org/y3"): 50}     # 50 gün önce önerilmiş
    cands, errors, _ = C.collect(cfg, now, seen)
    got = [(i.id, i.backlog) for i in cands["rapor"]]
    assert got == [("k1", False), ("k2", True), ("k4", True)]


def test_collect_without_backlog_drops_old_items(monkeypatch):
    from src import collect as C
    now = dt.datetime(2026, 12, 28, 5, tzinfo=dt.timezone.utc)
    old = C.Item(id="o", topic="rapor", source="K", kind="article", url="https://e.com/o", title="t",
                 snippet="s", published=now - dt.timedelta(days=30))
    monkeypatch.setattr(C, "fetch_feed", lambda f: [old])
    cfg = {"run": {"lookback_hours": 48, "seen_days": 7, "per_feed_cap": 6, "candidates_per_topic": 40},
           "feeds": [{"name": "K", "topic": "rapor", "url": "x"}]}
    cands, _, _ = C.collect(cfg, now, {})
    assert cands.get("rapor", []) == []


def test_weekly_run_prioritizes_deferred_then_other_archive(tmp_path, monkeypatch):
    import yaml
    from src import run as R
    from src import collect as C
    (tmp_path / "config").mkdir(); (tmp_path / "data").mkdir()
    cfg = {"site": {"timezone": "Europe/Istanbul"}, "llm": {"backend": "x", "select_model": "a", "summarize_model": "b"},
           "run": {"lookback_hours": 48, "seen_days": 7, "seen_days_max": 400, "max_feed_failure_ratio": 1.0,
                   "max_qa": 3, "top_n": 3, "per_feed_cap": 6, "candidates_per_topic": 40},
           "topics": {"rapor": {"title": "Rapor ve Analiz", "desc": "d", "max_items": 3, "weekly": 0}},
           "feeds": [{"name": "Küme", "topic": "rapor", "url": "x", "backlog": True}]}
    (tmp_path / "config" / "config.yaml").write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")
    (tmp_path / "config" / "interests.md").write_text("i", encoding="utf-8")
    mk = lambda n, backlog: C.Item(id=f"k{n}", topic="rapor", source="Küme", kind="article",
                                   url=f"https://kumevakfi.org/y{n}", title=f"t{n}", snippet="s",
                                   published=None, backlog=backlog)
    # Geçen Pazartesi: y2 yeni olarak aday olmuş ama seçilmemiş (ertelenmiş)
    (tmp_path / "data" / "2026-12-21.json").write_text(json.dumps(
        {"date": "2026-12-21", "issue_no": 1, "generated_at": "2026-12-21T05:00:00+00:00", "items": [], "top_ids": [],
         "weekly": {"rapor": "2026-12-21"}, "weekly_state": {"mia_max_id": {}, "deferred": ["https://kumevakfi.org/y2"]}}),
        encoding="utf-8")
    pool = [mk(1, False), mk(3, True), mk(2, True), mk(4, True)]
    monkeypatch.setattr(R, "collect", lambda cfg, now, seen: ({"rapor": pool}, [], 1))
    monkeypatch.setattr(R, "LLM", lambda *a: None)
    calls = []

    def fake_run_topic(llm, tcfg, items, *a, **k):
        calls.append([i.id for i in items])
        return [{"id": i.id, "topic": "rapor", "url": i.url, "score": 3, "kind": "article", "source": "Küme",
                 "via": None, "title_orig": i.title, "title_tr": i.title, "summary_tr": "Ö.", "why_tr": "n",
                 "published": None, "tags": [], **({"backlog": True} if i.backlog else {})}
                for i in items[:tcfg["max_items"]]]
    monkeypatch.setattr(R, "run_topic", fake_run_topic)
    monkeypatch.setattr(R, "source_stats", lambda *a, **k: {}, raising=False)
    now = dt.datetime(2026, 12, 28, 5, tzinfo=dt.timezone.utc)   # Pazartesi
    assert R.main(now=now, root=tmp_path) == 0
    assert calls == [["k1"], ["k2"], ["k3", "k4"]]        # yeniler, ertelenen, diğer arşiv
    issue = json.loads((tmp_path / "data" / "2026-12-28.json").read_text(encoding="utf-8"))
    assert [i["id"] for i in issue["items"]] == ["k1", "k2", "k3"]
    assert issue["weekly"] == {"rapor": "2026-12-28"}
    assert "https://kumevakfi.org/y1" not in issue["weekly_state"]["deferred"]
