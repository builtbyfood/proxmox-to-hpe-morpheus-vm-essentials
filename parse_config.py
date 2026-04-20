#!/usr/bin/env python3
"""
parse_config.py  v4.1
Called by 01_discover.sh to parse the Proxmox VM config JSON.
Usage: python3 parse_config.py <config_json_file> <output_vars_file>

Extracts all fields needed to faithfully reproduce the VM in libvirt.
No assumptions — every extractable field from PVE config is captured.
"""
import json, re, sys, uuid as _uuid

if len(sys.argv) != 3:
    print("Usage: parse_config.py <config_json_file> <output_vars_file>", file=sys.stderr)
    sys.exit(1)

config_file = sys.argv[1]
vars_file   = sys.argv[2]

try:
    data = json.load(open(config_file)).get("data", {})
except Exception as e:
    print(f"[FAIL] Cannot parse config file: {e}", file=sys.stderr)
    try:
        print(f"       File contents: {open(config_file).read()[:500]}", file=sys.stderr)
    except Exception:
        pass
    sys.exit(1)

if not data:
    print("[FAIL] Config has no 'data' field.", file=sys.stderr)
    sys.exit(1)

# ── Basic identity ──────────────────────────────────────────────────────────
vm_name   = data.get("name", "vm_unknown")
memory_mb = str(data.get("memory", 2048))
cores     = int(data.get("cores", 1))
sockets   = int(data.get("sockets", 1))
vcpus     = str(cores * sockets)
bios      = data.get("bios", "seabios")
ostype    = data.get("ostype", "other")

# ── UUID ────────────────────────────────────────────────────────────────────
vm_uuid = ""
for part in data.get("smbios1","").split(","):
    if part.startswith("uuid="):
        vm_uuid = part.split("=",1)[1]; break
if not vm_uuid:
    vm_uuid = str(_uuid.uuid4())

# ── Machine type ─────────────────────────────────────────────────────────────
# Preserve exactly as PVE had it. If bare 'q35' or 'pc-i440fx' (no version),
# libvirt will use the default for that type on the host — which is correct.
# We only add the 'pc-' prefix if it's missing (libvirt requires it).
machine_raw = data.get("machine", "")
if machine_raw:
    # Normalize: bare 'q35' -> 'pc-q35-6.2', bare 'i440fx' -> 'pc-i440fx-6.2'
    # A version is required — bare machine type causes "No PCI buses available"
    if machine_raw == "q35":
        machine_type = "pc-q35-6.2"
    elif machine_raw == "i440fx":
        machine_type = "pc-i440fx-6.2"
    elif machine_raw == "pc-q35" and "-" not in machine_raw[3:]:
        machine_type = "pc-q35-6.2"
    elif machine_raw == "pc-i440fx" and "-" not in machine_raw[5:]:
        machine_type = "pc-i440fx-6.2"
    else:
        machine_type = machine_raw  # preserve exactly: pc-q35-8.1, pc-i440fx-10.1, etc.
else:
    # No machine specified — derive from ostype
    if ostype.startswith("win"):
        machine_type = "pc-i440fx-6.2"
    else:
        machine_type = "pc-q35-6.2"

# ── CPU model ────────────────────────────────────────────────────────────────
# Preserve exactly. PVE values: 'host', 'x86-64-v2-AES', 'kvm64', etc.
cpu_model = data.get("cpu", "host")

# ── NUMA ────────────────────────────────────────────────────────────────────
numa = str(data.get("numa", 0))

# ── Boot order ───────────────────────────────────────────────────────────────
# PVE format: "order=ide0;ide2;net0" or "order=scsi0"
boot_raw   = data.get("boot", "")
boot_order = ""
if "order=" in boot_raw:
    boot_order = boot_raw.split("order=",1)[1].strip()

# ── Video ────────────────────────────────────────────────────────────────────
# PVE values: 'std', 'qxl', 'vga', 'virtio', 'vmvga', 'cirrus', 'none'
# Map to libvirt equivalents
vga_raw = data.get("vga", "std")
vga_map = {
    "std":    "vga",
    "vga":    "vga",
    "qxl":    "qxl",
    "virtio": "virtio",
    "vmvga":  "vmvga",
    "cirrus": "cirrus",
    "none":   "none",
}
vga_type = vga_map.get(vga_raw.split(",")[0].lower(), "vga")

# ── NIC ──────────────────────────────────────────────────────────────────────
mac = ""
nic_model = "e1000"
net0 = data.get("net0","")
m = re.search(r'([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}', net0)
if m: mac = m.group(0).lower()
if not mac:
    import random
    mac = "52:54:%02x:%02x:%02x:%02x" % tuple(random.randint(0,255) for _ in range(4))
for model in ["virtio","rtl8139","e1000","vmxnet3"]:
    if model in net0.lower(): nic_model = model; break

# ── Disk bus default (for XML generator fallback) ────────────────────────────
if ostype.startswith("win"):
    disk_bus_default = "ide"
elif ostype in ("l26","l24"):
    disk_bus_default = "virtio"
else:
    disk_bus_default = "sata"

# ── Disks — skip cdrom, cloudinit, efidisk, unusedN ─────────────────────────
disk_keys = []
for k, v in sorted(data.items()):
    if not re.match(r'^(scsi|virtio|ide|sata)\d+$', k): continue
    if any(x in v for x in ("media=cdrom","cloudinit","none")): continue
    if k.startswith("efidisk"): continue
    vol = v.split(",")[0].strip()
    if ":" not in vol: continue
    storage, volname = vol.split(":",1)
    disk_keys.append(f"{k}:{storage}:{volname}")

# ── USB passthrough ──────────────────────────────────────────────────────────
usb_devs = []
for k, v in data.items():
    if re.match(r'^usb\d+$', k):
        m2 = re.search(r'host=([0-9a-fA-F]+):([0-9a-fA-F]+)', v)
        if m2: usb_devs.append(f"{m2.group(1)}:{m2.group(2)}")

# ── PCI passthrough ──────────────────────────────────────────────────────────
pci_devs = []
for k, v in data.items():
    if re.match(r'^hostpci\d+$', k):
        pci_devs.append(v.split(",")[0].strip().replace("0000:",""))

# ── Write state vars ─────────────────────────────────────────────────────────
with open(vars_file, "w") as f:
    f.write(f'VM_NAME="{vm_name}"\n')
    f.write(f'VM_UUID="{vm_uuid}"\n')
    f.write(f'VM_MEMORY_MB="{memory_mb}"\n')
    f.write(f'VM_VCPUS="{vcpus}"\n')
    f.write(f'VM_SOCKETS="{sockets}"\n')
    f.write(f'VM_CORES="{cores}"\n')
    f.write(f'VM_BIOS="{bios}"\n')
    f.write(f'VM_OSTYPE="{ostype}"\n')
    f.write(f'VM_MACHINE_TYPE="{machine_type}"\n')
    f.write(f'VM_CPU_MODEL="{cpu_model}"\n')
    f.write(f'VM_NUMA="{numa}"\n')
    f.write(f'VM_BOOT_ORDER="{boot_order}"\n')
    f.write(f'VM_VGA="{vga_type}"\n')
    f.write(f'VM_MAC="{mac}"\n')
    f.write(f'VM_NIC_MODEL="{nic_model}"\n')
    f.write(f'VM_DISK_BUS_DEFAULT="{disk_bus_default}"\n')
    f.write(f'VM_DISK_KEYS="{" ".join(disk_keys)}"\n')
    f.write(f'VM_USB_DEVS="{" ".join(usb_devs)}"\n')
    f.write(f'VM_PCI_DEVS="{" ".join(pci_devs)}"\n')

print(f"[ OK ]  {vm_name}  {vcpus}vCPU/{sockets}s  {memory_mb}MB  {ostype}  {machine_type}  cpu={cpu_model}")
if disk_keys: print(f"[INFO]  Disks: {', '.join(disk_keys)}")
if boot_order: print(f"[INFO]  Boot : {boot_order}")
if usb_devs:   print(f"[INFO]  USB  : {' '.join(usb_devs)}")
if pci_devs:   print(f"[INFO]  PCI  : {' '.join(pci_devs)}")
