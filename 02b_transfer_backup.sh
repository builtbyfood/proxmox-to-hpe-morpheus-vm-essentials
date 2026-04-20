#!/usr/bin/env bash
# =============================================================================
# 02b_transfer_backup.sh  v1.0
# Proxmox VE → HPE VM Essentials  — Extract Disks from VMA Backup
#
# Reads state from 01b_discover_backup.sh.
# Extracts each disk from the VMA backup using vma extract,
# converts to qcow2, writes to the VME datastore.
#
# USAGE:
#   ./02b_transfer_backup.sh <vm_id>
#   ./02b_transfer_backup.sh 100
# =============================================================================
set -euo pipefail
set -o errtrace
# Trap unexpected exits so failures are never silent
trap 'echo -e "\n[FAIL]  Script exited unexpectedly at line ${LINENO}. Check log: ${LOG_FILE:-/var/tmp/pve-migration/last.log}" >&2' ERR

RED='\033[0;31m'; GRN='\033[0;32m'; YLW='\033[1;33m'
CYN='\033[0;36m'; BOLD='\033[1m'; NC='\033[0m'

info()  { echo -e "${CYN}[INFO]${NC}  $*"; }
ok()    { echo -e "${GRN}[ OK ]${NC}  $*"; }
warn()  { echo -e "${YLW}[WARN]${NC}  $*"; }
die()   { echo -e "${RED}[FAIL]${NC}  $*" >&2; exit 1; }
hdr()   { echo -e "\n${BOLD}${CYN}── $* ──${NC}"; }
ask()   { printf "${BOLD}%s${NC} " "$*"; }

STATE_DIR="/var/tmp/pve-migration"
VM_ID="${1:-${PVE_VM_ID:-}}"
[[ -z "$VM_ID" ]] && die "Usage: $0 <vm_id>"

STATE_FILE="${STATE_DIR}/vm${VM_ID}.env"
[[ -f "$STATE_FILE" ]] || die "State not found: ${STATE_FILE}\nRun 01b_discover_backup.sh first."

# shellcheck source=/dev/null
source "$STATE_FILE"

LOG_FILE="${STATE_DIR}/vm${VM_ID}.log"
# Tee all output to log AND terminal so errors are always visible
exec > >(tee -a "$LOG_FILE") 2>&1

[[ -z "$BACKUP_FILE" ]] && die "No BACKUP_FILE in state. Run 01b_discover_backup.sh."
VMA_METHOD="${VMA_METHOD:-local}"
PVE_SOURCE_HOST="${PVE_SOURCE_HOST:-}"

# Validate vma access based on method
case "$VMA_METHOD" in
    local|source)
        [[ -f "$BACKUP_FILE" ]] || die "Backup file not found locally: ${BACKUP_FILE}"
        command -v vma &>/dev/null || die "vma not installed. Run: ./setup_vma.sh --method=${VMA_METHOD}"
        ;;
    remote)
        [[ -n "$PVE_SOURCE_HOST" ]] || die "PVE_SOURCE_HOST not set for remote vma method."
        # Backup file path may be on Proxmox — translate if needed
        info "Remote method: vma will run on ${PVE_SOURCE_HOST}"
        ;;
    *)
        die "Unknown VMA_METHOD: ${VMA_METHOD}. Check state file."
        ;;
esac

info "Task 02b — Extract Disks from VMA Backup"
info "VM     : ${VM_NAME}  (PVE ID ${VM_ID})"
info "Backup : $(basename $BACKUP_FILE)"
info "Dest   : ${DEST_DIR}"

# ── Check for existing qcow2 disks ───────────────────────────────────────────
# If qcow2 files already exist in DEST_DIR (from a previous run that completed
# extraction but failed before updating state), offer to skip re-extraction.
if [[ -n "${DEST_DISKS:-}" ]]; then
    info "DEST_DISKS already set in state — skipping extraction."
    info "To force re-extraction, clear DEST_DISKS in the state file:"
    info "  sudo sed -i 's|^DEST_DISKS=.*|DEST_DISKS=""|' ${STATE_FILE}"
else
    # Auto-detect existing qcow2 files (only if dest dir exists)
    EXISTING_DISKS=""
    if [[ -d "${DEST_DIR}" ]]; then
        EXISTING_DISKS=$(ls -1 "${DEST_DIR}"/*.qcow2 2>/dev/null | sort | tr '\n' '|' | sed 's/|$//' || true)
    fi
    if [[ -n "$EXISTING_DISKS" ]]; then
        echo ""
        warn "Existing qcow2 files found in ${DEST_DIR}:"
        ls -lh "${DEST_DIR}"/*.qcow2 2>/dev/null | while read -r l; do echo "  ${l}"; done
        echo ""
        if [[ -t 0 ]]; then
            ask "Use existing disks and skip extraction? (Y/n):"; read -r _skip
            [[ "${_skip,,}" != "n" ]] && {
                info "Using existing disks."
                # Update state and exit early
                grep -v -E "^DEST_DISKS=|^STATUS=" "$STATE_FILE" > "${STATE_FILE}.tmp"
                printf 'DEST_DISKS="%s"
STATUS="transferred"
' "${EXISTING_DISKS}" >> "${STATE_FILE}.tmp"
                mv "${STATE_FILE}.tmp" "$STATE_FILE"
                ok "State updated with existing disks."
                echo ""
                echo "  Next: sudo ./03_define.sh ${VM_ID}"
                exit 0
            }
        else
            info "Auto mode: using existing disks."
            grep -v -E "^DEST_DISKS=|^STATUS=" "$STATE_FILE" > "${STATE_FILE}.tmp"
            printf 'DEST_DISKS="%s"
STATUS="transferred"
' "${EXISTING_DISKS}" >> "${STATE_FILE}.tmp"
            mv "${STATE_FILE}.tmp" "$STATE_FILE"
            ok "State updated."
            exit 0
        fi
    fi
fi

# SSH key for Proxmox access
SSH_KEY="${SSH_KEY:-}"
if [[ -z "$SSH_KEY" ]] || [[ ! -f "$SSH_KEY" ]]; then
    for _k in /root/.ssh/id_ed25519 /root/.ssh/id_rsa; do
        [[ -f "$_k" ]] && { SSH_KEY="$_k"; break; }
    done
    if [[ -z "$SSH_KEY" ]] && [[ -n "${SUDO_USER:-}" ]]; then
        _uh=$(getent passwd "${SUDO_USER}" | cut -d: -f6)
        for _k in "${_uh}/.ssh/id_ed25519" "${_uh}/.ssh/id_rsa"; do
            [[ -f "$_k" ]] && { SSH_KEY="$_k"; break; }
        done
    fi
fi
SSH_OPTS="-o StrictHostKeyChecking=no -o ConnectTimeout=15 -o ServerAliveInterval=30 -o ServerAliveCountMax=60${SSH_KEY:+ -i ${SSH_KEY}}"
# Long-running SSH opts for extraction (keeps connection alive for hours)
SSH_LONG="-o StrictHostKeyChecking=no -o ConnectTimeout=15 -o ServerAliveInterval=15 -o ServerAliveCountMax=240${SSH_KEY:+ -i ${SSH_KEY}}"

# Resolve the backup file path on the Proxmox side
# The local mount path and Proxmox mount path may differ
REMOTE_BACKUP_PATH="${BACKUP_FILE}"
if [[ -n "$PVE_SOURCE_HOST" ]]; then
    _bname=$(basename "${BACKUP_FILE}")
    _remote=$(ssh $SSH_OPTS "root@${PVE_SOURCE_HOST}"         "find /mnt/pve -name '${_bname}' 2>/dev/null | head -1" 2>/dev/null || echo "")
    if [[ -n "$_remote" ]]; then
        REMOTE_BACKUP_PATH="$_remote"
        info "Backup on ${PVE_SOURCE_HOST}: ${REMOTE_BACKUP_PATH}"
    else
        warn "Could not find ${_bname} on ${PVE_SOURCE_HOST} — using local path"
    fi
fi

# Extraction temp location — needs enough space for one full uncompressed disk
# Default: destination datastore. Override with EXTRACT_BASE env var.
if [[ -z "${EXTRACT_BASE:-}" ]]; then
    if [[ -t 0 ]]; then
        # Interactive — offer choice, default to dest dir
        echo ""
        info "Temp extraction space needed: ~$(du -sh "${BACKUP_FILE}" 2>/dev/null | cut -f1) per disk (uncompressed)"
        info "Default location: ${DEST_DIR}"
        ask "Use a different temp extraction path? (leave blank for default):"; read -r _xtmp
        [[ -n "$_xtmp" ]] && EXTRACT_BASE="$_xtmp" || EXTRACT_BASE="${DEST_DIR}"
    else
        EXTRACT_BASE="${DEST_DIR}"
    fi
fi
info "Extraction temp dir: ${EXTRACT_BASE}"

# Verify temp location has enough space
_bsize=$(du -sb "${BACKUP_FILE}" 2>/dev/null | cut -f1 || echo 0)
_needed=$(( _bsize * 4 ))   # ~3x for decompression + raw, conservative
_avail=$(df --output=avail -B1 "${EXTRACT_BASE}" 2>/dev/null | tail -1 | tr -d ' ' || echo 0)
if (( _avail > 0 && _avail < _needed )); then
    warn "Low space in ${EXTRACT_BASE}: need ~$(( _needed/1073741824 ))GB, have $(( _avail/1073741824 ))GB"
    warn "Consider setting EXTRACT_BASE to a location with more space."
fi

mkdir -p "$DEST_DIR"

# Split pipe-delimited disk names
# ── Extract all disks ────────────────────────────────────────────────────────
# vma extract requires a NON-EXISTENT target directory — it creates it itself.
# It extracts ALL disks at once as disk-drive-<n>.raw files.
# Since the backup NFS share is mounted on both Proxmox and VME,
# we decompress + extract on Proxmox and read the results directly from VME.

IFS='|' read -ra DISK_NAMES <<< "$BACKUP_DISK_NAMES"
IFS='|' read -ra DISK_KEYS  <<< "${VM_DISK_KEYS_ORDERED:-}"

# Unique extraction subdir — must not exist before vma extract runs
# Fixed naming so re-runs can find previous extractions
EXTRACT_SUBDIR="pve_to_vme_${VM_ID}"
VMA_DECOMP_NAME="pve_to_vme_${VM_ID}_decomp"

# ── Decompress and Extract ────────────────────────────────────────────────────
# All operations run locally — backup NFS share is already mounted on this host.
# Flow:
#   1. zstd decompress .vma.zst → .vma  (in backup dir, same NFS share)
#   2. vma-extractor extract .vma → raw disk files
#   3. qemu-img convert raw → qcow2  (to VM destination dir)
#   4. Cleanup temp files

EXTRACTOR="${SCRIPT_DIR}/vma-extractor.py"
[[ -f "$EXTRACTOR" ]] || die "vma-extractor.py not found. Run: ./setup_vma.sh"

BACKUP_DIR=$(dirname "${BACKUP_FILE}")
BACKUP_SIZE=$(du -sh "${BACKUP_FILE}" 2>/dev/null | cut -f1 || echo "unknown")

hdr "Storage — Where to Extract"
echo ""
info "Backup file : ${BACKUP_FILE}  [${BACKUP_SIZE} compressed]"
info "Decompressed: ~3x the compressed size as a temp .vma file"
info "Disk images : ~same size as the original VM disks (raw format)"
echo ""
info "Both temp files are removed after qcow2 conversion is complete."
echo ""

# Detect if backup is on sync NFS — warn user
BACKUP_MOUNT_OPTS=$(mount | grep -F "$(dirname "${BACKUP_FILE}")" | head -1 || echo "")
if echo "$BACKUP_MOUNT_OPTS" | grep -q "sync"; then
    warn "Backup is on an NFS share mounted with 'sync'."
    warn "Decompressing here will be very slow (NFS sync writes every byte twice)."
    warn "Use a local path for temp files — /var/tmp or /tmp if space allows."
else
    info "Backup mount: $(echo "$BACKUP_MOUNT_OPTS" | grep -o 'type [^ ]*' || echo 'local')"
fi
echo ""
info "Available space:"
info "  Backup dir  ($(dirname "${BACKUP_FILE}")): $(df -h "$(dirname "${BACKUP_FILE}")" | awk 'NR==2{print $4}') free"
info "  /var/tmp : $(df -h /var/tmp | awk 'NR==2{print $4}') free"
info "  /tmp     : $(df -h /tmp     | awk 'NR==2{print $4}') free"
echo ""
info "Note: sudo may be required if writing to system directories."
info "      Running in the script directory avoids this."
echo ""

# Default to backup dir, let user override
DECOMP_DIR="${BACKUP_DIR}"
if [[ -t 0 ]]; then
    ask "Temp extraction path [${DECOMP_DIR}]:"; read -r _tmppath
    [[ -n "$_tmppath" ]] && DECOMP_DIR="${_tmppath}"
fi
# Expand ~ if user typed it
DECOMP_DIR="${DECOMP_DIR/#\~/$HOME}"
mkdir -p "${DECOMP_DIR}" 2>/dev/null     || die "Cannot create temp dir: ${DECOMP_DIR}
Try a path you have write access to."
info "Temp dir : ${DECOMP_DIR}"

# Decompress to local temp dir (fast — avoids NFS sync writes)
VMA_DECOMP="${DECOMP_DIR}/pve_to_vme_${VM_ID}_decomp.vma"

# Extract to destination datastore subfolder — vma-extractor CREATES this dir
# (it must not exist before extraction runs)
EXTRACT_DIR="${DEST_DIR}/extract"

if [[ "${BACKUP_FILE}" == *.zst ]]; then
    info "Decompressing with zstd (this will take a few minutes)..."
    zstd -d "${BACKUP_FILE}" -o "${VMA_DECOMP}"         || die "zstd decompression failed."
elif [[ "${BACKUP_FILE}" == *.lzo ]]; then
    command -v lzop &>/dev/null || apt-get install -y lzop 2>/dev/null         || die "lzop not found. Install: apt-get install lzop"
    lzop -d -o "${VMA_DECOMP}" "${BACKUP_FILE}"         || die "lzop decompression failed."
else
    # Already uncompressed
    VMA_DECOMP="${BACKUP_FILE}"
fi
ok "Decompressed → ${VMA_DECOMP}"

hdr "Extracting Disk Images"
info "Source : ${VMA_DECOMP}"
info "Target : ${EXTRACT_DIR}"

# vma-extractor requires a non-existent target directory
if [[ -d "${EXTRACT_DIR}" ]]; then
    warn "Previous extraction dir found — removing for fresh start..."
    rm -rf "${EXTRACT_DIR}"
fi

info "Extracting all disks (this may take several minutes for large VMs)..."
python3 "$EXTRACTOR" "${VMA_DECOMP}" "${EXTRACT_DIR}"     || die "vma-extractor failed. Check: python3 ${EXTRACTOR} --help"
ok "Extraction complete → ${EXTRACT_DIR}"

# Remove decompressed VMA — no longer needed (keep original .zst)
if [[ "${BACKUP_FILE}" == *.zst || "${BACKUP_FILE}" == *.lzo ]]; then
    rm -f "${VMA_DECOMP}"
    info "Removed temp VMA."
fi

# Show what was extracted
info "Extracted files:"
ls -lh "${EXTRACT_DIR}"/ 2>/dev/null | grep "\.raw$"     | while read -r line; do echo "  ${line}"; done

EXTRACT_DIR_LOCAL="${EXTRACT_DIR}"

# vma-extractor names files: drive-<n>  (no disk- prefix, no .raw extension)
# e.g. drive-ide0, drive-ide1, drive-efidisk0, qemu-server.conf
hdr "Moving Disk Files"
info "Moving extracted disk files from ${EXTRACT_DIR}/ to ${DEST_DIR}/"
ls -lh "${EXTRACT_DIR}/"
for _disk in "${EXTRACT_DIR}"/drive-*; do
    [[ -f "$_disk" ]] || continue
    _fname=$(basename "$_disk")
    # Skip efidisk — EFI firmware partition, recreated from OVMF on VME
    if [[ "$_fname" == *"efidisk"* ]]; then
        info "Skipping ${_fname} (EFI firmware — OVMF handles this on VME)"
        rm -f "$_disk"
        continue
    fi
    mv "$_disk" "${DEST_DIR}/${_fname}"
    ok "Moved: ${_fname}"
done
# Remove extract dir and config (not needed)
rm -rf "${EXTRACT_DIR}"
info "Removed extract subdir."

EXTRACT_DIR_LOCAL="${DEST_DIR}"

# Step 4 — Convert each disk raw → qcow2
DEST_DISK_LIST=""
DISK_IDX=0

for i in "${!DISK_NAMES[@]}"; do
    DISK_NAME="${DISK_NAMES[$i]}"
    DISK_KEY="${DISK_KEYS[$i]:-${DISK_NAME}}"

    # Skip EFI firmware disk
    if [[ "$DISK_NAME" == *"efidisk"* ]]; then
        info "Skipping ${DISK_NAME} (EFI firmware disk)"
        continue
    fi

    # vma-extractor names: drive-ide0, drive-scsi0, etc.
    # Strip the "drive-" prefix that vma-extractor adds to disk names
    _disk_short=$(echo "${DISK_NAME}" | sed "s/^drive-//")
    RAW_FILE="${DEST_DIR}/drive-${_disk_short}"
    DEST_QCOW="${DEST_DIR}/${VM_NAME}_disk${DISK_IDX}.qcow2"

    hdr "Disk $((DISK_IDX+1)): ${DISK_NAME}"
    [[ -f "$RAW_FILE" ]] || die "Raw file not found: ${RAW_FILE}"

    RAW_SIZE=$(du -sh "$RAW_FILE" | cut -f1)
    info "Raw: ${RAW_FILE}  [${RAW_SIZE}]"
    info "Dest: ${DEST_QCOW}"

    info "Converting raw → qcow2..."
    qemu-img convert         -f raw -O qcow2         -o compression_type=zlib         -p         "$RAW_FILE" "$DEST_QCOW"         || die "qcow2 conversion failed for ${DISK_NAME}."

    [[ -s "$DEST_QCOW" ]] || die "Output qcow2 empty: ${DEST_QCOW}"

    QINFO=$(qemu-img info "$DEST_QCOW" 2>/dev/null)
    VSIZE=$(echo "$QINFO" | awk '/virtual size/{print $3,$4}')
    DSIZE=$(echo "$QINFO" | awk '/disk size/{print $3,$4}')
    ok "disk${DISK_IDX} → ${DEST_QCOW}"
    ok "  virtual=${VSIZE}  actual=${DSIZE}"

    DEST_DISK_LIST="${DEST_DISK_LIST}|${DEST_QCOW}"
    DISK_IDX=$(( DISK_IDX + 1 ))
done

DEST_DISK_LIST="${DEST_DISK_LIST#|}"

# Step 5 — Cleanup raw disk files and decompressed VMA
info "Cleaning up temp files..."
# Remove raw disk files from DEST_DIR (already converted to qcow2)
for _raw in "${DEST_DIR}"/drive-*; do
    [[ -f "$_raw" ]] && rm -f "$_raw" && info "Removed: $(basename "$_raw")"
done
# Remove decompressed VMA from temp dir
[[ -f "${VMA_DECOMP}" ]] && rm -f "${VMA_DECOMP}" && info "Removed: $(basename "${VMA_DECOMP}")"
ok "Cleanup done."

# Offer to remove vma-extractor
if [[ -t 0 ]]; then
    echo ""
    ask "Remove vma-extractor.py now that migration is complete? (y/N):"; read -r _rmvma
    if [[ "${_rmvma,,}" == "y" ]]; then
        "${SCRIPT_DIR}/setup_vma.sh" --cleanup
    else
        info "Keeping vma-extractor.py in ${SCRIPT_DIR}"
        info "To remove later: ./setup_vma.sh --cleanup"
    fi
fi


# NVRAM for UEFI
if [[ "$VM_BIOS" == "ovmf" && -n "${OVMF_VARS:-}" ]]; then
    NVRAM_DEST="${DEST_DIR}/${VM_NAME}_VARS.fd"
    cp "$OVMF_VARS" "$NVRAM_DEST"
    ok "NVRAM → ${NVRAM_DEST}"
fi

# Virtio injection for Windows
if [[ "${OFFER_VIRTIO:-false}" == "true" ]] && [[ "$VM_OSTYPE" == win* ]]; then
    hdr "Virtio Driver Injection"
    if ! command -v virt-customize &>/dev/null; then
        warn "virt-customize not found — skipping. Install libguestfs-tools."
    else
        VIRTIO_ISO=""
        for p in /usr/share/virtio-win/virtio-win.iso \
                 /var/lib/libvirt/images/virtio-win.iso; do
            [[ -f "$p" ]] && { VIRTIO_ISO="$p"; break; }
        done
        if [[ -z "$VIRTIO_ISO" ]]; then
            warn "virtio-win ISO not found — skipping injection."
        else
            FIRST_DISK="${DEST_DIR}/${VM_NAME}_disk0.qcow2"
            info "Injecting virtio drivers..."
            virt-customize -a "$FIRST_DISK" --attach "$VIRTIO_ISO" \
                --run-command 'for inf in $(find /run/mount/ -name "*.inf" 2>/dev/null); do pnputil /add-driver "$inf" /install; done' \
                2>/dev/null \
                && ok "Virtio drivers injected." \
                || warn "Virtio injection failed — VM will boot with original drivers."
        fi
    fi
fi

# Update state file — grep+printf avoids sed delimiter conflicts with | in paths
grep -v -E "^DEST_DISKS=|^STATUS=" "$STATE_FILE" > "${STATE_FILE}.tmp"
printf 'DEST_DISKS="%s"\nSTATUS="transferred"\n' "${DEST_DISK_LIST}" >> "${STATE_FILE}.tmp"
mv "${STATE_FILE}.tmp" "$STATE_FILE"
ok "State updated → ${STATE_FILE}"

echo ""
echo -e "${BOLD}${CYN}════════════════════════════════════════════${NC}"
echo -e "${BOLD}  Backup Extraction Complete — ${VM_NAME}${NC}"
echo -e "${BOLD}${CYN}════════════════════════════════════════════${NC}"
IFS='|' read -ra DEST_LIST <<< "$DEST_DISK_LIST"
for i in "${!DEST_LIST[@]}"; do
    echo "  disk${i} → ${DEST_LIST[$i]}"
done
echo -e "${BOLD}${CYN}════════════════════════════════════════════${NC}"
echo ""
echo "  Next: sudo ./03_define.sh ${VM_ID}"
