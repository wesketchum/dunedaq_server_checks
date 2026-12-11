# shellcheck shell=bash
# Shared helpers for the server check scripts.

QC_VERSION="0.1.0"
QC_LOG=${QC_LOG:-/dev/null}
QC_MISSING=()

log() {
    printf '%s [%s] %s\n' "$(date -u +%FT%TZ)" "${QC_LOGTAG:-qc}" "$*" | tee -a "$QC_LOG" >&2
}
die() { log "ERROR: $*"; exit 1; }
have() { command -v "$1" >/dev/null 2>&1; }

# cap FILE CMD [ARGS...]: run CMD, save stdout+stderr to FILE with a header.
# Never fails; a missing tool is recorded in the file and in QC_MISSING.
cap() {
    local out=$1; shift
    if ! have "$1"; then
        echo "# MISSING TOOL: $1" >"$out"
        [[ " ${QC_MISSING[*]} " == *" $1 "* ]] || QC_MISSING+=("$1")
        return 0
    fi
    {
        echo "# $*"
        echo "# collected $(date -u +%FT%TZ)"
        timeout "${CAP_TIMEOUT:-300}" "$@"
        echo "# exit=$?"
    } >"$out" 2>&1 || true
}

# Broadcom RAID CLI: storcli2 (9600 series) or storcli/storcli64 (9500/9560 series).
find_storcli() {
    local c
    for c in storcli2 storcli64 storcli /opt/MegaRAID/storcli2/storcli2 \
             /opt/MegaRAID/storcli/storcli64 /opt/MegaRAID/perccli/perccli64; do
        if have "$c"; then command -v "$c"; return 0; fi
    done
    return 1
}

# Physical network interfaces (have a backing device), excluding lo/virtual.
phys_ifaces() {
    local p
    for p in /sys/class/net/*; do
        [[ -e $p/device ]] && basename "$p"
    done
}

system_serial() {
    local s
    s=$(dmidecode -s system-serial-number 2>/dev/null | grep -v '^#' | head -1)
    s=${s//[^A-Za-z0-9._-]/_}
    [[ -z $s || $s == _* ]] && s="unknown"
    printf '%s' "$s"
}

# not_a_disk DIR: succeeds, and prints why, if DIR is not on a real disk: held in RAM (tmpfs, zram),
# an overlay or a loop device (as the root of a live system is), or on a network filesystem. QC_ALLOW_VIRTUAL_DISK=1 lets the
# suite be tested in a container or on a loop device.
not_a_disk() {
    local fst src bad
    [[ ${QC_ALLOW_VIRTUAL_DISK:-0} == 1 ]] && return 1
    fst=$(df --output=fstype "$1" | tail -1)
    [[ $fst =~ ^(tmpfs|ramfs|overlay|squashfs|nfs.*|cifs|smb.*|ceph|9p|fuse\..*)$ ]] && { echo "$fst"; return 0; }
    src=$(df --output=source "$1" | tail -1)
    [[ $src == /dev/* ]] || return 1
    # every device underneath, e.g. live-rw (dm) -> loop1
    bad=$(lsblk -s -nro NAME,TYPE "$src" 2>/dev/null | awk '$2 == "loop" || $1 ~ /^z?ram[0-9]/ {print $1; exit}')
    [[ -n $bad ]] && { echo "$fst on $bad"; return 0; }
    return 1
}

# disk_kind DIR: ssd if every disk under its filesystem is non-rotational, otherwise hdd. A RAID virtual
# drive counts as a disk, and is what its controller says it is.
disk_kind() {
    lsblk -s -nro TYPE,ROTA "$(df --output=source "$1" | tail -1)" 2>/dev/null |
        awk '$1 == "disk" {n++; if ($2 == 1) hdd = 1} END {print (n && !hdd) ? "ssd" : "hdd"}'
}

# exec_dir DIR...: the first DIR where programs can be run (not mounted noexec)
exec_dir() {
    local d t
    for d in "$@"; do
        t=$(mktemp "$d/.qc_exec.XXXXXX" 2>/dev/null) || continue
        printf '#!/bin/sh\nexit 0\n' >"$t"; chmod +x "$t" 2>/dev/null
        if "$t" 2>/dev/null; then rm -f "$t"; echo "$d"; return 0; fi
        rm -f "$t"
    done
    return 1
}

load_ipmi_modules() {
    [[ -e /dev/ipmi0 || -e /dev/ipmi/0 ]] && return 0
    modprobe ipmi_devintf 2>/dev/null
    modprobe ipmi_si 2>/dev/null
    return 0
}
