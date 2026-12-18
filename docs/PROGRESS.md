# Журнал реализации

## Ход работ

| Этап | Статус | Изменения и команды | Результат и доказательство |
|---|---|---|---|
| 01 | Готово (макет) | Django 5.2 + SQLite, аккаунты/роли/группы, seed_demo, админка, /health/, вход/выход | `manage.py check` без ошибок; `migrate`; `DEMO=1 seed_demo` дважды без дублей; 47 шинглов |
| 02 | Готово (макет) | Загрузка DOCX/PDF, извлечение текста, валидации и отказы, карточка, API | `manage.py test works` — 19 OK; демо-файлы извлечены; отказы 400/413/415/422 без остатков |
| 03 | Готово (макет) | Токенизация, нормализация, шинглы, прямые совпадения, перефразирование, скоринг | ref_05.docx/pdf — 78%; ref_17.docx — 71% (перефразирование [71,100)); original_01 — 100%; `pytest matching/tests` — 37 passed |
| 04 | Готово (макет) | Отчёт, подсветка, PDF, решение, mock ИС, доставка, журнал | PDF открывается и содержит данные отчёта; решение/идемпотентность/доставка/повтор после недоступности мока проверены |
| 05 | Готово (упрощённо) | Канал перефразирования по леммам (pymorphy3) и Dice ≥ 0,80; общий расчёт 03 | Контрольные ref_17/docx и синтетические случаи; набор 50 работ и точность ≥95% не делались |
| 06 | Частично | QA-тесты, run_demo.py, adversarial_scan; данные и результаты в `.tmp/` | pytest tests — 62 passed; run_demo.py — 45/45; нагрузка REG-06, Selenium, Postman, JMeter не выполнялись |
| 07 | Готово (макет) | README с запуском, аккаунтами и ограничениями; скрипты демо/проверки; Docker Compose `web` + `mock` (SQLite-тома) | `run_demo.py` exit 0; офлайн-запуск на venv/SQLite и в Docker; `docker_smoke.py` — 34/34; Postgres/Nginx/очередь не включены |
| 08 | Готово (вариант 2) | Docker Compose: `db` (PostgreSQL 14, том pg-data) + `nginx` (`127.0.0.1:8080`, `Host $http_host`, `client_max_body_size 11m`, JSON 413) + `web` (PostgreSQL через env, `psycopg[binary]`) + `mock`; в `reports/services.py` — `select_for_update(of=("self",))` для Postgres (иначе `FOR UPDATE` на nullable LEFT JOIN); smoke/README/.env.example обновлены | 4 сервиса healthy; Django `vendor=postgresql`, PostgreSQL 14.25, миграции на Postgres, seed идемпотентен; `docker_smoke.py` через Nginx — 37/37 (вкл. Nginx 413 JSON, app-level 413 и CSRF Origin через прокси); `down` + офлайн `up --no-build --pull never` сохраняет 8 работ/решение/журнал; `down -v` + офлайн up: 0 работ, 47 шинглов; хост-тесты: `pytest tests` 62, `manage.py test works` 19, `matching/tests` 37, `run_demo.py` 45/45 |

## Фактические команды (из корня проекта)

```powershell
$env:PYTHONUTF8='1'
.\.venv\Scripts\python.exe manage.py check
.\.venv\Scripts\python.exe manage.py migrate
$env:DEMO='1'; .\.venv\Scripts\python.exe manage.py seed_demo
.\.venv\Scripts\python.exe -m pytest tests -q
.\.venv\Scripts\python.exe manage.py test works
.\.venv\Scripts\python.exe -m pytest matching/tests -q
.\.venv\Scripts\python.exe scripts\run_demo.py
.\.venv\Scripts\python.exe scripts\adversarial_scan.py
```

```powershell
# Docker Compose, вариант 2 (PostgreSQL 14 + Nginx + web + mock)
docker compose build
docker compose pull db nginx   # postgres:14-alpine, nginx:1.27-alpine
docker compose up -d
docker compose ps
.\.venv\Scripts\python.exe scripts\docker_smoke.py
docker compose down
docker compose up -d --no-build --pull never
docker compose down -v
```

## Ограничения

Отчёты practice_1–6 описывают полную систему и её проверки; этот репозиторий содержит рабочий учебный макет по `docs/PROTOTYPE_PLAN.md` и `docs/MINI_CONTRACT.md`. Хост-запуск использует SQLite; PostgreSQL 14, Nginx, `web` и `mock` включены в Docker Compose (вариант 2). Отдельный воркер/очередь, нагрузочный прогон 1000 работ за 8 часов, эталонный набор 50 работ и точность ≥95%, Selenium/Postman/JMeter/Allure не реализованы и не проверялись; нереализованное и непроверенное перечислено в README («Ограничения»); утверждения отчётов о 50 работах, нагрузке 1000/8ч, кросс-браузерных тестах и промышленной готовности к новой сборке не относятся.
