import zipfile

from app.services.doc_memory import extract, title_of


def test_title_strips_stamp():
    assert title_of("20261128-051126-3777-Aviasales_ticket.pdf") == "Aviasales_ticket.pdf"
    assert title_of("20260925-122316-NDA.docx") == "NDA.docx"
    assert title_of("thai_trip.ics") == "thai_trip.ics"


def test_extract_docx_and_text(tmp_path):
    d = tmp_path / "a.docx"
    with zipfile.ZipFile(d, "w") as z:
        z.writestr("word/document.xml",
                   "<w:document><w:p><w:t>Первый абзац</w:t></w:p><w:p><w:t>Второй</w:t></w:p></w:document>")
    text, pages = extract(d)
    assert "Первый абзац" in text and "Второй" in text and pages is None
    t = tmp_path / "b.md"
    t.write_text("# Заголовок\nтекст", encoding="utf-8")
    assert extract(t)[0].startswith("# Заголовок")
    bad = tmp_path / "c.pdf"
    bad.write_bytes(b"not a pdf")
    assert extract(bad) == ("", None)


def test_chart_fallbacks(tmp_path):
    from app.infrastructure.telegram.answer_widgets import WidgetSpec, chart_png, fallback_markdown
    spec = WidgetSpec("chart", {"title": "Фото", "unit": "шт", "type": "bar", "x": ["09", "10"],
                                "series": [{"name": "картинки", "y": [8, 27]}]})
    md = fallback_markdown(spec)
    assert md.startswith("**Фото**\n\n| |")      # таблица не приклеена к заголовку
    out = tmp_path / "c.png"
    assert chart_png(spec, out) and out.stat().st_size > 2000


def test_scan_cap_constant():
    from app.services import doc_memory
    assert 0 < doc_memory.MAX_PER_SCAN <= 50
