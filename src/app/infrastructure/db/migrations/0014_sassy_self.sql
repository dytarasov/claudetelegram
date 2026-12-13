-- Самосовершенствование Сасси (RSI): что он понял о себе и во что оброс.
--
-- Раз в несколько часов Сасси перечитывает свои переписки и делает выводы:
--   • lesson — правило поведения («на пачку отвечай пачкой», «без открыточных
--     фраз»), выведенное из того, где его назвали нейрослопом, где не поняли,
--     где разговор заглох;
--   • trait — деталь жизни или вкуса, которую он уже рассказал или которая
--     органично добавляет характеру объёма («сейчас живу в Москве»), чтобы
--     в следующий раз не противоречить себе.
-- Каждый прогон — строка в sassy_reflections: что добавил, что снял, как
-- сдвинул ручки манеры. По ней прогон можно откатить целиком.
CREATE TABLE IF NOT EXISTS sassy_reflections (
    id           bigserial PRIMARY KEY,
    summary      text,
    knobs_before text,
    knobs_after  text,
    retired_ids  bigint[] NOT NULL DEFAULT '{}',
    rolled_back  boolean  NOT NULL DEFAULT false,
    created_at   timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS sassy_self (
    id          bigserial PRIMARY KEY,
    kind        text        NOT NULL,          -- lesson | trait
    body        text        NOT NULL,
    run_id      bigint      REFERENCES sassy_reflections(id),
    active      boolean     NOT NULL DEFAULT true,
    created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS sassy_self_active_idx ON sassy_self (kind, id) WHERE active;
