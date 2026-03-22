# Morpheus Setup Guide

Step-by-step instructions for configuring Morpheus Data to run the migration workflow.

---

## 1. Create Credentials

Credentials are stored in Morpheus Trust store and fetched by tasks at runtime.
Passwords never appear in task inputs, logs, or process lists.

Navigate to: **Infrastructure > Trust > Credentials > Add Credential**

### Proxmox Credential

| Field | Value |
|-------|-------|
| Name | proxmox-migration-creds (or any name) |
| Type | Username / Password |
| Username | `root` |
| Password | Proxmox root password |

### VME Host Credential

| Field | Value |
|-------|-------|
| Name | vme-host-creds (or any name) |
| Type | Username / Password |
| Username | SSH username on VME host (e.g. `myuser`) |
| Password | SSH password for that user |

> After saving each credential, note the **numeric ID** from the URL bar.
> Example: `.../credentials/42` → ID is `42`
> You will enter these IDs as task inputs, not the passwords themselves.

---

## 2. Create Tasks

Navigate to: **Provisioning > Automation > Tasks > Add Task**

### Settings for all tasks

| Field | Value |
|-------|-------|
| Type | Python Script |
| Result Type | Key/Value Pairs |
| Execute Target | Local |
| Retryable | No |

### Task list

Create one task per script file. Paste the full script content into the Script field.

| Task Name | Script File |
|-----------|-------------|
| Proxmox to VME - Task 1 of 7 - VM Discovery | `tasks/task01_discovery.py` |
| Proxmox to VME - Task 2 of 7 - Pre-flight Check | `tasks/task02_preflight.py` |
| Proxmox to VME - Task 3 of 7 - Export and Transfer | `tasks/task03_export_transfer.py` |
| Proxmox to VME - Task 5 of 7 - Post-Provision Fixup | `tasks/task05_postprovision.py` |
| Proxmox to VME - Task 6 of 7 - Device Passthrough | `tasks/task06_passthrough.py` |
| Proxmox to VME - Task 7 of 7 - Validate | `tasks/task07_validate.py` |

---

## 3. Create Workflow

Navigate to: **Provisioning > Automation > Workflows > Add Workflow**

| Field | Value |
|-------|-------|
| Name | Proxmox to VME Migration |
| Type | Operational Workflow |

Add tasks in this order:
1. Task 1 of 7 - VM Discovery
2. Task 2 of 7 - Pre-flight Check
3. Task 3 of 7 - Export and Transfer
4. Task 5 of 7 - Post-Provision Fixup
5. Task 6 of 7 - Device Passthrough
6. Task 7 of 7 - Validate

> Task 4 (Provision) is a manual step performed between Task 3 and Task 5.
> Run the workflow through Task 3, perform the manual provision, then run
> Tasks 5-7 as a separate execution or individually.

---

## 4. Run the Workflow

### Option A — Run Tasks 1-3 first, then 5-7 after manual provision

Navigate to any server or instance in Morpheus, then:

**Actions > Run Workflow > Proxmox to VME Migration**

Set Custom Options:

```
proxmox_host             10.0.0.10
proxmox_user             root@pam
proxmox_credential_id    <ID from step 1>
proxmox_node             pve-node1
vm_id                    100
vme_host                 10.0.0.11
vme_credential_id        <ID from step 1>
vme_storage_path         /var/morpheus/kvm/local
morpheus_network_id      manual
```

Run Tasks 1, 2, 3. After Task 3 completes, perform the manual provision (Task 4).
Then run Tasks 5, 6, 7 with only `vm_id` needed.

### Option B — Run tasks individually

Tasks can be run individually via **Actions > Run Task** on any server.
This gives more control and allows reviewing output between steps.

---

## 5. Monitoring Task Output

Task output is visible in:
- **Activity** tab on the server/instance
- **Operations > Activity** (appliance-wide)
- **Provisioning > Jobs** (if run as a job)

Transfer progress (Task 3) appears as live log output showing throughput via `pv`.

---

## 6. Cypher Alternative (Optional)

As an alternative to credentials, Morpheus Cypher can store individual secret values:

Navigate to: **Tools > Cypher > Add**

```
Key:   secret/proxmox_pass
Value: <proxmox password>
TTL:   0 (no expiry)
```

Reference in tasks:
```python
PROXMOX_PASS = morpheus['cypher'].get('secret/proxmox_pass', '')
```

The credential approach (used in these tasks) is preferred as it stores
username and password together and is managed through the Trust store UI.
