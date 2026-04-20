#!/usr/bin/env bash
# =============================================================================
# 01b_discover_backup.sh  v1.0
# Proxmox VE → HPE VM Essentials  — Discover from Backup
#
# Alternative to 01_discover.sh for migrating from a Proxmox VMA backup
# rather than a live VM. Useful when:
#   - The source VM is still running and cannot be shut down
#   - The source disk is on unavailable storage (dead ZFS pool, etc.)
#   - The Proxmox node is gone but backups survived
#   - You want to restore from a specific point-in-time backup
#
# Requires:
#   - vma tool installed (run setup_vma.sh first)
#   - Proxmox backup share mounted locally (setup_vma.sh can do this)
#     OR direct path to a .vma / .vma.zst file
#
# USAGE:
#   Interactive:  ./01b_discover_backup.sh
#   Automated:    PVE_VM_ID=100 BACKUP_MOUNT=/mnt/pve-backup \
#                   VME_DEST_PATH=/mnt/datastore \
#                   ./01b_discover_backup.sh --auto
#
# ENV VARS (--auto mode):
#   PVE_VM_ID         Proxmox VM ID to restore
#   BACKUP_MOUNT      Mount point of Proxmox backup share
#                     (e.g. /mnt/pve-backup)
#   BACKUP_FILE       Direct path to specific .vma/.vma.zst (optional)
#                     If blank, auto-selects latest backup for PVE_VM_ID
#   VME_DEST_PATH     Destination datastore on this host
#   START_VM          Start VM after migration: true/false (default: false)
#   OFFER_VIRTIO      Virtio injection for Windows: true/false (default: false)
# =============================================================================
set -euo pipefail
set +H
set -o errtrace
trap 'echo -e "\n[FAIL]  Script exited unexpectedly at line ${LINENO}. Check the output above." >&2' ERR   # disable history expansion

RED='\033[0;31m'; GRN='\033[0;32m'; YLW='\033[1;33m'
CYN='\033[0;36m'; BOLD='\033[1m'; NC='\033[0m'

info()  { echo -e "${CYN}[INFO]${NC}  $*"; }
ok()    { echo -e "${GRN}[ OK ]${NC}  $*"; }
warn()  { echo -e "${YLW}[WARN]${NC}  $*"; }
die()   { echo -e "${RED}[FAIL]${NC}  $*" >&2; exit 1; }
hdr()   { echo -e "\n${BOLD}${CYN}── $* ──${NC}"; }
ask()   { printf "${BOLD}%s${NC} " "$*"; }

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
STATE_DIR="/var/tmp/pve-migration"
AUTO=false
[[ "${1:-}" == "--auto" ]] && AUTO=true

# ── Check / setup vma ────────────────────────────────────────────────────────
hdr "Checking vma setup"

CONF_FILE="/etc/pve-to-vme-backup.conf"
VMA_METHOD=""
PVE_SOURCE_HOST=""

# Load saved config if it exists
# ── vma-extractor setup ───────────────────────────────────────────────────────
# Uses the pure Python vma-extractor from github.com/jancc/vma-extractor
# Downloaded into the script directory — no sudo, no system install needed.
EXTRACTOR="${SCRIPT_DIR}/vma-extractor.py"

if [[ ! -f "$EXTRACTOR" ]]; then
    warn "vma-extractor.py not found in ${SCRIPT_DIR}"
    info "Downloading now from https://github.com/jancc/vma-extractor ..."
    "${SCRIPT_DIR}/setup_vma.sh"         || die "Download failed. Run: ./setup_vma.sh"
fi

[[ -f "$EXTRACTOR" ]] || die "vma-extractor.py not found at ${EXTRACTOR}"
ok "vma-extractor ready: ${EXTRACTOR}"



# ── SSH key detection ─────────────────────────────────────────────────────────
SSH_KEY=""
for _k in /root/.ssh/id_ed25519 /root/.ssh/id_rsa; do
    [[ -f "$_k" ]] && { SSH_KEY="$_k"; break; }
done
if [[ -z "$SSH_KEY" ]] && [[ -n "${SUDO_USER:-}" ]]; then
    _uh=$(getent passwd "${SUDO_USER}" | cut -d: -f6)
    for _k in "${_uh}/.ssh/id_ed25519" "${_uh}/.ssh/id_rsa"; do
        [[ -f "$_k" ]] && { SSH_KEY="$_k"; break; }
    done
fi
# SSH key optional for backup restore (only needed if backup not locally mounted)
[[ -n "$SSH_KEY" ]] && ok "SSH key: ${SSH_KEY}" || warn "No SSH key found (only needed for remote backup access)."

# ── Load saved backup mount if available ──────────────────────────────────────
SAVED_MOUNT=""
[[ -f /etc/pve-to-vme-backup.conf ]] && {
    source /etc/pve-to-vme-backup.conf
    SAVED_MOUNT="${PVE_BACKUP_MOUNT:-}"
}

# ── Gather inputs ─────────────────────────────────────────────────────────────
hdr "Gathering inputs"

# Warn if a previous migration is in progress for this VM
if [[ -f "${STATE_DIR}/vm${PVE_VM_ID:-0}.env" ]] 2>/dev/null; then
    _existing_state="${STATE_DIR}/vm${PVE_VM_ID:-0}.env"
    _existing_disks=$(grep "^DEST_DISKS=" "$_existing_state" 2>/dev/null | cut -d= -f2- | tr -d '"')
    if [[ -n "$_existing_disks" ]]; then
        warn "A previous migration state exists with completed disk transfer."
        warn "Re-running 01b will overwrite the state and lose DEST_DISKS."
        warn "If disks are already extracted, run 03_define.sh directly instead."
        echo ""
        if [[ -t 0 ]]; then
            ask "Continue and overwrite state? (y/N):"; read -r _ow
            [[ "${_ow,,}" != "y" ]] && { info "Aborted. Run: sudo ./03_define.sh <vm_id>"; exit 0; }
        fi
    fi
fi

if $AUTO; then
    PVE_VM_ID="${PVE_VM_ID:?PVE_VM_ID required}"
    BACKUP_MOUNT="${BACKUP_MOUNT:-${SAVED_MOUNT}}"
    BACKUP_FILE="${BACKUP_FILE:-}"
    VME_DEST_PATH="${VME_DEST_PATH:?VME_DEST_PATH required}"
    START_VM="${START_VM:-false}"
    OFFER_VIRTIO="${OFFER_VIRTIO:-false}"
    SKIP_PCI="${SKIP_PCI:-false}"
    VME_VM_NAME="${VME_VM_NAME:-}"  # Optional: rename VM on destination

    if [[ -z "$BACKUP_FILE" ]] && [[ -z "$BACKUP_MOUNT" ]]; then
        die "Set BACKUP_MOUNT or BACKUP_FILE."
    fi
else
    ask "Proxmox VM ID to restore:"; read -r PVE_VM_ID

    echo ""
    info "Backup source — choose one:"
    echo "  1) Backup share mount point (e.g. /mnt/pve-backup)"
    echo "  2) Direct path to .vma or .vma.zst file"
    ask "Choice [1]:"; read -r _choice; _choice="${_choice:-1}"

    if [[ "$_choice" == "2" ]]; then
        ask "Full path to backup file:"; read -r BACKUP_FILE
        BACKUP_MOUNT=""
    else
        BACKUP_FILE=""
        if [[ -n "$SAVED_MOUNT" ]]; then
            ask "Backup mount point [${SAVED_MOUNT}]:"; read -r BACKUP_MOUNT
            BACKUP_MOUNT="${BACKUP_MOUNT:-$SAVED_MOUNT}"
        else
            ask "Backup mount point (e.g. /mnt/pve-backup):"; read -r BACKUP_MOUNT
        fi
    fi

    ask "VME destination datastore path:"; read -r VME_DEST_PATH
    ask "Start VM after migration? (y/N):"; read -r _sv
    [[ "${_sv,,}" == "y" ]] && START_VM=true || START_VM=false
    ask "Virtio driver injection for Windows VMs? (y/N):"; read -r _vd
    [[ "${_vd,,}" == "y" ]] && OFFER_VIRTIO=true || OFFER_VIRTIO=false
    SKIP_PCI="${SKIP_PCI:-false}"
fi

mkdir -p "$STATE_DIR"
chmod 777 "$STATE_DIR" 2>/dev/null || true
LOG_FILE="${STATE_DIR}/vm${PVE_VM_ID}.log"
exec > >(tee -a "$LOG_FILE") 2>&1

# ── Locate backup file ────────────────────────────────────────────────────────
hdr "Locating backup"

# ── Resolve backup file from whatever the user provided ──────────────────────
# Handles four cases:
#   1. Direct path to a .vma/.vma.zst file  → use it
#   2. Path to a directory containing .vma files → search inside it
#   3. Path to a directory with a dump/ subdirectory → search dump/
#   4. Mount point with no dump/ → list what's there and fail helpfully

if [[ -n "$BACKUP_FILE" ]]; then
    if [[ -f "$BACKUP_FILE" ]]; then
        # Case 1 — direct file path
        ok "Using: ${BACKUP_FILE}"
    elif [[ -d "$BACKUP_FILE" ]]; then
        # Case 2/3 — user gave a directory, search inside it
        warn "Path is a directory, not a file — searching for backups inside it..."
        _search_dir="$BACKUP_FILE"

        # Check for dump/ subdirectory
        if [[ -d "${_search_dir}/dump" ]]; then
            _search_dir="${_search_dir}/dump"
            info "Found dump/ subdirectory → ${_search_dir}"
        fi

        # Search for this VM ID
        BACKUP_FILE=$(ls -1 "${_search_dir}"/vzdump-qemu-${PVE_VM_ID}-*.vma* 2>/dev/null             | grep -v '\.notes$\|\.log$' | sort -r | head -1 || echo "")

        if [[ -z "$BACKUP_FILE" ]]; then
            # Show what IS there to help the user
            echo ""
            warn "No backup found for VM ${PVE_VM_ID} in ${_search_dir}"
            info "Contents of ${_search_dir}:"
            ls -1 "${_search_dir}"/*.vma* 2>/dev/null                 | grep -v '\.notes$\|\.log$' | sort -r | head -20                 | while read -r f; do
                    echo "  $(du -sh "$f" 2>/dev/null | cut -f1)  $(basename $f)"
                done || echo "  (no .vma files found)"
            echo ""
            die "Set BACKUP_FILE to the full path of the .vma.zst file you want to restore."
        fi
        ok "Found: $(basename $BACKUP_FILE)"
        info "Path : ${BACKUP_FILE}"
    else
        die "Backup path not found: ${BACKUP_FILE}\nCheck the path and try again."
    fi
else
    # Mount point path — search for backups
    # Try dump/ subdirectory first, then the mount root itself
    if [[ -d "${BACKUP_MOUNT}/dump" ]]; then
        DUMP_DIR="${BACKUP_MOUNT}/dump"
    elif [[ -d "$BACKUP_MOUNT" ]]; then
        # Mount is directly to the dump folder (NFS exported at dump level)
        DUMP_DIR="${BACKUP_MOUNT}"
        info "Backup mount appears to be directly at dump level (no dump/ subdir)"
    else
        die "Backup mount not found: ${BACKUP_MOUNT}\nIs the backup share mounted?"
    fi

    info "Searching for VM ${PVE_VM_ID} backups in ${DUMP_DIR}..."

    # Match: vzdump-qemu-<vmid>-*.vma.zst  or  vzdump-qemu-<vmid>-*.vma
    # Sort by date (newest first) — date is in filename: YYYY_MM_DD
    BACKUP_FILE=$(ls -1 "${DUMP_DIR}"/vzdump-qemu-${PVE_VM_ID}-*.vma* 2>/dev/null \
        | grep -v '\.notes$\|\.log$' \
        | sort -r \
        | head -1 || echo "")

    if [[ -z "$BACKUP_FILE" ]]; then
        info "Available backups in ${DUMP_DIR}:"
        ls "${DUMP_DIR}"/*.vma* 2>/dev/null | grep -v '\.notes$\|\.log$' | sort -r | head -20 \
            | while read -r f; do echo "  $(basename $f)"; done \
            || echo "  (none found)"
        die "No backup found for VM ID ${PVE_VM_ID} in ${DUMP_DIR}"
    fi

    ok "Latest backup: $(basename $BACKUP_FILE)"
    info "Full path    : ${BACKUP_FILE}"
    info "Size         : $(du -sh "$BACKUP_FILE" | cut -f1)"

    # If multiple backups exist, show them and offer choice
    BACKUP_COUNT=$(ls -1 "${DUMP_DIR}"/vzdump-qemu-${PVE_VM_ID}-*.vma* 2>/dev/null \
        | grep -v '\.notes$\|\.log$' | wc -l || echo "0")

    if (( BACKUP_COUNT > 1 )) && ! $AUTO; then
        echo ""
        info "Multiple backups found for VM ${PVE_VM_ID}:"
        ls -1 "${DUMP_DIR}"/vzdump-qemu-${PVE_VM_ID}-*.vma* 2>/dev/null \
            | grep -v '\.notes$\|\.log$' \
            | sort -r \
            | nl -ba \
            | while read -r n f; do
                echo "  ${n}) $(du -sh "$f" | cut -f1)  $(basename $f)"
            done
        echo ""
        ask "Use backup #1 (latest)? Or enter number to select [1]:"; read -r _bnum
        _bnum="${_bnum:-1}"
        if [[ "$_bnum" != "1" ]]; then
            BACKUP_FILE=$(ls -1 "${DUMP_DIR}"/vzdump-qemu-${PVE_VM_ID}-*.vma* 2>/dev/null \
                | grep -v '\.notes$\|\.log$' | sort -r | sed -n "${_bnum}p")
            [[ -f "$BACKUP_FILE" ]] || die "Invalid selection."
            ok "Selected: $(basename $BACKUP_FILE)"
        fi
    fi
fi

# ── Extract VM config from VMA ────────────────────────────────────────────────
hdr "Reading VM config from backup"

CONFIG_FILE="${STATE_DIR}/vm${PVE_VM_ID}_config.json"
VARS_FILE="${STATE_DIR}/vm${PVE_VM_ID}_vars.sh"

# vma config outputs key=value pairs like qm config
# We need to convert to JSON format that parse_config.py expects
info "Extracting config from $(basename $BACKUP_FILE)..."

# vma cannot read .zst files directly — pipe through zstd first
info "Decompressing and reading config..."
if [[ "$BACKUP_FILE" == *.zst ]]; then
    if ! command -v zstd &>/dev/null; then
        info "Installing zstd..."
        apt-get install -y zstd 2>/dev/null             || die "zstd not found. Install with: apt-get install zstd"
    fi
    # The VMA config block is at the start of the file — we only need
    # the first portion. Read 32MB which is always enough for the header.
    # This avoids decompressing the entire backup (can be 100GB+) just for config.
    VMA_TMPFILE=$(mktemp "${STATE_DIR}/vma_decomp_XXXXXX.vma")
    info "Reading config from backup header (first 32MB)..."
    zstd -d --stdout "${BACKUP_FILE}" 2>/dev/null         | head -c 33554432 > "${VMA_TMPFILE}"         || true   # head -c exits non-zero when pipe closes — that is expected
    if [[ ! -s "${VMA_TMPFILE}" ]]; then
        rm -f "${VMA_TMPFILE}"
        die "zstd decompression produced no output. Is the file corrupt?"
    fi
    VMA_CONFIG=$(vma config "${VMA_TMPFILE}" 2>/dev/null || true)
    rm -f "${VMA_TMPFILE}"
elif [[ "$BACKUP_FILE" == *.lzo ]]; then
    if ! command -v lzop &>/dev/null; then
        apt-get install -y lzop 2>/dev/null             || die "lzop not found. Install with: apt-get install lzop"
    fi
    VMA_TMPFILE=$(mktemp "${STATE_DIR}/vma_decomp_XXXXXX.vma")
    info "Decompressing backup..."
    lzop -d --stdout "${BACKUP_FILE}" > "${VMA_TMPFILE}" 2>/dev/null         || { rm -f "${VMA_TMPFILE}"; die "lzop decompression failed."; }
    VMA_CONFIG=$(vma config "${VMA_TMPFILE}" 2>/dev/null || true)
    rm -f "${VMA_TMPFILE}"
else
    # Uncompressed .vma
    VMA_CONFIG=$(vma config "${BACKUP_FILE}" 2>/dev/null || true)
fi


[[ -z "$VMA_CONFIG" ]] && die "vma config returned empty output.\nTry: zstd -d --stdout '${BACKUP_FILE}' | vma config - 2>&1"

info "Raw config extracted — converting to JSON..."

# Convert vma config output (key: value) to Proxmox API JSON format
# vma config output looks identical to qm config output
# Write vma config to temp file, then convert to JSON
VMA_CONFIG_RAW="${STATE_DIR}/vm${PVE_VM_ID}_vma_raw.txt"
echo "${VMA_CONFIG}" > "${VMA_CONFIG_RAW}"

python3 "${SCRIPT_DIR}/parse_vma_config.py" \
    "${VMA_CONFIG_RAW}" "${CONFIG_FILE}" \
    || die "Config conversion failed."

rm -f "${VMA_CONFIG_RAW}"

[[ $? -ne 0 ]] && die "Config conversion failed."
ok "Config saved → ${CONFIG_FILE}"

# Parse config using shared parse_config.py
python3 "${SCRIPT_DIR}/parse_config.py" "${CONFIG_FILE}" "${VARS_FILE}" \
    || die "Config parse failed — inspect: cat ${CONFIG_FILE}"

# Source the vars
# shellcheck source=/dev/null
source "${VARS_FILE}"

# ── VM rename (optional) ──────────────────────────────────────────────────────
# Allow renaming the VM for the destination — useful for test restores,
# parallel instances, or DR scenarios where you don't want to overwrite
# the original name.
VME_VM_NAME="${VME_VM_NAME:-}"
if [[ -z "$VME_VM_NAME" ]]; then
    if ! $AUTO && [[ -t 0 ]]; then
        echo ""
        info "Source VM name: ${VM_NAME}"
        ask "Use a different name on VME? (leave blank to keep '${VM_NAME}'):"; read -r _newname
        [[ -n "$_newname" ]] && VME_VM_NAME="$_newname" || VME_VM_NAME="$VM_NAME"
    else
        VME_VM_NAME="$VM_NAME"
    fi
fi
if [[ "$VME_VM_NAME" != "$VM_NAME" ]]; then
    info "VM will be deployed as: ${VME_VM_NAME}  (source: ${VM_NAME})"
fi
VM_NAME="$VME_VM_NAME"

ok "VM: ${VM_NAME}  ${VM_VCPUS}vCPU  ${VM_MEMORY_MB}MB  ${VM_OSTYPE}  ${VM_MACHINE_TYPE}"
[[ -n "$VM_USB_DEVS" ]] && info "USB: ${VM_USB_DEVS}"
[[ -n "$VM_PCI_DEVS" ]] && info "PCI: ${VM_PCI_DEVS}"

# ── List disks inside the backup ──────────────────────────────────────────────
hdr "Listing disks in backup"

VMA_DISKS=$(vma list "${BACKUP_FILE}" 2>/dev/null | grep "^drive-" || echo "")

if [[ -z "$VMA_DISKS" ]]; then
    warn "vma list returned no disks — trying config-based disk detection."
    # Fall back to disk keys from VM config
    VMA_DISKS=$(echo "$VM_DISK_KEYS" | tr ' ' '\n' \
        | awk -F: '{print "drive-"$1}' || echo "")
fi

if [[ -z "$VMA_DISKS" ]]; then
    die "Cannot determine disk names in backup. Inspect with: vma list ${BACKUP_FILE}"
fi

info "Disks in backup:"
DISK_COUNT=0
BACKUP_DISK_NAMES=""
while IFS= read -r disk_entry; do
    [[ -z "$disk_entry" ]] && continue
    # vma list output format: drive-scsi0     32G
    DISK_NAME=$(echo "$disk_entry" | awk '{print $1}')
    DISK_SZ=$(echo "$disk_entry"   | awk '{print $2}')
    # Skip efidisk — small EFI firmware partition, recreated from OVMF on VME
    if [[ "$DISK_NAME" == *"efidisk"* ]]; then
        info "  ${DISK_NAME}  ${DISK_SZ}  (EFI firmware — skipped, OVMF handles this)"
        continue
    fi
    echo "  ${DISK_NAME}  ${DISK_SZ}"
    BACKUP_DISK_NAMES="${BACKUP_DISK_NAMES}|${DISK_NAME}"
    DISK_COUNT=$(( DISK_COUNT + 1 ))
done <<< "$VMA_DISKS"
BACKUP_DISK_NAMES="${BACKUP_DISK_NAMES#|}"

# ── Destination space check ───────────────────────────────────────────────────
hdr "Checking destination space"

DEST_DIR="${VME_DEST_PATH}/${VM_NAME}"
mkdir -p "$DEST_DIR"

BACKUP_SIZE=$(du -sb "${BACKUP_FILE}" | cut -f1)
# Need 2× uncompressed size: raw during extract + qcow2 output
# Estimate uncompressed as 3× compressed (conservative for .zst)
UNCOMPRESSED_EST=$(( BACKUP_SIZE * 3 ))
NEED=$(( UNCOMPRESSED_EST * 2 ))
AVAIL=$(df --output=avail -B1 "${VME_DEST_PATH}" | tail -1 | tr -d ' ')

AVAIL_GB=$(( AVAIL / 1073741824 ))
NEED_GB=$(( NEED  / 1073741824 ))
BACKUP_GB=$(( BACKUP_SIZE / 1073741824 ))

info "Backup size   : ${BACKUP_GB}GB (compressed)"
info "Space needed  : ~${NEED_GB}GB (estimated — 3× decompress + qcow2)"
info "Space available: ${AVAIL_GB}GB"

if (( AVAIL < NEED )); then
    warn "Estimated space needed (${NEED_GB}GB) exceeds available (${AVAIL_GB}GB)."
    warn "This estimate is conservative — actual usage may be less."
    if ! $AUTO; then
        ask "Continue anyway? (y/N):"; read -r _cont
        [[ "${_cont,,}" != "y" ]] && { info "Aborted."; exit 0; }
    fi
else
    ok "Space OK — estimated ${NEED_GB}GB needed, ${AVAIL_GB}GB available."
fi

# ── OVMF check ────────────────────────────────────────────────────────────────
OVMF_CODE="" OVMF_VARS=""
if [[ "$VM_BIOS" == "ovmf" ]]; then
    for p in /usr/share/OVMF/OVMF_CODE_4M.fd /usr/share/OVMF/OVMF_CODE.fd /usr/share/ovmf/OVMF.fd; do
        [[ -f "$p" ]] && { OVMF_CODE="$p"; break; }
    done
    for p in /usr/share/OVMF/OVMF_VARS_4M.fd /usr/share/OVMF/OVMF_VARS.fd /usr/share/ovmf/OVMF_VARS.fd; do
        [[ -f "$p" ]] && { OVMF_VARS="$p"; break; }
    done
    [[ -n "$OVMF_CODE" ]] && ok "OVMF: ${OVMF_CODE}" \
        || warn "OVMF firmware not found — install 'ovmf' package before starting VM."
fi

# ── Write state file ──────────────────────────────────────────────────────────
hdr "Writing state file"

STATE_FILE="${STATE_DIR}/vm${PVE_VM_ID}.env"

cat > "$STATE_FILE" << ENVEOF
# pve-to-vme state — vm${PVE_VM_ID} (backup restore)
# Generated: $(date)
# Source: backup
SCRIPT_DIR="${SCRIPT_DIR}"
PVE_VM_ID="${PVE_VM_ID}"
BACKUP_FILE="${BACKUP_FILE}"
BACKUP_DISK_NAMES="${BACKUP_DISK_NAMES}"
DISK_NODE=""
VM_NAME="${VM_NAME}"
VME_VM_NAME="${VME_VM_NAME}"
VM_UUID="${VM_UUID}"
VM_MEMORY_MB="${VM_MEMORY_MB}"
VM_VCPUS="${VM_VCPUS}"
VM_BIOS="${VM_BIOS}"
VM_OSTYPE="${VM_OSTYPE}"
VM_MACHINE_TYPE="${VM_MACHINE_TYPE}"
VM_MAC="${VM_MAC}"
VM_NIC_MODEL="${VM_NIC_MODEL}"
VM_DISK_BUS_DEFAULT="${VM_DISK_BUS_DEFAULT}"
VM_DISK_KEYS_ORDERED="$(echo "${VM_DISK_KEYS}" | tr ' ' '|')"
VM_DISK_COUNT="${DISK_COUNT}"
PVE_DISK_PATHS=""
PVE_DISK_FMTS=""
PVE_DISK_BYTES=""
DISK_TYPES="vma_extract"
VM_USB_DEVS="${VM_USB_DEVS}"
VM_PCI_DEVS="${VM_PCI_DEVS}"
VME_DEST_PATH="${VME_DEST_PATH}"
DEST_DIR="${DEST_DIR}"
DEST_DISKS=""
OVMF_CODE="${OVMF_CODE}"
OVMF_VARS="${OVMF_VARS}"
OFFER_VIRTIO="${OFFER_VIRTIO}"
SKIP_PCI="${SKIP_PCI}"
START_VM="${START_VM}"
SSH_KEY="${SSH_KEY}"
VMA_METHOD="${VMA_METHOD}"
PVE_SOURCE_HOST="${PVE_SOURCE_HOST:-}"
STATUS="discovered_backup"
ENVEOF

ok "State written → ${STATE_FILE}"
info "Log     → ${LOG_FILE}"

echo ""
echo -e "${BOLD}${CYN}════════════════════════════════════════════${NC}"
echo -e "${BOLD}  Backup Discovery Complete — ${VM_NAME}${NC}"
echo -e "${BOLD}${CYN}════════════════════════════════════════════${NC}"
echo "  VM       : ${VM_NAME}  (PVE ID ${PVE_VM_ID})"
echo "  Backup   : $(basename $BACKUP_FILE)"
echo "  Dest     : ${DEST_DIR}"
echo "  Resources: ${VM_VCPUS} vCPU  ${VM_MEMORY_MB}MB  ${VM_OSTYPE}  ${VM_BIOS^^}"
echo "  Machine  : ${VM_MACHINE_TYPE}"
echo "  Disks    : ${DISK_COUNT}  (${BACKUP_DISK_NAMES})"
echo "  NIC      : ${VM_NIC_MODEL}  ${VM_MAC}"
[[ -n "$VM_USB_DEVS" ]] && echo "  USB      : ${VM_USB_DEVS}"
[[ -n "$VM_PCI_DEVS" ]] && echo "  PCI      : ${VM_PCI_DEVS}"
echo -e "${BOLD}${CYN}════════════════════════════════════════════${NC}"
echo ""
echo "  Next: sudo ./02b_transfer_backup.sh ${PVE_VM_ID}"
