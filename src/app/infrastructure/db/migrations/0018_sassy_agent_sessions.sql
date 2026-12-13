-- Сессии Сасси v2 (своё ядро агента): история разговора на собеседника.
-- В v1 историю держал claude CLI в своих файлах; v2 хранит её сам — чтобы
-- управлять окном контекста (старое сжимается в конспект) и переживать
-- выкатки без чужого формата. messages — [{role, content}], без картинок.
CREATE TABLE IF NOT EXISTS sassy_agent_sessions (
    id         TEXT PRIMARY KEY,
    summary    TEXT NOT NULL DEFAULT '',
    messages   JSONB NOT NULL DEFAULT '[]'::jsonb,
    cost_usd   DOUBLE PRECISION NOT NULL DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
