"""The reader page for wiki hits: the same layout as for local documents.

Each hit shows its section (neighbours folded) with the terms and the answer marked, and each
quote passed in is found in the pages read and framed, with the sticky evidence list on the
side. Pages are not copied anywhere: the page is built from what the search just returned.
"""

from __future__ import annotations

import json
import time

from docwhere.extractors.html import html_chunks
from docwhere.model import norm
from docwhere.viewer import (
    PAGE_TEMPLATE,
    RESULT_BODY,
    STATIC_CSP,
    STATUS,
    STYLE,
    _markdown,
    PARTIAL_NOTE,
    _note_html,
    answer_section,
    cite_ops,
    divergence,
    esc,
    evidence_attrs,
    number_html,
    partial_html,
    quote_match,
    rail_groups,
    rail_label,
    section_html,
    status_badge,
    status_of,
)
from docwhere.wiki import Page


def build_wiki_html(
    hits: list[dict],
    pages: dict[tuple[str, str], Page],
    terms: list[str],
    context: int = 1,
    quotes: list[str] = (),
    answer: str = "",
    title: str = "",
    steps: list[tuple[str, str, str]] | None = None,
) -> str:
    """``hits`` are WikiHit dicts, ``pages`` the pages they came from keyed by (wiki, page id).
    ``steps``: the quotes in order with what each shows, ("quote", sentence, note)."""
    given = steps if steps is not None else [("quote", q, "") for q in quotes]
    steps = [(norm(t), n) for k, t, n in given if k == "quote" and norm(t)]
    quotes = [t for t, _ in steps]
    sections: dict[tuple[str, str], list[dict]] = {}
    for key, page in pages.items():
        sections[key] = [
            {"id": i, "crumb": c.crumb, "title": c.title, "body": "\n".join(c.lines),
             "anchors": json.dumps(c.anchors), "fragment": next((a["fragment"] for a in c.anchors if a.get("fragment")), "")}
            for i, c in enumerate(html_chunks(page.html, page.title, page.root))
        ]

    def own_section(hit: dict) -> int | None:
        rows = sections.get((hit["wiki"], hit["page_id"])) or []
        text = (hit.get("anchor") or {}).get("text", "")
        for row in rows:
            if row["crumb"] == hit["crumb"] and (not text or text in row["body"].split("\n")):
                return row["id"]
        return next((row["id"] for row in rows if row["crumb"] == hit["crumb"]), 0 if rows else None)

    owns = {hit["n"]: own_section(hit) for hit in hits}
    evidence = [{**_locate(q, hits, sections, owns), "note": note, "no": no} for no, (q, note) in enumerate(steps, 1)]
    shown_title = title or " ".join(terms)
    answer_html = _answer(answer, evidence, shown_title)
    rail = _rail(bool(answer_html), evidence, hits)
    cards = [_card(hit, pages.get((hit["wiki"], hit["page_id"])), sections.get((hit["wiki"], hit["page_id"])) or [],
                   owns[hit["n"]], context, quotes,
                   {ev["section_id"] for ev in evidence if ev["hit"] is hit and ev["match"] == "exact"}) for hit in hits]
    body = RESULT_BODY.format(
        layout="layout has-rail" if rail else "layout",
        rail=rail,
        title=esc(shown_title),
        query=f'<span>社内 wiki</span><span>検索語 {esc(" ".join(terms))}</span><span>{esc(time.strftime("%Y-%m-%d %H:%M"))}</span>',
        answer=answer_html,
        cards=(f'<h2 class="region">ページ {len(hits)} 件</h2>' + "".join(cards)) if cards
        else '<p class="empty">一致するページはありませんでした。言い方を変えて検索し直してください。</p>',
    )
    return PAGE_TEMPLATE.format(csp=STATIC_CSP, title=esc(shown_title), style=STYLE, body=body)


def _target(hit: dict, section_id: int | None) -> str:
    return f"hit{hit['n']}" if section_id is None else f"w{hit['n']}-s{section_id}"


def _locate(quote: str, hits: list[dict], sections: dict, owns: dict) -> dict:
    """The hit and section whose text holds the whole of ``quote``, as for local files; the hit's
    own section is preferred, then the rest of its page, then the other pages. When none holds
    all of it, the one holding the longest start of it, as a quote that goes on otherwise."""
    best = None
    for hit in hits:
        rows = sections.get((hit["wiki"], hit["page_id"])) or []
        own = owns[hit["n"]]
        for row in sorted(rows, key=lambda r: (r["id"] != own, abs(r["id"] - (own or 0)))):
            state, shared = quote_match(quote, row["body"])
            if state == "exact":
                return _found(quote, hit, row, "exact")
            if state == "partial" and (best is None or shared > best[0]):
                best = (shared, hit, row)
    if best is not None:
        _, hit, row = best
        ev = _found(quote, hit, row, "partial")
        ev["parts"] = divergence(quote, row["body"])
        ev["actual"] = "".join(ev["parts"]["text"]) if ev["parts"] else ""
        return ev
    return {"quote": quote, "hit": None, "section": "", "section_id": None, "target": "", "fragment": "",
            "match": "", "parts": None, "actual": ""}


def _found(quote: str, hit: dict, row: dict, match: str) -> dict:
    return {"quote": quote, "hit": hit, "section": row["crumb"], "section_id": row["id"], "target": _target(hit, row["id"]),
            "fragment": row["fragment"], "match": match, "parts": None, "actual": ""}


def _url(hit: dict, fragment: str) -> str:
    base = hit["url"].split("#", 1)[0]
    from urllib.parse import quote

    return base + (f"#{quote(fragment)}" if fragment else "")


def _readable(url: str) -> str:
    """The address as people read it (page names in their own letters); links keep it encoded."""
    from urllib.parse import unquote

    from docwhere.model import norm

    return norm(unquote(url))


def _open_controls(url: str) -> str:
    """In the window a button (the bridge opens the page in the browser); in a browser tab,
    where the page has no script, a plain link."""
    return (f'<button type="button" class="open-wiki" data-live hidden data-open-url="{esc(url)}">wiki で開く</button>'
            f'<a class="open-wiki" data-static href="{esc(url)}" target="_blank" rel="noopener noreferrer">wiki で開く</a>')


def _citation(ev: dict, note: str = "") -> str:
    hit = ev["hit"]
    where = [f"社内 wiki「{hit['title']}」"]
    section = ev["section"].split(" > ", 1)[1] if " > " in ev["section"] else ""
    if section:
        where.append(section)
    if note:
        where.append(note)
    return f"「{ev['quote']}」（{'、'.join(where)}）"


def _answer(answer: str, evidence: list[dict], title: str = "") -> str:
    if not (answer or evidence):
        return ""
    flow = any(ev.get("note") for ev in evidence)
    items, cited = [], []
    for step, ev in enumerate(evidence, 1):
        ev.setdefault("no", step)
        ev.setdefault("match", "exact" if ev["hit"] is not None else "")
        hit = ev["hit"]
        lead = _note_html(ev, step) if flow else ""
        head = f"{number_html(ev)}{status_badge(ev)}"
        if hit is None:
            entry = f"「{ev['quote']}」（資料に見つかりません）"
            items.append(f'<div class="evidence st-none"{evidence_attrs(ev, "")}><p class="source">{head}{cite_ops(entry)}</p>'
                         f'<div>{lead}<p class="missing">読んだページの中で位置を特定できませんでした。</p>'
                         f'<blockquote>{esc(ev["quote"])}</blockquote></div></div>')
            cited.append(entry)
            continue
        section = ev["section"].split(" > ", 1)[1] if " > " in ev["section"] else ""
        parts = [f'<span class="file">{esc(hit["title"])}</span>']
        if section:
            parts.append(f'<a href="#{ev["target"]}">{esc(section)}</a>')
        attrs = evidence_attrs(ev, "、".join(p for p in (f"社内 wiki「{hit['title']}」", section) if p))
        cls = STATUS[status_of(ev)][0]
        url = _url(hit, ev["fragment"])
        # a bracket or space in the address would end the Markdown link early
        link = f" [wiki で開く]({url.replace(' ', '%20').replace('(', '%28').replace(')', '%29')})"
        if ev["match"] == "partial":
            entry = _citation(ev, PARTIAL_NOTE)
            source = f'<p class="source">{head}{"".join(parts)}{_open_controls(url)}{cite_ops(entry, entry + link)}</p>'
            items.append(f'<div class="evidence st-{cls}"{attrs}>{source}<div>{lead}{partial_html(ev)}</div></div>')
            cited.append(entry + link)
            continue
        entry = _citation(ev)
        source = f'<p class="source">{head}{"".join(parts)}{_open_controls(url)}{cite_ops(entry, entry + link)}</p>'
        shown = f'<a class="quote" href="#{ev["target"]}"><blockquote>{esc(ev["quote"])}</blockquote></a>'
        items.append(f'<div class="evidence st-{cls}"{attrs}>{source}<div>{lead}{shown}</div></div>')
        cited.append(entry + link)
    text = answer or evidence[0]["quote"]
    return answer_section(text, evidence, items, flow and bool(answer), is_answer=bool(answer),
                          markdown=_markdown(title, answer, cited))


def _rail(has_answer: bool, evidence: list[dict], hits: list[dict]) -> str:
    if not evidence and len(hits) < 2:
        return ""
    parts = ['<a class="to-answer" href="#answer">回答へ戻る</a>'] if has_answer else []
    if evidence:
        groups: dict[str, list[str]] = {}  # page title -> its pieces, pages in the order first cited
        for ev in evidence:
            quote = rail_label(ev)
            no = f'<span class="no">{ev.get("no") or ""}</span>'
            cls = STATUS[status_of(ev)][0]
            if ev["hit"] is None:
                groups.setdefault("", []).append(
                    f'<li style="order:{ev.get("no") or 0}"><span class="item unplaced st-{cls}" data-ev="{ev.get("no") or 0}"><span class="pg">{no}見つかりません</span>'
                    f'<span class="q">{esc(quote)}</span></span></li>')
                continue
            where = "途中まで一致" if ev.get("match") == "partial" else ""
            groups.setdefault(ev["hit"]["title"] or ev["hit"]["url"], []).append(
                f'<li style="order:{ev.get("no") or 0}"><a class="item st-{cls}" href="#{ev["target"]}" data-ev="{ev.get("no") or 0}">'
                f'<span class="pg">{no}{esc(where)}</span>'
                f'<span class="q">{esc(quote)}</span><span class="sec">{esc(ev["section"].split(" > ")[-1])}</span></a></li>')
        parts.append(f'<h2>根拠</h2><ol class="evidence-list">{rail_groups(groups, str)}</ol>')
    if len(hits) > 1:
        items = "".join(
            f'<li><a class="item" href="#hit{h["n"]}"><span class="pg">{esc(h["wiki"])}</span>'
            f'<span class="q">{esc(h["title"])}</span><span class="sec">{esc(h["crumb"].split(" > ")[-1])}</span></a></li>'
            for h in hits
        )
        parts.append(f'<h2>ページ {len(hits)} 件</h2><ol class="candidate-list">{items}</ol>')
    return f'<nav class="rail" aria-label="根拠と候補">{"".join(parts)}</nav>'


def _card(hit: dict, page: Page | None, rows: list[dict], own: int | None, context: int, quotes: list[str],
          evidence_sections: set) -> str:
    out = []
    if own is None or page is None:
        out.append('<p class="empty">このページを読めませんでした。wiki で開いて確かめてください。</p>')
    else:
        near = [r for r in rows if abs(r["id"] - own) <= context or r["id"] in evidence_sections]
        for row in near:
            mine = row["id"] == own
            body = section_html(row, hit["terms"], (hit.get("anchor") or {}).get("text") if mine else None, quotes)
            heading = esc(row["crumb"] or row["title"] or "見出しなし")
            sid = f' id="{_target(hit, row["id"])}"'
            if mine or row["id"] in evidence_sections:
                out.append(f'<section class="own"{sid}><h3>{heading}</h3>{body}</section>')
            else:
                out.append(f'<details class="section"{sid}><summary>{heading}</summary>{body}</details>')
    facts = [f"<span>社内 wiki {esc(hit['wiki'])}</span>"]
    if hit.get("space"):
        facts.append(f"<span>スペース {esc(hit['space'])}</span>")
    if hit.get("updated"):
        facts.append(f"<span>更新 {esc(hit['updated'][:10])}</span>")
    fragment = next((r["fragment"] for r in rows if r["id"] == own), "") if own is not None else ""
    return f"""
<article class="hit" id="hit{hit['n']}">
  <header>
    <h2>{esc(hit['title'])}</h2>
    <p class="crumb">{esc(hit['crumb'])}</p>
    <p class="facts">{''.join(facts)}</p>
    <p class="actions">{_open_controls(_url(hit, fragment))}</p>
    <p class="path"><span class="copy" title="クリックで全体を選択">{esc(_readable(hit['url']))}</span><span class="hint">クリックで選択して Ctrl+C でコピー</span></p>
  </header>
  <div class="extract">{''.join(out)}</div>
</article>"""
