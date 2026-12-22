"""Окно настроек: роли и пулы, аккаунты, интерфейс, источники и сеть, клиент.

Отдельный Toplevel, потому что оверлей намеренно работает без заголовка
(overrideredirect) и не должен быть местом для редактирования конфига.

Вёрстка в стиле оверлея: тёмный фон, компактные карточки с тонкой рамкой,
плоские кнопки-сегменты вместо белых ttk-переключателей. Слева — навигация
(«Пул и роли», «Аккаунты», «Интерфейс», «Источники и сеть», «Клиент»),
справа — содержимое выбранной вкладки, внизу закреплены «Отмена» и
«Сохранить». Пулы по ролям редактируются вкладками с числом мейнов
(«Лес · 4», «Саппорт · 8»): у каждой роли свой черновик, переключение вкладок
не теряет несохранённые правки, а сохранение пишет пулы всех ролей сразу.
"""
from __future__ import annotations

import tkinter as tk
import threading
import webbrowser
from pathlib import Path
from tkinter import filedialog

from . import champions as ch
from . import ugg
from .cache import Cache
from .settings import VALID_ROLES
from .version import VERSION

# Палитра та же, что у оверлея.
BG = "#12151c"
SIDEBAR = "#0d1017"
PANEL = "#171c27"
PANEL_2 = "#1f2635"
FIELD = "#0f131c"
LINE = "#263041"
FG = "#e8ecf4"
MUTED = "#8b95a8"
ACCENT = "#4a9eff"
TONE_HIGH = "#3ddc84"
TONE_MID = "#f0c040"
TONE_LOW = "#f0603a"
TONE_OK = TONE_HIGH
TXT_BG = FIELD            # совместимость со старым именем

CONTENT_W = 628           # ширина переносов текста в правой части

ROLE_RU = {
    "top": "Топ",
    "jungle": "Лес",
    "mid": "Мид",
    "adc": "Бот",
    "support": "Саппорт",
}

# Пул не обязан быть маленьким: у саппорта легко 10-12 мейнов под разные
# матчапы. Больше — чуть дольше синк и расчёт, но МЕДЛЕННЕЕ оверлей не станет:
# кандидаты считаются по одной и той же формуле, просто их больше.
MAX_POOL = 12

NAV_ITEMS = (
    ("pool", "Пул и роли"),
    ("accounts", "Аккаунты"),
    ("ui", "Интерфейс"),
    ("net", "Источники и сеть"),
    ("client", "Клиент"),
)

# Источники данных: подпись в настройках -> ключ в конфиге.
SOURCES = [
    ("op.gg — контрпики, синергии, билды предметов", "opgg"),
    ("lolalytics — мета-предметы по линии (второе мнение)", "lolalytics"),
    ("u.gg — личная история (мои предметы и проигрыши)", "ugg"),
]


def attach_entry_menu(entry) -> None:
    """Правый клик по полю ввода: Вырезать / Копировать / Вставить."""
    menu = tk.Menu(entry, tearoff=0, bg=PANEL_2, fg=FG,
                   activebackground=ACCENT, activeforeground="#0b0f18")
    menu.add_command(label="Вырезать",
                     command=lambda: entry.event_generate("<<Cut>>"))
    menu.add_command(label="Копировать",
                     command=lambda: entry.event_generate("<<Copy>>"))
    menu.add_command(label="Вставить",
                     command=lambda: entry.event_generate("<<Paste>>"))

    def show(evt):
        try:
            menu.tk_popup(evt.x_root, evt.y_root)
        finally:
            menu.grab_release()

    entry.bind("<Button-3>", show)


def _flat_button(parent, text, command, *, kind="ghost", bg=BG,
                 font=("Segoe UI", 9, "bold"), padx=12, pady=5):
    """Плоская кнопка в стиле оверлея (Label с реакцией на наведение)."""
    palette = {
        "primary": (ACCENT, "#0b0f18", "#6cb5ff"),
        "ghost": (PANEL_2, FG, "#2b3549"),
        "green": (PANEL_2, TONE_HIGH, "#2b3549"),
        "danger": (PANEL_2, TONE_LOW, "#2b3549"),
    }
    base_bg, fg, hover = palette.get(kind, palette["ghost"])
    b = tk.Label(parent, text=text, bg=base_bg, fg=fg, font=font,
                 padx=padx, pady=pady, cursor="hand2")
    b._base_bg = base_bg
    b._base_fg = fg

    def click(_e=None):
        try:
            command()
        except Exception:                              # noqa: BLE001
            pass

    b.bind("<Button-1>", click)
    b.bind("<Enter>", lambda e, w=b, h=hover: w.configure(bg=h))
    b.bind("<Leave>", lambda e, w=b, b0=base_bg: w.configure(bg=b0))
    return b


class Segmented(tk.Frame):
    """Ряд плоских кнопок-переключателей (radio) одной переменной.

    `text_fn(value)` позволяет показать динамический текст (например,
    «Саппорт · 8» — число мейнов в пуле роли); `refresh()` перечитывает
    подписи и подсветку активного пункта.
    """

    def __init__(self, parent, variable, options, *, bg=BG,
                 font=("Segoe UI", 9, "bold"), padx=11, pady=4, gap=4,
                 text_fn=None, command=None):
        super().__init__(parent, bg=bg)
        self.var = variable
        self.bg = bg
        self.text_fn = text_fn
        self.command = command
        self._opts = list(options)
        self._buttons: dict = {}
        for value, text in self._opts:
            b = tk.Label(self, text=text, bg=PANEL_2, fg=FG, font=font,
                         padx=padx, pady=pady, cursor="hand2")
            b.pack(side="left", padx=(0, gap))
            b.bind("<Button-1>", lambda e, v=value: self._pick(v))
            b.bind("<Enter>", lambda e, v=value: self._hover(v, True))
            b.bind("<Leave>", lambda e, v=value: self._hover(v, False))
            self._buttons[value] = b
        self._trace = variable.trace_add("write", lambda *a: self.refresh())
        self.refresh()

    def _pick(self, value) -> None:
        changed = self.var.get() != value
        if changed:
            self.var.set(value)
        if self.command:
            self.command(value)
        self.refresh()

    def _hover(self, value, on: bool) -> None:
        if self.var.get() == value:
            return
        b = self._buttons.get(value)
        if b is not None:
            b.configure(bg="#2b3549" if on else PANEL_2)

    def refresh(self) -> None:
        try:
            cur = self.var.get()
        except Exception:                              # noqa: BLE001
            cur = None
        texts = dict(self._opts)
        for value, b in self._buttons.items():
            text = self.text_fn(value) if self.text_fn else texts.get(value)
            active = (value == cur)
            b.configure(text=text, bg=ACCENT if active else PANEL_2,
                        fg="#0b0f18" if active else FG)


class FlatCheck(tk.Frame):
    """Галочка в стиле оверлея: квадратик с «✓» + подпись, кликабельно всё."""

    def __init__(self, parent, text, variable, *, bg=BG,
                 font=("Segoe UI", 9)):
        super().__init__(parent, bg=bg)
        self.var = variable
        self.box = tk.Frame(self, bg=FIELD, width=15, height=15,
                            highlightthickness=1,
                            highlightbackground="#3a465c", cursor="hand2")
        self.box.pack(side="left")
        self.box.pack_propagate(False)
        self.mark = tk.Label(self.box, text="✓", bg=FIELD, fg=FIELD,
                             font=("Segoe UI", 8, "bold"), cursor="hand2",
                             pady=0)
        self.mark.place(relx=0.5, rely=0.5, anchor="center")
        self.lbl = tk.Label(self, text=text, bg=bg, fg=FG, font=font,
                            cursor="hand2")
        self.lbl.pack(side="left", padx=(7, 0))
        for w in (self.box, self.mark, self.lbl):
            w.bind("<Button-1>", lambda e: self._toggle())
        self._trace = variable.trace_add("write", lambda *a: self.refresh())
        self.refresh()

    def _toggle(self) -> None:
        self.var.set(not bool(self.var.get()))

    def refresh(self) -> None:
        on = bool(self.var.get())
        self.mark.configure(fg=ACCENT if on else FIELD)
        self.box.configure(highlightbackground=ACCENT if on else "#3a465c")
        self.lbl.configure(fg=FG if on else MUTED)


class RegionPicker(tk.Frame):
    """Регион аккаунта: плоская кнопка + тёмное меню (без белых ttk)."""

    def __init__(self, parent, values, value: str, labels=None):
        super().__init__(parent, bg=FIELD, highlightthickness=1,
                         highlightbackground=LINE, cursor="hand2")
        self.values = list(values)
        self.labels = dict(labels or {})
        self.var = tk.StringVar(value=value if value in self.values
                                else (self.values[0] if self.values else ""))
        self.lbl = tk.Label(self, text=self._label(self.var.get()), bg=FIELD,
                            fg=FG, font=("Segoe UI", 9), width=8, anchor="w",
                            padx=6, pady=3, cursor="hand2")
        self.lbl.pack(side="left")
        self.lbl.bind("<Button-1>", self._open)
        self._menu = tk.Menu(self, tearoff=0, bg=PANEL_2, fg=FG,
                             activebackground=ACCENT, activeforeground="#0b0f18",
                             bd=0)
        for v in self.values:
            self._menu.add_command(label=self._label(v),
                                   command=lambda v=v: self.set(v))

    def _label(self, value: str) -> str:
        return self.labels.get(value, value)

    def _open(self, _evt=None) -> None:
        try:
            self._menu.tk_popup(self.lbl.winfo_rootx(),
                                self.lbl.winfo_rooty()
                                + self.lbl.winfo_height())
        finally:
            self._menu.grab_release()

    def get(self) -> str:
        return self.var.get()

    def set(self, value: str) -> None:
        if value not in self.values:
            value = self.values[0] if self.values else ""
        self.var.set(value)
        self.lbl.configure(text=self._label(value))

    def current(self, idx: int) -> None:
        if 0 <= idx < len(self.values):
            self.set(self.values[idx])


class SettingsWindow:
    """Модальное по смыслу, но не блокирующее окно настроек."""

    def __init__(self, parent, config, cache: Cache, champs: dict,
                 on_save=None):
        self.config = config
        self.cache = cache
        self.champs = champs
        self.index = ch.build_index(champs)
        self.on_save = on_save
        self._current: list[int] = []
        # строки аккаунтов: [{region, name, tag, status, mark, ok, url}]
        self._acc_rows: list[dict] = []
        self._source_vars: dict[str, tk.BooleanVar] = {}
        self._tabs: dict[str, tk.Frame] = {}
        self._nav_items: dict[str, tuple] = {}
        self._active_tab = ""
        # черновики пулов: {role: {cid: name}} + общий пул
        self._init_pools_work()

        self.top = tk.Toplevel(parent)
        self.top.title("Настройки — LoL Draft Assistant")
        self.top.configure(bg=BG)
        self.top.transient(parent)
        self.top.resizable(True, True)
        self.top.minsize(820, 560)
        # Настройки поверх игры и оверлея, иначе окно теряется под клиентом.
        try:
            self.top.attributes("-topmost", True)
        except Exception:                              # noqa: BLE001
            pass
        self.top.grab_set()
        try:
            self.top.lift()
        except Exception:                              # noqa: BLE001
            pass

        self._build_shell()
        self._build()
        self._load()
        self._fit_window()

    # ---------------- черновики пулов ----------------
    def _to_cids(self, names) -> dict[int, str]:
        out: dict[int, str] = {}
        for name in names or []:
            cid = ch.resolve(str(name), self.index)
            if cid and cid in self.champs and cid not in out:
                out[cid] = self.champs[cid].name
        return out

    def _init_pools_work(self) -> None:
        """Черновики пулов всех ролей + общий пул (для режима «shared»)."""
        self._pools_work: dict[str, dict[int, str]] = {
            r: {} for r in VALID_ROLES}
        if self.config.pool_mode != "shared":
            raw = self.config.data.get("pools")
            if isinstance(raw, dict) and any(
                    r in VALID_ROLES and isinstance(v, list) and v
                    for r, v in raw.items()):
                for r in VALID_ROLES:
                    self._pools_work[r] = self._to_cids(raw.get(r))
            else:
                legacy = self.config.data.get("pool") or []
                self._pools_work[self.config.role] = self._to_cids(legacy)
        flat = self.config.data.get("pool") or []
        shared = self._to_cids(flat)
        if not shared and self.config.pool_mode != "shared":
            base = self._pools_work.get(self.config.role) or {}
            shared = dict(base)
        self._shared_work: dict[int, str] = shared

    @property
    def selected(self) -> dict[int, str]:
        """Черновик редактируемого сейчас пула (cid -> имя)."""
        if self.pool_mode.get() == "shared":
            return self._shared_work
        role = self.pool_role.get() or self.config.role
        if role not in self._pools_work:
            self._pools_work[role] = {}
        return self._pools_work[role]

    # ---------------- каркас окна ----------------
    def _build_shell(self) -> None:
        shell = tk.Frame(self.top, bg=BG)
        shell.pack(fill="both", expand=True)

        side = tk.Frame(shell, bg=SIDEBAR, width=186)
        side.pack(side="left", fill="y")
        side.pack_propagate(False)
        tk.Label(side, text="LoL Draft Assistant", bg=SIDEBAR, fg=FG,
                 font=("Segoe UI", 10, "bold")).pack(anchor="w", padx=16,
                                                     pady=(18, 0))
        tk.Label(side, text="НАСТРОЙКИ", bg=SIDEBAR, fg=MUTED,
                 font=("Segoe UI", 7, "bold")).pack(anchor="w", padx=16,
                                                    pady=(2, 12))
        for key, title in NAV_ITEMS:
            item = tk.Frame(side, bg=SIDEBAR)
            item.pack(fill="x")
            bar = tk.Frame(item, bg=SIDEBAR, width=3)
            bar.pack(side="left", fill="y")
            lbl = tk.Label(item, text=title, bg=SIDEBAR, fg=MUTED,
                           font=("Segoe UI", 9, "bold"), anchor="w",
                           padx=11, pady=8, cursor="hand2")
            lbl.pack(side="left", fill="x", expand=True)
            lbl.bind("<Button-1>", lambda e, k=key: self._show_tab(k))
            lbl.bind("<Enter>", lambda e, k=key: self._nav_hover(k, True))
            lbl.bind("<Leave>", lambda e, k=key: self._nav_hover(k, False))
            self._nav_items[key] = (item, bar, lbl)
        tk.Label(side, text=f"версия {VERSION}", bg=SIDEBAR, fg="#4a5262",
                 font=("Segoe UI", 8)).pack(side="bottom", anchor="w",
                                            padx=16, pady=12)

        main = tk.Frame(shell, bg=BG)
        main.pack(side="left", fill="both", expand=True)
        # нижняя панель закреплена; содержимое вкладок — выше неё
        btns = tk.Frame(main, bg=BG)
        btns.pack(side="bottom", fill="x", padx=18, pady=(6, 12))
        tk.Label(btns, text="Изменения применятся после «Сохранить»", bg=BG,
                 fg=MUTED, font=("Segoe UI", 8)).pack(side="left")
        b_save = _flat_button(btns, "Сохранить", self._save, kind="primary",
                              font=("Segoe UI", 10, "bold"), padx=18, pady=6)
        b_save.pack(side="right")
        b_cancel = _flat_button(btns, "Отмена", self.top.destroy,
                                kind="ghost", font=("Segoe UI", 10),
                                padx=16, pady=6)
        b_cancel.pack(side="right", padx=(0, 8))
        self.content = tk.Frame(main, bg=BG)
        self.content.pack(side="top", fill="both", expand=True,
                          padx=(18, 18), pady=(14, 0))

    def _fit_window(self) -> None:
        """Подогнать высоту окна под самую высокую вкладку и отцентровать."""
        try:
            self.top.update_idletasks()
            need_h = 0
            for key in self._tabs:
                self._show_tab(key)
                self.top.update_idletasks()
                need_h = max(need_h, self._tabs[key].winfo_reqheight())
            self._show_tab("pool")
            self.top.update_idletasks()
            w = 900
            h = max(600, min(820, need_h + 96))
            sw, sh = self.top.winfo_screenwidth(), self.top.winfo_screenheight()
            x = max(20, (sw - w) // 2)
            y = max(20, (sh - h) // 2 - 20)
            self.top.geometry(f"{w}x{h}+{x}+{y}")
        except Exception:                              # noqa: BLE001
            self.top.geometry("900x660")

    def _show_tab(self, key: str) -> None:
        if key not in self._tabs:
            return
        self._active_tab = key
        for k, fr in self._tabs.items():
            if k == key:
                fr.pack(fill="both", expand=True)
            else:
                fr.pack_forget()
        for k, (item, bar, lbl) in self._nav_items.items():
            active = (k == key)
            bg = PANEL if active else SIDEBAR
            item.configure(bg=bg)
            bar.configure(bg=ACCENT if active else SIDEBAR)
            lbl.configure(bg=bg, fg=FG if active else MUTED)

    def _nav_hover(self, key: str, on: bool) -> None:
        if key == self._active_tab:
            return
        item, bar, lbl = self._nav_items.get(key, (None, None, None))
        if lbl is not None:
            lbl.configure(fg=FG if on else MUTED)

    # ---------------- мелкие элементы ----------------
    @staticmethod
    def _head(parent, text: str, *, top: int = 0, bg=BG):
        lbl = tk.Label(parent, text=text, bg=bg, fg=FG,
                       font=("Segoe UI", 10, "bold"))
        lbl.pack(anchor="w", pady=(top, 0))
        return lbl

    @staticmethod
    def _hint(parent, text: str, *, bg=BG, top: int = 2, wrap: int = CONTENT_W):
        lbl = tk.Label(parent, text=text, bg=bg, fg=MUTED,
                       font=("Segoe UI", 8), justify="left", anchor="w",
                       wraplength=wrap)
        lbl.pack(anchor="w", fill="x", pady=(top, 0))
        return lbl

    @staticmethod
    def _card(parent, *, top: int = 8):
        card = tk.Frame(parent, bg=PANEL, highlightbackground=LINE,
                        highlightthickness=1)
        card.pack(fill="x", pady=(top, 0))
        inner = tk.Frame(card, bg=PANEL)
        inner.pack(fill="x", padx=12, pady=10)
        return inner

    def _mk_entry(self, parent, textvariable=None, *, width=None,
                  font=("Segoe UI", 9), **pack_kw):
        kw = dict(bg=FIELD, fg=FG, insertbackground=FG, font=font,
                  relief="flat", highlightthickness=1,
                  highlightbackground=LINE, highlightcolor=ACCENT)
        if textvariable is not None:
            kw["textvariable"] = textvariable
        if width is not None:
            kw["width"] = width
        e = tk.Entry(parent, **kw)
        attach_entry_menu(e)
        if pack_kw:
            e.pack(**pack_kw)
        return e

    # ---------------- построение вкладок ----------------
    def _build(self) -> None:
        self._tabs["pool"] = tk.Frame(self.content, bg=BG)
        self._tab_pool(self._tabs["pool"])
        self._tabs["accounts"] = tk.Frame(self.content, bg=BG)
        self._tab_accounts(self._tabs["accounts"])
        self._tabs["ui"] = tk.Frame(self.content, bg=BG)
        self._tab_ui(self._tabs["ui"])
        self._tabs["net"] = tk.Frame(self.content, bg=BG)
        self._tab_network(self._tabs["net"])
        self._tabs["client"] = tk.Frame(self.content, bg=BG)
        self._tab_client(self._tabs["client"])
        self._show_tab("pool")

    # ---- вкладка «Пул и роли» ----
    def _tab_pool(self, parent) -> None:
        self._head(parent, "Основная роль")
        self.role = tk.StringVar(value=self.config.role)
        Segmented(parent, self.role,
                  [(r, ROLE_RU[r]) for r in VALID_ROLES]).pack(
                      anchor="w", pady=(4, 0))
        self._hint(parent, "по ней считаем, если клиент ещё не сказал твою "
                           "позицию в драфте")

        self._head(parent, "Доп. роль (автофилл)", top=10)
        self.role2 = tk.StringVar(value=self.config.role2)
        Segmented(parent, self.role2,
                  [("", "нет")] + [(r, ROLE_RU[r]) for r in VALID_ROLES]
                  ).pack(anchor="w", pady=(4, 0))
        self._hint(parent, "если тебя поставили на вторую роль (например, "
                           "саппорт) — считаем по её пулу")

        card = self._card(parent, top=12)
        hdr = tk.Frame(card, bg=PANEL)
        hdr.pack(fill="x")
        tk.Label(hdr, text="Пулы мейнов", bg=PANEL, fg=FG,
                 font=("Segoe UI", 10, "bold")).pack(side="left")
        self.pool_mode = tk.StringVar(value=self.config.pool_mode)
        Segmented(hdr, self.pool_mode,
                  [("per_role", "по ролям"), ("shared", "общий для всех")],
                  bg=PANEL, padx=8, pady=3, font=("Segoe UI", 8, "bold"),
                  command=lambda v: self._on_pool_mode()).pack(side="right")

        # сюда кладём либо вкладки ролей (per_role), либо пояснение shared
        self._pool_mode_box = tk.Frame(card, bg=PANEL)
        self._pool_mode_box.pack(fill="x", pady=(6, 0))
        self.pool_section = tk.Frame(self._pool_mode_box, bg=PANEL)
        self._hint(self.pool_section,
                   "У каждой роли свой набор мейнов: выбери роль и добавь её "
                   "чемпионов — саппорт не смешается с лесом.", bg=PANEL)
        self.pool_role = tk.StringVar(value=self.config.role)
        self._pool_tabs = Segmented(
            self.pool_section, self.pool_role,
            [(r, ROLE_RU[r]) for r in VALID_ROLES],
            bg=PANEL, padx=10, pady=4,
            text_fn=lambda r: f"{ROLE_RU[r]} · "
                              f"{len(self._pools_work.get(r, {})) or '—'}")
        self._pool_tabs.pack(anchor="w", pady=(6, 0))
        self.pool_role.trace_add("write", lambda *a: self._load_pool())
        self._shared_hint = self._hint(
            self._pool_mode_box,
            "Один и тот же набор мейнов на всех позициях — роль не важна.",
            bg=PANEL, top=2)

        row = tk.Frame(card, bg=PANEL)
        row.pack(fill="x", pady=(10, 0))
        self.pool_title_lbl = tk.Label(row, text="", bg=PANEL, fg=ACCENT,
                                       font=("Segoe UI", 9, "bold"))
        self.pool_title_lbl.pack(side="left")
        self.count_lbl = tk.Label(row, text="", bg=PANEL, fg=MUTED,
                                  font=("Segoe UI", 8, "bold"))
        self.count_lbl.pack(side="right")

        ed = tk.Frame(card, bg=PANEL)
        ed.pack(fill="x", pady=(6, 0))
        left = tk.Frame(ed, bg=PANEL)
        left.pack(side="left", fill="both", expand=True)
        self.search = tk.StringVar()
        self._search_trace = self.search.trace_add(
            "write", lambda *a: self._filter())
        ent = self._mk_entry(left, self.search)
        ent.pack_configure(fill="x", ipady=4)
        tk.Label(left, text="поиск по имени", bg=PANEL, fg=MUTED,
                 font=("Segoe UI", 7)).pack(anchor="w", pady=(2, 0))
        self.listbox = tk.Listbox(
            left, bg=FIELD, fg=FG, height=12, selectmode="extended",
            relief="flat", font=("Segoe UI", 9), highlightthickness=1,
            highlightbackground=LINE, highlightcolor=ACCENT,
            selectbackground=ACCENT, selectforeground="#0b0f18",
            activestyle="none", exportselection=False, bd=0)
        self.listbox.pack(fill="both", expand=True, pady=(4, 0))
        self.listbox.bind("<<ListboxSelect>>", self._on_select)
        self.listbox.bind("<Double-Button-1>",
                          lambda e: self._add(self._selection()))

        mid = tk.Frame(ed, bg=PANEL)
        mid.pack(side="left", fill="y", padx=8)
        self.btn_add = _flat_button(mid, "+ добавить",
                                    lambda: self._add(self._selection()),
                                    bg=PANEL, padx=8, pady=5,
                                    font=("Segoe UI", 8, "bold"))
        self.btn_add.pack(pady=(46, 4))
        self.btn_rm = _flat_button(mid, "− убрать", self._remove, bg=PANEL,
                                   padx=8, pady=5,
                                   font=("Segoe UI", 8, "bold"))
        self.btn_rm.pack()

        right = tk.Frame(ed, bg=PANEL, width=214)
        right.pack(side="left", fill="both")
        right.pack_propagate(False)
        self.chosen_title_lbl = tk.Label(
            right, text="Выбранные", bg=PANEL, fg=FG, anchor="w",
            font=("Segoe UI", 7, "bold"))
        self.chosen_title_lbl.pack(fill="x", pady=(0, 4))
        self.chosen = tk.Listbox(
            right, bg=FIELD, fg=TONE_HIGH, height=12, relief="flat",
            font=("Segoe UI", 9), highlightthickness=1,
            highlightbackground=LINE, selectbackground=ACCENT,
            selectforeground="#0b0f18", activestyle="none",
            exportselection=False, bd=0)
        self.chosen.pack(fill="both", expand=True)
        self.chosen.bind("<Double-Button-1>", self._remove_chosen_at)
        self.chosen.bind("<Delete>", lambda e: self._remove_chosen_sel())
        self.chosen.bind("<BackSpace>", lambda e: self._remove_chosen_sel())
        self._hint(card, "Двойной клик по чемпиону добавляет или убирает его. "
                         "Порядок не важен, до 12 мейнов на роль.",
                   bg=PANEL, top=8)

    # ---- вкладка «Аккаунты» ----
    def _tab_accounts(self, parent) -> None:
        self._head(parent, "Мои аккаунты (до 3)")
        self._hint(parent, "Личная история: мои предметы по чемпиону, руны и "
                           "с кем я сам проигрываю. Несколько аккаунтов "
                           "складываются вместе (мейн + смурфы). Клик по "
                           "статусу открывает профиль в браузере.")
        card = self._card(parent, top=12)
        grid = tk.Frame(card, bg=PANEL)
        grid.pack(fill="x")
        for ci, htxt in enumerate(("регион", "ник", "тег", "", "статус")):
            tk.Label(grid, text=htxt, bg=PANEL, fg=MUTED,
                     font=("Segoe UI", 7, "bold")).grid(
                         row=0, column=ci, sticky="w", padx=(0, 8),
                         pady=(0, 4))
        region_pairs = list(ugg.REGIONS)
        regs = [reg for reg, _ in region_pairs]
        reg_labels = {}
        for code, desc in region_pairs:
            if "(" in str(desc) and str(desc).endswith(")"):
                reg_labels[code] = str(desc).rsplit("(", 1)[-1][:-1]
            else:
                reg_labels[code] = code.upper()
        for ri in range(3):
            rw = ri + 1
            region = RegionPicker(grid, regs, regs[0], labels=reg_labels)
            region.grid(row=rw, column=0, sticky="w", padx=(0, 8), pady=3)
            name = self._mk_entry(grid, width=24)
            name.grid(row=rw, column=1, sticky="w", padx=(0, 8), pady=3,
                      ipady=3)
            tag = self._mk_entry(grid, width=10)
            tag.grid(row=rw, column=2, sticky="w", padx=(0, 8), pady=3,
                     ipady=3)
            chk = tk.Label(grid, text="✓ проверить", bg=PANEL_2, fg=ACCENT,
                           cursor="hand2", font=("Segoe UI", 8, "bold"),
                           padx=8, pady=3)
            chk.grid(row=rw, column=3, sticky="w", padx=(0, 8), pady=3)
            status = tk.Label(grid, text="не проверен", bg=PANEL, fg=MUTED,
                              font=("Segoe UI", 8), cursor="hand2",
                              anchor="w")
            status.grid(row=rw, column=4, sticky="w", pady=3)
            chk.bind("<Button-1>", lambda e, r=region, n=name, t=tag,
                                          c=chk: self._check_account(r, n, t,
                                                                     c))
            status.bind("<Button-1>", lambda e, r=region, n=name,
                                             t=tag: self._open_profile(r, n, t))
            name.bind("<Return>", lambda e, r=region, n=name, t=tag,
                                       c=chk: self._check_account(r, n, t, c))
            self._acc_rows.append({"region": region, "name": name,
                                   "tag": tag, "status": status,
                                   "mark": chk, "ok": False, "url": ""})
        for acc, row in zip(self.config.accounts, self._acc_rows):
            if acc["region"] in regs:
                row["region"].current(regs.index(acc["region"]))
            row["name"].insert(0, acc["name"])
            row["tag"].insert(0, acc["tag"])
            row["ok"] = True
            row["status"].configure(text="сохранён", fg=MUTED)
        self._hint(card, "«✓ проверить» ищет профиль на u.gg и проверяет "
                         "ник+тег; статус «сохранён» — аккаунт уже в конфиге.",
                   bg=PANEL, top=10)

    def _check_account(self, region_w, name_w, tag_w, mark) -> None:
        """Проверка «профиль существует» (в фоне, чтобы UI не встал)."""
        region = region_w.get().strip()
        name = name_w.get().strip()
        tag = tag_w.get().strip()
        if not (region and name and tag):
            self._status_for(mark).configure(text="заполни все поля",
                                             fg=TONE_LOW)
            return
        self._status_for(mark).configure(text="проверяю…", fg=MUTED)

        def work():
            res = ugg.check_profile(region, name, tag)
            self.top.after(0, lambda: self._check_done(res, mark))

        threading.Thread(target=work, daemon=True).start()

    def _check_done(self, res: dict, mark) -> None:
        lbl = self._status_for(mark)
        if res.get("ok"):
            prof = res.get("profile") or {}
            tier = f"{prof.get('tier') or ''} {prof.get('rank') or ''}".strip()
            wr = ""
            if prof.get("wins") is not None and prof.get("losses") is not None:
                wr = f" · {prof['wins']}/{prof['losses']}"
            lbl.configure(text="✓ профиль найден"
                               + (f" · {tier}" if tier else "") + wr,
                          fg=TONE_OK)
            for row in self._acc_rows:
                if row["mark"] is mark:
                    row["ok"] = True
        else:
            lbl.configure(text=f"✗ {res.get('error', 'ошибка')}", fg=TONE_LOW)

    def _open_profile(self, region_w, name_w, tag_w) -> None:
        region = region_w.get().strip()
        name = name_w.get().strip()
        tag = tag_w.get().strip()
        if not (region and name and tag):
            return
        webbrowser.open(ugg.profile_url(region, name, tag))

    def _status_for(self, mark):
        for row in self._acc_rows:
            if row["mark"] is mark:
                return row["status"]
        return tk.Label()

    # ---- вкладка «Интерфейс» ----
    def _tab_ui(self, parent) -> None:
        self._head(parent, "Хоткей")
        self.hotkey = tk.StringVar(value=self.config.hotkey)
        self._mk_entry(parent, self.hotkey, width=12,
                       font=("Consolas", 11)).pack(anchor="w", pady=(4, 0),
                                                   ipady=4)
        self._hint(parent, "например F8, F9, Ctrl+F8 — смена применяется "
                           "сразу после сохранения")

        self._head(parent, "Прозрачность окна", top=12)
        self.opacity = tk.DoubleVar(
            value=float(self.config.window.get("opacity", 0.94)))
        orow = tk.Frame(parent, bg=BG)
        orow.pack(fill="x", pady=(4, 0))
        scale = tk.Scale(
            orow, from_=0.5, to=1.0, resolution=0.02, orient="horizontal",
            variable=self.opacity, bg=BG, fg=FG, troughcolor=PANEL_2,
            activebackground=ACCENT, highlightthickness=0, bd=0,
            sliderrelief="flat", showvalue=False, length=320)
        scale.pack(side="left")
        self.opacity_lbl = tk.Label(orow, text="", bg=BG, fg=ACCENT,
                                    font=("Segoe UI", 9, "bold"), width=5)
        self.opacity_lbl.pack(side="left", padx=(10, 0))
        self.opacity.trace_add(
            "write", lambda *a: self._update_opacity_label())

        self._head(parent, "Предметы", top=12)
        items = self.config.items
        self.item_enabled = tk.BooleanVar(
            value=bool(items.get("enabled", True)))
        self.item_boots = tk.BooleanVar(
            value=bool(items.get("show_boots", True)))
        self.item_count = tk.IntVar(
            value=int(items.get("show_count", 3) or 3))
        FlatCheck(parent, "показывать блок предметов", self.item_enabled
                  ).pack(anchor="w", pady=(6, 2))
        FlatCheck(parent, "показывать обувь", self.item_boots
                  ).pack(anchor="w", pady=(0, 6))
        crow = tk.Frame(parent, bg=BG)
        crow.pack(anchor="w")
        tk.Label(crow, text="сколько предметов:", bg=BG, fg=MUTED,
                 font=("Segoe UI", 9)).pack(side="left")
        Segmented(crow, self.item_count, [(2, "2"), (3, "3")],
                  padx=10, pady=3).pack(side="left", padx=(8, 0))
        self._hint(parent, "мета OP.GG + твоя личная история + линия "
                           "lolalytics. У «моих» предметов под процентом "
                           "мелко число моих игр.", top=8)

    def _update_opacity_label(self) -> None:
        try:
            self.opacity_lbl.configure(
                text=f"{round(float(self.opacity.get()) * 100)}%")
        except Exception:                              # noqa: BLE001
            pass

    # ---- вкладка «Источники и сеть» ----
    def _tab_network(self, parent) -> None:
        self._head(parent, "Источники данных")
        self._hint(parent, "Чем меньше источников, тем быстрее синк; лишнее "
                           "выключается галочкой.")
        card = self._card(parent, top=8)
        for text, key in SOURCES:
            var = tk.BooleanVar(value=self.config.source_on(key))
            self._source_vars[key] = var
            FlatCheck(card, text, var).pack(anchor="w", pady=3)

        self._head(parent, "Прокси / VPN", top=12)
        self._hint(parent, "Часть сайтов открывается только через VPN. "
                           "Формат: http://127.0.0.1:10808 (порт бывает "
                           "10809). Пусто = прямое соединение.")
        self.proxy = tk.StringVar(value=self.config.proxy)
        row = tk.Frame(parent, bg=BG)
        row.pack(fill="x", pady=(6, 0))
        proxy_e = self._mk_entry(row, self.proxy, font=("Consolas", 9))
        proxy_e.pack(side="left", fill="x", expand=True, ipady=4)
        btn = _flat_button(row, "Проверить", self._check_sources,
                           kind="ghost", padx=10, pady=4)
        btn.pack(side="left", padx=(8, 0))
        self.proxy_lbl = tk.Label(parent, text="", bg=BG, fg=MUTED,
                                  font=("Segoe UI", 8), anchor="w",
                                  justify="left", wraplength=CONTENT_W)
        self.proxy_lbl.pack(fill="x", pady=(6, 0))

    def _check_sources(self) -> None:
        """Проверяем доступность источников напрямую и через прокси."""
        from . import net

        self.proxy_lbl.configure(text="проверяю источники…", fg=MUTED)
        proxy_addr = self.proxy.get().strip()

        def work():
            urls = {
                "op.gg": "https://op.gg/lol/champions/shen/counters/support",
                "lolalytics": "https://lolalytics.com/lol/shen/build/",
                "u.gg": "https://u.gg/lol/profile/euw1/Modesthate-euw",
            }
            results: dict[str, tuple[bool, bool]] = {}
            for label, url in urls.items():
                direct = self._probe(url, "")
                via = (self._probe(url, proxy_addr)
                       if proxy_addr else direct)
                results[label] = (direct, via)
            net.set_proxy(proxy_addr)
            self.top.after(0, lambda: self._show_probe(results))

        threading.Thread(target=work, daemon=True).start()

    @staticmethod
    def _probe(url: str, proxy_addr: str) -> bool:
        from . import net

        old = net.proxy()
        try:
            net.set_proxy(proxy_addr)
            net.get_html(url, timeout=8, retries=0)
            return True
        except Exception:                              # noqa: BLE001
            return False
        finally:
            net.set_proxy(old)

    def _show_probe(self, results: dict) -> None:
        lines = []
        need_vpn = []
        for label, (direct, via) in results.items():
            if direct:
                state = "работает напрямую"
            elif via:
                state = "только через VPN"
                need_vpn.append(label)
            else:
                state = "недоступен"
            lines.append(f"{label}: {state}")
        txt = " · ".join(lines)
        if need_vpn and not self.proxy.get().strip():
            txt += ("\n…для части источников нужен VPN — вставь адрес "
                    "прокси и нажми «Проверить» ещё раз")
        self.proxy_lbl.configure(
            text=txt,
            fg=MUTED if all(d or v for d, v in results.values())
            else TONE_LOW)

    # ---- вкладка «Клиент» ----
    def _tab_client(self, parent) -> None:
        from . import lcu

        self._head(parent, "Папка с игрой (где LeagueClient.exe)")
        self._hint(parent, "Пусто = искать автоматически: у запущенного "
                           "клиента путь берётся из процесса, иначе — "
                           "перебор дисков. Ручной путь сохраняется в "
                           "data\\lol_path.txt.")
        card = self._card(parent, top=10)
        self.league_path = tk.StringVar(
            value=str(lcu.detect_league_path() or ""))
        row = tk.Frame(card, bg=PANEL)
        row.pack(fill="x")
        league_e = self._mk_entry(row, self.league_path,
                                   font=("Consolas", 9))
        league_e.pack(side="left", fill="x", expand=True, ipady=4)

        def browse():
            d = filedialog.askdirectory(
                title="Выбери папку с League of Legends",
                initialdir=self.league_path.get() or None,
                mustexist=True, parent=self.top)
            if d:
                self.league_path.set(d)
                self._client_status()

        def autodetect():
            self.league_path.set("")
            self.league_path.set(str(lcu.detect_league_path(force=True) or ""))
            self._client_status()

        for txt, cmd in (("Обзор…", browse), ("Найти сам", autodetect)):
            b = _flat_button(row, txt, cmd, bg=PANEL, padx=9, pady=4)
            b.pack(side="left", padx=(6, 0))
        self.client_lbl = tk.Label(card, text="", bg=PANEL, fg=MUTED,
                                   font=("Segoe UI", 8), anchor="w",
                                   justify="left", wraplength=CONTENT_W - 24)
        self.client_lbl.pack(fill="x", pady=(8, 0))
        self._client_status()

    def _client_status(self) -> None:
        raw = self.league_path.get().strip()
        if not raw:
            self.client_lbl.configure(
                text="путь не задан: клиент ищется автоматически при "
                     "запущенном League, иначе раз в минуту перебором дисков",
                fg=MUTED)
            return
        ok = (Path(raw) / "Lockfile").is_file()
        self.client_lbl.configure(
            text=("✓ найден Lockfile" if ok else
                  "✗ в этой папке нет Lockfile — проверь путь"),
            fg=TONE_OK if ok else TONE_LOW)

    # ---------------- данные и пулы ----------------
    def _load(self) -> None:
        self.role.set(self.config.role)
        self.pool_role.set(self.config.role)
        self.role2.set(self.config.role2)
        self.pool_mode.set(self.config.pool_mode)
        self.hotkey.set(self.config.hotkey)
        self.opacity.set(float(self.config.window.get("opacity", 0.94)))
        self._on_pool_mode()
        self._load_pool()
        self._filter()
        self._update_opacity_label()

    def _on_pool_mode(self, *_a) -> None:
        shared = self.pool_mode.get() == "shared"
        self.pool_section.pack_forget()
        self._shared_hint.pack_forget()
        if shared:
            self._shared_hint.pack(anchor="w", fill="x", pady=(2, 0))
        else:
            self.pool_section.pack(fill="x")
        self.search.set("")
        self._refresh_chosen()
        self._filter()

    def _load_pool(self) -> None:
        """Перерисовать выбранный пул (черновик роли не сбрасывается)."""
        if not hasattr(self, "listbox"):
            return
        try:
            self.search.set("")
        except Exception:                              # noqa: BLE001
            pass
        self._refresh_chosen()
        self._filter()

    def _filter(self) -> None:
        if not hasattr(self, "listbox"):
            return
        q = self.search.get().strip().lower()
        sel = self.selected
        self._current = []
        self.listbox.delete(0, "end")
        for c in sorted(self.champs.values(), key=lambda c: c.name.lower()):
            if q and q not in c.name.lower():
                continue
            self._current.append(c.cid)
            picked = c.cid in sel
            self.listbox.insert("end",
                                ("✓ " if picked else "    ") + c.name)
            self.listbox.itemconfig("end",
                                    foreground=TONE_HIGH if picked else FG)

    def _selection(self) -> list[int]:
        return [self._current[i] for i in self.listbox.curselection()]

    def _on_select(self, _evt=None) -> None:
        if not hasattr(self, "btn_add"):
            return
        full = len(self.selected) >= MAX_POOL
        self.btn_add.configure(fg=TONE_LOW if full else
                               (ACCENT if self.listbox.curselection()
                                else FG))

    def _add(self, cids: list[int]) -> None:
        sel = self.selected
        for cid in cids:
            if len(sel) >= MAX_POOL:
                break
            if cid in self.champs and cid not in sel:
                sel[cid] = self.champs[cid].name
        self._refresh_chosen()
        self._filter()

    def _remove(self) -> None:
        sel = self.selected
        for cid in self._selection():
            sel.pop(cid, None)
        self._refresh_chosen()
        self._filter()

    def _remove_chosen_at(self, event) -> None:
        try:
            idx = self.chosen.nearest(event.y)
        except Exception:                              # noqa: BLE001
            return
        items = list(self.selected.keys())
        if 0 <= idx < len(items):
            self.selected.pop(items[idx], None)
            self._refresh_chosen()
            self._filter()

    def _remove_chosen_sel(self) -> None:
        items = list(self.selected.keys())
        for idx in sorted(self.chosen.curselection(), reverse=True):
            if 0 <= idx < len(items):
                self.selected.pop(items[idx], None)
        self._refresh_chosen()
        self._filter()

    def _refresh_chosen(self) -> None:
        if not hasattr(self, "chosen"):
            return
        shared = (self.pool_mode.get() == "shared")
        role = self.pool_role.get() or self.config.role
        sel = self.selected
        self.chosen.delete(0, "end")
        for name in sel.values():
            self.chosen.insert("end", name)
        n = len(sel)
        if shared:
            self.pool_title_lbl.configure(text="Общий пул для всех ролей")
        else:
            self.pool_title_lbl.configure(
                text=f"Пул «{ROLE_RU.get(role, role)}»")
        warn = "" if n >= 1 else "  ·  выбери хотя бы одного мейна"
        self.count_lbl.configure(
            text=f"выбрано {n}/{MAX_POOL}{warn}",
            fg=TONE_LOW if n == 0 else MUTED)
        self.chosen_title_lbl.configure(text=f"Выбранные ({n})")
        try:
            self._pool_tabs.refresh()
        except Exception:                              # noqa: BLE001
            pass
        self._on_select()

    # ---------------- сохранение ----------------
    def _save(self) -> None:
        if not self.selected:
            from tkinter import messagebox
            messagebox.showwarning(
                "Нет мейнов",
                "Выбери хотя бы одного мейна, иначе считать будет нечего.",
                parent=self.top)
            return

        # путь к игре сохраняем отдельным файлом: пустой = искать самим
        from . import lcu
        raw = self.league_path.get().strip()
        try:
            lcu.set_league_path(raw or None)
        except lcu.LcuUnavailable as e:
            from tkinter import messagebox
            if not messagebox.askyesno(
                    "Путь не сохранён",
                    f"{e}\n\nВсё равно сохранить остальные настройки?",
                    parent=self.top):
                return

        cfg = self.config
        if self.pool_mode.get() == "shared":
            cfg.set_shared_pool(list(self.selected.values()))
        else:
            # сохраняем пулы ВСЕХ ролей из черновиков: правки в разных
            # вкладках ролей не теряются
            pools = {r: list(d.values())
                     for r, d in self._pools_work.items() if d}
            cfg.set_pools(pools)
        cfg.data["role"] = self.role.get()
        cfg.data["role2"] = self.role2.get()
        cfg.data["pool_mode"] = self.pool_mode.get()
        cfg.data["hotkey"] = self.hotkey.get().strip() or "F8"
        cfg.data["items"] = {
            "enabled": bool(self.item_enabled.get()),
            "show_boots": bool(self.item_boots.get()),
            "show_count": max(1, min(5, int(self.item_count.get() or 3))),
        }
        cfg.window["opacity"] = round(float(self.opacity.get()), 2)
        accounts = []
        for row in self._acc_rows:
            reg = row["region"].get().strip()
            nm = row["name"].get().strip()
            tg = row["tag"].get().strip()
            if reg and nm and tg:
                accounts.append({"region": reg, "name": nm, "tag": tg})
        cfg.set_accounts(accounts)
        cfg.data["sources"] = {k: bool(v.get())
                               for k, v in self._source_vars.items()}
        cfg.proxy = self.proxy.get().strip()
        cfg.save()
        self.top.destroy()
        if self.on_save:
            self.on_save()
