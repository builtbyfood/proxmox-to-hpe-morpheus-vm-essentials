#!/usr/bin/env python3
"""
Proxmox -> HPE VM Essentials Migration Toolkit
Task 03 - Export and Transfer

Shuts down Proxmox VM, pipes disk images directly from Proxmox LVM
to VME host via SSH (no NAS intermediate), converts to qcow2 on VME.

Transfer path: Proxmox (dd -> pv -> ssh) -> VME (cat -> qemu-img convert)

MORPHEUS TASK SETUP
  Type        : Python Script
  Result Type : Key/Value Pairs
  Name        : Proxmox to VME - Task 3 of 7 - Export and Transfer

MORPHEUS INPUTS (all required unless noted)
  vm_id               - VM ID (matches Tasks 01/02)
  shutdown_timeout    - (optional) Seconds to wait for graceful shutdown (default: 90)
  proxmox_vg          - (optional) LVM volume group on Proxmox (default: pve)
"""

import json
import sys
import os
import subprocess
import time
import urllib.request
import urllib.parse
import ssl
import re

STATE_DIR = '/var/morpheus/migration_state'

try:
    VM_ID            = str(morpheus['customOptions']['vm_id']).strip()
    SHUTDOWN_TIMEOUT = int(morpheus['customOptions'].get('shutdown_timeout', 90))
    PROXMOX_VG       = morpheus['customOptions'].get('proxmox_vg', 'pve').strip()
except KeyError as e:
    print(f"[!] Missing required input: {e}")
    sys.exit(1)

MORPHEUS_URL   = morpheus['morpheus']['applianceUrl'].rstrip('/')
MORPHEUS_TOKEN = morpheus['morpheus']['apiAccessToken']
STATE_FILE     = f"{STATE_DIR}/{VM_ID}.json"

try:
    with open(STATE_FILE) as f:
        state = json.load(f)
except Exception as e:
    print(f"[!] Cannot read state file {STATE_FILE}: {e}")
    print("    Run Tasks 01 and 02 first.")
    sys.exit(1)

VM_NAME      = state.get('vm_name', f'vm-{VM_ID}')
VM_DISKS     = json.loads(state.get('vm_disks', '[]'))
VM_HAS_EFI   = state.get('vm_has_efi', 'false').lower() == 'true'
PROXMOX_HOST = state.get('proxmox_host', '')
PROXMOX_USER = state.get('proxmox_user', '')
PROXMOX_NODE = state.get('proxmox_node', '')
PROX_CRED_ID = state.get('proxmox_credential_id', '')
VME_HOST     = state.get('vme_host', '')
VME_CRED_ID  = state.get('vme_credential_id', '')
VME_STORAGE  = state.get('vme_storage_path', '/var/morpheus/kvm/local')
PV_AVAILABLE = state.get('pv_available', 'false').lower() == 'true'
VME_VM_DIR   = f"{VME_STORAGE}/{VM_NAME}"

PROXMOX_BASE = f"https://{PROXMOX_HOST}:8006/api2/json"
ctx = ssl.create_default_context()
ctx.check_hostname = False
ctx.verify_mode    = ssl.CERT_NONE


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


def proxmox_ssh(cmd, timeout=600, show=True):
    ssh_cmd = [
        'sshpass', '-e',
        'ssh', '-o', 'StrictHostKeyChecking=no',
        '-o', 'ConnectTimeout=30',
        f'root@{PROXMOX_HOST}', cmd
    ]
    env = os.environ.copy()
    env['SSHPASS'] = PROXMOX_PASS
    if show:
        print(f"  [proxmox] {cmd[:90]}{'...' if len(cmd) > 90 else ''}")
    try:
        result = subprocess.run(
            ssh_cmd, capture_output=True, text=True,
            timeout=timeout + 5, env=env
        )
        if result.stdout and show:
            print(f"    {result.stdout.strip()}")
        if result.stderr and result.returncode != 0 and show:
            print(f"    STDERR: {result.stderr.strip()[:200]}")
        return result.stdout.strip(), result.returncode
    except subprocess.TimeoutExpired:
        if show:
            print(f"    [TIMEOUT after {timeout}s]")
        return '', 124


def vme_ssh(cmd, timeout=60, show=True):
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
    if show:
        print(f"  [vme]     {cmd[:90]}{'...' if len(cmd) > 90 else ''}")
    try:
        result = subprocess.run(
            ssh_cmd, capture_output=True, text=True,
            timeout=timeout + 5, env=env
        )
        if result.stdout and show:
            print(f"    {result.stdout.strip()}")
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


def proxmox_post(path, ticket, csrf, data=None):
    url  = f"{PROXMOX_BASE}/{path}"
    body = urllib.parse.urlencode(data or {}).encode()
    req  = urllib.request.Request(url, data=body, method='POST')
    req.add_header('Cookie', f'PVEAuthCookie={ticket}')
    req.add_header('CSRFPreventionToken', csrf)
    with urllib.request.urlopen(req, context=ctx) as resp:
        return json.loads(resp.read())['data']


def get_lv_path(disk):
    path = disk['path']
    m = re.search(r'vm-\d+-disk-(\d+)', path)
    if m:
        lv_name = f"vm-{VM_ID}-disk-{m.group(1)}"
        return f"/dev/{PROXMOX_VG}/{lv_name}", lv_name
    # Fallback map
    dev_map = {'ide0':2,'ide1':1,'ide2':3,'scsi0':1,'scsi1':2,'virtio0':1,'virtio1':2}
    n = dev_map.get(disk['device'], 1)
    lv_name = f"vm-{VM_ID}-disk-{n}"
    return f"/dev/{PROXMOX_VG}/{lv_name}", lv_name


def get_lv_size_bytes(lv_path):
    out, rc = proxmox_ssh(
        f"lvs --noheadings --units b -o lv_size {lv_path} 2>/dev/null | tr -d ' B'",
        show=False
    )
    if rc == 0 and out:
        try:
            return int(out.strip())
        except ValueError:
            pass
    return 0


def shutdown_vm(ticket, csrf):
    print(f"\n  Checking VM status...")
    status = proxmox_get(f"nodes/{PROXMOX_NODE}/qemu/{VM_ID}/status/current", ticket)
    current = status.get('status', 'unknown')
    print(f"  VM is: {current.upper()}")
    if current == 'stopped':
        print(f"  Already stopped - skipping shutdown")
        return True

    print(f"  Sending graceful shutdown...")
    try:
        proxmox_post(
            f"nodes/{PROXMOX_NODE}/qemu/{VM_ID}/status/shutdown",
            ticket, csrf, {'timeout': SHUTDOWN_TIMEOUT}
        )
    except Exception as e:
        print(f"  Shutdown API: {e} (continuing)")

    print(f"  Waiting up to {SHUTDOWN_TIMEOUT}s...")
    for i in range(SHUTDOWN_TIMEOUT):
        time.sleep(1)
        if i % 15 == 0 and i > 0:
            s = proxmox_get(
                f"nodes/{PROXMOX_NODE}/qemu/{VM_ID}/status/current", ticket
            )
            current = s.get('status', 'unknown')
            print(f"    {i}s elapsed - state: {current}")
            if current == 'stopped':
                print(f"  Stopped gracefully after {i}s")
                return True

    print(f"  Graceful timeout - forcing stop...")
    proxmox_post(
        f"nodes/{PROXMOX_NODE}/qemu/{VM_ID}/status/stop", ticket, csrf
    )
    time.sleep(5)
    s = proxmox_get(f"nodes/{PROXMOX_NODE}/qemu/{VM_ID}/status/current", ticket)
    if s.get('status') == 'stopped':
        print(f"  Stopped (forced)")
        return True
    raise RuntimeError("Could not stop VM after graceful and forced shutdown")


def pipe_disk_to_vme(lv_path, dest_qcow2, size_bytes, label):
    """
    Direct transfer: dd on Proxmox | pv | ssh to VME | cat > raw | qemu-img convert
    No intermediate files on NAS. Raw file is written to VME then converted in place.
    """
    dest_raw = dest_qcow2.replace('.qcow2', '.raw')
    size_gb  = size_bytes / (1024**3) if size_bytes else 0

    print(f"  Transfer [{label}] -> VME as raw then convert")
    print(f"  Destination: {dest_raw}")
    print(f"  Approx size: {size_gb:.1f} GB")

    # Build the dd | pv | ssh pipe command (runs on Proxmox)
    vme_receive_cmd = f"cat > {dest_raw}"
    ssh_part = (
        f"sshpass -e ssh -o StrictHostKeyChecking=no -o ConnectTimeout=30 "
        f"-o ServerAliveInterval=30 "
        f"{VME_USER}@{VME_HOST} {json.dumps(vme_receive_cmd)}"
    )

    if PV_AVAILABLE and size_bytes:
        pipe_cmd = (
            f"dd if={lv_path} bs=4M status=none | "
            f"pv -s {size_bytes} -p -t -e -r -b | "
            f"{ssh_part}"
        )
    else:
        pipe_cmd = f"dd if={lv_path} bs=4M status=none | {ssh_part}"

    print(f"  Piping... (progress shown if pv available)")
    env = os.environ.copy()
    env['SSHPASS'] = VME_PASS

    # Run the pipe via Proxmox SSH
    master_cmd = [
        'sshpass', '-e',
        'ssh', '-o', 'StrictHostKeyChecking=no',
        '-o', 'ConnectTimeout=30',
        '-o', 'ServerAliveInterval=30',
        f'root@{PROXMOX_HOST}', pipe_cmd
    ]
    master_env = os.environ.copy()
    master_env['SSHPASS'] = PROXMOX_PASS

    try:
        result = subprocess.run(
            master_cmd, capture_output=True, text=True,
            timeout=14400, env=master_env  # 4h max
        )
        if result.returncode != 0:
            print(f"    STDERR: {result.stderr.strip()[:300]}")
            raise RuntimeError(f"Pipe transfer failed (rc={result.returncode})")
    except subprocess.TimeoutExpired:
        raise RuntimeError("Transfer timed out after 4 hours")

    # Verify raw arrived on VME
    raw_size, rc = vme_ssh(
        f"stat -c%s {dest_raw} 2>/dev/null", show=False
    )
    if rc != 0 or not raw_size:
        raise RuntimeError(f"Raw file not found on VME after transfer: {dest_raw}")
    print(f"  Raw received on VME: {int(raw_size or 0) / (1024**3):.1f} GB")

    # Convert on VME
    print(f"  Converting to qcow2 on VME...")
    _, rc = vme_ssh(
        f"qemu-img convert -f raw -O qcow2 -p {dest_raw} {dest_qcow2}",
        timeout=7200
    )
    if rc != 0:
        raise RuntimeError(f"qemu-img convert failed on VME for {dest_raw}")

    # Verify qcow2
    info, _ = vme_ssh(
        f"qemu-img info {dest_qcow2} | grep -E 'virtual size|disk size'",
        show=False
    )
    print(f"  Conversion complete: {info.replace(chr(10),' | ')}")

    # Clean up raw on VME
    vme_ssh(f"rm -f {dest_raw}")
    print(f"  Raw file cleaned up on VME")

    return dest_qcow2


# ══════════════════════════════════════════════════════════════════════════════
# Main
# ══════════════════════════════════════════════════════════════════════════════

try:
    W = 70
    print("=" * W)
    print("  PROXMOX -> HPE VME MIGRATION TOOLKIT")
    print("  Task 03 - Export and Transfer")
    print("=" * W)
    print(f"\n  VM: {VM_NAME} (ID: {VM_ID})")
    print(f"  Disks: {len(VM_DISKS)} + {'EFI' if VM_HAS_EFI else 'no EFI'}")
    print(f"  From: {PROXMOX_HOST}  ->  To: {VME_HOST}:{VME_VM_DIR}\n")

    # Fetch credentials
    print("  Fetching credentials...")
    _, PROXMOX_PASS = fetch_credential(PROX_CRED_ID)
    VME_USER, VME_PASS = fetch_credential(VME_CRED_ID)
    print(f"  Credentials loaded\n")

    ticket, csrf = proxmox_login()
    print(f"  Connected to Proxmox as {PROXMOX_USER}")

    # Create VM directory on VME
    vme_ssh(f"sudo mkdir -p {VME_VM_DIR}")
    vme_ssh(f"sudo chown {VME_USER}:{VME_USER} {VME_VM_DIR}")
    print(f"  VME directory ready: {VME_VM_DIR}")

    print(f"\n{'─' * W}")
    print(f"  STEP 1 - Shutdown VM")
    print(f"{'─' * W}")
    shutdown_vm(ticket, csrf)

    print(f"\n{'─' * W}")
    print(f"  STEP 2 - Transfer Disks (Proxmox -> VME direct pipe)")
    print(f"{'─' * W}")

    vme_disks  = []
    boot_qcow2 = ''

    for disk in VM_DISKS:
        device   = disk['device']
        size     = disk['size']
        is_boot  = disk.get('is_boot', False)
        lv_path, lv_name = get_lv_path(disk)
        suffix   = 'boot' if is_boot else device

        print(f"\n  Disk [{device}]  size={size}  {'BOOT' if is_boot else 'data'}")
        print(f"  LV: {lv_path}")

        # Verify LV exists
        lv_check, rc = proxmox_ssh(
            f"lvs --noheadings -o lv_name {lv_path} 2>/dev/null", show=False
        )
        if rc != 0 or not lv_check:
            all_lvs, _ = proxmox_ssh(
                f"lvs --noheadings -o lv_name | grep vm-{VM_ID}", show=False
            )
            print(f"  Available LVs for VM {VM_ID}: {all_lvs}")
            raise RuntimeError(
                f"LV not found: {lv_path}. "
                f"Check proxmox_vg input (current: '{PROXMOX_VG}')"
            )

        size_bytes = get_lv_size_bytes(lv_path)
        dest_qcow2 = f"{VME_VM_DIR}/{VM_NAME}-{suffix}.qcow2"

        pipe_disk_to_vme(lv_path, dest_qcow2, size_bytes, f"{device}/{suffix}")

        if is_boot:
            boot_qcow2 = dest_qcow2

        vme_disks.append({
            'device':    device,
            'is_boot':   is_boot,
            'suffix':    suffix,
            'vme_path':  dest_qcow2,
        })

    # EFI disk
    vme_efi_path = ''
    if VM_HAS_EFI:
        print(f"\n  Disk [efidisk0]  4M  EFI NVRAM")
        efi_lv = f"/dev/{PROXMOX_VG}/vm-{VM_ID}-disk-0"
        _, rc  = proxmox_ssh(f"lvdisplay {efi_lv} >/dev/null 2>&1", show=False)
        if rc == 0:
            efi_dest   = f"{VME_VM_DIR}/{VM_NAME}-efi.qcow2"
            efi_raw    = f"{VME_VM_DIR}/{VM_NAME}-efi.raw"
            efi_size_b = get_lv_size_bytes(efi_lv)
            pipe_disk_to_vme(efi_lv, efi_dest, efi_size_b, 'efidisk0')
            vme_efi_path = efi_dest
        else:
            print(f"  EFI LV not found at {efi_lv} - skipping")

    print(f"\n{'─' * W}")
    print(f"  STEP 3 - Verify VME Contents")
    print(f"{'─' * W}")
    vme_ssh(f"ls -lh {VME_VM_DIR}/")

    # Update state
    state['vme_vm_dir']    = VME_VM_DIR
    state['vme_disks']     = json.dumps(vme_disks)
    state['vme_efi_path']  = vme_efi_path
    state['vme_boot_path'] = boot_qcow2 or (vme_disks[0]['vme_path'] if vme_disks else '')

    with open(STATE_FILE, 'w') as f:
        json.dump(state, f, indent=2)
    print(f"\n  State updated: {STATE_FILE}")

    print(f"\n  Transfer complete.")
    print(f"\n  NEXT STEPS (Task 04 - Manual in Morpheus):")
    print(f"  1. Provision a bare VM targeting {VME_HOST}")
    print(f"     Name:    {VM_NAME}")
    print(f"     CPU:     {state.get('vm_cores','?')} cores / {state.get('vm_sockets','1')} socket(s)")
    print(f"     Memory:  {int(state.get('vm_memory_mb','2048'))//1024} GB")
    print(f"     Disk:    Any placeholder (will be replaced by Task 05)")
    print(f"     Network: Select correct network / VLAN")
    print(f"     DO NOT start the VM after provisioning")
    print(f"  2. Run Task 05 - Post-Provision Fixup\n")

except Exception as e:
    print(f"\n[ERROR] {e}")
    import traceback
    traceback.print_exc()
    sys.exit(1)
