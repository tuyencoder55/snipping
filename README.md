# SnipTranslate (SnipLite + AI Dịch tức thì cho Windows)

Công cụ chụp màn hình gọn nhẹ cho Windows theo phong cách **SnipLite / Snipaste**, tích hợp sẵn **AI OCR & Dịch tức thì** (Google Gemini + tự động dự phòng Groq Vision).

## Tính năng chính
- **Phím tắt toàn cục (`Alt + Q`, đổi được trong Cài đặt):** Hoạt động ở mọi phần mềm trên Windows, không cần trình duyệt, không cần share màn hình.
- **Thanh công cụ nổi ngay dưới vùng chọn:**
  - Vẽ chú thích trực tiếp: `⬜ Khung đỏ`, `↗️ Mũi tên`, `✏️ Bút vẽ`, `🟦 Làm mờ (Mosaic)`, `↩️ Undo (Ctrl+Z)`.
  - `🌐 Dịch` — Đọc chữ & dịch ngay sang Tiếng Việt / Anh / Trung / Nhật / Hàn (hỗ trợ ngữ cảnh & bảng thuật ngữ riêng).
  - `📝 OCR` — Trích xuất văn bản thuần để copy nhanh.
  - `📌 Ghim` — Ghim nhiều ảnh nổi lên màn hình (kéo tự do, lăn chuột phóng to/thu nhỏ, nhấp đúp để đóng, chuột phải có menu nhanh).
  - `📋 Copy` — Copy ảnh (kèm nét vẽ) trực tiếp vào Windows Clipboard (`Ctrl + V` vào Zalo, WeChat, Word...).
  - `💾 Lưu` — Lưu ảnh PNG/JPG.

## Cách chạy
1. Cài thư viện Python (chỉ cần làm 1 lần):
   ```powershell
   pip install -r requirements.txt
   ```
2. Nhấp đúp file `run_snip_translate.bat` (hoặc chạy `python snip_translate.py`).
3. Nhập **Gemini API Key** (và tùy chọn **Groq API Key** dự phòng) ➜ bấm **Lưu cài đặt** ➜ thu nhỏ cửa sổ và bấm **`Alt + Q`** bất cứ lúc nào!
