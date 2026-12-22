"""Оверлей с тир-листом: иконки чемпионов и оценка винрейта под ними.

Требование, из которого исходит компоновка: вертикальный список от лучшего
мейна к худшему, винрейт под иконкой каждого. Поэтому строка это:

    [цветная полоса] [иконка 40x40] [имя + пояснение] [WR%]

Иконки тянутся с ddragon (120x120) и уменьшаются на subsample(3,3) —
это позволяет обойтись без Pillow, чтобы не тянуть зависимость в .exe.
"""
from __future__ import annotations

import json
import queue
import logging
import os
import threading
import tkinter as tk
import tkinter.font as tkfont
import urllib.request
from pathlib import Path
from tkinter import ttk

from .champions import UA
from .settings import DEFAULT_ICONS
from .version import APP_NAME, VERSION

log = logging.getLogger(__name__)

BG = "#12151c"
FG = "#e8ecf4"
MUTED = "#8b95a8"
ACCENT = "#4a9eff"

# Цветовые границы по оценке
TONE_HIGH = "#3ddc84"
TONE_MID = "#f0c040"
TONE_LOW = "#f0603a"
TONE_NONE = "#4a5262"


ICON_PX = 40
ICON_BOX_H = 66          # иконка 40 + процент под ней + зазор

# Ширина заголовка = ширина окна минус поля рамки и место под ⚙ ×.
# Без этого переноса длинная строка («роль · враги · твой ход · 29с») растягивала
# окно вчетверо шире списка чемпионов, а при уведомлении — почти на пол-экрана.
HEADER_CHROME = 58


def clamp_rect(x: int, y: int, w: int, h: int,
               vx: int, vy: int, vw: int, vh: int) -> tuple[int, int]:
    """Позиция окна: целиком за рабочим столом — в правый верх, иначе как было.

    Сохранённые координаты живут дольше железа: сняли второй монитор,
    поменяли разрешение — и оверлей «показан» уже за краем экрана, где его
    не видно и не поймать. Любая рамка пересечения с десктопом законна;
    полностью за пределами — ставим окно в правый верх рабочего стола.
    """
    if (x + w < vx or x > vx + vw - 1 or
            y + h < vy or y > vy + vh - 1):
        return vx + vw - w - 30, vy + vh // 3
    return x, y


def _tone(wr: float | None) -> str:
    if wr is None:
        return TONE_NONE
    if wr >= 52:
        return TONE_HIGH
    if wr >= 48:
        return TONE_MID
    return TONE_LOW


def _igr_word(n) -> str:
    """«1 игра / 2 игры / 5 игр» — для подписей «профиль (N игр)»."""
    try:
        n = abs(int(n))
    except (TypeError, ValueError):
        n = 0
    if n % 10 == 1 and n % 100 != 11:
        return "игра"
    if 2 <= n % 10 <= 4 and not (12 <= n % 100 <= 14):
        return "игры"
    return "игр"


def model_viewer_path() -> Path:
    """Путь к встроенной проверке кадров чемпионов (лежит в папке программы)."""
    from .settings import APP_DIR
    return Path(APP_DIR) / "models" / "ingame" / "preview.html"


def open_model_viewer() -> bool:
    """Открыть preview.html в браузере: эталон + кадр, отметка неверных,
    список ключей для правок. False — если файла нет рядом с программой."""
    path = model_viewer_path()
    if not path.is_file():
        return False
    try:
        import webbrowser
        webbrowser.open(path.resolve().as_uri())
        return True
    except Exception:                                  # noqa: BLE001
        return False


class IconCache:
    """Иконки на диске + в памяти.

    Скачивание — ТОЛЬКО в фоновом потоке: если иконки нет на диске,
    photo() сразу возвращает None и ставит загрузку в очередь. Раньше
    urlopen(..., timeout=12) вызывался прямо в Tk-потоке при отрисовке,
    и окно намертво замирало, пока тянулись иконки предметов.
    """

    def __init__(self, folder: Path = DEFAULT_ICONS, on_loaded=None):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        self._photo: dict[int, tk.PhotoImage] = {}
        self.on_loaded = on_loaded
        self._q: queue.Queue = queue.Queue()
        self._pending: set = set()
        self._lock = threading.Lock()
        self._worker: threading.Thread | None = None

    def _path(self, cid: int) -> Path:
        return self.folder / f"{cid}.png"

    def _ensure_worker(self) -> None:
        if self._worker is None or not self._worker.is_alive():
            self._worker = threading.Thread(target=self._download_loop,
                                            daemon=True)
            self._worker.start()

    def _download_loop(self) -> None:
        while True:
            cid, url = self._q.get()
            try:
                req = urllib.request.Request(url, headers={"User-Agent": UA})
                with urllib.request.urlopen(req, timeout=6) as r:
                    data = r.read()
                if data:
                    self._path(cid).write_bytes(data)
                    cb = self.on_loaded
                    if cb is not None:
                        cb()
            except Exception:                   # noqa: BLE001
                pass
            finally:
                with self._lock:
                    self._pending.discard(cid)
                self._q.task_done()

    def ensure_async(self, cid: int, url: str) -> None:
        """Поставить иконку в очередь загрузки (не блокирует UI)."""
        if not url:
            return
        with self._lock:
            if cid in self._pending:
                return
            self._pending.add(cid)
        self._ensure_worker()
        self._q.put((cid, url))

    def photo(self, cid: int, url: str, size: int = 40) -> tk.PhotoImage | None:
        if cid in self._photo:
            return self._photo[cid]
        path = self._path(cid)
        if not path.is_file() or path.stat().st_size == 0:
            self.ensure_async(cid, url)
            return None
        try:
            img = tk.PhotoImage(file=str(path))
        except Exception:                       # noqa: BLE001
            return None
        w = img.width()
        factor = max(1, round(w / size))
        if factor > 1:
            img = img.subsample(factor, factor)
        self._photo[cid] = img
        return img


class DraftOverlay:
    def __init__(self, config, on_refresh=None, on_settings=None,
                 on_quit=None):
        self.config = config
        self.on_refresh = on_refresh
        self.on_settings = on_settings
        self.on_quit = on_quit
        # вызывается, если окно снесли мимо quit_app: владелец освободит хоткей
        self.on_gone = None
        self.icons = IconCache(on_loaded=self._icon_ready)
        self.queue: queue.Queue = queue.Queue()
        self.visible = True
        # окно снесено: после этого любое касание Tk из чужого потока
        # (хоткей, фоновый синк) роняет интерпретатор
        self.dead = False
        self._pump_after = None
        # всплывающая подсказка к иконкам предметов (имя + клик = копировать)
        self._tip = None
        self._tip_name = None
        self._tip_hint = None
        self._tip_after = None
        self._tip_hide_after = None
        self._tip_widget = None
        self._tip_item = None

        win = config.window
        self.root = tk.Tk()
        # Заголовок окна ищет второй экземпляр, чтобы поднять это окно
        # вместо молчаливого отказа запуститься.
        self.root.title(f"{APP_NAME} {VERSION}")
        self.root.configure(bg=BG)
        self.root.attributes("-topmost", bool(config.show.get("always_on_top", True)))
        try:
            self.root.attributes("-alpha", float(win.get("opacity", 0.94)))
        except Exception:
            pass
        # overrideredirect убирает заголовок и кнопку из таскбара, поэтому
        # закрытие обязано быть собственным: кнопка ×, меню по ПКМ, Q.
        self.root.overrideredirect(True)
        self._set_noactivate()

        top = tk.Frame(self.root, bg=BG)
        self.top = top
        top.pack(fill="x", padx=(10, 4), pady=(6, 0))

        self.header = tk.Label(top, text="", bg=BG, fg=MUTED,
                               anchor="w", font=("Segoe UI", 9),
                               justify="left", wraplength=self._wrap())
        self.header.pack(side="left", fill="x", expand=True)

        mk_btn = lambda txt, cmd, fg: tk.Label(   # noqa: E731
            top, text=txt, bg=BG, fg=fg, font=("Segoe UI", 11),
            cursor="hand2", padx=4)
        self.portable = False
        self.btn_settings = mk_btn("⚙", self.open_settings, MUTED)
        self.btn_close = mk_btn("×", self.quit, TONE_LOW)
        # Регулировка прозрачности прямо в корешке: − / + (и колесо мыши).
        self.btn_op_plus = mk_btn("+", None, MUTED)
        self.btn_op_minus = mk_btn("−", None, MUTED)
        # Портативный режим (в игре): узкая колонка только с синергией,
        # двумя лучшими WR союзников и иконками хитбоксов врагов.
        self.btn_portable = mk_btn("◱", None, MUTED)
        self._layout_header_buttons(False)
        for b in (self.btn_settings, self.btn_close, self.btn_op_plus,
                  self.btn_op_minus, self.btn_portable):
            base = TONE_LOW if b is self.btn_close else MUTED
            b._base = base
            b.bind("<Enter>", lambda e, w=b: w.configure(fg="#e8ecf4"))
            b.bind("<Leave>", lambda e, w=b: w.configure(fg=w._base))
            # клик по кнопке не должен ещё и тянуть окно: ButtonPress
            # отдаём "break" (прерывает перетаскивание оверлея), а команду
            # вешаем на отпускание — ButtonPress и Button-1 это одно событие.
            b.bind("<ButtonPress-1>", lambda e: "break")
        self.btn_settings.bind("<ButtonRelease-1>",
                               lambda e: self.open_settings())
        self.btn_close.bind("<ButtonRelease-1>", lambda e: self.quit())
        self.btn_op_plus.bind("<ButtonRelease-1>",
                              lambda e: self.step_opacity(0.05))
        self.btn_op_minus.bind("<ButtonRelease-1>",
                               lambda e: self.step_opacity(-0.05))
        self.btn_portable.bind("<ButtonRelease-1>",
                               lambda e: self.toggle_portable())

        self.body = tk.Frame(self.root, bg=BG)
        self.body.pack(fill="both", expand=True, padx=10, pady=(0, 8))

        # Тянем окно ТОЛЬКО за корешок (шапку), а не за всё тело: клики по
        # контенту больше не двигают окно.
        for w in (self.top, self.header):
            w.bind("<ButtonPress-1>", self._drag)
            w.bind("<B1-Motion>", self._drag_move)
            w.bind("<ButtonRelease-1>", self._drag_end)
            w.bind("<MouseWheel>", self._wheel_opacity)
        self.root.bind("<Escape>", lambda e: self.hide())
        self.root.bind("<space>", lambda e: self.refresh())
        self.root.bind("<q>", lambda e: self.quit())
        self.root.bind("<Button-3>", self._popup_menu)
        self._menu = tk.Menu(self.root, tearoff=0)
        self._menu.add_command(label="Обновить  (F8)",
                               command=lambda: self.refresh())
        self._menu.add_command(label="Настройки…  (⚙)",
                               command=self.open_settings)
        self._menu.add_command(label="Проверить модельки чемпионов…",
                               command=self.open_model_viewer)
        self._menu.add_command(label="Портативный режим  (◱)",
                               command=self.toggle_portable)
        self._menu.add_separator()
        self._menu.add_command(label="Скрыть  (Esc)",
                               command=lambda: self.hide())
        self._menu.add_command(label="Выход  (Q)", command=self.quit)
        self.root.protocol("WM_DELETE_WINDOW", self.quit)

        x, y = win.get("x"), win.get("y")
        w, h = int(win.get("width", 300)), int(win.get("height", 96))
        if x is None or y is None:
            vx, vy, vw, vh = self._desktop()
            x = vx + vw - w - 30
            y = vy + vh // 3
        # Позиция из конфига могла остаться от снятого монитора или старого
        # разрешения: окно показано, но за пределами экрана — и «показать
        # оверлей» из трея не помогает (оно и так «видно»). Возвращаем на стол.
        x, y = clamp_rect(int(x), int(y), w, h, *self._desktop())
        self.root.geometry(f"+{x}+{y}")
        self._drag_offset = (0, 0)
        self._drag_origin = (0, 0)
        self._moved = False
        self._forced_w = False
        self.root.after(60, self._pump)
        self.root.bind("<Destroy>", self._on_destroy, add="+")

    # ---------------- ширина ----------------
    def _wrap(self) -> int:
        """Ширина переноса текста: окно минус рамка и кнопки справа."""
        try:
            base = int(self.config.window.get("width", 300))
        except (TypeError, ValueError):
            base = 300
        return max(200, base - HEADER_CHROME)

    def _fit_width(self, force: bool = False) -> None:
        """Накрываем упрямый текст: шире половины экрана окно не растянем.

        Перенос в заголовке обычно достаточно, но если строка не влезает
        даже в две строки (или попался очень длинный ник), окно всё равно
        ушло бы вбок — тогда задаём ширину руками. force=True — сжать/растянуть
        окно ровно под содержимое (переключение портативного режима).
        """
        if self.dead:
            return
        # Во время перетаскивания не двигаем/не пересчитываем геометрию:
        # иначе перерисовка от фонового синка дёргает окно назад.
        if getattr(self, "_dragging", False):
            return
        try:
            self.root.update_idletasks()
            need_w = self.root.winfo_reqwidth()
            need_h = self.root.winfo_reqheight()
        except Exception:                   # noqa: BLE001
            return
        limit = max(240, min(self.root.winfo_screenwidth() // 2,
                             self._wrap() + HEADER_CHROME))
        x, y = self.root.winfo_x(), self.root.winfo_y()

        # Ширину прижимаем только когда текст не влезает, а высоту задаём
        # по содержимому КАЖДЫЙ раз. Раньше высота выставлялась один раз, при
        # первой переполненной строке, и дальше не обновлялась: блоки
        # (доска ролей, баны, билд, список мейнов) добавлялись поверх, а
        # окно оставалось прежней высоты — строки накладывались друг на
        # друга и обрезались нижним краем.
        self._forced_w = need_w > limit
        if self._forced_w:
            w = limit
        elif force:
            w = max(1, need_w)
        else:
            # winfo_width() у несопоставленного окна равен 1 — взять его
            # значит схлопнуть оверлей в один пиксель. Тогда отдаём
            # естественную ширину содержимого.
            cur_w = self.root.winfo_width()
            w = cur_w if cur_w > 1 else need_w
        max_h = self.root.winfo_screenheight() - 60
        h = max(1, min(need_h, max_h))
        cur_h = self.root.winfo_height()
        if w != self.root.winfo_width() or (cur_h > 1 and h != cur_h):
            self.root.geometry(f"{w}x{h}+{x}+{y}")

    # ---------------- портативный режим (в игре) ----------------
    def _layout_header_buttons(self, compact: bool = False) -> None:
        """Порядок кнопок в корешке. В портативном режиме остаются только
        «портативный» и ×; настройки и +/− прячутся."""
        btns = (self.btn_settings, self.btn_close, self.btn_op_plus,
                self.btn_op_minus, self.btn_portable)
        for b in btns:
            try:
                b.pack_forget()
            except Exception:                          # noqa: BLE001
                pass
        if compact:
            self.btn_close.pack(side="right", padx=(0, 0))
            self.btn_portable.pack(side="right", padx=(2, 0))
        else:
            self.btn_settings.pack(side="right")
            self.btn_close.pack(side="right", padx=(4, 0))
            self.btn_op_plus.pack(side="right", padx=(2, 0))
            self.btn_op_minus.pack(side="right")
            self.btn_portable.pack(side="right", padx=(0, 2))
        try:
            col = ACCENT if self.portable else MUTED
            self.btn_portable.configure(fg=col)
            self.btn_portable._base = col
        except Exception:                              # noqa: BLE001
            pass

    def _apply_portable_chrome(self, active: bool) -> None:
        """Кнопки/поля окна под портативный вид (только для скаута в игре)."""
        self._layout_header_buttons(bool(active))
        try:
            if active:
                self.top.pack_configure(padx=(4, 2), pady=(2, 0))
                self.body.pack_configure(padx=2, pady=(0, 2))
            else:
                self.top.pack_configure(padx=(10, 4), pady=(6, 0))
                self.body.pack_configure(padx=10, pady=(0, 8))
        except Exception:                              # noqa: BLE001
            pass

    def _rerender_last(self) -> None:
        payload = getattr(self, "_last_payload", None)
        if payload:
            try:
                self._render(*payload)
            except Exception:                          # noqa: BLE001
                log.exception("rerender after toggle failed")

    def toggle_portable(self) -> None:
        """Кнопка ◱ / ПКМ → «Портативный режим»: свернуть оверлей в колонку."""
        self.portable = not self.portable
        self._rerender_last()
        try:
            self._fit_width(force=True)
        except Exception:                              # noqa: BLE001
            pass

    def _popup_menu(self, event):
        try:
            self._menu.tk_popup(event.x_root, event.y_root)
        finally:
            self._menu.grab_release()

    def open_settings(self):
        if self.on_settings:
            self.on_settings()

    def open_model_viewer(self) -> None:
        """ПКМ → «Проверить модельки чемпионов…»: открывает preview.html из
        папки программы (эталоны + кадры, клик помечает неверные)."""
        if open_model_viewer():
            return
        try:
            from tkinter import messagebox
            messagebox.showinfo(
                "Модельки чемпионов",
                "Не найден файл data/models/ingame/preview.html рядом с "
                "программой.\nОн лежит в репозитории проекта.")
        except Exception:                              # noqa: BLE001
            log.warning("preview.html не найден: %s", model_viewer_path())

    def quit(self):
        # on_quit сам может снова позвать quit — не пускаем по кругу
        if getattr(self, "_quitting", False):
            return
        self._quitting = True
        if self.on_quit:
            self.on_quit()
        else:
            self.root.destroy()

    def _on_destroy(self, event):
        if event.widget is not self.root:
            return
        self.dead = True
        if self._pump_after is not None:
            try:
                self.root.after_cancel(self._pump_after)
            except Exception:                   # noqa: BLE001
                pass
            self._pump_after = None
        if self._moved:
            self._remember_pos()
        # окно снесли не через quit_app — сообщаем владельцу, чтобы он
        # освободил хоткей, иначе он останется висеть в системе
        if self.on_gone:
            try:
                self.on_gone()
            except Exception:                   # noqa: BLE001
                log.debug("on_gone failed")

    # ---------------- перетаскивание ----------------
    def _icon_ready(self) -> None:
        """Фоновая загрузка иконки завершилась — просим Tk перерисовать."""
        if self.dead:
            return
        try:
            self.queue.put(("icons_ready", [], "", None, None))
        except Exception:                       # noqa: BLE001
            pass

    def _wheel_opacity(self, event):
        """Колесо мыши над корешком — плавная регулировка прозрачности."""
        self.step_opacity(0.05 if getattr(event, "delta", 0) > 0 else -0.05)
        return "break"

    def step_opacity(self, delta: float) -> None:
        """Изменить прозрачность окна (0.30..1.00) и запомнить в конфиге."""
        try:
            cur = float(self.root.attributes("-alpha"))
        except Exception:                       # noqa: BLE001
            cur = float(self.config.window.get("opacity", 0.94))
        val = round(max(0.30, min(1.00, cur + float(delta))), 2)
        try:
            self.root.attributes("-alpha", val)
        except Exception:                       # noqa: BLE001
            return
        self.config.window["opacity"] = val
        try:
            self.config.save()
        except Exception:                       # noqa: BLE001
            pass

    def _drag(self, event):
        # Запоминаем смещение курсора внутри окна: при движении не дёргаем
        # winfo_x()/winfo_y() (они медленные и дают дрожание).
        self._drag_offset = (event.x_root - self.root.winfo_x(),
                             event.y_root - self.root.winfo_y())
        self._drag_origin = (event.x_root, event.y_root)
        self._dragging = True

    def _drag_end(self, event):
        if getattr(self, "_dragging", False):
            self._dragging = False
            self._remember_pos()

    def _drag_move(self, event):
        if not self._drag_origin:
            self._drag(event)
            return
        ox, oy = self._drag_offset
        self.root.geometry(f"+{event.x_root - ox}+{event.y_root - oy}")
        self._moved = True
        # геометрия только с позицией снимает ручную ширину — помечаем,
        # иначе _fit_width решит, что ширина уже зажата, и не пережмёт её
        self._forced_w = False

    def _remember_pos(self):
        """Сохраняем позицию, чтобы окно не прыгало при следующем запуске."""
        try:
            self.config.window["x"] = self.root.winfo_x()
            self.config.window["y"] = self.root.winfo_y()
            self.config.save()
        except Exception:                    # noqa: BLE001
            pass

    # ---------------- обновление ----------------
    def refresh(self) -> None:
        if self.on_refresh:
            self.on_refresh()

    def _pump(self) -> None:
        if self.dead:
            return
        try:
            # Разбираем очередь целиком, но рисуем только последнее: при
            # синке статусы летят пачками, и если перерисовывать каждый,
            # Tk перестаёт успевать за перетаскиванием окна.
            items = []
            while True:
                try:
                    items.append(self.queue.get_nowait())
                except queue.Empty:
                    break
            if items:
                real = [it for it in items if it and it[0] != "icons_ready"]
                if real:
                    last = real[-1]
                    if last[0] == "status" and isinstance(last[2], str):
                        if last[2] != getattr(self, "_last_status_text",
                                              None):
                            self._last_status_text = last[2]
                            self._last_payload = last
                            self._render(*last)
                    else:
                        self._last_status_text = None
                        self._last_payload = last
                        self._render(*last)
                elif getattr(self, "_last_payload", None):
                    # докачалась иконка — перерисовываем то же состояние
                    self._render(*self._last_payload)
        except Exception:                       # noqa: BLE001
            log.exception("pump render failed")
        # Возвращаем оверлей наверх (topmost): игра/другие окна могут его
        # перекрыть, особенно после deiconify или потери фокуса.
        try:
            self._top_tick = getattr(self, "_top_tick", 0) + 1
            if self._top_tick % 20 == 0 and self.visible:
                self._keep_on_top()
        except Exception:                       # noqa: BLE001
            pass
        if not self.dead:
            self._pump_after = self.root.after(40, self._pump)

    def _keep_on_top(self) -> None:
        """Принудительно держим окно поверх всех (topmost + HWND_TOPMOST)."""
        if self.dead:
            return
        want = bool(self.config.show.get("always_on_top", True))
        try:
            self.root.attributes("-topmost", want)
        except Exception:                       # noqa: BLE001
            pass
        if not want:
            return
        try:
            if os.name == "nt":
                import ctypes
                hwnd = (ctypes.windll.user32.GetParent(self.root.winfo_id())
                        or self.root.winfo_id())
                # HWND_TOPMOST=-1; SWP_NOSIZE|SWP_NOMOVE|SWP_NOACTIVATE
                ctypes.windll.user32.SetWindowPos(hwnd, -1, 0, 0, 0, 0,
                                                  0x0001 | 0x0002 | 0x0010)
            else:
                self.root.lift()
        except Exception:                       # noqa: BLE001
            try:
                self.root.lift()
            except Exception:                   # noqa: BLE001
                pass

    def _set_noactivate(self) -> None:
        """Окно не должно всплывать поверх клиента и забирать фокус кликом.

        Без этого оверлей при показе/клике уводил фокус от игры — посреди
        катки случайный тик по билду мог украсть управление, а клиент игры
        этого не прощает. WS_EX_NOACTIVATE запрещает окну становиться
        активным: оно остаётся наверху (topmost), но фокус не трогает.
        Настройки и меню — отдельные Toplevel, их это не касается.
        """
        if os.name != "nt":
            return
        try:
            import ctypes

            hwnd = self.root.winfo_id()
            GWL_EXSTYLE = -20
            WS_EX_NOACTIVATE = 0x08000000
            user32 = ctypes.windll.user32
            style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            user32.SetWindowLongW(hwnd, GWL_EXSTYLE,
                                  style | WS_EX_NOACTIVATE)
        except Exception:                       # noqa: BLE001
            log.debug("не могу снять активацию окна", exc_info=True)

    def _desktop(self) -> tuple[int, int, int, int]:
        """Границы виртуального рабочего стола — все мониторы разом.

        Tk на Windows отдаёт только первичный экран, а оверлей имеет право
        стоять на втором мониторе, поэтому сравнивать с сохранённой позицией
        нужно против объединяющего прямоугольника (SM_XVIRTUALSCREEN и друзья).
        Вне Windows хватает экранных метрик Tk.
        """
        if os.name == "nt":
            try:
                import ctypes

                sm = ctypes.windll.user32.GetSystemMetrics
                vx = sm(76)      # SM_XVIRTUALSCREEN
                vy = sm(77)      # SM_YVIRTUALSCREEN
                vw = sm(78)      # SM_CXVIRTUALSCREEN
                vh = sm(79)      # SM_CYVIRTUALSCREEN
                if vw > 0 and vh > 0:
                    return vx, vy, vw, vh
            except Exception:                   # noqa: BLE001
                pass
        return (0, 0, self.root.winfo_screenwidth(),
                self.root.winfo_screenheight())

    def show(self):
        if self.dead:
            return
        # Окно может быть «показано», но целиком за экраном (снятый монитор,
        # другое разрешение): тогда deiconify() ничего не поменяет, и трей
        # «Показать оверлей» выглядит мёртвым. Сначала возвращаем на стол.
        self._clamp_on_screen()
        if self.visible:
            return
        try:
            self.root.deiconify()
        except Exception:                   # noqa: BLE001
            log.debug("show() after destroy, пропускаем")
            return
        self.visible = True
        self._keep_on_top()

    def _clamp_on_screen(self) -> None:
        """Не даём показанному оверлею остаться за пределами экрана."""
        try:
            x, y = self.root.winfo_x(), self.root.winfo_y()
            w = self.root.winfo_width()
            h = self.root.winfo_height()
            nx, ny = clamp_rect(x, y, w, h, *self._desktop())
            if (nx, ny) != (x, y):
                self.root.geometry(f"+{nx}+{ny}")
        except Exception:                   # noqa: BLE001
            log.debug("не могу вернуть окно на экран", exc_info=True)

    def hide(self):
        if self.dead:
            return
        self.root.withdraw()
        self.visible = False

    def toggle(self):
        self.hide() if self.visible else self.show()

    def post(self, picks, header: str, build=None, extra=None):
        self.queue.put(("picks", picks, header, build, extra))

    def post_error(self, text: str, extra=None):
        self.queue.put(("error", [], text, None, extra))

    def post_status(self, text: str, extra=None):
        """Нейтральное сообщение: автосинк, ожидание, подсказка."""
        self.queue.put(("status", [], text, None, extra))

    def post_scout(self, extra):
        """Панель «Скаут лобби» (в игре): 10 игроков и план на игру."""
        self.queue.put(("scout", [], "", None, extra))

    # ---------------- отрисовка ----------------
    def _clear(self):
        try:
            self._tip_hide()
        except Exception:                              # noqa: BLE001
            pass
        for w in self.body.winfo_children():
            w.destroy()

    # ---------------- подсказка и копирование предметов ----------------
    def _item_copy_text(self, item) -> str:
        """Что уйдёт в буфер при клике по предмету (copy или полное имя)."""
        it = item or {}
        return str(it.get("copy") or it.get("name") or "").strip()

    @staticmethod
    def _is_descendant(w, ancestor) -> bool:
        try:
            while w is not None:
                if w == ancestor:
                    return True
                w = getattr(w, "master", None)
        except Exception:                              # noqa: BLE001
            pass
        return False

    def _attach_item_tip(self, container, item) -> None:
        """Навесить на иконку предмета (и её детей) наведение и клик-копию."""
        if not isinstance(item, dict):
            return
        try:
            container._oc_item = item
        except Exception:                              # noqa: BLE001
            pass

        def bind(w):
            try:
                w.bind("<Enter>", lambda e, c=container, it=item:
                       self._tip_enter(c, it), add="+")
                w.bind("<Leave>", lambda e, c=container:
                       self._tip_leave(c), add="+")
                w.bind("<Button-1>", lambda e, it=item:
                       self._copy_item(it), add="+")
                w.configure(cursor="hand2")
            except Exception:                          # noqa: BLE001
                pass
            for ch in w.winfo_children():
                bind(ch)

        bind(container)

    def _tip_enter(self, widget, item) -> None:
        if getattr(self, "dead", False):
            return
        if self._tip_hide_after is not None:
            try:
                self.root.after_cancel(self._tip_hide_after)
            except Exception:                          # noqa: BLE001
                pass
            self._tip_hide_after = None
        if (self._tip is not None and self._tip_widget is widget
                and self._tip_item is item):
            return
        if self._tip_after is not None:
            try:
                self.root.after_cancel(self._tip_after)
            except Exception:                          # noqa: BLE001
                pass
        self._tip_widget = widget
        self._tip_item = item
        # держим курсор ~0.65 с (в пределах 0–3 с) — потом показываем имя
        self._tip_after = self.root.after(
            650, lambda w=widget, it=item: self._tip_show(w, it))

    def _tip_leave(self, widget) -> None:
        if self._tip_after is not None:
            try:
                self.root.after_cancel(self._tip_after)
            except Exception:                          # noqa: BLE001
                pass
            self._tip_after = None
        if self._tip_hide_after is not None:
            try:
                self.root.after_cancel(self._tip_hide_after)
            except Exception:                          # noqa: BLE001
                pass
        self._tip_hide_after = self.root.after(
            120, lambda w=widget: self._tip_maybe_hide(w))

    def _tip_maybe_hide(self, widget) -> None:
        self._tip_hide_after = None
        if self._tip_widget is not widget:
            return
        under = None
        try:
            under = self.root.winfo_containing(self.root.winfo_pointerx(),
                                               self.root.winfo_pointery())
        except Exception:                              # noqa: BLE001
            pass
        if under is not None and self._is_descendant(under, widget):
            return
        self._tip_hide()

    def _tip_show(self, widget, item) -> None:
        self._tip_after = None
        if getattr(self, "dead", False):
            return
        try:
            if not widget.winfo_exists():
                return
        except Exception:                              # noqa: BLE001
            return
        if self._tip is None:
            try:
                top = tk.Toplevel(self.root)
                top.overrideredirect(True)
                top.attributes("-topmost", True)
                top.configure(bg="#0b0e14")
                frame = tk.Frame(top, bg="#0b0e14",
                                 highlightbackground="#3a465c",
                                 highlightthickness=1)
                frame.pack()
                self._tip_name = tk.Label(
                    frame, bg="#0b0e14", fg=FG, anchor="w",
                    justify="left", font=("Segoe UI", 9, "bold"))
                self._tip_name.pack(anchor="w", padx=8, pady=(5, 0))
                self._tip_hint = tk.Label(
                    frame, bg="#0b0e14", fg=TONE_HIGH, anchor="w",
                    justify="left", font=("Segoe UI", 8))
                self._tip_hint.pack(anchor="w", padx=8, pady=(1, 5))
                self._tip = top
            except Exception:                          # noqa: BLE001
                self._tip = None
                return
        nm = str(item.get("name") or "").strip()
        cp = self._item_copy_text(item)
        if not nm:
            nm = cp
        try:
            self._tip_name.configure(text=nm)
            hint = (f"клик — скопировать «{cp}» в магазин"
                    if cp and cp != nm else "клик — скопировать в магазин")
            self._tip_hint.configure(text=hint, fg=TONE_HIGH)
            self._tip.update_idletasks()
            x = self.root.winfo_pointerx() + 14
            y = self.root.winfo_pointery() + 18
            sw, sh = (self._tip.winfo_screenwidth(),
                      self._tip.winfo_screenheight())
            w, h = self._tip.winfo_reqwidth(), self._tip.winfo_reqheight()
            x = max(4, min(x, sw - w - 6))
            y = max(4, min(y, sh - h - 6))
            self._tip.geometry(f"+{x}+{y}")
            self._tip.deiconify()
            self._tip.lift()
        except Exception:                              # noqa: BLE001
            pass

    def _tip_hide(self) -> None:
        for attr in ("_tip_after", "_tip_hide_after"):
            a = getattr(self, attr, None)
            if a is not None:
                try:
                    self.root.after_cancel(a)
                except Exception:                      # noqa: BLE001
                    pass
                setattr(self, attr, None)
        if self._tip is not None:
            try:
                self._tip.withdraw()
            except Exception:                          # noqa: BLE001
                pass
        self._tip_widget = None
        self._tip_item = None

    def _copy_item(self, item) -> None:
        """Клик по предмету: копируем «copy» (первое слово или полное имя)
        в буфер — в игре можно вставить в поиск магазина."""
        txt = self._item_copy_text(item)
        if not txt:
            return
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(txt)
            self.root.update()
        except Exception:                              # noqa: BLE001
            return
        if self._tip is not None:
            try:
                self._tip_name.configure(text=str(item.get("name") or txt))
                self._tip_hint.configure(text=f"✓ Скопировано: {txt}",
                                         fg=TONE_HIGH)
                self._tip.update_idletasks()
                x = self.root.winfo_pointerx() + 14
                y = self.root.winfo_pointery() + 18
                sw, sh = (self._tip.winfo_screenwidth(),
                          self._tip.winfo_screenheight())
                w, h = self._tip.winfo_reqwidth(), self._tip.winfo_reqheight()
                x = max(4, min(x, sw - w - 6))
                y = max(4, min(y, sh - h - 6))
                self._tip.geometry(f"+{x}+{y}")
                self._tip.deiconify()
                self._tip.lift()
            except Exception:                          # noqa: BLE001
                pass
            if self._tip_hide_after is not None:
                try:
                    self.root.after_cancel(self._tip_hide_after)
                except Exception:                      # noqa: BLE001
                    pass
            self._tip_hide_after = self.root.after(1300, self._tip_hide)

    def _render(self, kind, picks, header: str, build=None, extra=None):
        # Фон по умолчанию серый: красным шапка красится только у настоящих
        # ошибок в пустых состояниях ниже.
        self.header.configure(text=header, fg=MUTED)
        self._clear()
        extra = extra or {}
        if kind == "scout":
            self._render_scout(extra)
            return
        # не скаут (драфт/статус/ошибка) — обычные кнопки и поля
        self._apply_portable_chrome(False)
        # Статус и доска ролей идут первыми: без них остальной текст
        # нечитаем — непонятно, читаем ли мы вообще правильный состав.
        self._render_status(extra)
        self._render_role(extra)
        self._render_pre_draft(extra)
        self._render_board(extra)
        self._render_bans(extra)
        self._render_ban_advice(extra)
        self._render_build(build)
        if not picks:
            # билд предметов — тоже содержимое, поэтому «нет данных» оставляем
            # только когда показать нечего вообще
            if build:
                return
            # Сообщение живёт в шапке одним экземпляром: раньше та же строка
            # рисовалась и в теле, поэтому «готов: жду драфт» появлялось дважды
            # и уезжало на несколько рядов. Короткие статусы обязаны влезать
            # в одну строку (см. ready_message в main.py).
            if kind == "error":
                msg, fg = header or "ошибка", TONE_LOW
            elif kind == "status":
                msg, fg = header, MUTED
            else:
                msg, fg = "нет данных — обнови статистику", MUTED
            self.header.configure(text=msg, fg=fg)
            self._render_footer(extra)
            self._fit_width()
            return
        self._render_tiles(picks)
        offs = extra.get("off_pool") or []
        if offs:
            tk.Label(self.body, text="вне пула", bg=BG, fg=ACCENT,
                     font=("Segoe UI", 8, "bold")).pack(anchor="w",
                                                        padx=6, pady=(4, 0))
            if not any(p.data_ok for p in offs):
                # пока врагов не видно, оценок «вне пула» нет — не рисуем
                # пустые плитки с прочерками, только короткую пометку
                tk.Label(self.body, text="пока по мете роли — враги не видны",
                         bg=BG, fg=MUTED, font=("Segoe UI", 7)).pack(
                             anchor="w", padx=6)
            else:
                self._render_tiles(offs)
        self._render_footer(extra)
        self._fit_width()

    def _render_scout(self, extra) -> None:
        """Скаут лобби: план на игру + 10 игроков, забаненные — с меткой."""
        plan = extra.get("plan") or {}
        cards = extra.get("cards") or []
        loaded = extra.get("loaded", 0)
        region = extra.get("region") or ""
        title = f"Скаут лобби{f' · {region}' if region else ''} · " \
                f"профилей {loaded}/{len(cards)}"
        self.header.configure(text=title, fg=ACCENT)
        wrap = max(200, self._wrap())
        for line in (plan.get("lines") or [])[:5]:
            tk.Label(self.body, text=line, bg=BG, fg=FG,
                     font=("Segoe UI", 8), anchor="w", justify="left",
                     wraplength=wrap).pack(fill="x", pady=(1, 0))
        for team, heading in (("ally", "СОЮЗНИКИ"), ("enemy", "ВРАГИ")):
            rows = [c for c in cards if c.get("team") == team]
            if not rows:
                continue
            tk.Label(self.body, text=heading, bg=BG, fg=MUTED,
                     font=("Segoe UI", 8, "bold")).pack(anchor="w",
                                                        pady=(5, 1))
            for c in rows:
                blocked = bool(c.get("blocked"))
                sc = c.get("score")
                fg = FG
                if sc is not None and sc >= 58:
                    fg = TONE_HIGH
                elif sc is not None and sc < 38:
                    fg = TONE_LOW
                bits = [f"{c.get('champion') or '?'} [{c.get('hitbox') or 'M'}]"]
                if c.get("position"):
                    bits[0] += f" ({c['position']})"
                bits.append(c.get("name") or "?")
                if c.get("rank_short"):
                    bits.append(c["rank_short"])
                if c.get("level"):
                    bits.append(f"ур.{c['level']}")
                if c.get("recent_text"):
                    bits.append(c["recent_text"])
                if c.get("champ_games") is not None:
                    bits.append(f"{c.get('champion') or 'чемп'}: "
                                f"{c['champ_games']}и")
                text = "  " + " · ".join(str(b) for b in bits)
                flags = list(c.get("flags") or [])
                if flags:
                    text += "  [" + ", ".join(flags) + "]"
                if blocked:
                    mark = c.get("block_label") or "ХУЕСОС"
                    text = f" ██ {mark} ██ " + text.strip()
                    tk.Label(self.body, text=text, bg="#3a1014", fg="#ff4040",
                             font=("Segoe UI", 10, "bold"), anchor="w",
                             justify="left", wraplength=wrap,
                             padx=4, pady=2).pack(fill="x", pady=(1, 1))
                else:
                    tk.Label(self.body, text=text, bg=BG, fg=fg,
                             font=("Segoe UI", 8), anchor="w",
                             justify="left", wraplength=wrap).pack(fill="x")
        self._fit_width()

    def _rank_crest(self, tier, size: int = 20):
        """PhotoImage официального мини-герба ранга (data/ranks/<tier>.png).

        size — желаемая сторона в px: 20 на доске скаута, 26 в портативной
        колонке (герб 80×80 ужимается целым subsample).
        """
        if not hasattr(self, "_rank_crests"):
            self._rank_crests = {}
        t = str(tier or "").strip().lower()
        if not t:
            return None
        key = (t, int(size))
        if key not in self._rank_crests:
            try:
                from .settings import APP_DIR
                p = APP_DIR / "ranks" / f"{t}.png"
                if not p.is_file():
                    self._rank_crests[key] = None
                else:
                    ph = tk.PhotoImage(file=str(p))
                    f = max(1, round(ph.width() / max(1, int(size))))
                    self._rank_crests[key] = ph.subsample(f, f) if f > 1 else ph
            except Exception:                      # noqa: BLE001
                self._rank_crests[key] = None
        return self._rank_crests[key]

    def _fit_text(self, text, max_w, sizes=(9, 8), weight="normal"):
        """Подбирает (текст, размер, ширина), чтобы влез в max_w пикселей."""
        s = str(text or "")
        max_w = max(10, int(max_w))
        for sz in sizes:
            f = tkfont.Font(root=self.root, family="Segoe UI", size=sz,
                            weight=weight)
            w = f.measure(s)
            if w <= max_w:
                return s, sz, w
        sz = sizes[-1]
        f = tkfont.Font(root=self.root, family="Segoe UI", size=sz,
                        weight=weight)
        while len(s) > 1 and f.measure(s + "…") > max_w:
            s = s[:-1]
        return s + "…", sz, f.measure(s + "…")

    def _portable_choice(self, cards, duo_pairs=None) -> dict:
        """Кого показать в портативной колонке: до 3 союзников (без себя).

        1) лучший по синергии с моим чемпионом (synergy_wr);
        2) напарники по пати (дуо) — если есть и ещё не выбраны;
        3) лучшие по винрейту L20 среди оставшихся союзников (добираем до 3).
        Возвращает {"synergy", "winrate", "duo", "entries": [(карточка, kind)]}.
        """
        allies = [c for c in (cards or []) if c.get("team") == "ally"][:5]
        rest = [c for c in allies if not c.get("is_self")]

        def syn_val(c):
            v = c.get("synergy_wr")
            try:
                v = float(v) if v is not None else None
            except (TypeError, ValueError):
                return None
            if v is None:
                return None
            if 0 < v <= 1.0:
                v *= 100.0
            return v

        def wr_key(c):
            rg = int(c.get("recent_games") or 0)
            rw = int(c.get("recent_wins") or 0)
            return ((rw / rg) if rg > 0 else -1.0, rw, rg)

        syn_cands = [c for c in rest if syn_val(c) is not None]
        syn_best = max(syn_cands, key=syn_val) if syn_cands else None
        chosen: list = []
        used: set = set()
        if syn_best is not None:
            chosen.append((syn_best, "synergy"))
            used.add(id(syn_best))

        # напарники по пати (дуо) — в приоритете перед «просто высоким WR»
        self_card = next((c for c in allies if c.get("is_self")), None)
        self_key = str((self_card or {}).get("riot_id") or "").strip().lower()
        duo_cards: list = []
        if duo_pairs and self_key:
            by_rid = {str(c.get("riot_id") or "").strip().lower(): c
                      for c in rest}
            for pair in duo_pairs or []:
                a = str(pair.get("a") or "").strip().lower()
                b = str(pair.get("b") or "").strip().lower()
                if a == self_key and b in by_rid:
                    partner = by_rid[b]
                elif b == self_key and a in by_rid:
                    partner = by_rid[a]
                else:
                    continue
                if id(partner) not in used and partner not in duo_cards:
                    duo_cards.append(partner)
        for c in duo_cards:
            if len(chosen) >= 3:
                break
            chosen.append((c, "duo"))
            used.add(id(c))

        wr_cands = [c for c in rest
                    if id(c) not in used and wr_key(c)[0] > 0]
        wr_cands.sort(key=wr_key, reverse=True)
        wr_chosen: list = []
        for c in wr_cands:
            if len(chosen) >= 3:
                break
            chosen.append((c, "winrate"))
            used.add(id(c))
            wr_chosen.append(c)
        return {
            "synergy": syn_best,
            "winrate": wr_chosen,
            "duo": [c for c, k in chosen if k == "duo"],
            "entries": chosen,
        }

    def _render_portable_scout(self, extra) -> None:
        """Портативный режим в игре: вертикальная колонка (~110 px).

        Сверху — до 3 союзников: лучший по синергии с моим чемпионом
        (фиолетовая полоска + фиолетовый % синергии), напарники по пати
        (цветной кружок дуо, как на большой доске) и лучшие по винрейту L20.
        У каждого: иконка 40 px, герб ранга 26 px с цифрой дивизиона справа
        от иконки, а ПОД иконкой — винрейт L20 и счёт побед–поражений.

        Ниже — до 5 моделей врагов с зоной хитбокса (aim-кадры, «куда
        попадать»): крупные (≈100 px, масштаб 2/3) на всю ширину колонки,
        с подписью «Имя · Small/Medium/Big». Предметов здесь нет — они
        только в полном режиме (под хитбоксами). Заголовок пуст, кнопки
        настроек и +/− скрыты (остаются ◱ и ×); окно тянется за верхний
        левый угол (шапку).
        """
        from .settings import APP_DIR
        from .scout import norm_champ

        self._apply_portable_chrome(True)
        self.header.configure(text="", fg=MUTED)
        cards = extra.get("cards") or []
        plan = extra.get("plan") or {}
        duo_pairs = plan.get("duo_pairs") or []
        choice = self._portable_choice(cards, duo_pairs)
        entries = choice.get("entries") or []
        COL_W, ICON, ALLY_ROW = 110, 40, 58
        # цвета дуо-пар союзников — как на большой доске
        ALLY_COLORS = ("#ffb347", "#ff5fa2", "#7be06f")
        ally_keys = {str(c.get("riot_id") or "").lower()
                     for c in cards if c.get("team") == "ally"}
        ally_pairs = []
        seen_pairs: set = set()
        for pair in duo_pairs:
            ka = str(pair.get("a") or "").lower()
            kb = str(pair.get("b") or "").lower()
            if not ka or not kb or ka == kb:
                continue
            key = tuple(sorted((ka, kb)))
            if key in seen_pairs:
                continue
            if ka in ally_keys and kb in ally_keys:
                ally_pairs.append((ka, kb))
                seen_pairs.add(key)
        duo_colors: dict = {}
        for idx, (ka, kb) in enumerate(ally_pairs[:3]):
            col = ALLY_COLORS[idx]
            duo_colors.setdefault(ka, []).append(col)
            duo_colors.setdefault(kb, []).append(col)

        # Модели врагов с зоной хитбокса (aim/*.png): масштаб 2/3 (≈100 px
        # из 150) — миниатюра занимает почти всю ширину колонки; более
        # широкие кадры ужимаются до 1/2 или 1/3, чтобы влезть.
        mdir = APP_DIR / "models" / "ingame"
        max_img_w = COL_W - 8
        models = []
        for e in list(extra.get("sizechart") or [])[:5]:
            key = norm_champ(e.get("key") or "")
            cid = e.get("cid") or 0
            path = None
            cands = []
            if key:
                cands.append(mdir / "aim" / f"{key}.png")
            if cid:
                cands.append(mdir / "aim" / f"{cid}.png")
            for cand in cands:
                if cand.is_file() and self._model_orig(cand) is not None:
                    path = cand
                    break
            ph = self._model_orig(path) if path else None
            nm = str(e.get("name") or "?")
            hb = str(e.get("hb") or "M")
            if hb == "S":
                cls_word, cls_col = "Small", "#f0603a"
            elif hb == "L":
                cls_word, cls_col = "Big", "#3ddc84"
            else:
                cls_word, cls_col = "Medium", "#f0c040"
            if ph is not None:
                w0 = int(ph.width())
                if w0 * 2 <= max_img_w * 3:
                    img = self._model_scale(path, 2, 3)     # ≈100 px
                elif w0 <= max_img_w * 2:
                    img = self._model_scale(path, 1, 2)     # 72–102 px
                else:
                    img = self._model_scale(path, 1, 3)     # самые широкие
                if img is not None:
                    models.append({"kind": "img", "img": img,
                                   "w": int(img.width()),
                                   "h": int(img.height()), "cid": cid,
                                   "name": nm, "cls": cls_word,
                                   "cls_col": cls_col})
                    continue
            models.append({"kind": "icon", "icon": e.get("icon") or "",
                           "w": 28, "h": 34, "cid": cid, "name": nm,
                           "cls": cls_word, "cls_col": cls_col})

        ally_h = len(entries) * ALLY_ROW
        sep_h = 10 if (entries and models) else 0
        ENEMY_LABEL_H = 16
        enemy_h = sum(int(m["h"]) + ENEMY_LABEL_H + 3 for m in models)
        height = 2 + ally_h + sep_h + enemy_h + 4
        cv = tk.Canvas(self.body, bg=BG, width=COL_W, height=height,
                       highlightthickness=0)
        cv.pack(anchor="w")
        f_wr = tkfont.Font(root=self.root, family="Segoe UI", size=9,
                           weight="bold")
        f_rec = tkfont.Font(root=self.root, family="Segoe UI", size=7)
        f_syn = tkfont.Font(root=self.root, family="Segoe UI", size=7,
                            weight="bold")
        f_cls = tkfont.Font(root=self.root, family="Segoe UI", size=8,
                            weight="bold")
        y = 2
        for c, kind in entries:
            cy = y + ICON // 2 + 2
            if kind == "synergy":
                bar = "#b48cff"
            else:
                rg0 = int(c.get("recent_games") or 0)
                rw0 = int(c.get("recent_wins") or 0)
                wr0 = (rw0 / rg0) if rg0 > 0 else 0.0
                bar = (TONE_HIGH if wr0 >= 0.6 else
                       (TONE_MID if wr0 >= 0.45 else TONE_LOW))
            cv.create_rectangle(2, y + 2, 5, y + ALLY_ROW - 3, fill=bar,
                                outline="")
            url = c.get("icon") or ""
            cid = c.get("cid") or 0
            key = f"sp{cid or norm_champ(c.get('champion') or '?')}_{ICON}"
            ph = (self.icons.photo(key, url, size=ICON)
                  if url else None)
            if ph is not None:
                cv.create_image(8, y + 2, image=ph, anchor="nw")
            else:
                cv.create_rectangle(8, y + 2, 8 + ICON, y + 2 + ICON,
                                    fill="#0d1017", outline="#2a3446")
                cv.create_text(8 + ICON // 2, y + 2 + ICON // 2, text="?",
                               fill=MUTED, font=("Segoe UI", 8))
            # цветные кружки дуо (как на большой доске) — у угла иконки
            rid_key = str(c.get("riot_id") or "").lower()
            for di, dcol in enumerate(duo_colors.get(rid_key, [])[:2]):
                dx, dy = 8 + ICON - 2, y + 7 + di * 10
                cv.create_oval(dx - 5, dy - 5, dx + 5, dy + 5,
                               fill="#0b0d12", outline="")
                cv.create_oval(dx - 4, dy - 4, dx + 4, dy + 4,
                               fill=dcol, outline="")
            # герб ранга (26 px, чуть крупнее доски) с цифрой дивизиона —
            # справа от иконки, там же, где был 20-пиксельный
            cxc, cyc = 65, y + 23
            crest = self._rank_crest(c.get("tier"), size=26)
            if crest is not None:
                cv.create_image(cxc, cyc, image=crest)
            else:
                cv.create_oval(cxc - 8, cyc - 8, cxc + 8, cyc + 8,
                               outline="#3a4458", width=1)
            div = c.get("division")
            try:
                div = int(div) if div not in (None, "", 0, "0") else 0
            except (TypeError, ValueError):
                div = 0
            if div:
                digit = str(div)
                cv.create_text(cxc, cyc + 1, text=digit, fill="#08090c",
                               font=("Segoe UI", 10, "bold"))
                cv.create_text(cxc, cyc, text=digit, fill="#ffffff",
                               font=("Segoe UI", 10, "bold"))
            # ПОД иконкой: винрейт L20 (цвет по WR), счёт побед–поражений и
            # (у лучшей синергии) фиолетовый % синергии
            rg = int(c.get("recent_games") or 0)
            rw = int(c.get("recent_wins") or 0)
            if rg > 0:
                wr = rw / rg
                w_txt = f"{round(wr * 100)}%"
                w_col = (TONE_HIGH if wr >= 0.6 else
                         (TONE_MID if wr >= 0.45 else TONE_LOW))
                rec_txt = f" · {rw}–{rg - rw}"
            else:
                w_txt, w_col = "—", MUTED
                rec_txt = " · нет игр"
            ty = y + 48
            cv.create_text(8, ty, text=w_txt, fill=w_col, font=f_wr,
                           anchor="w")
            rx = 8 + f_wr.measure(w_txt)
            cv.create_text(rx, ty, text=rec_txt, fill=MUTED, font=f_rec,
                           anchor="w")
            if kind == "synergy":
                swr = c.get("synergy_wr")
                try:
                    swr = float(swr) if swr is not None else None
                except (TypeError, ValueError):
                    swr = None
                if swr is not None:
                    if 0 < swr <= 1.0:
                        swr *= 100.0
                    sx = rx + f_rec.measure(rec_txt) + 1
                    cv.create_text(sx, ty, text=f" · {round(swr)}%",
                                   fill="#b48cff", font=f_syn, anchor="w")
            y += ALLY_ROW
        if entries and models:
            cv.create_line(8, y + 2, COL_W - 8, y + 2, fill="#2a3446",
                           width=1)
            y += sep_h
        for m in models:
            iw, ih = int(m["w"]), int(m["h"])
            ix = (COL_W - iw) // 2
            if m["kind"] == "img":
                cv.create_image(ix, y + 1, image=m["img"], anchor="nw")
            else:
                cx, cy = COL_W // 2, y + ih // 2
                ph = None
                if m.get("icon"):
                    ph = self.icons.photo(f"hp{m['cid'] or '?'}",
                                          m["icon"], size=28)
                if ph is not None:
                    cv.create_image(cx, cy, image=ph)
                else:
                    cv.create_rectangle(cx - 14, cy - 10, cx + 14, cy + 10,
                                        fill="#0d1017", outline="#2a3446")
                cv.create_oval(cx - 14, cy - 8, cx + 14, cy + 8,
                               outline="#ffd24a", width=2)
                cv.create_oval(cx - 2, cy - 2, cx + 2, cy + 2,
                               fill="#ff3b30", outline="")
            # подпись: имя чемпиона + размер хитбокса (Small/Medium/Big)
            ty = y + ih + 2 + 6
            cls = m["cls"]
            cls_w = f_cls.measure(cls)
            max_name_w = max(24, COL_W - 8 - cls_w - 4)
            ntext, nsz, nw = self._fit_text(m["name"], max_name_w,
                                            sizes=(8, 7), weight="bold")
            total = nw + 4 + cls_w
            tx = max(2, (COL_W - total) // 2)
            cv.create_text(tx, ty, text=ntext, fill=FG,
                           font=("Segoe UI", nsz, "bold"), anchor="w")
            cv.create_text(tx + nw + 4, ty, text=cls, fill=m["cls_col"],
                           font=("Segoe UI", 8, "bold"), anchor="w")
            y += ih + ENEMY_LABEL_H + 3
        self._fit_width(force=True)

    def _render_scout(self, extra) -> None:
        """Скаут в игре: компактная доска 2×5 (союзники/враги) + хитбоксы.

        В строке только суть: иконка чемпиона, герб ранга с цифрой дивизиона,
        имя чемпиона и форма L20 (победы–поражения, %). Никаких никнеймов и
        длинных строк плана. Дуо-связи рисуются стрелками (внутри команды —
        по внешнему краю, между командами — через центр). Под доской — модели
        врагов с зоной хитбокса под ногами (куда целиться Ешкой). Если включён
        портативный режим — только узкая колонка (синергия + 2 WR + хитбоксы).
        """
        plan = extra.get("plan") or {}
        cards = extra.get("cards") or []
        loaded = extra.get("loaded", 0)
        region = extra.get("region") or ""
        chart = extra.get("sizechart") or []
        if self.portable and cards:
            self._render_portable_scout(extra)
            return
        self._apply_portable_chrome(False)
        if extra.get("title"):
            title = extra["title"]
        elif cards:
            title = "Скаут" + (f" · {region}" if region else "") + \
                    " · кружки = дуо"
        else:
            title = f"Скаут{f' · {region}' if region else ''} · " \
                    f"{loaded}/{len(cards)}"
        self.header.configure(text=title, fg=ACCENT)
        wrap = max(260, self._wrap())
        if not cards:
            # практика/боты: текстовые подсказки + схема хитбоксов
            for line in (plan.get("lines") or [])[:4]:
                tk.Label(self.body, text=line, bg=BG, fg=FG,
                         font=("Segoe UI", 9), anchor="w", justify="left",
                         wraplength=wrap).pack(fill="x")
            if chart:
                self._render_sizechart(chart, wrap)
            self._fit_width()
            return
        self._render_scout_board_v2(cards, plan.get("duo_pairs") or [], wrap,
                                    synergy_with=extra.get("synergy_with")
                                    or "")
        if chart:
            self._render_sizechart(chart, wrap, compact=True)
        elif loaded == 0:
            tk.Label(self.body, text="профили не загрузились (сеть/прокси?)",
                     bg=BG, fg=TONE_MID, font=("Segoe UI", 9),
                     anchor="w").pack(fill="x", pady=(2, 0))
        # Предметы моего чемпиона — ниже панели с хитбоксами, чтобы их
        # можно было скопировать в магазин уже после входа в игру.
        if extra.get("items_block"):
            self._render_ingame_items(extra["items_block"])
        self._fit_width()

    def _render_scout_board(self, cards, duo_pairs, wrap) -> None:
        """Доска 2×5: союзники слева, враги справа, дуо-связи стрелками."""
        allies = [c for c in cards if c.get("team") == "ally"][:5]
        enemies = [c for c in cards if c.get("team") == "enemy"][:5]
        W = int(max(320, min(432, wrap + 28)))
        G, MID = 20, 26
        col_w = (W - 2 * G - MID) // 2
        top = 15
        cell_h, step = 24, 27
        H = top + step * 4 + cell_h + 3
        cv = tk.Canvas(self.body, bg=BG, height=H, width=W,
                       highlightthickness=0)
        cv.pack(anchor="w", pady=(2, 0))
        ally_x = G
        en_x = G + col_w + MID
        cv.create_text(ally_x + 4, 7, text="СОЮЗНИКИ", fill=MUTED,
                       font=("Segoe UI", 8, "bold"), anchor="w")
        cv.create_text(en_x + 4, 7, text="ВРАГИ", fill=MUTED,
                       font=("Segoe UI", 8, "bold"), anchor="w")
        f_stat = ("Segoe UI", 9, "bold")
        stat_font = tkfont.Font(root=self.root, family="Segoe UI", size=9,
                                weight="bold")
        pos: dict[str, tuple] = {}
        for team, rows, x0 in (("ally", allies, ally_x),
                               ("enemy", enemies, en_x)):
            x1 = x0 + col_w
            for i, c in enumerate(rows):
                y = top + i * step
                yc = y + cell_h // 2
                blocked = bool(c.get("blocked"))
                bg = ("#3a1218" if blocked else
                      ("#1a2232" if team == "ally" else "#261d26"))
                cv.create_rectangle(x0, y, x1, y + cell_h, fill=bg,
                                    outline=("#c03030" if blocked else ""),
                                    width=(1 if blocked else 0))
                # иконка чемпиона 24 px
                ix = x0 + 2
                icon_ph = None
                if c.get("icon"):
                    icon_ph = self.icons.photo(
                        f"sc{c.get('cid') or c.get('champion_key') or '?'}",
                        c["icon"], size=24)
                if icon_ph is not None:
                    cv.create_image(ix, yc, image=icon_ph, anchor="w")
                else:
                    cv.create_rectangle(ix, yc - 10, ix + 20, yc + 10,
                                        fill="#0d1017", outline="#2a3446")
                    cv.create_text(ix + 10, yc, text="?",
                                   fill=MUTED, font=("Segoe UI", 8))
                # герб ранга (20 px) + цифра дивизиона в центре
                rx = x0 + 28
                cxc, cyc = rx + 10, yc
                crest = self._rank_crest(c.get("tier"))
                if crest is not None:
                    cv.create_image(cxc, cyc, image=crest)
                else:
                    cv.create_oval(cxc - 6, cyc - 6, cxc + 6, cyc + 6,
                                   outline="#3a4458", width=1)
                div = c.get("division")
                try:
                    div = int(div) if div not in (None, "", 0, "0") else 0
                except (TypeError, ValueError):
                    div = 0
                if div:
                    digit = str(div)
                    cv.create_text(cxc, cyc + 1, text=digit, fill="#08090c",
                                   font=("Segoe UI", 8, "bold"))
                    cv.create_text(cxc, cyc, text=digit, fill="#ffffff",
                                   font=("Segoe UI", 8, "bold"))
                # форма L20: победы–поражения (%)
                rg = int(c.get("recent_games") or 0)
                rw = int(c.get("recent_wins") or 0)
                if rg > 0:
                    wr = rw / rg
                    stat = f"{rw}–{rg - rw} {round(wr * 100)}%"
                    scol = (TONE_HIGH if wr >= 0.6 else
                            (TONE_MID if wr >= 0.45 else TONE_LOW))
                else:
                    stat = "нет игр"
                    scol = MUTED
                cv.create_text(x1 - 3, yc, text=stat, fill=scol,
                               font=f_stat, anchor="e")
                # имя чемпиона (или метка блэка) в остаток ширины
                stat_w = stat_font.measure(stat)
                name_x = rx + 23
                max_name_w = max(20, int(x1 - 3 - stat_w - 3 - name_x))
                if blocked:
                    ntext, nsz, _ = self._fit_text(
                        c.get("block_label") or "ХУЕСОС", max_name_w,
                        sizes=(9, 8), weight="bold")
                    cv.create_text(name_x, yc, text=ntext, fill="#ff5a5a",
                                   font=("Segoe UI", nsz, "bold"),
                                   anchor="w")
                else:
                    ntext, nsz, _ = self._fit_text(
                        c.get("champion") or "?", max_name_w,
                        sizes=(9, 8), weight="normal")
                    cv.create_text(name_x, yc, text=ntext, fill=FG,
                                   font=("Segoe UI", nsz), anchor="w")
                pos[str(c.get("riot_id") or "").lower()] = (
                    team, x0, x1, yc)
        # дуо-связи: стрелки в свободных полях (внутри команды — снаружи,
        # между командами — через центр), с числом совместных игр
        link = "#ffb347"
        for pair in duo_pairs or []:
            a = pos.get(str(pair.get("a") or "").lower())
            b = pos.get(str(pair.get("b") or "").lower())
            if not a or not b or a is b:
                continue
            ta, ax0, ax1, ay = a
            tb, bx0, bx1, by = b
            try:
                games = int(pair.get("games") or 0)
            except (TypeError, ValueError):
                games = 0
            if ta == tb == "ally":
                gx = ally_x // 2
                pts = [(ally_x, ay), (gx, ay), (gx, by), (ally_x, by)]
                lx, ly = gx, (ay + by) // 2
            elif ta == tb == "enemy":
                xa = en_x + col_w
                gx = xa + (W - xa) // 2
                pts = [(xa, ay), (gx, ay), (gx, by), (xa, by)]
                lx, ly = gx, (ay + by) // 2
            else:
                midx = (ally_x + col_w + en_x) // 2
                if ta == "ally":
                    xa, ya, xb, yb = ax1, ay, bx0, by
                else:
                    xa, ya, xb, yb = bx1, by, ax0, ay
                pts = [(xa, ya), (midx, ya), (midx, yb), (xb, yb)]
                lx, ly = midx, (ya + yb) // 2
            try:
                cv.create_line(pts, fill=link, width=2, smooth=True,
                               arrow="last", arrowshape=(7, 9, 3),
                               capstyle="round")
                cv.create_oval(pts[0][0] - 2, pts[0][1] - 2,
                               pts[0][0] + 2, pts[0][1] + 2,
                               fill=link, outline="")
                cv.create_oval(pts[-1][0] - 2, pts[-1][1] - 2,
                               pts[-1][0] + 2, pts[-1][1] + 2,
                               fill=link, outline="")
                if games:
                    txt = str(games) if games < 100 else "99+"
                    cv.create_rectangle(lx - 8, ly - 6, lx + 8, ly + 6,
                                        fill=BG, outline="")
                    cv.create_text(lx, ly, text=txt, fill=link,
                                   font=("Segoe UI", 7, "bold"))
            except Exception:                     # noqa: BLE001
                pass

    def _render_scout_board_v2(self, cards, duo_pairs, wrap,
                               synergy_with: str = "") -> None:
        """Доска 2×5: союзники слева, враги справа.

        Слева от союзников — винрейт синергии с моим чемпионом (OP.GG:
        «с Shen»). Справа от КАЖДОЙ команды — стрелки дуо только внутри
        одной команды: у каждой пары своя цветная дорожка и свой цвет,
        поэтому даже две пары в одной команде не сливаются. Числа на
        стрелках — совместные игры.
        """
        allies = [c for c in cards if c.get("team") == "ally"][:5]
        enemies = [c for c in cards if c.get("team") == "enemy"][:5]
        # отбираем пары дуо только внутри одной команды (и без дублей)
        ally_keys = {str(c.get("riot_id") or "").lower() for c in allies}
        enemy_keys = {str(c.get("riot_id") or "").lower() for c in enemies}
        ally_pairs: list = []
        enemy_pairs: list = []
        seen_pairs: set = set()
        for pair in duo_pairs or []:
            ka = str(pair.get("a") or "").lower()
            kb = str(pair.get("b") or "").lower()
            if not ka or not kb or ka == kb:
                continue
            key = tuple(sorted((ka, kb)))
            if key in seen_pairs:
                continue
            if ka in ally_keys and kb in ally_keys:
                ally_pairs.append(pair)
                seen_pairs.add(key)
            elif ka in enemy_keys and kb in enemy_keys:
                enemy_pairs.append(pair)
                seen_pairs.add(key)
        ALLY_COLORS = ("#ffb347", "#ff5fa2", "#7be06f")
        ENEMY_COLORS = ("#5bc8ff", "#ff8a5c", "#b48cff")
        # одна неширокая дорожка для стрелок с каждой стороны: пары в одной
        # команде различаются цветом (обычно их не больше двух)
        DUO_W = 23
        W = int(max(330, min(432, wrap + 28)))
        SYNC_W = 32
        col_w = (W - SYNC_W - 2 * DUO_W) // 2
        ally_x = SYNC_W
        en_x = ally_x + col_w + DUO_W
        top = 15
        cell_h, step = 24, 27
        H = top + step * 4 + cell_h + 3
        cv = tk.Canvas(self.body, bg=BG, height=H, width=W,
                       highlightthickness=0)
        cv.pack(anchor="w", pady=(2, 0))
        if synergy_with:
            st, ssz, _ = self._fit_text("с " + str(synergy_with),
                                         SYNC_W - 4, sizes=(7,),
                                         weight="bold")
            cv.create_text(2, 7, text=st, fill=MUTED,
                           font=("Segoe UI", ssz, "bold"), anchor="w")
        cv.create_text(ally_x + 3, 7, text="СОЮЗНИКИ", fill=MUTED,
                       font=("Segoe UI", 8, "bold"), anchor="w")
        cv.create_text(en_x + 3, 7, text="ВРАГИ", fill=MUTED,
                       font=("Segoe UI", 8, "bold"), anchor="w")
        f_stat = ("Segoe UI", 9, "bold")
        stat_font = tkfont.Font(root=self.root, family="Segoe UI", size=9,
                                weight="bold")
        pos: dict[str, tuple] = {}
        for team, rows, x0 in (("ally", allies, ally_x),
                               ("enemy", enemies, en_x)):
            x1 = x0 + col_w
            for i, c in enumerate(rows):
                y = top + i * step
                yc = y + cell_h // 2
                blocked = bool(c.get("blocked"))
                bg = ("#3a1218" if blocked else
                      ("#1a2232" if team == "ally" else "#261d26"))
                cv.create_rectangle(x0, y, x1, y + cell_h, fill=bg,
                                    outline=("#c03030" if blocked else ""),
                                    width=(1 if blocked else 0))
                # иконка чемпиона 24 px
                ix = x0 + 2
                icon_ph = None
                if c.get("icon"):
                    icon_ph = self.icons.photo(
                        f"sc{c.get('cid') or c.get('champion_key') or '?'}",
                        c["icon"], size=24)
                if icon_ph is not None:
                    cv.create_image(ix, yc, image=icon_ph, anchor="w")
                else:
                    cv.create_rectangle(ix, yc - 10, ix + 20, yc + 10,
                                        fill="#0d1017", outline="#2a3446")
                    cv.create_text(ix + 10, yc, text="?",
                                   fill=MUTED, font=("Segoe UI", 8))
                # герб ранга (20 px) + цифра дивизиона в центре
                rx = x0 + 27
                cxc, cyc = rx + 10, yc
                crest = self._rank_crest(c.get("tier"))
                if crest is not None:
                    cv.create_image(cxc, cyc, image=crest)
                else:
                    cv.create_oval(cxc - 6, cyc - 6, cxc + 6, cyc + 6,
                                   outline="#3a4458", width=1)
                div = c.get("division")
                try:
                    div = int(div) if div not in (None, "", 0, "0") else 0
                except (TypeError, ValueError):
                    div = 0
                if div:
                    digit = str(div)
                    cv.create_text(cxc, cyc + 1, text=digit, fill="#08090c",
                                   font=("Segoe UI", 8, "bold"))
                    cv.create_text(cxc, cyc, text=digit, fill="#ffffff",
                                   font=("Segoe UI", 8, "bold"))
                # синергия с моим чемпионом — только у союзников слева
                if team == "ally":
                    swr = c.get("synergy_wr")
                    try:
                        swr = float(swr) if swr is not None else None
                    except (TypeError, ValueError):
                        swr = None
                    if swr is not None:
                        if 0 < swr <= 1.0:
                            swr *= 100.0
                        stxt = f"{round(swr)}%"
                        scol_s = (TONE_HIGH if swr >= 55 else
                                  (TONE_MID if swr >= 50 else TONE_LOW))
                    else:
                        stxt, scol_s = "—", "#3f4a5e"
                    cv.create_text(SYNC_W // 2 - 1, yc, text=stxt,
                                   fill=scol_s,
                                   font=("Segoe UI", 9, "bold"),
                                   anchor="center")
                # форма L20: победы–поражения WR%
                rg = int(c.get("recent_games") or 0)
                rw = int(c.get("recent_wins") or 0)
                if rg > 0:
                    wr = rw / rg
                    stat = f"{rw}–{rg - rw} {round(wr * 100)}%"
                    scol = (TONE_HIGH if wr >= 0.6 else
                            (TONE_MID if wr >= 0.45 else TONE_LOW))
                else:
                    stat = "нет игр"
                    scol = MUTED
                cv.create_text(x1 - 3, yc, text=stat, fill=scol,
                               font=f_stat, anchor="e")
                # имя чемпиона (или метка блэка) в остаток ширины
                stat_w = stat_font.measure(stat)
                name_x = rx + 22
                max_name_w = max(16, int(x1 - 3 - stat_w - 3 - name_x))
                if blocked:
                    ntext, nsz, _ = self._fit_text(
                        c.get("block_label") or "ХУЕСОС", max_name_w,
                        sizes=(9, 8), weight="bold")
                    cv.create_text(name_x, yc, text=ntext, fill="#ff5a5a",
                                   font=("Segoe UI", nsz, "bold"),
                                   anchor="w")
                else:
                    ntext, nsz, _ = self._fit_text(
                        c.get("champion") or "?", max_name_w,
                        sizes=(9, 8), weight="normal")
                    cv.create_text(name_x, yc, text=ntext, fill=FG,
                                   font=("Segoe UI", nsz), anchor="w")
                pos[str(c.get("riot_id") or "").lower()] = (
                    team, x0, x1, yc)

        def draw_duo_dots(pairs, team, band_center, palette):
            """Дуо-метки: большие цветные кружки у строк обоих партнёров.

            Вместо стрелок каждая пара получает свой цвет (янтарный, розовый
            у союзников; голубой, оранжевый у врагов) — по кружку справа от
            строки каждого из двух игроков. Пара с одинаковым цветом читается
            мгновенно, ничего не пересекается и не сглаживается.
            """
            marks: dict[int, list[str]] = {}
            for idx, pair in enumerate(pairs):
                if idx >= len(palette):
                    break
                a = pos.get(str(pair.get("a") or "").lower())
                b = pos.get(str(pair.get("b") or "").lower())
                if not a or not b or a is b:
                    continue
                ta, _ax0, _ax1, ay = a
                tb, _bx0, _bx1, by = b
                if ta != team or tb != team:
                    continue
                color = palette[idx]
                marks.setdefault(int(round(ay)), []).append(color)
                marks.setdefault(int(round(by)), []).append(color)
            for yc, colors in marks.items():
                cols = colors[:3]
                n = len(cols)
                r = 7 if n == 1 else (5 if n == 2 else 4)
                gap = 2 if n == 1 else 1
                total = n * (2 * r) + (n - 1) * gap
                x = band_center - total // 2 + r
                for color in cols:
                    # тёмная окантовка + яркий кружок (заметно на любом фоне)
                    cv.create_oval(x - r - 1, yc - r - 1, x + r + 1,
                                   yc + r + 1, fill="#0b0d12", outline="")
                    cv.create_oval(x - r, yc - r, x + r, yc + r,
                                   fill=color, outline="")
                    x += 2 * r + gap

        draw_duo_dots(ally_pairs, "ally", ally_x + col_w + DUO_W // 2,
                      ALLY_COLORS)
        draw_duo_dots(enemy_pairs, "enemy", en_x + col_w + DUO_W // 2,
                      ENEMY_COLORS)

    def _render_sizechart(self, chart, wrap) -> None:
        """Вражеские чемпионы: иконка + круг хитбокса поверх неё (в масштабе).

        Один цвет обводки: круг показывает, во что реально целиться —
        его центр совпадает с центром иконки/модели на земле. У мелких
        (Тимо) круг меньше иконки, у толстых (Чо'Гат) — вылезает за неё.
        """
        units = {"S": 55, "M": 65, "L": 74}
        names = {"S": "мелкий", "M": "обычный", "L": "толстый"}
        scale = 0.30
        ring = "#ffb347"
        entries = list(chart)[:6]
        if not entries:
            return
        col_w = max(54, min(80, int(wrap) // len(entries)))
        rmax = int(units["L"] * scale)
        cy = 6 + rmax
        height = rmax * 2 + 34
        cv = tk.Canvas(self.body, bg=BG, height=height,
                       width=col_w * len(entries), highlightthickness=0)
        cv.pack(anchor="w", pady=(4, 1))
        for i, e in enumerate(entries):
            hb = e.get("hb") or "M"
            r = int(units.get(hb, 65) * scale)
            cx = i * col_w + col_w // 2
            if e.get("icon"):
                photo = self.icons.photo(f"hb{e.get('cid') or 0}",
                                         e["icon"], size=28)
                if photo is not None:
                    cv.create_image(cx, cy, image=photo)
            # круг хитбокса ПОВЕРХ иконки — видно, куда целиться
            cv.create_oval(cx - r, cy - r, cx + r, cy + r,
                           outline=ring, width=2)
            cv.create_text(cx, height - 12,
                           text=f"{str(e.get('name') or '?')[:9]} · "
                                f"{names.get(hb, 'обычный')}",
                           fill=FG, font=("Segoe UI", 7))

    def _ingame_meta_map(self) -> dict:
        """Координаты ног/тела из манифестов data\\models\\ingame\\*manifest*.json.

        Манифесты пишут агенты/скрипты нарезки кадров: foot — центр круга
        коллизии под ногами (доли ширины/высоты PNG), body — рамка чемпиона.
        Если манифеста нет, берутся безопасные значения по умолчанию.
        """
        if hasattr(self, "_ingame_meta"):
            return self._ingame_meta
        from .settings import APP_DIR
        from .scout import norm_champ
        meta: dict = {}
        mdir = APP_DIR / "models" / "ingame"
        try:
            files = sorted(mdir.glob("*manifest*.json"))
        except OSError:
            files = []
        for p in files:
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
            except Exception:                      # noqa: BLE001
                continue
            if isinstance(data, list):
                items = data
            elif isinstance(data, dict):
                items = ([data] if any(k in data for k in ("foot", "key"))
                         else [v for v in data.values()
                               if isinstance(v, dict)])
            else:
                continue
            for it in items:
                if not isinstance(it, dict):
                    continue
                ent: dict = {}
                foot = it.get("foot")
                if isinstance(foot, (list, tuple)) and len(foot) == 2:
                    try:
                        ent["foot"] = (float(foot[0]), float(foot[1]))
                    except (TypeError, ValueError):
                        pass
                body = it.get("body")
                if isinstance(body, (list, tuple)) and len(body) == 4:
                    try:
                        ent["body"] = tuple(float(x) for x in body)
                    except (TypeError, ValueError):
                        pass
                if not ent:
                    continue
                key = it.get("key") or it.get("name") or ""
                if key:
                    meta[norm_champ(key)] = ent
                if it.get("cid"):
                    meta[f"cid{it['cid']}"] = ent
        self._ingame_meta = meta
        return meta

    def _model_orig(self, path):
        """PhotoImage исходного размера (кэш), чтобы не читать PNG каждый раз."""
        if not hasattr(self, "_model_orig_cache"):
            self._model_orig_cache = {}
            self._model_sub_cache = {}
        key = str(path)
        if key not in self._model_orig_cache:
            try:
                self._model_orig_cache[key] = tk.PhotoImage(file=key)
            except Exception:                      # noqa: BLE001
                self._model_orig_cache[key] = None
        return self._model_orig_cache[key]

    def _model_sub(self, path, k: int):
        if not hasattr(self, "_model_sub_cache"):
            self._model_sub_cache = {}
        key = (str(path), int(k))
        cache = self._model_sub_cache
        if key not in cache:
            orig = self._model_orig(path)
            if orig is None:
                cache[key] = None
            else:
                try:
                    cache[key] = orig.subsample(k, k) if k > 1 else orig
                except Exception:                  # noqa: BLE001
                    cache[key] = None
        return cache[key]

    def _model_scale(self, path, num: int, den: int):
        """PhotoImage в масштабе num/den (напр. 2/3: zoom(2) → subsample(3)).

        Tk умеет только целые zoom/subsample, поэтому для «широких» миниатюр
        в портативной колонке (≈100 px из 150) берём 2/3, а не 1/2.
        """
        if not hasattr(self, "_model_scale_cache"):
            self._model_scale_cache = {}
        key = (str(path), int(num), int(den))
        cache = self._model_scale_cache
        if key not in cache:
            orig = self._model_orig(path)
            if orig is None:
                cache[key] = None
            else:
                try:
                    img = orig.zoom(num, num) if num > 1 else orig
                    cache[key] = img.subsample(den, den) if den > 1 else img
                except Exception:                  # noqa: BLE001
                    cache[key] = None
        return cache[key]

    def _render_sizechart(self, chart, wrap, compact: bool = False) -> None:
        """Враги: игровой скриншот чемпиона + зона хитбокса.

        На реальном кадре из клиента (вид сверху, как в игре) подсвечиваем
        полупрозрачным жёлтым овалом площадку коллизии на земле под ногами
        (радиус — реальный Gameplay Radius с LoL Wiki) и ставим точку в её
        центре: туда и надо целиться. Если скриншота чемпиона ещё нет —
        рисуем его иконку с тем же кругом-подсказкой. compact=True — для
        игровой панели скаута: одна строка подписи и меньше отступов.
        """
        from .settings import APP_DIR
        from .scout import hitbox_radius, norm_champ
        mdir = APP_DIR / "models" / "ingame"
        zone = "#ffd24a"
        entries = list(chart)[:5]
        if not entries:
            return
        meta = self._ingame_meta_map()
        avail = max(240, int(wrap) + (28 if compact else 0) - 2)

        # --- находим PNG и масштаб (subsample k), чтобы всё влезло в ширину ---
        rows = []
        for e in entries:
            key = norm_champ(e.get("key") or "")
            cid = e.get("cid") or 0
            path = None
            baked = False
            # Сначала готовая «запечённая» картинка с полупрозрачной зоной
            # (aim/), потом обычный кадр (зоны дорисуем на Canvas).
            cands = []
            if key:
                cands.append((mdir / "aim" / f"{key}.png", True))
                cands.append((mdir / f"{key}.png", False))
            if cid:
                cands.append((mdir / "aim" / f"{cid}.png", True))
                cands.append((mdir / f"{cid}.png", False))
            for cand, is_aim in cands:
                if cand.is_file() and self._model_orig(cand) is not None:
                    path, baked = cand, is_aim
                    break
            ph = self._model_orig(path) if path else None
            info = meta.get(key) or meta.get(f"cid{cid}") or {}
            rows.append({"e": e, "path": path, "ph": ph, "info": info,
                         "key": key, "cid": cid, "baked": baked})

        def plan(kk):
            out = []
            for r in rows:
                ph = r["ph"]
                if ph is not None:
                    iw = max(1, ph.width() // kk)
                    ih = max(1, ph.height() // kk)
                else:
                    iw, ih = 40, 40
                out.append((iw, ih, max(iw + 6, 54)))
            return out

        k = 2
        cols = plan(k)
        while sum(c[2] for c in cols) > avail and k < 5:
            k += 1
            cols = plan(k)
        box_h = max(max(c[1] for c in cols), 46)
        head, cap_h = (2, 26) if compact else (4, 26)
        height = head + box_h + cap_h
        width = sum(c[2] for c in cols)
        cv = tk.Canvas(self.body, bg=BG, height=height, width=width,
                       highlightthickness=0)
        cv.pack(anchor="w", pady=((3, 0) if compact else (4, 1)))

        x = 0
        for r, (iw, ih, cw) in zip(rows, cols):
            e = r["e"]
            cx = x + cw // 2
            rad = e.get("radius")
            try:
                rad = float(rad) if rad is not None \
                    else hitbox_radius(r["key"])
            except (TypeError, ValueError):
                rad = hitbox_radius(r["key"])
            img = self._model_sub(r["path"], k) if r["path"] else None
            if img is not None:
                ix = x + (cw - iw) // 2
                iy = head + (box_h - ih) // 2
                cv.create_image(ix, iy, image=img, anchor="nw")
                if not r.get("baked"):
                    # запасной вариант для сырого кадра без aim/-версии:
                    # дорисовываем зону и точку на Canvas
                    foot = r["info"].get("foot") or (0.5, 0.74)
                    body = r["info"].get("body") or (0.15, 0.08, 0.85, 0.95)
                    fx = ix + max(0.0, min(1.0, float(foot[0]))) * iw
                    fy = iy + max(0.0, min(1.0, float(foot[1]))) * ih
                    bh = max(12.0, (float(body[3]) - float(body[1])) * ih)
                    rx = int(max(11.0, min(iw * 0.47,
                                           bh * 0.34 * rad / 65.0)))
                    ry = int(max(6.0, rx * 0.56))
                    cv.create_oval(fx - rx, fy - ry, fx + rx, fy + ry,
                                   outline=zone, width=2)
                    cv.create_oval(fx - 5, fy - 5, fx + 5, fy + 5,
                                   outline="#ffffff", width=1)
                    cv.create_oval(fx - 3, fy - 3, fx + 3, fy + 3,
                                   fill="#ff3b30", outline="#7a0d08", width=1)
            else:
                cy_i = head + box_h // 2
                if e.get("icon"):
                    ph_icon = self.icons.photo(
                        f"hb{r['cid']}", e["icon"], size=40)
                    if ph_icon is not None:
                        cv.create_image(cx, cy_i, image=ph_icon)
                rr = int(max(12.0, min(30.0, 19.0 * rad / 65.0)))
                cv.create_oval(cx - rr, cy_i - int(rr * 0.6),
                               cx + rr, cy_i + int(rr * 0.6),
                               outline=zone, width=2)
                cv.create_oval(cx - 5, cy_i - 5, cx + 5, cy_i + 5,
                               outline="#ffffff", width=1)
                cv.create_oval(cx - 3, cy_i - 3, cx + 3, cy_i + 3,
                               fill="#ff3b30", outline="#7a0d08", width=1)
            name = str(e.get("name") or "?")
            hb = e.get("hb") or "M"
            if hb == "S":
                cls_word, cls_col = "Small", "#f0603a"
            elif hb == "L":
                cls_word, cls_col = "Big", "#3ddc84"
            else:
                cls_word, cls_col = "Medium", "#f0c040"
            if compact:
                cv.create_text(cx, head + box_h + 1, text=name[:11],
                               fill=FG, font=("Segoe UI", 8, "bold"),
                               anchor="n")
                cv.create_text(cx, head + box_h + 12, text=cls_word,
                               fill=cls_col, font=("Segoe UI", 8, "bold"),
                               anchor="n")
            else:
                cv.create_text(cx, head + box_h + 2, text=name[:11],
                               fill=FG, font=("Segoe UI", 8, "bold"),
                               anchor="n")
                cv.create_text(cx, head + box_h + 13,
                               text=f"{cls_word} · {rad:g}", fill=cls_col,
                               font=("Segoe UI", 8, "bold"), anchor="n")
            x += cw
        notes = [f"{e.get('name')}: {e.get('note')}" for e in entries
                 if e.get("note")]
        for n in notes[:(2 if compact else 4)]:
            tk.Label(self.body, text=n, bg=BG, fg=TONE_MID,
                     font=("Segoe UI", 8 if compact else 7), anchor="w",
                     justify="left", wraplength=wrap).pack(fill="x")

    def _render_status(self, extra) -> None:
        """Виден ли клиент и в какой он фазе.

        Раньше это выяснялось только из текста ошибки, а она звучала одинаково
        и для «клиент не запущен», и для «сейчас не драфт». Теперь состояние
        видно всегда, даже когда драфт читается нормально.
        """
        st = extra.get("status")
        if not st:
            return
        fg = {"ok": TONE_HIGH, "warn": TONE_MID}.get(st.get("level"),
                                                     TONE_LOW)
        row = tk.Frame(self.body, bg=BG)
        row.pack(fill="x", pady=(0, 2))
        tk.Label(row, text="●", bg=BG, fg=fg,
                 font=("Segoe UI", 8)).pack(side="left")
        tk.Label(row, text=st.get("detail", ""), bg=BG, fg=fg,
                 font=("Segoe UI", 8), anchor="w",
                 wraplength=max(160, self._wrap() - 14),
                 justify="left").pack(side="left", fill="x", expand=True)
        if st.get("level") == "error" and st.get("path"):
            tk.Label(row, text="⚙ путь", bg=BG, fg=ACCENT,
                     font=("Segoe UI", 8),
                     cursor="hand2").pack(side="right")

    def _render_role(self, extra) -> None:
        """Какая роль считается сейчас и откуда она взята."""
        role = extra.get("role")
        if not role:
            return
        # В драфте шапка уже начинается с «роль: … · твой ход · 18с» —
        # вторая такая же строка в теле только дублирует её и ест высоту.
        try:
            if str(self.header.cget("text") or "").strip().lower().startswith(
                    "роль:"):
                return
        except Exception:                              # noqa: BLE001
            pass
        from .lcu import ROLE_RU

        auto = extra.get("role_auto", False)
        src = "по драфту" if auto else "вручную"
        manual = extra.get("role_manual", "")
        txt = f"роль: {ROLE_RU.get(role, role)} · {src}"
        if extra.get("role_fallback"):
            txt = f"роль: {ROLE_RU.get(role, role)} · пула нет, взят {manual}"
        tk.Label(self.body, text=txt, bg=BG,
                 fg=ACCENT if auto else MUTED, font=("Segoe UI", 9),
                 anchor="w", wraplength=self._wrap(),
                 justify="left").pack(anchor="w")

    def _board_line(self, title, rows, accent_row=-1) -> None:
        """Строка «наши»/«враги»: позиция + чемпион, пре-пик помечен."""
        from .lcu import ROLE_RU

        parts = []
        for i, r in enumerate(rows):
            name, role, prepick, mine = r
            tag = ROLE_RU.get(role, "?")
            if name:
                cell = f"{tag} {name}"
                if mine:
                    cell += " ◀"
                elif prepick:
                    cell += " ~"
            else:
                cell = f"{tag} —"
            parts.append((i == accent_row, cell))
        line = tk.Frame(self.body, bg=BG)
        line.pack(fill="x")
        tk.Label(line, text=f"{title} ", bg=BG, fg=MUTED,
                 font=("Segoe UI", 8, "bold")).pack(side="left")
        body = " · ".join(c for _, c in parts)
        tk.Label(line, text=body, bg=BG,
                 fg=TONE_MID if prepick else FG,
                 font=("Segoe UI", 8), anchor="w",
                 wraplength=max(160, self._wrap() - 40),
                 justify="left").pack(side="left", fill="x", expand=True)

    def _render_board(self, extra) -> None:
        """Состав обеих команд по ролям: кто уже выбран, кто пре-пик."""
        board = extra.get("board") or {}
        allies = board.get("allies") or []
        enemies = board.get("enemies") or []
        if not allies and not enemies:
            return
        mine_cell = board.get("my_cell", -1)
        self._board_line("наши", allies, accent_row=mine_cell)
        self._board_line("враги", enemies)

    def _render_bans(self, extra) -> None:
        """Баны обеих команд.

        Бан союзников тоже влияет на выбор: предложить пика, которого ваша
        команда сама запретила, бессмысленно.
        """
        bans = extra.get("bans") or {}
        ally = bans.get("ally") or []
        enemy = bans.get("enemy") or []
        if not ally and not enemy:
            return
        parts = []
        if ally:
            parts.append(("наши", ", ".join(ally), MUTED))
        if enemy:
            parts.append(("враги", ", ".join(enemy), TONE_LOW))
        line = tk.Frame(self.body, bg=BG)
        line.pack(fill="x", pady=(2, 0))
        tk.Label(line, text="баны ", bg=BG, fg=MUTED,
                 font=("Segoe UI", 8, "bold")).pack(side="left")
        for i, (who, who_list, fg) in enumerate(parts):
            if i:
                tk.Label(line, text=" · ", bg=BG, fg=MUTED,
                         font=("Segoe UI", 9)).pack(side="left")
            tk.Label(line, text=who, bg=BG, fg=MUTED,
                     font=("Segoe UI", 8)).pack(side="left")
            tk.Label(line, text=who_list, bg=BG, fg=fg,
                     font=("Segoe UI", 8), wraplength=max(140,
                                                          self._wrap() - 60),
                     justify="left").pack(side="left", fill="x",
                                          expand=True)

    def _render_pre_draft(self, extra) -> None:
        """Пока драфт не начался: до 4 мейнов, у каждого 3 строки напротив.

        Для каждого мейна (иконка + имя слева):
          1) баны — мои топ-3 проигрышей ‖ общие топ-3 «кто его бьёт»;
          2) предметы — мои топ-3 больших + ботинки ‖ общие топ-3 + ботинки;
          3) руна — главная по линии.
        Как только драфт начался, extra больше не несёт "pre" — блок уходит.
        """
        pre = extra.get("pre")
        mains = (pre or {}).get("mains") or []
        if not mains:
            return
        box = tk.Frame(self.body, bg=BG)
        box.pack(fill="x", pady=(0, 4))
        tk.Label(box, text="мейны", bg=BG, fg=ACCENT,
                 font=("Segoe UI", 8, "bold")).pack(anchor="w", padx=(2, 0))

        def icon_row(parent, entries, size=17, gap=3):
            for e in entries:
                url = e.get("url") or e.get("icon") or ""
                key = f"d{e.get('item_id') or e.get('cid') or len(url)}{size}"
                photo = self.icons.photo(key, url, size=size) if url else None
                if photo is not None:
                    tk.Label(parent, image=photo, bg=BG).pack(
                        side="left", padx=(0, gap))
                    continue
                tk.Label(parent, text="•", bg=BG, fg=MUTED,
                         font=("Segoe UI", 9)).pack(side="left",
                                                    padx=(0, gap))

        def entry_line(parent, entries, unit: str = "") -> None:
            for e in entries:
                tk.Label(parent, text=e.get("name", ""), bg=BG, fg=FG,
                         font=("Segoe UI", 8)).pack(side="left", padx=(0, 1))
                if e.get("value") is not None:
                    tk.Label(parent, text=f"{e['value']}{unit}", bg=BG,
                             fg=MUTED, font=("Segoe UI", 7)).pack(
                                 side="left", padx=(0, 4))

        for m in mains:
            head = tk.Frame(box, bg=BG)
            head.pack(fill="x", pady=(6, 0))
            # иконка чемпиона — высотой со весь блок из трёх строк (~34px),
            # без растягивания: загружаем квадратной (subsample сохраняет
            # пропорции), поэтому «смазывания» как при size=22 не будет
            photo = self.icons.photo(f"pm{m['cid']}", m.get("icon") or "",
                                     size=34) if m.get("icon") else None
            if photo is not None:
                tk.Label(head, image=photo, bg=BG).pack(side="left",
                                                        anchor="n")
            else:
                tk.Label(head, text="●", bg=BG, fg=MUTED,
                         font=("Segoe UI", 14)).pack(side="left",
                                                     anchor="n")
            side = tk.Frame(head, bg=BG)
            side.pack(side="left", fill="both", expand=True, padx=(6, 0))

            # 1) баны: мои ‖ общие
            # (старая однострочная отрисовка оставлена ниже в истории, но
            # перекрыта новой _render_pre_draft в конце класса)
            r1 = tk.Frame(side, bg=BG)
            r1.pack(fill="x")
            tk.Label(r1, text="баны", bg=BG, fg=MUTED,
                     font=("Segoe UI", 8, "bold")).pack(side="left",
                                                        padx=(0, 4))
            tk.Label(r1, text="мои▸", bg=BG, fg=TONE_HIGH,
                     font=("Segoe UI", 7, "bold")).pack(side="left")
            icon_row(r1, m["mine_bans"], size=17)
            entry_line(r1, m["mine_bans"], "п.")
            if not m["mine_bans"]:
                tk.Label(r1, text="нет данных — добавь аккаунты", bg=BG,
                         fg=MUTED, font=("Segoe UI", 7)).pack(side="left")
            tk.Label(r1, text="‖", bg=BG, fg=MUTED,
                     font=("Segoe UI", 8)).pack(side="left", padx=4)
            tk.Label(r1, text="общие▸", bg=BG, fg=ACCENT,
                     font=("Segoe UI", 7, "bold")).pack(side="left")
            icon_row(r1, m["rival_bans"], size=17)
            entry_line(r1, m["rival_bans"], "%")

            # 2) предметы: мои ‖ общие (ботинки отдельным значком в конце)
            r2 = tk.Frame(side, bg=BG)
            r2.pack(fill="x")
            tk.Label(r2, text="предм", bg=BG, fg=MUTED,
                     font=("Segoe UI", 8, "bold")).pack(side="left",
                                                        padx=(0, 4))
            tk.Label(r2, text="мои▸", bg=BG, fg=TONE_HIGH,
                     font=("Segoe UI", 7, "bold")).pack(side="left")
            icon_row(r2, m["mine_items"], size=17)
            if m["mine_items"] and m.get("mine_boots"):
                tk.Label(r2, text="+", bg=BG, fg=MUTED,
                         font=("Segoe UI", 8)).pack(side="left")
                icon_row(r2, [m["mine_boots"]], size=17)
            entry_line(r2, m["mine_items"], "и")
            if not m["mine_items"]:
                tk.Label(r2, text="нет данных — добавь аккаунты", bg=BG,
                         fg=MUTED, font=("Segoe UI", 7)).pack(side="left")
            tk.Label(r2, text="‖", bg=BG, fg=MUTED,
                     font=("Segoe UI", 8)).pack(side="left", padx=4)
            tk.Label(r2, text="общие▸", bg=BG, fg=ACCENT,
                     font=("Segoe UI", 7, "bold")).pack(side="left")
            icon_row(r2, m["rival_items"], size=17)
            if m["rival_items"] and m.get("rival_boots"):
                tk.Label(r2, text="+", bg=BG, fg=MUTED,
                         font=("Segoe UI", 8)).pack(side="left")
                icon_row(r2, [m["rival_boots"]], size=17)
            entry_line(r2, m["rival_items"], "%")

            # 3) руна: общая по линии
            r3 = tk.Frame(side, bg=BG)
            r3.pack(fill="x")
            tk.Label(r3, text="руна", bg=BG, fg=MUTED,
                     font=("Segoe UI", 8, "bold")).pack(side="left",
                                                        padx=(0, 4))
            rune = m.get("rune")
            if rune:
                icon_row(r3, [rune], size=18)
                tk.Label(r3, text=rune.get("name", ""), bg=BG, fg=FG,
                         font=("Segoe UI", 8)).pack(side="left", padx=(3, 0))
            else:
                tk.Label(r3, text="нет данных", bg=BG, fg=MUTED,
                         font=("Segoe UI", 8)).pack(side="left")

    # ---------- общие элементы сетки иконок 32 px ----------
    # Используются в сводке до драфта (ряды банов/предметов/рун) и в билде
    # пика (руны профиля + мета): ячейка 34×46 (или 34×58, если под
    # процентом мелко пишется число моих игр «434и»), группа из 4 ячеек,
    # руна с малыми рунами в два ряда.
    OC_ICON, OC_CELL_W, OC_UNITS = 32, 34, 4
    OC_GROUP_W = OC_CELL_W * OC_UNITS

    def _oc_empty_cell(self, parent, dash=True, height=46, bg=BG):
        c = tk.Frame(parent, bg=bg, width=self.OC_CELL_W, height=height)
        c.pack(side="left")
        c.pack_propagate(False)
        if dash:
            ph = tk.Frame(c, bg="#0d1017", width=self.OC_ICON,
                          height=self.OC_ICON)
            ph.pack()
            ph.pack_propagate(False)
            tk.Label(c, text="—", bg=bg, fg=MUTED, pady=0,
                     font=("Segoe UI", 8, "bold")).pack()
        return c

    def _oc_cell(self, parent, kind, e, height=46, show_games=False, bg=BG):
        """Одна ячейка: иконка 32 px + процент под ней (или «—»).

        show_games=True (руны профиля): под процентом мелкой строкой число
        моих игр этой руной — «434и».
        """
        ICON = self.OC_ICON
        c = tk.Frame(parent, bg=bg, width=self.OC_CELL_W, height=height)
        c.pack(side="left")
        c.pack_propagate(False)
        url = e.get("url") or e.get("icon") or ""
        rid = (e.get("item_id") or e.get("cid")
               or e.get("rune_id") or 0)
        photo = (self.icons.photo(f"{kind}{rid}_{ICON}", url, size=ICON)
                 if url else None)
        if photo is not None:
            tk.Label(c, image=photo, bg=bg, bd=0,
                     highlightthickness=0).pack()
        else:
            ph = tk.Frame(c, bg="#0d1017", width=ICON, height=ICON)
            ph.pack()
            ph.pack_propagate(False)
        wr = e.get("win_rate")
        try:
            wr = float(wr) if wr is not None else None
        except (TypeError, ValueError):
            wr = None
        if wr is not None and wr > 0:
            txt, fg = f"{round(wr)}%", _tone(wr)
        else:
            txt, fg = "—", MUTED
        tk.Label(c, text=txt, bg=bg, fg=fg, pady=0,
                 font=("Segoe UI", 8, "bold")).pack()
        if show_games:
            # мои игры этой руной — мелко под процентом (как «61и» в билде)
            try:
                g = int(e.get("games") or 0)
            except (TypeError, ValueError):
                g = 0
            if g > 0:
                tk.Label(c, text=f"{g}и", bg=bg, fg=MUTED, pady=0,
                         font=("Segoe UI", 7)).pack()
        # предметы (мои и мета): наведение = имя, клик = копия в магазин
        if kind in ("pi", "ri") and (e.get("item_id") or e.get("copy")):
            self._attach_item_tip(c, e)
        return c

    def _oc_group(self, parent, kind, entries, height=46, show_games=False,
                  bg=BG, units=None):
        units = int(units or self.OC_UNITS)
        g = tk.Frame(parent, bg=bg, width=self.OC_CELL_W * units,
                     height=height)
        g.pack(side="left")
        g.pack_propagate(False)
        items = list(entries or [])[:units]
        if not items:
            self._oc_empty_cell(g, height=height, bg=bg)
            return g
        for e in items:
            self._oc_cell(g, kind, e, height=height, show_games=show_games,
                          bg=bg)
        return g

    def _oc_rune_group(self, parent, kind, entry, height=46, bg=BG):
        """Руна: большая иконка (keystone) с процентом + малые руны
        страницы в два ряда справа (3 руны основной ветки; иконка
        второй ветки + 2 её руны). У личной руны малых нет — только
        keystone."""
        GROUP_W = self.OC_GROUP_W
        g = tk.Frame(parent, bg=bg, width=GROUP_W, height=height)
        g.pack(side="left")
        g.pack_propagate(False)
        if not entry:
            self._oc_empty_cell(g, height=height, bg=bg)
            return g
        self._oc_cell(g, kind, entry, height=height, bg=bg)
        ex = entry.get("extra") or {}
        prim = [r for r in (ex.get("primary_minor") or [])
                if isinstance(r, dict) and (r.get("id") or r.get("url"))]
        subs = [r for r in (ex.get("sub_runes") or [])
                if isinstance(r, dict) and (r.get("id") or r.get("url"))]
        sub_style = ex.get("sub_style") or {}
        has_sub = bool(sub_style.get("url") or sub_style.get("id"))
        if not (prim or subs or has_sub):
            return g
        SM = 20
        area = tk.Frame(g, bg=bg, width=GROUP_W - self.OC_CELL_W,
                        height=height)
        area.pack(side="left", anchor="n")
        area.pack_propagate(False)

        def mini_row(items, top_pad):
            row = tk.Frame(area, bg=bg)
            row.pack(anchor="w", padx=(1, 0), pady=(top_pad, 0))
            for prefix, obj in items:
                url = obj.get("url") or ""
                rid = obj.get("id") or obj.get("rune_id") or 0
                photo = (self.icons.photo(f"{prefix}{rid}_{SM}", url,
                                          size=SM) if url else None)
                if photo is not None:
                    tk.Label(row, image=photo, bg=bg, bd=0,
                             highlightthickness=0).pack(
                                 side="left", padx=(0, 1))
                else:
                    ph = tk.Frame(row, bg="#0d1017", width=SM,
                                  height=SM)
                    ph.pack(side="left", padx=(0, 1))
                    ph.pack_propagate(False)

        if prim:
            mini_row([("sm", r) for r in prim[:3]], 1)
        low = []
        if has_sub:
            low.append(("ss", sub_style))
        low += [("sn", r) for r in subs[:2]]
        if low:
            mini_row(low, 2)
        return g

    def _render_pre_draft(self, extra) -> None:
        """Сводка до драфта: компактная таблица иконок 2× (32 px).

        Слева у каждого мейна — иконка чемпиона и имя; справа три ряда
        («баны», «предм», «руны»). В ряду две группы по 3 иконки (в
        предметах — 3 + ботинки): «профиль (N игр)» (моя история из
        аккаунтов, N — мои игры на этом чемпионе) и «мета». Под каждой
        иконкой — только винрейт в процентах (цвет по винрейту), без
        названий. Ряд рун: в профиле — до 4 больших рун, которыми я играл
        чаще всего, с моим винрейтом и числом моих игр этой руной под ним
        («52%» / «434и»; ряд рун поэтому выше — RUNE_H=58); в мете — одна
        рекомендуемая большая руна и малые руны страницы в два ряда.
        """
        pre = extra.get("pre")
        mains = (pre or {}).get("mains") or []
        if not mains:
            return
        box = tk.Frame(self.body, bg=BG)
        box.pack(fill="x", pady=(0, 4))
        patch = (pre or {}).get("patch") or ""
        mine_games = int((pre or {}).get("mine_games") or 0)
        head_text = f"мейны · патч {patch}" if patch else "мейны"
        if mine_games:
            head_text += f" · мои: {mine_games} игр"
        tk.Label(box, text=head_text,
                 bg=BG, fg=ACCENT, font=("Segoe UI", 9, "bold")).pack(
                     anchor="w", padx=(2, 0))

        # Геометрия: иконки 32 px (в 2 раза больше прежних 16), под ними
        # только процент. Группа — 4 ячейки (3 предмета + ботинки), чтобы
        # колонка «мета» стояла на одной вертикали во всех рядах.
        ICON = 32
        CELL_W, CELL_H = 34, 46
        # Ряд рун выше остальных: у рун профиля под процентом винрейта
        # мелко показано число моих игр этой руной («52%» / «434и»), иначе
        # 8 игр с 88% выглядели бы убедительнее 434 игр с 52%.
        RUNE_H = 58
        UNITS = 4
        GROUP_W = CELL_W * UNITS
        # Колонка чемпиона — шириной с иконку (+поля): длинное имя режется
        # через _fit_text и НЕ распирает блок вправо (жалоба на Nautilus).
        CHAMP_COL = 42
        CHAMP_GAP = 4
        # Подпись банов в три строки: «баны их» / «WR против» / «ВАС»
        # («против» мельче) — максимум ~50 px, а не 70+ как «ПРОТИВ ВАС».
        LABEL_W = 54
        GROUP_GAP = 8

        def spacer(parent, width, height=1):
            f = tk.Frame(parent, bg=BG, width=width, height=height)
            f.pack(side="left")
            f.pack_propagate(False)
            return f

        # ячейки/группы/руны — общие методы (см. _oc_* выше)
        empty_cell = self._oc_empty_cell
        cell = self._oc_cell
        group = self._oc_group
        rune_group = self._oc_rune_group

        def with_boots(items, boots):
            out = list(items or [])[:3]
            if boots:
                out.append(boots)
            return out

        for mi, m in enumerate(mains):
            if mi:
                # Визуальный разделитель секций: без него подпись
                # «профиль (9 игр)» следующего мейна липла к прошлому блоку.
                sep = tk.Frame(box, bg="#2e384b", height=1)
                sep.pack(fill="x", pady=(6, 0))
                sep._oc_sep = True
            blk = tk.Frame(box, bg=BG)
            blk.pack(fill="x", pady=(3 if mi else 3, 0))
            ccol = tk.Frame(blk, bg=BG, width=CHAMP_COL, height=58)
            ccol.pack(side="left", anchor="n")
            ccol.pack_propagate(False)
            photo = (self.icons.photo(f"pm{m['cid']}",
                                      m.get("icon") or "", size=32)
                     if m.get("icon") else None)
            if photo is not None:
                tk.Label(ccol, image=photo, bg=BG, bd=0,
                         highlightthickness=0).pack()
            else:
                ph = tk.Frame(ccol, bg="#0d1017", width=32, height=32)
                ph.pack()
                ph.pack_propagate(False)
            # Имя — не шире иконки/колонки: обрезаем с «…», чтобы не двигать
            # весь ряд вправо (Nautilus и длинные имена при другом DPI).
            nm, nsz, _nw = self._fit_text(
                m.get("name", ""), CHAMP_COL - 2, sizes=(8, 7),
                weight="bold")
            tk.Label(ccol, text=nm, bg=BG, fg=FG,
                     font=("Segoe UI", nsz, "bold")).pack(pady=(1, 0))
            right = tk.Frame(blk, bg=BG)
            right.pack(side="left", fill="x", expand=True,
                       padx=(CHAMP_GAP, 0))
            # Шапка колонок у каждого мейна: «профиль (N игр)» — сколько
            # моих игр именно на этом чемпионе/роли посчитано в профиле.
            cg = int(m.get("champ_games") or 0)
            cap = tk.Frame(right, bg=BG)
            cap.pack(fill="x")
            spacer(cap, LABEL_W, 13)
            h1 = tk.Frame(cap, bg=BG, width=GROUP_W, height=13)
            h1.pack(side="left")
            h1.pack_propagate(False)
            tk.Label(h1, text=f"профиль ({cg} {_igr_word(cg)})",
                     bg=BG, fg=TONE_HIGH,
                     font=("Segoe UI", 8, "bold"), bd=0, padx=0,
                     pady=0).place(x=2, rely=0.5, anchor="w")
            spacer(cap, GROUP_GAP, 13)
            h2 = tk.Frame(cap, bg=BG, width=GROUP_W, height=13)
            h2.pack(side="left")
            h2.pack_propagate(False)
            tk.Label(h2, text="мета", bg=BG, fg=ACCENT,
                     font=("Segoe UI", 8, "bold"), bd=0, padx=0,
                     pady=0).place(x=2, rely=0.5, anchor="w")

            rows = (
                ("баны", "pb", "rb",
                 m.get("mine_bans") or [], m.get("rival_bans") or []),
                ("предм", "pi", "ri",
                 with_boots(m.get("mine_items"), m.get("mine_boots")),
                 with_boots(m.get("rival_items"), m.get("rival_boots"))),
                ("руны", "pr", "rr",
                 m.get("my_runes") or [],
                 [m["rune"]] if m.get("rune") else []),
            )
            for tag, pkind, mkind, mine, meta in rows:
                row_h = RUNE_H if tag == "руны" else CELL_H
                row = tk.Frame(right, bg=BG)
                row.pack(fill="x", pady=(1, 0))
                lf = tk.Frame(row, bg=BG, width=LABEL_W, height=row_h)
                lf.pack(side="left")
                lf.pack_propagate(False)
                if tag == "баны":
                    # «баны их» / «WR против» / «ВАС»: «против» мельче,
                    # поэтому подпись влезает в 54 px и не двигает ряды.
                    l1 = tk.Frame(lf, bg=BG)
                    l1.pack(anchor="w")
                    tk.Label(l1, text="баны", bg=BG, fg=MUTED,
                             font=("Segoe UI", 8, "bold"), bd=0, padx=0,
                             pady=0).pack(side="left")
                    tk.Label(l1, text="их", bg=BG, fg=MUTED,
                             font=("Segoe UI", 8, "bold"), bd=0, padx=0,
                             pady=0).pack(side="left", padx=(3, 0))
                    l2 = tk.Frame(lf, bg=BG)
                    l2.pack(anchor="w")
                    tk.Label(l2, text="WR", bg=BG, fg=MUTED,
                             font=("Segoe UI", 8, "bold"), bd=0, padx=0,
                             pady=0).pack(side="left")
                    tk.Label(l2, text="против", bg=BG, fg=MUTED,
                             font=("Segoe UI", 7), bd=0, padx=0,
                             pady=0).pack(side="left", padx=(3, 0))
                    tk.Label(lf, text="ВАС", bg=BG, fg=MUTED,
                             font=("Segoe UI", 8, "bold"), bd=0, padx=0,
                             pady=0).pack(anchor="w")
                else:
                    tk.Label(lf, text=tag, bg=BG, fg=MUTED,
                             font=("Segoe UI", 8, "bold")).place(
                                 x=0, rely=0.5, anchor="w")
                if tag == "руны":
                    # Профиль — до 4 больших рун, которыми я играл чаще всего
                    # (с моим винрейтом и числом моих игр этой руной под ним);
                    # мета — одна рекомендуемая большая + малые в два ряда.
                    group(row, pkind, list(mine or [])[:4], height=RUNE_H,
                          show_games=True)
                    spacer(row, GROUP_GAP, RUNE_H)
                    rune_group(row, mkind, meta[0] if meta else None,
                               height=RUNE_H)
                else:
                    group(row, pkind, mine)
                    spacer(row, GROUP_GAP, CELL_H)
                    group(row, mkind, meta)

    def _render_ban_advice(self, extra) -> None:
        """Кого банить: компактные две группы иконок без текстовых строк.

        Слева «мета» — топ-3 по мете против твоего пула, справа «мои» —
        топ-3 твоих личных проигрышей. Под каждой иконкой процент = винрейт
        СОПЕРНИКА против тебя (в мете — против твоего пула, в «моих» — по
        твоим матчам). Раньше на каждого были высокие строки с пояснениями
        («бьёт твой пул на 7% выше 50», «проигрышей 13/26») — блок занимал
        ~190 px; теперь ~70 px.
        """
        advice = (extra.get("ban_advice") or [])[:3]
        personal = (extra.get("personal_bans") or [])[:3]
        if not advice and not personal:
            return
        box_bg = "#1a2130"
        box = tk.Frame(self.body, bg=box_bg)
        box.pack(fill="x", pady=(4, 2))
        head = tk.Frame(box, bg=box_bg)
        head.pack(fill="x", padx=6, pady=(3, 0))
        tk.Label(head, text="кого банить", bg=box_bg, fg=ACCENT,
                 font=("Segoe UI", 8, "bold")).pack(side="left")
        tk.Label(head, text="  ИХ WR ПРОТИВ ТЕБЯ", bg=box_bg, fg=MUTED,
                 font=("Segoe UI", 8, "bold")).pack(side="left")
        cols = tk.Frame(box, bg=box_bg)
        cols.pack(fill="x", padx=6, pady=(1, 4))
        icon_sz, cell_w, cell_h = 28, 31, 40

        def add_group(parent, title, entries, kind, fg_title):
            col = tk.Frame(parent, bg=box_bg)
            col.pack(side="left")
            tk.Label(col, text=title, bg=box_bg, fg=fg_title,
                     font=("Segoe UI", 8, "bold")).pack(anchor="w")
            row = tk.Frame(col, bg=box_bg)
            row.pack(anchor="w")
            if not entries:
                tk.Label(row, text="—", bg=box_bg, fg=MUTED,
                         font=("Segoe UI", 8)).pack(anchor="w")
                return
            for e in entries[:3]:
                c = tk.Frame(row, bg=box_bg, width=cell_w, height=cell_h)
                c.pack(side="left")
                c.pack_propagate(False)
                url = e.get("icon") or ""
                cid = e.get("cid") or 0
                photo = (self.icons.photo(f"{kind}{cid}_{icon_sz}", url,
                                          size=icon_sz)
                         if url and cid else None)
                if photo is not None:
                    tk.Label(c, image=photo, bg=box_bg, bd=0,
                             highlightthickness=0).pack()
                else:
                    ph = tk.Frame(c, bg="#0d1017", width=icon_sz,
                                  height=icon_sz)
                    ph.pack()
                    ph.pack_propagate(False)
                wr = e.get("win_rate")
                try:
                    wr = float(wr) if wr is not None else None
                except (TypeError, ValueError):
                    wr = None
                if wr is not None and wr > 0:
                    txt, fg = f"{round(wr)}%", _tone(wr)
                else:
                    txt, fg = "—", MUTED
                tk.Label(c, text=txt, bg=box_bg, fg=fg, pady=0,
                         font=("Segoe UI", 7, "bold")).pack()

        if advice:
            add_group(cols, "мета", advice, "ba", ACCENT)
        if advice and personal:
            sp = tk.Frame(cols, bg=box_bg, width=16, height=1)
            sp.pack(side="left")
            sp.pack_propagate(False)
        if personal:
            add_group(cols, "мои", personal, "bp", TONE_HIGH)

    def _render_footer(self, extra=None) -> None:
        """Нижний бар: свежесть данных и ход обновления.

        Пара «данные/лига» отвечает на вопрос «не устарел ли расчёт», строка
        с прогрессом — «делает ли фон сейчас что-то». Раньше было только
        «обновляю статистику» текстом без дат и чисел, поэтому запущенный
        сразу после патча синк выглядел как молчащее приложение.
        """
        from .version import VERSION

        footer = (extra or {}).get("footer") or {}
        if footer:
            data_patch = str(footer.get("data_patch") or "—")
            league_patch = str(footer.get("league_patch") or "—")
            running = bool(footer.get("running"))
            fresh = bool(data_patch != "—" and data_patch == league_patch)
            stage = footer.get("stage") or "обновляю статистику…"
            if stage.strip() and footer.get("net") is not False:
                stage = "⬇ OP.GG · " + stage
            try:
                done, total = int(footer.get("done") or 0), \
                    int(footer.get("total") or 0)
            except (TypeError, ValueError):
                done = total = 0
            try:
                eta = int(footer.get("eta") or 0)
            except (TypeError, ValueError):
                eta = 0

            bar = tk.Frame(self.body, bg=BG)
            bar.pack(fill="x", pady=(4, 0))
            if data_patch != "—" or league_patch != "—":
                row = tk.Frame(bar, bg=BG)
                row.pack(fill="x")
                tk.Label(row, text="данные ", bg=BG, fg=MUTED,
                         font=("Segoe UI", 8)).pack(side="left")
                fg = ACCENT if fresh else TONE_LOW
                tk.Label(row, text=data_patch, bg=BG, fg=fg,
                         font=("Segoe UI", 8, "bold")).pack(side="left")
                tk.Label(row, text="  лига ", bg=BG, fg=MUTED,
                         font=("Segoe UI", 8)).pack(side="left")
                tk.Label(row, text=league_patch, bg=BG, fg=fg,
                         font=("Segoe UI", 8, "bold")).pack(side="left")
                if not fresh and not running:
                    tk.Label(row, text="  ⚡ обнови", bg=BG, fg=TONE_LOW,
                             font=("Segoe UI", 8, "bold")).pack(side="left")
            reason = footer.get("stale_reason")
            if reason and not running:
                tk.Label(bar, text=str(reason), bg=BG, fg=TONE_MID,
                         font=("Segoe UI", 8), anchor="w",
                         wraplength=self._wrap(),
                         justify="left").pack(anchor="w", pady=(2, 0))
            if running:
                tk.Label(bar, text=stage, bg=BG, fg=MUTED,
                         font=("Segoe UI", 8), anchor="w",
                         wraplength=self._wrap(),
                         justify="left").pack(anchor="w")
                # Без таймера start(): бар пересоздаётся на каждый рендер,
                # а внутренний after() снесённого виджета роняет Tcl-ошибку.
                # Нет счётчиков (фаза пула) — полоса просто стоит пустой,
                # стадию показывает текст выше.
                pbar = ttk.Progressbar(bar, maximum=max(total, 1),
                                       value=done,
                                       length=max(160, self._wrap() - 20))
                pbar.pack(fill="x", pady=(2, 0))
                if total:
                    right = f"{done}/{total}"
                    if running and eta:
                        if eta >= 60:
                            right += f" · осталось ≈{eta // 60}:{eta % 60:02d}"
                        else:
                            right += f" · осталось ≈{eta} сек"
                    tk.Label(bar, text=right, bg=BG, fg=MUTED,
                             font=("Segoe UI", 7)).pack(anchor="e")

        tk.Label(self.body, text=f"v{VERSION}", bg=BG, fg="#4a5262",
                 font=("Segoe UI", 7)).pack(anchor="e", pady=(6, 0))

    # ---------- предметы и руны билда (драфт, игровая панель, портатив) ----------
    def _item_cell(self, parent, kind, e, icon_sz, cell_w, cell_h, bg=BG,
                   has_wr=True, show_games=False):
        """Ячейка предмета: иконка + винрейт (+ число моих игр для «моих»).

        У «меты» и «линии» под иконкой только винрейт (у линии его нет);
        у «моих» предметов под процентом мелко число моих игр этой вещью —
        «61и». Наведение/клик — подсказка и копирование в магазин.
        """
        c = tk.Frame(parent, bg=bg, width=cell_w, height=cell_h)
        c.pack(side="left")
        c.pack_propagate(False)
        iid = e.get("item_id") or 0
        url = e.get("url") or ""
        photo = (self.icons.photo(f"{kind}{iid}_{icon_sz}", url,
                                  size=icon_sz)
                 if url and iid else None)
        if photo is not None:
            tk.Label(c, image=photo, bg=bg, bd=0,
                     highlightthickness=0).pack()
        else:
            ph = tk.Frame(c, bg="#0d1017", width=icon_sz, height=icon_sz)
            ph.pack()
            ph.pack_propagate(False)
        if has_wr:
            wr = e.get("win_rate")
            try:
                wr = float(wr) if wr is not None else None
            except (TypeError, ValueError):
                wr = None
            if wr is not None and 0 < wr <= 1:
                wr *= 100.0
            if wr is not None and wr > 0:
                txt, fg = f"{round(wr)}%", _tone(wr)
            else:
                txt, fg = "—", MUTED
            tk.Label(c, text=txt, bg=bg, fg=fg, pady=0,
                     font=("Segoe UI", 8, "bold")).pack()
            if show_games:
                try:
                    g = int(e.get("games") or 0)
                except (TypeError, ValueError):
                    g = 0
                if g > 0:
                    tk.Label(c, text=f"{g}и", bg=bg, fg=MUTED, pady=0,
                             font=("Segoe UI", 7)).pack()
        # наведение = имя, клик = копировать в магазин
        self._attach_item_tip(c, e)
        return c

    def _item_groups(self, build):
        """Группы предметов: (подпись, kind, entries, units, has_wr,
        show_games, цвет подписи)."""
        main_items = list(build.get("items") or [])
        boots = build.get("boots")
        meta_items = main_items + ([boots] if boots else [])
        personal = list(build.get("personal") or [])
        line_meta = list(build.get("meta") or [])
        my_title = "мои"
        pg = build.get("personal_games")
        if pg is not None:
            try:
                pg = int(pg)
                my_title = f"мои ({pg} {_igr_word(pg)})"
            except (TypeError, ValueError):
                pass
        groups = []
        if meta_items:
            groups.append(("мета", "bi", meta_items[:4], 4, True, False,
                           ACCENT))
        if personal:
            groups.append((my_title, "bp", personal[:3], 3, True, True,
                           TONE_HIGH))
        if line_meta:
            groups.append(("линия", "bl", line_meta[:3], 3, False, False,
                           MUTED))
        return groups

    def _render_item_groups(self, parent, build, bg=BG, gap=8, icon_sz=32,
                            cell_w=34, cell_h=58, cap_sz=8):
        """Три группы предметов в одну строку: «мета» (op.gg, 3 + ботинки),
        «мои (N игр)» (личная история) и «линия» (lolalytics, без %)."""
        groups = self._item_groups(build)
        if not groups:
            return
        cap = tk.Frame(parent, bg=bg)
        cap.pack(fill="x", pady=(1, 0))
        cells = tk.Frame(parent, bg=bg)
        cells.pack(fill="x")
        for gi, (title, kind, items, units, has_wr, show_games,
                 fg_title) in enumerate(groups):
            if gi:
                sp1 = tk.Frame(cap, bg=bg, width=gap, height=13)
                sp1.pack(side="left")
                sp1.pack_propagate(False)
                sp2 = tk.Frame(cells, bg=bg, width=gap, height=cell_h)
                sp2.pack(side="left")
                sp2.pack_propagate(False)
            cholder = tk.Frame(cap, bg=bg, width=units * cell_w, height=13)
            cholder.pack(side="left")
            cholder.pack_propagate(False)
            # подписи групп («мета», «мои (N игр)», «линия») — 8 pt bold,
            # как «баны» в сводке, а не мелкий 7 pt
            tk.Label(cholder, text=title, bg=bg, fg=fg_title,
                     font=("Segoe UI", cap_sz, "bold"), bd=0, padx=0,
                     pady=0).place(x=2, rely=0.5, anchor="w")
            g = tk.Frame(cells, bg=bg, width=units * cell_w, height=cell_h)
            g.pack(side="left")
            g.pack_propagate(False)
            for e in items[:units]:
                self._item_cell(g, kind, e, icon_sz, cell_w, cell_h, bg=bg,
                                has_wr=has_wr, show_games=show_games)

    def _render_pick_runes(self, parent, build) -> None:
        """Руны для экрана пика: «профиль (N игр)» — мои частые руны с
        винрейтом и числом игр, «мета» — рекомендуемая руна OP.GG с малыми
        рунами в два ряда. После пика в клиенте выбирают руны — теперь они
        видны и в оверлее, а не только в сводке до драфта."""
        mine = list(build.get("my_runes") or [])[:4]
        meta = build.get("rune")
        if not mine and not meta:
            return
        RUNE_H = 58
        GROUP_W = self.OC_GROUP_W
        LABEL_W, GAP = 54, 8
        cg = build.get("champ_games")
        try:
            cg = int(cg or 0)
        except (TypeError, ValueError):
            cg = 0
        if cg <= 0:
            try:
                cg = int(build.get("personal_games") or 0)
            except (TypeError, ValueError):
                cg = 0
        cap = tk.Frame(parent, bg=BG)
        cap.pack(fill="x", pady=(4, 0))
        sp = tk.Frame(cap, bg=BG, width=LABEL_W, height=13)
        sp.pack(side="left")
        sp.pack_propagate(False)
        h1 = tk.Frame(cap, bg=BG, width=GROUP_W, height=13)
        h1.pack(side="left")
        h1.pack_propagate(False)
        tk.Label(h1, text=f"профиль ({cg} {_igr_word(cg)})", bg=BG,
                 fg=TONE_HIGH, font=("Segoe UI", 8, "bold"), bd=0, padx=0,
                 pady=0).place(x=2, rely=0.5, anchor="w")
        sp2 = tk.Frame(cap, bg=BG, width=GAP, height=13)
        sp2.pack(side="left")
        sp2.pack_propagate(False)
        h2 = tk.Frame(cap, bg=BG, width=GROUP_W, height=13)
        h2.pack(side="left")
        h2.pack_propagate(False)
        tk.Label(h2, text="мета", bg=BG, fg=ACCENT,
                 font=("Segoe UI", 8, "bold"), bd=0, padx=0,
                 pady=0).place(x=2, rely=0.5, anchor="w")
        row = tk.Frame(parent, bg=BG)
        row.pack(fill="x", pady=(1, 0))
        lf = tk.Frame(row, bg=BG, width=LABEL_W, height=RUNE_H)
        lf.pack(side="left")
        lf.pack_propagate(False)
        tk.Label(lf, text="руны", bg=BG, fg=MUTED,
                 font=("Segoe UI", 8, "bold")).place(x=0, rely=0.5,
                                                     anchor="w")
        self._oc_group(row, "pr", mine, height=RUNE_H, show_games=True)
        gap = tk.Frame(row, bg=BG, width=GAP, height=RUNE_H)
        gap.pack(side="left")
        gap.pack_propagate(False)
        self._oc_rune_group(row, "rr", meta, height=RUNE_H)

    def _render_ingame_items(self, build) -> None:
        """Предметы моего чемпиона в игре — под полосой хитбоксов.

        Те же три группы, что в драфте («мета» / «мои (N игр)» / «линия»),
        с подсказкой и копированием в магазин по клику: после входа в игру
        блок пика пропадает, а скопировать предмет всё ещё нужно.
        """
        if not build:
            return
        from .lcu import ROLE_RU
        box = tk.Frame(self.body, bg=BG)
        box.pack(fill="x", pady=(4, 0))
        role = str(build.get("role") or "")
        title = f"предметы · {build.get('name') or ''}"
        if role:
            title += f" · {ROLE_RU.get(role, role)}"
        tk.Label(box, text=title, bg=BG, fg=ACCENT,
                 font=("Segoe UI", 8, "bold")).pack(anchor="w")
        self._render_item_groups(box, build)

    def _render_build(self, build) -> None:
        """Блок предметов и рун для пика (компактная сетка 32 px).

        Предметы — три группы в один ряд: «мета» (op.gg, до 3 предметов +
        ботинки), «мои» (личная история) и «линия» (мета lolalytics по
        линии). Под процентом у «моих» предметов мелко число моих игр этой
        вещью («61и»); у «меты» только процент, у «линии» процента нет.
        Ниже — руны: профиль (мои частые руны с винрейтом и числом игр) и
        мета (рекомендуемая руна с малыми рунами).
        """
        if not build:
            return
        tag = "пик" if build.get("locked") else "наведение"
        locked = bool(build.get("locked"))
        box = tk.Frame(self.body, bg=BG)
        box.pack(fill="x", pady=(4, 2))
        tk.Label(box, text=f"{build.get('name') or ''} · {tag}", bg=BG,
                 fg=ACCENT if locked else MUTED,
                 font=("Segoe UI", 9, "bold")).pack(anchor="w")
        self._render_item_groups(box, build)
        self._render_pick_runes(box, build)
        # Ситуативные подсказки под драфт (если враги уже видны) — одной
        # строкой мелким шрифтом, без «почему» простынёй.
        notes = build.get("situational") or []
        if notes:
            tag_txt = {"anti_heal": "антихил", "anti_shield": "щиты",
                       "vs_ap": "мат. состав", "vs_ad": "физ. состав"}
            sub = tk.Frame(self.body, bg=BG)
            sub.pack(fill="x", pady=(0, 2))
            tk.Label(sub, text="под драфт ", bg=BG, fg=ACCENT,
                     font=("Segoe UI", 7, "bold")).pack(side="left",
                                                        padx=(6, 0))
            parts = []
            for note in notes:
                head = tag_txt.get(note.get("tag"), note.get("tag", ""))
                parts.append(f"{head}: {note.get('item', '')}")
            tk.Label(sub, text=" · ".join(parts), bg=BG, fg=TONE_HIGH,
                     font=("Segoe UI", 7), anchor="w").pack(
                         side="left", fill="x", expand=True)

    def _render_tiles(self, picks, start_rank: int = 1) -> None:
        """Кандидаты пика — компактные плитки по 4 в ряд.

        В плитке только суть: иконка чемпиона 40 px, имя (ужимается по
        ширине), винрейт под ней (цвет по _tone) и номер в углу. Забаненные
        помечаются красным именем и словом «забанен». Длинные подзаголовки
        («сильнее всего с Urgot», «плохо вписывается в состав») убраны —
        из-за них экран пика вырастал почти вдвое.
        """
        if not picks:
            return
        per_row = 4
        tile_w, tile_h = 88, 72
        tile_bg = "#141a25"
        show_icons = self.config.show.get("icons", True)
        grid = tk.Frame(self.body, bg=BG)
        grid.pack(fill="x", pady=(2, 2))
        for idx, p in enumerate(picks):
            r, c = divmod(idx, per_row)
            banned = bool(getattr(p, "banned_by_enemy", False)
                          or getattr(p, "banned_by_ally", False))
            wr = (None if (not getattr(p, "data_ok", True) or banned)
                  else getattr(p, "est_winrate", None))
            color = _tone(wr)
            tile = tk.Frame(grid, bg=tile_bg, width=tile_w, height=tile_h)
            tile.grid(row=r, column=c, padx=(0, 5), pady=2)
            tile.grid_propagate(False)
            tk.Frame(tile, bg=color, width=2, height=tile_h).pack(
                side="left", fill="y")
            inner = tk.Frame(tile, bg=tile_bg)
            inner.pack(side="left", fill="both", expand=True)
            tk.Label(tile, text=f"#{start_rank + idx}", bg=tile_bg,
                     fg="#5a6478", font=("Consolas", 7)).place(x=6, y=1)
            img = (self.icons.photo(p.cid, p.icon, ICON_PX)
                   if show_icons else None)
            if img is not None:
                tk.Label(inner, image=img, bg=tile_bg, bd=0,
                         highlightthickness=0).pack(pady=(1, 0))
            else:
                ph = tk.Frame(inner, bg="#0d1017", width=ICON_PX,
                              height=ICON_PX)
                ph.pack(pady=(1, 0))
                ph.pack_propagate(False)
            nm, nsz, _w = self._fit_text(
                p.name, tile_w - 14, sizes=(8, 7), weight="bold")
            tk.Label(inner, text=nm, bg=tile_bg,
                     fg=TONE_LOW if banned else FG,
                     font=("Segoe UI", nsz, "bold")).pack(pady=(1, 0))
            if banned:
                txt, fg = "забанен", TONE_LOW
            elif wr is None:
                txt, fg = "—", MUTED
            else:
                txt, fg = f"{wr:.1f}%", color
            tk.Label(inner, text=txt, bg=tile_bg, fg=fg,
                     font=("Segoe UI", 8, "bold")).pack()


def _subtitle(p) -> str:
    bits = []
    if p.banned_by_enemy:
        bits.append("забанен врагами")
    elif p.banned_by_ally:
        bits.append("забанен нами")
    elif p.ban_risk >= 15:
        bits.append(f"банят {p.ban_risk:.0f}%")
    if p.notes:
        bits.extend(p.notes)
    if p.confidence < 0.5 and p.data_ok:
        bits.append(f"данных {p.confidence_pct}%")
    return " · ".join(bits[:3])
