-- Утренняя сводка НХЛ: прогноз модели и сбор коэффициентов.
--
-- nhl_games — по строке на матч: что сказала модель утром и чем матч кончился.
-- Вместе со снимками линии это позволяет потом честно сравнить модель с
-- рынком (Брайер, CLV), а не верить ей на слово.
CREATE TABLE IF NOT EXISTS nhl_games (
    game_id      bigint PRIMARY KEY,
    starts_at    timestamptz NOT NULL,
    home         text        NOT NULL,
    away         text        NOT NULL,
    p_model_home real,                 -- победа хозяев с учётом ОТ, модель
    exp_home     real,                 -- ожидаемые голы
    exp_away     real,
    home_goals   integer,              -- итог (с ОТ/буллитами), NULL — не сыгран
    away_goals   integer,
    last_period  text,                 -- REG | OT | SO
    updated_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS nhl_games_start_idx ON nhl_games (starts_at);

-- nhl_odds — снимки предматчевой линии во времени. Пишется только до начала
-- матча и только при изменении цены; последний снимок перед стартом — линия
-- закрытия.
CREATE TABLE IF NOT EXISTS nhl_odds (
    id          bigserial PRIMARY KEY,
    game_id     bigint      NOT NULL,
    taken_at    timestamptz NOT NULL DEFAULT now(),
    source      text        NOT NULL,  -- кто дал линию: dk (DraftKings, партнёр НХЛ в США)
    ml_home     real,
    ml_away     real,
    total_line  real,
    over_price  real,
    under_price real,
    reg_home    real,
    reg_draw    real,
    reg_away    real
);
CREATE INDEX IF NOT EXISTS nhl_odds_game_idx ON nhl_odds (game_id, taken_at DESC);
