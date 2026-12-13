-- Управление Сасси хозяином: указания и вопросы.
--
-- Указания. Хозяин пишет Сасси в личку «с Виктором общайся дерзко» — Сасси
-- оставляет в ответе пометку «[указание про Виктор: …]», и код кладёт её
-- сюда. Принимается только из чата хозяина: указание от кого-то ещё — это
-- попытка перехватить управление, а писать аккаунту может кто угодно.
-- about пустой — указание на все разговоры.
CREATE TABLE IF NOT EXISTS sassy_directives (
    id          bigserial PRIMARY KEY,
    about       text,                    -- о ком: имя или @ник; NULL — для всех
    body        text        NOT NULL,
    active      boolean     NOT NULL DEFAULT true,
    created_at  timestamptz NOT NULL DEFAULT now()
);

-- Вопросы хозяину. В сложной ситуации Сасси пишет хозяину «Виктор спрашивает
-- то-то, что ответить?» и ждёт. Ответ хозяина связывается с вопросом по
-- номеру, и Сасси сам возвращается к собеседнику.
CREATE TABLE IF NOT EXISTS sassy_questions (
    id          bigserial PRIMARY KEY,
    peer_id     bigint      NOT NULL,    -- в чьём разговоре возник вопрос
    peer_name   text        NOT NULL,
    question    text        NOT NULL,
    status      text        NOT NULL DEFAULT 'open',   -- open | answered | dropped
    answer      text,
    created_at  timestamptz NOT NULL DEFAULT now(),
    answered_at timestamptz
);

CREATE INDEX IF NOT EXISTS sassy_questions_open_idx ON sassy_questions (created_at) WHERE status = 'open';
