# Basement PC — Phase 0 Bring-Up Checklist

Run on the Basement PC (RTX 4080 Super, native Windows, **not WSL**).
Order matters. After each step, mark it done. When all boxes are checked,
run the acceptance test from this MacBook.

## Phase A — Power & identity
- [ ] Power settings → Sleep/Hibernate = **Never** (this box should not suspend mid-run)
- [ ] Tailscale install → the Win32 tailscale service (Automatic) starts at boot and the VPN comes up with it — no login required; there is no "Run as a system service" checkbox (the tray's **Run unattended** is headless mode, a different thing) → sign in → confirm `100.x.y.z` shows up
- [ ] Record the Tailscale IP from this box: run `tailscale ip` in PowerShell

## Phase B — Remote access (OpenSSH)
- [ ] Enable OpenSSH Client + Server capability:
  `Add-WindowsCapability -Online -Name OpenSSH.Server~~~~0.0.1.0`
- [ ] Start and auto-start the service:
  `Start-Service sshd; Set-Service -Name sshd -StartupType Automatic`
- [ ] Create SSH key auth:
  - Generate or copy key to `C:\ProgramData\ssh\administrators_authorized_keys`
  - `icacls C:\ProgramData\ssh\administrators_authorized_keys /grant "<user>:(R)"`
  - `icacls C:\ProgramData\ssh /inheritance:r`
  - `icacls C:\ProgramData\ssh /grant "<user>:(OI)(CI)(RX)"`
- [ ] Verify key auth works over Tailscale from this MacBook (accept it in the SSH dialog once, then close it)

## Phase C — Toolchain (native Windows, CUDA 12.8+, VS 2022)
- [ ] Install Visual Studio 2022 Build Tools (not full VS) with workload: **Desktop development with C++**
- [ ] Install CUDA Toolkit 12.8+ (Custom install → uncheck display driver → no game-driver churn)
- [ ] Install CMake + Ninja (winget: `Microsoft.CMake`, `Ninja-build`)
- [ ] Open a **new** PowerShell and verify: `nvcc --version` (should be 12.8+), `cmake --version`, `ninja --version`

## Phase D — Acceptance test (from this MacBook, over Tailscale)
```
ssh <user>@<tailscale-ip> "nvidia-smi -L; nvcc --version"
```
- [ ] `nvidia-smi -L` lists the **RTX 4080 Super**
- [ ] `nvcc --version` shows CUDA 12.8+
- [ ] No `WSL` mentioned; no Linux driver involved
- [ ] Save the Phase 0 acceptance output (including nvidia-smi) into
      `bench/phase0_acceptance.txt` on this MacBook

## Phase E — Verify from this machine, then Phase 2/3
- [ ] From this MacBook: `ssh` works without a password
- [ ] From this MacBook: `nvcc` compiles a minimal `.cu` end-to-end
- [ ] From this MacBook: `ncu` (in an elevated PowerShell) produces one profile — the GPU benchmark harness is ready

## Do NOT
- Do NOT create a Linux/WSL environment. Ever.
- Do NOT install a driver alongside the existing display driver.
- Do NOT run GPU code from the Office RTX 5090.
- Do NOT install anything into C:\Program Files without an admin elevation unless you hit a permissions wall.

## Notes (from the plan)
- Existing driver stays — CUDA toolkit does not replace it.
- `ncu` requires an elevated PowerShell; `nsys` does not.
- All builds live behind CMake; no raw shell builds.
- AGENTS.md and PROJECT_PLAN.md carry the standing rules.
