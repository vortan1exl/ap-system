# Проверка уникальности студенческих работ — рабочий учебный макет

Локальный демонстрационный прототип на Django 5.2. Локальный запуск использует SQLite и не требует Docker, PostgreSQL, Nginx, Redis и интернета во время показа. Сравнение идёт с локальной базой источников; внешняя ИС университета заменена локальным mock-сервисом. Контейнерный вариант (Docker Compose, вариант 2) включает PostgreSQL 14, Nginx, `web` и `mock` — см. раздел «Запуск в Docker (PostgreSQL 14 + Nginx + веб + mock ИС)».

Это не промышленная сборка из отчётов: реализована необходимая база (рабочий сквозной сценарий), а не полный стенд приёмки. Список ограничений — ниже.

## Требования и окружение

- Windows, виртуальное окружение `.venv` в корне проекта: Django 5.2.20, python-docx, pymupdf, reportlab, pymorphy3, pytest (рабочие версии зафиксированы в `requirements.txt`). Драйвер PostgreSQL `psycopg[binary]` нужен только контейнерному образу; хост-запуску и тестам на SQLite он не требуется.
- Команды выполняются из `D:\SSAU\ap-system` в PowerShell. Для вывода с кириллицей: `$env:PYTHONUTF8='1'`.
- Docker не требуется для локального запуска. Для контейнерного варианта нужен Docker Desktop (Linux-контейнеры); интернет — только на этапе первой сборки/загрузки образов (`python:3.13-slim`, зависимости из `requirements.txt`, `postgres:14-alpine`, `nginx:1.27-alpine`).

## Быстрый запуск

```powershell
Set-Location D:\SSAU\ap-system
$env:PYTHONUTF8='1'

# 1. Проверка конфигурации и миграции
.\.venv\Scripts\python.exe manage.py check
.\.venv\Scripts\python.exe manage.py migrate

# 2. Демо-данные (идемпотентно; только при DEMO=1 или с флагами --demo/--allow)
$env:DEMO='1'
.\.venv\Scripts\python.exe manage.py seed_demo
# --no-admin отключает создание admin; DEMO_ADMIN=0 делает то же самое

# 3. Веб-сервер: http://127.0.0.1:8000/
.\.venv\Scripts\python.exe manage.py runserver 127.0.0.1:8000

# 4. Mock ИС университета (отдельное окно): http://127.0.0.1:8090/health
.\.venv\Scripts\python.exe integration\mock_server.py
```

`seed_demo` создаёт группы 6233/6234, демо-пользователей и активный источник `src_112` («Наблюдения за влажностью в теплице», текст из `docs/demo/sources/src_112.txt`, 4 абзаца, 47 шинглов). Повторный запуск не создаёт дублей и достраивает шинглы, если их ещё нет.

Сброс только демо-данных (остановить сервер): удалить `db.sqlite3` и `media\works`, затем снова выполнить `migrate` и `$env:DEMO='1'; ... seed_demo`.

### Переменные окружения

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `DEMO` | — | `1` разрешает `seed_demo` |
| `DEMO_ADMIN` | `1` | `0` — не создавать `admin` |
| `DJANGO_DEBUG` | `1` | `0` — выключить DEBUG |
| `DJANGO_SECRET_KEY` | демо-ключ | ключ Django (локально) |
| `DJANGO_ALLOWED_HOSTS` | `127.0.0.1,localhost,[::1],testserver` | хосты |
| `MEDIA_ROOT` | `media` (в корне проекта) | каталог загруженных файлов; в Docker — `/data/media` |
| `MOCK_IS_URL` | `http://127.0.0.1:8090/api/results` | адрес mock ИС |
| `MOCK_IS_TIMEOUT` | `3` | таймаут доставки, с |
| `MOCK_IS_HOST`, `MOCK_IS_PORT`, `MOCK_IS_JOURNAL` | `127.0.0.1`, `8090`, `mock_is/journal.sqlite3` | настройки mock-сервера; `MOCK_IS_JOURNAL` читает и staff-страница журнала `/integration/journal/` |
| `MOCK_IS_ALLOW_NON_LOOPBACK` | — | `1` разрешает mock слушать не-loopback адрес (используется только контейнером `mock` в Compose; на хосте не задавать) |
| `SQLITE_DB_PATH` | `db.sqlite3` | путь SQLite (для изолированных прогонов и хост-запуска; в Compose не используется) |
| `DB_ENGINE` | — | `postgres` включает PostgreSQL (задано в Compose); без `DB_ENGINE` и `POSTGRES_HOST` используется SQLite |
| `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD` | `ap_system`, `ap_system`, `ap_system_demo` | реквизиты PostgreSQL 14 (сервисы `db` и `web`) |
| `POSTGRES_HOST`, `POSTGRES_PORT` | `db`, `5432` | адрес PostgreSQL; одного `POSTGRES_HOST` достаточно, чтобы включить PostgreSQL |

## Запуск в Docker (PostgreSQL 14 + Nginx + веб + mock ИС)

Контейнерный вариант 2: четыре сервиса Compose — `db` (PostgreSQL 14), `mock` (тестовый mock ИС), `web` (Django + `runserver`, внутренний `web:8000`) и `nginx` (единственный публичный веб-вход, `http://127.0.0.1:8080`). PostgreSQL и Nginx включены; отдельный воркер/очередь, нагрузочные тесты и Selenium/JMeter/Allure по-прежнему не входят. Локальный запуск через `.venv` на SQLite (см. выше) продолжает работать и ничего не требует от Docker.

Требования: Docker Desktop с Linux-контейнерами и свободные порты `8080`/`8090` на хосте. Интернет нужен только при первой сборке образа и загрузке `postgres:14-alpine` и `nginx:1.27-alpine` (их можно загрузить заранее командой `docker compose pull db nginx` или дать `up -d` скачать их самому); во время работы внешняя сеть не требуется.

```powershell
Set-Location D:\SSAU\ap-system

# Сборка образа приложения (python:3.13-slim + зависимости из requirements.txt,
# включая psycopg[binary]); образы PostgreSQL 14 и Nginx загружаются при первом up
docker compose build
docker compose pull db nginx # postgres:14-alpine, nginx:1.27-alpine (один раз; можно пропустить — up -d скачает сам)

# Запуск: публичный веб — http://127.0.0.1:8080 (Nginx), mock — http://127.0.0.1:8090
docker compose up -d
docker compose ps            # db, mock, web, nginx — все healthy

# Логи и состояние
docker compose logs -f web
docker compose logs -f nginx
docker compose logs -f db

# Проверка БД: PostgreSQL 14 и счётчики
docker compose exec db psql -U ap_system -d ap_system -c "select version();"
docker compose exec db psql -U ap_system -d ap_system -c "select count(*) from works_work;"
docker compose exec web python -c "import os, django; os.environ.setdefault('DJANGO_SETTINGS_MODULE','config.settings'); django.setup(); from django.db import connection; print(connection.vendor)"

# Остановка: именованные тома (PostgreSQL, media, журнал) сохраняются
docker compose down

# Повторный запуск без сборки и без обращения к реестру (офлайн-режим:
# нужны уже собранный образ ap-system-prototype:local и локальные postgres:14-alpine, nginx:1.27-alpine)
docker compose up -d --no-build --pull never

# Полный сброс демо-данных: удалить тома pg-data/media-data/journal-data
docker compose down -v
```

Что происходит при старте:

- `db` (PostgreSQL 14, `postgres:14-alpine`) стартует первым и проходит healthcheck `pg_isready`; данные лежат в томе `pg-data` (`/var/lib/postgresql/data`), порт 5432 наружу не публикуется.
- `mock` стартует и проходит healthcheck `GET http://127.0.0.1:8090/health`.
- `web` ждёт `db` и `mock` (`depends_on: condition: service_healthy`); `docker-entrypoint.sh` дополнительно до 60 с проверяет готовность PostgreSQL через `psycopg`, затем выполняет `manage.py migrate --noinput` → идемпотентный `manage.py seed_demo` (при `DEMO=1`) → `manage.py runserver 0.0.0.0:8000 --noreload`. На пустом томе создаются схема, демо-пользователи, группы и источник `src_112` (4 абзаца, 47 шинглов); повторный старт не создаёт дублей (пользователи, группы, источник, шинглы, работы и решения сохраняются).
- `nginx` (`nginx:1.27-alpine`) ждёт healthy `web` и публикует `127.0.0.1:8080` → `web:8000`; порт `web:8000` на хост больше не пробрасывается — только Nginx является публичным веб-origin.
- `web` ходит в mock по внутренней сети Compose: `MOCK_IS_URL=http://mock:8090/api/results`. Наружу порт mock проброшен только на loopback: `127.0.0.1:8090` (`/health`, `/journal`).
- Mock по умолчанию (хост-запуск) слушает только loopback. В контейнере он слушает `0.0.0.0` только потому, что Compose явно задаёт `MOCK_IS_ALLOW_NON_LOOPBACK=1`; без этого флага не-loopback адрес по-прежнему запрещён.
- `web` и `mock` монтируют общий том журнала, поэтому staff-страница `/integration/journal/` читает те же записи, что пишет mock.
- Nginx (`nginx.conf`, монтируется в `/etc/nginx/conf.d/default.conf`): `proxy_pass http://web:8000`; заголовок `Host $http_host` сохраняется вместе с портом `:8080`, поэтому `Origin`/`Referer` браузера совпадает с `request.get_host()` и CSRF работает через прокси; `client_max_body_size 11m` (запас на multipart-обёртку файла 10 МиБ); тело больше 11m отклоняет сам Nginx с JSON `413` `{"code":"FILE_TOO_LARGE","message":"Размер файла превышает 10 МБ"}` (`Content-Type: application/json; charset=utf-8`) без стандартной HTML-страницы. Файл размером 10 485 761 байт (10 МиБ + 1) проходит через Nginx и получает такой же JSON `413` от Django.

Адреса и доступы:

- `http://127.0.0.1:8080/` — публичный вход (Nginx): `/health/`, `/login/`, `/works/`, `/teacher/works/`, `/integration/journal/` (staff), `/admin/`, `/static/...`, `/api/v1/...`;
- `http://127.0.0.1:8090/health` и `http://127.0.0.1:8090/journal` — health и JSON-журнал mock ИС;
- демо-пользователи те же, что в таблице «Демо-доступы» ниже (`student_test01` / `Test#2026`, `teacher_test01` / `Teach#2026`, `admin` / `Admin#2026`). `admin` создаётся, пока `DEMO_ADMIN` не равен `0`.

Данные и тома (проект Compose — `ap-system`):

| Том | Точка монтирования | Что хранится |
|---|---|---|
| `ap-system_pg-data` | `/var/lib/postgresql/data` | PostgreSQL 14: пользователи, группы, работы, проверки, решения, доставки |
| `ap-system_media-data` | `/data/media` | загруженные файлы работ (`works/<uuid>/...`) |
| `ap-system_journal-data` | `/data/journal` | журнал mock ИС `journal.sqlite3` (общий для `web` и `mock`) |

`docker compose down` (без `-v`) тома не удаляет: после `docker compose up -d` (в том числе офлайн `--no-build --pull never`) работы, решения, журнал и источник на месте — проверено: 8 работ, решение `admitted` (ревизия 1, доставка `delivered`), запись журнала HTTP 200 и 47 шинглов сохранились после перезапуска. Сброс только демо-данных — `docker compose down -v` и снова `docker compose up -d` (на чистом томе: 0 работ, источник `src_112`, 4 абзаца, 47 шинглов, 6 пользователей, 2 группы, пустой журнал).

Сквозная проверка по HTTP против запущенного стека через Nginx (только стандартная библиотека Python, без зависимостей проекта):

```powershell
$env:PYTHONUTF8='1'
.\.venv\Scripts\python.exe scripts\docker_smoke.py
# можно и системным Python 3:
# python scripts\docker_smoke.py
```

Скрипт по умолчанию работает с `http://127.0.0.1:8080` (Nginx) и `http://127.0.0.1:8090` (mock); адреса переопределяются `--base-url`/`--mock-url` или переменными `DOCKER_BASE_URL`/`DOCKER_MOCK_URL`. Он проверяет: health/login/static через Nginx (заголовок `Server: nginx`), лимиты загрузки (анонимные 10,8 МиБ доходят до Django → JSON 401; 12 МиБ отклоняет Nginx → JSON 413 с «Размер файла превышает 10 МБ»; файл 10 485 761 байт через Nginx → 413 JSON от приложения, работа не создаётся), вход студента через форму `/login/` с `Origin` и CSRF, загрузку `ref_05.docx` (78%), `ref_05.pdf` (78%), `ref_17.docx` (71%) и `original_01.docx` (100%), отчёт/PDF, решение преподавателя и доставку в журнал mock ИС (HTTP 200, повтор идемпотентен), staff-журнал и режим «только чтение» для студента. Печатает `PASS`/`FAIL` и возвращает код 0/1; полный прогон — 37/37 проверок.

Опциональные переопределения (файл `.env` рядом с `docker-compose.yml`, образец — `.env.example`): `WEB_PORT` (по умолчанию `8080`), `MOCK_PORT` (`8090`), `POSTGRES_DB`/`POSTGRES_USER`/`POSTGRES_PASSWORD` (демо-значения `ap_system`/`ap_system`/`ap_system_demo`), `DJANGO_SECRET_KEY`.

Устройство: `Dockerfile` (база `python:3.13-slim`, зависимости из `requirements.txt` вместе с `psycopg[binary]`), `docker-entrypoint.sh` (ожидание PostgreSQL, CRLF-безопасный запуск web), `nginx.conf` (reverse proxy и JSON 413), `docker-compose.yml` (`db` — `postgres:14-alpine`; `nginx` — `nginx:1.27-alpine`; `web` и `mock` — один образ `ap-system-prototype:local`), `.dockerignore` (исключены `.venv`, `.git`, `.tmp`, `db.sqlite3`, `media`, `mock_is`, кеши, `.env` и `tests`). В образ копируются код, `templates/`, `static/`, `reports/fonts/`, `docs/demo/sources/src_112.txt`, `scripts/` и демо-входы; встроенные шрифты DejaVu из `reports/fonts/` используются для PDF, шрифты Windows не нужны.

## Демо-доступы

| Логин | Пароль | Кто | Группа |
|---|---|---|---|
| `student_test01` | `Test#2026` | Тестов Иван, студент | 6233 |
| `student_test02` | `Test#2026` | Иванов Пётр, студент | 6233 |
| `student_test03` | `Test#2026` | Соколова Анна, студент | 6234 |
| `teacher_test01` | `Teach#2026` | Смирнов Сергей, преподаватель | ведёт 6233 |
| `teacher_test02` | `Teach#2026` | Чужой Преподаватель, преподаватель | ведёт 6234 |
| `admin` | `Admin#2026` | staff/superuser, админка `/admin/` и журнал ИС | — |

## Что умеет приложение

- Вход/выход (`/login/`, POST `/logout/`), роли student/teacher/staff. Студент видит только свои работы, преподаватель — работы своих групп; чужой объект — 404, запрещённое действие — 403. Гость в API получает JSON 401, браузер уходит на вход.
- Загрузка DOCX/PDF до 10 485 760 байт включительно: проверка формата и содержимого, извлечение текста (DOCX — абзацы/таблицы/сноски; PDF — текстовый слой PyMuPDF), сообщения об отказах, отсутствие «мусора» в БД и media после отказа. Форма «Загрузить работу» и API `POST /api/v1/works`. В Docker через Nginx тело больше 11m отклоняет прокси с тем же JSON `413` («Размер файла превышает 10 МБ»), а файл 10 485 761 байт — приложение.
- Сравнение: токенизация с сохранением смещений, нормализация Unicode/регистра/пробелов и переноса «буква-дефис-перевод строки-буква», шинглы по 5 слов с SHA-256 только для источников, прямые совпадения, канал предполагаемого перефразирования (лемматизация pymorphy3, Dice ≥ 0,80, длина ≥ 12 слов, отношение длин ≥ 0,75), разрешение пересечений, расчёт заимствований и уникальности в сотых долях процента, раздача долей источников по наибольшим остаткам. Если источников нет или текст короче 5 слов — понятная ошибка.
- Карточка работы: метаданные, статус, текст, статистика, решение/комментарий, состояние передачи в ИС.
- Отчёт преподавателя и студента: ФИО, группа, название, дата (Europe/Samara), уникальность/заимствования, область поиска «Локальная база источников», источники с долями, подсветка текста, цитаты работы и источника, различение прямых совпадений и перефразирования. PDF-отчёт через ReportLab со встроенным DejaVuSans (`report_<id>.pdf`).
- Решение преподавателя своей группы: «Допущена к защите» / «На доработку» + комментарий; повтор идентичного запроса не создаёт новую ревизию; студент видит решение только для чтения.
- Доставка снимка решения в mock ИС: `POST /api/results` с `Idempotency-Key`, журнал SQLite, повтор ключа не дублирует запись, при недоступном моке — «Ожидает отправки», после поднятия — `manage.py send_pending` и «Передано». Недоставка не меняет решение. Журнал: staff-страница `/integration/journal/`, JSON `http://127.0.0.1:8090/journal`.
- Админка Django: пользователи, группы, источники (добавить/отключить, версии только для чтения).
- JSON API: `/api/v1/works`, `/api/v1/works/<id>`, `/fragments`, `/report`, `/report.pdf`, `/decision`; ошибки `{code, message}`. CSRF для изменений сохраняется.

## Проверка

```powershell
$env:PYTHONUTF8='1'
# Демо-сценарий целиком на изолированной БД и media в .tmp/ (45 проверок)
.\.venv\Scripts\python.exe scripts\run_demo.py

# Интеграционные тесты QA (изолированная БД, реальный mock-процесс)
.\.venv\Scripts\python.exe -m pytest tests -q

# Тесты загрузки/моделей works
.\.venv\Scripts\python.exe manage.py test works

# Юнит-тесты токенизации и скоринга
.\.venv\Scripts\python.exe -m pytest matching/tests -q

# Статическая проверка отсутствия хардкода и внешних ссылок
.\.venv\Scripts\python.exe scripts\adversarial_scan.py

# Сквозная проверка стека через Nginx по HTTP (когда стек запущен: docker compose up -d; 37 проверок)
.\.venv\Scripts\python.exe scripts\docker_smoke.py
```

`run_demo.py` проходит DEMO.md: `ref_05.docx` и `ref_05.pdf` — 3 прямых совпадения с `src_112`, 78% уникальности / 22% заимствований; `ref_17.docx` — 71% (29% перефразирование); `original_01.docx` — 100%; копия `ref_05` с заменой первой цитаты на 7 новых слов — 85%; `src_112.txt` отклоняется с сообщением «Допустимые форматы: DOCX, PDF». Подробности о тестах и изоляции — `scripts/README.md`.

## Структура

- `config/` — настройки, URL, middleware, `/health/`.
- `accounts/` — `StudyGroup`, `User` (роль, группа, `teaches`), вход/выход, `role_info`, админка.
- `works/` — модели (`Work`, `Source`, `SourceVersion`, `Fragment`, `Shingle`, `Check`, `Match`, `Decision`, `Delivery`), `services/extraction.py` и `services/uploads.py`, веб-вью, API, формы, `seed_demo`, admin.
- `matching/` — `tokens.py` (нормализация, токенизация, лемматизация), `services.py` (индексация, поиск, скоринг), тесты.
- `reports/` — `build_report`, PDF, экран отчёта, решение, staff-журнал, шрифты DejaVu.
- `integration/` — доставка, `mock_server.py`, `send_pending`.
- `templates/`, `static/` — русский интерфейс, локальные CSS/JS без внешних ресурсов.
- `docs/` — исходные материалы, планы, `MINI_CONTRACT.md`, `PROTOTYPE_PLAN.md`, практики.
- `tests/`, `scripts/` — QA-тесты и скрипты; работают только с `.tmp/`.
- Docker: `Dockerfile`, `.dockerignore`, `docker-compose.yml` (`db` PostgreSQL 14, `mock`, `web`, `nginx`), `nginx.conf`, `requirements.txt` (с `psycopg[binary]`), `docker-entrypoint.sh`, `.env.example`; `scripts/docker_smoke.py` — HTTP-проверка запущенного стека через Nginx (`http://127.0.0.1:8080`).
- `db.sqlite3`, `media/` — рабочие данные (в git не входят). `media/` не раздаётся.

## Ограничения

- Хост-запуск по-прежнему использует SQLite и `runserver`; PostgreSQL 14 и Nginx включены только в Docker Compose (вариант 2: `db` + `nginx` + `web` + `mock`, см. раздел «Запуск в Docker (PostgreSQL 14 + Nginx + веб + mock ИС)»). Отдельный воркер/очередь, ретраи задач и промышленный WSGI/ASGI-сервер (в контейнере остаётся `runserver` под Nginx) не входят. Обработка синхронная.
- Не выполнялись и не заявляются: нагрузочный прогон REG-06 (1000 работ за 8 часов), эталонный набор из 50 работ и точность ≥95%, Selenium/Postman/JMeter/Allure, полная матрица 32 пунктов приёмки.
- Поиск перефразирования ограничен правилами (леммы, Dice); произвольная смысловая эквивалентность не гарантируется, решение принимает преподаватель.
- Извлечение PDF требует текстового слоя; сканы без текста отклоняются. Для DOCX число страниц не определяется («нет данных»).
- В базе только источник `src_112`; новые источники добавляются через `seed_demo`/админку и индексируются при импорте.
- Макет не предназначен для промышленной эксплуатации.
