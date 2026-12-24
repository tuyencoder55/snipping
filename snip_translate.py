import base64
import ctypes
from ctypes import wintypes
import io
import json
import math
import os
import queue
import threading
import time
import tkinter as tk
from tkinter import ttk, messagebox, filedialog
from typing import Dict, Any, Tuple, Optional, List

from PIL import Image, ImageDraw, ImageEnhance, ImageGrab, ImageTk
from google import genai
from google.genai import types
import requests

# ---------------- WIN32 DPI AWARENESS, HOTKEY & CLIPBOARD ----------------
user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

# Set 64-bit safe argtypes/restypes for GlobalAlloc/GlobalLock/SetClipboardData
kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalLock.restype = wintypes.LPVOID
kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalUnlock.restype = wintypes.BOOL
user32.OpenClipboard.argtypes = [wintypes.HWND]
user32.OpenClipboard.restype = wintypes.BOOL
user32.EmptyClipboard.argtypes = []
user32.EmptyClipboard.restype = wintypes.BOOL
user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
user32.SetClipboardData.restype = wintypes.HANDLE
user32.CloseClipboard.argtypes = []
user32.CloseClipboard.restype = wintypes.BOOL

try:
    user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
except Exception:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            user32.SetProcessDPIAware()
        except Exception:
            pass

SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_NOREPEAT = 0x4000

CF_DIB = 8
GMEM_MOVEABLE = 0x0002

HOTKEY_OPTIONS = {
    "Alt + Q": (MOD_ALT | MOD_NOREPEAT, ord("Q")),
    "F1": (MOD_NOREPEAT, 0x70),
    "Ctrl + Shift + D": (MOD_CONTROL | MOD_SHIFT | MOD_NOREPEAT, ord("D")),
    "Alt + A": (MOD_ALT | MOD_NOREPEAT, ord("A")),
    "Alt + S": (MOD_ALT | MOD_NOREPEAT, ord("S")),
}

APP_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(APP_DIR, "snip_config.json")
PARENT_CONFIG_PATH = os.path.join(os.path.dirname(APP_DIR), "config.json")


def get_virtual_screen_rect() -> Tuple[int, int, int, int]:
    x = user32.GetSystemMetrics(SM_XVIRTUALSCREEN)
    y = user32.GetSystemMetrics(SM_YVIRTUALSCREEN)
    w = user32.GetSystemMetrics(SM_CXVIRTUALSCREEN)
    h = user32.GetSystemMetrics(SM_CYVIRTUALSCREEN)
    return x, y, w, h


def copy_image_to_clipboard(img: Image.Image) -> bool:
    """Copy PIL.Image trực tiếp vào Windows Clipboard (CF_DIB) để dán vào Zalo/WeChat/Word."""
    buf = io.BytesIO()
    img.convert("RGB").save(buf, "BMP")
    dib_data = buf.getvalue()[14:]  # Bỏ 14 byte BITMAPFILEHEADER

    h_mem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(dib_data))
    if not h_mem:
        return False
    ptr = kernel32.GlobalLock(h_mem)
    if not ptr:
        return False
    try:
        ctypes.memmove(ptr, dib_data, len(dib_data))
    finally:
        kernel32.GlobalUnlock(h_mem)

    if not user32.OpenClipboard(None):
        return False
    try:
        user32.EmptyClipboard()
        user32.SetClipboardData(CF_DIB, h_mem)
        return True
    finally:
        user32.CloseClipboard()


def load_config() -> Dict[str, Any]:
    default_key = ""
    if os.path.exists(PARENT_CONFIG_PATH):
        try:
            with open(PARENT_CONFIG_PATH, "r", encoding="utf-8") as f:
                default_key = json.load(f).get("gemini_api_key", "")
        except Exception:
            pass

    defaults = {
        "hotkey": "Alt + Q",
        "target_lang": "Tiếng Việt",
        "ai_provider": "auto",
        "gemini_api_key": default_key,
        "gemini_model": "gemini-3.5-flash-lite",
        "groq_api_key": "",
        "context": "",
        "glossary": "",
    }
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                saved = json.load(f)
                defaults.update(saved)
        except Exception:
            pass
    return defaults


def save_config(cfg: Dict[str, Any]):
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


# ---------------- AI VISION OCR & TRANSLATE ENGINE ----------------
def _prepare_jpeg_bytes(img: Image.Image) -> bytes:
    if img.mode != "RGB":
        img = img.convert("RGB")
    max_dim = 1600
    w, h = img.size
    if max(w, h) > max_dim:
        scale = max_dim / max(w, h)
        img = img.resize((int(w * scale), int(h * scale)), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=92, optimize=True)
    return buf.getvalue()


def _strip_json_fences(text: str) -> str:
    cleaned = (text or "").strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()
    return cleaned


def _build_prompts(mode: str, target_lang: str, context: str, glossary: str) -> Tuple[str, str]:
    if mode == "ocr":
        system_prompt = (
            "Bạn là chuyên gia OCR trích xuất văn bản chính xác từ hình ảnh. "
            "Đọc toàn bộ chữ, số, ký tự trong ảnh (tiếng Việt, Trung, Anh...), giữ nguyên xuống dòng tự nhiên. "
            'Chỉ trả về JSON hợp lệ dạng: {"original": "...", "translation": ""}. Không thêm giải thích hay markdown.'
        )
        user_prompt = 'Đọc chính xác toàn bộ chữ trong ảnh. Trả về JSON {"original": "...", "translation": ""}.'
        return system_prompt, user_prompt

    sys_parts = [
        f"Bạn là chuyên gia OCR và biên dịch chính xác sang {target_lang}.",
        "Nhiệm vụ:",
        "1. `original`: Đọc chính xác toàn bộ chữ có trong hình ảnh, giữ nguyên xuống dòng tự nhiên.",
        f"2. `translation`: Dịch sát nghĩa, tự nhiên toàn bộ nội dung sang {target_lang} (giữ nguyên mã sản phẩm, số liệu, đơn vị, tên riêng kỹ thuật). Nếu nội dung đã là {target_lang} thì giữ nguyên hoặc làm rõ gọn.",
        'Chỉ trả về đúng JSON hợp lệ dạng: {"original": "...", "translation": "..."}. Không thêm giải thích hay markdown.',
    ]
    if context.strip():
        sys_parts.append(f"Ngữ cảnh chuyên ngành: {context.strip()}.")
    if glossary.strip():
        sys_parts.append(f"Bảng thuật ngữ bắt buộc tuân theo:\n{glossary.strip()}")

    system_prompt = "\n".join(sys_parts)
    user_prompt = f'Đọc chữ trong ảnh và dịch sang {target_lang}. Trả về JSON {{"original": "...", "translation": "..."}}.'
    return system_prompt, user_prompt


def _call_groq_vision(
    groq_api_key: str,
    jpeg_bytes: bytes,
    system_prompt: str,
    user_prompt: str,
) -> Tuple[str, str]:
    b64_img = base64.b64encode(jpeg_bytes).decode("utf-8")
    data_url = f"data:image/jpeg;base64,{b64_img}"
    candidates = [
        "qwen/qwen3.8-27b",
        "meta-llama/llama-4-scout-17b-16e-instruct",
        "meta-llama/llama-4-maverick-17b-128e-instruct",
    ]
    headers = {
        "Authorization": f"Bearer {groq_api_key.strip()}",
        "Content-Type": "application/json",
    }
    last_err = None
    for curr_model in candidates:
        payload = {
            "model": curr_model,
            "temperature": 0.1,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": user_prompt},
                        {"type": "image_url", "image_url": {"url": data_url}},
                    ],
                },
            ],
        }
        try:
            resp = requests.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers=headers,
                json=payload,
                timeout=25,
            )
            if resp.status_code == 200:
                content = resp.json().get("choices", [{}])[0].get("message", {}).get("content", "")
                if content:
                    return str(content).strip(), f"groq:{curr_model}"
            else:
                try:
                    err_msg = resp.json().get("error", {}).get("message", resp.text[:160])
                except Exception:
                    err_msg = resp.text[:160]
                last_err = f"HTTP {resp.status_code}: {err_msg}"
        except Exception as e:
            last_err = str(e)
    raise RuntimeError(f"Groq Vision lỗi: {last_err}")


def run_ai_vision(img: Image.Image, cfg: Dict[str, Any], mode: str = "translate") -> Dict[str, Any]:
    provider = (cfg.get("ai_provider") or "auto").strip().lower()
    gemini_key = (cfg.get("gemini_api_key") or "").strip()
    groq_key = (cfg.get("groq_api_key") or "").strip()
    target_lang = (cfg.get("target_lang") or "Tiếng Việt").strip()
    context = cfg.get("context") or ""
    glossary = cfg.get("glossary") or ""
    primary_model = cfg.get("gemini_model") or "gemini-3.5-flash-lite"

    if provider == "gemini" and not gemini_key:
        raise ValueError("Chưa nhập Gemini API Key trong Cài đặt.")
    if provider == "groq" and not groq_key:
        raise ValueError("Chưa nhập Groq API Key trong Cài đặt.")
    if not gemini_key and not groq_key:
        raise ValueError("Vui lòng nhập ít nhất 1 API Key (Gemini hoặc Groq) trong Cài đặt.")

    jpeg_bytes = _prepare_jpeg_bytes(img)
    system_prompt, user_prompt = _build_prompts(mode, target_lang, context, glossary)
    last_error = None

    if provider in ("auto", "gemini") and gemini_key:
        client = genai.Client(
            api_key=gemini_key,
            http_options=types.HttpOptions(timeout=25_000),
        )
        image_part = types.Part.from_bytes(data=jpeg_bytes, mime_type="image/jpeg")
        candidates = [primary_model]
        for m in ["gemini-3.5-flash-lite", "gemini-flash-lite-latest", "gemini-3.8-flash"]:
            if m not in candidates:
                candidates.append(m)

        gen_cfg = types.GenerateContentConfig(
            system_instruction=system_prompt,
            response_mime_type="application/json",
            temperature=0.1,
        )
        for curr_model in candidates:
            try:
                resp = client.models.generate_content(
                    model=curr_model,
                    contents=[image_part, user_prompt],
                    config=gen_cfg,
                )
                if resp.text:
                    parsed = json.loads(_strip_json_fences(resp.text))
                    return {
                        "original": str(parsed.get("original", "")).strip(),
                        "translation": str(parsed.get("translation", "")).strip(),
                        "model_used": curr_model,
                        "fallback_used": False,
                    }
            except Exception as e:
                last_error = str(e)
                continue

    if provider in ("auto", "groq") and groq_key:
        try:
            text, used_model = _call_groq_vision(groq_key, jpeg_bytes, system_prompt, user_prompt)
            parsed = json.loads(_strip_json_fences(text))
            return {
                "original": str(parsed.get("original", "")).strip(),
                "translation": str(parsed.get("translation", "")).strip(),
                "model_used": used_model,
                "fallback_used": provider == "auto" and bool(gemini_key),
            }
        except Exception as e:
            last_error = f"{last_error} | {e}" if last_error else str(e)

    raise RuntimeError(f"Lỗi AI: {last_error}")


# ---------------- ANNOTATION RENDERING ON PIL IMAGE ----------------
def render_annotations_on_image(base_img: Image.Image, annotations: List[Dict[str, Any]]) -> Image.Image:
    """Vẽ tất cả chú thích (khung đỏ, mũi tên, bút vẽ, làm mờ mosaic) lên bản sao ảnh gốc."""
    out = base_img.convert("RGB").copy()
    draw = ImageDraw.Draw(out)
    img_w, img_h = out.size

    for ann in annotations:
        kind = ann.get("type")
        if kind == "mosaic":
            x1, y1, x2, y2 = ann["bbox"]
            x1, x2 = max(0, min(x1, x2)), min(img_w, max(x1, x2))
            y1, y2 = max(0, min(y1, y2)), min(img_h, max(y1, y2))
            if x2 - x1 > 4 and y2 - y1 > 4:
                region = out.crop((x1, y1, x2, y2))
                block = 10
                small_w = max(1, (x2 - x1) // block)
                small_h = max(1, (y2 - y1) // block)
                pixelated = region.resize((small_w, small_h), Image.Resampling.BILINEAR).resize(
                    (x2 - x1, y2 - y1), Image.Resampling.NEAREST
                )
                out.paste(pixelated, (x1, y1))
                draw = ImageDraw.Draw(out)
        elif kind == "rect":
            x1, y1, x2, y2 = ann["bbox"]
            draw.rectangle([min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)], outline="#ff2d20", width=3)
        elif kind == "arrow":
            x1, y1, x2, y2 = ann["bbox"]
            draw.line([(x1, y1), (x2, y2)], fill="#ff2d20", width=3)
            angle = math.atan2(y2 - y1, x2 - x1)
            head_len = 14
            a1 = angle + math.radians(150)
            a2 = angle - math.radians(150)
            p1 = (x2 + head_len * math.cos(a1), y2 + head_len * math.sin(a1))
            p2 = (x2 + head_len * math.cos(a2), y2 + head_len * math.sin(a2))
            draw.polygon([(x2, y2), p1, p2], fill="#ff2d20")
        elif kind == "pen":
            pts = ann.get("points", [])
            if len(pts) >= 2:
                draw.line(pts, fill="#ff2d20", width=3, joint="curve")

    return out


# ---------------- WIN32 GLOBAL HOTKEY LISTENER ----------------
class GlobalHotkeyThread(threading.Thread):
    def __init__(self, modifiers: int, vk: int, on_trigger):
        super().__init__(daemon=True)
        self.modifiers = modifiers
        self.vk = vk
        self.on_trigger = on_trigger
        self.thread_id: Optional[int] = None
        self.registered = False
        self.ready_event = threading.Event()

    def run(self):
        self.thread_id = kernel32.GetCurrentThreadId()
        self.registered = bool(user32.RegisterHotKey(None, 1, self.modifiers, self.vk))
        self.ready_event.set()
        if not self.registered:
            return
        msg = wintypes.MSG()
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) != 0:
                if msg.message == WM_HOTKEY and msg.wParam == 1:
                    self.on_trigger()
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            user32.UnregisterHotKey(None, 1)

    def stop(self):
        if self.thread_id:
            user32.PostThreadMessageW(self.thread_id, WM_QUIT, 0, 0)


# ---------------- PINNED IMAGE WINDOW (SNIPLITE / SNIPASTE PIN) ----------------
class PinnedImageWindow(tk.Toplevel):
    def __init__(self, master, img: Image.Image, screen_x: int, screen_y: int, on_translate_img):
        super().__init__(master)
        self.orig_img = img.copy()
        self.on_translate_img = on_translate_img
        self.scale = 1.0

        self.overrideredirect(True)
        self.attributes("-topmost", True)
        self.configure(bg="#1a73e8")

        w, h = self.orig_img.size
        vx, vy, vw, vh = get_virtual_screen_rect()
        px = min(max(screen_x, vx + 4), vx + vw - min(w, 200) - 4)
        py = min(max(screen_y, vy + 4), vy + vh - min(h, 200) - 4)
        self.geometry(f"{w + 4}x{h + 4}+{px}+{py}")

        self.tk_img = ImageTk.PhotoImage(self.orig_img)
        self.lbl = tk.Label(self, image=self.tk_img, bd=0, cursor="fleur")
        self.lbl.pack(padx=2, pady=2)

        self._drag_x = 0
        self._drag_y = 0
        self.lbl.bind("<ButtonPress-1>", self._start_move)
        self.lbl.bind("<B1-Motion>", self._do_move)
        self.lbl.bind("<Double-Button-1>", lambda e: self.destroy())
        self.lbl.bind("<MouseWheel>", self._on_wheel)
        self.lbl.bind("<ButtonPress-3>", self._show_context_menu)
        self.bind("<Escape>", lambda e: self.destroy())

        self.menu = tk.Menu(self, tearoff=0)
        self.menu.add_command(label="🌐 Đọc & Dịch ảnh này", command=self._translate_this)
        self.menu.add_command(label="📋 Copy ảnh vào Clipboard", command=self._copy_this)
        self.menu.add_command(label="💾 Lưu ảnh (PNG)...", command=self._save_this)
        self.menu.add_separator()
        self.menu.add_command(label="↺ Về kích thước gốc (100%)", command=self._reset_scale)
        self.menu.add_command(label="✕ Đóng ghim (Esc / Nhấp đúp)", command=self.destroy)

    def _start_move(self, event):
        self._drag_x = event.x
        self._drag_y = event.y

    def _do_move(self, event):
        x = self.winfo_x() + (event.x - self._drag_x)
        y = self.winfo_y() + (event.y - self._drag_y)
        self.geometry(f"+{x}+{y}")

    def _apply_scale(self):
        new_w = max(30, int(self.orig_img.width * self.scale))
        new_h = max(30, int(self.orig_img.height * self.scale))
        resized = self.orig_img.resize((new_w, new_h), Image.Resampling.LANCZOS)
        self.tk_img = ImageTk.PhotoImage(resized)
        self.lbl.configure(image=self.tk_img)
        self.geometry(f"{new_w + 4}x{new_h + 4}+{self.winfo_x()}+{self.winfo_y()}")

    def _on_wheel(self, event):
        step = 0.1 if event.delta > 0 else -0.1
        self.scale = min(4.0, max(0.2, self.scale + step))
        self._apply_scale()

    def _reset_scale(self):
        self.scale = 1.0
        self._apply_scale()

    def _show_context_menu(self, event):
        try:
            self.menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.menu.grab_release()

    def _translate_this(self):
        self.on_translate_img(self.orig_img, self.winfo_x() + self.winfo_width() + 10, self.winfo_y(), "translate")

    def _copy_this(self):
        copy_image_to_clipboard(self.orig_img)

    def _save_this(self):
        path = filedialog.asksaveasfilename(
            parent=self,
            defaultextension=".png",
            filetypes=[("PNG Image", "*.png"), ("JPEG Image", "*.jpg")],
            initialfile=f"snip_{int(time.time())}.png",
        )
        if path:
            self.orig_img.save(path)


# ---------------- SNIPLITE FULLSCREEN OVERLAY WITH TOOLBAR & ANNOTATIONS ----------------
class SnipOverlay(tk.Toplevel):
    def __init__(self, master, on_action):
        super().__init__(master)
        self.on_action = on_action
        self.vx, self.vy, self.vw, self.vh = get_virtual_screen_rect()

        # Chụp toàn màn hình (đa màn hình) trước khi hiện lớp phủ
        self.full_img = ImageGrab.grab(all_screens=True)
        self.dim_img = ImageEnhance.Brightness(self.full_img).enhance(0.45)

        self.overrideredirect(True)
        self.attributes("-topmost", True)
        self.geometry(f"{self.vw}x{self.vh}+{self.vx}+{self.vy}")
        self.configure(cursor="crosshair")

        self.canvas = tk.Canvas(self, width=self.vw, height=self.vh, highlightthickness=0, bd=0)
        self.canvas.pack(fill=tk.BOTH, expand=True)

        self.tk_dim = ImageTk.PhotoImage(self.dim_img)
        self.canvas.create_image(0, 0, image=self.tk_dim, anchor=tk.NW)

        # Thanh gợi ý phía trên
        self.canvas.create_rectangle(
            self.vw // 2 - 245, 14, self.vw // 2 + 245, 44,
            fill="#1f2937", outline="#374151", width=1
        )
        self.canvas.create_text(
            self.vw // 2, 29,
            text="Kéo chuột khoanh vùng  •  Sau đó chọn Dịch / Ghim / Vẽ / Copy  •  Esc hủy",
            fill="#f9fafb",
            font=("Segoe UI", 9, "bold"),
        )

        # Trạng thái vùng chọn & vẽ chú thích
        self.phase = "select"  # "select" | "toolbar"
        self.sel_bbox: Optional[Tuple[int, int, int, int]] = None
        self.base_crop: Optional[Image.Image] = None
        self.annotations: List[Dict[str, Any]] = []
        self.active_tool: Optional[str] = None  # None | "rect" | "arrow" | "pen" | "mosaic"
        self.tool_buttons: Dict[str, tk.Button] = {}

        self.start_x = 0
        self.start_y = 0
        self.dragging = False
        self.drawing = False
        self.current_pen_pts: List[Tuple[int, int]] = []

        self.cutout_id = None
        self.tk_cutout = None
        self.rect_id = None
        self.size_bg_id = None
        self.size_text_id = None
        self.temp_draw_id = None
        self.toolbar_frame: Optional[tk.Frame] = None
        self.toolbar_win_id = None

        self.canvas.bind("<ButtonPress-1>", self._on_press)
        self.canvas.bind("<B1-Motion>", self._on_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_release)
        self.canvas.bind("<ButtonPress-3>", self._on_right_click)
        self.bind("<Escape>", lambda e: self.destroy())
        self.bind("<Control-z>", lambda e: self._undo_annotation())
        self.bind("<Control-Z>", lambda e: self._undo_annotation())
        self.focus_force()

    def _on_right_click(self, event):
        if self.active_tool:
            self._select_tool(None)
        else:
            self.destroy()

    def _clear_selection_graphics(self):
        for item_id in (self.cutout_id, self.rect_id, self.size_bg_id, self.size_text_id, self.temp_draw_id):
            if item_id:
                self.canvas.delete(item_id)
        self.cutout_id = self.rect_id = self.size_bg_id = self.size_text_id = self.temp_draw_id = None
        if self.toolbar_win_id:
            self.canvas.delete(self.toolbar_win_id)
            self.toolbar_win_id = None
        if self.toolbar_frame:
            self.toolbar_frame.destroy()
            self.toolbar_frame = None

    def _clamp_to_sel(self, x: int, y: int) -> Tuple[int, int]:
        x1, y1, x2, y2 = self.sel_bbox
        return max(x1, min(x2, x)), max(y1, min(y2, y))

    def _redraw_annotated_cutout(self):
        if not self.sel_bbox or not self.base_crop:
            return
        x1, y1, x2, y2 = self.sel_bbox
        rendered = render_annotations_on_image(self.base_crop, self.annotations)
        self.tk_cutout = ImageTk.PhotoImage(rendered)
        if self.cutout_id:
            self.canvas.itemconfigure(self.cutout_id, image=self.tk_cutout)
        else:
            self.cutout_id = self.canvas.create_image(x1, y1, image=self.tk_cutout, anchor=tk.NW)
        if self.rect_id:
            self.canvas.tag_raise(self.rect_id)

    def _on_press(self, event):
        if self.phase == "toolbar" and self.sel_bbox:
            x1, y1, x2, y2 = self.sel_bbox
            # Nếu đang chọn công cụ vẽ & bấm bên trong vùng chọn
            if self.active_tool and (x1 <= event.x <= x2 and y1 <= event.y <= y2):
                self.drawing = True
                self.start_x, self.start_y = event.x, event.y
                if self.active_tool == "pen":
                    self.current_pen_pts = [(event.x - x1, event.y - y1)]
                return
            # Nếu không chọn công cụ vẽ mà bấm ngoài vùng chọn -> khoanh lại vùng mới
            if not (x1 <= event.x <= x2 and y1 <= event.y <= y2):
                self.phase = "select"
                self.annotations = []
                self.active_tool = None
                self.sel_bbox = None
                self.base_crop = None
                self._clear_selection_graphics()
            else:
                return

        self.start_x = event.x
        self.start_y = event.y
        self.dragging = True

    def _on_drag(self, event):
        if self.drawing and self.sel_bbox and self.active_tool:
            x1, y1, x2, y2 = self.sel_bbox
            cx, cy = self._clamp_to_sel(event.x, event.y)
            if self.temp_draw_id:
                self.canvas.delete(self.temp_draw_id)

            if self.active_tool == "rect":
                self.temp_draw_id = self.canvas.create_rectangle(
                    self.start_x, self.start_y, cx, cy, outline="#ff2d20", width=3
                )
            elif self.active_tool == "mosaic":
                self.temp_draw_id = self.canvas.create_rectangle(
                    self.start_x, self.start_y, cx, cy, outline="#f59e0b", width=2, dash=(4, 3)
                )
            elif self.active_tool == "arrow":
                self.temp_draw_id = self.canvas.create_line(
                    self.start_x, self.start_y, cx, cy, fill="#ff2d20", width=3, arrow=tk.LAST
                )
            elif self.active_tool == "pen":
                self.current_pen_pts.append((cx - x1, cy - y1))
                flat = []
                for px, py in self.current_pen_pts:
                    flat.extend([px + x1, py + y1])
                if len(flat) >= 4:
                    self.temp_draw_id = self.canvas.create_line(*flat, fill="#ff2d20", width=3, smooth=True)
            return

        if not self.dragging:
            return
        x1, y1 = min(self.start_x, event.x), min(self.start_y, event.y)
        x2, y2 = max(self.start_x, event.x), max(self.start_y, event.y)
        w, h = x2 - x1, y2 - y1

        for item_id in (self.cutout_id, self.rect_id, self.size_bg_id, self.size_text_id):
            if item_id:
                self.canvas.delete(item_id)
        self.cutout_id = self.rect_id = self.size_bg_id = self.size_text_id = None

        if w > 2 and h > 2:
            crop = self.full_img.crop((x1, y1, x2, y2))
            self.tk_cutout = ImageTk.PhotoImage(crop)
            self.cutout_id = self.canvas.create_image(x1, y1, image=self.tk_cutout, anchor=tk.NW)
            self.rect_id = self.canvas.create_rectangle(x1, y1, x2, y2, outline="#1a73e8", width=2)

            label_y = y1 - 24 if y1 > 28 else y2 + 6
            self.size_bg_id = self.canvas.create_rectangle(
                x1, label_y, x1 + 92, label_y + 20, fill="#1a73e8", outline=""
            )
            self.size_text_id = self.canvas.create_text(
                x1 + 46, label_y + 10, text=f"{w} × {h}", fill="#ffffff", font=("Segoe UI", 9, "bold")
            )

    def _on_release(self, event):
        if self.drawing and self.sel_bbox and self.active_tool:
            self.drawing = False
            x1, y1, x2, y2 = self.sel_bbox
            cx, cy = self._clamp_to_sel(event.x, event.y)
            if self.temp_draw_id:
                self.canvas.delete(self.temp_draw_id)
                self.temp_draw_id = None

            if self.active_tool in ("rect", "arrow", "mosaic"):
                if abs(cx - self.start_x) > 3 or abs(cy - self.start_y) > 3:
                    self.annotations.append({
                        "type": self.active_tool,
                        "bbox": (self.start_x - x1, self.start_y - y1, cx - x1, cy - y1),
                    })
            elif self.active_tool == "pen" and len(self.current_pen_pts) >= 2:
                self.annotations.append({"type": "pen", "points": list(self.current_pen_pts)})
                self.current_pen_pts = []

            self._redraw_annotated_cutout()
            return

        if not self.dragging:
            return
        self.dragging = False
        x1, y1 = min(self.start_x, event.x), min(self.start_y, event.y)
        x2, y2 = max(self.start_x, event.x), max(self.start_y, event.y)
        w, h = x2 - x1, y2 - y1

        if w < 10 or h < 10:
            self._clear_selection_graphics()
            return

        self.sel_bbox = (x1, y1, x2, y2)
        self.base_crop = self.full_img.crop((x1, y1, x2, y2))
        self.annotations = []
        self.phase = "toolbar"
        self._show_floating_toolbar()

    def _select_tool(self, tool_name: Optional[str]):
        self.active_tool = None if self.active_tool == tool_name else tool_name
        for name, btn in self.tool_buttons.items():
            if name == self.active_tool:
                btn.configure(bg="#1a73e8", fg="#ffffff")
            else:
                btn.configure(bg="#ffffff", fg="#202124")
        self.configure(cursor="crosshair" if self.active_tool else "arrow")

    def _undo_annotation(self):
        if self.annotations:
            self.annotations.pop()
            self._redraw_annotated_cutout()

    def _show_floating_toolbar(self):
        if not self.sel_bbox:
            return
        x1, y1, x2, y2 = self.sel_bbox

        self.toolbar_frame = tk.Frame(self.canvas, bg="#ffffff", bd=1, relief=tk.SOLID, padx=4, pady=4)
        self.tool_buttons = {}

        def add_tool_btn(key: str, text: str):
            btn = tk.Button(
                self.toolbar_frame, text=text, bg="#ffffff", fg="#202124",
                activebackground="#e8f0fe", bd=0, padx=7, pady=4,
                font=("Segoe UI", 9), cursor="hand2",
                command=lambda k=key: self._select_tool(k)
            )
            btn.pack(side=tk.LEFT, padx=1)
            self.tool_buttons[key] = btn

        # Nhóm công cụ vẽ chú thích
        add_tool_btn("rect", "⬜ Khung")
        add_tool_btn("arrow", "↗️ Mũi tên")
        add_tool_btn("pen", "✏️ Bút")
        add_tool_btn("mosaic", "🟦 Làm mờ")

        tk.Button(
            self.toolbar_frame, text="↩️", bg="#ffffff", fg="#5f6368",
            activebackground="#f1f3f4", bd=0, padx=6, pady=4,
            font=("Segoe UI", 9, "bold"), cursor="hand2",
            command=self._undo_annotation
        ).pack(side=tk.LEFT, padx=1)

        # Vạch ngăn cách
        tk.Frame(self.toolbar_frame, bg="#dadce0", width=1, height=22).pack(side=tk.LEFT, padx=5, fill=tk.Y)

        # Nhóm hành động chính (SnipLite + AI)
        tk.Button(
            self.toolbar_frame, text="🌐 Dịch", bg="#1a73e8", fg="#ffffff",
            activebackground="#1557b0", activeforeground="#ffffff",
            bd=0, padx=9, pady=4, font=("Segoe UI", 9, "bold"),
            cursor="hand2", command=lambda: self._finish("translate")
        ).pack(side=tk.LEFT, padx=2)

        tk.Button(
            self.toolbar_frame, text="📝 OCR", bg="#e8f0fe", fg="#1a73e8",
            activebackground="#d2e3fc", bd=0, padx=8, pady=4,
            font=("Segoe UI", 9, "bold"), cursor="hand2",
            command=lambda: self._finish("ocr")
        ).pack(side=tk.LEFT, padx=2)

        tk.Button(
            self.toolbar_frame, text="📌 Ghim", bg="#fef7e0", fg="#b06000",
            activebackground="#feefc3", bd=0, padx=8, pady=4,
            font=("Segoe UI", 9, "bold"), cursor="hand2",
            command=lambda: self._finish("pin")
        ).pack(side=tk.LEFT, padx=2)

        tk.Button(
            self.toolbar_frame, text="📋 Copy", bg="#e6f4ea", fg="#137333",
            activebackground="#ceead6", bd=0, padx=8, pady=4,
            font=("Segoe UI", 9, "bold"), cursor="hand2",
            command=lambda: self._finish("copy")
        ).pack(side=tk.LEFT, padx=2)

        tk.Button(
            self.toolbar_frame, text="💾 Lưu", bg="#f1f3f4", fg="#202124",
            activebackground="#e8eaed", bd=0, padx=8, pady=4,
            font=("Segoe UI", 9), cursor="hand2",
            command=lambda: self._finish("save")
        ).pack(side=tk.LEFT, padx=2)

        tk.Button(
            self.toolbar_frame, text="✕", bg="#fce8e6", fg="#d93025",
            activebackground="#fad2cf", bd=0, padx=7, pady=4,
            font=("Segoe UI", 9, "bold"), cursor="hand2",
            command=self.destroy
        ).pack(side=tk.LEFT, padx=(4, 1))

        self.toolbar_frame.update_idletasks()
        tb_w = self.toolbar_frame.winfo_reqwidth()
        tb_h = self.toolbar_frame.winfo_reqheight()

        tb_x = min(max(x2 - tb_w, 8), self.vw - tb_w - 8)
        tb_y = y2 + 8 if (y2 + tb_h + 12 < self.vh) else max(8, y1 - tb_h - 8)
        self.toolbar_win_id = self.canvas.create_window(tb_x, tb_y, window=self.toolbar_frame, anchor=tk.NW)

    def _finish(self, action: str):
        if not self.sel_bbox or not self.base_crop:
            self.destroy()
            return
        x1, y1, x2, y2 = self.sel_bbox
        clean_img = self.base_crop.copy()
        annotated_img = render_annotations_on_image(clean_img, self.annotations)
        screen_x = self.vx + x1
        screen_y = self.vy + y1
        popup_x = self.vx + x2 + 12
        popup_y = self.vy + y1
        self.destroy()
        self.on_action(action, clean_img, annotated_img, screen_x, screen_y, popup_x, popup_y)


# ---------------- FLOATING TRANSLATION / OCR POPUP ----------------
class ResultPopup(tk.Toplevel):
    def __init__(self, master, anchor_x: int, anchor_y: int, mode: str, on_resnip):
        super().__init__(master)
        self.on_resnip = on_resnip
        self.mode = mode
        self.pinned = True

        self.title("SnipTranslate")
        self.overrideredirect(True)
        self.attributes("-topmost", True)
        self.configure(bg="#dadce0")

        pop_w, pop_h = (460, 355) if mode == "translate" else (440, 270)
        vx, vy, vw, vh = get_virtual_screen_rect()
        px = min(max(anchor_x, vx + 12), vx + vw - pop_w - 12)
        py = min(max(anchor_y, vy + 12), vy + vh - pop_h - 12)
        self.geometry(f"{pop_w}x{pop_h}+{px}+{py}")

        container = tk.Frame(self, bg="#ffffff", bd=0)
        container.pack(fill=tk.BOTH, expand=True, padx=1, pady=1)

        self.header = tk.Frame(container, bg="#1a73e8", height=36)
        self.header.pack(fill=tk.X)
        self.header.pack_propagate(False)

        init_title = "🌐 SnipTranslate  •  Đang đọc & dịch..." if mode == "translate" else "📝 SnipOCR  •  Đang đọc chữ..."
        self.title_lbl = tk.Label(
            self.header, text=init_title, bg="#1a73e8", fg="#ffffff",
            font=("Segoe UI", 10, "bold"), anchor="w",
        )
        self.title_lbl.pack(side=tk.LEFT, padx=10, fill=tk.Y)

        tk.Button(
            self.header, text="✕", bg="#1a73e8", fg="#ffffff",
            activebackground="#d93025", activeforeground="#ffffff",
            bd=0, font=("Segoe UI", 10, "bold"), cursor="hand2",
            command=self.destroy, width=3
        ).pack(side=tk.RIGHT, fill=tk.Y)

        self.pin_btn = tk.Button(
            self.header, text="📌", bg="#1557b0", fg="#ffffff",
            activebackground="#1557b0", activeforeground="#ffffff",
            bd=0, font=("Segoe UI", 10), cursor="hand2",
            command=self._toggle_pin, width=3
        )
        self.pin_btn.pack(side=tk.RIGHT, fill=tk.Y)

        self._drag_x = 0
        self._drag_y = 0
        for w in (self.header, self.title_lbl):
            w.bind("<ButtonPress-1>", self._start_move)
            w.bind("<B1-Motion>", self._do_move)

        body = tk.Frame(container, bg="#ffffff", padx=12, pady=10)
        body.pack(fill=tk.BOTH, expand=True)

        self.trans_text = None
        self.copy_trans_btn = None

        if mode == "translate":
            tr_head = tk.Frame(body, bg="#ffffff")
            tr_head.pack(fill=tk.X)
            tk.Label(tr_head, text="Bản dịch:", bg="#ffffff", fg="#1a73e8", font=("Segoe UI", 10, "bold")).pack(side=tk.LEFT)
            self.copy_trans_btn = tk.Button(
                tr_head, text="📋 Copy bản dịch", bg="#1e8e3e", fg="#ffffff",
                activebackground="#137333", activeforeground="#ffffff",
                bd=0, padx=10, pady=3, font=("Segoe UI", 9, "bold"),
                cursor="hand2", command=self._copy_translation, state=tk.DISABLED
            )
            self.copy_trans_btn.pack(side=tk.RIGHT)

            self.trans_text = tk.Text(
                body, height=6, wrap=tk.WORD, font=("Segoe UI", 11),
                bg="#f8fafd", fg="#202124", relief=tk.SOLID, bd=1,
                highlightthickness=0, padx=8, pady=6
            )
            self.trans_text.pack(fill=tk.BOTH, expand=True, pady=(4, 8))
            self.trans_text.insert("1.0", "⏳ Đang gửi vùng ảnh tới AI Vision để đọc và dịch...")

        or_head = tk.Frame(body, bg="#ffffff")
        or_head.pack(fill=tk.X)
        tk.Label(
            or_head,
            text="Chữ gốc (OCR):" if mode == "translate" else "Nội dung chữ đọc được:",
            bg="#ffffff",
            fg="#5f6368" if mode == "translate" else "#1a73e8",
            font=("Segoe UI", 9, "bold"),
        ).pack(side=tk.LEFT)
        self.copy_orig_btn = tk.Button(
            or_head,
            text="📄 Copy chữ gốc" if mode == "translate" else "📋 Copy văn bản",
            bg="#f1f3f4" if mode == "translate" else "#1e8e3e",
            fg="#202124" if mode == "translate" else "#ffffff",
            activebackground="#e8eaed" if mode == "translate" else "#137333",
            bd=0, padx=8, pady=3, font=("Segoe UI", 9, "bold" if mode == "ocr" else "normal"),
            cursor="hand2", command=self._copy_original, state=tk.DISABLED
        )
        self.copy_orig_btn.pack(side=tk.RIGHT)

        self.orig_text = tk.Text(
            body, height=4 if mode == "translate" else 8, wrap=tk.WORD,
            font=("Segoe UI", 10 if mode == "translate" else 11),
            bg="#ffffff" if mode == "translate" else "#f8fafd",
            fg="#5f6368" if mode == "translate" else "#202124",
            relief=tk.SOLID, bd=1, highlightthickness=0, padx=8, pady=5
        )
        self.orig_text.pack(fill=tk.BOTH, expand=(mode == "ocr"), pady=(4, 8))
        if mode == "ocr":
            self.orig_text.insert("1.0", "⏳ Đang đọc văn bản từ vùng ảnh...")

        footer = tk.Frame(body, bg="#ffffff")
        footer.pack(fill=tk.X)
        self.status_lbl = tk.Label(footer, text="Esc để đóng", bg="#ffffff", fg="#5f6368", font=("Segoe UI", 9))
        self.status_lbl.pack(side=tk.LEFT)

        tk.Button(
            footer, text="📸 Chụp tiếp", bg="#e8f0fe", fg="#1a73e8",
            activebackground="#d2e3fc", bd=0, padx=10, pady=4,
            font=("Segoe UI", 9, "bold"), cursor="hand2",
            command=self._resnip_now
        ).pack(side=tk.RIGHT)

        self.bind("<Escape>", lambda e: self.destroy())

    def _start_move(self, event):
        self._drag_x = event.x
        self._drag_y = event.y

    def _do_move(self, event):
        x = self.winfo_x() + (event.x - self._drag_x)
        y = self.winfo_y() + (event.y - self._drag_y)
        self.geometry(f"+{x}+{y}")

    def _toggle_pin(self):
        self.pinned = not self.pinned
        self.attributes("-topmost", self.pinned)
        self.pin_btn.configure(bg="#1557b0" if self.pinned else "#1a73e8")
        self.status_lbl.configure(text="Đã ghim nổi" if self.pinned else "Đã bỏ ghim")

    def _resnip_now(self):
        self.destroy()
        self.on_resnip()

    def _copy_to_clipboard(self, text: str, btn: tk.Button, ok_label: str):
        if not text.strip():
            return
        self.clipboard_clear()
        self.clipboard_append(text)
        self.update()
        old = btn.cget("text")
        btn.configure(text=ok_label)
        self.after(1500, lambda: btn.winfo_exists() and btn.configure(text=old))

    def _copy_translation(self):
        if self.trans_text and self.copy_trans_btn:
            val = self.trans_text.get("1.0", tk.END).strip()
            self._copy_to_clipboard(val, self.copy_trans_btn, "✅ Đã copy!")

    def _copy_original(self):
        val = self.orig_text.get("1.0", tk.END).strip()
        self._copy_to_clipboard(val, self.copy_orig_btn, "✅ Đã copy!")

    def set_result(self, original: str, translation: str, model_used: str, elapsed: float, fallback_used: bool):
        if not self.winfo_exists():
            return
        if self.trans_text:
            self.trans_text.delete("1.0", tk.END)
        self.orig_text.delete("1.0", tk.END)

        if original or translation:
            if self.trans_text and self.copy_trans_btn:
                self.trans_text.insert("1.0", translation or original)
                self.copy_trans_btn.configure(state=tk.NORMAL)
            self.orig_text.insert("1.0", original)
            self.copy_orig_btn.configure(state=tk.NORMAL)
            fb = " (Dự phòng)" if fallback_used else ""
            prefix = "🌐 SnipTranslate" if self.mode == "translate" else "📝 SnipOCR"
            self.title_lbl.configure(text=f"{prefix}  •  {elapsed:.2f}s")
            self.status_lbl.configure(text=f"Model: {model_used}{fb}")
        else:
            target_box = self.trans_text or self.orig_text
            target_box.insert("1.0", "Không tìm thấy chữ nào trong vùng vừa khoanh.")
            self.title_lbl.configure(text="Không tìm thấy chữ")

    def set_error(self, err_msg: str):
        if not self.winfo_exists():
            return
        target_box = self.trans_text or self.orig_text
        target_box.delete("1.0", tk.END)
        target_box.insert("1.0", f"❌ Lỗi: {err_msg}")
        self.title_lbl.configure(text="Có lỗi xảy ra")
        self.status_lbl.configure(text="Kiểm tra lại API Key trong Cài đặt")


# ---------------- MAIN CONTROL & SETTINGS APP ----------------
class SnipTranslateApp:
    def __init__(self):
        self.cfg = load_config()
        self.root = tk.Tk()
        self.root.title("SnipTranslate — SnipLite + AI Dịch tức thì")
        self.root.geometry("510x585")
        self.root.resizable(False, False)
        self.root.configure(bg="#f8f9fa")

        self.event_queue: "queue.Queue[str]" = queue.Queue()
        self.hotkey_thread: Optional[GlobalHotkeyThread] = None
        self.active_overlay: Optional[SnipOverlay] = None
        self.last_popup: Optional[ResultPopup] = None

        self._build_ui()
        self._register_current_hotkey()
        self._poll_events()

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _build_ui(self):
        pad = tk.Frame(self.root, bg="#f8f9fa", padx=18, pady=14)
        pad.pack(fill=tk.BOTH, expand=True)

        tk.Label(
            pad, text="📸 SnipTranslate (SnipLite + AI)", bg="#f8f9fa", fg="#1a73e8",
            font=("Segoe UI", 15, "bold")
        ).pack(anchor="w")
        tk.Label(
            pad,
            text="Khoanh vùng ➜ Vẽ chú thích / Làm mờ / Ghim ảnh nổi / Copy ảnh / Đọc & Dịch AI",
            bg="#f8f9fa", fg="#5f6368", font=("Segoe UI", 9)
        ).pack(anchor="w", pady=(2, 12))

        self.snip_now_btn = tk.Button(
            pad,
            text=f"🚀 Chụp màn hình ngay ({self.cfg['hotkey']})",
            bg="#1a73e8", fg="#ffffff", activebackground="#1557b0",
            activeforeground="#ffffff", bd=0, pady=10,
            font=("Segoe UI", 11, "bold"), cursor="hand2",
            command=self.trigger_snip
        )
        self.snip_now_btn.pack(fill=tk.X, pady=(0, 6))

        self.hotkey_status = tk.Label(
            pad, text="", bg="#f8f9fa", fg="#1e8e3e", font=("Segoe UI", 9)
        )
        self.hotkey_status.pack(anchor="w", pady=(0, 10))

        card = tk.Frame(pad, bg="#ffffff", bd=1, relief=tk.SOLID, padx=14, pady=12)
        card.pack(fill=tk.BOTH, expand=True)

        row1 = tk.Frame(card, bg="#ffffff")
        row1.pack(fill=tk.X, pady=(0, 8))

        left1 = tk.Frame(row1, bg="#ffffff")
        left1.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))
        tk.Label(left1, text="Phím tắt toàn cục:", bg="#ffffff", font=("Segoe UI", 9, "bold")).pack(anchor="w")
        self.hotkey_var = tk.StringVar(value=self.cfg.get("hotkey", "Alt + Q"))
        ttk.Combobox(
            left1, textvariable=self.hotkey_var, values=list(HOTKEY_OPTIONS.keys()), state="readonly"
        ).pack(fill=tk.X, pady=(2, 0))

        right1 = tk.Frame(row1, bg="#ffffff")
        right1.pack(side=tk.LEFT, fill=tk.X, expand=True)
        tk.Label(right1, text="Dịch sang ngôn ngữ:", bg="#ffffff", font=("Segoe UI", 9, "bold")).pack(anchor="w")
        self.lang_var = tk.StringVar(value=self.cfg.get("target_lang", "Tiếng Việt"))
        ttk.Combobox(
            right1, textvariable=self.lang_var,
            values=["Tiếng Việt", "Tiếng Anh", "Tiếng Trung", "Tiếng Nhật", "Tiếng Hàn"],
            state="readonly"
        ).pack(fill=tk.X, pady=(2, 0))

        tk.Label(card, text="Chế độ AI (Hỗ trợ dự phòng khi hết quota):", bg="#ffffff", font=("Segoe UI", 9, "bold")).pack(anchor="w")
        self.provider_map = {
            "🔄 Tự động (Gemini ➜ dự phòng Groq)": "auto",
            "✨ Chỉ dùng Google Gemini": "gemini",
            "⚡ Chỉ dùng Groq Vision (Miễn phí)": "groq",
        }
        rev_map = {v: k for k, v in self.provider_map.items()}
        self.provider_var = tk.StringVar(value=rev_map.get(self.cfg.get("ai_provider", "auto"), "🔄 Tự động (Gemini ➜ dự phòng Groq)"))
        ttk.Combobox(
            card, textvariable=self.provider_var, values=list(self.provider_map.keys()), state="readonly"
        ).pack(fill=tk.X, pady=(2, 8))

        tk.Label(card, text="Gemini API Key (Chính):", bg="#ffffff", font=("Segoe UI", 9, "bold")).pack(anchor="w")
        self.gemini_key_var = tk.StringVar(value=self.cfg.get("gemini_api_key", ""))
        tk.Entry(card, textvariable=self.gemini_key_var, show="*", font=("Segoe UI", 10)).pack(fill=tk.X, pady=(2, 8))

        tk.Label(card, text="Groq API Key (Dự phòng miễn phí - tùy chọn):", bg="#ffffff", font=("Segoe UI", 9, "bold")).pack(anchor="w")
        self.groq_key_var = tk.StringVar(value=self.cfg.get("groq_api_key", ""))
        tk.Entry(card, textvariable=self.groq_key_var, show="*", font=("Segoe UI", 10)).pack(fill=tk.X, pady=(2, 8))

        tk.Label(card, text="Ngữ cảnh dịch (VD: in ấn, bao bì, phần mềm CTP):", bg="#ffffff", font=("Segoe UI", 9, "bold")).pack(anchor="w")
        self.context_var = tk.StringVar(value=self.cfg.get("context", ""))
        tk.Entry(card, textvariable=self.context_var, font=("Segoe UI", 10)).pack(fill=tk.X, pady=(2, 8))

        tk.Label(card, text="Thuật ngữ riêng (mỗi dòng: từ gốc = nghĩa dịch):", bg="#ffffff", font=("Segoe UI", 9, "bold")).pack(anchor="w")
        self.glossary_txt = tk.Text(card, height=3, font=("Segoe UI", 9), relief=tk.SOLID, bd=1)
        self.glossary_txt.pack(fill=tk.X, pady=(2, 10))
        self.glossary_txt.insert("1.0", self.cfg.get("glossary", ""))

        btn_row = tk.Frame(card, bg="#ffffff")
        btn_row.pack(fill=tk.X)
        tk.Button(
            btn_row, text="💾 Lưu cài đặt", bg="#1e8e3e", fg="#ffffff",
            activebackground="#137333", activeforeground="#ffffff",
            bd=0, padx=16, pady=7, font=("Segoe UI", 10, "bold"),
            cursor="hand2", command=self._save_settings
        ).pack(side=tk.RIGHT)

        tk.Button(
            btn_row, text="➖ Thu nhỏ xuống Taskbar", bg="#f1f3f4", fg="#202124",
            activebackground="#e8eaed", bd=0, padx=12, pady=7,
            font=("Segoe UI", 9), cursor="hand2",
            command=self.root.iconify
        ).pack(side=tk.LEFT)

    def _register_current_hotkey(self):
        if self.hotkey_thread:
            self.hotkey_thread.stop()
            self.hotkey_thread = None

        hk_name = self.cfg.get("hotkey", "Alt + Q")
        mods, vk = HOTKEY_OPTIONS.get(hk_name, HOTKEY_OPTIONS["Alt + Q"])
        self.hotkey_thread = GlobalHotkeyThread(mods, vk, lambda: self.event_queue.put("snip"))
        self.hotkey_thread.start()
        self.hotkey_thread.ready_event.wait(timeout=1.5)

        self.snip_now_btn.configure(text=f"🚀 Chụp màn hình ngay ({hk_name})")
        if self.hotkey_thread.registered:
            self.hotkey_status.configure(
                text=f"✅ Phím tắt [{hk_name}] đang hoạt động (thu nhỏ cửa sổ vẫn bấm được!)",
                fg="#1e8e3e",
            )
        else:
            self.hotkey_status.configure(
                text=f"⚠️ Phím [{hk_name}] đang bị phần mềm khác chiếm. Hãy đổi phím khác rồi Lưu.",
                fg="#d93025",
            )

    def _save_settings(self):
        self.cfg["hotkey"] = self.hotkey_var.get()
        self.cfg["target_lang"] = self.lang_var.get()
        self.cfg["ai_provider"] = self.provider_map.get(self.provider_var.get(), "auto")
        self.cfg["gemini_api_key"] = self.gemini_key_var.get().strip()
        self.cfg["groq_api_key"] = self.groq_key_var.get().strip()
        self.cfg["context"] = self.context_var.get().strip()
        self.cfg["glossary"] = self.glossary_txt.get("1.0", tk.END).strip()
        save_config(self.cfg)
        self._register_current_hotkey()
        messagebox.showinfo("SnipTranslate", "Đã lưu cài đặt thành công!")

    def _poll_events(self):
        try:
            while True:
                ev = self.event_queue.get_nowait()
                if ev == "snip":
                    self.trigger_snip()
        except queue.Empty:
            pass
        self.root.after(60, self._poll_events)

    def trigger_snip(self):
        if self.active_overlay and self.active_overlay.winfo_exists():
            return
        if self.last_popup and self.last_popup.winfo_exists():
            self.last_popup.destroy()
        self.root.update_idletasks()
        self.active_overlay = SnipOverlay(self.root, self._handle_snip_action)

    def _run_ai_popup(self, img: Image.Image, px: int, py: int, mode: str):
        popup = ResultPopup(self.root, px, py, mode=mode, on_resnip=self.trigger_snip)
        self.last_popup = popup

        def worker():
            t0 = time.time()
            try:
                res = run_ai_vision(img, self.cfg, mode=mode)
                elapsed = time.time() - t0
                self.root.after(
                    0,
                    lambda: popup.set_result(
                        res["original"],
                        res["translation"],
                        res["model_used"],
                        elapsed,
                        res["fallback_used"],
                    ),
                )
            except Exception as e:
                err_text = str(e)
                self.root.after(0, lambda: popup.set_error(err_text))

        threading.Thread(target=worker, daemon=True).start()

    def _handle_snip_action(
        self,
        action: str,
        clean_img: Image.Image,
        annotated_img: Image.Image,
        screen_x: int,
        screen_y: int,
        popup_x: int,
        popup_y: int,
    ):
        if action in ("translate", "ocr"):
            self._run_ai_popup(clean_img, popup_x, popup_y, mode=action)
        elif action == "pin":
            PinnedImageWindow(
                self.root,
                annotated_img,
                screen_x,
                screen_y,
                on_translate_img=self._run_ai_popup,
            )
        elif action == "copy":
            ok = copy_image_to_clipboard(annotated_img)
            if not ok:
                messagebox.showerror("SnipTranslate", "Không thể copy ảnh vào Clipboard.")
        elif action == "save":
            path = filedialog.asksaveasfilename(
                parent=self.root,
                defaultextension=".png",
                filetypes=[("PNG Image", "*.png"), ("JPEG Image", "*.jpg")],
                initialfile=f"snip_{int(time.time())}.png",
            )
            if path:
                annotated_img.save(path)

    def _on_close(self):
        if self.hotkey_thread:
            self.hotkey_thread.stop()
        self.root.destroy()

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    app = SnipTranslateApp()
    app.run()
