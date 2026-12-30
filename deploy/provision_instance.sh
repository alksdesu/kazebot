#!/usr/bin/env bash
# root 侧建/删实例：docker、systemd、cloudflared。
#
# 必须装到 /usr/local/lib/kazebot/（见 install_provision.sh）。留在 /opt/kazebot 下
# 就是提权洞：那里 kazebot 可写，而 agent 能以 kazebot 身份执行任意命令。
# 同理这里不 source 工作区 .env、不用 /opt/kazebot/.venv 的解释器。
set -euo pipefail

DATA_ROOT=/opt/kazebot-data
REPO=/opt/kazebot
UNITS=/usr/local/lib/kazebot/units
UNIT_DIR=/etc/systemd/system
PY=/usr/bin/python3
CF_EDIT=/usr/local/lib/kazebot/cloudflared_ingress.py
CF_CONF=/etc/cloudflared/config.yml
OWNER=kazebot
MACHINE_ID=/etc/machine-id
# 建容器时用的 MAC 记在这个标签上：docker inspect 只给得出当前 MAC，分不清是固定的还是这次启动随机的。
MAC_LABEL=kazebot.napcat.mac
# 飞书适配进程查完凭证要一两秒：supervisor 本来就在跑的实例上，刚起来就问会把正要退出的当成好的。
FEISHU_SETTLE_SEC=5

ACTION="${1:-}"
INSTANCE="${2:-}"

[[ "$INSTANCE" =~ ^([a-z][a-z0-9_]{1,31}|[1-9][0-9]{4,10})$ ]] || { echo "实例名不合法" >&2; exit 2; }
# 数据根下的共享表情包库和共享配置组，实例叫这两个名字工作区就是它们。
case "$INSTANCE" in stickers|shared) echo "实例名不合法" >&2; exit 2 ;; esac
[[ "$ACTION" == "create" || "$ACTION" == "remove" || "$ACTION" == "pin-mac" ]] || { echo "action 不合法" >&2; exit 2; }

WS="$DATA_ROOT/$INSTANCE"
NC_HOME="/opt/napcat-$INSTANCE"
# 放在工作区外：删实例会把工作区改名，日志跟着搬走的话控制台就永远等不到结果。
LOG="$DATA_ROOT/provision-$INSTANCE.log"

say() { printf '[%s] %s\n' "$(date +%H:%M:%S)" "$*" | tee -a "$LOG"; }
fail() { printf 'DONE fail: %s\n' "$*" >>"$LOG"; echo "$*" >&2; exit 1; }
# 不加 -E 的话 do_create/do_remove 里出错时 trap 不跟进函数，日志里没有 DONE，控制台就一直显示「进行中」。
# 在 $(...) 里调过 fail 的，结果已经写下了，不再补一行笼统的盖住它。
on_error() {
  [[ "$(tail -n 1 "$LOG" 2>/dev/null)" == DONE* ]] || fail "第 $1 行执行失败"
  exit 1
}
set -E
trap 'on_error $LINENO' ERR

# 没装 cloudflared（走别的反代、或者只在内网用）时跳过：实例照样起得来，只是外网入口要自己配。
cf_edit() {
  if [ ! -f "$CF_CONF" ]; then
    say "没有 $CF_CONF，跳过 cloudflared；外网要访问的话自己在反代里把 /i/$INSTANCE 转给它"
    return 0
  fi
  "$PY" "$CF_EDIT" "$@" | tee -a "$LOG"
}

# 只取需要的键，并且逐个按形状校验 —— .env 是 kazebot 可写的，当脚本输入而非代码看待。
env_get() {
  local key="$1" want="$2" value
  value="$(sed -n "s/^${key}=//p" "$WS/.env" | head -1 | tr -d '\r' | tr -d '"')"
  [[ "$value" =~ $want ]] || fail "$WS/.env 里 $key 的值不合形状"
  printf '%s' "$value"
}

env_opt() {
  local key="$1" want="$2" value
  value="$(sed -n "s/^${key}=//p" "$WS/.env" | head -1 | tr -d '\r' | tr -d '"')"
  [ -z "$value" ] || [[ "$value" =~ $want ]] || fail "$WS/.env 里 $key 的值不合形状"
  printf '%s' "$value"
}

# 原地改写：换成临时文件再 rename 会把属主变成 root，supervisor 就读不到自己的 .env 了。
# 值走环境变量不走 argv：令牌也从这里写，而 /proc/*/cmdline 同机谁都能读。
env_set() { # env_set <键> <值>
  ENV_SET_VALUE="$2" "$PY" - "$WS/.env" "$1" <<'PY'
import os, pathlib, sys
env, key, value = pathlib.Path(sys.argv[1]), sys.argv[2], os.environ["ENV_SET_VALUE"]
lines = env.read_text(encoding="utf-8").splitlines()
out = [f"{key}={value}" if l.startswith(f"{key}=") else l for l in lines]
if not any(l.startswith(f"{key}=") for l in out):
    out.append(f"{key}={value}")
with env.open("w", encoding="utf-8") as fh:
    fh.write("\n".join(out) + "\n")
PY
}

# 实例声明接哪几个渠道：CLONOTH_PLATFORM 里逗号隔开，没写的是 QQ。
# root 侧只会搭下面认得的这几个，别的先拦下，不装半套。
read_channels() {
  local channel
  CHANNELS="$(sed -n 's/^CLONOTH_PLATFORM=//p' "$WS/.env" | head -1 | tr -d '\r' | tr -d '"')"
  CHANNELS="${CHANNELS:-qq}"
  [[ "$CHANNELS" =~ ^[a-z][a-z0-9_]*(,[a-z][a-z0-9_]*)*$ ]] \
    || fail "$WS/.env 里 CLONOTH_PLATFORM 的值不合形状，写成 qq,feishu 这样，逗号前后不留空格"
  for channel in ${CHANNELS//,/ }; do
    case "$channel" in
      qq|feishu) ;;
      *) fail "实例声明接 $channel，root 侧还没有这个渠道的建实例流程" ;;
    esac
  done
}

has_channel() { [[ ",$CHANNELS," == *",$1,"* ]]; }

# 这个实例要装哪些单元模板、起哪些单元：核心的那几个，加上每个渠道自己的。
plan_units() {
  TEMPLATES=(kazebot@.service kazebot-cleanup@.service kazebot-cleanup@.timer)
  STARTED=("kazebot@$INSTANCE.service" "kazebot-cleanup@$INSTANCE.timer")
  if has_channel qq; then
    TEMPLATES+=(kazebot-qq@.service napcat-account@.path napcat-account@.service)
    STARTED+=("kazebot-qq@$INSTANCE.service" "napcat-account@$INSTANCE.path")
  fi
  if has_channel feishu; then
    TEMPLATES+=(kazebot-feishu@.service)
    STARTED+=("kazebot-feishu@$INSTANCE.service")
  fi
}

# 模板没装过的单元跳过：只接 QQ 的机器上没有飞书那一份，硬停只多出一行找不到单元的报错。
stop_unit() {
  local template="${1%@*}@.${1##*.}"
  [ -f "$UNIT_DIR/$template" ] || return 0
  systemctl disable --now "$1" 2>&1 | tee -a "$LOG" || true
}

feishu_adapter_stays_up() {
  local waited=0
  while systemctl is-active --quiet "kazebot-feishu@$INSTANCE.service"; do
    [ "$waited" -ge "$FEISHU_SETTLE_SEC" ] && return 0
    sleep 1; waited=$((waited + 1))
  done
  return 1
}

napcat_webui_port() {
  local port
  port="$(sed -n 's|^NAPCAT_WEBUI_URL=http://127\.0\.0\.1:||p' "$WS/.env" | head -1 | tr -d '\r')"
  [[ "$port" =~ ^[0-9]{4,5}$ ]] || fail "NAPCAT_WEBUI_URL 不合形状"
  printf '%s' "$port"
}

# QQ 把容器 hostname 当设备名上报；默认的随机容器 ID 一眼就是容器，按实例派生一个像主机名的值，
# 重建容器也不变。要指定的话写 .env 的 NAPCAT_HOSTNAME。
napcat_hostname() {
  local name
  name="$(env_opt NAPCAT_HOSTNAME '^[a-z0-9][a-z0-9-]{0,62}$')"
  [ -n "$name" ] || name="desktop-$(printf '%s' "$INSTANCE" | sha256sum | cut -c1-6)"
  printf '%s' "$name"
}

# docker 28 起 bridge 网络的容器不指定 MAC 就每次启动随机换一个，QQ 会当成换了台设备。
# 按宿主 machine-id 和实例名派生成本地管理的单播地址；要指定写 .env 的 NAPCAT_MAC_ADDRESS。
napcat_mac() {
  local mac digest
  mac="$(env_opt NAPCAT_MAC_ADDRESS '^[0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){5}$' | tr 'A-F' 'a-f')"
  if [ -z "$mac" ]; then
    digest="$(printf '%s\n%s' "$(cat "$MACHINE_ID" 2>/dev/null || true)" "$INSTANCE" | sha256sum | cut -c1-12)"
    mac="$(printf '%02x' $(( (16#${digest:0:2} & 16#fe) | 16#02 )))$(printf '%s' "${digest:2}" | sed 's/../:&/g')"
  fi
  # 首字节最低位是组播位，配到网卡上容器就收不到发给自己的包了。
  (( (16#${mac:0:2} & 1) == 0 )) || fail "$WS/.env 里 NAPCAT_MAC_ADDRESS 是组播地址，首字节要是偶数"
  [ "$mac" != "00:00:00:00:00:00" ] || fail "$WS/.env 里 NAPCAT_MAC_ADDRESS 不能全是 0"
  printf '%s' "$mac"
}

container_mac() {
  docker inspect --format '{{range .NetworkSettings.Networks}}{{.MacAddress}}{{end}}' "napcat-$INSTANCE"
}

# 空的就是固定 MAC 之前建的容器。
pinned_mac() {
  docker inspect --format "{{index .Config.Labels \"$MAC_LABEL\"}}" "napcat-$INSTANCE" 2>/dev/null || true
}

# 序号 0 那个跑 --network host，第二个 host 容器会抢 6099 和 QQ NT 占的 4001/4301。
napcat_run() { # napcat_run <镜像> <hostname> <mac> <WebUI 端口>
  docker run -d --name "napcat-$INSTANCE" --restart always \
    --hostname "$2" \
    --mac-address "$3" \
    --label "$MAC_LABEL=$3" \
    -p "127.0.0.1:$4:6099" \
    --add-host "host.docker.internal:host-gateway" \
    -e NAPCAT_UID=0 -e NAPCAT_GID=0 -e TZ=Asia/Shanghai \
    -v "$NC_HOME/config:/app/napcat/config" \
    -v "$NC_HOME/qq:/app/.config/QQ" \
    -v "$WS/data/attachments:$WS/data/attachments" \
    "$1" >/dev/null
}

# 只回成败不调 fail：重建失败时还要换回旧容器。
napcat_up() { # napcat_up <mac> <WebUI 端口>
  local waited=0
  until curl --noproxy '*' -s -o /dev/null --max-time 2 "http://127.0.0.1:$2/"; do
    [ "$waited" -ge 90 ] && return 1
    sleep 3; waited=$((waited + 3))
  done
  [ "$(container_mac)" = "$1" ]
}

# ---------- create ----------

# 新容器用哪个镜像：版本跟在跑的容器走，避免新实例悄悄用上另一个 NapCat；一个都没在跑就用装机时定的那份。
napcat_image() {
  local image
  image="$(docker ps --filter 'name=^napcat' --format '{{.Image}}' 2>/dev/null | head -1 || true)"
  if [ -z "$image" ] && [ -f /usr/local/lib/kazebot/image.env ]; then
    image="$(sed -n 's/^NAPCAT_IMAGE=//p' /usr/local/lib/kazebot/image.env | head -1)"
  fi
  [ -n "$image" ] || fail "定不下 NapCat 镜像：没有在跑的 napcat 容器，也没有 /usr/local/lib/kazebot/image.env"
  docker image inspect "$image" >/dev/null 2>&1 || fail "本机没有镜像 $image，先用 deploy/napcat-image/build.sh 构建"
  printf '%s\n' "$image"
}

# QQ 这一侧：NapCat 容器、反向 WS 的模板，再把容器生成的 WebUI token 回填进 .env。
create_napcat() {
  local bot_port napcat_port access_token
  bot_port="$(env_get PORT '^[0-9]{4,5}$')"
  napcat_port="$(napcat_webui_port)"
  access_token="$(env_get ONEBOT_ACCESS_TOKEN '^[0-9a-f]{16,64}$')"

  say "QQ：bot $bot_port / napcat $napcat_port"

  if docker inspect "napcat-$INSTANCE" >/dev/null 2>&1; then
    say "容器 napcat-$INSTANCE 已存在，跳过创建"
    [ -n "$(pinned_mac)" ] \
      || say "它建于固定 MAC 之前，每次启动 QQ 都当成新设备；登录正常时跑一次 $0 pin-mac $INSTANCE 固定下来"
  else
    # 镜像到要建容器时才定：已有容器的实例回来补别的渠道，不该因为定不下镜像卡在这里。
    local image device_name mac
    image="$(napcat_image)"
    device_name="$(napcat_hostname)"
    mac="$(napcat_mac)"
    say "拉起容器 napcat-$INSTANCE（$image，设备名 $device_name，MAC $mac）"
    mkdir -p "$NC_HOME/config" "$NC_HOME/qq"
    # 反向 WS 的模板：新实例登录后 NapCat 从 onebot11.json 派生自己那份。
    "$PY" - "$NC_HOME/config/onebot11.json" "$bot_port" "$access_token" <<'PY'
import json, sys
path, port, token = sys.argv[1], int(sys.argv[2]), sys.argv[3]
json.dump({
    "network": {
        "websocketClients": [{
            "name": "kazebot", "enable": True,
            "url": f"ws://host.docker.internal:{port}/onebot/v11/ws",
            "messagePostFormat": "array", "reportSelfMessage": False,
            "reconnectInterval": 5000, "token": token,
            "debug": False, "heartInterval": 30000,
        }],
        "httpServers": [], "httpSseServers": [], "httpClients": [],
        "websocketServers": [], "plugins": [],
    },
    "musicSignUrl": "", "enableLocalFile2Url": False, "parseMultMsg": True,
}, open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
PY
    napcat_run "$image" "$device_name" "$mac" "$napcat_port"
  fi

  say "等 WebUI 生成 token…"
  local waited=0
  while [ ! -s "$NC_HOME/config/webui.json" ]; do
    [ "$waited" -ge 90 ] && fail "容器 90 秒没写出 webui.json，docker logs napcat-$INSTANCE 看看"
    sleep 2; waited=$((waited + 2))
  done

  local webui_token
  webui_token="$("$PY" -c 'import json, sys; print(json.load(open(sys.argv[1], encoding="utf-8"))["token"])' \
    "$NC_HOME/config/webui.json")"
  env_set NAPCAT_WEBUI_TOKEN "$webui_token"
  say "WebUI token 已回填 .env"
}

do_create() {
  [ -d "$WS" ] || fail "工作区 $WS 不存在，应该由控制台先建好"
  [ -f "$WS/.env" ] || fail "$WS/.env 不存在"
  read_channels

  local sup_port waited unit
  sup_port="$(env_get CLONOTH_PORT '^[0-9]{4,5}$')"
  say "实例 $INSTANCE：接 ${CHANNELS//,/、}，supervisor $sup_port"

  # 已有实例加渠道走的也是这条路：做完的步骤自己跳过，只补上缺的那一套。
  if has_channel qq; then
    create_napcat
  fi

  say "装 systemd 单元"
  plan_units
  [ -d "$UNITS" ] || fail "$UNITS 不存在，先跑 install_provision.sh"
  for unit in "${TEMPLATES[@]}"; do
    [ -f "$UNITS/$unit" ] || fail "$UNITS 里没有 $unit，重跑一遍 install_provision.sh"
    install -m 0644 -o root -g root "$UNITS/$unit" "$UNIT_DIR/"
  done
  systemctl daemon-reload

  say "接入 cloudflared"
  cf_edit add --config "$CF_CONF" --instance "$INSTANCE" --port "$sup_port"

  say "启动服务"
  chown -R "$OWNER:$OWNER" "$WS"
  systemctl enable --now "${STARTED[@]}"

  say "等 supervisor 应答 127.0.0.1:$sup_port/i/$INSTANCE …"
  waited=0
  until curl --noproxy '*' -fsS --max-time 2 "http://127.0.0.1:$sup_port/i/$INSTANCE/v1/health" >/dev/null 2>&1; do
    [ "$waited" -ge 300 ] && fail "服务 300 秒没起来，journalctl -u kazebot@$INSTANCE 看看"
    sleep 3; waited=$((waited + 3))
  done

  [ -s "$WS/data/.admin_token" ] || fail "Supervisor 已应答但没有生成 $WS/data/.admin_token"
  say "Supervisor admin token: $(cat "$WS/data/.admin_token")"
  if has_channel qq; then
    say "QQ：去 /i/$INSTANCE/web/ 扫码登录这个实例要用的号。"
  fi
  if has_channel feishu; then
    # 凭证缺了或飞书不认，适配进程以 78 退出并停住，不会自己再起来。
    if feishu_adapter_stays_up; then
      say "飞书：适配进程已起来，长连接通没通看控制台的「账号与连接」。"
    else
      say "飞书：适配进程没起来，多半是应用凭证还没配。App ID 写进 $WS/.env 的 FEISHU_APP_ID，App Secret 写进 FEISHU_APP_SECRET，再 systemctl restart kazebot-feishu@$INSTANCE"
    fi
  fi
  say "完成。"
  printf 'DONE ok\n' >>"$LOG"
}

# ---------- remove ----------

do_remove() {
  # 纵深防御：supervisor 侧已挡过一次，这里再确认删的不是主实例。
  [ "$WS" != "$REPO" ] || fail "拒绝操作代码目录"
  local stamp; stamp="$(date +%Y%m%d-%H%M%S)"

  # 每一步都能重跑：上次停在半路的话，控制台里那条还在，再点一次删除就接着做，做完的步骤自己跳过。
  # 不看 .env 里声明了什么：它可能已经被改过，装过的单元都停一遍才不留孤儿进程。
  say "停服务"
  local unit
  for unit in "kazebot@$INSTANCE.service" "kazebot-qq@$INSTANCE.service" "kazebot-feishu@$INSTANCE.service" \
    "kazebot-cleanup@$INSTANCE.timer" "napcat-account@$INSTANCE.path"; do
    stop_unit "$unit"
  done

  # 名字是 napcat- 加实例名，永远撞不上序号 0 的 napcat，也撞不上 gitea。
  if docker inspect "napcat-$INSTANCE" >/dev/null 2>&1; then
    say "移除容器 napcat-$INSTANCE"
    docker rm -f "napcat-$INSTANCE" >/dev/null
  fi

  say "摘掉 cloudflared 规则"
  cf_edit remove --config "$CF_CONF" --instance "$INSTANCE"

  # 归档而不是删除：这个脚本里不存在递归删除，被骗着跑一次也丢不了数据。
  if [ -d "$WS" ]; then
    say "工作区归档为 $WS.deleted-$stamp"
    mv "$WS" "$WS.deleted-$stamp"
  else
    say "工作区 $WS 已经不在（上次已归档），跳过"
  fi
  if [ -d "$NC_HOME" ]; then
    mv "$NC_HOME" "$NC_HOME.deleted-$stamp"
  fi

  # 清单最后摘，由完成方摘、不由发起方乐观预摘：前面哪一步失败，控制台里那条都还在，可以再点删除接着做，
  # 也不会出现「清单查无此号、进程却还在跑」的幽灵。
  # 锁的是 supervisor 侧 config_layout.lock_path 给的同一个锁文件，否则两边同时改会丢条目。
  say "从清单摘掉 $INSTANCE"
  flock "$DATA_ROOT/.instances.yaml.lock" "$PY" - "$DATA_ROOT/instances.yaml" "$INSTANCE" <<'PY'
import pathlib, sys, yaml
path, instance = pathlib.Path(sys.argv[1]), sys.argv[2]
try:
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
except FileNotFoundError:
    sys.exit(0)
rows = doc.get("instances") if isinstance(doc, dict) else doc
if rows is None:
    sys.exit(0)
if not isinstance(rows, list):
    sys.exit("实例清单读不懂，没有摘；修好后再点一次删除")
def row_id(row):
    # 和 supervisor.instances 读清单时一样认：先 id，空的退回改造前条目的 uin，两边都去空白。
    return str(row.get("id") or "").strip() or str(row.get("uin") or "").strip()

kept = [r for r in rows if not (isinstance(r, dict) and row_id(r) == instance)]
if len(kept) == len(rows):
    sys.exit(0)
tmp = path.with_name(path.name + ".tmp")
tmp.write_text(yaml.safe_dump({"instances": kept}, allow_unicode=True, sort_keys=False), encoding="utf-8")
tmp.replace(path)
PY
  # flock 可能刚以 root 建出锁文件，不还回去 supervisor 下次就锁不上了。
  chown "$OWNER:$OWNER" "$DATA_ROOT/instances.yaml" "$DATA_ROOT/.instances.yaml.lock" 2>/dev/null || true

  say "完成。数据归档在 $DATA_ROOT 下的 $INSTANCE.deleted-*，确认无误后自行清理。"
  printf 'DONE ok\n' >>"$LOG"
}

# ---------- pin-mac ----------

# 固定 MAC 之前建的容器：按它此刻的 MAC、设备名和镜像原样重建，QQ 看到的还是同一台设备。
# 只由 root 手动跑（provision_instance.sh pin-mac <实例名>）：重建要有人盯着 QQ 登录，控制台不发起。
do_pin_mac() {
  [ -f "$WS/.env" ] || fail "$WS/.env 不存在"
  docker inspect "napcat-$INSTANCE" >/dev/null 2>&1 || fail "没有容器 napcat-$INSTANCE"
  # 停着的容器没有 MAC，读不出 QQ 认的是哪一个。
  [ "$(docker inspect --format '{{.State.Running}}' "napcat-$INSTANCE")" = true ] \
    || fail "容器 napcat-$INSTANCE 没在跑，先 docker start 并确认 QQ 登录正常再固定"

  local mac device_name image restart napcat_port backup
  mac="$(container_mac)"
  [[ "$mac" =~ ^[0-9a-f]{2}(:[0-9a-f]{2}){5}$ ]] \
    || fail "读不出 napcat-$INSTANCE 唯一的那个 MAC（读到「$mac」）；host 网络的容器用宿主网卡，不用固定"
  if [ "$(pinned_mac)" = "$mac" ]; then
    say "napcat-$INSTANCE 的 MAC 已经固定为 $mac"
    printf 'DONE ok\n' >>"$LOG"
    return 0
  fi
  device_name="$(docker inspect --format '{{.Config.Hostname}}' "napcat-$INSTANCE")"
  [[ "$device_name" =~ ^[a-z0-9][a-z0-9-]{0,62}$ ]] || fail "容器的主机名「$device_name」不合形状"
  # 镜像按 ID 取：别名可能已经指到后来构建的版本上了。
  image="$(docker inspect --format '{{.Image}}' "napcat-$INSTANCE")"
  restart="$(docker inspect --format '{{.HostConfig.RestartPolicy.Name}}' "napcat-$INSTANCE")"
  napcat_port="$(napcat_webui_port)"
  backup="napcat-$INSTANCE.unpinned-$(date +%Y%m%d-%H%M%S)"

  say "按现有身份重建 napcat-$INSTANCE：设备名 $device_name / MAC $mac / 镜像 ${image:7:12}"
  # 旧容器先关掉自启再停：留着 always 的话 docker 一重启它就跟新容器抢端口。
  docker update --restart no "napcat-$INSTANCE" >/dev/null
  docker stop "napcat-$INSTANCE" >/dev/null
  docker rename "napcat-$INSTANCE" "$backup"
  if napcat_run "$image" "$device_name" "$mac" "$napcat_port" && napcat_up "$mac" "$napcat_port"; then
    env_set NAPCAT_HOSTNAME "$device_name"
    env_set NAPCAT_MAC_ADDRESS "$mac"
    say "已固定，设备名和 MAC 记进了 .env。旧容器留作 $backup（已停、不自启），确认 QQ 登录正常后 docker rm $backup"
    printf 'DONE ok\n' >>"$LOG"
    return 0
  fi

  say "新容器没起来，换回原来的"
  docker rm -f "napcat-$INSTANCE" >/dev/null 2>&1 || true
  docker rename "$backup" "napcat-$INSTANCE"
  docker update --restart "${restart:-always}" "napcat-$INSTANCE" >/dev/null
  docker start "napcat-$INSTANCE" >/dev/null
  fail "重建失败，已换回原容器（它的 MAC 这次启动又随机换了）；docker logs napcat-$INSTANCE 看看"
}

touch "$LOG"
case "$ACTION" in
  create) do_create ;;
  remove) do_remove ;;
  pin-mac) do_pin_mac ;;
esac
