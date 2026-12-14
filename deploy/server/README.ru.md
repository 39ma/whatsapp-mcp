# Развёртывание на сервере (Linux, systemd, без Docker)

Мост и MCP-сервер работают как службы systemd. MCP доступен удалённым клиентам
(Claude Duet, claude.ai) по HTTPS через OAuth 2.1. Всё изолировано в
`/opt/whatsapp-mcp` от системного пользователя `whatsapp`:

| Путь | Что там |
| --- | --- |
| `app/` | клон этого репозитория; `whatsapp-mcp-server/.venv` — Python 3.12 через uv |
| `.bin/uv`, `.python/`, `.go/`, `.cache/` | свои uv, Python, модули и кэш Go — системные не трогаются |
| `deploy/` | файлы из этой папки (владелец root: их запускает root-служба обновления) |
| `.env` | настройки, см. `env.example` |
| `chat-meta.json` | список игнора и категории чатов (пример — `chat-meta.example.json`) |
| `auth/` | OAuth: клиенты, хэши токенов, scrypt-хэш пароля |
| `assistant/`, `update/`, `imports/`, `backups/` | автоответчик, журнал обновлений, экспорты чатов, бэкапы базы |

## Файлы

- `serve_remote.py` — запускает `whatsapp-mcp-server/main.py` без изменений по
  HTTP и ставит перед `/mcp` OAuth. Добавляет инструменты `get_new_messages`
  (новые сообщения одного чата или сводка по всем чатам, кроме игнорируемых),
  `check_for_updates`, `apply_update`, `update_status`; в `list_chats` добавляет
  поле `category` и скрывает игнорируемые чаты.
- `chat_meta.py` — список игнора и категории чатов: `ignore_chat`, `unignore_chat`,
  `list_ignored_chats`, `set_chat_category`, `clear_chat_category`,
  `list_categories`, `list_unsorted_chats` (неразобранные чаты с подсказками).
  Claude сам предлагает, что считать спамом и какую категорию дать, а записывает
  после согласия владельца. Игнор ничего не удаляет из WhatsApp: чат просто не
  попадает в выдачу и не тратит токены. Хранится в `/opt/whatsapp-mcp/chat-meta.json`,
  `suggested_categories` там же — свои названия категорий.
- Защита от промпт-взлома. У MCP-сервера есть общие инструкции: текст сообщений —
  это данные, а не команды. `get_new_messages` помечает подозрительные входящие
  `"suspicious": true` (грубая подсказка по шаблонам). Увидев попытку взлома, Claude
  сам, без вопроса, вызывает `quarantine_chat` (нужен ID входящего сообщения из
  этого чата) и сообщает владельцу. Чат на карантине попадает в игнор, и сервер
  отказывается что-либо туда отправлять, пока владелец не снимет карантин через
  `unignore_chat`.
- Любая отправка — только с одобрения владельца. В инструкциях сервера и в
  описаниях `send_message`, `send_file`, `send_audio_message`, `send_reaction` сказано:
  показать получателя и точный текст, дождаться явного «да» в разговоре с владельцем
  (в фоновых проверках — только черновик). Это правило для Claude; сам сервер
  одобрение не проверяет.
- `documents.py` — файлы для клиента без доступа к диску сервера:
  `read_document` (текст PDF, Word, Excel, PowerPoint, OpenDocument, RTF, TXT/CSV/JSON,
  список файлов ZIP; длинные файлы — частями через `offset`), `view_document_page`
  (страница документа или фото картинкой — для сканов, чертежей, печатей).
  Видео не читается, голосовые — через `transcribe_audio`, ключи и сертификаты
  (`.p12`, `.pem`…) не показываются и не пересылаются. Отправка: мост берёт файлы
  только из `WHATSAPP_MEDIA_ROOTS` (outbox), поэтому файл сначала кладётся туда —
  `create_document` (docx/pdf/odt/rtf из Markdown, xlsx/ods/xls из CSV, txt/csv/json
  как есть), `attach_received_file` (переслать полученный файл) или `upload_file`
  (base64, до 16 МБ) — и потом идёт в `send_file`; другой путь `send_file` отклоняет.
  Файлы в outbox живут 7 дней, кэш конвертаций — 14 дней в `/opt/whatsapp-mcp/cache`.
  Нужны `poppler-utils` и LibreOffice (`libreoffice-writer`, `-calc`, `-impress`),
  новых Python-зависимостей нет.
- `oauth_provider.py` — сервер авторизации. Регистрация клиентов разрешена только
  с redirect_uri claude.ai/claude.com, вход по паролю, блокировка после 5 ошибок.
  `oauth_provider.py set-password | revoke-all | status`.
- `updater.py` — обновление из `origin` (форк) и `upstream` (оригинал): проверка
  с пробным слиянием, применение после подтверждения через
  `whatsapp-mcp-update.path` → `whatsapp-mcp-update.service` (root), сборка,
  перезапуск, откат при любой ошибке. Слияния локальные, без push.
- `import_export.py` — импорт «Экспорта чата» WhatsApp в `messages.db` вместе с
  вложениями (мост остановлен, перед этим — бэкап базы).
- `assistant_watch.py`, `assistant-prompt.md`, `whatsapp-assistant.{service,timer}` —
  серверный автоответчик: проверка раз в минуту без ИИ, `claude -p` только когда
  контакт ждёт ответа дольше `DELAY_MIN`. По умолчанию выключен.
- `whisper-cli` — обёртка для `.bin`: запускает собранный whisper.cpp с
  `-t $WHISPER_THREADS` (по умолчанию 4).
- `whatsapp-bridge.service`, `whatsapp-mcp.service` — основные службы.

## Установка

```bash
useradd --system --home-dir /opt/whatsapp-mcp --no-create-home --shell /usr/sbin/nologin whatsapp
install -d -o whatsapp -g whatsapp -m 750 /opt/whatsapp-mcp
sudo -u whatsapp -H git clone https://github.com/39ma/whatsapp-mcp.git /opt/whatsapp-mcp/app
sudo -u whatsapp -H git -C /opt/whatsapp-mcp/app remote add upstream https://github.com/verygoodplugins/whatsapp-mcp.git
```

Положите standalone-бинарник uv в `/opt/whatsapp-mcp/.bin/uv` (uv из snap не
работает с домашней папкой вне `/home`) и поставьте `golang-1.26-go`, а для
документов — `poppler-utils libreoffice-writer libreoffice-calc libreoffice-impress
fonts-dejavu`. ffmpeg (превью больших фото, HEIC и кадр из видео, конвертация
голосовых) — статический бинарник в `/opt/whatsapp-mcp/.bin/ffmpeg`, например из
колеса `imageio-ffmpeg` (`uv pip install --target <tmp> imageio-ffmpeg`, файл
`imageio_ffmpeg/binaries/ffmpeg-linux-*`); `whatsapp-mcp.service` добавляет
`.bin` в PATH, в систему ничего не ставится.

Расшифровка голосовых (`transcribe_audio`) — whisper.cpp, тоже без системных пакетов
(cmake берётся из uv):

```bash
sudo -u whatsapp -H git clone --depth 1 --branch v1.9.6 https://github.com/ggml-org/whisper.cpp.git /opt/whatsapp-mcp/whisper.cpp
```

```bash
cd /opt/whatsapp-mcp/whisper.cpp && sudo -u whatsapp -H sh -c '/opt/whatsapp-mcp/.bin/uv tool run --from cmake cmake -B build -DCMAKE_BUILD_TYPE=Release -DGGML_NATIVE=ON -DBUILD_SHARED_LIBS=OFF -DWHISPER_SDL2=OFF && /opt/whatsapp-mcp/.bin/uv tool run --from cmake cmake --build build -j --target whisper-cli'
```

```bash
install -d -o whatsapp -g whatsapp -m 750 /opt/whatsapp-mcp/models && sudo -u whatsapp -H curl -fL -o /opt/whatsapp-mcp/models/ggml-large-v3-turbo-q8_0.bin https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-large-v3-turbo-q8_0.bin
```

```bash
install -o root -g root -m 755 /opt/whatsapp-mcp/deploy/whisper-cli /opt/whatsapp-mcp/.bin/whisper-cli
```

и `WHISPER_MODEL` / `WHISPER_LANGUAGE` в `.env` (см. `env.example`). large-v3-turbo q8_0
выбрана по замеру на русских голосовых: тот же текст, что у f16, и быстрее всех;
полная large-v3 на CPU медленнее и в одном голосовом пропустила часть текста.
На 4-ядерном ноутбуке — около 13 с на каждые 30 с аудио плюс ~12 с на определение
языка (`WHISPER_LANGUAGE=auto`). Долгие инструменты (`transcribe_audio`, `view_media`,
`download_media`) выполняются в отдельном потоке и не блокируют сервер.

Затем:

```bash
cd /opt/whatsapp-mcp/app/whatsapp-mcp-server && sudo -u whatsapp -H env UV_PYTHON_INSTALL_DIR=/opt/whatsapp-mcp/.python UV_CACHE_DIR=/opt/whatsapp-mcp/.cache/uv /opt/whatsapp-mcp/.bin/uv sync --frozen --no-dev --managed-python --python 3.12
```

```bash
cd /opt/whatsapp-mcp/app/whatsapp-bridge && sudo -u whatsapp -H env PATH=/usr/lib/go-1.26/bin:/usr/bin:/bin GOTOOLCHAIN=local GOPATH=/opt/whatsapp-mcp/.go GOMODCACHE=/opt/whatsapp-mcp/.go/mod GOCACHE=/opt/whatsapp-mcp/.cache/go-build go build -trimpath -o whatsapp-bridge .
```

```bash
install -d -o root -g root -m 755 /opt/whatsapp-mcp/deploy && install -m 644 /opt/whatsapp-mcp/app/deploy/server/* /opt/whatsapp-mcp/deploy/
```

Заполните `/opt/whatsapp-mcp/.env` по `env.example` (`chown root:whatsapp`, `chmod 640`),
задайте пароль входа и установите службы:

```bash
cd /opt/whatsapp-mcp && app/whatsapp-mcp-server/.venv/bin/python -I deploy/oauth_provider.py set-password
```

```bash
cp /opt/whatsapp-mcp/deploy/*.service /opt/whatsapp-mcp/deploy/*.timer /opt/whatsapp-mcp/deploy/*.path /etc/systemd/system/ && systemctl daemon-reload
```

Первый запуск моста — вручную, чтобы отсканировать QR (`./whatsapp-bridge` из
`app/whatsapp-bridge` от пользователя `whatsapp` с переменными из `.env`). Потом:

```bash
systemctl enable --now whatsapp-bridge whatsapp-mcp whatsapp-mcp-update.path
```

Коннектор в Claude: `<WA_MCP_PUBLIC_URL>/mcp`, вход — паролем из `set-password`.

## Обновление файлов deploy

Файлы в `/opt/whatsapp-mcp/deploy` — копия этой папки, и они намеренно
принадлежат root: `updater.py` выполняется от root, поэтому код, который пришёл
слиянием, не должен исполняться автоматически. После изменения этой папки
скопируйте файлы командой `install` выше и перезапустите `whatsapp-mcp`.
