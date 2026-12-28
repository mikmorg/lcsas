.PHONY: dev lint typecheck test-unit test-integration test-e2e test-recovery-hardening test-tier3-qemu test-all gate coverage coverage-floor clean blind-restore blind-restore-single-key blind-restore-split-2of5 blind-restore-split-docs blind-restore-mixed-split blind-restore-split-alike blind-restore-two-copies blind-restore-windows blind-restore-teardown fetch-recovery verify-recovery gen-catalogue audit-gate shell-coverage verify-burn-e2e shellcheck

# Default target: lint + typecheck + every test level ending with the
# recovery-hardening gate.  `make` with no args runs the full build
# gate; CI uses the same path.
.DEFAULT_GOAL := gate

dev:
	pip install -e ".[dev]"

lint:
	ruff check src/ tests/ scripts/ packaging/

# shellcheck lint for the recovery scripts an heir runs (#484), for the
# release gates, which no CI job runs (#1223), and for what the Debian
# packages install and test themselves with (#1333).  The meta disc's only
# restore driver is recovery/scripts/restore.sh since #689.  A ratchet: fails
# on any finding not in scripts/shellcheck_baseline.txt, and on a baseline entry
# that no longer matches (lower it when you fix one).
PACKAGING_SHELL = \
	packaging/smoke-test \
	packaging/lcsas-core/postinst \
	packaging/lcsas-core/prerm \
	packaging/lcsas-burner/lcsas-burner-lib.sh \
	packaging/lcsas-burner/lcsas-burn \
	packaging/lcsas-burner/lcsas-fetch \
	packaging/lcsas-burner/lcsas-send-receipts \
	packaging/lcsas/lcsas-receipts

shellcheck:
	python3 scripts/shellcheck_gate.py recovery/scripts/*.sh scripts/release_gate.sh $(PACKAGING_SHELL)

lint-fix:
	ruff check --fix src/ tests/ scripts/ packaging/

typecheck:
	mypy src/

test-unit:
	pytest tests/unit/ -v

test-integration:
	pytest tests/integration/ -v -m integration

test-e2e:
	pytest tests/e2e -v

# BURN-04 cdemu drill: a disc whose bytes differ from the recorded ISO
# SHA-256 must fail `lcsas verify --disc` (a byte-flipped disc is still
# perfectly readable, so -check_media alone can never catch it).
# Opt-in: commandeers cdemu device 0; needs cdemu daemon + xorriso.
verify-burn-e2e:
	LCSAS_BURN_E2E=1 pytest tests/e2e/test_burn_verify_disc.py -v

# Recovery-hardening tests — pedantic gates that exist because every
# bug they catch slipped through unit/integration into a real blind
# run.  Hard-fails the build on any regression.  See
# tests/recovery_hardening/README.md for the per-test catalogue.
test-recovery-hardening:
	pytest tests/recovery_hardening/ -v

# Opt-in cross-arch proof: tier-3 zstd restore under aarch64 CPython via
# qemu-user (RST-04).  Needs qemu-aarch64-static + an aarch64 python3 at
# LCSAS_AARCH64_PYTHON.  The portability lane in
# test_tier3_zstd_portability.py runs in the always-on suite above.
test-tier3-qemu:
	LCSAS_ZSTD_QEMU=1 pytest \
		tests/recovery_hardening/test_tier3_zstd_qemu.py -v

# Full test suite.  Recovery-hardening runs LAST: every other level
# (unit/integration/e2e) must succeed first; the hardening checks are
# the final gate that says "this build is shippable."
test-all: test-unit test-integration test-e2e test-recovery-hardening

# Production build gate.  Composes lint + typecheck + the entire test
# pyramid; the recovery-hardening level is the final step.  Anything
# that fails here blocks `git push`.
gate: lint shellcheck typecheck test-all shell-coverage
	@echo "build gate passed."

coverage:
	pytest tests/ --cov=lcsas --cov-report=html --cov-report=term-missing

# Python line-coverage floors of the unit suite (#1102).  CI's test job
# runs `make test-unit` with --cov=lcsas, then this target, which reads
# that run's .coverage.  Locally:
#   PYTEST_ADDOPTS=--cov=lcsas make test-unit && make coverage-floor
# PY_COV_RESTORE_FLOOR is the tier-3 reader (src/lcsas/restore/), the
# one Python restore path an heir may run.  Set each a little below a
# CI run's figure; never raise one to chase a single run.
# Measured: test run 48257571588 (af1339cb, Python 3.11): lcsas 91%,
# lcsas/restore 93% (3144 of 3383 statements).
PY_COV_FLOOR ?= 89
PY_COV_RESTORE_FLOOR ?= 91
coverage-floor:
	python3 -m coverage report --format=total --fail-under=$(PY_COV_FLOOR)
	python3 -m coverage report --include='*/lcsas/restore/*' \
	    --fail-under=$(PY_COV_RESTORE_FLOOR)

# The files `make shell-coverage` traces.  The restore.bat files run no
# line of restore.sh, and the suite has already run them (#1228).
SHELL_COVERAGE_TESTS = $(sort \
    $(filter-out tests/recovery_hardening/test_restore_bat_%, \
        $(wildcard tests/recovery_hardening/test_restore_*.py)) \
    tests/recovery_hardening/test_tier_fallback.py)

# Shell-level coverage of recovery/scripts/restore.sh (issue #213).
# Runs the existing test_restore_* hardening suite with the
# LCSAS_SHELL_TRACE hook enabled (restore.sh's preamble redirects
# `bash -x` xtrace to the named file via BASH_XTRACEFD).  The
# parser in tools/cov_shell.py cross-references the trace against
# the script's executable-line set and reports per-line coverage.
#
# Threshold: 89% (measured floor on master 2026-06-13; set via
# --threshold to fail the target if lower).  Ratchet intent: raise
# toward 90 as restore.sh branches gain tests; never lower without an
# issue.  The pytest trace run below must exit 0 — a non-zero exit
# (collection error, test failure, or exit-5 "no tests collected")
# fails shell-coverage, because a broken trace run is exactly the state
# this gate exists to catch.  Honest per-test skips (missing optional
# tools) still exit 0 and are fine.
# Only honoured when bash is the interpreter; the hook is a no-op
# on dash/POSIX sh, so tests that explicitly invoke `sh restore.sh`
# contribute no coverage data.  Most subprocess.run invocations
# already use ['sh', 'restore.sh', ...] — we override SHELL=bash for
# the duration of the trace run via a wrapper that exports
# LCSAS_TRACE_VIA_BASH=1, picked up by the hardening tests.
shell-coverage:
	@rm -f /tmp/lcsas-restore-shell.trace
	@LCSAS_SHELL_TRACE=/tmp/lcsas-restore-shell.trace \
	 LCSAS_TRACE_VIA_BASH=1 \
	    pytest $(SHELL_COVERAGE_TESTS) -q
	@python3 tools/cov_shell.py \
	    --threshold 89 \
	    /tmp/lcsas-restore-shell.trace \
	    recovery/scripts/restore.sh

clean:
	rm -rf build/ dist/ *.egg-info .pytest_cache .mypy_cache .ruff_cache htmlcov .coverage
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true

blind-restore:
	@if [ "$$LCSAS_BLIND_ACK_COST" != "1" ]; then \
		echo "ERROR: make blind-restore spawns a real Claude sub-agent and" >&2; \
		echo "       spends real API money (USD 0.2-0.7 per haiku run," >&2; \
		echo "       measured 2026-10).  This target is NOT run" >&2; \
		echo "       on every commit.  To proceed, re-invoke with:" >&2; \
		echo "" >&2; \
		echo "         LCSAS_BLIND_ACK_COST=1 make blind-restore" >&2; \
		exit 1; \
	fi
	sudo tests/e2e/cdemu_blind_restore/setup.py
	@# 45-minute wall-clock cap.  A correct run on TEST_TINY finishes
	@# in ~15-25 min; anything beyond 45 means the agent is looping
	@# and we'd rather burn 1× max-budget than open-ended hours.
	@# One shell, so the run is scored on its OWN folder, never the newest
	@# one (#830).  A pass removes the folder, a failure keeps it (#840).
	@run_dir="$$(python3 tests/e2e/cdemu_blind_restore/blind_runs.py base)/lcsas-blind-run-$$$$"; \
		timeout --foreground 2700 env RUN_DIR="$$run_dir" \
			tests/e2e/cdemu_blind_restore/run.sh; \
		rc=0; python3 tests/e2e/cdemu_blind_restore/blind_runs.py score \
			"$$run_dir" --variant default || rc=$$?; \
		if [ $$rc -eq 0 ] && [ "$${LCSAS_BLIND_KEEP_RUN:-0}" != 1 ]; then \
			rm -rf -- "$$run_dir"; \
		else \
			echo "run folder kept: $$run_dir"; \
		fi; \
		exit $$rc

blind-restore-teardown:
	sudo tests/e2e/cdemu_blind_restore/teardown.sh

# How the variant targets start run_variant.sh as root (#1055).  sudo-rs
# (Ubuntu 26.04's sudo) ignores `sudo -E` and always resets the
# environment, so the variables a run reads go along by name through
# `sudo env`, which sudo-rs and classic sudo both honour.  A variable goes
# only if it is set: set-but-empty LCSAS_VARIANT_XFAIL means "no XFAILs".
# TMPDIR stays behind, as it did under `sudo -E`: set LCSAS_BLIND_TMPDIR
# to move the run folders.
BLIND_ENV_VARS := LCSAS_BLIND_TMPDIR LCSAS_BLIND_KEEP_RUN LCSAS_BLIND_KEEP_DAYS \
	LCSAS_VARIANT_XFAIL BLIND_MODEL MAX_TURNS CDEMU_USER
BLIND_SUDO = sudo env $(foreach v,$(BLIND_ENV_VARS),$(if $(filter environment command,$(origin $(v))),'$(v)=$(subst ','\'',$(value $(v)))'))

# The blind variants are described in run_variant.sh.  Before a release all
# of them run, with `scripts/release_gate.sh sweep`; the targets below run
# one each.  The variants expected to fail are in
# tests/e2e/cdemu_blind_restore/XFAIL.list (GATE-06), which run_variant.sh
# reads; a full score while still listed there fails too, so that the
# line is removed.

# Password-split blind variants.  Each is one
# blind run (same cost guard as blind-restore).
#
#   blind-restore-single-key  — explicit unsplit-password baseline
#                               (alias of default; plaintext password).
#   blind-restore-split-2of5  — agent gets only 5 SLIP-0039 share
#                               cards and must reconstruct the password
#                               (variant split-key-2of5) before restoring.
blind-restore-single-key:
	@if [ "$$LCSAS_BLIND_ACK_COST" != "1" ]; then \
		echo "ERROR: blind-restore-single-key spawns a real Claude sub-agent (real API spend)." >&2; \
		echo "       Re-invoke with LCSAS_BLIND_ACK_COST=1 to proceed." >&2; \
		exit 1; \
	fi
	$(BLIND_SUDO) bash tests/e2e/cdemu_blind_restore/run_variant.sh single-key \
	    || { echo "FAIL: variant single-key" >&2; $(MAKE) blind-restore-teardown; exit 1; }
	$(MAKE) blind-restore-teardown

blind-restore-split-2of5:
	@if [ "$$LCSAS_BLIND_ACK_COST" != "1" ]; then \
		echo "ERROR: blind-restore-split-2of5 spawns a real Claude sub-agent (real API spend)." >&2; \
		echo "       Re-invoke with LCSAS_BLIND_ACK_COST=1 to proceed." >&2; \
		exit 1; \
	fi
	$(BLIND_SUDO) bash tests/e2e/cdemu_blind_restore/run_variant.sh split-key-2of5 \
	    || { echo "FAIL: variant split-key-2of5" >&2; $(MAKE) blind-restore-teardown; exit 1; }
	$(MAKE) blind-restore-teardown

# KEY-04: docs-driven split-password acceptance gate.  Unlike split-key-2of5
# (a tooling smoke that spoon-feeds the command sequence), this variant
# ships a scenario-only prompt + production -card.txt artifacts, so the
# agent must derive every command from the on-disc START_HERE/PASSWORD_INFO
# instructions.  haiku-only, same cost guard.  NOT XFAIL'd: until
# KEY-01/02/05 land it is expected to fail at STEP 1/STEP 2, and that
# failure is the signal.  Acceptance gate for heir-doc / keyshare /
# restore.sh changes: every check (15/15 today) twice consecutively
# before merge.
blind-restore-split-docs:
	@if [ "$$LCSAS_BLIND_ACK_COST" != "1" ]; then \
		echo "ERROR: blind-restore-split-docs spawns a real Claude sub-agent (real API spend)." >&2; \
		echo "       Re-invoke with LCSAS_BLIND_ACK_COST=1 to proceed." >&2; \
		exit 1; \
	fi
	$(BLIND_SUDO) bash tests/e2e/cdemu_blind_restore/run_variant.sh split-key-docs \
	    || { echo "FAIL: variant split-key-docs" >&2; $(MAKE) blind-restore-teardown; exit 1; }
	$(MAKE) blind-restore-teardown

# #587: one archive with alpha's password split 2-of-3 in its own config
# table and bravo on an ordinary password.  Same prompt and cards as
# split-key-docs, but the discs (and a config-built meta disc) carry the
# per-repository split text, which split-key-docs never exercises.
blind-restore-mixed-split:
	@if [ "$$LCSAS_BLIND_ACK_COST" != "1" ]; then \
		echo "ERROR: blind-restore-mixed-split spawns a real Claude sub-agent (real API spend)." >&2; \
		echo "       Re-invoke with LCSAS_BLIND_ACK_COST=1 to proceed." >&2; \
		exit 1; \
	fi
	$(BLIND_SUDO) bash tests/e2e/cdemu_blind_restore/run_variant.sh mixed-split \
	    || { echo "FAIL: variant mixed-split" >&2; $(MAKE) blind-restore-teardown; exit 1; }
	$(MAKE) blind-restore-teardown

# #1297 (for #1288): alpha and bravo each split 2-of-3 in its own config
# table, each with its own password.  split-key-docs' prompt and 2 of
# alpha's 3 cards; setup.py stops unless the data discs list each set
# with its K of N.
blind-restore-split-alike:
	@if [ "$$LCSAS_BLIND_ACK_COST" != "1" ]; then \
		echo "ERROR: blind-restore-split-alike spawns a real Claude sub-agent (real API spend)." >&2; \
		echo "       Re-invoke with LCSAS_BLIND_ACK_COST=1 to proceed." >&2; \
		exit 1; \
	fi
	$(BLIND_SUDO) bash tests/e2e/cdemu_blind_restore/run_variant.sh split-alike \
	    || { echo "FAIL: variant split-alike" >&2; $(MAKE) blind-restore-teardown; exit 1; }
	$(MAKE) blind-restore-teardown

# #1297 (for #1292): two collections at two locations over the same two
# sets, a min-fill tail held back at the second.  The agent holds only
# the second location's discs and restores both sets.
blind-restore-two-copies:
	@if [ "$$LCSAS_BLIND_ACK_COST" != "1" ]; then \
		echo "ERROR: blind-restore-two-copies spawns a real Claude sub-agent (real API spend)." >&2; \
		echo "       Re-invoke with LCSAS_BLIND_ACK_COST=1 to proceed." >&2; \
		exit 1; \
	fi
	$(BLIND_SUDO) bash tests/e2e/cdemu_blind_restore/run_variant.sh two-copies \
	    || { echo "FAIL: variant two-copies" >&2; $(MAKE) blind-restore-teardown; exit 1; }
	$(MAKE) blind-restore-teardown

# UX-08 layer 3: the Windows heir journey end-to-end through
# recovery/scripts/restore.bat under wine (the discs presented as a
# directory tree — Windows has no cdemu/vhba).  NEVER BUILT: its blockers
# (UX-01, INFRA-01) landed, and the owner decided on 2026-10-30 to retire it
# once the manual Windows drill (#476) passes (#479).  Until then the
# variant exits non-zero with that reason, spending nothing — so this
# target FAILS loud, by design.
# The cheap pre-flight available today is `make -C recovery test` (which
# runs recovery/tests/test_restore_bat_e2e.sh when wine is present).
blind-restore-windows:
	@if [ "$$LCSAS_BLIND_ACK_COST" != "1" ]; then \
		echo "ERROR: blind-restore-windows spawns a real Claude sub-agent (real API spend)." >&2; \
		echo "       Re-invoke with LCSAS_BLIND_ACK_COST=1 to proceed." >&2; \
		exit 1; \
	fi
	bash tests/e2e/cdemu_blind_restore/run_variant.sh windows \
	    || { echo "FAIL: variant windows" >&2; exit 1; }

# Populate ~/.cache/lcsas/recovery-binaries/ with the rustic + Python
# tarballs pinned in recovery/UPSTREAM.sha256.  Idempotent; required
# before `lcsas meta build` if cross-platform support is wanted.  Set
# LCSAS_RECOVERY_CACHE to override the cache root.
fetch-recovery:
	sh recovery/scripts/fetch_upstream.sh

# Audit the local cache without downloading.  Reports any missing or
# corrupted entries against recovery/UPSTREAM.sha256 and exits non-zero
# if anything is wrong.  Phase 21.5.b.
verify-recovery:
	sh recovery/scripts/fetch_upstream.sh --verify-only

gen-catalogue:
	python3 tools/gen_hardening_catalogue.py

THRESHOLD ?= 88

# Opt-in comprehensive gate for recovery/src/lcsas-restore/.
# NOT part of the default `gate`.  Run before merging any PR that
# touches the tier-1 C binary.  See recovery/docs/AUDIT.md.
audit-gate:
	$(MAKE) -C recovery audit-gate THRESHOLD=$(THRESHOLD)
