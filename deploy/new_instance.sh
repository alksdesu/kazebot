#!/usr/bin/env bash
# 命令行建实例。控制台的「多开实例」走的是同一条路，这里给的是控制台不可用时的手动入口。
# 用法: sudo deploy/new_instance.sh <实例名> [标签] [QQ号] [渠道=账号 ...]
# 不点名渠道就只接 QQ；要接别的写成 feishu=<App ID>（账号可以先空着），只接飞书就不给 QQ 号。
# 序号与端口自动分配。实例名是纯数字又没给 QQ 号时，它就是这个实例的 QQ 号。
set -euo pipefail

REPO="${KAZEBOT_REPO:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
DATA_ROOT="${KAZEBOT_DATA_ROOT:-/opt/kazebot-data}"
OWNER="${KAZEBOT_USER:-kazebot}"

usage() { echo "用法: $0 <实例名> [标签] [QQ号] [渠道=账号 ...]" >&2; exit 2; }

# 第三个参数起：纯数字是 QQ 号，「渠道=账号」点名一个渠道。要接的渠道放进 CHANNELS，都写成「渠道=账号」。
parse_channels() {
  local arg
  QQ=""
  CHANNELS=()
  for arg in "$@"; do
    if [[ "$arg" =~ ^[a-z][a-z0-9_]*= ]]; then
      CHANNELS+=("$arg")
    elif [[ -z "$QQ" ]]; then
      QQ="$arg"
    else
      usage
    fi
  done
  # 点名了别的渠道就不再猜：纯数字的实例名这时只是个名字。
  if [[ -z "$QQ" && ${#CHANNELS[@]} -eq 0 && "$INSTANCE" =~ ^[0-9]+$ ]]; then QQ="$INSTANCE"; fi
  [[ -z "$QQ" || "$QQ" =~ ^[0-9]+$ ]] || { echo "QQ 号必须是数字" >&2; exit 2; }
  # 给了 QQ 号，或者一个渠道都没点名，就接 QQ。空数组在老版本 bash 的 set -u 下会被当成未定义。
  if [[ -n "$QQ" || ${#CHANNELS[@]} -eq 0 ]]; then CHANNELS=("qq=$QQ" ${CHANNELS[@]+"${CHANNELS[@]}"}); fi
}

[ "$(id -u)" -eq 0 ] || { echo "要 root" >&2; exit 1; }
INSTANCE="${1:-}"
LABEL="${2:-}"
[[ "$INSTANCE" =~ ^([a-z][a-z0-9_]{1,31}|[1-9][0-9]{4,10})$ ]] || usage
# 数据根下的共享表情包库和共享配置组占着这两个名字。
case "$INSTANCE" in stickers|shared) echo "实例名不能叫 $INSTANCE" >&2; exit 2 ;; esac

parse_channels "${@:3}"
[ -x /usr/local/lib/kazebot/provision_instance.sh ] \
  || { echo "先跑一次 deploy/install_provision.sh" >&2; exit 1; }

# 工作区必须由 kazebot 建，root 建出来的文件它自己读不了。
# 脚手架逻辑只有 supervisor.provisioning 一份，这里不重写一遍。
echo "==> 建工作区"
sudo -u "$OWNER" CLONOTH_INSTANCES_FILE="$DATA_ROOT/instances.yaml" \
  "$REPO/.venv/bin/python" - "$REPO" "$INSTANCE" "$LABEL" "${CHANNELS[@]}" <<'PY'
import sys
from pathlib import Path

sys.path.insert(0, sys.argv[1])
from supervisor.provisioning import ProvisionError, plan_instance, scaffold

repo = Path(sys.argv[1])
accounts: dict[str, str] = {}
for pair in sys.argv[4:]:
    name, _, account = pair.partition("=")
    if name in accounts:
        sys.exit(f"渠道 {name} 写了两遍")
    accounts[name] = account
try:
    plan = plan_instance(repo, instance_id=sys.argv[2], label=sys.argv[3], accounts=accounts)
    scaffold(plan, repo)
except ProvisionError as error:
    sys.exit(str(error))
print(f"    序号 {plan.idx}，接 {'、'.join(plan.accounts)}，supervisor {plan.ports['supervisor']}，工作区 {plan.workspace}")
PY

echo "==> 交给 root 侧（docker / systemd / cloudflared）"
systemctl start "kazebot-provision@$INSTANCE"

echo
echo "完事了。进度："
echo "  tail -f $DATA_ROOT/provision-$INSTANCE.log"
