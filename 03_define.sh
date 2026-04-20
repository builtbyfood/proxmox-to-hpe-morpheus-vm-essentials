#!/usr/bin/env bash
# =============================================================================
# 03_define.sh  v4.0
# Proxmox VE → HPE VM Essentials / KVM  — Define VM
#
# Generates libvirt XML from migration state and defines the VM with virsh.
# If a placeholder VM was provisioned first (Morpheus/VME provisioning flow),
# uses --redefine to replace it. Otherwise does a fresh define.
#
# USAGE:
#   ./03_define.sh <vm_id> [bridge_name]
#   ./03_define.sh 102
#   ./03_define.sh 102 vlan210
#
# If bridge_name is not provided, auto-detects from existing VMs on this host.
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
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
GEN_XML="${SCRIPT_DIR}/gen_xml.py"

VM_ID="${1:-${PVE_VM_ID:-}}"
BRIDGE_ARG="${2:-}"

[[ -z "$VM_ID" ]] && die "Usage: $0 <vm_id> [bridge_name]"
[[ -f "$GEN_XML" ]] || die "gen_xml.py not found at ${GEN_XML}"

STATE_FILE="${STATE_DIR}/vm${VM_ID}.env"
[[ -f "$STATE_FILE" ]] || die "State file not found: ${STATE_FILE}\nRun 01_discover.sh and 02_transfer.sh first."

source "$STATE_FILE"

LOG_FILE="${STATE_DIR}/vm${VM_ID}.log"
exec > >(tee -a "$LOG_FILE") 2>&1

[[ -z "$DEST_DISKS" ]] && die "No DEST_DISKS in state — did 02_transfer.sh complete?"

info "Task 03 — Define VM"
info "VM   : ${VM_NAME}  (PVE ID ${VM_ID})"
info "Disks: ${DEST_DISKS}"

# ── Boot disk selection ───────────────────────────────────────────────────────
# If multiple disks, ask which one to boot from.
# This matters when the first disk (e.g. ide0) is sparse/empty and the
# OS lives on the second disk (e.g. ide1).
IFS='|' read -ra _DISK_CHECK <<< "$DEST_DISKS"
BOOT_DISK_IDX=0

if (( ${#_DISK_CHECK[@]} > 1 )) && [[ -t 0 ]]; then
    echo ""
    hdr "Boot Disk Selection"
    info "Multiple disks found — select which disk to boot from:"
    for _i in "${!_DISK_CHECK[@]}"; do
        _sz=$(qemu-img info "${_DISK_CHECK[$_i]}" 2>/dev/null               | awk '/disk size/{print $3,$4}')
        echo "  $(( _i + 1 ))) disk${_i}: $(basename "${_DISK_CHECK[$_i]}")  [${_sz}]"
    done
    echo ""
    ask "Boot from disk number [1]:"; read -r _boot_choice
    _boot_choice="${_boot_choice:-1}"
    BOOT_DISK_IDX=$(( _boot_choice - 1 ))
    info "Booting from: disk${BOOT_DISK_IDX} ($(basename "${_DISK_CHECK[$BOOT_DISK_IDX]}"))"
fi

# Write boot disk index to state for gen_xml.py
grep -v "^BOOT_DISK_IDX=" "$STATE_FILE" > "${STATE_FILE}.tmp" || true
echo "BOOT_DISK_IDX="${BOOT_DISK_IDX}"" >> "${STATE_FILE}.tmp"
mv "${STATE_FILE}.tmp" "$STATE_FILE"

# ── Detect bridge if not provided ─────────────────────────────────────────────
hdr "Detecting OVS bridge"

if [[ -n "$BRIDGE_ARG" ]]; then
    BRIDGE="$BRIDGE_ARG"
    ok "Using specified bridge: ${BRIDGE}"
else
    # Auto-detect from OVS
    BRIDGE=$(ovs-vsctl list-br 2>/dev/null | grep -E "^vlan|^ovs|^vm" | head -1 || true)
    if [[ -z "$BRIDGE" ]]; then
        # Fall back to bridge used by first running VM
        BRIDGE=$(virsh list --name 2>/dev/null | head -1 | xargs -I{} virsh dumpxml {} 2>/dev/null \
            | grep -oP "(?<=<source bridge=')[^']+" | head -1 || true)
    fi
    [[ -z "$BRIDGE" ]] && die "Could not auto-detect bridge. Pass it as: $0 ${VM_ID} <bridge_name>"
    ok "Auto-detected bridge: ${BRIDGE}"
fi

# Write bridge to state
sed -i "s|^VME_BRIDGE=.*|VME_BRIDGE=\"${BRIDGE}\"|" "$STATE_FILE" 2>/dev/null \
    || echo "VME_BRIDGE=\"${BRIDGE}\"" >> "$STATE_FILE"

# ── PCI passthrough check ────────────────────────────────────────────────────
if [[ -n "$VM_PCI_DEVS" ]]; then
    hdr "PCI Passthrough"
    info "Source VM has PCI passthrough: ${VM_PCI_DEVS}"
    UNAVAILABLE_PCI=""
    for addr in $VM_PCI_DEVS; do
        if [[ ! -d "/sys/bus/pci/devices/0000:${addr}" ]]; then
            UNAVAILABLE_PCI="${UNAVAILABLE_PCI} ${addr}"
        fi
    done

    if [[ -n "$UNAVAILABLE_PCI" ]]; then
        warn "These PCI devices are NOT present on this host:${UNAVAILABLE_PCI}"
        warn "This is normal when temporarily migrating to an interim host."
        echo ""
        if [[ -t 0 ]]; then
            # Interactive — ask user
            ask "Include PCI devices in XML (commented out, preserved for later)? (Y/n):"
            read -r _pci_ans
            [[ "${_pci_ans,,}" == "n" ]] && SKIP_PCI=true || SKIP_PCI=false
        else
            # Non-interactive — default to keep (commented out)
            SKIP_PCI="${SKIP_PCI:-false}"
        fi

        if [[ "$SKIP_PCI" == "true" ]]; then
            info "PCI entries will be omitted from XML."
            # Temporarily clear PCI devs for this run only
            sed -i "s|^VM_PCI_DEVS=.*|VM_PCI_DEVS=""|" "${STATE_FILE}"
            VM_PCI_DEVS=""
        else
            info "PCI entries kept as XML comments — uncomment when VM moves to correct host."
        fi
    else
        ok "All PCI devices present on this host."
    fi
fi

# ── Verify disk files ─────────────────────────────────────────────────────────
hdr "Verifying disk files"
IFS='|' read -ra DEST_LIST <<< "$DEST_DISKS"
for disk in "${DEST_LIST[@]}"; do
    [[ -s "$disk" ]] || die "Disk file missing or empty: ${disk}\nRe-run 02_transfer.sh"
    SIZE=$(qemu-img info "$disk" 2>/dev/null | awk '/virtual size/{print $3,$4}')
    ok "${disk}  [${SIZE}]"
done

# ── Generate XML ──────────────────────────────────────────────────────────────
hdr "Generating libvirt XML"

XML_FILE="${DEST_DIR}/${VM_NAME}.xml"

python3 "$GEN_XML" \
    --state "$STATE_FILE" \
    --out   "$XML_FILE" \
    --bridge "$BRIDGE"

# Validate XML with xmllint if available
if command -v xmllint &>/dev/null; then
    xmllint --noout "$XML_FILE" 2>/dev/null \
        && ok "XML validated." \
        || warn "XML validation warning — attempting define anyway."
fi

info "XML → ${XML_FILE}"

# Show the disk/NIC section for quick review
echo ""
echo "  Machine : $(grep -oP '(?<=machine=.)[^\"]+' "$XML_FILE" | head -1)"
echo "  Disks   :"
grep "<target dev=" "$XML_FILE" | sed "s/^/    /"
echo "  NIC     :"
grep -E "<model type|<source bridge|virtualport" "$XML_FILE" | sed "s/^/    /"
echo ""

# ── Handle existing domain ────────────────────────────────────────────────────
hdr "Registering with libvirt"

if virsh dominfo "$VM_NAME" &>/dev/null 2>&1; then
    warn "Domain '${VM_NAME}' already exists."
    DOM_STATE=$(virsh domstate "$VM_NAME" 2>/dev/null || echo "unknown")
    if [[ "$DOM_STATE" == "running" ]]; then
        warn "Domain is running — stopping it first."
        virsh destroy "$VM_NAME" 2>/dev/null || true
        sleep 2
    fi

    # Check if this was a Morpheus placeholder (small disk, different UUID)
    EXISTING_UUID=$(virsh dumpxml "$VM_NAME" 2>/dev/null \
        | grep -oP '(?<=<uuid>)[^<]+' | head -1 || echo "")
    if [[ "$EXISTING_UUID" != "$VM_UUID" ]]; then
        info "Existing domain has different UUID (${EXISTING_UUID}) — this is a placeholder."
        info "Replacing with migrated VM XML (--redefine)."

        # Find and note the placeholder disk for cleanup
        PLACEHOLDER_DISK=$(virsh dumpxml "$VM_NAME" 2>/dev/null \
            | grep -oP "(?<=<source file=')[^']+" | head -1 || echo "")
        [[ -n "$PLACEHOLDER_DISK" ]] && \
            info "Placeholder disk (will be left in place): ${PLACEHOLDER_DISK}"
    fi

    virsh undefine "$VM_NAME" --nvram 2>/dev/null \
        || virsh undefine "$VM_NAME" 2>/dev/null \
        || true
fi

# Define the VM
virsh define "$XML_FILE" \
    || die "virsh define failed. Inspect XML at: ${XML_FILE}"

ok "Domain '${VM_NAME}' defined."

# Verify
DOM_STATE=$(virsh domstate "$VM_NAME" 2>/dev/null || echo "unknown")
info "Domain state: ${DOM_STATE}"

# ── Update state ──────────────────────────────────────────────────────────────
sed -i "s|^STATUS=.*|STATUS=\"defined\"|" "$STATE_FILE"

echo ""
echo -e "${BOLD}${CYN}════════════════════════════════════════════${NC}"
echo -e "${BOLD}  VM Defined — ${VM_NAME}${NC}"
echo -e "${BOLD}${CYN}════════════════════════════════════════════${NC}"
echo "  Machine  : ${VM_MACHINE_TYPE}"
echo "  Firmware : ${VM_BIOS^^}"
echo "  Bridge   : ${BRIDGE}"
echo "  XML      : ${XML_FILE}"
echo ""
echo "  Start    : sudo virsh start ${VM_NAME}"
echo "  VNC      : sudo virsh vncdisplay ${VM_NAME}"
echo "  Console  : sudo virsh console ${VM_NAME}"
echo -e "${BOLD}${CYN}════════════════════════════════════════════${NC}"
echo ""
echo "  Next: ./04_validate.sh ${VM_ID}"
