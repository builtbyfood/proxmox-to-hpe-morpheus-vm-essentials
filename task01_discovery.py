#!/usr/bin/env python3
"""
Proxmox -> HPE VM Essentials Migration Toolkit
Task 01 - VM Discovery

Connects to Proxmox API, discovers full VM configuration including
disks, NICs, USB devices, PCI passthrough devices, CPU/NUMA config,
queries Morpheus for network matching, and saves all state.

MORPHEUS TASK SETUP
  Type        : Python Script
  Result Type : Key/Value Pairs
  Name        : Proxmox to VME - Task 1 of 7 - VM Discovery

MORPHEUS INPUTS (all required unless noted)
  proxmox_host          - Proxmox hostname or IP
  proxmox_user          - Proxmox API user (e.g. root@pam)
  proxmox_credential_id - Morpheus credential ID (Trust > Credentials) for Proxmox SSH
  proxmox_node          - Proxmox node name (e.g. pve-node1)
  vm_id                 - VM ID to migrate
  morpheus_cloud_name   - (optional) Morpheus cloud name to filter network search
"""

import json
import sys
import os
import urllib.request
import urllib.parse
import urllib.error
import ssl
import subprocess

# ── USB device friendly names ─────────────────────────────────────────────────
USB_DEVICE_NAMES = {
    '0bda:2832': 'Realtek RTL2832U - SDR/DVB-T (ADS-B / FlightAware)',
    '0bda:2838': 'Realtek RTL2838 - SDR dongle',
    '10c4:ea60': 'Silicon Labs CP2102/CP2104 - USB-UART (Z-Wave / Zigbee)',
    '10c4:8a2a': 'Silicon Labs HUSBZB-1 - Zigbee + Z-Wave combo',
    '1cf1:0030': 'Dresden Elektronik ConBee II - Zigbee coordinator',
    '0403:6015': 'FTDI FT231X - USB-UART',
    '0403:6001': 'FTDI FT232R - USB-Serial adapter',
    '0a5c:21e8': 'Broadcom BCM20702 - Bluetooth 4.0 USB adapter',
    '0a5c:21e4': 'Broadcom BCM20702 - Bluetooth 4.0 USB adapter',
    '1546:01a7': 'u-blox AG - GPS receiver',
    '067b:2303': 'Prolific PL2303 - USB-Serial',
}

# ── PCI class friendly names ──────────────────────────────────────────────────
PCI_CLASS_NAMES = {
    '0x0300': 'VGA / GPU',
    '0x0302': '3D Controller / GPU',
    '0x0200': 'Ethernet NIC',
    '0x0108': 'NVMe Storage',
    '0x0104': 'RAID Controller',
    '0x0c03': 'USB Controller',
    '0x0c04': 'Fibre Channel HBA',
    '0x0403': 'Audio Device',
    '0x0c00': 'FireWire',
    '0x0880': 'System Peripheral',
}

# ── State path ────────────────────────────────────────────────────────────────
STATE_DIR  = '/var/morpheus/migration_state'
os.makedirs(STATE_DIR, exist_ok=True)

# ── Inputs ────────────────────────────────────────────────────────────────────
try:
    PROXMOX_HOST  = morpheus['customOptions']['proxmox_host'].strip()
    PROXMOX_USER  = morpheus['customOptions']['proxmox_user'].strip()
    PROXMOX_NODE  = morpheus['customOptions']['proxmox_node'].strip()
    VM_ID         = str(morpheus['customOptions']['vm_id']).strip()
    CRED_ID       = str(morpheus['customOptions']['proxmox_credential_id']).strip()
    CLOUD_NAME    = morpheus['customOptions'].get('morpheus_cloud_name', '').strip()
except KeyError as e:
    print(f"[!] Missing required input: {e}")
    sys.exit(1)

MORPHEUS_URL   = morpheus['morpheus']['applianceUrl'].rstrip('/')
MORPHEUS_TOKEN = morpheus['morpheus']['apiAccessToken']
PROXMOX_BASE   = f"https://{PROXMOX_HOST}:8006/api2/json"
STATE_FILE     = f"{STATE_DIR}/{VM_ID}.json"

ctx = ssl.create_default_context()
ctx.check_hostname = False
ctx.verify_mode    = ssl.CERT_NONE


# ══════════════════════════════════════════════════════════════════════════════
# Credential helpers
# ══════════════════════════════════════════════════════════════════════════════

def fetch_credential(cred_id):
    """Fetch username + password from Morpheus Trust > Credentials by ID."""
    url = f"{MORPHEUS_URL}/api/credentials/{cred_id}"
    req = urllib.request.Request(url)
    req.add_header('Authorization', f'Bearer {MORPHEUS_TOKEN}')
    req.add_header('Content-Type', 'application/json')
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=15) as resp:
            data = json.loads(resp.read())
        cred = data.get('credential', {})
        username = cred.get('username', '')
        password = cred.get('password', '')
        if not username or not password:
            raise RuntimeError(f"Credential ID {cred_id} returned empty username or password")
        return username, password
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Cannot fetch credential {cred_id}: HTTP {e.code} {e.reason}")
    except Exception as e:
        raise RuntimeError(f"Cannot fetch credential {cred_id}: {e}")


# ══════════════════════════════════════════════════════════════════════════════
# SSH helper (password via env var - never in process args)
# ══════════════════════════════════════════════════════════════════════════════

def proxmox_ssh(password, cmd, timeout=30):
    ssh_cmd = [
        'sshpass', '-e',
        'ssh', '-o', 'StrictHostKeyChecking=no',
        '-o', f'ConnectTimeout={timeout}',
        f'root@{PROXMOX_HOST}', cmd
    ]
    env = os.environ.copy()
    env['SSHPASS'] = password
    try:
        result = subprocess.run(
            ssh_cmd, capture_output=True, text=True,
            timeout=timeout + 5, env=env
        )
        return result.stdout.strip(), result.returncode
    except subprocess.TimeoutExpired:
        return '', 124


# ══════════════════════════════════════════════════════════════════════════════
# Proxmox API helpers
# ══════════════════════════════════════════════════════════════════════════════

def proxmox_login():
    url  = f"{PROXMOX_BASE}/access/ticket"
    data = urllib.parse.urlencode({
        'username': PROXMOX_USER, 'password': PROXMOX_PASS
    }).encode()
    req = urllib.request.Request(url, data=data, method='POST')
    with urllib.request.urlopen(req, context=ctx) as resp:
        result = json.loads(resp.read())
    return result['data']['ticket'], result['data']['CSRFPreventionToken']


def proxmox_get(path, ticket):
    req = urllib.request.Request(f"{PROXMOX_BASE}/{path}")
    req.add_header('Cookie', f'PVEAuthCookie={ticket}')
    with urllib.request.urlopen(req, context=ctx) as resp:
        return json.loads(resp.read())['data']


# ══════════════════════════════════════════════════════════════════════════════
# Morpheus API helpers
# ══════════════════════════════════════════════════════════════════════════════

def morpheus_get(path, params=None):
    url = f"{MORPHEUS_URL}/api/{path}"
    if params:
        url += '?' + urllib.parse.urlencode(params)
    req = urllib.request.Request(url)
    req.add_header('Authorization', f'Bearer {MORPHEUS_TOKEN}')
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=15) as resp:
            return json.loads(resp.read()), None
    except urllib.error.HTTPError as e:
        return None, f"HTTP {e.code}: {e.reason}"
    except Exception as e:
        return None, str(e)


# ══════════════════════════════════════════════════════════════════════════════
# VM config parsers
# ══════════════════════════════════════════════════════════════════════════════

def parse_config(raw, vm_id):
    vm = {
        'name':       raw.get('name', f'vm-{vm_id}'),
        'vmid':       vm_id,
        'ostype':     raw.get('ostype', 'unknown'),
        'bios':       raw.get('bios', 'seabios'),
        'machine':    raw.get('machine', 'pc'),
        'cores':      int(raw.get('cores', 1)),
        'sockets':    int(raw.get('sockets', 1)),
        'memory_mb':  int(raw.get('memory', 2048)),
        'memory_kb':  int(raw.get('memory', 2048)) * 1024,
        'numa':       raw.get('numa', 0),
        'cpu':        raw.get('cpu', 'kvm64'),
        'cpuunits':   raw.get('cpuunits', 1024),
        'cpulimit':   raw.get('cpulimit', ''),
        'agent':      raw.get('agent', '0'),
        'boot_order': [],
        'disks':      [],
        'efi_disk':   None,
        'nics':       [],
        'usb':        [],
        'pci':        [],
        'warnings':   [],
        'disk_bus':   'unknown',
    }

    # Boot order
    boot_raw = raw.get('boot', '')
    if 'order=' in boot_raw:
        vm['boot_order'] = boot_raw.replace('order=', '').split(';')

    # Disks
    disk_keys = ['ide0','ide1','ide2','ide3','scsi0','scsi1','scsi2','scsi3',
                 'virtio0','virtio1','sata0','sata1','sata2','sata3']
    for key in disk_keys:
        if key not in raw:
            continue
        val = raw[key]
        if 'media=cdrom' in val or val.strip() == 'none':
            continue
        storage, rest = val.split(':', 1)
        disk_path = rest.split(',')[0]
        size      = next((p.split('=')[1] for p in rest.split(',') if p.startswith('size=')), 'unknown')
        vm['disks'].append({
            'device':  key,
            'storage': storage,
            'path':    disk_path,
            'size':    size,
            'is_boot': key in vm['boot_order'],
            'bus':     ''.join(c for c in key if c.isalpha()),
        })

    # EFI disk
    if 'efidisk0' in raw:
        val = raw['efidisk0']
        storage, rest = val.split(':', 1)
        vm['efi_disk'] = {
            'device':  'efidisk0',
            'storage': storage,
            'path':    rest.split(',')[0],
        }

    # NICs
    for key in sorted(raw.keys()):
        if not key.startswith('net'):
            continue
        val   = raw[key]
        props = {}
        for part in val.split(','):
            for nic_type in ['virtio','e1000','vmxnet3','rtl8139','e1000e']:
                if part.startswith(nic_type + '='):
                    props['mac']   = part.split('=')[1]
                    props['model'] = nic_type
            if '=' in part:
                k, v = part.split('=', 1)
                props[k] = v
        vm['nics'].append({
            'device': key,
            'mac':    props.get('mac', ''),
            'model':  props.get('model', 'unknown'),
            'bridge': props.get('bridge', ''),
            'vlan':   props.get('tag', None),
        })

    # USB passthrough
    usb_counts = {}
    for key in sorted(raw.keys()):
        if not key.startswith('usb'):
            continue
        val = raw[key]
        if not val.startswith('host='):
            continue
        usb_id = val.replace('host=', '').split(',')[0]
        vendor, product = usb_id.split(':', 1) if ':' in usb_id else (usb_id, '????')
        vid_pid = f"{vendor}:{product}"
        usb_counts[vid_pid] = usb_counts.get(vid_pid, 0) + 1
        vm['usb'].append({
            'key':          key,
            'vid_pid':      vid_pid,
            'vendor':       f'0x{vendor}',
            'product':      f'0x{product}',
            'friendly':     USB_DEVICE_NAMES.get(vid_pid, 'Unknown USB device'),
            'count_of_same': None,
        })
    for usb in vm['usb']:
        usb['count_of_same'] = usb_counts[usb['vid_pid']]

    # PCI passthrough
    for key in sorted(raw.keys()):
        if not key.startswith('hostpci'):
            continue
        val   = raw[key]
        parts = val.split(',')
        addr  = parts[0]
        flags = {p.split('=')[0]: p.split('=')[1] for p in parts[1:] if '=' in p}
        vm['pci'].append({
            'key':    key,
            'addr':   addr,
            'x_vga':  flags.get('x-vga', '0') == '1',
            'pcie':   flags.get('pcie', '0') == '1',
            'rombar': flags.get('rombar', '1') == '1',
            'flags':  flags,
        })

    # Disk bus summary
    buses = list(set(d['bus'] for d in vm['disks']))
    vm['disk_bus'] = buses[0] if len(buses) == 1 else 'mixed'

    # Warnings
    if vm['disk_bus'] == 'ide':
        vm['warnings'].append("IDE disk bus - guest OS should boot after migration but verify")
    if vm['numa']:
        vm['warnings'].append("NUMA enabled - target VME host should match NUMA topology")
    if vm['memory_mb'] > 8192:
        vm['warnings'].append(f"Large memory ({vm['memory_mb']} MB) - verify target host has enough RAM")
    if len(vm['disks']) > 1:
        vm['warnings'].append(f"Multiple disks ({len(vm['disks'])}) - all will be migrated")
    dup_usb = set(u['vid_pid'] for u in vm['usb'] if u['count_of_same'] > 1)
    for d in dup_usb:
        vm['warnings'].append(
            f"Duplicate USB VID:PID {d} - {usb_counts[d]}x devices - all will be passed through"
        )
    if vm['pci']:
        vm['warnings'].append(
            f"{len(vm['pci'])} PCI passthrough device(s) - IOMMU/VFIO must be configured on VME host"
        )

    return vm


def get_pci_info(password, pci_addrs):
    """Fetch PCI device info from Proxmox host via lspci."""
    if not pci_addrs:
        return {}
    info = {}
    for addr in pci_addrs:
        out, rc = proxmox_ssh(password, f"lspci -vmm -s {addr} 2>/dev/null")
        if rc == 0 and out:
            device_info = {}
            for line in out.splitlines():
                if ':' in line:
                    k, v = line.split(':', 1)
                    device_info[k.strip()] = v.strip()
            info[addr] = device_info
    return info


def get_iommu_groups(password, pci_addrs):
    """Map PCI addresses to their IOMMU groups on Proxmox."""
    groups = {}
    for addr in pci_addrs:
        out, rc = proxmox_ssh(password,
            f"find /sys/kernel/iommu_groups -name '*{addr}*' 2>/dev/null | "
            f"sed 's|.*/iommu_groups/||' | cut -d/ -f1 | head -1"
        )
        if rc == 0 and out:
            groups[addr] = out.strip()
    return groups


def discover_morpheus_networks(vm_vlan):
    result = {'status': 'ERROR', 'matched': [], 'all': [], 'error': None}
    clouds, err = morpheus_get('zones', {'max': 100})
    if err or not clouds:
        result['error'] = f"Cannot reach Morpheus API: {err}"
        return result
    cloud_list = clouds.get('zones', [])
    if not cloud_list:
        result['error'] = "No clouds found in Morpheus"
        return result
    if CLOUD_NAME:
        filtered = [c for c in cloud_list if CLOUD_NAME.lower() in c.get('name', '').lower()]
        if filtered:
            cloud_list = filtered
        else:
            result['error'] = (
                f"No cloud matching '{CLOUD_NAME}'. "
                f"Available: {[c['name'] for c in cloud_list]}"
            )
            return result
    all_networks = []
    for cloud in cloud_list:
        nets, err = morpheus_get('networks', {'max': 250, 'zoneId': cloud['id']})
        if not err and nets:
            for n in nets.get('networks', []):
                n['_cloud_name'] = cloud.get('name', f"cloud-{cloud['id']}")
            all_networks.extend(nets.get('networks', []))
    result['all'] = all_networks
    if not all_networks:
        result['status'] = 'NO_MATCH'
        return result
    if not vm_vlan:
        result['status'] = 'NO_VLAN'
        return result
    try:
        tag_int = int(vm_vlan)
    except (ValueError, TypeError):
        result['status'] = 'NO_VLAN'
        return result
    matched = [n for n in all_networks if n.get('vlanId') == tag_int]
    if len(matched) == 1:
        result['status'] = 'MATCHED'
        result['matched'] = matched
    elif len(matched) > 1:
        result['status'] = 'MULTIPLE_MATCH'
        result['matched'] = matched
    else:
        result['status'] = 'NO_MATCH'
    return result


def print_network_table(networks):
    if not networks:
        return
    print(f"\n  {'ID':<6} {'NAME':<25} {'VLAN':<8} {'CIDR':<20} CLOUD")
    print(f"  {'─'*6} {'─'*25} {'─'*8} {'─'*20} {'─'*20}")
    for n in networks[:20]:
        print(
            f"  {str(n.get('id','')):<6} {str(n.get('name',''))[:24]:<25} "
            f"{str(n.get('vlanId','') or '─'):<8} "
            f"{str(n.get('cidr') or n.get('networkAddress','') or '─')[:19]:<20} "
            f"{str(n.get('_cloud_name',''))[:20]}"
        )
    print()


def print_report(vm, backups, vm_status, net_result, pci_info, iommu_groups):
    W = 70
    print("=" * W)
    print("  PROXMOX -> HPE VME MIGRATION TOOLKIT")
    print("  VM Discovery Report")
    print("=" * W)

    print(f"\n  VM IDENTITY")
    print(f"  {'Name':<22} {vm['name']}")
    print(f"  {'VM ID':<22} {vm['vmid']}")
    print(f"  {'OS Type':<22} {vm['ostype']}")
    print(f"  {'Status':<22} {vm_status.upper()}")

    print(f"\n  HARDWARE")
    bios_str = 'OVMF (UEFI)' if vm['bios'] == 'ovmf' else 'SeaBIOS (Legacy)'
    print(f"  {'BIOS':<22} {bios_str}")
    print(f"  {'Machine':<22} {vm['machine']}")
    print(f"  {'CPU':<22} {vm['cores']} core(s), {vm['sockets']} socket(s), type={vm['cpu']}")
    print(f"  {'Memory':<22} {vm['memory_mb']} MB ({vm['memory_mb']/1024:.1f} GB)")
    print(f"  {'NUMA':<22} {'Enabled' if vm['numa'] else 'Disabled'}")
    if vm['cpulimit']:
        print(f"  {'CPU Limit':<22} {vm['cpulimit']}")

    print(f"\n  STORAGE  ({len(vm['disks'])} disk(s) + {'EFI' if vm['efi_disk'] else 'no EFI'})")
    for d in vm['disks']:
        boot_flag = ' <- BOOT' if d['is_boot'] else ''
        print(f"  [{d['device']:<10}] {d['storage']}:{d['path']:<28} {d['size']}{boot_flag}")
    if vm['efi_disk']:
        e = vm['efi_disk']
        print(f"  [efidisk0  ] {e['storage']}:{e['path']:<28} 4M (UEFI NVRAM)")
    print(f"  Boot order : {' -> '.join(vm['boot_order']) if vm['boot_order'] else 'default'}")

    print(f"\n  NETWORKING  ({len(vm['nics'])} NIC(s))")
    for n in vm['nics']:
        vlan_str = f"VLAN {n['vlan']}" if n['vlan'] else 'no VLAN tag'
        print(f"  [{n['device']}]  {n['mac']}  model={n['model']}  "
              f"bridge={n['bridge']}  {vlan_str}")

    print(f"\n  TARGET NETWORK MATCHING")
    if vm['nics']:
        nic  = vm['nics'][0]
        vlan = nic['vlan'] or 'none'
        print(f"  Source: bridge={nic['bridge']}, VLAN tag={vlan}")
    if net_result['status'] == 'ERROR':
        print(f"  [!] Morpheus API error: {net_result['error']}")
        print(f"      Set morpheus_network_id manually in Task 02.")
    elif net_result['status'] == 'NO_VLAN':
        print(f"  [!] VM has no VLAN tag - cannot auto-match.")
        print_network_table(net_result['all'])
    elif net_result['status'] == 'MATCHED':
        n    = net_result['matched'][0]
        cidr = n.get('cidr') or n.get('networkAddress', 'unknown')
        print(f"  [OK] AUTO-MATCHED: {n.get('name','')} (ID: {n['id']})")
        print(f"       VLAN {n.get('vlanId','')} | CIDR: {cidr} | Cloud: {n.get('_cloud_name','')}")
    else:
        print(f"  [!] No auto-match. Set morpheus_network_id in Task 02.")
        print_network_table(net_result['all'])

    if vm['usb']:
        print(f"\n  USB PASSTHROUGH  ({len(vm['usb'])} device(s))")
        seen = set()
        for u in vm['usb']:
            dup = (f"  <- {u['count_of_same']}x same VID:PID"
                   if u['count_of_same'] > 1 and u['vid_pid'] not in seen else '')
            seen.add(u['vid_pid'])
            print(f"  [{u['key']}]  {u['vid_pid']}  {u['friendly']}{dup}")
        print(f"\n  [!] Plug USB devices into target VME host BEFORE starting migrated VM.")

    if vm['pci']:
        print(f"\n  PCI PASSTHROUGH  ({len(vm['pci'])} device(s))")
        for p in vm['pci']:
            addr  = p['addr']
            info  = pci_info.get(addr, {})
            name  = info.get('Device', info.get('SDevice', 'Unknown PCI device'))
            group = iommu_groups.get(addr, 'unknown')
            flags = []
            if p['x_vga']:
                flags.append('x-vga')
            if p['pcie']:
                flags.append('pcie')
            flag_str = f"  [{', '.join(flags)}]" if flags else ''
            print(f"  [{p['key']}]  {addr}  {name}  IOMMU group: {group}{flag_str}")
        print(f"\n  [!] IOMMU/VFIO must be configured on VME host before Task 06.")
        print(f"      Ensure vfio-pci is bound for each PCI address.")

    total_gb = sum(
        float(d['size'].upper().replace('G',''))
        for d in vm['disks'] if 'G' in d.get('size','').upper()
    )
    print(f"\n  MIGRATION PLAN")
    print(f"  Disks          : {len(vm['disks'])} disk(s){' + EFI' if vm['efi_disk'] else ''}")
    print(f"  Total virt size: ~{total_gb:.0f} GB (qcow2 will be smaller)")
    print(f"  USB devices    : {len(vm['usb'])}")
    print(f"  PCI devices    : {len(vm['pci'])}")
    print(f"  MAC to preserve: {vm['nics'][0]['mac'] if vm['nics'] else 'none'}")

    if vm['warnings']:
        print(f"\n  WARNINGS  ({len(vm['warnings'])})")
        for i, w in enumerate(vm['warnings'], 1):
            print(f"  {i}. {w}")

    if backups:
        print(f"\n  BACKUPS  Found: {backups.splitlines()[0]}")
    else:
        print(f"\n  BACKUPS  [!] None found - recommend backup before migrating")

    print(f"\n{'=' * W}")
    print(f"  Review above then run Task 02 - Pre-flight Check.")
    print(f"{'=' * W}\n")


# ══════════════════════════════════════════════════════════════════════════════
# Main
# ══════════════════════════════════════════════════════════════════════════════

try:
    # Fetch credentials
    print(f"Fetching credentials from Morpheus (ID: {CRED_ID})...")
    _, PROXMOX_PASS = fetch_credential(CRED_ID)
    print(f"Credentials loaded - connecting to Proxmox at {PROXMOX_HOST}...")

    ticket, csrf = proxmox_login()
    print(f"Authenticated as {PROXMOX_USER}\n")

    print(f"Fetching VM {VM_ID} config on node {PROXMOX_NODE}...")
    raw_config  = proxmox_get(f"nodes/{PROXMOX_NODE}/qemu/{VM_ID}/config", ticket)
    status_data = proxmox_get(f"nodes/{PROXMOX_NODE}/qemu/{VM_ID}/status/current", ticket)
    vm_status   = status_data.get('status', 'unknown')
    vm          = parse_config(raw_config, VM_ID)

    print("Checking for recent backups...")
    backups, _ = proxmox_ssh(PROXMOX_PASS,
        f"find /var/lib/vz/dump -maxdepth 2 -name '*{VM_ID}*' 2>/dev/null | head -3",
        timeout=20
    )
    backups = backups if backups else None

    # PCI device info
    pci_addrs   = [p['addr'] for p in vm['pci']]
    pci_info    = {}
    iommu_groups = {}
    if pci_addrs:
        print(f"Fetching PCI device info for {len(pci_addrs)} device(s)...")
        pci_info     = get_pci_info(PROXMOX_PASS, pci_addrs)
        iommu_groups = get_iommu_groups(PROXMOX_PASS, pci_addrs)

    print("Querying Morpheus for network matching...")
    vm_vlan    = vm['nics'][0]['vlan'] if vm['nics'] else None
    net_result = discover_morpheus_networks(vm_vlan)

    print_report(vm, backups, vm_status, net_result, pci_info, iommu_groups)

    # Build state
    state = {
        'vm_id':                    VM_ID,
        'vm_name':                  vm['name'],
        'vm_memory_mb':             str(vm['memory_mb']),
        'vm_memory_kb':             str(vm['memory_kb']),
        'vm_cores':                 str(vm['cores']),
        'vm_sockets':               str(vm['sockets']),
        'vm_numa':                  str(vm['numa']),
        'vm_bios':                  vm['bios'],
        'vm_machine':               vm['machine'],
        'vm_ostype':                vm['ostype'],
        'vm_cpu':                   vm['cpu'],
        'vm_has_efi':               str(bool(vm['efi_disk'])).lower(),
        'vm_disk_bus':              vm['disk_bus'],
        'vm_boot_order':            ';'.join(vm['boot_order']),
        'vm_disks':                 json.dumps(vm['disks']),
        'vm_usb':                   json.dumps(vm['usb']),
        'vm_pci':                   json.dumps(vm['pci']),
        'vm_pci_info':              json.dumps(pci_info),
        'vm_iommu_groups':          json.dumps(iommu_groups),
        'vm_status':                vm_status,
        'vm_mac':                   vm['nics'][0]['mac']             if vm['nics'] else '',
        'vm_vlan':                  str(vm['nics'][0]['vlan'] or '') if vm['nics'] else '',
        'vm_bridge':                vm['nics'][0]['bridge']          if vm['nics'] else '',
        'proxmox_host':             PROXMOX_HOST,
        'proxmox_user':             PROXMOX_USER,
        'proxmox_credential_id':    CRED_ID,
        'proxmox_node':             PROXMOX_NODE,
        'morpheus_network_id':      (str(net_result['matched'][0]['id'])
                                     if net_result['status'] == 'MATCHED'
                                     and net_result['matched'] else ''),
        'morpheus_network_name':    (net_result['matched'][0].get('name','')
                                     if net_result['status'] == 'MATCHED'
                                     and net_result['matched'] else ''),
        'morpheus_network_match':   net_result['status'],
    }

    with open(STATE_FILE, 'w') as f:
        json.dump(state, f, indent=2)
    print(f"State saved to {STATE_FILE}")
    print("Discovery complete. Run Task 02 - Pre-flight Check to continue.")

except Exception as e:
    print(f"\n[ERROR] {e}")
    import traceback
    traceback.print_exc()
    sys.exit(1)
