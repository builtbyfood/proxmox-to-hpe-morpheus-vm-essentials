#!/usr/bin/env bash
# =============================================================================
# 04_validate.sh  v4.0
# Proxmox VE → HPE VM Essentials / KVM  — Validate & Start
#
# Verifies migration success, optionally starts the VM, and prints
# connection info.
#
# USAGE:
#   ./04_validate.sh <vm_id> [--start] [--cleanup]
#   ./04_validate.sh 102 --start
#
# FLAGS:
#   --start    Start VM after validation
#   --cleanup  Remove state file on success
# =============================================================================
set -euo pipefail

RED='\033[0;31m'; GRN='\033[0;32m'; YLW='\033[1;33m'
CYN='\033[0;36m'; BOLD='\033[1m'; NC='\033[0m'

info()  { echo -e "${CYN}[INFO]${NC}  $*"; }
ok()    { echo -e "${GRN}[ OK ]${NC}  $*"; }
warn()  { echo -e "${YLW}[WARN]${NC}  $*"; }
die()   { echo -e "${RED}[FAIL]${NC}  $*" >&2; exit 1; }
hdr()   { echo -e "\n${BOLD}${CYN}── $* ──${NC}"; }

STATE_DIR="/var/tmp/pve-migration"

# Parse args
VM_ID=""
DO_START=false
DO_CLEANUP=false

for arg in "$@"; do
    case "$arg" in
        --start)   DO_START=true ;;
        --cleanup) DO_CLEANUP=true ;;
        *)         VM_ID="$arg" ;;
    esac
done

# Auto mode env vars
[[ -z "$VM_ID" ]] && VM_ID="${PVE_VM_ID:-}"
[[ "${START_VM:-false}" == "true" ]] && DO_START=true
[[ "${CLEANUP_STATE:-false}" == "true" ]] && DO_CLEANUP=true

[[ -z "$VM_ID" ]] && die "Usage: $0 <vm_id> [--start] [--cleanup]"

STATE_FILE="${STATE_DIR}/vm${VM_ID}.env"
[[ -f "$STATE_FILE" ]] || die "State file not found: ${STATE_FILE}"

source "$STATE_FILE"

# Honour START_VM from state file (set during 01_discover.sh)
[[ "${START_VM:-false}" == "true" ]] && DO_START=true

LOG_FILE="${STATE_DIR}/vm${VM_ID}.log"
exec > >(tee -a "$LOG_FILE") 2>&1

info "Task 04 — Validate & Start"
info "VM : ${VM_NAME}  (PVE ID ${VM_ID})"

ERRORS=0

# ── Domain defined? ───────────────────────────────────────────────────────────
hdr "Checking libvirt domain"
if virsh dominfo "$VM_NAME" &>/dev/null 2>&1; then
    DOM_STATE=$(virsh domstate "$VM_NAME" 2>/dev/null || echo "unknown")
    ok "Domain '${VM_NAME}' defined  (state: ${DOM_STATE})"
else
    warn "Domain '${VM_NAME}' not found in libvirt."
    (( ERRORS++ ))
fi

# ── Disk files ────────────────────────────────────────────────────────────────
hdr "Checking disk files"
if [[ -n "$DEST_DISKS" ]]; then
    IFS='|' read -ra DEST_LIST <<< "$DEST_DISKS"
    for i in "${!DEST_LIST[@]}"; do
        disk="${DEST_LIST[$i]}"
        if [[ -s "$disk" ]]; then
            INFO=$(qemu-img info "$disk" 2>/dev/null \
                | awk '/virtual size/{vs=$3" "$4} /disk size/{ds=$3" "$4} END{print "virtual="vs" actual="ds}')
            ok "disk${i}: ${disk}  [${INFO}]"
        else
            warn "disk${i}: MISSING or empty: ${disk}"
            (( ERRORS++ ))
        fi
    done
else
    warn "No DEST_DISKS in state file."
    (( ERRORS++ ))
fi

# ── NVRAM for UEFI ────────────────────────────────────────────────────────────
if [[ "$VM_BIOS" == "ovmf" ]]; then
    hdr "Checking UEFI NVRAM"
    NVRAM="${DEST_DIR}/${VM_NAME}_VARS.fd"
    if [[ -f "$NVRAM" ]]; then
        ok "NVRAM: ${NVRAM}"
    else
        warn "NVRAM not found: ${NVRAM}"
        warn "VM may not boot UEFI — ensure ovmf is installed."
    fi
fi

# ── XML file on disk ──────────────────────────────────────────────────────────
XML_FILE="${DEST_DIR}/${VM_NAME}.xml"
[[ -f "$XML_FILE" ]] && ok "XML: ${XML_FILE}" \
    || warn "XML not found at ${XML_FILE} (non-fatal)"

# ── PCI device warnings ───────────────────────────────────────────────────────
if [[ -n "$VM_PCI_DEVS" ]]; then
    hdr "Checking PCI passthrough devices"
    for addr in $VM_PCI_DEVS; do
        if [[ -d "/sys/bus/pci/devices/0000:${addr}" ]]; then
            ok "PCI ${addr} — present on this host"
        else
            warn "PCI ${addr} — NOT found on this host (may need to be added later)"
        fi
    done
fi

# ── USB device info ───────────────────────────────────────────────────────────
if [[ -n "$VM_USB_DEVS" ]]; then
    hdr "USB passthrough devices"
    for dev in $VM_USB_DEVS; do
        VENDOR="${dev%%:*}"
        PRODUCT="${dev##*:}"
        if lsusb 2>/dev/null | grep -qi "${VENDOR}:${PRODUCT}"; then
            ok "USB ${dev} — present"
        else
            warn "USB ${dev} — not currently connected (VM will start, device can be plugged in later)"
        fi
    done
fi

# ── Fail if critical errors ───────────────────────────────────────────────────
if (( ERRORS > 0 )); then
    die "${ERRORS} validation error(s) found. Fix and re-run."
fi

ok "All critical validation checks passed."

# ── Optionally start ──────────────────────────────────────────────────────────
if $DO_START; then
    hdr "Starting VM"
    virsh start "$VM_NAME" \
        && ok "VM '${VM_NAME}' started." \
        || warn "virsh start returned an error — check console."

    sleep 5
    DOM_STATE=$(virsh domstate "$VM_NAME" 2>/dev/null || echo "unknown")
    info "State: ${DOM_STATE}"

    if [[ "$DOM_STATE" == "running" ]]; then
        ok "VM is running."
        sed -i "s|^STATUS=.*|STATUS=\"running\"|" "$STATE_FILE"
    else
        warn "VM state is '${DOM_STATE}' — may have crashed on boot."
        warn "Check: sudo virsh console ${VM_NAME}"
    fi
fi

# ── Connection info ───────────────────────────────────────────────────────────
VNC=$(virsh vncdisplay "$VM_NAME" 2>/dev/null || echo "N/A (start VM first)")

echo ""
echo -e "${BOLD}${CYN}════════════════════════════════════════════${NC}"
echo -e "${BOLD}  Migration Complete — ${VM_NAME}${NC}"
echo -e "${BOLD}${CYN}════════════════════════════════════════════${NC}"
echo "  Source   : PVE VM ${VM_ID} (${VM_OSTYPE})"
echo "  Storage  : ${DEST_DIR}"
echo "  Machine  : ${VM_MACHINE_TYPE}"
echo "  Firmware : ${VM_BIOS^^}"
echo "  Disks    : $(echo "$DEST_DISKS" | tr '|' '\n' | wc -l)"
echo "  Bridge   : ${VME_BRIDGE:-${BRIDGE:-unknown}}"
echo ""
echo "  Start    : sudo virsh start ${VM_NAME}"
echo "  VNC      : ${VNC}"
echo "  Console  : sudo virsh console ${VM_NAME}"
echo "  XML      : ${XML_FILE}"
echo ""
echo "  To add to Morpheus:"
echo "  Infrastructure → Clouds → [cloud] → VMs"
echo "  Find '${VM_NAME}' → Actions → Make Managed"
echo ""
# Show cleanup hint only if vma was locally installed
if [[ -f "/etc/pve-to-vme-backup.conf" ]]; then
    source /etc/pve-to-vme-backup.conf
    if [[ "${VMA_METHOD:-}" == "local" || "${VMA_METHOD:-}" == "source" ]]; then
        echo "  If you no longer need vma installed locally:"
        echo "  sudo ./setup_vma.sh --cleanup"
    fi
fi
echo -e "${BOLD}${CYN}════════════════════════════════════════════${NC}"

# ── Cleanup state file ────────────────────────────────────────────────────────
if $DO_CLEANUP; then
    rm -f "$STATE_FILE"
    info "State file removed."
else
    sed -i "s|^STATUS=.*|STATUS=\"complete\"|" "$STATE_FILE"
    info "State retained: ${STATE_FILE}"
fi

info "Log: ${LOG_FILE}"
