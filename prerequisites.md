# Prerequisites

Full prerequisites for all three systems involved in migration.

---

## Morpheus Appliance (vme-manager)

All task scripts run on the Morpheus appliance. These only need to be installed once.

### Python pip3

```bash
curl https://bootstrap.pypa.io/get-pip.py -o /tmp/get-pip.py
sudo python3 /tmp/get-pip.py --break-system-packages
sudo pip3 install virtualenv --break-system-packages
```

### sshpass

Required for the appliance to SSH to Proxmox and VME hosts with password auth.

**Method 1 — Ubuntu/Debian .deb (preferred, fastest):**
```bash
curl -L \
  "http://archive.ubuntu.com/ubuntu/pool/universe/s/sshpass/sshpass_1.09-1_amd64.deb" \
  -o /tmp/sshpass.deb
sudo dpkg -i /tmp/sshpass.deb
which sshpass  # verify
```

**Method 2 — Build from source (fallback, non-amd64 or no Ubuntu repo access):**
```bash
curl -L --insecure \
  "https://sourceforge.net/projects/sshpass/files/sshpass/1.09/sshpass-1.09.tar.gz" \
  -o /tmp/sshpass.tar.gz
cd /tmp && tar xzf sshpass.tar.gz && cd sshpass-1.09
./configure && make && sudo make install
which sshpass  # verify
```

### State directory

```bash
sudo mkdir -p /var/morpheus/migration_state
sudo chown morpheus-local:morpheus-local /var/morpheus/migration_state
```

---

## Proxmox Host

Task 02 (Pre-flight) auto-installs these if missing. Manual install if preferred:

### sshpass

```bash
apt-get install -y sshpass
```

### pv (pipe viewer — transfer progress)

```bash
apt-get install -y pv
```

If apt is unavailable, Task 02 will proceed without `pv` and transfer will run
silently without progress indication.

---

## VME Host

### sshpass (if VME user is non-root)

```bash
# Method 1
curl -L \
  "http://archive.ubuntu.com/ubuntu/pool/universe/s/sshpass/sshpass_1.09-1_amd64.deb" \
  -o /tmp/sshpass.deb
sudo dpkg -i /tmp/sshpass.deb

# Method 2
curl -L --insecure \
  "https://sourceforge.net/projects/sshpass/files/sshpass/1.09/sshpass-1.09.tar.gz" \
  -o /tmp/sshpass.tar.gz
cd /tmp && tar xzf sshpass.tar.gz && cd sshpass-1.09
./configure && make && sudo make install
```

### OVMF (UEFI VMs only)

Required if migrating any VM that uses UEFI/OVMF firmware. Task 02 will detect
and attempt to install automatically.

```bash
sudo apt-get install -y ovmf

# Verify one of these exists:
ls /usr/share/OVMF/OVMF_CODE_4M.fd   # preferred
ls /usr/share/OVMF/OVMF_CODE.fd
ls /usr/share/ovmf/OVMF.fd
ls /usr/share/qemu/OVMF.fd
```

### IOMMU and VFIO (PCI passthrough only)

Only required if migrating VMs with PCI passthrough devices (GPUs, HBAs, etc).

**Step 1 — Enable IOMMU in GRUB:**
```bash
sudo nano /etc/default/grub

# Intel CPU - change GRUB_CMDLINE_LINUX to:
GRUB_CMDLINE_LINUX="intel_iommu=on iommu=pt"

# AMD CPU - change GRUB_CMDLINE_LINUX to:
GRUB_CMDLINE_LINUX="amd_iommu=on iommu=pt"

sudo update-grub
sudo reboot
```

**Step 2 — Verify IOMMU is active after reboot:**
```bash
find /sys/kernel/iommu_groups -maxdepth 1 -mindepth 1 -type d | wc -l
# Should return > 0
```

**Step 3 — Load vfio-pci on boot:**
```bash
echo "vfio-pci" | sudo tee /etc/modules-load.d/vfio-pci.conf
sudo modprobe vfio-pci
lsmod | grep vfio_pci  # verify
```

---

## Version Compatibility

Tested with:
- Proxmox VE 8.x
- HPE VM Essentials 8.0.13
- Morpheus 8.x
- Ubuntu 22.04 / 24.04 on VME hosts
- Python 3.10+

Earlier versions may work but have not been validated.
