#!/usr/bin/env bash
# Server burn-in: benchmarks, then CPU, memory, disk and network load at the same time, with
# monitoring. Writes the measurements to results.json / results.txt and a .tar.gz of the run.
#
#   sudo ./burnin.sh -p typical|storage|FILE.conf [options]
#
# Sequence: configuration + health snapshot -> idle power -> benchmarks (CPU, STREAM, fio,
# iperf3) -> burn-in phases from the profile (stress-ng + fio + iperf3 at once, with
# sensors, power, EDAC, SMART and kernel log recorded) -> health snapshot -> results.
#
# What to load
#   -p, --profile NAME|FILE   typical, storage, or a profile file (see profiles/)
#   -d, --disk DIR            a directory on each filesystem to load (repeatable), e.g. the mount
#                             point of each data array. Only qcfio.* files are written, and removed.
#   --ssd DIR                 like -d, for an SSD array that is not recognised as one (see --ssd-hours)
#   -n, --net-pair IFA:IFB    two ports cabled to each other (repeatable). IFB is moved into a
#                             private network namespace for the test and returned afterwards.
#   --net-peer IF:IP          send to iperf3 servers on IP (ports 5201-5204) through IF
#   --list                    show network ports and filesystems on this server, then exit
# How long (a longer phase needs longer --net-hours and --ssd-hours too)
#   --hours NAME=H            length of one phase in hours, fractions allowed (repeatable)
#   --net-hours NAME=H        hours of network load inside one phase (repeatable)
#   --ssd-hours NAME=H        hours of disk load on SSD arrays inside one phase (repeatable)
#   --scale F                 multiply the phase, network and SSD hours by F (e.g. 0.05)
#   --idle-minutes N          idle power measurement (default 10)
#   --bench-seconds N         length of each benchmark (default 120)
#   --quick                   smoke test: 5 min phases, 20 s benchmarks, small files
#   --skip-bench / --skip-burnin
# Other
#   -o, --outdir DIR          run directory, new or empty (default ./qc_burnin_<serial>_<host>_<UTC time>)
#   --attach FILE             copy a file into the run directory
#   --net-subnet A.B          first two octets of the private loopback subnets (default 10.250)
#   --net-force               allow ports that have IP addresses (dangerous on a live network)
#   --keep-files              keep fio test files
#   --report DIR              only rebuild results.json / results.txt for a run directory
#
# Run it detached from your login session, e.g.
#   systemd-run --unit=qc-burnin --collect bash /path/burnin.sh -p storage -d /data -o /root/run
#   journalctl -fu qc-burnin
set -uo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=lib/common.sh
source "$HERE/lib/common.sh"
# shellcheck source=lib/collect.sh
source "$HERE/lib/collect.sh"
# shellcheck source=lib/net.sh
source "$HERE/lib/net.sh"
# shellcheck source=lib/monitor.sh
source "$HERE/lib/monitor.sh"
QC_LOGTAG=burnin

# ---------- defaults (a profile may override any of these) ----------
NET_MTU=9000 NET_PROCS=4 NET_STREAMS=4 NET_CHUNK_SECS=900 NET_BASE_PORT=5201 NET_FORCE=0 NET_SUBNET=10.250
MON_INTERVAL=30 MON_SLOW_INTERVAL=600
BENCH_SECS=120 BENCH_FILE_GB=32
VM_WORKERS=""
FIO_FILL_PCT=80 FIO_WRITE_JOBS=4 FIO_WRITE_BS=1M FIO_MAX_FILE_GB=""
FIO_READ_JOBS=2 FIO_READ_BS=4M FIO_READ_QD=4 FIO_READ_FILE_GB=256
FIO_FILE_GB=16 FIO_VERIFY_JOBS=4 FIO_VERIFY_BS=128k
DEFAULT_DISK_TARGETS=()
IDLE_MINUTES=10
PHASE_KEYS=(HOURS CPU_LOAD VM_PCT FIO_MODE FIO_MBPS SSD_HOURS NET_HOURS NET_GBPS NET_DIR)

PROFILE="" OUT="" ATTACH="" QUICK=0 SKIP_BENCH=0 SKIP_BURNIN=0 KEEP=0 SCALE=""
IDLE_OVERRIDE="" BENCH_OVERRIDE=""
DISK_ARGS=() NET_PAIR_ARGS=() NET_PEER_ARGS=() PHASE_HOURS=() PHASE_NET_HOURS=() PHASE_SSD_HOURS=()
declare -A IS_SSD=()
ORIG_ARGS="$0 $*"

usage() { sed -n '2,39p' "$0"; exit "${1:-0}"; }

# Help the operator pick -d and -n arguments.
list_targets() {
    local p ifc spd lnk ips drv bus numa line
    echo "Network ports (physical):"
    printf '  %-16s %-9s %-5s %-8s %-13s %-5s %s\n' PORT MAX_SPEED LINK DRIVER PCI NUMA "IP ADDRESSES (ports with an address are refused)"
    for p in /sys/class/net/*; do
        [[ -e $p/device ]] || continue
        ifc=${p##*/}
        spd=$(ethtool "$ifc" 2>/dev/null | sed -n '/Supported link modes/,/Supported pause/p' | grep -o '[0-9]*base' | tr -d a-z | sort -n | tail -1)
        lnk=$(cat "$p/carrier" 2>/dev/null || echo ?); [[ $lnk == 1 ]] && lnk=up || lnk=down
        drv=$(basename "$(readlink -f "$p/device/driver")" 2>/dev/null)
        bus=$(basename "$(readlink -f "$p/device")")
        numa=$(cat "$p/device/numa_node" 2>/dev/null)
        ips=$(ip -o addr show dev "$ifc" scope global 2>/dev/null | awk '{printf "%s ", $4}')
        printf '  %-16s %-9s %-5s %-8s %-13s %-5s %s\n' "$ifc" "${spd:+$((spd / 1000))G}" "$lnk" "$drv" "$bus" "$numa" "${ips:--}"
    done
    echo "  Ports of the same card normally share a PCI address except for the last digit; cable two of them"
    echo "  together and pass -n PORT_A:PORT_B."
    echo
    echo "Filesystems (pass a directory on each data array with -d, or --ssd if KIND is wrong for an SSD array):"
    df -hT -x tmpfs -x devtmpfs -x overlay -x squashfs -x efivarfs 2>/dev/null | while read -r line; do
        if [[ $line == Filesystem* ]]; then printf '  KIND  %s\n' "$line"
        else printf '  %-5s %s\n' "$(disk_kind "/${line#*% /}")" "$line"; fi
    done
}

while (($#)); do
    case $1 in
        -p|--profile) PROFILE=$2; shift 2 ;;
        -d|--disk) DISK_ARGS+=("$2"); shift 2 ;;
        --ssd) DISK_ARGS+=("$2"); IS_SSD[$2]=1; shift 2 ;;
        -n|--net-pair) NET_PAIR_ARGS+=("$2"); shift 2 ;;
        --net-peer) NET_PEER_ARGS+=("$2"); shift 2 ;;
        -o|--outdir) OUT=$2; shift 2 ;;
        --hours|--phase-hours) PHASE_HOURS+=("$2"); shift 2 ;;
        --net-hours) PHASE_NET_HOURS+=("$2"); shift 2 ;;
        --ssd-hours) PHASE_SSD_HOURS+=("$2"); shift 2 ;;
        --scale) SCALE=$2; shift 2 ;;
        --idle-minutes) IDLE_OVERRIDE=$2; shift 2 ;;
        --bench-seconds) BENCH_OVERRIDE=$2; shift 2 ;;
        --quick) QUICK=1; shift ;;
        --skip-bench) SKIP_BENCH=1; shift ;;
        --skip-burnin) SKIP_BURNIN=1; shift ;;
        --attach) ATTACH=$2; shift 2 ;;
        --net-subnet) NET_SUBNET=$2; shift 2 ;;
        --net-force) NET_FORCE=1; shift ;;
        --keep-files) KEEP=1; shift ;;
        --list) list_targets; exit 0 ;;
        --report) exec python3 "$HERE/lib/qc.py" measure "$2" ;;
        -h|--help) usage 0 ;;
        *) echo "unknown option: $1" >&2; usage 1 ;;
    esac
done

[[ $EUID -eq 0 ]] || die "run as root"
[[ -n $PROFILE ]] || usage 1
[[ -r $PROFILE ]] || PROFILE=$HERE/profiles/$PROFILE.conf
[[ -r $PROFILE ]] || die "profile not found: $PROFILE"
# shellcheck source=profiles/typical.conf
source "$PROFILE"
[[ -z $ATTACH || -r $ATTACH ]] || die "cannot read $ATTACH"
[[ $NET_SUBNET =~ ^[0-9]+\.[0-9]+$ ]] || die "--net-subnet wants two octets, e.g. 10.250"

# ---------- phase lengths ----------
is_num() { [[ $1 =~ ^[0-9]*\.?[0-9]+$ ]]; }
for ph in "${PHASE_HOURS[@]}"; do
    [[ $ph == *=* ]] && is_num "${ph#*=}" || die "--hours wants NAME=HOURS, e.g. combined=2"
    [[ " ${PHASES[*]} " == *" ${ph%%=*} "* ]] || die "no phase '${ph%%=*}' in this profile (phases: ${PHASES[*]})"
    printf -v "${ph%%=*}_HOURS" '%s' "${ph#*=}"
done
for ph in "${PHASE_NET_HOURS[@]}"; do
    [[ $ph == *=* ]] && is_num "${ph#*=}" || die "--net-hours wants NAME=HOURS"
    [[ " ${PHASES[*]} " == *" ${ph%%=*} "* ]] || die "no phase '${ph%%=*}' in this profile (phases: ${PHASES[*]})"
    printf -v "${ph%%=*}_NET_HOURS" '%s' "${ph#*=}"
done
for ph in "${PHASE_SSD_HOURS[@]}"; do
    [[ $ph == *=* ]] && is_num "${ph#*=}" || die "--ssd-hours wants NAME=HOURS"
    [[ " ${PHASES[*]} " == *" ${ph%%=*} "* ]] || die "no phase '${ph%%=*}' in this profile (phases: ${PHASES[*]})"
    printf -v "${ph%%=*}_SSD_HOURS" '%s' "${ph#*=}"
done
if [[ -n $SCALE ]]; then
    is_num "$SCALE" || die "--scale wants a number"
    for ph in "${PHASES[@]}"; do
        for k in HOURS NET_HOURS SSD_HOURS; do
            v="${ph}_$k"
            [[ $k == SSD_HOURS && -z ${!v:-} ]] && continue     # empty = the whole phase
            printf -v "$v" '%s' "$(awk -v h="${!v:-0}" -v f="$SCALE" 'BEGIN{printf "%.4g", h*f}')"
        done
    done
fi
[[ -n $IDLE_OVERRIDE ]] && IDLE_MINUTES=$IDLE_OVERRIDE
[[ -n $BENCH_OVERRIDE ]] && BENCH_SECS=$BENCH_OVERRIDE

if ((QUICK)); then
    QUICK_PHASE_SECS=300 IDLE_MINUTES=1 BENCH_SECS=20 BENCH_FILE_GB=1 FIO_MAX_FILE_GB=4
    FIO_READ_FILE_GB=1 FIO_FILE_GB=1 NET_CHUNK_SECS=60 MON_INTERVAL=5 MON_SLOW_INTERVAL=60
fi

# phase variable lookup: pv KEY [DEFAULT] for the current $PHASE
pv() { local v="${PHASE}_$1"; printf '%s' "${!v:-${2:-}}"; }

# ---------- required tools ----------
need=(python3 stress-ng fio)
((${#NET_PAIR_ARGS[@]} + ${#NET_PEER_ARGS[@]})) && need+=(iperf3 ip ethtool)
for t in "${need[@]}"; do have "$t" || die "missing $t (run setup.sh)"; done

# ---------- disk targets ----------
DISK_TARGETS=() DISK_KINDS=()
declare -A DISK_FS=()
((${#DISK_ARGS[@]})) || DISK_ARGS=("${DEFAULT_DISK_TARGETS[@]}")
for dir in "${DISK_ARGS[@]}"; do
    [[ -d $dir && -w $dir ]] || die "disk target $dir is not a writable directory"
    [[ $dir == *[[:space:]:]* ]] && die "disk target $dir: no spaces or colons in the path, please"
    why=$(not_a_disk "$dir") && die "disk target $dir is not on a real disk ($why); mount the array to test and give a directory on it"
    # each target sizes its files from its filesystem's free space, so two on one filesystem would overfill it
    mnt=$(df --output=target "$dir" | tail -1)
    [[ -n ${DISK_FS[$mnt]:-} ]] && die "disk targets $dir and ${DISK_FS[$mnt]} are on the same filesystem ($mnt); give one per filesystem"
    [[ $mnt == / && $PROFILE_NAME == storage ]] && die "disk target $dir is on the root filesystem; the storage profile fills it to ${FIO_FILL_PCT}%"
    DISK_FS[$mnt]=$dir
    DISK_TARGETS+=("$dir")
    if [[ -n ${IS_SSD[$dir]:-} ]]; then DISK_KINDS+=(ssd); else DISK_KINDS+=("$(disk_kind "$dir")"); fi
done
if [[ $PROFILE_NAME == storage && ${#DISK_TARGETS[@]} -eq 0 ]]; then
    die "the storage profile needs -d DIR on each data array (see --list)"
fi

# ---------- run directory ----------
SERIAL=$(system_serial)
RUN=${OUT:-$PWD/qc_burnin_${SERIAL}_$(hostname -s)_$(date -u +%Y%m%dT%H%M%SZ)}
# a used directory would mix old phase/bench files into the results (and its .stop_monitor stops monitoring)
[[ -e $RUN && -n $(ls -A "$RUN" 2>/dev/null) ]] && die "run directory $RUN is not empty; give a new -o directory"
mkdir -p "$RUN"/{bench,phases,monitor,net} || die "cannot create $RUN"
RUN=$(cd "$RUN" && pwd)
QC_LOG=$RUN/burnin.log
START_EPOCH=$(date +%s)
{
    echo "QC_VERSION=$QC_VERSION"
    echo "HOST=$(hostname -s)"
    echo "SERIAL=$SERIAL"
    echo "PROFILE=$PROFILE_NAME"
    echo "START_EPOCH=$START_EPOCH"
    echo "BOOT_ID=$(cat /proc/sys/kernel/random/boot_id)"
    printf 'CMDLINE=%q\n' "$ORIG_ARGS"
    echo "QUICK=$QUICK"
} >"$RUN/run.env"
log "suite $QC_VERSION, profile $PROFILE_NAME, run directory $RUN"
for i in "${!DISK_TARGETS[@]}"; do log "disk target ${DISK_TARGETS[$i]}: ${DISK_KINDS[$i]}"; done

set_phase() { echo "$1" >"$RUN/current_phase"; log "== phase: $1"; }

# ---------- cleanup on exit ----------
MON_PID="" CHILD_PIDS=() STREAM_TMP=""
cleanup_fio_files() {
    ((KEEP)) && return
    local t
    for t in "${DISK_TARGETS[@]}"; do rm -f "$t"/qcfio.* 2>/dev/null; done
}
finish() {
    local rc=$?
    trap - EXIT INT TERM
    if [[ -z ${FINISHED:-} ]]; then
        log "interrupted (rc=$rc), stopping load"
        echo "INTERRUPTED=1" >>"$RUN/run.env"
        for p in "${CHILD_PIDS[@]}"; do kill "$p" 2>/dev/null; done
        # stress-ng and fio fork workers; this box is dedicated to the test
        pkill -x stress-ng 2>/dev/null; pkill -x fio 2>/dev/null; pkill -x iperf3 2>/dev/null
        sleep 2
    fi
    touch "$RUN/.stop_monitor"
    [[ -n $MON_PID ]] && wait "$MON_PID" 2>/dev/null
    net_teardown
    cleanup_fio_files
    [[ -n $STREAM_TMP ]] && rm -rf "$STREAM_TMP"
    if [[ -z ${FINISHED:-} ]]; then
        python3 "$HERE/lib/qc.py" measure "$RUN" >/dev/null 2>&1
        tar czf "$RUN.tar.gz" -C "$(dirname "$RUN")" "$(basename "$RUN")" 2>/dev/null &&
            log "interrupted run archived: $RUN.tar.gz"
    fi
}
trap finish EXIT
trap 'exit 130' INT TERM

# ---------- configuration and health before ----------
set_phase config
# through bash, so it also runs from a USB stick mounted noexec or without execute bits
bash "$HERE/collect_config.sh" -o "$RUN/config" --no-tar >/dev/null 2>&1 || log "WARNING: collect_config.sh returned non-zero"
health_snapshot "$RUN/health_pre"
python3 "$HERE/lib/qc.py" health "$RUN/health_pre"

# ---------- network targets ----------
j=0
for a in "${NET_PAIR_ARGS[@]}"; do
    IFS=: read -r ia ib <<<"$a"
    [[ -n $ia && -n $ib && $ia != "$ib" ]] || die "--net-pair wants IFA:IFB (two different ports)"
    net_pair_up "$j" "$ia" "$ib" "$RUN/net"; j=$((j + 1))
done
for a in "${NET_PEER_ARGS[@]}"; do
    IFS=: read -r ia ip <<<"$a"
    [[ -n $ia && -n $ip ]] || die "--net-peer wants IF:IP"
    net_peer_up "$j" "$ia" "$ip"; j=$((j + 1))
done
printf '%s\n' "${NET_RESOLVED[@]}" >"$RUN/net/targets.txt"

# ---------- record the load settings actually used ----------
{
    for v in PROFILE_NAME IDLE_MINUTES NET_MTU NET_PROCS NET_STREAMS NET_CHUNK_SECS BENCH_SECS \
             FIO_FILL_PCT FIO_WRITE_JOBS FIO_WRITE_BS FIO_READ_JOBS FIO_READ_BS FIO_READ_QD \
             FIO_VERIFY_JOBS FIO_VERIFY_BS SCALE QUICK SKIP_BENCH SKIP_BURNIN; do
        printf '%s=%q\n' "$v" "${!v:-}"
    done
    printf 'PHASES=%q\n' "${PHASES[*]}"
    printf 'DISK_TARGETS=%q\n' "${DISK_TARGETS[*]}"
    printf 'DISK_KINDS=%q\n' "${DISK_KINDS[*]}"
    for PHASE in "${PHASES[@]}"; do
        for k in "${PHASE_KEYS[@]}"; do
            v="${PHASE}_$k"; printf '%s=%q\n' "$v" "${!v:-}"
        done
    done
} >"$RUN/params.env"

# ---------- monitor ----------
( monitor_loop ) &
MON_PID=$!

# ---------- idle ----------
set_phase idle
sleep "$(awk -v m="$IDLE_MINUTES" 'BEGIN{printf "%d", m*60}')"

# ---------- benchmarks ----------
build_stream() { # build_stream DIR
    local src="" l3mb n out=$1/stream mc=()
    for src in "$HERE/tools/stream.c" "$HERE/stream.c"; do [[ -r $src ]] && break; done
    [[ -r $src ]] || { log "STREAM: tools/stream.c not found (setup.sh downloads it), skipping"; return 1; }
    have gcc || { log "STREAM: gcc missing, skipping"; return 1; }
    l3mb=$(python3 -c 'import json,sys; print(int(json.load(open(sys.argv[1]))["facts"].get("l3_mb_total") or 256))' "$RUN/config/config.json" 2>/dev/null || echo 256)
    n=$((l3mb * 1048576 * 4 / 8))
    ((n < 100000000)) && n=100000000
    [[ $(uname -m) == x86_64 ]] && mc=(-mcmodel=medium)   # arrays > 2 GB
    gcc -O3 -march=native -fopenmp "${mc[@]}" -DSTREAM_ARRAY_SIZE=$n -DNTIMES=20 \
        -o "$out" "$src" >"$RUN/bench/stream_build.log" 2>&1 || { log "STREAM: build failed (bench/stream_build.log)"; return 1; }
    echo "$out"
}

bench_fio() { # bench_fio NAME RW BS QD
    local name=$1 rw=$2 bs=$3 qd=$4 i size avail
    for i in "${!DISK_TARGETS[@]}"; do
        # 4 files of BENCH_FILE_GB each, but never more than 20% of the free space in all
        size=$((BENCH_FILE_GB * 1073741824))
        avail=$(df -B1 --output=avail "${DISK_TARGETS[$i]}" | tail -1 | tr -d ' ')
        ((size > avail / 20)) && size=$((avail / 20 / 1048576 * 1048576))
        ((size > 0)) || { log "fio bench: no free space on ${DISK_TARGETS[$i]}, skipping"; continue; }
        # shellcheck disable=SC2016
        fio --name="bench$i" --directory="${DISK_TARGETS[$i]}" --filename_format='qcfio.bench.$jobnum' \
            --ioengine=libaio --direct=1 --rw="$rw" --bs="$bs" --iodepth="$qd" --numjobs=4 \
            --size="$size" --time_based --runtime="$BENCH_SECS" --group_reporting \
            --output-format=json --output="$RUN/bench/fio_${i}_$name.json" >/dev/null 2>&1
    done
}

if ((!SKIP_BENCH)); then
    set_phase bench_cpu
    stress-ng --cpu 0 --cpu-method matrixprod --timeout "${BENCH_SECS}s" --metrics-brief \
        --yaml "$RUN/bench/cpu.yaml" >"$RUN/bench/cpu.txt" 2>&1

    set_phase bench_stream
    # the run directory may be mounted noexec (a USB stick, for example)
    sdir=$(exec_dir "$RUN/bench" "${TMPDIR:-/tmp}" /var/tmp /run /dev/shm) || log "STREAM: no directory allows running programs, skipping"
    if [[ -n $sdir && $sdir != "$RUN/bench" ]]; then
        log "STREAM: $RUN is mounted noexec, building in $sdir"
        sdir=$(mktemp -d "$sdir/qc_stream.XXXXXX") && STREAM_TMP=$sdir
    fi
    if [[ -n $sdir ]] && sb=$(build_stream "$sdir"); then
        cores=$(lscpu -p=core,socket | grep -v '^#' | sort -u | wc -l)
        OMP_NUM_THREADS=$cores OMP_PROC_BIND=spread OMP_PLACES=cores "$sb" >"$RUN/bench/stream_all.txt" 2>&1
        if have numactl; then
            for nd in /sys/devices/system/node/node[0-9]*; do
                n=${nd##*node}
                [[ $(awk '/MemTotal/ {print $4}' "$nd/meminfo") -gt 0 ]] || continue
                nc=$(lscpu -p=core,node | grep -v '^#' | awk -F, -v n="$n" '$2==n {print $1}' | sort -u | wc -l)
                ((nc > 0)) || continue
                OMP_NUM_THREADS=$nc OMP_PROC_BIND=close OMP_PLACES=cores \
                    numactl --cpunodebind="$n" --membind="$n" "$sb" >"$RUN/bench/stream_node$n.txt" 2>&1
            done
        fi
    fi

    if ((${#DISK_TARGETS[@]})); then
        set_phase bench_fio
        bench_fio seqwrite write 1M 32
        bench_fio seqread read 1M 32
        bench_fio randread4k randread 4k 64
        bench_fio randwrite4k randwrite 4k 64
        cleanup_fio_files
    fi

    if ((${#NET_RESOLVED[@]})); then
        set_phase bench_net
        bs=$((BENCH_SECS < 30 ? 30 : BENCH_SECS))
        net_run bench_fwd "$bs" "" fwd "$RUN/bench"
        net_run bench_rev "$bs" "" rev "$RUN/bench"
        net_run bench_bidir "$bs" "" bidir "$RUN/bench"
    fi
fi

# ---------- burn-in phases ----------
gen_fio_job() { # gen_fio_job MODE SECS PHASEDIR MBPS SSD_SECS
    local mode=$1 secs=$2 pd=$3 mbps=$4 ssd_secs=$5 i dir avail per rd rate rt rg
    printf '[global]\nioengine=libaio\ndirect=1\ntime_based=1\nruntime=%s\nlog_avg_msec=10000\nper_job_logs=1\n' "$secs"
    # shellcheck disable=SC2016
    printf 'filename_format=qcfio.$jobname.$jobnum\n\n'
    for i in "${!DISK_TARGETS[@]}"; do
        dir=${DISK_TARGETS[$i]}
        rt=""       # the jobs on an SSD array may stop before the phase ends
        if [[ ${DISK_KINDS[$i]} == ssd ]] && ((ssd_secs < secs)); then
            ((ssd_secs > 0)) || continue
            rt="runtime=$ssd_secs\n"
        fi
        avail=$(df -B1 --output=avail "$dir" | tail -1 | tr -d ' ')
        case $mode in
            seqwrite|mixed)
                # the read files take at most 20% of the free space in all
                rd=0 rg=$FIO_READ_FILE_GB
                ((rg > avail / 5 / FIO_READ_JOBS / 1073741824)) && rg=$((avail / 5 / FIO_READ_JOBS / 1073741824))
                ((rg > 0)) || rg=1
                [[ $mode == mixed ]] && rd=$((rg * 1073741824 * FIO_READ_JOBS))
                per=$(((avail - rd) / 100 * FIO_FILL_PCT / FIO_WRITE_JOBS))
                [[ -n $FIO_MAX_FILE_GB ]] && ((per > FIO_MAX_FILE_GB * 1073741824)) && per=$((FIO_MAX_FILE_GB * 1073741824))
                per=$((per / 1048576 * 1048576))
                ((per > 0)) || { log "ERROR: no free space on $dir"; return 1; }
                printf '[w%s]\ndirectory=%s\nrw=write\nbs=%s\niodepth=32\nnumjobs=%s\nsize=%s\nwrite_bw_log=%s/bw_w%s\n' \
                    "$i" "$dir" "$FIO_WRITE_BS" "$FIO_WRITE_JOBS" "$per" "$pd" "$i"
                printf '%b' "$rt"
                if [[ -n $mbps ]]; then
                    rate=$((mbps * 1000000 / FIO_WRITE_JOBS))
                    printf 'rate=%s\n' "$rate"
                fi
                printf '\n'
                if [[ $mode == mixed ]]; then
                    printf '[r%s]\ndirectory=%s\nrw=randread\nbs=%s\niodepth=%s\nnumjobs=%s\nsize=%sg\nwrite_bw_log=%s/bw_r%s\n%b\n' \
                        "$i" "$dir" "$FIO_READ_BS" "$FIO_READ_QD" "$FIO_READ_JOBS" "$rg" "$pd" "$i" "$rt"
                fi
                ;;
            randrw-verify)
                per=$((FIO_FILE_GB * 1073741824))
                ((per > avail / 2 / FIO_VERIFY_JOBS)) && per=$((avail / 2 / FIO_VERIFY_JOBS / 1048576 * 1048576))
                printf '[v%s]\ndirectory=%s\nrw=randrw\nrwmixread=50\nbs=%s\niodepth=16\nnumjobs=%s\nsize=%s\n' \
                    "$i" "$dir" "$FIO_VERIFY_BS" "$FIO_VERIFY_JOBS" "$per"
                printf 'verify=crc32c\nverify_backlog=4096\nverify_fatal=1\nverify_state_save=0\nwrite_bw_log=%s/bw_v%s\n%b\n' "$pd" "$i" "$rt"
                ;;
            *) log "ERROR: unknown FIO_MODE $mode"; return 1 ;;
        esac
    done
}

run_phase() {
    PHASE=$1
    local pd=$RUN/phases/$1 secs cpu vm fmode nsecs dsecs workers avail spid="" fpid="" npid="" a
    secs=$(awk -v h="$(pv HOURS 0)" 'BEGIN{printf "%d", h*3600}')
    ((QUICK && secs > 0)) && secs=$QUICK_PHASE_SECS
    ((secs > 0)) || { log "phase $1 has 0 hours, skipping"; return; }
    mkdir -p "$pd"
    set_phase "$1"
    cpu=$(pv CPU_LOAD 0) vm=$(pv VM_PCT 0) fmode=$(pv FIO_MODE none)
    nsecs=$(awk -v h="$(pv NET_HOURS 0)" 'BEGIN{printf "%d", h*3600}')
    ((nsecs > secs || (QUICK && nsecs > 0))) && nsecs=$secs
    ((${#NET_RESOLVED[@]})) || nsecs=0
    dsecs=$secs
    [[ -n $(pv SSD_HOURS) ]] && dsecs=$(awk -v h="$(pv SSD_HOURS)" 'BEGIN{printf "%d", h*3600}')
    ((dsecs > secs || (QUICK && dsecs > 0))) && dsecs=$secs
    echo "$(date +%s) $secs" >"$pd/start"
    log "phase $1: ${secs}s, cpu ${cpu}%, memory ${vm}%, disk $fmode $(pv FIO_MBPS) (SSD arrays ${dsecs}s), network ${nsecs}s at $(pv NET_GBPS line-rate) Gb/s $(pv NET_DIR bidir)"

    if ((cpu > 0 || vm > 0)); then
        a=(--timeout "${secs}s" --metrics-brief --log-file "$pd/stress.log" --yaml "$pd/stress.yaml")
        ((cpu > 0)) && a+=(--cpu "$(nproc)" --cpu-load "$cpu" --cpu-method matrixprod)
        if ((vm > 0)); then
            workers=${VM_WORKERS:-$((4 * $(find /sys/devices/system/node -maxdepth 1 -name 'node[0-9]*' | wc -l)))}
            ((workers > 0)) || workers=4
            avail=$(awk '/MemAvailable/ {print int($2/1024)}' /proc/meminfo)
            # stress-ng divides --vm-bytes among the workers
            a+=(--vm "$workers" --vm-bytes "$((avail * vm / 100))m" --vm-keep --verify)
        fi
        nice -n 10 stress-ng "${a[@]}" >"$pd/stress.out" 2>&1 &
        spid=$!; CHILD_PIDS+=("$spid")
    fi
    if [[ $fmode != none && ${#DISK_TARGETS[@]} -gt 0 ]]; then
        if gen_fio_job "$fmode" "$secs" "$pd" "$(pv FIO_MBPS)" "$dsecs" >"$pd/fio.job"; then
            if grep -q '^\[[wv]' "$pd/fio.job"; then
                fio --output-format=json --output="$pd/fio.json" "$pd/fio.job" >"$pd/fio.out" 2>&1 &
                fpid=$!; CHILD_PIDS+=("$fpid")
            else
                log "phase $1: no disk load (0 SSD hours)"
            fi
        else
            echo 1 >"$pd/fio.rc"
        fi
    fi
    if ((nsecs > 0)); then
        ( net_run "$1" "$nsecs" "$(pv NET_GBPS)" "$(pv NET_DIR bidir)" "$pd" ) &
        npid=$!; CHILD_PIDS+=("$npid")
    fi
    [[ -n $spid ]] && { wait "$spid"; echo $? >"$pd/stress.rc"; }
    [[ -n $fpid ]] && { wait "$fpid"; echo $? >"$pd/fio.rc"; }
    [[ -n $npid ]] && wait "$npid"
    date +%s >"$pd/end"
    cleanup_fio_files
}

if ((!SKIP_BURNIN)); then
    for p in "${PHASES[@]}"; do run_phase "$p"; done
fi

# ---------- after ----------
set_phase post
touch "$RUN/.stop_monitor"
wait "$MON_PID" 2>/dev/null; MON_PID=""
net_teardown
health_snapshot "$RUN/health_post"
python3 "$HERE/lib/qc.py" health "$RUN/health_post"
journalctl -k --since "@$START_EPOCH" --no-pager >"$RUN/kernel.log" 2>&1 || dmesg -T >"$RUN/kernel.log" 2>&1
[[ -n $ATTACH ]] && mkdir -p "$RUN/extra" && cp "$ATTACH" "$RUN/extra/"
echo "END_EPOCH=$(date +%s)" >>"$RUN/run.env"
echo "COMPLETE=1" >>"$RUN/run.env"
FINISHED=1

python3 "$HERE/lib/qc.py" measure "$RUN"
tar czf "$RUN.tar.gz" -C "$(dirname "$RUN")" "$(basename "$RUN")" && log "archive: $RUN.tar.gz"
