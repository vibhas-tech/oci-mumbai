# OCI Mumbai A1 Flex — GitHub Actions Provisioning Automation

Automated, cloud-only Oracle Cloud Infrastructure (OCI) `VM.Standard.A1.Flex` provisioning for `ap-mumbai-1` (Mumbai) running on standard GitHub Actions `ubuntu-latest` runners—no MacBook required.

> [!IMPORTANT]
> **Keep this GitHub repository PRIVATE.** Never commit `.pem` keys, `.pub` keys, OCIDs, fingerprints, or state files. All credentials are stored strictly in GitHub Actions Secrets.

---

## Target Oracle Cloud Configuration

| Setting | Value |
|---|---|
| Region | `ap-mumbai-1` (verified as OCI home region) |
| Shape | `VM.Standard.A1.Flex` |
| OCPU / RAM | `2` OCPU / `12` GB RAM |
| OS Image | Latest `Canonical-Ubuntu-24.04-Minimal-aarch64-*` platform image |
| Boot Volume | `50` GB (verified `used + 50 <= 200` GB Always Free limit) |
| VCN | `vibhas-vcn` |
| Subnet | `public subnet-vibhas-vcn` (verified public IPv4 allowed & matches `OCI_SUBNET_OCID`) |
| Public IPv4 | Enabled (`assign_public_ip=True`) |
| Instance Name | `vibhas-whatsapp-server` |
| Fault Domain | Automatic (`fault_domain=None`) |

---

## Safety & Architecture Highlights

1. **Dry-run by default:** `OCI Mumbai A1 Provisioning` defaults to `dry_run: true`. Real provisioning requires explicitly setting `dry_run: false` **and** typing `CREATE` in `confirm_launch`.
2. **24-hour window split into `<6h` jobs:**
   - `init` job validates secrets, lock state, and OCI inventory (~1 min).
   - Up to 5 sequential jobs (`chunk_1` .. `chunk_5`), each bounded to `17280` seconds (4h 48m) with a `315`-minute runner timeout (strictly under GitHub's 6-hour limit).
   - Hard global 24-hour cap (`86400` seconds) from workflow start.
3. **120-second retries ONLY on confirmed Out of Capacity:**
   - Retries every `120` seconds inside Python **only** when OCI returns HTTP `500` matching `Out of (host )?capacity`.
   - Stops immediately and safely on authentication (`401`/`403`), quota/rate-limit (`429`/`LimitExceeded`), billing/account (`402`), or any unexpected error.
   - Never upgrades the Oracle account and never creates paid fallback shapes or extra volumes.
4. **Immediate stop & persistent duplicate prevention:**
   - **Concurrency lock:** GitHub `concurrency` group (`oci-mumbai-a1-provision`, `cancel-in-progress: false`) prevents overlapping workflow runs.
   - **Live OCI check before every attempt:** Aborts if any non-`TERMINATED` instance named `vibhas-whatsapp-server` or using `VM.Standard.A1.Flex` exists in Mumbai root, or if storage exceeds `200` GB.
   - **Idempotent OCI retry tokens & persistent state branch:** Before each `launch_instance` call, a unique `opc_retry_token` (UUID) is written to `launch-record.json`. On confirmed Out of Capacity, the lock is cleared. On success or any uncertain/non-capacity interruption, `launch-record.json` is committed and pushed to an isolated orphan branch (`oci-state`), blocking future workflow runs from creating duplicate VMs.

---

## Setup Guide (Step-by-Step)

### 1. Create a Private GitHub Repository

1. Create a **Private** repository on GitHub (for example, `oci-mumbai-a1-provision`).
2. Push this project to the `main` branch.
3. Verify `.gitignore` is intact and no `.pem`, `.pub`, or credential files are tracked.

### 2. Enable Workflow Write Permissions (for `oci-state` Lock Branch)

In your GitHub repository:
1. Go to **Settings → Actions → General**.
2. Under **Workflow permissions**, ensure workflows are allowed to use `permissions: contents: write` (or select **Read and write permissions**).
3. Click **Save**.

### 3. Add GitHub Actions Secrets

Go to **Settings → Secrets and variables → Actions → New repository secret** and add all 6 required secrets:

| Secret Name | Where to Get It / Format |
|---|---|
| `OCI_USER_OCID` | From OCI Console → **My Profile → Tokens and keys → API keys → View configuration file** (`user=ocid1.user.oc1..example...`) |
| `OCI_TENANCY_OCID` | Same OCI config preview (`tenancy=ocid1.tenancy.oc1..example...`) |
| `OCI_FINGERPRINT` | Same OCI config preview (`fingerprint=aa:bb:cc:dd:...`) |
| `OCI_PRIVATE_KEY` | Full contents of your OCI API signing `.pem` private key file (including `-----BEGIN PRIVATE KEY-----` and `-----END PRIVATE KEY-----`) |
| `OCI_SUBNET_OCID` | OCI Console → **Networking → Virtual Cloud Networks → `vibhas-vcn` → `public subnet-vibhas-vcn`** → Copy **OCID** (`ocid1.subnet.oc1.ap-mumbai-1.example...`) |
| `SSH_PUBLIC_KEY` | Contents of your SSH **public** `.pub` file (`ssh-ed25519 AAAA...` or `ssh-rsa AAAA...`). Keep its matching private key safely on your device for SSH login later! |

> [!WARNING]
> Never paste your SSH **private** key into `SSH_PUBLIC_KEY`. Only paste the `.pub` public key.

---

## Usage: Start, Dry-Run, and Stop Controls

### 1. Run a Dry-Run First (Recommended)

1. Open the **Actions** tab in your private GitHub repository.
2. Select **OCI Mumbai A1 Provisioning**.
3. Click **Run workflow**.
4. Leave **`dry_run`** checked (`true`) and **`confirm_launch`** empty.
5. Click **Run workflow**.

The `init` job will validate all 6 secrets, confirm `ap-mumbai-1` is your home region, verify `vibhas-vcn`, `public subnet-vibhas-vcn`, `OCI_SUBNET_OCID`, Ubuntu 24.04 Minimal ARM64 availability, storage allowance, and absence of existing A1 instances—**without** calling `launch_instance`.

### 2. Start Real Provisioning (Up to 24 Hours)

1. Open **Actions → OCI Mumbai A1 Provisioning → Run workflow**.
2. Set **`dry_run`** to **`false`** (unchecked).
3. Type **`CREATE`** (exact uppercase) in **`confirm_launch`**.
4. Click **Run workflow**.

Once capacity becomes available in Mumbai:
- The active chunk immediately stops retrying, records `status: "provisioned"` on the `oci-state` branch, and skips all remaining chunks.
- Log into OCI Console → **Compute → Instances** to confirm your `vibhas-whatsapp-server` public IP and connect via SSH (`ubuntu@<public-ip>`).

### 3. Manual Stop Control

To stop an active or queued provisioning run at any time:
1. Open **Actions → Stop OCI Provisioning → Run workflow**.
2. Optionally enter a reason and click **Run workflow**.
3. The stop workflow cancels all `in_progress`, `queued`, and `waiting` runs of `OCI Mumbai A1 Provisioning` and reports the current `oci-state` lock status.

---

## Clearing an Uncertain Lock (Only After Manual OCI Verification)

If a run stops due to a network timeout or unexpected error during `launch_instance`, `launch-record.json` is saved on the `oci-state` branch with `status: "uncertain"` to prevent duplicate VMs.

Before clearing this lock:
1. Check **OCI Console → Compute → Instances** (in `ap-mumbai-1` root compartment) and **Work Requests** to verify no `vibhas-whatsapp-server` or `VM.Standard.A1.Flex` instance was created or is provisioning.
2. Only if you confirm **no instance exists**, delete the `oci-state` branch in GitHub (**Branches → `oci-state` → Delete**).

---

## How to Prevent Paid GitHub Actions Usage ($0 Guarantee)

GitHub Free accounts include **2,000 free GitHub Actions minutes per month** for private repositories.

1. **Set your Actions Spending Limit to \$0:**
   - Go to **GitHub Profile → Settings → Billing and licensing → Spending limits (or Budgets and alerts)**.
   - Set **Actions** spending limit to **`$0`** (do not increase it).
   - With a `$0` spending limit, GitHub automatically stops workflows if your monthly free minutes run out instead of billing you.
2. **Use `ubuntu-latest` only (1x multiplier):**
   - Linux runners (`ubuntu-latest`) consume `1` minute per wall-clock minute (unlike macOS at `10x` or Windows at `2x`).
   - One full 24-hour workflow uses at most `~1,440` minutes (~72% of the 2,000-minute monthly free quota).
3. **No background cron schedules:**
   - Workflows run **only** on manual `workflow_dispatch`, so minutes are never consumed automatically.
   - Avoid starting a second full 24-hour run in the same billing month unless you have enough remaining free minutes.

---

## Local & CI Testing (Mocked OCI — No Real Resources)

All tests use `unittest.mock` / offline mocks and **never** connect to real OCI APIs or launch resources.

Run locally:

```bash
python3 -m unittest discover -s tests -v
```

Or run in GitHub Actions via **Actions → Run Mocked Tests → Run workflow**.
