-- Картинки в памяти (просьба хозяина 12.12): присланные фото и кадры из видео
-- и кружков получают вектор SigLIP2 — общее пространство «картинка ↔ текст»,
-- поэтому их можно найти словами («фото меню», «мы в аэропорту»).
-- Сам файл остаётся в uploads/, здесь — путь, время, связь с ходом и вектор.
CREATE TABLE IF NOT EXISTS media (
    id              bigserial PRIMARY KEY,
    kind            text        NOT NULL,          -- photo | frame
    path            text        NOT NULL UNIQUE,   -- относительно uploads/
    turn_id         bigint,                        -- ход, в котором пришло
    t_sec           real,                          -- кадр: секунда ролика
    caption         text        NOT NULL DEFAULT '', -- речь рядом с кадром / подпись
    created_at      timestamptz NOT NULL,
    embedding       vector(768),
    embedding_model text
);
CREATE INDEX IF NOT EXISTS media_embedding_idx ON media USING hnsw (embedding vector_cosine_ops);
CREATE INDEX IF NOT EXISTS media_unindexed_idx ON media (id) WHERE embedding IS NULL;
