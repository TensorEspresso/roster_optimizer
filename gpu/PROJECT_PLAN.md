# Project Plan: Distributed GPU-Accelerated Healthcare Provider Access Engine

> **Umbrella repo:** this is one subproject of the combined `roster_optimizer/` repository.
> The app (Python + bitset native engine, in `src/roster_optimizer/` + `engine/native/`) is the
> consumer of this engine's results. Code lives in `engine/phase1/` (Phase 1) and later `engine/cuda/`.
> See `README.md` at repo root for the full layout.

## 1. Objective & Scope

Build a CUDA-accelerated spatial proximity and access-scoring engine to measure how many healthcare plan members have valid access to at least one provider within a defined distance threshold, using a three-node local development and execution pipeline.

This project serves a second purpose: professional development. The pairwise-distance access problem is familiar to the team, so the project deliberately builds **three implementations of the same problem** — naive CPU, PyTorch, and full custom CUDA — and benchmarks them side by side. The comparison itself is a first-class deliverable.

**Inputs:**
- Members dataset: `(member_id, latitude, longitude)` + optional attribute flags required by heuristics.
- Providers dataset: `(provider_id, latitude, longitude)` + optional attribute flags required by heuristics.
- Configuration parameters: Distance threshold (D_max), planar projection constants (e.g., reference latitude φ₀ for cosine scaling), and heuristic rule parameters.

**Outputs:**
- Per-member access flag (`has_access`) or qualifying provider count.
- Aggregate summary metrics (total covered members, overall coverage percentage, per-implementation runtime breakdown).
- Three-way comparison report: wall-clock time, GPU memory peak, and transfer breakdown for CPU vs. PyTorch vs. CUDA on identical datasets, with break-even thresholds identified.

## 2. Three-Node System Topology & Infrastructure Setup

Separating inference, agent orchestration, and CUDA compilation eliminates VRAM contention on the inference GPU while giving the coding agent a dedicated hardware target.

| Node | Hardware | Role | Key Configuration |
|---|---|---|---|
| Control Plane | 2017 MacBook Pro (macOS) | Hosts Hermes Agent orchestration loop, local session state, and repository docs (AGENTS.md). | • Points `model.base_url` to the Office 5090 inference server (`http://<5090-IP>:<port>/v1`).<br>• Sets `terminal.backend: ssh` with `TERMINAL_SSH_HOST`, `TERMINAL_SSH_USER`, and `TERMINAL_SSH_KEY` pointing to the Basement 4080 Super. |
| Inference Engine | Office PC (NVIDIA RTX 5090) | Hosts qwen4-35b-a3b-ud-q4_k_xl (UD Q4_K_XL, Strata-served) over LAN. | • 100% of VRAM dedicated to model weights and KV cache.<br>• Escalation fallback to Gemini 4 Neon (`google/gemini-4-neon` via OpenRouter) for complex synchronization or profiling issues. |
| CUDA Execution Worker | Basement PC (Windows + RTX 4080 Super) | Compiles, executes, and profiles `.cu` kernels and PyTorch benchmarks over SSH. | • Windows OpenSSH Server enabled (set to Automatic; sleep disabled).<br>• Passwordless SSH key auth configured (`C:\ProgramData\ssh\administrators_authorized_keys` for Admin accounts).<br>• Native Windows toolchain (no WSL): Visual Studio 2022 Build Tools with the "Desktop development with C++" workload (nvcc host compiler), CUDA Toolkit 12.8+ for Windows, CMake + Ninja. The existing NVIDIA display driver is sufficient.<br>• OpenSSH `DefaultShell` stays PowerShell; the CMake-based harness keeps build commands identical across shells.<br>• Nsight Compute (`ncu`) must run elevated (Administrator) for GPU performance counters; `nsys` does not.<br>• Target compute capability explicitly locked to `-arch=sm_89` (Ada Lovelace).<br>• Pin one CUDA-enabled PyTorch build (record `torch.__version__` + CUDA version in every benchmark log). |

## 3. Data Layout & Kernel Design

To maximize GPU memory throughput and keep kernel logic clean, structure host and device memory using Structure of Arrays (SoA) rather than Array of Structures (AoS):

**Host & Device Arrays:**
- `member_lat[]`, `member_lon[]` (float or double — verify precision delta against CPU baseline)
- `provider_lat[]`, `provider_lon[]`
- Separate flat arrays for heuristic attributes (e.g., `provider_specialty[]`, `member_plan_type[]`)
- `member_has_access[]` (uint8_t / int, initialized to 0)

**Distance & Heuristic Model (`__device__` helper):**
- Convert (Δlat, Δlon) to planar (Δx, Δy) using local equirectangular/planar scaling.
- Evaluate squared Euclidean distance (Δx² + Δy² ≤ D_max²) to avoid unnecessary `sqrtf()` calls where possible, alongside domain-specific heuristic rules.

**Layout lesson for the team:** the PyTorch implementation uses a row-major `[N, 2]` tensor (logically AoS-like); the CUDA implementation uses SoA. The comparison report quantifies what the layout choice is worth.

## 4. Implementation Milestones

| Phase | Deliverable | Key Engineering Tasks | Exit Criteria |
|---|---|---|---|
| Phase 0: Three-Node Environment Bring-Up | Verified MacBook → 5090 + 4080S pipeline | • Verify `ssh <user>@<4080S-IP> "nvidia-smi -L; nvcc --version"` from the MacBook (PowerShell command separator).<br>• Run `hermes doctor` on the MacBook to verify LLM endpoint and SSH terminal connectivity.<br>• Add `AGENTS.md` to the workspace pinning `-arch=sm_89` and test-harness rules. | Non-interactive SSH compiles and runs a 10-line CUDA smoke test on the 4080 Super via Hermes. |
| Phase 1: CPU Reference & Test Harness | Deterministic ground-truth baseline & synthetic benchmark generator | • Implement single-threaded (and optionally OpenMP) C++ reference function.<br>• Create synthetic dataset generator supporting configurable sizes (e.g. 1K×200 up to 1M×50K) and edge cases (boundary distances, heuristic exclusions).<br>• Log exact reference counts and wall-clock runtime. | Reproducible baseline output on synthetic datasets with known ground-truth access counts. |
| Phase 2: PyTorch GPU Baseline | Standard-library GPU reference (`torch.cdist`, chunked) — second ground truth and CUDA yardstick | • Chunk members (e.g., 4096 rows) so each `[CHUNK, M]` distance matrix fits in VRAM.<br>• Compute `torch.cdist` on GPU, apply heuristic masks, aggregate with `.any(dim=1)`.<br>• Document the structural limits explicitly: no early exit, forced chunking from the N×M matrix size, intermediate mask tensors. | Outputs match Phase 1 baseline on every shared dataset; a benchmark row exists for every dataset size. |
| Phase 3: Naive CUDA Kernel | Working end-to-end GPU prototype (sm_89) | • Allocate device buffers (`cudaMalloc`) and transfer SoA inputs (`cudaMemcpy`).<br>• Implement 1-thread-per-member kernel iterating across providers with early exit once `has_access == 1` (for binary coverage).<br>• Wrap all CUDA API calls and kernel launches with error checks (`cudaGetLastError`, `cudaDeviceSynchronize`). | 100% output match (or documented floating-point tolerance) against Phase 1 CPU baseline. |
| Phase 4: Memory & Kernel Optimization | Tiled shared-memory kernel & spatial pruning | • Tile provider coordinates into `__shared__` memory per thread block to cut global VRAM reads.<br>• Add coarse bounding-box rejection before running full heuristic/distance math.<br>• Compute final aggregate count on-device via block reduction + `atomicAdd`. | Measurable throughput gain over Phase 3; verified zero race conditions or `__syncthreads()` divergence. |
| Phase 5: Packaging, Integration & Three-Way Benchmark | Clean interface, profiling report, and the team-facing comparison | • Expose C++/C ABI or Python bindings (pybind11 / ctypes) for integration into the main application.<br>• Profile with Nsight Compute (`ncu`, elevated PowerShell) / Nsight Systems (`nsys`) on the 4080 Super to separate H2D/D2H transfer overhead from kernel runtime.<br>• Produce the CPU vs. PyTorch vs. CUDA benchmark table per Section 6 methodology.<br>• Write the findings narrative: why early exit beats brute force, why SoA beats interleaved layout, where each approach wins. | Documented build instructions (nvcc + CMake flags), API contract, CPU vs. PyTorch vs. CUDA benchmark table, and a written explanation of the performance gaps suitable for team presentation. |

## 5. Verification & Acceptance Criteria

1. **Architecture Isolation:** Confirm `nvcc` builds strictly target `-arch=sm_89` for the RTX 4080 Super and never touch or query the Office RTX 5090.
2. **Correctness:** All three implementations (CPU, PyTorch, CUDA) must produce identical `member_has_access[]` results on every shared test dataset, across small, medium, and edge-case datasets (including points exactly on D_max and points filtered out by heuristics).
3. **Precision Validation:** Compare float vs. double planar math on real geographic bounding boxes to ensure floating-point rounding does not misclassify borderline member-provider pairs.
4. **Performance Break-Even:** Document the dataset size thresholds where (a) PyTorch GPU and (b) custom CUDA each overtake the multi-core CPU baseline (including PCIe H2D and D2H copies), and the size where CUDA overtakes PyTorch.
5. **Comparison Deliverable:** The final report includes, for every dataset size: CPU time, PyTorch wall time, CUDA kernel time, CUDA transfer time, peak VRAM per GPU implementation, and a one-paragraph explanation of each observed gap.

## 6. Comparison Methodology (fairness rules)

The comparison is only credible if the three implementations are measured identically. These rules apply to every benchmark row:

1. Run all three implementations on the same machine (the Basement 4080 Super) in the same session.
2. Use identical dataset files and identical fixed random seeds for every generator run.
3. Use identical configuration (D_max, φ₀, heuristic rules) in all three.
4. Fix the dtype convention: all three use float32; the separate float-vs-double study (Section 5.3) is reported separately.
5. Report wall-clock end-to-end time (data load excluded, transfer included) plus the CUDA/PyTorch kernel/transfer breakdown.
6. Do 1 warm-up run and report the median of 5 runs per implementation per dataset size.
7. Record PyTorch version, CUDA toolkit version, and driver version in the benchmark log header.
8. Log peak VRAM (PyTorch: `torch.cuda.max_memory_allocated()`; CUDA: nvidia-smi sample or profiler).
