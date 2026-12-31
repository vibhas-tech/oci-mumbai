# VIBHAS TECH — OCI Mumbai Always Free Auto-Deploy (`vibhas-oci-auto-deploy`)

GitHub Actions checks Oracle Cloud Mumbai for an Always Free `VM.Standard.A1.Flex` server without requiring your laptop. GitHub can delay or skip cron events. Check the deployment job logs for actual check times.

> [!NOTE]
> **Safe by Default:** Scheduled runs stay in standby (`DEPLOY_ENABLED=false`) until you configure GitHub Secrets, confirm Free Tier eligibility (`FREE_TIER_CONFIRMED=true`), and explicitly set `DEPLOY_ENABLED=true`. Never upload your WhatsApp application or private keys to this public repository.

## Architecture & Guarantees

- **Retry timing** — Each enabled scheduled job runs up to 12 guarded checks at five-minute intervals. The workflow serializes jobs. Each check reads the state again and submits at most one launch. A pending launch blocks duplicate submissions. A running VM ends the window. Cancel the current run as well as disabling the workflow to stop immediately.
- **Verify timing** — Run the workflow with dry-run checked and verify_interval checked. Compare the three UTC timestamps in the job log. This tests the timer without creating a VM.
- **Automatic continuation** — To start, check for active runs, enable retry_window, leave next_check empty, and keep dry-run and reset_state off. Both activation flags must be true. The first manual window checks twice. While Oracle is pending, provisioning or out of capacity, GitHub queues a successor on the default branch with the next due time. Subsequent windows run up to 12 checks. The regular schedule remains a fallback. Queue delays and GitHub outages can create gaps.
- **Pending request** — Check the log for age, progress, active A1 states and error count. A pending operation does not confirm capacity. The workflow checks again without resubmitting an unresolved launch. Fatal errors stop the chain. To pause, set DEPLOY_ENABLED to false and cancel any active or queued runs.
- **Exact Always Free OCI Target:**
  - Region: `ap-mumbai-1` (Mumbai AD-1, home region verified)
  - Instance: `vibhas-whatsapp-server` (`VM.Standard.A1.Flex`, `2` OCPU, `12` GB RAM, On-demand, Oracle default fault domain, burstable disabled)
  - OS & Boot: Latest official `Canonical Ubuntu 24.04 Minimal ARM64`, `50` GB boot volume (default performance)
  - Networking: Existing VCN `vibhas-vcn` and `public subnet-vibhas-vcn` (Public IPv4 enabled, Private IPv4 automatic, IPv6 disabled, SSH public key only)
- **Strict Free-Tier & Duplicate Guards:**
  - Refuses non-`ap-mumbai-1`, CPU/RAM/storage upgrades, or existing non-`TERMINATED` `vibhas-whatsapp-server` / `VM.Standard.A1.Flex` instances.
  - Checks pending OCI Compute launch work requests and `<= 200` GB total boot/block storage.
  - Uses OCI `opc_retry_token` idempotency and persists deployment state on the `oci-state` branch without storing OCIDs, public IPs, or credentials.
- **Automatic Stop After `RUNNING`:**
  - Once accepted, monitors the instance across runs until `lifecycle_state == RUNNING`.
  - Automatically triggers a separate minimal-permission job (`actions: write`) to disable `oci-deploy.yml` via the GitHub REST API while keeping the persistent lock active.
  - Never recreates externally terminated instances automatically.

## Project Structure

- [.github/workflows/oci-deploy.yml](.github/workflows/oci-deploy.yml) — Scheduled (`3,8,13,18,23,28,33,38,43,48,53,58 * * * *`) & manual deployment workflow + minimal-permission disable job
- [.github/workflows/tests.yml](.github/workflows/tests.yml) — Manual CI runner for mocked unit & security tests
- [src/config.py](src/config.py) — Secret/variable validation, strict Always Free bounds, in-memory OCI config (`key_content`), log sanitization
- [src/guards.py](src/guards.py) — Default-branch trust checks, activation gates, instance/work-request/storage/rate-limit guards
- [src/oci_client.py](src/oci_client.py) — Read-only Mumbai resource discovery, `LaunchInstanceDetails` builder, OCI error classification
- [src/deployment_state.py](src/deployment_state.py) — Atomic state store & `oci-state` git branch sync (`GIT_ASKPASS`)
- [src/deploy.py](src/deploy.py) — Single-attempt orchestrator, reconciliation, monitoring until `RUNNING`, job summary
- [SETUP.md](SETUP.md) — Complete beginner-friendly step-by-step setup guide **in Hinglish**
- [SECURITY.md](SECURITY.md) — Public-repository threat model, least-privilege OCI IAM policy, and credential hygiene

## Optional Secure Email Notifications

1. **Built-in GitHub Notifications (Recommended):** GitHub automatically emails your verified GitHub account email on workflow status changes (**Settings → Notifications → Actions**). Because job logs and summaries redact OCIDs, public IPs, and credentials, no sensitive data is exposed.
2. **After `RUNNING`:** View the GitHub Actions Job Summary for confirmation (`vibhas-whatsapp-server`, `ap-mumbai-1`, `2 OCPU / 12 GB RAM`, `RUNNING`), then check your server IP privately inside the Oracle Cloud Console.

## Offline Mocked Tests

```bash
python3 -m unittest discover -s tests -v
```
