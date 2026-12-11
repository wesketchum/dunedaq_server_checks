# shellcheck shell=bash
# Raw evidence collection, shared by collect_config.sh and burnin.sh.
# Requires lib/common.sh. Everything is best-effort: missing tools are recorded, not fatal.

collect_system() {
    local d=$1/system t
    mkdir -p "$d"
    cap "$d/dmidecode.txt" dmidecode
    for t in bios system baseboard chassis processor memory 39; do
        cap "$d/dmidecode_t_$t.txt" dmidecode -t "$t"
    done
    cap "$d/lshw.txt" lshw
    have lshw && lshw -json >"$d/lshw.json" 2>/dev/null
    cap "$d/os-release.txt" cat /etc/os-release
    cap "$d/uname.txt" uname -a
    cap "$d/hostname.txt" hostname -f
    cap "$d/cmdline.txt" cat /proc/cmdline
    cap "$d/secureboot.txt" mokutil --sb-state
    cap "$d/tpm.txt" bash -c 'for f in /sys/class/tpm/tpm*/tpm_version_major; do [ -e "$f" ] && echo "$f: $(cat "$f")"; done; true'
    cap "$d/tuned.txt" tuned-adm active
    cap "$d/cpupower.txt" cpupower frequency-info
    # boot=live (Debian), boot=casper (Ubuntu), rd.live.image / root=live: (Fedora, RHEL family), archiso;
    # "marker" lines are only printed on a live system
    cap "$d/live.txt" bash -c 'grep -oE "(^| )(boot=(live|casper)|rd\.live\.image|root=live:[^ ]*|archiso[a-z]*=[^ ]*)" /proc/cmdline | sed "s/^ */marker cmdline /"
        for p in /run/live/medium /run/initramfs/live /run/archiso /cdrom/casper; do [ -d "$p" ] && echo "marker directory $p"; done
        echo "root $(findmnt -nro FSTYPE,SOURCE /)"'
    # package versions from whichever package manager this system has
    have rpm && cap "$d/rpm_kernel_firmware.txt" rpm -qa 'kernel*' '*firmware*'
    have dpkg-query && cap "$d/dpkg_kernel_firmware.txt" dpkg-query -W 'linux-image*' 'linux-modules*' '*firmware*'
    cap "$d/fwupd.txt" fwupdmgr get-devices --no-unreported-check --no-metadata-check
    cap "$d/uptime.txt" uptime
}

collect_cpu_mem() {
    local d=$1/cpu_mem
    mkdir -p "$d"
    cap "$d/lscpu.txt" lscpu
    cap "$d/lscpu_e.txt" lscpu -e
    cap "$d/lscpu_caches.txt" lscpu -C
    cap "$d/lsmem.txt" lsmem
    cap "$d/numactl_H.txt" numactl --hardware
    cap "$d/lstopo.txt" lstopo-no-graphics --no-io
    cap "$d/lstopo_io.txt" lstopo-no-graphics
    cap "$d/meminfo.txt" cat /proc/meminfo
    cap "$d/ras_layout.txt" ras-mc-ctl --layout
    cap "$d/cpu_vulnerabilities.txt" grep -r . /sys/devices/system/cpu/vulnerabilities/
}

collect_pci() {
    local d=$1/pci
    mkdir -p "$d"
    cap "$d/lspci_nn.txt" lspci -nn
    cap "$d/lspci_tv.txt" lspci -tv
    cap "$d/lspci_vvv.txt" lspci -vvv
    # ADDR|PARENT|max_link_speed|max_link_width: the parent is the upstream port, whose capability limits the link
    cap "$d/sysfs_links.txt" bash -c 'for p in /sys/bus/pci/devices/*; do
        [ -r "$p/max_link_speed" ] || continue
        par=$(basename "$(dirname "$(readlink -f "$p")")")
        echo "${p##*/}|$par|$(cat "$p/max_link_speed" 2>/dev/null)|$(cat "$p/max_link_width" 2>/dev/null)"
    done; true'
}

collect_net() {
    local d=$1/net ifc
    mkdir -p "$d"
    cap "$d/ip_link.txt" ip -d link show
    cap "$d/ip_addr.txt" ip addr show
    cap "$d/ip_route.txt" ip route show
    ip -j -d addr show >"$d/ip_addr.json" 2>/dev/null
    cap "$d/devlink_info.txt" devlink dev info
    for ifc in $(phys_ifaces); do
        cap "$d/ethtool_$ifc.txt" ethtool "$ifc"
        cap "$d/ethtool_i_$ifc.txt" ethtool -i "$ifc"
        cap "$d/ethtool_m_$ifc.txt" ethtool -m "$ifc"
        cap "$d/ethtool_k_$ifc.txt" ethtool -k "$ifc"
        cap "$d/ethtool_g_$ifc.txt" ethtool -g "$ifc"
        cap "$d/ethtool_l_$ifc.txt" ethtool -l "$ifc"
        cap "$d/ethtool_fec_$ifc.txt" ethtool --show-fec "$ifc"
        cat "/sys/class/net/$ifc/device/numa_node" >"$d/numa_$ifc.txt" 2>/dev/null
    done
}

collect_storage() {
    local d=$1/storage sc c
    mkdir -p "$d"
    cap "$d/lsblk.txt" lsblk -o NAME,TYPE,SIZE,MODEL,SERIAL,REV,ROTA,TRAN,MOUNTPOINTS
    have lsblk && lsblk -J -b -o NAME,KNAME,TYPE,SIZE,MODEL,SERIAL,REV,ROTA,TRAN,VENDOR,MOUNTPOINTS >"$d/lsblk.json" 2>/dev/null
    cap "$d/mdstat.txt" cat /proc/mdstat
    cap "$d/mdadm_detail.txt" mdadm --detail --scan --verbose
    cap "$d/df.txt" df -hT
    cap "$d/findmnt.txt" findmnt -l
    have findmnt && findmnt -J -b -l -o TARGET,SOURCE,FSTYPE,SIZE,USED >"$d/findmnt.json" 2>/dev/null
    cap "$d/nvme_list.txt" nvme list
    have nvme && nvme list -o json >"$d/nvme_list.json" 2>/dev/null
    for c in /dev/nvme[0-9]*; do
        [[ $c =~ ^/dev/nvme[0-9]+$ ]] || continue
        cap "$d/nvme_id_ctrl_${c##*/}.txt" nvme id-ctrl -H "$c"
    done
    if sc=$(find_storcli); then
        echo "$sc" >"$d/storcli_binary.txt"
        cap "$d/storcli_call_show_all.txt" "$sc" /call show all
        cap "$d/storcli_vall_show_all.txt" "$sc" /call/vall show all J
        cap "$d/storcli_cv_show_all.txt" "$sc" /call/cv show all
        cap "$d/storcli_bbu_show_all.txt" "$sc" /call/bbu show all
    else
        echo "# MISSING TOOL: storcli2/storcli64 (Broadcom RAID CLI, install from broadcom.com)" >"$d/storcli_binary.txt"
    fi
}

collect_bmc() {
    local d=$1/bmc
    mkdir -p "$d"
    load_ipmi_modules
    cap "$d/mc_info.txt" ipmitool mc info
    cap "$d/fru.txt" ipmitool fru print
    cap "$d/lan_print.txt" ipmitool lan print 1
    cap "$d/sdr_elist.txt" ipmitool sdr elist
    cap "$d/dcmi_power.txt" ipmitool dcmi power reading
    cap "$d/sensors.txt" sensors
}

# Health counters that a burn-in compares before and after.
health_snapshot() {
    local d=$1 line dev typ name ifc sc c
    mkdir -p "$d/smart" "$d/nvme" "$d/net"
    date -u +%s >"$d/epoch.txt"
    cat /proc/sys/kernel/random/boot_id >"$d/boot_id.txt" 2>/dev/null
    if have smartctl; then
        smartctl --scan-open >"$d/smart_scan.txt" 2>&1
        while read -r dev _ typ _; do
            [[ $dev == /dev/* ]] || continue
            name="${dev#/dev/}_${typ}"
            name=${name//[^A-Za-z0-9._-]/_}
            cap "$d/smart/$name.txt" smartctl -x -d "$typ" "$dev"
        done < <(grep -v '^#' "$d/smart_scan.txt")
    else
        QC_MISSING+=(smartctl)
    fi
    for c in /dev/nvme[0-9]*; do
        [[ $c =~ ^/dev/nvme[0-9]+$ ]] || continue
        cap "$d/nvme/smart_log_${c##*/}.txt" nvme smart-log "$c"
        cap "$d/nvme/error_log_${c##*/}.txt" nvme error-log "$c"
    done
    cap "$d/edac.txt" bash -c 'grep -H . /sys/devices/system/edac/mc/mc*/{ce_count,ue_count,ce_noinfo_count,ue_noinfo_count} 2>/dev/null; true'
    cap "$d/ras_errors.txt" ras-mc-ctl --errors
    load_ipmi_modules
    cap "$d/sel_info.txt" ipmitool sel info
    cap "$d/sel_elist.txt" ipmitool sel elist
    for ifc in $(phys_ifaces); do
        cap "$d/net/ethtool_S_$ifc.txt" ethtool -S "$ifc"
    done
    if sc=$(find_storcli); then
        cap "$d/storcli_drives.txt" "$sc" /call/eall/sall show all
        cap "$d/storcli_events.txt" "$sc" /call show events type=sincereboot
    fi
}

collect_all() {
    local out=$1
    log "collecting system / BIOS / OS"; collect_system "$out"
    log "collecting CPU / memory / NUMA"; collect_cpu_mem "$out"
    log "collecting PCIe"; collect_pci "$out"
    log "collecting network"; collect_net "$out"
    log "collecting storage / RAID"; collect_storage "$out"
    log "collecting BMC"; collect_bmc "$out"
    log "collecting health counters (SMART, NVMe, EDAC, SEL, NIC)"; health_snapshot "$out/health"
    printf '%s\n' "${QC_MISSING[@]}" >"$out/missing_tools.txt"
}
