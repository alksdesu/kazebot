#!/usr/bin/env bash
# 给已有的实例再接一个渠道：标好已有记忆的来源，改它的 .env，搭起这个渠道的服务，重启它的 supervisor。可以重跑。
# 用法: sudo deploy/add_channel.sh <实例名> <渠道> [账号]
# 主实例只接得上飞书；没启用多开的单机部署只有一个实例，名字写什么都认它。
# 飞书的 App Secret 不走命令行：在终端里跑会单独问一次、不回显，可以跳过。
set -euo pipefail

REPO="${KAZEBOT_REPO:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
DATA_ROOT="${KAZEBOT_DATA_ROOT:-/opt/kazebot-data}"
OWNER="${KAZEBOT_USER:-kazebot}"
LIB=/usr/local/lib/kazebot
UNIT_DIR=/etc/systemd/system
PYTHON="$REPO/.venv/bin/python"
FEISHU_SECRET_ENV=FEISHU_APP_SECRET

[ "$(id -u)" -eq 0 ] || { echo "要 root" >&2; exit 1; }
INSTANCE="${1:-}"
CHANNEL="${2:-}"
ACCOUNT="${3:-}"
[[ "$INSTANCE" =~ ^([a-z][a-z0-9_]{1,31}|[1-9][0-9]{4,10})$ ]] || { echo "用法: $0 <实例名> <渠道> [账号]" >&2; exit 2; }
# 数据根下的共享表情包库和共享配置组占着这两个名字。
case "$INSTANCE" in stickers|shared) echo "实例名不能叫 $INSTANCE" >&2; exit 2 ;; esac
case "$CHANNEL" in
  qq|feishu) ;;
  *) echo "渠道写 qq 或 feishu，别的还没有搭建流程" >&2; exit 2 ;;
esac

if [ -f "$DATA_ROOT/$INSTANCE/.env" ]; then
  MAIN=0
  WS="$DATA_ROOT/$INSTANCE"
  SUPERVISOR="kazebot@$INSTANCE.service"
  ADAPTER="kazebot-$CHANNEL@$INSTANCE.service"
  [ -x "$LIB/provision_instance.sh" ] && [ -f "$LIB/units/kazebot-$CHANNEL@.service" ] \
    || { echo "root 侧的建实例组件缺了或是旧的，先重跑一遍 deploy/install_provision.sh" >&2; exit 1; }
else
  # 数据根下没有它的工作区：只能是代码目录里的主实例。
  MAIN=1
  WS="$REPO"
  SUPERVISOR=kazebot.service
  ADAPTER="kazebot-$CHANNEL.service"
  [ "$CHANNEL" = feishu ] \
    || { echo "主实例只接得上 feishu：它的 QQ 那一套是 deploy/bootstrap.sh 装机时搭的" >&2; exit 2; }
  [ -f "$WS/.env" ] || { echo "$WS/.env 不存在，这台机器还没装过主实例" >&2; exit 1; }
fi

echo "会改 $WS/.env，并重启 $SUPERVISOR：这个实例的 bot 要断开几十秒。"
if [ -t 0 ]; then
  read -r -p "继续吗？[y/N] " answer
  [[ "$answer" =~ ^[Yy]$ ]] || { echo "什么都没改。"; exit 0; }
fi

DECLARED="$(sudo -u "$OWNER" CLONOTH_INSTANCES_FILE="$DATA_ROOT/instances.yaml" \
  "$PYTHON" - "$REPO" "$INSTANCE" <<'PY'
import sys
from pathlib import Path

sys.path.insert(0, sys.argv[1])
from supervisor.provisioning import ProvisionError, declared_channels

try:
    print(",".join(declared_channels(Path(sys.argv[1]), instance_id=sys.argv[2])))
except ProvisionError as error:
    sys.exit(str(error))
PY
)"
[[ "$DECLARED" =~ ^[a-z][a-z0-9_]*(,[a-z][a-z0-9_]*)*$ ]] \
  || { echo "读不出 $INSTANCE 现在接着哪些渠道" >&2; exit 1; }
# 只接着一个渠道时，没记来源的记忆全出自它。要在改 .env 之前标：标到一半失败了重跑，还认得出它是头一回加。
if [[ "$DECLARED" != *,* && "$DECLARED" != "$CHANNEL" ]]; then
  echo "==> 给已有的记忆标上来源（$DECLARED）"
  sudo -u "$OWNER" "$PYTHON" "$REPO/deploy/migrate_memory_origin.py" --workspace "$WS" --platform "$DECLARED" --apply
fi

# .env 必须由 kazebot 改，root 写出来的文件它自己读不了。改法只有 supervisor.provisioning 一份。
echo "==> 改 .env"
IDX="$(sudo -u "$OWNER" CLONOTH_INSTANCES_FILE="$DATA_ROOT/instances.yaml" \
  "$PYTHON" - "$REPO" "$INSTANCE" "$CHANNEL" "$ACCOUNT" <<'PY'
import sys
from pathlib import Path

sys.path.insert(0, sys.argv[1])
from supervisor.provisioning import ProvisionError, add_channel

try:
    added = add_channel(Path(sys.argv[1]), instance_id=sys.argv[2], platform=sys.argv[3], account=sys.argv[4])
except ProvisionError as error:
    sys.exit(str(error))
print(f"    {added.workspace / '.env'} 现在声明接 {'、'.join(added.channels)}", file=sys.stderr)
print(added.idx)
PY
)"
# 清单认的序号得和上面按目录认的对得上：对不上说明这个名字指的不是想的那个实例。
if [ "$MAIN" = 1 ]; then
  [ "$IDX" = 0 ] || { echo "$INSTANCE 不是主实例，可 $DATA_ROOT 下又没有它的工作区，先核对清单" >&2; exit 1; }
else
  [[ "$IDX" =~ ^[1-8]$ ]] || { echo "$INSTANCE 在清单里的序号（$IDX）对不上它的工作区 $WS，先核对清单" >&2; exit 1; }
fi

SECRET_WRITER="$(cat <<'PY'
import os
import sys
from pathlib import Path

sys.path.insert(0, sys.argv[1])
import config_layout

env = Path(sys.argv[2]) / ".env"
# 改写沿用文件原来的权限：别的账号读得到的 .env 要先收紧，再往里写密钥。
if env.exists():
    os.chmod(env, 0o600)
config_layout.edit_env_file(env, {sys.argv[3]: sys.stdin.read().strip()}, mode=0o600)
PY
)"
# 密钥从标准输入交过去：sudo 的 argv 同机谁都读得到。
write_secret() { # write_secret <键>，值在标准输入里
  sudo -u "$OWNER" "$PYTHON" -c "$SECRET_WRITER" "$REPO" "$WS" "$1"
}

if [ "$CHANNEL" = feishu ] && [ -t 0 ]; then
  read -r -s -p "飞书应用的 App Secret（不回显；直接回车跳过，之后自己写进 $WS/.env 的 $FEISHU_SECRET_ENV）: " secret
  echo
  if [[ "$secret" =~ ^[A-Za-z0-9]{16,128}$ ]]; then
    printf '%s' "$secret" | write_secret "$FEISHU_SECRET_ENV"
    echo "    App Secret 已写进 .env"
  elif [ -n "$secret" ]; then
    echo "    这不像一个 App Secret（应当只有字母和数字），没有写；之后自己写进 $WS/.env 的 $FEISHU_SECRET_ENV" >&2
  fi
  unset secret
fi

if [ "$MAIN" = 1 ]; then
  echo "==> 装 $ADAPTER"
  install -m 0644 -o root -g root "$REPO/deploy/systemd/$ADAPTER" "$UNIT_DIR/"
  # 启用过多开的机器上，QQ 适配单元带着认数据根、放开共享目录的 drop-in，飞书适配进程要同样的一份。
  # 新版 install_provision.sh 两边都写；这里补的是旧版装出来之后没重跑过的机器。
  for conf in 10-stickers.conf 20-shared-config.conf 10-instances.conf; do
    [ -f "$UNIT_DIR/kazebot-qq.service.d/$conf" ] || continue
    install -d -m 0755 "$UNIT_DIR/$ADAPTER.d"
    install -m 0644 -o root -g root "$UNIT_DIR/kazebot-qq.service.d/$conf" "$UNIT_DIR/$ADAPTER.d/$conf"
  done
  systemctl daemon-reload
else
  echo "==> 交给 root 侧补上 $CHANNEL 那一套"
  "$LIB/provision_instance.sh" create "$INSTANCE"
fi

# supervisor 启动时才读声明了哪些渠道；绑在它上面的适配进程跟着一起重启。
echo "==> 重启 $SUPERVISOR"
systemctl restart "$SUPERVISOR"
systemctl enable --now "$ADAPTER"

echo
echo "接上了。"
if [ "$CHANNEL" = feishu ]; then
  # 凭证没配时适配进程几秒内以 78 退出并停住；凭证填错要等它连上飞书才知道。
  sleep 5
  if systemctl is-active --quiet "$ADAPTER"; then
    echo "飞书适配进程在跑，长连接通没通看控制台的「账号与连接」。"
  else
    echo "飞书适配进程没起来，多半是应用凭证还没配齐：journalctl -u $ADAPTER -n 20"
    echo "App ID 写进 $WS/.env 的 FEISHU_APP_ID，App Secret 写进 $FEISHU_SECRET_ENV，再 systemctl restart $ADAPTER"
  fi
else
  echo "去这个实例的控制台扫码登录它要用的号。"
fi
