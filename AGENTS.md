# Quy tắc làm việc trong KLTN

1. **Kiểm thử.** Không tạo tệp kiểm thử trong dự án. Khi cần kiểm thử, chạy ngầm qua terminal bằng lệnh trực tiếp, mã truyền qua stdin hoặc bộ kiểm thử có sẵn. Không tạo tệp mới, kể cả script kiểm thử tạm, báo cáo và cache phát sinh từ lần chạy.
2. **Đặt tên.** Dùng tiếng Việt không dấu, ngắn gọn và dễ hiểu cho tên biến, hàm, lớp, tên cấu hình cổng và đường dẫn API mới do dự án tự định nghĩa. Ví dụ `ho_so`, `lay_ho_so`, `cong_api` và `/api/ho-so`. Theo quy ước viết tên của ngôn ngữ đang dùng. Giữ nguyên tên bắt buộc của thư viện, giao thức và các hợp đồng API hiện có, trừ khi được yêu cầu đổi.
3. **System prompt.** Viết system prompt bằng tiếng Việt có dấu. Nêu rõ nhiệm vụ, quy tắc và định dạng đầu ra. Giữ nguyên tên trường JSON, từ khóa và giá trị bắt buộc theo schema.
