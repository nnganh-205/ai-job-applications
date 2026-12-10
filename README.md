# Ứng dụng mô hình ngôn ngữ lớn trong hệ thống biên tập và đối chiếu CV với yêu cầu tuyển dụng

Dự án khóa luận tốt nghiệp của **Nguyễn Ngọc Anh**. Ứng dụng web giúp người dùng tạo và biên tập CV từ dữ kiện cá nhân, sau đó đối chiếu CV với một mô tả công việc (JD) để xem yêu cầu nào đã có bằng chứng và thông tin nào cần bổ sung.

## Hệ thống làm được gì?

| Chức năng | Người dùng có thể làm gì? |
| --- | --- |
| **Nhập và quản lý dữ kiện CV** | Tải CV PDF hoặc DOCX, điền biểu mẫu hoặc cung cấp thông tin qua hội thoại. Kiểm tra bản nháp trích xuất trước khi lưu. |
| **Tạo và biên tập CV bằng AI** | Chọn mẫu, yêu cầu viết hoặc chỉnh từng câu mô tả kinh nghiệm và dự án. Xem dữ kiện nguồn, duyệt gợi ý, lưu phiên bản và xuất PDF. |
| **Phân tích JD và đối chiếu CV** | Xem kỹ năng bắt buộc, tiêu chí ưu tiên, yêu cầu kinh nghiệm và học vấn. Đọc điểm tổng hợp, căn cứ trong CV và các mục chưa đủ bằng chứng. |
| **Luyện phỏng vấn** | Chọn CV và JD cho phiên luyện tập, trả lời câu hỏi, nhận nhận xét theo lượt và xem tổng kết cuối phiên. |
| **Theo dõi ứng tuyển** | Lưu cơ hội quan tâm và cập nhật trạng thái ứng tuyển trong không gian cá nhân. |
| **Hỏi đáp về lao động** | Đặt câu hỏi cho trợ lý AI. Với câu hỏi thuộc phạm vi kho tài liệu, trợ lý truy xuất đoạn liên quan và hiển thị nguồn khi có. |
| **Quản trị hệ thống** | Quản lý tài khoản, tài liệu tra cứu và mẫu CV. Theo dõi tác vụ AI, lỗi và nhật ký quản trị. |

## Hai luồng AI chính

**Biên tập CV.** Qwen3-8B đã fine-tune nhận câu cần biên tập và các dữ kiện có mã tham chiếu. Backend kiểm tra cấu trúc phản hồi, mã dữ kiện và chuỗi số theo quy tắc của tác vụ. Người dùng quyết định có áp dụng câu đề xuất vào CV hay không.

**Đối chiếu CV với JD.** Mô hình ngôn ngữ lớn hỗ trợ tách yêu cầu từ JD. Bộ đối chiếu kiểm tra từng yêu cầu với dữ kiện CV bằng quy tắc và tổng hợp điểm từ bảy nhóm tiêu chí có trọng số. Các nhóm có yêu cầu hợp lệ được chuẩn hóa lại trọng số. Khi xác định được yêu cầu cốt lõi, hệ thống có thể áp trần điểm theo mức đáp ứng của nhóm đó. Điểm dùng làm tham chiếu để rà soát CV.

## Công nghệ và cấu trúc mã nguồn

| Thành phần | Công nghệ và vai trò |
| --- | --- |
| [frontend/](frontend/) | React, Vite và JavaScript cho giao diện người dùng và quản trị. |
| [backend/](backend/) | FastAPI và Pydantic cho API và kiểm tra dữ liệu. PostgreSQL lưu dữ liệu ứng dụng. |
| [ai/](ai/) | LangGraph điều phối luồng AI. Ollama phục vụ mô hình. Thư mục này chứa các tác vụ AI, kho truy xuất và mã chuẩn bị dữ liệu, fine-tune. |
| [checkpoint/](checkpoint/) | Bộ kiểm thử, script đánh giá và tài nguyên hỗ trợ triển khai. |

Cấu hình triển khai của đề tài dùng **Qwen3-30B-A3B** cho các tác vụ như phân tích JD, trợ lý và luyện phỏng vấn. **Qwen3-8B đã fine-tune** phụ trách viết và biên tập câu CV. Địa chỉ máy chủ Ollama và tên mô hình được khai báo qua biến môi trường trong [`.env.example`](.env.example).
