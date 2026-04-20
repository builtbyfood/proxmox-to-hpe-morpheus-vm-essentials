# Changelog

## [4.3.0] - 2026-04-19

### Added
- **Boot disk selection** — `03_define.sh` now prompts which disk to boot from
  when multiple disks are present. Generates `<boot order='1'/>` on the selected
  disk instead of the generic `<boot dev='hd'/>` os element (which OVMF ignores
  when the first disk has no bootloader).
- **vma-extractor integration** — backup restoration now uses the pure Python3
  `vma-extractor` tool (github.com/jancc/vma-extractor) instead of the Proxmox
  `vma` binary. No GlusterFS, no Proxmox packages, no binary deps required.
- **`setup_vma.sh` simplified** — downloads `vma-extractor.py` into the script
  directory. No sudo, no system-wide install, no chasing files. `--cleanup`
  removes it when done.
- **Storage guidance in `02b`** — detects NFS sync mounts and warns user,
  shows available space on common temp locations, prompts for temp extraction
  path with sane default.
- **VM rename** — both `01_discover.sh` and `01b_discover_backup.sh` now prompt
  for an optional different name on VME. Useful for test restores, DR, or
  parallel instances alongside the original.
- **README credits** — vma-extractor credited with link, manual extraction
  commands documented, NFS performance guidance added.

### Fixed
- `<boot dev='hd'/>` and `<boot order='1'/>` cannot coexist in libvirt XML —
  `gen_xml.py` now only emits one or the other based on whether a per-disk boot
  override is set.
- `02b_transfer_backup.sh` — extraction dir is now `DEST_DIR/extract/` (a
  new subdir vma-extractor creates itself). Disk files are moved up one level
  after extraction, extract/ subdir removed.
- vma-extractor names files `drive-ide0` not `disk-drive-ide0.raw` — all
  filename patterns in `02b` updated to match.
- DEST_DIR not existing caused `ls *.qcow2` glob to fail under `set -e` —
  guarded with `[[ -d "${DEST_DIR}" ]]` check.

### Migration flow (backup restore path) — confirmed working
```
1. 01b_discover_backup.sh   — pick VM, pick backup, rename optional
2. setup_vma.sh             — download vma-extractor.py (once)
3. zstd -d backup.vma.zst   — decompress locally (fast)
4. python3 vma-extractor.py — extract disks to DEST_DIR/extract/
5. mv drive-ide*.raw        — move disks to DEST_DIR/
6. qemu-img convert         — raw → qcow2
7. 03_define.sh             — generate XML, select boot disk
8. cp OVMF_VARS_4M.fd       — copy NVRAM template
9. virsh start              — boot VM
```

### Production tested
- homeassistant01 (VM 100) — April 2026
- Source: Proxmox backup `.vma.zst`, April 12 snapshot
- Disks: ide0 (32G sparse), ide1 (32G HA OS)
- USB: 2× 10c4:ea60 Zigbee (address-based), 1× 0a5c:21e8 Bluetooth
- Machine: pc-q35-6.2, OVMF, 9216MB, 2vCPU
- Result: Booted clean, all services up, Zigbee working, no corruption

## [4.2.0] - 2026-04-18

### Fixed — gen_xml.py
- `<name>` tag was being truncated to `<n>` in Python 3.12 — fixed with
  VMNAME_OPEN/VMNAME_CLOSE placeholder swap on file write
- Duplicate USB hostdev entries now deduplicated — libvirt rejects identical
  vendor:product pairs; only first occurrence included with warning
- `ide` bus on `q35` machine type now auto-converts to `sata` (q35 has no
  IDE controller — QEMU/KVM hardware constraint, not a choice)
- `sed` state file updates replaced with `grep+printf` — sed `|` delimiter
  conflicted with `|`-separated DEST_DISK_LIST paths

### Fixed — parse_config.py
- Now extracts all PVE config fields faithfully: CPU model, machine type
  (exact version preserved), boot order, VGA type, socket/core topology,
  NUMA setting
- Machine type preserved exactly from PVE config (pc-q35, pc-i440fx-10.1,
  etc.) — no forced downgrade to 6.2
- CPU model: `host` → `host-passthrough`, named models → `host-model`
- Boot order mapped from PVE device names to libvirt boot device types
- Clock offset: utc for Linux, localtime + hypervclock for Windows
- QXL video reproduced with correct RAM/VRAM attributes
- efidisk skipped from disk list (recreated from OVMF on VME)

### Fixed — 02b_transfer_backup.sh
- `vma` cannot read from a pipe or `.zst` files directly — all three
  operations (config, list, extract) require a seekable uncompressed file
- Decompression now uses `zstd -d -o <file>` to write a temp `.vma` before
  any vma operation
- Extraction runs on Proxmox (where vma works and backup already lives)
  via `nohup` + poll pattern to survive SSH timeouts on large VMs
- Fixed-name extraction subdir (`pve_to_vme_<vmid>`) instead of timestamp —
  consistent across re-runs, old failed dirs cleaned up automatically
- Existing qcow2 detection: if disks already in DEST_DIR, offer to skip
  re-extraction
- `exec > >(tee)` instead of `exec >>` — errors now visible on terminal
- ERR trap added for line-number reporting on unexpected exits
- SSH `ServerAliveInterval` tuned: short for quick commands, long for
  extraction polling

### Fixed — 01b_discover_backup.sh
- Config read now decompresses only first 32MB (config is in VMA header)
  instead of full backup — discovery is near-instant for large backups
- Warns before overwriting state file when DEST_DISKS already populated
- Backup path handling: accepts direct file, directory, directory+dump/,
  or NFS mount exported directly at dump level
- `VM_DISK_KEYS_ORDERED` now pipe-separated (was space-separated, broke
  gen_xml.py disk key parsing)
- `set -o errtrace` + ERR trap for silent exit debugging

### Fixed — 01_discover.sh / all scripts
- `exec >> log 2>&1` → `exec > >(tee -a log) 2>&1` across all scripts —
  errors now always visible on terminal AND in log
- State dir created with `chmod 777` so sudo and non-sudo runs share it
- `set +H` to prevent `!` in PVE token IDs triggering bash history expansion

### Added — USB passthrough
- Duplicate vendor:product USB devices (e.g. two identical Zigbee sticks)
  documented as requiring address-based passthrough in the XML
  `<address bus='X' device='Y'/>` instead of vendor:product

### Known issues / planned
- Same-NAS local copy optimization for backup share (v4.3)
- Network config migration (netplan MAC-based matching injection) (v4.3)
- vma extract on Proxmox requires zstd decompression first — cannot pipe

## [4.1.0] - 2026-04-18

### Live migration (01/02/03/04)
- SSH key auto-detection (root key → sudo user key via $SUDO_USER fallback)
- set +H in all scripts — prevents bash history expansion of ! in PVE token IDs
- exec > >(tee -a "$LOG_FILE") 2>&1 — output goes to both terminal and log (was silent)
- ERR trap with line number reporting on unexpected exits
- Snapshot chain detection in 02_transfer.sh — auto-flattens qcow2 backing chains on Proxmox
- State file updates use grep+printf instead of sed — avoids | delimiter conflicts in paths
- START_VM prompt in 01_discover.sh — honoured by 04_validate.sh from state file
- Cluster-aware disk node detection — searches all cluster nodes when disk not on specified node

### XML generation (gen_xml.py / parse_config.py)
- Faithful PVE config preservation — no assumptions, no silent defaults
- Machine type preserved exactly (pc-q35, pc-i440fx-10.1, etc.)
- CPU model preserved (host → host-passthrough, x86-64-v2-AES → host-model, etc.)
- Boot order preserved from PVE config (ide0;net0 → multiple <boot dev/> elements)
- Video adapter preserved (qxl → full QXL element, virtio → virtio model, etc.)
- Clock offset: utc for Linux, localtime + hypervclock for Windows
- ide bus on q35 → sata (QEMU hardware constraint, q35 has no IDE controller)
- USB deduplication — identical vendor:product pairs deduplicated with warning
- VMNAME_OPEN/VMNAME_CLOSE placeholder fix for Python 3.12 name tag truncation
- scsi disks → scsi bus with virtio-scsi controller (was incorrectly mapping to sata)
- PCI passthrough: unavailable devices kept as XML comments for interim host migrations
- parse_config.py now extracts: VM_CPU_MODEL, VM_MACHINE_TYPE (exact), VM_BOOT_ORDER,
  VM_VGA, VM_SOCKETS, VM_CORES, VM_NUMA

### Backup restoration (setup_vma.sh / 01b / 02b)
- setup_vma.sh: three methods (local/remote/source), --status, --cleanup
- Method selection integrated into 01b discovery flow — not a separate manual step
- .zst decompression: decompress to temp file first (vma cannot read from pipe)
- vma extract: fixed target dir must not exist — auto-cleanup of stale dirs
- Extraction naming: fixed subdir (pve_to_vme_<id>) not timestamp — re-runs find same dir
- Extract on Proxmox, read results via shared NFS mount (no scp needed)
- nohup + poll pattern for vma extract — survives SSH timeout on large VMs
- efidisk0 skipped during extraction (recreated from OVMF template)
- vma list crash workaround — disk names derived from VM config instead
- Existing qcow2 detection in 02b — offers to skip re-extraction if files present
- 01b warns before overwriting state that has completed disk transfers
- Backup path flexible input: direct file, directory, mount with/without dump/ subdir
- Config read optimised: only decompress first 32MB for vma config (not full backup)
- grep+printf state updates to avoid | delimiter conflicts

### Known limitations / future work
- Duplicate USB devices with same vendor:product require manual XML editing
  (libvirt does not support two identical USB hostdev entries — use address-based
  passthrough for physically separate identical devices)
- Network config migration not yet implemented (--network-fix planned for v4.2)
  Workaround: convert netplan from name-based to MAC-based matching post-boot,
  or edit /etc/netplan/*.yaml to use match: macaddress:
- Same-NAS local copy optimisation planned for v4.2 (local cp instead of scp
  when source and destination are on the same NAS)

## [4.0.0] - 2026-04-13

### Added
- Full bash-first rewrite — runs directly on VME host, no Morpheus Python tasks
- PVE REST API for discovery, power management, disk path resolution
- Four-script pipeline: 01_discover → 02_transfer → 03_define → 04_validate
- parse_config.py and gen_xml.py as shared helpers
- Interactive and --auto modes
- Multi-disk support with per-bus device naming
- Skips unusedN and efidisk entries

## [3.0.0] - 2026-03
- Morpheus Python workflow with option lists (superseded by v4)

## [1.0.0 - 2.1.0] - 2026-02/03
- Earlier Morpheus workflow iterations (superseded)
