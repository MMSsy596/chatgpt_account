# Codex Account Manager (Portable)

Bộ công cụ quản lý & xoay nhiều tài khoản Codex (Windows) chạy **100% bằng Python chuẩn** — không cần cài thêm thư viện ngoài.

## Yêu cầu trên máy mới
- **Windows 10 / 11**
- **Python 3.10+** (khi cài nhớ tích **Add Python to PATH**)
- *(Tùy chọn)* `codex` CLI nếu dùng chế độ tự xoay & tiếp tục chat `codex-auto.bat`

## Cài nhanh bằng Git (1 lệnh trên máy mới)
```powershell
git clone https://github.com/MMSsy596/chatgpt_account.git "$env:USERPROFILE\Desktop\codex-account-manager" ; & "$env:USERPROFILE\Desktop\codex-account-manager\setup.ps1"
```
Hoặc dùng `install.ps1`:
```powershell
irm "https://raw.githubusercontent.com/MMSsy596/chatgpt_account/main/install.ps1" | iex
```

## Cách dùng nhanh trên máy mới
1. Giải nén thư mục này vào bất kỳ đâu (ví dụ `Desktop\codex-manager`).
2. Double-click **`Setup.bat`** lần đầu:
   - Tự động quét & cài phần còn thiếu qua **`winget`** (bắt buộc: **Python 3.10+**; tùy chọn: **Node.js LTS**, **Codex CLI**, tạo `.codex`, bật **Khởi động cùng Windows ẩn CMD**).
   - *(Hoặc double-click thẳng **`CodexManager.bat`** — nếu chưa có Python nó sẽ tự gọi `Setup.bat`.)*
3. Double-click **`CodexManager.bat`** (hoặc **`MoQuanLyCodex.bat`**) để mở giao diện web tại `http://127.0.0.1:47890` (**ẩn cửa sổ CMD**).
4. Bấm **`+ Thêm tài khoản`** để thêm tài khoản bằng một trong 2 cách:
   - **Import từ `.codex\auth.json` đang đăng nhập** (sau khi bạn chạy `codex login`).
   - **Chọn file / dán nội dung JSON** của `auth.json`.

## Các file trong bộ công cụ
| File | Công dụng |
|------|-----------|
| `MoQuanLyCodex.bat` | Mở dashboard web (tự chạy ẩn CMD qua `KhoiDongAn.vbs`). |
| `KhoiDongAn.vbs` | Chạy `manager.py` ngầm bằng `pythonw.exe` (không hiện cửa sổ đen). |
| `BatKhoiDongCungWindows.bat` | Bật tự khởi động nền cùng Windows (không cần Admin). |
| `TatKhoiDongCungWindows.bat` | Tắt tự khởi động cùng Windows. |
| `manager.py` + `manager.html` | Server local & giao diện quản lý, quota, auto-rotate, auto warm-up, thống kê token/cache. |
| `codex-auto.bat` + `codex_auto.py` | Chạy Codex CLI tự xoay khi hết quota, tự resume đoạn chat cũ, hết sạch thì tự chờ hồi. |
| `XoayTaiKhoan.bat` + `switch-account.ps1` | Menu console xoay nhanh thủ công. |

## Tính năng chính trên Web Dashboard
- **Thêm / Sửa / Xóa tài khoản**:
  - **Thêm**: từ `.codex\auth.json` hiện tại hoặc dán/tải file `auth.json`.
  - **Sửa**: đổi tên tài khoản hoặc cập nhật file `auth.json` mới (tự backup `.bak`).
  - **Xóa**: chuyển vào thư mục `.trash` để tránh mất dữ liệu nhầm.
- **Sắp xếp & List xoay**: kéo-thả ở cột `#`, bật/tắt công tắc **Xoay?** cho từng tài khoản, ghi chú riêng.
- **Quota & Loại gói**: tự đọc gói (`PLUS`, `TEAM`, `PRO`, `FREE`), hạn gói, % còn lại của **5h / tuần / tháng**, thời gian đếm ngược.
- **Tự động**:
  - **Tự làm mới quota** (mặc định bật, mỗi `interval_seconds`).
  - **Auto-Rotate** (xoay theo `Quota cao nhất` hoặc `Xoay vòng thứ tự`, tự lưu token mới trước khi đổi).
  - **Tự động tiêu hao (100%)**: gửi prompt siêu nhẹ để bắt đầu đếm ngược cho cửa sổ ngắn nhất (`5h` / `tuần` / `tháng`) khi đang ở `100%` chưa chạy đồng hồ.
  - **Refresh token** thủ công hoặc tự động khi gặp `401`.
  - **Khởi động cùng Windows (ẩn CMD)**: gạt công tắc ngay trên web.
- **Thống kê Token & Cache local**: đọc từ `~/.codex/sessions/*.jsonl` (tổng hợp trên máy).

## Cách dùng `codex-auto.bat` (Codex CLI)
```bat
:: Chạy bình thường (tự xoay khi hết quota & resume đoạn chat cũ)
codex-auto.bat exec "yêu cầu của bạn"

:: Không giới hạn số lần xoay, tự tùy chỉnh prompt tiếp tục
codex-auto.bat --max-rotations 0 --wait-fallback 300 --continue-prompt "Tiếp tục bước đang dở" exec "yêu cầu của bạn"
```

## Bảo mật
- Bộ portable này **không chứa bất kỳ `auth.json` hay token nào**.
- Server chỉ lắng nghe tại `127.0.0.1` (chỉ máy bạn truy cập được).
- Không gửi `access_token`, `refresh_token`, `id_token` ra trình duyệt.
- Không chia sẻ các thư mục tài khoản chứa `auth.json` hoặc file `pool-config.json` lên GitHub/công khai.
