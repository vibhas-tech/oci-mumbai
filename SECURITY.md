# Security Policy & Architecture (`vibhas-oci-auto-deploy`)

Because `vibhas-oci-auto-deploy` is a **public** GitHub repository, every layer is designed to keep credentials, OCIDs, private keys, and server IP addresses completely out of Git history, workflow files, public logs, caches, and persistent state.

## 1. Credential & Key Protection

- **GitHub Actions Secrets only:** `OCI_USER_OCID`, `OCI_TENANCY_OCID`, `OCI_COMPARTMENT_OCID`, `OCI_FINGERPRINT`, `OCI_PRIVATE_KEY`, `OCI_SUBNET_OCID`, and `OCI_SSH_PUBLIC_KEY` are read solely from environment variables at runtime.
- **In-memory OCI SDK authentication:** [src/config.py](src/config.py) uses OCI's `key_content` configuration parameter (`build_in_memory_oci_config`) and validates SSH public keys in memory—no `.pem` or `.pub` files are written to disk.
- **Zero credentials in artifacts, caches, or state:** No GitHub Actions artifacts or pip caches are uploaded, and `actions/checkout` runs with `persist-credentials: false`.
- **Log & summary redaction:** `sanitize_text()` scrubs secret values, `ocid1.*` identifiers, colon-hex fingerprints, and IPv4 addresses before writing any error message or Job Summary.
- **Strict `.gitignore`:** Blocks `.pem`, `.key`, `.pub`, `id_rsa*`, `id_ed25519*`, `.oci/`, `oci_config*`, `.env*`, and local state files.

## 2. GitHub Actions Hardening

- **No untrusted pull-request execution:** Workflows trigger only on `schedule` and `workflow_dispatch` (never `pull_request` or `pull_request_target`) and verify execution on the repository default branch (`main`).
- **SHA-pinned external actions:** All `uses:` references in `.github/workflows/*.yml` are pinned to immutable 40-character commit SHAs.
- **Minimum `GITHUB_TOKEN` permissions:**
  - Top-level workflow `permissions: {}` denies all scopes by default.
  - `deploy` job requests only `contents: write` (for `oci-state` lock synchronization).
  - `disable_workflow` job requests only `actions: write` and receives zero OCI secrets.

## 3. Least-Privilege OCI IAM Policy

Create a dedicated OCI IAM group (e.g., `github-auto-deploy-group`) containing only your automation user, and attach a compartment-scoped policy instead of full Administrator rights:

```text
Allow group github-auto-deploy-group to manage instance-family in compartment <your-compartment>
Allow group github-auto-deploy-group to use virtual-network-family in compartment <your-compartment>
Allow group github-auto-deploy-group to manage volume-family in compartment <your-compartment>
Allow group github-auto-deploy-group to read work-requests in compartment <your-compartment>
Allow group github-auto-deploy-group to read app-catalog-listing in tenancy
Allow group github-auto-deploy-group to inspect compartments in tenancy
```

After the VM reaches `RUNNING`, revoke the deployment API key in OCI Console (**My Profile → API keys → Delete**) so the automation user can no longer authenticate even if secrets remained in GitHub.

## 4. Billing & Free-Tier Checks That Cannot Be Automated

OCI's public compute/list APIs do not expose whether your tenancy is still on **Always Free / Free Tier** vs **Pay-As-You-Go (PAYG)** or your total cross-region/cross-compartment Always Free utilization. Therefore, you must manually verify in OCI Console before setting `FREE_TIER_CONFIRMED=true`:

1. Account is **Free Tier / Always Free** (never upgraded to PAYG unless intended).
2. Combined `VM.Standard.A1.Flex` usage across **all compartments and regions** leaves at least `2` OCPUs and `12` GB RAM free (Always Free cap: `4` OCPUs / `24` GB RAM total).
3. Combined boot/block volume storage across **all compartments** leaves at least `50` GB free (Always Free cap: `200` GB total).

## 5. Never Upload Application Code Here

Do **not** commit your WhatsApp bot/CRM source code, `.env` files, database backups, or session credentials to `vibhas-oci-auto-deploy`. Deploy your application separately via SSH after the Ubuntu VM is running.
