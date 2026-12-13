"""Виджеты внутри ответа: график и сравнение.

Модель не пишет HTML. В тексте ответа она ставит блок данных:

    ```widget chart
    {"title": "...", "x": [...], "series": [{"name": "...", "y": [...]}]}
    ```

Вьюха хода вырезает такие блоки из текста (extract), а после ответа
присылает по каждому виджет из готового шаблона (build_html). Почему шаблоны,
а не свободный HTML от модели: шаблон проверен тестом в QuickJS, укладывается
в лимиты Telegram и выглядит одинаково от ответа к ответу; модель отвечает
только за данные, а данные можно проверить и обрезать кодом.

Данные кладутся прямо в HTML (а не в chat_data): у chat_data потолок 1024
байта, а сравнение с плюсами и минусами по-русски туда не влезает. Потолок
здесь — 4096 байт HTML после zlib; не влезло — длинные строки укорачиваются,
пока не влезет.

Не прошёл виджет (кривые данные, старый клиент, отказ метода) — ответ не
теряется: текст уже ушёл, а данные виджета уходят запасной таблицей
(fallback_markdown).
"""
from __future__ import annotations

import json
import logging
import math
import re
import zlib
from dataclasses import dataclass

from .widgets import WIDGET_HTML_LIMIT, WIDGET_ZLIB_LIMIT

log = logging.getLogger(__name__)

KINDS = ("chart", "compare")

# Закрытый блок: ```widget <вид>\n{json}\n```
_BLOCK = re.compile(r"```[ \t]*widget[ \t]+(\w+)[ \t]*\n(.*?)\n?[ \t]*```[ \t]*\n?", re.S)
# Открытый (стрим ещё не дописал закрывающие кавычки) — до конца текста.
_OPEN = re.compile(r"```[ \t]*widget\b.*\Z", re.S)

MAX_POINTS = 60
MAX_SERIES = 3          # три первых слота палитры различимы при любом сочетании
MAX_ITEMS = 4
MAX_LINES = 4           # плюсов и минусов на вариант


@dataclass(frozen=True)
class WidgetSpec:
    kind: str
    data: dict


# --------------------------------------------------------------------------- #
# Разбор ответа
# --------------------------------------------------------------------------- #
def extract(text: str) -> tuple[str, list[WidgetSpec]]:
    """Вырезать блоки виджетов. Возвращает текст без них и годные виджеты.

    Негодный блок (не JSON, неизвестный вид, пустые данные) тоже вырезается:
    сырой JSON в ответе хуже, чем его отсутствие, а вывод модель обязана
    писать текстом (см. CLAUDE.md). Причина — в лог.
    """
    specs: list[WidgetSpec] = []

    def take(m: re.Match) -> str:
        kind, raw = m.group(1).lower(), m.group(2)
        try:
            data = normalize(kind, json.loads(raw))
        except (ValueError, TypeError) as exc:
            log.warning("виджет %s отброшен: %s", kind, exc)
            return ""
        specs.append(WidgetSpec(kind, data))
        return ""

    clean = _BLOCK.sub(take, text)
    return re.sub(r"\n{3,}", "\n\n", clean).strip(), specs


def strip_partial(text: str) -> str:
    """Текст для стрима: закрытые блоки виджетов и недописанный хвост убраны,
    чтобы человек не смотрел, как печатается JSON."""
    clean = _BLOCK.sub("", text)
    return _OPEN.sub("", clean).rstrip()


# --------------------------------------------------------------------------- #
# Проверка данных
# --------------------------------------------------------------------------- #
def _s(value, limit: int) -> str:
    text = re.sub(r"\s+", " ", str(value if value is not None else "")).strip()
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _num(value) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str):
        value = value.replace(" ", "").replace(",", ".")
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _chart(d: dict) -> dict:
    raw_series = d.get("series")
    if raw_series is None and "y" in d:
        raw_series = [{"name": d.get("name") or "", "y": d["y"]}]
    if not isinstance(raw_series, list) or not raw_series:
        raise ValueError("нет series")
    series = []
    for s in raw_series[:MAX_SERIES]:
        if not isinstance(s, dict) or not isinstance(s.get("y"), list):
            raise ValueError("у серии нет y")
        series.append({"name": _s(s.get("name"), 24), "y": [_num(v) for v in s["y"]]})
    n = min(max(len(s["y"]) for s in series), MAX_POINTS)
    x = d.get("x")
    labels = [_s(v, 12) for v in x[:n]] if isinstance(x, list) else []
    labels += [str(i + 1) for i in range(len(labels), n)]
    for s in series:
        s["y"] = (s["y"] + [None] * n)[:n]
    if n < 2 or not any(v is not None for s in series for v in s["y"]):
        raise ValueError("меньше двух точек")
    kind = d.get("type") if d.get("type") in ("line", "bar") else ("bar" if n <= 12 else "line")
    return {"title": _s(d.get("title"), 60), "unit": _s(d.get("unit"), 10),
            "type": kind, "x": labels, "series": series}


def _lines(value) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    return [_s(v, 70) for v in value if str(v).strip()][:MAX_LINES]


def _compare(d: dict) -> dict:
    raw = d.get("items")
    if not isinstance(raw, list) or len(raw) < 2:
        raise ValueError("нужно хотя бы два варианта")
    items = []
    for it in raw[:MAX_ITEMS]:
        if not isinstance(it, dict) or not str(it.get("name", "")).strip():
            raise ValueError("у варианта нет name")
        score = _num(it.get("score"))
        items.append({"name": _s(it["name"], 40), "note": _s(it.get("note"), 60),
                      "price": _s(it.get("price"), 20),
                      "score": None if score is None else round(min(max(score, 0), 10), 1),
                      "pros": _lines(it.get("pros")), "cons": _lines(it.get("cons"))})
    pick = d.get("pick")
    pick = pick if isinstance(pick, int) and not isinstance(pick, bool) \
        and 0 <= pick < len(items) else None
    return {"title": _s(d.get("title"), 60), "items": items, "pick": pick,
            "verdict": _s(d.get("verdict"), 160)}


def normalize(kind: str, data) -> dict:
    """Данные модели → строгая форма для шаблона. ValueError — негодно."""
    if kind not in KINDS:
        raise ValueError(f"неизвестный вид «{kind}»")
    if not isinstance(data, dict):
        raise ValueError("данные — не объект")
    return _chart(data) if kind == "chart" else _compare(data)


# --------------------------------------------------------------------------- #
# Сборка HTML
# --------------------------------------------------------------------------- #
def _embed(template: str, data: dict) -> str:
    # «<» внутри JSON экранируем: иначе строка «</script>» в данных закрыла бы скрипт.
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    return template.replace("__DATA__", payload)


def _fits(html: str) -> bool:
    raw = html.encode()
    return len(raw) <= WIDGET_HTML_LIMIT and len(zlib.compress(raw, 9)) <= WIDGET_ZLIB_LIMIT


def _shrink(data: dict) -> bool:
    """Укоротить самую длинную строку данных на четверть. False — нечего."""
    best: tuple[int, list | dict, object] | None = None

    def walk(node) -> None:
        nonlocal best
        keys = range(len(node)) if isinstance(node, list) else node.keys()
        for k in keys:
            v = node[k]
            if isinstance(v, str) and len(v) > 6 and (best is None or len(v) > best[0]):
                best = (len(v), node, k)
            elif isinstance(v, (list, dict)):
                walk(v)

    walk(data)
    if best is None:
        return False
    length, node, key = best
    node[key] = node[key][:max(5, length * 3 // 4)].rstrip() + "…"
    return True


def build_html(spec: WidgetSpec) -> str | None:
    """HTML виджета в пределах лимитов или None, если не влезает никак."""
    template = CHART_HTML if spec.kind == "chart" else COMPARE_HTML
    data = json.loads(json.dumps(spec.data))  # своя копия: _shrink её правит
    for _ in range(80):
        html = _embed(template, data)
        if _fits(html):
            return html
        if not _shrink(data):
            break
    log.warning("виджет %s не влез в лимиты", spec.kind)
    return None


# --------------------------------------------------------------------------- #
# Запасной путь: то же самое таблицей
# --------------------------------------------------------------------------- #
def _fmt(v: float | None) -> str:
    if v is None:
        return "—"
    return f"{v:,.0f}".replace(",", " ") if abs(v) >= 1000 or v == int(v) else f"{v:g}"


def chart_png(spec: WidgetSpec, path) -> bool:
    """Запасной путь графика — картинкой (виджеты боту бывают запрещены:
    INPUT_MEDIA_WIDGET_NOT_ALLOWED). Таблица чисел читается хуже графика."""
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except Exception:  # noqa: BLE001
        return False
    d = spec.data
    colors = ["#2a78d6", "#e8912d", "#3a9a4b"]
    kind = d.get("type") or ("bar" if len(d["x"]) <= 8 else "line")
    fig, ax = plt.subplots(figsize=(8, 4.2), dpi=130)
    n = len(d["series"])
    for k, s in enumerate(d["series"]):
        ys = [float("nan") if v is None else v for v in s["y"]]
        if kind == "bar":
            w = 0.8 / n
            xs = [i + (k - (n - 1) / 2) * w for i in range(len(d["x"]))]
            bars = ax.bar(xs, ys, width=w, color=colors[k % 3], label=s["name"] or None)
            ax.bar_label(bars, labels=[_fmt(v) for v in s["y"]], fontsize=9, padding=2)
        else:
            ax.plot(range(len(d["x"])), ys, color=colors[k % 3], lw=2, marker="o", ms=3,
                    label=s["name"] or None)
    ax.set_xticks(range(len(d["x"])))
    ax.set_xticklabels(d["x"], fontsize=9, rotation=0 if len(d["x"]) <= 12 else 45)
    if d.get("unit"):
        ax.set_ylabel(d["unit"])
    if d.get("title"):
        ax.set_title(d["title"], fontsize=13, fontweight="bold", loc="left")
    if n > 1:
        ax.legend(frameon=False)
    ax.spines[["top", "right"]].set_visible(False)
    ax.grid(axis="y", alpha=0.25)
    fig.tight_layout()
    fig.savefig(path)
    plt.close(fig)
    return True


def fallback_markdown(spec: WidgetSpec) -> str:
    d = spec.data
    out = [f"**{d['title']}**"] if d.get("title") else []
    if spec.kind == "chart":
        names = [s["name"] or "значение" for s in d["series"]]
        # Пустая строка после заголовка обязательна: иначе таблица приклеивается
        # к абзацу заголовка и приходит одной строкой «| | x | |---|…» (12.12).
        if out:
            out.append("")
        out.append("| | " + " | ".join(names) + " |")
        out.append("|---|" + "---:|" * len(names))
        for i, label in enumerate(d["x"]):
            out.append(f"| {label} | " + " | ".join(_fmt(s["y"][i]) for s in d["series"]) + " |")
        return "\n".join(out)
    for i, it in enumerate(d["items"]):
        head = f"**{it['name']}**" + (" — выбор" if d.get("pick") == i else "")
        bits = [b for b in (it["price"], f"{it['score']:g}/10" if it["score"] is not None else "") if b]
        out.append(head + (f" ({', '.join(bits)})" if bits else ""))
        out += [f"- + {p}" for p in it["pros"]] + [f"- − {c}" for c in it["cons"]]
    if d.get("verdict"):
        out.append(f"> {d['verdict']}")
    return "\n".join(out)


# --------------------------------------------------------------------------- #
# Шаблоны. Без эмодзи (test_no_emoji_in_user_facing_code). Цвета текста и фона —
# из темы чата; цвета серий — проверенная палитра из трёх слотов (различимы
# при дальтонизме в любой паре), подпись у серии есть всегда — цвет не
# единственный признак. Только то, что есть в QuickJS-профиле виджета: DOM,
# innerHTML, canvas 2d, <button>.
# --------------------------------------------------------------------------- #
_BASE_CSS = (
    "*{box-sizing:border-box;margin:0;padding:0}"
    ".c{font-family:-apple-system,system-ui,sans-serif;color:var(--tg-theme-text-color,#191919);padding:14px}"
    ".t{font-size:16px;font-weight:700}"
    ".h{font-size:12px;color:var(--tg-theme-hint-color,#888)}"
    "button{font:inherit;color:var(--tg-theme-link-color,#2481cc);background:none;border:0;"
    "padding:6px 0;font-size:13px;font-weight:600}"
)

CHART_HTML = r"""<style>""" + _BASE_CSS + r"""
.top{display:flex;justify-content:space-between;align-items:baseline;gap:8px}
.big{font-size:26px;font-weight:800;margin-top:6px}
.dl{font-size:13px;font-weight:600;margin-left:6px}
canvas{display:block;width:100%;height:170px;margin-top:10px}
.lg{display:flex;flex-wrap:wrap;gap:4px 14px;margin-top:8px;font-size:12px}
.sw{display:inline-block;width:10px;height:10px;border-radius:3px;margin-right:5px;vertical-align:-1px}
table{width:100%;border-collapse:collapse;font-size:12px;margin-top:6px}
td,th{padding:4px 2px;text-align:right;border-bottom:1px solid var(--tg-theme-section-separator-color,rgba(127,127,127,.2))}
td:first-child,th:first-child{text-align:left}
th{color:var(--tg-theme-hint-color,#888);font-weight:600}
</style>
<div class="c"><div class="top"><div class="t" id="T"></div><div class="h" id="U"></div></div>
<div id="H"></div><canvas id="G" width="640" height="340"></canvas><div class="lg" id="L"></div>
<button id="B">Таблица</button><div id="V"></div></div>
<script>
var D=__DATA__,C=['#2f84e6','#ef6c2a','#00b08e'];
function $(i){return document.getElementById(i);}
function e(s){return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');}
function f(v){if(v==null)return '—';var a=Math.abs(v),r=a>=1000?Math.round(v).toString().replace(/\B(?=(\d{3})+(?!\d))/g,' '):(Math.round(v*100)/100).toString();return r+(D.unit?' '+D.unit:'');}
function last(y){for(var i=y.length-1;i>=0;i--)if(y[i]!=null)return i;return -1;}
function first(y){for(var i=0;i<y.length;i++)if(y[i]!=null)return i;return -1;}
function head(){
 $('T').textContent=D.title;
 if(D.series.length!=1)return;
 var y=D.series[0].y,a=first(y),b=last(y);if(b<0)return;
 var h='<div class="big">'+e(f(y[b]))+'</div>';
 if(a>=0&&a<b&&y[a]){var p=(y[b]-y[a])/Math.abs(y[a])*100;
  h='<div class="big">'+e(f(y[b]))+'<span class="dl h">'+(p>=0?'+':'')+p.toFixed(1)+'% с '+e(D.x[a])+'</span></div>';}
 $('H').innerHTML=h;
}
function nice(lo,hi){
 if(lo==hi){hi=lo+1;}var s=Math.pow(10,Math.floor(Math.log(hi-lo)/Math.LN10)),st=s;
 var r=(hi-lo)/s;if(r<=2)st=s/4;else if(r<=5)st=s/2;
 return [Math.floor(lo/st)*st,Math.ceil(hi/st)*st,st];
}
function draw(){
 var cv=$('G');if(!cv||!cv.getContext)return;
 var x=cv.getContext('2d'),W=cv.width,H=cv.height,L=86,R=16,TP=12,BT=40,n=D.x.length;
 var lo=Infinity,hi=-Infinity;
 for(var s=0;s<D.series.length;s++)for(var i=0;i<n;i++){var v=D.series[s].y[i];if(v!=null){lo=Math.min(lo,v);hi=Math.max(hi,v);}}
 if(D.type=='bar'||lo>0&&lo<hi*0.35)lo=Math.min(lo,0);
 var k=nice(lo,hi),y0=k[0],y1=k[1],st=k[2];
 function Y(v){return TP+(H-TP-BT)*(1-(v-y0)/(y1-y0));}
 x.clearRect(0,0,W,H);x.font='20px sans-serif';x.fillStyle='#8a8a8a';x.strokeStyle='rgba(127,127,127,.22)';x.lineWidth=1;
 x.textAlign='right';
 for(var g=y0;g<=y1+st/2;g+=st){var gy=Y(g);x.beginPath();x.moveTo(L,gy);x.lineTo(W-R,gy);x.stroke();
  x.fillText((Math.abs(g)>=1000?Math.round(g/100)/10+'k':Math.round(g*100)/100)+'',L-10,gy+7);}
 var pw=W-L-R,step=pw/n;
 x.textAlign='center';
 var every=n<=8?1:Math.ceil(n/6);
 for(var j=0;j<n;j++){if(j%every==0){x.fillText(D.x[j],L+step*(j+.5),H-10);}}
 for(var s2=0;s2<D.series.length;s2++){
  var y=D.series[s2].y;x.fillStyle=C[s2];x.strokeStyle=C[s2];
  if(D.type=='bar'){
   var m=D.series.length,bw=Math.max(2,(step-4)/m-4);
   for(var b=0;b<n;b++){if(y[b]==null)continue;var bx=L+step*b+2+s2*(bw+4),by=Y(Math.max(y[b],0)),bh=Math.abs(Y(y[b])-Y(0));
    var r=Math.min(8,bw/2,bh);x.beginPath();x.moveTo(bx,by+bh);x.lineTo(bx,by+r);x.quadraticCurveTo(bx,by,bx+r,by);
    x.lineTo(bx+bw-r,by);x.quadraticCurveTo(bx+bw,by,bx+bw,by+r);x.lineTo(bx+bw,by+bh);x.closePath();x.fill();}
  }else{
   x.lineWidth=4;x.beginPath();var on=false;
   for(var p=0;p<n;p++){if(y[p]==null){on=false;continue;}var px=L+step*(p+.5),py=Y(y[p]);if(on)x.lineTo(px,py);else x.moveTo(px,py);on=true;}
   x.stroke();var q=last(y);if(q>=0){x.beginPath();x.arc(L+step*(q+.5),Y(y[q]),7,0,6.3);x.fill();}
  }
 }
}
function legend(){
 if(D.series.length<2)return;var h='';
 for(var s=0;s<D.series.length;s++){var y=D.series[s].y,q=last(y);
  h+='<span><i class="sw" style="background:'+C[s]+'"></i>'+e(D.series[s].name||('ряд '+(s+1)))+(q>=0?' <b>'+e(f(y[q]))+'</b>':'')+'</span>';}
 $('L').innerHTML=h;
}
var open=false;
function table(){
 var h='';if(open){h='<table><tr><th></th>';
  for(var s=0;s<D.series.length;s++)h+='<th>'+e(D.series[s].name||'значение')+'</th>';h+='</tr>';
  for(var i=0;i<D.x.length;i++){h+='<tr><td>'+e(D.x[i])+'</td>';for(var s3=0;s3<D.series.length;s3++)h+='<td>'+e(f(D.series[s3].y[i]))+'</td>';h+='</tr>';}
  h+='</table>';}
 $('V').innerHTML=h;$('B').textContent=open?'Скрыть таблицу':'Таблица';
}
$('B').onclick=function(){open=!open;table();};
$('U').textContent=D.series.length==1?'':(D.unit||'');
head();draw();legend();table();
</script>"""

COMPARE_HTML = r"""<style>""" + _BASE_CSS + r"""
.it{border:1px solid var(--tg-theme-section-separator-color,rgba(127,127,127,.25));border-radius:12px;padding:10px 12px;margin-top:10px}
.pk{border:2px solid var(--tg-theme-button-color,#2481cc)}
.row{display:flex;justify-content:space-between;align-items:baseline;gap:8px}
.n{font-size:15px;font-weight:700}
.p{font-size:14px;font-weight:700;white-space:nowrap}
.bd{display:inline-block;font-size:11px;font-weight:700;color:var(--tg-theme-button-text-color,#fff);background:var(--tg-theme-button-color,#2481cc);border-radius:6px;padding:1px 6px;margin-left:6px;vertical-align:2px}
.bar{height:6px;border-radius:3px;background:var(--tg-theme-secondary-bg-color,rgba(127,127,127,.18));margin-top:8px;overflow:hidden}
.fl{height:100%;border-radius:3px;background:var(--tg-theme-button-color,#2481cc)}
.sc{display:flex;justify-content:space-between;margin-top:3px}
.ln{font-size:13px;margin-top:5px;padding-left:16px;position:relative;line-height:1.35}
.ln:before{position:absolute;left:0;font-weight:800}
.pl:before{content:'+';color:#1f9d55}
.mn:before{content:'\2212';color:#d64545}
.vd{margin-top:12px;font-size:13px;line-height:1.4;padding:8px 10px;border-radius:10px;background:var(--tg-theme-secondary-bg-color,rgba(127,127,127,.12))}
</style>
<div class="c"><div class="t" id="T"></div><div id="I"></div><div id="V"></div></div>
<script>
var D=__DATA__,O={};
function $(i){return document.getElementById(i);}
function e(s){return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');}
if(D.pick!=null)O[D.pick]=true;else O[0]=true;
function render(){
 $('T').textContent=D.title;var h='';
 for(var i=0;i<D.items.length;i++){var it=D.items[i],pk=D.pick===i;
  h+='<div class="it'+(pk?' pk':'')+'"><div class="row"><span class="n">'+e(it.name)+(pk?'<span class="bd">выбор</span>':'')+'</span><span class="p">'+e(it.price)+'</span></div>';
  if(it.note)h+='<div class="h">'+e(it.note)+'</div>';
  if(it.score!=null)h+='<div class="bar"><div class="fl" style="width:'+Math.round(it.score*10)+'%"></div></div><div class="sc h"><span>оценка</span><span>'+it.score+' из 10</span></div>';
  if(O[i]){for(var a=0;a<it.pros.length;a++)h+='<div class="ln pl">'+e(it.pros[a])+'</div>';
   for(var b=0;b<it.cons.length;b++)h+='<div class="ln mn">'+e(it.cons[b])+'</div>';}
  if(it.pros.length||it.cons.length)h+='<button data-i="'+i+'" id="b'+i+'">'+(O[i]?'Свернуть':'Плюсы и минусы')+'</button>';
  h+='</div>';}
 $('I').innerHTML=h;
 for(var j=0;j<D.items.length;j++){var bt=$('b'+j);if(bt)bt.onclick=(function(k){return function(){O[k]=!O[k];render();};})(j);}
 $('V').innerHTML=D.verdict?'<div class="vd">'+e(D.verdict)+'</div>':'';
}
render();
</script>"""
