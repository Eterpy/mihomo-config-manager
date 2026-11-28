#!/bin/sh
# Run on the Linux Docker host, from a terminal. Only this Compose project is stopped.
set -eu
cd "$(dirname "$0")/.."
umask 077
project_dir=$(pwd -P)
# docker --mount splits on commas; a comma could add options such as dropping readonly.
case "$project_dir" in *,*) echo '项目路径不能包含逗号。' >&2; exit 1;; esac
journal() { printf '%s\n' "$journal_prefix$1" > .restore-state.tmp; sync; mv .restore-state.tmp .restore-state; sync; }
action=${1:-}
archive=${2:-}
case "$action" in verify|restore|resume) ;; *) echo '用法：sudo sh scripts/backup.sh verify|restore /绝对路径/文件.mcmbackup；中断后使用 resume' >&2; exit 1;; esac
[ "$(id -u)" -eq 0 ] || { echo '请用 sudo 执行。' >&2; exit 1; }
for path in .restore-controller.lock .restore-state.tmp .restore-work .restore-work/expected-proof .restore-state data data.before-restore published state state/token-witness.json; do
    [ ! -L "$path" ] || { echo '拒绝符号链接恢复路径。' >&2; exit 1; }
done
exec 8>.restore-controller.lock
flock -n 8 || { echo "已有恢复或校验命令运行。" >&2; exit 1; }
[ -t 0 ] || { echo '需要交互终端。' >&2; exit 1; }
[ ! -L .restore-work ] && [ ! -L .restore-state ] && [ ! -L data ] || exit 1
image=yaml-config-manager-admin:0.5.0
work="$project_dir/.restore-work"
journal_prefix=v3:
old_dir=
owns_work=false
worker_id=
services_ready=false
completed=false
cleanup() {
    result=$?
    trap - EXIT
    trap '' HUP INT QUIT PIPE TERM
    if [ "$completed" = false ] && [ "$result" -eq 0 ]; then result=1; fi
    if [ -n "$worker_id" ] && ! docker rm -f "$worker_id" >/dev/null; then
        echo "未能停止恢复容器 $worker_id。请先移除该容器，再手动清理 .restore-work（可能含明文）。" >&2
        exit 1
    fi
    if [ "$services_ready" = true ] && [ "$result" -ne 0 ]; then
        echo '恢复服务已启动，请检查恢复记录和暂存目录的清理状态。' >&2
    elif [ "$owns_work" = true ] && [ -d "$work" ] && [ ! -e .restore-state ]; then
        if ! rm -rf "$work" && ! rm -rf "$work"; then
            echo '请手动清理 .restore-work，其中可能含已解密的数据。' >&2
            result=1
        elif [ "$result" -ne 0 ]; then
            echo '准备未完成，已清理解密暂存，现有数据未改动。' >&2
        fi
        rm -f .restore-state.tmp || result=1
    elif [ "$result" -ne 0 ] && [ -e .restore-state ]; then
        echo '恢复已中断；请检查状态后运行 sudo sh scripts/backup.sh resume。' >&2
    fi
    exit "$result"
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 131' QUIT
trap 'exit 141' PIPE
trap 'exit 143' TERM
if [ "$action" = resume ] && [ ! -f .restore-state ]; then
    echo '没有可续作的恢复记录。若仅有 .restore-work，请核实后移走确认前的暂存数据。' >&2
    exit 1
fi
validate_settings() {
    # Read the real Compose environment with the admin image. Only called while
    # ./data is still in place, before this run stops services or moves data.
    if ! docker compose run --rm --no-deps --pull never -T --entrypoint python admin -c 'from app.settings import Settings; Settings.from_env()'; then
        echo '部署配置或管理镜像无效，请核对 .env 和镜像；本次检查尚未停服。' >&2
        exit 1
    fi
}
if [ "$action" != verify ]; then
    [ -f .env ] || { echo '缺少部署文件 .env。' >&2; exit 1; }
    docker compose config --quiet
    sh scripts/check-compose-project.sh
    docker image inspect "$image" >/dev/null || { echo '缺少本地管理镜像，请先运行 docker compose build admin。' >&2; exit 1; }
    # Without ./data no service can be running, so there is no downtime to avoid.
    if [ "$action" = restore ] && [ -d data ]; then validate_settings; fi
fi
if [ "$action" != resume ]; then
    max_mib=1024
    if [ -n "${BACKUP_MAX_MIB:-}" ]; then
        max_mib=$BACKUP_MAX_MIB
    elif [ -f .env ]; then
        # Parse a numeric literal only. Never source the deployment environment.
        max_mib=$(awk '
            BEGIN { limit = 1024 }
            /^[[:blank:]]*(export[[:blank:]]+)?BACKUP_MAX_MIB[[:blank:]]*=/ {
                sub(/^[^=]*=[[:blank:]]*/, "")
                sub(/\r$/, "")
                if ($0 ~ /^("[0-9]+"|\047[0-9]+\047)[[:blank:]]*(#.*)?$/ ||
                    $0 ~ /^[0-9]+([[:blank:]]+#.*)?[[:blank:]]*$/) {
                    match($0, /[0-9]+/)
                    limit = substr($0, RSTART, RLENGTH)
                } else {
                    limit = "invalid"
                }
            }
            END { print limit }
        ' .env)
    fi
    case "$max_mib" in *[!0-9]*) echo 'BACKUP_MAX_MIB 必须是 1–102400 的整数。' >&2; exit 1;; esac
    if ! [ "$max_mib" -ge 1 ] 2>/dev/null || ! [ "$max_mib" -le 102400 ] 2>/dev/null; then
        echo 'BACKUP_MAX_MIB 必须是 1–102400 的整数。' >&2; exit 1
    fi
    [ ! -e .restore-state ] && [ ! -e "$work" ] || { echo '存在恢复记录，请先检查并使用 resume；不要覆盖暂存数据。' >&2; exit 1; }
    case "$archive" in /*) ;; *) echo '归档必须使用绝对路径。' >&2; exit 1;; esac
    case "$archive" in *,*) echo '归档路径不能包含逗号。' >&2; exit 1;; esac
    [ -f "$archive" ] && [ ! -L "$archive" ] || exit 1
    old_dir=data.before-restore-$(date -u +%Y%m%dT%H%M%SZ)
    if [ "$action" = restore ] && { [ -e "$old_dir" ] || [ -L "$old_dir" ]; }; then
        echo '本次旧数据目录已存在，请稍后重试。' >&2; exit 1
    fi
    if [ "$action" = verify ]; then
        docker image inspect "$image" >/dev/null || { echo '缺少本地管理镜像，请先运行 docker compose build admin。' >&2; exit 1; }
    fi
    mkdir -m 700 "$work"
    owns_work=true
    # Never change the original archive's owner or permissions.
    cp "$archive" "$work/archive.mcmbackup"
    chmod 600 "$work/archive.mcmbackup"
    chown 10001:10001 "$work/archive.mcmbackup" "$work"
    command=verify
    [ "$action" != restore ] || command=prepare
    worker_id=$(docker create -it --network none --read-only --user 10001:10001 --cap-drop ALL --security-opt no-new-privileges --memory 512m --pids-limit 32 --tmpfs /tmp:rw,noexec,nosuid,size=32m --mount "type=bind,src=$work/archive.mcmbackup,dst=/archive,readonly" --mount "type=bind,src=$work,dst=/work" "$image" python -m app.backup_cli "$command" /archive /work/data --max-mib "$max_mib")
    # Capture the daemon-issued ID before attachment so cleanup can stop a detached worker.
    [ -n "$worker_id" ] || { echo '无法确定恢复容器 ID。' >&2; exit 1; }
    docker start -ai "$worker_id"
    [ "$(docker inspect --format '{{.State.Status}}:{{.State.ExitCode}}' "$worker_id")" = exited:0 ] ||
        { echo '解密容器未正常完成。' >&2; exit 1; }
    docker rm "$worker_id" >/dev/null
    worker_id=
    rm -f "$work/archive.mcmbackup"
    if [ "$action" = verify ]; then completed=true; exit 0; fi
    printf '%s\n' "$old_dir" > "$work/old-dir"
    # Bind the journal to this preparation, outside the data directory that
    # will be installed. Never regenerate this reference during resume.
    [ -f "$work/data/.restore-proof" ] && [ ! -L "$work/data/.restore-proof" ] || exit 1
    cp "$work/data/.restore-proof" "$work/expected-proof"
    chmod 600 "$work/expected-proof"
    chown 10001:10001 "$work/expected-proof"
    sync
    echo '恢复将停止本项目两容器并重置全部订阅链接。输入 RESTORE 确认：'
    read -r confirmation
    if [ "$confirmation" != RESTORE ]; then exit 1; fi
    # Journal values are fixed states, never shell-sourced paths.
    journal prepared
    sync
fi
[ -f .restore-state ] || exit 1
state=$(cat .restore-state)
case "$state" in
    v3:*|v2:*)
        journal_prefix=${state%%:*}:
        state=${state#*:}
        [ ! -L "$work/old-dir" ] && [ -f "$work/old-dir" ] || { echo '缺少恢复目录记录。' >&2; exit 1; }
        old_dir=$(cat "$work/old-dir")
        case "$old_dir" in data.before-restore-[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]T[0-9][0-9][0-9][0-9][0-9][0-9]Z) ;; *) echo '恢复目录记录无效。' >&2; exit 1;; esac ;;
    *) journal_prefix=; old_dir=data.before-restore ;;
esac
[ ! -L "$old_dir" ] || { echo '拒绝符号链接恢复目录。' >&2; exit 1; }
if [ "$state" = prepared ] && [ -e data ] && [ -e "$old_dir" ]; then
    echo '旧数据目录已存在，请先核实并妥善移走。' >&2; exit 1
fi
case "$state" in prepared|old_moved|installed|started) ;; *) echo '恢复记录无效，停止。' >&2; exit 1;; esac
# Later states run after services stopped and data moved; admin startup reports
# configuration errors there, and resume can be retried after fixing .env.
if [ "$action" = resume ] && [ "$state" = prepared ] && [ -d data ]; then validate_settings; fi
check_installation() {
    reference="$work/expected-proof"
    if [ "$journal_prefix" = v3: ]; then
        pattern='v3:[0-9a-f]{64}:[0-9a-f]{64}'
        length=132
    else
        pattern='[0-9a-f]{64}'
        length=64
    fi
    [ ! -L "$reference" ] && [ -f "$reference" ] &&
        [ "$(wc -c < "$reference")" -eq "$length" ] && LC_ALL=C grep -Exq "$pattern" "$reference" &&
        [ ! -L "$1" ] && [ ! -L "$1/.restore-proof" ] && [ -f "$1/.restore-proof" ] &&
        cmp -s "$1/.restore-proof" "$reference" || { echo '恢复安装标识不匹配。' >&2; exit 1; }
}
candidate=data
if [ "$state" = prepared ] || { [ "$state" = old_moved ] && [ ! -d data ]; }; then candidate="$work/data"; fi
check_installation "$candidate"
if [ "$action" = restore ]; then sh scripts/check-compose-project.sh; fi
if [ "$state" != started ]; then docker compose down; fi
if [ "$state" = prepared ]; then
    if [ ! -d data ] && [ -d "$old_dir" ] && [ -d "$work/data" ]; then
        journal old_moved; sync; state=old_moved
    fi
fi
if [ "$state" = prepared ]; then
    [ ! -e "$old_dir" ] || { echo '请先妥善移走 data.before-restore，保留它以便人工恢复。' >&2; exit 1; }
    if [ -d data ]; then
        # admin creates the writer lock on first start; data initialized but
        # never opened has none. Create it as admin would, so the move is still
        # locked: noclobber refuses existing paths and links, and chown -h never
        # follows one. Ownership matters if this restore is abandoned.
        for path in data/db data/db/.writer.lock; do
            [ ! -L "$path" ] || { echo '拒绝符号链接恢复路径。' >&2; exit 1; }
        done
        if [ ! -d data/db ]; then mkdir data/db; chown -h 10001:10001 data/db; fi
        if [ ! -e data/db/.writer.lock ]; then
            (set -C; : > data/db/.writer.lock)
            chown -h 10001:10001 data/db/.writer.lock
        fi
        (
          flock -n 9 || { echo '数据仍被其他进程使用。' >&2; exit 1; }
          mv data "$old_dir"
          sync
        ) 9<data/db/.writer.lock
    fi
    journal old_moved
    sync
    state=old_moved
fi
guard_install() {
    publication_mode=,readonly
    if [ "${1:-}" = --clear-publication ]; then publication_mode=; fi
    docker run --rm --network none --read-only --user 10001:10001 --cap-drop ALL --security-opt no-new-privileges --memory 512m --pids-limit 32 --mount "type=bind,src=$project_dir/data,dst=/data,readonly" --mount "type=bind,src=$project_dir/published,dst=/published$publication_mode" --mount "type=bind,src=$project_dir/state,dst=/state" --mount "type=bind,src=$work,dst=/restore-control,readonly" "$image" python -m app.restore_guard "$@" /data /published /state /restore-control/expected-proof
}
if [ "$state" = old_moved ] || [ "$state" = installed ]; then
    for directory in published state; do
        if [ ! -d "$directory" ]; then
            mkdir -m 700 "$directory"
            chown 10001:10001 "$directory"
        fi
    done
    chmod 755 published
    chmod 700 state
fi
if [ "$state" = old_moved ]; then
    if [ ! -d data ]; then mv "$work/data" data; sync; fi
    # Verify the installed database before removing any old public copies.
    guard_install --clear-publication
    journal installed
    sync
fi
if [ "$state" != started ]; then
    if ! guard_install; then
        echo '恢复数据与准备阶段不匹配，禁止启动订阅服务。' >&2
        exit 1
    fi
    sh scripts/init-data.sh
    # From this durable boundary onwards admin may accept writes. Its initial
    # fingerprint must never be reapplied, even if compose up is interrupted.
    journal started
fi
check_installation data
if ! docker compose up -d --wait admin; then
    docker compose stop admin public
    echo '管理端恢复失败，公开服务保持停止。修复后运行 resume。' >&2
    exit 1
fi
if ! docker compose up -d --wait public; then
    docker compose stop public
    echo '公开服务启动失败，数据已安装，管理端修改会保留；修复后运行 resume。' >&2
    exit 1
fi
services_ready=true
rm -f .restore-state
rm -rf "$work"
echo "恢复完成。请在管理页复制新订阅链接；旧数据保留在 ${old_dir}。"
completed=true
