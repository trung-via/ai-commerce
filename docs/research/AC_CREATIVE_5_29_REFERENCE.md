# AC5-29.v1 · Qua mép khuất rồi, vật đi đâu?

Ứng viên đã thử ở đầu vào dựng. Chưa có phim A/B, kết luận người xem hay phê duyệt độc lập. Nối [ACK](https://github.com/trung-via/ai-commerce/issues/2769#issuecomment-8158863530) và bài 28. Mẫu riêng đã khởi động ở bài 01. Bài này giữ nguyên một biến cố qua hai điểm nhìn, khác bài 28 giữ hai kết quả cùng khung.

## Một bản nguồn, một câu hỏi

[History of Advertising Trust · Sony Bravia, Paint](https://www.hatads.org.uk/catalogue/record/b82fdfa4-83b9-40ae-b51e-87571eed9cc4), HAT59/031/002/003, 312344, Anh 2006–07, British Arrows Gold 2007 Household Appliances. Khác Balls ở bài 21. Giải cho quảng cáo, không có số liệu trend hoặc tác dụng của điểm cắt.

**Creative Research Evidence.** Một lượt xem trực tiếp trên player HAT dài 70,987583 s, tắt tiếng, dừng 25,193 s. Không nghe, không có hash tệp. Mốc theo đồng hồ player lấy sát trước hình, có độ trễ. Chỉ xác nhận các mẫu dưới đây, không suy ra frame cắt chính xác.

| Mốc mm:ss.sss | Quan sát |
|---|---|
| 00:00.978–00:01.572 và 00:02.025–00:03.667 | Vệt xanh hẹp cạnh cửa rồi góc ngoài nhìn xuống dọc khối nhà, nhiều tia xanh. Khoảng sau đến 09.523 không chấm. |
| Trước 00:09.523–00:11.742 | Dải cỏ dưới mặt nhà có các cửa nâu. Xanh ở phải. Tại 09.983, 10.445, 10.924, 11.360, 11.742 các cột hồng đỏ và xanh chiếm dần khoảng về trái. |
| IN 00:12.162 | Ngoài, gần các cửa, tia màu che khuất một phần mặt nhà. |
| 00:12.616 và 00:13.024 | Trong tối nhìn ra ba ô sáng, hồng trái và nhà phía xa còn thấy được. Sau đó xanh bên phải. |
| 00:13.445–OUT 00:13.897 | Vệt đỏ rủ xuống bên trái, xanh bên phải, giữa vẫn hở một phần. |
| Sau 00:14.395 | Góc cao có màu cam. Mẫu rời 23.188 và 23.709 nhìn giữa các khối màu, 24.136–24.628 nhìn lên trời có tia mảnh thẳng đứng. |

**Creative Director.** Từ đợt lan ngang, tôi dự đoán cú kế sẽ còn rộng hơn. Khi màu che mất cửa, câu hỏi chuyển từ quy mô sang góc nhìn của người ở phía sau. Khoảng 12.162–12.616 lật điểm nhìn. Đến 13.897 hai rìa màu ôm lấy phần xa còn sáng, tạo cảm giác từ đứng xem sang ở ngay bên trong. Đây là cách đọc, chưa đo phản ứng. Cảnh rộng 09.523–11.742 tự trả lời được hướng lan. Nếu brief chỉ cần hướng lan thì giữ cảnh rộng.

**Creative Realism Intelligence.** S0 có mốc kiến trúc đọc được → luồng màu đi ngang tầm nhìn → viền ô phía trong cho thấy phần tầm nhìn bị che. Khung cửa tối làm mốc gần đối lập nền trời và nhà sáng. Không có nét mặt nào cần dùng để giải thích đoạn chọn. Không xác nhận ống kính, đèn, đồng bộ âm, cùng một cửa hay màu xuyên kính. Vì thế sửa ý ban đầu “đổi góc chứng minh cùng vật” thành “đổi góc đặt ra phép kiểm cùng vật”. Bài chuyển thể phải tự cung cấp dấu liên tục.

**Creative Quality Intelligence.** Bỏ phía nhận ở A vẫn có lời mô tả kết quả nhưng máy chỉ nhìn thấy nơi vật biến mất. Đẩy điểm cắt quá muộn khi dấu đã ra khỏi khe sẽ cho phép thay vật. Một dissolve hoặc lặp cú đẩy làm mơ hồ số lần chuyển. Đã thử đổi thời lượng và lặp động tác ở mức spec. Chưa thử nhịp trên video. Kiểm bản dựng khi tắt chữ, nhìn dấu qua hai phía, chỉ được nơi dừng và số lần đi qua. Tiếng rơi trước lúc chạm hoặc tiếng thứ hai đều sai với phương án im lặng. Nếu cả hai đầu đã cùng thấy qua tấm trong, bỏ đổi góc. Một góc ngược gây hiểu nhầm vật quay lại cũng phải bỏ.

**Creative Production Handoff.** Hai shot 24 fps, im lặng, không chữ, máy tĩnh 50 mm, sáng xiên. Chuẩn bị hòm có khe và khay, một thẻ góc xanh, tay, mốc mép cố định. Prompt trung lập cho bản B trong bảng. Không chọn Flow.

| Shot | Chỉ dẫn và điểm kiểm |
|---|---|
| s1 [0,36) | Nhìn từ ngoài. Tay đẩy thẻ một lần, giữ khe rõ đến lúc góc xanh vừa qua mép. Ngón tay không che dấu. |
| s2 [36,72) | Từ trong hòm nhìn về khe. Bắt ngay góc xanh tại mép rồi để thẻ trượt xuống khay và nằm yên, vẫn thấy góc xanh. Không đẩy lại. |
| Chuyển sang brief đi dây | Một tấm gỗ, một dây đầu vàng. Luồn dây, nối khi đầu vừa nhô. Từ sau tấm nhìn về lỗ, kéo tiếp một đoạn, thấy đầu vàng thõng xuống. Không cho dây rơi rời như thẻ. |

Q5 dự kiến nếu mất dấu ở f35–36 thì dịch vị trí tay hoặc máy để thấy mép, nối lại tại cùng độ nhô. Nếu đổi hướng gây nhầm, giữ thêm mốc bất đối xứng cạnh khe. Nếu chỉ còn hình vật đứng yên, cần cảnh tiếp xúc liên tục từ trước đến sau, không cứu bằng tiếng hay chú thích. Chưa sửa video.

## Từ lựa chọn đến consumer

- Trước R2, SceneStudy.select gắn AC5-29.v1 vào task theo lý do mặt nhận bị che. Có thể bỏ qua bằng fit_reason=None. Hai nhánh cùng brief và phương án theo vật. B thay lý do chọn và giả thuyết R3, thay framing và delivery_notes của s2, thêm đúng một QA giả thuyết về trạng thái cuối. Giữ nguyên hành động, thời lượng, ống kính, vật và các QA cũ.
- Kiểm cũ chấp nhận cả khi đổi chuyển động máy, bỏ vật chính, đổi kiểm tra sang màu nền hoặc giữ chỉ dẫn trái góc. Trong test_reframed_event mỗi lỗi có đối chứng gọi cùng bản qua preflight mặc định. Chế độ tự chọn reframe_identity="obj:transfer" ràng buộc lát cắt im lặng, trạng thái nối và phần chênh spec. Chuyển nguyên callback cho with_q2 để đòi cả hai scene_refs và ghi chú s2 khớp. Vẫn có thể viết sai đồng thời ở cả framing, chỉ dẫn và ghi chú. Mã không hiểu hình học hoặc nhận ra vật thật.
- Chạy cục bộ với module creative trên 38b955a5 cộng thay đổi này, sidecar tạm, parser R2/R3, inspect_a03_direct_production_package chỉ đọc, đoạn lifecycle và timeline trích từ main fc1f706c. Giả lập owner, quyền, đường dẫn, canvas và báo cáo Q2. Không gọi A04 sản xuất. Test PR dùng owner fixture thật của dự án, mỗi task chỉ nhận một câu trả lời. Không dùng số chạy cục bộ thay CI.
- 38 ca cục bộ. 26 bị loại trước ghi nhận, 8 trả DIRECT_SCRIPT_REVISE trước tạo thư mục cảnh (thiếu một trong hai ref, veto hoặc ghi chú lệch trên mỗi brief). 4 tới hàm quan sát build_scene rồi dừng. A đều nhận “Phía gửi” và “Giữ máy phía gửi”. B nhận đúng cả góc và lời chỉ dẫn “Từ trong hòm nhìn về khe” hoặc “Từ sau tấm gỗ nhìn về lỗ” tại f36 = 1,500 s. Đây là thời điểm theo kế hoạch. Không tạo media.

SHA-256 fixture cục bộ theo thứ tự package, R2, R3. control là A, clean là B. ID riêng của fixture không dùng đối chiếu byte với task CI.

```text
control Thẻ nằm ngoài hòm 82b729398d21da2a6e0fca60753e126c6e45fa170d47cb78ca8a809f69145485 fe93f9a3979ffe15eff44a70b9aabafb15120f06278d1ad2042af7ffc637b9d5 30d8e537396e6d11f11f6bcd6dde39278489adcc6e1f54fe987c0e35c288201e
clean Thẻ nằm ngoài hòm c70e235f228ce982ffcd4f1f1cb2b057b57aceca0fd3cee813d3c9b27a319c38 641028242911c422665ff92b05ea87bc3ca2f1148aacbf5ad4a94ca1bbeffbba 78e39471c7c5b7830b384188f236ddd382d54c14e53d3e2509218febcbf30599
control Dây nằm trước tấm gỗ 3aa037564e56d3b57c59a18847bc54758321babcb57e31a9f8d5bf30bd415657 8a23093ee954b15bc11b3227dd155dca38c41e3858487200bc951d754fdc65b2 f14883660e09b922e1c498c4478bd8aa5b590322ac63238a830d845b2047153b
clean Dây nằm trước tấm gỗ 9eb7ea53e500bc69500b4c131ec68aac3410117b4e3d53d9a3831ce964dc50bd 4b2e65993829bbeef2f9898e15253dadac6cd93c4b2bde4002f06dc2d45ca8b4 78342670929d7e929c168bdc5da476a13c78f4654cd087484950378c117fa852
```

## Q4 riêng trên MX Master 3S đã có

SHA-256 5148838d6966ffebe3b507f1be94d8050c445d62f23f723c470f892ed97fef5d. Đọc direct_scene_at_frame cùng original, readiness, manifest và hash video. 336 PTS khớp i/24 trong 1 µs. Trên ảnh xám 360×640, đếm pixel chênh tuyệt đối >24 giữa hai frame kề. Hộp theo x,y nửa mở. Đây là phép đo cục bộ, không phải bộ nhận diện thao tác.

| Mốc giây và frame | Tiêu đề [15,340)×[55,98) | Vùng chuột [25,307)×[141,325) | Bảng [45,335)×[400,525) |
|---|---:|---:|---:|
| 03.000 f71→72 | 2542 | 0 | 0 |
| 09.000 f215→216 | 2242 | 48 | 0 |
| 12.000 f287→288 | 2702 | 550 | 0 |

Tại hai cặp đầu kiểm hình thấy tiêu đề đổi, mốc hình ngón, bánh xe và lưới vẫn ở chỗ cũ. Cặp cuối chỉ báo số đo. Không suy ra cả đoạn bất động. Ảnh chuột tĩnh cùng bảng chạy không chứng minh tay đã xoay bánh. Q5 cho một bản mới cần thấy ngón tiếp xúc, mốc bánh đổi vị trí và bảng phản ứng theo sau. Không gắn bài 29 hồi cứu hoặc sửa bản gốc.

## Mức bằng chứng

Quan sát nguồn và MX tách biệt. Đã thử và áp dụng ở đầu vào consumer thử nghiệm. Chưa có Q4 cho thẻ hoặc dây, Q5 mới là hướng sửa, Q6 không có số liệu. Khi có bản dựng, người đánh giá độc lập xem A/B đảo thứ tự, không thấy nhãn, ghi vật nào, qua đâu, dừng đâu, bao nhiêu lần và mốc đầu tiên chắc chắn. Nếu A cũng trả lời trọn vẹn hoặc B gây nhầm, không khuyến nghị thêm cut. Chưa đưa vào năm hướng dẫn hoặc release.

[MT-01 của bài 28](https://github.com/trung-via/ai-commerce/actions/runs/53189317689) chỉ cho 38b955a5. Hai JUnit ghi 2366 + 3886 ca Python, 6249 thành công, 3 bỏ qua, 0 lỗi, gồm 28 ca test_retained_result. Không chuyển kết quả này cho bài 29.
