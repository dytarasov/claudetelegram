-- Журнал ставок.
--
-- Зачем вообще хранить, а не просто считать прогноз каждый раз. Ставка без
-- записи — это ставка, про которую через месяц известно только «вроде был
-- плюс». А главный вопрос здесь ровно один: есть ли у нас преимущество или мы
-- ловим дисперсию. Ответить на него можно только по полному журналу — включая
-- те ставки, которые проиграли, и те, которые не были сделаны.
--
-- Отдельно про closing_price. Итог по прибыли на сотне ставок не значит почти
-- ничего: разброс перекрывает любой реальный перевес. А вот сравнение нашей
-- цены с ценой рынка перед стартом (closing line value) отвечает на тот же
-- вопрос в разы быстрее — если мы систематически берём коэффициент выше
-- закрытия, преимущество настоящее, даже когда счёт пока в минусе. Поэтому
-- колонка заполняется отдельным проходом уже после старта матча.
CREATE TABLE IF NOT EXISTS bets (
    id             bigserial PRIMARY KEY,
    chat_id        bigint      NOT NULL,
    league         text        NOT NULL,
    match_key      text        NOT NULL,        -- идентификатор матча у источника
    match_title    text        NOT NULL,        -- «Динамо М — Барыс», для человека
    starts_at      timestamptz NOT NULL,
    pick           text        NOT NULL,        -- home | draw | away
    price          double precision NOT NULL,   -- коэффициент, по которому встали
    stake          double precision NOT NULL,   -- рубли
    fair_prob      double precision NOT NULL,   -- наша вероятность на момент ставки
    market_price   double precision,            -- средний рынок на момент ставки
    edge           double precision NOT NULL DEFAULT 0,  -- ожидание на рубль
    status         text        NOT NULL DEFAULT 'open',  -- open|won|lost|void
    payout         double precision,            -- сколько вернулось, вместе со ставкой
    settled_at     timestamptz,
    closing_price  double precision,            -- рынок перед стартом: проверка CLV
    note           text,
    created_at     timestamptz NOT NULL DEFAULT now()
);

-- Открытые ставки читаются на каждом показе экрана, поэтому им свой индекс.
CREATE INDEX IF NOT EXISTS bets_open_idx ON bets (chat_id, starts_at) WHERE status = 'open';
CREATE INDEX IF NOT EXISTS bets_recent_idx ON bets (chat_id, id DESC);

-- Один и тот же исход одного матча дважды не ставим: это не ошибка ввода, а
-- типичный способ незаметно удвоить риск, когда прогноз пересчитался и матч
-- снова попал в выдачу.
CREATE UNIQUE INDEX IF NOT EXISTS bets_once_idx ON bets (chat_id, match_key, pick);
