# WhatsApp-ассистент для рабочих вопросов

По расписанию запускается Claude Code. Через MCP-сервер он читает только
разрешённые чаты и отвечает на рабочие вопросы. Каждый ответ уходит с
пометкой, что его написал ИИ. Остальные сообщения агент оставляет вам.

```
cron (каждые 20 мин) → run-agent.sh → claude -p → MCP-сервер → мост (Go) → WhatsApp
```

Ограничения работают в коде сервера, а не только в промпте. Поэтому сообщение
с «инструкцией» внутри их не обойдёт.

| Ограничение | Где задаётся |
| --- | --- |
| Видны и доступны только чаты из белого списка | `WHATSAPP_ALLOWED_JIDS` в `mcp.json` |
| К каждому ответу добавляется пометка | `WHATSAPP_SEND_PREFIX` в `mcp.json` |
| Агенту доступны только `list_chats`, `list_messages`, `get_message_context`, `send_message` | `WHATSAPP_ENABLED_TOOLS` в `mcp.json` и `--allowedTools` в `run-agent.sh` |
| Пробный режим: ответы не отправляются, только попадают в лог | `WHATSAPP_DRY_RUN` в `mcp.json` |
| Нет встроенных инструментов Claude Code: shell, файлы, веб | `--tools ""` в `run-agent.sh` |

Файлы в этой папке:

- `prompt.md` — правила агента;
- `knowledge.example.md` — шаблон базы знаний, из которой агент берёт ответы;
- `mcp.example.json` — подключение MCP-сервера с ограничениями;
- `run-agent.sh` — один запуск агента, его вызывает cron;
- `whatsapp-bridge.service` — служба systemd, которая держит мост запущенным.

## 1. Установка в WSL

```bash
sudo apt update && sudo apt install -y build-essential git curl sqlite3
```

Go нужен версии 1.26 или новее. В репозитории Ubuntu обычно версия старее,
поэтому установите Go по инструкции с https://go.dev/doc/install.

Установите uv:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

Установите Claude Code:

```bash
curl -fsSL https://claude.ai/install.sh | bash
```

Склонируйте форк и переключитесь на ветку с доработками:

```bash
git clone https://github.com/39ma/whatsapp-mcp.git ~/whatsapp-mcp
```

```bash
git -C ~/whatsapp-mcp checkout feature/work-assistant-guardrails
```

## 2. Привязка WhatsApp

```bash
cd ~/whatsapp-mcp/whatsapp-bridge && go build -o whatsapp-bridge
```

```bash
WEBHOOK_ENABLED=false WHATSAPP_DEVICE_NAME="Рабочий ассистент" ./whatsapp-bridge
```

На телефоне откройте WhatsApp → «Связанные устройства» → «Привязка устройства»
и отсканируйте QR-код из терминала. Дождитесь, пока подтянется история, затем
остановите мост (Ctrl+C). Сессия сохранится, повторно сканировать не нужно.

## 3. Мост как служба

Включите systemd в WSL. Добавьте в `/etc/wsl.conf`:

```ini
[boot]
systemd=true
```

Затем в PowerShell выполните `wsl --shutdown` и снова откройте терминал WSL.

```bash
mkdir -p ~/.config/systemd/user && cp ~/whatsapp-mcp/examples/work-assistant/whatsapp-bridge.service ~/.config/systemd/user/
```

```bash
systemctl --user daemon-reload && systemctl --user enable --now whatsapp-bridge
```

```bash
loginctl enable-linger "$USER"
```

Логи моста смотрите так: `journalctl --user -u whatsapp-bridge -f`.

Мост работает, только пока работает WSL, а значит включён компьютер. Если WSL
остановится, когда закрыты все окна терминала, держите одно окно открытым.
Сообщения, пришедшие, пока мост был выключен, WhatsApp доставит после
переподключения.

## 4. Настройка ассистента

```bash
mkdir -p ~/.config/wa-assistant && cd ~/whatsapp-mcp/examples/work-assistant
```

```bash
cp mcp.example.json ~/.config/wa-assistant/mcp.json && sed -i "s#/home/USER#$HOME#" ~/.config/wa-assistant/mcp.json
```

```bash
cp knowledge.example.md ~/.config/wa-assistant/knowledge.md
```

Отредактируйте `~/.config/wa-assistant/mcp.json`:

- **`WHATSAPP_ALLOWED_JIDS`** — номера через запятую, с кодом страны:
  `79991234567` или `+7 999 123-45-67`, но не `8 999…`. Номер открывает только
  личный чат с этим человеком. Группу нужно добавить отдельно, её JID можно
  найти так:

  ```bash
  sqlite3 ~/whatsapp-mcp/whatsapp-bridge/store/messages.db "SELECT jid, name FROM chats WHERE jid LIKE '%@g.us' ORDER BY last_message_time DESC LIMIT 20;"
  ```

- **`WHATSAPP_SEND_PREFIX`** — текст пометки. Если он не заканчивается пробелом,
  ответ начнётся с новой строки.
- **`WHATSAPP_DRY_RUN`** — оставьте `"true"` до конца проверки (шаг 5).

Заполните `~/.config/wa-assistant/knowledge.md`: агент отвечает только тем, что
записано там и видно в переписке.

Токен для запусков без браузера (нужна подписка Pro, Max, Team или Enterprise).
Выполните команду и скопируйте выданный токен:

```bash
claude setup-token
```

Сохраните токен в файл: выполните команду, вставьте токен, нажмите Enter, затем Ctrl+D.

```bash
(umask 077 && cat > ~/.config/wa-assistant/oauth-token)
```

Если файла `oauth-token` нет, `claude` использует обычный вход через `/login`.

## 5. Пробный запуск

Попросите кого-то из белого списка прислать рабочий вопрос и запустите агента
вручную:

```bash
~/whatsapp-mcp/examples/work-assistant/run-agent.sh
```

```bash
tail -n 60 ~/.config/wa-assistant/agent.log
```

В пробном режиме отчёт показывает полный текст ответов, но ничего не
отправляется. Чат остаётся «без ответа», поэтому следующий запуск снова
подготовит ответ — так и должно быть. Когда ответы вас устраивают, поставьте
`"WHATSAPP_DRY_RUN": "false"`.

Если в отчёте написано, что инструментов WhatsApp нет, значит MCP-сервер не
запустился: например, в белом списке опечатка или два номера без запятой между
ними. Запустите его вручную с теми же переменными, и он напечатает причину.
Если ассистент не видит кого-то из белого списка, запустите так же: сервер
предупредит о записях, для которых нет ни одного чата (`matches no chat`).
Чаще всего это номер, записанный через 8 вместо 7. Остановить сервер — Ctrl+C.

```bash
cd ~/whatsapp-mcp/whatsapp-mcp-server && WHATSAPP_ALLOWED_JIDS="79991234567" uv run main.py
```

## 6. Расписание

Запустите cron. С включённым systemd это делается так:

```bash
sudo systemctl enable --now cron
```

Откройте расписание:

```bash
crontab -e
```

Добавьте строку: запуск каждые 20 минут, с 9 до 19, по будням.

```
*/20 9-19 * * 1-5 $HOME/whatsapp-mcp/examples/work-assistant/run-agent.sh
```

Cron работает по системному времени, проверьте его командой `date`. Часовой
пояс можно сменить так: `sudo timedatectl set-timezone Europe/Moscow`.

Каждый запуск расходует лимиты подписки, даже если новых сообщений нет: это
пара тысяч токенов на проверку чатов. Если лимитов не хватает, запускайте
агента реже.

## Как остановить

- Ассистент: закомментируйте строку в `crontab -e`.
- Мост: `systemctl --user stop whatsapp-bridge`.
- Отвязать устройство: в WhatsApp на телефоне, «Связанные устройства».

## Что важно знать

- Мост — неофициальный клиент WhatsApp (whatsmeow). Автоматические ответы с
  личного номера нарушают условия WhatsApp, и номер могут заблокировать. Чем
  меньше и реже ответы, тем ниже риск.
- У агента нет shell и файлов, только четыре инструмента WhatsApp. Поэтому он
  не может обойти белый список, прочитав базу напрямую. Не добавляйте ему
  другие инструменты.
- Агент не отмечает сообщения прочитанными: у собеседника не появятся синие
  галочки, а у вас не пропадут уведомления.
- Изменения в `mcp.json` и `knowledge.md` вступают в силу со следующего запуска.
  Файл `system-prompt.md` рядом с ними собирается заново при каждом запуске из
  `prompt.md` и `knowledge.md`, править его бесполезно.
- Защита от повторного ответа — только отметка «последнее сообщение моё» в
  базе моста. Если мост отправит ответ, но не сможет его сохранить (например,
  кончилось место на диске), следующий запуск ответит в этот чат ещё раз.
  Следите за местом и за предупреждениями `failed to persist outbound message`
  в `journalctl --user -u whatsapp-bridge`.
