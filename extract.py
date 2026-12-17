#!/usr/bin/env python3
"""Extract searchable facts from chosen images with the local model. Writes only to the local output folder."""
import argparse, base64, html, json, re, time, urllib.request
from pathlib import Path
from local_model import local_server

ap = argparse.ArgumentParser()
ap.add_argument("names", nargs="+", help="части имён файлов")
ap.add_argument("--out", default=str(Path(__file__).parent / "out"))
ap.add_argument("--port", type=int, default=8792)
ap.add_argument("--target", default="extract_demo.html")
opt = ap.parse_args()
out = Path(opt.out)

SCHEMA = {"type": "object", "properties": {
    "title": {"type": "string"},
    "type": {"type": "string"},
    "summary": {"type": "string"},
    "why_read": {"type": "string"},
    "key_facts": {"type": "array", "items": {"type": "string"}},
    "dates": {"type": "array", "items": {"type": "string"}},
    "numbers_and_amounts": {"type": "array", "items": {"type": "string"}},
    "names_and_organizations": {"type": "array", "items": {"type": "string"}},
    "contacts_and_links": {"type": "array", "items": {"type": "string"}},
    "action_items": {"type": "array", "items": {"type": "string"}},
    "tags": {"type": "array", "items": {"type": "string"}},
    "full_text": {"type": "string"},
}, "required": ["title", "type", "summary", "why_read", "key_facts", "dates", "numbers_and_amounts", "names_and_organizations", "contacts_and_links", "action_items", "tags", "full_text"]}
SYSTEM = """Извлеки из изображения всю полезную информацию для быстрого поиска, чтобы сам снимок можно было удалить.
Пиши по-русски, названия и текст оригинала сохраняй как есть. Используй только то, что видно на снимке, ничего не додумывай. Если поле не заполнить, оставь пустой список.
title: короткое название. type: что это за материал. summary: 1-2 предложения о сути. why_read: зачем автору это прочитать и чем это полезно, одним предложением. key_facts: важные факты отдельными пунктами. dates, numbers_and_amounts, names_and_organizations, contacts_and_links: дословно как на снимке. action_items: что нужно сделать, если это следует из текста. tags: 3-8 слов для поиска. full_text: полная расшифровка текста с изображения.
Ответь только JSON."""


def post(payload):
    req = urllib.request.Request(f"http://127.0.0.1:{opt.port}/v1/chat/completions", json.dumps(payload).encode(), {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=600) as resp:
        return json.load(resp)


def ask(r):
    image = base64.b64encode((out / (r.get("large") or r["thumb"])).read_bytes()).decode()
    data = post({"messages": [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image}"}},
            {"type": "text", "text": "Текст, распознанный системой, может содержать ошибки:\n" + (r.get("text") or "нет")[:6000]},
        ]}],
        "temperature": 0.1, "max_tokens": 2500,
        "chat_template_kwargs": {"enable_thinking": False},
        "response_format": {"type": "json_schema", "json_schema": {"name": "extract", "schema": SCHEMA}},
    })
    return json.loads(re.sub(r"^.*</think>", "", data["choices"][0]["message"]["content"], flags=re.S))


def unverified(answer, ocr):
    """Числа, которых нет в системном распознавании: их стоит сверить со снимком."""
    known = set(re.findall(r"\d+", ocr))
    fields = answer["key_facts"] + answer["dates"] + answer["numbers_and_amounts"] + answer["contacts_and_links"]
    return sorted({n for item in fields for n in re.findall(r"\d+", item) if n not in known})


rows = [json.loads(l) for l in (out / "results.jsonl").read_text().splitlines() if l.strip()]
chosen = [r for r in rows if any(name in r["id"] for name in opt.names)]
results = []
with local_server(opt.port, ctx=8192):
    for r in chosen:
        start = time.time()
        answer = ask(r)
        bad = unverified(answer, r.get("text") or "")
        results.append((r, answer, bad, time.time() - start))


def e(v):
    return html.escape(str(v), quote=True)


def section(title, items):
    if not items:
        return ""
    return f"<h3>{e(title)}</h3><ul>" + "".join(f"<li>{e(i)}</li>" for i in items) + "</ul>"


blocks = []
for r, a, bad, secs in results:
    warn = f'<p class="warn">Этих чисел нет в системном распознавании, сверь со снимком: {e(", ".join(bad))}</p>' if bad else '<p class="ok">Все числа из фактов есть и в системном распознавании.</p>'
    blocks.append(f"""<article><div class="pic"><img src="{e(r.get('large') or r['thumb'])}" alt="{e(r['filename'])}"></div><div>
<h2>{e(a['title'])}</h2><p class="mut">{e(r['filename'])} · {e(a['type'])} · {secs:.0f} с</p><p>{e(a['summary'])}</p><p><b>Зачем:</b> {e(a['why_read'])}</p>{warn}
{section('Ключевые факты', a['key_facts'])}{section('Даты', a['dates'])}{section('Числа и суммы', a['numbers_and_amounts'])}{section('Имена и организации', a['names_and_organizations'])}{section('Контакты и ссылки', a['contacts_and_links'])}{section('Что сделать', a['action_items'])}
<p><b>Теги:</b> {e(', '.join(a['tags']))}</p>
<details><summary>Расшифровка модели</summary><pre>{e(a['full_text'])}</pre></details>
<details><summary>Системное распознавание Apple</summary><pre>{e(r.get('text') or 'нет')}</pre></details></div></article>""")
page = f"""<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Разбор снимков</title><style>
:root{{--bg:#f6f5f2;--fg:#1d1c1a;--mut:#67635c;--card:#fff;--line:#dedad2;--rej:#b5382a;--keep:#237a4b}}
@media (prefers-color-scheme:dark){{:root{{--bg:#171614;--fg:#eeeae3;--mut:#a8a297;--card:#23211e;--line:#3a3732;--rej:#e8796b;--keep:#57b884}}}}
*{{box-sizing:border-box}}body{{margin:0 auto;max-width:1280px;padding:16px;background:var(--bg);color:var(--fg);font:15px/1.5 -apple-system,system-ui,sans-serif}}
article{{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1.2fr);gap:20px;padding:16px;margin:16px 0;background:var(--card);border:1px solid var(--line);border-radius:12px}}
.pic img{{width:100%;display:block;border-radius:8px}}h1{{font-size:22px}}h2{{margin:0 0 4px;font-size:19px}}h3{{margin:14px 0 4px;font-size:14px}}ul{{margin:0;padding-left:20px}}.mut{{color:var(--mut);margin:0 0 8px}}.warn{{color:var(--rej);font-weight:600}}.ok{{color:var(--keep)}}
details{{margin-top:10px}}pre{{white-space:pre-wrap;overflow-wrap:anywhere;font:13px/1.4 ui-monospace,Menlo,monospace}}@media (max-width:760px){{article{{grid-template-columns:1fr}}}}
</style></head><body><h1>Что извлекла локальная модель</h1><p class="mut">Получено только на этом компьютере. В Obsidian ничего не записано. Модель может ошибаться: числа стоит сверять со снимком.</p>{''.join(blocks)}</body></html>"""
target = out / opt.target
target.write_text(page, encoding="utf-8")
target.chmod(0o600)
# Только технические показатели, без содержимого.
for r, a, bad, secs in results:
    print(Path(r["filename"]).name, f"{secs:.0f}с", "facts", len(a["key_facts"]), "dates", len(a["dates"]), "numbers", len(a["numbers_and_amounts"]), "names", len(a["names_and_organizations"]), "links", len(a["contacts_and_links"]), "actions", len(a["action_items"]), "tags", len(a["tags"]), "model_text_chars", len(a["full_text"]), "ocr_chars", len(r.get("text") or ""), "unverified_numbers", len(bad))
