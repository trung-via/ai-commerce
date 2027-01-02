# AC5-09.v1 · Kịp nhận ra bối cảnh trước động tác không?

30/12/2026 · Brain hỗ trợ [ACK của Mark D](https://github.com/trung-via/ai-commerce/issues/2769#issuecomment-8158863530). Sau [video ngắn Việt Nam 08](https://github.com/trung-via/ai-commerce/issues/2769#issuecomment-8206489709), trở lại quảng cáo quốc tế. Mẫu chuyên gia đã dùng ở 01. Không lặp Cog hay trích xuất tư liệu.

## Quan sát · Cùng một câu hỏi cho cả năm phương pháp

**Nếu chỉ nhìn hình, khi nào ta nhận ra nhân vật sắp làm gì, và còn bao lâu trước khi tay chuyển động mạnh?**

Cadbury Dairy Milk, Gorilla, Anh, 2007–08. [History of Advertising Trust, HAT59/32/1/01, alt 313242](https://www.hatads.org.uk/catalogue/record/73e95158-1aa8-4574-82b0-93daff57f4ea) ghi British Arrows Thinkbox Gold 2008. [D&AD](https://www.dandad.org/insights/awards/cadbury-gorilla-case-study-insights) ghi Black và Yellow Pencil 2008. Giải của quảng cáo, không phải chứng cứ hiệu quả riêng nhịp này.

**Nghiên cứu.** Phát bản HAT 640×480, đồng hồ 91,049292 s (catalogue ghi 90 s). Phần nghiên cứu tắt tiếng, không nghe hay phân tích nhịp âm thanh. Không có hash tệp. Xem mẫu khi chạy 50,189–61,079 s và 68,959–73,576 s, rồi kiểm ảnh dừng tại các mốc dưới. Không tuyên bố xem từng khung. Số giây là vị trí trình phát, không phải PTS đã giải mã.

| Mốc | Điều thực thấy |
|---|---|
| Trước, 50,170 | Mặt chiếm phần lớn ảnh, bên phải có thiết bị mờ. |
| IN 55,001 | Đầu nghiêng lên, vai và loa rõ hơn, chưa thấy trọn bộ dụng cụ. |
| 56,488 | Bắt đầu thấy một phần kim loại ở góc dưới phải. Chưa dùng nó làm mốc nhận diện chắc chắn. |
| 57,603 | Thấy đĩa kim loại và một phần thân trống bên phải. Đầu đã hướng về trước. |
| 58,346 / 58,718 / 58,903 | Nhiều vành trống ở đáy khung, tay còn thấp. |
| 59,089 / 59,275 / 59,461 | Cánh tay nhòe trên nền thân, đầu hạ, rồi tay trở xuống. |
| OUT 59,647 | Đã đổi sang cận mặt và vai. Sau đó 59,832 và các mẫu quanh 60 s vẫn là cận. Khung rộng có dùi và bộ trống trở lại ở mẫu 71,131–73,049. |

**Đạo diễn.** Cận mặt khiến ta chờ một thay đổi biểu cảm. Cử chỉ ngẩng đầu có thể được đọc là chuẩn bị, nhưng chưa cho biết chuẩn bị việc gì. Khung rộng trả lời một phần trước khi tay tăng tốc. Cảm giác tò mò có thể chuyển thành chờ đợi rồi bật cười vì độ nghiêm túc. Đây là giả thuyết. Nếu mở từ đầu, câu hỏi về vai trò biến mất. Nếu chỉ mở đúng khi tay vung, người xem phải giải mã đồ vật và cử động cùng lúc.

**Hiện thực.** Nền tím, đường ngang sáng, thiết bị cố định phía sau bên phải. Hắt sáng ở trán và mõm giúp tách mặt khỏi lông tối. Cỡ mặt nhỏ dần, vành trống đi vào từ dưới. Không suy tiêu cự hay phân biệt zoom với lùi máy. Trạng thái tay thấp → chuyển động mạnh ở khung rộng → cận mặt tiếp tục chuyển động. Cận sau mất điểm tiếp xúc. Không suy đúng khung chạm hay đồng bộ tiếng.

**Phản biện.** Nếu chọn 57,603 làm mốc đủ hiểu, khoảng tới mẫu tay nhòe là 1,486 s. Nếu đòi nhiều vành cùng hiện ở 58,346 thì còn 0,743 s. Chênh lệch xuất phát từ tiêu chí nhận diện. Hai khoảng này chỉ là khoảng giữa mẫu, không chứng minh thời gian người xem cần. Cử động mạnh xuất hiện trong khoảng lấy mẫu 58,903–59,089, cận mới trong 59,461–59,647. Thử bỏ các mẫu trước 59,089 chỉ còn động tác đã bắt đầu. Bỏ phần cận sau vẫn nhận ra dụng cụ. Đây là phép bỏ mẫu, chưa dựng lại. Kết luận sửa từ “chờ lâu” thành “để chi tiết quyết định hiện liên tục ngay trước hành động nếu cần hiểu trước”.

## Ứng viên · Đưa vào nháp gốc

Chỉ chọn khi hiểu bối cảnh trước động tác là mục tiêu. Nếu điểm gây cười chính là hiểu nhầm đến sau hành động, giữ kín có thể tốt hơn. Không ép cảnh chỉ giới thiệu chất liệu phải có mốc. Khi lựa chọn không phù hợp, SceneStudy.select nhận fit_reason=None.

**Bàn giao.** Hai cặp cùng 4 s, 24 fps, 9:16, ánh hắt mềm, máy lùi dọc trục rồi dừng, im lặng hoàn toàn. Giữ đồ vật, hành động f36, hướng nhìn và điểm cắt f48. A lộ tỉ lệ đồng thời động tác. B sửa R3 s1, ghi chú seg1 và câu hỏi QA lead. B thử lộ từ f28, đối chứng sát biên từ f29. Tám khung là ngân sách thử của hai nháp, không lấy từ quảng cáo, chưa xác minh bằng người xem.

| Brief và vật liệu | s1 [0,48) | s2 [48,96) |
|---|---|---|
| Chổi đang quét gì? Chổi, cát, khay gỗ, hai sỏi | Cận đầu chổi. Lùi tới khi thấy ngón giữ mép khay, sau đó kéo nét cong. | Nhấc chổi. Giữ rãnh giữa hai sỏi và khay rộng bằng bàn tay. |
| Đèn soi đường cho ai? Đèn bàn, tàu đồ chơi, ray, bút chì | Vệt sáng hẹp. Thấy ray và bút chì trước khi tàu lăn. | Tàu dừng cạnh bút, ngắn hơn bút. Giữ phía và kích thước. |

Prompt trung lập cho khay — Hình dọc, nền bàn tối, ánh ngang dịu. Từ đầu lông chổi trên cát, lùi máy cho thấy hai ngón giữ mép khay cùng mặt cát. Dừng để đọc kích thước. Chổi kéo đúng một đường rồi nhấc. Cát dồn ở mép nét và giữ vệt, sỏi đứng yên. Không thoại, chữ hay âm thanh. Không chọn Flow, không R3-F.

Q2 loại mốc đến trễ, mất trạng thái nối hoặc đổi độ dài s1. Q4 trên bản dựng mới phải kiểm cả vùng bị che, mốc thật sự rõ ở kích thước đích, thời điểm chổi bắt đầu kéo hoặc tàu lăn, cả lỗi có tiếng. Nếu ngón che hết mép thì đổi chỗ giữ. Nếu mốc đọc trễ thì kết thúc lùi máy sớm hơn, giữ động tác và tổng thời lượng. Nếu đổi hướng cắt làm gãy nét thì khớp vị trí sỏi trước khi sửa tốc độ.

## Đã thử · Từ lựa chọn tới consumer

Main 961f67ec, [mã A03](../../src/ai_commerce/creative/brain_aggregate.py), [test_setup_lead_in](../../tests/test_direct_local_lifecycle.py). Trước R2 chọn theo brief. R2 giữ phương án từ chi tiết ra toàn cảnh, ghi lý do. R3 gắn AC5-09.v1 trong giả thuyết. Q2 nhận đúng spec qua callback đã khóa, đối chiếu khoảng liên tục ngay trước f36. Test owner yêu cầu A04 readiness đọc lại gói, R2 và giả thuyết đúng. Hai ca f28 dừng ở đầu vào builder, hai ca f29 phải trả DIRECT_SCRIPT_REVISE trước tạo thư mục cảnh. Không gọi A04. Bằng chứng thực thi Windows theo PR, không suy từ test viết sẵn.

SHA-256 rút gọn từ parser cục bộ với brief giả lập. Chỉ kiểm đọc lại dict và callback, khác receipt owner.

| Brief | A | B f28 → spec | B f29 → spec |
|---|---|---|---|
| Khay | f8b886ac9388 | 0089b4e3b0b3 → 4afe223bfab7 | 1cba46b23d05 → 5e82e4d5a16f |
| Tàu | 843069badaba | a0a6ea27dcbf → 679530ccaca0 | d2f77783d3e8 → c2b8b55e5d59 |

A thiếu nhịp chờ. B f28 trả ghi chú, f29 yêu cầu sửa. lead_in_bounds tính cận dưới và trên của số khung liên tục liền trước mọi thời điểm bắt đầu khả dĩ trong đoạn đóng. Mất mốc ngắt chuỗi. Khung chưa biết có thể nối chuỗi ở cận trên. Không tính khung hành động hoặc mượn cảnh trước. Đối chiếu mọi khả năng điền khung thiếu và thời điểm ở 81.192 cấu hình độ dài 1–7. Cũng thử trên bản ghép cục bộ #2793–95, #2797–99 sau xử lý trùng vị trí chèn test #2795. Không coi phép ghép là merge.

## Đã áp dụng riêng · MX Master 3S có trước

Q4 đọc trực tiếp phản hồi gốc, readiness A04, manifest E01 và video SHA-256 5148838d6966ffebe3b507f1be94d8050c445d62f23f723c470f892ed97fef5d. Không gán bài 09 cho bản cũ. direct_lead_in kiểm scene và QA qua direct_scene_at_frame. Bộ gọi xác nhận 336 PTS bằng 512 lần chỉ số tại 1/12288 s mỗi tick. qa-s2 [72,216) tức [3,9) s. Thử từ chối 11 đầu vào sai.

**Câu hỏi đo được** — Có bao nhiêu khung liên tiếp gần tư thế đầu ngay trước khi dấu vàng bật? Dùng bốn mốc từ 08, kiểm lại bằng RGB24 gốc. Vùng x [530,578), y [550,850), ít nhất 12 pixel R>235, G>165, G−B>65. Dấu xuất hiện f77,113,149,185 tức 3,208 / 4,708 / 6,208 / 7,708 s. Dấu là ký hiệu minh họa.

**Thất bại và sửa phép đo** — Ở x=565, y [500,880), chỉ cần một pixel R>180 và R−B>45 đã ngắt nhịp ba vì f148 có hai pixel. Tăng lên năm pixel cho 5/16/16/16 khung dưới ngưỡng trước dấu. Nhưng cách đó tính cả lúc tay đang trở lại. Thêm điều kiện vùng tay x [340,525), y [550,800) có sai khác tuyệt đối trung bình RGB so với f72 dưới 8 mức. Kết quả 5/7/7/7 khung (208/292/292/292 ms). Ngưỡng 7 và 9 cho cùng kết quả, 6 cho 0/0/0/0 và 10 cho 5/8/8/8. Đây là xấp xỉ tư thế trên một bản vẽ, không đo đứng yên. Cột màu cũng giao dấu vàng, không dùng nó làm xác nhận độc lập về chạm. Ảnh chuột tĩnh và bảng chạy không chứng minh ngón tay hay bánh xe thật.

**Q5 kiểm bỏ mẫu** — Thử câu hỏi riêng có đủ sáu khung gần tư thế đầu hay không. Chỉ đọc một trong sáu pha cách đều, 24/144 khung mỗi pha. Từ mẫu âm gần nhất đến mẫu dương đầu mỗi cụm, giữ khoảng khả dĩ và khung chưa đo là None. 23/24 phán đoán chưa rõ, một đủ căn cứ trả lời không. Chỉ xác định chính xác lúc bật vẫn còn 18/24 chưa rõ. Quét tiến trong khoảng đến khi thấy dấu, rồi lùi ngay trước đó đến khi cận quyết định được. Cần thêm 23, 22, 21, 20, 19, 20 khung khác nhau theo pha. Khớp phân loại đủ khung cả 24 lần, nhịp đầu thiếu và ba nhịp sau đủ. Đây là che dữ liệu trên cùng tệp, không phải 24 video độc lập. Bước 18 mất 6/72 lần xuất hiện qua các pha do hai nhịp nhập lại. Không dùng cách thưa để đảm bảo đã tìm đủ sự kiện. Không sửa bản gốc.

**Chưa có bằng chứng hiệu quả** — Chưa dựng hai brief, chưa đủ đánh giá độc lập, chưa có Q6. Khi có bản dựng được phép, người chấm ẩn nhãn cần chỉ ra khung đầu nhận ra tỉ lệ và khung bắt đầu động tác, được trả lời chưa rõ. So cả lỗi lộ sớm và hiểu muộn, giữ ngoại lệ bất ngờ. Không phát hành vào hướng dẫn. Tiếp theo ưu tiên phim Việt Nam khác bài 02 và 06.
