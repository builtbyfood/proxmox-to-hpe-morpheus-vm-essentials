#!/usr/bin/env bash
# =============================================================================
# 02_transfer.sh  v4.0
# Proxmox VE → HPE VM Essentials / KVM  — Disk Transfer
#
# Reads state from 01_discover.sh and transfers all disks.
#
# Transfer methods (auto-selected per disk):
#   nfs_qcow2  → snapshot chain check → scp (or flatten first if needed)
#   lvm / zvol → dd pipe from Proxmox → raw temp → qemu-img convert qcow2
#   dir        → snapshot chain check → scp or qemu-img convert pipe
#
# Snapshot chain detection:
#   Proxmox VM snapshots create qcow2 backing file chains. Copying only the
#   top overlay loses all backing data. This script detects chains and
#   flattens them on Proxmox before transfer using qemu-img convert.
#   LVM-thin and ZFS block devices are not affected (no chaining).
#
# USAGE:
#   ./02_transfer.sh <vm_id>
#   ./02_transfer.sh 102
# =============================================================================
set -euo pipefail

RED='\033[0;31m'; GRN='\033[0;32m'; YLW='\033[1;33m'
CYN='\033[0;36m'; BOLD='\033[1m'; NC='\033[0m'

info()  { echo -e "${CYN}[INFO]${NC}  $*"; }
ok()    { echo -e "${GRN}[ OK ]${NC}  $*"; }
warn()  { echo -e "${YLW}[WARN]${NC}  $*"; }
die()   { echo -e "${RED}[FAIL]${NC}  $*" >&2; exit 1; }
hdr()   { echo -e "\n${BOLD}${CYN}── $* ──${NC}"; }

# ── Snapshot chain detection + flatten ───────────────────────────────────────
# Proxmox VM snapshots create qcow2 overlay chains:
#   base.qcow2 ← snap1.qcow2 ← current (live writes)
# Copying only the top file loses all backing data.
# This function detects chains and flattens them on Proxmox before transfer.

check_and_flatten() {
    local src_path="$1"
    local disk_node="$2"
    local vm_id="$3"
    local disk_idx="$4"

    # Only applies to qcow2 files
    [[ "$src_path" != *.qcow2 ]] && { echo "$src_path"; return 0; }

    # Check for backing file on Proxmox
    local backing
    backing=$(ssh $SSH_OPTS "root@${disk_node}" \
        "qemu-img info '${src_path}' 2>/dev/null | grep '^backing file:'" \
        2>/dev/null || echo "")

    if [[ -z "$backing" ]]; then
        # No backing file — standalone qcow2, safe to copy directly
        echo "$src_path"
        return 0
    fi

    # Has a backing file — snapshot chain detected
    warn "Snapshot chain detected on disk ${disk_idx}:"
    warn "  ${backing}"
    warn "  Copying only the top layer would result in a broken/incomplete disk."
    echo ""

    # Check temp space on Proxmox for flattening
    local src_size
    src_size=$(ssh $SSH_OPTS "root@${disk_node}" \
        "qemu-img info '${src_path}' --output=json 2>/dev/null \
        | python3 -c \"import json,sys; print(json.load(sys.stdin)['virtual-size'])\"" \
        2>/dev/null || echo "0")
    local src_gb=$(( ${src_size:-0} / 1073741824 ))

    local tmp_avail
    tmp_avail=$(ssh $SSH_OPTS "root@${disk_node}" \
        "df --output=avail -B1 /tmp | tail -1" 2>/dev/null | tr -d ' ')
    local tmp_gb=$(( ${tmp_avail:-0} / 1073741824 ))

    info "  Disk virtual size : ${src_gb}GB"
    info "  Proxmox /tmp free : ${tmp_gb}GB"

    local flat_path="/tmp/pve_to_vme_flat_${vm_id}_disk${disk_idx}.qcow2"

    if (( ${tmp_avail:-0} < ${src_size:-1} )); then
        warn "  Not enough space in /tmp on ${disk_node} to flatten."
        warn "  Need ${src_gb}GB, have ${tmp_gb}GB."
        echo ""
        if [[ -t 0 ]]; then
            info "  Options:"
            info "  1) Flatten using a different path on Proxmox"
            info "  2) Skip this disk (migration will likely fail)"
            info "  3) Abort"
            ask "  Choice [1]:"; read -r _fc; _fc="${_fc:-1}"
            case "$_fc" in
                1)
                    ask "  Custom temp path on ${disk_node} (must have ${src_gb}GB free):"; \
                        read -r _cp
                    flat_path="${_cp}/pve_to_vme_flat_${vm_id}_disk${disk_idx}.qcow2"
                    ;;
                2)
                    warn "  Skipping chain flatten — transfer may produce broken disk."
                    echo "$src_path"; return 0
                    ;;
                *)
                    die "Aborted by user."
                    ;;
            esac
        else
            die "Snapshot chain on ${src_path} — not enough /tmp space on ${disk_node} to flatten.\nSet FLATTEN_PATH env var to a location with ${src_gb}GB free."
        fi
    fi

    info "  Flattening snapshot chain on ${disk_node}..."
    info "  This merges all snapshot layers into a single qcow2."
    info "  Output: ${flat_path}"
    info "  Size  : ~${src_gb}GB  (may take several minutes)"

    ssh $SSH_OPTS "root@${disk_node}" \
        "qemu-img convert -f qcow2 -O qcow2 \
         -o compression_type=zlib \
         '${src_path}' '${flat_path}'" \
        || die "Flattening failed for disk ${disk_idx} on ${disk_node}."

    ok "  Flattened → ${flat_path}"

    # Return the flattened path for transfer
    # Caller is responsible for cleanup after transfer
    echo "${flat_path}"
}


STATE_DIR="/var/tmp/pve-migration"
VM_ID="${1:-${PVE_VM_ID:-}}"
[[ -z "$VM_ID" ]] && die "Usage: $0 <vm_id>"

STATE_FILE="${STATE_DIR}/vm${VM_ID}.env"
[[ -f "$STATE_FILE" ]] || die "State file not found: ${STATE_FILE}\nRun 01_discover.sh first."

# shellcheck source=/dev/null
source "$STATE_FILE"

LOG_FILE="${STATE_DIR}/vm${VM_ID}.log"
exec > >(tee -a "$LOG_FILE") 2>&1

info "Task 02 — Disk Transfer"
info "VM   : ${VM_NAME}  (PVE ID ${VM_ID})"
info "Disks: ${VM_DISK_COUNT}"
info "Dest : ${DEST_DIR}"

# Use SSH key from state file (set by 01_discover.sh)
SSH_KEY="${SSH_KEY:-}"
if [[ -z "$SSH_KEY" ]] || [[ ! -f "$SSH_KEY" ]]; then
    # Detect fallback
    for _k in /root/.ssh/id_ed25519 /root/.ssh/id_rsa; do
        [[ -f "$_k" ]] && { SSH_KEY="$_k"; break; }; done
    if [[ -z "$SSH_KEY" ]] && [[ -n "${SUDO_USER:-}" ]]; then
        _uh=$(getent passwd "${SUDO_USER}" | cut -d: -f6)
        for _k in "${_uh}/.ssh/id_ed25519" "${_uh}/.ssh/id_rsa"; do
            [[ -f "$_k" ]] && { SSH_KEY="$_k"; break; }; done
    fi
fi
[[ -z "$SSH_KEY" ]] && die "No SSH key found — run ssh-keygen first."
info "SSH key: ${SSH_KEY}"
SSH_OPTS="-o StrictHostKeyChecking=no -o ConnectTimeout=15 -o ServerAliveInterval=60 -i ${SSH_KEY}"

mkdir -p "$DEST_DIR"

# ── Split pipe-delimited lists into arrays ────────────────────────────────────
IFS='|' read -ra PATHS  <<< "$PVE_DISK_PATHS"
IFS='|' read -ra FMTS   <<< "$PVE_DISK_FMTS"
IFS='|' read -ra BYTES  <<< "$PVE_DISK_BYTES"
IFS='|' read -ra DTYPES <<< "$DISK_TYPES"
IFS='|' read -ra DKEYS  <<< "$VM_DISK_KEYS_ORDERED"

DEST_DISK_LIST=""

for i in "${!PATHS[@]}"; do
    SRC_PATH="${PATHS[$i]}"
    SRC_FMT="${FMTS[$i]}"
    SRC_BYTES="${BYTES[$i]:-0}"
    D_TYPE="${DTYPES[$i]}"
    DISK_KEY="${DKEYS[$i]}"
    GB=$(( SRC_BYTES / 1073741824 ))

    DEST_QCOW="${DEST_DIR}/${VM_NAME}_disk${i}.qcow2"

    hdr "Disk $((i+1))/${VM_DISK_COUNT}: ${DISK_KEY}  [${D_TYPE}, ${GB}GB]"
    info "Source : ${SRC_PATH}"
    info "Dest   : ${DEST_QCOW}"

    case "$D_TYPE" in

        nfs_qcow2)
            # ── NFS qcow2 — check for snapshot chain, then scp ───────────────
            info "Transfer method: scp (NFS qcow2)"
            info "Checking for snapshot chains..."
            XFER_PATH=$(check_and_flatten "$SRC_PATH" "$DISK_NODE" "$VM_ID" "$i")
            FLATTENED=false
            [[ "$XFER_PATH" != "$SRC_PATH" ]] && FLATTENED=true

            scp $SSH_OPTS                 "root@${DISK_NODE}:${XFER_PATH}"                 "${DEST_QCOW}"                 || die "scp failed for disk ${i}"

            # Clean up flattened temp file on Proxmox
            if $FLATTENED; then
                info "Cleaning up flattened temp file on ${DISK_NODE}..."
                ssh $SSH_OPTS "root@${DISK_NODE}" "rm -f '${XFER_PATH}'" || true
            fi
            ;;

        lvm|zvol)
            # ── Block device — dd pipe → raw temp → qcow2 ────────────────────
            info "Transfer method: dd pipe (block device)"
            RAW_TMP="${DEST_DIR}/${VM_NAME}_disk${i}.raw"

            info "Streaming ${GB}GB from ${DISK_NODE}..."
            ssh $SSH_OPTS "root@${DISK_NODE}" \
                "dd if='${SRC_PATH}' bs=4M status=none" \
                | dd of="$RAW_TMP" bs=4M status=progress \
                || die "dd pipe failed for disk ${i}"

            info "Converting raw → qcow2..."
            qemu-img convert \
                -f raw -O qcow2 \
                -o compression_type=zlib \
                "$RAW_TMP" "$DEST_QCOW" \
                || die "qcow2 conversion failed for disk ${i}"

            rm -f "$RAW_TMP"
            ;;

        dir)
            # ── Directory storage — check for snapshot chain first ────────────
            if [[ "$SRC_FMT" == "qcow2" ]]; then
                info "Transfer method: scp (directory qcow2)"
                info "Checking for snapshot chains..."
                XFER_PATH=$(check_and_flatten "$SRC_PATH" "$DISK_NODE" "$VM_ID" "$i")
                FLATTENED=false
                [[ "$XFER_PATH" != "$SRC_PATH" ]] && FLATTENED=true

                scp $SSH_OPTS                     "root@${DISK_NODE}:${XFER_PATH}"                     "${DEST_QCOW}"                     || die "scp failed for disk ${i}"

                if $FLATTENED; then
                    info "Cleaning up flattened temp file on ${DISK_NODE}..."
                    ssh $SSH_OPTS "root@${DISK_NODE}" "rm -f '${XFER_PATH}'" || true
                fi
            else
                info "Transfer method: qemu-img convert pipe (directory raw)"
                RAW_TMP="${DEST_DIR}/${VM_NAME}_disk${i}.raw"
                ssh $SSH_OPTS "root@${DISK_NODE}" \
                    "qemu-img convert -f '${SRC_FMT}' -O raw '${SRC_PATH}' /dev/stdout 2>/dev/null" \
                    | dd of="$RAW_TMP" bs=4M status=progress \
                    || die "Transfer pipe failed for disk ${i}"

                qemu-img convert -f raw -O qcow2 \
                    -o compression_type=zlib \
                    "$RAW_TMP" "$DEST_QCOW" \
                    || die "Conversion failed for disk ${i}"
                rm -f "$RAW_TMP"
            fi
            ;;

        *)
            die "Unknown disk type '${D_TYPE}' for disk ${i}. Check state file."
            ;;
    esac

    # ── Verify output ─────────────────────────────────────────────────────────
    [[ -s "$DEST_QCOW" ]] || die "Output file missing or empty: ${DEST_QCOW}"

    QINFO=$(qemu-img info "$DEST_QCOW" 2>/dev/null) || die "qemu-img info failed on ${DEST_QCOW}"
    VSIZE=$(echo "$QINFO" | awk '/virtual size/{print $3,$4}')
    DSIZE=$(echo "$QINFO" | awk '/disk size/{print $3,$4}')
    ok "disk${i} → ${DEST_QCOW}"
    ok "  virtual=${VSIZE}  actual=${DSIZE}"

    DEST_DISK_LIST="${DEST_DISK_LIST}|${DEST_QCOW}"
done

# Strip leading |
DEST_DISK_LIST="${DEST_DISK_LIST#|}"

# ── NVRAM for UEFI ────────────────────────────────────────────────────────────
if [[ "$VM_BIOS" == "ovmf" && -n "$OVMF_VARS" ]]; then
    NVRAM_DEST="${DEST_DIR}/${VM_NAME}_VARS.fd"
    cp "$OVMF_VARS" "$NVRAM_DEST"
    ok "NVRAM template → ${NVRAM_DEST}"
fi

# ── Virtio driver injection for Windows ──────────────────────────────────────
if [[ "${OFFER_VIRTIO:-false}" == "true" ]] && [[ "$VM_OSTYPE" == win* ]]; then
    hdr "Virtio Driver Injection"
    if ! command -v virt-customize &>/dev/null; then
        warn "virt-customize not found — skipping virtio injection."
        warn "Install libguestfs-tools if needed."
    else
        VIRTIO_ISO=""
        for p in /usr/share/virtio-win/virtio-win.iso \
                 /var/lib/libvirt/images/virtio-win.iso \
                 /tmp/virtio-win.iso; do
            [[ -f "$p" ]] && { VIRTIO_ISO="$p"; break; }
        done

        if [[ -z "$VIRTIO_ISO" ]]; then
            warn "virtio-win ISO not found — skipping injection."
            warn "Download from: https://github.com/virtio-win/virtio-win-pkg-scripts"
            warn "Place at: /usr/share/virtio-win/virtio-win.iso"
        else
            FIRST_DISK="${DEST_DIR}/${VM_NAME}_disk0.qcow2"
            info "Injecting virtio drivers into ${FIRST_DISK}..."
            info "This may take several minutes..."
            virt-customize \
                -a "$FIRST_DISK" \
                --attach "$VIRTIO_ISO" \
                --run-command 'for inf in $(find /run/mount/ -name "*.inf" 2>/dev/null); do pnputil /add-driver "$inf" /install; done' \
                2>/dev/null && ok "Virtio drivers injected." \
                || warn "Virtio injection failed — VM will still boot with original drivers."
        fi
    fi
fi

# ── Update state file ─────────────────────────────────────────────────────────
# Use grep+printf to avoid sed delimiter conflicts (DEST_DISK_LIST contains |)
grep -v -E "^DEST_DISKS=|^STATUS=" "$STATE_FILE" > "${STATE_FILE}.tmp"
printf 'DEST_DISKS="%s"\nSTATUS="transferred"\n' "${DEST_DISK_LIST}" >> "${STATE_FILE}.tmp"
mv "${STATE_FILE}.tmp" "$STATE_FILE"

ok "State updated → ${STATE_FILE}"

echo ""
echo -e "${BOLD}${CYN}════════════════════════════════════════════${NC}"
echo -e "${BOLD}  Transfer Complete — ${VM_NAME}${NC}"
echo -e "${BOLD}${CYN}════════════════════════════════════════════${NC}"
IFS='|' read -ra DEST_LIST <<< "$DEST_DISK_LIST"
for i in "${!DEST_LIST[@]}"; do
    echo "  disk${i} → ${DEST_LIST[$i]}"
done
echo -e "${BOLD}${CYN}════════════════════════════════════════════${NC}"
echo ""
echo "  Next: ./03_define.sh ${VM_ID}"
