# Установка

Uroboros требует Python 3.10+. При первом запуске откройте в браузере одноразовую ссылку из файла
`data/.service/login-url.txt`. Введите `api_id` и `api_hash` с https://my.telegram.org/apps и войдите по номеру
телефона или QR-коду. Для входа через консоль используйте `--cli`.

Данные лежат в `data/` рядом с программой (путь меняется переменной `UROBOROS_DATA`).
Там сессия Telegram: это доступ к аккаунту, не показывайте её никому.

## Параметры запуска

| Параметр | Что делает |
|---|---|
| `--cli` | вход в консоли вместо веб-панели |
| `--extensions`, `UROBOROS_EXTENSIONS` | `isolated` (по умолчанию) запускает поддерживаемые сторонние модули в отдельных контейнерах. `compatibility` запускает старые модули в процессе юзербота |
| `--worker-image` | локальный образ для изолированных расширений (по умолчанию `uroboros-worker:local`) |
| `--host`, `--port` | адрес веб-панели входа (по умолчанию `127.0.0.1:8080`), или `UROBOROS_WEB_HOST`, `UROBOROS_WEB_PORT` |
| `--dashboard` | панель состояния после входа с модулями, ошибками загрузки, статусом inline-бота и свежими логами. Выключена по умолчанию, включается также через `UROBOROS_DASHBOARD=1`. Ссылка в `data/.service/dashboard-url.txt` |
| `--dashboard-host`, `--dashboard-port` | адрес панели состояния (по умолчанию `127.0.0.1:8081`), или `UROBOROS_DASHBOARD_HOST`, `UROBOROS_DASHBOARD_PORT`. На странице видны логи: держите её на localhost и заходите через SSH-туннель |
| `UROBOROS_DATA` | каталог данных (по умолчанию `./data`) |
| `UROBOROS_API_ID`, `UROBOROS_API_HASH` | данные приложения Telegram вместо `config.json` |
| `UROBOROS_BOT_TOKEN` | свой inline-бот вместо созданного автоматически |
| `UROBOROS_WEB_ORIGIN`, `UROBOROS_DASHBOARD_ORIGIN` | HTTPS-адрес соответствующей панели за TLS-прокси, например `https://bot.example.org` |

Оставьте бэкенд на loopback. Для TLS-прокси задайте отдельный HTTPS origin для каждой панели и проксируйте
запросы от `/` на соответствующий локальный порт. Передавайте `Origin` браузера без изменений, не записывайте
тела запросов и cookie в логи прокси. Откройте приватную ссылку в браузере в течение десяти минут: ключ убирается
из URL до обмена и действует один раз.

## Изолированные расширения

На машине с Docker в режиме Linux-контейнеров соберите образ из той же версии Uroboros, которую запускаете.

```bash
docker build --target worker --tag uroboros-worker:local .
```

Поддерживаются нативные команды, их фильтры, методы жизненного цикла и собственные настройки в JSON.
Строка `# meta broker: reply` разрешает команде отправить один ответ обычным текстом. Контейнер запускается
без сети, каталога данных и учётных данных Telegram. Лимиты действуют и при принудительной установке.
Подробнее в разделе [о защите во время работы](security.ru.md#защита-во-время-работы).

Для нативных модулей с дополнительными пакетами Python подготовьте образ из локального lock-файла. Укажите
прямые и транзитивные зависимости в формате `name==version --hash=sha256:<хеш wheel>`. Сверьте хеши
выбранных файлов перед сборкой. Команда подготовки выведет имя образа для `--worker-image`.

```bash
uroboros --plan-worker-deps requirements.lock
uroboros --prepare-worker-deps requirements.lock
```

Для Hikka, watchers, inline-обработчиков, фоновых циклов и доступа к полному клиенту Telegram используйте
`--extensions compatibility`. В поставляемой конфигурации Compose переменная `UROBOROS_EXTENSIONS=compatibility`
включает доверенные сторонние модули внутри контейнера приложения. Сокет Docker находится за его пределами.

## Обновление

`.update` скачивает новости канала, показывает список изменений и ждёт подтверждения (`.update -f` — сразу).
Новая версия ставится вместе с зависимостями; если они не встали или новая версия не запускается, git
возвращается на прежнюю версию, и бот работает дальше.

После перезапуска новая версия работает «на испытании», пока не будет готова (модули загружены, команды
принимаются). Если запуск упал или бот не дошёл до готовности за 2 запуска (например, его убили и перезапустил
systemd), ставится прежняя версия и бот перезапускается в неё; причина приходит в «Избранное». То же для
`.dev on` / `.dev off`. Подписанная метка испытания и зашифрованный снимок БД до миграции хранятся в
`data/.service/`. Временный сбой соединения с Telegram приостанавливает испытание. При откате Uroboros
возвращает предыдущую версию, сохранённые wheel-пакеты зависимостей и БД в состоянии до миграции.
Перед обновлением Uroboros собирает эти wheel-пакеты из установленных файлов. При откате используются
локальные копии, доступные без сети.
В Git метка записывается до смены рабочего коммита. Если прерванная установка через pip повредила окружение
и Uroboros не импортируется, установите предыдущую версию в новом окружении и укажите прежний каталог данных.

- `.update channel beta` — каждый коммит в ветке, на которой стоит бот (по умолчанию): `master` — стабильная,
  `dev` — разработка;
- `.update channel stable` — только релизы (теги);
- `.update notify off` — не присылать раз в сутки уведомление о новой версии.

Если Uroboros поставлен через pip, `.update` берёт новую версию с PyPI: канал `stable` — только релизы,
`beta` — и версии `.devN`. Не встала или не запускается — возвращается прежняя.

Ветка бота:

- `.dev` — на какой ветке бот и какая версия;
- `.dev on` — перейти на сборку из `dev`: новые возможности до проверки, версия с `-dev`;
- `.dev off` — вернуться на стабильную `master`.

Перед переключением бот показывает, какая версия встанет, и ждёт подтверждения (`-f` — сразу). Если зависимости
новой ветки не встали или она не запускается, бот возвращается на прежнюю ветку. В Docker ветка выбирается при
сборке образа.

## Через pip

Без git и скриптов установки — в любой системе с Python 3.10+:

```bash
python3 -m venv uroboros
uroboros/bin/pip install uroboros-userbot
cd uroboros && bin/uroboros
```

Данные будут в `uroboros/data`. Обновление — `.update` (с PyPI). `.dev on` работает и без git: бот ставит
последний коммит `dev` архивом с GitHub, и дальше `.update` следит за коммитами `dev`; `.dev off` возвращает
последний релиз с PyPI.

## Локальное обслуживание

Выполняйте команды из той же установки с тем же `UROBOROS_DATA`.

```bash
uroboros doctor --json
uroboros modules verify
uroboros modules plan ./weather.py --against weather
uroboros backup verify ./backup.zip
uroboros backup restore ./backup.zip
```

`doctor` проверяет целостность и версию схемы SQLite и показывает последние успешные бэкапы.
`modules verify` сверяет локальные файлы с одобренными хешами. `modules plan` читает исходник и показывает,
как его полномочия отличаются от установленного модуля. Обе команды работают без исполнения исходников.

Предварительный просмотр восстановления показывает затронутые настройки и файлы и выводит SHA-256 архива.
Остановите Uroboros и добавьте к команде `--apply --sha256 <проверенный хеш>`, чтобы восстановить архив.
Предыдущие данные сохраняются в зашифрованном бэкапе `data/.service/restore-previous.urb`.
Храните `data/.service/state.key` приватно. Этот ключ нужен для чтения локальных полных бэкапов.
В Telegram ответьте на архив командой `.restore` для просмотра, затем ответьте на тот же архив
в том же чате показанной командой `.restore -f <код>`. Код действует пять минут.

## Linux и VPS

```bash
git clone https://github.com/asykixd/uroboros "$HOME/uroboros"
sh "$HOME/uroboros/install.sh"
```

### Установка с проверкой релиза

Для релизов с файлами `install.sh` и `release.json` войдите в GitHub CLI. Укажите тег выбранного релиза и
выполните команды в каталоге для скачанных файлов.

```bash
tag=vX.Y.Z
gh release download "$tag" --repo asykixd/uroboros --pattern install.sh --pattern release.json
gh attestation verify install.sh --repo asykixd/uroboros \
  --signer-workflow asykixd/uroboros/.github/workflows/publish.yml \
  --source-ref "refs/tags/$tag" --deny-self-hosted-runners
sh install.sh --release-manifest release.json
```

Установщик проверяет аттестацию манифеста и хеш скрипта, затем переключает checkout на указанный в манифесте коммит.

Скрипт проверит Python и git, склонирует репозиторий в `~/uroboros` (другой каталог — `UROBOROS_DIR`),
создаст виртуальное окружение и запустит бота. На Debian/Ubuntu может понадобиться
`sudo apt install git python3 python3-venv`.

На VPS без браузера откройте панель входа через SSH-туннель со своего компьютера:

```bash
ssh -L 8080:127.0.0.1:8080 пользователь@сервер
```

и откройте у себя в браузере одноразовую ссылку из файла `data/.service/login-url.txt` на сервере.

### Служба systemd

```bash
sh ~/uroboros/install.sh --service
```

Установит user service `uroboros`. Первый вход сделайте вручную (`cd ~/uroboros && .venv/bin/python -m uroboros`),
затем:

```bash
systemctl --user enable --now uroboros
journalctl --user -u uroboros -f
sudo loginctl enable-linger $USER
```

Последняя команда нужна, чтобы служба работала, когда вы не залогинены. Служба запрещает повышение привилегий
и использует приватную маску `0077`. Команды `.restart` и `.update` перезапускают процесс на месте. Для `.update`
учётной записи службы нужен доступ на запись к каталогу проекта, виртуальному окружению и каталогу данных.

## Termux (Android)

```bash
git clone https://github.com/asykixd/uroboros "$HOME/uroboros"
sh "$HOME/uroboros/install.sh"
```

В Termux скрипт поставит `python`, `git` и `rust`: Rust нужен, чтобы собрать `pydantic-core` для inline-бота,
сборка занимает несколько минут. Панель входа откройте в браузере на том же телефоне.

Автозапуск при включении телефона — через приложение [Termux:Boot](https://f-droid.org/packages/com.termux.boot/):

```bash
sh ~/uroboros/install.sh --boot
```

Termux:Boot запускает бота без терминала, поэтому первый вход нужно сделать вручную.

## Docker

```bash
git clone https://github.com/asykixd/uroboros && cd uroboros
```

На Linux до запуска Compose создайте приватный каталог данных, например командой
`sudo install -d -m 700 -o 10001 -g 10001 ./data` в каталоге проекта.

```bash
docker compose up -d
docker compose logs -f
```

Контейнер приложения по умолчанию запускается с UID/GID 10001. На Linux назначьте выделенному каталогу
данных владельца с этими идентификаторами. Для каталога, принадлежащего отдельной учётной записи на хосте,
задайте её числовые идентификаторы через `UROBOROS_UID` и `UROBOROS_GID`. Перед пересборкой старой
установки с файлами от root остановите её и перенесите владение каталогом данных. Для стандартного
`./data` выполните из каталога Compose `sudo chown -R 10001:10001 ./data` и `sudo chmod 700 ./data`.

Прочитайте ссылку в приватном терминале командой `docker compose exec -T uroboros cat /data/.service/login-url.txt`
или откройте `./data/.service/login-url.txt` напрямую, если ваша учётная запись владеет каталогом. Compose публикует
панель входа на `127.0.0.1:8080`. Для обновления выполните `git pull && docker compose up -d --build`.

**Готовый образ.** Каждый релиз публикуется в GHCR для amd64 и arm64 как `ghcr.io/asykixd/uroboros:X.Y.Z` и
`:latest`. Подготовьте монтируемый каталог `data`, как описано выше, и запустите контейнер:

```bash
docker run -d --name uroboros --restart unless-stopped --cap-drop=ALL --security-opt=no-new-privileges \
  -v "$PWD/data:/data" -p 127.0.0.1:8080:8080 ghcr.io/asykixd/uroboros:latest
docker exec uroboros cat /data/.service/login-url.txt
```

Обновление: `docker pull ghcr.io/asykixd/uroboros:latest`, затем `docker rm -f uroboros` и тот же `docker run`.
Чтобы не вводить api_id и api_hash в панели, добавьте `-e UROBOROS_API_ID=... -e UROBOROS_API_HASH=...`.

## Windows

Используйте приватный каталог `UROBOROS_DATA` на NTFS. Перед первым запуском в окне **Свойства → Безопасность →
Дополнительно** удалите наследуемые разрешения, предоставляющие доступ посторонним учётным записям. Сохраните
доступ учётной записи службы, `SYSTEM` и администраторов, ответственных за восстановление. Предоставьте учётной
записи службы право «Изменение» для этого каталога, подпапок и файлов: при атомарной замене `config.json` и
одноразовых ссылок новые файлы наследуют ACL каталога. В существующей установке проверьте и ACL уже созданных файлов.

1. Поставьте [Python 3.10+](https://www.python.org/downloads/) (галочка «Add python.exe to PATH») и [Git](https://git-scm.com/download/win).
2. В PowerShell:

```powershell
git clone https://github.com/asykixd/uroboros
cd uroboros
python -m venv .venv
.venv\Scripts\python -m pip install -e .
.venv\Scripts\python -m uroboros
```

Откройте ссылку из `data\.service\login-url.txt` в браузере. Оставьте окно консоли открытым для `.restart` и `.update`.

## macOS

```bash
brew install python git
git clone https://github.com/asykixd/uroboros "$HOME/uroboros"
sh "$HOME/uroboros/install.sh"
```

Или вручную, как на Linux: `git clone`, `python3 -m venv .venv`, `.venv/bin/pip install -e .`, `.venv/bin/python -m uroboros`.
