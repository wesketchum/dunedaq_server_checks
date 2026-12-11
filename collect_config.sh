#!/usr/bin/env bash
# Record the hardware, firmware and OS configuration of a server, with:
# lscpu, lsmem, dmidecode, lshw, lspci -vvv, ethtool, hwloc, nvme, numactl,
# storcli, smartctl, ipmitool. Read-only; loads the IPMI kernel modules if needed.
# Writes OUTDIR/config.json and summary.txt (the same information as tables, as printed by
# show_config.py), plus the raw tool output, and OUTDIR.tar.gz.
#
# Usage: sudo ./collect_config.sh [-o OUTDIR] [--no-tar]
#   -o DIR     output directory (default ./qc_config_<serial>_<host>_<UTC time>)
#   --no-tar   do not create OUTDIR.tar.gz
set -uo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=lib/common.sh
source "$HERE/lib/common.sh"
# shellcheck source=lib/collect.sh
source "$HERE/lib/collect.sh"
QC_LOGTAG=collect_config

OUT="" TAR=1
while (($#)); do
    case $1 in
        -o) OUT=$2; shift 2 ;;
        --no-tar) TAR=0; shift ;;
        -h|--help) sed -n '2,10p' "$0"; exit 0 ;;
        *) die "unknown option $1" ;;
    esac
done
[[ $EUID -eq 0 ]] || die "run as root (dmidecode, smartctl, lspci -vvv and ipmitool need it)"

OUT=${OUT:-$PWD/qc_config_$(system_serial)_$(hostname -s)_$(date -u +%Y%m%dT%H%M%SZ)}
mkdir -p "$OUT" || die "cannot create $OUT"
QC_LOG=$OUT/collect.log
log "suite version $QC_VERSION, writing to $OUT"

collect_all "$OUT"

if have python3; then
    python3 "$HERE/lib/qc.py" config "$OUT" || log "WARNING: config.json generation failed"
else
    log "WARNING: python3 not found, raw files only (no config.json / summary.txt)"
fi
[[ ${#QC_MISSING[@]} -gt 0 ]] && log "missing tools: ${QC_MISSING[*]} (run setup.sh)"

if ((TAR)); then
    tar czf "$OUT.tar.gz" -C "$(dirname "$OUT")" "$(basename "$OUT")" && log "archive: $OUT.tar.gz"
fi
[[ -r $OUT/summary.txt ]] && cat "$OUT/summary.txt"
log "configuration record: $OUT/config.json (print it again with: $HERE/show_config.py $OUT/config.json)"
