-- Пики сводки НХЛ на сверку после игр (просьба хозяина 02.12.2026: «смотреть,
-- прошли ли твои ставки»). Пишется то, что сводка советовала: одиночные
-- «Я бы взял» и экспрессы, по линии Winline на основное время. Ставок бот не
-- делает — это счёт попаданий, а не банк.
CREATE TABLE IF NOT EXISTS nhl_picks (
    id          bigserial   PRIMARY KEY,
    day         date        NOT NULL,     -- сутки сводки (дата начала окна, Пхукет)
    kind        text        NOT NULL,     -- single | название экспресса
    legs        jsonb       NOT NULL,     -- [{"g": game_id, "s": home|draw|away, "l": подпись, "o": кэф}]
    price       real        NOT NULL,     -- кэф пика (у экспресса — произведение)
    prob        real        NOT NULL,     -- оценка шанса на момент сводки
    result      text,                     -- win | loss | void; NULL — ещё не рассчитан
    created_at  timestamptz NOT NULL DEFAULT now(),
    settled_at  timestamptz,
    UNIQUE (day, kind, legs)
);
CREATE INDEX IF NOT EXISTS nhl_picks_open_idx ON nhl_picks (day) WHERE result IS NULL;
