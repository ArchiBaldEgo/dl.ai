# API проверки решений для DL

Сервер DL отправляет запросы на адрес развёрнутого DL.AI. Для рабочих запросов нужен заголовок `Authorization: Bearer <DL_CHECK_AI_TOKEN>`. Один и тот же секрет задаётся на обеих сторонах. Ключ `PANGRAM_API_KEY` использует сервер DL.AI для обращения к Pangram. При обновлении Docker пересоберите образ `web` и примените миграции.

В примерах PowerShell `$server` — адрес DL.AI, например `http://localhost:8000` для локального запуска. `$token` — значение `DL_CHECK_AI_TOKEN`.

| Метод и путь | Что возвращается |
|---|---|
| `GET /ai/api/check-ai/` | Список команд API. Доступен в браузере без ключа |
| `POST /ai/api/check-ai/single/` | JSON с результатом одного решения |
| `POST /ai/api/check-ai/batch/` | JSON с ID, статусом и ссылками пакета |
| `GET /ai/api/check-ai/batch/{batch_id}/` | JSON с текущим статусом пакета |
| `GET /ai/api/check-ai/batch/{batch_id}/results/?format=json` | Короткий JSON со всеми результатами |
| `GET /ai/api/check-ai/batch/{batch_id}/results/` | ZIP с подробностями по каждому файлу |

## Одиночная проверка

### Вход

`POST /ai/api/check-ai/single/` принимает исходник размером до 1 МиБ. `solution_id` — ID конкретной сдачи в DL, число или строка длиной до 100 символов. UUID передаётся строкой.

При `Content-Type: application/json` передайте `solution_id` и `text`.

```json
{"solution_id":"123","text":"int main() { return 0; }"}
```

Для `multipart/form-data` подходят следующие поля.

| Поле | Тип | Когда передавать |
|---|---|---|
| `solution_id` | Текст | Всегда |
| `file` | Один файл | Когда DL отправляет исходник файлом |
| `text` | Текст | Когда DL отправляет исходник текстом |

Передавайте один вариант исходника, `file` или `text`. Пример с файлом в PowerShell:

```powershell
curl.exe -H "Authorization: Bearer $token" -F "solution_id=123" -F "file=@main.cpp" "$server/ai/api/check-ai/single/"
```

### Выход

DL.AI ждёт оценки Pangram в рамках запроса. При успехе HTTP `200 OK` возвращает JSON.

```json
{
  "solution_id": "123",
  "check_id": 42,
  "prediction": "Human",
  "model_version": "4.1",
  "ai_percent": 0.0,
  "ai_assisted_percent": 0.0,
  "human_percent": 100.0,
  "short_input": true
}
```

- `solution_id` — ID из запроса, возвращается строкой.
- `check_id` — внутренний номер проверки в DL.AI.
- `ai_percent`, `ai_assisted_percent`, `human_percent` — доли в процентах от 0 до 100.
- `short_input` — признак исходника короче 50 слов. При `true` покажите «Мало данных».
- `prediction` и `model_version` — данные Pangram. Допускается `null`.

Пример ошибки проверки после принятия исходника, HTTP `504`.

```json
{"solution_id":"123","check_id":42,"error":"Pangram не ответил вовремя."}
```

Пример ошибки проверки входных данных, HTTP `400`.

```json
{
  "solution_id": "123",
  "errors": {
    "__all__": [{"message":"Введите текст или выберите непустой текстовый файл.","code":""}]
  }
}
```

## Пакетная проверка

### Вход

`POST /ai/api/check-ai/batch/` принимает `multipart/form-data`.

| Поле | Тип | Обязательное | Назначение |
|---|---|---|---|
| `archive` | Один файл RAR | Да | Архив с исходниками |
| `request_id` | UUID строкой | Нет | ID отправки пакета. Повтор с тем же UUID возвращает существующий пакет |
| `name` | Текст до 120 символов | Нет | Название проверки в DL.AI |

Пример отправки в PowerShell:

```powershell
$requestId = [guid]::NewGuid().ToString()
curl.exe -H "Authorization: Bearer $token" -F "archive=@solutions.rar" -F "request_id=$requestId" "$server/ai/api/check-ai/batch/"
```

Для новой проверки используйте новый `request_id`. Если поле пропущено, DL.AI создаст `batch_id` сам. При повторе того же запроса после сбоя используйте прежний `request_id`.

Для интеграции передайте один RAR без пароля. Поддерживаются RAR5 и плотный RAR4, в том числе архивы, которые DL выгружает как `ArchiveFromAdmin_...rar`. Поместите текстовый исходник каждой сдачи в отдельную папку с её ID. Так `123/main.cpp` и `124/main.cpp` однозначно относятся к разным строкам протокола.

```text
solutions.rar
├── 123/main.cpp
├── 124/main.cpp
└── 125/main.py
```

Лимиты составляют 1000 файлов, 200 МиБ на загрузку и 200 МиБ суммарно после распаковки. Поддерживаемые исходники до 5 МиБ ставятся в очередь. Неподдерживаемое расширение, слишком большой или невалидный исходник дают ошибку отдельного файла. Пустой, нечитаемый архив или архив с повторяющимся полным путём отклоняется целиком. Обычные RAR читаются через `libarchive`, плотные RAR4 — через `rarfile` и `unar`.

В архиве `ArchiveFromAdmin_24-11-2026_15-14-28_(151_files_packed).rar` находится 151 двоичный проект HLCCAD с расширением `.prd` и файл `readme.txt`. Сервис принимает такой RAR4, пропускает корневой `readme.txt` и возвращает 151 запись, по одной на решение. Для `.prd` поле `id` в кратком JSON имеет вид `uid=123,qid=456`, взятый из имени файла; эта пара различает решения. Результат каждого `.prd` — `{"id":"uid=123,qid=456","status":"error","percent_ai":null}`. В подробном ZIP указано, что Pangram требует текстовый исходник. Численный процент для бинарной схемы получить нельзя. Если DL сможет экспортировать текст программы, его можно отправить в том же RAR, и он попадёт в очередь обычной проверки.

Архивы DL с текстовыми решениями в файлах `.g131`, `.g131x64`, `.g142` и `.ppw26` тоже поддерживаются. Например, в `ArchiveFromAdmin_29-11-2026_21-46-18_(177_files_packed).rar` находятся 177 таких программ и корневой `readme.txt`. Программы ставятся в очередь, `readme.txt` пропускается. `id` каждого результата берётся из пары `uid` и `qid` в имени файла. Пометка `insufficient_data` означает, что решение короче 50 слов; оценка Pangram для исходного кода в любом случае требует осторожной интерпретации.

### Ответ при приёме и запрос статуса

Успешная отправка даёт `202 Accepted`, заголовок `Location` со ссылкой `status_url` и `Retry-After: 3`.

```json
{
  "batch_id": "3a6bfa16-840a-4399-afd7-e8f8698fdb67",
  "status": "processing",
  "total": 3,
  "finished": 0,
  "failed": 0,
  "status_url": "/ai/api/check-ai/batch/3a6bfa16-840a-4399-afd7-e8f8698fdb67/",
  "results_url": "/ai/api/check-ai/batch/3a6bfa16-840a-4399-afd7-e8f8698fdb67/results/"
}
```

Добавьте `status_url` к адресу DL.AI и опрашивайте этот URL методом `GET` примерно каждые три секунды. Ответ `200 OK` имеет те же поля. `total` — число файлов в пакете. `finished` — число обработанных файлов, включая `failed`. Пакет получает статус `done`, когда `finished` равен `total`, даже если часть файлов завершилась ошибкой. Если все записи уже завершены на момент приёма, ответ `202` сразу содержит `done`.

### Короткий JSON после окончания

Когда статус станет `done`, вызовите `GET` по `results_url` с `?format=json`. Сервер возвращает `200 OK` и весь список в одном JSON.

```json
[
  {"id":"123","status":"done","percent_ai":70.0},
  {"id":"124","status":"insufficient_data","percent_ai":0.0},
  {"id":"125","status":"error","percent_ai":null}
]
```

| Поле | Значение |
|---|---|
| `id` | Имя первой папки файла. Если папка общая для нескольких файлов, возвращается полный путь. Для файла в корне возвращается имя файла |
| `status` | `done` — есть оценка, `insufficient_data` — есть оценка и отметка «Мало данных», `error` — ошибка проверки |
| `percent_ai` | Оценка `ai_percent` из Pangram от 0 до 100. При `error` возвращается `null` |

DL использует `id` для поиска строки своей сдачи. Для формата `123/main.cpp` в отдельной папке результат вернётся с `id` равным `123`.

### ZIP с подробностями

`GET` по `results_url` возвращает `200 OK` с `Content-Type: application/zip`. Имя файла — `check-ai-{batch_id}.zip`. В `manifest.json` сохраняются поля статуса пакета и список `files`. В каждом элементе списка `path` указывает исходник, а `result_file` даёт путь к его JSON внутри ZIP.

```json
{
  "batch_id": "3a6bfa16-840a-4399-afd7-e8f8698fdb67",
  "status": "done",
  "total": 3,
  "finished": 3,
  "failed": 1,
  "status_url": "/ai/api/check-ai/batch/3a6bfa16-840a-4399-afd7-e8f8698fdb67/",
  "results_url": "/ai/api/check-ai/batch/3a6bfa16-840a-4399-afd7-e8f8698fdb67/results/",
  "files": [
    {"path":"123/main.cpp","status":"done","result_file":"results/101.json"},
    {"path":"124/main.cpp","status":"done","result_file":"results/102.json"},
    {"path":"125/main.py","status":"error","result_file":"results/103.json"}
  ]
}
```

Пример `results/101.json` с оценкой.

```json
{
  "path": "123/main.cpp",
  "status": "done",
  "result_file": "results/101.json",
  "result": {
    "prediction": "AI",
    "model_version": "4.1",
    "ai_percent": 70.0,
    "ai_assisted_percent": 5.0,
    "human_percent": 25.0,
    "short_input": false
  },
  "error": null,
  "duration_seconds": 3.7
}
```

Пример `results/103.json` при тайм-ауте.

```json
{
  "path": "125/main.py",
  "status": "error",
  "result_file": "results/103.json",
  "result": null,
  "error": "Pangram не ответил вовремя.",
  "duration_seconds": 30.0
}
```

`duration_seconds` — время проверки в секундах. Для файла, отклонённого при загрузке, возможен `null`. Для короткого исходника ZIP содержит `status` равным `done` и `result.short_input` равным `true`.

### Запрос результата до окончания

Оба формата результатов возвращают `409 Conflict`, пока пакет проверяется. В JSON есть те же поля, что и в ответе статуса пакета, плюс `error`.

```json
{
  "batch_id": "3a6bfa16-840a-4399-afd7-e8f8698fdb67",
  "status": "processing",
  "total": 3,
  "finished": 1,
  "failed": 0,
  "status_url": "/ai/api/check-ai/batch/3a6bfa16-840a-4399-afd7-e8f8698fdb67/",
  "results_url": "/ai/api/check-ai/batch/3a6bfa16-840a-4399-afd7-e8f8698fdb67/results/",
  "error": "Пакет ещё проверяется."
}
```

Продолжите опрос по `status_url` с учётом `Retry-After: 3`. После `done` скачайте результат выбранного формата.

## HTTP-ошибки

Ошибки с `Content-Type: application/json` содержат `error` или `errors`. Ошибки полей формы доступны в `errors`. Ошибка Pangram при одиночной проверке также содержит `solution_id` и `check_id`. В пакетной проверке ошибки отдельных файлов сохраняются в результатах и учитываются в `failed`. Для ответа `405` достаточно обработать HTTP-код, у него может быть пустое тело.

| Код | Причина |
|---|---|
| `400` | Неверные поля, повреждённый RAR, превышение лимита числа файлов или распакованного объёма |
| `401` | Отсутствует или неверен `DL_CHECK_AI_TOKEN` |
| `402` | Недостаточно кредитов Pangram при одиночной проверке |
| `404` | Пакет с указанным `batch_id` отсутствует |
| `405` | Для маршрута выбран неподдерживаемый HTTP-метод |
| `409` | Результат пакета запрошен до окончания обработки |
| `413` | Слишком большой запрос или загружаемый RAR |
| `415` | Неподдерживаемый `Content-Type` запроса |
| `422` | Pangram отклонил исходник |
| `429` | Pangram ограничил частоту запросов |
| `502` | Ошибка соединения или некорректный ответ Pangram |
| `503` | API или Pangram требуют настройки, либо серверу недоступно чтение RAR |
| `504` | Истекло время ожидания ответа Pangram |
