"""Server checks: the system configuration record (config.json) and its table view.

build(cdir)            parse the raw files from collect_config.sh into a config dict
write(cdir)            build and save CDIR/config.json (and summary.txt, the table view)
load(path)             config dict from a config.json
render(cfg, sections)  the tables, as text

config.json layout (schema "dunedaq-server-config", version 1):
  meta      suite version, collection time, host, missing tools
  facts     flat key -> value summary of the sections below
  system, bios, bmc, os, cpu, memory, power, pcie, network, storage, health
            structured sections; lists hold one entry per DIMM, port, drive, ...
Standard library only.
"""
import glob
import json
import os
import re
import time

import qc
from qc import BAD_COUNTERS, GEN, PCIE_INTEREST, kv_lines, load_json, read, size_mib, to_float, to_int

SCHEMA = "dunedaq-server-config"
SCHEMA_VERSION = 1


# --------------------------------------------------------------------------- extra parsers


def _cap_lines(text):
    """Output lines of a cap() file, without its '# ...' header and trailer."""
    return [l for l in text.splitlines() if l.strip() and not l.startswith("#")]


def parse_ethtool_module(text):
    """ethtool -m: transceiver identity (best effort; fields vary by module type)."""
    kv = kv_lines(text)
    out = {}
    for key, names in (("identifier", ["Identifier"]), ("connector", ["Connector"]),
                       ("vendor", ["Vendor name"]), ("part", ["Vendor PN"]), ("serial", ["Vendor SN"]),
                       ("type", ["Transceiver type"]), ("length", ["Length (Copper or Active cable)", "Length (SMF)", "Length (OM3)"]),
                       ("temperature", ["Module temperature"])):
        for n in names:
            if kv.get(n):
                out[key] = re.sub(r"^0x[0-9a-f]+\s*", "", kv[n]).strip("() ")
                break
    return out


def parse_storcli_vds(text):
    """Virtual drives from 'storcli /call/vall show all [J]': JSON when available, text table otherwise."""
    vds = []
    i = text.find("{")
    try:
        js = json.JSONDecoder().raw_decode(text[i:])[0] if i >= 0 else None
    except json.JSONDecodeError:
        js = None
    for ctl in (js or {}).get("Controllers", []):
        rd = ctl.get("Response Data", {}) or {}
        cnum = ctl.get("Command Status", {}).get("Controller", "")
        for key, rows in rd.items():
            m = re.match(r"^/c(\d+)/v(\d+)$", key)
            if not m or not isinstance(rows, list):
                continue
            props = rd.get(f"VD{m.group(2)} Properties", {}) or {}
            for r in rows:
                vds.append({"vd": key, "controller": cnum, "type": r.get("TYPE", ""), "state": r.get("State", ""),
                            "size": r.get("Size", ""), "name": r.get("Name", ""),
                            "cache": r.get("Cache") or r.get("CurrentCache") or "",
                            "strip": props.get("Strip Size", ""),
                            "drives_per_span": props.get("Number of Drives Per Span", props.get("Number of Drives", "")),
                            "spans": props.get("Span Depth", "")})
    if vds:
        return vds
    cur = None
    for line in text.splitlines():
        m = re.match(r"^(/c\d+/v\d+)\s*:", line)
        if m:
            cur = m.group(1)
            continue
        m = re.match(r"^\d+/\d+\s+(RAID\S*)\s+(\S+)\s+\S+.*?\s([\d.]+ [KMGTP]B)\s*(.*)$", line)
        if m and cur:
            vds.append({"vd": cur, "type": m.group(1), "state": m.group(2), "size": m.group(3), "name": m.group(4).strip()})
        m = re.match(r"^Strip Size\s*=\s*(.+)$", line)
        if m and vds and "strip" not in vds[-1]:
            vds[-1]["strip"] = m.group(1).strip()
        m = re.match(r"^Number of Drives Per Span\s*=\s*(\d+)", line)
        if m and vds:
            vds[-1]["drives_per_span"] = int(m.group(1))
    return vds


def parse_pci_sysfs(text):
    """Lines 'ADDR PARENT MAX_SPEED MAX_WIDTH' from collect_pci -> {short addr: {...}}."""
    out = {}
    for line in _cap_lines(text):
        t = line.split("|")
        if len(t) < 4:
            continue
        short = lambda a: re.sub(r"^[0-9a-f]{4}:", "", a.strip())
        sp = re.match(r"([\d.]+)\s*GT/s", t[2].strip())
        out[short(t[0])] = {"addr": short(t[0]), "parent": short(t[1]), "max_gts": float(sp.group(1)) if sp else None,
                            "max_width": to_int(t[3])}
    return out


def parse_cachevault(text):
    out = []
    for line in text.splitlines():
        m = re.match(r"^\s*(CVPM\S*|CVFM\S*)\s+(\S+)\s+(\S+)", line)
        if m:
            out.append({"model": m.group(1), "state": m.group(2), "temperature": m.group(3)})
    return out


# --------------------------------------------------------------------------- build


def build(cdir):
    F = {}
    dmi = qc.parse_dmidecode(read(f"{cdir}/system/dmidecode.txt"))

    def first(t):
        return next((r for r in dmi if r["_type"] == t), {})

    s, b, bios, ch = first(1), first(2), first(0), first(3)
    system = {"vendor": s.get("Manufacturer", ""), "product": s.get("Product Name", ""), "serial": s.get("Serial Number", ""),
              "uuid": s.get("UUID", ""), "sku": s.get("SKU Number", ""),
              "baseboard": {"vendor": b.get("Manufacturer", ""), "product": b.get("Product Name", ""),
                            "version": b.get("Version", ""), "serial": b.get("Serial Number", "")},
              "chassis": {"type": ch.get("Type", ""), "serial": ch.get("Serial Number", ""), "asset_tag": ch.get("Asset Tag", "")}}
    bios_ = {"vendor": bios.get("Vendor", ""), "version": bios.get("Version", ""), "date": bios.get("Release Date", "")}

    # memory
    dimms, slots = [], 0
    for r in dmi:
        if r["_type"] != 17:
            continue
        slots += 1
        sz = r.get("Size", "")
        if not re.match(r"^\d", sz):
            continue
        gb = to_int(sz) / (1024 if "MB" in sz else 1)
        dimms.append({"locator": r.get("Locator", ""), "bank": r.get("Bank Locator", ""), "size_gb": gb,
                      "type": r.get("Type", ""), "rank": to_int(r.get("Rank")), "rated_mts": to_int(r.get("Speed")),
                      "configured_mts": to_int(r.get("Configured Memory Speed") or r.get("Configured Clock Speed")),
                      "manufacturer": r.get("Manufacturer", ""), "part": r.get("Part Number", "").strip(),
                      "serial": r.get("Serial Number", "")})
    sizes = {d["size_gb"] for d in dimms}
    conf = [d["configured_mts"] for d in dimms if d["configured_mts"]]
    rated = [d["rated_mts"] for d in dimms if d["rated_mts"]]
    numa_raw = read(f"{cdir}/cpu_mem/numactl_H.txt")
    numa = []
    for m in re.finditer(r"^node (\d+) cpus:(.*)$", numa_raw, re.M):
        n = int(m.group(1))
        mm = re.search(rf"^node {n} size: (\d+) MB", numa_raw, re.M)
        numa.append({"node": n, "cpus": len(m.group(2).split()), "mem_mb": int(mm.group(1)) if mm else None})
    numa_mem = [x["mem_mb"] for x in numa if x["mem_mb"]]
    memory = {"total_gb": round(sum(d["size_gb"] for d in dimms), 1), "slots": slots, "populated": len(dimms),
              "dimm_size_gb": sizes.pop() if len(sizes) == 1 else ("mixed" if sizes else None),
              "dimm_type": ",".join(sorted({d["type"] for d in dimms})),
              "speed_mts": min(conf) if conf else None, "rated_mts": min(rated) if rated else None,
              "part_numbers": sorted({d["part"] for d in dimms}),
              "numa_balanced": (max(numa_mem) <= 1.05 * min(numa_mem)) if numa_mem else None,
              # one DIMM per 64-bit channel assumed
              "theoretical_bw_gbs": round(len(dimms) * min(conf) * 8 / 1000, 1) if conf else None,
              "dimms": dimms}

    # power
    psus = [r for r in dmi if r["_type"] == 39 and not r.get("Status", "").startswith("Not Present")]
    caps = [c for c in (to_int(r.get("Max Power Capacity")) for r in psus) if c and c < 60000]
    power = {"psu_count": len(psus), "psu_capacity_w": min(caps) if caps else None,
             "psus": [{"name": r.get("Name", ""), "manufacturer": r.get("Manufacturer", ""), "part": r.get("Model Part Number", ""),
                       "serial": r.get("Serial Number", ""), "revision": r.get("Revision", ""),
                       "capacity_w": to_int(r.get("Max Power Capacity")), "status": r.get("Status", "")} for r in psus]}

    # cpu
    lc = kv_lines(read(f"{cdir}/cpu_mem/lscpu.txt"))
    sockets = to_int(lc.get("Socket(s)"), 1)
    cores = sockets * to_int(lc.get("Core(s) per socket"), 0)
    if not cores:
        rows = [l.split() for l in read(f"{cdir}/cpu_mem/lscpu_e.txt").splitlines() if l and not l.startswith("#")]
        if rows and "CORE" in rows[0]:
            ci, si = rows[0].index("CORE"), rows[0].index("SOCKET") if "SOCKET" in rows[0] else None
            cores = len({(r[si] if si is not None else 0, r[ci]) for r in rows[1:] if len(r) > ci})
    l3 = lc.get("L3") or lc.get("L3 cache")
    l3v = size_mib(l3) if l3 else None
    cpu = {"model": lc.get("Model name", ""), "vendor": lc.get("Vendor ID", ""), "architecture": lc.get("Architecture", ""),
           "sockets": sockets, "cores": cores, "threads": to_int(lc.get("CPU(s)")),
           "threads_per_core": to_int(lc.get("Thread(s) per core")), "numa_nodes": to_int(lc.get("NUMA node(s)"), 1),
           "max_mhz": to_float(lc.get("CPU max MHz")), "min_mhz": to_float(lc.get("CPU min MHz")),
           "l3_mb_total": round(l3v if "instance" in l3 else l3v * sockets) if l3v else None,
           "numa": numa}

    # os
    osr = kv_lines(read(f"{cdir}/system/os-release.txt"), "=")
    un = _cap_lines(read(f"{cdir}/system/uname.txt"))
    sb = read(f"{cdir}/system/secureboot.txt")
    tpm = re.search(r"tpm_version_major: (\d+)", read(f"{cdir}/system/tpm.txt"))
    tuned = re.search(r"Current active profile:\s*(\S+)", read(f"{cdir}/system/tuned.txt"))
    cmdline = _cap_lines(read(f"{cdir}/system/cmdline.txt"))
    # live system (USB stick or network image); None for a capture made before live.txt existed
    live = _cap_lines(read(f"{cdir}/system/live.txt"))
    root = next((l.split() for l in live if l.startswith("root ")), [])
    os_ = {"name": osr.get("PRETTY_NAME", "").strip('"'), "id": osr.get("ID", "").strip('"'),
           "version": osr.get("VERSION_ID", "").strip('"'),
           "kernel": un[0].split()[2] if un and len(un[0].split()) > 2 else "",
           "cmdline": cmdline[0] if cmdline else "",
           "live_boot": any(l.startswith("marker ") for l in live) if live else None,
           "root_fstype": root[1] if len(root) > 1 else "", "root_source": root[2] if len(root) > 2 else "",
           "secure_boot": "enabled" if "SecureBoot enabled" in sb else ("disabled" if "SecureBoot disabled" in sb else "unknown"),
           "tpm_version": int(tpm.group(1)) if tpm else None, "tuned_profile": tuned.group(1) if tuned else ""}

    # bmc
    mc = kv_lines(read(f"{cdir}/bmc/mc_info.txt"))
    lan = kv_lines(read(f"{cdir}/bmc/lan_print.txt"))
    bmc = {"manufacturer": mc.get("Manufacturer Name", ""), "firmware": mc.get("Firmware Revision", ""),
           "ipmi_version": mc.get("IPMI Version", ""), "mac": lan.get("MAC Address", ""),
           "ip_source": lan.get("IP Address Source", ""), "ip": lan.get("IP Address", "")}

    # pcie
    pci = qc.parse_lspci_links(read(f"{cdir}/pci/lspci_vvv.txt"))
    ports = parse_pci_sysfs(read(f"{cdir}/pci/sysfs_links.txt"))
    links = []
    for d in pci.values():
        if not PCIE_INTEREST.search(d["class"]) or "cap_gts" not in d or "sta_gts" not in d:
            continue
        d["cap_gen"], d["sta_gen"] = GEN.get(d["cap_gts"]), GEN.get(d["sta_gts"])
        # the link can only train to what both ends support: device and upstream port (slot, backplane, riser)
        up = ports.get(ports.get(d["addr"], {}).get("parent", ""), {})
        gts, width = d["cap_gts"], d["cap_width"]
        if up.get("max_gts") and up.get("max_width"):
            d["port"] = up["addr"]
            d["port_cap_gts"], d["port_cap_width"] = up["max_gts"], up["max_width"]
            gts, width = min(gts, up["max_gts"]), min(width, up["max_width"])
        d["expected_gts"], d["expected_width"] = gts, width
        d["below_device_cap"] = d["sta_gts"] < d["cap_gts"] or d["sta_width"] < d["cap_width"]
        d["downgraded"] = d["sta_gts"] < gts or d["sta_width"] < width
        links.append(d)
    pcie = {"downgraded_count": sum(1 for d in links if d["downgraded"]),
            "raid_controllers": sum(1 for d in pci.values() if re.search(r"RAID", d["class"])), "links": links}

    # network
    try:
        ipj = json.loads(read(f"{cdir}/net/ip_addr.json"))
    except json.JSONDecodeError:
        ipj = None
    ipinfo = {}
    if isinstance(ipj, list):
        for e in ipj:
            ipinfo[e.get("ifname")] = {"mac": e.get("address", ""), "mtu": e.get("mtu"), "state": e.get("operstate", ""),
                                       "addresses": [f"{a['local']}/{a['prefixlen']}" for a in e.get("addr_info", [])
                                                     if a.get("scope") == "global"]}
    ports = []
    for p in sorted(glob.glob(f"{cdir}/net/ethtool_i_*.txt")):
        ifc = os.path.basename(p)[len("ethtool_i_"):-4]
        i = kv_lines(read(p))
        e = read(f"{cdir}/net/ethtool_{ifc}.txt")
        ek = kv_lines(e)
        m = re.search(r"Supported link modes:(.*?)\n\s*Supported pause", e, re.S)
        speeds = [int(x) for x in re.findall(r"(\d+)base", m.group(1))] if m else []
        now = to_int(ek.get("Speed"))
        bus = re.sub(r"^[0-9a-f]{4}:", "", i.get("bus-info", ""))
        link = pci.get(bus, {})
        fec = re.search(r"Active FEC encoding:\s*(\S+)", read(f"{cdir}/net/ethtool_fec_{ifc}.txt"))
        ii = ipinfo.get(ifc, {})
        ports.append({"iface": ifc, "driver": i.get("driver", ""), "firmware": i.get("firmware-version", ""),
                      "bus": bus, "device": link.get("desc", ""), "numa": read(f"{cdir}/net/numa_{ifc}.txt").strip(),
                      "pcie": f"Gen{link.get('sta_gen')} x{link.get('sta_width')}" if link.get("sta_gen") else "",
                      "max_mbps": max(speeds) if speeds else now, "speed_mbps": now, "link": ek.get("Link detected", ""),
                      "fec": fec.group(1) if fec else "", "mac": ii.get("mac", ""), "mtu": ii.get("mtu"),
                      "addresses": ii.get("addresses", []),
                      "module": parse_ethtool_module(read(f"{cdir}/net/ethtool_m_{ifc}.txt"))})
    network = {"ports": ports}

    # storage
    blk = load_json(f"{cdir}/storage/lsblk.json") or {}
    disks = [d for d in blk.get("blockdevices", []) if d.get("type") == "disk"]
    blockdevs = [{"name": d.get("name"), "size_bytes": to_int(d.get("size"), 0), "model": (d.get("model") or "").strip(),
                  "serial": d.get("serial"), "rev": d.get("rev"), "rotational": d.get("rota") in (True, "1", 1),
                  "transport": d.get("tran")} for d in disks]
    fm = load_json(f"{cdir}/storage/findmnt.json") or {}
    filesystems = [{"target": x.get("target"), "source": x.get("source"), "fstype": x.get("fstype"),
                    "size_bytes": to_int(x.get("size")), "used_bytes": to_int(x.get("used"))}
                   for x in fm.get("filesystems", []) if x.get("fstype") in ("xfs", "ext4", "btrfs", "vfat", "zfs", "nfs", "nfs4")]
    h = qc.load_health(f"{cdir}/health")
    drives = list(h["drives"].values())
    ctrls = qc.parse_storcli_controllers(read(f"{cdir}/storage/storcli_call_show_all.txt"))
    raid = [{"product": c.get("product", ""), "serial": c.get("Serial Number", ""), "fw_package": c.get("FW Package Build", ""),
             "fw": c.get("FW Version", ""), "bios": c.get("BIOS Version", ""), "driver": c.get("Driver Name", ""),
             "driver_version": c.get("Driver Version", "")} for c in ctrls]
    vds = parse_storcli_vds(read(f"{cdir}/storage/storcli_vall_show_all.txt"))
    raid_drives = [{"slot": k, "state": v.get("state", ""), "model": v.get("Model Number", ""), "serial": v.get("SN", ""),
                    "firmware": v.get("Firmware Revision", ""), "media_errors": to_int(v.get("Media Error Count")),
                    "other_errors": to_int(v.get("Other Error Count")),
                    "predictive_failures": to_int(v.get("Predictive Failure Count")), "temperature": v.get("Drive Temperature", "")}
                   for k, v in h.get("storcli", {}).items()]
    storage = {"raid_controllers": raid, "cache_backup": parse_cachevault(read(f"{cdir}/storage/storcli_cv_show_all.txt")),
               "virtual_drives": vds, "raid_drives": raid_drives, "drives": drives, "block_devices": blockdevs,
               "filesystems": filesystems}

    sel = [e for e in h.get("sel", [])]
    health = {"edac_ce": h["edac"]["ce"], "edac_ue": h["edac"]["ue"], "sel_entries": len(sel),
              "sel_last": [e["text"] for e in sel[-10:]],
              "smart_failed": sum(1 for d in drives if not d["health_ok"]),
              "drives_with_errors": sum(1 for d in drives if any(d.get(k) for k in BAD_COUNTERS) or d.get("critical_warning"))}

    missing = [l for l in read(f"{cdir}/missing_tools.txt").split() if l]
    hostname = _cap_lines(read(f"{cdir}/system/hostname.txt"))
    meta = {"suite_version": _suite_version(cdir), "collected": _collected(cdir),
            "generated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "hostname": hostname[0].strip() if hostname else "", "missing_tools": missing}

    # flat facts: the main values in one list
    F.update({"system_vendor": system["vendor"], "system_product": system["product"], "system_serial": system["serial"],
              "baseboard_product": system["baseboard"]["product"], "baseboard_serial": system["baseboard"]["serial"],
              "bios_vendor": bios_["vendor"], "bios_version": bios_["version"], "bios_date": bios_["date"],
              "dimm_slots": slots, "dimm_count": len(dimms), "mem_total_gb": memory["total_gb"],
              "dimm_size_gb": memory["dimm_size_gb"], "dimm_type": memory["dimm_type"],
              "dimm_speed_mts": memory["speed_mts"], "dimm_rated_mts": memory["rated_mts"],
              "dimm_part_numbers": ",".join(memory["part_numbers"]),
              "mem_bw_theoretical_gbs": memory["theoretical_bw_gbs"],
              "mem_numa_balanced": None if memory["numa_balanced"] is None else ("yes" if memory["numa_balanced"] else "no"),
              "psu_count": power["psu_count"], "psu_capacity_w": power["psu_capacity_w"],
              "cpu_model": cpu["model"], "cpu_sockets": sockets, "cpu_cores": cores, "cpu_threads": cpu["threads"],
              "numa_nodes": cpu["numa_nodes"], "cpu_max_mhz": cpu["max_mhz"], "l3_mb_total": cpu["l3_mb_total"],
              "os_name": os_["name"], "kernel": os_["kernel"],
              "live_boot": None if os_["live_boot"] is None else ("yes" if os_["live_boot"] else "no"), "secure_boot": os_["secure_boot"], "tpm_version": os_["tpm_version"],
              "bmc_firmware": bmc["firmware"], "bmc_manufacturer": bmc["manufacturer"], "ipmi_version": bmc["ipmi_version"],
              "pcie_downgraded_count": pcie["downgraded_count"], "raid_controllers": pcie["raid_controllers"]})
    for sp, key in [(100000, "100g"), (25000, "25g"), (10000, "10g"), (1000, "1g")]:
        F[f"nic_ports_{key}"] = sum(1 for n in ports if n["max_mbps"] == sp)
    F["nic_drivers"] = ",".join(sorted({n["driver"] for n in ports if n["driver"]}))
    sizes = [d["size_bytes"] for d in blockdevs]
    F["largest_blockdev_tb"] = round(max(sizes) / 1e12, 2) if sizes else None
    for kind in ("hdd", "ssd", "nvme"):
        ks = [d for d in drives if d["kind"] == kind]
        F[f"{kind}_count"] = len(ks)
        F[f"{kind}_models"] = ",".join(sorted({d.get("model", "?") for d in ks}))
        F[f"{kind}_model_count"] = len({d.get("model") for d in ks})
    F["drive_count"] = len(drives)
    F["raid_virtual_drives"] = len(vds)
    F["smart_failed_count"] = health["smart_failed"]
    F["drive_error_count"] = health["drives_with_errors"]
    F["edac_ce"], F["edac_ue"] = health["edac_ce"], health["edac_ue"]
    F["raid_firmware"] = ",".join(c["fw_package"] or c["fw"] for c in raid)
    F["missing_tools"] = ",".join(missing)

    return {"schema": SCHEMA, "schema_version": SCHEMA_VERSION, "meta": meta, "facts": F,
            "system": system, "bios": bios_, "bmc": bmc, "os": os_, "cpu": cpu, "memory": memory, "power": power,
            "pcie": pcie, "network": network, "storage": storage, "health": health}


def _suite_version(cdir):
    m = re.search(r"suite version (\S+)", read(f"{cdir}/collect.log"))
    return m.group(1).rstrip(",") if m else None


def _collected(cdir):
    m = re.search(r"# collected (\S+)", read(f"{cdir}/system/uname.txt"))
    return m.group(1) if m else None


def write(cdir):
    cfg = build(cdir)
    with open(f"{cdir}/config.json", "w") as fh:
        json.dump(cfg, fh, indent=1)
    with open(f"{cdir}/summary.txt", "w") as fh:
        fh.write(render(cfg))
    return cfg


# --------------------------------------------------------------------------- load


def load(path):
    """Config dict from a config.json written by collect_config.sh."""
    try:
        with open(path) as fh:
            cfg = json.load(fh)
    except OSError as e:
        raise SystemExit(f"cannot read {path}: {e.strerror}")
    except ValueError:             # not JSON, or not text
        raise SystemExit(f"{path} is not a JSON file")
    if not isinstance(cfg, dict) or cfg.get("schema") != SCHEMA:
        raise SystemExit(f"{path} is not a config.json from collect_config.sh")
    return cfg


# --------------------------------------------------------------------------- render

def table(rows, headers):
    return qc.table(rows, headers) if rows else "  (none)\n"


def _tb(b):
    return round(b / 1e12, 2) if b else None


def _overview(c):
    s, bi, bm, o, cp, me, pw, he, pc = (c["system"], c["bios"], c["bmc"], c["os"], c["cpu"], c["memory"], c["power"],
                                        c["health"], c["pcie"])
    out = [f"System    {s['vendor']} {s['product']}  serial {s['serial']}",
           f"Board     {s['baseboard']['product']}  serial {s['baseboard']['serial']}",
           f"BIOS      {bi['vendor']} {bi['version']} ({bi['date']})",
           f"BMC       {bm['manufacturer']} firmware {bm['firmware']}, IPMI {bm['ipmi_version']}"
           + (f", MAC {bm['mac']}" if bm.get("mac") else ""),
           f"OS        {o['name']}, kernel {o['kernel']}, Secure Boot {o['secure_boot']}, TPM {o['tpm_version']}"
           + (f", tuned {o['tuned_profile']}" if o.get("tuned_profile") else "")
           + (", LIVE SYSTEM (not the installed OS)" if o.get("live_boot") else ""),
           f"CPU       {cp['sockets']} x {cp['model']}: {cp['cores']} cores / {cp['threads']} threads, "
           f"{cp['numa_nodes']} NUMA nodes, L3 {cp['l3_mb_total']} MB, max {cp['max_mhz']} MHz",
           f"Memory    {me['total_gb']} GB in {me['populated']}/{me['slots']} slots, {me['dimm_size_gb']} GB {me['dimm_type']} "
           f"at {me['speed_mts']} MT/s (rated {me['rated_mts']}), NUMA balanced: "
           f"{ {True: 'yes', False: 'no', None: '?'}[me['numa_balanced']] }, theoretical {me['theoretical_bw_gbs']} GB/s",
           f"PSU       {pw['psu_count']} x {pw['psu_capacity_w']} W",
           f"Health    EDAC CE {he['edac_ce']} UE {he['edac_ue']}, SEL entries {he['sel_entries']}, SMART failed {he['smart_failed']}, "
           f"drives with error counts {he['drives_with_errors']}, PCIe links downgraded {pc['downgraded_count']}"]
    if c["meta"].get("missing_tools"):
        out.append(f"MISSING   {','.join(c['meta']['missing_tools'])}")
    return "\n".join(out) + "\n"


def _numa(c):
    return table([[n["node"], n["cpus"], n["mem_mb"]] for n in c["cpu"]["numa"]], ["node", "CPUs", "memory MB"])


def _dimms(c):
    return table([[d["locator"], d["size_gb"], d["type"], d["rank"], d["configured_mts"], d["rated_mts"], d["manufacturer"],
                   d["part"], d["serial"]] for d in c["memory"]["dimms"]],
                 ["slot", "GB", "type", "rank", "MT/s", "rated", "vendor", "part", "serial"])


def _network(c):
    return table([[n["iface"], n["max_mbps"], n["speed_mbps"], n["link"], n["mtu"], n["fec"], n["driver"], n["firmware"],
                   n["bus"], n["pcie"], n["numa"], ",".join(n["addresses"])] for n in c["network"]["ports"]],
                 ["iface", "max Mb/s", "now", "link", "MTU", "FEC", "driver", "firmware", "PCI", "PCIe", "NUMA", "address"])


def _optics(c):
    rows = [[n["iface"], n["module"].get("identifier"), n["module"].get("vendor"), n["module"].get("part"),
             n["module"].get("serial"), n["module"].get("length"), n["module"].get("temperature")]
            for n in c["network"]["ports"] if n.get("module")]
    return table(rows, ["iface", "module", "vendor", "part", "serial", "length", "temperature"])


def _pcie(c):
    def slot(d):
        return f"Gen{GEN.get(d['port_cap_gts'])} x{d['port_cap_width']}" if d.get("port_cap_gts") else "?"

    def verdict(d):
        if d["downgraded"]:
            return "DOWNGRADED"
        return "ok (slot-limited)" if d.get("below_device_cap") else "ok"
    return table([[d["addr"], d["desc"][:48], f"Gen{d['cap_gen']} x{d['cap_width']}", slot(d), f"Gen{d['sta_gen']} x{d['sta_width']}",
                   verdict(d)] for d in c["pcie"]["links"]],
                 ["addr", "device", "device cap", "slot cap", "running", ""])


def _raid(c):
    st = c["storage"]
    out = table([[r["product"], r["serial"], r["fw_package"], r["fw"], r["driver_version"]] for r in st["raid_controllers"]],
                ["product", "serial", "FW package", "FW", "driver"])
    if st.get("cache_backup"):
        out += table([[x["model"], x["state"], x["temperature"]] for x in st["cache_backup"]], ["cache backup", "state", "temp"])
    return out


def _vds(c):
    return table([[v["vd"], v.get("name"), v.get("type"), v.get("state"), v.get("size"), v.get("strip"), v.get("drives_per_span"),
                   v.get("spans"), v.get("cache")] for v in c["storage"]["virtual_drives"]],
                 ["VD", "name", "RAID", "state", "size", "strip", "drives/span", "spans", "cache"])


def _raid_drives(c):
    return table([[d["slot"], d["state"], d["model"], d["serial"], d["firmware"], d["media_errors"], d["other_errors"],
                   d["predictive_failures"], d["temperature"]] for d in c["storage"]["raid_drives"]],
                 ["slot", "state", "model", "serial", "fw", "media err", "other err", "pred fail", "temp"])


def _drives(c):
    return table([[d.get("source"), d["kind"], d.get("model"), d.get("serial"), d.get("firmware"), d.get("capacity"), d["health"],
                   d.get("power_on_hours"), d.get("temperature"), ",".join(f"{k}={d[k]}" for k in BAD_COUNTERS if d.get(k))]
                  for d in c["storage"]["drives"]],
                 ["device", "kind", "model", "serial", "fw", "size", "health", "hours", "temp", "errors"])


def _blockdevs(c):
    return table([[d["name"], _tb(d["size_bytes"]), d["model"], d["serial"], d["transport"], "yes" if d["rotational"] else "no"]
                  for d in c["storage"]["block_devices"]], ["name", "TB", "model", "serial", "transport", "rotational"])


def _filesystems(c):
    return table([[f["target"], f["source"], f["fstype"], _tb(f["size_bytes"]), _tb(f["used_bytes"])]
                  for f in c["storage"]["filesystems"]], ["mount", "device", "type", "TB", "used TB"])


def _psus(c):
    return table([[p["name"], p["manufacturer"], p["part"], p["serial"], p["capacity_w"], p["status"]] for p in c["power"]["psus"]],
                 ["name", "vendor", "part", "serial", "W", "status"])


def _sel(c):
    return "".join(f"  {t}\n" for t in c["health"]["sel_last"]) or "  (empty)\n"


def _facts(c):
    return table([[k, v] for k, v in c["facts"].items()], ["key", "value"])


SECTIONS = [  # name, title, function
    ("overview", None, _overview), ("numa", "NUMA nodes", _numa), ("dimms", "DIMMs", _dimms),
    ("network", "Network ports", _network), ("optics", "Transceivers", _optics),
    ("pcie", "PCIe links (network/storage devices)", _pcie), ("raid", "RAID controllers", _raid),
    ("vds", "RAID virtual drives", _vds), ("raid_drives", "RAID physical drives", _raid_drives),
    ("drives", "Drives (SMART)", _drives), ("blockdevs", "Block devices", _blockdevs),
    ("filesystems", "Filesystems", _filesystems), ("psus", "PSUs", _psus), ("sel", "Last IPMI SEL entries", _sel),
    ("facts", "Flat facts", _facts)]
DEFAULT_SECTIONS = [s[0] for s in SECTIONS if s[0] != "facts"]


def render(cfg, sections=None):
    m = cfg.get("meta", {})
    o = [f"DUNE DAQ server configuration: {m.get('hostname', '')}  (collected {m.get('collected')}, suite {m.get('suite_version')})", ""]
    for name, title, fn in SECTIONS:
        if name not in (sections or DEFAULT_SECTIONS):
            continue
        if title:
            o.append(title)
        try:
            o.append(fn(cfg))
        except (KeyError, TypeError) as e:  # a partial or older record
            o.append(f"  (not available: {e})\n")
    return "\n".join(o)
