#!/usr/bin/env python3
"""
parse_vma_config.py  v1.0
Converts vma config output (key: value format) to Proxmox API JSON format,
then calls parse_config.py logic to extract VM parameters.

Called by 01b_discover_backup.sh:
  python3 parse_vma_config.py <vma_raw_config_file> <output_json_file>

vma config output format is identical to qm config output:
  name: myvm
  memory: 4096
  cores: 2
  scsi0: local-lvm:vm-100-disk-0,size=32G
  net0: virtio=BC:24:11:AA:BB:CC,bridge=vmbr0
  ...
"""

import json
import sys

if len(sys.argv) != 3:
    print("Usage: parse_vma_config.py <raw_config_file> <output_json_file>",
          file=sys.stderr)
    sys.exit(1)

raw_file    = sys.argv[1]
output_file = sys.argv[2]

try:
    raw = open(raw_file).read()
except Exception as e:
    print(f"[FAIL] Cannot read {raw_file}: {e}", file=sys.stderr)
    sys.exit(1)

if not raw.strip():
    print(f"[FAIL] Raw config file is empty: {raw_file}", file=sys.stderr)
    sys.exit(1)

# Parse key: value lines
data = {}
for line in raw.splitlines():
    line = line.strip()
    if not line or line.startswith("#"):
        continue
    if ":" not in line:
        continue
    key, _, val = line.partition(":")
    key = key.strip()
    val = val.strip()
    if key and val:
        data[key] = val

if not data:
    print(f"[FAIL] No key:value pairs found in config.", file=sys.stderr)
    print(f"       Raw content: {raw[:500]}", file=sys.stderr)
    sys.exit(1)

# Wrap in Proxmox API response format (same as qm config via API)
output = {"data": data}
json.dump(output, open(output_file, "w"), indent=2)

print(f"[ OK ] Parsed {len(data)} config fields")
print(f"       Name: {data.get('name','?')}  "
      f"Memory: {data.get('memory','?')}MB  "
      f"Cores: {data.get('cores','?')}")
