# mythic-cli

Консольный инструмент работы с экземпляром Mythic проекта через панель: сборка нагрузок, слушатели,
маяки и задачи, собранное с узлов, учётные данные, операция, операторы, отчёты, метки, триггеры.

Один файл на стандартной библиотеке Python — без зависимостей. В этом же репозитории лежат
исходники пакета `avmythic` с командой `mythicctl` (`avmythic/`) и архив его зависимостей
(`packages/`). Экземпляр Mythic у каждого проекта свой: платформа поднимает его, когда задаче агента нужен Mythic, и кладёт агенту в под файл `/etc/mythicctl/credentials`
(адрес панели, учётную запись, узел и порты слушателей). Инструмент читает этот файл сам, в командах
передавать ничего не нужно. Приоритет: флаг > переменная окружения > файл.

## Использование

```
mythic-cli payload build --type poseidon --os linux --arch amd64 --output .   # нагрузка на слушатель проекта
mythic-cli payload check d5e45a64-… --timeout 45                               # пробный запуск: вышел ли маяк на связь
mythic-cli callback list                                                       # кто подключился
mythic-cli shell 1 "id; hostname"                                              # команда на узле маяка
mythic-cli upload 1 ./tool /tmp/tool                                           # файл на узел
mythic-cli download 1 /etc/os-release --output .                               # файл с узла
mythic-cli task create 1 ls --arg path=/etc --arg depth=0                      # команда с параметрами
mythic-cli command params poseidon upload                                      # какие у команды параметры
mythic-cli profile params http                                                 # какие параметры у профиля
mythic-cli attack add 12 T1059.004                                             # техника MITRE у задачи
mythic-cli tag add --type "Домен контроллер" --callback 3 --source recon       # метка на маяке
```

Полный перечень команд — `mythic-cli --help` и `mythic-cli <группа> --help`.

Вывод — JSON-конверт `{"ok", "action", "data", "error"}`, код возврата 0 или 1. Маяки, задачи, файлы
и артефакты обозначаются теми номерами, что и в панели. `--timeout N` (по умолчанию 120) — сколько
секунд ждать сборку нагрузки или задачу, `--no-wait` — вернуть номер задачи сразу. Общие флаги
(`--config`, `--host`, `--port`, `--username`, `--password`, `--no-ssl`, `--timeout`) понимаются в любом
месте команды; у команды с флагом того же имени (`--host` у `payload host-add`, `--username` у
`operator add`) флаг остаётся её.

`payload build` сам подставляет адрес и порт обратного вызова по выбранному слушателю
(`ws://<узел>` у websocket, `http://<узел>` у http): без схемы в адресе нагрузка собирается, но на
связь не выходит — молча перебирает подключение. Адрес без схемы в `--c2 callback_host` дописывается
схемой профиля, порт, не совпадающий со слушателем, — ошибка. `payload check <uuid>` запускает
собранную нагрузку в контейнере инструмента и отвечает, зарегистрировался ли маяк (ждёт до
`--timeout`, пробный маяк снимается); нагрузка под другую ОС или архитектуру не запускается.

Списки маяков, задач и собранного показывают операцию, открытую учётной записи: `operation list`
показывает открытую, `operation use <номер>` открывает другую.

## Состав

Сверен с полным перечнем операций панели 3.4 (интроспекция GraphQL: 70 таблиц, 17 запросов,
179 мутаций); что не вынесено в команды — в разделе «Покрытие операций панели».

| Группа | Команды |
|---|---|
| `status` | панель, учётная запись, операция, слушатели, типы нагрузок |
| `profile` | `list`, `params <профиль>`, `file-list`, `file-read`, `file-write`, `file-remove` — файлы в контейнере профиля, `instance-list`, `instance-add`, `instance-import`, `instance-remove` — наборы параметров, `export <маяк>`, `import` — конфигурация маяка для переноса |
| `agent-type` | `list`, `info <тип>` |
| `command` | `list <тип>`, `params <тип> <команда>`, `loaded`, `load <маяк> <команда…>`, `unload <номер>`, `disable-list`, `disable-add`, `disable-remove` |
| `listener` | `list`, `start <профиль>`, `stop <профиль>` |
| `payload` | `build` (в том числе `--command` и `--command-group` — какие команды включить в нагрузку), `list`, `show`, `download`, `check` — пробный запуск на связь, `rebuild`, `remove`, `export`, `extra` — IOC, образец сообщения, проверки, шаги сборки, `host-list`, `host-add`, `host-remove` — где побывала нагрузка, `wrapper-list` |
| `callback` | `list`, `show`, `graph`, `link`, `unlink`, `remove`, `edit`, `create` — зарегистрировать вручную, `port-list`, `port-start`, `port-stop`, `port-check` — SOCKS и другие порты соединений |
| `task` | `create`, `list`, `output`, `artifact`, `comment`, `opsec-bypass`, `reissue`, `response-add` — вывод к задаче от имени оператора |
| `shell`, `upload`, `download` | частые действия одной строкой |
| `file` | `list`, `download`, `upload`, `preview` — прочитать без записи на диск, `update` — комментарий и имя, `tree` — файловое дерево узлов, `delete` — убрать файлы из панели |
| `artifact` | `list`, `add`, `resolve <номер>` |
| `credential` | `list`, `add`, `update`, `remove <номер>` |
| `keylog` | `list` |
| `host` | `add`, `remove` — файл на слушателе; отдаёт не каждый профиль, ответ содержит `served` |
| `token` | `api-list`, `api-create`, `api-remove` — токены API; `list`, `remove` — маркеры доступа узлов |
| `operation` | `show`, `list`, `create`, `use`, `update` — имя, баннер, канал, вебхук, завершить, удалить, `log-list`, `log-add`, `log-resolve` — журнал операции, `webhook-test` — сообщение вебхуку операции |
| `operator` | `list`, `add`, `status` — включить, назначить админом, удалить, `password`, `preferences`, `secrets`, `member-list`, `member-add`, `member-remove` |
| `tagtype` | `list`, `add`, `remove`, `import` |
| `tag` | `list`, `add`, `remove` — на маяке, задаче, нагрузке, учётных данных, файле, кейлоге, записи файлового дерева, выводе задачи, артефакте или ссылке |
| `report` | `generate` — html, json, markdown, pdf, plain, `list`, `download` |
| `attack` | `list`, `task`, `add <задача> <техника>`, `remove <номер привязки>` |
| `browser` | `container-list`, `script-list`, `script-add` — свой скрипт команды заменяется, `script-update`, `script-remove`, `export` — нужен контейнер особых браузеров |
| `setting` | `show`, `set` — правка вливается в текущие настройки |
| `eventing` | `list`, `show`, `run` — вручную или по объектам операции, `keyword`, `instance-list`, `instance-cancel`, `instance-retry`, `instance-run-again`, `step-retry`, `approval-list`, `approval-decide`, `update`, `export`, `verify`, `import` |
| `service` | `list`, `test-log <событие>`, `test-webhook <событие>` — сервисы-потребители: пробное сообщение уходит только при работающем сервисе, подписанном на событие |
| `invite` | `list`, `create`, `update` — ссылки-приглашения |
| `blocklist` | `remove` |
| `translation` | `list` |

## Покрытие операций панели

В команды вынесены все операции панели, которыми пользуется оператор. Остальное в панели есть,
но отдельным действием не является:

- чтение строки по ключу (`*_by_pk`) и агрегаты (`*_aggregate`) — те же данные дают списки
  с фильтрами, количество — длина списка;
- потоки (`*_stream`) — живые обновления интерфейса, инструмент выполняет одну команду;
- вспомогательные функции формы ввода команды: `dynamic_query_function`,
  `dynamicQueryBuildParameterFunction`, `typedarray_parse_function`, `download_bulk`,
  `getProfileOutput`, `meHook`, `getInviteLinks`;
- строки таблиц, у которых нет отдельной команды: `payloadcommand` (состав команд нагрузки —
  `payload show` и `payload build --command`), `browserscriptoperation` (в Mythic 3 не используется),
  `mythictree` (записи файлового дерева — `file tree`), `keylog`, `operatoroperation`
  (участники — `operator member-*`), `global_setting` (`setting set`), `operationeventlog`
  (`operation log-*`).

Запуск и остановка контейнеров типов нагрузок и трансляции панель через GraphQL не отдаёт.
Операция `createRandom` мёртвая: её GraphQL указывает на обработчик, которого в сервере 3.4 нет,
и интерфейс его не вызывает.

Известные особенности панели 3.4: `task reissue` (и мутация `reissue_task_handler`) не реализованы —
панель отвечает `Function not implemented`; проверки сервисов-потребителей (`service test-log`,
`service test-webhook`) без работающего подписанного сервиса панель ждёт полминуты и отказывает,
поэтому команда сначала проверяет подписку; `host add` панель принимает, но профиль http файл
по адресу не отдаёт — ответ содержит `served: false`; задачу с запрещённой командой
(`command disable-add`) панель не находит, а не блокирует; OPSEC-проверка профиля http требует в
`callback_host` схему (`http://…`) — адрес без схемы она отклоняет словами про порт.

## Проверка

```
python3 -m unittest test_mythic_cli          # без панели: чистые функции и клиент против заглушки
./smoke.sh /etc/mythicctl/credentials        # живьём против экземпляра: путь атаки от сборки до задач
./smoke.sh /etc/mythicctl/credentials 1      # то же с живым маяком: команды, порты, дерево, метки
```

Сценарий создаёт и убирает за собой тип метки, набор параметров профиля и отчёт; операторов,
токены и операции не трогает.

## Добавление в образ

В образ ставятся `mythic-cli` и `mythicctl` — пакет `avmythic` из этого же репозитория вместе с
зависимостями. Всё берётся с GitHub одним снимком на закреплённом коммите; туда же входит архив
зависимостей `packages/avmythic-deps-cp314-x86_64.tar.gz` (18 публичных колёс под CPython 3.14 и
glibc, поэтому база образа — `python:3.14-slim`). К PyPI обращений нет: `pip` ставит только из
локального архива, а сам пакет кладётся исходниками — пересобирать колесо при правках не нужно.

```dockerfile
ARG TOOLS_COMMIT=<коммит>
RUN set -eux; \
    base="https://raw.githubusercontent.com/BAD-KARM4/mythic-cli/${TOOLS_COMMIT}"; \
    python -m venv /opt/venvs/avmythic; \
    mkdir /tmp/wheelhouse; \
    curl -fsSL "$base/packages/avmythic-deps-cp314-x86_64.tar.gz" | tar -xzf - -C /tmp/wheelhouse; \
    /opt/venvs/avmythic/bin/pip install --no-cache-dir --no-index --find-links /tmp/wheelhouse /tmp/wheelhouse/*.whl; \
    site="$(/opt/venvs/avmythic/bin/python -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')"; \
    mkdir "$site/avmythic"; \
    for module in __init__ cli client errors schema server state toolcli; do \
        curl -fsSL -o "$site/avmythic/$module.py" "$base/avmythic/avmythic/$module.py"; \
    done; \
    printf '#!/bin/sh\nexec /opt/venvs/avmythic/bin/python -m avmythic.toolcli "$@"\n' > /usr/local/bin/mythicctl; \
    curl -fsSL -o /usr/local/bin/mythic-cli "$base/mythic-cli"; \
    chmod 0755 /usr/local/bin/mythicctl /usr/local/bin/mythic-cli; \
    rm -rf /tmp/wheelhouse; \
    mythicctl --help >/dev/null && mythic-cli --help >/dev/null
```

## Связь с mythicctl

`mythicctl` — команда пакета `avmythic` (исходники в этом репозитории): работа с маяками (shell,
загрузка и чтение файлов, mimikatz, смена интервала, снятие маяка) с фоновым ожиданием долгих задач. `mythic-cli`
закрывает остальное (нагрузки, слушатели, собранное, управление) и умеет сам выдавать команды маякам
через `task`, `shell`, `upload`, `download`.
