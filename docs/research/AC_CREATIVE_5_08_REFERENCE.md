# AC5-08.v1 · Vật đổi chỗ so với cái gì?

30/12/2026 · Brain hỗ trợ [#2769](https://github.com/trung-via/ai-commerce/issues/2769#issuecomment-8158863530). Mẫu chuyên gia đã khởi động ở AC5-01. Sau hài Mỹ 07, chọn video ngắn Việt Nam khác 04. Không đính kèm tư liệu.

## Quan sát và phản biện cùng một cảnh

**Câu hỏi chung** — Khi cả khung xê dịch, đâu là thay đổi riêng của người đội mũ xanh nhỏ?

[Dân trí, 22/10/2026](https://dantri.com.vn/du-lich/khoanh-khac-hai-me-con-phuot-ha-giang-gay-sot-hut-2-trieu-luot-xem-20261022102026519.htm) ghi nhận clip được hơn hai triệu lượt xem. Đây là thông tin của báo tại thời điểm đó, không có thứ hạng hay dữ liệu giữ chân. ID bài 20261022102026519, bản phát dọc 404×720, đồng hồ khi chạy 23,381333 s. Không lấy tệp nên không có hash byte. Nguồn Mạnh Trường 20250710071146152 chỉ còn chú thích tại vị trí phát, loại.

Đã xem các mẫu chuyển động trực tiếp ở phần giữa khung dọc, không nghe được âm thanh. Khoảng dưới đây bao trước và sau lúc lấy từng mẫu, không phải PTS chính xác. Chọn IN 10,678 và OUT 13,118 s để phân tích, không xác quyết điểm cắt. Không nội suy qua khoảng trống.

| Đồng hồ (s) | Quan sát |
|---|---|
| Trước 0,081–1,435 và 1,537–2,576 | Hai người ngồi trên bờ thấp, mũ nhỏ bên trái, người lớn cúi. |
| 2,646–4,683 | Vật sáng chạc đôi đi qua phía trước chân. |
| 10,677–11,253 | Mũ lớn che một phần mũ nhỏ. Có phần xe ở mép trái. |
| 11,419–11,915 và 12,044–12,559 | Thấy mặt nhỏ nghiêng sang trái, hai tay thấp. Vật sáng dịch ở đáy hình. |
| 12,643–13,118 | Thấy mặt nhỏ hướng về máy hơn, hai mắt rõ hơn. Người lớn vẫn chống tay gần mặt. |
| Sau 20,269–21,062 và 21,247–21,719 | Cả hai đầu hướng thấp hơn, vật chạc đôi trở lại đáy hình. |

**Đạo diễn và nghiên cứu** — Kỳ vọng hai người cứ ngồi yên. Tiền cảnh chuyển nhiều nên dễ dẫn mắt sai chỗ. Đổi hướng mặt nhỏ giữa hai mẫu cuối tạo một nhịp đáp lại rất nhẹ, từ mỏi mệt sang chú ý là cách đọc có thể có. Bỏ mẫu cuối thì chưa thấy nhịp đáp. Chỉ giữ mẫu cuối lại mất tư thế trước đó. Không suy người quay gọi, chủ thể nhìn ai hay vì sao clip lan truyền.

**Hiện thực và chất lượng** — Góc nhìn chếch xuống, sáng ngoài trời, vệt sáng mạnh trên vật gần máy, bờ chéo sau chân. Mặt nghiêng → hướng gần chính diện hơn → về thấp ở mẫu sau. Vai áo và vành mũ giúp đọc hướng mặt. Mũ lớn và vật ở đáy khác độ sâu, không dùng làm thước. Máy đổi vị trí cũng có thể làm lộ mắt. Vì vậy hạ kết luận từ “chủ động quay lại” xuống “đổi phần mặt nhìn thấy”. Thử cắt khi vật chạc đi ngang sẽ nhấn chuyển động lớn nhưng bỏ mất so sánh nhỏ. Đây là phản biện trên mẫu, chưa dựng phiên bản thay thế. Không gán tiếng động.

## Ứng viên và bàn giao

Chỉ khi cần phân biệt dịch chung và trượt riêng, cho thấy một dấu trên giá đỡ gần cùng mặt phẳng với điểm cần xét, trước, trong và sau động tác. Cố định góc và tỉ lệ. Hiệu tọa độ chỉ khử tịnh tiến chung. Phóng hình, xoay, thị sai và che khuất đều có thể đánh lừa. Với chân dung chỉ cần cảm xúc, bỏ phép đo. Với kẹp và vạch cùng dịch 30 px thì khe không đổi. Nếu mép ngăn đứng yên trong ảnh còn thân tủ sang trái 30 px thì ngăn đã thay đổi vị trí tương đối dù điểm ảnh mép ngăn không dịch.

**Đã thử trên nháp** — Hai cặp A/B cùng câu hỏi trong từng cặp. Trước R2 chọn SceneStudy theo nhu cầu phân biệt trên, có thể từ chối. Giữ lựa chọn, vật, diễn tiến, 4 s và im lặng. A cận vật mất mốc. B sửa khung R3 s1, ghi chú seg1 và QA separation. R2 ghi lý do, R3 giữ mã bài trong giả thuyết. Không đổi schema.

| Thẻ cảnh 24 fps, 9:16 | s1 [0,48) | s2 [48,96) |
|---|---|---|
| Kẹp giấy, bìa và vạch mực | Trượt bìa trái. Kẹp và vạch cùng dịch, khe giữ nguyên. | Đưa về, giữ phía máy và khe. |
| Tình huống mới, xe tủ có chấm đỏ cố định | Xe sang trái, ngăn hé phải so với thân. Cùng thấy mép và chấm. | Dừng xe, khép ngăn tới chấm. |

Prompt trung lập cho cặp hai — Máy đứng ngang mặt bên xe tủ, 50 mm, sáng hắt mềm, nền trơn. Thấy cả chấm trên thân và cạnh ngăn từ đầu. Xe dịch trái, ngăn hé về phải so với chấm. Cắt cùng phía khi khe đã rõ. Xe dừng, ngăn khép. Im lặng. Không chọn Flow, không R3-F.

Q2 thử loại A, s1 ngắn và sai trạng thái nối. Chỉ kiểm hướng dẫn trên spec. Q4 cần kiểm tra lại dấu không nhảy sang ngăn, không lóe sáng, không đổi tiêu cự, không có tiếng trên bản im lặng. Nếu che dấu thì sửa vị trí máy hoặc chỗ đặt dấu trước khi kéo dài cảnh. Nếu thiếu khung giữ chưa biết. Không lấy việc đọc đúng ghi chú làm bằng chứng nhìn thấy khe.

Trên main 961f67ec, thử cục bộ bằng parser và callback cho hai brief giả lập. SHA-256 rút gọn bản A → B → spec B sau đọc lại dict lần lượt là e9136f00cc59 → ad60cfceb2fe → 9f609f9c6582 và 6477cc6f0519 → 66b3e00a03fa → 7710b20b6dad. Đây không phải receipt Windows. [Test consumer](../../tests/test_direct_local_lifecycle.py) test_relative_landmark_delivery dùng fixture đăng ký của owner, đối chiếu R2, gói B, giả thuyết, A04 readiness và dừng tại đầu vào builder. Không gọi A04. Kết quả CI theo PR.

## Áp dụng riêng Q4 trên MX Master 3S có sẵn

Không gán bài 08 cho kịch bản cũ. [direct_relative_track](../../src/ai_commerce/creative/brain_aggregate.py) dùng direct_scene_at_frame kiểm liên kết phản hồi gốc, A04 readiness, manifest E01, SHA-256 video 5148838d6966ffebe3b507f1be94d8050c445d62f23f723c470f892ed97fef5d và qa-s2. Bộ gọi kiểm PTS trước. 336 khung, PTS = 512 × chỉ số, time base 1/12288. s2 [72,216) tức [3,9) s đủ 144 hàng. Một điểm khuất trả None. Không tự nhận dạng bằng hàm này.

Đọc RGB24 gốc 1080×1920, gốc trái trên. Trên y=698 lấy x cuối [355,575) có R>200 và R−B>35 cho vùng màu tay minh họa, trừ x đầu [650,670) có R>190 ở viền cố định (654). Trên y=1234 lấy đầu dải duy nhất G−R>32 dài ít nhất 40 px, trừ đầu bảng R>160 (57). Ngưỡng riêng bản này.

| Khung | Mép màu tay trừ viền (px) | Dải xanh trừ đầu bảng (px) |
|---|---:|---:|
| 72 | −180 | chưa đủ |
| 88 | −97 | 839 |
| 108 | −180 | 775 |
| 144 | −180 | 601 |
| 180 | −180 | 427 |
| 205 | −93 | 253 |
| 215 | −179 | 253 |

Dải xanh đủ rộng từ f83, thiếu 11 quan sát dù đủ PTS. Biên vùng màu tay dao động 95 px. Hai chuỗi giữ nguyên khi cộng cùng độ dời −50…50 px vào từng cặp, 202 phép thử. Từ chối 11 đầu vào sai. Ghép cục bộ #2793–95, #2797–98 không xung đột, direct_review_gaps trả rỗng trên cả hai chuỗi đủ PTS.

**Q5 sửa phép kiểm** — Dùng riêng R>200 nhận nhầm viền sáng f72 thành mép tay. Thêm chênh màu và thu vùng mốc. Đổi ngưỡng R ±10 lệch tối đa 2 px nhưng chuyển hàng lên 4 px lệch tới 23 px ở f192. Trung vị 11 hàng vẫn lệch tới 22 px. Không suy thời khắc chạm từ lát ngang. Kiểm phụ vùng x [530,578), y [680,800), R>235, G>165, ít nhất 12 pixel. G−B>55, 65 hoặc 75 đều bắt dấu vàng f88–96, 124–132, 160–168, 196–204 (tính cả hai đầu). Ngưỡng 90 chỉ còn f160, 105 mất hết. Dấu vàng là ký hiệu đồ họa. Bảng chạy cạnh ảnh chuột tĩnh không chứng minh thao tác tay, tiếp xúc vật lý hay bánh xe quay thật. Không sửa video.

### Đối chứng mở rộng vùng đo, thay kết luận về thời điểm

**Thất bại** — Ba ngưỡng cùng ra 36 khung vì đều nhìn vào một cửa quá thấp. Kiểm trực tiếp f76/77, 84, 96/97 và 192 cho thấy dấu vàng xuất hiện phía trên cửa. Do đó f88 là lúc lọt vào vùng đo cũ, không phải khởi đầu. Đồng thuận giữa các ngưỡng không loại được sai số chung do chọn vùng.

**Sửa và đo lại** — Giữ x [530,578), mở y [550,850). Cùng tiêu chí màu và diện tích, cả ba ngưỡng 55/65/75 đều thấy 80 khung, thêm 44. Bốn khoảng nửa mở [77,97), [113,133), [149,169), [185,205) tại 24 fps, tương ứng 3,208–4,042 / 4,708–5,542 / 6,208–7,042 / 7,708–8,542 s. Vùng cũ báo trễ 11 khung (458 ms) mỗi lần. Kiểm trục y bằng direct_relative_track, lấy phần nguyên trung vị y dấu vàng trừ y đầu R>220 tại x=565 trong [550,600), mốc y=579 cố định. Ngưỡng 65 cho thay đổi 64, 65, 64, 64 px từ đầu tới cuối từng đoạn. Giữ 64 khung còn lại chưa có tọa độ. Không nối hai đoạn qua khoảng vắng.

**Đổi kích thước** — Giải mã cùng tệp ở 360×640 với FFmpeg area, bilinear, lanczos. Dùng x [177,193), y [183,284), tối thiểu 2 pixel. Ngưỡng 55 và 65 khớp phân loại gốc trên 144/144 khung ở cả ba cách. Ngưỡng 75 với bilinear bỏ f114 và f123. Hai cách kia vẫn đủ. Đây là kiểm tính ổn định của bộ đo. Chưa thử trên mắt người. Nếu điểm vào lệch, kiểm cả chiều quét và biên của vật qua suốt động tác trước khi đề nghị dời điểm cắt.

**Giới hạn** — Chưa có bản dựng hai brief, đánh giá độc lập hay Q6. Đề nghị người chấm độc lập xem ẩn nhãn ở cùng kích thước, trả lời vật nào đổi chỗ so với mốc nào và chỉ khung đầu đủ căn cứ, cho phép trả lời chưa rõ. Giữ ứng viên ngoài hướng dẫn phát hành đến khi có bằng chứng. Tiếp theo ưu tiên quảng cáo quốc tế khác Cog.
