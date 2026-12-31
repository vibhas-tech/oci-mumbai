# VIBHAS TECH — Step-by-Step Setup Guide (Hinglish)

Ye guide bilkul beginner-friendly hai. Isko follow karke aap bina MacBook open rakhe GitHub Actions se apna Oracle Cloud Always Free (`vibhas-whatsapp-server`) server Mumbai me auto-deploy kar sakte hain.

> **Important Rule:** Kabhi bhi apna `.pem` private key, SSH private key, WhatsApp code, ya real OCIDs chat me ya public files me paste/commit na karein.

---

## Step 1: Public GitHub Repository Kaise Banayein

1. GitHub par login karein → top-right `+` icon → **New repository** par click karein.
2. **Repository name** likhein: `vibhas-oci-auto-deploy`
3. Visibility **Public** select karein (kyunki Public repository par standard `ubuntu-latest` GitHub Actions bilkul FREE hoti hain!).
4. **"Add a README file"** aur **".gitignore"** ko **unchecked** rakhein (ye files humare project me already hain).
5. **Create repository** par click karein.

---

## Step 2: Project Safely Push Kaise Karein

Push karne se pehle check karein ki koi `.pem`, `.pub`, ya `.env` file folder me na ho (`git status` me sirf `src/`, `tests/`, `.github/`, `README.md`, `SETUP.md`, `SECURITY.md`, `requirements.txt`, `.gitignore` dikhne chahiye).

MacBook Terminal me project folder ke andar ye commands chalayein:

```bash
git status
git remote set-url origin https://github.com/<YOUR-GITHUB-USERNAME>/vibhas-oci-auto-deploy.git
git push -u origin main
```

*(Agar naya folder init kar rahe hain to pehle `git init`, `git branch -M main`, `git add .`, `git commit -m "Initial commit"`, phir `git remote add origin ...` aur `git push -u origin main` chalayein.)*

> **Note:** Push karte hi `DEPLOY_ENABLED=false` hone ki wajah se cron runs silently standby rahenge — koi accidental server launch nahi hoga.

---

## Step 3: Har Required Oracle OCID Kahan Se Milega

Oracle Cloud Console (`https://cloud.oracle.com`, region **India West (Mumbai) / ap-mumbai-1**) me login karein:

1. **`OCI_USER_OCID`**:
   - Top-right Profile icon → **My profile** (ya **User Settings**) → **OCID** ke saamne **Copy** par click karein (`ocid1.user.oc1..example`).
2. **`OCI_TENANCY_OCID`**:
   - Top-right Profile icon → **Tenancy: <aapka-naam>** → **OCID** ke saamne **Copy** par click karein (`ocid1.tenancy.oc1..example`).
3. **`OCI_COMPARTMENT_OCID`**:
   - Menu (`☰`) → **Identity & Security → Compartments**.
   - Jis compartment me `vibhas-vcn` aur server banana hai (agar root compartment use kar rahe hain to **(root)** compartment), uska **OCID Copy** karein. (Root compartment ke liye ye `OCI_TENANCY_OCID` ke barabar hota hai.)
4. **`OCI_SUBNET_OCID`**:
   - Menu (`☰`) → **Networking → Virtual Cloud Networks** → **`vibhas-vcn`** par click karein.
   - Subnets list me **`public subnet-vibhas-vcn`** par click karein → **OCID** ke saamne **Copy** par click karein (`ocid1.subnet.oc1.ap-mumbai-1.example`).

---

## Step 4: API Fingerprint (`OCI_FINGERPRINT`) Kahan Se Milega

1. Top-right Profile icon → **My profile** → left menu me **API keys** par click karein.
2. Agar key pehle se bani hai to uske right me **Fingerprint** column dikhega (`xx:xx:xx:...`) — ya `...` → **View configuration file** me `fingerprint=...` copy karein.
3. Nayi key banani ho to **Add API key → Generate API key pair → Download private key (.pem)** karein, phir **Add** click karke Fingerprint copy kar lein.

---

## Step 5: Multiline PEM Key (`OCI_PRIVATE_KEY`) GitHub Secrets Me Kaise Add Karein

1. Apne GitHub repo `vibhas-oci-auto-deploy` me jayein → **Settings → Secrets and variables → Actions**.
2. **Secrets** tab → **New repository secret** par click karein.
3. Name: `OCI_PRIVATE_KEY`
4. Apni downloaded `.pem` file ko MacBook TextEdit / `cat` se kholein aur **poora text** (`-----BEGIN PRIVATE KEY-----` se lekar `-----END PRIVATE KEY-----` tak, sabhi lines including newlines) **Secret** box me paste kar dein.
5. **Add secret** par click karein.

Isi tarah baaki 6 secrets bhi **Secrets** tab me add karein:
- `OCI_USER_OCID`
- `OCI_TENANCY_OCID`
- `OCI_COMPARTMENT_OCID`
- `OCI_FINGERPRINT`
- `OCI_SUBNET_OCID`
- `OCI_SSH_PUBLIC_KEY` (Step 6 dekhein)

---

## Step 6: SSH Public Key (`OCI_SSH_PUBLIC_KEY`) Kaise Add Karein

1. Agar aapke MacBook me pehle se SSH key nahi hai, to Terminal me banayein:
   ```bash
   ssh-keygen -t ed25519 -f ~/.ssh/vibhas_oci_ed25519
   cat ~/.ssh/vibhas_oci_ed25519.pub
   ```
2. Output ek single line hogi (`ssh-ed25519 AAAA...`). Sirf is `.pub` (PUBLIC) line ko copy karein.
3. GitHub **Secrets → New repository secret** me Name `OCI_SSH_PUBLIC_KEY` daalkar paste karein.
4. `~/.ssh/vibhas_oci_ed25519` (bina `.pub` wali PRIVATE key) sirf apne MacBook par safe rakhein — GitHub par **kabhi upload na karein**.

---

## Step 7: Repository Variables Kaise Configure Karein

1. GitHub repo me **Settings → Secrets and variables → Actions** → **Variables** tab (Secrets ke bagal me!) par click karein.
2. **New repository variable** se ye 7 variables add karein:

| Variable Name | Value (Shuruat Me) |
|---|---|
| `OCI_REGION` | `ap-mumbai-1` |
| `OCI_INSTANCE_NAME` | `vibhas-whatsapp-server` |
| `OCI_OCPUS` | `2` |
| `OCI_MEMORY_GB` | `12` |
| `OCI_BOOT_VOLUME_GB` | `50` |
| `FREE_TIER_CONFIRMED` | `false` |
| `DEPLOY_ENABLED` | `false` |

3. **Workflow permissions check:** Repo **Settings → Actions → General → Workflow permissions** me **"Read repository contents and packages permissions"** selected rakhein (humara YAML `contents: write` aur `actions: write` granularly handle karta hai) aur **"Allow GitHub Actions to create and approve pull requests"** ko **unchecked** rakhein.

---

## Step 8: Oracle Always Free Eligibility Kaise Verify Karein

Automation Oracle ki billing plan ya dusre regions ka quota check nahi kar sakti, isliye ye 3 cheezein manually verify karein:

1. **Billing → Subscriptions / Account:** Confirm karein aapka account **Free Tier** par hai (Paid/PAYG upgrade nahi hua hai).
2. **Compute → Instances (Sabhi Regions/Compartments):** Confirm karein aapke paas already `VM.Standard.A1.Flex` par total `4` OCPU / `24` GB RAM se kam use ho raha hai (kam se kam `2` OCPU aur `12` GB RAM free hona chahiye).
3. **Storage → Boot Volumes & Block Volumes:** Total non-terminated storage `150` GB ya usse kam hona chahiye (kyunki naya server `50` GB lega aur Always Free limit `200` GB hai).

Sab confirm hone ke baad hi GitHub **Variables** me `FREE_TIER_CONFIRMED` ko **`true`** karein!

---

## Step 9: Paid GitHub Actions Usage Kaise Prevent Karein

1. Public repository (`vibhas-oci-auto-deploy`) me standard `ubuntu-latest` GitHub-hosted runners par **unlimited free minutes** milte hain.
2. Extra safety ke liye apne GitHub account me **Profile → Settings → Billing and licensing → Spending limits** me **Actions** spending limit **`$0`** par set rakhein — isse kisi bhi haal me `₹0 / $0` se zyada charge nahi ho sakta.

---

## Step 10: Dry Run Kaise Perform Karein

1. GitHub repo → **Actions** tab → **VIBHAS OCI Auto Deploy** par click karein.
2. **Run workflow** dropdown kholein.
3. **`dry_run`** ko **`true`** (checked) chhodein aur **Run workflow** par click karein.
4. Logs me `[DRY-RUN] Verified ap-mumbai-1 ... No launch_instance call was made.` dikhna chahiye. Iska matlab saare secrets, networking (`vibhas-vcn` / `public subnet-vibhas-vcn`), aur Ubuntu 24.04 Minimal ARM64 image sahi verify ho chuke hain.

---

## Step 11: Real Deployment Kaise Enable Karein

1. Dry-run green hone ke baad, **Settings → Secrets and variables → Actions → Variables** me jayein.
2. `DEPLOY_ENABLED` ko edit karke **`true`** save karein (aur confirm karein `FREE_TIER_CONFIRMED` bhi `true` hai).
3. Ab har `5` minute me GitHub Actions khud Mumbai me `1` launch attempt karega — ya turant start karne ke liye **Actions → VIBHAS OCI Auto Deploy → Run workflow** me `dry_run` ko **`false`** (unchecked) karke chala sakte hain.

---

## Step 12: Retry Logs Kaise Check Karein

1. GitHub repo ke **Actions** tab par click karein.
2. Har run par click karke **Single OCI Provisioning Attempt** job kholein:
   - Agar capacity nahi mili hogi to green tick ke saath likha hoga: `Out of capacity for shape VM.Standard.A1.Flex. Will retry on next scheduled run.`
   - Koi failure notification email spam nahi aayega.
   - Agar auth/quota error aaya to workflow red fail hokar exact safe error category batayega.

---

## Step 13: Automation Manually Stop Kaise Karein

Kabhi bhi automation rokne ke liye:
1. **Settings → Secrets and variables → Actions → Variables** me `DEPLOY_ENABLED` ko **`false`** kar dein, **YA**
2. **Actions → VIBHAS OCI Auto Deploy → `...` (top-right) → Disable workflow** par click kar dein.

---

## Step 14: Server Successfully Create Hua Ya Nahi Kaise Confirm Karein

1. Jab capacity milegi, GitHub Actions me **Summary** dikhayega:
   - `Instance Name: vibhas-whatsapp-server`
   - `Status: RUNNING`
   - `Automatic Retries: Stopped (workflow disabled automatically after RUNNING)`
2. Uske baad **Oracle Cloud Console (`https://cloud.oracle.com`) → Compute → Instances (`ap-mumbai-1`)** kholein.
3. Wahan `vibhas-whatsapp-server` **RUNNING** state me aur uska **Public IPv4 address** dikhega (public logs me security ke liye IP print nahi hota).

---

## Step 15: MacBook Se Ubuntu Me SSH Kaise Karein

OCI Console me **Networking / Security List** me port `22` (apne IP ke liye) allowed confirm karein, phir MacBook Terminal me chalayein:

```bash
chmod 600 ~/.ssh/vibhas_oci_ed25519
ssh -i ~/.ssh/vibhas_oci_ed25519 ubuntu@<OCI-CONSOLE-PUBLIC-IP>
```

*(Ubuntu 24.04 Minimal ARM64 par default username `ubuntu` hota hai.)*

---

## Step 16: Success Ke Baad Deployment API Key Revoke Kaise Karein

Server `RUNNING` hone ke baad deployment API key ki zaroorat khatam ho jaati hai:

1. **Oracle Cloud Console → Profile icon → My profile → API keys** kholein.
2. Deployment wali API key ke `...` menu par click karke **Delete** kar dein.
3. (Optional) GitHub **Settings → Secrets and variables → Actions** se `OCI_PRIVATE_KEY` secret bhi delete kar sakte hain.
4. Aapka Ubuntu server chalta rahega aur koi naya access key active nahi rahega.
