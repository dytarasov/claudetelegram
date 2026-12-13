"""Виджеты в ответе: блок ```widget …``` → готовый шаблон следом за текстом.

Что проверяется:
  • блок вырезается из текста, негодный — тоже (сырого JSON в ответе нет);
  • стрим не показывает ни закрытый блок, ни недописанный хвост;
  • данные чистятся: обрезка строк и числа точек, серии ≤ 3, оценка 0..10;
  • HTML влезает в лимиты виджета даже на раздутых данных, «</script>» в
    данных не закрывает скрипт;
  • оба шаблона исполняются в QuickJS и рисуют то, что в данных;
  • финал хода: текст без блока, затем виджет; отказ виджета — таблица.
"""
from __future__ import annotations

import json
import zlib

import pytest

from app.infrastructure.telegram import answer_widgets as aw
from app.infrastructure.telegram.views import Segment, TurnView
from app.infrastructure.telegram.widgets import WIDGET_HTML_LIMIT, WIDGET_ZLIB_LIMIT

from test_streaming import FakeBot, FakeSender
from test_turn_final import _settings

CHART = {"title": "Расходы", "unit": "₽", "x": ["Пн", "Вт", "Ср"],
         "series": [{"name": "еда", "y": [1200, 800, "1 500"]}]}
COMPARE = {"title": "Ноутбук", "pick": 1, "verdict": "Берём второй.",
           "items": [{"name": "Air", "price": "120к", "score": 7, "pros": ["лёгкий"], "cons": ["мало портов"]},
                     {"name": "Pro", "price": "180к", "score": 9.4, "pros": ["экран", "батарея"]}]}


def _block(kind: str, data) -> str:
    raw = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
    return f"```widget {kind}\n{raw}\n```"


# --- разбор ------------------------------------------------------------------- #
def test_extract_cuts_block_and_keeps_text():
    text, specs = aw.extract(f"Вот неделя.\n\n{_block('chart', CHART)}\n\nИтого 3 500.")
    assert text == "Вот неделя.\n\nИтого 3 500."
    assert [s.kind for s in specs] == ["chart"]
    assert specs[0].data["series"][0]["y"] == [1200, 800, 1500]
    assert specs[0].data["type"] == "bar"          # мало точек — столбики


def test_bad_blocks_are_dropped_silently():
    text, specs = aw.extract("А " + _block("chart", "{не json") + " Б "
                             + _block("pie", {"x": 1}) + _block("compare", {"items": [{"name": "один"}]}))
    assert specs == [] and "widget" not in text and "{" not in text


def test_plain_code_blocks_are_untouched():
    src = "```python\nprint(1)\n```"
    assert aw.extract(src) == (src, [])


def test_stream_hides_closed_and_open_blocks():
    assert aw.strip_partial("Смотри:\n" + _block("chart", CHART) + "\nдальше") == "Смотри:\nдальше"
    assert aw.strip_partial('Смотри:\n```widget chart\n{"title": "Ра') == "Смотри:"


def test_chart_normalization_caps_and_pads():
    data = aw.normalize("chart", {"y": list(range(100)), "x": ["очень длинная подпись"],
                                  "series": None, "type": "pie"})
    assert len(data["series"][0]["y"]) == aw.MAX_POINTS and data["type"] == "line"
    assert len(data["x"]) == aw.MAX_POINTS and len(data["x"][0]) <= 12 and data["x"][1] == "2"
    many = aw.normalize("chart", {"series": [{"y": [1, 2]}] * 5})
    assert len(many["series"]) == aw.MAX_SERIES
    with pytest.raises(ValueError):
        aw.normalize("chart", {"y": [1]})


def test_compare_normalization():
    data = aw.normalize("compare", {**COMPARE, "pick": 7,
                                    "items": COMPARE["items"] + [{"name": "x", "score": 99}] * 4})
    assert len(data["items"]) == aw.MAX_ITEMS and data["pick"] is None
    assert data["items"][2]["score"] == 10


# --- сборка ------------------------------------------------------------------- #
def _fits(html: str) -> bool:
    raw = html.encode()
    return len(raw) <= WIDGET_HTML_LIMIT and len(zlib.compress(raw, 9)) <= WIDGET_ZLIB_LIMIT


def test_templates_fit_and_bloated_data_is_shrunk():
    for kind, data in (("chart", CHART), ("compare", COMPARE)):
        assert _fits(aw.build_html(aw.WidgetSpec(kind, aw.normalize(kind, data))))
    import random
    rnd = random.Random(1)
    junk = lambda n: "".join(rnd.choice("абвгдежзиклмнопрстуфхцчшщэюя") for _ in range(n))  # noqa: E731
    big = {"title": junk(60), "items": [{"name": junk(40), "note": junk(60), "price": junk(20),
                                         "pros": [junk(70)] * 4, "cons": [junk(70)] * 4} for _ in range(4)]}
    html = aw.build_html(aw.WidgetSpec("compare", aw.normalize("compare", big)))
    assert html is not None and _fits(html)


def test_data_cannot_close_script():
    spec = aw.WidgetSpec("chart", aw.normalize("chart", {**CHART, "title": "</script><b>"}))
    html = aw.build_html(spec)
    assert html.count("</script>") == 1


# --- шаблоны в QuickJS -------------------------------------------------------- #
_DOM = ("var __e={},__ops=[];"
        "var __ctx={};['clearRect','beginPath','moveTo','lineTo','stroke','fill','fillText','arc',"
        "'closePath','quadraticCurveTo','fillRect'].forEach(function(k){__ctx[k]=function(){__ops.push(k);};});"
        "var document={getElementById:function(i){if(!__e[i])__e[i]={innerHTML:'',textContent:'',"
        "width:640,height:340,getContext:function(){return __ctx;}};return __e[i];}};"
        "var window={TelegramWidget:{onEvent:function(){}}};")


def _run(spec: aw.WidgetSpec):
    quickjs = pytest.importorskip("quickjs")
    html = aw.build_html(spec)
    js = html.split("<script>")[1].split("</script>")[0]
    ctx = quickjs.Context()
    ctx.eval(_DOM + js)
    return ctx


def test_chart_js_draws_and_toggles_table():
    ctx = _run(aw.WidgetSpec("chart", aw.normalize("chart", CHART)))
    assert ctx.eval("__e['T'].textContent") == "Расходы"
    assert "1 500 ₽" in ctx.eval("__e['H'].innerHTML") and "+25.0%" in ctx.eval("__e['H'].innerHTML")
    assert ctx.eval("__ops.filter(function(o){return o=='fill'}).length") == 3   # три столбика
    assert ctx.eval("__e['V'].innerHTML") == ""
    ctx.eval("__e['B'].onclick()")
    assert "<td>Ср</td><td>1 500 ₽</td>" in ctx.eval("__e['V'].innerHTML")


def test_chart_js_legend_for_several_series():
    data = aw.normalize("chart", {"x": ["a", "b"], "type": "line",
                                  "series": [{"name": "<i>", "y": [1, 2]}, {"name": "два", "y": [3, None]}]})
    ctx = _run(aw.WidgetSpec("chart", data))
    legend = ctx.eval("__e['L'].innerHTML")
    assert "&lt;i&gt;" in legend and "два" in legend and ctx.eval("!__e['H'] || __e['H'].innerHTML == ''")


def test_compare_js_pick_expanded_others_folded():
    ctx = _run(aw.WidgetSpec("compare", aw.normalize("compare", COMPARE)))
    body = ctx.eval("__e['I'].innerHTML")
    assert "выбор" in body and "батарея" in body and "мало портов" not in body
    assert "9.4 из 10" in body and "Берём второй." in ctx.eval("__e['V'].innerHTML")
    ctx.eval("__e['b0'].onclick()")
    assert "мало портов" in ctx.eval("__e['I'].innerHTML")


# --- финал хода --------------------------------------------------------------- #
class _Sender(FakeSender):
    def __init__(self, bot, widget_ok=True):
        super().__init__(bot)
        self.rich_ok = True
        self.widget_ok = widget_ok
        self.widgets: list[str] = []

    async def send_widget(self, chat_id, html):
        self.widgets.append(html)
        return object() if self.widget_ok else None


def _view(sender, **kw) -> TurnView:
    return TurnView(chat_id=1, sender=sender, settings=_settings(**kw),
                    context_usage=lambda: (1, 100), reply_to=None)


async def test_finish_sends_text_then_widget():
    sender = _Sender(FakeBot())
    view = _view(sender)
    view.segments.append(Segment("text", text="Сравнил.\n\n" + _block("compare", COMPARE)))
    await view.finish({})
    assert len(sender.rich) == 1 and "widget" not in sender.rich[0] and "Сравнил." in sender.rich[0]
    assert len(sender.widgets) == 1 and "Ноутбук" in sender.widgets[0]


async def test_widget_failure_falls_back_to_table():
    sender = _Sender(FakeBot(), widget_ok=False)
    view = _view(sender)
    view.segments.append(Segment("text", text="Неделя:\n" + _block("chart", CHART)))
    await view.finish({})
    assert len(sender.rich) == 2 and "| Ср | 1 500 |" in sender.rich[1]


async def test_widgets_off_keep_data_as_table_in_answer():
    sender = _Sender(FakeBot())
    view = _view(sender, answer_widgets=False)
    view.segments.append(Segment("text", text="Неделя:\n" + _block("chart", CHART)))
    await view.finish({})
    assert sender.widgets == [] and "| Пн | 1 200 |" in sender.rich[0]
