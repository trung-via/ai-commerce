# Scene Dub • Phim ngắn lồng tiếng bán hàng

Nhánh thử nghiệm AI Commerce. Câu hỏi biên tập là người xem có bật cười khi nhận ra cả đội đang huy động công nghệ liên chiều để tìm món đồ ngay trên người chỉ huy hay không. Giả thuyết chưa đo. Chọn cú lật bằng vị trí món đồ vì hình tự trả lời câu hỏi. Loại kết chỉ cắm thẻ mua hàng vì ngắt mạch chuyện.

## Quy trình đề xuất

1. Từ thư viện Torrent TV lấy định danh chính xác của tệp trên TorrServer Windows/NAS, chỉ nhập nguồn được phép cắt, lồng tiếng và dùng thương mại. Adapter dự kiến đọc theo khoảng nếu có hỗ trợ, nếu không thì lưu tệp cục bộ được phép. Ghi nguồn, phạm vi sử dụng, độ dài và dấu vân tay tệp, tránh tải lại. Không kích hoạt PLAY, đổi TV hoặc đưa URL nội bộ vào bài đăng. Tách quyền đối với hình, âm thanh, giọng và sản phẩm.
2. Xem bản phân tích cảnh trước khi dựng. Ghi timecode, hướng nhìn, miệng đang mở, cử chỉ, vật thể, khoảng im và phản ứng. Chọn một cảnh hoặc xâu nhiều cảnh bằng quan hệ nguyên nhân và phản ứng. Không bịa hành động thiếu trong nguồn. Viết ba hướng thoại trên cùng hình. Chọn SKU có tác dụng giải thích cảnh trước. Nếu không có SKU hợp lý, đổi cảnh hoặc bỏ tuyến bán hàng cho đoạn đó.
3. Chốt và đọc lại A03 R2/R3, khớp scene_id và thời lượng với A04 trước khi cắt. demo.json là ví dụ hư cấu, không phải quyết định A03 thật. 0–3s chỉ huy nhìn cổng sáng. 3–6s kỹ thuật viên giấu điện thoại. 6–8s chỉ huy hỏi rồi chờ 0,9s. 8–10s cận móc khóa ở thắt lưng, tiếng bíp dự kiến trước lời đáp. Cần quay riêng cảnh cuối nếu nguồn thiếu. Không chạy quảng cáo có tuyên bố tính năng chưa kiểm chứng.
4. Xuất từng câu cho bộ tạo VieNeu cục bộ với voice_id được phép, giữ một giọng cho mỗi vai. Cast demo là tên giả. Adapter tiếp theo phải ghép biên nhận với đúng văn bản, giọng, phiên bản và WAV, tránh dùng lại cue cũ khi sửa thoại. Hiện dùng thư mục WAV mới riêng mỗi bản, kiểm tra thủ công. Lời dài thì rút câu hoặc chỉnh nhịp dựng. Giữ khoảng ngừng và chừa chỗ cho phản ứng. Tắt âm gốc, chỉ thêm hiệu ứng được phép ở bước phối âm sau.
5. Dùng preview_kwargs.json cho run_direct_local_lifecycle trong src/ai_commerce/production_orchestration/direct_local_lifecycle.py với owner, a10_request_sha256 và grants thật tương ứng. Đây là đầu vào đề xuất cho imported_preview, chưa chạy qua consumer. Giữ nguồn gốc nhập lại. Không tính là sản xuất mới. Kiểm tra bản dựng trên điện thoại, từng câu khớp người nói, khung không che mắt, chữ không lộ cú chốt sớm. Bản thử giữ toàn khung và thêm viền, chưa tự bám nhân vật.
6. Sau khi đạt đánh giá sáng tạo, nối bản được phép phát hành với distribution hiện hữu. Đối chiếu SKU, link affiliate và thông tin thương mại, lưu mã bài. Nếu trạng thái đăng chưa rõ thì đối soát trước khi thử lại. Công cụ này không đăng bài.

## Chạy bản thử trong thư mục này

Python 3.11+, FFmpeg với libx264 và ffprobe. Chỉ dùng tệp cục bộ đáng tin cậy. Đặt dữ liệu riêng ngoài Git. Chạy python scene_dub.py demo.json để xem danh sách cắt và lời thoại, chưa cần video. Với bản thật, sao chép JSON sang thư mục riêng, thay nguồn và cast. Mốc in_ms nằm trên nguồn, from_ms và to_ms tính từ đầu từng cảnh. Dùng thời lượng tròn khung ở 24 fps, ví dụ bội 125 ms. Phiên bản này giới hạn 180 giây và tuần tự từng câu.

    python scene_dub.py PATH/brief.json --prepare PATH/wav PATH/new-output
    python -m unittest -v

Mỗi cue_001.wav, cue_002.wav… là PCM16 mono 48 kHz. Thư mục đầu ra phải mới. Chỉ dùng kết quả khi có preview_kwargs.json. Thử nghiệm tạo riêng từng MP4 tắt âm, WAV và SRT. Chưa tạo bản đăng hoàn chỉnh. Kiểm thử dùng màu trơn và mẫu PCM nhân tạo, không thể chứng minh độ hài hoặc chất giọng.

## Bài học phối hợp 5 kỹ năng

Mỗi mẫu dùng cùng mã nguồn, timecode, một đoạn phản ứng và ba bản thoại. Vòng đầu đề xuất 12 đoạn từ nguồn được phép, chia đều hiểu lầm, đảo vai, nghiêm trọng hóa chuyện nhỏ, gợi lại chi tiết cũ. Tách thêm 4 đoạn chưa dùng để kiểm tra khả năng áp dụng.

| Kỹ năng | Dữ liệu phải giao trên từng đoạn |
|---|---|
| Research Evidence | Ghi khoảnh khắc tạo kỳ vọng, điểm phá kỳ vọng và bằng chứng nhìn thấy. Tách quan sát khỏi suy đoán. |
| Director | Viết A chốt bằng lời, B chốt bằng hình, C bỏ sản phẩm làm đối chứng. Không sao chép lời gốc. |
| Realism | Đánh dấu cửa sổ thoại, hướng mắt và miệng, giọng và nhịp ngắt. Nghe WAV thật trước khi kết luận. |
| Quality | Trộn thứ tự, giấu tên phương án. Hỏi người xem họ cười ở đâu, đoán ra lúc nào và món đồ xuất hiện có gượng không. |
| Production Handoff | Đưa phương án thắng vào cảnh A03 tương ứng, ghi cue, cỡ cảnh, lý do chọn, cách quay SKU và lỗi phải tránh. |

Bài tập mẫu B thay câu cuối bằng tiếng bíp, chỉ huy cúi nhìn, kỹ thuật viên lặng lẽ lùi khỏi khung. Chỉ dùng B nếu có phản ứng phù hợp. C giữ nguyên phần hỏi, đáp “Sếp đang đeo đấy ạ” và cắt sang mặt chỉ huy. So sánh độ hài với C rồi mới cân nhắc bản thương mại. Thử thay móc khóa bằng một SKU bất kỳ. Nếu không mất nghĩa, viết lại liên kết sản phẩm.

Lưu từng bài theo nguồn → giả thuyết → biến thể → nhận xét → sửa → cảnh A03 đã áp dụng → kết quả trên đoạn mới. Chỉ ghi nhận hiệu quả sau khi xem và nghe thật. Sau phát hành, tách tỷ lệ xem hết, rơi ở giây lộ sản phẩm, bấm link và đơn hàng. Không suy ra nguyên nhân từ lượt xem đơn lẻ. Đây là quy trình rèn kỹ năng, chưa thay đổi lịch học hay trọng số mô hình.
