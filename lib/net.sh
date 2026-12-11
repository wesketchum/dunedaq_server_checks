# shellcheck shell=bash
# Network load for the burn-in, with iperf3.
#
# Two kinds of target:
#   pair  IFA:IFB   the two ports are cabled to each other (DAC/AOC). IFB is moved into
#                   a private network namespace so traffic really crosses the cable.
#                   Needs no second host.
#   peer  IF:IP     iperf3 servers already listen on IP, ports NET_BASE_PORT.., reached
#                   through IF, on another host.
# Resolved targets are kept in NET_RESOLVED as
#   label|mode|local_if|local_ip|remote_ip|netns|link_mbps|base_port|numa_node

NET_RESOLVED=()
NET_SERVER_PIDS=()
NET_SETUP_DONE=()   # "ns|ifa|ifb|mtu_a|mtu_b|managed_a|managed_b" for teardown

_if_numa() { local n; n=$(cat "/sys/class/net/$1/device/numa_node" 2>/dev/null); [[ ${n:--1} -ge 0 ]] && echo "$n" || echo -1; }
_numa_prefix() { [[ $1 -ge 0 ]] && have numactl && echo "numactl --cpunodebind=$1"; }
_link_mbps() {
    local s
    s=$("${@:2}" ethtool "$1" 2>/dev/null | awk -F': ' '/Speed:/ {print $2}' | tr -dc '0-9')
    echo "${s:-0}"
}

_net_check_free() {
    local ifc=$1
    # QC_ALLOW_VIRTUAL_NET=1 lets the suite be tested with a veth pair
    [[ -e /sys/class/net/$ifc/device || ( ${QC_ALLOW_VIRTUAL_NET:-0} == 1 && -e /sys/class/net/$ifc ) ]] ||
        die "network interface $ifc not found (or not a physical port)"
    [[ -e /sys/class/net/$ifc/master ]] && die "$ifc is part of a bond/bridge; use the member ports of a free pair"
    if [[ ${NET_FORCE:-0} != 1 ]]; then
        ip -o addr show dev "$ifc" scope global | grep -q inet &&
            die "$ifc has an IP address, so it may be in use. Refusing to reconfigure it (use --net-force to override)"
        ip route show default | grep -qw "dev $ifc" && die "$ifc carries the default route; refusing to use it"
    fi
}

# _nm_managed IF: "yes" or "no" as NetworkManager has it now ("" without NetworkManager)
_nm_managed() {
    have nmcli || return 0
    nmcli -g GENERAL.STATE dev show "$1" 2>/dev/null | grep -q unmanaged && echo no || echo yes
}

_start_servers() { # ns port0 node logprefix
    local ns=$1 port=$2 node=$3 k pre
    pre=$(_numa_prefix "$node")
    for ((k = 0; k < NET_PROCS; k++)); do
        if [[ -n $ns ]]; then
            # shellcheck disable=SC2086
            ip netns exec "$ns" $pre iperf3 -s -p $((port + k)) >"$4_s$k.log" 2>&1 &
        else
            # shellcheck disable=SC2086
            $pre iperf3 -s -p $((port + k)) >"$4_s$k.log" 2>&1 &
        fi
        NET_SERVER_PIDS+=($!)
    done
    sleep 1
}

# net_pair_up INDEX IFA IFB LOGDIR
net_pair_up() {
    local j=$1 a=$2 b=$3 ld=$4 ns="qcnet$1" i la lb node port sn="${NET_SUBNET:-10.250}.$1"
    _net_check_free "$a"; _net_check_free "$b"
    if ip -4 addr show | grep -q "inet $sn\." || ip -4 route show | grep -q "^$sn\."; then
        die "subnet $sn.0/24 is already in use on this host; pick another with --net-subnet"
    fi
    if ip netns list | grep -qw "^$ns"; then
        die "network namespace $ns is left over from an earlier run that was killed. Check that it is ours ('ip -n $ns link'), then 'ip netns del $ns' and wait a few seconds for the port to return"
    fi
    log "net: loopback pair $a <-> $b (namespace $ns, $sn.0/24, MTU $NET_MTU)"
    local ma mb
    ma=$(_nm_managed "$a"); mb=$(_nm_managed "$b")
    if have nmcli; then nmcli dev set "$a" managed no 2>/dev/null; nmcli dev set "$b" managed no 2>/dev/null; fi
    ip netns add "$ns" || die "cannot create netns $ns"
    NET_SETUP_DONE+=("$ns|$a|$b|$(cat "/sys/class/net/$a/mtu")|$(cat "/sys/class/net/$b/mtu")|$ma|$mb")
    ip link set "$b" netns "$ns" || die "cannot move $b into $ns"
    ip addr flush dev "$a"
    ip addr add "$sn.1/24" dev "$a"
    ip link set "$a" mtu "$NET_MTU" up
    ip -n "$ns" link set lo up
    ip -n "$ns" addr add "$sn.2/24" dev "$b"
    ip -n "$ns" link set "$b" mtu "$NET_MTU" up
    for ((i = 0; i < 60; i++)); do
        [[ $(cat "/sys/class/net/$a/carrier" 2>/dev/null) == 1 ]] &&
            [[ $(ip netns exec "$ns" cat "/sys/class/net/$b/carrier" 2>/dev/null) == 1 ]] && break
        sleep 1
    done
    ping -c 3 -W 2 "$sn.2" >/dev/null 2>&1 ||
        die "no traffic between $a and $b. Are they cabled to each other and is the link up?"
    la=$(_link_mbps "$a"); lb=$(_link_mbps "$b" ip netns exec "$ns")
    [[ $la == "$lb" ]] || log "WARNING: link speeds differ: $a $la Mb/s, $b $lb Mb/s"
    node=$(_if_numa "$a"); port=$((NET_BASE_PORT + 10 * j))
    _start_servers "$ns" "$port" "$node" "$ld/iperf3_server_${a}-${b}"
    NET_RESOLVED+=("${a}-${b}|pair|$a|$sn.1|$sn.2|$ns|$la|$port|$node")
    log "net: $a <-> $b up at $la Mb/s, NUMA node $node"
}

# net_peer_up INDEX IF PEER_IP
net_peer_up() {
    local ifc=$2 rip=$3 lip la node
    [[ -e /sys/class/net/$ifc ]] || die "network interface $ifc not found"
    lip=$(ip -4 -o addr show dev "$ifc" scope global | awk '{print $4}' | cut -d/ -f1 | head -1)
    [[ -n $lip ]] || die "$ifc has no IPv4 address; needed for peer mode"
    ping -c 3 -W 2 -I "$ifc" "$rip" >/dev/null 2>&1 || die "peer $rip not reachable through $ifc"
    la=$(_link_mbps "$ifc"); node=$(_if_numa "$ifc")
    NET_RESOLVED+=("${ifc}-${rip}|peer|$ifc|$lip|$rip||$la|$NET_BASE_PORT|$node")
    log "net: $ifc -> peer $rip (expects iperf3 -s on ports $NET_BASE_PORT..$((NET_BASE_PORT + NET_PROCS - 1))), link $la Mb/s"
}

net_teardown() {
    local p e ns a b mtua mtub ma mb ok
    for p in "${NET_SERVER_PIDS[@]}"; do kill "$p" 2>/dev/null; done
    NET_SERVER_PIDS=()
    for e in "${NET_SETUP_DONE[@]}"; do
        IFS='|' read -r ns a b mtua mtub ma mb <<<"$e"
        ip netns pids "$ns" 2>/dev/null | xargs -r kill 2>/dev/null
        sleep 1
        # move the port back explicitly (deleting the namespace would also return a physical port, but later)
        ip -n "$ns" link set "$b" netns 1 2>/dev/null
        ip netns del "$ns" 2>/dev/null
        ip addr flush dev "$a" 2>/dev/null
        ok=0
        for _ in $(seq 1 15); do [[ -e /sys/class/net/$b ]] && { ok=1; break; }; sleep 1; done
        # back to the state before the run: MTU, link down, NetworkManager as it was
        ip link set "$a" mtu "${mtua:-1500}" down 2>/dev/null
        ((ok)) && ip link set "$b" mtu "${mtub:-1500}" down 2>/dev/null
        if have nmcli; then
            [[ -n $ma ]] && nmcli dev set "$a" managed "$ma" 2>/dev/null
            ((ok)) && [[ -n $mb ]] && nmcli dev set "$b" managed "$mb" 2>/dev/null
        fi
        if ((ok)); then
            log "net: restored $a and $b (MTU $mtua/$mtub, NetworkManager managed ${ma:-n/a}/${mb:-n/a})"
        else
            log "WARNING: $b did not come back from namespace $ns; check 'ip netns list' and 'ip link'"
        fi
    done
    NET_SETUP_DONE=()
}

# net_run TAG SECS GBPS DIRMODE OUTDIR
#   GBPS: per direction per target, empty = unlimited.
#   DIRMODE: bidir | fwd | rev | alternate (fwd and rev in turn, one per chunk; for cards
#   whose two ports share one port's bandwidth).
#   Runs all targets at once, in chunks of NET_CHUNK_SECS, one JSON per client process:
#   OUTDIR/TAG__LABEL__c<chunk>_k<proc>.json
net_run() {
    local tag=$1 secs=$2 gbps=$3 dmode=$4 od=$5 end c=0 t k tgt pids args pre rate
    local label mode lif lip rip ns link port node chunk=$NET_CHUNK_SECS t0 fails=0
    # alternate needs at least one chunk in each direction
    [[ $dmode == alternate ]] && ((secs < 2 * chunk)) && chunk=$((secs / 2))
    end=$((SECONDS + secs))
    while :; do
        t=$((end - SECONDS))
        ((t < 15)) && break
        ((t > chunk)) && t=$chunk
        pids=()
        t0=$SECONDS
        for tgt in "${NET_RESOLVED[@]}"; do
            IFS='|' read -r label mode lif lip rip ns link port node <<<"$tgt"
            pre=$(_numa_prefix "$node")
            for ((k = 0; k < NET_PROCS; k++)); do
                args=(-c "$rip" -p $((port + k)) -B "$lip" -P "$NET_STREAMS" -t "$t" -J -Z)
                case $dmode in
                    bidir) args+=(--bidir) ;;
                    rev) args+=(-R) ;;
                    alternate) ((c % 2)) && args+=(-R) ;;
                esac
                if [[ -n $gbps ]]; then
                    rate=$(awk -v g="$gbps" -v n=$((NET_PROCS * NET_STREAMS)) 'BEGIN{printf "%dM", g*1000/n}')
                    args+=(-b "$rate")
                fi
                # shellcheck disable=SC2086
                $pre iperf3 "${args[@]}" >"$od/${tag}__${label}__c${c}_k${k}.json" 2>&1 &
                pids+=($!)
            done
        done
        wait "${pids[@]}"
        c=$((c + 1))
        # a client that fails at once (no server, server busy) must not spin through the whole phase
        if ((SECONDS - t0 < t / 2)); then
            fails=$((fails + 1))
            if ((fails >= 3)); then
                log "net: $tag: iperf3 failed 3 chunks in a row (see $od/${tag}__*.json), stopping network load"
                break
            fi
            sleep $((t / 2))
        else
            fails=0
        fi
    done
}
