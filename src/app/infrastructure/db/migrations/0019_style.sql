-- Банк манеры: примеры того, КАК хозяин пишет, чтобы Сасси опирался на его
-- реальный стиль, а не на описание стиля словами.
--
-- Единица — «ход» из экспорта: склейка подряд идущих сообщений хозяина в одну
-- реплику (он пишет пачкой) плюс предшествующая чужая реплика как контекст.
-- Контент здесь — только носитель манеры (ритм, длина, пунктуация, как шутит,
-- как открывает и закрывает). Поэтому хранится флаг safe: строки с личными
-- данными (имена близких, деньги, телефоны, @, ссылки) помечены safe=false и в
-- разговоры с незнакомцами не идут — банк один, фильтр на выдаче (см.
-- services/sassy/style.py). Это держит правило видимости из knowledge.py: чужим
-- про семью и личное — ни слова, даже как «пример стиля».
--
-- Размерность vector(1024) совпадает с остальной памятью (baai/bge-m3), чтобы
-- эмбеддер и cli.py embeddings resize работали единообразно.
CREATE TABLE IF NOT EXISTS sassy_style (
    id          bigserial PRIMARY KEY,
    -- reply — собственно образец стиля (его слова), ctx — на что он отвечал.
    -- Храним и то и другое, но вектор считаем по reply: это и есть единица
    -- манеры. Контекст идёт только в подсказку модели, не в усреднение вектора
    -- (урок миграции 0008: вопрос и ответ в один вектор не сливать).
    ctx         text        NOT NULL DEFAULT '',
    reply       text        NOT NULL,
    peer_kind   text        NOT NULL,          -- personal | group | saved
    year        integer,
    len         integer     NOT NULL,
    -- Эвристики тона (без LLM): по ним выдача фильтруется под настроение хода,
    -- чтобы в сухой разговор не лезли ржачные образцы и наоборот.
    tone        jsonb       NOT NULL DEFAULT '{}'::jsonb,
    -- safe=false — в образце есть личное; такие идут только семье.
    safe        boolean     NOT NULL DEFAULT true,

    embedding       vector(1024),
    embedding_model text,
    -- Дедуп: один и тот же короткий образец («ок», «еду») встречается тысячи
    -- раз. Хэш нормализованного reply не даёт складывать копии в банк.
    dedup       text        NOT NULL,
    UNIQUE (dedup)
);

CREATE INDEX IF NOT EXISTS sassy_style_embedding_idx
    ON sassy_style USING hnsw (embedding vector_cosine_ops);
-- Частичный индекс под горячий путь: выдача незнакомцам всегда с safe=true.
CREATE INDEX IF NOT EXISTS sassy_style_safe_idx
    ON sassy_style (id) WHERE safe = true;
-- Для дозаливки векторов пачками — как в chunks.
CREATE INDEX IF NOT EXISTS sassy_style_unindexed_idx
    ON sassy_style (id) WHERE embedding IS NULL;
