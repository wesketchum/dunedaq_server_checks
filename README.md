# DUNE DAQ server checks

Scripts that record a server's configuration and run a burn-in: CPU, memory, disk and network load at the same time, with monitoring.

## Scripts

| Script | What it does |
|---|---|
| `setup.sh` | Installs the tools with `dnf`, downloads the STREAM source, and reports anything missing. Broadcom `storcli2` or `storcli64` (for RAID controllers) must be installed separately. |
| `collect_config.sh` | Read-only capture of hardware, firmware, OS and health counters into `config.json`, with the raw tool output and a `.tar.gz` |
| `show_config.py` | Prints a `config.json` as tables |
| `burnin.sh` | Runs benchmarks and burn-in phases with monitoring; writes `results.json`, `results.txt` and a `.tar.gz` |

The load for each type of server is set in `profiles/`: `typical` for general-purpose servers and `storage` for servers with large data arrays.

## Quick start

```bash
sudo ./setup.sh
sudo ./collect_config.sh                        # a few minutes, read-only
./show_config.py qc_config_<...>/config.json    # the configuration as tables

sudo ./burnin.sh --list                         # show the network ports and filesystems
sudo ./burnin.sh -p storage -d /mnt/array0 -n PORT_A:PORT_B --quick    # short test of the setup
```

A full run takes about 2.5 hours with the `typical` profile and 25 hours with `storage`, so start it detached from your login session:

```bash
sudo systemd-run --unit=qc-burnin --collect bash $PWD/burnin.sh -p storage -d /mnt/array0 -n PORT_A:PORT_B -o /root/qc_run
journalctl -fu qc-burnin
```

## Arguments for `burnin.sh`

Main arguments:

| Argument | Meaning |
|---|---|
| `-p PROFILE` | `typical` or `storage`. Always needed. |
| `-d DIR` | A directory on the filesystem to test, such as the mount point of a data array. Repeat for more filesystems. Needed for `storage`; `typical` uses `/var/tmp` if not given. |
| `--ssd DIR` | Like `-d`, for an SSD array that is not recognised as one. `--list` shows how each filesystem is recognised. |
| `-n PORT_A:PORT_B` | Two network ports cabled to each other. Repeat for more pairs. Without it (or `--net-peer`) there is no network test. |
| `--net-peer PORT:IP` | Test the network against another host instead, which runs `iperf3 -s` on ports 5201-5204 |
| `-o DIR` | Output directory, new or empty. The default is a new directory in the current one. |

- **Disks:** only files named `qcfio.*` are written, and they are removed afterwards. The storage profile uses 80% of the free space, so it refuses the root filesystem.
- **Network:** ports given with `-n` must not have an IP address. They are left down, with no address, after the test.
- **After a crash or power loss:** delete `qcfio.*` from each test directory, and run `sudo ./burnin.sh --report DIR` to write the results of the unfinished run.

Changing the length:

| Argument | Meaning |
|---|---|
| `--quick` | 5-minute phases, 20 s benchmarks, small files. Overrides the other lengths. |
| `--hours PHASE=H` | Length of one phase in hours, e.g. `--hours combined=0.5`. `0` skips the phase. For a longer phase, also raise `--net-hours` and `--ssd-hours`. |
| `--net-hours PHASE=H` | Hours of network load inside one phase |
| `--ssd-hours PHASE=H` | Hours of disk load on SSD arrays inside one phase |
| `--scale F` | Multiplies the phase, network and SSD hours by `F` |
| `--idle-minutes N` | Length of the idle power measurement (default 10) |
| `--bench-seconds N` | Length of each benchmark (default 120) |

`./burnin.sh --help` lists the remaining options.

## What the burn-in does

1. Captures the configuration and a health snapshot: SMART and NVMe logs, EDAC, IPMI SEL, NIC counters, RAID drive counters.
2. Logs idle power.
3. Runs the benchmarks, one at a time:
   - `stress-ng` matrixprod on all CPUs
   - STREAM triad for the whole system and for each NUMA node
   - fio sequential write and read, and 4 KiB random read and write, on each `-d` directory
   - iperf3 in each direction, then both together, on each network pair or peer
4. Runs the burn-in phases. Each phase runs `stress-ng` (CPU and memory, with memory verification), fio and iperf3 at the same time:

| Profile | Phase | Hours | CPU | Memory | Disk | Network |
|---|---|---|---|---|---|---|
| typical | combined | 2 | 100% | 80% | random read/write, CRC-verified | line rate, both ways |
| storage | sustained | 12 | idle | - | sequential write, unthrottled | line rate for the first 4 h, directions alternating |
| storage | combined | 11 | 70% | 50% | write held at 1.6 GB/s + 4 MiB random reads | 10 Gb/s each way per link |
| storage | peak | 1 | 100% | 80% | sequential write, unthrottled | line rate, directions alternating |

   To limit wear, the storage profile loads SSD arrays for only 4 h in sustained and 2.5 h in combined (7.5 h in all, against 24 h on HDD arrays).

5. Takes the health snapshot again, saves the kernel log, and writes `results.json` and `results.txt`.

During the run, a monitor records temperatures, CPU clock, load, memory use, power (from the BMC), EDAC and throttle counters every 30 s. Drive and transceiver temperatures and the full IPMI sensor list are recorded every 10 minutes.

## The configuration record (`config.json`)

`collect_config.sh` writes `config.json` in its output directory. `burnin.sh` runs the same capture at its start and puts it in `config/config.json` in the run directory.

| Key | Contents |
|---|---|
| `meta` | suite version, collection time, host name, tools that were missing |
| `facts` | the main values from the sections below as one flat list |
| `system`, `bios`, `bmc`, `os` | product and serial numbers, BIOS and BMC firmware, OS and kernel |
| `cpu`, `memory`, `power` | CPU model, cores and NUMA nodes; every DIMM; every PSU |
| `pcie` | supported and running speed and width of every network and storage device |
| `network` | every physical port, with driver, firmware, link and transceiver |
| `storage` | RAID controllers, virtual drives and physical drives, SMART data, block devices and filesystems |
| `health` | EDAC, IPMI SEL, SMART and drive error totals |

```bash
./show_config.py config.json                    # everything
./show_config.py config.json -s network,pcie    # some sections
./show_config.py --list-sections
```
