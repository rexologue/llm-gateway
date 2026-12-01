#!/usr/bin/env bash
set -euo pipefail

###############################################################################
# serve_sglang.sh
#
# Назначение:
#   Запуск одного OpenAI-compatible SGLang endpoint с:
#   - multi-GPU tensor parallel serving
#   - опциональным reasoning parser
#   - опциональным tool calling parser
#   - опциональными LoRA adapters
#   - optional speculative decoding / MTP
#   - Prometheus metrics
#   - request logging без gateway/Loki
#
# Важное отличие от serve_vllm.sh:
#   - У SGLang Radix cache / prefix cache включён по умолчанию.
#     Его отключают флагом --disable-radix-cache.
#
# Скрипт намеренно не привязан к конкретной модели или семейству моделей.
# Модельно-специфичные parser'ы, adapters, speculative config и trust_remote_code
# включай только после проверки документации конкретной модели и версии SGLang.
###############################################################################

############################################
# REQUIRED
############################################
MODEL_PATH="/model"
# Путь к директории модели внутри контейнера.
# Обычно это смонтированная локальная папка Hugging Face модели.
# Можно заменить на HF repo id, если контейнеру доступен интернет/HF_TOKEN.

TOKENIZER_PATH=""
# Отдельный путь к tokenizer.
# Оставь пустым, если tokenizer лежит рядом с моделью.
# Выноси отдельно только если weights и tokenizer физически разделены.

############################################
# LISTEN / AUTH
############################################
HOST="0.0.0.0"
# Адрес, на котором слушает HTTP API.
# 0.0.0.0 — слушать на всех интерфейсах контейнера.
# 127.0.0.1 — только внутри контейнера.

PORT="30000"
# Порт SGLang OpenAI-compatible API внутри контейнера.
# У SGLang дефолт обычно 30000; другие backend'ы могут использовать другие
# внутренние порты.

API_KEY="${LLM_API_KEY:-}"
# Если строка непустая, сервер будет требовать Bearer token.
# Берётся из LLM_API_KEY в .env (compose передаёт его в контейнер).
# Для локального isolated стенда можно оставить пустым.
# Для любого внешнего доступа лучше задавать ключ.

SERVED_MODEL_NAME="local-model"
# Внешний alias модели для OpenAI-compatible API.
# Клиент будет передавать это значение в поле "model".
# Если пусто, SGLang вернёт имя/путь модели.

############################################
# PARALLELISM
############################################
TP_SIZE="1"
# Tensor parallel size.
# Прямой аналог vLLM TENSOR_PARALLEL_SIZE.
# 1 — одна GPU.
# 2 — модель делится на две GPU.
# 4+ — только если реально есть GPU и модель/интерконнект это оправдывают.
# Для multi-GPU запуска обычно начинают с числа GPU, на которое реально
# планируется разделить одну модель.

PP_SIZE="1"
# Pipeline parallel size.
# Обычно оставляют 1.
# Повышать имеет смысл для очень больших моделей/длинного контекста,
# когда tensor parallel уже недостаточен или неудобен.

DP_SIZE=""
# Data parallel size.
# Пусто — не включать.
# DP полезен для throughput, если модель помещается в каждую DP-группу.
# Если одна модель делится между GPU, чаще нужен TP. DP полезен, когда каждая
# DP-группа может держать полную копию модели.

CUDA_VISIBLE_DEVICES="${CUDA_VISIBLE_DEVICES:-}"
# Какие GPU контейнера отдать SGLang: "0", "1", "0,1" и т.п.
# Пусто — переменную не выставлять: SGLang видит все GPU, отданные контейнеру.
# GPU в списке должно хватать на TP_SIZE × PP_SIZE (× DP_SIZE).

############################################
# MODEL / MEMORY
############################################
CONTEXT_LENGTH="28768"
# Максимальная длина контекста, которую сервер будет поддерживать.
# Ближайший аналог vLLM MAX_MODEL_LEN.
# Чем выше, тем больше давление на KV/cache memory pool.
# Держи чуть выше реального worst-case:
# system prompt + history/context + retrieved context + max output.
# Если сервер не стартует или ловит OOM — снижать одним из первых.

MEM_FRACTION_STATIC="0.88"
# Доля GPU-памяти под static allocation: веса модели + KV/cache memory pool.
# Ближайший аналог vLLM GPU_MEMORY_UTILIZATION, но семантически не 1-в-1.
# Больше — больше места под KV/cache и потенциально выше concurrency.
# Слишком высоко — OOM, проблемы старта, меньше пространства под временные буферы.
# Практичный стартовый диапазон часто находится около 0.82–0.90.
# Для длинных prompt'ов или нестабильного старта снижай.

MAX_RUNNING_REQUESTS="20"
# Максимальное число одновременно исполняемых запросов.
# Ближайший аналог vLLM MAX_NUM_SEQS.
# Подбирай под целевую конкурентность и длину запросов.
# Если p90/p99 TTFT плывёт или начинаются retractions/OOM — снижать.
# Если запросы короткие, cache hit высокий и GPU недогружена — повышать.

MAX_TOTAL_TOKENS=""
# Жёсткий потолок token memory pool.
# Обычно лучше оставить пустым и дать SGLang рассчитать по MEM_FRACTION_STATIC.
# Имеет смысл задавать для повторяемых экспериментов или диагностики памяти.
# Не путать с MAX_NUM_BATCHED_TOKENS в vLLM: это не тот же самый рычаг.

MAX_PREFILL_TOKENS="32768"
# Максимум prefill-токенов в одном prefill batch.
# Ближайший практический аналог vLLM MAX_NUM_BATCHED_TOKENS для prefill-фазы.
# Больше — лучше throughput на длинных prompt'ах, но выше пик нагрузки и TTFT.
# Меньше — стабильнее latency, ниже риск OOM во время prefill.
# Для длинных system prompt и высокой конкурентности сравни несколько значений,
# например 32768 и 16384.

CHUNKED_PREFILL_SIZE="4096"
# Максимальный размер одного chunk при chunked prefill.
# Если поставить -1, chunked prefill отключается.
# Меньше — ниже пики памяти и ровнее latency, но больше overhead.
# Больше — агрессивнее prefill, может ускорять throughput, но давить p90/p99.
# При OOM на длинных prompt'ах уменьшай до 2048/4096.

PREFILL_MAX_REQUESTS=""
# Максимум запросов в одном prefill batch.
# Пусто — не ограничивать.
# Можно задать 1..N, если надо прижать конкуренцию именно на prefill.
# Иногда полезно ограничить, если длинный первый turn ухудшает latency остальных
# запросов.

SCHEDULE_POLICY="lpm"
# Политика scheduler.
# fcfs — проще и предсказуемее: кто раньше пришёл, тот раньше обрабатывается.
# lpm — longest prefix match; потенциально полезно при общих длинных префиксах,
# потому что лучше совпадает с идеей Radix cache/prefix reuse.
# Сравни lpm и fcfs на одинаковом benchmark, если latency/cache behavior важны.

SCHEDULE_CONSERVATIVENESS="1.0"
# Насколько осторожно scheduler набирает batch.
# Больше — консервативнее, меньше риск request retraction/перегруза.
# Если видишь нестабильный tail latency или частые retractions — подними.
# Если всё стабильно и GPU недогружена — можно пробовать снижать/оставлять 1.0.

RADIX_EVICTION_POLICY="lru"
# Политика вытеснения Radix cache.
# lru — вытеснять давно неиспользованные ветки.
# lfu — вытеснять редко используемые ветки.
# lru — нормальный старт при повторяющихся префиксах.
# lfu стоит тестировать, если есть несколько постоянных сценариев с разной частотой.

DISABLE_RADIX_CACHE="0"
# 0 — оставить Radix cache включённым.
# 1 — добавить --disable-radix-cache.
# Отключать стоит только для контрольного бенча или диагностики.
# В workload с большим общим system prompt cache обычно должен быть включён.

ENABLE_CACHE_REPORT="1"
# 1 — возвращать cached tokens в usage.prompt_tokens_details.
# Полезно для проверки, реально ли работает prefix/Radix cache.
# Для production можно оставить включённым, если клиент/gateway не ломается от details.

############################################
# MULTIMODAL
############################################
LANGUAGE_MODEL_ONLY="1"
# 1 — добавить --disable-multimodal: мультимодальная модель обслуживается как
# текстовая, запросы с изображениями отклоняются (400). Для текстовой модели
# ничего не меняет.
# 0 — не ограничивать (нужно, чтобы модель принимала изображения).
# Это не --language-model-only из vLLM: веса vision-энкодера всё равно
# загружаются. У SGLang есть свой --language-model-only, который их не грузит,
# но он поддерживает только свой список архитектур и на остальных падает при
# старте (на коммите ff14289: DeepseekV4, Gemma4, MuseGlimmer, Cosmos3, HYV4Flash;
# ни GigaChat4, ни Qwen3.5). Для такой модели его можно добавить в EXTRA_ARGS.

MAX_IMAGES_PER_PROMPT=""
# Сколько изображений можно передать в одном запросе.
# Добавляет --limit-mm-data-per-request '{"image": N}'; запрос с большим числом
# изображений SGLang отклоняет.
# Пусто — лимит SGLang по умолчанию (без ограничения).
# При LANGUAGE_MODEL_ONLY=1 не учитывается: изображения выключены целиком.

############################################
# CHAT TEMPLATE
############################################
ENABLE_CHAT_TEMPLATE_OVERRIDE="0"
# 1 — свой chat template вместо шаблона модели: добавляет
# --chat-template "$CHAT_TEMPLATE_PATH". Файл на хосте задаётся в .env
# (LLM_SGLANG_CHAT_TEMPLATE_PATH), compose монтирует его в CHAT_TEMPLATE_PATH.
# Если файла нет, скрипт завершается с ошибкой, а не стартует на шаблоне модели.
# 0 — шаблон модели.
# Нужен, если шаблон модели не умеет выключать reasoning через kwargs или
# включает его вопреки им (GigaChat4: шаблон с зашитым reasoning=False).

CHAT_TEMPLATE_PATH="/custom_chat_template.jinja"
# Путь шаблона внутри контейнера, как /model. Меняется только вместе с compose.

############################################
# REASONING
############################################
REASONING_PARSER=""
# Parser reasoning-секции.
# Пусто — не добавлять --reasoning-parser.
# Нужен только для моделей, чей reasoning-формат SGLang умеет явно разбирать.
# Значение зависит от модели и версии SGLang; перед включением проверь
# актуальный список parser'ов в документации SGLang.
# Parser может решать, есть ли reasoning, по chat_template_kwargs запроса, а не по
# тому, что выдал шаблон: gigachat4 при reasoning=true от клиента и шаблоне без
# reasoning уносит весь ответ в reasoning_content, content остаётся пустым.
# Если thinking выключен жёстко (свой chat template), такой parser оставляй пустым.

DISABLE_THINKING="1"
# Отключает thinking на уровне server-side chat template defaults.
# Добавляет --default-chat-template-kwargs
# '{"enable_thinking": false, "reasoning": false}': enable_thinking читают
# Qwen3/Qwen3.5, Gemma4 и большинство шаблонов, reasoning — GigaChat4.
# Шаблон, которому ключ не нужен, его просто не читает.
# Клиент может переопределить это per-request через chat_template_kwargs.
# 1 — отключать thinking по умолчанию
# 0 — не добавлять default chat template kwargs

REASONING_EFFORT=""
# Уровень рассуждений по умолчанию для моделей, чей chat template читает
# reasoning_effort (например, Inkling-2: none, minimal, low, medium, high, xhigh,
# max или число от 0.0 до 0.99).
# Добавляет --default-chat-template-kwargs '{"reasoning_effort": ...}':
# число уходит в JSON числом, остальное — строкой.
# Пусто — не добавлять, модель берёт свой дефолт.
# При DISABLE_THINKING=1 не учитывается.

############################################
# TOOL CALLING / STRUCTURED OUTPUTS
############################################
TOOL_CALL_PARSER=""
# Parser tool calls.
# Пусто — не добавлять --tool-call-parser.
# Значение зависит от модели, формата tool calls и версии SGLang.
# Меняй только на parser, который реально поддерживается конкретной моделью/SGLang.

GRAMMAR_BACKEND="xgrammar"
# Backend constrained decoding / tool_choice / structured output.
# xgrammar — дефолтный и основной вариант для tool_choice в SGLang.
# Менять стоит только если упираешься в конкретный баг backend'а.

############################################
# LORA
############################################
ENABLE_LORA="0"
# 1 — включить поддержку LoRA adapters.
# 0 — не добавлять LoRA flags.
# Если LORA_PATHS не пустой, SGLang также включает LoRA для backward compatibility,
# но явный флаг оставлен для читаемости запуска.

LORA_PATHS=()
# Список adapters для --lora-paths.
# Compose монтирует LLM_SGLANG_ADAPTER_MODEL_PATH из .env в /adapter_model.
# Форматы SGLang:
#   LORA_PATHS=("adapter_name=/adapter_model")
#   LORA_PATHS=('{"lora_name":"adapter_name","lora_path":"/adapter_model","pinned":true}')
# Для нескольких adapters добавь несколько элементов массива.

MAX_LORAS_PER_BATCH="1"
# Максимальное число adapters, которые могут участвовать в одном batch.
# Увеличивай только если реально нужны несколько LoRA одновременно.

MAX_LORA_RANK="16"
# Максимальный rank LoRA adapters.
# Должен покрывать rank всех adapters, которые будут загружаться.

LORA_TARGET_MODULES=""
# Список target modules через пробел или "all".
# Пусто — SGLang попробует вывести modules из adapters в LORA_PATHS.

LORA_BACKEND=""
# Backend LoRA kernels.
# Пусто — SGLang выбирает дефолт.
# Задавай явно только при проверенной необходимости.

ENABLE_LORA_OVERLAP_LOADING="0"
# 1 — включить overlap loading LoRA weights с prefill/decode compute.
# Полезно при динамической загрузке adapters, но требует отдельного теста.

############################################
# QUANTIZATION / DTYPE
############################################
DTYPE="auto"
# Тип вычислений.
# auto — безопасный старт, SGLang выбирает по модели.
# half/float16 — часто нужен для AWQ.
# bfloat16 — нормальный вариант для BF16 чекпойнтов, если железо поддерживает.

QUANTIZATION=""
# Явно указать quantization backend.
# Пусто — SGLang пытается определить формат из модели/чекпойнта.
# Возможные значения зависят от версии: fp8, awq, gptq, modelopt_fp4 и т.д.
# Для экспериментов с конкретным backend задавай явно.

KV_CACHE_DTYPE="auto"
# dtype KV cache.
# auto — обычно лучший старт.
# fp8_e4m3/fp8_e5m2 могут экономить память, но способны ухудшить качество.
# Для задач, чувствительных к качеству ответа, сначала тестируй auto.

TRUST_REMOTE_CODE="0"
# Разрешить выполнение custom code из model repo.
# 0 — безопаснее.
# 1 — включать только если модель без этого не стартует и источник доверенный.

LOAD_FORMAT="auto"
# Формат загрузки весов.
# auto — сначала safetensors, потом fallback.
# Обычно не трогать.
# Имеет смысл менять для gguf/bitsandbytes/нестандартных форматов.

MODEL_LOADER_EXTRA_CONFIG=""
# JSON с дополнительными настройками загрузчика.
# Для очень больших моделей иногда ускоряют загрузку multithread load.
# Пример:
#   {"enable_multithread_load": "true", "num_threads": 64}
# Для обычного локального запуска можно оставить пустым.

############################################
# SPECULATIVE DECODING / MTP
############################################
ENABLE_SPECULATIVE_DECODING="0"
# 0 — не включать speculative decoding.
# 1 — добавить параметры ниже.
# Для интерактивных сценариев speculative decoding может снизить latency,
# но это отдельный эксперимент: сложнее отладка, выше риск несовместимости.

SPECULATIVE_ALGORITHM="NEXTN"
# Алгоритм speculative decoding: EAGLE, EAGLE3, NEXTN, STANDALONE, NGRAM.
# NEXTN — alias EAGLE в SGLang и часто используется для MTP-like сценариев.

ASSISTANT_MODEL="/assistant_model"
# Draft/assistant model path или HF repo id.
# Compose монтирует LLM_SGLANG_ASSISTANT_MODEL_PATH из .env в /assistant_model.
# Для NGRAM не нужен и не передаётся.

SPECULATIVE_NUM_STEPS="5"
# Количество speculative draft steps.

SPECULATIVE_EAGLE_TOPK="1"
# top-k для EAGLE/NEXTN-подобных speculative режимов.
# Пусто — не добавлять флаг.

SPECULATIVE_NUM_DRAFT_TOKENS="6"
# Количество draft tokens за speculative step.

SPECULATIVE_DRAFT_MODEL_QUANTIZATION=""
# Квантование draft model.
# Пусто — не добавлять флаг.

############################################
# OBSERVABILITY / LOGGING
############################################
ENABLE_METRICS="1"
# 1 — включить Prometheus /metrics.
# Обычно стоит включать: TTFT, latency, cache hit, token usage, throughput и
# другие метрики нужны для сравнения backend'ов и настроек.

ENABLE_MFU_METRICS="1"
# 1 — включить estimated MFU-related metrics.
# Может быть полезно для глубокого perf-analysis, но для первого запуска не нужно.

COLLECT_TOKENS_HISTOGRAM="1"
# 1 — собирать histogram prompt/generation tokens.
# Полезно для профилей с разной длиной входов/выходов: видно реальное
# распределение prompt/generation tokens.

BUCKET_TIME_TO_FIRST_TOKEN=""
# Кастомные buckets для TTFT histogram.
# Пусто — дефолт SGLang.
# Имеет смысл задать, если хочешь buckets вокруг целевого latency:
# например 0.1 0.2 0.3 0.5 0.75 1 1.5 2 3 5 10 20.

BUCKET_INTER_TOKEN_LATENCY=""
# Кастомные buckets для inter-token latency.
# Пусто — дефолт SGLang.
# Для streaming важен не только TTFT, но и стабильность потока токенов.

BUCKET_E2E_REQUEST_LATENCY=""
# Кастомные buckets для end-to-end latency.
# Пусто — дефолт SGLang.

LOG_LEVEL="info"
# Общий уровень логирования SGLang.
# warning — меньше шума.
# info — нормальная диагностика.
# debug — только для отладки.

LOG_LEVEL_HTTP="warning"
# Уровень HTTP-сервера.
# warning обычно достаточно, чтобы не заливать stdout.

LOG_REQUESTS="1"
# 1 — логировать request metadata/input/output в stdout.
# По умолчанию SGLang request contents не логирует.
# Для production с персональными данными лучше аккуратно:
#   LOG_REQUESTS=1 + LOG_REQUESTS_LEVEL=0/1
#   или выключить и логировать через gateway с redaction.

LOG_REQUESTS_LEVEL="1"
# 0 — metadata без sampling params.
# 1 — metadata + sampling params.
# 2 — metadata + sampling params + partial input/output.
# 3 — полный input/output.
# Для данных с персональной или коммерческой информацией лучше не ставить 3
# без redaction.

LOG_REQUESTS_FORMAT="json"
# text — человекочитаемо.
# json — удобнее парсить и грузить в Loki/ELK/ClickHouse.
# Даже без Loki json-stdout удобнее для будущего pipeline.

UVICORN_ACCESS_LOG_EXCLUDE_PREFIXES="/health /metrics /v1/models"
# Убрать шумные access logs по health/metrics/models.
# Значения добавляются как отдельные argv после флага.

ENABLE_REQUEST_TIME_STATS_LOGGING="1"
# 1 — логировать per-request time stats.
# Полезно для диагностики TTFT/e2e вне Prometheus.

CRASH_DUMP_FOLDER="/tmp/sglang_crash_dump"
# Папка для crash dump последних запросов перед падением.
# Очень полезно для поиска конкретного request/prompt, который валит runtime.
# Поставь пустую строку, если не хочешь хранить такие дампы.

############################################
# RUNTIME / STABILITY
############################################
WATCHDOG_TIMEOUT="300"
# Если forward batch выполняется дольше этого времени, сервер падает,
# чтобы не висеть бесконечно.
# Для нормального interactive serving 300 секунд — достаточно большой потолок.
# Если длинные запросы легитимны, увеличивай.

SOFT_WATCHDOG_TIMEOUT=""
# Мягкий watchdog: дампит debug-информацию, но не обязательно убивает процесс.
# Полезно при расследовании редких зависаний.

DISABLE_CUDA_GRAPH="0"
# 0 — не добавлять --disable-cuda-graph.
# 1 — отключить CUDA graphs.
# Если видишь deadlock/странные CUDA errors, можно попробовать 1.
# Для максимальной производительности лучше сначала оставить 0.

DISABLE_CUSTOM_ALL_REDUCE="1"
# 1 — добавить --disable-custom-all-reduce.
# Как и во vLLM, иногда помогает на consumer multi-GPU и нестабильных связках.
# Если всё стабильно, отдельно тестируй 0 для производительности.

ENABLE_P2P_CHECK="1"
# 1 — добавить --enable-p2p-check.
# Полезно на multi-GPU, если есть подозрение на peer access проблемы.
# Особенно актуально для consumer GPU/PCIe-топологий.

SLEEP_ON_IDLE="0"
# 1 — снизить CPU usage, когда сервер простаивает.
# Для benchmark лучше 0, чтобы не добавлять лишние переменные.

############################################
# EXTRA / EXPERIMENTAL
############################################
EXTRA_ARGS=()
# Сюда складываются дополнительные флаги, которые не хочется выносить
# в отдельные переменные.
# Удобно для быстрых экспериментов и редких SGLang опций.

############################################
# Build argv
############################################
ARGS=()

# Core
ARGS+=("--model-path" "$MODEL_PATH")
ARGS+=("--host" "$HOST")
ARGS+=("--port" "$PORT")

if [[ -n "$TOKENIZER_PATH" ]]; then
  ARGS+=("--tokenizer-path" "$TOKENIZER_PATH")
fi

# Auth / OpenAI API
if [[ -n "$API_KEY" ]]; then
  ARGS+=("--api-key" "$API_KEY")
fi

if [[ -n "$SERVED_MODEL_NAME" ]]; then
  ARGS+=("--served-model-name" "$SERVED_MODEL_NAME")
fi

# Parallelism
ARGS+=("--tp-size" "$TP_SIZE")
ARGS+=("--pp-size" "$PP_SIZE")

if [[ -n "$DP_SIZE" ]]; then
  ARGS+=("--dp-size" "$DP_SIZE")
fi

# Model / memory / scheduling
ARGS+=("--context-length" "$CONTEXT_LENGTH")
ARGS+=("--mem-fraction-static" "$MEM_FRACTION_STATIC")
ARGS+=("--max-running-requests" "$MAX_RUNNING_REQUESTS")
ARGS+=("--max-prefill-tokens" "$MAX_PREFILL_TOKENS")
ARGS+=("--chunked-prefill-size" "$CHUNKED_PREFILL_SIZE")
ARGS+=("--schedule-policy" "$SCHEDULE_POLICY")
ARGS+=("--schedule-conservativeness" "$SCHEDULE_CONSERVATIVENESS")
ARGS+=("--radix-eviction-policy" "$RADIX_EVICTION_POLICY")

if [[ -n "$MAX_TOTAL_TOKENS" ]]; then
  ARGS+=("--max-total-tokens" "$MAX_TOTAL_TOKENS")
fi

if [[ -n "$PREFILL_MAX_REQUESTS" ]]; then
  ARGS+=("--prefill-max-requests" "$PREFILL_MAX_REQUESTS")
fi

if [[ "$DISABLE_RADIX_CACHE" == "1" ]]; then
  ARGS+=("--disable-radix-cache")
fi

if [[ "$ENABLE_CACHE_REPORT" == "1" ]]; then
  ARGS+=("--enable-cache-report")
fi

# Multimodal
if [[ "$LANGUAGE_MODEL_ONLY" == "1" ]]; then
  ARGS+=("--disable-multimodal")
elif [[ -n "$MAX_IMAGES_PER_PROMPT" ]]; then
  ARGS+=("--limit-mm-data-per-request" "{\"image\": $MAX_IMAGES_PER_PROMPT}")
fi

# Reasoning / tool calling
if [[ -n "$REASONING_PARSER" ]]; then
  ARGS+=("--reasoning-parser" "$REASONING_PARSER")
fi

if [[ "$ENABLE_CHAT_TEMPLATE_OVERRIDE" == "1" ]]; then
  if [[ ! -f "$CHAT_TEMPLATE_PATH" || ! -s "$CHAT_TEMPLATE_PATH" ]]; then
    echo "ENABLE_CHAT_TEMPLATE_OVERRIDE=1, but $CHAT_TEMPLATE_PATH is missing or empty: set LLM_SGLANG_CHAT_TEMPLATE_PATH in .env" >&2
    exit 1
  fi
  ARGS+=("--chat-template" "$CHAT_TEMPLATE_PATH")
fi

if [[ "$DISABLE_THINKING" == "1" ]]; then
  ARGS+=("--default-chat-template-kwargs" '{"enable_thinking": false, "reasoning": false}')
elif [[ -n "$REASONING_EFFORT" ]]; then
  if [[ "$REASONING_EFFORT" =~ ^[0-9]+(\.[0-9]+)?$ ]]; then
    ARGS+=("--default-chat-template-kwargs" "{\"reasoning_effort\": $REASONING_EFFORT}")
  else
    ARGS+=("--default-chat-template-kwargs" "{\"reasoning_effort\": \"$REASONING_EFFORT\"}")
  fi
fi

if [[ -n "$TOOL_CALL_PARSER" ]]; then
  ARGS+=("--tool-call-parser" "$TOOL_CALL_PARSER")
fi

if [[ -n "$GRAMMAR_BACKEND" ]]; then
  ARGS+=("--grammar-backend" "$GRAMMAR_BACKEND")
fi

# LoRA
if [[ "$ENABLE_LORA" == "1" ]]; then
  ARGS+=("--enable-lora")
  ARGS+=("--max-loras-per-batch" "$MAX_LORAS_PER_BATCH")
  ARGS+=("--max-lora-rank" "$MAX_LORA_RANK")

  if [[ "${#LORA_PATHS[@]}" -gt 0 ]]; then
    ARGS+=("--lora-paths" "${LORA_PATHS[@]}")
  fi

  if [[ -n "$LORA_TARGET_MODULES" ]]; then
    read -r -a _lora_target_modules <<< "$LORA_TARGET_MODULES"
    ARGS+=("--lora-target-modules" "${_lora_target_modules[@]}")
  fi

  if [[ -n "$LORA_BACKEND" ]]; then
    ARGS+=("--lora-backend" "$LORA_BACKEND")
  fi

  if [[ "$ENABLE_LORA_OVERLAP_LOADING" == "1" ]]; then
    ARGS+=("--enable-lora-overlap-loading")
  fi
fi

# Quantization / dtype
ARGS+=("--dtype" "$DTYPE")
ARGS+=("--kv-cache-dtype" "$KV_CACHE_DTYPE")
ARGS+=("--load-format" "$LOAD_FORMAT")

if [[ -n "$QUANTIZATION" ]]; then
  ARGS+=("--quantization" "$QUANTIZATION")
fi

if [[ "$TRUST_REMOTE_CODE" == "1" ]]; then
  ARGS+=("--trust-remote-code")
fi

if [[ -n "$MODEL_LOADER_EXTRA_CONFIG" ]]; then
  ARGS+=("--model-loader-extra-config" "$MODEL_LOADER_EXTRA_CONFIG")
fi

# Speculative decoding
if [[ "$ENABLE_SPECULATIVE_DECODING" == "1" ]]; then
  ARGS+=("--speculative-algorithm" "$SPECULATIVE_ALGORITHM")

  if [[ "${SPECULATIVE_ALGORITHM^^}" != "NGRAM" && -n "$ASSISTANT_MODEL" ]]; then
    ARGS+=("--speculative-draft-model-path" "$ASSISTANT_MODEL")
  fi

  ARGS+=("--speculative-num-steps" "$SPECULATIVE_NUM_STEPS")
  ARGS+=("--speculative-num-draft-tokens" "$SPECULATIVE_NUM_DRAFT_TOKENS")

  if [[ -n "$SPECULATIVE_EAGLE_TOPK" ]]; then
    ARGS+=("--speculative-eagle-topk" "$SPECULATIVE_EAGLE_TOPK")
  fi

  if [[ -n "$SPECULATIVE_DRAFT_MODEL_QUANTIZATION" ]]; then
    ARGS+=("--speculative-draft-model-quantization" "$SPECULATIVE_DRAFT_MODEL_QUANTIZATION")
  fi
fi

# Observability / metrics
if [[ "$ENABLE_METRICS" == "1" ]]; then
  ARGS+=("--enable-metrics")
fi

if [[ "$ENABLE_MFU_METRICS" == "1" ]]; then
  ARGS+=("--enable-mfu-metrics")
fi

if [[ "$COLLECT_TOKENS_HISTOGRAM" == "1" ]]; then
  ARGS+=("--collect-tokens-histogram")
fi

if [[ -n "$BUCKET_TIME_TO_FIRST_TOKEN" ]]; then
  read -r -a _ttft_buckets <<< "$BUCKET_TIME_TO_FIRST_TOKEN"
  ARGS+=("--bucket-time-to-first-token" "${_ttft_buckets[@]}")
fi

if [[ -n "$BUCKET_INTER_TOKEN_LATENCY" ]]; then
  read -r -a _itl_buckets <<< "$BUCKET_INTER_TOKEN_LATENCY"
  ARGS+=("--bucket-inter-token-latency" "${_itl_buckets[@]}")
fi

if [[ -n "$BUCKET_E2E_REQUEST_LATENCY" ]]; then
  read -r -a _e2e_buckets <<< "$BUCKET_E2E_REQUEST_LATENCY"
  ARGS+=("--bucket-e2e-request-latency" "${_e2e_buckets[@]}")
fi

ARGS+=("--log-level" "$LOG_LEVEL")
ARGS+=("--log-level-http" "$LOG_LEVEL_HTTP")

if [[ "$LOG_REQUESTS" == "1" ]]; then
  ARGS+=("--log-requests")
  ARGS+=("--log-requests-level" "$LOG_REQUESTS_LEVEL")
  ARGS+=("--log-requests-format" "$LOG_REQUESTS_FORMAT")
  ARGS+=("--log-requests-target" "stdout")
fi

if [[ -n "$UVICORN_ACCESS_LOG_EXCLUDE_PREFIXES" ]]; then
  read -r -a _exclude_prefixes <<< "$UVICORN_ACCESS_LOG_EXCLUDE_PREFIXES"
  ARGS+=("--uvicorn-access-log-exclude-prefixes" "${_exclude_prefixes[@]}")
fi

if [[ "$ENABLE_REQUEST_TIME_STATS_LOGGING" == "1" ]]; then
  ARGS+=("--enable-request-time-stats-logging")
fi

if [[ -n "$CRASH_DUMP_FOLDER" ]]; then
  mkdir -p "$CRASH_DUMP_FOLDER"
  ARGS+=("--crash-dump-folder" "$CRASH_DUMP_FOLDER")
fi

# Runtime / stability
ARGS+=("--watchdog-timeout" "$WATCHDOG_TIMEOUT")

if [[ -n "$SOFT_WATCHDOG_TIMEOUT" ]]; then
  ARGS+=("--soft-watchdog-timeout" "$SOFT_WATCHDOG_TIMEOUT")
fi

if [[ "$DISABLE_CUDA_GRAPH" == "1" ]]; then
  ARGS+=("--disable-cuda-graph")
fi

if [[ "$DISABLE_CUSTOM_ALL_REDUCE" == "1" ]]; then
  ARGS+=("--disable-custom-all-reduce")
fi

if [[ "$ENABLE_P2P_CHECK" == "1" ]]; then
  ARGS+=("--enable-p2p-check")
fi

if [[ "$SLEEP_ON_IDLE" == "1" ]]; then
  ARGS+=("--sleep-on-idle")
fi

# Extra
if [[ "${#EXTRA_ARGS[@]}" -gt 0 ]]; then
  ARGS+=("${EXTRA_ARGS[@]}")
fi

# GPU
if [[ -n "$CUDA_VISIBLE_DEVICES" ]]; then
  export CUDA_VISIBLE_DEVICES
fi

############################################
# Pretty print config
############################################
echo "SGLang model:             $MODEL_PATH"
echo "listen:                   $HOST:$PORT"
echo "api key:                  $([[ -n "$API_KEY" ]] && echo enabled || echo disabled)"
echo "served model name:        $([[ -n "$SERVED_MODEL_NAME" ]] && echo "$SERVED_MODEL_NAME" || echo "$MODEL_PATH")"
echo
echo "tp:                       $TP_SIZE"
echo "pp:                       $PP_SIZE"
echo "dp:                       $([[ -n "$DP_SIZE" ]] && echo "$DP_SIZE" || echo disabled)"
echo "cuda visible devices:     ${CUDA_VISIBLE_DEVICES:-not set}"
echo
echo "context length:           $CONTEXT_LENGTH"
echo "mem fraction static:      $MEM_FRACTION_STATIC"
echo "max running requests:     $MAX_RUNNING_REQUESTS"
echo "max total tokens:         $([[ -n "$MAX_TOTAL_TOKENS" ]] && echo "$MAX_TOTAL_TOKENS" || echo auto)"
echo "max prefill tokens:       $MAX_PREFILL_TOKENS"
echo "chunked prefill size:     $CHUNKED_PREFILL_SIZE"
echo "prefill max requests:     $([[ -n "$PREFILL_MAX_REQUESTS" ]] && echo "$PREFILL_MAX_REQUESTS" || echo unlimited)"
echo "schedule policy:          $SCHEDULE_POLICY"
echo "schedule conservatism:    $SCHEDULE_CONSERVATIVENESS"
echo
echo "radix cache:              $([[ "$DISABLE_RADIX_CACHE" == "1" ]] && echo disabled || echo enabled)"
echo "radix eviction policy:    $RADIX_EVICTION_POLICY"
echo "cache report:             $([[ "$ENABLE_CACHE_REPORT" == "1" ]] && echo enabled || echo disabled)"
echo
echo "language model only:      $([[ "$LANGUAGE_MODEL_ONLY" == "1" ]] && echo enabled || echo disabled)"
echo "max images per prompt:    $(if [[ "$LANGUAGE_MODEL_ONLY" == "1" ]]; then echo "ignored (language model only)"; elif [[ -n "$MAX_IMAGES_PER_PROMPT" ]]; then echo "$MAX_IMAGES_PER_PROMPT"; else echo "SGLang default"; fi)"
echo
echo "reasoning parser:         $([[ -n "$REASONING_PARSER" ]] && echo "$REASONING_PARSER" || echo disabled)"
echo "chat template:            $([[ "$ENABLE_CHAT_TEMPLATE_OVERRIDE" == "1" ]] && echo "override $CHAT_TEMPLATE_PATH" || echo "model default")"
echo "thinking disabled:        $([[ "$DISABLE_THINKING" == "1" ]] && echo enabled || echo disabled)"
echo "reasoning effort:         $(if [[ "$DISABLE_THINKING" == "1" ]]; then echo "ignored (thinking disabled)"; elif [[ -n "$REASONING_EFFORT" ]]; then echo "$REASONING_EFFORT"; else echo "model default"; fi)"
echo "tool call parser:         $([[ -n "$TOOL_CALL_PARSER" ]] && echo "$TOOL_CALL_PARSER" || echo disabled)"
echo "grammar backend:          $GRAMMAR_BACKEND"
echo
echo "lora:                     $([[ "$ENABLE_LORA" == "1" ]] && echo enabled || echo disabled)"
echo "lora paths:               $([[ "${#LORA_PATHS[@]}" -gt 0 ]] && printf '%s ' "${LORA_PATHS[@]}" || echo disabled)"
echo "max loras per batch:      $MAX_LORAS_PER_BATCH"
echo "max lora rank:            $MAX_LORA_RANK"
echo
echo "dtype:                    $DTYPE"
echo "quantization:             $([[ -n "$QUANTIZATION" ]] && echo "$QUANTIZATION" || echo auto/model)"
echo "kv cache dtype:           $KV_CACHE_DTYPE"
echo "trust remote code:        $([[ "$TRUST_REMOTE_CODE" == "1" ]] && echo enabled || echo disabled)"
echo
echo "speculative decoding:     $([[ "$ENABLE_SPECULATIVE_DECODING" == "1" ]] && echo enabled || echo disabled)"
echo "speculative algorithm:    $SPECULATIVE_ALGORITHM"
echo "assistant model:          $([[ -n "$ASSISTANT_MODEL" ]] && echo "$ASSISTANT_MODEL" || echo none)"
echo
echo "metrics:                  $([[ "$ENABLE_METRICS" == "1" ]] && echo enabled || echo disabled)"
echo "request logging:          $([[ "$LOG_REQUESTS" == "1" ]] && echo enabled || echo disabled)"
echo "request log level:        $LOG_REQUESTS_LEVEL"
echo "request log format:       $LOG_REQUESTS_FORMAT"
echo "crash dump folder:        $([[ -n "$CRASH_DUMP_FOLDER" ]] && echo "$CRASH_DUMP_FOLDER" || echo disabled)"
echo
echo "disable cuda graph:       $([[ "$DISABLE_CUDA_GRAPH" == "1" ]] && echo yes || echo no)"
echo "disable custom allreduce: $([[ "$DISABLE_CUSTOM_ALL_REDUCE" == "1" ]] && echo yes || echo no)"
echo "p2p check:                $([[ "$ENABLE_P2P_CHECK" == "1" ]] && echo enabled || echo disabled)"
echo

LAUNCHER=(sglang serve)

echo "full command:"
_printable=("${ARGS[@]}")
for i in "${!_printable[@]}"; do
  if [[ "${_printable[$i]}" == "--api-key" ]]; then
    _printable[$((i + 1))]="***"
  fi
done
printf ' %q' "${LAUNCHER[@]}" "${_printable[@]}"
echo
echo

exec "${LAUNCHER[@]}" "${ARGS[@]}"
