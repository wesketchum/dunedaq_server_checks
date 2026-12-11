#!/usr/bin/env python3
"""Print a config.json from collect_config.sh as tables.

  ./show_config.py CONFIG_JSON [-s SECTION ...] [--all] [--list-sections]

  CONFIG_JSON          config.json in a collect_config.sh output directory, or config/config.json in a burn-in run directory
  -s, --section NAME   print only these sections (repeat, or comma-separate); see --list-sections
  --all                also print the flat facts table
  --list-sections      list the section names and exit
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "lib"))
import serverconfig as sc  # noqa: E402


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("config", nargs="?", metavar="CONFIG_JSON")
    ap.add_argument("-s", "--section", action="append", default=[])
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--list-sections", action="store_true")
    a = ap.parse_args()
    if a.list_sections:
        for name, title, _ in sc.SECTIONS:
            print(f"  {name:<12} {title or 'system, BIOS, BMC, OS, CPU, memory, PSU and health in one block'}")
        return 0
    if not a.config:
        ap.error("CONFIG_JSON is required")
    names = [x for s in a.section for x in s.split(",") if x]
    known = {s[0] for s in sc.SECTIONS}
    bad = [n for n in names if n not in known]
    if bad:
        ap.error(f"unknown section(s) {', '.join(bad)}; see --list-sections")
    sections = names or (list(known) if a.all else None)
    sys.stdout.write(sc.render(sc.load(a.config), sections))
    return 0


if __name__ == "__main__":
    sys.exit(main())
