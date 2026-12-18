PYTHON ?= python3
DIST_DIR ?= dist

# Base URL of the published httk documentation site, used for cross-linking docs
# between httk repositories (read by docs/conf.py via HTTK_DOCS_BASE_URL).
DOCS_BASE_URL ?= https://docs.httk.org

.PHONY: docs docs-live docs-clean docs-inventories docs-lock docs-lock-check optimade-defs clean dist-clean dist dist-check release-prepare release-check format format-check typecheck typecheck_pyright lint test test_fastfail test-extended test-extended-fastfail test-integration test-all ci-all audit

docs: docs-clean
	HTTK_DOCS_BASE_URL=$(DOCS_BASE_URL) $(PYTHON) -m sphinx -E -a -b html -W --keep-going docs docs/_build/html

docs-live:
	HTTK_DOCS_BASE_URL=$(DOCS_BASE_URL) sphinx-autobuild docs docs/_build/html

docs-clean:
	rm -rf docs/_build docs/reference/autoapi docs/examples

# Refresh the committed intersphinx inventories (the one docs task that uses the
# network); docs builds themselves resolve against these vendored files offline.
docs-inventories:
	curl -fsSL https://docs.python.org/3/objects.inv -o docs/_inventories/python.inv
	curl -fsSL https://numpy.org/doc/stable/objects.inv -o docs/_inventories/numpy.inv

# Regenerate the portable documentation lock (network target).
docs-lock:
	$(PYTHON) -m httk.core.docs lock .

# Verify the lock in a clean environment and run the strict documentation build
# (network target; the lock installation and build are intentionally transparent).
docs-lock-check: docs-clean
	@set -eu; \
	check_dir=$$(mktemp -d "$${TMPDIR:-/tmp}/httk-core-docs-lock-check.XXXXXX"); \
	trap 'rm -rf "$$check_dir"' EXIT; \
	env -u PYTHONPATH -u PYTHONHOME $(PYTHON) -m venv "$$check_dir/venv"; \
	env -u PYTHONPATH -u PYTHONHOME "$$check_dir/venv/bin/python" -m pip install -r docs/requirements.lock; \
	env -u PYTHONPATH -u PYTHONHOME "$$check_dir/venv/bin/python" -m pip check; \
	env -u PYTHONPATH -u PYTHONHOME "$$check_dir/venv/bin/python" -m pip install . --no-deps --no-build-isolation; \
	env -u HTTK_DOCS_VERSION -u PYTHONPATH -u PYTHONHOME HTTK_DOCS_BASE_URL="$(DOCS_BASE_URL)" \
		"$$check_dir/venv/bin/python" -m sphinx -E -a -b html -W --keep-going docs "$$check_dir/html"

# Refresh the vendored OPTIMADE standard entry-type definitions (the one source
# task that uses the network); the checked-in copies under
# src/httk/registry/schemas/core/ are the authoritative supported versions.
# Note: the OPTIMADE filter grammar vendored at
# src/httk/core/optimade_filter/optimade_filter_grammar.ebnf is a transcription
# of the grammar in the OPTIMADE specification appendix (upstream
# machine-readable form: Materials-Consortia/OPTIMADE repo, grammar/). It is
# refreshed manually (the formats differ, so there is no curl target); see
# src/httk/core/optimade_filter/README.md for provenance.
optimade-defs:
	curl -fsSL https://schemas.optimade.org/defs/v1.2/entrytypes/optimade/references.json -o src/httk/registry/schemas/core/references.json
	curl -fsSL https://schemas.optimade.org/defs/v1.2/entrytypes/optimade/files.json -o src/httk/registry/schemas/core/files.json
	curl -fsSL https://schemas.optimade.org/defs/v1.3/entrytypes/optimade/calculations.json -o src/httk/registry/schemas/core/calculations.json
	curl -fsSL https://raw.githubusercontent.com/Materials-Consortia/schemas/master/LICENSE -o src/httk/registry/schemas/core/LICENSE
	for p in $$($(PYTHON) -c "import json; print(' '.join(e['path'] for e in json.load(open('$(UNITS_DIR)/index.json'))))"); do \
		curl -fsSL --create-dirs https://schemas.optimade.org/defs/v1.2/$$p -o $(UNITS_DIR)/$$p || exit 1; \
	done
	$(PYTHON) -c "$$UNITS_INDEX_PY"

# The vendored unit, prefix and constant documents used by httk.core.units mirror
# the upstream defs/v1.2 tree under $(UNITS_DIR): units/si/general/*,
# prefixes/si/*, constants/** and the documents their relations reference. To add
# a document, copy it into the tree and rerun the index line of optimade-defs.
UNITS_DIR = src/httk/registry/schemas/core/units
export UNITS_INDEX_PY = import json, pathlib; r = pathlib.Path('$(UNITS_DIR)'); \
e = sorted(({'id': json.loads(p.read_text())['$$id'], 'path': p.relative_to(r).as_posix()} \
for p in r.rglob('*.json') if p.name != 'index.json'), key=lambda e: e['id']); \
(r / 'index.json').write_text(json.dumps(e, indent=1) + '\n')

dist-clean:
	rm -rf build $(DIST_DIR) src/httk_core.egg-info

clean: docs-clean dist-clean
	find . -name "*.pyc" -print0 | xargs -0 rm -f
	find . -name "*~" -print0 | xargs -0 rm -f
	find . -name "__pycache__" -print0 | xargs -0 rm -rf

format:
	$(PYTHON) -m ruff check src examples tests tools --fix
	$(PYTHON) -m ruff format src examples tests tools

format-check: lint
	$(PYTHON) -m ruff format --check src examples tests tools

lint:
	$(PYTHON) tools/check_test_layout.py
	$(PYTHON) -m ruff check src examples tests tools
	pydoclint --quiet src

typecheck_pyright:
	$(PYTHON) -m pyright --pythonpath "$$($(PYTHON) -c 'import sys; print(sys.executable)')"

typecheck:
	$(PYTHON) -m mypy

MEMGUARD = $(PYTHON) -m httk.core.memguard --max-pss-gb $(or $(HTTK_TEST_MAX_PSS_GB),$(HTTK_TEST_MAX_RSS_GB),$(1)) --

test:
	$(call MEMGUARD,8) $(PYTHON) -m pytest tests/module -m "not extended and not timing"
	$(call MEMGUARD,8) $(PYTHON) -m pytest tests/module -m "timing and not extended" -n 0

test_fastfail:
	$(call MEMGUARD,8) $(PYTHON) -m pytest tests/module -m "not extended and not timing" -q -x
	$(call MEMGUARD,8) $(PYTHON) -m pytest tests/module -m "timing and not extended" -n 0 -q -x

test-extended:
	HTTK_TEST_PROFILE=extended $(call MEMGUARD,24) $(PYTHON) -m pytest tests/module -q -m "not timing"
	HTTK_TEST_PROFILE=extended $(call MEMGUARD,24) $(PYTHON) -m pytest tests/module -q -m timing -n 0

test-extended-fastfail:
	HTTK_TEST_PROFILE=extended $(call MEMGUARD,24) $(PYTHON) -m pytest tests/module -q -m "not timing" -x
	HTTK_TEST_PROFILE=extended $(call MEMGUARD,24) $(PYTHON) -m pytest tests/module -q -m timing -n 0 -x

# Tests needing httk distributions beyond those pyproject.toml declares (see tests/README.md);
# run by ci-all, not by ci. Same commands as test-extended-fastfail, on tests/integration;
# pytest's exit status 5 (no test selected, e.g. no timing tests) counts as success.
test-integration:
	@if [ ! -d tests/integration ]; then echo "no integration tests"; exit 0; fi; \
	HTTK_TEST_PROFILE=extended $(call MEMGUARD,24) $(PYTHON) -m pytest tests/integration -q -m "not timing" -x || [ $$? -eq 5 ] || exit 1; \
	HTTK_TEST_PROFILE=extended $(call MEMGUARD,24) $(PYTHON) -m pytest tests/integration -q -m timing -n 0 -x || [ $$? -eq 5 ]

test-all: test-extended-fastfail test-integration

check: format-check typecheck typecheck_pyright test

ci: format-check typecheck typecheck_pyright test_fastfail

ci-all: ci test-integration

dist: dist-clean
	$(PYTHON) -m build --outdir $(DIST_DIR)

dist-check: dist
	$(PYTHON) -m twine check --strict $(DIST_DIR)/*

release-prepare: export HTTK_RELEASE_VERSION := $(VERSION)
release-prepare:
	@$(PYTHON) tools/check_release.py . --prepare

release-check: ci docs dist-check
	$(PYTHON) -m httk.core.docs lock-check
	@$(PYTHON) tools/check_release.py . --next-steps
