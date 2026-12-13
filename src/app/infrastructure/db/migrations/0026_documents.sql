-- Документы в памяти (12.12): присланные pdf, docx, тексты, таблицы. Текст
-- вынимается один раз, режется в chunks (source_kind = 'doc') и получает векторы
-- тем же BGE-M3, что и разговор, — документ находится по смыслу.
CREATE TABLE IF NOT EXISTS documents (
    id          bigserial PRIMARY KEY,
    path        text        NOT NULL UNIQUE,   -- относительно uploads/
    title       text        NOT NULL,
    ext         text        NOT NULL,
    size_bytes  bigint      NOT NULL DEFAULT 0,
    pages       integer,
    text        text        NOT NULL DEFAULT '',
    turn_id     bigint,
    created_at  timestamptz NOT NULL
);
