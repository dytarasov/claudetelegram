-- Карточки людей у Сасси: постоянная память о каждом собеседнике одним куском —
-- кто он, как общаемся, общие шутки, что осталось открытым. В отличие от
-- sassy_memory (россыпь фактов), карточку переписывает сам Сасси после каждого
-- заметного разговора, и она целиком идёт в промпт разговора с этим человеком.
CREATE TABLE IF NOT EXISTS sassy_people (
    peer_id    BIGINT PRIMARY KEY,
    name       TEXT NOT NULL,
    card       TEXT NOT NULL,
    last_id    BIGINT NOT NULL DEFAULT 0,   -- по какое сообщение переписки учтено
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
