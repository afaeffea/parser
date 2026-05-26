# АвиаБЗ parser

Веб-приложение для извлечения базы знаний из PDF РПУН/FIM:

- локальный парсинг PDF в `OP` и `EXMAN` CSV;
- LLM-адаптация через OpenAI по ручному включению;
- сохранение локальных шаблонов парсинга для повторного запуска без ChatGPT API;
- встроенная SQLite-база по умолчанию.

`Procfile` и `railway.json` не нужны для обычной передачи проекта архивом. Это файлы под конкретные PaaS-платформы. Для условного сервера в проекте есть `Dockerfile`, `docker-compose.yml` и инструкция ниже.

## Как собрать архив для передачи

На Windows из корня проекта:

```powershell
.\scripts\package_project.ps1
```

Готовый архив появится здесь:

```text
dist/aviabz-parser.zip
```

Скрипт не кладёт в архив:

- `.env`;
- `.git`;
- `.venv`;
- `dist`;
- `generated`;
- `data/*.sqlite3`;
- `__pycache__`.

Это важно: в архиве не должно быть секретных ключей, локальной базы и старых результатов обработки.

## Развёртывание на сервере через Docker Compose

Рекомендуемый вариант для передачи другому пользователю.

Требования на сервере:

- Linux-сервер;
- Docker;
- Docker Compose plugin.

1. Распаковать архив на сервере:

```bash
sudo mkdir -p /opt/aviabz-parser
sudo unzip aviabz-parser.zip -d /opt/aviabz-parser
sudo chown -R $USER:$USER /opt/aviabz-parser
cd /opt/aviabz-parser
```

2. Создать файл настроек:

```bash
cp .env.example .env
nano .env
```

Минимально можно оставить `OPENAI_API_KEY` пустым. Тогда локальный парсер и сохранённые локальные шаблоны будут работать, но LLM-адаптация будет недоступна.

3. Создать папки для постоянных данных:

```bash
mkdir -p data generated
```

4. Запустить приложение:

```bash
docker compose up -d --build
```

5. Открыть в браузере:

```text
http://SERVER_IP:5000/
```

Проверка состояния:

```bash
docker compose ps
docker compose logs -f
curl http://127.0.0.1:5000/health
```

Остановка:

```bash
docker compose down
```

Обновление после новой версии архива:

```bash
docker compose down
unzip -o aviabz-parser.zip -d /opt/aviabz-parser
docker compose up -d --build
```

Перед обновлением желательно сохранить `data/aviabz.sqlite3` и папку `generated`, если результаты нужны.

## Ручное развёртывание на Ubuntu без Docker

1. Установить зависимости:

```bash
sudo apt update
sudo apt install -y python3 python3-venv python3-pip unzip
```

2. Распаковать проект:

```bash
sudo mkdir -p /opt/aviabz-parser
sudo unzip aviabz-parser.zip -d /opt/aviabz-parser
sudo chown -R $USER:$USER /opt/aviabz-parser
cd /opt/aviabz-parser
```

3. Создать виртуальное окружение и поставить Python-зависимости:

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
```

4. Создать настройки:

```bash
cp .env.example .env
nano .env
mkdir -p data generated
```

5. Проверить запуск:

```bash
. .venv/bin/activate
gunicorn app:app --bind 0.0.0.0:5000 --workers 1 --threads 8 --timeout 600
```

После проверки откройте:

```text
http://SERVER_IP:5000/
```

## systemd-служба

Для постоянного запуска создайте файл:

```bash
sudo nano /etc/systemd/system/aviabz-parser.service
```

Содержимое:

```ini
[Unit]
Description=Aviabz Parser
After=network.target

[Service]
WorkingDirectory=/opt/aviabz-parser
EnvironmentFile=/opt/aviabz-parser/.env
ExecStart=/opt/aviabz-parser/.venv/bin/gunicorn app:app --bind 0.0.0.0:5000 --workers 1 --threads 8 --timeout 600
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

Запуск службы:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now aviabz-parser
sudo systemctl status aviabz-parser
```

Логи:

```bash
journalctl -u aviabz-parser -f
```

## Nginx reverse proxy

Если нужно открыть приложение через домен и порт 80:

```nginx
server {
    listen 80;
    server_name example.com;

    client_max_body_size 200M;

    location / {
        proxy_pass http://127.0.0.1:5000;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

После настройки:

```bash
sudo nginx -t
sudo systemctl reload nginx
```

## Переменные окружения

Основные настройки находятся в `.env`:

```env
OPENAI_API_KEY=
OPENAI_ANALYSIS_MODEL=gpt-5.4
OPENAI_REASONING_EFFORT=high
OPENAI_ANALYSIS_PAGE_LIMIT=30
OPENAI_ANALYSIS_TIMEOUT_SEC=600
PORT=5000
AVIABZ_DB_PATH=data/aviabz.sqlite3
```

`OPENAI_API_KEY` нужен только для LLM-адаптации. Без него можно пользоваться локальным парсером и сохранёнными локальными шаблонами.

По умолчанию используется SQLite:

```text
data/aviabz.sqlite3
```

Для нескольких пользователей или production-нагрузки лучше подключить PostgreSQL:

```env
DATABASE_URL=postgresql://user:password@host:5432/database
```

## Замена OpenAI на Qwen

Проект из коробки написан под OpenAI API: используется библиотека `openai`, загрузка PDF через `client.files.create(...)` и вызовы `client.responses.*`.

Qwen/DashScope предоставляет OpenAI-compatible API, поэтому часть кода можно оставить, но полная замена не сводится только к смене названия модели. У Qwen отличаются:

- `base_url`;
- API-ключ;
- назначение файла при загрузке PDF;
- поддержка параметров `background`, `reasoning`, `text.format.json_schema`;
- endpoint для статистики расходов.

Официальные страницы, которые полезно держать рядом:

- Qwen OpenAI-compatible Responses API: `https://docs.qwencloud.com/api-reference/chat/openai-responses`
- Qwen File API: `https://docs.qwencloud.com/api-reference/platform-api/file`
- Alibaba Cloud Model Studio / DashScope OpenAI-compatible вызовы: `https://www.alibabacloud.com/help/en/model-studio/use-qwen-by-calling-api`

### 1. Настройки `.env`

В `.env` добавьте отдельные переменные под Qwen:

```env
LLM_PROVIDER=qwen
DASHSCOPE_API_KEY=ваш_qwen_dashscope_key
LLM_BASE_URL=https://dashscope-intl.aliyuncs.com/compatible-mode/v1
OPENAI_ANALYSIS_MODEL=qwen-long-latest
LLM_FILE_PURPOSE=file-extract
```

Пояснения:

- `DASHSCOPE_API_KEY` — ключ Qwen/DashScope.
- `LLM_BASE_URL` — OpenAI-compatible endpoint Qwen.
- `OPENAI_ANALYSIS_MODEL` можно оставить с таким именем, чтобы не переписывать весь UI. Внутри туда просто записывается модель Qwen.
- `qwen-long-latest` удобнее для длинных документов. Если в вашем аккаунте доступна специализированная модель для документов, можно указать её.
- `LLM_FILE_PURPOSE=file-extract` нужен для загрузки документов в Qwen File API.

### 2. Заменить создание клиента

Откройте файл:

```text
fim_parser/llm_analysis.py
```

Найдите метод:

```python
def _build_client(self) -> Any:
```

Замените его на вариант с поддержкой Qwen:

```python
def _build_client(self) -> Any:
    from .storage import get_setting as _gs

    provider = os.getenv("LLM_PROVIDER", "openai").strip().lower()

    if provider == "qwen":
        api_key = os.getenv("DASHSCOPE_API_KEY") or os.getenv("OPENAI_API_KEY")
        base_url = os.getenv(
            "LLM_BASE_URL",
            "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
        )
    else:
        api_key = _gs("openai_api_key") or os.getenv("OPENAI_API_KEY")
        base_url = os.getenv("OPENAI_BASE_URL", "").strip() or None

    if not api_key:
        raise RuntimeError("Не найден API-ключ LLM. Проверьте .env.")

    try:
        from openai import OpenAI
        import httpx as _httpx
    except ImportError as exc:
        raise RuntimeError("Не установлена библиотека openai. Выполните установку зависимостей.") from exc

    proxy = _gs("openai_proxy") or os.getenv("OPENAI_PROXY")
    http_client = _httpx.Client(proxy=proxy, timeout=DEFAULT_TIMEOUT_SEC) if proxy else None

    kwargs = {"api_key": api_key, "http_client": http_client}
    if base_url:
        kwargs["base_url"] = base_url

    return OpenAI(**kwargs)
```

После этого один и тот же Python SDK будет ходить либо в OpenAI, либо в Qwen-compatible endpoint.

### 3. Заменить загрузку PDF

В том же файле найдите:

```python
def _upload_pdf_excerpt(self, client: Any, excerpt_path: Path) -> str:
```

Замените тело метода:

```python
def _upload_pdf_excerpt(self, client: Any, excerpt_path: Path) -> str:
    purpose = os.getenv("LLM_FILE_PURPOSE", "user_data")
    if os.getenv("LLM_PROVIDER", "").strip().lower() == "qwen":
        purpose = os.getenv("LLM_FILE_PURPOSE", "file-extract")

    with excerpt_path.open("rb") as handle:
        uploaded = client.files.create(file=handle, purpose=purpose)
    return uploaded.id
```

Почему это нужно:

- OpenAI в проекте использует `purpose="user_data"`;
- Qwen для извлечения из документов использует `purpose="file-extract"`.

### 4. Упростить payload для Qwen

В текущем проекте OpenAI получает строгую JSON Schema:

```python
"text": {
    "format": {
        "type": "json_schema",
        ...
    }
}
```

Для Qwen-compatible режима надёжнее сначала убрать OpenAI-only `json_schema` и попросить модель вернуть чистый JSON через prompt.

В методе `_build_base_payload(...)` замените начало `payload` на условный вариант:

```python
provider = os.getenv("LLM_PROVIDER", "openai").strip().lower()
json_instruction = "\n\nВерни только валидный JSON без markdown, пояснений и блока ```."

payload: dict[str, Any] = {
    "model": self.model,
    "input": [
        {
            "role": "user",
            "content": [
                {"type": "input_text", "text": prompt_text + json_instruction},
                {"type": "input_file", "file_id": file_id},
            ],
        }
    ],
}

if provider != "qwen":
    payload["text"] = {
        "format": {
            "type": "json_schema",
            "name": schema_name,
            "schema": schema,
            "strict": True,
        }
    }
```

Ниже в этом же методе оставьте OpenAI reasoning только для OpenAI:

```python
if provider != "qwen" and is_reasoning_model(self.model):
    payload["reasoning"] = {"effort": self.reasoning_effort, "summary": "detailed"}
```

Температуру можно оставить, но если Qwen вернёт ошибку по параметру `temperature`, код уже умеет повторять запрос без неё.

### 5. Отключить OpenAI background/streaming для Qwen

В методе `_run_call(...)` Qwen лучше вызывать синхронно. В начало метода добавьте:

```python
provider = os.getenv("LLM_PROVIDER", "openai").strip().lower()
if provider == "qwen":
    qwen_payload = {
        key: value
        for key, value in payload.items()
        if key not in ("background", "stream", "reasoning")
    }
    try:
        return client.responses.create(**qwen_payload)
    except Exception as exc:
        if self.temperature is None or not should_retry_without_temperature(exc):
            raise
        qwen_payload.pop("temperature", None)
        return client.responses.create(**qwen_payload)
```

После этого существующий OpenAI streaming/background-код останется для OpenAI, а Qwen будет работать через обычный синхронный `responses.create`.

### 6. Исправить прямое извлечение `extract_work_items`

В `extract_work_items(...)` сейчас отдельно создаётся `request_payload` с:

```python
"background": self.background,
"text": {
    "format": {
        "type": "json_schema",
        ...
    }
}
```

Для Qwen добавьте после создания `request_payload`:

```python
if os.getenv("LLM_PROVIDER", "openai").strip().lower() == "qwen":
    request_payload.pop("background", None)
    request_payload.pop("text", None)
    request_payload["input"][0]["content"][0]["text"] += (
        "\n\nВерни только валидный JSON вида "
        '{"work_items": [...]} без markdown и пояснений.'
    )
```

И reasoning ниже тоже ограничьте OpenAI:

```python
if os.getenv("LLM_PROVIDER", "openai").strip().lower() != "qwen" and is_reasoning_model(self.model):
    request_payload["reasoning"] = {"effort": self.reasoning_effort}
```

### 7. Переименовать пользовательские надписи

Это необязательно, но чтобы интерфейс не писал `OpenAI`, можно заменить текстовые сообщения:

В `fim_parser/job_status.py`:

```python
"llm_uploading_excerpt": {"label": "Загружаем PDF-фрагмент в LLM", ...}
```

В `fim_parser/llm_analysis.py` заменить строки вида:

```python
_log("Загружаю фрагмент документа в OpenAI…")
```

на:

```python
_log("Загружаю фрагмент документа в LLM…")
```

### 8. Отключить статистику OpenAI usage

Endpoint:

```text
/api/openai/usage
```

в `app.py` ходит в OpenAI billing/usage endpoints. Для Qwen он не подходит.

Варианты:

- оставить как есть, но не использовать в UI;
- скрыть кнопку/раздел статистики;
- переписать endpoint под billing API вашего Qwen/DashScope-аккаунта, если он доступен.

### 9. Проверка после замены

После правок:

```bash
python -m compileall -q app.py fim_parser
```

Для Docker:

```bash
docker compose up -d --build
docker compose logs -f
```

Проверить состояние:

```bash
curl http://127.0.0.1:5000/health
curl http://127.0.0.1:5000/debug-error
```

Затем в интерфейсе:

1. загрузите небольшой PDF;
2. выберите `LLM-адаптация`;
3. запустите обработку;
4. если Qwen вернул невалидный JSON, уменьшите PDF-лимит:

```env
OPENAI_ANALYSIS_PAGE_LIMIT=10
```

и попробуйте снова.

### 10. Важные ограничения

- Локальный парсер и сохранённые локальные шаблоны не зависят от OpenAI/Qwen.
- Qwen-замена нужна только для режима `LLM-адаптация`.
- OpenAI `json_schema` даёт более строгий JSON. При Qwen через prompt может потребоваться несколько прогонов и более жёсткая формулировка промпта.
- Если Qwen Responses API в вашем аккаунте не принимает `input_file`, используйте Qwen File API по документации или передавайте в модель извлечённый текст PDF вместо файла.
- Для production после замены обязательно проверьте 2 сценария: подходящий PDF и неподходящий PDF.

## Что сохранять при переносе

Если нужно перенести уже накопленные данные:

- `data/aviabz.sqlite3` — база документов, шаблонов и правил;
- `generated/` — PDF, CSV, архивы и отчёты по обработкам;
- `.env` — настройки сервера, но его нельзя отправлять третьим лицам с реальным API-ключом.

## Быстрая диагностика

Проверка приложения:

```bash
curl http://127.0.0.1:5000/health
```

Проверка БД и папок:

```bash
curl http://127.0.0.1:5000/debug-error
```

Если приложение не стартует:

- проверьте `.env`;
- проверьте, что порт `5000` свободен;
- проверьте права на папки `data` и `generated`;
- посмотрите `docker compose logs -f` или `journalctl -u aviabz-parser -f`.
