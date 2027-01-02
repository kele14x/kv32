# AGENTS.md

Concise operating rules for coding agents working in this repository.

## Context & Reading Order

1. [docs/kv32-m2-design-spec.md](docs/kv32-m2-design-spec.md) — active M2 contract (D01–D08 fixed, D09 deferred).
2. [docs/kv32-m1-design-spec.md](docs/kv32-m1-design-spec.md) — inherited architectural/platform rules (reference commit `6634fdb`).
3. [docs/known-issues.md](docs/known-issues.md) — current Gate G, Gate H, and D09 open items.
4. [docs/kv32-m2-gate-g-closure-task.md](docs/kv32-m2-gate-g-closure-task.md) — Gate G closure criteria and evidence rules.
5. [docs/tools.md](docs/tools.md) — native vs. Docker toolchain setup.

## Key Invariants

- **Default core**: M2 (`PIPELINE_VERSION=2`, 3-stage elastic pipeline, no forwarding, single-slot Commit, single-outstanding bus, M-mode only).
- **Build isolation**: Keep all outputs under `build/`. Never reuse a non-empty `build/gate-g-*` directory.
- **Pinned dependencies**: Never edit or patch submodules under `deps/` (`riscv-arch-test`, `riscv-tests`).
- **ACT4 reproducibility**: Build ELFs only through `Makefile`'s `arch-test` / `arch-test-elfs` rules (which use a prefix-map + `-dumpdir`/`-save-temps` shim while keeping provenance pinned to the real compiler).

## Verification Discipline

- Change `rtl/` only when independent evidence proves a contract violation; write a minimal failing test first.
- Never delete/weaken assertions, rename `FAIL` to `SKIP`/`PARTIAL`, or silently add waivers in `tests/sail_diff_deviations.json` or `arch-test/kv32-rv32ia/known-deviations.json`.
- Keep Gate G (architectural verification) and Gate H (`fpga/de25_nano/` physical bring-up) separate; neither signs off the other.
- Note that advancing `HEAD` requires a fresh `make docker-gate-g` run before final Gate G sign-off.

## Common Commands

```sh
# Fast native checks (Verilator + Python 3)
make lint m2-test ram-test peripheral-test compressed-test review-fix-unit
python3 -B tests/run_gate_g.py self-test

# Containerized checks (uses kv32-toolchains:local, --platform linux/amd64)
make docker-test
make docker-arch-test EXTENSIONS=Sm DOCKER_RUN_ARGS="--pull=never --network none"
make docker-gate-g BUILD_DIR="$PWD/build/gate-g-<tag>"
```

## Documentation & Git Hygiene

- Keep only `README.md` (user-facing) and `AGENTS.md` (agent-facing) at the repository root (plus per-subdir `README.md`). Place all other docs under `docs/` using `lowercase-with-hyphens.md`.
- Do not commit, push, switch branches, rewrite history, or program hardware unless explicitly asked.
