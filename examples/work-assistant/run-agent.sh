#!/usr/bin/env bash
# One pass of the WhatsApp work assistant: Claude Code reads the allowlisted
# chats through the WhatsApp MCP server and answers work questions it can.
# Meant to run from cron; setup is described in README.ru.md next to this file.
set -euo pipefail
# The log and the assembled prompt hold message texts and the knowledge base.
umask 077

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONFIG_DIR="${WA_ASSISTANT_DIR:-$HOME/.config/wa-assistant}"
LOG_FILE="$CONFIG_DIR/agent.log"

# Keep in sync with WHATSAPP_ENABLED_TOOLS in mcp.json.
ALLOWED_TOOLS="mcp__whatsapp__list_chats,mcp__whatsapp__list_messages,mcp__whatsapp__get_message_context,mcp__whatsapp__send_message"

# cron starts with a bare PATH; claude and uv usually live in ~/.local/bin.
export PATH="$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin:$PATH"

mkdir -p "$CONFIG_DIR"
log() { echo "$(date -Iseconds) $*" >>"$LOG_FILE"; }

for required in mcp.json knowledge.md; do
  if [[ ! -f "$CONFIG_DIR/$required" ]]; then
    log "missing $CONFIG_DIR/$required, see README.ru.md"
    exit 1
  fi
done

# Subscription token from `claude setup-token`. An API key in the environment
# would take precedence over it, so drop any inherited one.
if [[ -f "$CONFIG_DIR/oauth-token" ]]; then
  CLAUDE_CODE_OAUTH_TOKEN="$(<"$CONFIG_DIR/oauth-token")"
  export CLAUDE_CODE_OAUTH_TOKEN
  unset ANTHROPIC_API_KEY
fi

# A slow run must not overlap the next one and answer the same chat twice.
exec 9>"$CONFIG_DIR/run.lock"
if ! flock -n 9; then
  log "previous run still active, skipped"
  exit 0
fi

# Assembled into a file rather than passed as one argument: Linux caps a single
# argument at 128 KiB, so a large knowledge base would stop every run.
prompt_file="$CONFIG_DIR/system-prompt.md"
{
  cat "$HERE/prompt.md"
  printf '\n# База знаний\n\n'
  cat "$CONFIG_DIR/knowledge.md"
} >"$prompt_file"

# An empty working directory, so no project CLAUDE.md, .mcp.json or hooks apply.
mkdir -p "$CONFIG_DIR/workdir"
cd "$CONFIG_DIR/workdir"

{
  echo "=== $(date -Iseconds) ==="
  claude -p "Текущее время: $(date -Iseconds). Выполни один проход по инструкции." \
    --system-prompt-file "$prompt_file" \
    --strict-mcp-config --mcp-config "$CONFIG_DIR/mcp.json" \
    --tools "" \
    --allowedTools "$ALLOWED_TOOLS" \
    --permission-mode dontAsk \
    --max-turns 40 \
    --output-format text
  echo
} >>"$LOG_FILE" 2>&1
