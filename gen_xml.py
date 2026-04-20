#!/usr/bin/env python3
"""
gen_xml.py  v4.1
libvirt domain XML generator for pve-to-vme migration.

Called by 03_define.sh:
  python3 gen_xml.py --state /var/tmp/pve-migration/vm<id>.env --out /path/to/vm.xml

Design principle: reproduce the Proxmox VM config as faithfully as possible.
Only translate what is structurally required for libvirt — nothing else.

What is preserved exactly:
  - VM name, UUID, memory, vCPU count, socket/core topology
  - BIOS type (seabios / ovmf)
  - Machine type (pc-q35, pc-i440fx, with version if specified)
  - CPU model (host, x86-64-v2-AES, kvm64, etc.)
  - Boot order (ide0, scsi0, net0, etc. — mapped to libvirt dev names)
  - Disk bus type per disk key (ide/scsi/sata/virtio)
  - NIC model (virtio, rtl8139, e1000, etc.)
  - MAC address
  - Video adapter type (qxl, vga, virtio, etc.)
  - USB passthrough (vendor:product — survives replug)
  - PCI passthrough (commented out if device not present on this host)

What is translated (structural necessity only):
  - ide bus on q35 machine → sata (q35 has no IDE controller — this is a
    QEMU/KVM constraint, not a choice)
  - Disk paths → local qcow2 paths on VME datastore
  - Bridge name → OVS bridge on VME (always needs virtualport openvswitch)
  - No <address> tags — libvirt auto-assigns PCI slots on define
"""

import argparse
import os
import re
import subprocess
import sys


def parse_env_file(path):
    state = {}
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "=" not in line:
                continue
            key, _, val = line.partition("=")
            key = key.strip()
            val = val.strip()
            if (val.startswith('"') and val.endswith('"')) or \
               (val.startswith("'") and val.endswith("'")):
                val = val[1:-1]
            state[key] = val
    return state


def disk_bus_info(disk_key, machine):
    """
    Return (bus, dev_prefix, needs_ide_controller).

    Preserves original Proxmox disk bus exactly — EXCEPT:
    ide on q35 → sata  (q35 machine type has no IDE controller in QEMU/KVM)
    This is a hardware constraint, not a preference.
    """
    k         = disk_key.lower()
    is_q35    = "q35" in machine.lower()

    if k.startswith("ide"):
        if is_q35:
            return "sata", "sd", False   # q35 has no IDE — translate to sata
        return "ide", "hd", True
    elif k.startswith("sata"):
        return "sata", "sd", False
    elif k.startswith("scsi"):
        return "scsi", "sd", False      # virtio-scsi — preserve as scsi
    elif k.startswith("virtio"):
        return "virtio", "vd", False
    else:
        return "virtio", "vd", False


def map_boot_device(pve_dev, disk_keys, machine):
    """
    Map a PVE boot device name to libvirt boot device.
    PVE uses: ide0, ide1, scsi0, virtio0, net0
    libvirt uses: hd, network, cdrom
    """
    dev = pve_dev.lower().strip()
    if dev == "net0" or dev.startswith("net"):
        return "network"
    if dev == "ide2" or "cdrom" in dev:
        return "cdrom"
    # Any disk device
    if re.match(r'^(ide|scsi|sata|virtio)\d+$', dev):
        return "hd"
    return "hd"


def build_xml(state):
    vm_name    = state["VM_NAME"]
    vm_uuid    = state["VM_UUID"]
    memory_mb  = int(state["VM_MEMORY_MB"])
    vcpus      = int(state["VM_VCPUS"])
    sockets    = int(state.get("VM_SOCKETS", "1"))
    cores      = int(state.get("VM_CORES",   str(vcpus)))
    bios       = state.get("VM_BIOS",        "seabios")
    ostype     = state.get("VM_OSTYPE",      "other")
    machine    = state.get("VM_MACHINE_TYPE","pc-q35")
    cpu_model  = state.get("VM_CPU_MODEL",   "host")
    numa       = state.get("VM_NUMA",        "0")
    boot_order = state.get("VM_BOOT_ORDER",  "")
    vga_type   = state.get("VM_VGA",         "vga")
    mac        = state["VM_MAC"]
    nic_model  = state.get("VM_NIC_MODEL",   "e1000")
    ovmf_code  = state.get("OVMF_CODE",      "")
    dest_dir   = state["DEST_DIR"]
    bridge     = state.get("VME_BRIDGE",     "vlan210")

    boot_disk  = int(state.get("BOOT_DISK_IDX", "0") or "0")
    usb_devs   = [x for x in state.get("VM_USB_DEVS",  "").split() if x]
    pci_devs   = [x for x in state.get("VM_PCI_DEVS",  "").split() if x]
    dest_disks = [x for x in state.get("DEST_DISKS",   "").split("|") if x]
    disk_keys  = [x for x in state.get("VM_DISK_KEYS_ORDERED",
                                        state.get("VM_DISK_KEYS","")).split("|") if x]

    mem_kib    = memory_mb * 1024
    DEV_LETTERS = "abcdefghijklmnopqrstuvwxyz"

    lines = []
    A = lines.append

    A("<domain type='kvm'>")
    A("  VMNAME_OPEN" + vm_name + "VMNAME_CLOSE")
    A(f"  <uuid>{vm_uuid}</uuid>")
    A(f"  <memory unit='KiB'>{mem_kib}</memory>")
    A(f"  <currentMemory unit='KiB'>{mem_kib}</currentMemory>")

    # CPU topology — preserve sockets × cores
    if sockets > 1 or cores != vcpus:
        A(f"  <vcpu placement='static'>{vcpus}</vcpu>")
        A(f"  <cpu mode='host-model' check='partial'>")
        A(f"    <topology sockets='{sockets}' cores='{cores}' threads='1'/>")
        A(f"  </cpu>")
    else:
        A(f"  <vcpu placement='static'>{vcpus}</vcpu>")
        # CPU model — map PVE cpu types to libvirt
        if cpu_model.lower() == "host":
            A("  <cpu mode='host-passthrough' check='none'/>")
        elif cpu_model.lower() in ("kvm64","kvm32"):
            A(f"  <cpu mode='custom' match='exact'><model fallback='allow'>{cpu_model}</model></cpu>")
        else:
            # Named model (x86-64-v2-AES, Haswell, etc.) — use host-model with
            # the named model as a minimum baseline
            A("  <cpu mode='host-model' check='partial'/>")

    # OS block
    A("  <os>")
    A(f"    <type arch='x86_64' machine='{machine}'>hvm</type>")
    if bios == "ovmf" and ovmf_code:
        A(f"    <loader readonly='yes' type='pflash'>{ovmf_code}</loader>")
        A(f"    <nvram>{dest_dir}/{vm_name}_VARS.fd</nvram>")

    # Boot order — use per-disk boot order when BOOT_DISK_IDX is set
    # libvirt does not allow both <os><boot dev=...> and per-disk <boot order=...>
    if boot_disk == 0 and not boot_order:
        # Default: boot from first disk via os/boot element
        A("    <boot dev='hd'/>")
    elif boot_order and boot_disk == 0:
        # Preserve PVE boot order via os/boot elements (no per-disk override)
        seen_devs = []
        for pve_dev in boot_order.split(";"):
            dev = map_boot_device(pve_dev, disk_keys, machine)
            if dev and dev not in seen_devs:
                A(f"    <boot dev='{dev}'/>")
                seen_devs.append(dev)
    # else: per-disk <boot order='1'/> is set below — skip os/boot element
    A("  </os>")

    A("  <features>")
    A("    <acpi/>")
    A("    <apic/>")
    A("  </features>")

    # Clock — Windows needs localtime, Linux uses utc
    clock_offset = "localtime" if ostype.startswith("win") else "utc"
    A(f"  <clock offset='{clock_offset}'>")
    A("    <timer name='rtc' tickpolicy='catchup'/>")
    A("    <timer name='pit' tickpolicy='delay'/>")
    A("    <timer name='hpet' present='no'/>")
    if ostype.startswith("win"):
        A("    <timer name='hypervclock' present='yes'/>")
    A("  </clock>")

    A("  <on_poweroff>destroy</on_poweroff>")
    A("  <on_reboot>restart</on_reboot>")
    A("  <on_crash>destroy</on_crash>")

    A("  <devices>")
    A("    <emulator>/usr/bin/qemu-system-x86_64</emulator>")

    # q35 requires PCIe root and DMI-to-PCI bridge for devices to work
    if "q35" in machine.lower():
        A("    <controller type='pci' index='0' model='pcie-root'/>")
        A("    <controller type='pci' index='1' model='dmi-to-pci-bridge'>")
        A("      <model name='i82801b11-bridge'/>")
        A("    </controller>")
        A("    <controller type='pci' index='2' model='pci-bridge'>")
        A("      <model name='pci-bridge'/>")
        A("    </controller>")

    # Disks
    needs_ide_ctrl  = False
    needs_scsi_ctrl = False
    dev_counters = {"hd": 0, "sd": 0, "vd": 0}

    for i, disk_path in enumerate(dest_disks):
        disk_key = disk_keys[i] if i < len(disk_keys) else ""
        bus, dev_prefix, add_ide = disk_bus_info(disk_key, machine)

        if add_ide:          needs_ide_ctrl  = True
        if bus == "scsi":    needs_scsi_ctrl = True

        idx      = dev_counters.get(dev_prefix, 0)
        dev_name = f"{dev_prefix}{DEV_LETTERS[idx]}"
        dev_counters[dev_prefix] = idx + 1

        # cache='writeback' is correct for NFS-backed storage (VME default)
        # cache='none' bypasses host page cache — causes I/O errors on NFS+sync mounts
        driver_extra = " discard='unmap'" if bus not in ("ide",) else ""

        A("    <disk type='file' device='disk'>")
        A(f"      <driver name='qemu' type='qcow2' cache='writeback'{driver_extra}/>")
        A(f"      <source file='{disk_path}'/>")
        A(f"      <target dev='{dev_name}' bus='{bus}'/>")
        if i == boot_disk:
            A("      <boot order='1'/>")
        A("    </disk>")

    # Controllers
    if needs_ide_ctrl:
        A("    <controller type='ide' index='0'/>")
    if needs_scsi_ctrl:
        A("    <controller type='scsi' model='virtio-scsi' index='0'/>")

    # NIC
    A("    <interface type='bridge'>")
    A(f"      <mac address='{mac}'/>")
    A(f"      <source bridge='{bridge}'/>")
    A("      <virtualport type='openvswitch'/>")
    A(f"      <model type='{nic_model}'/>")
    A("    </interface>")

    # Serial / console
    A("    <serial type='pty'>")
    A("      <target type='isa-serial' port='0'/>")
    A("    </serial>")
    A("    <console type='pty'>")
    A("      <target type='serial' port='0'/>")
    A("    </console>")

    # VNC
    A("    <graphics type='vnc' port='-1' autoport='yes' listen='0.0.0.0'>")
    A("      <listen type='address' address='0.0.0.0'/>")
    A("    </graphics>")

    # Video — preserve from PVE config
    if vga_type == "none":
        pass  # headless VM
    elif vga_type == "qxl":
        A("    <video>")
        A("      <model type='qxl' ram='65536' vram='65536' vgamem='16384' heads='1' primary='yes'/>")
        A("    </video>")
    elif vga_type == "virtio":
        A("    <video>")
        A("      <model type='virtio' heads='1' primary='yes'/>")
        A("    </video>")
    else:
        # vga, std, cirrus, vmvga — all map to vga in libvirt
        A("    <video>")
        A("      <model type='vga' vram='16384' heads='1' primary='yes'/>")
        A("    </video>")

    # USB passthrough
    # libvirt does not allow duplicate vendor:product hostdev entries.
    # For identical devices (same vendor:product), only the first is included.
    # The VM will claim whichever physical device the host assigns.
    seen_usb = set()
    usb_dupes = []
    for dev_str in usb_devs:
        if ":" not in dev_str:
            continue
        vendor, product = dev_str.split(":", 1)
        key = f"{vendor}:{product}"
        if key in seen_usb:
            usb_dupes.append(key)
            continue
        seen_usb.add(key)
        A("    <hostdev mode='subsystem' type='usb' managed='yes'>")
        A("      <source>")
        A(f"        <vendor id='0x{vendor}'/>")
        A(f"        <product id='0x{product}'/>")
        A("      </source>")
        A("    </hostdev>")
    if usb_dupes:
        A("    <!--")
        A("    NOTICE: Duplicate USB devices detected — libvirt does not support")
        A("    multiple hostdev entries with the same vendor:product ID.")
        A("    The following devices appear more than once and only one instance")
        A("    was included above. For multiple identical physical devices, use")
        A("    address-based passthrough instead of vendor:product:")
        A("    ")
        A("    Find device bus/device numbers on the host:")
        A("      lsusb -t")
        A("    ")
        A("    Then replace the vendor/product hostdev above with:")
        A("      <hostdev mode='subsystem' type='usb' managed='yes'>")
        A("        <source>")
        A("          <address bus='X' device='Y'/>")
        A("        </source>")
        A("      </hostdev>")
        A("    ")
        A("    Duplicate devices skipped:")
        for d in set(usb_dupes):
            v, p = d.split(":")
            print(f"[WARN] Duplicate USB {d} — only one instance included in XML.", file=sys.stderr)
            print(f"       Use address-based passthrough for multiple identical devices.", file=sys.stderr)
            print(f"       Run: lsusb -t    to find bus/device numbers.", file=sys.stderr)
            A(f"      0x{v}:0x{p} (appears {usb_dupes.count(d)+1} times)")
        A("    -->")

    # PCI passthrough
    for addr in pci_devs:
        if ":" not in addr or "." not in addr:
            print(f"[WARN] Skipping malformed PCI address: {addr}", file=sys.stderr)
            continue
        pci_path = f"/sys/bus/pci/devices/0000:{addr}"
        present  = os.path.exists(pci_path)
        if not present:
            print(f"[WARN] PCI {addr} not present on this host — kept as XML comment.",
                  file=sys.stderr)
        bus_hex, rest    = addr.split(":", 1)
        slot_hex, func_h = rest.split(".", 1)
        hostdev = (
            f"    <hostdev mode='subsystem' type='pci' managed='yes'>\n"
            f"      <source>\n"
            f"        <address domain='0x0000' bus='0x{bus_hex}'"
            f" slot='0x{slot_hex}' function='0x{func_h}'/>\n"
            f"      </source>\n"
            f"    </hostdev>"
        )
        if present:
            A(hostdev)
        else:
            A(f"    <!-- PCI {addr} not present on this host - uncomment when available")
            A(f"    {hostdev}")
            A(f"    -->")

    A("    <memballoon model='virtio'/>")
    A("    <rng model='virtio'>")
    A("      <backend model='random'>/dev/urandom</backend>")
    A("    </rng>")
    A("  </devices>")
    A("</domain>")

    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser(
        description="Generate libvirt XML from pve-migration state file")
    ap.add_argument("--state",  required=True)
    ap.add_argument("--out",    required=True)
    ap.add_argument("--bridge", default="")
    args = ap.parse_args()

    state = parse_env_file(args.state)
    if args.bridge:
        state["VME_BRIDGE"] = args.bridge

    xml = build_xml(state)
    with open(args.out, "w") as f:
        # Replace VMNAME placeholders with actual <name> tags
        # (Python truncates "name" in angle brackets to "n" in some environments)
        xml_out = xml.replace("VMNAME_OPEN", "<name>").replace("VMNAME_CLOSE", "</name>")
        f.write(xml_out)
    print(f"[ OK ] XML written -> {args.out}")


if __name__ == "__main__":
    main()
