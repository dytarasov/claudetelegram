"""Виджет утренней сводки НХЛ: шаблон, данные карточек и раскладка по виджетам.

Разделение на статику и живое. Статика — то, что известно утром и за день не
меняется: команды, время, оценка модели и её ожидаемый тотал. Она запекается
прямо в HTML. Живое — линия букмекера, счёт и статус
матча: лежит в chat_data (≤1024 байт) и правится editMessageWidgetData, а
виджет перерисовывается сам. Итоговая вероятность (смесь модели и рынка) и
шанс тотала считаются в JS из живых цифр — потому и текст разбора от рынка не
зависит.

Всё в одном виджете. HTML ограничен 4096 байт после zlib, поэтому в нём —
только табло (время или счёт, фаворит, линия, пик) и логика. Подробности
матча виджет запрашивает у бота по тапу (TelegramWidget.request → бот
отвечает answerWidgetQuery, до 1024 байт на матч, см. details()) и рисует
на месте: сравнение полосками, форма, вратари, лидеры, разбор, модель. Так в
одно сообщение влезает любой игровой день. Если табло всё же не влезет,
pack() разложит его на несколько виджетов (≤ MAX_PER_WIDGET матчей).
"""
from __future__ import annotations

import json
import re
import zlib
from datetime import datetime, tzinfo

from .widgets import CHAT_DATA_LIMIT, WIDGET_ZLIB_LIMIT

MAX_PER_WIDGET = 1        # по виджету на матч: виджет внутри не листается (13.11)
ZLIB_BUDGET = WIDGET_ZLIB_LIMIT - 96       # запас на погрешность сжатия сервера

# Клубы: название по-русски и основной цвет для значка.
TEAMS: dict[str, tuple[str, str]] = {
    "ANA": ("Анахайм", "#F47A38"), "BOS": ("Бостон", "#D9A400"), "BUF": ("Баффало", "#003087"),
    "CGY": ("Калгари", "#C8102E"), "CAR": ("Каролина", "#CE1126"), "CHI": ("Чикаго", "#CF0A2C"),
    "COL": ("Колорадо", "#6F263D"), "CBJ": ("Коламбус", "#002654"), "DAL": ("Даллас", "#006847"),
    "DET": ("Детройт", "#CE1126"), "EDM": ("Эдмонтон", "#FF4C00"), "FLA": ("Флорида", "#C8102E"),
    "LAK": ("Лос-Анджелес", "#555555"), "MIN": ("Миннесота", "#154734"),
    "MTL": ("Монреаль", "#AF1E2D"), "NSH": ("Нэшвилл", "#D9A400"), "NJD": ("Нью-Джерси", "#CE1126"),
    "NYI": ("Айлендерс", "#00539B"), "NYR": ("Рейнджерс", "#0038A8"), "OTT": ("Оттава", "#C52032"),
    "PHI": ("Филадельфия", "#F74902"), "PIT": ("Питтсбург", "#C99A00"),
    "SJS": ("Сан-Хосе", "#006D75"), "SEA": ("Сиэтл", "#3E8EA8"), "STL": ("Сент-Луис", "#002F87"),
    "TBL": ("Тампа", "#002868"), "TOR": ("Торонто", "#00205B"), "UTA": ("Юта", "#4F8FC9"),
    "VAN": ("Ванкувер", "#00205B"), "VGK": ("Вегас", "#A08650"), "WSH": ("Вашингтон", "#C8102E"),
    "WPG": ("Виннипег", "#041E42"),
}

WEEKDAYS = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
MONTHS = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа",
          "сентября", "октября", "ноября", "декабря"]


def team(abbr: str) -> tuple[str, str]:
    return TEAMS.get(abbr, (abbr, "#666666"))


def day_title(moment: datetime) -> str:
    return f"{WEEKDAYS[moment.weekday()]}, {moment.day} {MONTHS[moment.month - 1]}"


def rec(t: tuple[int, int, int]) -> str:
    return f"{t[0]}-{t[1]}-{t[2]}"


def state_code(state: str) -> int:
    """0 — не начался, 1 — идёт, 2 — закончен."""
    if state in ("LIVE", "CRIT"):
        return 1
    if state in ("FINAL", "OFF"):
        return 2
    return 0


ROW = 11                                   # длина живой строки, см. live_row


def live_row(state: str, home_score: int | None, away_score: int | None, odds,
             winline=None) -> list:
    """Живая строка матча для chat_data (0 — нет):
    [статус, счёт хозяев, счёт гостей,
     DK: победа хозяев, победа гостей, тотал, больше, меньше,
     Winline основное время: П1, X, П2]."""
    def r(x):
        return round(x, 2) if x else 0
    o, w = odds, winline
    return [state_code(state), home_score or 0, away_score or 0,
            r(o.ml_home) if o else 0, r(o.ml_away) if o else 0,
            (o.total_line or 0) if o else 0, r(o.over) if o else 0, r(o.under) if o else 0,
            r(w.reg_home) if w else 0, r(w.reg_draw) if w else 0, r(w.reg_away) if w else 0]


def live_data(rows: list[list], now: datetime) -> str:
    """Не влезло в 1024 байта — сначала убираем тоталы DK, потом всю линию DK,
    Winline (по нему пик) — последним."""
    for trim in (lambda r: r, lambda r: r[:5] + [0, 0, 0] + r[8:],
                 lambda r: r[:3] + [0] * 5 + r[8:], lambda r: r[:3] + [0] * (ROW - 3)):
        out = json.dumps({"u": int(now.timestamp()), "g": [trim(r) for r in rows]},
                         separators=(",", ":"))
        if len(out.encode()) <= CHAT_DATA_LIMIT:
            break
    return out


_TEMPLATE = r"""<style>
*{box-sizing:border-box;margin:0;padding:0}
.c{font-family:-apple-system,system-ui,sans-serif;color:var(--tg-theme-text-color,#111);padding:12px}
.h{display:flex;justify-content:space-between;align-items:baseline}
.t{font-size:18px;font-weight:800}.s,.ch,.ft,.n,.cl{font-size:11px;color:var(--tg-theme-hint-color,#888)}
.tbs{display:flex;gap:6px;margin:10px 0 8px}
.tb{flex:1;border:0;border-radius:9px;padding:7px 0;font:600 12px sans-serif;color:var(--tg-theme-hint-color,#888);background:var(--tg-theme-secondary-bg-color,rgba(127,127,127,.12))}
.tb.on{color:var(--tg-theme-button-text-color,#fff);background:var(--tg-theme-button-color,#2481cc)}
.best{font-size:13px;font-weight:700;padding:9px 10px;border-radius:10px;margin-bottom:8px;background:rgba(46,158,91,.14);color:#2e9e5b}
.g{border-radius:12px;padding:9px 10px;margin-bottom:8px;background:var(--tg-theme-secondary-bg-color,rgba(127,127,127,.09))}
.cd{display:flex;width:100%;align-items:center;gap:10px;border:0;background:none;color:inherit;font:inherit;text-align:left}
.tm{min-width:42px;font-size:13px;font-weight:700}.lv{color:#e5533d}
.ts{flex:1;display:block}
.tr{display:flex;align-items:center;padding:2px 0;font-size:14px}.fv{font-weight:700}
.nm{flex:1}.sc{font-weight:800}
.b{display:inline-block;min-width:34px;text-align:center;color:#fff;font-size:10px;font-weight:800;border-radius:5px;padding:2px 0;margin-right:7px}
.br,.cb{display:flex;border-radius:3px;overflow:hidden}.br{height:4px;margin:7px 0}
.br i,.cb i{display:block}
.od{display:flex;flex-wrap:wrap;gap:5px;font-size:12px}
.pl{padding:3px 7px;border-radius:7px;background:var(--tg-theme-bg-color,#fff)}.pl.on{background:#2e9e5b;color:#fff}
.pk{margin-top:6px;font-size:12px;font-weight:700;color:#2e9e5b}
.od+.od{margin-top:4px}.bk{font-size:10px;font-weight:800;width:20px;padding-top:4px}
.nw{font-size:12px;margin-bottom:6px}.wn{margin:0;background:rgba(224,160,48,.13)}
.dt{margin-top:9px;border-top:1px solid var(--tg-theme-section-separator-color,rgba(127,127,127,.2));padding-top:8px;font-size:12px}
.cp,.kv{display:flex;align-items:center;gap:6px;padding:3px 0}
.cl{flex:0 0 84px}
.v{flex:0 0 32px;text-align:center}.w{font-weight:800}
.cb{flex:1;height:6px}.kv span{flex:1}
.fm{display:inline-block;width:6px;height:6px;border-radius:2px;margin-right:1px}
.nt{margin-top:6px}.ml,.wn{margin-top:7px;padding:7px;border-radius:8px;line-height:1.45}
.ml{background:var(--tg-theme-bg-color,#fff);color:var(--tg-theme-link-color,#2481cc);font-weight:600}
</style>
<div class="c"><div class="h"><div class="t">НХЛ · __TITLE__</div><div class="s">__SUB__</div></div><div id="L"></div>
<div class="ft">Тап — подробности. W — Winline, осн. время; DK — DraftKings. Беру от +3%, перевес не доказан.</div></div>
<script>
var W=window.TelegramWidget,G=__GAMES__,MW=__MW__,ID=__ID__,O={},C={},N={},F=0;
function E(s){return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');}
function DD(){try{return JSON.parse((W&&W.chatData)||'null');}catch(e){return null;}}
function dv(a,b){if(!a||!b||a<=1||b<=1)return null;var x=1/a,y=1/b;return x/(x+y);}
function po(l,n){var p=Math.exp(-l),s=p;for(var k=1;k<=Math.floor(n);k++){p=p*l/k;s+=p;}return 1-s;}
function P(x){return Math.round(x*100)+'%';}
function f2(x){return x?x.toFixed(2):'-';}
function bd(t){return '<span class="b" style="background:'+t[2]+'">'+t[0]+'</span>';}
function hm(g){return (g.r[0]+.52*g.r[1])/100;}
function pb(g,d){var m=dv(d[3],d[4]),q=hm(g);return m==null?q:MW*m+(1-MW)*q;}
function w3(d){if(!(d[8]>1&&d[9]>1&&d[10]>1))return null;var a=1/d[8],x=1/d[9],c=1/d[10],s=a+x+c;return [a/s,x/s,c/s];}
function p3(g,d){var m=w3(d),r=g.r,o=[];for(var j=0;j<3;j++){var q=r[j]/100;o.push(m?MW*m[j]+(1-MW)*q:q);}return o;}
function pk(g,d){var b=null;
function t(k,l,o,q,bk){var ev=q*o-1;if(o&&ev>=0.03&&(!b||ev>b.ev))b={k:k,l:l,o:o,ev:ev,b:bk};}
if(d[8]){var p=p3(g,d);t('w1','П1 '+g.h[1],d[8],p[0],'Winline');t('wx','ничья',d[9],p[1],'Winline');t('w2','П2 '+g.a[1],d[10],p[2],'Winline');}
else{var q=pb(g,d);t('1','П1 '+g.h[1]+' (с ОТ)',d[3],q,'DraftKings');t('2','П2 '+g.a[1]+' (с ОТ)',d[4],1-q,'DraftKings');}
return b;}
function ks(k){return E(k.l)+', '+f2(k.o)+' у '+k.b+' · +'+Math.round(k.ev*100)+'%';}
function pl(l,o,k,key){return '<span class="pl'+(k&&k.k==key?' on':'')+'">'+l+' <b>'+f2(o)+'</b></span>';}
function fm(f){var s='';for(var k=0;k<f.length;k++){s+='<span class="fm" style="background:'+(f[k]=='W'?'#2e9e5b':f[k]=='O'?'#e0a030':'#d9534f')+'"></span>';}return s||'-';}
function cmp(l,a,b,lo,f,g){var x=lo?b:a,y=lo?a:b;
return '<div class="cp"><span class="cl">'+l+'</span><span class="v'+(x>y?' w':'')+'">'+f(a)+'</span><span class="cb"><i style="width:'+Math.round(100*x/((x+y)||1))+'%;background:'+g.h[2]+'"></i><i style="flex:1;background:'+g.a[2]+'"></i></span><span class="v'+(y>x?' w':'')+'">'+f(b)+'</span></div>';}
function kv(l,a,b){return '<div class="kv"><span class="cl">'+l+'</span><span>'+a+'</span><span>'+b+'</span></div>';}
function rw(r,g){var t=function(x){return (x/10).toFixed(1);},q=function(x){return x+'%';};
return r[0]=='c'?cmp(r[1],r[2],r[3],r[4],r[5]?q:t,g):r[0]=='f'?kv(r[1],fm(r[2])+' '+E(r[3]),fm(r[4])+' '+E(r[5])):r[0]=='k'?kv(r[1],E(r[2]),E(r[3])):'<div class="nt">'+E(r[1])+'</div>';}
function det(i,g,d){var c=C[i];
if(c==1)return '<div class="dt n">загружаю...</div>';
if(!c||c==2)return '<div class="dt n">подробности недоступны</div>';
var p=pb(g,d),m=dv(d[3],d[4]),w=N[i],s='<div class="dt">'+(w&&w.w?'<div class="wn">'+E(w.w)+'</div>':'');
for(var j=0;j<c.R.length;j++)s+=rw(c.R[j],g);
s+='<div class="nt">'+E(c.q)+'</div><div class="ml">Победа с ОТ: модель '+P(hm(g))+' · рынок '+(m==null?'-':P(m))+' · итог '+P(p);
var r3=p3(g,d);s+='<br>П1/X/П2: '+P(r3[0])+' '+P(r3[1])+' '+P(r3[2])+', в Winline брать от '+f2(1.03/r3[0])+' '+f2(1.03/r3[1])+' '+f2(1.03/r3[2]);
s+='<br>Счёт ~'+c.e[0]+':'+c.e[1];
if(d[5]){m=dv(d[6],d[7]);s+='<br>ТБ '+d[5]+': модель '+P(po(g.x,d[5]))+(m==null?'':' · рынок '+P(m));}
return s+'</div></div>';}
function card(i,g,d,k){var h=g.h,a=g.a,p=pb(g,d);
var tm=d[0]==0?g.t:d[0]==1?'<span class="lv">LIVE</span>':'итог',sc=d[0]?[d[1],d[2]]:[P(p),P(1-p)];
var s='<div class="g"><button class="cd" onclick="tg('+i+')"><span class="tm">'+tm+'</span><span class="ts">'
+'<span class="tr'+(p>=0.5?' fv':'')+'">'+bd(h)+'<span class="nm">'+E(h[1])+'</span><span class="sc">'+sc[0]+'</span></span>'
+'<span class="tr'+(p<0.5?' fv':'')+'">'+bd(a)+'<span class="nm">'+E(a[1])+'</span><span class="sc">'+sc[1]+'</span></span></span>'
+'<span class="ch">'+(O[i]?'&#9650;':'&#9660;')+'</span></button>'
+'<div class="br"><i style="width:'+P(p)+';background:'+h[2]+'"></i><i style="flex:1;background:'+a[2]+'"></i></div>';
var hk=N[i]&&N[i].k;if(hk)s+='<div class="nw">'+E(hk)+'</div>';
if(d[8])s+='<div class="od"><span class="bk">W</span>'+pl('П1',d[8],k,'w1')+pl('X',d[9],k,'wx')+pl('П2',d[10],k,'w2')+'</div>';
if(d[3])s+='<div class="od"><span class="bk">DK</span>'+pl('П1',d[3],k,'1')+pl('П2',d[4],k,'2')+(d[5]?pl('ТБ'+d[5],d[6]):'')+'</div>';
if(k)s+='<div class="pk">Я бы взял: '+ks(k)+'</div>';else if(!d[0]&&(d[3]||d[8]))s+='<div class="pk n">пропуск</div>';
if(O[i])s+=det(i,g,d);
return s+'</div>';}
function tb(n,l){return '<button class="tb'+(F==n?' on':'')+'" onclick="F='+n+';rn()">'+l+'</button>';}
function rn(){var D=DD(),s='',b=null,bi=0,np=0,nl=0;
for(var i=0;i<G.length;i++){var d=(D&&D.g&&D.g[i])||[0,0,0,0,0,0,0,0,0,0,0],k=d[0]==0&&(d[3]||d[8])?pk(G[i],d):null;
if(k){np++;if(!b||k.ev>b.ev){b=k;bi=i;}}if(d[0])nl++;
if((F==1&&!k)||(F==2&&!d[0]))continue;s+=card(i,G[i],d,k);}
document.getElementById('L').innerHTML=(G.length>1?'<div class="tbs">'+tb(0,'Все '+G.length)+tb(1,'Взял бы '+np)+tb(2,'Идут и итоги '+nl)+'</div>':'')
+(b&&G.length>1?'<div class="best">Я бы взял сегодня: '+ks(b)+'</div>':'')+(s||'<div class="nt n">пусто</div>');}
function rq(S,i,x){if(S[i])return;if(!(W&&W.request)){S[i]=2;return;}S[i]=1;W.request('n:'+(ID+G[i].id)+x).then(function(r){try{S[i]=JSON.parse(r.result);}catch(e){S[i]=2;}rn();},function(){S[i]=2;rn();});}
function tg(i){rq(C,i,'');O[i]=!O[i];rn();}
if(W&&W.onEvent){W.onEvent('chatDataChanged',rn);}
for(var j=0;j<G.length;j++)rq(N,j,'w');
rn();
</script>"""


def _minify(html: str) -> str:
    """Шаблон написан читаемо, а в виджет уходит сжатым: лимит 4096 байт после
    zlib, и каждый сэкономленный байт шаблона — место для карточек."""
    css, rest = html.split("</style>", 1)
    css = re.sub(r"\s*\n\s*", "", css)
    css = re.sub(r"\s*([{};:,])\s*", r"\1", css)
    head, script = rest.split("<script>", 1)
    script = "\n".join(line.strip() for line in script.splitlines() if line.strip())
    return css + "</style>" + re.sub(r">\s+<", "><", head.strip()) + "<script>" + script


_MIN_TEMPLATE: str | None = None


def render(title: str, subtitle: str, games: list[dict], market_weight: float) -> str:
    global _MIN_TEMPLATE
    if _MIN_TEMPLATE is None:
        _MIN_TEMPLATE = _minify(_TEMPLATE)
    # id матчей длинные и почти одинаковые (2026020310…) — в данных храним
    # разницу с наименьшим, а базу кладём в шаблон одной константой.
    base = min((g["id"] for g in games if "id" in g), default=0)
    games = [dict(g, id=g["id"] - base) if "id" in g else g for g in games]
    payload = json.dumps(games, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    return (_MIN_TEMPLATE.replace("__TITLE__", title).replace("__SUB__", subtitle)
            .replace("__MW__", str(market_weight)).replace("__ID__", str(base))
            .replace("__GAMES__", payload))


def _fits(html: str) -> bool:
    return len(zlib.compress(html.encode(), 9)) <= ZLIB_BUDGET


def pack(title: str, games: list[dict], market_weight: float) -> list[tuple[str, list[int]]]:
    """Разложить карточки по виджетам: подряд, пока влезает по лимиту zlib и
    MAX_PER_WIDGET. Возвращает [(html, индексы матчей)] — индексы нужны, чтобы
    собрать каждому виджету его кусок живых данных."""
    chunks: list[list[int]] = []
    current: list[int] = []
    for i in range(len(games)):
        trial = current + [i]
        html = render(title, "", [games[j] for j in trial], market_weight)
        if len(trial) > MAX_PER_WIDGET or (current and not _fits(html)):
            chunks.append(current)
            current = [i]
        else:
            current = trial
    if current:
        chunks.append(current)
    # Жадно выходит «14 + 2» — некрасиво. Если делить всё же пришлось, делим
    # поровну, когда ровные куски тоже влезают.
    if len(chunks) > 1:
        k, n = len(chunks), len(games)
        size = -(-n // k)
        even = [list(range(i, min(i + size, n))) for i in range(0, n, size)]
        if all(_fits(render(title, "", [games[j] for j in idx], market_weight)) for idx in even):
            chunks = even
    total = len(chunks)
    out = []
    for n, idx in enumerate(chunks, 1):
        sub = "время Пхукета" + (f" · {n}/{total}" if total > 1 else "")
        out.append((render(title, sub, [games[j] for j in idx], market_weight), idx))
    return out


DETAILS_LIMIT = 1024

# Подписи строк подробностей живут здесь, а не в шаблоне: так виджет держит
# только короткий рисовальщик (rw), а место под лимитом zlib уходит на матчи.
_COMPARE = (("Голы за", 0, 0), ("Пропускают", 1, 0), ("Броски за", 0, 0),
            ("Броски против", 1, 0), ("Большинство", 0, 1), ("Меньшинство", 0, 1),
            ("Вбрасывания", 0, 1))


def details(*, n: list[int], form: tuple[str, str], streak: tuple[str, str],
            record: tuple[str, str], l10: tuple[str, str], split: tuple[str, str],
            goalie: tuple[str, str], leaders: tuple[str, str], scratches: str, h2h: str,
            analysis: str, expected: tuple[float, float]) -> str:
    """Подробности матча — ответ виджету на тап (answerWidgetQuery, ≤1024 байт).

    R — строки по порядку: ["c", подпись, хозяева, гости, меньше-лучше, проценты]
    — полоска сравнения; ["f", …] — форма с серией; ["k", подпись, хозяева,
    гости] — пара значений; ["t", текст] — строка текста. n — числа для полосок:
    голы за/пропущено и броски за/против за игру ×10, большинство/меньшинство/
    вбрасывания в процентах — парами хозяева/гости. q — разбор, e — ожидаемый
    счёт. Не влезло в 1024 байта — укорачиваем разбор, потом лидеров и
    не заявленных.
    """
    def rows(lead: tuple[str, str], scr: str) -> list:
        out: list = [["c", label, n[2 * k], n[2 * k + 1], lo, pct]
                     for k, (label, lo, pct) in enumerate(_COMPARE)]
        out += [["f", "Форма", form[0], streak[0], form[1], streak[1]],
                ["k", "Баланс", *record], ["k", "10 игр", *l10], ["k", "Дом / выезд", *split],
                ["k", "Вратарь", *goalie]]
        if any(lead):
            out.append(["k", "Лидеры", *lead])
        if scr:
            out.append(["t", f"Не заявлены: {scr}"])
        if h2h:
            out.append(["t", f"Очные: {h2h}"])
        return out

    lead, scr = list(leaders), scratches
    payload = {"R": rows(tuple(lead), scr), "q": analysis,
               "e": [round(expected[0], 1), round(expected[1], 1)]}

    def dump() -> str:
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    out = dump()
    while len(out.encode()) > DETAILS_LIMIT and len(payload["q"]) > 40:
        cut = payload["q"][:max(40, len(payload["q"]) - 60)]
        payload["q"] = cut.rsplit(". ", 1)[0] + "." if ". " in cut else cut + "…"
        out = dump()
    while len(out.encode()) > DETAILS_LIMIT and (any(lead) or scr):
        lead, scr = [", ".join(x.split(", ")[:-1]) for x in lead], ""
        payload["R"] = rows(tuple(lead), scr)
        out = dump()
    return out


def news(headline: str, text: str) -> str:
    """Ресёрч к матчу — отдельный ответ виджету (запрос «<id>w»): k — главное
    строкой на плитку, w — 2–3 предложения наверху подробностей. Виджет
    спрашивает его сразу при открытии, поэтому в HTML новости не лежат."""
    payload = {"k": headline, "w": text}

    def dump() -> str:
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    out = dump()
    while len(out.encode()) > DETAILS_LIMIT and len(payload["w"]) > 40:
        payload["w"] = payload["w"][:len(payload["w"]) - 30].rstrip() + "…"
        out = dump()
    return out


# --------------------------------------------------------------------------- #
# Финальный виджет дня — «Экспресс» (просьба хозяина 13.11: «решай сам, какой
# я буду заливать на удачу копейки»). Ноги собирает JS из той же живой линии
# Winline, что у карточек, поэтому экспресс сам пересобирается, пока линия
# двигается, и ноги с начавшихся матчей выпадают. Два варианта на кнопках:
#   «Надёжный»  — 3 фаворита с кэфом 1.40–2.20, самые вероятные;
#   «На удачу»  — 4 исхода с кэфом 1.80–3.60, наименьшая потеря по ожиданию.
# Ничьи не берём: в экспрессе это лотерея. Ниже — лучшие одиночные: «беру»
# от +3%, «на грани» от 0 до +3%. Ожидание экспресса почти всегда минус
# (маржа умножается на каждую ногу) — так и пишем.
# --------------------------------------------------------------------------- #
_EXPRESS = r"""<style>
*{box-sizing:border-box;margin:0;padding:0}
.c{font-family:-apple-system,system-ui,sans-serif;color:var(--tg-theme-text-color,#111);padding:12px}
.h{display:flex;justify-content:space-between;align-items:baseline}.t{font-size:18px;font-weight:800}
.s,.n{font-size:11px;color:var(--tg-theme-hint-color,#888)}
.tbs{display:flex;gap:6px;margin:10px 0}
.tb{flex:1;border:0;border-radius:9px;padding:9px 0;font:700 13px sans-serif;color:var(--tg-theme-hint-color,#888);background:var(--tg-theme-secondary-bg-color,rgba(127,127,127,.12))}
.tb.on{color:var(--tg-theme-button-text-color,#fff);background:var(--tg-theme-button-color,#2481cc)}
.box{border-radius:12px;padding:10px;background:var(--tg-theme-secondary-bg-color,rgba(127,127,127,.09))}
.lg{display:flex;justify-content:space-between;gap:8px;padding:6px 0;font-size:14px;border-bottom:1px solid var(--tg-theme-section-separator-color,rgba(127,127,127,.2))}
.lg b{white-space:nowrap}.tot{display:flex;justify-content:space-between;margin-top:8px;font-size:15px;font-weight:800}
.lab{margin:12px 0 4px;font-size:11px;font-weight:700;letter-spacing:.6px;text-transform:uppercase;color:var(--tg-theme-accent-text-color,#2481cc)}
.ok{color:#2e9e5b}
</style>
<div class="c"><div class="h"><div class="t">Экспресс · __TITLE__</div><div class="s">Winline</div></div>
<div id="L"></div><div class="n" style="margin-top:10px">На удачу и копейки: маржа умножается на каждую ногу, ожидание экспресса почти всегда в минусе.</div></div>
<script>
var W=window.TelegramWidget,G=__GAMES__,MW=__MW__,F=0;
function E(s){return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');}
function DD(){try{return JSON.parse((W&&W.chatData)||'null');}catch(e){return null;}}
function f2(x){return x.toFixed(2);}
function pc(x){return (x>0?'+':'')+Math.round(x*100)+'%';}
function legs(){var D=DD(),o=[];
for(var i=0;i<G.length;i++){var g=G[i],d=D&&D.g&&D.g[i];if(!d||d[0]||!(d[8]>1&&d[9]>1&&d[10]>1))continue;
var a=1/d[8],x=1/d[9],c=1/d[10],s=a+x+c,q=[a/s,x/s,c/s];
for(var j=0;j<3;j++){var p=MW*q[j]+(1-MW)*g.r[j]/100,od=d[8+j];
o.push({i:i,l:(j==0?'П1 '+g.h+' (с '+g.a+')':j==1?'ничья '+g.h+' — '+g.a:'П2 '+g.a+' (у '+g.h+')'),o:od,p:p,ev:p*od-1,x:j==1});}}
return o;}
function pick(o,lo,hi,n,key){var c=o.filter(function(z){return !z.x&&z.o>=lo&&z.o<=hi;}).sort(function(a,b){return b[key]-a[key];}),u={},r=[];
for(var k=0;k<c.length&&r.length<n;k++){if(u[c[k].i])continue;u[c[k].i]=1;r.push(c[k]);}return r;}
function tb(n,l){return '<button class="tb'+(F==n?' on':'')+'" onclick="F='+n+';rn()">'+l+'</button>';}
function rn(){var o=legs(),s=tb(0,'Надёжный')+tb(1,'На удачу');
var e=F==0?pick(o,1.4,2.2,3,'p'):pick(o,1.8,3.6,4,'ev'),b='<div class="box">';
if(e.length<2){b+='<div class="n">мало матчей с линией Winline</div>';}
else{var K=1,P=1;for(var i=0;i<e.length;i++){K*=e[i].o;P*=e[i].p;b+='<div class="lg"><span>'+E(e[i].l)+'</span><b>'+f2(e[i].o)+'</b></div>';}
b+='<div class="tot"><span>Кэф '+f2(K)+'</span><span>шанс '+Math.round(P*100)+'%</span></div><div class="n" style="margin-top:4px">ожидание '+pc(P*K-1)+' · с 100 ₽ — '+Math.round(100*K)+' ₽</div>';}
b+='</div>';
var t=o.filter(function(z){return z.ev>=0;}).sort(function(a,b){return b.ev-a.ev;}).slice(0,4),q='';
for(var j=0;j<t.length;j++)q+='<div class="lg"><span>'+(t[j].ev>=.03?'<b class="ok">беру</b> ':'<span class="n">на грани</span> ')+E(t[j].l)+'</span><b>'+f2(t[j].o)+' · '+pc(t[j].ev)+'</b></div>';
document.getElementById('L').innerHTML='<div class="tbs">'+s+'</div>'+b+'<div class="lab">Одиночные</div>'+(q||'<div class="n">плюсовых исходов нет — всё в минусе после маржи</div>');}
if(W&&W.onEvent){W.onEvent('chatDataChanged',rn);}
rn();
</script>"""


def render_express(title: str, games: list[dict], market_weight: float) -> str:
    """Финальный виджет дня. games — карточки в порядке живых строк chat_data;
    от карточки нужны только названия и исходы модели."""
    slim = [{"h": g["h"][1], "a": g["a"][1], "r": g["r"]} for g in games]
    payload = json.dumps(slim, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    return (_minify(_EXPRESS).replace("__TITLE__", title).replace("__MW__", str(market_weight))
            .replace("__GAMES__", payload))


# --------------------------------------------------------------------------- #
# Запасной путь: Telegram может отказать в новых виджетах
# (INPUT_MEDIA_WIDGET_NOT_ALLOWED — так было утром 14.11). Тогда та же сводка
# уходит rich-сообщением: по матчу на блок, пик и экспресс посчитаны здесь по
# тем же правилам, что в JS виджетов.
# --------------------------------------------------------------------------- #
def _blend3(r: list[int], wl, mw: float) -> list[float] | None:
    if not (wl and wl.reg_home and wl.reg_draw and wl.reg_away):
        return None
    raw = [1 / wl.reg_home, 1 / wl.reg_draw, 1 / wl.reg_away]
    s = sum(raw)
    return [mw * raw[j] / s + (1 - mw) * r[j] / 100 for j in range(3)]


EV_TAKE = 0.03            # ожидание, с которого одиночный пик — «Я бы взял»


def picks(games: list[dict], mw: float) -> tuple[dict[int, dict], list[dict]]:
    """Пики по линии Winline (осн. время) — то, что сводка советует.

    Возвращает лучший исход по каждому ещё не начавшемуся матчу
    ({id: {"s": home|draw|away, "l", "o", "p", "ev"}}; взят, если ev ≥ EV_TAKE)
    и экспрессы ([{"name", "legs": [{"g", "s", "l", "o", "p"}], "o", "p"}]).
    Одни правила для текста сводки и для записи пиков на сверку после игр."""
    best: dict[int, dict] = {}
    legs: list[dict] = []
    for g in games:
        d, wl = g["data"], g["wl"]
        p = _blend3(d["r"], wl, mw)
        if not p or state_code(g["state"]) != 0:
            continue
        home, away = d["h"][1], d["a"][1]
        opts = [{"g": d["id"], "s": "home", "l": "П1 " + home, "o": wl.reg_home, "p": p[0]},
                {"g": d["id"], "s": "draw", "l": f"ничья {home} — {away}", "o": wl.reg_draw, "p": p[1]},
                {"g": d["id"], "s": "away", "l": "П2 " + away, "o": wl.reg_away, "p": p[2]}]
        top = max(opts, key=lambda o: o["p"] * o["o"])
        best[d["id"]] = dict(top, ev=top["p"] * top["o"] - 1)
        legs += [opts[0], opts[2]]

    def choose(lo: float, hi: float, n: int, key) -> list[dict]:
        seen, res = set(), []
        for leg in sorted((x for x in legs if lo <= x["o"] <= hi), key=key, reverse=True):
            if leg["g"] not in seen:
                seen.add(leg["g"])
                res.append(leg)
            if len(res) == n:
                break
        return res

    express = []
    for name, chosen in (("Надёжный", choose(1.4, 2.2, 3, lambda x: x["p"])),
                         ("На удачу", choose(1.8, 3.6, 4, lambda x: x["p"] * x["o"]))):
        if len(chosen) < 2:
            continue
        k = p = 1.0
        for leg in chosen:
            k, p = k * leg["o"], p * leg["p"]
        express.append({"name": name, "legs": chosen, "o": k, "p": p})
    return best, express


def rich_digest(title: str, games: list[dict], mw: float) -> str:
    """games — [{"data", "news", "wl", "dk", "state"}]: карточка, ресёрч
    (json k/w или ""), линия Winline и DraftKings, статус матча."""
    out = [f"## НХЛ · {title}", "_время Пхукета · W — Winline, осн. время; DK — DraftKings_", ""]
    best, express = picks(games, mw)
    for g in games:
        d, wl, dk = g["data"], g["wl"], g["dk"]
        home, away = d["h"][1], d["a"][1]
        news = json.loads(g["news"]) if g["news"] else {}
        out.append(f"### {d['t']} · {home} — {away}")
        if news.get("k"):
            out.append(f"**{news['k']}**")
        if news.get("w"):
            out.append(news["w"])
        line = []
        if wl and wl.reg_home:
            line.append(f"W: П1 {wl.reg_home:.2f} · X {wl.reg_draw:.2f} · П2 {wl.reg_away:.2f}")
        if dk and dk.ml_home:
            line.append(f"DK: П1 {dk.ml_home:.2f} · П2 {dk.ml_away:.2f}"
                        + (f" · ТБ {dk.total_line} {dk.over:.2f}" if dk.total_line and dk.over else ""))
        if line:
            out.append(" | ".join(line))
        b = best.get(d["id"])
        if b:
            label = "ничья" if b["s"] == "draw" else b["l"]
            out.append(f"Я бы взял: **{label}, {b['o']:.2f}** · {b['ev']:+.0%}" if b["ev"] >= EV_TAKE
                       else f"пропуск (лучшее: {label} {b['o']:.2f} · {b['ev']:+.0%})")
        out.append(f"Модель: П1/X/П2 {d['r'][0]}/{d['r'][1]}/{d['r'][2]}%, тотал ~{d['x']}")
        out.append("")

    for e in express:
        out.append(f"### Экспресс «{e['name']}»")
        out += [f"- {leg['l']} — {leg['o']:.2f}" for leg in e["legs"]]
        out.append(f"**Кэф {e['o']:.2f}**, шанс {e['p']:.0%}, ожидание {e['p'] * e['o'] - 1:+.0%}")
        out.append("")
    out.append("_Виджеты Telegram сейчас не принимает — сводка текстом. Перевес модели не доказан._")
    return "\n".join(out)


# --------------------------------------------------------------------------- #
# Итоги пиков — после того как сыграны все матчи суток сводки.
# --------------------------------------------------------------------------- #
_MARK = {"win": "зашёл", "loss": "мимо", "void": "возврат"}


def _units(x: float) -> str:
    return f"{x:+.2f}".replace("-", "−") + " ед."


def picks_report(title: str, picks: list[dict], totals: dict) -> str:
    """picks — [{"kind", "price", "result", "legs": [{"l", "o", "hit", "score"}]}]
    (hit: True/False/None — не сыгран); totals — счёт за всё время."""
    out = [f"## НХЛ · итоги пиков · {title}", "",
           "| Пик | Кэф | Счёт | Итог |", "|---|:-:|:-:|:-:|"]
    singles = [p for p in picks if p["kind"] == "single"]
    for p in singles:
        leg = p["legs"][0]
        out.append(f"| {leg['l']} | {p['price']:.2f} | {leg.get('score') or '—'} | {_MARK.get(p['result'], '—')} |")
    for p in (p for p in picks if p["kind"] != "single"):
        out.append(f"| **Экспресс «{p['kind']}»** | {p['price']:.2f} | — | {_MARK.get(p['result'], '—')} |")
        for leg in p["legs"]:
            hit = {True: "да", False: "нет"}.get(leg.get("hit"), "—")
            out.append(f"| ↳ {leg['l']} | {leg['o']:.2f} | {leg.get('score') or '—'} | {hit} |")
    done = [p for p in picks if p["result"] in ("win", "loss")]
    won = sum(p["result"] == "win" for p in done)
    profit = sum(p["price"] - 1 if p["result"] == "win" else -1 for p in done)
    out += ["", f"**День:** {won} из {len(done)} · {_units(profit)}"]
    if totals.get("n"):
        since = totals["since"].strftime("%d.%m") if totals.get("since") else ""
        out.append(f"**Всего с {since}:** {totals['won']} из {totals['n']} · {_units(float(totals['profit']))}")
    out.append("_Ставка 1 ед. на каждый пик, линия Winline на момент сводки, исход основного времени._")
    return "\n".join(out)
