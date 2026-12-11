#!/usr/bin/env python3
"""Server checks: turn the collected raw output into config.json, health records and burn-in results.

  qc.py config  CONFIG_DIR          config.json + summary.txt from collect_config.sh output (see serverconfig.py)
  qc.py health  SNAP_DIR            health.json from a health snapshot
  qc.py measure RUN_DIR             burn-in measurements: results.json + results.txt

Standard library only (python3 >= 3.9), so it runs on a minimal install.
"""
import csv
import glob
import json
import os
import re
import shlex
import statistics
import sys
import time

# --------------------------------------------------------------------------- helpers


def read(path):
    try:
        with open(path, errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def kv_lines(text, sep=":"):
    d = {}
    for line in text.splitlines():
        if line.startswith("#") or sep not in line:
            continue
        k, v = line.split(sep, 1)
        k = k.strip()
        if k and k not in d:
            d[k] = v.strip()
    return d


def to_int(s, default=None):
    m = re.search(r"-?\d[\d,]*", str(s or ""))
    return int(m.group(0).replace(",", "")) if m else default


def to_float(s, default=None):
    try:
        return float(s)
    except (TypeError, ValueError):
        return default


def size_mib(s):
    """'256 MiB (8 instances)', '32768K', '1.5 GiB' -> MiB."""
    m = re.search(r"([\d.]+)\s*([KMGT]i?B?|[KMGT])?", s or "", re.I)
    if not m:
        return None
    v = float(m.group(1))
    unit = (m.group(2) or "B").upper()[0]
    return v * {"B": 1 / 1048576, "K": 1 / 1024, "M": 1, "G": 1024, "T": 1048576}[unit]


def load_env(path):
    env = {}
    for line in read(path).splitlines():
        if "=" not in line or line.startswith("#"):
            continue
        k, v = line.split("=", 1)
        try:
            parts = shlex.split(v)
        except ValueError:
            parts = [v]
        env[k.strip()] = parts[0] if parts else ""
    return env


def load_json(path):
    text = read(path)
    i = text.find("{")
    if i < 0:
        return None
    try:
        # raw_decode: cap() files carry a '# exit=N' line after the JSON
        return json.JSONDecoder().raw_decode(text[i:])[0]
    except json.JSONDecodeError:
        return None


# --------------------------------------------------------------------------- parsers


def parse_dmidecode(text):
    recs, cur = [], None
    for line in text.splitlines():
        if line.startswith("Handle "):
            m = re.search(r"DMI type (\d+)", line)
            cur = {"_type": int(m.group(1)) if m else -1, "_title": None}
            recs.append(cur)
            continue
        if cur is None:
            continue
        if cur["_title"] is None and line.strip() and not line.startswith("\t"):
            cur["_title"] = line.strip()
        elif line.startswith("\t") and not line.startswith("\t\t") and ":" in line:
            k, v = line.strip().split(":", 1)
            cur.setdefault(k.strip(), v.strip())
    return recs


def parse_lspci_links(text):
    devs, cur = {}, None
    for line in text.splitlines():
        m = re.match(r"^(?:[0-9a-f]{4}:)?([0-9a-f]{2}:[0-9a-f]{2}\.[0-7])\s+([^:]+):\s*(.*)$", line)
        if m:
            cur = {"addr": m.group(1), "class": m.group(2).strip(), "desc": m.group(3).strip()}
            devs[cur["addr"]] = cur
            continue
        if cur is None:
            continue
        m = re.search(r"LnkCap:.*?Speed ([\d.]+)GT/s.*?Width x(\d+)", line)
        if m:
            cur["cap_gts"], cur["cap_width"] = float(m.group(1)), int(m.group(2))
        m = re.search(r"LnkSta:.*?Speed ([\d.]+)GT/s.*?Width x(\d+)", line)
        if m:
            cur["sta_gts"], cur["sta_width"] = float(m.group(1)), int(m.group(2))
    return devs


GEN = {2.5: 1, 5.0: 2, 8.0: 3, 16.0: 4, 32.0: 5, 64.0: 6}
PCIE_INTEREST = re.compile(r"Ethernet|Network|RAID|Non-Volatile|SCSI|SATA|Infiniband|Fibre", re.I)

ATA_IDS = {5: "reallocated", 9: "power_on_hours", 187: "reported_uncorrect", 190: "temperature",
           194: "temperature", 196: "realloc_events", 197: "pending", 198: "offline_uncorrectable",
           199: "crc_errors"}
BAD_COUNTERS = ["reallocated", "pending", "offline_uncorrectable", "crc_errors", "reported_uncorrect",
                "grown_defects", "uncorrected_errors", "media_errors"]


def parse_smart(text):
    d = {}
    ident = [("model", r"^(?:Device Model|Model Number|Product):\s*(.+)$"),
             ("vendor", r"^Vendor:\s*(.+)$"),
             ("serial", r"^Serial [Nn]umber:\s*(.+)$"),
             ("firmware", r"^(?:Firmware Version|Revision):\s*(.+)$"),
             ("capacity", r"^(?:User Capacity|Total NVM Capacity|Namespace 1 Size/Capacity):\s*(.+)$"),
             ("rotation", r"^Rotation Rate:\s*(.+)$"),
             ("transport", r"^Transport protocol:\s*(.+)$")]
    for key, rx in ident:
        m = re.search(rx, text, re.M)
        if m:
            d[key] = m.group(1).strip()
    m = (re.search(r"SMART overall-health self-assessment test result:\s*(\S+)", text)
         or re.search(r"^SMART Health Status:\s*(.+)$", text, re.M))
    # RAID virtual drives (and other devices without SMART) have a serial but no health to judge
    if not d.get("serial") or re.search(r"SMART support is:\s*Unavailable", text) \
            or (not m and re.search(r"^Vendor:\s*(?:LSI|AVAGO|BROADCOM)\b", text, re.M)):
        return None
    d["health"] = m.group(1).strip() if m else "unknown"
    d["health_ok"] = d["health"] in ("PASSED", "OK")
    if re.search(r"^Model Number:", text, re.M) or "NVM Capacity" in text:
        d["kind"] = "nvme"
    elif "Solid State" in d.get("rotation", ""):
        d["kind"] = "ssd"
    elif "rpm" in d.get("rotation", ""):
        d["kind"] = "hdd"
    else:
        d["kind"] = "unknown"
    cap = re.search(r"\[([\d.]+ [KMGT]B)\]", d.get("capacity", ""))
    if cap:
        d["capacity"] = cap.group(1)
    # ATA attribute table
    m = re.search(r"SMART Attributes Data Structure.*?\n(.*?)\n\s*\n", text, re.S)
    if m:
        for line in m.group(1).splitlines():
            t = line.split()
            if len(t) < 7 or not t[0].isdigit():
                continue
            aid = int(t[0])
            if aid not in ATA_IDS:
                continue
            raw = t[9] if t[2].startswith("0x") and len(t) > 9 else (t[7] if len(t) > 7 else None)
            v = to_int(raw)
            if v is not None and ATA_IDS[aid] not in d:
                d[ATA_IDS[aid]] = v
    # SAS
    for key, rx in [("grown_defects", r"Elements in grown defect list:\s*(\d+)"),
                    ("non_medium_errors", r"Non-medium error count:\s*(\d+)"),
                    ("temperature", r"Current Drive Temperature:\s*(\d+)"),
                    ("power_on_hours", r"Accumulated power on time, hours:minutes (\d+)")]:
        m = re.search(rx, text)
        if m and key not in d:
            d[key] = int(m.group(1))
    unc = [to_int(l.split()[-1]) for l in text.splitlines() if re.match(r"^(read|write|verify):\s", l)]
    if unc:
        d["uncorrected_errors"] = sum(x for x in unc if x is not None)
    # NVMe
    for key, rx in [("media_errors", r"Media and Data Integrity Errors:\s*([\d,]+)"),
                    ("percent_used", r"Percentage Used:\s*(\d+)%"),
                    ("temperature", r"^Temperature:\s*(\d+) Celsius"),
                    ("power_on_hours", r"^Power On Hours:\s*([\d,]+)"),
                    ("error_log_entries", r"Error Information Log Entries:\s*([\d,]+)"),
                    ("unsafe_shutdowns", r"Unsafe Shutdowns:\s*([\d,]+)")]:
        m = re.search(rx, text, re.M)
        if m and key not in d:
            d[key] = to_int(m.group(1))
    m = re.search(r"Critical Warning:\s*(0x[0-9a-fA-F]+)", text)
    if m:
        d["critical_warning"] = int(m.group(1), 16)
    return d


def parse_storcli_drives(text):
    drives, cur = {}, None
    for line in text.splitlines():
        m = re.match(r"^Drive (/c\d+/e\d+/s\d+)", line)
        if m:
            cur = drives.setdefault(m.group(1), {})
            continue
        if cur is None:
            continue
        m = re.match(r"^\s*(\d+):(\d+)\s+\d+\s+(\S+)\s+(\S+)", line)
        if m and "state" not in cur:
            # storcli64: State is Onln/Offln/Rbld/UGood/...; storcli2: State is Conf/UConf and
            # the next column, Status, is Online/Offline/Rebuild/Failed/Good/...
            cur["state"] = m.group(4) if m.group(3) in ("Conf", "UConf") else m.group(3)
        m = re.match(r"^(SN|Model Number|Firmware Revision|Media Error Count|Other Error Count|"
                     r"Predictive Failure Count|Drive Temperature|S\.M\.A\.R\.T alert flagged by drive)\s*=\s*(.*)$", line)
        if m:
            cur[m.group(1)] = m.group(2).strip()
    return drives


def parse_storcli_controllers(text):
    ctrls, cur = [], None
    for line in text.splitlines():
        m = re.match(r"^Product Name\s*=\s*(.+)$", line)
        if m:
            cur = {"product": m.group(1).strip()}
            ctrls.append(cur)
            continue
        if cur is None:
            continue
        m = re.match(r"^(Serial Number|FW Package Build|FW Version|BIOS Version|Driver Name|Driver Version)\s*=\s*(.+)$", line)
        if m:
            cur.setdefault(m.group(1), m.group(2).strip())
    return ctrls


# --------------------------------------------------------------------------- health


def health(sdir):
    h = {"epoch": to_int(read(f"{sdir}/epoch.txt")), "boot_id": read(f"{sdir}/boot_id.txt").strip(),
         "drives": {}, "edac": {"ce": 0, "ue": 0}, "edac_found": False, "sel": [], "nic": {}, "storcli": {}}
    for p in sorted(glob.glob(f"{sdir}/smart/*.txt")):
        d = parse_smart(read(p))
        if d:
            d["source"] = os.path.basename(p)[:-4]
            h["drives"][d["serial"]] = d
    for line in read(f"{sdir}/edac.txt").splitlines():
        m = re.match(r"^.*/(ce|ue)_count:(\d+)$", line)
        if m:
            h["edac"][m.group(1)] += int(m.group(2))
            h["edac_found"] = True
    for line in read(f"{sdir}/sel_elist.txt").splitlines():
        if "|" in line and not line.startswith("#"):
            rid = line.split("|", 1)[0].strip()
            h["sel"].append({"id": rid, "text": line.strip()})
    for p in glob.glob(f"{sdir}/net/ethtool_S_*.txt"):
        ifc = os.path.basename(p)[len("ethtool_S_"):-4]
        c = {}
        for line in read(p).splitlines():
            m = re.match(r"^\s+([\w\[\]./-]+):\s*(\d+)$", line)
            if m:
                c[m.group(1)] = int(m.group(2))
        h["nic"][ifc] = c
    h["storcli"] = parse_storcli_drives(read(f"{sdir}/storcli_drives.txt"))
    with open(f"{sdir}/health.json", "w") as f:
        json.dump(h, f, indent=1)
    return h


def load_health(sdir):
    h = load_json(f"{sdir}/health.json")
    return h if h is not None else health(sdir)


# --------------------------------------------------------------------------- tables


def table(rows, headers):
    rows = [[("" if c is None else str(c)) for c in r] for r in rows]
    w = [max(len(h), *(len(r[i]) for r in rows)) if rows else len(h) for i, h in enumerate(headers)]
    line = lambda r: "  " + "  ".join(c.ljust(w[i]) for i, c in enumerate(r)).rstrip()
    return "\n".join([line(headers), line(["-" * x for x in w])] + [line(r) for r in rows]) + "\n"


# --------------------------------------------------------------------------- measure
# Turn a run directory into numbers (results.json / results.txt).


def fio_bw_series(pd, prefix, ddir=None):
    """Sum per-job fio bw logs into per-minute MB/s (decimal). ddir 0 = reads only, 1 = writes only."""
    total = {}
    for p in sorted(glob.glob(f"{pd}/{prefix}_bw.*.log")):
        buckets = {}
        with open(p) as fh:
            for line in fh:
                t = line.split(",")
                if len(t) < 3 or (ddir is not None and t[2].strip() != str(ddir)):
                    continue
                buckets.setdefault(int(t[0]) // 60000, []).append(int(t[1]))
        for b, v in buckets.items():
            total[b] = total.get(b, 0.0) + statistics.mean(v) * 1024 / 1e6
    if not total:
        return []
    lo, hi = min(total), max(total)
    keys = range(lo + 1, hi) if hi - lo > 1 else sorted(total)  # drop partial first/last minute
    return [total.get(k, 0.0) for k in keys]                    # a minute without any I/O counts as 0


def rolling_min(series, n):
    if len(series) < n:
        return min(series) if series else None
    return min(statistics.mean(series[i:i + n]) for i in range(len(series) - n + 1))


def iperf_results(d, tag):
    """{label: [chunk dicts]} for files TAG__LABEL__cC_kK.json (K parallel client processes per chunk)."""
    res = {}
    for p in glob.glob(f"{d}/{tag}__*__c*_k*.json"):
        m = re.match(rf"^{re.escape(tag)}__(.+)__c(\d+)_k(\d+)\.json$", os.path.basename(p))
        if not m:
            continue
        label, c = m.group(1), int(m.group(2))
        j = load_json(p)
        ent = res.setdefault(label, {}).setdefault(c, {"fwd": 0.0, "rev": 0.0, "retr": 0, "secs": 0.0,
                                                       "errors": [], "has_rev": False, "reverse_mode": False})
        if j is None:
            ent["errors"].append(f"{os.path.basename(p)}: no JSON ({read(p)[:120].strip()})")
            continue
        if j.get("error"):
            ent["errors"].append(f"{os.path.basename(p)}: {j['error']}")
        ent["reverse_mode"] = bool(j.get("start", {}).get("test_start", {}).get("reverse"))
        e = j.get("end", {})
        ent["fwd"] += e.get("sum_received", {}).get("bits_per_second", 0) / 1e9
        ent["retr"] += e.get("sum_sent", {}).get("retransmits", 0) or 0
        ent["secs"] = max(ent["secs"], e.get("sum_sent", {}).get("seconds", 0) or 0)
        if "sum_received_bidir_reverse" in e:
            ent["has_rev"] = True
            ent["rev"] += e["sum_received_bidir_reverse"].get("bits_per_second", 0) / 1e9
            ent["retr"] += e.get("sum_sent_bidir_reverse", {}).get("retransmits", 0) or 0
    return {lab: [dict(chunk=c, **v) for c, v in sorted(ch.items())] for lab, ch in res.items()}


def net_summary(chunks):
    """Per-direction rates of a list of chunks. 'a_to_b' = client->server, 'b_to_a' = server->client."""
    ab = [x["fwd"] for x in chunks if not x["reverse_mode"]]
    ba = [x["rev"] for x in chunks if x["has_rev"]] + [x["fwd"] for x in chunks if x["reverse_mode"]]
    r = lambda v: {"mean": round(statistics.mean(v), 2), "min": round(min(v), 2)} if v else None
    return {"chunks": len(chunks), "hours": round(sum(x["secs"] for x in chunks) / 3600, 3),
            "a_to_b_gbps": r(ab), "b_to_a_gbps": r(ba),
            "worst_gbps": round(min(ab + ba), 2) if ab + ba else None,
            "retransmits": sum(x["retr"] for x in chunks),
            "errors": sum((x["errors"] for x in chunks), [])[:10]}


KERNEL_HW = [
    ("machine check / hardware error", r"Machine check|mce: \[Hardware Error\]|\[Hardware Error\]"),
    ("EDAC memory error", r"EDAC.*\b(CE|UE)\b|EDAC.*[Ee]rror"),
    ("lockup / stall", r"soft lockup|hard LOCKUP|self-detected stall|rcu_.*stall"),
    ("hung task", r"blocked for more than \d+ seconds"),
    ("NIC TX hang / watchdog", r"NETDEV WATCHDOG|Tx Unit Hang|tx_timeout|TX timeout"),
    ("disk I/O error", r"I/O error|critical medium error|Medium Error|Buffer I/O error"),
    ("NVMe timeout / reset", r"nvme.*(timeout|resetting controller|controller is down|Removing after probe failure)"),
    ("RAID controller fault / reset", r"megaraid_sas.*(FAULT|[Rr]eset|OCR)|mpi3mr.*([Ff]ault|[Rr]eset)"),
    ("PCIe uncorrected error", r"PCIe Bus Error.*severity=(Uncorrected|Fatal|Uncorrectable)"),
    ("kernel bug / panic", r"Kernel panic|BUG:|general protection fault|Oops:"),
]
KERNEL_OTHER = [
    ("PCIe corrected error", r"PCIe Bus Error.*severity=Correct|AER: (Multiple )?Correct"),
    ("thermal event", r"temperature above threshold|clock throttled|thermal_zone|critical temperature"),
    ("out of memory", r"Out of memory|oom-kill|invoked oom-killer"),
    ("call trace", r"Call Trace"),
]
NIC_BAD = r"err|drop|discard|crc|miss|timeout|fifo|illegal|fault|reset|hang"
PHASE_KEYS = ["HOURS", "CPU_LOAD", "VM_PCT", "FIO_MODE", "FIO_MBPS", "SSD_HOURS", "NET_HOURS", "NET_GBPS", "NET_DIR"]


def temp_kind(name):
    if re.search(r"k10temp|coretemp|zenpower|cpu", name, re.I):
        return "cpu"
    if "nvme" in name:
        return "nvme"
    if "drivetemp" in name:
        return "drive"
    return "other"


def measure_health(rdir):
    if not (os.path.isdir(f"{rdir}/health_pre") and os.path.isdir(f"{rdir}/health_post")):
        return None
    pre, post = load_health(f"{rdir}/health_pre"), load_health(f"{rdir}/health_post")
    H = {"edac": {"ce_delta": post["edac"]["ce"] - pre["edac"]["ce"], "ue_delta": post["edac"]["ue"] - pre["edac"]["ue"],
                  "ce_total": post["edac"]["ce"], "ue_total": post["edac"]["ue"], "found": post.get("edac_found", True)}}
    H["drives_missing"] = ([f"{d.get('model')} {sn}" for sn, d in pre["drives"].items() if sn not in post["drives"]]
                           + [p for p in pre["storcli"] if p not in post["storcli"]])
    old = {e["id"] for e in pre["sel"]}
    H["sel_new"] = [e["text"] for e in post["sel"] if e["id"] not in old]
    H["drives"] = []
    for sn, d in post["drives"].items():
        p = pre["drives"].get(sn, {})
        H["drives"].append({"serial": sn, "model": d.get("model"), "kind": d["kind"], "source": d.get("source"),
                            "health": d["health"], "health_ok": d["health_ok"],
                            "critical_warning": d.get("critical_warning", 0),
                            "temperature": d.get("temperature"), "power_on_hours": d.get("power_on_hours"),
                            "percent_used": d.get("percent_used"),
                            "error_counters": {k: d[k] for k in BAD_COUNTERS if k in d},
                            "error_deltas": {k: d[k] - p.get(k, 0) for k in BAD_COUNTERS if k in d and d[k] != p.get(k, 0)}})
    H["storcli"] = []
    for path, d in post["storcli"].items():
        p = pre["storcli"].get(path, {})
        H["storcli"].append({"drive": path, "state": d.get("state"), "serial": d.get("SN"),
                             "deltas": {k: to_int(d.get(k), 0) - to_int(p.get(k), 0)
                                        for k in ("Media Error Count", "Other Error Count", "Predictive Failure Count")}})
    H["nic_counter_deltas"] = [{"iface": ifc, "counter": k, "delta": v - pre["nic"].get(ifc, {}).get(k, 0)}
                               for ifc, c in post["nic"].items() for k, v in c.items()
                               if re.search(NIC_BAD, k, re.I) and v > pre["nic"].get(ifc, {}).get(k, 0)]
    return H


def measure_monitor(rdir, phases, P):
    try:
        with open(f"{rdir}/monitor/fast.csv") as fh:
            rows = list(csv.DictReader(fh))
    except OSError:
        return None
    if not rows:
        return None
    Mo = {"samples": len(rows), "temps": []}
    for c in [c for c in rows[0] if c.startswith("T:")]:
        v = [to_float(r[c]) for r in rows if to_float(r.get(c)) is not None]
        if v:
            Mo["temps"].append({"sensor": c[2:], "kind": temp_kind(c), "min": min(v), "max": max(v)})
    for fn, key, kind in (("drive_temps.csv", "drive", "drive"), ("nic_temps.csv", "iface", "nic")):
        try:
            with open(f"{rdir}/monitor/{fn}") as fh:
                dt = list(csv.DictReader(fh))
        except OSError:
            dt = []
        per = {}
        for r in dt:
            per.setdefault(r[key], []).append(to_float(r["temp_c"], 0))
        for k, v in sorted(per.items()):
            Mo["temps"].append({"sensor": k, "kind": "nvme" if "nvme" in k else kind, "min": min(v), "max": max(v)})
    thr = [to_int(r.get("throttle_count")) for r in rows if r.get("throttle_count")]
    Mo["throttle_delta"] = (thr[-1] - thr[0]) if thr else None
    Mo["cpu_freq"] = {}
    for ph in phases:
        v = [to_float(r["cpu_mhz_avg"]) for r in rows if r["phase"] == ph and to_float(r.get("cpu_mhz_avg"))]
        if len(v) >= 20:
            n = max(1, len(v) // 10)
            a, b = statistics.mean(v[:n]), statistics.mean(v[-n:])
            Mo["cpu_freq"][ph] = {"first_mhz": round(a), "last_mhz": round(b), "drop_pct": round(100 * (a - b) / a, 1) if a else 0}
    Mo["load"] = {}
    for ph in phases:
        la = [to_float(r.get("load1")) for r in rows if r["phase"] == ph and to_float(r.get("load1")) is not None]
        mu = [to_float(r.get("mem_used_pct")) for r in rows if r["phase"] == ph and to_float(r.get("mem_used_pct")) is not None]
        if la:
            Mo["load"][ph] = {"load1_mean": round(statistics.mean(la), 1),
                              "mem_used_pct_mean": round(statistics.mean(mu), 1) if mu else None}
    pw = [(r["phase"], to_float(r["power_w"])) for r in rows if to_float(r.get("power_w"))]
    Mo["power"] = {"method": read(f"{rdir}/monitor/power_method.txt").strip() or None}
    if pw:
        idle = [v for ph, v in pw if ph == "idle"]
        Mo["power"].update({"idle_median_w": statistics.median(idle) if idle else None, "peak_w": max(v for _, v in pw),
                            "phases": {ph: {"mean_w": round(statistics.mean([x for p, x in pw if p == ph])),
                                            "max_w": max(x for p, x in pw if p == ph)}
                                       for ph in dict.fromkeys(p for p, _ in pw)}})
    return Mo


def measure_bench(rdir, disks, links):
    bd = f"{rdir}/bench"
    if not os.path.isdir(bd):
        return None
    B = {}
    m = re.search(r"bogo-ops-per-second-real-time:\s*([\d.]+)", read(f"{bd}/cpu.yaml"))
    B["cpu_bogo_ops_per_s"] = round(float(m.group(1))) if m else None
    triad = lambda p: to_float((re.search(r"^Triad:\s+([\d.]+)", read(p), re.M) or [None, None])[1])
    t_all = triad(f"{bd}/stream_all.txt")
    nodes = {}
    for p in sorted(glob.glob(f"{bd}/stream_node*.txt")):
        v = triad(p)
        if v:
            nodes[re.search(r"node(\d+)", p).group(1)] = round(v / 1000, 1)
    B["stream_triad_gbs"] = round(t_all / 1000, 1) if t_all else None
    B["stream_triad_node_gbs"] = nodes
    B["fio"] = []
    for i, d in enumerate(disks):
        e = {"target": d}
        for name in ("seqwrite", "seqread", "randread4k", "randwrite4k"):
            j = load_json(f"{bd}/fio_{i}_{name}.json")
            if not j or not j.get("jobs"):
                continue
            io = j["jobs"][0]["write" if "write" in name else "read"]
            if "seq" in name:
                e[f"{name}_mbps"] = round(io["bw_bytes"] / 1e6)
            else:
                e[f"{name}_iops"] = round(io["iops"])
        B["fio"].append(e)
    B["net"] = []
    for tag, mode in (("bench_fwd", "a_to_b"), ("bench_rev", "b_to_a"), ("bench_bidir", "both")):
        for label, chunks in iperf_results(bd, tag).items():
            s = net_summary(chunks)
            B["net"].append({"label": label, "mode": mode, "link_gbps": links.get(label), **s})
    return B


def measure_phases(rdir, phases, P, disks, links):
    out = []
    kinds = dict(zip(disks, P.get("DISK_KINDS", "").split()))
    for ph in phases:
        pd = f"{rdir}/phases/{ph}"
        E = {"name": ph, "settings": {k.lower(): P.get(f"{ph}_{k}", "") for k in PHASE_KEYS}}
        if not os.path.isdir(pd):
            E["ran"] = False
            out.append(E)
            continue
        E["ran"] = True
        st = read(f"{pd}/start").split()
        pend = to_int(read(f"{pd}/end"))
        E["planned_hours"] = round(int(st[1]) / 3600, 3) if len(st) > 1 else None
        E["actual_hours"] = round((pend - int(st[0])) / 3600, 3) if st and pend else None
        rc = read(f"{pd}/stress.rc").strip()
        if rc:
            lines = [] if rc == "0" else [l.strip()[:200] for l in read(f"{pd}/stress.log").splitlines()
                                          if re.search(r"verif|fail", l, re.I) and not re.search(r"failed: 0|passed", l)][:5]
            E["stress"] = {"exit": int(rc), "messages": lines}
        frc = read(f"{pd}/fio.rc").strip()
        if frc:
            fj = load_json(f"{pd}/fio.json")
            F = {"exit": int(frc), "json": fj is not None,
                 "errors": [f"{j['jobname']}: error {j['error']}" for j in (fj or {}).get("jobs", []) if j.get("error")],
                 "targets": []}
            for i, d in enumerate(disks):
                ws = fio_bw_series(pd, f"bw_w{i}", 1) or fio_bw_series(pd, f"bw_v{i}", 1)
                rs = fio_bw_series(pd, f"bw_r{i}", 0) or fio_bw_series(pd, f"bw_v{i}", 0)
                if not ws:
                    continue
                t = {"target": d, "kind": kinds.get(d), "hours": round(len(ws) / 60, 2), "write_mean_mbps": round(statistics.mean(ws)), "write_worst_10min_mbps": round(rolling_min(ws, 10)),
                     "write_worst_1min_mbps": round(min(ws)),
                     "write_hourly_mbps": [round(statistics.mean(ws[h:h + 60])) for h in range(0, len(ws), 60)]}
                if rs:
                    t["read_mean_mbps"] = round(statistics.mean(rs))
                p99 = [j["read"]["clat_ns"].get("percentile", {}).get("99.000000", 0) / 1e6
                       for j in (fj or {}).get("jobs", []) if j["jobname"] == f"r{i}" and j["read"]["io_bytes"]]
                if p99:
                    t["read_p99_ms"] = round(max(p99), 2)
                F["targets"].append(t)
            E["fio"] = F
        E["net"] = [{"label": label, "link_gbps": links.get(label), **net_summary(ch)} for label, ch in iperf_results(pd, ph).items()]
        out.append(E)
    return out


def measure(rdir):
    run = load_env(f"{rdir}/run.env")
    P = load_env(f"{rdir}/params.env")
    import serverconfig as sc
    try:
        cfg = sc.load(f"{rdir}/config/config.json")
    except SystemExit:
        cfg = {"facts": {}}
    phases = P.get("PHASES", "").split()
    disks = [t for t in P.get("DISK_TARGETS", "").split() if t]
    links = {}
    for line in read(f"{rdir}/net/targets.txt").splitlines():
        p = line.split("|")
        if len(p) >= 7:
            links[p[0]] = to_float(p[6], 0) / 1000
    start, end = to_int(run.get("START_EPOCH"), 0), to_int(run.get("END_EPOCH"))
    complete = run.get("COMPLETE") == "1"
    rebooted = False
    if not complete and run.get("HOST") == os.uname().nodename.split(".")[0]:
        nb = read("/proc/sys/kernel/random/boot_id").strip()
        rebooted = bool(nb and run.get("BOOT_ID") and nb != run.get("BOOT_ID") and run.get("INTERRUPTED") != "1")
    klog = read(f"{rdir}/kernel.log").splitlines()
    kern = {}
    for group, pats in (("hardware", KERNEL_HW), ("other", KERNEL_OTHER)):
        kern[group] = {}
        for name, rx in pats:
            hits = [l.strip()[:200] for l in klog if re.search(rx, l)]
            if hits:
                kern[group][name] = {"count": len(hits), "samples": hits[:3]}
    M = {"schema": 1, "suite_version": run.get("QC_VERSION"), "generated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
         "run": {"host": run.get("HOST"), "serial": run.get("SERIAL"), "profile": run.get("PROFILE"),
                 "start": start, "end": end, "hours": round((end - start) / 3600, 2) if end else None,
                 "complete": complete, "interrupted": run.get("INTERRUPTED") == "1", "rebooted": rebooted,
                 "quick": run.get("QUICK") == "1", "command": run.get("CMDLINE")},
         "facts": cfg["facts"], "config": cfg, "params": P,
         "targets": {"disks": disks, "net": [{"label": k, "link_gbps": v} for k, v in links.items()]},
         "health": measure_health(rdir), "kernel_log": kern if os.path.exists(f"{rdir}/kernel.log") else None,
         "monitor": measure_monitor(rdir, phases, P), "bench": measure_bench(rdir, disks, links),
         "phases": measure_phases(rdir, phases, P, disks, links),
         "attachments": sorted(os.listdir(f"{rdir}/extra")) if os.path.isdir(f"{rdir}/extra") else []}
    with open(f"{rdir}/results.json", "w") as fh:
        json.dump(M, fh, indent=1)
    text = results_text(M)
    with open(f"{rdir}/results.txt", "w") as fh:
        fh.write(text)
    print(text, end="")
    return M


def _rate(d):
    return f"{d['mean']:.1f} (min {d['min']:.1f})" if d else "-"


def results_text(M):
    r, F = M["run"], M["facts"]
    tm = lambda t: time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(t)) if t else "?"
    o = [f"DUNE DAQ server burn-in results (suite {M['suite_version']}). Measurements only.", "",
         f"Host      {r['host']}   serial {r['serial']}",
         f"System    {F.get('system_vendor', '')} {F.get('system_product', '')}, BIOS {F.get('bios_version', '')}, BMC {F.get('bmc_firmware', '')}",
         f"OS        {F.get('os_name', '')}, kernel {F.get('kernel', '')}"
         + (", LIVE SYSTEM (not the installed OS)" if F.get("live_boot") == "yes" else ""),
         f"CPU/mem   {F.get('cpu_sockets')} x {F.get('cpu_model')}, {F.get('cpu_threads')} threads, {F.get('mem_total_gb')} GB",
         f"Profile   {r['profile']}{'  (QUICK smoke test)' if r['quick'] else ''}",
         f"Run       {tm(r['start'])} to {tm(r['end'])}, {r['hours']} h, "
         + ("completed" if r["complete"] else ("REBOOTED during run" if r["rebooted"] else "NOT COMPLETED"))]
    o += ["", "Burn-in phases"]
    for E in M["phases"]:
        s = E["settings"]
        if not E["ran"]:
            o.append(f"  {E['name']}: not run")
            continue
        o.append(f"  {E['name']}: {E.get('actual_hours')} of {E.get('planned_hours')} h; CPU {s['cpu_load'] or 0}%, memory {s['vm_pct'] or 0}%, "
                 f"disk {s['fio_mode'] or 'none'}{' at ' + s['fio_mbps'] + ' MB/s' if s['fio_mbps'] else ''}, "
                 f"network {s['net_hours'] or 0} h at {s['net_gbps'] + ' Gb/s' if s['net_gbps'] else 'line rate'} {s['net_dir']}")
        if "stress" in E:
            o.append(f"    stress-ng exit {E['stress']['exit']}" + "".join(f"\n      {m}" for m in E["stress"]["messages"]))
        if "fio" in E:
            f = E["fio"]
            o.append(f"    fio exit {f['exit']}" + (f", errors: {'; '.join(f['errors'])}" if f["errors"] else ", no I/O or verify errors"))
            for t in f["targets"]:
                o.append(f"    {t['target']} ({t['kind'] or 'disk'}): {t['hours']} h, write mean {t['write_mean_mbps']} MB/s, worst 10-min {t['write_worst_10min_mbps']}, "
                         f"worst 1-min {t['write_worst_1min_mbps']}" + (f"; read mean {t['read_mean_mbps']} MB/s" if "read_mean_mbps" in t else "")
                         + (f", read p99 {t['read_p99_ms']} ms" if "read_p99_ms" in t else ""))
                if len(t["write_hourly_mbps"]) > 1:
                    o.append("      hourly write MB/s: " + " ".join(map(str, t["write_hourly_mbps"])))
        for n in E["net"]:
            o.append(f"    net {n['label']} ({n['link_gbps']} Gb/s link): {n['hours']} h, A->B {_rate(n['a_to_b_gbps'])}, "
                     f"B->A {_rate(n['b_to_a_gbps'])} Gb/s, {n['retransmits']} retransmits"
                     + (f", errors: {'; '.join(n['errors'][:3])}" if n["errors"] else ""))
    B = M["bench"]
    if B:
        o += ["", "Benchmarks"]
        o.append(f"  CPU    stress-ng matrixprod all CPUs: {B['cpu_bogo_ops_per_s']} bogo-ops/s")
        o.append(f"  STREAM triad: {B['stream_triad_gbs']} GB/s (theoretical {F.get('mem_bw_theoretical_gbs')} GB/s); per NUMA node: "
                 + (", ".join(f"node{k} {v}" for k, v in B["stream_triad_node_gbs"].items()) or "-"))
        for e in B["fio"]:
            o.append(f"  DISK   {e['target']}: " + ", ".join(f"{k} {v}" for k, v in e.items() if k != "target"))
        for n in B["net"]:
            o.append(f"  NET    {n['label']} {n['mode']}: A->B {_rate(n['a_to_b_gbps'])}, B->A {_rate(n['b_to_a_gbps'])} Gb/s, "
                     f"{n['retransmits']} retransmits" + (f", errors: {'; '.join(n['errors'][:3])}" if n["errors"] else ""))
    H = M["health"]
    o += ["", "Errors and health (after vs before)"]
    if H:
        o.append(f"  EDAC memory errors: corrected +{H['edac']['ce_delta']}, uncorrected +{H['edac']['ue_delta']}")
        o.append(f"  New BMC event log entries: {len(H['sel_new'])}" + "".join(f"\n    {t}" for t in H["sel_new"][:20]))
        bad = [d for d in H["drives"] if any(d["error_counters"].values()) or not d["health_ok"] or d["critical_warning"]]
        o.append(f"  Drives: {len(H['drives'])}, with SMART problems or error counters: {len(bad)}"
                 + "".join(f"\n    {d['model']} {d['serial']}: health {d['health']}, {d['error_counters']}" for d in bad))
        sc = [s for s in H["storcli"] if any(s["deltas"].values())]
        if H["drives_missing"]:
            o.append("  Drives present before and missing after: " + ", ".join(H["drives_missing"]))
        if H["storcli"]:
            o.append(f"  RAID controller drives: {len(H['storcli'])}, states {sorted({s['state'] for s in H['storcli']})}, counters increased: {len(sc)}")
        o.append(f"  NIC error/drop counters increased: {len(H['nic_counter_deltas'])}"
                 + "".join(f"\n    {n['iface']} {n['counter']} +{n['delta']}" for n in H["nic_counter_deltas"][:20]))
    else:
        o.append("  before/after health snapshots missing")
    K = M["kernel_log"] or {}
    for g in ("hardware", "other"):
        o.append(f"  Kernel log, {g}: " + (", ".join(f"{k} x{v['count']}" for k, v in K.get(g, {}).items()) or "none"))
    Mo = M["monitor"]
    if Mo:
        p = Mo["power"]
        o += ["", f"Power (BMC, {p.get('method')}): idle {p.get('idle_median_w')} W, peak {p.get('peak_w')} W; "
              f"PSUs {F.get('psu_count')} x {F.get('psu_capacity_w')} W"]
        for ph, v in (p.get("phases") or {}).items():
            o.append(f"  {ph}: mean {v['mean_w']} W, max {v['max_w']} W")
        o += ["", "Temperatures (deg C, min / max)"]
        o += [f"  {t['sensor']} [{t['kind']}]: {t['min']:.0f} / {t['max']:.0f}" for t in Mo["temps"]]
        for ph, v in Mo["cpu_freq"].items():
            o.append(f"  CPU clock in {ph}: {v['first_mhz']} -> {v['last_mhz']} MHz ({v['drop_pct']}% drop)")
        if Mo["throttle_delta"] is not None:
            o.append(f"  thermal throttle events: {Mo['throttle_delta']}")
    if M["attachments"]:
        o += ["", "Attached: " + ", ".join(M["attachments"])]
    return "\n".join(o) + "\n"


# --------------------------------------------------------------------------- main


def main(argv):
    if len(argv) < 3:
        print(__doc__)
        return 2
    cmd, path = argv[1], argv[2].rstrip("/")
    if cmd in ("config", "facts"):
        import serverconfig as sc
        sc.write(path)
    elif cmd == "health":
        health(path)
    elif cmd == "measure":
        measure(path)
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
