#!/usr/bin/env python3
"""
Proxmox -> HPE VM Essentials Migration Toolkit
Task 02 - Pre-flight Check

Reads state from Task 01. Verifies all prerequisites before export.
Installs sshpass and pv on Proxmox if missing.

MORPHEUS TASK SETUP
  Type        : Python Script
  Result Type : Key/Value Pairs
  Name        : Proxmox to VME - Task 2 of 7 - Pre-flight Check

MORPHEUS INPUTS (all required unless noted)
  vm_id                 - VM ID (matches Task 01)
  vme_host              - Target VME host IP or hostname
  vme_credential_id     - Morpheus credential ID for VME host SSH
  vme_storage_path      - Storage path on VME host (e.g. /var/morpheus/kvm/local)
  morpheus_network_id   - (optional) Override network ID from Task 01, or 'manual'
"""

import json
import sys
import os
import subprocess
import ssl
import urllib.request
import urllib.parse

STATE_DIR = '/var/morpheus/migration_state'

try:
    VM_ID        = str(morpheus['customOptions']['vm_id']).strip()
    VME_HOST     = morpheus['customOptions']['vme_host'].strip()
    VME_CRED_ID  = str(morpheus['customOptions']['vme_credential_id']).strip()
    VME_STORAGE  = morpheus['customOptions'].get('vme_storage_path',
                                                  '/var/morpheus/kvm/local').strip()
    NET_OVERRIDE = str(morpheus['customOptions'].get('morpheus_network_id', '')).strip()
except KeyError as e:
    print(f"[!] Missing required input: {e}")
    sys.exit(1)

MORPHEUS_URL   = morpheus['morpheus']['applianceUrl'].rstrip('/')
MORPHEUS_TOKEN = morpheus['morpheus']['apiAccessToken']
STATE_FILE     = f"{STATE_DIR}/{VM_ID}.json"

ctx = ssl.create_default_context()
ctx.check_hostname = False
ctx.verify_mode    = ssl.CERT_NONE

# Load state
try:
    with open(STATE_FILE) as f:
        state = json.load(f)
except Exception as e:
    print(f"[!] Cannot read state file {STATE_FILE}: {e}")
    print("    Run Task 01 - VM Discovery first.")
    sys.exit(1)

VM_NAME     = state.get('vm_name', f'vm-{VM_ID}')
VM_DISKS    = json.loads(state.get('vm_disks', '[]'))
VM_USB      = json.loads(state.get('vm_usb', '[]'))
VM_PCI      = json.loads(state.get('vm_pci', '[]'))
VM_HAS_EFI  = state.get('vm_has_efi', 'false').lower() == 'true'
VM_BIOS     = state.get('vm_bios', 'seabios')
PROXMOX_HOST = state.get('proxmox_host', '')
PROXMOX_USER = state.get('proxmox_user', '')
PROXMOX_NODE = state.get('proxmox_node', '')
PROX_CRED_ID = state.get('proxmox_credential_id', '')
NET_ID       = NET_OVERRIDE or state.get('morpheus_network_id', '')

PROXMOX_BASE = f"https://{PROXMOX_HOST}:8006/api2/json"

checks   = []
blockers = []
warnings = []


# ══════════════════════════════════════════════════════════════════════════════
# Helpers
# ══════════════════════════════════════════════════════════════════════════════

def fetch_credential(cred_id):
    url = f"{MORPHEUS_URL}/api/credentials/{cred_id}"
    req = urllib.request.Request(url)
    req.add_header('Authorization', f'Bearer {MORPHEUS_TOKEN}')
    with urllib.request.urlopen(req, context=ctx, timeout=15) as resp:
        data = json.loads(resp.read())
    cred = data.get('credential', {})
    return cred.get('username', ''), cred.get('password', '')


def proxmox_ssh(cmd, timeout=60):
    ssh_cmd = [
        'sshpass', '-e',
        'ssh', '-o', 'StrictHostKeyChecking=no',
        '-o', f'ConnectTimeout=30',
        f'root@{PROXMOX_HOST}', cmd
    ]
    env = os.environ.copy()
    env['SSHPASS'] = PROXMOX_PASS
    try:
        result = subprocess.run(
            ssh_cmd, capture_output=True, text=True,
            timeout=timeout + 5, env=env
        )
        return result.stdout.strip(), result.returncode
    except subprocess.TimeoutExpired:
        return '', 124


def vme_ssh(cmd, timeout=60):
    actual_cmd = cmd
    if 'sudo' in cmd and VME_USER != 'root':
        actual_cmd = (
            f"echo {json.dumps(VME_PASS)} | sudo -S -p '' "
            + cmd.replace('sudo ', '', 1)
        )
    ssh_cmd = [
        'sshpass', '-e',
        'ssh', '-o', 'StrictHostKeyChecking=no',
        '-o', 'ConnectTimeout=30',
        f'{VME_USER}@{VME_HOST}', actual_cmd
    ]
    env = os.environ.copy()
    env['SSHPASS'] = VME_PASS
    try:
        result = subprocess.run(
            ssh_cmd, capture_output=True, text=True,
            timeout=timeout + 5, env=env
        )
        return result.stdout.strip(), result.returncode
    except subprocess.TimeoutExpired:
        return '', 124


def proxmox_login():
    url  = f"{PROXMOX_BASE}/access/ticket"
    data = urllib.parse.urlencode({
        'username': PROXMOX_USER, 'password': PROXMOX_PASS
    }).encode()
    req  = urllib.request.Request(url, data=data, method='POST')
    with urllib.request.urlopen(req, context=ctx) as resp:
        result = json.loads(resp.read())
    return result['data']['ticket'], result['data']['CSRFPreventionToken']


def proxmox_get(path, ticket):
    req = urllib.request.Request(f"{PROXMOX_BASE}/{path}")
    req.add_header('Cookie', f'PVEAuthCookie={ticket}')
    with urllib.request.urlopen(req, context=ctx) as resp:
        return json.loads(resp.read())['data']


def morpheus_get(path, params=None):
    url = f"{MORPHEUS_URL}/api/{path}"
    if params:
        url += '?' + urllib.parse.urlencode(params)
    req = urllib.request.Request(url)
    req.add_header('Authorization', f'Bearer {MORPHEUS_TOKEN}')
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=15) as resp:
            return json.loads(resp.read()), None
    except Exception as e:
        return None, str(e)


def check(name, status, detail, is_blocker=True):
    icon = '[OK]' if status else ('[!!]' if is_blocker else '[??]')
    checks.append({'name': name, 'status': status,
                   'detail': detail, 'blocker': is_blocker})
    print(f"  {icon} {name}: {detail}")
    if not status:
        if is_blocker:
            blockers.append(f"{name}: {detail}")
        else:
            warnings.append(f"{name}: {detail}")


def ensure_tool_on_proxmox(tool, install_cmds):
    """Check for tool on Proxmox, install if missing. Returns True if available."""
    _, rc = proxmox_ssh(f"which {tool} 2>/dev/null")
    if rc == 0:
        return True
    print(f"    {tool} not found - attempting install...")
    for cmd in install_cmds:
        _, rc = proxmox_ssh(cmd, timeout=120)
        if rc == 0:
            _, rc2 = proxmox_ssh(f"which {tool} 2>/dev/null")
            if rc2 == 0:
                print(f"    {tool} installed successfully")
                return True
    return False


def find_ovmf_on_vme():
    """Find OVMF firmware path on VME host."""
    candidates = [
        '/usr/share/OVMF/OVMF_CODE_4M.fd',
        '/usr/share/OVMF/OVMF_CODE.fd',
        '/usr/share/ovmf/OVMF.fd',
        '/usr/share/qemu/OVMF.fd',
    ]
    for path in candidates:
        _, rc = vme_ssh(f"test -f {path}")
        if rc == 0:
            return path
    return None


# ══════════════════════════════════════════════════════════════════════════════
# Main
# ══════════════════════════════════════════════════════════════════════════════

W = 70
print("=" * W)
print("  PROXMOX -> HPE VME MIGRATION TOOLKIT")
print("  Task 02 - Pre-flight Check")
print("=" * W)
print(f"\n  VM: {VM_NAME} (ID: {VM_ID})")
print(f"  Source: {PROXMOX_HOST}  ->  Target: {VME_HOST}\n")

# Fetch credentials
try:
    print("  Fetching credentials from Morpheus...")
    _, PROXMOX_PASS = fetch_credential(PROX_CRED_ID)
    VME_USER, VME_PASS = fetch_credential(VME_CRED_ID)
    print(f"  Proxmox credential loaded (ID: {PROX_CRED_ID})")
    print(f"  VME credential loaded (ID: {VME_CRED_ID}) user={VME_USER}\n")
except Exception as e:
    print(f"[!] Cannot load credentials: {e}")
    sys.exit(1)

print("  Running checks...\n")

# CHECK 1: Proxmox API
print("  [1/13] Proxmox API...")
ticket = None
try:
    ticket, _ = proxmox_login()
    check("Proxmox API", True, f"Connected as {PROXMOX_USER}")
except Exception as e:
    check("Proxmox API", False, f"Cannot connect: {e}")

# CHECK 2: VM accessible
print("  [2/13] VM accessibility...")
vm_status = None
if ticket:
    try:
        s = proxmox_get(f"nodes/{PROXMOX_NODE}/qemu/{VM_ID}/status/current", ticket)
        vm_status = s.get('status', 'unknown')
        check("VM accessible", True, f"'{VM_NAME}' found, status: {vm_status.upper()}")
    except Exception as e:
        check("VM accessible", False, f"Cannot access VM {VM_ID}: {e}")

# CHECK 3: Power state
print("  [3/13] VM power state...")
if vm_status == 'stopped':
    check("VM powered off", True, "Already stopped", is_blocker=False)
elif vm_status == 'running':
    check("VM powered off", False,
          "VM is RUNNING - Task 03 will shut down gracefully", is_blocker=False)

# CHECK 4: Backup
print("  [4/13] Recent backup...")
backup_out, _ = proxmox_ssh(
    f"find /var/lib/vz/dump -maxdepth 2 -name '*{VM_ID}*' 2>/dev/null | head -3",
    timeout=20
)
if backup_out:
    check("Recent backup", True,
          f"{backup_out.splitlines()[0]}", is_blocker=False)
else:
    check("Recent backup", False,
          "No backups found - strongly recommended", is_blocker=False)

# CHECK 5: sshpass on Proxmox
print("  [5/13] sshpass on Proxmox...")
sshpass_ok = ensure_tool_on_proxmox('sshpass', [
    ("apt-get install -y sshpass -q 2>/dev/null || "
     "curl -sL 'http://archive.ubuntu.com/ubuntu/pool/universe/s/sshpass/"
     "sshpass_1.09-1_amd64.deb' -o /tmp/sshpass.deb && dpkg -i /tmp/sshpass.deb"),
    ("curl -sL --insecure 'https://sourceforge.net/projects/sshpass/files/"
     "sshpass/1.09/sshpass-1.09.tar.gz' -o /tmp/sshpass.tar.gz && "
     "cd /tmp && tar xzf sshpass.tar.gz && cd sshpass-1.09 && "
     "./configure -q && make -s && make install -s"),
])
check("sshpass on Proxmox", sshpass_ok,
      "Available" if sshpass_ok else
      "Not found - install: apt-get install sshpass OR dpkg -i sshpass_1.09-1_amd64.deb")

# CHECK 6: pv on Proxmox (progress during dd pipe)
print("  [6/13] pv on Proxmox (transfer progress)...")
pv_ok = ensure_tool_on_proxmox('pv', [
    "apt-get install -y pv -q 2>/dev/null"
])
check("pv on Proxmox", pv_ok,
      "Available - will show transfer progress" if pv_ok else
      "Not found - transfer will run without progress indicator",
      is_blocker=False)

# CHECK 7: Export storage space on VME
print("  [7/13] VME storage space...")
total_gb = sum(
    float(d['size'].upper().replace('G',''))
    for d in VM_DISKS if 'G' in d.get('size','').upper()
)
needed_gb = int(total_gb * 1.1)  # 10% overhead for raw intermediate
df_out, df_rc = vme_ssh(
    f"df -BG {VME_STORAGE} 2>/dev/null | tail -1 | awk '{{print $4}}'"
)
if df_rc == 0 and df_out:
    avail_gb = int(df_out.replace('G','')) if df_out.replace('G','').isdigit() else 0
    check("VME storage space", avail_gb >= needed_gb,
          f"{avail_gb}G available, ~{needed_gb}G needed at {VME_STORAGE}")
else:
    check("VME storage space", False,
          f"Cannot check space at {VME_STORAGE}", is_blocker=False)

# CHECK 8: LVM volumes on Proxmox
print("  [8/13] LVM volumes on Proxmox...")
import re
lv_ok  = True
pve_vg = 'pve'
for disk in VM_DISKS:
    m = re.search(r'vm-\d+-disk-(\d+)', disk['path'])
    if m:
        lv = f"/dev/{pve_vg}/vm-{VM_ID}-disk-{m.group(1)}"
        _, rc = proxmox_ssh(f"lvdisplay {lv} >/dev/null 2>&1")
        if rc != 0:
            check(f"LV {disk['device']}", False, f"Not found: {lv}")
            lv_ok = False
if lv_ok:
    check("LVM volumes", True, f"All {len(VM_DISKS)} disk LV(s) found")

# CHECK 9: VME SSH
print("  [9/13] VME SSH...")
out, rc = vme_ssh("echo ok")
check("VME SSH", rc == 0,
      f"Connected as {VME_USER}@{VME_HOST}" if rc == 0 else
      f"Cannot SSH to {VME_HOST}")

# CHECK 10: OVMF on VME (if UEFI VM)
print("  [10/13] OVMF firmware on VME...")
ovmf_path = ''
if VM_BIOS == 'ovmf':
    ovmf_path = find_ovmf_on_vme()
    if ovmf_path:
        check("OVMF firmware", True, f"Found: {ovmf_path}")
    else:
        out, rc = vme_ssh("sudo apt-get install -y ovmf -q 2>&1 | tail -1")
        ovmf_path = find_ovmf_on_vme()
        check("OVMF firmware", bool(ovmf_path),
              f"Installed: {ovmf_path}" if ovmf_path else
              "Not found - run: sudo apt-get install ovmf")
else:
    check("OVMF firmware", True, "N/A - VM uses SeaBIOS", is_blocker=False)

# CHECK 11: VME networking
print("  [11/13] VME OVS networking...")
ovs_out, ovs_rc = vme_ssh(
    "sudo ovs-vsctl list-br 2>/dev/null || "
    "ip link show type bridge 2>/dev/null | grep -oP '(?<=: )\\w+' | head -5"
)
if ovs_rc == 0 and ovs_out:
    check("VME networking", True,
          f"Bridges: {ovs_out.replace(chr(10), ', ')[:60]}")
else:
    check("VME networking", False,
          "No OVS/kernel bridges found", is_blocker=False)

# CHECK 12: PCI IOMMU on VME (if VM has PCI passthrough)
print("  [12/13] PCI IOMMU on VME...")
if VM_PCI:
    iommu_out, iommu_rc = vme_ssh(
        "find /sys/kernel/iommu_groups -maxdepth 1 -mindepth 1 -type d 2>/dev/null | wc -l"
    )
    iommu_count = int(iommu_out) if iommu_out.isdigit() else 0
    if iommu_count > 0:
        check("PCI IOMMU", True,
              f"{iommu_count} IOMMU group(s) found on VME host")
    else:
        check("PCI IOMMU", False,
              "No IOMMU groups - enable iommu in GRUB (intel_iommu=on or amd_iommu=on)",
              is_blocker=False)
    # Check vfio-pci module
    vfio_out, vfio_rc = vme_ssh("lsmod | grep vfio_pci")
    check("vfio-pci module", vfio_rc == 0,
          "Loaded" if vfio_rc == 0 else
          "Not loaded - run: sudo modprobe vfio-pci",
          is_blocker=False)
else:
    check("PCI IOMMU", True, "N/A - no PCI passthrough devices", is_blocker=False)

# CHECK 13: Target network
print("  [13/13] Target network...")
confirmed_net_id   = ''
confirmed_net_name = ''

if NET_ID.lower() == 'manual':
    check("Target network", True,
          "MANUAL - assign network in Morpheus before powering on VM", is_blocker=False)
    confirmed_net_id   = 'manual'
    confirmed_net_name = 'MANUAL'
    warnings.append("Network is MANUAL - assign in Morpheus before starting migrated VM")
elif NET_ID:
    data, err = morpheus_get(f"networks/{NET_ID}")
    if err or not data:
        check("Target network", False, f"Network ID {NET_ID} not found: {err}")
    else:
        net = data.get('network', data)
        check("Target network", True,
              f"{net.get('name','')} (ID: {NET_ID}) VLAN: {net.get('vlanId','none')}")
        confirmed_net_id   = NET_ID
        confirmed_net_name = net.get('name', '')
else:
    data, err = morpheus_get('networks', {'max': 100})
    nets = data.get('networks', []) if data else []
    if nets:
        print(f"\n  Available Morpheus networks:")
        print(f"  {'ID':<6} {'NAME':<28} {'VLAN':<8} {'CIDR'}")
        print(f"  {'─'*6} {'─'*28} {'─'*8} {'─'*20}")
        for n in nets[:20]:
            print(f"  {str(n['id']):<6} {n.get('name',''):<28} "
                  f"{str(n.get('vlanId','') or '─'):<8} "
                  f"{str(n.get('cidr') or n.get('networkAddress','') or '─')[:20]}")
        print()
    check("Target network", False,
          "No network ID set. Add morpheus_network_id input (ID from above or 'manual')")

# Update state with confirmed values
state['morpheus_network_id']   = confirmed_net_id
state['morpheus_network_name'] = confirmed_net_name
state['vme_host']              = VME_HOST
state['vme_credential_id']     = VME_CRED_ID
state['vme_user']              = VME_USER
state['vme_storage_path']      = VME_STORAGE
state['ovmf_path']             = ovmf_path
state['pv_available']          = str(pv_ok).lower()

with open(STATE_FILE, 'w') as f:
    json.dump(state, f, indent=2)

# Summary
print(f"\n{'=' * W}")
if blockers:
    print(f"  [!!] NO-GO - {len(blockers)} blocker(s) must be resolved:")
    for b in blockers:
        print(f"       * {b}")
    print(f"{'=' * W}")
    sys.exit(1)
else:
    for w in warnings:
        print(f"  [??] {w}")
    if warnings:
        print(f"  [??] {len(warnings)} warning(s) - review before continuing.")
    print(f"{'=' * W}\n")
    print("  Pre-flight PASSED. Proceed to Task 03 - Export and Transfer.")
