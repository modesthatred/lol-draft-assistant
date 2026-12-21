# -*- coding: utf-8 -*-
"""Собирает HTML-предпросмотр моделек чемпионов для ручной проверки.

Для каждого чемпиона из манифестов (data/models/ingame/_manifest_*.json)
показывает рядом официальный эталон (loading-art Data Dragon) и кадр из
игрового видео (aim/<key>.png, если есть, иначе <key>.png). Клик по карточке
помечает её как «неверно»; внизу список ключей и кнопка «Скопировать список».

Запуск:  python tools\\preview_models.py
Результат:  data\\models\\ingame\\preview.html (+ эталоны в _preview/ref/)
"""
from __future__ import annotations

import json
import re
import sys
import urllib.request
from pathlib import Path

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:                                  # noqa: BLE001
        pass

ROOT = Path(__file__).resolve().parent.parent
ING = ROOT / "data" / "models" / "ingame"
AIM = ING / "aim"
PREV = ING / "_preview"
REF = PREV / "ref"
OUT = ING / "preview.html"
norm = lambda s: re.sub(r"[^a-z0-9]", "", str(s or "").lower())  # noqa: E731

# Чемпионы, кадры которых пользователь уже отмечал как неверные и которые
# перевырезались вручную — для финальной перепроверки отдельной вкладкой.
PROBLEM_KEYS = (
    "amumu", "ekko", "karma", "karthus", "khazix", "lulu", "milio",
    "morgana", "vi", "zilean", "senna", "tryndamere", "vex",
    "malzahar", "nasus", "orianna", "pyke",
)

DD_VERSION = "16.24.1"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")


def ddragon_champions() -> tuple[dict[str, str], dict[int, str]]:
    """{(norm name): ddragon key}, {champion id: ddragon key}."""
    url = (f"https://ddragon.leagueoflegends.com/cdn/{DD_VERSION}/data/"
           "en_US/champion.json")
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    data = json.loads(urllib.request.urlopen(req, timeout=30).read().decode())
    by_name, by_id = {}, {}
    for c in data["data"].values():
        # в champion.json: id = строковый ключ (Shen, MonkeyKing),
        # key = числовой id ("98"), name = отображаемое имя
        by_name[norm(c["name"])] = c["id"]
        by_name[norm(c["id"])] = c["id"]
        try:
            by_id[int(c["key"])] = c["id"]
        except (TypeError, ValueError):
            pass
    return by_name, by_id


def fetch_ref(dd_key: str) -> str | None:
    """Скачивает официальный loading-art (или иконку) в _preview/ref."""
    REF.mkdir(parents=True, exist_ok=True)
    for ext, url in (
            ("jpg", f"https://ddragon.leagueoflegends.com/cdn/img/champion/"
                    f"loading/{dd_key}_0.jpg"),
            ("png", f"https://ddragon.leagueoflegends.com/cdn/{DD_VERSION}/"
                    f"img/champion/{dd_key}.png")):
        dst = REF / f"{dd_key}.{ext}"
        if dst.is_file() and dst.stat().st_size > 1000:
            return f"_preview/ref/{dst.name}"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            body = urllib.request.urlopen(req, timeout=25).read()
            if len(body) > 1000:
                dst.write_bytes(body)
                return f"_preview/ref/{dst.name}"
        except Exception:                              # noqa: BLE001
            continue
    return None


def load_entries() -> list[dict]:
    entries: dict[str, dict] = {}
    for p in sorted(ING.glob("*manifest*.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:                              # noqa: BLE001
            continue
        items = data if isinstance(data, list) else (
            list(data.values()) if isinstance(data, dict) else [])
        for it in items:
            if not isinstance(it, dict):
                continue
            key = norm(it.get("key") or it.get("name") or "")
            if not key or not (ING / f"{key}.png").is_file():
                continue
            entries[key] = {**it, "key": key, "manifest": p.name}
    return sorted(entries.values(), key=lambda e: str(e.get("name") or e["key"]).lower())


def main() -> None:
    by_name, by_id = ddragon_champions()
    entries = load_entries()
    PREV.mkdir(parents=True, exist_ok=True)
    cards = []
    missing_ref = []
    for ent in entries:
        key = ent["key"]
        cid = ent.get("cid") or 0
        cname = str(ent.get("name") or key)
        dd_key = by_name.get(norm(cname)) or by_id.get(int(cid or 0)) \
            or by_name.get(norm(key))
        ref_rel = fetch_ref(dd_key) if dd_key else None
        if not ref_rel:
            missing_ref.append(cname)
        aim = AIM / f"{key}.png"
        raw = ING / f"{key}.png"
        # если aim старее исходника — показываем сырой кадр (aim перепечём)
        if aim.is_file() and aim.stat().st_mtime >= raw.stat().st_mtime:
            img_rel, kind = f"aim/{key}.png", "с зоной"
        else:
            img_rel, kind = f"{key}.png", "сырой кадр"
        ref_html = (f'<img src="{ref_rel}" alt="{dd_key}">' if ref_rel
                    else '<div class="noimg">нет эталона</div>')
        slot = ent.get("slot") or "?"
        ts = ent.get("timestamp")
        try:
            ts_txt = f"{float(ts):.2f} с"
        except (TypeError, ValueError):
            ts_txt = ""
        batch = re.sub(r"[^a-z]", "", str(ent.get("manifest") or "").lower())
        batch = batch.replace("manifest", "").replace("json", "") or "?"
        is_problem = key in PROBLEM_KEYS
        cards.append(f'''
    <div class="card" data-key="{key}" data-name="{cname}" data-batch="{batch}" data-problem="{'1' if is_problem else '0'}" tabindex="0">
      <div class="badge">НЕВЕРНО</div>
      <div class="imgs">
        <div class="pic ref" title="Официальный эталон ({dd_key})">{ref_html}<span>эталон</span></div>
        <div class="pic frame"><img src="{img_rel}" alt="{cname}" loading="lazy"><span>кадр · {kind}</span></div>
      </div>
      <div class="meta">
        <div class="name">{cname}</div>
        <div class="sub">{key}.png · id {cid or "?"} · {slot} {ts_txt} · батч {batch.upper()}</div>
      </div>
    </div>''')

    n_problem = sum(1 for c in cards if 'data-problem="1"' in c)
    n_new = sum(1 for c in cards if any(f'data-batch="{b}"' in c for b in ("c", "d", "e")))

    html = f'''<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Проверка моделек чемпионов · {len(entries)}</title>
<style>
  :root {{ color-scheme: dark; }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; background: #0e1117; color: #e8ecf4;
         font-family: "Segoe UI", system-ui, sans-serif; }}
  header {{ padding: 16px 22px 10px; border-bottom: 1px solid #232a38;
           position: sticky; top: 0; background: rgba(14,17,23,.96);
           backdrop-filter: blur(6px); z-index: 5; }}
  h1 {{ margin: 0 0 4px; font-size: 18px; }}
  .hint {{ color: #8b95a8; font-size: 13px; line-height: 1.45; }}
  .hint b {{ color: #e8ecf4; }}
  .filters {{ display: flex; gap: 8px; flex-wrap: wrap; margin-top: 10px; }}
  .filters button {{ background: #1a2232; color: #cfd6e4; border: 1px solid #2a3446;
                     border-radius: 7px; padding: 6px 12px; font-size: 13px;
                     font-weight: 600; cursor: pointer; }}
  .filters button:hover {{ border-color: #4a9eff; }}
  .filters button.active {{ background: #1f6feb; border-color: #1f6feb; color: #fff; }}
  .card[hidden] {{ display: none; }}
  .empty {{ display: none; padding: 30px 22px; color: #8b95a8; font-size: 14px; }}
  .empty.show {{ display: block; }}
  .grid {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(330px, 1fr));
          gap: 14px; padding: 18px 22px 140px; }}
  .card {{ position: relative; background: #161b25; border: 2px solid #252d3d;
          border-radius: 10px; padding: 10px; cursor: pointer;
          display: flex; gap: 10px; align-items: stretch; user-select: none;
          transition: border-color .12s, background .12s, opacity .12s; }}
  .card:hover {{ border-color: #4a9eff; }}
  .card:focus-visible {{ outline: 2px solid #4a9eff; outline-offset: 2px; }}
  .card.bad {{ border-color: #ff4d4d; background: #2a1418; }}
  .badge {{ display: none; position: absolute; top: -11px; right: 8px;
           background: #ff4d4d; color: #fff; font-size: 11px; font-weight: 700;
           padding: 2px 8px; border-radius: 10px; letter-spacing: .4px; }}
  .card.bad .badge {{ display: block; }}
  .imgs {{ display: flex; gap: 8px; align-items: flex-end; flex: 0 0 auto; }}
  .pic {{ display: flex; flex-direction: column; align-items: center; gap: 3px; }}
  .pic span {{ font-size: 10px; color: #6f7a8f; text-transform: uppercase;
              letter-spacing: .4px; }}
  .pic.ref img {{ width: 96px; height: 172px; object-fit: cover;
                 object-position: center 20%; border-radius: 6px;
                 border: 1px solid #2c3547; }}
  .pic.ref .noimg {{ width: 96px; height: 172px; display: flex; align-items: center;
                    justify-content: center; border: 1px dashed #2c3547;
                    border-radius: 6px; color: #6f7a8f; font-size: 11px; }}
  .pic.frame img {{ max-height: 172px; max-width: 190px; display: block;
                   border-radius: 6px; border: 1px solid #2c3547;
                   background: #0b0d12; }}
  .meta {{ display: flex; flex-direction: column; justify-content: center;
          min-width: 0; padding: 2px 4px; }}
  .name {{ font-size: 19px; font-weight: 700; line-height: 1.2; }}
  .sub {{ font-size: 11px; color: #8b95a8; margin-top: 4px;
         word-break: break-word; }}
  .bar {{ position: fixed; left: 0; right: 0; bottom: 0; z-index: 10;
         background: #111722; border-top: 1px solid #2a3446;
         padding: 10px 22px; display: flex; gap: 12px; align-items: center;
         flex-wrap: wrap; box-shadow: 0 -6px 24px rgba(0,0,0,.45); }}
  .bar .count {{ font-weight: 700; white-space: nowrap; }}
  .bar .count.has {{ color: #ff6b6b; }}
  .bar input {{ flex: 1 1 320px; min-width: 220px; background: #0b0f16;
               color: #ffd24a; border: 1px solid #2a3446; border-radius: 6px;
               padding: 7px 10px; font: 13px Consolas, monospace; }}
  .bar button {{ background: #1f6feb; color: #fff; border: 0; border-radius: 6px;
                padding: 8px 14px; font-size: 13px; font-weight: 600;
                cursor: pointer; }}
  .bar button.ghost {{ background: #232c3d; color: #cfd6e4; }}
  .bar button:hover {{ filter: brightness(1.1); }}
  .toast {{ position: fixed; bottom: 68px; left: 50%; transform: translateX(-50%);
           background: #1f6feb; color: #fff; padding: 8px 14px; border-radius: 8px;
           font-size: 13px; opacity: 0; pointer-events: none; transition: opacity .2s; }}
  .toast.show {{ opacity: 1; }}
</style>
</head>
<body>
<header>
  <h1>Проверка моделек чемпионов · {len(entries)} шт.</h1>
  <div class="hint">
    Слева — <b>официальный эталон</b> чемпиона (Data Dragon), справа — <b>кадр из игрового видео</b>,
    который сейчас показывается в оверлее. <b>Кликни по карточке</b>, если на кадре не тот чемпион
    (карточка станет красной). Отметь все неверные и нажми «Скопировать список» внизу.
    Повторный клик снимает отметку.<br>
    Исходники кадров — <b>data/models/ingame/&lt;key&gt;.png</b> и <b>_manifest_*.json</b> (кроп, таймкод, foot/body);
    жёлтую зону хитбокса программа рисует поверх только в <b>aim/</b> при сборке, исходники не меняются.
    Нашёл ошибку или угол лучше — пришли отмеченные ключи или PR в
    <a href="https://github.com/modesthatred/lol-draft-assistant" target="_blank" style="color:#4a9eff">github.com/modesthatred/lol-draft-assistant</a>.
  </div>
  <div class="filters" id="filters">
    <button data-filter="all" class="active">Все · {len(entries)}</button>
    <button data-filter="problem">Проблемные · {n_problem}</button>
    <button data-filter="new">Новые C+D+E · {n_new}</button>
    <button data-filter="a">Батч A</button>
    <button data-filter="b">Батч B</button>
  </div>
</header>
<main class="grid">{''.join(cards)}
</main>
<div class="empty" id="empty">В этой вкладке пока нет карточек.</div>
<div class="toast" id="toast">Скопировано</div>
<div class="bar">
  <span class="count" id="count">Отмечено: 0</span>
  <input id="list" readonly value="">
  <button id="copy">Скопировать список</button>
  <button id="reset" class="ghost">Сбросить</button>
</div>
<script>
(function () {{
  const KEY = 'lol-model-audit-v1';
  const cards = Array.from(document.querySelectorAll('.card'));
  const listEl = document.getElementById('list');
  const countEl = document.getElementById('count');
  const toast = document.getElementById('toast');
  let marked = new Set();
  try {{ marked = new Set(JSON.parse(localStorage.getItem(KEY) || '[]')); }} catch (e) {{}}
  let filter = 'all';
  try {{ filter = localStorage.getItem(KEY + '-filter') || 'all'; }} catch (e) {{}}
  function save() {{
    try {{ localStorage.setItem(KEY, JSON.stringify(Array.from(marked))); }} catch (e) {{}}
  }}
  function applyFilter() {{
    let shown = 0;
    cards.forEach(c => {{
      const b = c.dataset.batch, p = c.dataset.problem === '1';
      const ok = filter === 'all' || (filter === 'problem' && p)
        || (filter === 'new' && (b === 'c' || b === 'd' || b === 'e'))
        || (filter === b);
      c.hidden = !ok;
      if (ok) shown++;
    }});
    document.querySelectorAll('#filters button').forEach(b => {{
      b.classList.toggle('active', b.dataset.filter === filter);
    }});
    const em = document.getElementById('empty');
    if (em) em.classList.toggle('show', shown === 0);
  }}
  document.querySelectorAll('#filters button').forEach(b => {{
    b.addEventListener('click', () => {{
      filter = b.dataset.filter;
      try {{ localStorage.setItem(KEY + '-filter', filter); }} catch (e) {{}}
      applyFilter();
    }});
  }});
  function render() {{
    cards.forEach(c => c.classList.toggle('bad', marked.has(c.dataset.key)));
    const keys = cards.filter(c => marked.has(c.dataset.key)).map(c => c.dataset.key);
    countEl.textContent = 'Отмечено: ' + keys.length;
    countEl.classList.toggle('has', keys.length > 0);
    listEl.value = keys.join(', ');
  }}
  cards.forEach(c => {{
    const toggle = () => {{
      const k = c.dataset.key;
      if (marked.has(k)) marked.delete(k); else marked.add(k);
      save(); render();
    }};
    c.addEventListener('click', toggle);
    c.addEventListener('keydown', e => {{
      if (e.key === 'Enter' || e.key === ' ') {{ e.preventDefault(); toggle(); }}
    }});
  }});
  function toastShow(t) {{
    toast.textContent = t; toast.classList.add('show');
    setTimeout(() => toast.classList.remove('show'), 1400);
  }}
  document.getElementById('copy').addEventListener('click', async () => {{
    const txt = listEl.value;
    if (!txt) {{ toastShow('Пока ничего не отмечено'); return; }}
    try {{ await navigator.clipboard.writeText(txt); toastShow('Скопировано'); }}
    catch (e) {{
      listEl.focus(); listEl.select();
      try {{ document.execCommand('copy'); toastShow('Скопировано'); }}
      catch (e2) {{ toastShow('Выдели текст в поле и скопируй вручную'); }}
    }}
  }});
  document.getElementById('reset').addEventListener('click', () => {{
    marked.clear(); save(); render();
  }});
  render();
  applyFilter();
}})();
</script>
</body>
</html>
'''
    OUT.write_text(html, encoding="utf-8")
    print(f"preview: {OUT} ({len(entries)} чемпионов, {len(html)} байт)")
    if missing_ref:
        print("без эталона:", ", ".join(missing_ref))


if __name__ == "__main__":
    main()
