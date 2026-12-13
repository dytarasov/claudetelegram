"""Видео и кружки: раскадровка листом, речь, реплика в сессию.

Что проверяется:
  • число кадров по длине и моменты — середины равных отрезков;
  • на настоящем ролике (ffmpeg генерирует его сам) собираются кадры и лист,
    речь берётся из распознавания, а отказ распознавания не роняет разбор;
  • реплика называет кружок кружком, несёт речь, лист, путь и подпись.
"""
from __future__ import annotations

import shutil
import subprocess

import pytest
from PIL import Image

from app.services import video_sense as vs


def test_frame_count_and_moments():
    assert [vs.frame_count(d) for d in (5, 15, 40, 300)] == [6, 6, 9, 12]
    assert vs.moments(12, 6) == [1.0, 3.0, 5.0, 7.0, 9.0, 11.0]
    assert vs.moments(0, 6) == [0.0]
    assert vs.fmt_time(75.9) == "1:15"


class _Stt:
    def __init__(self, text="привет, смотри", fail=False):
        self.text, self.fail, self.calls = text, fail, 0

    async def transcribe(self, path):
        self.calls += 1
        if self.fail:
            raise RuntimeError("облако легло")
        return self.text

    def backend_name(self):
        return "fake"


@pytest.fixture
def clip(tmp_path):
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        pytest.skip("нет ffmpeg")
    out = tmp_path / "clip.mp4"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", "testsrc2=size=240x240:rate=10:duration=8",
                    "-f", "lavfi", "-i", "sine=frequency=300:duration=8",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(out)],
                   check=True)
    return out


async def test_sense_builds_sheet_and_hears(clip, tmp_path):
    stt = _Stt()
    res = await vs.sense(clip, tmp_path / "out", stt)
    assert 7.5 < res.duration < 8.5
    assert len(res.frames) == 6 and all(p.exists() for _, p in res.frames)
    with Image.open(res.sheet) as im:
        assert im.width > 3 * 200 and im.height > 2 * 200          # сетка 3 × 2
    assert res.transcript == "привет, смотри" and stt.calls == 1
    assert not (tmp_path / "out" / "audio.ogg").exists()           # звук не копится


async def test_sense_survives_stt_failure(clip, tmp_path):
    res = await vs.sense(clip, tmp_path / "out", _Stt(fail=True))
    assert res.transcript == "" and res.sheet is not None


def test_prompt(tmp_path):
    res = vs.VideoSense(folder=tmp_path, duration=23, transcript="как тебе?",
                        speech=[(1.0, 2.5, "как тебе?")], sheet=tmp_path / "sheet.jpg", frames=[(1.0, tmp_path / "frame_01.jpg")])
    text = vs.prompt(res, tmp_path / "video.mp4", "video_note", "  подпись ")
    assert text.startswith("Я прислал кружок (0:23).")
    assert "«как тебе?»" in text and "sheet.jpg" in text and "video.mp4" in text
    assert text.endswith("подпись")
    mute = vs.prompt(vs.VideoSense(folder=tmp_path), tmp_path / "v.mp4", "video")
    assert "видео" in mute and "Речи нет" in mute and "Раскадровка" not in mute


# --- синхронность речи и кадров -------------------------------------------- #
def test_parse_silences_and_open_tail():
    log = ("[silencedetect @ 0x1] silence_start: 2.5\n"
           "[silencedetect @ 0x1] silence_end: 3.4 | silence_duration: 0.9\n"
           "[silencedetect @ 0x1] silence_start: 9.1\n")
    assert vs.parse_silences(log, 10.0) == [(2.5, 3.4), (9.1, 10.0)]


def test_phrases_split_at_pauses_merge_short_cut_long():
    # речь 0–2.5, пауза, 3.4–9.1, тишина до 10
    got = vs.phrases([(2.5, 3.4), (9.1, 10.0)], 10.0)
    assert [(round(s, 2), round(e, 2)) for s, e in got] == [(0.0, 2.65), (3.25, 9.25)]
    short = vs.phrases([(1.0, 1.5), (2.0, 2.5)], 6.0)               # обрывки склеены
    assert len(short) == 1
    long = vs.phrases([], 40.0)                                     # пауз нет — по 15 с
    assert len(long) == 3 and long[0][1] - long[0][0] <= vs.MAX_PHRASE + 0.3
    assert len(vs.phrases([(i + 0.5, i + 1.0) for i in range(0, 600, 3)], 600.0)) <= vs.MAX_PHRASES


class _TimedStt(_Stt):
    async def transcribe_timed(self, path):
        return [(0.4, 2.1, "смотри сюда"), (3.0, 5.2, "вот царапина")]


async def test_sense_prefers_engine_timestamps(clip, tmp_path):
    stt = _TimedStt()
    res = await vs.sense(clip, tmp_path / "out", stt)
    assert res.speech[1] == (3.0, 5.2, "вот царапина") and stt.calls == 0
    assert res.transcript == "смотри сюда вот царапина"
    text = vs.prompt(res, clip, "video_note")
    assert "0:00–0:02 «смотри сюда»" in text and "0:03–0:05 «вот царапина»" in text
    assert "0:00 frame_01.jpg" in text                              # время → файл кадра
    assert "0:03–0:05" in (tmp_path / "out" / "transcript.txt").read_text()


class _OldGigaStt(_Stt):
    async def transcribe_timed(self, path):
        return None                                                 # старый контейнер


async def test_sense_falls_back_to_pause_cuts(clip, tmp_path):
    stt = _OldGigaStt()
    res = await vs.sense(clip, tmp_path / "out", stt)
    assert stt.calls >= 1 and res.speech and res.speech[0][0] == 0.0


async def test_gigaam_client_parses_phrases(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from app.infrastructure.stt.gigaam_engine import GigaAMTranscriber
    eng = GigaAMTranscriber(SimpleNamespace(gigaam_url="http://x"))
    bodies = iter(['{"text":"а","phrases":[{"start":1,"end":2,"text":" а "},{"start":"bad"},'
                   '{"start":3,"end":4,"text":""}]}', '{"text":"а"}', "не json"])

    async def post(path, query):
        assert query == "?timestamps=1"
        return next(bodies)

    monkeypatch.setattr(eng, "_post", post)
    assert await eng.transcribe_timed(tmp_path / "a.ogg") == [(1.0, 2.0, "а")]
    assert await eng.transcribe_timed(tmp_path / "a.ogg") is None
    assert await eng.transcribe_timed(tmp_path / "a.ogg") is None
