import ctypes
import io
import json
import math
import os
import queue
import sys
import threading
import time
import tkinter as tk

from gtts import gTTS
import pygame

if sys.platform == "win32":
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass

# --- Configuration ---
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
VOCAB_PATH = os.path.join(BASE_DIR, "vocab.json")
DEFAULT_LANG = "en"

DWELL_SECONDS = 0.90     # Hover duration required to activate a tile
GRACE_SECONDS = 0.15     # Brief exit tolerance before resetting dwell progress
GAP_PX = 20              # Spacing between vocabulary tiles
KEY_GAP_PX = 10          # Tighter spacing so 36 keyboard tiles fit cleanly on one screen
FPS_MS = 16              # ~60 Hz UI refresh

LANGUAGES = {
    "en": {
        "button_label": "English",
        "tts_lang": "en",
        "rtl": False,
        "speak": "SPEAK",
        "clear": "CLEAR",
        "backspace": "BACK",
        "auto_speak_on": "AUTO-SPEAK:\nON",
        "auto_speak_off": "SILENT\nBUILD",
        "translate_on": "PHRASE:\nTRANSLATE",
        "translate_off": "PHRASE:\nMIX LANGS",
        "keyboard_on": "VOCAB\nGRID",
        "keyboard_off": "KEYBOARD",
        "space": "SPACE",
        "more_cats": "MORE",
        "prev_page": "← PREV",
        "next_page": "NEXT →",
        "placeholder": "Click or hover over tiles to build a phrase...",
        # 30 single-cell keys + 1 wide SPACE key (6 cols) = 36 grid slots (4x9)
        "alphabet": list("ABCDEFGHIJKLMNOPQRSTUVWXYZ.,?!"),
    },
    "he": {
        "button_label": "עברית",
        "tts_lang": "iw",
        "rtl": True,
        "speak": "דבר",
        "clear": "נקה",
        "backspace": "מחק",
        "auto_speak_on": "הקראה:\nפעיל",
        "auto_speak_off": "בנייה\nשקטה",
        "translate_on": "משפט:\nתרגם הכל",
        "translate_off": "משפט:\nשלב שפות",
        "keyboard_on": "לוח\nמילים",
        "keyboard_off": "מקלדת",
        "space": "רווח",
        "more_cats": "עוד",
        "prev_page": "הקודם →",
        "next_page": "← הבא",
        "placeholder": "לחצו או העבירו את הסמן על הלחצנים לבניית משפט...",
        # 30 single-cell keys + 1 wide SPACE key (6 cols) = 36 grid slots (4x9)
        "alphabet": list("אבגדהוזחטיכלמנסעפצקרשתךםןףץ.,?"),
    },
    "ru": {
        "button_label": "Русский",
        "tts_lang": "ru",
        "rtl": False,
        "speak": "СКАЗАТЬ",
        "clear": "ОЧИСТИТЬ",
        "backspace": "НАЗАД",
        "auto_speak_on": "ОЗВУЧКА:\nВКЛ",
        "auto_speak_off": "ТИХИЙ\nРЕЖИМ",
        "translate_on": "ФРАЗА:\nПЕРЕВОД",
        "translate_off": "ФРАЗА:\nСМЕШАТЬ",
        "keyboard_on": "СЛОВАРЬ",
        "keyboard_off": "КЛАВИАТУРА",
        "space": "ПРОБЕЛ",
        "more_cats": "ЕЩЁ",
        "prev_page": "← НАЗАД",
        "next_page": "ДАЛЕЕ →",
        "placeholder": "Нажмите или наведите курсор на кнопки для фразы...",
        # 33 Russian letters + 1 wide SPACE key (3 cols) = 36 grid slots (4x9)
        "alphabet": list("АБВГДЕЁЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯ"),
    },
}

LANG_ORDER = ["en", "he", "ru"]


class SpeechEngine:
    """Runs gTTS synthesis + pygame-ce playback with in-memory audio caching."""

    def __init__(self):
        pygame.mixer.init()
        self._queue: queue.Queue[tuple[str, str] | None] = queue.Queue()
        self._cache: dict[tuple[str, str], bytes] = {}
        self._thread = threading.Thread(target=self._worker, daemon=True)
        self._thread.start()

    def speak(self, text: str, tts_lang: str):
        cleaned = text.strip()
        if cleaned:
            self._queue.put((cleaned, tts_lang))

    def shutdown(self):
        self._queue.put(None)

    def _worker(self):
        while True:
            item = self._queue.get()
            if item is None:
                break
            text, tts_lang = item
            try:
                key = (tts_lang, text)
                if key not in self._cache:
                    buf = io.BytesIO()
                    gTTS(text=text, lang=tts_lang, slow=False).write_to_fp(buf)
                    self._cache[key] = buf.getvalue()

                audio_stream = io.BytesIO(self._cache[key])
                pygame.mixer.music.load(audio_stream, "mp3")
                pygame.mixer.music.play()
                while pygame.mixer.music.get_busy():
                    pygame.time.Clock().tick(20)
                pygame.mixer.music.unload()
            except Exception as exc:
                print(f"[TTS Error] {exc}")


class DwellTile:
    """Interactive canvas tile supporting both immediate click/tap and dwell selection."""

    def __init__(self, tile_id: str, action_type: str, payload: dict, bg: str, col_span: int = 1):
        self.tile_id = tile_id
        self.action_type = action_type
        self.payload = payload
        self.bg = bg
        self.col_span = col_span
        self.rect = (0, 0, 0, 0)

        self.dwell_elapsed = 0.0
        self.outside_elapsed = 0.0
        self.locked_until_exit = False
        self.flash_until = 0.0

    def contains(self, x: int, y: int) -> bool:
        x1, y1, x2, y2 = self.rect
        return x1 <= x <= x2 and y1 <= y <= y2

    @property
    def progress(self) -> float:
        return min(1.0, self.dwell_elapsed / DWELL_SECONDS)


class TrilingualAACApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("Trilingual AAC")
        self.root.configure(bg="#0F172A")
        self.root.attributes("-fullscreen", True)
        self.root.bind("<Escape>", lambda _e: self.on_close())

        self.categories = self._load_vocab(VOCAB_PATH)
        self.active_cat_idx = 0
        self.cat_page_idx = 0
        self.word_page_idx = 0

        self.lang = DEFAULT_LANG
        self.speak_on_select = True
        self.translate_phrase = True
        self.keyboard_mode = False

        self.sentence_tokens: list[dict] = []
        self.speech = SpeechEngine()
        self.last_tick = time.monotonic()

        self.canvas = tk.Canvas(root, bg="#0F172A", highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Button-1>", self._on_canvas_click)
        self.root.bind("<Key>", self._on_physical_keypress)

        self.lang_tiles: list[DwellTile] = []
        self.action_tiles: list[DwellTile] = []
        self.grid_tiles: list[DwellTile] = []
        self._rebuild_tiles()

        self.root.update_idletasks()
        self._layout_tiles()
        self.canvas.bind("<Configure>", lambda _e: self._layout_tiles())

        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.after(FPS_MS, self._update_loop)

    @staticmethod
    def _load_vocab(path: str) -> list[dict]:
        if not os.path.exists(path):
            raise FileNotFoundError(f"Could not find {path}.")
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)["categories"]

    def _on_canvas_click(self, event: tk.Event):
        now = time.monotonic()
        for tile in self.all_tiles:
            if tile.action_type == "noop":
                continue
            if tile.contains(event.x, event.y):
                self._trigger_tile(tile, now)
                break

    def _on_physical_keypress(self, event: tk.Event):
        """Also allows direct physical keyboard typing when available."""
        if event.keysym == "BackSpace":
            self._backspace_token()
        elif event.keysym == "Return":
            self._speak_full_phrase()
        elif event.keysym == "space":
            self._commit_custom_space()
        elif event.char and event.char.isprintable():
            self._append_char(event.char)

    def _total_cat_pages(self) -> int:
        if len(self.categories) <= 4:
            return 1
        return max(1, math.ceil(len(self.categories) / 3))

    def _total_word_pages(self) -> int:
        items = self.categories[self.active_cat_idx]["items"]
        if len(items) <= 8:
            return 1
        return max(1, math.ceil(len(items) / 6))

    def _speech_toggle_bg(self) -> str:
        return "#0369A1" if self.speak_on_select else "#475569"

    def _translate_toggle_bg(self) -> str:
        return "#6D28D9" if self.translate_phrase else "#B45309"

    def _keyboard_toggle_bg(self) -> str:
        return "#0D9488" if self.keyboard_mode else "#1E293B"

    def _rebuild_tiles(self):
        # 1. Top 3 language buttons
        self.lang_tiles = [
            DwellTile(
                f"lang_{code}",
                "lang_set",
                {"lang": code},
                "#4338CA" if code == self.lang else "#1E293B",
            )
            for code in LANG_ORDER
        ]

        # 2. 6 Action buttons: Speak / Back / Clear / Auto-Speak / Translate-vs-Mix / Keyboard
        self.action_tiles = [
            DwellTile("ctrl_speak", "speak", {}, "#0F766E"),
            DwellTile("ctrl_back", "back", {}, "#334155"),
            DwellTile("ctrl_clear", "clear", {}, "#991B1B"),
            DwellTile("ctrl_speech_mode", "toggle_speech", {}, self._speech_toggle_bg()),
            DwellTile("ctrl_translate_mode", "toggle_translate", {}, self._translate_toggle_bg()),
            DwellTile("ctrl_keyboard", "toggle_keyboard", {}, self._keyboard_toggle_bg()),
        ]

        # 3. Bottom Grid: either single-screen 4x9 Keyboard OR 3x4 Categorized Vocabulary
        if self.keyboard_mode:
            self._build_keyboard_grid()
        else:
            self._build_vocab_grid()

    def _build_keyboard_grid(self):
        alphabet = LANGUAGES[self.lang]["alphabet"]
        grid = [
            DwellTile(f"key_{idx}_{ch}", "key_char", {"char": ch}, "#1E293B")
            for idx, ch in enumerate(alphabet)
        ]
        # Span remaining columns on row 4 (36 total slots across 4x9) with a wide SPACE bar
        remaining_cols = max(1, 36 - len(alphabet))
        grid.append(DwellTile("key_space", "key_space", {}, "#334155", col_span=remaining_cols))
        self.grid_tiles = grid

    def _build_vocab_grid(self):
        grid = []
        if len(self.categories) <= 4:
            for idx, cat in enumerate(self.categories):
                is_active = idx == self.active_cat_idx
                bg = "#0284C7" if is_active else "#1E293B"
                grid.append(DwellTile(f"cat_{cat['id']}", "cat", {"idx": idx, "cat": cat}, bg))
            for empty_i in range(4 - len(self.categories)):
                grid.append(DwellTile(f"cat_empty_{empty_i}", "noop", {}, "#0F172A"))
        else:
            total_cat_pages = self._total_cat_pages()
            self.cat_page_idx %= total_cat_pages
            start = self.cat_page_idx * 3
            visible_cats = self.categories[start : start + 3]

            for offset, cat in enumerate(visible_cats):
                real_idx = start + offset
                is_active = real_idx == self.active_cat_idx
                bg = "#0284C7" if is_active else "#1E293B"
                grid.append(
                    DwellTile(f"cat_{cat['id']}", "cat", {"idx": real_idx, "cat": cat}, bg)
                )

            for empty_i in range(3 - len(visible_cats)):
                grid.append(DwellTile(f"cat_empty_{empty_i}", "noop", {}, "#0F172A"))

            grid.append(
                DwellTile(
                    "cat_more",
                    "cat_more",
                    {"page": self.cat_page_idx + 1, "total": total_cat_pages},
                    "#334155",
                )
            )

        active_cat = self.categories[self.active_cat_idx]
        cat_color = active_cat.get("color", "#1E293B")
        items = active_cat["items"]

        if len(items) <= 8:
            for item in items:
                grid.append(DwellTile(item["id"], "word", item, cat_color))
        else:
            total_word_pages = self._total_word_pages()
            self.word_page_idx %= total_word_pages
            start = self.word_page_idx * 6
            page_items = items[start : start + 6]

            for item in page_items:
                grid.append(DwellTile(item["id"], "word", item, cat_color))

            for empty_i in range(6 - len(page_items)):
                grid.append(DwellTile(f"word_empty_{empty_i}", "noop", {}, "#0F172A"))

            grid.append(
                DwellTile(
                    "nav_prev",
                    "prev_page",
                    {"page": self.word_page_idx + 1, "total": total_word_pages},
                    "#334155",
                )
            )
            grid.append(
                DwellTile(
                    "nav_next",
                    "next_page",
                    {"page": self.word_page_idx + 1, "total": total_word_pages},
                    "#334155",
                )
            )

        self.grid_tiles = grid

    @property
    def all_tiles(self) -> list[DwellTile]:
        return self.lang_tiles + self.action_tiles + self.grid_tiles

    def _layout_tiles(self):
        w = max(self.canvas.winfo_width(), 800)
        h = max(self.canvas.winfo_height(), 600)
        usable_w = w - 2 * GAP_PX
        is_rtl = LANGUAGES[self.lang]["rtl"]

        # Row A: Top 3 language buttons
        lang_top = GAP_PX
        lang_h = int(h * 0.10)
        lang_w = (usable_w - 2 * GAP_PX) / 3
        for idx, tile in enumerate(self.lang_tiles):
            x1 = GAP_PX + idx * (lang_w + GAP_PX)
            tile.rect = (x1, lang_top, x1 + lang_w, lang_top + lang_h)

        # Row B: Sentence display bar
        bar_top = lang_top + lang_h + GAP_PX
        bar_h = int(h * 0.12)
        self.bar_rect = (GAP_PX, bar_top, w - GAP_PX, bar_top + bar_h)

        # Row C: 6 Action buttons
        act_top = bar_top + bar_h + GAP_PX
        act_h = int(h * 0.11)
        act_count = len(self.action_tiles)
        act_w = (usable_w - (act_count - 1) * GAP_PX) / act_count
        for idx, tile in enumerate(self.action_tiles):
            col = (act_count - 1 - idx) if is_rtl else idx
            x1 = GAP_PX + col * (act_w + GAP_PX)
            tile.rect = (x1, act_top, x1 + act_w, act_top + act_h)

        # Row D: Bottom Grid (4x9 single-screen keyboard OR 3x4 vocabulary grid)
        grid_top = act_top + act_h + GAP_PX
        grid_h = h - grid_top - GAP_PX

        if self.keyboard_mode:
            cols, rows = 9, 4
            gap = KEY_GAP_PX
        else:
            cols, rows = 4, 3
            gap = GAP_PX

        tile_w = (usable_w - gap * (cols - 1)) / cols
        tile_h = (grid_h - gap * (rows - 1)) / rows

        slot = 0
        for tile in self.grid_tiles:
            r = slot // cols
            c = slot % cols
            span = min(tile.col_span, cols - c)
            if is_rtl:
                c = cols - c - span

            x1 = GAP_PX + c * (tile_w + gap)
            y1 = grid_top + r * (tile_h + gap)
            x2 = x1 + span * tile_w + (span - 1) * gap
            y2 = y1 + tile_h
            tile.rect = (x1, y1, x2, y2)
            slot += span

    def get_pointer_xy(self) -> tuple[int, int]:
        px, py = self.root.winfo_pointerxy()
        return px - self.canvas.winfo_rootx(), py - self.canvas.winfo_rooty()

    def _tile_label(self, tile: DwellTile) -> str:
        meta = LANGUAGES[self.lang]
        if tile.action_type == "lang_set":
            return LANGUAGES[tile.payload["lang"]]["button_label"]
        if tile.action_type == "word":
            return tile.payload[self.lang]
        if tile.action_type == "cat":
            return tile.payload["cat"]["label"][self.lang]
        if tile.action_type == "cat_more":
            return f"{meta['more_cats']} ↻\n({tile.payload['page']}/{tile.payload['total']})"
        if tile.action_type == "speak":
            return meta["speak"]
        if tile.action_type == "clear":
            return meta["clear"]
        if tile.action_type == "back":
            return meta["backspace"]
        if tile.action_type == "toggle_speech":
            return meta["auto_speak_on"] if self.speak_on_select else meta["auto_speak_off"]
        if tile.action_type == "toggle_translate":
            return meta["translate_on"] if self.translate_phrase else meta["translate_off"]
        if tile.action_type == "toggle_keyboard":
            return meta["keyboard_on"] if self.keyboard_mode else meta["keyboard_off"]
        if tile.action_type == "key_char":
            return tile.payload["char"]
        if tile.action_type == "key_space":
            return meta["space"]
        if tile.action_type == "prev_page":
            return f"{meta['prev_page']}\n({tile.payload['page']}/{tile.payload['total']})"
        if tile.action_type == "next_page":
            return f"{meta['next_page']}\n({tile.payload['page']}/{tile.payload['total']})"
        return ""

    def _token_text(self, tok: dict) -> str:
        if tok["type"] == "custom":
            return tok["text"]
        lang = self.lang if self.translate_phrase else tok["lang"]
        return tok["payload"][lang]

    def _token_lang(self, tok: dict) -> str:
        return self.lang if self.translate_phrase else tok["lang"]

    def _sentence_text(self) -> str:
        parts = [self._token_text(tok) for tok in self.sentence_tokens]
        text = " ".join(parts)
        if (
            self.sentence_tokens
            and self.sentence_tokens[-1]["type"] == "custom"
            and not self.sentence_tokens[-1]["closed"]
        ):
            text += "_"
        return text

    def _append_char(self, ch: str):
        if (
            self.sentence_tokens
            and self.sentence_tokens[-1]["type"] == "custom"
            and not self.sentence_tokens[-1]["closed"]
            and self.sentence_tokens[-1]["lang"] == self.lang
        ):
            cur = self.sentence_tokens[-1]["text"]
            self.sentence_tokens[-1]["text"] = cur + (ch.lower() if len(cur) > 0 else ch)
        else:
            self.sentence_tokens.append(
                {"type": "custom", "text": ch, "lang": self.lang, "closed": False}
            )

    def _commit_custom_space(self):
        if self.sentence_tokens and self.sentence_tokens[-1]["type"] == "custom":
            last = self.sentence_tokens[-1]
            if not last["closed"]:
                last["closed"] = True
                if self.speak_on_select:
                    self.speech.speak(last["text"], LANGUAGES[last["lang"]]["tts_lang"])

    def _backspace_token(self):
        if not self.sentence_tokens:
            return
        last = self.sentence_tokens[-1]
        if last["type"] == "custom" and len(last["text"]) > 1:
            last["text"] = last["text"][:-1]
            last["closed"] = False
        else:
            self.sentence_tokens.pop()

    def _speak_full_phrase(self):
        if not self.sentence_tokens:
            return
        if self.translate_phrase:
            clean_phrase = " ".join(self._token_text(tok) for tok in self.sentence_tokens)
            self.speech.speak(clean_phrase, LANGUAGES[self.lang]["tts_lang"])
            return

        runs: list[tuple[str, list[str]]] = []
        for tok in self.sentence_tokens:
            tok_lang = self._token_lang(tok)
            word = self._token_text(tok)
            if runs and runs[-1][0] == tok_lang:
                runs[-1][1].append(word)
            else:
                runs.append((tok_lang, [word]))

        for run_lang, words in runs:
            self.speech.speak(" ".join(words), LANGUAGES[run_lang]["tts_lang"])

    def _lock_rebuilt_tile(self, tile_id: str, now: float):
        for t in self.grid_tiles:
            if t.tile_id == tile_id:
                t.locked_until_exit = True
                t.flash_until = now + 0.25

    def _trigger_tile(self, tile: DwellTile, now: float):
        if tile.action_type == "noop":
            return

        tile.flash_until = now + 0.25
        tile.locked_until_exit = True
        tile.dwell_elapsed = 0.0

        tts_lang = LANGUAGES[self.lang]["tts_lang"]

        if tile.action_type == "lang_set":
            chosen = tile.payload["lang"]
            if chosen != self.lang:
                self.lang = chosen
                for lt in self.lang_tiles:
                    lt.bg = "#4338CA" if lt.payload["lang"] == self.lang else "#1E293B"
                if self.keyboard_mode:
                    self._rebuild_tiles()
                self._layout_tiles()
        elif tile.action_type == "word":
            if self.sentence_tokens and self.sentence_tokens[-1]["type"] == "custom":
                self.sentence_tokens[-1]["closed"] = True
            self.sentence_tokens.append(
                {"type": "vocab", "payload": tile.payload, "lang": self.lang}
            )
            if self.speak_on_select:
                self.speech.speak(tile.payload[self.lang], tts_lang)
        elif tile.action_type == "key_char":
            self._append_char(tile.payload["char"])
        elif tile.action_type == "key_space":
            self._commit_custom_space()
        elif tile.action_type == "speak":
            self._speak_full_phrase()
        elif tile.action_type == "back":
            self._backspace_token()
        elif tile.action_type == "clear":
            self.sentence_tokens.clear()
        elif tile.action_type == "toggle_speech":
            self.speak_on_select = not self.speak_on_select
            tile.bg = self._speech_toggle_bg()
        elif tile.action_type == "toggle_translate":
            self.translate_phrase = not self.translate_phrase
            tile.bg = self._translate_toggle_bg()
        elif tile.action_type == "toggle_keyboard":
            self.keyboard_mode = not self.keyboard_mode
            self._rebuild_tiles()
            self._layout_tiles()
        elif tile.action_type == "cat":
            new_idx = tile.payload["idx"]
            if new_idx != self.active_cat_idx:
                self.active_cat_idx = new_idx
                self.word_page_idx = 0
                self._rebuild_tiles()
                self._layout_tiles()
                self._lock_rebuilt_tile(tile.tile_id, now)
        elif tile.action_type == "cat_more":
            self.cat_page_idx = (self.cat_page_idx + 1) % self._total_cat_pages()
            self.active_cat_idx = self.cat_page_idx * 3
            self.word_page_idx = 0
            self._rebuild_tiles()
            self._layout_tiles()
            self._lock_rebuilt_tile("cat_more", now)
        elif tile.action_type == "prev_page":
            self.word_page_idx = (self.word_page_idx - 1) % self._total_word_pages()
            self._rebuild_tiles()
            self._layout_tiles()
            self._lock_rebuilt_tile("nav_prev", now)
        elif tile.action_type == "next_page":
            self.word_page_idx = (self.word_page_idx + 1) % self._total_word_pages()
            self._rebuild_tiles()
            self._layout_tiles()
            self._lock_rebuilt_tile("nav_next", now)

    def _update_loop(self):
        now = time.monotonic()
        dt = min(0.1, now - self.last_tick)
        self.last_tick = now

        px, py = self.get_pointer_xy()

        for tile in self.all_tiles:
            if tile.action_type == "noop":
                continue
            if tile.contains(px, py):
                tile.outside_elapsed = 0.0
                if not tile.locked_until_exit:
                    tile.dwell_elapsed += dt
                    if tile.dwell_elapsed >= DWELL_SECONDS:
                        self._trigger_tile(tile, now)
                        break
            else:
                tile.outside_elapsed += dt
                if tile.outside_elapsed >= GRACE_SECONDS:
                    tile.dwell_elapsed = 0.0
                    tile.locked_until_exit = False

        self._render(px, py, now)
        self.root.after(FPS_MS, self._update_loop)

    def _render(self, px: int, py: int, now: float):
        self.canvas.delete("all")
        meta = LANGUAGES[self.lang]

        # 1. Sentence bar
        bx1, by1, bx2, by2 = self.bar_rect
        self.canvas.create_rectangle(
            bx1, by1, bx2, by2, fill="#1E293B", outline="#475569", width=3
        )
        sentence = self._sentence_text()
        display_text = sentence if sentence else meta["placeholder"]
        text_color = "#F8FAFC" if sentence else "#94A3B8"
        pad = 28
        anchor = "e" if meta["rtl"] else "w"
        tx = (bx2 - pad) if meta["rtl"] else (bx1 + pad)
        self.canvas.create_text(
            tx,
            (by1 + by2) / 2,
            text=display_text,
            fill=text_color,
            anchor=anchor,
            font=("Arial", 24, "bold"),
        )

        # 2. All tiles
        for tile in self.all_tiles:
            if tile.action_type == "noop":
                continue
            x1, y1, x2, y2 = tile.rect
            cx, cy = (x1 + x2) / 2, (y1 + y2) / 2

            is_flashing = now < tile.flash_until
            fill_color = "#22C55E" if is_flashing else tile.bg
            is_selected = (
                (tile.action_type == "cat" and tile.payload["idx"] == self.active_cat_idx)
                or (tile.action_type == "lang_set" and tile.payload["lang"] == self.lang)
                or (tile.action_type == "toggle_speech" and self.speak_on_select)
                or (tile.action_type == "toggle_translate" and self.translate_phrase)
                or (tile.action_type == "toggle_keyboard" and self.keyboard_mode)
            )
            border_color = "#38BDF8" if (tile.progress > 0 or is_selected) else "#475569"
            border_w = 5 if (tile.progress > 0 or is_selected) else 2

            self.canvas.create_rectangle(
                x1, y1, x2, y2, fill=fill_color, outline=border_color, width=border_w
            )
            if tile.action_type == "key_char":
                font_size = 24
            elif tile.action_type in ("toggle_speech", "toggle_translate", "toggle_keyboard"):
                font_size = 15
            else:
                font_size = 21

            self.canvas.create_text(
                cx,
                cy,
                text=self._tile_label(tile),
                fill="#F8FAFC",
                justify="center",
                font=("Arial", font_size, "bold"),
            )

            if tile.progress > 0 and not tile.locked_until_exit:
                r = min(x2 - x1, y2 - y1) * 0.34
                self.canvas.create_arc(
                    cx - r,
                    cy - r,
                    cx + r,
                    cy + r,
                    start=90,
                    extent=-360.0 * tile.progress,
                    style="arc",
                    outline="#38BDF8",
                    width=8,
                )

        # 3. Mouse reticle
        self.canvas.create_oval(
            px - 10, py - 10, px + 10, py + 10, outline="#FACC15", width=3
        )

    def on_close(self):
        self.speech.shutdown()
        self.root.destroy()


if __name__ == "__main__":
    root = tk.Tk()
    app = TrilingualAACApp(root)
    root.mainloop()