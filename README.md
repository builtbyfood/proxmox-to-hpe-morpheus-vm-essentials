# pve-to-vme

Migrate virtual machines from **Proxmox VE** to **HPE VM Essentials (VME)**
or any KVM/libvirt host. Four bash scripts that run directly on the
destination VME host — no Morpheus Python tasks required, no agents,
no middleware.

Two migration paths are supported:

- **Live migration** — stream disks directly from a running Proxmox cluster
- **Backup restoration** — restore from a Proxmox `.vma` / `.vma.zst` backup file

---

## Credits & Dependencies

### vma-extractor
The backup restoration path (`01b` / `02b`) uses **[vma-extractor](https://github.com/jancc/vma-extractor)** by Jan Christoph Uhde, a pure Python3 implementation of the Proxmox VMA backup format reader.

- **No binary dependencies** — pure Python3, works on any Linux system with python3 installed
- **No Proxmox packages needed** — no GlusterFS, no pve-qemu-kvm, no apt repo changes
- **Downloaded automatically** by `setup_vma.sh` into the script directory
- License: Zlib

The tool is downloaded once to `./vma-extractor.py` and can be removed with `./setup_vma.sh --cleanup`.

---

## Extraction Notes

### Storage and Performance

The backup restoration process involves three sequential steps, each with different storage requirements:

| Step | Operation | Where | Size |
|------|-----------|--------|------|
| 1 | Decompress `.vma.zst` → `.vma` | **Local recommended** | ~3× compressed size |
| 2 | `vma-extractor` → raw disk files | Destination datastore | Same as original VM disks |
| 3 | `qemu-img convert` raw → qcow2 | Destination datastore | Similar to raw |

**NFS mount options matter:**
- NFS mounted with `sync` — decompression writes every byte twice, extremely slow
- NFS mounted with `async` — normal speed, comparable to local writes
- Check your mount: `mount | grep <your-nfs-path>`

**Recommended approach** (used by the scripts):
```bash
# Step 1 — Decompress to local temp (fast, avoids NFS sync overhead)
sudo zstd -d /mnt/pve-backup/vzdump-qemu-100-2026_04_12.vma.zst \
           -o /var/tmp/pve_to_vme_100_decomp.vma

# Step 2 — Extract to VM destination (vma-extractor creates the extract/ subdir)
sudo python3 ./vma-extractor.py \
    /var/tmp/pve_to_vme_100_decomp.vma \
    /mnt/datastore/homeassistant/extract

# Step 3 — Move disks out of extract/ subdir
mv /mnt/datastore/homeassistant/extract/disk-drive-*.raw \
   /mnt/datastore/homeassistant/

# Step 4 — Convert raw → qcow2
qemu-img convert -f raw -O qcow2 -o compression_type=zlib \
    /mnt/datastore/homeassistant/disk-drive-ide0.raw \
    /mnt/datastore/homeassistant/homeassistant_disk0.qcow2

# Cleanup
rm -f /var/tmp/pve_to_vme_100_decomp.vma
rm -f /mnt/datastore/homeassistant/disk-drive-*.raw
```

**Notes:**
- `vma-extractor` requires a **non-existent** target directory — it creates it itself
- `sudo` is required if writing to directories owned by root (NFS datastores, /var/tmp)
- EFI firmware disks (`disk-drive-efidisk0.raw`) are skipped — OVMF handles this on VME
- The scripts handle all of the above automatically


## Background

This toolkit was developed through real-world trial and error migrating
production VMs from a Proxmox cluster to HPE VM Essentials. The key lessons
that shaped it:

**Why not `virsh migrate` or `virt-v2v`?**
Both tools require clean libvirt socket access to the Proxmox host. Proxmox
exposes its internal libvirt instance via `qemu+ssh`, but `netcat-openbsd`
is required on the destination (Ubuntu ships `netcat-traditional` which lacks
the `-U` flag), and Proxmox's libvirt instance manages PVE infrastructure
rather than guest VMs directly. In practice these tools fail in most
PVE→VME scenarios.

**Why not stream via `qemu-img convert`?**
ZFS zvols and LVM-thin volumes on Proxmox do not stream reliably via
`qemu-img convert ... /dev/stdout`. Direct `dd` from the block device
works. NFS-backed qcow2 files transfer fastest via `scp` directly.

**XML generation from scratch — never patch:**
Every attempt to modify Morpheus-generated libvirt XML failed due to
placeholder disks, PCI address conflicts, and bus type mismatches.
The only reliable approach is generating 100% fresh XML from the Proxmox
VM config as the source of truth.

---

## File overview

### Cold migration
| File | Purpose |
|---|---|
| `01_discover.sh` | PVE API discovery, power check, disk resolution, state file |
| `02_transfer.sh` | Disk transfer with snapshot chain detection |
| `03_define.sh` | Generate libvirt XML + virsh define |
| `04_validate.sh` | Verify, optionally start, optionally register in Morpheus |

### Backup restoration
| File | Purpose |
|---|---|
| `setup_vma.sh` | One-time vma tool setup (local / remote / source) |
| `01b_discover_backup.sh` | Discover VM config from .vma/.vma.zst backup |
| `02b_transfer_backup.sh` | Extract disks from VMA backup |

### Shared (used by both paths)
| File | Purpose |
|---|---|
| `gen_xml.py` | libvirt XML builder — called by `03_define.sh` |
| `parse_config.py` | Parses Proxmox VM config JSON — called by `01_discover.sh` |
| `parse_vma_config.py` | Converts vma config output to JSON — called by `01b` |

`03_define.sh` and `04_validate.sh` are **identical** for both paths — they
work from the state file regardless of how the disk was obtained.

---

## Requirements

### On the VME/KVM destination host

```bash
# Check what is installed
which curl ssh qemu-img python3

# Install anything missing (01_discover.sh does this automatically)
sudo apt-get install -y curl qemu-utils python3
```

### SSH key auth from VME host to Proxmox

The scripts detect your SSH key automatically — checking root's key first,
then the invoking user's key when running via `sudo`.

If no key exists yet:
```bash
ssh-keygen -t ed25519 -f ~/.ssh/id_ed25519 -N ""
ssh-copy-id root@<proxmox-node-ip>
```

Copy to every Proxmox node — a VM's disk may live on a different node
than where the VM is defined:
```bash
ssh-copy-id root@<pve-node-1-ip>
ssh-copy-id root@<pve-node-2-ip>
```

### Proxmox API token (cold migration)

Create once on Proxmox and save the secret:

```bash
pveum user token add root@pam migration --privsep=0
pveum aclmod / -token 'root@pam!migration' -role PVEAuditor
pveum aclmod / -token 'root@pam!migration' -role PVEVMAdmin
```

Token ID: `root@pam!migration`
Token secret: UUID string printed after creation — only shown once.

Test it (use single quotes — the `!` triggers bash history expansion):
```bash
curl -sk \
  -H 'Authorization: PVEAPIToken=root@pam!migration=<secret>' \
  https://<proxmox-ip>:8006/api2/json/nodes \
  | python3 -m json.tool
```

### Finding your VME datastore path

```bash
# List mounted datastores
df -h | grep -v tmpfs

# NFS-backed datastores
mount | grep nfs

# Check what path existing VMs use
sudo virsh dumpxml <existing-vm> | grep "<source file="
# The directory component is your datastore root
```

---

## Cold migration

### Quick start

```bash
chmod +x *.sh
sudo ./01_discover.sh          # prompts for all inputs
sudo ./02_transfer.sh <vm_id>
sudo ./03_define.sh <vm_id> [bridge]
sudo ./04_validate.sh <vm_id>
```

### Automated mode

```bash
export PVE_HOST=10.0.0.10
export PVE_NODE=pve1
export PVE_VM_ID=100
export PVE_TOKEN_ID="root@pam!migration"
export PVE_TOKEN_SECRET="xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx"
export VME_DEST_PATH="/mnt/your-datastore"
export PVE_SHUTDOWN=true
export START_VM=false

sudo ./01_discover.sh --auto
sudo ./02_transfer.sh 100
sudo ./03_define.sh 100
sudo ./04_validate.sh 100
```

### What each script does

**`01_discover.sh`**
- Queries Proxmox REST API for full VM config (CPU, RAM, BIOS, disks, NICs, passthrough)
- Resolves disk paths via storage API — falls back to `pvesm path` over SSH for
  LVM-thin and ZFS
- If disk not found on specified node, automatically searches all cluster nodes
- Checks VM power state — optionally sends graceful ACPI shutdown (polls 120s)
- Checks destination space (requires 2× disk size: raw temp + qcow2)
- Detects OVMF firmware paths for UEFI VMs
- Prompts: shutdown if running, virtio injection, start after migration
- Writes `/var/tmp/pve-migration/vm<id>.env`

**`02_transfer.sh`**

Transfer method is auto-selected per disk:

| Storage type | Detection | Method |
|---|---|---|
| NFS/dir qcow2 | path ends `.qcow2` | snapshot chain check → `scp` |
| LVM-thin | path is `/dev/...` | `dd` pipe → raw → `qemu-img convert` |
| ZFS zvol | path is `/dev/zvol/...` | `dd` pipe → raw → `qemu-img convert` |
| Directory raw | non-qcow2 file | `qemu-img convert` pipe |

**Snapshot chain detection:**
Proxmox VM snapshots create qcow2 overlay chains. Copying only the top
layer produces a broken disk. `02_transfer.sh` checks for backing files
via `qemu-img info` before any copy. If a chain is detected:
- Reports the chain structure
- Checks available temp space on Proxmox
- Flattens all layers into a single qcow2 on Proxmox using `qemu-img convert`
- Transfers the flattened file
- Cleans up the temp file on Proxmox

LVM-thin and ZFS are not affected — block devices have no backing file chains.
`vzdump` backup files are always fully flattened regardless of VM snapshots.

**`03_define.sh`**

Generates clean libvirt XML from the state file and runs `virsh define`.
Key conversion rules:

| Proxmox config | VME libvirt XML |
|---|---|
| `ostype: win*` | `machine='pc-i440fx-6.2'` (q35 breaks IDE) |
| `ostype: l26/l24` | `machine='pc-q35-6.2'` |
| `ide0:` disk | `bus='ide'` + `<controller type='ide' index='0'/>` |
| `scsi0:` disk | `bus='sata'` (no virtio-scsi driver needed) |
| `virtio0:` disk | `bus='virtio'` |
| `net0: rtl8139=` | `<model type='rtl8139'/>` (preserved exactly) |
| `net0: virtio=` | `<model type='virtio'/>` (preserved exactly) |
| Any bridge | `<virtualport type='openvswitch'/>` (VME uses OVS) |
| `usb0: host=VVVV:PPPP` | USB hostdev by vendor:product (no bus/port) |
| PCI device present | PCI hostdev included |
| PCI device absent | Kept as XML comment — uncomment when VM moves to correct host |
| All PCI slot assignments | **None** — libvirt auto-assigns everything |

**Critical:** No `<address>` tags on disk or NIC elements. libvirt
auto-assigns PCI slots. Manually specified addresses conflict when
changing bus types and were the root cause of every XML failure in
naive migration attempts.

**`04_validate.sh`**
- Verifies domain is defined, disk files present and valid
- Checks NVRAM for UEFI VMs
- Reports PCI device availability (informational — non-fatal)
- Checks USB device presence (informational — non-fatal)
- Optionally starts VM
- Prints VNC display and console commands
- Shows Morpheus registration instructions
- If vma was locally installed, shows cleanup command

---

## Backup restoration

Use this path when:
- The source VM is still running and cannot be shut down
- The disk is on unavailable storage (dead ZFS pool, decommissioned node)
- The Proxmox node is gone but backups survived
- You want to restore from a specific point-in-time backup

### Backup file format

Proxmox `vzdump` backups are stored as:
```
vzdump-qemu-<vmid>-<YYYY>_<MM>_<DD>-<HH>_<MM>_<SS>.vma.zst
```

All three vzdump modes (stop, suspend, snapshot) produce the same `.vma.zst`
format. The backup always contains a fully consistent disk image — snapshot-mode
backups may require a filesystem check on first boot (same as an unclean
shutdown), but the disk image itself is complete.

### vma extraction methods

The `vma` tool is required to read `.vma` / `.vma.zst` files. It is part of
`pve-qemu-kvm` which is not in Ubuntu/Debian repos. Three options are provided:

| Method | How it works | Best for |
|---|---|---|
| **local** | Copy vma binary + library from Proxmox to this host | Multiple restores, fastest |
| **remote** | vma stays on Proxmox, streams output over SSH | Single-use, prefer not to copy binaries |
| **source** | Compile vma from Proxmox open source repo | Maximum transparency, no binary copying |

The method is chosen during `01b_discover_backup.sh` and saved to
`/etc/pve-to-vme-backup.conf`. Subsequent runs skip the question.

### Backup restoration flow

**Step 1 — Mount the backup share (recommended)**

For the fastest restore, mount the Proxmox backup NFS share on the VME host.
This allows `vma extract` to run entirely locally with no Proxmox SSH needed.

```bash
# Find available NFS exports from your NAS
showmount -e <nas-ip>

# Mount the backup share
sudo mkdir -p /mnt/pve-backup
sudo mount -t nfs <nas-ip>:<export-path> /mnt/pve-backup

# Add to /etc/fstab for persistence
echo "<nas-ip>:<path>  /mnt/pve-backup  nfs  ro,_netdev  0  0" \
  | sudo tee -a /etc/fstab
```

If the backup share is on the same NAS as your VME datastore, mounting it
locally means `vma extract` reads and writes entirely within the NAS — no
data traverses the network.

> **Note:** `setup_vma.sh` can mount the share during setup, but it is
> recommended to mount it manually first to verify connectivity and export
> paths before running the migration.

**Step 2 — Run backup discovery**

```bash
sudo ./01b_discover_backup.sh
```

On first run this prompts for the vma extraction method and calls
`setup_vma.sh` automatically. Subsequent runs skip setup if the config
is already saved.

Prompts:
- vma extraction method (local / remote / source) — first run only
- VM ID to restore
- Backup source (mount point auto-discover, or direct file path)
- Backup selection (auto-selects latest, offers numbered list if multiple)
- Destination datastore path
- Start VM after migration (y/N)
- Virtio driver injection for Windows (y/N)

**Backup path input — flexible handling:**

The script accepts several path formats for the backup source:

| What you enter | How it is handled |
|---|---|
| Full path to a `.vma.zst` file | Used directly |
| Directory containing `.vma.zst` files | Searches inside, auto-selects latest for VM ID |
| Directory with a `dump/` subdirectory | Searches `dump/` automatically |
| NFS mount exported directly at dump level | Searches the mount root (no `dump/` assumed) |

If no matching backup is found, the script lists everything in the
searched directory so you can identify the correct path.

**NFS mount exported at dump level:**
Some NAS/NFS configurations export the backup share directly at the
`dump/` level rather than at the parent. For example:

```
NFS export: /volume/backups/pve.backup/.data
            (files are directly here, no dump/ subdir)
Mount on VME: sudo mount -t nfs <nas>:/volume/.../pve.backup/.data /mnt/pve-backup
```

In this case, passing `/mnt/pve-backup` as the mount point works correctly —
the script detects there is no `dump/` subdirectory and searches the mount
root directly.

**Step 3 — Extract disks**

```bash
sudo ./02b_transfer_backup.sh <vm_id>
```

Extracts each disk from the VMA backup using `vma extract`, converts raw
output to qcow2 via `qemu-img convert`.

For remote method, streams extraction output over SSH from Proxmox.
For local/source methods, extraction runs entirely on the VME host.

**Step 4 — Define and validate**

```bash
sudo ./03_define.sh <vm_id> <bridge>
sudo ./04_validate.sh <vm_id>
```

Identical to the cold migration flow.

### Cleanup after backup restore

If vma was installed locally (method: local or source) and is no longer needed:

```bash
sudo ./setup_vma.sh --cleanup
```

Removes the vma binary, library, config file, and optionally unmounts the
backup share and removes the fstab entry.

### setup_vma.sh reference

```bash
# First-time setup (called automatically by 01b_discover_backup.sh)
sudo ./setup_vma.sh --method=local  <proxmox-ip>
sudo ./setup_vma.sh --method=remote <proxmox-ip>
sudo ./setup_vma.sh --method=source

# Check current status
sudo ./setup_vma.sh --status

# Remove everything
sudo ./setup_vma.sh --cleanup
```

---

## Finding the OVS bridge name

VME uses Open vSwitch for networking:

```bash
sudo ovs-vsctl list-br
# Common names: vlan210, vlan211, vmtrunk

# Or check what existing VMs use
sudo virsh dumpxml <existing-vm> | grep "source bridge"
```

Pass as the second argument to `03_define.sh`:
```bash
sudo ./03_define.sh 100 vlan210
```

If omitted, `03_define.sh` auto-detects from the first running VM on the host.

---

## Disk not found on specified Proxmox node

A VM defined on one node may have its disk on another — this happens when nodes
are decommissioned, VMs are evacuated without moving storage, or shared storage
is only configured on certain nodes.

`01_discover.sh` handles this automatically: if `pvesm path` fails on the
specified node, it queries the cluster node list from the Proxmox API and
tries each node in turn until the disk is found. The correct node IP is
saved as `DISK_NODE` in the state file and used by `02_transfer.sh`.

---

## PCI passthrough on interim hosts

When migrating a VM temporarily (e.g. to free a host for OS reinstall) where
the destination host does not have the required PCI device:

`03_define.sh` detects missing PCI devices and prompts:
```
[WARN] These PCI devices are NOT present on this host: 01:00.0
       This is normal when temporarily migrating to an interim host.

Include PCI devices in XML (commented out, preserved for later)? (Y/n):
```

Answering Y (default) keeps the device configuration as an XML comment:
```xml
<!-- PCI 01:00.0 not present on this host - uncomment when available
    <hostdev mode='subsystem' type='pci' managed='yes'>
      ...
    </hostdev>
-->
```

`virsh define` succeeds and the VM starts normally. When the VM moves to its
permanent host with the device available, remove the `<!-- -->` comment tags
and run `virsh define --redefine`.

---

## Adding to Morpheus after migration

VMs defined via `virsh define` are not automatically managed by Morpheus.

**Infrastructure → Clouds → [your KVM cloud] → VMs**
Find the VM → **Actions → Make Managed**

---

## State file

`/var/tmp/pve-migration/vm<id>.env` — bash-sourceable `KEY="VALUE"` format.

```bash
# Inspect at any point
cat /var/tmp/pve-migration/vm100.env

# Resume from a specific step after fixing an issue
sudo ./03_define.sh 100
```

The PVE API token secret is **never** written to the state file.

---

## Troubleshooting

**`bash: !migration=...: event not found`**
The `!` in PVE token IDs triggers bash history expansion.
Always use single quotes in curl: `-H 'Authorization: PVEAPIToken=...'`
The scripts handle this internally via `set +H`.

**SSH prompts for password despite key setup**
When running via `sudo`, root's SSH key is checked first. If root has no key,
the scripts fall back to the invoking user's key via `$SUDO_USER`.
To fix permanently: `sudo ssh-copy-id root@<proxmox-ip>`

**`pvesm path` returns a path but device doesn't exist**
The storage pool (ZFS or LVM) is on a different Proxmox node.
`01_discover.sh` searches all cluster nodes automatically.
If still failing: `ssh root@pveX 'zpool list'` or `pvesm status` to find
which node has the storage active.

**`virsh define` fails with address conflict**
The XML has `<address>` tags conflicting with the bus type.
Delete the XML and re-run `03_define.sh` to generate a clean one.

**Windows VM boots to recovery / no disk found**
The disk bus changed. `gen_xml.py` preserves the original PVE disk key
(ide0→ide, scsi0→sata, virtio0→virtio). Check `VM_DISK_KEYS_ORDERED` in
the state file matches the Proxmox config.

**Windows VM — no disk with virtio bus**
Windows lacks the virtio storage driver. Set `OFFER_VIRTIO=true` to inject
drivers offline, or the XML bus will default to `sata` for scsi disks which
works without additional drivers.

**VM fails to start after define (UEFI)**
Check `<vm_name>_VARS.fd` exists in the destination directory.
If missing:
```bash
sudo cp /usr/share/OVMF/OVMF_VARS_4M.fd <dest_dir>/<vm_name>_VARS.fd
```

**Snapshot chain detected — not enough space on Proxmox to flatten**
`02_transfer.sh` will prompt for a custom temp path on Proxmox.
A mounted NFS datastore usually has more space than `/tmp`.
Alternatively, flatten manually first:
```bash
ssh root@<pve-node> \
  "qemu-img convert -f qcow2 -O qcow2 \
   /path/to/vm-disk.qcow2 /tmp/vm-disk-flat.qcow2"
```
Then set `BACKUP_FILE` or transfer the flattened file directly.

**vma extraction fails**
- For `local` method: verify `vma` works — `vma 2>&1 | head -3`
- For `remote` method: verify SSH to Proxmox and that vma works there
- For `source` method: check build completed — `which vma`
- Re-run setup: `sudo ./setup_vma.sh --method=<method> <proxmox-ip>`

**vma crashes with `Trace/breakpoint trap`**
The vma binary version on Proxmox is incompatible with the current kernel or
QEMU version on that node. Try a different Proxmox node, or use
`--method=source` to build a compatible version locally.

---

## Changelog

### v4.1
- Backup restoration path added (01b, 02b, setup_vma.sh)
- vma extraction: three methods (local / remote / source)
- Method selection integrated into 01b_discover_backup.sh discovery flow
- setup_vma.sh called automatically from 01b — not a separate manual step
- setup_vma.sh --cleanup removes binary, library, config, mount (optional)
- 04_validate.sh shows cleanup hint only when vma is locally installed
- Snapshot chain detection in 02_transfer.sh — auto-flattens on Proxmox
- Same-NAS detection planned for v4.2 (local cp instead of scp)

### v4.0
- Full bash-first rewrite
- PVE REST API for discovery, power management, disk path resolution
- Cluster-aware disk node detection
- SSH key auto-detection (root key → sudo user key fallback)
- Transfer method auto-selected per disk type
- XML generation from scratch via gen_xml.py
- parse_config.py separates config parsing from bash
- Preserves original PVE disk bus and NIC model exactly
- OVS virtualport always included
- No address tags in generated XML
- PCI passthrough: available included, unavailable as XML comment
- Virtio driver injection via libguestfs-tools (optional)
- Multi-disk support with per-bus device naming
- Skips unusedN disk entries
- Interactive and --auto modes

### v3.0
- Morpheus Python workflow with option lists (superseded by v4)

### v1-2
- Earlier Morpheus workflow iterations (superseded)
