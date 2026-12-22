# DL REST API — справочник

Человекочитаемая выжимка из OpenAPI-спеки DL (версия **1.4.11**). Источник
истины — [`dl-rest-api.json`](dl-rest-api.json); актуальную интерактивную
версию см. на [confluence](http://confluence.newit.gsu.by/display/dldev/DL+REST+API).

## Базовые URL

| Окружение | URL |
|---|---|
| Боевой сервер | `https://dl.gsu.by/restapi` |
| Отладочный локальный | `http://dl/restapi` |

## Аутентификация

Все методы, работающие от имени пользователя, принимают `sessionId` — это
значение cookie `DLSID`, которое DL выдаёт после входа в браузере.

- В API передаётся **URL-decoded** GUID — с фигурными скобками или без:
  `{2DA21836-FD30-433F-B0A3-A4BDA2669B6D}`.
- Неверный формат, несуществующая или устаревшая сессия → **401**, а не 500.
- Для `/get-failed-tests` и `/get-test-data` отсутствующий или пустой
  `sessionId` — это **400 Bad Request**.
- `/get-id-user-info`, `/get-task-info`, `/get-deltas` работают без сессии.

Получить `DLSID` вручную: DevTools → Application → Cookies → `https://dl.gsu.by`
→ `DLSID` → включить «Show URL-decoded» → скопировать значение. Из JS:

```javascript
function getSessionId() {
    const match = document.cookie.match('(?:^|; )DLSID=([^;]*)');
    return match ? decodeURIComponent(match[1]) : null;
}
```

## Ошибки

Ориентируйтесь на HTTP-статус и `Content-Type`. IIS или промежуточный прокси
может заменить тело ошибки стандартным текстом или HTML, даже если приложение
возвращает JSON, — **не разбирайте ответы 4xx/5xx безусловно как JSON**.

```json
{"queueId": 0, "message": "текст ошибки"}
```

## Сводная таблица методов

| Метод | Путь | Назначение |
|---|---|---|
| POST | `/get-user-info` | Информация о текущем пользователе |
| GET | `/get-id-user-info` | Базовая информация о пользователе по ID |
| GET | `/get-task-info` | Информация о задаче по `nodeId` |
| POST | `/get-solution` | Пример решения задачи |
| GET | `/get-deltas` | Список тестирующих машин (Дельт) |
| POST | `/send-solution` | Отправить решение на проверку |
| POST | `/get-solution-result` | Результат проверки по `queueId` |
| POST | `/get-failed-tests` | Подтверждённые проваленные тесты |
| POST | `/get-test-data` | Входные данные и эталон теста |
| POST | `/get-solutions` | Список решений по задаче |
| POST | `/get-node-tasks` | Задачи непосредственно внутри папки |
| POST | `/get-node-tree` | Вложенное дерево папки |
| POST | `/get-course-node` | Корневые ноды курса |

---

## Пользователь

### POST `/get-user-info`

Принимает `sessionId` и возвращает информацию о текущем пользователе.

Тело запроса:

```json
{
  "sessionId": "{2DA21836-FD30-433F-B0A3-A4BDA2669B6D}",
  "removeHtmlTags": true
}
```

- `removeHtmlTags` (boolean, необязательный, по умолчанию `true`) — удалять
  HTML-теги из текстов; `null` также означает `true`.
- Если пользователь не находится в конкретной ноде — `nodeId` и `taskId`
  равны `0`, `currentStatement` — пустая строка.
- `education` содержит ID и названия учебного заведения и группы/класса. Если
  новые названия получить не удалось, остальные данные сохраняются, а названия
  могут быть пустыми строками. Для не-учащихся поля `education` пустые.
- `canUseAi` учитывает глобальную настройку AI, затем активное соревнование с
  контролем участия, иначе — курс из сессии. При `false` возвращается
  `aiRestriction` с одной основной причиной отказа.
- Ответ с текущим разрешением на AI помечен `Cache-Control: no-store`.

Ответ `200` — [`UserInfo`](#userinfo). Ошибки: `401` — нет/недействителен
`sessionId`; `500` — внутренняя ошибка.

### GET `/get-id-user-info`

Query-параметры:

| Параметр | Обязателен | Описание |
|---|---|---|
| `userId` | да | ID пользователя |

Возвращает имя, фамилию и `education` в том же формате, что и
`/get-user-info`. `sessionId` не требуется. Ответ `200` — `IdUserInfo`;
`404` — пользователь не найден; `500` — внутренняя ошибка.

---

## Задача

### GET `/get-task-info`

| Параметр | Обязателен | Описание |
|---|---|---|
| `nodeId` | да | ID ноды задачи |
| `courseId` | да | ID курса — нужен для полного пути, ограничений и компиляторов |
| `removeHtmlTags` | нет | Удалять HTML-теги (по умолчанию `true`) |

Ответ `200` — `TaskInfo`; `404` — задача для `nodeId` не найдена.

### POST `/get-solution`

Возвращает содержимое файла решения, если у пользователя есть право на AI и
файл существует.

```json
{
  "sessionId": "{...}",
  "fileExtension": ".pas",
  "taskId": 12345
}
```

`fileExtension` — обязательно с точкой; ищется в папке задачи по маске
`*sol*` с этим расширением.

Ответ `200` — `SolutionResponse` (`{"solution": "..."}`). Ошибки: `401` —
невалидная сессия; `403` — AI запрещён для задачи; `404` — файл не найден;
`500` — внутренняя ошибка.

---

## Решения

### GET `/get-deltas`

Список зарегистрированных Дельт с признаком активности. Сессия не нужна.
Ответ `200` — `GetDeltasResponse`; `500` — внутренняя ошибка.

### POST `/send-solution`

Сохраняет код во временный файл и ставит его в очередь проверки.

```json
{
  "sessionId": "{...}",
  "courseId": 1461,
  "nodeId": 987654,
  "code": "#include <iostream>\nint main() { ... }",
  "fileExtension": ".cpp",
  "fileName": "Deepseek-4-1-flash_12345.mpc",
  "delta": "5"
}
```

Обязательны `sessionId`, `courseId`, `nodeId`, `code`, `fileExtension`.

- `fileName` — необязательное имя с расширением. В основной части — только
  латиница, цифры, `_` и `-`; одна точка перед расширением; расширение должно
  совпадать с `fileExtension` с учётом регистра. Пути, пробелы и
  зарезервированные имена Windows (`CON`, `PRN`, `AUX`, `NUL`, `COM1–COM9`,
  `LPT1–LPT9`) запрещены. Без поля имя генерируется как
  `api_solution_<случайное значение>.<расширение>`.
- `delta` — ID (например, `"5"`) или точное название машины; пусто — машина
  назначается автоматически.
- `taskId` обозначает задачу, `courseId`/`nodeId` — место отправки, конкретную
  попытку определяет `queueId`.

Ответ `200` — `{"queueId": 123, "message": "..."}` (`queueId > 0` — успех;
`0` — ошибка). `400` — некорректное имя файла, несовпадение расширения, нет
доступа к задаче и т. п. (тело может быть заменено прокси на текст/HTML);
`401` — невалидная сессия; `500` — внутренняя ошибка.

### POST `/get-solution-result`

```json
{"sessionId": "{...}", "queueId": 123}
```

`isFinished=false` — решение в очереди или тестируется; `true` — проверка
завершена (`comment` — текстовый вердикт). `deltaId=0`/`deltaName=""` — машина
ещё не назначена.

Обычный пользователь видит только свои решения; администратор/редактор курса —
и чужие. Ответ `200` — `GetResultResponse`. Ошибки: `400` — нет `sessionId`;
`401` — невалидная сессия; `403` — чужое решение; `404` — `queueId` не найден;
`500` — внутренняя ошибка.

### POST `/get-failed-tests`

```json
{"sessionId": "{...}", "queueId": 123}
```

Возвращает подтверждённые проваленные тесты по этапам проверки. Пока решение в
очереди или тестируется повторно — `isFinished=false`, `tests=[]`. Если
подробности этапа не сохранены, `stepId=0`, а номер берётся из итогового
вердикта.

Ответ `200` — `GetFailedTestsResponse`. Ошибки: `400` — пустой/отсутствующий
`sessionId` или неположительный `queueId`; `401` — невалидная сессия; `403` —
нет доступа; `404` — решение не найдено; `500` — внутренняя ошибка.

### POST `/get-test-data`

```json
{"sessionId": "{...}", "queueId": 123, "testNumber": 2}
```

Возвращает `input` и `expectedOutput` указанного теста. Предварительный вызов
`/get-failed-tests` не требуется; тест не обязан быть провален. Проверка
решения должна быть завершена. Для Winter `testNumber` — порядковый номер
секции `tests.tst`; для HLCCAD — номер строки `assert`/`Diff` основного
сценария.

Ответ `200` — `GetTestDataResponse`. Ошибки: `400` — нет/пуст
`sessionId` или неположительные `queueId`/`testNumber`; `401` — невалидная
сессия; `403` — нет доступа либо выдача тестов запрещена настройками курса;
`404` — данные теста отсутствуют или формат хранения не поддерживается;
`409` — проверка ещё не завершена; `413` — файл тестов/эталона > 1 МиБ или
`TASK.CFG` > 64 КиБ; `500` — ошибка чтения/повреждение архива.

### POST `/get-solutions`

Список верных и ошибочных решений задачи за период и с нужным расширением.
Обычным пользователям — только свои, администраторам/редакторам — всех.

```json
{
  "sessionId": "{...}",
  "courseId": 1461,
  "nodeId": 987654,
  "startDate": "2026-01-01",
  "endDate": "2026-12-31 23:59:59",
  "extension": "cpp",
  "includeCorrect": true,
  "includeIncorrect": true
}
```

Обязательны `sessionId`, `courseId`, `nodeId`. `startDate`/`endDate` —
`YYYY-MM-DD` или `YYYY-MM-DD HH:mm:ss`. `extension` — без точки. Ответ `200` —
`GetSolutionsResponse`. Ошибки: `400` — нет `sessionId`; `401`; `500`.

---

## Дерево задач

### POST `/get-node-tasks`

```json
{"sessionId": "{...}", "courseId": 1461, "nodeId": 123}
```

Возвращает массив `NodeID` задач непосредственно внутри папки (без подпапок);
недоступные задачи отфильтровываются. Ответ `200` — `NodeTasksResponse`.
Ошибки: `401`; `403` — доступ к папке запрещён; `404` — папка не найдена;
`500`.

### POST `/get-node-tree`

Те же параметры, что у `/get-node-tasks`. Возвращает вложенное дерево всех
папок и задач внутри указанной папки; недоступные ветки отфильтровываются.
Ответ `200` — `NodeTreeResponse`. Ошибки те же: `401`, `403`, `404`, `500`.

### POST `/get-course-node`

```json
{"sessionId": "{...}", "courseId": 1461}
```

Возвращает `tasksRootId` и `theoryRootId` — ID корневых нод задач и теории
курса. Ответ `200` — `CourseNodeResponse`. Ошибки: `401`; `403` — нет доступа
к курсу; `500`.

---

## Схемы

### SessionRequest

| Поле | Тип | Обязательно |
|---|---|---|
| `sessionId` | string (GUID) | да |

### UserInfo

| Поле | Тип | Описание |
|---|---|---|
| `userId` | integer | ID пользователя |
| `courseID` | integer | ID курса, в котором сейчас пользователь |
| `nodeId` | integer | ID ноды |
| `taskId` | integer | ID задачи |
| `currentStatement` | string | Текст текущей задачи |
| `email` | string | Email |
| `canUseAi` | boolean | Разрешено ли использование AI |
| `aiRestriction` | AiRestriction | Причина отказа (только при `canUseAi=false`) |
| `education` | EducationInfo | Учебные данные |

### EducationInfo

| Поле | Тип | Описание |
|---|---|---|
| `form` | string | ID формы обучения |
| `schoolId` | string | ID школы |
| `schoolKind` | string | Тип школы (школа, гимназия, лицей…) |
| `schoolNo` | string | Номер школы |
| `groupMaskId` | string | ID маски группы |
| `formLetter` | string | Буква класса |
| `schoolName` | string | Название учебного заведения (может быть пустым) |
| `formName` | string | Название класса/курса обучения (может быть пустым) |
| `groupName` | string | Название группы по маске и классу (может быть пустым) |

### AiRestriction

Одна основная причина отказа. Не возвращается при `canUseAi=true`. Сначала
учитывается глобальный запрет или ошибка его проверки, затем ограничение курса.

| Поле | Тип | Описание |
|---|---|---|
| `code` | string | `GLOBAL_AI_DISABLED`, `AI_STATE_UNAVAILABLE`, `COMPETITION_AI_DISABLED` |
| `message` | string | Понятное пользователю описание; для логики — `code` |
| `courseId` | integer | Курс-виновник (только `COMPETITION_AI_DISABLED`) |
| `eventType` | string | `CONTROL_WORK`, `INDIVIDUAL_COMPETITION`, `TEAM_COMPETITION` (если известен) |

### IdUserInfo

| Поле | Тип |
|---|---|
| `firstName` | string |
| `lastName` | string |
| `education` | EducationInfo |

### TaskInfo

| Поле | Тип | Описание |
|---|---|---|
| `name` | string | Название задачи |
| `taskId` | integer | ID задачи |
| `statement` | string | Формулировка |
| `path` | string | Полный путь в дереве курса |
| `limitation` | string | Ограничения (текст с `<br>` или пустая строка) |
| `compilers` | CompilerInfo[] | Доступные компиляторы |

### CompilerInfo

| Поле | Тип | Описание |
|---|---|---|
| `name` | string | Название (например, `C++ (GCC)`, `Pascal`, `Java`) |
| `extension` | string | Расширение (`cpp`, `pas`, `java`) |

### SolutionRequest / SolutionResponse

| Поле | Тип | Обязательно |
|---|---|---|
| `sessionId` | string | да |
| `fileExtension` | string | да (с точкой) |
| `taskId` | integer | да |
| `solution` | string | — (ответ) |

### SendSolutionRequest / SendSolutionResponse

| Поле | Тип | Обязательно |
|---|---|---|
| `sessionId` | string | да |
| `courseId` | integer | да |
| `nodeId` | integer | да |
| `code` | string | да |
| `fileExtension` | string | да |
| `fileName` | string | нет |
| `delta` | string | нет |
| `queueId` | integer | — (ответ; 0 = ошибка) |
| `message` | string | — (ответ) |

### GetResultRequest / GetResultResponse

| Поле | Тип | Описание |
|---|---|---|
| `sessionId` | string | запрос |
| `queueId` | integer | запрос |
| `isFinished` | boolean | проверка завершена |
| `comment` | string | текстовый вердикт |
| `deltaId` | integer | ID машины (0 — не назначена) |
| `deltaName` | string | название машины |

### GetFailedTestsRequest / GetFailedTestsResponse

Запрос: `sessionId`, `queueId`. Ответ: `isFinished`, `tests` (FailedTestInfo[]).

### FailedTestInfo

| Поле | Тип | Описание |
|---|---|---|
| `stepId` | integer | ID этапа; `0` — номер из итогового вердикта |
| `testNumber` | integer | Номер теста с ошибкой |
| `result` | number | Балл за тест (может отсутствовать) |
| `message` | string | Сообщение теста/этапа/вердикта |
| `canGetData` | boolean | Разрешено ли получить данные теста |

### GetTestDataRequest / GetTestDataResponse

Запрос: `sessionId`, `queueId`, `testNumber` (положительный, с 1).
Ответ: `input`, `expectedOutput` (строки; для HLCCAD — сценарий до проверки и
строка `assert`/`Diff`).

### DeltaInfo / GetDeltasResponse

| Поле | Тип | Описание |
|---|---|---|
| `id` | integer | Внутренний ID машины |
| `name` | string | Системное имя (`UserName`) |
| `displayName` | string | Отображаемое имя |
| `isWorking` | boolean | Дельта на связи |
| `deltas` | DeltaInfo[] | Ответ `GetDeltasResponse` |

### NodeRequest / NodeTasksResponse

Запрос: `sessionId`, `courseId`, `nodeId`. Ответ: `tasks` — массив объектов
(доступные задачи).

### CourseNodeRequest / CourseNodeResponse

Запрос: `sessionId`, `courseId`. Ответ: `tasksRootId`, `theoryRootId`.

### NodeTreeItem / NodeTreeResponse

| Поле | Тип | Описание |
|---|---|---|
| `nodeId` | integer | ID ноды |
| `name` | string | Название папки/задачи |
| `isFolder` | boolean | Папка или задача |
| `children` | NodeTreeItem[] | Вложенные ноды |
| `tree` | NodeTreeItem[] | Ответ `NodeTreeResponse` |

### GetSolutionsRequest / SolutionItem / GetSolutionsResponse

Запрос: `sessionId`, `courseId`, `nodeId`; необязательные `startDate`,
`endDate`, `extension`, `includeCorrect` (по умолчанию `true`),
`includeIncorrect` (по умолчанию `true`).

| Поле (SolutionItem) | Тип | Описание |
|---|---|---|
| `queueId` | integer | ID в очереди |
| `userId` | integer | Автор решения |
| `code` | string | Исходный код |
| `result` | string | Начисленные баллы |
| `report` | string | Вердикт тестирующей системы |
| `isCorrect` | boolean | Решение полностью верное |
| `solutions` | SolutionItem[] | Ответ `GetSolutionsResponse` |

---

## Примечания для проекта DL.AI

- Клиент REST API — `ai/integrations/dl_api_client.py` (сессия, таймауты, маппинг ошибок,
  `dl_error_response` / `dl_verdict_from_comment`).
- Поток «Тестирование»: `POST /send-solution` → поллинг
  `POST /get-solution-result` до `isFinished=true` → при необходимости
  `POST /get-failed-tests` и `POST /get-test-data`.
- Кэш решённых задач (`ai/services/solution_cache.py`) и эталонные данные тестов
  (`ai/services/dl_test_data.py`) используют эти же методы.
