# shellcheck shell=bash
# Background sampling during a burn-in run.
#   monitor/fast.csv        every MON_INTERVAL s: load, memory, CPU MHz, power, EDAC, throttle, all hwmon temps
#   monitor/drive_temps.csv every MON_SLOW_INTERVAL s: per-drive temperature (smartctl / nvme)
#   monitor/nic_temps.csv   every MON_SLOW_INTERVAL s: optics/NIC temperature of the test ports
#   monitor/sdr/*.txt       every MON_SLOW_INTERVAL s: full IPMI sensor list (PSU, fans, temps)
#   monitor/iostat.txt      per-device I/O every 60 s (sysstat)
# The current phase name is read from RUN/current_phase. Stops when RUN/.stop_monitor exists.

_power_method=""
_detect_power() {
    if have ipmitool && timeout 15 ipmitool dcmi power reading 2>/dev/null | grep -q 'Instantaneous power reading'; then
        _power_method=dcmi
    elif have ipmitool && timeout 30 ipmitool sdr elist 2>/dev/null | grep -iE 'pwr|power' | grep -qi watts; then
        _power_method=sdr
    else
        _power_method=none
    fi
}
_power() {
    case $_power_method in
        dcmi) timeout 10 ipmitool dcmi power reading 2>/dev/null | awk '/Instantaneous power reading/ {print $4; exit}' ;;
        sdr) timeout 20 ipmitool sdr elist 2>/dev/null | grep -iE 'pwr|power' | grep -i watts | head -1 | awk -F'|' '{print $5}' | tr -dc '0-9.' ;;
    esac
}

_hwmon_inputs=() _hwmon_cols=""
_hwmon_find() { # sets both; call it directly, not in $(...), or they are lost with the subshell
    local f dir n lbl col
    for f in /sys/class/hwmon/hwmon*/temp*_input; do
        [[ -r $f ]] || continue
        dir=${f%/*}
        n=$(cat "$dir/name" 2>/dev/null || echo hwmon)
        lbl=$(cat "${f%_input}_label" 2>/dev/null || basename "${f%_input}")
        col="T:${n}:${dir##*/}:${lbl}"
        col=${col//[ ,]/_}
        _hwmon_inputs+=("$f")
        _hwmon_cols+=",$col"
    done
}

_cpu_mhz() { # prints avg,min
    local files=(/sys/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_cur_freq)
    if [[ -r ${files[0]} ]]; then
        cat "${files[@]}" 2>/dev/null | awk '{s+=$1; if(min==""||$1<min)min=$1; n++} END{if(n) printf "%.0f,%.0f", s/n/1000, min/1000; else printf ","}'
    else
        awk -F: '/^cpu MHz/ {v=$2+0; s+=v; if(min==""||v<min)min=v; n++} END{if(n) printf "%.0f,%.0f", s/n, min; else printf ","}' /proc/cpuinfo
    fi
}

_edac() {
    local ce=0 ue=0 f
    for f in /sys/devices/system/edac/mc/mc*/ce_count; do [[ -r $f ]] && ce=$((ce + $(cat "$f"))); done
    for f in /sys/devices/system/edac/mc/mc*/ue_count; do [[ -r $f ]] && ue=$((ue + $(cat "$f"))); done
    printf '%s,%s' "$ce" "$ue"
}

_throttle() {
    local files=(/sys/devices/system/cpu/cpu*/thermal_throttle/*_throttle_count)
    [[ -r ${files[0]} ]] || { printf ''; return; }
    cat "${files[@]}" 2>/dev/null | awk '{s+=$1} END{printf "%d", s}'
}

_drive_temps() { # appends epoch,drive,celsius rows
    local now=$1 out=$2 dev typ t c
    if have smartctl && [[ -r $RUN/monitor/smart_scan.txt ]]; then
        while read -r dev _ typ _; do
            [[ $dev == /dev/* ]] || continue
            t=$(timeout 20 smartctl -A -d "$typ" "$dev" 2>/dev/null | awk '
                /^194 |^190 / && !done {print $10+0; done=1}
                /Current Drive Temperature:/ && !done {print $4+0; done=1}
                /^Temperature:/ && !done {print $2+0; done=1}')
            [[ -n $t ]] && echo "$now,${dev}_${typ//,/_},$t" >>"$out"
        done < <(grep -v '^#' "$RUN/monitor/smart_scan.txt")
    fi
    for c in /dev/nvme[0-9]*; do
        [[ $c =~ ^/dev/nvme[0-9]+$ ]] || continue
        # skip if smartctl already covers it
        grep -q "^$c " "$RUN/monitor/smart_scan.txt" 2>/dev/null && continue
        t=$(timeout 10 nvme smart-log "$c" 2>/dev/null | awk -F: '/^temperature/ {print $2+0; exit}')
        [[ -n $t ]] && echo "$now,$c,$t" >>"$out"
    done
}

_nic_temps() {
    local now=$1 out=$2 tgt label mode lif lip rip ns rest t ifc pre
    for tgt in "${NET_RESOLVED[@]}"; do
        IFS='|' read -r label mode lif lip rip ns rest <<<"$tgt"
        for ifc in "$lif" "${label#"$lif"-}"; do
            pre=()
            if [[ $ifc != "$lif" ]]; then
                [[ $mode == pair ]] || continue
                pre=(ip netns exec "$ns")
            fi
            t=$(timeout 10 "${pre[@]}" ethtool -m "$ifc" 2>/dev/null | awk -F: '/Module temperature/ {print $2+0; exit}')
            [[ -n $t ]] && echo "$now,$ifc,$t" >>"$out"
        done
    done
}

monitor_loop() {
    local md=$RUN/monitor now last_slow=0 load mem phase
    mkdir -p "$md/sdr"
    have smartctl && smartctl --scan-open 2>/dev/null | grep -v '^#' >"$md/smart_scan.txt"
    _detect_power
    echo "$_power_method" >"$md/power_method.txt"
    _hwmon_find
    echo "epoch,phase,load1,mem_used_pct,cpu_mhz_avg,cpu_mhz_min,power_w,edac_ce,edac_ue,throttle_count$_hwmon_cols" >"$md/fast.csv"
    echo "epoch,drive,temp_c" >"$md/drive_temps.csv"
    echo "epoch,iface,temp_c" >"$md/nic_temps.csv"
    if have iostat; then
        iostat -dxm -t 60 >"$md/iostat.txt" 2>&1 &
        echo $! >"$md/iostat.pid"
    fi
    while [[ ! -e $RUN/.stop_monitor ]]; do
        now=$(date +%s)
        phase=$(cat "$RUN/current_phase" 2>/dev/null)
        load=$(cut -d' ' -f1 /proc/loadavg)
        mem=$(awk '/MemTotal/ {t=$2} /MemAvailable/ {a=$2} END{printf "%.1f", 100*(t-a)/t}' /proc/meminfo)
        local row="$now,$phase,$load,$mem,$(_cpu_mhz),$(_power),$(_edac),$(_throttle)" f v
        for f in "${_hwmon_inputs[@]}"; do
            v=$(cat "$f" 2>/dev/null)
            row+=",${v:+$((v / 1000))}"
        done
        echo "$row" >>"$md/fast.csv"
        if ((now - last_slow >= MON_SLOW_INTERVAL)); then
            last_slow=$now
            have ipmitool && timeout 60 ipmitool sdr elist >"$md/sdr/sdr_$now.txt" 2>&1
            _drive_temps "$now" "$md/drive_temps.csv"
            _nic_temps "$now" "$md/nic_temps.csv"
        fi
        sleep "$MON_INTERVAL"
    done
    [[ -r $md/iostat.pid ]] && kill "$(cat "$md/iostat.pid")" 2>/dev/null
}
