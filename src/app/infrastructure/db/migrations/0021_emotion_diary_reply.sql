-- Причину к оценке теперь даём ответом (reply) на сам пинг, а не следующей
-- репликой: иначе обычное сообщение, адресованное ассистенту, затекало в
-- дневник как «причина». Чтобы поймать ответ именно на этот пинг, помним id его
-- сообщения в Telegram.
ALTER TABLE emotion_diary ADD COLUMN IF NOT EXISTS prompt_message_id bigint;

-- Поиск записи по «на какое сообщение ответили» — чтобы причина легла в неё.
CREATE INDEX IF NOT EXISTS emotion_diary_prompt_idx
    ON emotion_diary (chat_id, prompt_message_id)
    WHERE prompt_message_id IS NOT NULL;
