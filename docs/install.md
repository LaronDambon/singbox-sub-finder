# Установка и запуск

Для обновления установки с корневым `config.yaml` сначала прочитайте [порядок переноса](#перенос-старой-установки).

## Что нужно

| | |
|---|---|
| **Python 3.10+** | https://www.python.org/downloads/ — при установке отметьте **«Add python.exe to PATH»** |
| **git** | https://git-scm.com/download/win |

Проверить, что всё на месте:

```powershell
python --version     # Windows
python3 --version    # Linux / macOS
git --version
```

> **Windows:** если `python --version` открывает Microsoft Store или пишет
> «не найдено» — Python не установлен либо не попал в `PATH`. Поставьте его
> заново с галочкой «Add python.exe to PATH».

## Установка

### Windows (PowerShell)

```powershell
cd $env:USERPROFILE
git clone https://github.com/LaronDambon/singbox-sub-finder
cd singbox-sub-finder
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

Либо вообще без активации — просто зовите интерпретатор из окружения напрямую:

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

### Linux / macOS

```bash
cd ~
git clone https://github.com/LaronDambon/singbox-sub-finder
cd singbox-sub-finder
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Если `python3 -m venv` ругается на отсутствующий модуль:

```bash
sudo apt install python3-venv python3-pip     # Debian / Ubuntu
sudo dnf install python3-pip                  # Fedora
```

## Перенос старой установки

1. Остановите старую службу и все процессы, которые пишут в базу. Сохраните резервную копию всей установки вместе со скрытыми файлами и каталогом `source/`. До переноса сохраните старую рабочую копию без `git pull`.
2. Установите новую версию в отдельный каталог и установите зависимости. Оставьте каталог данных новой версии несозданным. Если планируете использовать `SINGBOX_USER_DIR`, задайте его до миграции и затем передайте службе то же значение.
3. Из корня новой версии выполните команду переноса, указав корень старой установки.

```sh
python start.py migrate --from /path/to/old-installation
python start.py config show
python start.py preflight
```

В PowerShell используйте, например, `python start.py migrate --from "D:\Apps\Old installation"`. Если прежние данные уже лежат в корне новой версии, подойдёт `python start.py migrate`.

Перенос копирует `.env`, `config/`, `source/`, `output/`, `logs/`, пользовательские чекеры и JSON-шаблоны пакета. Настройки записываются в новый YAML без исходных комментариев. Копия базы проходит `PRAGMA integrity_check`. Программа сохраняет исходные файлы и отказывается заменять существующий каталог назначения.

Проверьте пути к нестандартным ресурсам. База вне переносимых каталогов остаётся на прежнем месте. Новая конфигурация ссылается на неё по абсолютному пути. Сделайте отдельную копию внешней базы и укажите её в `paths.servers_db_file`, если нужна независимая проверка или возможность отката.

4. Сверьте выбранные чекеры, подписки, шаблоны, назначения публикации и путь к БД. Команда `python start.py status` открывает указанную БД и может обновить схему. После проверки переключите рабочую папку и интерпретатор [службы](autostart.md). Сохраните исходную копию до проверки первого цикла.

## Чистая установка

```sh
python start.py config init
```

Отредактируйте `user/config/subs/urls.json`. Поддерживаются массив адресов и объект с числовыми ключами. В `user/config.yaml` выберите чекеры и параметры запуска. Для сервисов с ключами и для GitHub используйте `user/.env` по [образцу](../.env.example). Подробнее о путях и переменных см. [конфигурацию](config.md).

## Обновление после переноса

При стандартной раскладке каталог `user/` исключён из Git. Перед обновлением остановите службу и сделайте резервную копию данных. В активном виртуальном окружении выполните следующие команды.

```sh
git pull --ff-only
python -m pip install -r requirements.txt
python start.py preflight
```

Обновление кода сохраняет пользовательские шаблоны. Сравнить свои настройки с текущей схемой можно командой `python start.py config export`.

## Браузер для проверки сервисов

Chromium нужен только чекеру `browser_service`, а он тяжёлый. По умолчанию
он выключен. Поставить, когда понадобится:

```bash
.venv/bin/python -m playwright install chromium                    # Linux / macOS
.\.venv\Scripts\python.exe -m playwright install chromium          # Windows
```

На Linux без графической оболочки дополнительно нужны системные библиотеки
(`playwright install-deps chromium`, спросит пароль sudo).

## Запуск

```sh
python start.py preflight          # проверка готовности
python start.py run --no-export    # один цикл без публикации
python start.py                    # запуск по расписанию
```

`python start.py --strict` запускает цикл только при успешной проверке готовности. Команды pipeline описаны в [руководстве](pipeline.md).
