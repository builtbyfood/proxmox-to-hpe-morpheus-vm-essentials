# Proxmox to HPE VM Essentials Migration Toolkit

An automated migration toolkit for moving virtual machines from **Proxmox VE** to **HPE VM Essentials (VME)** using **Morpheus Data** as the orchestration layer.

Handles full VM migration including disks, UEFI/SeaBIOS firmware, MAC addresses, memory, USB passthrough, and PCI device passthrough — with credentials stored securely in the Morpheus Trust store.

---

## Features

- **Direct disk transfer** — `dd` pipe from Proxmox LVM directly to VME host via SSH. No NAS intermediate, no double copy.
- **Live progress** — `pv` shows transfer throughput and ETA during disk pipe.
- **UEFI support** — Auto-detects OVMF on the VME host and writes the correct loader path to libvirt XML.
- **USB passthrough** — Configures by vendor/product ID (not bus/port). Survives reboots and USB replug.
- **PCI passthrough** — Detects hostpci devices, maps IOMMU groups, attempts automatic VFIO bind on VME host.
- **Secure credentials** — Passwords fetched from Morpheus Trust store via API. Never appear in logs or process arguments.
- **Persistent state** — State file at `/var/morpheus/migration_state/{vm_id}.json` survives appliance restarts and passes all context between tasks automatically.
- **Robust placeholder detection** — Detects Morpheus placeholder disks by comparing against known migrated paths, not by filename pattern. Works with both `kvm_*` and `hvm_*` Morpheus disk naming.

---

## Architecture

```
┌─────────────────────────────────────────────────────────────────┐
│  PROXMOX HOST                                                   │
│  LVM volumes: /dev/pve/vm-105-disk-1                           │
│       │                                                         │
│       │  dd (bs=4M) | pv (progress) | ssh pipe                 │
│       ▼                                                         │
├─────────────────────────────────────────────────────────────────┤
│  VME HOST                                                       │
│  Receives raw stream -> writes to disk.raw                      │
│  qemu-img convert -> disk.qcow2                                 │
│  rm disk.raw                                                    │
│       │                                                         │
│       ▼                                                         │
│  libvirt VM (defined via virsh, managed by Morpheus)            │
└─────────────────────────────────────────────────────────────────┘
         ▲
         │  Orchestration
         │
┌────────┴────────┐
│  MORPHEUS       │
│  Appliance      │
│  (vme-manager)  │
└─────────────────┘
```

---

## Task Overview

| Task | Name | Description |
|------|------|-------------|
| 01 | VM Discovery | Connects to Proxmox API, discovers full VM config — disks, NICs, USB, PCI, NUMA. Queries Morpheus for network match. Saves state file. |
| 02 | Pre-flight Check | Validates all prerequisites. Installs sshpass/pv if missing. Confirms OVMF, storage space, LVM volumes, VME SSH, IOMMU. |
| 03 | Export and Transfer | Shuts down VM. Pipes disks directly from Proxmox LVM to VME via SSH. Converts to qcow2 on VME. |
| 04 | Provision (Manual) | Create bare VM in Morpheus targeting the VME host. Documented below — no script required. |
| 05 | Post-Provision Fixup | Replaces all Morpheus placeholder disks with migrated qcow2 files. Fixes UEFI loader, MAC, memory. Copies EFI NVRAM vars. |
| 06 | Device Passthrough | Strips all existing hostdev blocks. Injects clean USB (vendor/product) and PCI hostdev entries. Attempts VFIO bind for PCI. |
| 07 | Validate | Starts VM, runs health checks — disk sources, UEFI loader, MAC, memory, autostart, USB/PCI in XML, OVS traffic, ping. |

---

## Prerequisites

### Morpheus Appliance (vme-manager)

The Morpheus appliance runs all task scripts. Install these once:

```bash
# pip3
curl https://bootstrap.pypa.io/get-pip.py -o /tmp/get-pip.py
sudo python3 /tmp/get-pip.py --break-system-packages
sudo pip3 install virtualenv --break-system-packages

# sshpass - Method 1: Ubuntu/Debian .deb (preferred)
curl -L "http://archive.ubuntu.com/ubuntu/pool/universe/s/sshpass/sshpass_1.09-1_amd64.deb" \
  -o /tmp/sshpass.deb
sudo dpkg -i /tmp/sshpass.deb

# sshpass - Method 2: Build from source (fallback / non-amd64)
curl -L --insecure \
  "https://sourceforge.net/projects/sshpass/files/sshpass/1.09/sshpass-1.09.tar.gz" \
  -o /tmp/sshpass.tar.gz
cd /tmp && tar xzf sshpass.tar.gz && cd sshpass-1.09
./configure && make && sudo make install

# Create state directory
sudo mkdir -p /var/morpheus/migration_state
sudo chown morpheus-local:morpheus-local /var/morpheus/migration_state
```

### Proxmox Host

Task 02 auto-installs these. Manual install if needed:

```bash
# sshpass - needed to pipe disks to VME
apt-get install -y sshpass

# pv - transfer progress indicator
apt-get install -y pv
```

### VME Host

```bash
# OVMF - required for UEFI VMs only
sudo apt-get install -y ovmf

# For PCI passthrough - enable IOMMU in GRUB
# Edit /etc/default/grub:
# Intel CPU: GRUB_CMDLINE_LINUX="intel_iommu=on iommu=pt"
# AMD CPU:   GRUB_CMDLINE_LINUX="amd_iommu=on iommu=pt"
sudo update-grub
sudo reboot

# For PCI passthrough - load vfio modules on boot
echo "vfio-pci" | sudo tee /etc/modules-load.d/vfio-pci.conf
```

---

## Morpheus Setup

### Step 1 — Create Credentials

Go to **Infrastructure > Trust > Credentials > Add Credential**

Create one entry per host:

| Name | Type | Username | Password |
|------|------|----------|----------|
| proxmox-migration-creds | Username / Password | root | Proxmox root password |
| vme-host-creds | Username / Password | myuser (your VME SSH username) | VME SSH password |

After saving each, note the numeric ID from the URL — you'll use these as task inputs.

### Step 2 — Create Tasks

Go to **Provisioning > Automation > Tasks > Add Task**

For each task:
- **Type**: Python Script
- **Result Type**: Key/Value Pairs
- **Execute Target**: Local (runs on Morpheus appliance)

Paste the script content from the `tasks/` directory.

| Task Name | File |
|-----------|------|
| Proxmox to VME - Task 1 of 7 - VM Discovery | `tasks/task01_discovery.py` |
| Proxmox to VME - Task 2 of 7 - Pre-flight Check | `tasks/task02_preflight.py` |
| Proxmox to VME - Task 3 of 7 - Export and Transfer | `tasks/task03_export_transfer.py` |
| Proxmox to VME - Task 5 of 7 - Post-Provision Fixup | `tasks/task05_postprovision.py` |
| Proxmox to VME - Task 6 of 7 - Device Passthrough | `tasks/task06_passthrough.py` |
| Proxmox to VME - Task 7 of 7 - Validate | `tasks/task07_validate.py` |

### Step 3 — Create Workflow

Go to **Provisioning > Automation > Workflows > Add Workflow**

- **Type**: Operational Workflow
- Add tasks 1, 2, 3, 5, 6, 7 in order

Task 4 is a manual step — see below.

---

## Input Reference

Inputs are set as **Custom Options** when executing the workflow against a server/instance.

### Tasks 01 and 02

| Input | Required | Description |
|-------|----------|-------------|
| `proxmox_host` | Yes | Proxmox hostname or IP (e.g. `10.0.0.10`) |
| `proxmox_user` | Yes | Proxmox API user (e.g. `root@pam`) |
| `proxmox_credential_id` | Yes | Morpheus credential ID for Proxmox |
| `proxmox_node` | Yes | Proxmox node name (e.g. `pve`, `node1`) |
| `vm_id` | Yes | Proxmox VM ID to migrate (e.g. `100`) |
| `morpheus_cloud_name` | No | Filter network search to specific Morpheus cloud |
| `vme_host` | Yes | Target VME host IP or hostname |
| `vme_credential_id` | Yes | Morpheus credential ID for VME host SSH |
| `vme_storage_path` | No | Storage path on VME (default: `/var/morpheus/kvm/local`) |
| `morpheus_network_id` | No | Network ID from Task 01 output, or `manual` |

### Task 03

| Input | Required | Description |
|-------|----------|-------------|
| `vm_id` | Yes | VM ID (state carries all other values forward) |
| `shutdown_timeout` | No | Graceful shutdown wait in seconds (default: `90`) |
| `proxmox_vg` | No | LVM volume group on Proxmox (default: `pve`) |

### Tasks 05, 06, 07

| Input | Required | Description |
|-------|----------|-------------|
| `vm_id` | Yes | VM ID (all other context loaded from state file) |
| `vm_ip` | No | VM IP address for ping test (Task 07 only) |

> **Note:** After Task 02 runs, the state file at `/var/morpheus/migration_state/{vm_id}.json`
> carries all values forward automatically — host addresses, credential IDs, storage paths,
> VM config, disk paths, and network info. Tasks 05, 06, and 07 only need `vm_id`.

---

## Task 04 — Manual Provision in Morpheus

After Task 03 completes successfully:

1. Go to **Provisioning > Instances > Add**
2. Select your VME cloud targeting the correct VME host
3. Set the instance name **exactly** as shown in the Task 03 output (e.g. `myvm01`)
4. Set CPU cores and memory to match source VM values shown in Task 01 report
5. Add one placeholder disk (any size — will be replaced by Task 05)
6. Select the correct network/VLAN
7. **Do NOT start the VM** after provisioning completes
8. Once Morpheus shows the VM as provisioned (stopped), run Task 05

---

## Credential Security

Credentials are never stored in task inputs or written to logs.

- Passwords are fetched live from Morpheus Trust store via `GET /api/credentials/{id}`
- Passed to `sshpass` via the `SSHPASS` environment variable (not process arguments)
- Not visible in process lists (`ps aux`) or Morpheus task output logs
- State file stores credential IDs only — never usernames or passwords

---

## USB Passthrough Notes

Task 06 configures USB passthrough by **vendor/product ID only** — no bus or port pinning. This means:

- Devices are found regardless of which USB port they are plugged into
- Devices survive host reboots without needing XML updates
- Multiple devices with the same VID:PID are all passed through

**Important:** libvirt will refuse to start the VM if any USB device listed in the XML is not physically present on the VME host at start time. Ensure all USB devices are plugged into the VME host before running Task 07.

Known USB device IDs are pre-mapped to friendly names in Tasks 01 and 06. To add your own devices, add entries to the `USB_DEVICE_NAMES` dict at the top of those files.

---

## PCI Passthrough Notes

Task 01 discovers `hostpci*` entries from the Proxmox VM config and maps them to IOMMU groups on the Proxmox host.

Task 06 attempts to automatically bind each PCI device to `vfio-pci` on the VME host. If auto-bind fails, the task prints the manual command and continues — the XML is still patched.

IOMMU must be enabled in GRUB on the VME host before PCI passthrough will work. See Prerequisites above.

---

## Troubleshooting

### VM won't start — USB device not found
```
error: internal error: Did not find USB device 0bda:2832
```
The device is not physically present on the VME host, or the XML still has address-based passthrough (`bus='1' device='3'`).

Check: `lsusb | grep <vendor_id>`

Fix address-based XML:
```bash
sudo virsh dumpxml --inactive <vmname> > ~/fix.xml
nano ~/fix.xml
# Remove <address bus='X' device='Y'/> from inside <source> block
sudo virsh define ~/fix.xml
```

### VM shows SeaBIOS but source was UEFI
Task 05 writes the OVMF loader automatically. If it's missing, check:
```bash
sudo virsh dumpxml <vmname> | grep -A8 '<os>'
```
Should contain `<loader readonly='yes' type='pflash'>` and `<nvram>` lines.
If missing, re-run Task 05.

### Morpheus placeholder disk still present
Task 05 detects placeholders by comparing disk source paths against known migrated filenames. If it missed one, edit manually:
```bash
sudo virsh dumpxml --inactive <vmname> > ~/fix.xml
nano ~/fix.xml
# Remove disk block pointing to kvm_* or hvm_* file
# Ensure boot disk points to *-boot.qcow2
sudo virsh define ~/fix.xml
```

### Boot fails — no bootable device
Check disk order in XML. Boot disk must be `vda`. Check `<os>` section does not have `<boot order='1'/>` conflicting with per-device boot elements:
```bash
sudo virsh dumpxml <vmname> | grep -E 'boot|source file'
sudo virsh dumpxml <vmname> | grep -A10 '<os>'
```

### Morpheus migration error — networkServer null
The target VME host does not have the same OVS bridge/network mapped in Morpheus as the source host. Check OVS bridges on both hosts:
```bash
sudo ovs-vsctl list-br
```
Ensure the VLAN bridge exists on the target host and is registered in the Morpheus cloud config.

### Transfer timeout
Default transfer timeout is 4 hours. For very large disks, increase by setting `shutdown_timeout` input or adjust the `timeout=14400` value in `pipe_disk_to_vme()` in Task 03.

---

## File Structure

```
proxmox-vme-migration/
├── README.md                          This file
├── LICENSE                            MIT License
├── .gitignore
├── tasks/
│   ├── task01_discovery.py            VM discovery and state initialization
│   ├── task02_preflight.py            Prerequisite checks and tool installation
│   ├── task03_export_transfer.py      Disk export and direct transfer to VME
│   ├── task05_postprovision.py        XML patching after Morpheus provision
│   ├── task06_passthrough.py          USB and PCI passthrough configuration
│   └── task07_validate.py             Post-migration validation
└── docs/
    ├── morpheus-setup.md              Detailed Morpheus configuration steps
    ├── prerequisites.md               Full prerequisites and install commands
    └── known-issues.md                Known issues and workarounds
```

---

## Contributing

Pull requests welcome. Please test against a non-production VM before submitting changes to migration logic.

When reporting issues, include:
- Proxmox VE version
- HPE VME version
- Morpheus version
- Task output log (sanitize any IPs or credentials)

---

## License

MIT License — see [LICENSE](LICENSE)
