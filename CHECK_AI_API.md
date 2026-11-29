# API проверки решений для DL

Здесь описана реализованная сторона DL.AI. Код кнопки, отправки файлов и сохранения результатов в протоколе DL должен быть сделан на стороне DL. Сервер DL отправляет запросы на доступный ему адрес развёрнутого DL.AI. `localhost:8000` подходит только для запросов с того же компьютера.

Все рабочие запросы требуют заголовок `Authorization: Bearer <DL_CHECK_AI_TOKEN>`. Задайте один и тот же секрет в окружении DL и DL.AI. Отдельный ключ `PANGRAM_API_KEY` задайте в окружении DL.AI. Для массовой проверки на счёте Pangram должны быть кредиты. При обновлении Docker пересоберите образ `web` и примените миграции.

В примерах PowerShell `$server` — адрес DL.AI, например `http://localhost:8000` для локального запуска. `$token` — значение `DL_CHECK_AI_TOKEN`.

| Метод и путь | Что возвращается |
|---|---|
| `GET /ai/api/check-ai/` | Список команд API. Доступен в браузере без ключа |
| `POST /ai/api/check-ai/single/` | JSON с результатом одного решения |
| `POST /ai/api/check-ai/batch/` | JSON с ID, статусом и ссылками пакета |
| `GET /ai/api/check-ai/batch/{batch_id}/` | JSON с текущим статусом пакета |
| `GET /ai/api/check-ai/batch/{batch_id}/results/?format=json` | Короткий JSON со всеми результатами |
| `GET /ai/api/check-ai/batch/{batch_id}/results/` | ZIP с подробностями по каждому файлу |

`GET /ai/api/check-ai/` показывает список маршрутов. Проверку запускает `POST`, поэтому открытие адреса `single/` или `batch/` в браузере методом `GET` её не выполнит. Все адреса, кроме списка маршрутов, требуют Bearer-токен.

## Как DL использует API

1. Для одной сдачи DL передаёт её `solution_id` и текст или файл. Ответ с результатом приходит в том же HTTP-запросе.
2. Для пакета DL отправляет один RAR, запоминает `batch_id` и `status_url` из ответа `202 Accepted`.
3. DL опрашивает `status_url`, пока `status` не станет `done`, затем добавляет `?format=json` к `results_url` и сопоставляет `id` каждой записи со своей сдачей. Подробности можно скачать в ZIP.
4. DL сохраняет полученные результаты в своём протоколе и обновляет отображение строк.

Пакетная очередь работает в DL.AI по одному исходнику за раз. После `done` проверяйте статус каждой записи отдельно: часть файлов может завершиться ошибкой.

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

В PowerShell сохраните ответ загрузки в `$batch`, чтобы использовать ссылки из него в следующих запросах. Укажите путь к своему архиву в `$archive`.

```powershell
$archive = 'solutions.rar'
$requestId = [guid]::NewGuid().ToString()
$batch = curl.exe --fail-with-body -sS -H "Authorization: Bearer $token" `
  -F "archive=@$archive" -F "request_id=$requestId" `
  "$server/ai/api/check-ai/batch/" | ConvertFrom-Json
$batch
```

Для новой проверки используйте новый `request_id`. Если поле пропущено, DL.AI создаст `batch_id` сам. При повторе того же запроса после сбоя используйте прежний `request_id`.

### Структура архива

Передайте один RAR без пароля. Поддерживаются RAR4, в том числе плотный (solid), и RAR5. Архив `ArchiveFromAdmin_...rar` можно передать в том виде, в котором его выгрузил DL.

```text
ArchiveFromAdmin_...rar
├── readme.txt
├── Участник A(uid=123, qid=456).g131
└── Участник A(uid=123, qid=457).ppw26
```

Корневой `readme.txt` пропускается и не входит в `total`. Для текстовых решений поддерживаются, в частности, расширения `.g131`, `.g131x64`, `.g142` (C++) и `.ppw26` (Pascal). В архиве от 29.11.2026 все 177 исходников этих форматов прошли разбор и проверку входных данных.

Если DL формирует архив сам, можно поместить каждую сдачу в отдельную папку с её ID.

```text
solutions.rar
├── 123/main.cpp
├── 124/main.cpp
└── 125/main.py
```

Лимиты составляют 1000 файлов, 200 МиБ на загрузку и 200 МиБ суммарно после распаковки. Поддерживаемые исходники до 5 МиБ ставятся в очередь. Неподдерживаемое расширение, слишком большой или невалидный исходник дают ошибку отдельного файла. Пустой, нечитаемый архив или архив с повторяющимся полным путём отклоняется целиком. Обычные RAR читаются через `libarchive`, плотные RAR4 — через `rarfile` и `unar`.

Двоичные проекты HLCCAD (`.prd`) получают `status: error` и `percent_ai: null`. Подробный ZIP объясняет причину: Pangram нужен текстовый исходник. Если архив содержит только `.prd` и `readme.txt`, ответ на загрузку может сразу вернуть `done`, так как ошибки формата определяются при приёме.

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

```powershell
curl.exe --fail-with-body -sS -H "Authorization: Bearer $token" "$server$($batch.status_url)"
```

### Короткий JSON после окончания

Когда статус станет `done`, вызовите `GET` по `results_url` с `?format=json`. Сервер возвращает `200 OK` и весь список в одном JSON. Например, в пакете с именами файлов из DL ответ может выглядеть так.

```json
[
  {"id":"uid=123,qid=456","status":"done","percent_ai":70.0},
  {"id":"uid=123,qid=457","status":"insufficient_data","percent_ai":0.0},
  {"id":"uid=124,qid=456","status":"error","percent_ai":null}
]
```

| Поле | Значение |
|---|---|
| `id` | Пара `uid=…,qid=…` из имени файла DL. Для остальных файлов берётся первая папка или имя файла в корне. Если несколько записей получили одинаковый `id`, для них возвращаются полные пути внутри архива |
| `status` | `done` — получена оценка, `insufficient_data` — получена оценка для исходника короче 50 слов, `error` — файл отклонён при приёме или проверка завершилась ошибкой |
| `percent_ai` | Оценка `ai_percent` из Pangram от 0 до 100. При `error` возвращается `null` |

Сопоставляйте записи по `id`, а полный путь при необходимости сверяйте по ZIP. Для `123/main.cpp` с единственным файлом в папке `123` результат вернётся с `id` равным `123`. Показывайте «Мало данных» при `insufficient_data` и «Ошибка проверки» при `error`. `null` обозначает отсутствие оценки.

```powershell
curl.exe --fail-with-body -sS -H "Authorization: Bearer $token" `
  "$server$($batch.results_url)?format=json"
```

### ZIP с подробностями

`GET` по `results_url` возвращает `200 OK` с `Content-Type: application/zip`. Имя файла — `check-ai-{batch_id}.zip`. В `manifest.json` сохраняются поля статуса пакета и список `files`. В каждом элементе списка `path` указывает исходник, а `result_file` даёт путь к его JSON внутри ZIP.

```powershell
curl.exe --fail -sS -H "Authorization: Bearer $token" `
  -o check-ai-results.zip "$server$($batch.results_url)"
```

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
  "duration_seconds": 120.0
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
