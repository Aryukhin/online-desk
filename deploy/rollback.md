# Откат релиза и совместимость схемы SQLite

Этот документ описывает правила совместимости схемы базы данных SQLite, обязательные действия перед обновлением и безопасный порядок отката.

## Правило совместимости `DATABASE_VERSION` (`Store.__init__`)

При каждом запуске приложения конструктор `Store.__init__` (`desk/store.py`) проверяет заголовок `PRAGMA user_version` файла SQLite и сравнивает его с константой `DATABASE_VERSION` из `desk/schema.py` текущего кода:

- **Автоматическое обновление вперёд (`0 <= user_version < DATABASE_VERSION`)**: приложение последовательно применяет все недостающие миграции до `DATABASE_VERSION` и обновляет `PRAGMA user_version`. Обратных миграций в коде нет.
- **Отказ при более новой схеме (`user_version > DATABASE_VERSION` или `< 0`)**: `Store.__init__` прерывает запуск исключением `RuntimeError("Эта версия приложения не поддерживает формат базы.")` и не изменяет логическое содержимое базы. Старый код намеренно не открывает базу, созданную или мигрированную более новым релизом.

> **Никогда не понижайте `PRAGMA user_version` вручную.** Изменение номера версии без отката структуры и данных приводит к ошибкам выполнения и тихому повреждению базы. Для возврата на релиз с меньшим `DATABASE_VERSION` всегда восстанавливайте согласованный домиграционный снимок.

## Обязательные шаги перед обновлением (pre-deploy)

Выполняйте эти шаги до запуска новой версии приложения на рабочем сервере:

1. **Согласуйте окно и приостановите запись.** Дождитесь статуса «Сохранено» во всех открытых вкладках. Если обновление меняет `DATABASE_VERSION`, временно закройте внешний трафик и остановите службу напоминаний, чтобы в контрольный снимок попали все последние правки:
   - **Docker Compose**: остановите внешний вход (например, `docker compose stop caddy` или закройте доступ на внешнем прокси/файрволе) и остановите напоминания (`docker compose --profile sms stop reminders`), но **оставьте контейнер `app` запущенным** на время снятия копии, так как `./deploy/backup.sh` вызывает `docker compose exec -T app`. Если `app` уже остановлен, используйте одноразовую офлайн-команду из шага 3 ниже.
   - **VPS / systemd без Docker**: закройте внешний трафик и остановите обе службы (`systemctl stop online-desk-reminders.service online-desk.service`) перед запуском `python3 -m desk backup`.
2. **Зафиксируйте текущий релиз и версии схемы.** Сохраните в журнале релиза:
   - текущий коммит/тег (`git rev-parse --short HEAD`) или тег образа;
   - `DATABASE_VERSION` текущего и нового релиза:
     ```sh
     python3 -c 'from desk.schema import DATABASE_VERSION; print(DATABASE_VERSION)'
     ```
   - фактический `PRAGMA user_version` рабочей базы (в режиме только чтения):
     - Docker Compose (при работающем `app`):
       ```sh
       docker compose exec -T app python -c "import sqlite3; db = sqlite3.connect('file:/data/desk.sqlite3?mode=ro', uri=True); print('user_version =', db.execute('PRAGMA user_version').fetchone()[0])"
       ```
     - VPS / systemd:
       ```sh
       python3 -c "import sqlite3, sys; db = sqlite3.connect(f'file:{sys.argv[1]}?mode=ro', uri=True); print('user_version =', db.execute('PRAGMA user_version').fetchone()[0])" /путь/к/desk.sqlite3
       ```
3. **Создайте согласованный снимок SQLite.** Не копируйте файл базы обычным `cp` на работающем сервере: база работает в режиме WAL (`-wal` / `-shm`).
   - **Docker Compose** (при работающем `app` и закрытой записи):
     ```sh
     snapshot=$(./deploy/backup.sh /mnt/desk-backups)
     echo "Создан снимок: $snapshot"
     ```
     Зафиксируйте точный путь, который вывел `./deploy/backup.sh` (формат `/mnt/desk-backups/desk-YYYYMMDDTHHMMSSZ.sqlite3`), — именно этот файл нужно будет передать при откате. Если требуется снять снимок при уже остановленном `app`, используйте одноразовый контейнер без запуска сервера:
     ```sh
     stamp=$(date -u +%Y%m%dT%H%M%SZ)
     snapshot="/mnt/desk-backups/desk-$stamp.sqlite3"
     docker compose run --rm --no-deps -T --entrypoint sh app -ec '
       trap "rm -f /data/.pre-deploy-backup.sqlite3" EXIT
       python -m desk backup /data/.pre-deploy-backup.sqlite3 >/dev/null
       cat /data/.pre-deploy-backup.sqlite3
     ' > "$snapshot" && chmod 600 "$snapshot"
     echo "Создан снимок: $snapshot"
     ```
   - **VPS / systemd без Docker** (укажите рабочий путь в `DESK_DB`):
     ```sh
     stamp=$(date -u +%Y%m%dT%H%M%SZ)
     snapshot="/защищённый/каталог/desk-$stamp.sqlite3"
     DESK_DB=/путь/к/desk.sqlite3 python3 -m desk backup "$snapshot"
     chmod 600 "$snapshot"
     ```
4. **Защитите и проверьте снимок до начала обновления.**
   - Храните копию вне рабочего каталога данных с правами `0600` (каталог `0700`): база содержит материалы уроков, личные заметки преподавателя, ссылки и контакты.
   - Убедитесь, что снимок проходит `PRAGMA integrity_check` и имеет ожидаемую версию схемы:
     ```sh
     python3 -c 'import sqlite3, sys; db = sqlite3.connect(sys.argv[1]); assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]; print("user_version =", db.execute("PRAGMA user_version").fetchone()[0])' "$snapshot"
     ```
   - После успешной проверки снимка (если в Docker Compose `app` ещё работал) можно остановить `app` и перейти к выкатке нового релиза.

## Выбор сценария отката

| Сценарий | Когда применяется | Что делать с базой |
| --- | --- | --- |
| **1. Откат маршрутизации / прокси** | Проблема в HAProxy, Caddy, TLS, `DESK_DOMAIN` / `DESK_SECURE` или `nftables`; код и схема не менялись | База остаётся текущей. Верните конфиги маршрутизации по [deploy/shared-vps.md](shared-vps.md#откат). |
| **2. Откат кода без смены схемы (code-only)** | `PRAGMA user_version` рабочей базы `<= DATABASE_VERSION` целевого (старого) релиза | База совместима со старым кодом. Восстанавливать снимок не нужно, данные сохраняются. |
| **3. Откат релиза со сменой схемы** | `PRAGMA user_version` рабочей базы `> DATABASE_VERSION` целевого (старого) релиза | Старый код не откроет текущую базу. Нужен откат с восстановлением согласованного домиграционного снимка. |

### Сценарий 2: совместимый откат кода (без изменения схемы)

1. Проверьте, что `PRAGMA user_version` рабочей базы не превышает `DATABASE_VERSION` целевого старого релиза.
2. Остановите приложение и службу напоминаний:
   - Docker Compose: `docker compose --profile sms stop app reminders`
   - systemd: `systemctl stop online-desk.service online-desk-reminders.service` (если служба напоминаний включена)
3. Переключите код или образы на предыдущий релиз. В Docker Compose при использовании профиля `sms` пересоберите **оба** сервиса (`docker compose --profile sms build app reminders`), иначе `reminders` останется на более новом образе; без профиля `sms` достаточно `docker compose build app`.
4. Запустите приложение (`docker compose up -d app` или `systemctl start online-desk.service`), выполните [проверки после отката](#проверки-после-отката), затем откройте внешний трафик и при необходимости запустите службу напоминаний.

### Сценарий 3: откат релиза с изменением схемы (`user_version > DATABASE_VERSION`)

> **Важно о потере данных после снимка.** При восстановлении домиграционного снимка все изменения, записанные после его создания (новые штрихи, доски, заметки, домашние задания, загруженные файлы, планы и записи самообучения), в откатанной базе отсутствуют. Зафиксируйте окно потерь (время между снимком и остановкой) и явно сообщите о нём владельцу и преподавателю. Не удаляйте текущую мигрированную базу — сохраните её в карантине для анализа или ручного извлечения материалов.

1. **Закройте внешний трафик и остановите все процессы, работающие с базой.**
   Остановите и приложение, и обработчик напоминаний (`reminders`), чтобы исключить запись в SQLite во время замены файлов:
   - Docker Compose:
     ```sh
     docker compose --profile sms stop app reminders
     ```
   - systemd / VPS:
     ```sh
     systemctl stop online-desk.service online-desk-reminders.service
     ```

2. **Сохраните текущую базу вместе с файлами WAL и SHM.**
   Перенесите (а не удаляйте) `desk.sqlite3`, а также `desk.sqlite3-wal` и `desk.sqlite3-shm` (если они присутствуют) в защищённый карантинный каталог (`chmod 700`, файлы `600`).
   - Пример для VPS / systemd:
     ```sh
     stamp=$(date -u +%Y%m%dT%H%M%SZ)
     quarantine="/var/backups/online-desk/quarantine-$stamp"
     install -d -m 0700 "$quarantine"
     for suffix in "" "-wal" "-shm"; do
       [ -e "/путь/к/desk.sqlite3$suffix" ] && mv "/путь/к/desk.sqlite3$suffix" "$quarantine/"
     done
     chmod 600 "$quarantine"/*
     ```
   - Пример для Docker Compose (архивация файлов из тома `/data` в карантин на хосте; удаление `/data/desk.sqlite3*` выполняется **только** после успешного создания и проверки архива `tar -tf`):
     ```sh
     stamp=$(date -u +%Y%m%dT%H%M%SZ)
     quarantine="/mnt/desk-backups/quarantine-$stamp"
     install -d -m 0700 "$quarantine" &&
     docker compose run --rm --no-deps -T --entrypoint sh app -ec '
       cd /data
       set --
       for f in desk.sqlite3 desk.sqlite3-wal desk.sqlite3-shm; do
         [ -e "$f" ] && set -- "$@" "$f"
       done
       [ "$#" -gt 0 ] || { echo "В /data нет файлов desk.sqlite3*" >&2; exit 1; }
       tar -cf - "$@"
     ' > "$quarantine/migrated-db.tar" &&
     chmod 600 "$quarantine/migrated-db.tar" &&
     tar -tf "$quarantine/migrated-db.tar" | grep -qx 'desk.sqlite3' &&
     docker compose run --rm --no-deps -T --entrypoint sh app -ec '
       rm -f /data/desk.sqlite3 /data/desk.sqlite3-wal /data/desk.sqlite3-shm
     '
     ```

3. **Переключите код и образы ВСЕХ сервисов, открывающих базу, на целевой предыдущий релиз.**
   - Переключите репозиторий на целевой тег/коммит: `git checkout <предыдущий-тег-или-коммит>`.
   - В **Docker Compose** сервис `reminders` (`profiles: [sms]` в `compose.yaml`) собирается из того же `Dockerfile` и при старте открывает ту же базу через `Store` (`desk/__main__.py`). Если пересобрать только `app`, старый контейнер `reminders` может остаться на образе нового релиза и сразу повторно мигрировать восстановленную базу. Поэтому пересоберите (или закрепите на теге откатанного релиза) **оба** сервиса до запуска любого из них:
     ```sh
     docker compose --profile sms build app reminders
     ```
     (Если профиль `sms` никогда не использовался на этом хосте, выполните `docker compose build app`, но команда с `--profile sms build app reminders` безопасна всегда.)
   - На **VPS / systemd** убедитесь, что и `online-desk.service`, и `online-desk-reminders.service` используют один и тот же откатанный каталог кода и виртуальное окружение.

4. **Восстановите подходящий домиграционный снимок в чистое расположение с правильными правами ДО запуска старого кода.**
   Убедитесь, что по рабочему пути нет оставшихся старых файлов `desk.sqlite3`, `desk.sqlite3-wal` и `desk.sqlite3-shm`: смешивание восстановленного `.sqlite3` со старым `-wal` повреждает базу. Подставьте точный путь к домиграционному снимку, записанный на шаге pre-deploy (например, `/mnt/desk-backups/desk-YYYYMMDDTHHMMSSZ.sqlite3`).
   - **Docker Compose** (контейнер работает от пользователя `desk` `10001:10001`, каталог `/data` имеет права `0700`, файл базы — `0600`):
     ```sh
     snapshot="/mnt/desk-backups/desk-YYYYMMDDTHHMMSSZ.sqlite3"
     docker compose run --rm --no-deps -T --entrypoint sh app -ec '
       trap "rm -f /data/restore.sqlite3" EXIT
       test ! -e /data/desk.sqlite3
       test ! -e /data/desk.sqlite3-wal
       test ! -e /data/desk.sqlite3-shm
       umask 077
       cat > /data/restore.sqlite3
       python -c "import sqlite3; from desk.schema import DATABASE_VERSION; db = sqlite3.connect(\"/data/restore.sqlite3\"); assert db.execute(\"PRAGMA integrity_check\").fetchall() == [(\"ok\",)]; v = db.execute(\"PRAGMA user_version\").fetchone()[0]; assert 1 <= v <= DATABASE_VERSION, f\"incompatible user_version={v} > {DATABASE_VERSION}\""
       mv /data/restore.sqlite3 /data/desk.sqlite3
     ' < "$snapshot"
     ```
   - **VPS / systemd без Docker** (подставьте пользователя/группу службы из `online-desk.service` и рабочий путь `DESK_DB`):
     ```sh
     snapshot="/защищённый/каталог/desk-YYYYMMDDTHHMMSSZ.sqlite3"
     python3 -c 'import sqlite3, sys; from desk.schema import DATABASE_VERSION; db = sqlite3.connect(sys.argv[1]); assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]; v = db.execute("PRAGMA user_version").fetchone()[0]; assert 1 <= v <= DATABASE_VERSION, f"incompatible user_version={v} > {DATABASE_VERSION}"' "$snapshot"
     install -d -m 0700 -o desk -g desk /путь/к/каталогу-данных
     install -m 0600 -o desk -g desk "$snapshot" /путь/к/каталогу-данных/desk.sqlite3
     ```
   - Ещё раз напоминаем: **не пытайтесь обойти ошибку версии ручным выполнением `PRAGMA user_version=...`**.

5. **Запустите старый код приложения** (пока без открытия публичного трафика и без запуска напоминаний):
   - Docker Compose: `docker compose up -d --no-build app`
   - systemd: `systemctl start online-desk.service`

## Проверки после отката

Выполните все проверки **до возврата публичного трафика** и запуска обработчика напоминаний:

1. **Версия схемы и целостность SQLite**:
   - **Docker Compose**:
     ```sh
     docker compose exec -T app python -c "import sqlite3; from desk.schema import DATABASE_VERSION; db = sqlite3.connect('file:/data/desk.sqlite3?mode=ro', uri=True); assert db.execute('PRAGMA integrity_check').fetchall() == [('ok',)]; v = db.execute('PRAGMA user_version').fetchone()[0]; assert v == DATABASE_VERSION, f'{v} != {DATABASE_VERSION}'; print('ok, user_version =', v)"
     ```
   - **VPS / systemd**:
     ```sh
     python3 -c "import sqlite3, sys; from desk.schema import DATABASE_VERSION; db = sqlite3.connect(f'file:{sys.argv[1]}?mode=ro', uri=True); assert db.execute('PRAGMA integrity_check').fetchall() == [('ok',)]; v = db.execute('PRAGMA user_version').fetchone()[0]; assert v == DATABASE_VERSION, f'{v} != {DATABASE_VERSION}'; print('ok, user_version =', v)" /путь/к/desk.sqlite3
     ```
2. **Работоспособность процесса и `/health`**:
   - **Docker Compose** (в `compose.yaml` сервис `app` не публикует порт `8000` на хост, поэтому проверяйте `/health` внутри контейнера, статус `healthy` и логи):
     ```sh
     docker compose exec -T app python -c "from urllib.request import urlopen; print(urlopen('http://127.0.0.1:8000/health', timeout=3).read().decode())"
     docker compose ps app
     docker compose logs --tail=100 app
     ```
   - **VPS / systemd** (где приложение слушает `127.0.0.1:8000` на хосте):
     ```sh
     curl -fsS http://127.0.0.1:8000/health
     journalctl -u online-desk.service -n 100 --no-pager
     ```
   - В обоих вариантах `/health` должен вернуть `{"status":"ok"}`, а в логах не должно быть исключения `Эта версия приложения не поддерживает формат базы.`.
3. **Временный HTTPS-маршрут только для оператора (перед проверкой входа и досок).**
   В рабочей конфигурации включён `DESK_SECURE=1` (в `Dockerfile` и `deploy/shared-vps.md`), поэтому браузер передаёт cookie сеанса только по HTTPS. Чтобы проверить вход, WebSocket и доски до открытия публичного трафика:
   - **Docker Compose**: временно ограничьте входящие соединения на TCP `443` правилом файрвола (`nftables` / `ufw`) только с IP-адреса оператора, затем запустите `docker compose up -d caddy` и проверьте `https://<домен>/health` с рабочей станции оператора.
   - **VPS / systemd за HAProxy + Caddy**: либо временно ограничьте доступ к `https://<домен>` на уровне HAProxy/файрвола IP-адресом оператора, либо пробросьте SSH-туннель к локальному TLS-порту Caddy (`ssh -L 9443:127.0.0.1:9443 <сервер>`) и откройте `https://<домен>:9443` с локальным сопоставлением `<домен> -> 127.0.0.1`.
4. **Вход преподавателя**:
   - откройте `https://<домен>/teacher` через операторский HTTPS-маршрут и войдите с паролем из восстановленной копии;
   - убедитесь, что список досок и учеников загружается без ошибок.
5. **Содержимое досок**:
   - откройте существующую доску, проверьте наличие штрихов, изображений и личных заметок преподавателя;
   - нанесите тестовую правку (или проверьте на тестовой доске) и убедитесь, что статус возвращается к «Сохранено» и соединение WebSocket (`wss://…/api/boards/<id>/ws`) работает.
6. **Доступ ученика**:
   - войдите под тестовым или действующим аккаунтом ученика через `/` (или `/student`) и проверьте видимость назначенной доски и домашних заданий;
   - проверьте открытие доски по гостевой ссылке `/join/…` из восстановленной копии.
7. **Возврат в работу**:
   - после успешного прохождения пунктов 1–6 снимите временное ограничение по IP и откройте публичный трафик (Caddy / HAProxy), проверьте `https://<домен>/health` извне;
   - при необходимости запустите службу напоминаний, убедившись, что она использует уже пересобранный/откатанный релиз:
     - Docker Compose: `docker compose --profile sms up -d --no-build reminders`
     - systemd: `systemctl start online-desk-reminders.service`
