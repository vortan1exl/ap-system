# QA: тесты и скрипты проверки прототипа

Всё в `tests/` и `scripts/` — зона QA. Скрипты и тесты **не трогают** рабочие
`db.sqlite3` и `media/`: они работают только с изолированными файлами в
`.tmp/` (проверка путей встроена в `tests/qa_settings.py`, `tests/conftest.py`
и `scripts/run_demo.py`; попытка указать путь вне `.tmp/` отклоняется).

Запускать из корня проекта `D:\SSAU\ap-system` в PowerShell:

```powershell
Set-Location D:\SSAU\ap-system
$env:PYTHONUTF8='1'
```

## 1. End-to-end тесты (pytest)

```powershell
.\.venv\Scripts\python.exe -m pytest tests -q
```

Что происходит:

- создаётся свежая изолированная БД `.tmp/qa_test.sqlite3`, media —
  `.tmp/qa_test_media/`; выполняется `migrate` и `DEMO=1 seed_demo --no-admin`;
- поднимается реальный subprocess `integration/mock_server.py` на
  `127.0.0.1:18090` (журнал `.tmp/qa_mock.sqlite3`, лог `.tmp/qa_mock.log`);
  `MOCK_IS_URL=http://127.0.0.1:18090/api/results` передаётся приложению через
  окружение и настройки `tests/qa_settings.py`;
- по умолчанию `pytest` собирает только `tests/test_*.py`; тесты матчинга в
  `matching/tests/` запускаются отдельно и в этот прогон не входят;
- в конце mock-процесс останавливается. Повторный запуск снова пересоздаёт
  `.tmp/qa_test.sqlite3` и `.tmp/qa_test_media/` (только эти пути).

Порт можно переопределить, если `18090` занят другим процессом:

```powershell
$env:QA_MOCK_PORT='18091'
.\.venv\Scripts\python.exe -m pytest tests -q
```

Полезные выборочные запуски:

```powershell
# только демо-загрузки и расчёт
.\.venv\Scripts\python.exe -m pytest tests\test_uploads_demo.py tests\test_computation.py -q

# решения, доставка в mock ИС, повторная отправка
.\.venv\Scripts\python.exe -m pytest tests\test_decision_delivery.py -q

# матрица доступа и фильтры
.\.venv\Scripts\python.exe -m pytest tests\test_access.py tests\test_auth.py -q

# отчёт, PDF, персистентность, статические проверки
.\.venv\Scripts\python.exe -m pytest tests\test_report_pdf.py tests\test_persistence.py tests\test_static_checks.py -q
```

Покрытие (`tests/`):

| файл | что проверяет |
|---|---|
| `test_seed.py` | идемпотентность `seed_demo`, guard `DEMO=1`, данные src_112, идемпотентность `index_source_version` |
| `test_uploads_demo.py` | `ref_05.docx` и `ref_05.pdf` (3 exact, 78/22), `ref_17.docx` (paraphrase [71,100)->[22,51), 71/29), `original_01.docx` (100, без совпадений); инварианты `borrowed_bp = ROUND_HALF_UP(10000*C/N)` и покрытие |
| `test_computation.py` | копия `ref_05` с заменённой первой цитатой (~85%), произвольные новые DOCX: 23 слова без совпадений -> 100%, 13+7 слов -> 65/35, 10+7+8 слов (слияние в один exact) -> 40/60; доказывает, что результат вычисляется, а не захардкожен |
| `test_invalid_uploads.py` | `.txt` -> 415 и сообщение «Допустимые форматы: DOCX, PDF» (API и веб-форма), нет файла -> 400, пустой/без текста -> 422, повреждённый/несовпадающий формат -> 422, PDF без текстового слоя -> 422, >10 МБ -> 413 (ровно 10 МБ — не 413); после отказа нет `Work` и файлов в media |
| `test_access.py` | анонимный API -> 401 JSON / браузер -> `/login/?next=...`; студент видит только свои; чужой студент/преподаватель -> 404; преподаватель видит только свои группы; фильтр `surname` без учёта регистра («Тестов»/«тестов»/«ТЕСТОВ»), `group`, `status`; студент не может сохранить решение -> 403; отчёт/решение до `checked` -> 409 с понятным сообщением; `/sources/src_112/` только для имеющих доступ; карточка и фрагменты |
| `test_auth.py` | `/health/` публичный, вход/ошибка входа, редиректы по ролям, `next`, logout только POST |
| `test_report_pdf.py` | JSON отчёта: ФИО/группа/название/дата/область поиска, доли источников + уникальность == 100%, цитаты/спаны/вид совпадения, `highlight_segments` покрывают весь текст; экран студента/преподавателя; PDF: `application/pdf`, `attachment; filename="report_<id>.pdf"`, текст через pymupdf; произвольный документ 7/17 -> 58.82%/41.18% (проверка округления и отсутствия демо-чисел) |
| `test_decision_delivery.py` | решение «Допущена к защите» + комментарий: ревизия 1, доставка 1, журнал mock ИС (UUID, HTTP 200, idempotency key); повтор того же решения — ревизия 1, новая доставка не создаётся; смена решения/комментария — ревизия 2/3 и новые доставки; mock остановлен -> доставка `pending`, ответ не 500; mock поднят + `manage.py send_pending` -> `delivered`, решение не изменено; студент видит только чтение |
| `test_persistence.py` | после `connections.close_all()` свежие клиенты и отдельный процесс `manage.py shell` с `SQLITE_DB_PATH` читают работу/проверку/решение/доставку с диска; файл в media на месте |
| `test_static_checks.py` | нет чтения `expected.json` и demo-input в коде приложения, нет захардкоженных 7800/7100 в исполняемом коде, нет внешних `http(s)://`/CDN в `templates/` и `static/`, сеть только к loopback mock ИС |

## 2. Прогон демо по docs/DEMO.md

```powershell
.\.venv\Scripts\python.exe scripts\run_demo.py
```

Скрипт:

- пересоздаёт только `.tmp/demo_run.sqlite3`, `.tmp/demo_run_media/`,
  `.tmp/demo_run_mock.sqlite3`, `.tmp/demo_run_mock.log`,
  `.tmp/demo_run_report.pdf`;
- выполняет `migrate` и `DEMO=1 seed_demo --no-admin`;
- запускает `integration/mock_server.py` на `127.0.0.1:18090` (порт можно
  переопределить: `$env:DEMO_MOCK_PORT='18091'`);
- проходит шаги 1–7 из `docs/DEMO.md` через Django test client (те же формы и
  URL, что в браузере): загрузка `ref_05.docx`, отчёт 78%/22% и цитаты,
  `ref_17.docx` (71%), `original_01.docx` (100%), поиск «Тестов», PDF, решение
  с комментарием «Заимствования оформлены корректно», журнал mock ИС (UUID и
  200), кабинет студента (только чтение), копия `ref_05` с заменённой первой
  цитатой (~85%), `ref_05.pdf` (78%), отказ `src_112.txt` с сообщением о
  формате;
- печатает `ожидалось / получено / OK|FAIL` по каждой проверке и завершается с
  ненулевым кодом, если хотя бы одна проверка провалена (код 0 — все 45
  проверок пройдены);
- останавливает mock-процесс в `finally`; демо-БД, media и журнал остаются в
  `.tmp/` для просмотра; PDF отчёта сохраняется в `.tmp/demo_run_report.pdf`.

## 3. Статические (adversarial) проверки

```powershell
.\.venv\Scripts\python.exe scripts\adversarial_scan.py
```

Проверяет код приложения (`config/`, `accounts/`, `works/`, `matching/`,
`reports/`, `integration/`, `manage.py`), `templates/` и `static/`:

- ссылки на `expected.json` / `docs/demo/input` (должно быть 0);
- имена демо-файлов `ref_05` / `ref_17` / `original_01` и числа `7800` / `7100`
  в **исполняемом** коде (докстроки/комментарии отмечаются как допустимые);
- внешние `http(s)://`, CDN, `@import url(http...)` в шаблонах и статике
  (должно быть 0);
- не-loopback URL и сторонние HTTP-клиенты (`requests`, `httpx`, ...);
- допустимые ссылки: `seed_demo` читает `docs/demo/sources/src_112.txt`
  (источник для БД по контракту), loopback-адрес mock ИС и OOXML namespace.

Код возврата 0 — нарушений нет; 1 — есть нарушения (список печатается).
Те же проверки выполняет `tests/test_static_checks.py` в составе pytest.

## Изоляция и безопасность

- Тесты и `run_demo.py` работают только с путями внутри `D:\SSAU\ap-system\.tmp\`;
  `tests/qa_settings.py` отказывается запускаться, если `QA_DB_PATH` или
  `QA_MEDIA_ROOT` указывают на `db.sqlite3`, `media/` или путь вне `.tmp/`
  (обойти можно только явным `QA_ALLOW_NON_TMP=1`).
- Рабочий `db.sqlite3` и `media/` не удаляются и не изменяются.
- Порт `18090` выбран для QA; если он занят (например, другим агентом),
  запустите с `QA_MOCK_PORT`/`DEMO_MOCK_PORT` (например, `18091`).
- Не запускайте два прогона `pytest tests` (или `pytest tests` и
  `scripts/run_demo.py`) одновременно: у них общие изолированные файлы
  `.tmp/qa_test.sqlite3` / `.tmp/qa_mock.sqlite3` и порт `18090`; параллельный
  прогон даёт `PermissionError`/конфликт порта. В остальном прогоны
  независимы: каждый начинает с чистой БД.
- Тесты не читают `docs/demo/expected.json`: ожидания зашиты в сами тесты как
  независимый оракул из `docs/DEMO.md` и `docs/MINI_CONTRACT.md`.
