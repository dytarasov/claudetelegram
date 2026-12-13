"""HTML-виджеты Bot API 10.4: методы и шаблоны.

Наш aiogram 3.31 знает Bot API 10.3, а sendWidget и editMessageWidgetData
появились в 10.4. Сервер их уже понимает, поэтому методы описаны здесь так же,
как aiogram описывает свои (TelegramMethod): вызов `await bot(SendWidget(...))`
идёт через ту же сессию, с теми же исключениями TelegramBadRequest и
RetryAfter. После перехода на 3.32 эти классы заменяются штатными один к одному.

Виджет — самодостаточный HTML с инлайн CSS и JS. JS крутится в QuickJS, а не в
браузере: сети нет, картинки только data:/SVG, из форм только <button>. Лимит —
32768 байт HTML и 4096 после zlib. Шаблон здесь статичный, а данные приходят
отдельно в chat_data (до 1024 байт): так виджет обновляется правкой одних
данных, без нового сообщения и без пересборки HTML.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, tzinfo

from aiogram.methods.base import TelegramMethod
from aiogram.types import Message

WIDGET_HTML_LIMIT = 32768
WIDGET_ZLIB_LIMIT = 4096
CHAT_DATA_LIMIT = 1024


class SendWidget(TelegramMethod[Message]):
    """sendWidget: сообщение с HTML-виджетом. В проде — только личка."""

    __returning__ = Message
    __api_method__ = "sendWidget"

    chat_id: int
    html: str
    chat_data: str | None = None
    public_data: str | None = None
    width: int | None = None
    height: int | None = None
    allow_queries: bool | None = None
    disable_notification: bool | None = None


class EditMessageWidgetData(TelegramMethod[bool]):
    """editMessageWidgetData: новые данные виджета; запущенный виджет получает
    событие chatDataChanged и перерисовывается сам."""

    __returning__ = bool
    __api_method__ = "editMessageWidgetData"

    chat_id: int
    message_id: int
    chat_data: str | None = None
    public_data: str | None = None


class AnswerWidgetQuery(TelegramMethod[bool]):
    """answerWidgetQuery: ответ на TelegramWidget.request() — до 1024 байт,
    получает только спросивший виджет. Ответить надо за 15 секунд."""

    __returning__ = bool
    __api_method__ = "answerWidgetQuery"

    widget_query_id: str
    data: str | None = None


# --------------------------------------------------------------------------- #
# Дашборд
# --------------------------------------------------------------------------- #
DASH_EVENTS = 3          # сколько ближайших событий показывать
DASH_TITLE = 40          # длина названия события в данных
DASH_DAYS = 7            # окно дневника


_LEAD_DATE = re.compile(r"^\s*\d{1,2}\.\d{1,2}(?:\.\d{2,4})?\s*[-—:]?\s*")
_CUT = re.compile(r"[,;(]|[.:](?=\s|$)|\s[—-]\s")


def short_title(title: str, limit: int = DASH_TITLE) -> str:
    """Название события для карточки: в памяти это часто целая фраза с датой
    в начале («19.11.2026 финальный собес в Acme, 13:30 по Лондону…»).
    Дату срезаем (отсчёт и так виден), обрезаем по первой запятой или точке,
    первая буква — заглавная."""
    text = _LEAD_DATE.sub("", title).strip()
    m = _CUT.search(text)
    if m and m.start() >= 8:
        text = text[:m.start()]
    text = text.strip(" ,.;:—-")[:limit].rstrip()
    return (text[:1].upper() + text[1:]) if text else title[:limit]


def dashboard_data(now: datetime, tz: tzinfo,
                   events: list[tuple[str, datetime]],
                   diary: list[tuple[datetime, int | None]],
                   eq: tuple[int, int]) -> str:
    """Данные дашборда → компактный JSON для chat_data (≤1024 байт).

    u   — момент сборки (epoch, сек);
    ev  — ближайшие события [[название, epoch], …], только будущие, по времени;
    d   — средняя оценка дневника по дням, от старого к сегодня; -1 — нет ответов;
    n   — сколько пингов отвечено за окно, a — сколько было всего;
    eq  — [пройдено, всего] уроков в текущем круге.
    Не влезло — сначала укорачиваем названия, потом убираем дальние события.
    """
    future = sorted((e for e in events if e[1] > now), key=lambda e: e[1])
    ev = [[short_title(title), int(at.timestamp())] for title, at in future[:DASH_EVENTS]]

    today = now.astimezone(tz).date()
    days = [today - timedelta(days=DASH_DAYS - 1 - i) for i in range(DASH_DAYS)]
    scores: dict = {d: [] for d in days}
    asked = answered = 0
    for at, score in diary:
        day = at.astimezone(tz).date()
        if day not in scores:
            continue
        asked += 1
        if score is not None:
            answered += 1
            scores[day].append(score)
    d = [round(sum(v) / len(v), 1) if v else -1 for v in (scores[day] for day in days)]

    payload = {"u": int(now.timestamp()), "ev": ev, "d": d,
               "n": answered, "a": asked, "eq": list(eq)}

    def dump() -> str:
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    out = dump()
    while len(out.encode()) > CHAT_DATA_LIMIT and payload["ev"]:
        longest = max(payload["ev"], key=lambda e: len(e[0]))
        if len(longest[0]) > 16:
            longest[0] = longest[0][:len(longest[0]) - 8]
        else:
            payload["ev"].pop()
        out = dump()
    return out


# Шаблон без эмодзи (тест test_no_emoji_in_user_facing_code): значки — CSS.
# Цвета — из темы чата (--tg-theme-*), поэтому одинаково читается в светлой и
# тёмной. Только то, что точно есть в QuickJS-профиле: DOM, textContent,
# innerHTML с экранированием, canvas 2d.
DASHBOARD_HTML = r"""<style>
*{box-sizing:border-box;margin:0;padding:0}
.c{font-family:-apple-system,system-ui,sans-serif;color:var(--tg-theme-text-color,#111);padding:14px 14px 10px}
.h{display:flex;justify-content:space-between;align-items:baseline}
.t{font-size:18px;font-weight:800}
.u{font-size:11px;color:var(--tg-theme-hint-color,#888)}
.sec{margin-top:12px}
.lab{font-size:11px;font-weight:700;letter-spacing:.6px;text-transform:uppercase;color:var(--tg-theme-accent-text-color,#2481cc)}
.row{display:flex;justify-content:space-between;gap:10px;padding:6px 0;border-bottom:1px solid var(--tg-theme-section-separator-color,rgba(127,127,127,.2))}
.row:last-child{border-bottom:0}
.n{font-size:14px;font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.m{font-size:13px;font-weight:700;color:var(--tg-theme-link-color,#2481cc);white-space:nowrap}
.e{font-size:13px;color:var(--tg-theme-hint-color,#888);padding:6px 0}
canvas{display:block;width:100%;height:70px;margin-top:6px}
.wd{display:flex;margin-top:2px}
.wd span{flex:1;text-align:center;font-size:10px;color:var(--tg-theme-hint-color,#888)}
.s2{font-size:12px;color:var(--tg-theme-hint-color,#888);margin-top:4px}
.bar{height:8px;border-radius:5px;margin-top:8px;background:var(--tg-theme-secondary-bg-color,rgba(127,127,127,.2));overflow:hidden}
.fill{height:100%;width:0;border-radius:5px;background:var(--tg-theme-button-color,#2481cc)}
</style>
<div class="c">
<div class="h"><div class="t">Дашборд</div><div class="u" id="upd"></div></div>
<div class="sec"><div class="lab">Скоро</div><div id="ev"></div></div>
<div class="sec"><div class="lab">Дневник, 7 дней</div>
<canvas id="dg" width="320" height="70"></canvas><div class="wd" id="wd"></div>
<div class="s2" id="dsum"></div></div>
<div class="sec"><div class="lab">Прокачка EQ</div>
<div class="bar"><div class="fill" id="eqf"></div></div><div class="s2" id="eqt"></div></div>
</div>
<script>
var W=window.TelegramWidget;
var WD=['Вс','Пн','Вт','Ср','Чт','Пт','Сб'];
function $(i){return document.getElementById(i);}
function esc(s){return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');}
function pad(x){return (x<10?'0':'')+x;}
function data(){try{return JSON.parse((W&&W.chatData)||'null');}catch(e){return null;}}
function left(sec){
 var d=sec*1000-Date.now();
 if(d<=0)return 'сейчас';
 var m=Math.floor(d/60000),h=Math.floor(m/60),dd=Math.floor(h/24);
 if(dd>0)return dd+' д '+(h%24)+' ч';
 if(h>0)return h+' ч '+(m%60)+' мин';
 return m+' мин';
}
function col(v){return v<4?'#e5533d':(v<7?'#f0a531':'#3bb36a');}
function chart(d){
 var c=$('dg'),x=c.getContext('2d'),w=c.width,h=c.height,n=d.length,g=6,bw=(w-g*(n-1))/n;
 x.clearRect(0,0,w,h);
 for(var i=0;i<n;i++){
  var v=d[i],X=i*(bw+g);
  if(v<0){x.fillStyle='rgba(127,127,127,.25)';x.fillRect(X,h-3,bw,3);continue;}
  var bh=Math.max(4,(h-4)*v/10);
  x.fillStyle=col(v);x.fillRect(X,h-bh,bw,bh);
 }
}
function render(){
 var D=data();
 if(!D){$('ev').innerHTML='<div class="e">нет данных</div>';return;}
 var u=new Date(D.u*1000);
 $('upd').textContent='обновлено '+pad(u.getHours())+':'+pad(u.getMinutes());
 var ev='';
 for(var i=0;i<D.ev.length;i++){
  ev+='<div class="row"><span class="n">'+esc(D.ev[i][0])+'</span><span class="m">'+left(D.ev[i][1])+'</span></div>';
 }
 $('ev').innerHTML=ev||'<div class="e">ничего не запланировано</div>';
 chart(D.d);
 var wd='';
 for(var k=0;k<D.d.length;k++){wd+='<span>'+WD[new Date((D.u-(D.d.length-1-k)*86400)*1000).getDay()]+'</span>';}
 $('wd').innerHTML=wd;
 var s=0,c=0;for(var j=0;j<D.d.length;j++){if(D.d[j]>=0){s+=D.d[j];c++;}}
 $('dsum').textContent=c?('среднее '+(s/c).toFixed(1)+' из 10  ·  ответов '+D.n+' из '+D.a):'ответов за неделю нет';
 var done=D.eq[0],tot=D.eq[1]||1;
 $('eqf').style.width=Math.round(100*done/tot)+'%';
 $('eqt').textContent='пройдено '+done+' из '+tot+' уроков круга';
}
if(W&&W.onEvent){W.onEvent('chatDataChanged',render);}
render();
try{setInterval(render,60000);}catch(e){}
</script>"""
