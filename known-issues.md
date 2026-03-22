# Known Issues and Workarounds

Issues encountered during development and testing, with confirmed fixes.

---

## USB Passthrough

### VM won't start — USB device not found by bus/port

**Error:**
```
error: internal error: Did not find USB device 0bda:2832 bus:1 device:3
```

**Cause:** XML contains address-based USB passthrough (`bus='1' device='3'`) pinned
to a specific physical port that doesn't exist or has changed.

**Fix:** Replace address-based entry with vendor/product entry:
```bash
sudo virsh dumpxml --inactive <vmname> > ~/fix.xml
nano ~/fix.xml
```

Replace:
```xml
<hostdev mode='subsystem' type='usb' managed='yes'>
  <source>
    <address bus='1' device='3'/>
  </source>
  <address type='usb' bus='0' port='2'/>
</hostdev>
```

With:
```xml
<hostdev mode='subsystem' type='usb' managed='yes'>
  <source>
    <vendor id='0x0bda'/>
    <product id='0x2832'/>
  </source>
</hostdev>
```

```bash
sudo virsh define ~/fix.xml
sudo virsh start <vmname>
```

---

### Duplicate USB entries after Task 06

**Cause:** `virsh attach-device` fails silently on duplicate VID:PID devices but
still adds the first one. Combined with leftover address-based entries from Morpheus
provisioning, this produces 2x or 3x the expected entries.

**Fix:** Task 06 (revised) now uses direct XML manipulation exclusively — strips all
existing hostdev blocks with a single regex pass, then injects only clean vendor/product
blocks. If you hit this with an older version, edit the XML manually:

```bash
sudo virsh dumpxml --inactive <vmname> > ~/fix.xml
nano ~/fix.xml
# Delete ALL <hostdev> blocks
# Add back only the correct vendor/product entries
sudo virsh define ~/fix.xml
```

---

### VM migrated to different host, USB device not found

**Cause:** USB devices are physically attached to a specific VME host. When a VM
migrates (manually or via Morpheus), the USB devices don't move with it.

**Fix:** Physically move USB devices to the new VME host, then verify:
```bash
lsusb | grep <vendor_id>
sudo virsh start <vmname>
```

---

## Boot / Firmware

### VM boots to SeaBIOS screen instead of OS (UEFI VM)

**Cause:** Task 05 did not write the OVMF loader to the libvirt XML, or the
`<os>` block is missing the `<loader>` and `<nvram>` elements.

**Verify:**
```bash
sudo virsh dumpxml <vmname> | grep -A10 '<os>'
```

Should contain:
```xml
<loader readonly='yes' type='pflash'>/usr/share/OVMF/OVMF_CODE_4M.fd</loader>
<nvram>/var/lib/libvirt/qemu/nvram/<vmname>_VARS.fd</nvram>
```

**Fix:** Find OVMF path on VME host and patch XML:
```bash
find /usr/share -name 'OVMF*.fd' 2>/dev/null
sudo virsh dumpxml --inactive <vmname> > ~/fix.xml
nano ~/fix.xml
# Add loader and nvram lines inside <os> block after <type> line
sudo virsh define ~/fix.xml
sudo virsh start <vmname>
```

---

### Boot fails — no bootable device

**Error:** VM reaches firmware but shows "No bootable device" or "Boot failed"

**Cause:** Either the boot disk is not `vda`, or the `<os>` boot elements
conflict with per-device `<boot order='1'/>` elements.

**Verify:**
```bash
sudo virsh dumpxml <vmname> | grep -E 'boot|source file'
```

**Fix — ensure boot disk is vda:**
```bash
sudo virsh dumpxml --inactive <vmname> > ~/fix.xml
nano ~/fix.xml
# Boot disk (the large *-boot.qcow2) must be target dev='vda'
# Remove any <boot order='1'/> from inside disk blocks if <os> has <boot dev='hd'/>
sudo virsh define ~/fix.xml
```

---

### per-device boot elements conflict error

**Error:**
```
error: unsupported configuration: per-device boot elements cannot be used
together with os/boot elements
```

**Cause:** XML has both `<boot dev='hd'/>` inside `<os>` AND
`<boot order='1'/>` inside a `<disk>` block.

**Fix:** Remove `<boot order='1'/>` from all disk blocks. Let the `<os>` block
control boot order via `<boot dev='hd'/>`.

---

## Disk / Storage

### Morpheus placeholder disk still present after Task 05

**Symptom:** VM boots to iPXE/network boot screen or shows wrong OS.

**Verify:**
```bash
sudo virsh dumpxml <vmname> | grep 'source file'
```

Any path containing `kvm_` or `hvm_` is a Morpheus placeholder.

**Fix:**
```bash
sudo virsh dumpxml --inactive <vmname> > ~/fix.xml
nano ~/fix.xml
# Delete the entire <disk> block containing the kvm_* or hvm_* path
# Ensure *-boot.qcow2 is present as vda
sudo virsh define ~/fix.xml
sudo virsh start <vmname>
```

---

### Disk on wrong VME host after VM migration

**Symptom:**
```
error: Path '/var/morpheus/kvm/local/vmname/vmname-boot.qcow2' is not accessible
```

**Cause:** VM was moved between VME hosts but disk files stayed on the original host.

**Fix:** Find the disk files and either move them to shared storage or update the XML:
```bash
# Find files on original host
find /var/morpheus -name '<vmname>*.qcow2' 2>/dev/null
find /mnt -name '<vmname>*.qcow2' 2>/dev/null

# Copy to NFS share accessible by new host, then update XML source path
sudo virsh dumpxml --inactive <vmname> > ~/fix.xml
nano ~/fix.xml  # update source file= path
sudo virsh define ~/fix.xml
```

---

## Morpheus / Networking

### Morpheus migration error — networkServer null

**Error:**
```
Error attempting to move server <vmname>: Cannot get property 'networkServer' on null object
```

**Cause:** The target VME host does not have the same OVS bridge/VLAN registered
in Morpheus that the VM is bound to.

**Verify both hosts have matching bridges:**
```bash
# On source host
sudo ovs-vsctl list-br

# On target host
sudo ovs-vsctl list-br
```

**Fix:** Ensure the VLAN bridge exists on the target host and is registered in the
Morpheus cloud configuration for that host. If the bridge is missing, create it:
```bash
sudo ovs-vsctl add-br vlan<N>
sudo ovs-vsctl add-port vmtrunk vlan<N> tag=<N>
```

---

### Task 01 network match shows NO_MATCH for known VLAN

**Cause:** Morpheus networks don't have `vlanId` set, or the VLAN tag in Proxmox
doesn't match what's configured in Morpheus.

**Fix:** Set `morpheus_network_id` input manually when running Task 02.
Use the network ID shown in the Task 01 network table output,
or set to `manual` to assign the network directly in Morpheus after provisioning.

---

## Transfer

### Transfer timeout for large disks

Default timeout is 4 hours. For disks larger than ~500GB this may not be enough
depending on network speed.

**Fix:** Increase timeout in Task 03 by editing `task03_export_transfer.py`:
```python
timeout=14400  # change to higher value in seconds
```

Or use `pv` to estimate transfer time from Task 02 output and plan accordingly.

---

### Transfer fails — sshpass not found on Proxmox

Task 02 attempts auto-install. If it fails:
```bash
# On Proxmox host
apt-get install -y sshpass

# Or download directly
curl -L \
  "http://archive.ubuntu.com/ubuntu/pool/universe/s/sshpass/sshpass_1.09-1_amd64.deb" \
  -o /tmp/sshpass.deb
dpkg -i /tmp/sshpass.deb
```
