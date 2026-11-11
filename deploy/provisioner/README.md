# LLM-движок со шлюзом для gpu-inference-provisioner

Самодостаточный стек «vLLM + шлюз + метрики машины» для запуска через
gpu-inference-provisioner (далее — провижнер). Каталог не зависит от остальных
файлов репозитория. Настройки конкретного развёртывания (`.env`,
`serve_vllm.sh`), веса и образы лежат на NFS, в git их нет.

## Как это устроено

Развёртывание — две стадии (два стека в `node.json` провижнера):

```text
 провижнер: монтирует NFS-тома из node.json
   /mnt/llm-gateway/deploy  ← каталог развёртывания (.env, serve_vllm.sh)
   /mnt/llm-gateway/images  ← архивы образов
   /mnt/llm-gateway/models  ← веса
        │
        ▼
 стадия 1: bootstrap.yaml (сервис bootstrap)
   копирует .env и serve_vllm.sh из /deploy в каталог проекта,
   docker load образов из PRELOAD_IMAGES, если их ещё нет,
   отвечает 200 на 127.0.0.1:9898/ready и завершается
        │  depends_on
        ▼
 стадия 2: docker-compose.yaml
   vllm, llm-gateway, gateway-vmagent,
   llm-node-exporter, llm-dcgm-exporter, llm-vmagent
   Compose сам читает скопированный .env из каталога проекта
        │
        ▼
 smoke движка → регистрация движка в GPU Monitor
```

Почему так:

- **Провижнер проверяет compose обеих стадий до того, как что-то запустит.** На
  новой машине `.env` ещё не скопирован, поэтому у всех `${...}` в compose есть
  значения по умолчанию, а `node.json` не передаёт стадии 2 `env_file`. После
  стадии 1 `.env` лежит в каталоге проекта, и Compose подхватывает его сам.
  Умолчания нужны только для проверки: образы шлюза и тестов без `.env` имеют
  тег `:unset` и не запустятся.
- **Стадия 1 завершается сама.** `up -d` заново запускает остановленный
  контейнер, но не трогает работающий. Поэтому при каждом запуске провижнера
  копирование повторяется, и правки `.env` на NFS доезжают.
- **Стадия 1 работает на образе самого провижнера** (`gpu-inference-provisioner:local`):
  он есть на каждой машине с провижнером и содержит python3 и docker CLI.
- **Точки монтирования фиксированы** (`/mnt/llm-gateway/{deploy,images,models}`):
  на них ссылаются compose-файлы. С какого NFS-сервера и экспорта они берутся,
  задаёт только `node.json`.

## Состав

```text
bootstrap.yaml                стадия 1
bootstrap.py                  что делает стадия 1
docker-compose.yaml           стадия 2: движок, шлюз, экспортеры и агенты метрик; smoke под профилем test
.env.example                  шаблон .env развёртывания
serve_vllm.example.sh         шаблон serve_vllm.sh развёртывания
configs/gateway-vmagent.yaml  что gateway-vmagent отправляет в VictoriaMetrics
configs/llm-vmagent.yaml      что llm-vmagent отправляет в VictoriaMetrics
node.example.json             шаблон /etc/gpu-deployment/node.json
```

| Сервис | Стадия | Что делает | `restart` |
| --- | --- | --- | --- |
| `bootstrap` | 1 | копирует файлы развёртывания, грузит образы, отвечает `/ready`, завершается | `"no"` |
| `vllm` | 2 | движок; веса только с NFS, read-only | `"no"`: им управляет провижнер |
| `llm-gateway` | 2 | шлюз перед движком, ходит в `vllm:8000` по compose-сети | `unless-stopped` |
| `gateway-vmagent` | 2 | метрики шлюза и движка → VictoriaMetrics | `unless-stopped` |
| `llm-node-exporter` | 2 | метрики машины; host-сеть, порт `LLM_NODE_EXPORTER_PORT` | `unless-stopped` |
| `llm-dcgm-exporter` | 2 | метрики всех GPU машины; наружу не публикуется | `unless-stopped` |
| `llm-vmagent` | 2 | метрики машины и GPU → VictoriaMetrics с меткой `host` | `unless-stopped` |
| `llm-smoke-tests` | 2 | контракт движка, запускает провижнер | — |
| `gateway-smoke-tests` | 2 | контракт и сессии шлюза, только вручную | — |

## Что подготовить

### На NFS

1. **Каталог развёртывания** — свой на каждое развёртывание (движок на
   машине). В нём два файла:
   - `.env` — из `.env.example`;
   - `serve_vllm.sh` — из `serve_vllm.example.sh`.

   Правится только здесь: копия в каталоге проекта перезаписывается при
   каждом запуске.
2. **Веса** — в каталоге, который монтируется в `/mnt/llm-gateway/models`. В
   `.env` пути указываются внутри него:
   `LLM_VLLM_MODEL_PATH=/mnt/llm-gateway/models/<модель>`,
   `LLM_VLLM_ADAPTER_MODEL_PATH=/mnt/llm-gateway/models/<адаптер>`.
3. **Архивы образов** — в каталоге, который монтируется в
   `/mnt/llm-gateway/images`. В `.env` они перечисляются в `PRELOAD_IMAGES`
   как `образ=архив`, путь архива относительно этого каталога. Один архив
   может содержать несколько образов. Образы, которых нет в списке, Compose
   скачивает из registry.

### В `.env`

- `PRELOAD_IMAGES`; `GATEWAY_IMAGE` и `SMOKE_TESTS_IMAGE` — те же теги;
- `LLM_VLLM_MODEL_PATH`, `LLM_VLLM_ADAPTER_MODEL_PATH` — внутри
  `/mnt/llm-gateway/models`;
- `LLM_GPU_DEVICES` — GPU движка, те же, что `deviceIndexes` в `node.json`;
- `GATEWAY_ENGINE_ID`, `GATEWAY_HOST_ID`, `LLM_HOST_ID`, адреса центральных
  Valkey, Loki, Tempo и VictoriaMetrics;
- `SMOKE_MODEL` — модель, которую отдаёт движок.

### На машине

Провижнер установлен и готов по своему README (Docker, NVIDIA Container
Toolkit, образ `gpu-inference-provisioner:local`, `/var/lib/gpu-deployment`,
`rshared` на `/mnt`). Дальше:

```bash
sudo mkdir -p /opt/model-projects/llm-gateway
sudo cp -r deploy/provisioner/. /opt/model-projects/llm-gateway/
sudo install -d -m 0750 /etc/gpu-deployment
sudo install -m 0600 /opt/model-projects/llm-gateway/node.example.json /etc/gpu-deployment/node.json
sudoedit /etc/gpu-deployment/node.json
```

`.env` и `serve_vllm.sh` в каталог проекта вручную не кладутся — их приносит
стадия 1.

## `node.json`

JSON читается буквально, переменные в нём не подставляются. Замените:

| Поле | Что указать |
| --- | --- |
| `node.name` | имя узла в Monitor: `[a-z0-9-]`, до 63 символов |
| `node.ipv4` | адрес машины, по которому потребители и Monitor достают порт шлюза |
| `monitor_url` | корень GPU Monitor (`https://host`), без пути: путь клиент провижнера отбрасывает |
| `volumes.*.server`, `.export` | NFS-сервер и экспорты: веса, каталог развёртывания, архивы образов. Можно монтировать подкаталоги одного экспорта |
| `volumes.*.options` | подмножество фактических опций монтирования: если NFS-сервер уже смонтирован на машине, провижнер сверяет их с ним |
| `engines[].models[].name` | публичные имена моделей: `SERVED_MODEL_NAME` и имена LoRA из `serve_vllm.sh` |
| `engines[].deviceIndexes` | индексы GPU хоста, те же, что `LLM_GPU_DEVICES` |
| порты `9900` / `9090` / `9898` | `LLM_HTTP_PORT`, `GATEWAY_HTTP_PORT` из `.env` и порт `/ready` стадии 1, если они другие |

`mount_path` томов и пути `/opt/model-projects/llm-gateway` не меняйте: на них
ссылаются compose-файлы.

В Monitor движок регистрируется **портом шлюза** (`port` и `metricsPort` —
9090): потребители ходят через шлюз, а `/metrics` шлюза проксирует метрики
vLLM. Порт vLLM нужен только провижнеру для `/health` и `/version`.

Если образы не берутся с NFS, том `llm-gateway-images` можно убрать из
`node.json` (и из `nfs_volumes` стадии 1): стадия 1 тогда видит пустой
локальный каталог, а `PRELOAD_IMAGES` оставляется пустым.

## Проверка и запуск

Из каталога провижнера (`/opt/gpu-inference-provisioner`):

```bash
sudo docker compose -f docker-compose.yaml run --rm deploy-node \
  deploy-node --config /etc/gpu-deployment/node.json --check-config

sudo docker compose -f docker-compose.yaml run --rm deploy-node
sudo cat /var/lib/gpu-deployment/report.json
```

Если что-то не так со стадией 1, смотрите `docker logs llm-gateway-bootstrap`:
скрипт пишет, что скопировано, что загружено и почему остановился. При
ошибке он завершается, не открыв `/ready`, и провижнер пропускает стадию 2.
Ждать он будет до конца `timeouts.readiness`.

Smoke шлюза запускается вручную и пишет настоящие сессии в центральные Valkey,
Loki, Tempo и Monitor:

```bash
cd /opt/model-projects/llm-gateway
sudo docker compose --profile test run --rm --no-deps gateway-smoke-tests
```

## Что учесть

- **Одно такое развёртывание на машину.** Точки монтирования, имена
  контейнеров и проект стадии 1 фиксированы. Регистрация в Monitor заменяет
  весь список движков узла, так что все движки машины описываются в одном
  `node.json`.
- **Перерыв в обслуживании.** Каждый запуск сначала регистрирует узел пустым,
  а `up -d` пересоздаёт `vllm`, если поменялась его конфигурация, — с
  перезагрузкой весов.
- **После перезагрузки** `vllm` сам не поднимается (`restart: "no"`): движки
  возвращает новый запуск провижнера.
- **Удаление движка.** Провижнер не останавливает то, что убрано из
  `node.json`, и не размонтирует NFS.
