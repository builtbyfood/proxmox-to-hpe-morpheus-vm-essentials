#!/usr/bin/env python3
"""
Proxmox -> HPE VM Essentials Migration Toolkit
Task 07 - Validate Migration

Starts the migrated VM and runs post-migration health checks at
the hypervisor level. Cleans up state file on success.

MORPHEUS TASK SETUP
  Type        : Python Script
  Result Type : Key/Value Pairs
  Name        : Proxmox to VME - Task 7 of 7 - Validate

MORPHEUS INPUTS (all required unless noted)
  vm_id               - VM ID (matches previous tasks)
  vm_ip               - (optional) VM IP address for ping test
"""

import json
import sys
import os
import subprocess
import time
import re

STATE_DIR = '/var/morpheus/migration_state'

try:
    VM_ID = str(morpheus['customOptions']['vm_id']).strip()
    VM_IP = morpheus['customOptions'].get('vm_ip', '').strip()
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
    print("    Run Tasks 01-06 first.")
    sys.exit(1)

VM_NAME     = state.get('vm_name', '')
VM_MAC      = state.get('vm_mac', '').lower()
VM_VLAN     = state.get('vm_vlan', '')
VM_BIOS     = state.get('vm_bios', 'seabios')
VM_USB      = json.loads(state.get('vm_usb', '[]'))
VM_PCI      = json.loads(state.get('vm_pci', '[]'))
VME_DISKS   = json.loads(state.get('vme_disks', '[]'))
VME_HOST    = state.get('vme_host', '')
VME_CRED_ID = state.get('vme_credential_id', '')

import ssl, urllib.request
ctx = ssl.create_default_context()
ctx.check_hostname = False
ctx.verify_mode    = ssl.CERT_NONE

checks = []


def fetch_credential(cred_id):
    url = f"{MORPHEUS_URL}/api/credentials/{cred_id}"
    req = urllib.request.Request(url)
    req.add_header('Authorization', f'Bearer {MORPHEUS_TOKEN}')
    with urllib.request.urlopen(req, context=ctx, timeout=15) as resp:
        data = json.loads(resp.read())
    cred = data.get('credential', {})
    return cred.get('username', ''), cred.get('password', '')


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


def record(name, passed, detail, warning=False):
    icon = '[OK]' if passed else ('[??]' if warning else '[!!]')
    checks.append({'name': name, 'passed': passed,
                   'detail': detail, 'warning': warning})
    print(f"  {icon}  {name:<38}  {detail}")


try:
    W = 70
    print("=" * W)
    print("  PROXMOX -> HPE VME MIGRATION TOOLKIT")
    print("  Task 07 - Validate Migration")
    print("=" * W)
    print(f"\n  VM:        {VM_NAME} on {VME_HOST}")
    print(f"  BIOS:      {VM_BIOS.upper()}")
    print(f"  Target IP: {VM_IP if VM_IP else 'not specified'}\n")

    # Fetch credentials
    print("  Fetching credentials...")
    VME_USER, VME_PASS = fetch_credential(VME_CRED_ID)
    print(f"  VME credential loaded (user={VME_USER})\n")

    # Start VM
    print("  --- Starting VM ---")
    vm_state, _ = vme_ssh(f"sudo virsh domstate {VM_NAME}")

    if vm_state.strip().lower() not in ('running', 'started'):
        print(f"  Current state: {vm_state}. Starting...")
        out, rc = vme_ssh(f"sudo virsh start {VM_NAME}")
        if rc != 0:
            print(f"  virsh start output: {out}")
            # Try to get error detail
            err_out, _ = vme_ssh(
                f"sudo virsh start {VM_NAME} 2>&1 | tail -5", timeout=30
            )
            print(f"  Error detail: {err_out}")
        time.sleep(8)
        vm_state, _ = vme_ssh(f"sudo virsh domstate {VM_NAME}")
        print(f"  State after start: {vm_state.upper()}")
    else:
        print(f"  VM already running")

    print(f"\n{'─' * W}")
    print(f"  VALIDATION CHECKS")
    print(f"{'─' * W}\n")

    # CHECK 1: VM running
    vm_state, _ = vme_ssh(f"sudo virsh domstate {VM_NAME}")
    is_running = vm_state.strip().lower() == 'running'
    record("VM running", is_running, f"State: {vm_state.upper()}")

    # Get final XML for remaining checks
    xml, _ = vme_ssh(f"sudo virsh dumpxml {VM_NAME}")

    # CHECK 2: No placeholder disks
    sources          = re.findall(r"<source file='([^']*)'/>", xml)
    migrated_paths   = set(d['vme_path'] for d in VME_DISKS)
    placeholder_left = any(
        s not in migrated_paths and
        (re.search(r'[kh]vm_', s) or not s.endswith('.qcow2'))
        for s in sources
        if 'nvram' not in s and 'VARS' not in s
    )
    if placeholder_left:
        record("No placeholder disks", False,
               "Morpheus placeholder still present - re-run Task 05")
    else:
        record("No placeholder disks", True,
               f"{len(sources)} disk source(s) - all migrated files")

    # CHECK 3: OVMF loader (UEFI VMs)
    if VM_BIOS == 'ovmf':
        has_loader = '<loader' in xml and 'pflash' in xml
        nvram_in_xml = f"{VM_NAME}_VARS.fd" in xml
        record("OVMF loader in XML", has_loader and nvram_in_xml,
               "OVMF loader + NVRAM configured" if (has_loader and nvram_in_xml)
               else "Missing loader or nvram - re-run Task 05")
    else:
        record("BIOS type", True, "SeaBIOS - no OVMF check needed")

    # CHECK 4: MAC address
    if VM_MAC:
        mac_in_xml  = re.search(r"<mac address='([^']+)'/>", xml)
        mac_matches = mac_in_xml and mac_in_xml.group(1).lower() == VM_MAC
        record("MAC address", mac_matches,
               f"Correct ({VM_MAC})" if mac_matches else
               f"MISMATCH: expected {VM_MAC}, "
               f"found {mac_in_xml.group(1) if mac_in_xml else 'none'}")

    # CHECK 5: Memory
    mem_match = re.search(r"<memory unit='KiB'>(\d+)</memory>", xml)
    expected_kb = int(state.get('vm_memory_kb', 0))
    if mem_match and expected_kb:
        actual_kb = int(mem_match.group(1))
        mem_ok    = actual_kb == expected_kb
        record("Memory", mem_ok,
               f"{actual_kb//1024} MB" + ('' if mem_ok else
               f" (expected {expected_kb//1024} MB)"))

    # CHECK 6: Autostart
    ai_out, _ = vme_ssh(f"sudo virsh dominfo {VM_NAME} | grep -i autostart")
    record("Autostart enabled", 'enable' in ai_out.lower(),
           ai_out.strip() if ai_out else "not set")

    # CHECK 7: USB passthrough in XML
    if VM_USB:
        needed_usb = {}
        for usb in VM_USB:
            needed_usb[usb['vid_pid']] = needed_usb.get(usb['vid_pid'], 0) + 1
        total_needed = sum(needed_usb.values())
        vp_in_xml    = len(re.findall(r"<vendor id='0x[0-9a-f]+'/>", xml))
        addr_in_xml  = len(re.findall(
            r"<hostdev[^>]*type=['\"]usb['\"].*?<address bus='\d+'",
            xml, re.DOTALL
        ))
        usb_ok = vp_in_xml >= total_needed and addr_in_xml == 0
        record("USB passthrough", usb_ok,
               f"{vp_in_xml} vendor/product entries"
               + (f" [!!] {addr_in_xml} address-based still present"
                  if addr_in_xml else ''))

    # CHECK 8: PCI passthrough in XML
    if VM_PCI:
        pci_in_xml = len(re.findall(r"type='pci'", xml))
        record("PCI passthrough", pci_in_xml >= len(VM_PCI),
               f"{pci_in_xml} PCI hostdev entries (expected {len(VM_PCI)})")

    # CHECK 9: OVS bridge traffic
    if VM_VLAN:
        bridge     = f"vlan{VM_VLAN}"
        ports_out, _ = vme_ssh(
            f"sudo ovs-ofctl dump-ports {bridge} 2>/dev/null | head -20"
        )
        has_traffic = 'rx pkts' in ports_out
        record("OVS bridge traffic", has_traffic,
               f"Traffic on {bridge}: {'present' if has_traffic else 'none yet'}",
               warning=not has_traffic)

    # CHECK 10: Network ping
    if VM_IP:
        print(f"\n  Waiting up to 120s for VM network ({VM_IP})...")
        ping_ok = False
        for attempt in range(24):
            result = subprocess.run(
                ['ping', '-c', '2', '-W', '2', VM_IP],
                capture_output=True, timeout=10
            )
            if result.returncode == 0:
                ping_ok = True
                print(f"  Ping responded after ~{attempt * 5}s")
                break
            time.sleep(5)
        print()
        record("Network ping", ping_ok,
               f"{'Responding' if ping_ok else 'No response after 120s'} at {VM_IP}",
               warning=not ping_ok)
    else:
        record("Network ping", True,
               "Skipped - provide vm_ip input for ping test", warning=True)

    # ── Summary ───────────────────────────────────────────────────────────────
    total   = len(checks)
    passed  = sum(1 for c in checks if c['passed'])
    failed  = sum(1 for c in checks if not c['passed'] and not c['warning'])
    warned  = sum(1 for c in checks if not c['passed'] and c['warning'])
    overall = failed == 0

    print(f"\n{'=' * W}")
    print(f"  VALIDATION {'PASSED' if overall else 'FAILED'}")
    print(f"  {passed}/{total} checks passed  |  {warned} warning(s)  |  {failed} failure(s)")
    print(f"{'=' * W}")

    if not overall:
        print(f"\n  Failures:")
        for c in checks:
            if not c['passed'] and not c['warning']:
                print(f"  [!!]  {c['name']}: {c['detail']}")

    if overall:
        print(f"\n  Migration of '{VM_NAME}' is complete and validated.")
        print(f"  VM is running on {VME_HOST}.\n")
        # Clean up state file
        try:
            os.remove(STATE_FILE)
            print(f"  State file cleaned up: {STATE_FILE}")
        except Exception:
            pass

    if not overall:
        sys.exit(1)

except Exception as e:
    print(f"\n[ERROR] {e}")
    import traceback
    traceback.print_exc()
    sys.exit(1)
