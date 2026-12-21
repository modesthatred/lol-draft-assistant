# -*- coding: utf-8 -*-
"""Публикация релиза на GitHub: тег, push и GitHub Release с .exe.

Токен берётся из `git credential fill` (credential.helper = manager), как и
раньше при ручной публикации; в вывод токен не попадает.

Что делает скрипт:
  1. проверяет, что рабочее дерево чистое, версия из draft/version.py и тег
     `v<версия>` ещё не существует на origin;
  2. ставит аннотированный тег `v<версия>` и пушит `main` + тег в origin;
  3. создаёт (или обновляет) GitHub Release `v<версия>` с описанием из
     CHANGELOG.md (секция этой версии + при `--include` секции предыдущих
     неопубликованных версий);
  4. прикрепляет к релизу `dist/DraftAssistant-<версия>.exe` (копия
     dist/DraftAssistant.exe, если имя отличается).

Запуск (из корня проекта, после коммита и сборки exe):
  python tools\\publish_release.py --include 1.3.6
  python tools\\publish_release.py --dry-run     # только показать план
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:                                  # noqa: BLE001
        pass

ROOT = Path(__file__).resolve().parent.parent
UA = "lol-draft-assistant-release-script"


def run(cmd: list[str], cwd: Path | None = None, check: bool = True) -> str:
    p = subprocess.run(cmd, cwd=str(cwd or ROOT), capture_output=True,
                       text=True, encoding="utf-8", errors="replace")
    if check and p.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd)} -> {p.returncode}\n{p.stdout}\n{p.stderr}")
    return (p.stdout or "").strip()


def read_version() -> str:
    text = (ROOT / "draft" / "version.py").read_text(encoding="utf-8")
    m = re.search(r'^VERSION\s*=\s*["\']([^"\']+)["\']', text, re.M)
    if not m:
        raise RuntimeError("VERSION не найден в draft/version.py")
    return m.group(1)


def changelog_section(version: str) -> str:
    text = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    pat = re.compile(
        rf"^##\s+{re.escape(version)}\b[^\n]*\n(.*?)(?=^##\s+|\Z)",
        re.M | re.S)
    m = pat.search(text)
    if not m:
        raise RuntimeError(f"В CHANGELOG.md нет секции {version}")
    return m.group(1).strip()


def repo_slug() -> str:
    url = run(["git", "remote", "get-url", "origin"])
    m = re.search(r"github\.com[:/]([^/]+)/([^/\s]+?)(?:\.git)?$", url)
    if not m:
        raise RuntimeError(f"Не удалось разобрать origin: {url}")
    return f"{m.group(1)}/{m.group(2)}"


def github_token() -> str:
    p = subprocess.run(
        ["git", "credential", "fill"], cwd=str(ROOT), input="protocol=https\nhost=github.com\n\n",
        capture_output=True, text=True, encoding="utf-8", errors="replace")
    if p.returncode != 0:
        raise RuntimeError("git credential fill не сработал")
    for line in p.stdout.splitlines():
        if line.startswith("password="):
            return line.split("=", 1)[1].strip()
    raise RuntimeError("В git credential manager нет токена для github.com")


def api(method: str, url: str, token: str, body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"token {token}",
        "Accept": "application/vnd.github+json",
        "User-Agent": UA,
        "Content-Type": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            raw = r.read().decode("utf-8")
            return r.status, (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except Exception:                              # noqa: BLE001
            payload = {"message": raw}
        return e.code, payload


def upload_asset(upload_url: str, token: str, asset: Path) -> dict:
    """upload_url вида https://uploads.github.com/repos/o/r/releases/1/assets{?name,label}."""
    base = upload_url.split("{", 1)[0]
    url = f"{base}?name={urllib.parse.quote(asset.name)}"
    req = urllib.request.Request(url, data=asset.read_bytes(), method="POST", headers={
        "Authorization": f"token {token}",
        "Accept": "application/vnd.github+json",
        "User-Agent": UA,
        "Content-Type": "application/octet-stream",
    })
    with urllib.request.urlopen(req, timeout=600) as r:
        return json.loads(r.read().decode("utf-8"))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--include", nargs="*", default=[],
                    help="версии из CHANGELOG, которые тоже вошли в релиз")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--tag-only", action="store_true",
                    help="только тег и push, без GitHub Release")
    args = ap.parse_args()

    version = read_version()
    tag = f"v{version}"
    slug = repo_slug()
    token = github_token()

    status = run(["git", "status", "--porcelain"])
    if status:
        print("Рабочее дерево не чистое — сначала закоммить изменения:")
        print(status)
        return 2
    branch = run(["git", "branch", "--show-current"])
    if branch != "main":
        print(f"Ожидалась ветка main, сейчас {branch!r}")
        return 2

    body_parts = []
    if args.include:
        extra = []
        for v in args.include:
            try:
                extra.append(changelog_section(v))
            except RuntimeError as e:
                print("WARN:", e)
        if extra:
            body_parts.append("Включает изменения " + ", ".join(args.include) + ":\n\n"
                              + "\n\n".join(extra))
    body_parts.append(f"## {version}\n\n" + changelog_section(version))
    body = "\n\n".join(body_parts)
    title = f"v{version}"

    exe_src = ROOT / "dist" / "DraftAssistant.exe"
    exe_asset = ROOT / "dist" / f"DraftAssistant-{version}.exe"
    if not exe_src.is_file():
        print(f"Нет {exe_src} — сначала собери exe")
        return 2
    if exe_src.resolve() != exe_asset.resolve():
        shutil.copy2(exe_src, exe_asset)

    local_tag = run(["git", "tag", "--list", tag])
    remote_tag = run(["git", "ls-remote", "--tags", "origin", tag])
    print(f"repo: {slug} · branch: {branch} · version: {version} · local tag: {local_tag or '-'} · remote tag: {'да' if remote_tag else 'нет'}")
    print(f"asset: {exe_asset.name} ({exe_asset.stat().st_size} байт)")

    if args.dry_run:
        print("DRY-RUN: коммит " + run(["git", "rev-parse", "--short", "HEAD"]))
        print("--- release body ---")
        print(body)
        return 0

    if not local_tag:
        run(["git", "tag", "-a", tag, "-m", f"Версия {version}"])
        print("tag создан:", tag)
    if run(["git", "rev-list", "--count", "origin/main..main"]) != "0" or not remote_tag:
        run(["git", "push", "origin", "main"])
        run(["git", "push", "origin", tag])
        print("push: main +", tag)

    if args.tag_only:
        print("готово (tag-only)")
        return 0

    # GitHub Release (создаём или обновляем)
    code, rel = api("GET", f"https://api.github.com/repos/{slug}/releases/tags/{tag}", token)
    if code == 200:
        rel_id = rel["id"]
        code2, rel = api("PATCH", f"https://api.github.com/repos/{slug}/releases/{rel_id}",
                         token, {"name": title, "body": body, "draft": False,
                                 "prerelease": False})
        if code2 != 200:
            print("PATCH релиза не удался:", code2, rel.get("message"))
            return 3
        print("релиз обновлён:", rel.get("html_url"))
    elif code == 404:
        code2, rel = api("POST", f"https://api.github.com/repos/{slug}/releases", token,
                         {"tag_name": tag, "target_commitish": "main",
                          "name": title, "body": body, "draft": False,
                          "prerelease": False})
        if code2 != 201:
            print("Создание релиза не удалось:", code2, rel.get("message"))
            return 3
        print("релиз создан:", rel.get("html_url"))
    else:
        print("GET релиза не удался:", code, rel.get("message"))
        return 3

    # Ассет: удаляем старый с тем же именем (если перезаливаем) и загружаем
    for a in rel.get("assets") or []:
        if a.get("name") == exe_asset.name:
            api("DELETE", f"https://api.github.com/repos/{slug}/releases/assets/{a['id']}", token)
            print("старый ассет удалён:", a["name"])
    up = upload_asset(rel["upload_url"], token, exe_asset)
    print("ассет загружен:", up.get("name"), up.get("size"), "байт")
    print("browser_download_url:", up.get("browser_download_url"))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as e:                             # noqa: BLE001
        print("ОШИБКА:", e)
        raise SystemExit(1)
