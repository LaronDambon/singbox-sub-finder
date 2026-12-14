# Конфигурация

Обычные настройки задаются в `user/config.yaml`. Параметры командной строки действуют на текущий запуск и имеют приоритет над YAML. Пропущенные поля берутся из [схемы](../singbox-subscribe/config/config.py). Секреты берутся из окружения процесса и `user/.env`, с приоритетом окружения.

```sh
python start.py config init      # создать файл с пояснениями
python start.py config show      # показать значения и источники, скрыть токены
python start.py config export    # вывести шаблон с умолчаниями
```

`config init --force` полностью заменяет YAML. Для редактирования отдельного поля откройте существующий файл. Изменения вступают в силу после перезапуска.

## Каталог данных

По умолчанию используется `user/` в корне проекта. Чтобы заменить его, задайте `SINGBOX_USER_DIR` до запуска Python. Для службы удобно указать абсолютный путь вне репозитория. Если выбран другой каталог внутри репозитория, добавьте его в локальные исключения Git.

```text
user/
  config.yaml                         настройки запуска
  .env                                секреты, если нужны
  config/subs/urls.json               источники подписок
  config/templates/                   шаблоны генерации
  config/reachability_targets.json    правила проверки целей
  config/service_checks.json          правила проверок сервисов
  config/*test_template.json          шаблоны батчей
  checkers/                           дополнительные модули Python
  source/servers.db                   SQLite, очереди и кэш вердиктов
  source/downloaded/                  локальные копии подписок
  output/whitelist.txt                список доступных серверов
  logs/                               журналы
```

Относительные пути к данным в YAML считаются от каталога пользователя. `singbox.path` считается от корня проекта и принимает имя файла или папку поставки. Путь в `--db` задаётся от текущей рабочей папки. Абсолютные пути сохраняются. При первой инициализации программа копирует [образцы](../singbox-subscribe/defaults/) и ставит отметку `.initialized`. Собственные изменения в копиях сохраняются при обновлении.

## Основные параметры

```yaml
singbox:
  enabled_checkers: [url_probe, reachability]
  check_workers: 2
  verdict_ttl_hours: 6
  checkers:
    url_probe:
      batch_size: 100
    reachability:
      urls_file: config/reachability_targets.json
pipeline:
  interval: 1800
  preflight: true
  discovery: true
  download_concurrency: 6
  custom_checkers_dir: checkers
  export_lists: true
  drain_timeout: 0
  deploy_timeout: 900
  deploy_http_timeout: 60
```

`pipeline.interval` задаёт паузу после цикла при запуске без аргументов. `pipeline.drain_timeout` ограничивает ожидание опустошения очереди. `pipeline.deploy_timeout` ограничивает ожидание публикации, `pipeline.deploy_http_timeout` задаёт таймаут чтения HTTP-ответа. Нулевой `drain_timeout` или `deploy_timeout` снимает соответствующий лимит. Уже начатая синхронная операция может завершиться в фоне.

## Секреты

В [образце](../.env.example) перечислены переменные `GH_DEPLOY_TOKEN`, `GH_READ_TOKEN`, `GEMINI_API_KEY` и `OPENROUTER_API_KEY`. Заполняйте только те, которые требуются включённым сервисам. Для GitHub используйте ссылки `env:GH_DEPLOY_TOKEN` и `env:GH_READ_TOKEN`. Ссылки в отчёте публикации не содержат токенов. Доступ к приватным файлам требует авторизации.

## Публикация

`deploy` принимает список независимых блоков. В сгенерированном шаблоне тот же список находится в `deploy.blocks`. Выберите одну из форм. Пустой список отключает публикацию.

```yaml
deploy:
  - type: local
    path: output
    templates: all
  - type: whitelist
    path: output/selected.txt
    only_available: true
    min_stable: 0
    tags: false
```

Для публикации в GitHub добавьте блок в тот же список и задайте репозиторий, ветку и удалённый путь.

```yaml
  - type: github
    repo: owner/repository
    branch: main
    path: configs/latest.json
    token: env:GH_DEPLOY_TOKEN
    templates: sbc-1.14.json
```

`templates` принимает имя, список имён, каталог или `all`. Короткие имена ищутся в `paths.config_template_dir`. Правила отбора серверов описаны в [фильтрах](filters.md). `pipeline.export_lists` управляет штатным списком. Для отключения всей публикации на один цикл используйте `python start.py run --no-export`. В режиме `serve` для выполнения блоков требуется `services.publisher_deploy: true`.
