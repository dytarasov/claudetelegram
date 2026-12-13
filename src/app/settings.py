"""Настройки приложения — единственное место, где мы читаем окружение.

Раньше config.py раздавал модульные константы, и любой файл мог дотянуться до
os.environ. Теперь настройки — обычный объект, который выдаёт DI-контейнер:
в тестах достаточно собрать Settings(...) руками, без .env и переменных среды.

Значения берутся из .env в корне проекта (файл в .gitignore, в репозиторий не
попадает; образец — .env.example).
"""
from __future__ import annotations

from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parents[2]



# Рабочие папки запертых сессий claude (Сасси, разбор НХЛ, советы по эмоциям).
# Вне репозитория — иначе CLI подхватит CLAUDE.md проекта, — и не в корне домашней
# папки: хозяин попросил не сорить там (13.12).
SANDBOX = Path.home() / ".local" / "share" / "tgassistant"

class Settings(BaseSettings):
    """Всё, что настраивается снаружи. Имена полей = имена переменных в .env."""

    model_config = SettingsConfigDict(
        env_file=ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # ---- Telegram ----
    telegram_bot_token: str = ""
    allowed_user_ids: set[int] = Field(default_factory=set)

    # ---- claude ----
    claude_bin: str = "claude"
    claude_model: str = "opus"
    permission_mode: str = "bypassPermissions"
    workspace: Path = ROOT / "workspace"

    # ---- распознавание речи ----
    groq_api_key: str = ""
    groq_stt_model: str = "whisper-large-v3-turbo"
    stt_language: str = "ru"
    stt_prompt: str = (
        "Claude Code, Telegram, Python, systemd, nginx, docker, git, bash, API, "
        "сервер, деплой, репозиторий, контекст, компакт, токены, dishka, postgres"
    )
    # Русский файнтюн large-v3-turbo: на замере по Golos он заметно точнее
    # базовых моделей, а turbo-декодер (4 слоя вместо 32) делает его пригодным
    # для CPU. Цена — ~1.7 ГБ резидентной памяти и скорость около реального
    # времени на двух ядрах: минутное голосовое расшифровывается примерно минуту.
    local_stt_model: str = "dvislobokov/faster-whisper-large-v3-turbo-russian"
    # Подсказка для ЛОКАЛЬНОГО движка — намеренно отдельная от stt_prompt и по
    # умолчанию пустая. Грабли, на которые уже наступили: русский файнтюн
    # large-v3-turbo от initial_prompt со списком терминов выдаёт пустую строку
    # вместо текста — молча, без ошибки. Базовые модели такой прошивки не имеют,
    # поэтому подсказка осталась настраиваемой, но включать её нужно осознанно
    # и проверив на своей модели. Для Groq подсказка живёт в stt_prompt и работает.
    local_stt_prompt: str = ""
    local_stt_fallback: bool = True
    # GigaAM в docker-контейнере рядом (docker/gigaam): пусто — не используется.
    # Стоит первым, перед облаком и локальным whisper.
    gigaam_url: str = ""
    lichess_token: str = ""      # личный токен lichess со study:write — разборы главами в исследование
    lichess_study: str = ""      # id исследования для разборов

    # ---- облачное распознавание речи (OpenAI-совместимый /audio/transcriptions) ----
    # По умолчанию — OpenRouter: у него с июля 2026 есть /audio/transcriptions
    # (Whisper и др.) по тем же ключам, что и чат. Отдельный ключ не обязателен:
    # если stt_api_key пуст, берём llm_api_key (тот же аккаунт OpenRouter). Годится
    # и любой другой такой провайдер (Groq, OpenAI) — меняются адрес, ключ и модель.
    stt_base_url: str = "https://openrouter.ai/api/v1"
    stt_model: str = "openai/whisper-large-v3-turbo"
    stt_api_key: str = ""

    # ---- внешние модели ----
    # Чат-модели: OpenRouter (или любой другой OpenAI-совместимый шлюз).
    # Это НЕ тот claude, что ведёт разговор, — тот живёт отдельным процессом.
    # Здесь короткие служебные вызовы: сжать, разметить, подсказать.
    llm_api_key: str = ""
    llm_base_url: str = "https://openrouter.ai/api/v1"
    llm_model: str = "anthropic/claude-opus-5"

    # Эмбеддинги. Ключ и адрес отдельные, хотя сейчас за ними тот же OpenRouter:
    # у него есть /embeddings, просто эти модели не попадают в каталог /models —
    # именно поэтому я сперва решил, что их там нет. Разделение оставлено, чтобы
    # эмбеддер можно было увести к другому провайдеру, не трогая чат-модель.
    embeddings_api_key: str = ""
    embeddings_base_url: str = "https://openrouter.ai/api/v1"
    embeddings_model: str = "baai/bge-m3"
    # Обязан совпадать с типом колонки vector(N) в БД. Не совпало — поможет
    # `cli.py embeddings resize`, он и колонку поменяет, и векторы обнулит.
    embeddings_dim: int = 1024  # столько отдаёт bge-m3
    # Часть провайдеров умеет обрезать вектор на своей стороне (параметр
    # dimensions). Поддерживают не все, поэтому по умолчанию не просим.
    embeddings_send_dimensions: bool = False
    embeddings_max_chars: int = 8000
    # Как часто дозагружать векторы для новых записей.
    embeddings_index_interval_s: int = 300
    # Картинки (фото и кадры видео) — локальный SigLIP2 в контейнере tgassistant-embed.
    image_embed_url: str = ""
    # Быстрая полоса: сообщение во время долгого хода берёт копия сессии и
    # отвечает сразу (services/quick_lane.py). Пусто в модели — та же, что у основной.
    quick_lane: bool = True
    # Сторож сервера (services/server_watch.py): алерты о состоянии и безопасности.
    server_watch: bool = True
    quick_lane_model: str = ""
    # у каждого сабагента своё живое сообщение, правится по ходу его работы
    subagent_messages: bool = True

    # ---- хранилище ----
    database_dsn: str = ""
    db_pool_min: int = 1
    db_pool_max: int = 4

    # ---- поведение ----
    log_level: str = "INFO"
    edit_interval: float = 2.0
    # Склейка входящих. Клиент Telegram режет длинное сообщение на несколько, и
    # они прилетают порознь. Ждём паузу после последнего куска и отправляем всё
    # одним ходом — иначе на каждый кусок пришёл бы отдельный ответ.
    coalesce_delay_s: float = 0.8
    # Режим стрима частичного ответа, пока модель печатает:
    #   "edit"  — правка одного сообщения раз в edit_interval. Без фликера
    #             везде, но рвано (обновление раз в пару секунд).
    #   "draft" — sendMessageDraft: черновик в строке ввода. Плавно на
    #             мобиле, но десктоп/мак перерисовывает поле целиком на
    #             каждом апдейте → текст мигает.
    #   "rich"  — sendRichMessageDraft (Bot API 9.x): партиал летит как
    #             rich-сообщение и рисуется пузырём в ленте, а не в поле
    #             ввода — цель убрать мигание на десктопе, сохранив плавность.
    # Драфтовые режимы эфемерны (30с), финал всё равно уходит обычным
    # сообщением через finish(). При отказе метода режим сам падает в "edit".
    stream_mode: str = "edit"
    draft_interval: float = 0.7
    # Авто-сворачивание контекста: когда расход переваливает эту долю окна, бот
    # сам шлёт claude /compact между ходами — не дожидаясь, пока человек нажмёт
    # кнопку (кнопок больше нет). Делается молча, служебно. 0 выключает.
    autocompact_at: float = 0.5
    # Показывать ли «живой» ход: пузырь «работает/думает», стрим частичного
    # ответа и перечень вызванных инструментов. Хозяин попросил убрать — ему
    # эти промежуточные сообщения не нужны, нужен только финальный ответ.
    # Выключено: start/refresh становятся no-op, в финал не идут ни список
    # инструментов, ни счётчик «действий N». Обратимо одним флагом.
    turn_show_activity: bool = False
    file_fallback_chars: int = 20000
    # Финальный ответ — rich-сообщением (sendRichMessage с markdown): таблицы,
    # заголовки, код, формулы и <details> рисует сам Telegram, без нарезки на
    # куски по 3900. При отказе метода ответ уходит прежним HTML-путём. До этого
    # объёма ответ целиком помещается в одно rich-сообщение (лимит API 32768
    # символов вместе с футером); длиннее — старый путь с файлом.
    rich_answers: bool = True
    # Стрим ответа при выключенном живом ходе: растущий текст ответа (и только
    # он — без пузыря «работает» и перечня инструментов) летит rich-драфтом с
    # кнопкой «Стоп»; нажатие прерывает ход, как «Прервать». Финал — тем же
    # rich-сообщением, драфт при этом исчезает сам.
    stream_answer: bool = True
    # Виджеты в ответе (infrastructure/telegram/answer_widgets.py): блок
    # ```widget chart|compare``` с данными вырезается из текста и приходит
    # следом готовым виджетом. Выкл — блок уходит запасной таблицей.
    answer_widgets: bool = True
    # Живой дашборд-виджет (services/dashboard.py): как часто править его данные.
    dashboard_refresh_s: float = 1800.0
    # Утренняя сводка НХЛ виджетом (services/nhl_digest.py). Время — по поясу
    # nhl_timezone (хозяин на Пхукете): сводка в nhl_digest_hour накрывает сутки
    # до того же часа завтра. Линия — партнёр НХЛ в стране nhl_odds_country
    # (US — DraftKings). Итог = вес рынка · рынок + остальное · модель.
    nhl_timezone: str = "Asia/Bangkok"
    nhl_digest_hour: int = 6
    nhl_odds_country: str = "US"
    nhl_tick_s: float = 600.0
    nhl_market_weight: float = 0.75
    # Утренний ресёрч к матчам (травмы, вратари, мотивация) — ходом claude с
    # одним WebSearch, запертым как у Сасси (services/nhl_research.py).
    # Совет к записи дневника эмоций (services/emotion_advice.py): короткий
    # запертый ход claude без инструментов.
    emotion_advice_model: str = "claude-sonnet-5-5"
    emotion_advice_timeout_s: float = 90.0
    emotion_advice_home: Path = SANDBOX / "emotion_advice"
    nhl_research: bool = True
    nhl_research_model: str = "claude-opus-5-5"
    nhl_research_timeout_s: float = 480.0
    nhl_research_home: Path = SANDBOX / "nhl_research"
    rich_answer_limit: int = 30000
    heartbeat_interval_s: float = 5.0

    # Корень проекта. Именно поле, а не константа: от него считаются все пути,
    # и тесту нужно уметь увести их во временный каталог. Пока это была
    # модульная ROOT, тесты писали в боевой run/update.json и затирали метку
    # текущей выкатки — а гоняются они в preflight перед каждым деплоем.
    root_dir: Path = ROOT

    # ---- напоминания в айфон (iCloud CalDAV) ----
    # Напоминаний в Telegram больше нет: бот вешает VTODO прямо в штатные
    # «Напоминания» iOS. Пароль — app-specific от Apple ID, только в .env.
    apple_id: str = ""
    apple_caldav_password: str = ""
    # Имя списка напоминаний. По имени, а не первый попавшийся: первым iCloud
    # отдаёт расшаренный «Семья», а туда личное класть нельзя.
    apple_reminders_list: str = "Напоминания"

    # ---- проактивность ----
    # Часовой пояс человека, а не сервера. Сервер живёт в CEST, человек — в
    # Москве, и «напомни в 11» означает одиннадцать по его часам. Хранится всё
    # в UTC (timestamptz), пояс нужен только для разбора фраз и показа.
    user_timezone: str = "Europe/Moscow"
    # Ночью бот молчит: всё, чему пришёл срок, ждёт конца тихих часов.
    quiet_hours_from: int = 23
    quiet_hours_to: int = 8

    # ---- дневник эмоций: бот сам спрашивает состояние 0–10 ----
    # Просьба хозяина: пулять случайно несколько раз в день, шкала 0–10, после
    # оценки — по желанию причина голосом или текстом. Рантайм-тумблер в kv
    # (emotion_diary:enabled) перебивает: выключить без выкатки.
    emotion_diary_count: int = 5
    # Окно бодрствования (часы по поясу человека = МСК), в котором раскидываются
    # пинги. 08–20 МСК по просьбе хозяина (21.10, он в Таиланде, но отсчёт
    # попросил московский). Ночью не дёргаем — см. pick_times и quiet_hours.
    emotion_diary_window: tuple[int, int] = (8, 20)
    # Раз в минуту проверяем, не пора ли пингануть: времена заданы с точностью
    # до минуты, чаще смотреть незачем.
    emotion_diary_tick_s: int = 60
    # Прокачка EQ: доля пингов, к которым подмешивается мини-урок про эмоции.
    # Независимый бросок на каждый пинг, в среднем ~треть (просьба хозяина
    # 02.11). Тумблер в kv (emotion_coach:enabled) выключает без выкатки.
    emotion_coach_ratio: float = 1 / 3

    # ---- юзербот: аккаунт Telegram, через который я читаю чаты ----
    # api_id и api_hash приложения с my.telegram.org. Задавать здесь не
    # обязательно: при входе через бота их спросят и сохранят рядом с сессией
    # (см. infrastructure/userbot/store.py). Здесь — если хочется держать их
    # в .env и не вводить при каждом повторном входе.
    tg_api_id: int = 0
    tg_api_hash: str = ""
    # FloodWait короче этого клиент переждёт сам, длиннее — вернёт ошибкой.
    # Полминуты: дольше ход висел бы непонятно на что.
    userbot_flood_sleep_s: int = 30

    # ---- мониторинг АИ-100: аккаунт пишет, когда сотый рядом ----
    # Чат, который читаем. Пустая строка выключает мониторинг совсем.
    fuel_watch_chat: str = ""
    # Кому писать: человек и его девушка. Отправка без кнопки разрешена только
    # этим адресатам и только этому мониторингу — см. services/fuel_watch.py.
    fuel_watch_recipients: str = ""
    # Точки «рядом с чем»: имя:широта,долгота через «;». Координаты — станции
    # метро, сверены с OpenStreetMap.
    fuel_watch_anchors: str = ""
    # Человек сказал «плюс-минус 5–7 км». Берём верхнюю границу: ложная тревога
    # в пределах города стоит дешевле пропущенного сотого, а расстояние всё
    # равно написано в уведомлении — решат сами.
    fuel_watch_radius_km: float = 7.0
    # Раз в минуту: один лёгкий запрос к одному чату, Telegram это не волнует,
    # а бензин в этом чате заканчивается за полчаса.
    fuel_watch_tick_s: int = 60
    # Одну заправку в чате обсуждают волной, писать о ней надо один раз.
    # Прогон по суткам живой истории: при 60 минутах про Севастопольский 89
    # пришло бы три уведомления подряд — каждый час «всё ещё есть».
    fuel_watch_cooldown_min: int = 120
    # Страховка от шторма: больше стольких уведомлений в час не шлём.
    fuel_watch_max_per_hour: int = 6

    # ---- автоответ аккаунта в личке ----
    # Мастер-выключатель всей подсистемы Сасси: когда выкл — не запускается его
    # цикл (ни ответов, ни рефлексии, ни жизни, ни групп, ни инициативы), а
    # экран /sassy и кнопка в меню прячутся. Весь остальной бот (ассистент,
    # память, напоминания, юзербот-чтение, мониторинг АИ-100) работает как
    # обычно. Сделан, чтобы Сасси был подключаемой опцией, а не вшитой частью.
    # По умолчанию включён: у хозяина Сасси живёт. Требует рестарта (настройка,
    # не kv): меняется в .env.
    sassy_enabled: bool = False
    # Кому отвечать: всем в личке (человек так попросил) или только знакомым.
    sassy_chat_reply_all: bool = True
    # Знакомые: «@ник=кто это» через «;». Описание уходит в промпт — по нему
    # автоответ понимает, с кем говорит. Остальные для него незнакомцы.
    # Описание — не «хозяин аккаунта»: с такой формулировкой модель держалась
    # как служба поддержки («ты по делу?»). Это близкие люди, так и написано.
    sassy_chat_peers: str = ""
    # Мозг — наш claude CLI, своя запертая сессия на собеседника (см.
    # infrastructure/claude/oneshot.py). Модель не та, что ведёт основной
    # разговор: подписка общая, и болтовня не должна съедать лимиты работы.
    # Кто может командовать Сасси и кому он задаёт вопросы в сложных случаях.
    # Указания из любого другого чата игнорируются: писать аккаунту может кто угодно.
    sassy_owner: str = ""
    # Незнакомцам. Был sonnet-5, чтобы толпа не ела общую подписку; человек
    # решил: opus-5-5 всем. Защита подписки теперь — только потолки в час ниже.
    sassy_chat_model: str = "claude-opus-5-5"
    # Групповой режим (services/sassy/groups.py): что добавить о себе в группах
    # сверх характера. Пхукет, Tuareg и «что взять покататься» с 01.10 — в самом
    # характере (persona/character.py), здесь пусто.
    sassy_group_note: str = ""
    # Семье — модель лучше: живую речь держит заметно естественнее.
    sassy_chat_model_family: str = "claude-opus-5-5"
    # Инструменты сессии автоответа. Только поиск: WebFetch качал бы страницы
    # с этого сервера по адресу, который пришлёт кто угодно.
    sassy_chat_tools: str = "WebSearch"
    # Где живут сессии автоответа. Обязательно ВНЕ репозитория: иначе CLI подхватит
    # CLAUDE.md проекта с правилами работы с сервером и аккаунтом.
    sassy_home: Path = SANDBOX / "sassy"
    sassy_brain_timeout_s: float = 180.0
    # Раз в 10 секунд — один запрос списка диалогов.
    sassy_chat_tick_s: int = 10
    # Сколько последних диалогов просматривать на непрочитанное.
    sassy_chat_scan: int = 30
    # Сообщения старше этого (бот лежал) не отвечаем — было бы странно.
    # Порог был 10 минут, но при частых выкатках сообщение, чей ответ оборвал
    # перезапуск, успевало «протухнуть» и оставалось без ответа совсем.
    sassy_chat_stale_min: int = 30
    # Потолки в час: на собеседника — от петли с чужим ботом, на всех — чтобы
    # толпа незнакомцев не выела подписку.
    sassy_chat_max_per_hour: int = 30
    sassy_chat_max_per_hour_total: int = 60
    # Тайминги ответа считает личность Сасси (userbot/persona/); здесь только
    # потолок «не сразу увидел». Больше пяти минут — это уже не переписка, а
    # почта, и человек решит, что бот сломался.
    sassy_max_read_after_s: float = 300.0
    # Дать собеседнику дописать: ответ начинаем готовить, когда он помолчал
    # столько-то секунд. Каждое новое сообщение отодвигает ответ, но не дальше
    # потолка — иначе тот, кто пишет без остановки, не дождался бы ответа.
    sassy_quiet_min_s: float = 8.0
    sassy_quiet_max_s: float = 15.0
    sassy_quiet_cap_s: float = 90.0
    # Может ли Сасси по настроению прочитать и не ответить. Человек попросил;
    # выключатель — чтобы проверять остальное поведение без случайных игноров.
    sassy_chat_can_ignore: bool = True
    # Самосовершенствование (services/sassy/reflect.py): как часто Сасси
    # перечитывает свои переписки и делает выводы. Не чаще раза в N часов и
    # только если за это время было хотя бы столько его ответов — иначе
    # выводы делались бы из пары реплик.
    sassy_reflect_every_h: float = 3.0
    sassy_reflect_min_replies: int = 15
    # Сон (по Москве, окно каждый день сдвигается на ±jitter минут). По
    # характеру Сасси «работает ночами, днём тупит» — отсюда позднее окно.
    # Незнакомцам ночью не отвечает до утра, семья будит настойчивостью,
    # хозяина слышит всегда (указания важнее сна).
    sassy_sleep: bool = True
    # Легенда с 28.09 — бэкендер в X5: ложится около часа, встаёт к дейли.
    sassy_sleep_from: str = "02:00"
    sassy_sleep_to: str = "10:00"
    sassy_sleep_jitter_min: float = 40.0
    # Когда Сасси «вышел из сети» после разговора — статус «был недавно», а не
    # вечный онлайн. Секунды после последнего действия.
    sassy_offline_after_s: tuple[float, float] = (20.0, 90.0)
    # Писать первым — только семье, по просьбе человека («делай всё», 27.09):
    # не чаще раза в сутки на человека, только после долгой тишины и днём.
    sassy_initiative: bool = True
    sassy_initiative_silence_h: float = 20.0
    sassy_initiative_hours: tuple[int, int] = (13, 23)
    sassy_initiative_chance: float = 0.05
    # Голосовые длиннее этого не расшифровываем: пятиминутные голосовые Сасси
    # бесят и по характеру, а распознавание — время.
    sassy_voice_max_s: int = 300
    # Карточка человека переписывается, когда разговор затих (минут без
    # сообщений) и в нём набралось хотя бы столько новых сообщений.
    sassy_card_pause_min: float = 20.0
    sassy_card_min_msgs: int = 4
    # Как часто с Сасси что-то случается днём (минуты между событиями, случайно
    # в этих рамках): жизнь идёт в фоне и доезжает до разговоров.
    sassy_event_gap_min: tuple[float, float] = (60.0, 150.0)
    # Сасси v2 — своё ядро агента на OpenRouter (services/sassy/agent/).
    # Фича-флаг: "claude" — v1 (claude CLI), "agent" — v2. Кнопка на /sassy
    # переключает на лету и важнее этого значения. Без LLM_API_KEY v2 не
    # включится — работает v1.
    sassy_engine: str = "claude"
    # DeepSeek v4.1 flash — выбор человека (28.09): $0.04/$0.29 за миллион,
    # инструменты и картинки умеет. Модель рассуждающая — рассуждение
    # выключено (sassy_agent_reasoning), иначе съедает весь ответ.
    # Разговор переключали по его просьбам: 28.09 на ~openai/gpt-astra-latest
    # («на модель жирнее», ~$0.04 за ход без кэша), 29.09 обратно на DeepSeek,
    # 01.10 снова на astra («переключи его на astra»), 11.10 снова на DeepSeek
    # («переключи его на deepseek flash 4.1»).
    sassy_agent_model: str = "deepseek/deepseek-v4.1-flash"
    sassy_agent_model_family: str = "deepseek/deepseek-v4.1-flash"
    # Служебное: поиск в интернете, конспекты длинной истории.
    sassy_agent_aux_model: str = "deepseek/deepseek-v4.1-flash"
    # «off» или усилие рассуждения для переписки: low | medium | high.
    sassy_agent_reasoning: str = "off"
    # Персона v2 (спек persona/sassy.v2.yaml + компилятор сегментов) — для
    # ядра v2. Выключить — v2 пойдёт на прежнем промпте, для сравнения.
    sassy_persona_v2: bool = True
    # Игра «человек или бот» с семьёй (хозяин и Мари тестируют Сасси и знают,
    # что он бот, 28.09): с ними он держит персонажа и на «ты бот?» не
    # признаётся, пока не скажут «стоп игра». Незнакомцам — всегда честно.
    # Кнопка на /sassy важнее этого значения.
    sassy_game_family: bool = True
    # Сколько знаков свежей истории держать целиком; старшее — в конспект.
    sassy_agent_history_chars: int = 24000
    # Банк манеры: подмешивать в ход образцы того, как хозяин сам пишет
    # (services/sassy/style.py), чтобы Сасси держался его реального стиля.
    # Включено по умолчанию: банк залит и проиндексирован (62067 реплик из
    # экспорта, bge-m3/1024), проверен вживую 06.10.2026. Тумблер в kv
    # (sassy_chat:style_bank, кнопка на /sassy) перебивает этот дефолт.
    # Работает для обоих ядер — образцы подмешиваются в системный промпт нашим кодом.
    sassy_style_bank: bool = True

    # ---- самодопил ----
    service_unit: str = "claude-tg"
    stable_tag: str = "stable"
    deploy_soak_s: int = 120
    deploy_health_timeout_s: int = 90

    @field_validator("allowed_user_ids", mode="before")
    @classmethod
    def _parse_ids(cls, raw: object) -> object:
        """ALLOWED_USER_IDS в .env — строка «123, 456», а не JSON-список.

        pydantic-settings до валидатора пытается разобрать значение как JSON, и
        одиночный «494317179» доезжает сюда уже целым числом — поэтому разбираем
        все три случая: число, строку и готовую коллекцию.
        """
        if isinstance(raw, int):
            return {raw}
        if isinstance(raw, str):
            return {int(x) for x in raw.replace(",", " ").split() if x.strip().isdigit()}
        if isinstance(raw, (list, tuple, set)):
            return {int(x) for x in raw}
        return raw

    @field_validator("workspace", mode="before")
    @classmethod
    def _expand(cls, raw: object) -> object:
        return Path(str(raw)).expanduser() if raw else raw

    # ---- производные пути: всё остальное считается от корня проекта ----
    # Пояс Сасси — его жизнь (сон, расписание, «сейчас») идёт по местному
    # времени. С 01.10 он на Пхукете; пояс человека (user_timezone) не трогаем.
    sassy_timezone: str = "Asia/Bangkok"

    @property
    def tz(self):
        """Пояс человека. Отдельным свойством, чтобы не тащить zoneinfo всюду."""
        from zoneinfo import ZoneInfo
        return ZoneInfo(self.user_timezone)

    @property
    def stt_key(self) -> str:
        """Ключ облачного STT. Отдельный, если задан; иначе — ключ OpenRouter от
        чат-моделей: STT ходит в тот же аккаунт, лишней настройки не требуется."""
        return self.stt_api_key or self.llm_api_key

    @property
    def root(self) -> Path:
        return self.root_dir

    @property
    def src_dir(self) -> Path:
        return self.root_dir / "src"

    @property
    def run_dir(self) -> Path:
        """Рантайм-мусор: пульс, лог сторожа, метка выкатки. В .gitignore."""
        return self.root_dir / "run"

    @property
    def upload_dir(self) -> Path:
        return self.workspace / "uploads"

    @property
    def state_file(self) -> Path:
        """Резервная копия состояния на случай, когда БД недоступна."""
        return self.root_dir / "state.json"

    @property
    def heartbeat_file(self) -> Path:
        return self.run_dir / "heartbeat.json"

    @property
    def update_file(self) -> Path:
        return self.run_dir / "update.json"

    @property
    def guard_script(self) -> Path:
        return self.root_dir / "scripts" / "guard.sh"

    @property
    def venv_python(self) -> Path:
        return self.root_dir / "venv" / "bin" / "python"

    @property
    def userbot_session_file(self) -> Path:
        """Доступ к аккаунту. Не в run/ — это не мусор, который можно стереть,
        и не в базе — она уходит в бэкап. Каталог secrets/ в .gitignore."""
        return self.root_dir / "secrets" / "userbot.json"

    @property
    def userbot_download_dir(self) -> Path:
        """Куда складываются вложения из чатов, чтобы я мог их посмотреть."""
        return self.upload_dir / "tg"

    def problems(self) -> list[str]:
        """Что мешает запуску. Пустой список — можно стартовать."""
        out = []
        if not self.telegram_bot_token:
            out.append("TELEGRAM_BOT_TOKEN не задан в .env")
        if not self.allowed_user_ids:
            out.append(
                "ALLOWED_USER_IDS пуст — бот с полными правами на сервере обязан "
                "иметь белый список Telegram ID"
            )
        if not self.database_dsn:
            out.append("DATABASE_DSN не задан — журнал и история выкаток работать не будут")
        return out
