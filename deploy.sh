#!/usr/bin/env bash
set -Eeuo pipefail

REPO_URL="${SCC_TT_REPO_URL:-https://github.com/miaoyongsen/SCC_TT.git}"
INSTALL_DIR="${SCC_TT_DIR:-$HOME/SCC_TT}"
PID_DIR="$INSTALL_DIR/run"
LOG_DIR="$INSTALL_DIR/logs"
PID_FILE="$PID_DIR/uvicorn.pid"
APP_LOG="$LOG_DIR/nohup.log"
PYTHON_BIN="$INSTALL_DIR/.venv/bin/python"
APP_MODULE="app.main:app"

log() { printf '[SCC_TT] %s\n' "$*"; }
die() { printf '[SCC_TT] ERROR: %s\n' "$*" >&2; exit 1; }

ensure_repo() {
  command -v git >/dev/null 2>&1 || die "未安装 git，请先安装 git。"
  if [[ -d "$INSTALL_DIR/.git" ]]; then
    git -C "$INSTALL_DIR" pull --ff-only
  elif [[ -e "$INSTALL_DIR" ]]; then
    if [[ -d "$INSTALL_DIR" ]] && [[ -z "$(find "$INSTALL_DIR" -mindepth 1 -maxdepth 1 -print -quit)" ]]; then
      rmdir "$INSTALL_DIR"
    else
      die "$INSTALL_DIR 已存在但不是 Git 仓库且目录非空，请检查目录或设置 SCC_TT_DIR。"
    fi
    mkdir -p "$(dirname "$INSTALL_DIR")"
    git clone --depth 1 "$REPO_URL" "$INSTALL_DIR"
  else
    mkdir -p "$(dirname "$INSTALL_DIR")"
    git clone --depth 1 "$REPO_URL" "$INSTALL_DIR"
  fi
}

ensure_env() {
  cd "$INSTALL_DIR"

  # .env is created and maintained only on this server, never downloaded from GitHub.
  if [[ ! -f .env ]]; then
    cp .env.example .env
    chmod 600 .env
  fi

  # WEBHOOK_TOKEN is a permanent server-local secret, never auto-regenerate it.
  # Fail before restarting if a deployment points to the wrong or empty .env.
  local token_lines
  token_lines="$(grep -c '^WEBHOOK_TOKEN=' .env || true)"
  if [[ "$token_lines" != "1" ]]; then
    die "WEBHOOK_TOKEN 必须在 $INSTALL_DIR/.env 中恰好配置一次（当前 $token_lines 次）；已停止更新，未重启服务。"
  fi
  if ! grep -q '^WEBHOOK_TOKEN=.' .env; then
    die "WEBHOOK_TOKEN 为空，请先在 $INSTALL_DIR/.env 设置固定 Token；已停止更新，未重启服务。"
  fi
  chmod 600 .env

  # Upgrade the original 10 MiB default to 50 MiB without changing
  # operator-defined custom limits or any authentication credentials.
  if grep -qx 'MAX_BODY_BYTES=10485760' .env; then
    sed -i 's/^MAX_BODY_BYTES=10485760$/MAX_BODY_BYTES=52428800/' .env
    log "MSOC 请求体默认上限已从 10 MiB 调整为 50 MiB"
  elif ! grep -q '^MAX_BODY_BYTES=' .env; then
    printf '\nMAX_BODY_BYTES=52428800\n' >> .env
  fi

  # WAF public token is independent of the existing MSOC webhook token.
  # Keep an existing nonempty WAF_TOKEN unchanged on every update.
  if ! grep -q '^WAF_TOKEN=.' .env; then
    "$PYTHON_BIN" - <<'PY'
from pathlib import Path
import secrets
p = Path(".env")
lines = p.read_text(encoding="utf-8").splitlines()
token = secrets.token_urlsafe(48)
updated = False
for i, line in enumerate(lines):
    if line.startswith("WAF_TOKEN="):
        lines[i] = "WAF_TOKEN=" + token
        updated = True
if not updated:
    lines.append("WAF_TOKEN=" + token)
p.write_text(chr(10).join(lines) + chr(10), encoding="utf-8")
PY
    chmod 600 .env
    log "已在服务器本地生成 WAF_TOKEN，仅保存在 $INSTALL_DIR/.env"
  fi

  # Independent mobile inventory key. An explicitly empty value disables the route.
  if ! grep -q '^ASSET_TOKEN=' .env; then
    "$PYTHON_BIN" - <<'PYASSET'
import secrets
with open(".env", "a", encoding="utf-8") as env:
    env.write("\nASSET_TOKEN=" + secrets.token_hex(32) + "\n")
PYASSET
    log "已生成 ASSET_TOKEN，仅保存在 $INSTALL_DIR/.env"
  fi

  # Add new outbound settings without replacing any user-provided values.
  if ! grep -q '^SCC_API_TOKEN=' .env; then
    printf '\nSCC_API_TOKEN=\n' >> .env
  fi
  if ! grep -q '^SCC_WAF_URL=' .env; then
    printf 'SCC_WAF_URL=http://127.0.0.1:8000/api/v1/waf/requests\n' >> .env
  fi
}

load_env() {
  cd "$INSTALL_DIR"
  set -a
  # shellcheck disable=SC1091
  source .env
  set +a
  export HOST="${HOST:-0.0.0.0}"
  export PORT="${PORT:-8081}"
}

is_running() {
  [[ -f "$PID_FILE" ]] || return 1
  local pid
  pid="$(cat "$PID_FILE" 2>/dev/null || true)"
  [[ "$pid" =~ ^[0-9]+$ ]] || return 1
  kill -0 "$pid" 2>/dev/null || return 1
  ps -p "$pid" -o args= 2>/dev/null | grep -Fq "uvicorn $APP_MODULE"
}

install_deps() {
  command -v python3 >/dev/null 2>&1 || die "未找到 python3。"
  cd "$INSTALL_DIR"
  if [[ ! -x "$PYTHON_BIN" ]]; then
    python3 -m venv .venv || die "创建虚拟环境失败；Debian/Ubuntu 可安装 python3-venv。"
  fi
  "$PYTHON_BIN" -m pip install --upgrade "pip<25"
  "$PYTHON_BIN" -m pip install -r requirements.txt
  mkdir -p "$PID_DIR" "$LOG_DIR" "$INSTALL_DIR/data"
}

# Clean up tcpdump left by older deployments; never start it again.
cleanup_legacy_capture() {
  local legacy_pid_file="$PID_DIR/tcpdump.pid"
  [[ -f "$legacy_pid_file" ]] || return 0
  local pid
  pid="$(cat "$legacy_pid_file" 2>/dev/null || true)"
  if [[ "$pid" =~ ^[0-9]+$ ]] && ps -p "$pid" -o args= 2>/dev/null | grep -Fq 'tcpdump '; then
    kill "$pid" 2>/dev/null || true
  fi
  rm -f "$legacy_pid_file"
}

start_service() {
  cd "$INSTALL_DIR"
  [[ -x "$PYTHON_BIN" ]] || die "尚未安装依赖，请先执行 install。"
  [[ -f .env ]] || die "缺少 .env，请先执行 install。"
  load_env
  mkdir -p "$PID_DIR" "$LOG_DIR" "$INSTALL_DIR/data"

  if is_running; then
    log "服务已经运行，PID=$(cat "$PID_FILE")"
    return 0
  fi
  rm -f "$PID_FILE"

  nohup "$PYTHON_BIN" -m uvicorn "$APP_MODULE" \
    --host "$HOST" --port "$PORT" --workers 1 \
    >> "$APP_LOG" 2>&1 < /dev/null &
  local pid=$!
  echo "$pid" > "$PID_FILE"

  for _ in $(seq 1 20); do
    if ! kill -0 "$pid" 2>/dev/null; then
      rm -f "$PID_FILE"
      tail -n 60 "$APP_LOG" >&2 || true
      die "服务启动失败，请检查日志：$APP_LOG"
    fi
    if "$PYTHON_BIN" -c 'import socket,sys; s=socket.socket(); s.settimeout(1); sys.exit(0 if s.connect_ex(("127.0.0.1", int(sys.argv[1]))) == 0 else 1)' "$PORT"; then
      log "启动成功，PID=$pid，监听端口=$PORT"
      log "日志：$APP_LOG"
      log "MSOC 接收日志：$LOG_DIR/msoc.log"
      log "HTTP 请求日志：$LOG_DIR/http_requests.log"
      return 0
    fi
    sleep 1
  done

  log "进程已启动，但健康检查暂未成功；请查看日志：$APP_LOG"
}

stop_service() {
  cleanup_legacy_capture
  if ! is_running; then
    rm -f "$PID_FILE"
    log "服务当前未运行。"
    return 0
  fi
  local pid
  pid="$(cat "$PID_FILE")"
  kill "$pid"
  for _ in $(seq 1 15); do
    if ! kill -0 "$pid" 2>/dev/null; then
      rm -f "$PID_FILE"
      log "服务已停止。"
      return 0
    fi
    sleep 1
  done
  log "等待超时，发送 SIGKILL。"
  kill -9 "$pid" 2>/dev/null || true
  rm -f "$PID_FILE"
}

usage() {
  cat <<EOF
用法：bash deploy.sh [install|start|stop|restart|update|status|logs]
  install  拉取代码、创建虚拟环境、安装依赖、生成配置并启动（默认）
  start    启动服务
  stop     停止服务
  restart  重启服务
  update   拉取最新代码、更新依赖并重启
  status   查看运行状态
  logs     实时查看服务和 MSOC 接收日志（HTTP：logs/http_requests.log）
可通过 SCC_TT_DIR=/自定义路径 指定安装目录（默认：$HOME/SCC_TT）\n可通过 SCC_TT_REPO_URL=仓库克隆地址指定 Git 源（默认 GitHub 官方地址）
EOF
}

ACTION="${1:-install}"
case "$ACTION" in
  install)
    ensure_repo
    install_deps
    ensure_env
    start_service
    ;;
  start)
    [[ -d "$INSTALL_DIR/.git" ]] || die "未找到项目，请先执行 install。"
    start_service
    ;;
  stop)
    stop_service
    ;;
  restart)
    stop_service
    start_service
    ;;
  update)
    ensure_repo
    install_deps
    ensure_env
    stop_service
    start_service
    ;;
  status)
    if is_running; then
      log "运行中，PID=$(cat "$PID_FILE")"
    else
      log "未运行"
      exit 1
    fi
    ;;
  logs)
    mkdir -p "$LOG_DIR"
    touch "$APP_LOG" "$LOG_DIR/msoc.log"
    tail -n 100 -F "$APP_LOG" "$LOG_DIR/msoc.log"
    ;;
  -h|--help|help)
    usage
    ;;
  *)
    usage
    die "未知操作：$ACTION"
    ;;
esac
