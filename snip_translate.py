import base64
from collections import OrderedDict
import csv
import ctypes
from ctypes import wintypes
import hashlib
import io
import json
import math
import os
import queue
import re
import sys
import threading
import time
import tkinter as tk
from tkinter import ttk, messagebox, filedialog
from typing import Dict, Any, Tuple, Optional, List
import winreg

import keyring
from keyring.errors import PasswordDeleteError
from PIL import Image, ImageDraw, ImageEnhance, ImageFont, ImageGrab, ImageTk
import pystray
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
    "Alt + W": (MOD_ALT | MOD_NOREPEAT, ord("W")),
    "F1": (MOD_NOREPEAT, 0x70),
    "F2": (MOD_NOREPEAT, 0x71),
    "Ctrl + Shift + D": (MOD_CONTROL | MOD_SHIFT | MOD_NOREPEAT, ord("D")),
    "Ctrl + Shift + W": (MOD_CONTROL | MOD_SHIFT | MOD_NOREPEAT, ord("W")),
    "Alt + A": (MOD_ALT | MOD_NOREPEAT, ord("A")),
    "Alt + S": (MOD_ALT | MOD_NOREPEAT, ord("S")),
}

def _get_app_dir() -> str:
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


APP_DIR = _get_app_dir()
CONFIG_PATH = os.path.join(APP_DIR, "snip_config.json")
DAILY_USAGE_PATH = os.path.join(APP_DIR, "daily_usage.json")
KEYRING_SERVICE = "SnipTranslate"
SECRET_KEYS = ("gemini_api_key", "groq_api_key", "deepseek_api_key")
STARTUP_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
STARTUP_VALUE_NAME = "SnipTranslate"
SINGLE_INSTANCE_MUTEX_NAME = "Local\\SnipTranslate_SingleInstance_Mutex_v1"
ERROR_ALREADY_EXISTS = 183
LANG_CHOICES = ["Tiếng Việt", "Tiếng Trung", "Tiếng Anh", "Tiếng Nhật", "Tiếng Hàn"]
SOURCE_LANG_CHOICES = ["Tự nhận diện"] + LANG_CHOICES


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


def _keyring_get(key_name: str) -> str:
    try:
        val = keyring.get_password(KEYRING_SERVICE, key_name)
        return (val or "").strip()
    except Exception:
        return ""


def _keyring_set(key_name: str, value: str) -> None:
    cleaned = (value or "").strip()
    if cleaned:
        keyring.set_password(KEYRING_SERVICE, key_name, cleaned)
    else:
        try:
            keyring.delete_password(KEYRING_SERVICE, key_name)
        except PasswordDeleteError:
            pass
        except Exception:
            pass


def _get_startup_command() -> str:
    if getattr(sys, "frozen", False):
        return f'"{os.path.abspath(sys.executable)}"'
    py_exe = sys.executable
    pyw_exe = os.path.join(os.path.dirname(py_exe), "pythonw.exe")
    runner = pyw_exe if os.path.exists(pyw_exe) else py_exe
    return f'"{runner}" "{os.path.abspath(__file__)}"'


def is_windows_startup_enabled() -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, STARTUP_REG_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, STARTUP_VALUE_NAME)
            return bool(str(val).strip())
    except FileNotFoundError:
        return False
    except Exception:
        return False


def set_windows_startup(enabled: bool) -> None:
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, STARTUP_REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
        if enabled:
            winreg.SetValueEx(key, STARTUP_VALUE_NAME, 0, winreg.REG_SZ, _get_startup_command())
        else:
            try:
                winreg.DeleteValue(key, STARTUP_VALUE_NAME)
            except FileNotFoundError:
                pass


def _default_quota_for_model(model_name: str) -> int:
    m = (model_name or "").strip().lower()
    if "3.8-flash" in m or "2.5-pro" in m:
        return 20
    return 1000


def _today_str() -> str:
    return time.strftime("%Y-%m-%d")


def load_daily_usage(default_limit: int = 1000) -> Dict[str, Any]:
    today = _today_str()
    data: Dict[str, Any] = {
        "date": today,
        "count": 0,
        "limit": max(1, int(default_limit)),
        "quota_hit": False,
    }
    if os.path.exists(DAILY_USAGE_PATH):
        try:
            with open(DAILY_USAGE_PATH, "r", encoding="utf-8") as f:
                saved = json.load(f)
            if isinstance(saved, dict):
                saved_limit = int(saved.get("limit", default_limit) or default_limit)
                data["limit"] = max(1, saved_limit)
                if saved.get("date") == today:
                    data["count"] = max(0, int(saved.get("count", 0) or 0))
                    data["quota_hit"] = bool(saved.get("quota_hit", False))
        except Exception:
            pass
    return data


def save_daily_usage(usage: Dict[str, Any]) -> None:
    safe_usage = {
        "date": str(usage.get("date") or _today_str()),
        "count": max(0, int(usage.get("count", 0) or 0)),
        "limit": max(1, int(usage.get("limit", 1000) or 1000)),
        "quota_hit": bool(usage.get("quota_hit", False)),
    }
    try:
        with open(DAILY_USAGE_PATH, "w", encoding="utf-8") as f:
            json.dump(safe_usage, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def load_config() -> Dict[str, Any]:
    defaults: Dict[str, Any] = {
        "hotkey": "Alt + Q",
        "text_hotkey": "Alt + W",
        "target_lang": "Tiếng Việt",
        "ai_provider": "auto",
        "gemini_api_key": "",
        "gemini_model": "gemini-3.5-flash-lite",
        "groq_api_key": "",
        "deepseek_api_key": "",
        "deepseek_base_url": "https://api.deepseek.com",
        "deepseek_model": "deepseek-chat",
        "prefer_deepseek_zh_vi": True,
        "context": "",
        "glossary": "",
        "ai_privacy_confirmed": False,
        "start_with_windows": False,
    }
    migrated_plaintext = False
    saved_plain: Dict[str, Any] = {}
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                saved = json.load(f)
            if isinstance(saved, dict):
                saved_plain = dict(saved)
                # Chuyển API key dạng chữ thường (nếu còn từ bản cũ) sang Windows Credential Manager (keyring)
                for sk in SECRET_KEYS:
                    if sk in saved_plain:
                        raw_val = str(saved_plain.pop(sk) or "").strip()
                        if raw_val:
                            _keyring_set(sk, raw_val)
                        migrated_plaintext = True
                defaults.update(saved_plain)
        except Exception:
            pass

    # Nạp API key từ keyring (không đọc từ file JSON hay ../config.json)
    for sk in SECRET_KEYS:
        defaults[sk] = _keyring_get(sk)

    defaults["start_with_windows"] = is_windows_startup_enabled()

    if migrated_plaintext:
        try:
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump(saved_plain, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    return defaults


def save_config(cfg: Dict[str, Any]):
    # Lưu API key an toàn bằng keyring, tuyệt đối không ghi key vào file JSON
    for sk in SECRET_KEYS:
        _keyring_set(sk, str(cfg.get(sk, "") or ""))

    safe_cfg = {k: v for k, v in cfg.items() if k not in SECRET_KEYS}
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(safe_cfg, f, ensure_ascii=False, indent=2)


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
    if mode == "excel":
        system_prompt = (
            "Bạn là chuyên gia trích xuất bảng dữ liệu chính xác tuyệt đối từ hình ảnh sang định dạng Excel.\n"
            "Nhiệm vụ:\n"
            "- Phân tích toàn bộ bảng trong ảnh thành ma trận 2 chiều Hàng × Cột: {\"rows\": [[\"ô 1\", \"ô 2\"], ...]}.\n"
            "- GIỮ NGUYÊN mọi ô trống bằng chuỗi rỗng \"\" để tuyệt đối không bị lệch cột.\n"
            "- Đảm bảo các hàng có cấu trúc cột thẳng hàng nhất quán; giữ nguyên số liệu, mã hàng, đơn vị, dấu chấm phẩy.\n"
            'Chỉ trả về JSON hợp lệ dạng: {"rows": [["ô 1", "ô 2"], ...]}. Không thêm giải thích hay markdown.'
        )
        user_prompt = 'Trích xuất chính xác bảng trong ảnh thành ma trận 2 chiều hàng × cột, giữ ô trống "". Trả về JSON {"rows": [[...]]}.'
        return system_prompt, user_prompt

    if mode == "ocr":
        system_prompt = (
            "Bạn là chuyên gia OCR trích xuất văn bản chính xác từ hình ảnh. "
            "Nhiệm vụ:\n"
            "1. `original`: Đọc toàn bộ chữ, số, ký tự trong ảnh (tiếng Việt, Trung, Anh...), giữ nguyên xuống dòng tự nhiên.\n"
            "2. `table`: Nếu ảnh có cấu trúc dạng bảng/cột-hàng (Excel, hóa đơn, danh sách nhiều cột...), hãy trích xuất thành mảng 2 chiều các hàng và cột dạng [[\"ô 1\", \"ô 2\"], ...]; nếu chỉ là đoạn văn thường thì để mảng rỗng [].\n"
            'Chỉ trả về JSON hợp lệ dạng: {"original": "...", "translation": "", "table": []}. Không thêm giải thích hay markdown.'
        )
        user_prompt = 'Đọc chính xác toàn bộ chữ trong ảnh (kèm `table` nếu ảnh dạng bảng cột-hàng). Trả về JSON {"original": "...", "translation": "", "table": []}.'
        return system_prompt, user_prompt

    sys_parts = [
        f"Bạn là chuyên gia OCR và biên dịch chính xác sang {target_lang}.",
        "Nhiệm vụ:",
        "1. `original`: Đọc chính xác toàn bộ chữ có trong hình ảnh, giữ nguyên xuống dòng tự nhiên.",
        f"2. `translation`: Dịch sát nghĩa, tự nhiên toàn bộ nội dung sang {target_lang} (giữ nguyên mã sản phẩm, số liệu, đơn vị, tên riêng kỹ thuật). Nếu nội dung đã là {target_lang} thì giữ nguyên hoặc làm rõ gọn.",
        '3. `pinyin`: Nếu `original` có chứa chữ tiếng Trung (Hán tự), hãy phiên âm Pinyin có dấu thanh điệu đầy đủ tương ứng từng dòng; nếu không có chữ tiếng Trung thì để chuỗi rỗng "".',
        f"4. `table`: Nếu ảnh có cấu trúc dạng bảng/cột-hàng (Excel, bảng giá, đơn hàng, danh sách nhiều cột...), hãy trả về mảng 2 chiều [[\"ô 1\", \"ô 2\"], ...] đã dịch từng ô sang {target_lang} (giữ nguyên số liệu/mã hàng); nếu không phải dạng bảng thì để mảng rỗng [].",
        'Chỉ trả về đúng JSON hợp lệ dạng: {"original": "...", "pinyin": "...", "translation": "...", "table": []}. Không thêm giải thích hay markdown.',
    ]
    if context.strip():
        sys_parts.append(f"Ngữ cảnh chuyên ngành: {context.strip()}.")
    if glossary.strip():
        sys_parts.append(f"Bảng thuật ngữ bắt buộc tuân theo:\n{glossary.strip()}")

    system_prompt = "\n".join(sys_parts)
    user_prompt = f'Đọc chữ trong ảnh và dịch sang {target_lang} (kèm Pinyin nếu có chữ tiếng Trung, và `table` nếu ảnh dạng bảng cột-hàng). Trả về JSON {{"original": "...", "pinyin": "...", "translation": "...", "table": []}}.'
    return system_prompt, user_prompt


def _normalize_table(raw_table: Any) -> List[List[str]]:
    if not isinstance(raw_table, list):
        return []
    rows: List[List[str]] = []
    for row in raw_table:
        if isinstance(row, list):
            cleaned = [str(cell).strip() if cell is not None else "" for cell in row]
            if any(cleaned):
                rows.append(cleaned)
    return rows


def _format_tsv_for_excel(
    original: str,
    translation: str,
    pinyin: str,
    table: Optional[List[List[str]]],
    mode: str,
) -> str:
    """Tạo chuỗi TSV (ngăn cột bằng Tab, xuống dòng bằng CRLF) để dán thẳng thành hàng/cột vào Excel hoặc Google Sheets."""
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter="\t", lineterminator="\r\n")

    norm_table = _normalize_table(table)
    if norm_table and (any(len(r) >= 2 for r in norm_table) or len(norm_table) >= 2):
        for r in norm_table:
            writer.writerow(r)
        return buf.getvalue().rstrip("\r\n")

    if mode == "translate":
        orig_lines = [l.strip() for l in (original or "").splitlines() if l.strip()]
        trans_lines = [l.strip() for l in (translation or "").splitlines() if l.strip()]
        has_han = bool(re.search(r"[\u3400-\u4dbf\u4e00-\u9fff]", original or ""))
        pinyin_lines = [l.strip() for l in (pinyin or "").splitlines() if l.strip()] if has_han else []
        n = max(len(orig_lines), len(trans_lines), len(pinyin_lines))
        for i in range(n):
            o = orig_lines[i] if i < len(orig_lines) else ""
            t = trans_lines[i] if i < len(trans_lines) else ""
            if pinyin_lines:
                p = pinyin_lines[i] if i < len(pinyin_lines) else ""
                writer.writerow([o, p, t])
            else:
                writer.writerow([o, t])
        return buf.getvalue().rstrip("\r\n")

    # Chế độ OCR không có bảng từ AI: tự tách cột nếu có Tab / dấu | / nhiều khoảng trắng
    for line in (original or "").splitlines():
        s = line.strip()
        if not s:
            continue
        if "\t" in s:
            cols = [c.strip() for c in s.split("\t")]
        elif "|" in s:
            cols = [c.strip() for c in s.strip("|").split("|")]
        elif re.search(r"\s{2,}", s):
            cols = [c.strip() for c in re.split(r"\s{2,}", s) if c.strip()]
        else:
            cols = [s]
        writer.writerow(cols)
    return buf.getvalue().rstrip("\r\n")


def _call_groq_vision(
    groq_api_key: str,
    jpeg_bytes: bytes,
    system_prompt: str,
    user_prompt: str,
    cancel_event: Optional[threading.Event] = None,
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
        if cancel_event and cancel_event.is_set():
            raise RuntimeError("__CANCELLED__")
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
                verify=True,
            )
            if cancel_event and cancel_event.is_set():
                raise RuntimeError("__CANCELLED__")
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
            if str(e) == "__CANCELLED__":
                raise
            last_err = str(e)
    raise RuntimeError(f"Groq Vision lỗi: {sanitize_sensitive_text(str(last_err), [groq_api_key])}")


def sanitize_sensitive_text(text: str, extra_secrets: Optional[List[str]] = None) -> str:
    """Ẩn toàn bộ chuỗi API key/token khỏi thông báo lỗi trước khi hiển thị."""
    cleaned = text or ""
    if extra_secrets:
        for secret in extra_secrets:
            s = (secret or "").strip()
            if len(s) >= 6:
                cleaned = cleaned.replace(s, "[ĐÃ_ẨN]")
    cleaned = re.sub(r"(?i)([?&](?:api_?)?key=)[^&\s'\"\\]+", r"\1[ĐÃ_ẨN]", cleaned)
    cleaned = re.sub(r"(?i)(Bearer\s+)[^\s'\"\\]+", r"\1[ĐÃ_ẨN]", cleaned)
    cleaned = re.sub(r"AIza[0-9A-Za-z\-_]{20,}", "[ĐÃ_ẨN]", cleaned)
    cleaned = re.sub(r"gsk_[0-9A-Za-z\-_]{16,}", "[ĐÃ_ẨN]", cleaned)
    cleaned = re.sub(r"sk-[0-9A-Za-z\-_]{16,}", "[ĐÃ_ẨN]", cleaned)
    return cleaned


def format_ai_error(raw_error: str, extra_secrets: Optional[List[str]] = None) -> Tuple[str, str]:
    """Chuyển lỗi kỹ thuật từ AI API sang thông báo tiếng Việt dễ hiểu, vẫn giữ mã lỗi và che API key."""
    text = sanitize_sensitive_text((raw_error or "").strip(), extra_secrets)
    low = text.lower()

    # Giữ nguyên các thông báo cấu hình thân thiện tự sinh ra trong app
    if text.startswith(("Chưa nhập ", "Vui lòng nhập ")):
        return text, "Kiểm tra lại API Key trong Cài đặt"

    if re.search(r"\b503\b", low) or "unavailable" in low or "high demand" in low or "overloaded" in low:
        return (
            "Thao tác quá nhanh hoặc máy chủ AI đang quá tải, chưa kịp xử lý. Vui lòng thử lại sau giây lát (503).",
            "Máy chủ quá tải tạm thời (503) — thử lại sau vài giây",
        )

    if re.search(r"\b429\b", low) or "resource_exhausted" in low or "rate limit" in low or "too many requests" in low or "quota" in low:
        return (
            "Thao tác quá nhanh hoặc đã hết hạn mức gọi AI. Vui lòng chờ một lát rồi thử lại hoặc thêm Groq API Key dự phòng (429).",
            "Vượt giới hạn gọi API (429) — chờ vài giây rồi thử lại",
        )

    if re.search(r"\b504\b", low) or "deadline_exceeded" in low:
        return (
            "Máy chủ AI phản hồi quá lâu (hết thời gian chờ). Vui lòng thử lại sau giây lát (504).",
            "Hết thời gian chờ phản hồi (504)",
        )

    if "timed out" in low or "timeout" in low:
        return (
            "Kết nối tới máy chủ AI quá chậm (hết thời gian chờ). Vui lòng kiểm tra mạng và thử lại (Timeout).",
            "Hết thời gian chờ kết nối (Timeout)",
        )

    if re.search(r"\b502\b", low) or "bad gateway" in low:
        return (
            "Máy chủ AI đang gặp lỗi cổng kết nối tạm thời. Vui lòng thử lại sau giây lát (502).",
            "Sự cố tạm thời từ máy chủ AI (502)",
        )

    if re.search(r"\b500\b", low) or "internal" in low or "internal server error" in low:
        return (
            "Máy chủ AI đang gặp sự cố nội bộ tạm thời. Vui lòng thử lại sau giây lát (500).",
            "Sự cố tạm thời từ máy chủ AI (500)",
        )

    if (
        re.search(r"\b401\b", low)
        or "unauthenticated" in low
        or "api_key_invalid" in low
        or "api key not valid" in low
        or "invalid_api_key" in low
        or "invalid api key" in low
    ):
        return (
            "API Key không hợp lệ hoặc đã hết hạn. Vui lòng kiểm tra lại trong Cài đặt (401).",
            "Kiểm tra lại API Key trong Cài đặt (401)",
        )

    if re.search(r"\b403\b", low) or "permission_denied" in low or "forbidden" in low:
        return (
            "API Key không có quyền truy cập model này hoặc bị hạn chế khu vực. Vui lòng kiểm tra lại trong Cài đặt (403).",
            "Kiểm tra quyền API Key trong Cài đặt (403)",
        )

    if re.search(r"\b404\b", low) or "not_found" in low or "model not found" in low:
        return (
            "Không tìm thấy model AI (model không khả dụng hoặc đã ngừng hỗ trợ). Vui lòng kiểm tra cấu hình (404).",
            "Model AI không khả dụng (404)",
        )

    if re.search(r"\b400\b", low) or "invalid_argument" in low or "bad request" in low:
        return (
            "Yêu cầu gửi lên AI không hợp lệ (ảnh lỗi hoặc API Key sai định dạng). Vui lòng thử lại (400).",
            "Yêu cầu không hợp lệ (400)",
        )

    if any(
        kw in low
        for kw in (
            "connectionerror",
            "connection refused",
            "connection reset",
            "nameresolutionerror",
            "getaddrinfo",
            "failed to establish",
            "network is unreachable",
            "remotedisconnected",
            "sslerror",
            "proxyerror",
        )
    ):
        return (
            "Không thể kết nối tới máy chủ AI. Vui lòng kiểm tra lại kết nối mạng Internet và thử lại (Lỗi mạng).",
            "Kiểm tra lại kết nối Internet",
        )

    if any(kw in low for kw in ("expecting value", "jsondecodeerror", "unterminated string")):
        return (
            "AI trả về dữ liệu không đúng định dạng. Vui lòng thử chụp lại vùng chữ rõ nét hơn (Lỗi định dạng).",
            "Thử chụp lại vùng chữ rõ nét hơn",
        )

    return text, "Có lỗi xảy ra — thử lại hoặc kiểm tra Cài đặt"


def _normalize_excel_rows(raw_rows: Any) -> List[List[str]]:
    """Chuẩn hóa ma trận bảng Excel: giữ nguyên ô trống "" và cân bằng số cột giữa các hàng."""
    if not isinstance(raw_rows, list):
        return []
    rows: List[List[str]] = []
    for row in raw_rows:
        if isinstance(row, list):
            cleaned = [str(cell).strip() if cell is not None else "" for cell in row]
            rows.append(cleaned)
    if not rows:
        return []
    max_cols = max((len(r) for r in rows), default=0)
    if max_cols == 0:
        return []
    return [r + [""] * (max_cols - len(r)) for r in rows]


def _is_zh_vi_pair(source_text: str, target_lang: str, source_lang: str = "Tự nhận diện") -> bool:
    has_han = bool(re.search(r"[\u3400-\u4dbf\u4e00-\u9fff]", source_text or ""))
    return has_han or target_lang == "Tiếng Trung" or source_lang == "Tiếng Trung"


def _build_text_translate_prompts(
    source_text: str,
    source_lang: str,
    target_lang: str,
    context: str,
    glossary: str,
) -> Tuple[str, str]:
    src_desc = "tự động nhận diện ngôn ngữ nguồn" if source_lang == "Tự nhận diện" else f"ngôn ngữ nguồn là {source_lang}"
    sys_parts = [
        f"Bạn là chuyên gia biên dịch chính xác, tự nhiên ({src_desc}) sang {target_lang}.",
        "Nhiệm vụ:",
        f"1. `translation`: Dịch sát nghĩa, tự nhiên toàn bộ nội dung sang {target_lang} (giữ nguyên xuống dòng, mã sản phẩm, số liệu, đơn vị, tên riêng kỹ thuật).",
        '2. `pinyin`: Nếu văn bản nguồn HOẶC bản dịch có chữ tiếng Trung (Hán tự), hãy viết phiên âm Pinyin có dấu thanh điệu đầy đủ cho phần tiếng Trung tương ứng từng dòng; nếu không có tiếng Trung thì để chuỗi rỗng "".',
        'Chỉ trả về đúng JSON hợp lệ dạng: {"translation": "...", "pinyin": "..."}. Không thêm giải thích hay markdown.',
    ]
    if context.strip():
        sys_parts.append(f"Ngữ cảnh chuyên ngành: {context.strip()}.")
    if glossary.strip():
        sys_parts.append(f"Bảng thuật ngữ bắt buộc tuân theo:\n{glossary.strip()}")
    system_prompt = "\n".join(sys_parts)
    user_prompt = f"Hãy dịch văn bản sau sang {target_lang}:\n\n{source_text}"
    return system_prompt, user_prompt


def _call_deepseek_text(
    api_key: str,
    base_url: str,
    model_name: str,
    system_prompt: str,
    user_prompt: str,
    cancel_event: Optional[threading.Event] = None,
) -> Tuple[str, str]:
    if cancel_event and cancel_event.is_set():
        raise RuntimeError("__CANCELLED__")
    clean_base = (base_url or "https://api.deepseek.com").strip().rstrip("/")
    if not clean_base.startswith(("https://", "http://")):
        clean_base = "https://" + clean_base
    url = clean_base if clean_base.endswith("/chat/completions") else f"{clean_base}/chat/completions"
    model = (model_name or "deepseek-chat").strip() or "deepseek-chat"
    headers = {
        "Authorization": f"Bearer {api_key.strip()}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": model,
        "temperature": 0.1,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    resp = requests.post(url, headers=headers, json=payload, timeout=25, verify=True)
    if cancel_event and cancel_event.is_set():
        raise RuntimeError("__CANCELLED__")
    if resp.status_code != 200:
        try:
            err_msg = resp.json().get("error", {}).get("message", resp.text[:200])
        except Exception:
            err_msg = resp.text[:200]
        raise RuntimeError(f"HTTP {resp.status_code}: {sanitize_sensitive_text(str(err_msg), [api_key])}")
    content = resp.json().get("choices", [{}])[0].get("message", {}).get("content", "")
    if not content:
        raise RuntimeError("DeepSeek trả về nội dung trống.")
    return str(content).strip(), model


def _call_gemini_text(
    gemini_key: str,
    primary_model: str,
    system_prompt: str,
    user_prompt: str,
    cancel_event: Optional[threading.Event] = None,
) -> Tuple[str, str]:
    client = genai.Client(
        api_key=gemini_key,
        http_options=types.HttpOptions(timeout=25_000),
    )
    candidates = [primary_model or "gemini-3.5-flash-lite"]
    for m in ["gemini-3.5-flash-lite", "gemini-flash-lite-latest", "gemini-3.8-flash"]:
        if m not in candidates:
            candidates.append(m)
    gen_cfg = types.GenerateContentConfig(
        system_instruction=system_prompt,
        response_mime_type="application/json",
        temperature=0.1,
    )
    last_err = None
    for curr_model in candidates:
        if cancel_event and cancel_event.is_set():
            raise RuntimeError("__CANCELLED__")
        try:
            resp = client.models.generate_content(
                model=curr_model,
                contents=[user_prompt],
                config=gen_cfg,
            )
            if cancel_event and cancel_event.is_set():
                raise RuntimeError("__CANCELLED__")
            if resp.text:
                return str(resp.text).strip(), curr_model
        except Exception as e:
            if str(e) == "__CANCELLED__":
                raise
            last_err = sanitize_sensitive_text(str(e), [gemini_key])
            continue
    raise RuntimeError(f"Lỗi Gemini: {last_err}")


def _parse_translation_json_or_plain(raw_text: str) -> Tuple[str, str]:
    cleaned = _strip_json_fences(raw_text)
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return (
                str(parsed.get("translation", "")).strip(),
                str(parsed.get("pinyin", "")).strip(),
            )
    except Exception:
        pass
    return cleaned, ""


def run_ai_text_translate(
    source_text: str,
    cfg: Dict[str, Any],
    target_lang: str,
    source_lang: str = "Tự nhận diện",
    cancel_event: Optional[threading.Event] = None,
) -> Dict[str, Any]:
    """Dịch văn bản với Smart Routing: ưu tiên DeepSeek cho cặp Trung ↔ Việt (nếu có key & đang bật), fallback Gemini."""
    text_in = (source_text or "").strip()
    if not text_in:
        raise ValueError("Vui lòng nhập văn bản cần dịch.")

    gemini_key = (cfg.get("gemini_api_key") or "").strip()
    deepseek_key = (cfg.get("deepseek_api_key") or "").strip()
    deepseek_base = (cfg.get("deepseek_base_url") or "https://api.deepseek.com").strip()
    deepseek_model = (cfg.get("deepseek_model") or "deepseek-chat").strip()
    prefer_ds = bool(cfg.get("prefer_deepseek_zh_vi", True))
    primary_model = cfg.get("gemini_model") or "gemini-3.5-flash-lite"
    context = cfg.get("context") or ""
    glossary = cfg.get("glossary") or ""
    secrets = [gemini_key, deepseek_key]

    if not gemini_key and not deepseek_key:
        raise ValueError("Vui lòng nhập ít nhất 1 API Key (Gemini hoặc DeepSeek) trong Cài đặt.")

    system_prompt, user_prompt = _build_text_translate_prompts(
        text_in, source_lang, target_lang, context, glossary
    )

    use_deepseek_first = bool(
        deepseek_key and (
            (prefer_ds and _is_zh_vi_pair(text_in, target_lang, source_lang))
            or not gemini_key
        )
    )
    last_error = None

    if use_deepseek_first:
        try:
            raw, used_model = _call_deepseek_text(
                deepseek_key, deepseek_base, deepseek_model, system_prompt, user_prompt, cancel_event=cancel_event
            )
            tr, py = _parse_translation_json_or_plain(raw)
            return {
                "original": text_in,
                "translation": tr,
                "pinyin": py,
                "model_used": used_model,
                "fallback_used": False,
            }
        except Exception as e:
            if str(e) == "__CANCELLED__":
                raise
            last_error = sanitize_sensitive_text(str(e), secrets)
            if not gemini_key:
                raise RuntimeError(f"Lỗi DeepSeek: {last_error}")

    if gemini_key:
        try:
            raw, used_model = _call_gemini_text(
                gemini_key, primary_model, system_prompt, user_prompt, cancel_event=cancel_event
            )
            tr, py = _parse_translation_json_or_plain(raw)
            return {
                "original": text_in,
                "translation": tr,
                "pinyin": py,
                "model_used": used_model,
                "fallback_used": bool(use_deepseek_first),
            }
        except Exception as e:
            if str(e) == "__CANCELLED__":
                raise
            safe_e = sanitize_sensitive_text(str(e), secrets)
            last_error = f"{last_error} | {safe_e}" if last_error else safe_e

    if deepseek_key and not use_deepseek_first:
        try:
            raw, used_model = _call_deepseek_text(
                deepseek_key, deepseek_base, deepseek_model, system_prompt, user_prompt, cancel_event=cancel_event
            )
            tr, py = _parse_translation_json_or_plain(raw)
            return {
                "original": text_in,
                "translation": tr,
                "pinyin": py,
                "model_used": used_model,
                "fallback_used": True,
            }
        except Exception as e:
            if str(e) == "__CANCELLED__":
                raise
            safe_e = sanitize_sensitive_text(str(e), secrets)
            last_error = f"{last_error} | {safe_e}" if last_error else safe_e

    raise RuntimeError(f"Lỗi AI: {sanitize_sensitive_text(str(last_error), secrets)}")


def run_ai_vision(
    img: Image.Image,
    cfg: Dict[str, Any],
    mode: str = "translate",
    cancel_event: Optional[threading.Event] = None,
    jpeg_bytes: Optional[bytes] = None,
) -> Dict[str, Any]:
    provider = (cfg.get("ai_provider") or "auto").strip().lower()
    gemini_key = (cfg.get("gemini_api_key") or "").strip()
    groq_key = (cfg.get("groq_api_key") or "").strip()
    deepseek_key = (cfg.get("deepseek_api_key") or "").strip()
    deepseek_base = (cfg.get("deepseek_base_url") or "https://api.deepseek.com").strip()
    deepseek_model = (cfg.get("deepseek_model") or "deepseek-chat").strip()
    prefer_ds = bool(cfg.get("prefer_deepseek_zh_vi", True))
    secrets = [gemini_key, groq_key, deepseek_key]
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

    if jpeg_bytes is None:
        jpeg_bytes = _prepare_jpeg_bytes(img)

    # Nếu dịch sang Tiếng Trung và có bật ưu tiên DeepSeek -> OCR ảnh bằng Vision trước, rồi dịch bằng DeepSeek
    two_step_for_zh_target = (
        mode == "translate"
        and target_lang == "Tiếng Trung"
        and prefer_ds
        and bool(deepseek_key)
    )
    vision_mode = "ocr" if two_step_for_zh_target else mode
    system_prompt, user_prompt = _build_prompts(vision_mode, target_lang, context, glossary)
    last_error = None
    vision_result: Optional[Dict[str, Any]] = None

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
            if cancel_event and cancel_event.is_set():
                raise RuntimeError("__CANCELLED__")
            try:
                resp = client.models.generate_content(
                    model=curr_model,
                    contents=[image_part, user_prompt],
                    config=gen_cfg,
                )
                if cancel_event and cancel_event.is_set():
                    raise RuntimeError("__CANCELLED__")
                if resp.text:
                    parsed = json.loads(_strip_json_fences(resp.text))
                    if mode == "excel":
                        return {
                            "rows": _normalize_excel_rows(parsed.get("rows") or parsed.get("table")),
                            "model_used": curr_model,
                            "fallback_used": False,
                        }
                    vision_result = {
                        "original": str(parsed.get("original", "")).strip(),
                        "pinyin": str(parsed.get("pinyin", "")).strip(),
                        "translation": str(parsed.get("translation", "")).strip(),
                        "table": _normalize_table(parsed.get("table")),
                        "model_used": curr_model,
                        "fallback_used": False,
                    }
                    break
            except Exception as e:
                if str(e) == "__CANCELLED__":
                    raise
                last_error = sanitize_sensitive_text(str(e), secrets)
                continue

    if vision_result is None and provider in ("auto", "groq") and groq_key:
        if cancel_event and cancel_event.is_set():
            raise RuntimeError("__CANCELLED__")
        try:
            text, used_model = _call_groq_vision(
                groq_key, jpeg_bytes, system_prompt, user_prompt, cancel_event=cancel_event
            )
            parsed = json.loads(_strip_json_fences(text))
            if mode == "excel":
                return {
                    "rows": _normalize_excel_rows(parsed.get("rows") or parsed.get("table")),
                    "model_used": used_model,
                    "fallback_used": provider == "auto" and bool(gemini_key),
                }
            vision_result = {
                "original": str(parsed.get("original", "")).strip(),
                "pinyin": str(parsed.get("pinyin", "")).strip(),
                "translation": str(parsed.get("translation", "")).strip(),
                "table": _normalize_table(parsed.get("table")),
                "model_used": used_model,
                "fallback_used": provider == "auto" and bool(gemini_key),
            }
        except Exception as e:
            if str(e) == "__CANCELLED__":
                raise
            safe_e = sanitize_sensitive_text(str(e), secrets)
            last_error = f"{last_error} | {safe_e}" if last_error else safe_e

    if vision_result is None:
        raise RuntimeError(f"Lỗi AI: {sanitize_sensitive_text(str(last_error), secrets)}")

    # Smart Routing sau OCR ảnh: nếu cặp Trung ↔ Việt và có bật ưu tiên DeepSeek -> dịch bằng DeepSeek (fallback Gemini)
    if mode == "translate" and prefer_ds and deepseek_key and vision_result.get("original"):
        orig_txt = vision_result["original"]
        if _is_zh_vi_pair(orig_txt, target_lang):
            try:
                ds_sys, ds_usr = _build_text_translate_prompts(
                    orig_txt, "Tự nhận diện", target_lang, context, glossary
                )
                raw_ds, ds_model = _call_deepseek_text(
                    deepseek_key, deepseek_base, deepseek_model, ds_sys, ds_usr, cancel_event=cancel_event
                )
                tr_ds, py_ds = _parse_translation_json_or_plain(raw_ds)
                if tr_ds:
                    vision_result["translation"] = tr_ds
                    if py_ds:
                        vision_result["pinyin"] = py_ds
                    vision_result["model_used"] = f"{ds_model} + OCR:{vision_result['model_used']}"
            except Exception as e:
                if str(e) == "__CANCELLED__":
                    raise
                # Nếu là bước 2 bắt buộc (đích Tiếng Trung) mà DeepSeek lỗi -> fallback sang Gemini dịch text
                if two_step_for_zh_target and not vision_result.get("translation") and gemini_key:
                    try:
                        ds_sys, ds_usr = _build_text_translate_prompts(
                            orig_txt, "Tự nhận diện", target_lang, context, glossary
                        )
                        raw_g, g_model = _call_gemini_text(
                            gemini_key, primary_model, ds_sys, ds_usr, cancel_event=cancel_event
                        )
                        tr_g, py_g = _parse_translation_json_or_plain(raw_g)
                        vision_result["translation"] = tr_g
                        if py_g:
                            vision_result["pinyin"] = py_g
                        vision_result["model_used"] = g_model
                        vision_result["fallback_used"] = True
                    except Exception:
                        pass

    return vision_result


# ---------------- ANNOTATION RENDERING ON PIL IMAGE ----------------
DRAW_COLORS = [
    ("Đỏ", "#ff2d20"),
    ("Xanh dương", "#1a73e8"),
    ("Hồng", "#ec4899"),
    ("Xanh lá", "#16a34a"),
]


def _load_annotation_font(size: int = 20):
    for font_name in ("segoeuib.ttf", "segoeui.ttf", "arialbd.ttf", "arial.ttf"):
        try:
            return ImageFont.truetype(font_name, size)
        except Exception:
            continue
    return ImageFont.load_default()


def render_annotations_on_image(base_img: Image.Image, annotations: List[Dict[str, Any]]) -> Image.Image:
    """Vẽ tất cả chú thích (hình vuông, tròn, tam giác, đường thẳng, mũi tên, bút, chữ, làm mờ) lên bản sao ảnh gốc."""
    out = base_img.convert("RGB").copy()
    draw = ImageDraw.Draw(out)
    img_w, img_h = out.size

    for ann in annotations:
        kind = ann.get("type")
        color = ann.get("color", "#ff2d20")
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
            draw.rectangle([min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)], outline=color, width=3)
        elif kind == "circle":
            x1, y1, x2, y2 = ann["bbox"]
            draw.ellipse([min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)], outline=color, width=3)
        elif kind == "triangle":
            x1, y1, x2, y2 = ann["bbox"]
            top = ((x1 + x2) / 2, y1)
            bl = (x1, y2)
            br = (x2, y2)
            draw.polygon([top, bl, br], outline=color, width=3)
        elif kind == "line":
            x1, y1, x2, y2 = ann["bbox"]
            draw.line([(x1, y1), (x2, y2)], fill=color, width=3)
        elif kind == "arrow":
            x1, y1, x2, y2 = ann["bbox"]
            draw.line([(x1, y1), (x2, y2)], fill=color, width=3)
            angle = math.atan2(y2 - y1, x2 - x1)
            head_len = 14
            a1 = angle + math.radians(150)
            a2 = angle - math.radians(150)
            p1 = (x2 + head_len * math.cos(a1), y2 + head_len * math.sin(a1))
            p2 = (x2 + head_len * math.cos(a2), y2 + head_len * math.sin(a2))
            draw.polygon([(x2, y2), p1, p2], fill=color)
        elif kind == "pen":
            pts = ann.get("points", [])
            if len(pts) >= 2:
                draw.line(pts, fill=color, width=3, joint="curve")
        elif kind == "text":
            tx, ty = ann["pos"]
            txt = ann.get("text", "")
            if txt:
                font = _load_annotation_font(20)
                draw.text((tx, ty), txt, fill=color, font=font)
        elif kind == "number":
            nx, ny = ann["pos"]
            num_str = str(ann.get("num", 1))
            r = 13 if len(num_str) == 1 else 15
            draw.ellipse(
                [nx - r, ny - r, nx + r, ny + r],
                fill=color,
                outline="#ffffff",
                width=2,
            )
            font = _load_annotation_font(15 if len(num_str) == 1 else 13)
            draw.text((nx, ny), num_str, fill="#ffffff", font=font, anchor="mm")

    return out


def render_redacted_for_ai(base_img: Image.Image, annotations: List[Dict[str, Any]]) -> Image.Image:
    """Áp dụng bắt buộc các vùng làm mờ (mosaic) lên ảnh trước khi gửi tới cả Gemini và Groq."""
    mosaic_only = [ann for ann in annotations if ann.get("type") == "mosaic"]
    if not mosaic_only:
        return base_img.convert("RGB").copy()
    return render_annotations_on_image(base_img, mosaic_only)


# ---------------- WIN32 GLOBAL HOTKEY LISTENER (DUAL HOTKEYS) ----------------
class GlobalHotkeyThread(threading.Thread):
    def __init__(self, hk1: Tuple[int, int], on_trigger_1, hk2: Optional[Tuple[int, int]] = None, on_trigger_2=None):
        super().__init__(daemon=True)
        self.hk1 = hk1
        self.on_trigger_1 = on_trigger_1
        self.hk2 = hk2
        self.on_trigger_2 = on_trigger_2
        self.thread_id: Optional[int] = None
        self.registered = False
        self.registered_2 = False
        self.ready_event = threading.Event()

    def run(self):
        self.thread_id = kernel32.GetCurrentThreadId()
        self.registered = bool(user32.RegisterHotKey(None, 1, self.hk1[0], self.hk1[1]))
        if self.hk2 and self.hk2 != self.hk1:
            self.registered_2 = bool(user32.RegisterHotKey(None, 2, self.hk2[0], self.hk2[1]))
        self.ready_event.set()
        if not self.registered and not self.registered_2:
            return
        msg = wintypes.MSG()
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) != 0:
                if msg.message == WM_HOTKEY:
                    if msg.wParam == 1 and self.on_trigger_1:
                        self.on_trigger_1()
                    elif msg.wParam == 2 and self.on_trigger_2:
                        self.on_trigger_2()
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            if self.registered:
                user32.UnregisterHotKey(None, 1)
            if self.registered_2:
                user32.UnregisterHotKey(None, 2)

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
    def __init__(self, master, on_action, auto_translate: bool = False):
        super().__init__(master)
        self.on_action = on_action
        self.auto_translate = auto_translate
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
            self.vw // 2 - 320, 14, self.vw // 2 + 320, 44,
            fill="#1f2937", outline="#374151", width=1
        )
        self.canvas.create_text(
            self.vw // 2, 29,
            text="Kéo chuột khoanh vùng  •  Vẽ / Dịch / Ghim  •  Ctrl+S Lưu  •  Ctrl+C Copy  •  Ctrl+Z Hoàn tác  •  Esc Hủy",
            fill="#f9fafb",
            font=("Segoe UI", 9, "bold"),
        )

        # Trạng thái vùng chọn & vẽ chú thích
        self.phase = "select"  # "select" | "toolbar"
        self.sel_bbox: Optional[Tuple[int, int, int, int]] = None
        self.base_crop: Optional[Image.Image] = None
        self.annotations: List[Dict[str, Any]] = []
        self.active_tool: Optional[str] = None  # None | "rect" | "circle" | "triangle" | "line" | "arrow" | "pen" | "text" | "mosaic"
        self.active_color: str = DRAW_COLORS[0][1]
        self.tool_buttons: Dict[str, tk.Button] = {}
        self.color_frames: Dict[str, tk.Frame] = {}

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
        self.text_entry: Optional[tk.Entry] = None
        self.text_win_id = None
        self.text_pos: Optional[Tuple[int, int]] = None

        self.canvas.bind("<ButtonPress-1>", self._on_press)
        self.canvas.bind("<B1-Motion>", self._on_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_release)
        self.canvas.bind("<ButtonPress-3>", self._on_right_click)
        self.bind("<Escape>", self._on_escape)
        self.bind("<Control-z>", self._on_ctrl_z)
        self.bind("<Control-Z>", self._on_ctrl_z)
        self.bind("<Control-s>", self._on_ctrl_s)
        self.bind("<Control-S>", self._on_ctrl_s)
        self.bind("<Control-c>", self._on_ctrl_c)
        self.bind("<Control-C>", self._on_ctrl_c)
        self.focus_force()

    def _on_escape(self, event=None):
        if self.text_entry is not None:
            self._cancel_text_input()
            return
        self.destroy()

    def _on_ctrl_z(self, event=None):
        if self.text_entry is not None:
            return
        self._undo_annotation()

    def _on_ctrl_s(self, event=None):
        if self.text_entry is not None:
            self._commit_text_input()
        if self.phase == "toolbar" and self.sel_bbox:
            self._finish("save")

    def _on_ctrl_c(self, event=None):
        if self.text_entry is not None:
            return
        if self.phase == "toolbar" and self.sel_bbox:
            self._finish("copy")

    def _open_text_input(self, canvas_x: int, canvas_y: int):
        if not self.sel_bbox:
            return
        self._commit_text_input()
        x1, y1, x2, y2 = self.sel_bbox
        self.text_pos = (canvas_x - x1, canvas_y - y1)
        self.text_entry = tk.Entry(
            self.canvas,
            font=("Segoe UI", 13, "bold"),
            fg=self.active_color,
            bg="#ffffff",
            insertbackground=self.active_color,
            relief=tk.SOLID,
            bd=1,
            width=22,
        )
        self.text_win_id = self.canvas.create_window(canvas_x, canvas_y, window=self.text_entry, anchor=tk.NW)
        self.text_entry.bind("<Return>", lambda e: self._commit_text_input())
        self.text_entry.bind("<Escape>", lambda e: self._cancel_text_input())
        self.text_entry.focus_force()

    def _commit_text_input(self):
        if self.text_entry is None:
            return
        val = self.text_entry.get().strip()
        pos = self.text_pos
        self._cancel_text_input()
        if val and pos is not None:
            self.annotations.append({
                "type": "text",
                "pos": pos,
                "text": val,
                "color": self.active_color,
            })
            self._redraw_annotated_cutout()

    def _cancel_text_input(self):
        if self.text_win_id:
            self.canvas.delete(self.text_win_id)
            self.text_win_id = None
        if self.text_entry is not None:
            self.text_entry.destroy()
            self.text_entry = None
        self.text_pos = None
        self.focus_force()

    def _on_right_click(self, event):
        if self.text_entry is not None:
            self._cancel_text_input()
            return
        if self.active_tool:
            self._select_tool(None)
        else:
            self.destroy()

    def _clear_selection_graphics(self):
        self._cancel_text_input()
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
        if self.text_entry is not None:
            self._commit_text_input()
        if self.phase == "toolbar" and self.sel_bbox:
            x1, y1, x2, y2 = self.sel_bbox
            # Nếu đang chọn công cụ vẽ & bấm bên trong vùng chọn
            if self.active_tool and (x1 <= event.x <= x2 and y1 <= event.y <= y2):
                if self.active_tool == "text":
                    self._open_text_input(event.x, event.y)
                    return
                if self.active_tool == "number":
                    next_num = sum(1 for a in self.annotations if a.get("type") == "number") + 1
                    self.annotations.append({
                        "type": "number",
                        "pos": (event.x - x1, event.y - y1),
                        "num": next_num,
                        "color": self.active_color,
                    })
                    self._redraw_annotated_cutout()
                    return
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

            color = self.active_color
            if self.active_tool == "rect":
                self.temp_draw_id = self.canvas.create_rectangle(
                    self.start_x, self.start_y, cx, cy, outline=color, width=3
                )
            elif self.active_tool == "circle":
                self.temp_draw_id = self.canvas.create_oval(
                    self.start_x, self.start_y, cx, cy, outline=color, width=3
                )
            elif self.active_tool == "triangle":
                mid_x = (self.start_x + cx) / 2
                self.temp_draw_id = self.canvas.create_polygon(
                    mid_x, self.start_y, self.start_x, cy, cx, cy,
                    outline=color, fill="", width=3
                )
            elif self.active_tool == "line":
                self.temp_draw_id = self.canvas.create_line(
                    self.start_x, self.start_y, cx, cy, fill=color, width=3
                )
            elif self.active_tool == "mosaic":
                self.temp_draw_id = self.canvas.create_rectangle(
                    self.start_x, self.start_y, cx, cy, outline="#f59e0b", width=2, dash=(4, 3)
                )
            elif self.active_tool == "arrow":
                self.temp_draw_id = self.canvas.create_line(
                    self.start_x, self.start_y, cx, cy, fill=color, width=3, arrow=tk.LAST
                )
            elif self.active_tool == "pen":
                self.current_pen_pts.append((cx - x1, cy - y1))
                flat = []
                for px, py in self.current_pen_pts:
                    flat.extend([px + x1, py + y1])
                if len(flat) >= 4:
                    self.temp_draw_id = self.canvas.create_line(*flat, fill=color, width=3, smooth=True)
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

            if self.active_tool in ("rect", "circle", "triangle", "line", "arrow", "mosaic"):
                if abs(cx - self.start_x) > 3 or abs(cy - self.start_y) > 3:
                    self.annotations.append({
                        "type": self.active_tool,
                        "bbox": (self.start_x - x1, self.start_y - y1, cx - x1, cy - y1),
                        "color": self.active_color,
                    })
            elif self.active_tool == "pen" and len(self.current_pen_pts) >= 2:
                self.annotations.append({
                    "type": "pen",
                    "points": list(self.current_pen_pts),
                    "color": self.active_color,
                })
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
        if self.auto_translate:
            self._finish("translate")
            return
        self.phase = "toolbar"
        self._show_floating_toolbar()

    def _select_tool(self, tool_name: Optional[str]):
        self._commit_text_input()
        self.active_tool = None if self.active_tool == tool_name else tool_name
        for name, btn in self.tool_buttons.items():
            if name == self.active_tool:
                btn.configure(bg="#1a73e8", fg="#ffffff")
            else:
                btn.configure(bg="#ffffff", fg="#202124")
        if self.active_tool == "text":
            self.configure(cursor="xterm")
        elif self.active_tool:
            self.configure(cursor="crosshair")
        else:
            self.configure(cursor="arrow")

    def _select_color(self, hex_color: str):
        self.active_color = hex_color
        for c, frame in self.color_frames.items():
            frame.configure(bg="#202124" if c == hex_color else "#ffffff")
        if self.text_entry is not None:
            self.text_entry.configure(fg=hex_color, insertbackground=hex_color)

    def _undo_annotation(self):
        if self.annotations:
            self.annotations.pop()
            self._redraw_annotated_cutout()

    def _show_floating_toolbar(self):
        if not self.sel_bbox:
            return
        x1, y1, x2, y2 = self.sel_bbox

        self.toolbar_frame = tk.Frame(self.canvas, bg="#ffffff", bd=1, relief=tk.SOLID, padx=5, pady=4)
        self.tool_buttons = {}
        self.color_frames = {}

        # Hàng 1: Công cụ vẽ hình, chữ, làm mờ, hoàn tác & bảng chọn màu
        row_draw = tk.Frame(self.toolbar_frame, bg="#ffffff")
        row_draw.pack(fill=tk.X, pady=(0, 3))

        def add_tool_btn(key: str, text: str):
            btn = tk.Button(
                row_draw, text=text, bg="#ffffff", fg="#202124",
                activebackground="#e8f0fe", bd=0, padx=6, pady=3,
                font=("Segoe UI", 9), cursor="hand2",
                command=lambda k=key: self._select_tool(k)
            )
            btn.pack(side=tk.LEFT, padx=1)
            self.tool_buttons[key] = btn

        add_tool_btn("rect", "⬜ Vuông")
        add_tool_btn("circle", "⭕ Tròn")
        add_tool_btn("triangle", "△ Tam giác")
        add_tool_btn("line", "╱ Đường")
        add_tool_btn("arrow", "↗️ Mũi tên")
        add_tool_btn("pen", "✏️ Bút")
        add_tool_btn("text", "T Chữ")
        add_tool_btn("number", "① Số")
        add_tool_btn("mosaic", "🟦 Mờ")

        tk.Button(
            row_draw, text="↩️", bg="#ffffff", fg="#5f6368",
            activebackground="#f1f3f4", bd=0, padx=6, pady=3,
            font=("Segoe UI", 9, "bold"), cursor="hand2",
            command=self._undo_annotation
        ).pack(side=tk.LEFT, padx=1)

        # Vạch ngăn cách trước bảng màu
        tk.Frame(row_draw, bg="#dadce0", width=1, height=20).pack(side=tk.LEFT, padx=5, fill=tk.Y)

        # Bảng chọn màu (Đỏ, Xanh dương, Hồng, Xanh lá)
        for _label, hex_color in DRAW_COLORS:
            border_bg = "#202124" if hex_color == self.active_color else "#ffffff"
            swatch_wrap = tk.Frame(row_draw, bg=border_bg, padx=2, pady=2)
            swatch_wrap.pack(side=tk.LEFT, padx=2)
            tk.Button(
                swatch_wrap, text="", bg=hex_color, activebackground=hex_color,
                bd=0, width=2, height=1, cursor="hand2",
                command=lambda c=hex_color: self._select_color(c),
            ).pack()
            self.color_frames[hex_color] = swatch_wrap

        # Đường ngăn ngang giữa 2 hàng
        tk.Frame(self.toolbar_frame, bg="#e8eaed", height=1).pack(fill=tk.X, pady=2)

        # Hàng 2: Nhóm hành động chính (SnipLite + AI)
        row_act = tk.Frame(self.toolbar_frame, bg="#ffffff")
        row_act.pack(fill=tk.X, pady=(2, 0))

        tk.Button(
            row_act, text="🌐 Dịch", bg="#1a73e8", fg="#ffffff",
            activebackground="#1557b0", activeforeground="#ffffff",
            bd=0, padx=10, pady=4, font=("Segoe UI", 9, "bold"),
            cursor="hand2", command=lambda: self._finish("translate")
        ).pack(side=tk.LEFT, padx=2)

        tk.Button(
            row_act, text="📝 OCR", bg="#e8f0fe", fg="#1a73e8",
            activebackground="#d2e3fc", bd=0, padx=9, pady=4,
            font=("Segoe UI", 9, "bold"), cursor="hand2",
            command=lambda: self._finish("ocr")
        ).pack(side=tk.LEFT, padx=2)

        tk.Button(
            row_act, text="📊 Excel", bg="#ecfdf5", fg="#047857",
            activebackground="#d1fae5", bd=0, padx=9, pady=4,
            font=("Segoe UI", 9, "bold"), cursor="hand2",
            command=lambda: self._finish("excel")
        ).pack(side=tk.LEFT, padx=2)

        tk.Button(
            row_act, text="📌 Ghim", bg="#fef7e0", fg="#b06000",
            activebackground="#feefc3", bd=0, padx=9, pady=4,
            font=("Segoe UI", 9, "bold"), cursor="hand2",
            command=lambda: self._finish("pin")
        ).pack(side=tk.LEFT, padx=2)

        tk.Button(
            row_act, text="📋 Copy (Ctrl+C)", bg="#e6f4ea", fg="#137333",
            activebackground="#ceead6", bd=0, padx=9, pady=4,
            font=("Segoe UI", 9, "bold"), cursor="hand2",
            command=lambda: self._finish("copy")
        ).pack(side=tk.LEFT, padx=2)

        tk.Button(
            row_act, text="💾 Lưu (Ctrl+S)", bg="#f1f3f4", fg="#202124",
            activebackground="#e8eaed", bd=0, padx=9, pady=4,
            font=("Segoe UI", 9), cursor="hand2",
            command=lambda: self._finish("save")
        ).pack(side=tk.LEFT, padx=2)

        tk.Button(
            row_act, text="✕", bg="#fce8e6", fg="#d93025",
            activebackground="#fad2cf", bd=0, padx=8, pady=4,
            font=("Segoe UI", 9, "bold"), cursor="hand2",
            command=self.destroy
        ).pack(side=tk.RIGHT, padx=(6, 1))

        self.toolbar_frame.update_idletasks()
        tb_w = self.toolbar_frame.winfo_reqwidth()
        tb_h = self.toolbar_frame.winfo_reqheight()

        tb_x = min(max(x2 - tb_w, 8), self.vw - tb_w - 8)
        tb_y = y2 + 8 if (y2 + tb_h + 12 < self.vh) else max(8, y1 - tb_h - 8)
        self.toolbar_win_id = self.canvas.create_window(tb_x, tb_y, window=self.toolbar_frame, anchor=tk.NW)

    def _finish(self, action: str):
        self._commit_text_input()
        if not self.sel_bbox or not self.base_crop:
            self.destroy()
            return
        x1, y1, x2, y2 = self.sel_bbox
        clean_img = self.base_crop.copy()
        ai_img = render_redacted_for_ai(clean_img, self.annotations)
        annotated_img = render_annotations_on_image(clean_img, self.annotations)
        screen_x = self.vx + x1
        screen_y = self.vy + y1
        popup_x = self.vx + x2 + 12
        popup_y = self.vy + y1
        self.destroy()
        self.on_action(action, ai_img, annotated_img, screen_x, screen_y, popup_x, popup_y)


# ---------------- FLOATING TRANSLATION / OCR POPUP ----------------
class ResultPopup(tk.Toplevel):
    def __init__(
        self,
        master,
        anchor_x: int,
        anchor_y: int,
        mode: str,
        on_resnip,
        on_cancel=None,
        on_retranslate=None,
        initial_target_lang: str = "Tiếng Việt",
    ):
        super().__init__(master)
        self.on_resnip = on_resnip
        self.on_cancel = on_cancel
        self.on_retranslate = on_retranslate
        self.mode = mode
        self.pinned = True
        self._is_loading = True
        self._last_original = ""
        self._min_w = 380
        self._min_h = 300 if mode == "translate" else 230
        self._resize_edges = ""
        self._rs_x = 0
        self._rs_y = 0
        self._rs_win_x = 0
        self._rs_win_y = 0
        self._rs_win_w = 0
        self._rs_win_h = 0

        self.title("SnipTranslate")
        self.overrideredirect(True)
        self.attributes("-topmost", True)
        self.configure(bg="#cbd5e1")

        pop_w, pop_h = (600, 480) if mode == "translate" else (560, 390)
        vx, vy, vw, vh = get_virtual_screen_rect()
        px = min(max(anchor_x, vx + 12), vx + vw - pop_w - 12)
        py = min(max(anchor_y, vy + 12), vy + vh - pop_h - 12)
        self.geometry(f"{pop_w}x{pop_h}+{px}+{py}")

        container = tk.Frame(self, bg="#f1f5f9", bd=0)
        container.pack(fill=tk.BOTH, expand=True, padx=1, pady=1)

        # ---- HEADER HIỆN ĐẠI (DEEP SLATE) ----
        self.header = tk.Frame(container, bg="#0f172a", height=42)
        self.header.pack(fill=tk.X)
        self.header.pack_propagate(False)

        init_title = "🌐 SnipTranslate" if mode == "translate" else "📝 SnipOCR"
        self.title_lbl = tk.Label(
            self.header, text=init_title, bg="#0f172a", fg="#f8fafc",
            font=("Segoe UI", 10, "bold"), anchor="w",
        )
        self.title_lbl.pack(side=tk.LEFT, padx=(12, 6), fill=tk.Y)

        self.time_badge = tk.Label(
            self.header,
            text="Đang xử lý...",
            bg="#1e293b",
            fg="#93c5fd",
            font=("Segoe UI", 8, "bold"),
            padx=8,
            pady=2,
        )
        self.time_badge.pack(side=tk.LEFT, pady=10)

        self.close_btn = tk.Button(
            self.header, text="✕", bg="#0f172a", fg="#cbd5e1",
            activebackground="#ef4444", activeforeground="#ffffff",
            bd=0, font=("Segoe UI", 10, "bold"), cursor="hand2",
            command=self._close_popup, width=4,
        )
        self.close_btn.pack(side=tk.RIGHT, fill=tk.Y)
        self._bind_hover(self.close_btn, "#0f172a", "#ef4444", "#cbd5e1", "#ffffff")

        self.pin_btn = tk.Button(
            self.header, text="📌", bg="#1d4ed8", fg="#ffffff",
            activebackground="#2563eb", activeforeground="#ffffff",
            bd=0, font=("Segoe UI", 10), cursor="hand2",
            command=self._toggle_pin, width=4,
        )
        self.pin_btn.pack(side=tk.RIGHT, fill=tk.Y)
        self.pin_btn.bind("<Enter>", lambda e: self.pin_btn.configure(bg="#2563eb" if self.pinned else "#1e293b"))
        self.pin_btn.bind("<Leave>", lambda e: self.pin_btn.configure(bg="#1d4ed8" if self.pinned else "#0f172a"))

        self._drag_x = 0
        self._drag_y = 0
        for w in (self.header, self.title_lbl, self.time_badge):
            w.bind("<ButtonPress-1>", self._start_move)
            w.bind("<B1-Motion>", self._do_move)

        # ---- FOOTER CỐ ĐỊNH DƯỚI ĐÁY ----
        footer_wrap = tk.Frame(container, bg="#ffffff")
        footer_wrap.pack(side=tk.BOTTOM, fill=tk.X)
        tk.Frame(footer_wrap, bg="#e2e8f0", height=1).pack(fill=tk.X)

        footer = tk.Frame(footer_wrap, bg="#ffffff", padx=12, pady=8)
        footer.pack(fill=tk.X)

        self.resize_grip = tk.Label(
            footer, text="◢", bg="#ffffff", fg="#94a3b8",
            font=("Segoe UI", 10), cursor="size_nw_se", padx=2,
        )
        self.resize_grip.pack(side=tk.RIGHT, anchor="s", padx=(6, 0))
        self.resize_grip.bind("<ButtonPress-1>", lambda e: self._start_resize(e, "se"))
        self.resize_grip.bind("<B1-Motion>", self._do_resize)
        self.resize_grip.bind("<Enter>", lambda e: self.resize_grip.configure(fg="#334155"))
        self.resize_grip.bind("<Leave>", lambda e: self.resize_grip.configure(fg="#94a3b8"))

        self.resnip_btn = tk.Button(
            footer, text="📸 Chụp tiếp", bg="#eff6ff", fg="#2563eb",
            activebackground="#dbeafe", activeforeground="#1d4ed8",
            bd=0, padx=12, pady=5, font=("Segoe UI", 9, "bold"),
            cursor="hand2", command=self._resnip_now,
        )
        self.resnip_btn.pack(side=tk.RIGHT)
        self._bind_hover(self.resnip_btn, "#eff6ff", "#dbeafe", "#2563eb", "#1d4ed8")

        self.cancel_btn = tk.Button(
            footer, text="⛔ Huỷ", bg="#fef2f2", fg="#dc2626",
            activebackground="#fee2e2", activeforeground="#b91c1c",
            bd=0, padx=10, pady=5, font=("Segoe UI", 9, "bold"),
            cursor="hand2", command=self._cancel_request,
        )
        if self.on_cancel is not None:
            self.cancel_btn.pack(side=tk.RIGHT, padx=(0, 6))
        self._bind_hover(self.cancel_btn, "#fef2f2", "#fee2e2", "#dc2626", "#b91c1c")

        self.status_lbl = tk.Label(
            footer, text="Esc để đóng  •  Kéo góc/viền để phóng to",
            bg="#ffffff", fg="#64748b", font=("Segoe UI", 8), anchor="w",
        )
        self.status_lbl.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))

        # ---- BODY CARD LAYOUT ----
        body = tk.Frame(container, bg="#f1f5f9", padx=12, pady=10)
        body.pack(fill=tk.BOTH, expand=True)

        self.trans_text = None
        self.copy_trans_btn = None
        self.copy_excel_btn = None
        self.retrans_lang_var = tk.StringVar(value=initial_target_lang or "Tiếng Việt")
        self.retrans_btn = None
        self._last_excel_tsv = ""

        if mode == "translate":
            tr_card = tk.Frame(
                body, bg="#ffffff",
                highlightthickness=1, highlightbackground="#dbeafe", highlightcolor="#3b82f6",
            )
            tr_card.pack(fill=tk.BOTH, expand=True, pady=(0, 10))

            tk.Frame(tr_card, bg="#2563eb", width=3).pack(side=tk.LEFT, fill=tk.Y)

            tr_inner = tk.Frame(tr_card, bg="#ffffff")
            tr_inner.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

            tr_head = tk.Frame(tr_inner, bg="#ffffff", padx=10, pady=7)
            tr_head.pack(fill=tk.X)
            tk.Label(
                tr_head, text="BẢN DỊCH", bg="#ffffff", fg="#2563eb",
                font=("Segoe UI", 8, "bold"),
            ).pack(side=tk.LEFT)

            if self.on_retranslate is not None:
                ttk.Combobox(
                    tr_head,
                    textvariable=self.retrans_lang_var,
                    values=LANG_CHOICES,
                    state="readonly",
                    width=11,
                ).pack(side=tk.LEFT, padx=(8, 4))
                self.retrans_btn = tk.Button(
                    tr_head, text="🔄 Dịch lại", bg="#eff6ff", fg="#2563eb",
                    activebackground="#dbeafe", activeforeground="#1d4ed8",
                    bd=0, padx=7, pady=3, font=("Segoe UI", 8, "bold"),
                    cursor="hand2", command=self._trigger_retranslate, state=tk.DISABLED,
                )
                self.retrans_btn.pack(side=tk.LEFT)
                self._bind_hover(self.retrans_btn, "#eff6ff", "#dbeafe", "#2563eb", "#1d4ed8")

            self.copy_trans_btn = tk.Button(
                tr_head, text="📋 Copy bản dịch", bg="#10b981", fg="#ffffff",
                activebackground="#059669", activeforeground="#ffffff",
                disabledforeground="#e2e8f0",
                bd=0, padx=10, pady=3, font=("Segoe UI", 8, "bold"),
                cursor="hand2", command=self._copy_translation, state=tk.DISABLED,
            )
            self.copy_trans_btn.pack(side=tk.RIGHT)
            self._bind_hover(self.copy_trans_btn, "#10b981", "#059669", "#ffffff", "#ffffff")

            self.copy_excel_btn = tk.Button(
                tr_head, text="📊 Copy Excel", bg="#ecfdf5", fg="#047857",
                activebackground="#d1fae5", activeforeground="#065f46",
                bd=0, padx=9, pady=3, font=("Segoe UI", 8, "bold"),
                cursor="hand2", command=self._copy_excel, state=tk.DISABLED,
            )
            self.copy_excel_btn.pack(side=tk.RIGHT, padx=(0, 6))
            self._bind_hover(self.copy_excel_btn, "#ecfdf5", "#d1fae5", "#047857", "#065f46")

            tk.Frame(tr_inner, bg="#f1f5f9", height=1).pack(fill=tk.X, padx=10)

            self.trans_text = tk.Text(
                tr_inner, height=5, wrap=tk.WORD, font=("Segoe UI", 11),
                bg="#ffffff", fg="#0f172a", relief=tk.FLAT, bd=0,
                highlightthickness=0, padx=10, pady=8,
                spacing1=2, spacing2=3, spacing3=2,
                selectbackground="#bfdbfe", selectforeground="#0f172a",
            )
            self.trans_text.pack(fill=tk.BOTH, expand=True)
            self.trans_text.insert("1.0", "⏳ Đang gửi vùng ảnh tới AI Vision để đọc và dịch...")

        or_card = tk.Frame(
            body, bg="#ffffff",
            highlightthickness=1,
            highlightbackground="#dbeafe" if mode == "ocr" else "#e2e8f0",
            highlightcolor="#3b82f6",
        )
        or_card.pack(fill=tk.BOTH, expand=True)

        tk.Frame(
            or_card,
            bg="#2563eb" if mode == "ocr" else "#94a3b8",
            width=3,
        ).pack(side=tk.LEFT, fill=tk.Y)

        or_inner = tk.Frame(or_card, bg="#ffffff")
        or_inner.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        or_head = tk.Frame(or_inner, bg="#ffffff", padx=10, pady=7)
        or_head.pack(fill=tk.X)
        tk.Label(
            or_head,
            text="CHỮ GỐC (OCR)" if mode == "translate" else "NỘI DUNG CHỮ ĐỌC ĐƯỢC",
            bg="#ffffff",
            fg="#64748b" if mode == "translate" else "#2563eb",
            font=("Segoe UI", 8, "bold"),
        ).pack(side=tk.LEFT)

        orig_btn_bg = "#f1f5f9" if mode == "translate" else "#10b981"
        orig_btn_hover = "#e2e8f0" if mode == "translate" else "#059669"
        orig_btn_fg = "#334155" if mode == "translate" else "#ffffff"
        self.copy_orig_btn = tk.Button(
            or_head,
            text="📄 Copy chữ gốc" if mode == "translate" else "📋 Copy văn bản",
            bg=orig_btn_bg, fg=orig_btn_fg,
            activebackground=orig_btn_hover, activeforeground=orig_btn_fg,
            bd=0, padx=10, pady=3,
            font=("Segoe UI", 8, "bold" if mode == "ocr" else "normal"),
            cursor="hand2", command=self._copy_original, state=tk.DISABLED,
        )
        self.copy_orig_btn.pack(side=tk.RIGHT)
        self._bind_hover(self.copy_orig_btn, orig_btn_bg, orig_btn_hover, orig_btn_fg, orig_btn_fg)

        if mode == "ocr":
            self.copy_excel_btn = tk.Button(
                or_head, text="📊 Copy Excel", bg="#ecfdf5", fg="#047857",
                activebackground="#d1fae5", activeforeground="#065f46",
                bd=0, padx=9, pady=3, font=("Segoe UI", 8, "bold"),
                cursor="hand2", command=self._copy_excel, state=tk.DISABLED,
            )
            self.copy_excel_btn.pack(side=tk.RIGHT, padx=(0, 6))
            self._bind_hover(self.copy_excel_btn, "#ecfdf5", "#d1fae5", "#047857", "#065f46")

        tk.Frame(or_inner, bg="#f1f5f9", height=1).pack(fill=tk.X, padx=10)

        self.orig_text = tk.Text(
            or_inner, height=4 if mode == "translate" else 7, wrap=tk.WORD,
            font=("Segoe UI", 11),
            bg="#ffffff", fg="#0f172a",
            relief=tk.FLAT, bd=0, highlightthickness=0, padx=10, pady=8,
            spacing1=2, spacing2=3, spacing3=2,
            selectbackground="#bfdbfe", selectforeground="#0f172a",
        )
        self.orig_text.pack(fill=tk.BOTH, expand=True)
        if mode == "ocr":
            self.orig_text.insert("1.0", "⏳ Đang đọc văn bản từ vùng ảnh...")

        for txt_widget in (self.trans_text, self.orig_text):
            if txt_widget is not None:
                txt_widget.tag_configure("cjk", font=("Microsoft YaHei UI", 12), foreground="#0f172a")
        self.orig_text.tag_configure("pinyin", font=("Segoe UI", 10), foreground="#2563eb")

        self._setup_resize_handles()
        self.bind("<Escape>", lambda e: self._close_popup())

    @staticmethod
    def _bind_hover(widget: tk.Widget, bg_normal: str, bg_hover: str, fg_normal: str, fg_hover: str):
        def _enter(_e):
            if str(widget.cget("state")) != "disabled":
                widget.configure(bg=bg_hover, fg=fg_hover)

        def _leave(_e):
            widget.configure(bg=bg_normal, fg=fg_normal)

        widget.bind("<Enter>", _enter)
        widget.bind("<Leave>", _leave)

    def _setup_resize_handles(self):
        """Thêm các viền kéo giãn (trái, phải, dưới, góc dưới trái/phải) cho cửa sổ nổi."""
        handles = [
            ("e", "sb_h_double_arrow", dict(relx=1.0, rely=0.0, relheight=1.0, width=4, anchor="ne")),
            ("w", "sb_h_double_arrow", dict(relx=0.0, rely=0.0, relheight=1.0, width=4, anchor="nw")),
            ("s", "sb_v_double_arrow", dict(relx=0.0, rely=1.0, relwidth=1.0, height=4, anchor="sw")),
            ("se", "size_nw_se", dict(relx=1.0, rely=1.0, width=10, height=10, anchor="se")),
            ("sw", "size_ne_sw", dict(relx=0.0, rely=1.0, width=10, height=10, anchor="sw")),
        ]
        for edges, cursor_name, place_kw in handles:
            grip = tk.Frame(self, bg="#cbd5e1", cursor=cursor_name, bd=0, highlightthickness=0)
            grip.place(**place_kw)
            grip.bind("<ButtonPress-1>", lambda e, ed=edges: self._start_resize(e, ed))
            grip.bind("<B1-Motion>", self._do_resize)

    def _start_resize(self, event, edges: str):
        self._resize_edges = edges
        self._rs_x = event.x_root
        self._rs_y = event.y_root
        self._rs_win_x = self.winfo_x()
        self._rs_win_y = self.winfo_y()
        self._rs_win_w = self.winfo_width()
        self._rs_win_h = self.winfo_height()

    def _do_resize(self, event):
        if not self._resize_edges:
            return
        dx = event.x_root - self._rs_x
        dy = event.y_root - self._rs_y
        new_x = self._rs_win_x
        new_y = self._rs_win_y
        new_w = self._rs_win_w
        new_h = self._rs_win_h

        if "e" in self._resize_edges:
            new_w = max(self._min_w, self._rs_win_w + dx)
        if "s" in self._resize_edges:
            new_h = max(self._min_h, self._rs_win_h + dy)
        if "w" in self._resize_edges:
            proposed_w = self._rs_win_w - dx
            if proposed_w >= self._min_w:
                new_w = proposed_w
                new_x = self._rs_win_x + dx
            else:
                new_w = self._min_w
                new_x = self._rs_win_x + (self._rs_win_w - self._min_w)

        self.geometry(f"{new_w}x{new_h}+{new_x}+{new_y}")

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
        self.pin_btn.configure(bg="#1d4ed8" if self.pinned else "#0f172a")
        self.status_lbl.configure(text="📌 Đã ghim nổi trên cùng" if self.pinned else "Đã bỏ ghim nổi")

    def _hide_cancel_btn(self):
        self._is_loading = False
        if hasattr(self, "cancel_btn") and self.cancel_btn.winfo_exists():
            self.cancel_btn.pack_forget()

    def _cancel_request(self):
        if not self._is_loading:
            return
        if self.on_cancel:
            self.on_cancel()
        self.set_cancelled()

    def _close_popup(self):
        if self._is_loading and self.on_cancel:
            self.on_cancel()
        self.destroy()

    def _resnip_now(self):
        if self._is_loading and self.on_cancel:
            self.on_cancel()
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

    def _copy_excel(self):
        if self.copy_excel_btn and self._last_excel_tsv.strip():
            self._copy_to_clipboard(self._last_excel_tsv, self.copy_excel_btn, "✅ Đã copy Excel!")

    def _trigger_retranslate(self):
        if not self.on_retranslate or not self._last_original.strip():
            return
        new_lang = self.retrans_lang_var.get()
        if self.trans_text:
            self.trans_text.delete("1.0", tk.END)
            self.trans_text.insert("1.0", f"⏳ Đang dịch lại sang {new_lang}...")
        self.time_badge.configure(text="Đang dịch...", bg="#1e293b", fg="#93c5fd")
        self.status_lbl.configure(text=f"Đang dịch lại sang {new_lang}...")
        self._is_loading = True
        if self.retrans_btn:
            self.retrans_btn.configure(state=tk.DISABLED)
        self.on_retranslate(self, self._last_original, new_lang)

    def set_cancel_handler(self, on_cancel):
        self.on_cancel = on_cancel
        if hasattr(self, "cancel_btn") and self.cancel_btn.winfo_exists():
            if on_cancel is not None:
                self.cancel_btn.pack(side=tk.RIGHT, padx=(0, 6))
            else:
                self.cancel_btn.pack_forget()

    @staticmethod
    def _apply_cjk_font(text_widget: tk.Text):
        """Dùng font Microsoft YaHei UI đậm nét cho ký tự Trung/Nhật/Hàn để không bị mảnh mờ."""
        content = text_widget.get("1.0", tk.END)
        for m in re.finditer(r"[\u3000-\u303f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uff00-\uffef]+", content):
            text_widget.tag_add("cjk", f"1.0+{m.start()}c", f"1.0+{m.end()}c")

    def set_result(
        self,
        original: str,
        translation: str,
        model_used: str,
        elapsed: float,
        fallback_used: bool,
        from_cache: bool = False,
        pinyin: str = "",
        table: Optional[List[List[str]]] = None,
    ):
        if not self.winfo_exists():
            return
        self._hide_cancel_btn()
        if self.trans_text:
            self.trans_text.delete("1.0", tk.END)
        self.orig_text.delete("1.0", tk.END)

        if original or translation:
            if self.trans_text and self.copy_trans_btn:
                self.trans_text.insert("1.0", translation or original)
                self._apply_cjk_font(self.trans_text)
                self.copy_trans_btn.configure(state=tk.NORMAL)
            self.orig_text.insert("1.0", original)
            self._apply_cjk_font(self.orig_text)
            if (
                self.mode == "translate"
                and pinyin
                and re.search(r"[\u3400-\u4dbf\u4e00-\u9fff]", original)
            ):
                self.orig_text.insert(tk.END, "\n")
                self.orig_text.insert(tk.END, pinyin, ("pinyin",))
            self._last_original = original
            if self.retrans_btn and original.strip():
                self.retrans_btn.configure(state=tk.NORMAL)
            self.copy_orig_btn.configure(state=tk.NORMAL)
            self._last_excel_tsv = _format_tsv_for_excel(original, translation, pinyin, table, self.mode)
            if self.copy_excel_btn and self._last_excel_tsv.strip():
                self.copy_excel_btn.configure(state=tk.NORMAL)
            suffix_parts = []
            if fallback_used:
                suffix_parts.append("Dự phòng")
            if from_cache:
                suffix_parts.append("Bộ nhớ tạm")
            suffix = f" ({', '.join(suffix_parts)})" if suffix_parts else ""
            prefix = "🌐 SnipTranslate" if self.mode == "translate" else "📝 SnipOCR"
            self.title_lbl.configure(text=prefix)
            badge_txt = "Cache" if from_cache else f"{elapsed:.2f}s"
            self.time_badge.configure(text=badge_txt, bg="#1e293b", fg="#86efac")
            self.status_lbl.configure(text=f"⚡ {model_used}{suffix}")
        else:
            target_box = self.trans_text or self.orig_text
            target_box.insert("1.0", "Không tìm thấy chữ nào trong vùng vừa khoanh.")
            self.time_badge.configure(text="Trống", bg="#334155", fg="#e2e8f0")

    def set_cancelled(self):
        if not self.winfo_exists():
            return
        self._hide_cancel_btn()
        target_box = self.trans_text or self.orig_text
        target_box.delete("1.0", tk.END)
        target_box.insert("1.0", "⏹️ Đã huỷ yêu cầu gửi AI.")
        self.time_badge.configure(text="Đã huỷ", bg="#334155", fg="#fde68a")
        self.status_lbl.configure(text="Đã huỷ xử lý — bấm 📸 Chụp tiếp để thử lại")

    def set_error(self, err_msg: str, extra_secrets: Optional[List[str]] = None):
        if not self.winfo_exists():
            return
        self._hide_cancel_btn()
        friendly_msg, status_hint = format_ai_error(err_msg, extra_secrets=extra_secrets)
        target_box = self.trans_text or self.orig_text
        target_box.delete("1.0", tk.END)
        target_box.insert("1.0", f"❌ {friendly_msg}")
        self.time_badge.configure(text="Lỗi", bg="#7f1d1d", fg="#fecaca")
        self.status_lbl.configure(text=status_hint)
        if self.retrans_btn and self._last_original.strip():
            self.retrans_btn.configure(state=tk.NORMAL)


# ---------------- EXCEL TABLE PREVIEW & EDITABLE POPUP ----------------
class ExcelTablePopup(tk.Toplevel):
    """Popup xem trước & chỉnh sửa trực tiếp từng ô bảng Excel, copy chuẩn TSV dán vào Excel/Google Sheets."""

    def __init__(self, master, anchor_x: int, anchor_y: int, on_resnip, on_cancel=None):
        super().__init__(master)
        self.on_resnip = on_resnip
        self.on_cancel = on_cancel
        self.pinned = True
        self._is_loading = True
        self._cell_entries: List[List[tk.Entry]] = []
        self._min_w = 460
        self._min_h = 280
        self._resize_edges = ""
        self._rs_x = self._rs_y = self._rs_win_x = self._rs_win_y = self._rs_win_w = self._rs_win_h = 0

        self.title("SnipExcel — Bảng dữ liệu")
        self.overrideredirect(True)
        self.attributes("-topmost", True)
        self.configure(bg="#cbd5e1")

        pop_w, pop_h = 640, 420
        vx, vy, vw, vh = get_virtual_screen_rect()
        px = min(max(anchor_x, vx + 12), vx + vw - pop_w - 12)
        py = min(max(anchor_y, vy + 12), vy + vh - pop_h - 12)
        self.geometry(f"{pop_w}x{pop_h}+{px}+{py}")

        container = tk.Frame(self, bg="#f1f5f9", bd=0)
        container.pack(fill=tk.BOTH, expand=True, padx=1, pady=1)

        # Header
        self.header = tk.Frame(container, bg="#0f172a", height=42)
        self.header.pack(fill=tk.X)
        self.header.pack_propagate(False)

        self.title_lbl = tk.Label(
            self.header, text="📊 SnipExcel", bg="#0f172a", fg="#f8fafc",
            font=("Segoe UI", 10, "bold"), anchor="w",
        )
        self.title_lbl.pack(side=tk.LEFT, padx=(12, 6), fill=tk.Y)

        self.time_badge = tk.Label(
            self.header, text="Đang trích xuất bảng...", bg="#1e293b", fg="#93c5fd",
            font=("Segoe UI", 8, "bold"), padx=8, pady=2,
        )
        self.time_badge.pack(side=tk.LEFT, pady=10)

        close_btn = tk.Button(
            self.header, text="✕", bg="#0f172a", fg="#cbd5e1",
            activebackground="#ef4444", activeforeground="#ffffff",
            bd=0, font=("Segoe UI", 10, "bold"), cursor="hand2",
            command=self._close_popup, width=4,
        )
        close_btn.pack(side=tk.RIGHT, fill=tk.Y)
        ResultPopup._bind_hover(close_btn, "#0f172a", "#ef4444", "#cbd5e1", "#ffffff")

        self.pin_btn = tk.Button(
            self.header, text="📌", bg="#1d4ed8", fg="#ffffff",
            activebackground="#2563eb", activeforeground="#ffffff",
            bd=0, font=("Segoe UI", 10), cursor="hand2",
            command=self._toggle_pin, width=4,
        )
        self.pin_btn.pack(side=tk.RIGHT, fill=tk.Y)

        self._drag_x = self._drag_y = 0
        for w in (self.header, self.title_lbl, self.time_badge):
            w.bind("<ButtonPress-1>", self._start_move)
            w.bind("<B1-Motion>", self._do_move)

        # Footer
        footer_wrap = tk.Frame(container, bg="#ffffff")
        footer_wrap.pack(side=tk.BOTTOM, fill=tk.X)
        tk.Frame(footer_wrap, bg="#e2e8f0", height=1).pack(fill=tk.X)
        footer = tk.Frame(footer_wrap, bg="#ffffff", padx=12, pady=8)
        footer.pack(fill=tk.X)

        self.resize_grip = tk.Label(
            footer, text="◢", bg="#ffffff", fg="#94a3b8",
            font=("Segoe UI", 10), cursor="size_nw_se", padx=2,
        )
        self.resize_grip.pack(side=tk.RIGHT, anchor="s", padx=(6, 0))
        self.resize_grip.bind("<ButtonPress-1>", lambda e: self._start_resize(e, "se"))
        self.resize_grip.bind("<B1-Motion>", self._do_resize)

        self.copy_excel_btn = tk.Button(
            footer, text="📊 Copy dạng Excel", bg="#10b981", fg="#ffffff",
            activebackground="#059669", activeforeground="#ffffff",
            disabledforeground="#e2e8f0", bd=0, padx=12, pady=5,
            font=("Segoe UI", 9, "bold"), cursor="hand2",
            command=self._copy_excel_tsv, state=tk.DISABLED,
        )
        self.copy_excel_btn.pack(side=tk.RIGHT)
        ResultPopup._bind_hover(self.copy_excel_btn, "#10b981", "#059669", "#ffffff", "#ffffff")

        resnip_btn = tk.Button(
            footer, text="📸 Chụp tiếp", bg="#eff6ff", fg="#2563eb",
            activebackground="#dbeafe", activeforeground="#1d4ed8",
            bd=0, padx=10, pady=5, font=("Segoe UI", 9, "bold"),
            cursor="hand2", command=self._resnip_now,
        )
        resnip_btn.pack(side=tk.RIGHT, padx=(0, 6))
        ResultPopup._bind_hover(resnip_btn, "#eff6ff", "#dbeafe", "#2563eb", "#1d4ed8")

        self.cancel_btn = tk.Button(
            footer, text="⛔ Huỷ", bg="#fef2f2", fg="#dc2626",
            activebackground="#fee2e2", activeforeground="#b91c1c",
            bd=0, padx=10, pady=5, font=("Segoe UI", 9, "bold"),
            cursor="hand2", command=self._cancel_request,
        )
        if self.on_cancel is not None:
            self.cancel_btn.pack(side=tk.RIGHT, padx=(0, 6))
        ResultPopup._bind_hover(self.cancel_btn, "#fef2f2", "#fee2e2", "#dc2626", "#b91c1c")

        self.status_lbl = tk.Label(
            footer, text="Bấm trực tiếp vào từng ô để sửa trước khi Copy Excel",
            bg="#ffffff", fg="#64748b", font=("Segoe UI", 8), anchor="w",
        )
        self.status_lbl.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))

        # Scrollable table container
        body = tk.Frame(container, bg="#f1f5f9", padx=10, pady=10)
        body.pack(fill=tk.BOTH, expand=True)

        self.table_card = tk.Frame(
            body, bg="#ffffff", highlightthickness=1, highlightbackground="#dbeafe"
        )
        self.table_card.pack(fill=tk.BOTH, expand=True)

        self.canvas = tk.Canvas(self.table_card, bg="#ffffff", highlightthickness=0, bd=0)
        self.v_scroll = ttk.Scrollbar(self.table_card, orient=tk.VERTICAL, command=self.canvas.yview)
        self.h_scroll = ttk.Scrollbar(self.table_card, orient=tk.HORIZONTAL, command=self.canvas.xview)
        self.canvas.configure(yscrollcommand=self.v_scroll.set, xscrollcommand=self.h_scroll.set)

        self.v_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.h_scroll.pack(side=tk.BOTTOM, fill=tk.X)
        self.canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        self.grid_frame = tk.Frame(self.canvas, bg="#ffffff", padx=6, pady=6)
        self.canvas_win = self.canvas.create_window((0, 0), window=self.grid_frame, anchor="nw")
        self.grid_frame.bind("<Configure>", lambda _e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))

        self.loading_lbl = tk.Label(
            self.grid_frame,
            text="⏳ Đang gửi vùng ảnh tới AI Vision để nhận diện hàng & cột...",
            bg="#ffffff", fg="#475569", font=("Segoe UI", 10), padx=10, pady=14,
        )
        self.loading_lbl.pack(anchor="w")

        self._setup_resize_handles()
        self.bind("<Escape>", lambda e: self._close_popup())

    def _setup_resize_handles(self):
        handles = [
            ("e", "sb_h_double_arrow", dict(relx=1.0, rely=0.0, relheight=1.0, width=4, anchor="ne")),
            ("w", "sb_h_double_arrow", dict(relx=0.0, rely=0.0, relheight=1.0, width=4, anchor="nw")),
            ("s", "sb_v_double_arrow", dict(relx=0.0, rely=1.0, relwidth=1.0, height=4, anchor="sw")),
            ("se", "size_nw_se", dict(relx=1.0, rely=1.0, width=10, height=10, anchor="se")),
            ("sw", "size_ne_sw", dict(relx=0.0, rely=1.0, width=10, height=10, anchor="sw")),
        ]
        for edges, cursor_name, place_kw in handles:
            grip = tk.Frame(self, bg="#cbd5e1", cursor=cursor_name, bd=0, highlightthickness=0)
            grip.place(**place_kw)
            grip.bind("<ButtonPress-1>", lambda e, ed=edges: self._start_resize(e, ed))
            grip.bind("<B1-Motion>", self._do_resize)

    def _start_resize(self, event, edges: str):
        self._resize_edges = edges
        self._rs_x, self._rs_y = event.x_root, event.y_root
        self._rs_win_x, self._rs_win_y = self.winfo_x(), self.winfo_y()
        self._rs_win_w, self._rs_win_h = self.winfo_width(), self.winfo_height()

    def _do_resize(self, event):
        if not self._resize_edges:
            return
        dx, dy = event.x_root - self._rs_x, event.y_root - self._rs_y
        new_x, new_y, new_w, new_h = self._rs_win_x, self._rs_win_y, self._rs_win_w, self._rs_win_h
        if "e" in self._resize_edges:
            new_w = max(self._min_w, self._rs_win_w + dx)
        if "s" in self._resize_edges:
            new_h = max(self._min_h, self._rs_win_h + dy)
        if "w" in self._resize_edges:
            pw = self._rs_win_w - dx
            if pw >= self._min_w:
                new_w, new_x = pw, self._rs_win_x + dx
            else:
                new_w, new_x = self._min_w, self._rs_win_x + (self._rs_win_w - self._min_w)
        self.geometry(f"{new_w}x{new_h}+{new_x}+{new_y}")

    def _start_move(self, event):
        self._drag_x, self._drag_y = event.x, event.y

    def _do_move(self, event):
        self.geometry(f"+{self.winfo_x() + (event.x - self._drag_x)}+{self.winfo_y() + (event.y - self._drag_y)}")

    def _toggle_pin(self):
        self.pinned = not self.pinned
        self.attributes("-topmost", self.pinned)
        self.pin_btn.configure(bg="#1d4ed8" if self.pinned else "#0f172a")

    def _hide_cancel(self):
        self._is_loading = False
        if self.cancel_btn.winfo_exists():
            self.cancel_btn.pack_forget()

    def _cancel_request(self):
        if not self._is_loading:
            return
        if self.on_cancel:
            self.on_cancel()
        self._hide_cancel()
        for w in self.grid_frame.winfo_children():
            w.destroy()
        tk.Label(self.grid_frame, text="⏹️ Đã huỷ yêu cầu trích xuất bảng.", bg="#ffffff", fg="#475569", font=("Segoe UI", 10), padx=10, pady=12).pack(anchor="w")
        self.time_badge.configure(text="Đã huỷ", bg="#334155", fg="#fde68a")

    def _close_popup(self):
        if self._is_loading and self.on_cancel:
            self.on_cancel()
        self.destroy()

    def _resnip_now(self):
        if self._is_loading and self.on_cancel:
            self.on_cancel()
        self.destroy()
        self.on_resnip()

    @staticmethod
    def _col_letter(idx: int) -> str:
        res = ""
        n = idx + 1
        while n > 0:
            n, rem = divmod(n - 1, 26)
            res = chr(65 + rem) + res
        return res

    def set_rows(self, rows: List[List[str]], model_used: str, elapsed: float, fallback_used: bool, from_cache: bool = False):
        if not self.winfo_exists():
            return
        self._hide_cancel()
        for w in self.grid_frame.winfo_children():
            w.destroy()
        self._cell_entries = []

        if not rows:
            tk.Label(
                self.grid_frame,
                text="Không nhận diện được bảng dữ liệu trong vùng ảnh vừa khoanh.",
                bg="#ffffff", fg="#475569", font=("Segoe UI", 10), padx=10, pady=12,
            ).pack(anchor="w")
            self.time_badge.configure(text="Trống", bg="#334155", fg="#e2e8f0")
            return

        num_cols = max(len(r) for r in rows)
        # Góc trống trên trái
        tk.Label(
            self.grid_frame, text="#", bg="#f1f5f9", fg="#64748b",
            font=("Segoe UI", 8, "bold"), width=4, relief=tk.SOLID, bd=1,
        ).grid(row=0, column=0, sticky="nsew")
        for c in range(num_cols):
            tk.Label(
                self.grid_frame, text=self._col_letter(c), bg="#eff6ff", fg="#1d4ed8",
                font=("Segoe UI", 8, "bold"), relief=tk.SOLID, bd=1, pady=3,
            ).grid(row=0, column=c + 1, sticky="nsew")

        for r_idx, row in enumerate(rows):
            tk.Label(
                self.grid_frame, text=str(r_idx + 1), bg="#f8fafc", fg="#64748b",
                font=("Segoe UI", 8, "bold"), width=4, relief=tk.SOLID, bd=1,
            ).grid(row=r_idx + 1, column=0, sticky="nsew")
            entry_row: List[tk.Entry] = []
            for c_idx in range(num_cols):
                val = row[c_idx] if c_idx < len(row) else ""
                col_w = min(32, max(12, len(val) + 3))
                ent = tk.Entry(
                    self.grid_frame,
                    font=("Segoe UI", 10),
                    fg="#0f172a",
                    bg="#ffffff" if r_idx % 2 == 0 else "#f8fafc",
                    relief=tk.SOLID,
                    bd=1,
                    width=col_w,
                )
                ent.insert(0, val)
                ent.grid(row=r_idx + 1, column=c_idx + 1, sticky="nsew", ipadx=4, ipady=3)
                entry_row.append(ent)
            self._cell_entries.append(entry_row)

        self.copy_excel_btn.configure(state=tk.NORMAL)
        suffix = " (Dự phòng)" if fallback_used else ""
        if from_cache:
            suffix += " (Bộ nhớ tạm)"
        self.time_badge.configure(
            text="Cache" if from_cache else f"{elapsed:.2f}s",
            bg="#1e293b", fg="#86efac",
        )
        self.status_lbl.configure(text=f"⚡ {model_used}{suffix}  •  {len(rows)} hàng × {num_cols} cột")

    def set_error(self, err_msg: str, extra_secrets: Optional[List[str]] = None):
        if not self.winfo_exists():
            return
        self._hide_cancel()
        friendly_msg, status_hint = format_ai_error(err_msg, extra_secrets=extra_secrets)
        for w in self.grid_frame.winfo_children():
            w.destroy()
        tk.Label(
            self.grid_frame, text=f"❌ {friendly_msg}", bg="#ffffff", fg="#dc2626",
            font=("Segoe UI", 10), wraplength=540, justify=tk.LEFT, padx=10, pady=12,
        ).pack(anchor="w")
        self.time_badge.configure(text="Lỗi", bg="#7f1d1d", fg="#fecaca")
        self.status_lbl.configure(text=status_hint)

    def _copy_excel_tsv(self):
        if not self._cell_entries:
            return
        buf = io.StringIO()
        writer = csv.writer(buf, delimiter="\t", lineterminator="\r\n")
        for row_entries in self._cell_entries:
            writer.writerow([e.get().strip() for e in row_entries])
        tsv = buf.getvalue().rstrip("\r\n")
        self.clipboard_clear()
        self.clipboard_append(tsv)
        self.update()
        old = self.copy_excel_btn.cget("text")
        self.copy_excel_btn.configure(text="✅ Đã copy Excel!")
        self.after(1500, lambda: self.copy_excel_btn.winfo_exists() and self.copy_excel_btn.configure(text=old))


# ---------------- QUICK TEXT TRANSLATE POPUP (ALT + W, GOOGLE TRANSLATE STYLE) ----------------
class TextTranslatePopup(tk.Toplevel):
    """Popup Nhập & Dịch văn bản nhanh (Always-on-top, kéo di chuyển, Ctrl+Enter dịch, Esc đóng)."""

    def __init__(self, app: "SnipTranslateApp"):
        super().__init__(app.root)
        self.app = app
        self.pinned = True
        self._cancel_event: Optional[threading.Event] = None
        self._min_w = 460
        self._min_h = 340
        self._resize_edges = ""
        self._rs_x = self._rs_y = self._rs_win_x = self._rs_win_y = self._rs_win_w = self._rs_win_h = 0

        self.title("SnipTranslate — Nhập & Dịch nhanh")
        self.overrideredirect(True)
        self.attributes("-topmost", True)
        self.configure(bg="#cbd5e1")

        sw = self.winfo_screenwidth()
        sh = self.winfo_screenheight()
        pop_w = min(860, max(self._min_w, sw - 40))
        pop_h = min(640, max(self._min_h, sh - 80))
        px = max(20, (sw - pop_w) // 2)
        py = max(20, (sh - pop_h) // 2 - 20)
        self.geometry(f"{pop_w}x{pop_h}+{px}+{py}")

        container = tk.Frame(self, bg="#f1f5f9", bd=0)
        container.pack(fill=tk.BOTH, expand=True, padx=1, pady=1)

        # Header
        self.header = tk.Frame(container, bg="#0f172a", height=42)
        self.header.pack(fill=tk.X)
        self.header.pack_propagate(False)

        self.title_lbl = tk.Label(
            self.header, text="⌨️ Nhập & Dịch nhanh", bg="#0f172a", fg="#f8fafc",
            font=("Segoe UI", 10, "bold"), anchor="w",
        )
        self.title_lbl.pack(side=tk.LEFT, padx=(12, 6), fill=tk.Y)

        self.time_badge = tk.Label(
            self.header, text="Enter dịch • Shift+Enter xuống dòng", bg="#1e293b", fg="#93c5fd",
            font=("Segoe UI", 8, "bold"), padx=8, pady=2,
        )
        self.time_badge.pack(side=tk.LEFT, pady=10)

        close_btn = tk.Button(
            self.header, text="✕", bg="#0f172a", fg="#cbd5e1",
            activebackground="#ef4444", activeforeground="#ffffff",
            bd=0, font=("Segoe UI", 10, "bold"), cursor="hand2",
            command=self._close_popup, width=4,
        )
        close_btn.pack(side=tk.RIGHT, fill=tk.Y)
        ResultPopup._bind_hover(close_btn, "#0f172a", "#ef4444", "#cbd5e1", "#ffffff")

        self.pin_btn = tk.Button(
            self.header, text="📌", bg="#1d4ed8", fg="#ffffff",
            activebackground="#2563eb", activeforeground="#ffffff",
            bd=0, font=("Segoe UI", 10), cursor="hand2",
            command=self._toggle_pin, width=4,
        )
        self.pin_btn.pack(side=tk.RIGHT, fill=tk.Y)

        self._drag_x = self._drag_y = 0
        for w in (self.header, self.title_lbl, self.time_badge):
            w.bind("<ButtonPress-1>", self._start_move)
            w.bind("<B1-Motion>", self._do_move)

        # Thanh chọn ngôn ngữ + nút đảo chiều + 3 nút nhanh Trung | Việt | Anh
        lang_bar = tk.Frame(container, bg="#ffffff", padx=12, pady=8)
        lang_bar.pack(fill=tk.X)
        tk.Frame(container, bg="#e2e8f0", height=1).pack(fill=tk.X)

        self.src_lang_var = tk.StringVar(value="Tự nhận diện")
        ttk.Combobox(
            lang_bar, textvariable=self.src_lang_var, values=SOURCE_LANG_CHOICES, state="readonly", width=13
        ).pack(side=tk.LEFT)

        swap_btn = tk.Button(
            lang_bar, text="⇄", bg="#f1f5f9", fg="#0f172a",
            activebackground="#e2e8f0", bd=0, padx=8, pady=2,
            font=("Segoe UI", 10, "bold"), cursor="hand2", command=self._swap_langs,
        )
        swap_btn.pack(side=tk.LEFT, padx=6)
        ResultPopup._bind_hover(swap_btn, "#f1f5f9", "#e2e8f0", "#0f172a", "#0f172a")

        self.tgt_lang_var = tk.StringVar(value=app.cfg.get("target_lang", "Tiếng Việt"))
        ttk.Combobox(
            lang_bar, textvariable=self.tgt_lang_var, values=LANG_CHOICES, state="readonly", width=12
        ).pack(side=tk.LEFT)

        # 3 nút chọn nhanh 1 chạm: Trung | Việt | Anh
        quick_wrap = tk.Frame(lang_bar, bg="#ffffff")
        quick_wrap.pack(side=tk.RIGHT)
        for label, full_lang in (("Trung", "Tiếng Trung"), ("Việt", "Tiếng Việt"), ("Anh", "Tiếng Anh")):
            qb = tk.Button(
                quick_wrap, text=label, bg="#eff6ff", fg="#2563eb",
                activebackground="#dbeafe", activeforeground="#1d4ed8",
                bd=0, padx=8, pady=3, font=("Segoe UI", 8, "bold"),
                cursor="hand2", command=lambda fl=full_lang: self._quick_target(fl),
            )
            qb.pack(side=tk.LEFT, padx=2)
            ResultPopup._bind_hover(qb, "#eff6ff", "#dbeafe", "#2563eb", "#1d4ed8")

        # Footer
        footer_wrap = tk.Frame(container, bg="#ffffff")
        footer_wrap.pack(side=tk.BOTTOM, fill=tk.X)
        tk.Frame(footer_wrap, bg="#e2e8f0", height=1).pack(fill=tk.X)
        footer = tk.Frame(footer_wrap, bg="#ffffff", padx=12, pady=8)
        footer.pack(fill=tk.X)

        self.resize_grip = tk.Label(
            footer, text="◢", bg="#ffffff", fg="#94a3b8",
            font=("Segoe UI", 10), cursor="size_nw_se", padx=2,
        )
        self.resize_grip.pack(side=tk.RIGHT, anchor="s", padx=(6, 0))
        self.resize_grip.bind("<ButtonPress-1>", lambda e: self._start_resize(e, "se"))
        self.resize_grip.bind("<B1-Motion>", self._do_resize)

        self.translate_btn = tk.Button(
            footer, text="🌐 Dịch (Enter)", bg="#2563eb", fg="#ffffff",
            activebackground="#1d4ed8", activeforeground="#ffffff",
            bd=0, padx=12, pady=5, font=("Segoe UI", 9, "bold"),
            cursor="hand2", command=self._translate_now,
        )
        self.translate_btn.pack(side=tk.RIGHT)
        ResultPopup._bind_hover(self.translate_btn, "#2563eb", "#1d4ed8", "#ffffff", "#ffffff")

        self.cancel_btn = tk.Button(
            footer, text="⛔ Huỷ", bg="#fef2f2", fg="#dc2626",
            activebackground="#fee2e2", activeforeground="#b91c1c",
            bd=0, padx=10, pady=5, font=("Segoe UI", 9, "bold"),
            cursor="hand2", command=self._cancel_now,
        )
        ResultPopup._bind_hover(self.cancel_btn, "#fef2f2", "#fee2e2", "#dc2626", "#b91c1c")

        self.status_lbl = tk.Label(
            footer, text="Sẵn sàng  •  Esc để đóng",
            bg="#ffffff", fg="#64748b", font=("Segoe UI", 8), anchor="w",
        )
        self.status_lbl.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))

        # Body: 2 card (Văn bản nguồn & Bản dịch)
        body = tk.Frame(container, bg="#f1f5f9", padx=12, pady=10)
        body.pack(fill=tk.BOTH, expand=True)

        # Card 1: Văn bản nguồn
        src_card = tk.Frame(body, bg="#ffffff", highlightthickness=1, highlightbackground="#e2e8f0")
        src_card.pack(fill=tk.BOTH, expand=True, pady=(0, 8))
        tk.Frame(src_card, bg="#64748b", width=3).pack(side=tk.LEFT, fill=tk.Y)
        src_inner = tk.Frame(src_card, bg="#ffffff")
        src_inner.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        src_head = tk.Frame(src_inner, bg="#ffffff", padx=10, pady=6)
        src_head.pack(fill=tk.X)
        tk.Label(src_head, text="VĂN BẢN NGUỒN", bg="#ffffff", fg="#64748b", font=("Segoe UI", 8, "bold")).pack(side=tk.LEFT)
        clr_btn = tk.Button(
            src_head, text="Xoá", bg="#f1f5f9", fg="#475569",
            activebackground="#e2e8f0", bd=0, padx=8, pady=2,
            font=("Segoe UI", 8), cursor="hand2", command=self._clear_input,
        )
        clr_btn.pack(side=tk.RIGHT)
        tk.Frame(src_inner, bg="#f1f5f9", height=1).pack(fill=tk.X, padx=10)

        self.src_text = tk.Text(
            src_inner, height=5, wrap=tk.WORD, font=("Segoe UI", 11),
            bg="#ffffff", fg="#0f172a", relief=tk.FLAT, bd=0,
            highlightthickness=0, padx=10, pady=6, spacing1=2, spacing2=3, spacing3=2,
            selectbackground="#bfdbfe", selectforeground="#0f172a",
        )
        self.src_text.pack(fill=tk.BOTH, expand=True)
        self.src_text.bind("<Return>", self._on_enter_translate)
        self.src_text.bind("<Shift-Return>", lambda e: None)
        self.src_text.bind("<Control-Return>", self._on_enter_translate)

        # Card 2: Bản dịch (cho phép sửa trực tiếp)
        out_card = tk.Frame(body, bg="#ffffff", highlightthickness=1, highlightbackground="#dbeafe")
        out_card.pack(fill=tk.BOTH, expand=True)
        tk.Frame(out_card, bg="#2563eb", width=3).pack(side=tk.LEFT, fill=tk.Y)
        out_inner = tk.Frame(out_card, bg="#ffffff")
        out_inner.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        out_head = tk.Frame(out_inner, bg="#ffffff", padx=10, pady=6)
        out_head.pack(fill=tk.X)
        tk.Label(out_head, text="BẢN DỊCH (chỉnh sửa được trực tiếp)", bg="#ffffff", fg="#2563eb", font=("Segoe UI", 8, "bold")).pack(side=tk.LEFT)
        self.copy_btn = tk.Button(
            out_head, text="📋 Copy bản dịch", bg="#10b981", fg="#ffffff",
            activebackground="#059669", activeforeground="#ffffff",
            bd=0, padx=10, pady=3, font=("Segoe UI", 8, "bold"),
            cursor="hand2", command=self._copy_output,
        )
        self.copy_btn.pack(side=tk.RIGHT)
        ResultPopup._bind_hover(self.copy_btn, "#10b981", "#059669", "#ffffff", "#ffffff")
        tk.Frame(out_inner, bg="#f1f5f9", height=1).pack(fill=tk.X, padx=10)

        self.out_text = tk.Text(
            out_inner, height=6, wrap=tk.WORD, font=("Segoe UI", 11),
            bg="#ffffff", fg="#0f172a", relief=tk.FLAT, bd=0,
            highlightthickness=0, padx=10, pady=6, spacing1=2, spacing2=3, spacing3=2,
            selectbackground="#bfdbfe", selectforeground="#0f172a",
        )
        self.out_text.pack(fill=tk.BOTH, expand=True)
        self.out_text.tag_configure("cjk", font=("Microsoft YaHei UI", 12), foreground="#0f172a")
        self.out_text.tag_configure("pinyin", font=("Segoe UI", 10), foreground="#2563eb")

        self._setup_resize_handles()
        self.bind("<Escape>", lambda e: self._close_popup())
        self.lift()
        self.src_text.focus_force()

    def _setup_resize_handles(self):
        handles = [
            ("e", "sb_h_double_arrow", dict(relx=1.0, rely=0.0, relheight=1.0, width=4, anchor="ne")),
            ("w", "sb_h_double_arrow", dict(relx=0.0, rely=0.0, relheight=1.0, width=4, anchor="nw")),
            ("s", "sb_v_double_arrow", dict(relx=0.0, rely=1.0, relwidth=1.0, height=4, anchor="sw")),
            ("se", "size_nw_se", dict(relx=1.0, rely=1.0, width=10, height=10, anchor="se")),
            ("sw", "size_ne_sw", dict(relx=0.0, rely=1.0, width=10, height=10, anchor="sw")),
        ]
        for edges, cursor_name, place_kw in handles:
            grip = tk.Frame(self, bg="#cbd5e1", cursor=cursor_name, bd=0, highlightthickness=0)
            grip.place(**place_kw)
            grip.bind("<ButtonPress-1>", lambda e, ed=edges: self._start_resize(e, ed))
            grip.bind("<B1-Motion>", self._do_resize)

    def _start_resize(self, event, edges: str):
        self._resize_edges = edges
        self._rs_x, self._rs_y = event.x_root, event.y_root
        self._rs_win_x, self._rs_win_y = self.winfo_x(), self.winfo_y()
        self._rs_win_w, self._rs_win_h = self.winfo_width(), self.winfo_height()

    def _do_resize(self, event):
        if not self._resize_edges:
            return
        dx, dy = event.x_root - self._rs_x, event.y_root - self._rs_y
        new_x, new_y, new_w, new_h = self._rs_win_x, self._rs_win_y, self._rs_win_w, self._rs_win_h
        if "e" in self._resize_edges:
            new_w = max(self._min_w, self._rs_win_w + dx)
        if "s" in self._resize_edges:
            new_h = max(self._min_h, self._rs_win_h + dy)
        if "w" in self._resize_edges:
            pw = self._rs_win_w - dx
            if pw >= self._min_w:
                new_w, new_x = pw, self._rs_win_x + dx
            else:
                new_w, new_x = self._min_w, self._rs_win_x + (self._rs_win_w - self._min_w)
        self.geometry(f"{new_w}x{new_h}+{new_x}+{new_y}")

    def _start_move(self, event):
        self._drag_x, self._drag_y = event.x, event.y

    def _do_move(self, event):
        self.geometry(f"+{self.winfo_x() + (event.x - self._drag_x)}+{self.winfo_y() + (event.y - self._drag_y)}")

    def _toggle_pin(self):
        self.pinned = not self.pinned
        self.attributes("-topmost", self.pinned)
        self.pin_btn.configure(bg="#1d4ed8" if self.pinned else "#0f172a")

    def _swap_langs(self):
        src = self.src_lang_var.get()
        tgt = self.tgt_lang_var.get()
        if src == "Tự nhận diện":
            self.src_lang_var.set(tgt)
            self.tgt_lang_var.set("Tiếng Trung" if tgt == "Tiếng Việt" else "Tiếng Việt")
        else:
            self.src_lang_var.set(tgt)
            self.tgt_lang_var.set(src)
        out_val = self.out_text.get("1.0", tk.END).strip()
        if out_val and not out_val.startswith(("⏳", "❌", "⏹️")):
            first_part = out_val.splitlines()[0].strip() if len(out_val.splitlines()) > 1 else out_val
            self.src_text.delete("1.0", tk.END)
            self.src_text.insert("1.0", first_part)

    def _quick_target(self, target_lang: str):
        self.tgt_lang_var.set(target_lang)
        if self.src_text.get("1.0", tk.END).strip():
            self._translate_now()

    def _on_enter_translate(self, event=None):
        self._translate_now()
        return "break"

    def _clear_input(self):
        self.src_text.delete("1.0", tk.END)
        self.out_text.delete("1.0", tk.END)
        self.src_text.focus_force()

    def _copy_output(self):
        val = self.out_text.get("1.0", tk.END).strip()
        if not val:
            return
        self.clipboard_clear()
        self.clipboard_append(val)
        self.update()
        old = self.copy_btn.cget("text")
        self.copy_btn.configure(text="✅ Đã copy!")
        self.after(1500, lambda: self.copy_btn.winfo_exists() and self.copy_btn.configure(text=old))

    def _cancel_now(self):
        if self._cancel_event:
            self._cancel_event.set()
            self._cancel_event = None
        self.cancel_btn.pack_forget()
        self.time_badge.configure(text="Đã huỷ", bg="#334155", fg="#fde68a")
        self.status_lbl.configure(text="Đã huỷ yêu cầu dịch")

    def _close_popup(self):
        if self._cancel_event:
            self._cancel_event.set()
            self._cancel_event = None
        self.destroy()

    def _translate_now(self):
        src_val = self.src_text.get("1.0", tk.END).strip()
        if not src_val:
            return
        if self._cancel_event:
            self._cancel_event.set()
        cancel_ev = threading.Event()
        self._cancel_event = cancel_ev

        src_lang = self.src_lang_var.get()
        tgt_lang = self.tgt_lang_var.get()
        self.out_text.delete("1.0", tk.END)
        self.out_text.insert("1.0", f"⏳ Đang dịch sang {tgt_lang}...")
        self.time_badge.configure(text="Đang dịch...", bg="#1e293b", fg="#93c5fd")
        self.status_lbl.configure(text="Đang gọi AI...")
        self.cancel_btn.pack(side=tk.RIGHT, padx=(0, 6))

        secrets = [
            str(self.app.cfg.get("gemini_api_key", "") or ""),
            str(self.app.cfg.get("deepseek_api_key", "") or ""),
        ]

        def worker():
            t0 = time.time()
            try:
                res = run_ai_text_translate(
                    src_val, self.app.cfg, target_lang=tgt_lang, source_lang=src_lang, cancel_event=cancel_ev
                )
                if cancel_ev.is_set():
                    return
                elapsed = time.time() - t0
                self.app.root.after(0, lambda: self._on_done(res, elapsed, cancel_ev))
            except Exception as e:
                if cancel_ev.is_set() or str(e) == "__CANCELLED__":
                    return
                err_txt = sanitize_sensitive_text(str(e), secrets)
                self.app.root.after(0, lambda: self._on_error(err_txt, secrets, cancel_ev))

        threading.Thread(target=worker, daemon=True).start()

    def _on_done(self, res: Dict[str, Any], elapsed: float, cancel_ev: threading.Event):
        if cancel_ev.is_set() or not self.winfo_exists():
            return
        self._cancel_event = None
        self.cancel_btn.pack_forget()
        self.app.record_ai_usage(1)

        tr = res.get("translation", "")
        py = res.get("pinyin", "")
        self.out_text.delete("1.0", tk.END)
        self.out_text.insert("1.0", tr)
        ResultPopup._apply_cjk_font(self.out_text)
        if py and re.search(r"[\u3400-\u4dbf\u4e00-\u9fff]", tr):
            self.out_text.insert(tk.END, "\n")
            self.out_text.insert(tk.END, py, ("pinyin",))

        fb = " (Dự phòng)" if res.get("fallback_used") else ""
        model_used = res.get("model_used", "")
        self.time_badge.configure(text=f"{elapsed:.2f}s", bg="#1e293b", fg="#86efac")
        self.status_lbl.configure(text=f"⚡ {model_used}{fb}  •  {elapsed:.2f}s")

    def _on_error(self, err_txt: str, secrets: List[str], cancel_ev: threading.Event):
        if cancel_ev.is_set() or not self.winfo_exists():
            return
        self._cancel_event = None
        self.cancel_btn.pack_forget()
        if re.search(r"\b429\b", err_txt) or "resource_exhausted" in err_txt.lower():
            self.app.mark_quota_hit()
        friendly_msg, status_hint = format_ai_error(err_txt, extra_secrets=secrets)
        self.out_text.delete("1.0", tk.END)
        self.out_text.insert("1.0", f"❌ {friendly_msg}")
        self.time_badge.configure(text="Lỗi", bg="#7f1d1d", fg="#fecaca")
        self.status_lbl.configure(text=status_hint)


# ---------------- SETTINGS DIALOG ----------------
class SettingsDialog(tk.Toplevel):
    def __init__(self, app: "SnipTranslateApp"):
        super().__init__(app.root)
        self.app = app
        self.title("⚙️ Cài đặt — SnipTranslate")
        self.resizable(False, False)
        self.configure(bg="#f8f9fa")
        if app.root.state() == "normal":
            self.transient(app.root)

        pad = tk.Frame(self, bg="#f8f9fa", padx=16, pady=12)
        pad.pack(fill=tk.BOTH, expand=True)

        self.hotkey_status = tk.Label(
            pad, text=app.hotkey_status_text, bg="#f8f9fa", fg=app.hotkey_status_fg,
            font=("Segoe UI", 9), anchor="w", justify=tk.LEFT,
        )
        self.hotkey_status.pack(fill=tk.X, pady=(0, 8))

        card = tk.Frame(pad, bg="#ffffff", bd=1, relief=tk.SOLID, padx=14, pady=10)
        card.pack(fill=tk.BOTH, expand=True)

        # Hàng 1: Phím tắt chụp (1) + Phím tắt nhập dịch (2)
        row_hk = tk.Frame(card, bg="#ffffff")
        row_hk.pack(fill=tk.X, pady=(0, 6))

        hk1_col = tk.Frame(row_hk, bg="#ffffff")
        hk1_col.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))
        tk.Label(hk1_col, text="Phím tắt 1 (Chụp màn hình):", bg="#ffffff", font=("Segoe UI", 9, "bold")).pack(anchor="w")
        self.hotkey_var = tk.StringVar(value=app.cfg.get("hotkey", "Alt + Q"))
        ttk.Combobox(
            hk1_col, textvariable=self.hotkey_var, values=list(HOTKEY_OPTIONS.keys()), state="readonly"
        ).pack(fill=tk.X, pady=(2, 0))

        hk2_col = tk.Frame(row_hk, bg="#ffffff")
        hk2_col.pack(side=tk.LEFT, fill=tk.X, expand=True)
        tk.Label(hk2_col, text="Phím tắt 2 (Nhập & dịch nhanh):", bg="#ffffff", font=("Segoe UI", 9, "bold")).pack(anchor="w")
        self.text_hotkey_var = tk.StringVar(value=app.cfg.get("text_hotkey", "Alt + W"))
        ttk.Combobox(
            hk2_col, textvariable=self.text_hotkey_var, values=list(HOTKEY_OPTIONS.keys()), state="readonly"
        ).pack(fill=tk.X, pady=(2, 0))

        # Hàng 2: Ngôn ngữ đích + Chế độ AI Vision
        row_lang = tk.Frame(card, bg="#ffffff")
        row_lang.pack(fill=tk.X, pady=(0, 6))

        lang_col = tk.Frame(row_lang, bg="#ffffff")
        lang_col.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))
        tk.Label(lang_col, text="Dịch sang ngôn ngữ mặc định:", bg="#ffffff", font=("Segoe UI", 9, "bold")).pack(anchor="w")
        self.lang_var = tk.StringVar(value=app.cfg.get("target_lang", "Tiếng Việt"))
        ttk.Combobox(
            lang_col, textvariable=self.lang_var, values=LANG_CHOICES, state="readonly"
        ).pack(fill=tk.X, pady=(2, 0))

        prov_col = tk.Frame(row_lang, bg="#ffffff")
        prov_col.pack(side=tk.LEFT, fill=tk.X, expand=True)
        tk.Label(prov_col, text="Chế độ AI Vision (OCR):", bg="#ffffff", font=("Segoe UI", 9, "bold")).pack(anchor="w")
        self.provider_map = {
            "🔄 Tự động (Gemini ➜ dự phòng Groq)": "auto",
            "✨ Chỉ dùng Google Gemini": "gemini",
            "⚡ Chỉ dùng Groq Vision (Miễn phí)": "groq",
        }
        rev_map = {v: k for k, v in self.provider_map.items()}
        self.provider_var = tk.StringVar(
            value=rev_map.get(app.cfg.get("ai_provider", "auto"), "🔄 Tự động (Gemini ➜ dự phòng Groq)")
        )
        ttk.Combobox(
            prov_col, textvariable=self.provider_var, values=list(self.provider_map.keys()), state="readonly"
        ).pack(fill=tk.X, pady=(2, 0))

        # Hàng 3: Gemini Key + Groq Key (lưu trong Windows Credential Manager)
        row_keys = tk.Frame(card, bg="#ffffff")
        row_keys.pack(fill=tk.X, pady=(0, 6))

        gk_col = tk.Frame(row_keys, bg="#ffffff")
        gk_col.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))
        tk.Label(gk_col, text="Gemini API Key (Chính — lưu keyring):", bg="#ffffff", font=("Segoe UI", 9, "bold")).pack(anchor="w")
        self.gemini_key_var = tk.StringVar(value=app.cfg.get("gemini_api_key", ""))
        tk.Entry(gk_col, textvariable=self.gemini_key_var, show="*", font=("Segoe UI", 9)).pack(fill=tk.X, pady=(2, 0))

        qr_col = tk.Frame(row_keys, bg="#ffffff")
        qr_col.pack(side=tk.LEFT, fill=tk.X, expand=True)
        tk.Label(qr_col, text="Groq API Key (Dự phòng Vision):", bg="#ffffff", font=("Segoe UI", 9, "bold")).pack(anchor="w")
        self.groq_key_var = tk.StringVar(value=app.cfg.get("groq_api_key", ""))
        tk.Entry(qr_col, textvariable=self.groq_key_var, show="*", font=("Segoe UI", 9)).pack(fill=tk.X, pady=(2, 0))

        # Nhóm cấu hình DeepSeek (Tùy chọn — Smart Routing Trung ↔ Việt)
        ds_box = tk.LabelFrame(
            card,
            text=" DeepSeek API (Tùy chọn — để trống vẫn chạy Gemini bình thường) ",
            bg="#f8fafc",
            fg="#1e3a8a",
            font=("Segoe UI", 8, "bold"),
            padx=10,
            pady=6,
        )
        ds_box.pack(fill=tk.X, pady=(2, 6))

        tk.Label(ds_box, text="DeepSeek API Key (lưu an toàn trong keyring):", bg="#f8fafc", font=("Segoe UI", 8, "bold")).pack(anchor="w")
        self.deepseek_key_var = tk.StringVar(value=app.cfg.get("deepseek_api_key", ""))
        tk.Entry(ds_box, textvariable=self.deepseek_key_var, show="*", font=("Segoe UI", 9)).pack(fill=tk.X, pady=(1, 5))

        ds_row2 = tk.Frame(ds_box, bg="#f8fafc")
        ds_row2.pack(fill=tk.X, pady=(0, 4))

        ds_url_col = tk.Frame(ds_row2, bg="#f8fafc")
        ds_url_col.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))
        tk.Label(ds_url_col, text="DeepSeek Base URL:", bg="#f8fafc", font=("Segoe UI", 8, "bold")).pack(anchor="w")
        self.deepseek_url_var = tk.StringVar(value=app.cfg.get("deepseek_base_url", "https://api.deepseek.com"))
        tk.Entry(ds_url_col, textvariable=self.deepseek_url_var, font=("Segoe UI", 9)).pack(fill=tk.X, pady=(1, 0))

        ds_mod_col = tk.Frame(ds_row2, bg="#f8fafc")
        ds_mod_col.pack(side=tk.LEFT, fill=tk.X, expand=True)
        tk.Label(ds_mod_col, text="DeepSeek Model:", bg="#f8fafc", font=("Segoe UI", 8, "bold")).pack(anchor="w")
        self.deepseek_model_var = tk.StringVar(value=app.cfg.get("deepseek_model", "deepseek-chat"))
        tk.Entry(ds_mod_col, textvariable=self.deepseek_model_var, font=("Segoe UI", 9)).pack(fill=tk.X, pady=(1, 0))

        self.prefer_ds_var = tk.BooleanVar(value=bool(app.cfg.get("prefer_deepseek_zh_vi", True)))
        tk.Checkbutton(
            ds_box,
            text="Ưu tiên DeepSeek cho cặp dịch Trung ↔ Việt (tự động dự phòng sang Gemini nếu lỗi)",
            variable=self.prefer_ds_var,
            bg="#f8fafc",
            activebackground="#f8fafc",
            font=("Segoe UI", 8),
            cursor="hand2",
        ).pack(anchor="w")

        # Ngữ cảnh & Thuật ngữ riêng
        tk.Label(card, text="Ngữ cảnh dịch (VD: in ấn, bao bì, phần mềm CTP):", bg="#ffffff", font=("Segoe UI", 9, "bold")).pack(anchor="w")
        self.context_var = tk.StringVar(value=app.cfg.get("context", ""))
        tk.Entry(card, textvariable=self.context_var, font=("Segoe UI", 9)).pack(fill=tk.X, pady=(2, 6))

        tk.Label(card, text="Thuật ngữ riêng (mỗi dòng: từ gốc = nghĩa dịch):", bg="#ffffff", font=("Segoe UI", 9, "bold")).pack(anchor="w")
        self.glossary_txt = tk.Text(card, height=3, font=("Segoe UI", 9), relief=tk.SOLID, bd=1)
        self.glossary_txt.pack(fill=tk.X, pady=(2, 6))
        self.glossary_txt.insert("1.0", app.cfg.get("glossary", ""))

        # Khởi động cùng Windows
        self.startup_var = tk.BooleanVar(value=bool(app.cfg.get("start_with_windows", False)))
        tk.Checkbutton(
            card,
            text="Khởi động cùng Windows (mặc định tắt)",
            variable=self.startup_var,
            bg="#ffffff",
            activebackground="#ffffff",
            font=("Segoe UI", 9),
            cursor="hand2",
        ).pack(anchor="w", pady=(0, 8))

        btn_row = tk.Frame(card, bg="#ffffff")
        btn_row.pack(fill=tk.X)
        tk.Button(
            btn_row, text="Đóng", bg="#f1f3f4", fg="#202124",
            activebackground="#e8eaed", bd=0, padx=14, pady=7,
            font=("Segoe UI", 9), cursor="hand2",
            command=self.destroy
        ).pack(side=tk.LEFT)

        tk.Button(
            btn_row, text="💾 Lưu cài đặt", bg="#1e8e3e", fg="#ffffff",
            activebackground="#137333", activeforeground="#ffffff",
            bd=0, padx=16, pady=7, font=("Segoe UI", 10, "bold"),
            cursor="hand2", command=self._save
        ).pack(side=tk.RIGHT)

        self.bind("<Escape>", lambda e: self.destroy())
        self.update_idletasks()
        w = max(560, self.winfo_reqwidth())
        h = self.winfo_reqheight()
        sw = self.winfo_screenwidth()
        sh = self.winfo_screenheight()
        px = max(20, (sw - w) // 2)
        py = max(16, (sh - h) // 2)
        self.geometry(f"{w}x{h}+{px}+{py}")
        self.lift()
        self.focus_force()

    def update_hotkey_status(self, text: str, fg: str):
        if self.winfo_exists():
            self.hotkey_status.configure(text=text, fg=fg)

    def _save(self):
        hk1 = self.hotkey_var.get()
        hk2 = self.text_hotkey_var.get()
        if hk1 == hk2:
            messagebox.showwarning(
                "SnipTranslate",
                "Phím tắt 1 (Chụp màn hình) và Phím tắt 2 (Nhập & dịch) không được trùng nhau!",
                parent=self,
            )
            return
        self.app.cfg["hotkey"] = hk1
        self.app.cfg["text_hotkey"] = hk2
        self.app.cfg["target_lang"] = self.lang_var.get()
        self.app.cfg["ai_provider"] = self.provider_map.get(self.provider_var.get(), "auto")
        self.app.cfg["gemini_api_key"] = self.gemini_key_var.get().strip()
        self.app.cfg["groq_api_key"] = self.groq_key_var.get().strip()
        self.app.cfg["deepseek_api_key"] = self.deepseek_key_var.get().strip()
        self.app.cfg["deepseek_base_url"] = self.deepseek_url_var.get().strip() or "https://api.deepseek.com"
        self.app.cfg["deepseek_model"] = self.deepseek_model_var.get().strip() or "deepseek-chat"
        self.app.cfg["prefer_deepseek_zh_vi"] = bool(self.prefer_ds_var.get())
        self.app.cfg["context"] = self.context_var.get().strip()
        self.app.cfg["glossary"] = self.glossary_txt.get("1.0", tk.END).strip()
        want_startup = bool(self.startup_var.get())
        try:
            set_windows_startup(want_startup)
            self.app.cfg["start_with_windows"] = want_startup
        except Exception as e:
            messagebox.showwarning(
                "SnipTranslate",
                f"Không thể cập nhật mục Khởi động cùng Windows: {e}",
                parent=self,
            )
            self.app.cfg["start_with_windows"] = is_windows_startup_enabled()
            self.startup_var.set(self.app.cfg["start_with_windows"])

        save_config(self.app.cfg)
        self.app._register_current_hotkey()
        messagebox.showinfo("SnipTranslate", "Đã lưu cài đặt thành công!", parent=self)


# ---------------- SINGLE INSTANCE & SYSTEM TRAY ICON ----------------
class SingleInstanceGuard:
    """Đảm bảo chỉ cho phép chạy 1 bản SnipTranslate duy nhất cùng lúc."""

    def __init__(self, mutex_name: str = SINGLE_INSTANCE_MUTEX_NAME):
        self.handle = kernel32.CreateMutexW(None, False, mutex_name)
        self.already_running = kernel32.GetLastError() == ERROR_ALREADY_EXISTS

    def release(self):
        if self.handle:
            kernel32.CloseHandle(self.handle)
            self.handle = None


def _create_tray_icon_image() -> Image.Image:
    """Tạo icon 64x64 sắc nét cho khay hệ thống (không cần file ảnh ngoài)."""
    size = 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle([4, 4, 60, 60], radius=14, fill="#2563eb")
    c = "#ffffff"
    w = 4
    draw.line([(16, 25), (16, 16), (25, 16)], fill=c, width=w)
    draw.line([(39, 16), (48, 16), (48, 25)], fill=c, width=w)
    draw.line([(16, 39), (16, 48), (25, 48)], fill=c, width=w)
    draw.line([(39, 48), (48, 48), (48, 39)], fill=c, width=w)
    draw.ellipse([27, 27, 37, 37], fill="#34d399")
    return img


# ---------------- MAIN CONTROL & SETTINGS APP ----------------
class SnipTranslateApp:
    def __init__(self):
        self.cfg = load_config()
        default_lim = _default_quota_for_model(self.cfg.get("gemini_model", "gemini-3.5-flash-lite"))
        self.daily_usage = load_daily_usage(default_limit=default_lim)

        self.root = tk.Tk()
        self.root.title("SnipTranslate — SnipLite + AI Dịch tức thì")
        self.root.resizable(False, False)
        self.root.configure(bg="#f8f9fa")

        self.event_queue: "queue.Queue[str]" = queue.Queue()
        self.hotkey_thread: Optional[GlobalHotkeyThread] = None
        self.tray_icon: Optional[pystray.Icon] = None
        self.active_overlay: Optional[SnipOverlay] = None
        self.last_popup: Optional[ResultPopup] = None
        self.last_excel_popup: Optional[ExcelTablePopup] = None
        self.text_popup: Optional[TextTranslatePopup] = None
        self.settings_dialog: Optional[SettingsDialog] = None
        self.hotkey_status_text = ""
        self.hotkey_status_fg = "#1e8e3e"
        self.ai_cache: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
        self._cache_max_items = 50
        self._shutting_down = False

        self._build_ui()
        # Đặt icon cửa sổ + Taskbar sắc nét thay cho icon mặc định của Tk
        try:
            self._app_icon_photo = ImageTk.PhotoImage(_create_tray_icon_image())
            self.root.iconphoto(True, self._app_icon_photo)
        except Exception:
            pass
        # Mở app sẽ thu gọn sẵn ở thanh Taskbar phía dưới (không bật đè màn hình, bấm là mở ngay)
        self.root.iconify()
        self._register_current_hotkey()
        self._start_tray_icon()
        self._poll_events()

        # Bấm X chỉ thu gọn xuống Taskbar; chỉ chọn "Thoát" trong khay hệ thống mới tắt hẳn
        self.root.protocol("WM_DELETE_WINDOW", self._minimize_to_taskbar)

    def _build_ui(self):
        pad = tk.Frame(self.root, bg="#f8f9fa", padx=18, pady=14)
        pad.pack(fill=tk.BOTH, expand=True)

        tk.Label(
            pad, text="📸 SnipTranslate (SnipLite + AI)", bg="#f8f9fa", fg="#1a73e8",
            font=("Segoe UI", 15, "bold")
        ).pack(anchor="w")
        tk.Label(
            pad,
            text="Khoanh vùng ➜ Vẽ / Làm mờ / Excel / Ghim / Copy / Đọc & Dịch AI (Gemini + DeepSeek)",
            bg="#f8f9fa", fg="#5f6368", font=("Segoe UI", 9)
        ).pack(anchor="w", pady=(2, 12))

        action_row = tk.Frame(pad, bg="#f8f9fa")
        action_row.pack(fill=tk.X, pady=(0, 12))

        self.snip_now_btn = tk.Button(
            action_row,
            text=f"🚀 Chụp màn hình ({self.cfg['hotkey']})",
            bg="#1a73e8", fg="#ffffff", activebackground="#1557b0",
            activeforeground="#ffffff", bd=0, pady=10,
            font=("Segoe UI", 10, "bold"), cursor="hand2",
            command=self.trigger_snip
        )
        self.snip_now_btn.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6))

        self.text_trans_btn = tk.Button(
            action_row,
            text=f"⌨️ Nhập & dịch ({self.cfg.get('text_hotkey', 'Alt + W')})",
            bg="#0f172a", fg="#ffffff", activebackground="#1e293b",
            activeforeground="#ffffff", bd=0, pady=10,
            font=("Segoe UI", 10, "bold"), cursor="hand2",
            command=self.trigger_text_translate
        )
        self.text_trans_btn.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(6, 0))

        # ---- THẺ HIỂN THỊ % QUOTA TRONG NGÀY ----
        quota_card = tk.Frame(pad, bg="#ffffff", bd=1, relief=tk.SOLID, padx=12, pady=10)
        quota_card.pack(fill=tk.X, pady=(0, 12))

        self.quota_lbl = tk.Label(
            quota_card, text="", bg="#ffffff", fg="#0f172a",
            font=("Segoe UI", 9, "bold"), anchor="w",
        )
        self.quota_lbl.pack(fill=tk.X, pady=(0, 6))

        self.quota_bar_canvas = tk.Canvas(
            quota_card, height=12, bg="#e2e8f0", highlightthickness=0, bd=0
        )
        self.quota_bar_canvas.pack(fill=tk.X, pady=(0, 8))

        q_ctrl = tk.Frame(quota_card, bg="#ffffff")
        q_ctrl.pack(fill=tk.X)
        tk.Label(q_ctrl, text="Giới hạn/ngày:", bg="#ffffff", fg="#475569", font=("Segoe UI", 8)).pack(side=tk.LEFT)
        self.quota_limit_var = tk.StringVar(value=str(self.daily_usage.get("limit", 1000)))
        lim_entry = tk.Entry(q_ctrl, textvariable=self.quota_limit_var, width=7, font=("Segoe UI", 9))
        lim_entry.pack(side=tk.LEFT, padx=(6, 4))
        lim_entry.bind("<Return>", lambda e: self._apply_quota_limit())

        tk.Button(
            q_ctrl, text="Lưu", bg="#eff6ff", fg="#2563eb",
            activebackground="#dbeafe", bd=0, padx=8, pady=2,
            font=("Segoe UI", 8, "bold"), cursor="hand2",
            command=self._apply_quota_limit,
        ).pack(side=tk.LEFT)

        tk.Button(
            q_ctrl, text="↺ Reset", bg="#fef2f2", fg="#dc2626",
            activebackground="#fee2e2", bd=0, padx=9, pady=2,
            font=("Segoe UI", 8, "bold"), cursor="hand2",
            command=self._reset_daily_quota,
        ).pack(side=tk.RIGHT)

        btn_row = tk.Frame(pad, bg="#f8f9fa")
        btn_row.pack(fill=tk.X)

        tk.Button(
            btn_row, text="➖ Thu nhỏ xuống Taskbar", bg="#e8eaed", fg="#202124",
            activebackground="#dadce0", bd=0, padx=14, pady=8,
            font=("Segoe UI", 9), cursor="hand2",
            command=self._minimize_to_taskbar
        ).pack(side=tk.LEFT)

        tk.Button(
            btn_row, text="⚙️ Cài đặt", bg="#ffffff", fg="#1a73e8",
            activebackground="#e8f0fe", activeforeground="#1557b0",
            bd=1, relief=tk.SOLID, padx=16, pady=7,
            font=("Segoe UI", 9, "bold"), cursor="hand2",
            command=self._open_settings
        ).pack(side=tk.RIGHT)

        self.root.update_idletasks()
        w = max(540, self.root.winfo_reqwidth())
        h = self.root.winfo_reqheight()
        self.root.geometry(f"{w}x{h}")
        self._refresh_quota_ui()

    def _ensure_today_usage(self):
        today = _today_str()
        if self.daily_usage.get("date") != today:
            self.daily_usage["date"] = today
            self.daily_usage["count"] = 0
            self.daily_usage["quota_hit"] = False
            save_daily_usage(self.daily_usage)

    def record_ai_usage(self, delta: int = 1):
        self._ensure_today_usage()
        self.daily_usage["count"] = max(0, int(self.daily_usage.get("count", 0)) + delta)
        save_daily_usage(self.daily_usage)
        self._refresh_quota_ui()

    def mark_quota_hit(self):
        self._ensure_today_usage()
        self.daily_usage["quota_hit"] = True
        save_daily_usage(self.daily_usage)
        self._refresh_quota_ui()

    def _apply_quota_limit(self):
        try:
            new_lim = max(1, int(self.quota_limit_var.get().strip()))
        except ValueError:
            self.quota_limit_var.set(str(self.daily_usage.get("limit", 1000)))
            return
        self._ensure_today_usage()
        self.daily_usage["limit"] = new_lim
        save_daily_usage(self.daily_usage)
        self._refresh_quota_ui()

    def _reset_daily_quota(self):
        self.daily_usage["date"] = _today_str()
        self.daily_usage["count"] = 0
        self.daily_usage["quota_hit"] = False
        save_daily_usage(self.daily_usage)
        self._refresh_quota_ui()

    def _refresh_quota_ui(self):
        self._ensure_today_usage()
        count = int(self.daily_usage.get("count", 0))
        limit = max(1, int(self.daily_usage.get("limit", 1000)))
        quota_hit = bool(self.daily_usage.get("quota_hit", False))
        pct = min(100, int(round((count / limit) * 100)))
        remaining = max(0, limit - count)

        lim_fmt = f"{limit:,}".replace(",", ".")
        cnt_fmt = f"{count:,}".replace(",", ".")
        rem_fmt = f"{remaining:,}".replace(",", ".")
        warn_suffix = "  ⚠️ Đã chạm 429!" if quota_hit else ""
        self.quota_lbl.configure(
            text=f"📊 Hôm nay: {cnt_fmt} / {lim_fmt} lượt ({pct}%) — còn ~{rem_fmt}{warn_suffix}"
        )

        if quota_hit or pct >= 90:
            bar_color = "#dc2626"
        elif pct >= 75:
            bar_color = "#f59e0b"
        else:
            bar_color = "#16a34a"

        self.quota_bar_canvas.update_idletasks()
        cw = max(200, self.quota_bar_canvas.winfo_width())
        fill_w = cw if quota_hit else int(cw * min(1.0, count / limit))
        self.quota_bar_canvas.delete("all")
        self.quota_bar_canvas.create_rectangle(0, 0, cw, 12, fill="#e2e8f0", outline="")
        if fill_w > 0:
            self.quota_bar_canvas.create_rectangle(0, 0, fill_w, 12, fill=bar_color, outline="")

    def _start_tray_icon(self):
        menu = pystray.Menu(
            pystray.MenuItem("Chụp", lambda icon, item: self.event_queue.put("snip"), default=True),
            pystray.MenuItem("Chụp & dịch", lambda icon, item: self.event_queue.put("snip_translate")),
            pystray.MenuItem("Nhập & dịch nhanh", lambda icon, item: self.event_queue.put("text_translate")),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Bảng điều khiển & Quota", lambda icon, item: self.event_queue.put("show_main")),
            pystray.MenuItem("Cài đặt", lambda icon, item: self.event_queue.put("settings")),
            pystray.MenuItem("Thoát", lambda icon, item: self.event_queue.put("quit")),
        )
        hk1 = self.cfg.get("hotkey", "Alt + Q")
        hk2 = self.cfg.get("text_hotkey", "Alt + W")
        self.tray_icon = pystray.Icon(
            "SnipTranslate",
            _create_tray_icon_image(),
            f"SnipTranslate ({hk1} / {hk2})",
            menu,
        )
        threading.Thread(target=self.tray_icon.run, daemon=True).start()

    def _show_main_window(self):
        self._refresh_quota_ui()
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def _minimize_to_taskbar(self):
        self.root.iconify()

    def _hide_to_tray(self):
        self.root.withdraw()

    def _open_settings(self):
        if self.settings_dialog and self.settings_dialog.winfo_exists():
            self.settings_dialog.deiconify()
            self.settings_dialog.lift()
            self.settings_dialog.focus_force()
            return
        self.settings_dialog = SettingsDialog(self)

    def _register_current_hotkey(self):
        if self.hotkey_thread:
            self.hotkey_thread.stop()
            self.hotkey_thread = None

        hk1_name = self.cfg.get("hotkey", "Alt + Q")
        hk2_name = self.cfg.get("text_hotkey", "Alt + W")
        hk1 = HOTKEY_OPTIONS.get(hk1_name, HOTKEY_OPTIONS["Alt + Q"])
        hk2 = HOTKEY_OPTIONS.get(hk2_name, HOTKEY_OPTIONS["Alt + W"])
        self.hotkey_thread = GlobalHotkeyThread(
            hk1,
            lambda: self.event_queue.put("snip"),
            hk2,
            lambda: self.event_queue.put("text_translate"),
        )
        self.hotkey_thread.start()
        self.hotkey_thread.ready_event.wait(timeout=1.5)

        self.snip_now_btn.configure(text=f"🚀 Chụp màn hình ({hk1_name})")
        self.text_trans_btn.configure(text=f"⌨️ Nhập & dịch ({hk2_name})")
        if self.tray_icon is not None:
            self.tray_icon.title = f"SnipTranslate ({hk1_name} / {hk2_name})"

        if self.hotkey_thread.registered and self.hotkey_thread.registered_2:
            self.hotkey_status_text = f"✅ Phím tắt [{hk1_name}] & [{hk2_name}] đang hoạt động (chạy ẩn vẫn bấm được!)"
            self.hotkey_status_fg = "#1e8e3e"
        else:
            missing = []
            if not self.hotkey_thread.registered:
                missing.append(hk1_name)
            if not self.hotkey_thread.registered_2:
                missing.append(hk2_name)
            self.hotkey_status_text = f"⚠️ Phím [{', '.join(missing)}] đang bị phần mềm khác chiếm. Hãy đổi phím khác rồi Lưu."
            self.hotkey_status_fg = "#d93025"

        if self.settings_dialog and self.settings_dialog.winfo_exists():
            self.settings_dialog.update_hotkey_status(self.hotkey_status_text, self.hotkey_status_fg)

    def _poll_events(self):
        if self._shutting_down:
            return
        try:
            while True:
                ev = self.event_queue.get_nowait()
                if ev == "snip":
                    self.trigger_snip(auto_translate=False)
                elif ev == "snip_translate":
                    self.trigger_snip(auto_translate=True)
                elif ev == "text_translate":
                    self.trigger_text_translate()
                elif ev == "show_main":
                    self._show_main_window()
                elif ev == "settings":
                    self._open_settings()
                elif ev == "quit":
                    self._quit_app()
                    return
        except queue.Empty:
            pass
        self.root.after(60, self._poll_events)

    def trigger_text_translate(self):
        if self.text_popup and self.text_popup.winfo_exists():
            self.text_popup.deiconify()
            self.text_popup.lift()
            self.text_popup.src_text.focus_force()
            return
        self.text_popup = TextTranslatePopup(self)

    def trigger_snip(self, auto_translate: bool = False):
        if self.active_overlay and self.active_overlay.winfo_exists():
            return
        if self.last_popup and self.last_popup.winfo_exists():
            self.last_popup._close_popup()
        if self.last_excel_popup and self.last_excel_popup.winfo_exists():
            self.last_excel_popup._close_popup()
        self.root.update_idletasks()
        self.active_overlay = SnipOverlay(
            self.root,
            self._handle_snip_action,
            auto_translate=auto_translate,
        )

    def _confirm_ai_privacy_once(self) -> bool:
        if self.cfg.get("ai_privacy_confirmed", False):
            return True
        ok = messagebox.askyesno(
            "Lưu ý quyền riêng tư — SnipTranslate",
            "Ảnh vùng bạn chọn (sau khi đã áp dụng các vùng làm mờ) sẽ được gửi qua HTTPS tới máy chủ Google Gemini và/hoặc Groq để đọc chữ & dịch.\n\n"
            "• App không lưu ảnh tạm ra ổ cứng.\n"
            "• App không gửi dữ liệu ngầm hay thống kê.\n\n"
            "Bạn có đồng ý tiếp tục không?",
        )
        if ok:
            self.cfg["ai_privacy_confirmed"] = True
            save_config(self.cfg)
        return bool(ok)

    def _make_cache_key(self, jpeg_bytes: bytes, mode: str) -> str:
        h = hashlib.sha256()
        h.update(jpeg_bytes)
        meta = "|".join([
            mode,
            str(self.cfg.get("ai_provider", "auto")),
            str(self.cfg.get("target_lang", "Tiếng Việt")),
            str(self.cfg.get("gemini_model", "")),
            str(bool(self.cfg.get("prefer_deepseek_zh_vi", True))),
            str(bool(self.cfg.get("deepseek_api_key", ""))),
            str(self.cfg.get("deepseek_model", "")),
            str(self.cfg.get("context", "")),
            str(self.cfg.get("glossary", "")),
        ])
        h.update(meta.encode("utf-8"))
        return h.hexdigest()

    def _retranslate_result_popup(self, popup: ResultPopup, original_text: str, new_target_lang: str):
        cancel_event = threading.Event()
        popup.set_cancel_handler(cancel_event.set)
        secrets = [
            str(self.cfg.get("gemini_api_key", "") or ""),
            str(self.cfg.get("deepseek_api_key", "") or ""),
        ]

        def worker():
            t0 = time.time()
            try:
                res = run_ai_text_translate(
                    original_text,
                    self.cfg,
                    target_lang=new_target_lang,
                    source_lang="Tự nhận diện",
                    cancel_event=cancel_event,
                )
                if cancel_event.is_set():
                    return
                elapsed = time.time() - t0
                def _apply():
                    if cancel_event.is_set() or not popup.winfo_exists():
                        return
                    self.record_ai_usage(1)
                    popup.set_result(
                        original_text,
                        res["translation"],
                        res["model_used"],
                        elapsed,
                        res["fallback_used"],
                        from_cache=False,
                        pinyin=res.get("pinyin", ""),
                    )
                self.root.after(0, _apply)
            except Exception as e:
                if cancel_event.is_set() or str(e) == "__CANCELLED__":
                    return
                err_text = sanitize_sensitive_text(str(e), secrets)
                def _apply_err():
                    if cancel_event.is_set() or not popup.winfo_exists():
                        return
                    if re.search(r"\b429\b", err_text) or "resource_exhausted" in err_text.lower():
                        self.mark_quota_hit()
                    popup.set_error(err_text, extra_secrets=secrets)
                self.root.after(0, _apply_err)

        threading.Thread(target=worker, daemon=True).start()

    def _run_excel_popup(self, img: Image.Image, px: int, py: int):
        if not self._confirm_ai_privacy_once():
            return

        jpeg_bytes = _prepare_jpeg_bytes(img)
        cache_key = self._make_cache_key(jpeg_bytes, "excel")
        cached = self.ai_cache.get(cache_key)
        if cached is not None:
            self.ai_cache.move_to_end(cache_key)
            popup = ExcelTablePopup(self.root, px, py, on_resnip=self.trigger_snip, on_cancel=None)
            self.last_excel_popup = popup
            popup.set_rows(
                cached.get("rows", []),
                cached.get("model_used", ""),
                0.0,
                cached.get("fallback_used", False),
                from_cache=True,
            )
            return

        cancel_event = threading.Event()
        popup = ExcelTablePopup(self.root, px, py, on_resnip=self.trigger_snip, on_cancel=cancel_event.set)
        self.last_excel_popup = popup
        secrets = [
            str(self.cfg.get("gemini_api_key", "") or ""),
            str(self.cfg.get("groq_api_key", "") or ""),
        ]

        def worker():
            t0 = time.time()
            try:
                res = run_ai_vision(
                    img, self.cfg, mode="excel", cancel_event=cancel_event, jpeg_bytes=jpeg_bytes
                )
                if cancel_event.is_set():
                    return
                elapsed = time.time() - t0
                self.ai_cache[cache_key] = dict(res)
                self.ai_cache.move_to_end(cache_key)
                while len(self.ai_cache) > self._cache_max_items:
                    self.ai_cache.popitem(last=False)

                def _apply():
                    if cancel_event.is_set() or not popup.winfo_exists():
                        return
                    self.record_ai_usage(1)
                    popup.set_rows(
                        res.get("rows", []),
                        res.get("model_used", ""),
                        elapsed,
                        res.get("fallback_used", False),
                        from_cache=False,
                    )
                self.root.after(0, _apply)
            except Exception as e:
                if cancel_event.is_set() or str(e) == "__CANCELLED__":
                    return
                err_text = sanitize_sensitive_text(str(e), secrets)
                def _apply_err():
                    if cancel_event.is_set() or not popup.winfo_exists():
                        return
                    if re.search(r"\b429\b", err_text) or "resource_exhausted" in err_text.lower():
                        self.mark_quota_hit()
                    popup.set_error(err_text, extra_secrets=secrets)
                self.root.after(0, _apply_err)

        threading.Thread(target=worker, daemon=True).start()

    def _run_ai_popup(self, img: Image.Image, px: int, py: int, mode: str):
        if not self._confirm_ai_privacy_once():
            return

        jpeg_bytes = _prepare_jpeg_bytes(img)
        cache_key = self._make_cache_key(jpeg_bytes, mode)
        init_lang = self.cfg.get("target_lang", "Tiếng Việt")
        retrans_cb = self._retranslate_result_popup if mode == "translate" else None

        # Kiểm tra cache trong bộ nhớ RAM (không gọi lại AI nếu quét cùng 1 ảnh & cấu hình)
        cached = self.ai_cache.get(cache_key)
        if cached is not None:
            self.ai_cache.move_to_end(cache_key)
            popup = ResultPopup(
                self.root, px, py, mode=mode, on_resnip=self.trigger_snip,
                on_cancel=None, on_retranslate=retrans_cb, initial_target_lang=init_lang,
            )
            self.last_popup = popup
            popup.set_result(
                cached["original"],
                cached["translation"],
                cached["model_used"],
                0.0,
                cached["fallback_used"],
                from_cache=True,
                pinyin=cached.get("pinyin", ""),
                table=cached.get("table"),
            )
            return

        cancel_event = threading.Event()
        popup = ResultPopup(
            self.root,
            px,
            py,
            mode=mode,
            on_resnip=self.trigger_snip,
            on_cancel=cancel_event.set,
            on_retranslate=retrans_cb,
            initial_target_lang=init_lang,
        )
        self.last_popup = popup
        secrets = [
            str(self.cfg.get("gemini_api_key", "") or ""),
            str(self.cfg.get("groq_api_key", "") or ""),
            str(self.cfg.get("deepseek_api_key", "") or ""),
        ]

        def worker():
            t0 = time.time()
            try:
                res = run_ai_vision(
                    img,
                    self.cfg,
                    mode=mode,
                    cancel_event=cancel_event,
                    jpeg_bytes=jpeg_bytes,
                )
                if cancel_event.is_set():
                    return
                elapsed = time.time() - t0
                # Lưu kết quả vào bộ nhớ tạm trong RAM
                self.ai_cache[cache_key] = dict(res)
                self.ai_cache.move_to_end(cache_key)
                while len(self.ai_cache) > self._cache_max_items:
                    self.ai_cache.popitem(last=False)

                def _apply():
                    if cancel_event.is_set() or not popup.winfo_exists():
                        return
                    self.record_ai_usage(1)
                    popup.set_result(
                        res["original"],
                        res["translation"],
                        res["model_used"],
                        elapsed,
                        res["fallback_used"],
                        from_cache=False,
                        pinyin=res.get("pinyin", ""),
                        table=res.get("table"),
                    )
                self.root.after(0, _apply)
            except Exception as e:
                if cancel_event.is_set() or str(e) == "__CANCELLED__":
                    return
                err_text = sanitize_sensitive_text(str(e), secrets)
                def _apply_err():
                    if cancel_event.is_set() or not popup.winfo_exists():
                        return
                    if re.search(r"\b429\b", err_text) or "resource_exhausted" in err_text.lower():
                        self.mark_quota_hit()
                    popup.set_error(err_text, extra_secrets=secrets)
                self.root.after(0, _apply_err)

        threading.Thread(target=worker, daemon=True).start()

    def _handle_snip_action(
        self,
        action: str,
        ai_img: Image.Image,
        annotated_img: Image.Image,
        screen_x: int,
        screen_y: int,
        popup_x: int,
        popup_y: int,
    ):
        if action in ("translate", "ocr"):
            self._run_ai_popup(ai_img, popup_x, popup_y, mode=action)
        elif action == "excel":
            self._run_excel_popup(ai_img, popup_x, popup_y)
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
                defaultextension=".png",
                filetypes=[("PNG Image", "*.png"), ("JPEG Image", "*.jpg")],
                initialfile=f"snip_{int(time.time())}.png",
            )
            if path:
                annotated_img.save(path)

    def _quit_app(self):
        if self._shutting_down:
            return
        self._shutting_down = True
        if self.hotkey_thread:
            self.hotkey_thread.stop()
            self.hotkey_thread = None
        if self.tray_icon is not None:
            try:
                self.tray_icon.stop()
            except Exception:
                pass
            self.tray_icon = None
        self.root.destroy()

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    guard = SingleInstanceGuard()
    if guard.already_running:
        tmp_root = tk.Tk()
        tmp_root.withdraw()
        messagebox.showinfo(
            "SnipTranslate",
            "SnipTranslate đang chạy ở khay hệ thống (góc dưới bên phải màn hình).",
        )
        tmp_root.destroy()
        sys.exit(0)
    try:
        app = SnipTranslateApp()
        app.run()
    finally:
        guard.release()
