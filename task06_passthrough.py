#!/usr/bin/env python3
"""
Proxmox -> HPE VM Essentials Migration Toolkit
Task 06 - Device Passthrough

Configures USB and PCI device passthrough using direct XML manipulation
and virsh define. Never uses virsh attach/detach-device (unreliable on
stopped VMs). Strips ALL existing hostdev blocks, injects clean ones.

USB:  vendor/product ID based (no port pinning - survives reboots/replug)
PCI:  attempts VFIO bind on VME host, then adds hostdev blocks

MORPHEUS TASK SETUP
  Type        : Python Script
  Result Type : Key/Value Pairs
  Name        : Proxmox to VME - Task 6 of 7 - Device Passthrough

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

USB_DEVICE_NAMES = {
    '0bda:2832': 'Realtek RTL2832U - SDR/DVB-T (ADS-B)',
    '0bda:2838': 'Realtek RTL2838 - SDR dongle',
    '10c4:ea60': 'Silicon Labs CP2102/CP2104 - USB-UART (Z-Wave / Zigbee)',
    '10c4:8a2a': 'Silicon Labs HUSBZB-1 - Zigbee + Z-Wave combo',
    '1cf1:0030': 'Dresden Elektronik ConBee II - Zigbee',
    '0403:6015': 'FTDI FT231X - USB-UART',
    '0403:6001': 'FTDI FT232R - USB-Serial',
    '0a5c:21e8': 'Broadcom BCM20702 - Bluetooth 4.0',
    '0a5c:21e4': 'Broadcom BCM20702 - Bluetooth 4.0',
    '1546:01a7': 'u-blox AG - GPS receiver',
    '067b:2303': 'Prolific PL2303 - USB-Serial',
}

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
    print("    Run Tasks 01-05 first.")
    sys.exit(1)

VM_NAME  = state.get('vm_name', '')
VM_USB   = json.loads(state.get('vm_usb', '[]'))
VM_PCI   = json.loads(state.get('vm_pci', '[]'))
VME_HOST = state.get('vme_host', '')
VME_CRED_ID = state.get('vme_credential_id', '')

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
                f"{result.stderr.strip()[:200]}"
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


def count_usb_on_host(lsusb_out, vid, pid):
    v = vid.replace('0x','').lower()
    p = pid.replace('0x','').lower()
    return lsusb_out.lower().count(f"{v}:{p}")


def strip_all_hostdev(xml_str):
    """
    Remove ALL <hostdev> blocks (USB and PCI) from XML.
    Uses multiline regex to catch all forms regardless of attribute order.
    Returns (cleaned_xml, count_removed).
    """
    pattern = r'[ \t]*<hostdev\b.*?</hostdev>\n?'
    cleaned, n = re.subn(pattern, '', xml_str, flags=re.DOTALL)
    return cleaned, n


def build_usb_hostdev(vendor_hex, product_hex):
    """Vendor/product based USB - survives port changes and replug."""
    v = vendor_hex  if vendor_hex.startswith('0x')  else f"0x{vendor_hex}"
    p = product_hex if product_hex.startswith('0x') else f"0x{product_hex}"
    return (
        f"    <hostdev mode='subsystem' type='usb' managed='yes'>\n"
        f"      <source>\n"
        f"        <vendor id='{v}'/>\n"
        f"        <product id='{p}'/>\n"
        f"      </source>\n"
        f"    </hostdev>"
    )


def build_pci_hostdev(pci_addr, is_gpu=False):
    """PCI passthrough hostdev block. Strips domain prefix if present."""
    # Normalize address: 0000:01:00.0 -> domain=0x0, bus=0x01, slot=0x00, func=0x0
    m = re.match(
        r'(?:([0-9a-f]{4}):)?([0-9a-f]{2}):([0-9a-f]{2})\.([0-9a-f])',
        pci_addr, re.IGNORECASE
    )
    if not m:
        raise ValueError(f"Cannot parse PCI address: {pci_addr}")
    domain = int(m.group(1) or '0', 16)
    bus    = int(m.group(2), 16)
    slot   = int(m.group(3), 16)
    func   = int(m.group(4), 16)

    display_attr = "\n      <address type='pci'/>" if is_gpu else ""
    return (
        f"    <hostdev mode='subsystem' type='pci' managed='yes'>\n"
        f"      <source>\n"
        f"        <address domain='0x{domain:04x}' bus='0x{bus:02x}' "
        f"slot='0x{slot:02x}' function='0x{func:01x}'/>\n"
        f"      </source>{display_attr}\n"
        f"    </hostdev>"
    )


def bind_vfio_pci(pci_addr):
    """
    Attempt to bind PCI device to vfio-pci driver on VME host.
    Returns True if successful or already bound.
    """
    # Get vendor:device IDs
    ids_out, rc = vme_ssh(
        f"cat /sys/bus/pci/devices/0000:{pci_addr}/vendor "
        f"/sys/bus/pci/devices/0000:{pci_addr}/device 2>/dev/null",
        capture=True
    )
    if rc != 0 or not ids_out:
        # Try without 0000: prefix
        ids_out, rc = vme_ssh(
            f"cat /sys/bus/pci/devices/{pci_addr}/vendor "
            f"/sys/bus/pci/devices/{pci_addr}/device 2>/dev/null",
            capture=True
        )

    if rc != 0 or not ids_out:
        print(f"    [??] Cannot read PCI device IDs for {pci_addr}")
        return False

    lines = ids_out.strip().splitlines()
    if len(lines) < 2:
        print(f"    [??] Unexpected PCI ID output: {ids_out}")
        return False

    vendor_id  = lines[0].strip().replace('0x','')
    device_id  = lines[1].strip().replace('0x','')
    vid_did    = f"{vendor_id} {device_id}"

    # Check if already on vfio-pci
    driver_out, _ = vme_ssh(
        f"readlink /sys/bus/pci/devices/0000:{pci_addr}/driver 2>/dev/null || "
        f"readlink /sys/bus/pci/devices/{pci_addr}/driver 2>/dev/null",
        capture=True
    )
    if 'vfio-pci' in driver_out:
        print(f"    [OK] {pci_addr} already bound to vfio-pci")
        return True

    print(f"    Binding {pci_addr} ({vid_did}) to vfio-pci...")

    # Unbind from current driver
    vme_ssh(
        f"echo '0000:{pci_addr}' | sudo tee "
        f"/sys/bus/pci/devices/0000:{pci_addr}/driver/unbind 2>/dev/null || true",
        check=False, capture=True
    )

    # Load vfio-pci module
    vme_ssh("sudo modprobe vfio-pci", check=False, capture=True)

    # Bind to vfio-pci
    _, rc = vme_ssh(
        f"echo '{vid_did}' | sudo tee /sys/bus/pci/drivers/vfio-pci/new_id 2>/dev/null",
        check=False, capture=True
    )

    # Verify
    driver_out, _ = vme_ssh(
        f"readlink /sys/bus/pci/devices/0000:{pci_addr}/driver 2>/dev/null || "
        f"readlink /sys/bus/pci/devices/{pci_addr}/driver 2>/dev/null",
        capture=True
    )
    bound = 'vfio-pci' in driver_out
    if bound:
        print(f"    [OK] Bound to vfio-pci")
    else:
        print(f"    [??] Bind may have failed - check manually: "
              f"echo '{vid_did}' | sudo tee /sys/bus/pci/drivers/vfio-pci/new_id")
    return bound


try:
    W = 70
    print("=" * W)
    print("  PROXMOX -> HPE VME MIGRATION TOOLKIT")
    print("  Task 06 - Device Passthrough")
    print("=" * W)
    print(f"\n  VM: {VM_NAME} on {VME_HOST}")
    print(f"  USB devices: {len(VM_USB)}  |  PCI devices: {len(VM_PCI)}\n")

    if not VM_USB and not VM_PCI:
        print("  No passthrough devices configured. Nothing to do.")
        print("  Proceed to Task 07 - Validate.\n")
        sys.exit(0)

    # Fetch credentials
    print("  Fetching credentials...")
    VME_USER, VME_PASS = fetch_credential(VME_CRED_ID)
    print(f"  VME credential loaded (user={VME_USER})\n")

    # Confirm VM is stopped
    vm_state, rc = vme_ssh(f"sudo virsh domstate {VM_NAME}", capture=True)
    if rc != 0:
        raise RuntimeError(f"VM '{VM_NAME}' not found on {VME_HOST}")
    if vm_state.strip().lower() == 'running':
        raise RuntimeError(
            f"VM '{VM_NAME}' is running. Stop it before configuring passthrough."
        )
    print(f"  VM state: {vm_state.upper()} - safe to modify XML\n")

    # ── USB: check physical presence ─────────────────────────────────────────
    missing_usb = []
    if VM_USB:
        print("  --- USB Device Inventory ---")
        lsusb_out, _ = vme_ssh("lsusb", capture=True)
        print(f"  lsusb output:\n  {lsusb_out.replace(chr(10), chr(10)+'  ')}\n")

        # Deduplicate
        needed_usb = {}
        for usb in VM_USB:
            needed_usb[usb['vid_pid']] = needed_usb.get(usb['vid_pid'], 0) + 1

        for vid_pid, count_needed in needed_usb.items():
            vendor, product = vid_pid.split(':')
            friendly        = USB_DEVICE_NAMES.get(vid_pid, 'Unknown device')
            count_found     = count_usb_on_host(lsusb_out, vendor, product)
            status          = '[OK]' if count_found >= count_needed else '[??]'
            print(f"  {status}  {vid_pid}  need={count_needed}  "
                  f"found={count_found}  {friendly}")
            if count_found < count_needed:
                missing_usb.append({
                    'vid_pid':  vid_pid,
                    'needed':   count_needed,
                    'found':    count_found,
                    'friendly': friendly,
                })

        if missing_usb:
            print(f"\n  [??] {len(missing_usb)} USB device type(s) not fully present:")
            for m in missing_usb:
                print(f"       {m['vid_pid']} need={m['needed']} "
                      f"found={m['found']}  {m['friendly']}")
            print(f"  [!] Plug missing USB devices into {VME_HOST}")
            print(f"      before running Task 07 - libvirt WILL refuse to start")
            print(f"      the VM if a USB device in the XML is not found on the host.\n")

    # ── PCI: attempt VFIO bind ────────────────────────────────────────────────
    missing_pci  = []
    pci_bound    = []
    if VM_PCI:
        print("  --- PCI Device Binding ---")
        for p in VM_PCI:
            addr    = p['addr']
            is_gpu  = p.get('x_vga', False)
            print(f"\n  [{p['key']}] {addr}  {'GPU/VGA' if is_gpu else 'PCI device'}")
            bound = bind_vfio_pci(addr)
            if bound:
                pci_bound.append(addr)
            else:
                missing_pci.append(addr)

    # ── XML patch: strip all hostdev, inject clean blocks ────────────────────
    print(f"\n  --- Patching VM XML ---")
    xml_str, rc = vme_ssh(
        f"sudo virsh dumpxml --inactive {VM_NAME}", capture=True
    )
    if not xml_str or rc != 0:
        raise RuntimeError(f"Cannot retrieve XML for '{VM_NAME}'")

    # Step 1: Strip ALL existing hostdev blocks
    cleaned_xml, removed = strip_all_hostdev(xml_str)
    print(f"  Stripped {removed} existing hostdev block(s)")

    # Step 2: Build new blocks
    new_blocks = []

    # USB
    if VM_USB:
        needed_usb = {}
        for usb in VM_USB:
            needed_usb[usb['vid_pid']] = needed_usb.get(usb['vid_pid'], 0) + 1
        for vid_pid, count in needed_usb.items():
            vendor, product = vid_pid.split(':')
            for _ in range(count):
                new_blocks.append(('usb', vid_pid, build_usb_hostdev(vendor, product)))

    # PCI
    if VM_PCI:
        for p in VM_PCI:
            try:
                block = build_pci_hostdev(p['addr'], is_gpu=p.get('x_vga', False))
                new_blocks.append(('pci', p['addr'], block))
            except ValueError as e:
                print(f"  [??] Skipping PCI {p['addr']}: {e}")

    # Step 3: Inject before </devices>
    if '</devices>' not in cleaned_xml:
        raise RuntimeError("Cannot find </devices> in XML")

    injection   = '\n'.join(b for _, _, b in new_blocks)
    patched_xml = cleaned_xml.replace('</devices>', f"{injection}\n  </devices>", 1)
    print(f"  Injected {len(new_blocks)} hostdev block(s):")
    seen = set()
    for kind, ident, _ in new_blocks:
        if ident not in seen:
            if kind == 'usb':
                print(f"    + USB {ident}  {USB_DEVICE_NAMES.get(ident,'')}")
            else:
                print(f"    + PCI {ident}")
            seen.add(ident)

    # Step 4: Write, SCP, define
    tmp_remote = f"/tmp/{VM_NAME}-passthrough.xml"
    with tempfile.NamedTemporaryFile(mode='w', suffix='.xml', delete=False) as f:
        f.write(patched_xml)
        local_tmp = f.name

    scp_to_vme(local_tmp, tmp_remote)
    os.unlink(local_tmp)
    vme_ssh(f"sudo virsh define {tmp_remote}")
    vme_ssh(f"rm -f {tmp_remote}", check=False)
    print(f"  VM XML redefined via virsh define")

    # ── Verification ─────────────────────────────────────────────────────────
    print(f"\n  --- Verification ---")
    final_xml, _ = vme_ssh(f"sudo virsh dumpxml {VM_NAME}", capture=True)

    # Check no address-based USB remains
    addr_usb = re.findall(
        r"<hostdev[^>]*type=['\"]usb['\"].*?<address bus='\d+'",
        final_xml, re.DOTALL
    )
    if addr_usb:
        print(f"  [!!] {len(addr_usb)} address-based USB entry still present - check XML")
    else:
        print(f"  [OK] No address-based USB entries")

    # Count vendor/product USB entries
    vp_count = len(re.findall(r"<vendor id='0x[0-9a-f]+'/>", final_xml))
    pci_count = len(re.findall(r"type='pci'", final_xml))
    print(f"  [OK] USB vendor/product entries: {vp_count}")
    print(f"  [OK] PCI hostdev entries: {pci_count}")

    # ── Summary ───────────────────────────────────────────────────────────────
    print(f"\n  PASSTHROUGH SUMMARY")
    print(f"  {'─'*55}")
    if VM_USB:
        needed_usb = {}
        for usb in VM_USB:
            needed_usb[usb['vid_pid']] = needed_usb.get(usb['vid_pid'], 0) + 1
        for vid_pid, count in needed_usb.items():
            friendly = USB_DEVICE_NAMES.get(vid_pid, 'Unknown device')
            is_miss  = any(m['vid_pid'] == vid_pid for m in missing_usb)
            icon     = '[??]' if is_miss else '[OK]'
            print(f"  {icon}  USB  {vid_pid} ({count}x)  {friendly}")

    if VM_PCI:
        for p in VM_PCI:
            icon = '[OK]' if p['addr'] in pci_bound else '[??]'
            print(f"  {icon}  PCI  {p['addr']}")

    if missing_usb or missing_pci:
        print(f"\n  [!!] ACTION REQUIRED before Task 07:")
        for m in missing_usb:
            print(f"       Plug USB {m['vid_pid']} ({m['friendly']}) "
                  f"into {VME_HOST}")
        for addr in missing_pci:
            print(f"       Manually bind PCI {addr} to vfio-pci on {VME_HOST}")
    else:
        print(f"\n  All devices configured. Proceed to Task 07 - Validate.")

    print()

except Exception as e:
    print(f"\n[ERROR] {e}")
    import traceback
    traceback.print_exc()
    sys.exit(1)
