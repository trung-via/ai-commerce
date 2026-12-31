# Scene Dub – thử nghiệm lồng tiếng và dựng cảnh AI Commerce

## Phạm vi

Scene Dub chuẩn bị bản dựng nội bộ từ video đã chọn hữu dụng ở local hoặc thư viện đã phân giải. Không thêm bước kiểm tra nguồn phim/video hay yêu cầu Human xác nhận nguồn; không kích hoạt PLAY/TV, không publish, không cấp quyền, không tạo dự báo về hiệu quả thương mại. Đây là kỹ thuật xử lý bản dựng imported preview, không phải sản xuất footage gốc.

| Module trong `src/ai_commerce/scene_dub/` | Vai trò hiện có |
|---|---|
| `local_input.py` | Vật liệu hóa file local hoặc stream của mục thư viện đã phân giải; hỗ trợ khoảng byte theo khả năng, giữ nhận diện dữ liệu và lỗi. |
| `scene_analysis.py` | Công cụ thời gian khung hình, quan sát timeline, các đoạn hiển thị và đối chứng biến thể kết thúc; dùng quan sát được cung cấp, không tự hiểu một video chưa xem. |
| `voice_jobs.py` | Lập job theo vai/cue, khóa cache và kiểm biên nhận WAV; adapter VieNeu cần producer local hiện có, không tự tạo account/model. |
| `scene_dub.py` | Chốt clock khung hình/cue, cắt video local, tạo WAV và SRT, ráp preview MP4; kiểm độ dài, stream và xuất biên nhận. |
| `consumer.py` | Chuyển bản chuẩn bị vào consumer direct lifecycle hiện hữu sau A03/A04; đọc E01/A08 và tạo bản nháp phân phối thủ công, không publish. |

## Chạy thử local

Python 3.11+, FFmpeg/ffprobe và libx264. Cài package từ repo theo môi trường hiện hữu hoặc dùng PYTHONPATH=src. `scene_dub_demo.json` là brief hư cấu độc lập dùng minh họa (không phải quyết định A03 thật). Test giữ bản spec riêng để thay đổi tài liệu không âm thầm đổi fixture.

```text
python -m ai_commerce.scene_dub.scene_dub docs/production/scene_dub_demo.json
python -m ai_commerce.scene_dub.scene_dub PATH/brief.json --prepare PATH/wav PATH/new-output --voice-identity PATH/identity.json
python -m pytest tests/test_scene_dub.py tests/test_scene_dub_local_input.py tests/test_scene_dub_scene_analysis.py tests/test_scene_dub_voice_jobs.py tests/test_scene_dub_render.py tests/test_scene_dub_consumer.py -q
```

Với dữ liệu thật, để brief, media, WAV và output trong thư mục riêng ngoài Git. `in_ms` là vị trí nguồn; `from_ms/to_ms` là mốc tương đối trong cảnh. Mỗi vai giữ đúng giọng, cue khi quá thời lượng phải sửa thoại; không kéo giả nhịp. Giữ im lặng có chủ đích. Dùng clip output và `preview_kwargs.json` cùng quyền hiện có khi gọi consumer. Không coi fixture, render receipt hoặc preview là nghiệm thu chất lượng.

Voice prepare requires the expected producer identity JSON and exact per-cue SceneDubVoiceReceipt.v2 sidecars beside WAV files. The renderer consumes the validated byte snapshot; old v1 output receipts are historical only (the v1 audio cache remains reusable). Test fixtures require the explicit Python-only synthetic_fixture flag and cannot be prepared by the CLI. Receipts bind bytes/job provenance, not subjective speech quality or cryptographic authentication.

## Kiểm định sáng tạo

Quan sát cảnh và timecode; tách bằng chứng nhìn/nghe khỏi suy đoán. So ba biến thể thoại trên cùng hình, chọn SKU chỉ khi sản phẩm giúp giải thích tình huống, giữ đối chứng không bán hàng. Không bịa chuyển động thiếu trong nguồn. Đưa quyết định vào A03 và đọc lại A04; kiểm lời thoại, vai, khoảng ngừng, phản ứng, khung hình, âm thanh và kết quả xuất. Bản nháp chỉ sang phân phối khi có thẩm quyền riêng. Phân biệt kiểm thử kỹ thuật, thực nghiệm media và hiệu quả sáng tạo hoặc thương mại thực tế.
