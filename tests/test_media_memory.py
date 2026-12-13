from datetime import timezone

from app.services.media_memory import _frame_times, _near, _photo_caption, _speech, _stamp


def test_stamp_and_frame_times():
    d = _stamp("video_note-20261212-033816-4093")
    assert (d.year, d.month, d.day, d.hour, d.minute, d.tzinfo) == (2026, 12, 12, 3, 38, timezone.utc)
    assert _stamp("noname.jpg") is None
    prompt = "Кадры: 0:00 frame_01.jpg · 0:01 frame_02.jpg · 1:05 frame_03.jpg"
    assert _frame_times(prompt) == {"frame_01.jpg": 0, "frame_02.jpg": 1, "frame_03.jpg": 65}


def test_speech_near_frame(tmp_path):
    (tmp_path / "transcript.txt").write_text(
        "0:00–0:04 «Привет, смотри»\n0:10–0:15 «А вот море»\n", encoding="utf-8")
    sp = _speech(tmp_path)
    assert sp == [(0, 4, "Привет, смотри"), (10, 15, "А вот море")]
    assert _near(sp, 2) == "Привет, смотри"
    assert _near(sp, 12) == "А вот море"
    assert _near(sp, 8) == "А вот море"
    assert _near(sp, None) == ""


def test_photo_caption_skips_service_lines():
    prompt = "[сейчас пятница]\nЯ прислал файл: /x/uploads/a.jpg\n\nЕсть арахис в этом чизкейке?"
    assert _photo_caption(prompt) == "Есть арахис в этом чизкейке?"
