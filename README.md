# Telegram Bot kết nối LM Studio trên VPS Windows Server 2022

Dự án này tạo một bot Telegram để chat trực tiếp với model đang chạy trong **LM Studio** qua OpenAI-compatible API.

Luồng hoạt động:

```text
Telegram user -> Telegram Bot -> Python bot.py -> LM Studio /v1/chat/completions -> Telegram reply
```

## Tính năng

- Chat trực tiếp qua Telegram bot.
- Kết nối LM Studio local server/OpenAI-compatible server.
- Nhớ ngữ cảnh hội thoại theo từng chat trong RAM.
- Lệnh LM Studio: `/reset`, `/status`, `/model`, `/help`.
- Lệnh định dạng chat cá nhân: `/bold`, `/italic`, `/underline`, `/strike`.
- Lệnh thời tiết: `/weather <địa điểm>` và `@wttr <địa điểm>` qua wttr.in.
- Lệnh `/add` để thêm RSS Feed hoặc kênh YouTube, bot tự kiểm tra bài mới định kỳ.
- Có `ALLOWED_TELEGRAM_IDS` để giới hạn người được dùng bot.
- Chạy được trên Windows Server 2022, Linux, macOS nếu có Python.

## 1. Chuẩn bị Telegram Bot Token

1. Mở Telegram, chat với `@BotFather`.
2. Gửi `/newbot` và làm theo hướng dẫn.
3. Copy token dạng:

```text
123456789:ABCDEF_xxx
```

Token này sẽ điền vào `TELEGRAM_BOT_TOKEN` trong file `.env`.

## 2. Bật LM Studio server trên VPS Windows Server 2022

Trên VPS đang chạy LM Studio:

1. Mở LM Studio.
2. Tải/load model muốn dùng.
3. Mở tab **Developer** hoặc **Local Server**.
4. Bật server OpenAI-compatible, thường là:

```text
http://127.0.0.1:1234/v1
```

5. Bấm **Start Server**.

Nếu bot chạy **cùng VPS** với LM Studio, nên dùng:

```env
LM_STUDIO_BASE_URL=http://127.0.0.1:1234/v1
```

Nếu bot chạy **máy khác**, bạn cần cho phép truy cập tới VPS, ví dụ qua VPN/reverse proxy. Không nên mở cổng LM Studio trực tiếp ra Internet nếu không có lớp bảo mật.

## 3. Cài bot trên Windows Server 2022

Mở PowerShell tại thư mục project rồi chạy:

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env
notepad .env
```

Nếu PowerShell không cho activate venv, chạy tạm trong session hiện tại:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\.venv\Scripts\Activate.ps1
```

## 4. Cấu hình `.env`

Ví dụ tối thiểu:

```env
TELEGRAM_BOT_TOKEN=123456789:ABCDEF_your_telegram_bot_token
LM_STUDIO_BASE_URL=http://127.0.0.1:1234/v1
LM_STUDIO_MODEL=
SYSTEM_PROMPT=Bạn là trợ lý AI hữu ích, trả lời bằng tiếng Việt.
ALLOWED_TELEGRAM_IDS=
```

### Các biến quan trọng

| Biến | Ý nghĩa |
| --- | --- |
| `TELEGRAM_BOT_TOKEN` | Token từ BotFather. Bắt buộc. |
| `LM_STUDIO_BASE_URL` | URL server LM Studio, ví dụ `http://127.0.0.1:1234/v1`. |
| `LM_STUDIO_MODEL` | Tên model. Có thể để trống, bot sẽ tự lấy model đầu tiên từ `/v1/models`. |
| `LM_STUDIO_API_KEY` | Thường để trống. Chỉ dùng nếu bạn đặt reverse proxy có Bearer token. |
| `SYSTEM_PROMPT` | Vai trò/hành vi mặc định của AI. |
| `TEMPERATURE` | Độ sáng tạo, ví dụ `0.7`. |
| `MAX_TOKENS` | Số token tối đa cho câu trả lời. |
| `MAX_HISTORY_MESSAGES` | Số message ngữ cảnh lưu theo từng chat. |
| `WTTR_BASE_URL` | Dịch vụ thời tiết, mặc định `https://wttr.in`. |
| `WEATHER_LANGUAGE` | Ngôn ngữ thời tiết, mặc định `vi`. |
| `FEEDS_FILE` | File lưu danh sách RSS/YouTube đã thêm, mặc định `feeds.json`. |
| `RSS_CHECK_INTERVAL_SECONDS` | Chu kỳ kiểm tra bài mới, mặc định `600` giây. Đặt `0` để tắt. |
| `RSS_MAX_ITEMS_PER_CHECK` | Số bài mới tối đa gửi mỗi lần kiểm tra cho mỗi feed. |
| `ALLOWED_TELEGRAM_IDS` | Danh sách user/chat ID được phép dùng bot. Để trống = ai cũng dùng được nếu biết bot. |

Khuyến nghị bảo mật: sau lần chạy đầu, gửi `/start` cho bot. Nếu bot báo `user_id`/`chat_id`, copy ID của bạn vào:

```env
ALLOWED_TELEGRAM_IDS=123456789
```

Sau đó restart bot.

## 5. Chạy bot

```powershell
python bot.py
```

Hoặc dùng script:

```powershell
.\run_bot.ps1
```

Sau khi chạy, mở Telegram và chat với bot.

## 6. Lệnh trong Telegram

### Lệnh LM Studio

- `/start` - bắt đầu.
- `/help` - hướng dẫn nhanh.
- `/status` - kiểm tra bot có kết nối được LM Studio không.
- `/model` - xem model đang dùng.
- `/reset` - xóa ngữ cảnh hội thoại hiện tại.

### Lệnh định dạng chat cá nhân

Các lệnh này trả lại nội dung đã được định dạng. Có thể dùng trực tiếp hoặc reply một tin nhắn rồi gửi lệnh.

```text
/bold Xin chào       -> bôi đậm
/italic Xin chào     -> in nghiêng
/underline Xin chào  -> gạch chân
/strike Xin chào     -> gạch ngang
```

Ví dụ khác: reply một tin nhắn bất kỳ rồi gửi `/bold`, bot sẽ bôi đậm nội dung tin nhắn được reply.

### Lệnh thời tiết

```text
/weather Hà Nội      -> xem thời tiết hiện tại chi tiết
@wttr Hà Nội         -> tra cứu nhanh một dòng
```

Dữ liệu lấy từ `wttr.in`, không cần API key.

### RSS Feed / YouTube

Thêm RSS/Atom feed:

```text
/add https://example.com/rss.xml
```

Thêm kênh YouTube:

```text
/add https://www.youtube.com/@tenkenh
/add https://www.youtube.com/channel/UCxxxxxxxxxxxxxxxxxxxxxx
```

Quản lý feed:

```text
/feeds       -> xem danh sách feed trong chat hiện tại
/remove 1    -> xóa feed số 1
```

Sau khi `/add`, bot lưu danh sách vào `feeds.json` và kiểm tra bài mới theo `RSS_CHECK_INTERVAL_SECONDS`.

## 7. Chạy tự động khi VPS khởi động

Cách đơn giản bằng Task Scheduler:

1. Mở **Task Scheduler**.
2. Chọn **Create Task**.
3. Tab **General**:
   - Chọn **Run whether user is logged on or not**.
   - Chọn **Run with highest privileges** nếu cần.
4. Tab **Triggers**:
   - New -> **At startup** hoặc **At log on**.
5. Tab **Actions**:
   - Program/script: `powershell.exe`
   - Add arguments:

```text
-ExecutionPolicy Bypass -File "C:\path\to\arelo\run_bot.ps1"
```

6. Lưu lại và test bằng **Run**.

> Lưu ý: LM Studio cũng cần được mở và server cần Start. Nếu muốn chạy production ổn định, nên đảm bảo LM Studio tự khởi động/load model hoặc dùng runtime model có service riêng.

## 8. Kiểm tra LM Studio API thủ công

Trên chính VPS, chạy PowerShell:

```powershell
Invoke-RestMethod http://127.0.0.1:1234/v1/models
```

Test chat completion:

```powershell
$body = @{
  model = "local-model"
  messages = @(@{ role = "user"; content = "Xin chào" })
  temperature = 0.7
  max_tokens = 128
} | ConvertTo-Json -Depth 5

Invoke-RestMethod `
  -Uri http://127.0.0.1:1234/v1/chat/completions `
  -Method Post `
  -ContentType "application/json" `
  -Body $body
```

Nếu `LM_STUDIO_MODEL` để trống, bot tự lấy model thật từ `/v1/models`, nên phần test trên có thể cần thay `local-model` bằng model ID thực tế.

## 9. Mở firewall khi bot không chạy cùng VPS

Nếu bot không chạy cùng máy với LM Studio, bạn phải cho phép port `1234` hoặc port bạn cấu hình. Ví dụ PowerShell Admin:

```powershell
New-NetFirewallRule -DisplayName "LM Studio 1234" -Direction Inbound -Protocol TCP -LocalPort 1234 -Action Allow
```

Nhưng không nên public port này trực tiếp. Nên dùng một trong các cách sau:

- Chạy bot ngay trên cùng VPS và dùng `127.0.0.1`.
- Dùng VPN như Tailscale/WireGuard.
- Dùng reverse proxy có HTTPS và xác thực.
- Giới hạn firewall theo IP nguồn.

## 10. Xử lý lỗi thường gặp

### Bot báo không kết nối được LM Studio

Kiểm tra:

- LM Studio đã load model chưa.
- Đã bấm **Start Server** chưa.
- `LM_STUDIO_BASE_URL` có đúng port không, thường là `http://127.0.0.1:1234/v1`.
- Nếu khác máy, firewall/VPN/reverse proxy đã thông chưa.

### `/status` OK nhưng chat lỗi model

Điền đúng model ID vào `LM_STUDIO_MODEL`, hoặc để trống để bot tự chọn model đầu tiên.

### Telegram không phản hồi

Kiểm tra:

- Token BotFather đúng chưa.
- Bot process còn chạy không.
- VPS có Internet để kết nối Telegram không.
- Không chạy nhiều instance cùng một bot token bằng polling cùng lúc.

### `/weather` hoặc `@wttr` lỗi

Kiểm tra VPS có truy cập được `https://wttr.in` không. Nếu mạng chặn wttr.in, bạn có thể đổi `WTTR_BASE_URL` sang mirror/API tương thích.

### `/add` RSS/YouTube lỗi

Kiểm tra:

- URL RSS/Atom có trả về XML hợp lệ không.
- Kênh YouTube có dùng URL dạng `https://www.youtube.com/@handle` hoặc `https://www.youtube.com/channel/UC...` không.
- VPS có Internet để bot tải feed không.

## Cấu trúc file

```text
bot.py           # Code bot Telegram gọi LM Studio, thời tiết, RSS/YouTube
.env.example     # Mẫu cấu hình
requirements.txt
run_bot.ps1      # Script chạy bot trên Windows
feeds.json       # File runtime tự tạo để lưu feed đã /add, không commit lên git
```
