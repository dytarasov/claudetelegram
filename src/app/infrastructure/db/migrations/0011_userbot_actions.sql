-- Действия от имени аккаунта, ждущие решения человека.
--
-- Правило простое: читать через юзербот я могу сам, а всё, что видят другие
-- люди, — отправка сообщения, вступление в чат — сначала становится строкой
-- здесь, и только кнопка человека превращает её в действие. Строка остаётся и
-- после решения: через месяц должно быть видно, что и куда уходило от его
-- имени и кто это одобрил, а не только «вроде что-то писали».
--
-- Секретов здесь нет и быть не должно: таблица уходит в ночной бэкап.
CREATE TABLE IF NOT EXISTS userbot_actions (
    id              bigserial PRIMARY KEY,
    kind            text        NOT NULL,          -- send | join
    target          text        NOT NULL,          -- как чат был назван: @ник, ссылка, id
    target_title    text,                          -- что нашлось по ссылке — для человека
    body            text,                          -- текст сообщения (для send)
    reply_to        bigint,                        -- ответ на сообщение с этим id
    reason          text,                          -- зачем — объяснение, видное человеку
    status          text        NOT NULL DEFAULT 'pending',  -- pending|running|done|cancelled|failed
    result          text,                          -- ссылка на отправленное или текст ошибки
    confirm_chat    bigint,                        -- где висит сообщение с кнопками
    confirm_message bigint,
    created_at      timestamptz NOT NULL DEFAULT now(),
    decided_at      timestamptz
);

CREATE INDEX IF NOT EXISTS userbot_actions_pending_idx
    ON userbot_actions (created_at) WHERE status = 'pending';
