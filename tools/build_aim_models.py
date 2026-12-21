# -*- coding: utf-8 -*-
"""Запекает зону хитбокса прямо в PNG-модельки (data/models/ingame/aim).

Зачем: Tk Canvas на Windows не умеет полупрозрачную заливку (stipple
выглядит сплошным пятном). Поэтому полупрозрачный жёлтый овал на земле под
ногами и точку-прицел рисуем заранее Pillow'ом (dev-time, в exe Pillow не
нужен) поверх реального игрового кадра. В оверлее просто показывается
готовая картинка 1:1 — статичная подсказка «сюда целиться».

Запуск (из корня проекта):  python tools\\build_aim_models.py
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

from PIL import Image, ImageDraw

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:                                  # noqa: BLE001
        pass

ROOT = Path(__file__).resolve().parent.parent
ING = ROOT / "data" / "models" / "ingame"
AIM = ING / "aim"
RADII = ROOT / "data" / "radii.json"
norm = lambda s: re.sub(r"[^a-z0-9]", "", str(s or "").lower())  # noqa: E731
SS = 4  # суперсэмплинг фигур


def load_entries() -> list[dict]:
    entries: dict[str, dict] = {}
    for p in sorted(ING.glob("*manifest*.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception as e:                         # noqa: BLE001
            print("manifest ERR", p.name, e)
            continue
        items = data if isinstance(data, list) else (
            list(data.values()) if isinstance(data, dict) else [])
        for it in items:
            if not isinstance(it, dict):
                continue
            key = norm(it.get("key") or it.get("name") or "")
            if not key:
                continue
            src = ING / f"{key}.png"
            if not src.is_file() and it.get("cid"):
                src = ING / f"{it['cid']}.png"
            if src.is_file():
                entries[key] = {**it, "key": key, "_src": src}
    return list(entries.values())


def bake(ent: dict, radii: dict) -> tuple[str, str]:
    src: Path = ent["_src"]
    key = ent["key"]
    radius = float(radii.get(key, 65.0))
    base = Image.open(src).convert("RGBA")
    w, h = base.size
    foot = ent.get("foot") or [0.5, 0.74]
    body = ent.get("body") or [0.15, 0.08, 0.85, 0.95]
    fx = max(0.0, min(1.0, float(foot[0]))) * w
    fy = max(0.0, min(1.0, float(foot[1]))) * h
    bh = max(12.0, (float(body[3]) - float(body[1])) * h)
    # радиус эллипса ∝ росту чемпиона (0.34 — примерно диаметр круга коллизии
    # к росту модели) × реальный gameplay radius / 65; по ширине кадра — только
    # страховка, чтобы овал не вылез за картинку (иначе узкий кроп Ли Сина
    # делал зону аномально маленькой, а широкий Блицкранка — огромной)
    rx = max(11.0, min(w * 0.47, bh * 0.34 * radius / 65.0))
    ry = max(6.0, rx * 0.56)

    W, H = w * SS, h * SS
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    X, Y, RX, RY = fx * SS, fy * SS, rx * SS, ry * SS
    zone = (255, 213, 74)

    # тёмная подложка-контур (чтобы жёлтое читалось на светлой земле)
    d.ellipse([X - RX, Y - RY, X + RX, Y + RY],
              outline=(18, 14, 6, 130), width=max(2, round(4.0 * SS)))
    # сама зона: полупрозрачная жёлтая заливка + яркий контур
    d.ellipse([X - RX, Y - RY, X + RX, Y + RY],
              fill=(*zone, 72), outline=(*zone, 250),
              width=max(2, round(2.0 * SS)))
    # точка прицела: тёмный ореол, белое кольцо, красная точка
    d.ellipse([X - 6.2 * SS, Y - 6.2 * SS, X + 6.2 * SS, Y + 6.2 * SS],
              fill=(12, 10, 6, 110))
    d.ellipse([X - 4.9 * SS, Y - 4.9 * SS, X + 4.9 * SS, Y + 4.9 * SS],
              outline=(255, 255, 255, 255), width=max(1, round(1.2 * SS)))
    d.ellipse([X - 3.2 * SS, Y - 3.2 * SS, X + 3.2 * SS, Y + 3.2 * SS],
              fill=(255, 59, 48, 255), outline=(110, 12, 8, 255),
              width=max(1, round(0.6 * SS)))
    layer = layer.resize((w, h), Image.LANCZOS)
    out = Image.alpha_composite(base, layer).convert("RGB")
    AIM.mkdir(parents=True, exist_ok=True)
    names = [f"{key}.png"]
    cid = ent.get("cid")
    if cid:
        names.append(f"{cid}.png")
    for n in names:
        out.save(AIM / n, optimize=True)
    return names[0], f"{w}x{h} r={radius:g} rx={rx:.1f} ry={ry:.1f} foot=({fx:.0f},{fy:.0f})"


def main() -> None:
    try:
        radii = json.loads(RADII.read_text(encoding="utf-8"))
    except Exception:                                  # noqa: BLE001
        radii = {}
    entries = load_entries()
    AIM.mkdir(parents=True, exist_ok=True)
    # чистим aim от удалённых/несуществующих источников
    alive = set()
    for ent in entries:
        alive.add(f"{ent['key']}.png")
        if ent.get("cid"):
            alive.add(f"{ent['cid']}.png")
    for p in AIM.glob("*.png"):
        if p.name not in alive:
            try:
                p.unlink()
            except OSError:
                pass
    done = []
    for ent in entries:
        try:
            name, info = bake(ent, radii)
            done.append((ent["key"], info))
        except Exception as e:                         # noqa: BLE001
            print("ERR", ent.get("key"), e)
    print(f"готово aim-моделек: {len(done)} (исходников в манифестах: {len(entries)})")
    for k, info in done:
        print(f"  {k}: {info}")


if __name__ == "__main__":
    main()
