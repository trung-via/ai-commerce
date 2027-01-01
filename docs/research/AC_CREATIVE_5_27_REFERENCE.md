# AC5-27.v1 · Vật đã đi rồi, ai vẫn diễn tiếp?

Hài quốc tế · 01/01/2027 ICT · hỗ trợ [#2769](https://github.com/trung-via/ai-commerce/issues/2769#issuecomment-8158863530) sau [bài 26](AC_CREATIVE_5_26_REFERENCE.md). Bài khởi động riêng đã có ở lượt đầu. Không đính kèm tư liệu. Trạng thái ứng viên, đã thử trên fixture. Chưa có đánh giá độc lập, phát hành hay kết quả người xem.

## Một bản xem và một câu hỏi cho cả năm vai

[Kid Auto Races at Venice (1914).webm](https://commons.wikimedia.org/wiki/File:Kid_Auto_Races_at_Venice_(1914).webm), Hoa Kỳ, phim hài 1914. [National Film Registry](https://www.loc.gov/programs/national-film-preservation-board/film-registry/complete-national-film-registry-listing) ghi danh phim năm 2020. Đây là căn cứ chọn tác phẩm. Không gắn nhãn xu hướng hay giải cho cảnh. ID phiên bản quan sát là [tệp gốc f/f2](https://upload.wikimedia.org/wikipedia/commons/f/f2/Kid_Auto_Races_at_Venice_%281914%29.webm), 480 × 360, trình phát báo 378,56 s. Không có hash byte tại máy xem.

Xem hình trực tiếp một lượt phát, lấy mẫu theo đồng hồ video trước mỗi lần đọc, có độ trễ. Không nghe được audio qua giao diện. Không kết luận bản này không có nhạc. Mốc là mẫu quan sát, không phải EDL hay mốc cắt chính xác.

| Mốc | Những gì nhìn thấy |
| --- | --- |
| Trước 02:16.01–16.18 | Ở khúc cong, người đội mũ quay lưng ở giữa đường. |
| 02:22.17, 02:26.25–28.06 | Góc dọc đường cho thấy máy trên chân và khán giả bên phải. Tiền cảnh trống rồi người cầm gậy từ phải tiến vào, dừng, bước về giữa. |
| 02:37.80–39.04 | Còn thấy chân máy phía sau. Người ở trái bước lên, tay bên hông. |
| IN 02:47.23 | Đã đổi về góc khúc cong. Xe nhòe ở mép phải, người bên trái đứng chống gậy. |
| 02:47.41, .56, .70, .85 | Xe đã khuất ở các mẫu này. Đường sáng trống ở giữa, người bên trái xoay đầu về phía máy. |
| OUT 02:47.99 | Thân bắt đầu hướng về trước, tay đổi tư thế. |
| Sau 02:48.10–48.29 | Người bước tới ở phần trái. Dừng phát 02:48.47. |

**Đạo diễn.** Đường cong và đám đông hứa hẹn một cuộc đua. Cái trái khoáy là ngay khi xe thôi chiếm mắt, người ngoài cuộc vẫn có việc để diễn. Phần thưởng nhỏ nằm ở việc đổi người được nhìn. Thử chuyển sự chú ý từ chờ tốc độ sang nhận ra dáng điệu tự tin. Đây là giả thuyết cảm xúc. Không cần tái tạo nhân vật hay hoàn cảnh đua.

**Nghiên cứu.** Tại 02:26 người đi vào một khoảng trống có sẵn. Ở 02:47 một chuyển động mạnh vừa rút khỏi khung. Cả hai đều có người tiến lại, chỉ mẫu sau có xe rời ngay trước đó. Góc máy và cỡ người khác nhau nên đối chứng này chưa cô lập tác dụng. Không suy diễn khoảng trống giữa các cụm mẫu, kể cả lúc đổi góc. Có thể chính bước đi, chứ không phải việc xe rời, thu hút mắt.

**Hiện thực.** Ở đoạn chính, lề và hàng người gần như cố định. Áo sẫm tách khỏi nền đường sáng ngoài trời. Xe lướt mép phải, gậy còn là điểm tựa, đầu rồi thân đổi hướng. Giữ cùng mặt nền để khán giả phân biệt xoay người với lia máy. Không xác định ống kính, nguồn âm hay chính xác điểm nhìn. Thử nghiệm mới dùng ánh sáng xiên để tách tay và mặt bàn. Giữ bóng tiếp xúc, trục và kích thước qua nối cảnh.

**Phản biện.** Cắt ở lúc xe mất sẽ bỏ mất thay đổi tư thế. Giữ một ảnh sau khi xe đi vẫn cho khoảng trống nhưng thiếu hành vi. Vì vậy bỏ đề xuất chỉ kiểm số giây giữ hình. Giữ hành động và trạng thái sau trong R3, kiểm tiếp ở bản thật. Không cộng các mẩu rời. Khi sự chậm trễ là thông tin quan trọng, đo riêng độ trễ. Phép đo dưới đây chỉ đếm đoạn bắt đầu ngay tại lúc vật khuất. Cảnh cố ý chờ lâu hoặc đang cần chứng minh tiếp xúc tay phải chọn cách kiểm khác.

## Bàn giao hai bản thử mới, im lặng, không Flow

Trước R2 chỉ chọn khi câu hỏi cần người hoặc vật còn lại làm một việc vô ích sau khi cơ hội đã qua. Nếu không khớp, dùng SceneStudy.select với fit_reason=None. A và B giữ câu hỏi, brief, nguồn, khung, độ dài và im lặng. A giữ tư thế chờ. B đổi lý do chọn ở R2, giả thuyết, hành động, kết quả, delivery_notes và tiêu chí exit tại s2. Mốc dưới đây là kế hoạch 24 fps, không phải video đã dựng.

| Shot | Tiệm bánh | Bàn bóng giấy |
| --- | --- | --- |
| s1 [0,2) f0–47 | Khay trống, ngón trỏ chờ. Tay khác nhấc chuông khỏi bàn, để trống vị trí ngay dưới ngón. | Khung thành và thủ môn giấy đứng thẳng. Bóng lăn ra ngoài mép phải. |
| s2 [2,2.75) f48–65 | Ngón vẫn nhấn xuống chỗ trống, dừng sát mặt bàn. | Tay kéo cần, thủ môn mới đổ sang trái. |
| Vật liệu và lỗi cần sửa | Chuông rời, khay, mặt bàn và hai tay phân vai. Nếu tay nhấc che ngón, đổi đường nhấc sang ngang. | Bóng, bàn, khung giấy, khớp xoay, cần và một tay. Nếu hình đổ trước khi kéo, chỉnh điểm nối và kiểm lực kéo. |

Chỉ dẫn trung lập cho cả hai bản B. Khung vừa cố định, góc nhìn tương đương 50 mm, sáng xiên. Cho vật ra hẳn ở mép, duy trì chủ thể ở vị trí cũ, để cử động thừa diễn ra trong phần trống. Nối thẳng, không chữ, không thoại, không tiếng nhấn. Kiểm âm thanh bất ngờ ở mốc vật đi. Không dùng âm báo để bù cho tay sai. R3-F không áp dụng. 18 khung là lựa chọn của hai bản thử.

## Bằng chứng consumer

[Creative](../../src/ai_commerce/creative/brain_aggregate.py) · [test_after_exit và test_direct_exit_runs](../../tests/test_a03_brain_acceptance.py) · [direct lifecycle](../../src/ai_commerce/production_orchestration/direct_local_lifecycle.py) · [A04 reader](../../src/ai_commerce/media/generation.py).

1. Chốt lời chỉ dẫn từ brief trước khi so bản. SceneStudy.preflight so hai draft cùng task. Dùng after_exit trên callback đó, rồi with_q2 với report do người phản biện lập cho đúng package. Truyền callback vào run_direct_local_lifecycle. Đừng lấy lại đáp án mong đợi từ chính bản cần kiểm. Chỉ mẫu hai nhịp cuối im lặng, mỗi nhịp một dòng chỉ dẫn chính xác. Không tự động bật cho mọi brief.
2. preflight chung vẫn nhận ghi chú ở cả các ca sai nhịp. Lần đầu thử còn lọt hai ca vật dừng giữa đường dù trạng thái cuối nói đã ra. Đã ràng buộc cả action s1 với departure. Lỗi khác khi tạo fixture ban đầu là S0 và S1 trùng hệt bị model từ chối. Đã tách trạng thái chờ khỏi mốc bắt đầu.
3. Cục bộ dùng request tổng hợp và thư mục tạm riêng mỗi bản. Parse R2/R3, ghi sidecar, mở lại bằng inspect_a03_direct_production_package, so hash gói, a04_invoked=False. Tiền tố SHA-256 theo thứ tự R2 / R3 / package.

| Brief | A | B |
| --- | --- | --- |
| Tiệm bánh | b187a2fe7ae0 / c0930c610f8b / 77a55e9c678e | e50b49f62391 / cd0557e5c6a7 / 3382c2f1924f |
| Bóng giấy | 6a212e067c42 / e3f01a4c4a92 / fed546a4a02e | d0cedb833760 / 919c335602f4 / 6e7f535b57d0 |

4. Dùng hàm lifecycle trích từ main fc1f706c, giả lập owner, grant, nguồn, đường dẫn, kênh và canvas. Report Q2 tổng hợp. Hai B đưa đúng scene, dòng im lặng, ghi chú s1/s2 tới builder giả tại f0/48 rồi dừng. 20 ca DIRECT_SCRIPT_REVISE trước khi tạo thư mục cảnh. Mỗi brief thử ngắn, hòa hình, sai S0, vật chưa ra, chỉ dẫn cũ, ghi chú sai ở từng cảnh, QA lạc đề, sai kết quả và hành động dừng giữa đường. Không chạy pytest cục bộ. Test PR dùng owner fixture dự án. Không dùng CI bài 26 cho thay đổi này.

## Q4 và Q5 trên đối chứng MX Master 3S

Đo riêng bản có sẵn SHA-256 5148838d6966ffebe3b507f1be94d8050c445d62f23f723c470f892ed97fef5d. Không gắn bài 27 vào lịch sử sản xuất. Kiểm PTS i/24 và direct_scene_at_frame cho 336 khung. Trong s2 [3,9), dùng cùng proxy bài 26. Thu xám 360 × 640, trung bình trị tuyệt đối hiệu với khung trước. Bảng y415:506 x80:265 >1, vùng vân y190:262 x191:207 >6. Đưa hai dãy bool theo thứ tự này vào direct_exit_runs, cộng 72 cho offset trả về. Đây là tín hiệu thay đổi điểm ảnh.

| Khung đầu bảng ngừng đổi | Giây | Hiệu vùng vân trước / tại / sau | Độ dài liên tiếp |
| --- | --- | --- | --- |
| 97 | 4.042 | 0.34 / 19.30 / 0.00 | 1 |
| 133 | 5.542 | 0.72 / 20.45 / 0.01 | 1 |
| 169 | 7.042 | 0.32 / 20.31 / 0.00 | 1 |
| 205 | 8.542 | 0.01 / 20.81 / 0.04 | 1 |

Đổi ngưỡng vùng vân sang 5 hoặc 7 giữ cả bốn kết quả. Không cộng thành một cử động bốn khung. Ở chiều ngược lại có cả đoạn 0, 1 và 2 khung. Thay mẫu phản ứng đầu bằng None cho độ dài xác nhận 0 và cờ chưa rõ. Mất mẫu trước biên thì không xác lập lần rời. Kiểm cục bộ 6.561 tổ hợp hai chuỗi bốn khung ba trạng thái bằng phép tìm điểm dừng riêng. Không nội suy từ mẫu phim thưa.

Q5 cần thấy ngón chạm, xoay và cột đổi ở đúng lần thao tác. Ảnh chuột tĩnh cùng bảng chạy chỉ minh họa. Không kết luận bốn xung là tay xoay hay lỗi cảm nhận, không sửa bằng kéo dài chữ. Thiếu nguồn tay thật thì bỏ tuyên bố demo. Chưa có bản sửa để đối chiếu.

**Điểm dừng.** Chưa có video hai brief, chưa đánh giá chất lượng hay Q6. Cần người đánh giá độc lập xem A/B đảo thứ tự, giấu tên bài, nêu ai phản ứng và lúc nào. Thêm đối chứng giữ nguyên động tác nhưng đưa lên trước lúc vật rời để tách tác dụng của nhịp khỏi bản thân động tác. Chưa đưa vào hướng dẫn năm vai hay release.
