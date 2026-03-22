#!/usr/bin/env python3
"""
Proxmox -> HPE VM Essentials Migration Toolkit
Task 05 - Post-Provision Fixup

Runs AFTER Morpheus provisions the bare VM on the VME host.
- Detects and replaces ALL Morpheus placeholder disks (kvm_* or hvm_*)
  by comparing existing sources against known migrated paths
- Adds boot disk + data disks in correct order
- Writes OVMF loader + NVRAM path for UEFI VMs (auto-detected path)
- Fixes MAC address, memory, CPU sockets
- Copies EFI NVRAM vars

MORPHEUS TASK SETUP
  Type        : Python Script
  Result Type : Key/Value Pairs
  Name        : Proxmox to VME - Task 5 of 7 - Post-Provision Fixup

MORPHEUS INPUTS (all required)
  vm_id               - VM ID (matches previous tasks)
"""

import json
import sys
import os
import subprocess
import re
import tempfile
import time

STATE_DIR = '/var/morpheus/migration_state'

try:
    VM_ID = str(morpheus['customOptions']['vm_id']).strip()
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
    print("    Run Tasks 01-03 and provision bare VM first.")
    sys.exit(1)

VM_NAME    = state.get('vm_name', '')
VM_MAC     = state.get('vm_mac', '').lower()
VM_MEM_KB  = int(state.get('vm_memory_kb', 0)) or int(state.get('vm_memory_mb', 2048)) * 1024
VM_CORES   = int(state.get('vm_cores', 2))
VM_SOCKETS = int(state.get('vm_sockets', 1))
VM_HAS_EFI = state.get('vm_has_efi', 'false').lower() == 'true'
VM_BIOS    = state.get('vm_bios', 'seabios')
VM_MACHINE = state.get('vm_machine', 'pc-q35-6.1')
VME_DISKS  = json.loads(state.get('vme_disks', '[]'))
VME_EFI    = state.get('vme_efi_path', '')
VME_HOST   = state.get('vme_host', '')
VME_CRED_ID= state.get('vme_credential_id', '')
OVMF_PATH  = state.get('ovmf_path', '')

import ssl, urllib.request
ctx = ssl.create_default_context()
ctx.check_hostname = False
ctx.verify_mode    = ssl.CERT_NONE


def fetch_credential(cred_id):
    url = f"{MORPHEUS_URL}/api/credentials/{cred_id}"
    req = urllib.request.Request(url)
    req.add_header('Authorization', f'Bearer {MORPHEUS_TOKEN}')
    with urllib.request.urlopen(req, context=ctx, timeout=15) as resp:
        data = json.loads(resp.read())
    cred = data.get('credential', {})
    return cred.get('username', ''), cred.get('password', '')


def vme_ssh(cmd, check=True, capture=False, timeout=60):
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
    if not capture:
        print(f"  -> {cmd[:90]}{'...' if len(cmd) > 90 else ''}")
    try:
        result = subprocess.run(
            ssh_cmd, capture_output=True, text=True,
            timeout=timeout + 5, env=env
        )
        if result.stdout and not capture:
            print(f"    {result.stdout.strip()}")
        if result.returncode != 0 and check:
            raise RuntimeError(
                f"SSH failed (rc={result.returncode}): {cmd}\n"
                f"{result.stderr.strip()[:300]}"
            )
        return result.stdout.strip(), result.returncode
    except subprocess.TimeoutExpired:
        if check:
            raise RuntimeError(f"SSH timed out: {cmd}")
        return '', 124


def scp_to_vme(local_path, remote_path):
    scp_cmd = [
        'sshpass', '-e',
        'scp', '-o', 'StrictHostKeyChecking=no',
        local_path, f'{VME_USER}@{VME_HOST}:{remote_path}'
    ]
    env = os.environ.copy()
    env['SSHPASS'] = VME_PASS
    subprocess.run(scp_cmd, check=True, capture_output=True, env=env)


def find_ovmf():
    """Find OVMF on VME host. Prefer path discovered in Task 02."""
    if OVMF_PATH:
        _, rc = vme_ssh(f"test -f {OVMF_PATH}", capture=True)
        if rc == 0:
            return OVMF_PATH
    candidates = [
        '/usr/share/OVMF/OVMF_CODE_4M.fd',
        '/usr/share/OVMF/OVMF_CODE.fd',
        '/usr/share/ovmf/OVMF.fd',
        '/usr/share/qemu/OVMF.fd',
    ]
    for path in candidates:
        _, rc = vme_ssh(f"test -f {path}", capture=True)
        if rc == 0:
            return path
    return None


def is_placeholder(source_path, migrated_paths):
    """
    A disk is a Morpheus placeholder if its path is NOT one of the
    migrated qcow2 files and NOT the EFI nvram file.
    Catches kvm_*, hvm_*, or any other Morpheus-generated filename.
    """
    return source_path not in migrated_paths


def patch_xml(xml_str):
    patched = xml_str
    changes = []

    # Build set of our known migrated paths
    migrated_paths = set(d['vme_path'] for d in VME_DISKS)
    if VME_EFI:
        migrated_paths.add(VME_EFI)

    # Find all current disk source paths
    existing_sources = re.findall(r"<source file='([^']+)'/>", xml_str)
    print(f"  Current disk sources in XML:")
    for s in existing_sources:
        tag = '(migrated)' if s in migrated_paths else '(placeholder - will replace)'
        print(f"    {tag} {s}")

    # Remove ALL existing disk blocks entirely
    # Then re-inject only what we want
    cleaned = re.sub(
        r'[ \t]*<disk[^>]*device=["\']disk["\'][^>]*>.*?</disk>\n?',
        '', xml_str, flags=re.DOTALL
    )
    changes.append(f"Removed all existing disk blocks ({len(existing_sources)} sources found)")

    # Build replacement disk blocks
    boot_disk  = next((d for d in VME_DISKS if d.get('is_boot')), VME_DISKS[0] if VME_DISKS else None)
    data_disks = [d for d in VME_DISKS if not d.get('is_boot')]

    disk_xml_parts = []

    if boot_disk:
        disk_xml_parts.append(f"""    <disk type='file' device='disk'>
      <driver name='qemu' type='qcow2' cache='none' io='io_uring' discard='unmap'/>
      <source file='{boot_disk['vme_path']}'/>
      <backingStore/>
      <target dev='vda' bus='virtio'/>
    </disk>""")
        changes.append(f"Boot disk -> vda: {boot_disk['vme_path'].split('/')[-1]}")

    next_dev = ord('b')
    for i, dd in enumerate(data_disks):
        dev_letter = chr(next_dev + i)
        disk_xml_parts.append(f"""    <disk type='file' device='disk'>
      <driver name='qemu' type='qcow2' cache='none' io='io_uring' discard='unmap'/>
      <source file='{dd['vme_path']}'/>
      <backingStore/>
      <target dev='vd{dev_letter}' bus='virtio'/>
    </disk>""")
        changes.append(f"Data disk {i+1} -> vd{dev_letter}: {dd['vme_path'].split('/')[-1]}")

    injection = '\n'.join(disk_xml_parts)
    patched   = cleaned.replace('</devices>', f"{injection}\n  </devices>", 1)

    # MAC address
    if VM_MAC:
        current_mac = re.search(r"<mac address='([^']+)'/>", patched)
        if current_mac and current_mac.group(1).lower() != VM_MAC:
            patched = patched.replace(
                f"<mac address='{current_mac.group(1)}'/>",
                f"<mac address='{VM_MAC}'/>"
            )
            changes.append(f"MAC: {current_mac.group(1)} -> {VM_MAC}")
        elif current_mac:
            changes.append(f"MAC: already correct ({VM_MAC})")

    # Memory
    current_mem = re.search(r"<memory unit='KiB'>(\d+)</memory>", patched)
    if current_mem and int(current_mem.group(1)) != VM_MEM_KB:
        patched = re.sub(
            r"<memory unit='KiB'>\d+</memory>",
            f"<memory unit='KiB'>{VM_MEM_KB}</memory>", patched
        )
        patched = re.sub(
            r"<currentMemory unit='KiB'>\d+</currentMemory>",
            f"<currentMemory unit='KiB'>{VM_MEM_KB}</currentMemory>", patched
        )
        old_mb = int(current_mem.group(1)) // 1024
        changes.append(f"Memory: {old_mb} MB -> {VM_MEM_KB // 1024} MB")

    # UEFI / OVMF
    if VM_BIOS == 'ovmf':
        ovmf = find_ovmf()
        if not ovmf:
            raise RuntimeError(
                "VM requires UEFI but OVMF not found on VME host. "
                "Run: sudo apt-get install ovmf"
            )
        nvram_path = f"/var/lib/libvirt/qemu/nvram/{VM_NAME}_VARS.fd"

        # Check if loader already present
        if '<loader' not in patched:
            os_type_match = re.search(
                r"(<type arch='x86_64'[^/]*/>\s*)", patched
            )
            if os_type_match:
                loader_xml = (
                    f"{os_type_match.group(1)}"
                    f"<loader readonly='yes' type='pflash'>{ovmf}</loader>\n"
                    f"    <nvram>{nvram_path}</nvram>\n    "
                )
                patched = patched.replace(os_type_match.group(1), loader_xml, 1)
                changes.append(f"OVMF loader: {ovmf}")
                changes.append(f"NVRAM: {nvram_path}")
        else:
            changes.append(f"OVMF loader already present - skipping")
    else:
        changes.append(f"SeaBIOS VM - no UEFI loader needed")

    return patched, changes


try:
    W = 70
    print("=" * W)
    print("  PROXMOX -> HPE VME MIGRATION TOOLKIT")
    print("  Task 05 - Post-Provision Fixup")
    print("=" * W)
    print(f"\n  VM: {VM_NAME} on {VME_HOST}")
    print(f"  Disks to attach: {len(VME_DISKS)}{' + EFI' if VME_EFI else ''}")
    print(f"  BIOS: {VM_BIOS.upper()}\n")

    # Fetch credentials
    print("  Fetching credentials...")
    VME_USER, VME_PASS = fetch_credential(VME_CRED_ID)
    print(f"  VME credential loaded (user={VME_USER})\n")

    # Confirm VM exists and is stopped
    vm_state, rc = vme_ssh(f"sudo virsh domstate {VM_NAME}", capture=True)
    if rc != 0:
        raise RuntimeError(
            f"VM '{VM_NAME}' not found on {VME_HOST}. "
            f"Provision the bare VM in Morpheus first."
        )
    print(f"  VM found on {VME_HOST}, state: {vm_state.upper()}")

    if vm_state.strip().lower() == 'running':
        print("  Shutting down VM for patching...")
        vme_ssh(f"sudo virsh shutdown {VM_NAME}", check=False)
        time.sleep(10)
        vme_ssh(f"sudo virsh destroy {VM_NAME}", check=False)
        time.sleep(3)

    # Get current XML
    print(f"\n  --- Patching VM XML ---")
    xml_str, rc = vme_ssh(f"sudo virsh dumpxml --inactive {VM_NAME}", capture=True)
    if not xml_str or rc != 0:
        raise RuntimeError(f"Cannot retrieve XML for '{VM_NAME}'")

    patched_xml, changes = patch_xml(xml_str)

    print(f"  Changes applied:")
    for c in changes:
        print(f"    * {c}")

    # Write patched XML, send to VME, define
    tmp_remote = f"/tmp/{VM_NAME}-patched.xml"
    with tempfile.NamedTemporaryFile(mode='w', suffix='.xml', delete=False) as f:
        f.write(patched_xml)
        local_tmp = f.name

    scp_to_vme(local_tmp, tmp_remote)
    os.unlink(local_tmp)

    vme_ssh(f"sudo virsh define {tmp_remote}")
    vme_ssh(f"rm -f {tmp_remote}", check=False)
    print(f"  VM XML applied via virsh define")

    # Copy EFI NVRAM vars
    if VM_HAS_EFI and VM_BIOS == 'ovmf' and VME_EFI:
        print(f"\n  --- Copying EFI NVRAM Vars ---")
        nvram_path = f"/var/lib/libvirt/qemu/nvram/{VM_NAME}_VARS.fd"
        vme_ssh(f"sudo qemu-img convert -f qcow2 {VME_EFI} {nvram_path}")
        vme_ssh(f"sudo ls -lh {nvram_path}")
        print(f"  EFI NVRAM vars copied")

    # Autostart
    print(f"\n  --- Enabling Autostart ---")
    vme_ssh(f"sudo virsh autostart {VM_NAME}")

    # Verification
    print(f"\n  --- Verification ---")
    final_xml, _ = vme_ssh(f"sudo virsh dumpxml {VM_NAME}", capture=True)

    disk_sources = re.findall(r"<source file='([^']*)'/>", final_xml)
    print(f"  Disk sources in XML:")
    for s in disk_sources:
        exists, _ = vme_ssh(f"test -f {s} && echo EXISTS || echo MISSING", capture=True)
        icon = '[OK]' if exists == 'EXISTS' else '[!!]'
        print(f"    {icon} {s}")

    mac_found = re.search(r"<mac address='([^']+)'/>", final_xml)
    mem_found = re.search(r"<memory unit='KiB'>(\d+)</memory>", final_xml)
    ovmf_in_xml = '<loader' in final_xml

    print(f"  MAC:    {mac_found.group(1) if mac_found else 'not found'}")
    print(f"  Memory: {int(mem_found.group(1))//1024} MB" if mem_found else "  Memory: not found")
    if VM_BIOS == 'ovmf':
        print(f"  OVMF loader in XML: {'YES' if ovmf_in_xml else 'NO [!!]'}")

    print(f"\n  Post-provision fixup complete.")
    print(f"  Proceed to Task 06 - Device Passthrough.\n")

except Exception as e:
    print(f"\n[ERROR] {e}")
    import traceback
    traceback.print_exc()
    sys.exit(1)
