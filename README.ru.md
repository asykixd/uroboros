<p align="center">
  <img src="docs/assets/logo.svg" width="104" alt="">
</p>

<h1 align="center">Uroboros 2</h1>

<p align="center">
  <strong>Локальная автоматизация Telegram</strong><br>
  Настраивайте сценарии в браузере, проверяйте их без отправки и следите за результатом.
</p>

<p align="center">
  <a href="https://github.com/asykixd/uroboros/actions/workflows/v2.yml"><img src="https://github.com/asykixd/uroboros/actions/workflows/v2.yml/badge.svg?branch=dev" alt="Проверки Uroboros 2"></a>
  <img src="https://img.shields.io/badge/Python-3.12%2B-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.12+">
  <img src="https://img.shields.io/badge/Telegram-Telethon_1.x-229ED9?style=flat-square&logo=telegram&logoColor=white" alt="Telegram через Telethon 1.x">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-AGPL--3.0-0f766e?style=flat-square" alt="AGPL-3.0"></a>
</p>

<p align="center">
  <a href="#быстрый-старт"><strong>Быстрый старт</strong></a> ·
  <a href="#подключение-telegram"><strong>Подключение Telegram</strong></a> ·
  <a href="#разработка"><strong>Разработка</strong></a> ·
  <a href="README.md"><strong>English</strong></a>
</p>

<p align="center">
  <a href="docs/assets/workflow.png"><img src="docs/assets/workflow.png" width="880" alt="Редактор Uroboros проверяет автоматический ответ на тестовом сообщении"></a><br>
  <sub>Редактор сценариев и пробный запуск на тестовых данных.</sub>
</p>

## Возможности

| | |
|---|---|
| **Реакция на сообщения** — фильтры по чату, отправителю, тексту или вложению; ответ, пересылка или отправка текста. | **Расписание и ручной запуск** — ежедневная отправка в выбранном часовом поясе или запуск из панели. |
| **Пробный запуск** — проверка на реальном входящем сообщении или тестовых данных без отправки в Telegram. | **Черновики** — пока вы редактируете сценарий, он работает по опубликованной версии. |
| **Журнал** — видно, на каком шаге остановился запуск, сколько было попыток и почему шаг пропущен. | **Локальные данные** — сессия Telegram, сценарии, очередь и журнал хранятся на вашем устройстве. |

## Быстрый старт

Понадобятся **Python 3.12+** и **Node.js 22.12+**. Node.js нужен для сборки панели. Установленный из wheel Uroboros запускается без него.

```shell
git clone --branch dev https://github.com/asykixd/uroboros.git
cd uroboros
python -m venv .venv-v2
```

Активируйте окружение: `source .venv-v2/bin/activate` в Linux/macOS или `.\.venv-v2\Scripts\Activate.ps1` в PowerShell. Затем выполните:

```shell
npm --prefix web ci
npm --prefix web run build
python -m pip install .
uroboros-v2 serve
```

Откройте [127.0.0.1:8765](http://127.0.0.1:8765) и вставьте токен из `panel-token.txt`. Путь к файлу появится в терминале. Сохранять и проверять сценарии можно до подключения Telegram.

## Подключение Telegram

Остановите панель и задайте `UROBOROS_API_ID` и `UROBOROS_API_HASH` с [my.telegram.org/apps](https://my.telegram.org/apps). Войдите в аккаунт и запустите панель с автоматизацией:

```shell
uroboros-v2 login
uroboros-v2 serve --telegram
```

Для входа по QR-коду используйте `uroboros-v2 login --qr`.

1. Нажмите **Новый сценарий** и настройте, когда он срабатывает, какие условия проверяет и что делает.
2. Откройте **Пробный запуск** и проверьте, какие действия выполнит сценарий.
3. Опубликуйте сценарий и откройте журнал. Для ручных и ежедневных правил кнопка **Запустить сейчас** сразу ставит опубликованную версию в очередь.

## Как выполняются сценарии

Очередь SQLite переживает перезапуск и откладывает отправку при `FloodWait` от Telegram. Пауза отменяет шаги в очереди и останавливает новые запуски; уже переданное Telegram действие отозвать нельзя. Если результат отправки неизвестен, запуск отмечается в журнале и автоматически не повторяется.

Для ежедневного правила панель показывает время следующего запуска. После простоя планировщик учитывает последнее пропущенное срабатывание: при опоздании больше часа оно отмечается в журнале как пропуск. Действия, уже записанные в очередь, сохраняются. При переводе часов несуществующее местное время пропускается, а повторяющееся срабатывает один раз.

<details>
<summary>Где хранятся данные и как обновиться</summary>

Один каталог данных соответствует одному аккаунту Telegram. Чтобы выбрать другой каталог, передайте `--data-dir ПУТЬ` перед `login` или `serve`. Сессия и база Uroboros 2 хранятся отдельно от Uroboros 1.

Текущая версия — `2.0.0b2`. Для перехода с `2.0.0b1` остановите старую версию и запустите новую с тем же каталогом данных v2. Правила, очередь и журнал перенесутся, а снимок прежней базы сохранится в `uroboros.sqlite3.v1.bak`.

</details>

## Разработка

```shell
python -m pip install -e ".[dev]"
python -m pytest
python -m ruff check .
python -m ruff format --check .
```

После сборки панели команда `python -m build` соберёт wheel со встроенным веб-интерфейсом.

[Сообщить об ошибке или предложить идею](https://github.com/asykixd/uroboros/issues/new/choose) · [Безопасность](SECURITY.md) · [Лицензия](LICENSE)
