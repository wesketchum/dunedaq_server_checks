#!/usr/bin/env bash
# Install what the QC scripts use on AlmaLinux / RHEL 10 (also works on 9).
# Everything comes from the distribution repositories except:
#   - STREAM source (tools/stream.c), downloaded from the official site if not present
#   - Broadcom storcli2 / storcli64, which must be installed from broadcom.com
# Usage: sudo ./setup.sh [--no-epel]   (EPEL is enabled only if a package is missing)
set -uo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=lib/common.sh
source "$HERE/lib/common.sh"
QC_LOGTAG=setup
[[ $EUID -eq 0 ]] || die "run as root"

# On AlmaLinux 10 all of these are in BaseOS/AppStream; EPEL is only a fallback.
PKGS=(pciutils dmidecode lshw hwloc numactl ethtool iproute iputils nvme-cli smartmontools
      ipmitool lm_sensors sysstat mokutil util-linux kernel-tools fio stress-ng iperf3
      python3 gcc libgomp rasdaemon mdadm tuned tar gzip curl procps-ng)

log "installing packages"
if ! dnf -y install "${PKGS[@]}" >/dev/null 2>&1; then
    if [[ ${1:-} != --no-epel ]] && ! rpm -q epel-release >/dev/null 2>&1; then
        log "some packages missing from the base repos, enabling EPEL"
        dnf -y install epel-release >/dev/null 2>&1 || log "EPEL not available"
    fi
    for p in "${PKGS[@]}"; do
        rpm -q "$p" >/dev/null 2>&1 || dnf -y install "$p" >/dev/null 2>&1 || log "WARNING: could not install $p"
    done
fi
systemctl enable --now rasdaemon >/dev/null 2>&1 || true
load_ipmi_modules

mkdir -p "$HERE/tools"
if [[ ! -s $HERE/tools/stream.c ]]; then
    log "downloading STREAM (https://www.cs.virginia.edu/stream/)"
    curl -fsSL -o "$HERE/tools/stream.c" https://www.cs.virginia.edu/stream/FTP/Code/stream.c ||
        { rm -f "$HERE/tools/stream.c"; log "WARNING: STREAM download failed; copy stream.c into tools/ by hand"; }
fi

log "check:"
for t in lspci dmidecode lshw lstopo-no-graphics numactl ethtool nvme smartctl ipmitool sensors iostat \
         mokutil fio stress-ng iperf3 python3 gcc; do
    printf '  %-20s %s\n' "$t" "$(command -v "$t" || echo MISSING)"
done
printf '  %-20s %s\n' storcli "$(find_storcli || echo 'MISSING - install storcli2 (9600 series) or storcli64 (9500/9560) from broadcom.com')"
printf '  %-20s %s\n' stream.c "$([[ -s $HERE/tools/stream.c ]] && echo ok || echo MISSING)"
printf '  %-20s %s\n' /dev/ipmi0 "$([[ -e /dev/ipmi0 || -e /dev/ipmi/0 ]] && echo ok || echo 'MISSING - no in-band BMC access, power will not be logged')"
