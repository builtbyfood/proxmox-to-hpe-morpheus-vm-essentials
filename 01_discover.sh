#!/usr/bin/env bash
# =============================================================================
# 01_discover.sh  v4.0
# Proxmox VE → HPE VM Essentials / KVM  — Discovery & Preflight
#
# Queries the Proxmox REST API to extract full VM configuration, resolves
# disk paths, checks power state, and writes a state file for subsequent
# scripts.
#
# INTERACTIVE (default):
#   ./01_discover.sh
#
# AUTOMATED (task/CI):
#   export PVE_HOST=10.0.0.10
#   export PVE_NODE=pve1
#   export PVE_VM_ID=102
#   export PVE_TOKEN_ID="root@pam!migration"
#   export PVE_TOKEN_SECRET="your-token-uuid"
#   export VME_DEST_PATH="/mnt/your-datastore-uuid"
#   export PVE_SHUTDOWN=true          # graceful shutdown if running
#   ./01_discover.sh --auto
#
# STATE FILE: /var/tmp/pve-migration/vm<id>.env  (bash-sourceable)
# =============================================================================
set -euo pipefail
set +H   # disable history expansion -- PVE token IDs contain ! (e.g. root@pam!migration)

# ── Colours ───────────────────────────────────────────────────────────────────
RED='\033[0;31m'; GRN='\033[0;32m'; YLW='\033[1;33m'
CYN='\033[0;36m'; BOLD='\033[1m'; NC='\033[0m'

info()  { echo -e "${CYN}[INFO]${NC}  $*"; }
ok()    { echo -e "${GRN}[ OK ]${NC}  $*"; }
warn()  { echo -e "${YLW}[WARN]${NC}  $*"; }
die()   { echo -e "${RED}[FAIL]${NC}  $*" >&2; exit 1; }

# ── SSH key detection (handles running as sudo) ───────────────────────────────
detect_ssh_key() {
    # Check root key first
    if [[ -f "/root/.ssh/id_ed25519" ]]; then echo "/root/.ssh/id_ed25519"; return; fi
    if [[ -f "/root/.ssh/id_rsa" ]];      then echo "/root/.ssh/id_rsa";      return; fi
    # Fall back to the invoking user's key (when running via sudo)
    if [[ -n "${SUDO_USER:-}" ]]; then
        local user_home
        user_home=$(getent passwd "${SUDO_USER}" | cut -d: -f6)
        if [[ -f "${user_home}/.ssh/id_ed25519" ]]; then echo "${user_home}/.ssh/id_ed25519"; return; fi
        if [[ -f "${user_home}/.ssh/id_rsa" ]];      then echo "${user_home}/.ssh/id_rsa";      return; fi
    fi
    echo ""
}

ask()   { printf "${BOLD}%s${NC} " "$*"; }
hdr()   { echo -e "\n${BOLD}${CYN}── $* ──${NC}"; }

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
STATE_DIR="/var/tmp/pve-migration"
AUTO=false
[[ "${1:-}" == "--auto" ]] && AUTO=true

# ── Dependency check ──────────────────────────────────────────────────────────
hdr "Checking dependencies"
MISSING=()
for cmd in curl python3 ssh qemu-img; do
    command -v "$cmd" &>/dev/null || MISSING+=("$cmd")
done

if [[ ${#MISSING[@]} -gt 0 ]]; then
    warn "Missing tools: ${MISSING[*]}"
    info "Attempting to install..."
    apt-get install -y "${MISSING[@]}" 2>/dev/null \
        || die "Could not install: ${MISSING[*]} — install manually and retry."
fi
ok "All dependencies present."

# ── Input gathering ───────────────────────────────────────────────────────────
hdr "Gathering inputs"

if $AUTO; then
    PVE_HOST="${PVE_HOST:?PVE_HOST required}"
    PVE_NODE="${PVE_NODE:?PVE_NODE required}"
    PVE_VM_ID="${PVE_VM_ID:?PVE_VM_ID required}"
    PVE_TOKEN_ID="${PVE_TOKEN_ID:?PVE_TOKEN_ID required}"
    PVE_TOKEN_SECRET="${PVE_TOKEN_SECRET:?PVE_TOKEN_SECRET required}"
    VME_DEST_PATH="${VME_DEST_PATH:?VME_DEST_PATH required}"
    PVE_SHUTDOWN="${PVE_SHUTDOWN:-false}"
    OFFER_VIRTIO="${OFFER_VIRTIO:-false}"
    START_VM="${START_VM:-false}"
    SKIP_PCI="${SKIP_PCI:-false}"
    VME_VM_NAME="${VME_VM_NAME:-}"  # Optional: rename VM on destination
else
    ask "Proxmox host IP:"; read -r PVE_HOST
    ask "Proxmox node name (e.g. pve1):"; read -r PVE_NODE
    ask "Proxmox VM ID:"; read -r PVE_VM_ID
    ask "PVE API token ID (e.g. root@pam!migration):"; read -r PVE_TOKEN_ID
    ask "PVE API token secret:"; read -rs PVE_TOKEN_SECRET; echo
    ask "VME destination datastore path:"; read -r VME_DEST_PATH
    ask "Graceful shutdown if VM is running? (y/N):"; read -r _sd
    [[ "${_sd,,}" == "y" ]] && PVE_SHUTDOWN=true || PVE_SHUTDOWN=false
    ask "Attempt virtio driver injection for Windows VMs? (y/N):"; read -r _vd
    [[ "${_vd,,}" == "y" ]] && OFFER_VIRTIO=true || OFFER_VIRTIO=false
    ask "Start VM automatically after migration completes? (y/N):"; read -r _sv
    [[ "${_sv,,}" == "y" ]] && START_VM=true || START_VM=false
fi

mkdir -p "$STATE_DIR"
chmod 777 "$STATE_DIR" 2>/dev/null || true

# Detect SSH key
SSH_KEY=$(detect_ssh_key)
if [[ -z "$SSH_KEY" ]]; then
    die "No SSH key found. Run: ssh-keygen -t ed25519 -f ~/.ssh/id_ed25519 -N \"\""  
fi
SSH_OPTS="-o StrictHostKeyChecking=no -o ConnectTimeout=15 -o ServerAliveInterval=30 -i ${SSH_KEY}"
info "SSH key: ${SSH_KEY}"

STATE_FILE="${STATE_DIR}/vm${PVE_VM_ID}.env"
LOG_FILE="${STATE_DIR}/vm${PVE_VM_ID}.log"
exec > >(tee -a "$LOG_FILE") 2>&1

info "Source  : VM ${PVE_VM_ID} on ${PVE_HOST} (node: ${PVE_NODE})"
info "Dest    : ${VME_DEST_PATH}"

# ── PVE API helper ────────────────────────────────────────────────────────────
pve_api() {
    local path="$1"
    local auth="PVEAPIToken=${PVE_TOKEN_ID}=${PVE_TOKEN_SECRET}"
    curl -sf \
        -H "Authorization: ${auth}" \
        "https://${PVE_HOST}:8006/api2/json${path}" \
        --insecure \
        || die "PVE API request failed: ${path}"
}

# Test API connectivity
hdr "Testing PVE API"
pve_api "/nodes" > /dev/null && ok "PVE API reachable."

# ── Fetch VM config ───────────────────────────────────────────────────────────
hdr "Fetching VM config"

CONFIG_FILE="${STATE_DIR}/vm${PVE_VM_ID}_config.json"
VARS_FILE="${STATE_DIR}/vm${PVE_VM_ID}_vars.sh"

# Fetch config to file — avoids stdin/eval pipeline issues
# -w "%{http_code}" prints the HTTP status code after the body
fetch_vm_config() {
    local node="$1"
    curl -sk \
        -H "Authorization: PVEAPIToken=${PVE_TOKEN_ID}=${PVE_TOKEN_SECRET}" \
        "https://${PVE_HOST}:8006/api2/json/nodes/${node}/qemu/${PVE_VM_ID}/config" \
        -o "${CONFIG_FILE}" \
        -w "%{http_code}" \
        2>/dev/null || echo "000"
}

HTTP_CODE=$(fetch_vm_config "${PVE_NODE}")
info "API response: HTTP ${HTTP_CODE}"

if [[ "$HTTP_CODE" != "200" ]]; then
    warn "VM ${PVE_VM_ID} not on ${PVE_NODE} (HTTP ${HTTP_CODE}) — searching all nodes..."
    NODES=$(curl -sk \
        -H "Authorization: PVEAPIToken=${PVE_TOKEN_ID}=${PVE_TOKEN_SECRET}" \
        "https://${PVE_HOST}:8006/api2/json/nodes" \
        2>/dev/null \
        | python3 -c "import json,sys; print(' '.join(n['node'] for n in json.load(sys.stdin).get('data',[])))" \
        2>/dev/null || echo "")
    FOUND_NODE=""
    for node in $NODES; do
        [[ "$node" == "$PVE_NODE" ]] && continue
        CODE=$(fetch_vm_config "$node")
        if [[ "$CODE" == "200" ]]; then
            FOUND_NODE="$node"
            PVE_NODE="$node"
            ok "Found VM ${PVE_VM_ID} on node: ${node}"
            break
        fi
    done
    [[ -z "$FOUND_NODE" ]] && die "VM ${PVE_VM_ID} not found on any node. Check VM ID and token permissions."
fi

ok "Config fetched → ${CONFIG_FILE}"

# Parse config using separate python script (avoids eval/heredoc nesting issues)
python3 "${SCRIPT_DIR}/parse_config.py" "${CONFIG_FILE}" "${VARS_FILE}" \
    || die "Config parse failed — inspect: cat ${CONFIG_FILE}"

# Source the generated vars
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

ok "VM: ${VM_NAME}  ${VM_VCPUS}vCPU  ${VM_MEMORY_MB}MB  ${VM_OSTYPE}  ${VM_BIOS^^}  ${VM_MACHINE_TYPE}"
ok "NIC: ${VM_NIC_MODEL}  MAC: ${VM_MAC}"
[[ -n "$VM_USB_DEVS" ]] && info "USB passthrough: ${VM_USB_DEVS}"
[[ -n "$VM_PCI_DEVS" ]] && info "PCI passthrough: ${VM_PCI_DEVS}"

# ── Power state ───────────────────────────────────────────────────────────────
hdr "Checking VM power state"
VM_STATUS=$(pve_api "/nodes/${PVE_NODE}/qemu/${PVE_VM_ID}/status/current" \
    | python3 -c "import json,sys; print(json.load(sys.stdin)['data']['status'])")
info "VM status: ${VM_STATUS}"

if [[ "$VM_STATUS" == "running" ]]; then
    if [[ "$PVE_SHUTDOWN" != "true" ]]; then
        die "VM '${VM_NAME}' is running. Set PVE_SHUTDOWN=true or stop it manually."
    fi
    info "Sending graceful ACPI shutdown..."
    local _auth="PVEAPIToken=${PVE_TOKEN_ID}=${PVE_TOKEN_SECRET}"
    curl -sf -X POST \
        -H "Authorization: ${_auth}" \
        "https://${PVE_HOST}:8006/api2/json/nodes/${PVE_NODE}/qemu/${PVE_VM_ID}/status/shutdown" \
        -d "forceStop=0&timeout=120" \
        --insecure > /dev/null

    info "Waiting for shutdown (max 120s)..."
    DEADLINE=$(( $(date +%s) + 120 ))
    while (( $(date +%s) < DEADLINE )); do
        sleep 10
        VM_STATUS=$(pve_api "/nodes/${PVE_NODE}/qemu/${PVE_VM_ID}/status/current" \
            | python3 -c "import json,sys; print(json.load(sys.stdin)['data']['status'])")
        ELAPSED=$(( $(date +%s) - (DEADLINE - 120) ))
        info "${ELAPSED}s — ${VM_STATUS}"
        [[ "$VM_STATUS" == "stopped" ]] && { ok "VM stopped cleanly."; break; }
    done
    [[ "$VM_STATUS" != "stopped" ]] \
        && die "VM did not stop within 120s. Stop it manually and re-run."
elif [[ "$VM_STATUS" == "stopped" ]]; then
    ok "VM is stopped — safe to migrate."
else
    warn "Unexpected VM status '${VM_STATUS}' — proceeding."
fi

# ── Resolve disk paths ────────────────────────────────────────────────────────
hdr "Resolving disk paths"

# We need SSH to the correct node for pvesm path
# Find which node actually has the storage (may differ from VM node)
DISK_NODE="$PVE_HOST"  # default

PVE_DISK_PATHS=""
PVE_DISK_FMTS=""
PVE_DISK_BYTES=""
DISK_TYPES=""     # nfs_qcow2 | lvm | zvol | dir
TOTAL_BYTES=0
DISK_COUNT=0

for disk_key_entry in $VM_DISK_KEYS; do
    DISK_KEY="${disk_key_entry%%:*}"
    REST="${disk_key_entry#*:}"
    STORAGE="${REST%%:*}"
    VOLNAME="${REST#*:}"

    info "Resolving ${DISK_KEY}: ${STORAGE}:${VOLNAME}"

    # Get storage info from PVE API to find which node owns it
    STORAGE_INFO=$(pve_api "/nodes/${PVE_NODE}/storage/${STORAGE}/status" 2>/dev/null \
        || echo '{"data":{}}')
    STORAGE_TYPE=$(echo "$STORAGE_INFO" | python3 -c \
        "import json,sys; print(json.load(sys.stdin).get('data',{}).get('type','unknown'))" 2>/dev/null \
        || echo "unknown")

    # Try to get path from PVE API storage content
    VOL_ID="${STORAGE}:${VOLNAME}"
    CONTENT_JSON=$(pve_api "/nodes/${PVE_NODE}/storage/${STORAGE}/content" 2>/dev/null \
        || echo '{"data":[]}')

    PATH_FROM_API=$(echo "$CONTENT_JSON" | python3 -c "
import json,sys
items = json.load(sys.stdin).get('data',[])
if not isinstance(items, list): items = [items]
vol_id = '${VOL_ID}'
volname = '${VOLNAME}'
match = next((x for x in items if x.get('volid')==vol_id), None)
if not match:
    match = next((x for x in items if volname in x.get('volid','')), None)
if match:
    print(match.get('path',''))
    print(match.get('format','raw'))
    print(str(match.get('size',0)))
else:
    print('')
    print('raw')
    print('0')
" 2>/dev/null || printf "\nraw\n0")

    DISK_PATH=$(echo "$PATH_FROM_API" | sed -n '1p')
    DISK_FMT=$(echo "$PATH_FROM_API"  | sed -n '2p')
    DISK_SIZE=$(echo "$PATH_FROM_API" | sed -n '3p')

    # If no path from API (LVM-thin, ZFS, etc.) — try pvesm path via SSH
    if [[ -z "$DISK_PATH" ]]; then
        info "  Path not in API — resolving via pvesm on ${PVE_HOST}..."
        DISK_PATH=$(ssh -o StrictHostKeyChecking=no -o ConnectTimeout=10 -i "${SSH_KEY}" \
            "root@${PVE_HOST}" "pvesm path '${VOL_ID}'" 2>/dev/null || echo "")

        # If still empty, try other cluster nodes (disk may live on different node)
        if [[ -z "$DISK_PATH" ]]; then
            warn "  Not found on ${PVE_HOST} — searching other cluster nodes..."
            CLUSTER_NODES=$(curl -sk \
                -H "Authorization: PVEAPIToken=${PVE_TOKEN_ID}=${PVE_TOKEN_SECRET}" \
                "https://${PVE_HOST}:8006/api2/json/nodes" \
                2>/dev/null \
                | python3 -c "
import json,sys
nodes = json.load(sys.stdin).get('data',[])
print(' '.join(n['node'] for n in nodes))
" 2>/dev/null || echo "")
            for _cnode in $CLUSTER_NODES; do
                [[ "$_cnode" == "$PVE_NODE" ]] && continue
                # Resolve node IP from cluster status
                _cip=$(curl -sk \
                    -H "Authorization: PVEAPIToken=${PVE_TOKEN_ID}=${PVE_TOKEN_SECRET}" \
                    "https://${PVE_HOST}:8006/api2/json/nodes/${_cnode}/status" \
                    2>/dev/null \
                    | python3 -c "import json,sys; d=json.load(sys.stdin).get('data',{}); print(d.get('ip',d.get('name','')))" \
                    2>/dev/null || echo "")
                [[ -z "$_cip" ]] && continue
                _test=$(ssh -o StrictHostKeyChecking=no -o ConnectTimeout=5 -i "${SSH_KEY}" \
                    "root@${_cip}" "pvesm path '${VOL_ID}' 2>/dev/null" 2>/dev/null || echo "")
                if [[ -n "$_test" ]]; then
                    DISK_PATH="$_test"
                    DISK_NODE="$_cip"
                    info "  Found on cluster node ${_cnode} (${_cip})"
                    break
                fi
            done
        fi
    fi

    [[ -z "$DISK_PATH" ]] && die "Could not resolve path for ${VOL_ID}"

    # Detect disk type
    if [[ "$DISK_PATH" == *.qcow2 ]]; then
        D_TYPE="nfs_qcow2"
        DISK_FMT="qcow2"
        # Get actual size from the file
        DISK_SIZE=$(ssh -o StrictHostKeyChecking=no -i "${SSH_KEY}" "root@${PVE_HOST}" \
            "python3 -c \"import json,subprocess; r=subprocess.run(['qemu-img','info','--output=json','${DISK_PATH}'],capture_output=True,text=True); d=json.loads(r.stdout); print(d['virtual-size'])\"" \
            2>/dev/null || echo "0")
    elif [[ "$DISK_PATH" == /dev/zvol/* ]]; then
        D_TYPE="zvol"
        DISK_FMT="raw"
    elif [[ "$DISK_PATH" == /dev/* ]]; then
        D_TYPE="lvm"
        DISK_FMT="raw"
    else
        D_TYPE="dir"
    fi

    ok "  ${DISK_PATH}  [${DISK_FMT}, type=${D_TYPE}, $(( ${DISK_SIZE:-0} / 1073741824 ))GB]"

    # Append to lists (space-separated, paths may have spaces — use | as delimiter)
    PVE_DISK_PATHS="${PVE_DISK_PATHS}|${DISK_PATH}"
    PVE_DISK_FMTS="${PVE_DISK_FMTS}|${DISK_FMT}"
    PVE_DISK_BYTES="${PVE_DISK_BYTES}|${DISK_SIZE:-0}"
    DISK_TYPES="${DISK_TYPES}|${D_TYPE}"
    DISK_KEYS_ORDERED="${DISK_KEYS_ORDERED:-}|${DISK_KEY}"
    TOTAL_BYTES=$(( TOTAL_BYTES + ${DISK_SIZE:-0} ))
    DISK_COUNT=$(( DISK_COUNT + 1 ))
done

# Strip leading |
PVE_DISK_PATHS="${PVE_DISK_PATHS#|}"
PVE_DISK_FMTS="${PVE_DISK_FMTS#|}"
PVE_DISK_BYTES="${PVE_DISK_BYTES#|}"
DISK_TYPES="${DISK_TYPES#|}"
DISK_KEYS_ORDERED="${DISK_KEYS_ORDERED#|}"

ok "${DISK_COUNT} disk(s) resolved  ($(( TOTAL_BYTES / 1073741824 ))GB total)"

# ── Destination space check ───────────────────────────────────────────────────
hdr "Checking destination space"
DEST_DIR="${VME_DEST_PATH}/${VM_NAME}"
mkdir -p "$DEST_DIR"

AVAIL=$(df --output=avail -B1 "${VME_DEST_PATH}" | tail -1 | tr -d ' ')
NEED=$(( TOTAL_BYTES * 2 ))   # space for raw temp + qcow2 output

if (( AVAIL < NEED )); then
    die "Not enough space: need $(( NEED/1073741824 ))GB, have $(( AVAIL/1073741824 ))GB free."
fi
ok "Space OK — need $(( NEED/1073741824 ))GB, have $(( AVAIL/1073741824 ))GB free."

# ── OVMF check ────────────────────────────────────────────────────────────────
OVMF_CODE=""
OVMF_VARS=""
if [[ "$VM_BIOS" == "ovmf" ]]; then
    for p in /usr/share/OVMF/OVMF_CODE_4M.fd /usr/share/OVMF/OVMF_CODE.fd /usr/share/ovmf/OVMF.fd; do
        [[ -f "$p" ]] && { OVMF_CODE="$p"; break; }
    done
    for p in /usr/share/OVMF/OVMF_VARS_4M.fd /usr/share/OVMF/OVMF_VARS.fd /usr/share/ovmf/OVMF_VARS.fd; do
        [[ -f "$p" ]] && { OVMF_VARS="$p"; break; }
    done
    [[ -n "$OVMF_CODE" ]] && ok "OVMF: ${OVMF_CODE}" \
        || warn "OVMF firmware not found — install 'ovmf' package."
fi

# ── Detect OVS bridge ─────────────────────────────────────────────────────────
OVS_BRIDGE=""
if command -v ovs-vsctl &>/dev/null; then
    # Check if the bridge is OVS
    OVS_BRIDGE=$(ovs-vsctl list-br 2>/dev/null | head -1 || true)
fi

# ── Write state file ──────────────────────────────────────────────────────────
hdr "Writing state file"

cat > "$STATE_FILE" << ENVEOF
# pve-migration state — vm${PVE_VM_ID}
# Generated: $(date)
PVE_HOST="${PVE_HOST}"
PVE_NODE="${PVE_NODE}"
PVE_VM_ID="${PVE_VM_ID}"
PVE_TOKEN_ID="${PVE_TOKEN_ID}"
SSH_KEY="${SSH_KEY}"
DISK_NODE="${DISK_NODE}"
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
VM_DISK_KEYS_ORDERED="${DISK_KEYS_ORDERED}"
VM_DISK_COUNT="${DISK_COUNT}"
PVE_DISK_PATHS="${PVE_DISK_PATHS}"
PVE_DISK_FMTS="${PVE_DISK_FMTS}"
PVE_DISK_BYTES="${PVE_DISK_BYTES}"
DISK_TYPES="${DISK_TYPES}"
VM_USB_DEVS="${VM_USB_DEVS}"
VM_PCI_DEVS="${VM_PCI_DEVS}"
VME_DEST_PATH="${VME_DEST_PATH}"
DEST_DIR="${DEST_DIR}"
DEST_DISKS=""
OVMF_CODE="${OVMF_CODE}"
OVMF_VARS="${OVMF_VARS}"
OFFER_VIRTIO="${OFFER_VIRTIO:-false}"
START_VM="${START_VM:-false}"
SKIP_PCI="${SKIP_PCI:-false}"
VME_VM_NAME="${VME_VM_NAME}"
STATUS="discovered"
ENVEOF

ok "State written → ${STATE_FILE}"
info "Log     → ${LOG_FILE}"

echo ""
echo -e "${BOLD}${CYN}════════════════════════════════════════════${NC}"
echo -e "${BOLD}  Discovery Complete — ${VM_NAME}${NC}"
echo -e "${BOLD}${CYN}════════════════════════════════════════════${NC}"
echo "  VM        : ${VM_NAME}  (PVE ID ${PVE_VM_ID})"
echo "  Source    : ${PVE_HOST}/${PVE_NODE}"
echo "  Dest      : ${DEST_DIR}"
echo "  Resources : ${VM_VCPUS} vCPU  ${VM_MEMORY_MB}MB  ${VM_OSTYPE}  ${VM_BIOS^^}"
echo "  Machine   : ${VM_MACHINE_TYPE}"
echo "  Disk bus  : ${VM_DISK_BUS_DEFAULT}  (${DISK_COUNT} disk(s))"
echo "  NIC       : ${VM_NIC_MODEL}  ${VM_MAC}"
[[ -n "$VM_USB_DEVS" ]] && echo "  USB       : ${VM_USB_DEVS}"
[[ -n "$VM_PCI_DEVS" ]] && echo "  PCI       : ${VM_PCI_DEVS}"
echo -e "${BOLD}${CYN}════════════════════════════════════════════${NC}"
echo ""
echo "  Next: ./02_transfer.sh ${PVE_VM_ID}"
