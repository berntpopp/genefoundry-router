.PHONY: help install lock upgrade sync format format-check lint lint-ci lint-fix lint-loc lint-skills lint-readme lint-description-lead lint-batch-pointers readme-inventory provenance lint-provenance lint-actions lint-action-versions lint-all typecheck typecheck-fresh test test-fast test-unit test-integration test-release test-cov test-all http-policy-adoption envelope-check check ci-local precommit clean run validate doctor list-tools docker-build docker-up docker-down docker-logs docker-prod-config docker-npm-config container-validate container-content container-deploy-verify dev-fleet run-dev test-e2e snapshot-fleet snapshot-baseline snapshot-catalog bench-rerank expansions ci-full

.DEFAULT_GOAL := help

PKG := genefoundry_router
DOCKER_COMPOSE := $(shell if command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then echo "docker compose"; elif command -v docker-compose >/dev/null 2>&1; then echo "docker-compose"; else echo "docker compose"; fi)

help: ## Display this help message
	@awk 'BEGIN {FS = ":.*##"; printf "\nUsage:\n  make \033[36m<target>\033[0m\n"} /^[a-zA-Z0-9_-]+:.*?##/ { printf "  \033[36m%-20s\033[0m %s\n", $$1, $$2 }' $(MAKEFILE_LIST)

install: ## Install project and development dependencies with uv
	uv sync --group dev

sync: install ## Alias for install

lock: ## Resolve and update uv.lock
	uv lock

upgrade: ## Upgrade locked dependencies
	uv lock --upgrade

format: ## Format Python code
	uv run ruff format $(PKG) tests

format-check: ## Check formatting without writing
	uv run ruff format --check $(PKG) tests

lint: ## Lint Python code
	uv run ruff check $(PKG) tests

lint-ci: ## Lint without modifying files (CI output)
	uv run ruff check $(PKG) tests --output-format=github

lint-fix: ## Lint and apply safe fixes
	uv run ruff check $(PKG) tests --fix

lint-loc: ## Enforce per-file line budget
	uv run python scripts/check_file_size.py

lint-skills: ## Lint skills/ (frontmatter, size, tool names, shared rules block)
	uv run python scripts/check_skills.py

lint-readme: ## Enforce the GeneFoundry README Standard v1
	uv run python scripts/check_readme.py

lint-metadata: ## Enforce the GeneFoundry Repository Metadata Standard v1 (offline)
	uv run python scripts/check_fleet_metadata.py

lint-surface: ## Enforce the Tool-Surface Budget + Tool-Schema Documentation standards (offline)
	uv run python scripts/check_tool_surface.py

metadata-check: ## Report drift between fleet-metadata.yaml and live GitHub (needs gh)
	uv run python scripts/sync_fleet_metadata.py --check

metadata-apply: ## Push fleet-metadata.yaml to the fleet's GitHub About boxes (needs gh)
	uv run python scripts/sync_fleet_metadata.py --apply

server-json: ## Regenerate the MCP Registry manifest from fleet-metadata.yaml + pyproject
	uv run python scripts/gen_server_json.py

lint-description-lead: ## Report tool descriptions whose first sentence does not say what they return (D1, warn-only)
	uv run python scripts/check_tool_surface.py --rule D1

lint-batch-pointers: ## Fail if a pinned tool does not name its batch/set-level sibling (D2, offline)
	uv run python scripts/check_batch_pointers.py

lint-server-json: ## Fail if server.json is stale
	uv run python scripts/gen_server_json.py --check

provenance: ## Regenerate the canonical fleet provenance artifact
	uv run python scripts/gen_fleet_provenance.py

lint-provenance: ## Fail if fleet-provenance.json is stale
	uv run python scripts/gen_fleet_provenance.py --check

citation-check: ## Fail if any fleet repo's CITATION.cff is stale (needs sibling checkouts)
	uv run python scripts/gen_citation_cff.py --check

citation-write: ## (Re)generate every fleet repo's CITATION.cff (needs sibling checkouts + gh)
	uv run python scripts/gen_citation_cff.py --write

readme-inventory: ## Regenerate the README's federated-backend table from servers.yaml + the pin
	uv run python scripts/gen_readme_inventory.py

lint-actions: ## Lint GitHub Actions workflows (actionlint if installed; CI always runs it)
	@command -v actionlint >/dev/null 2>&1 && actionlint -color || \
		echo "actionlint not on PATH — skipped locally (CI runs it; the YAML-parse test still gates syntax)"

lint-action-versions: ## Verify each Actions SHA pin's "# vX.Y.Z" comment against the upstream tag (needs gh; skips without credentials)
	uv run python scripts/check_action_pin_versions.py

typecheck: ## Type check package
	uv run mypy $(PKG)

typecheck-fresh: ## Clear mypy cache and run typecheck
	rm -rf .mypy_cache
	uv run mypy $(PKG)

test: ## Run unit tests quickly
	uv run pytest tests/unit -q

test-fast: ## Run unit tests in parallel
	uv run pytest tests/unit -q -n auto

test-unit: test-fast ## Alias for parallel unit tests

test-integration: ## Run in-process integration, conformance, and discoverability-benchmark tests
	uv run pytest tests/integration tests/conformance tests/discoverability -q || [ $$? -eq 5 ]  # exit 5 = none collected

test-release: ## Run release control-plane tests
	uv run pytest tests/release -q

test-cov: ## Run tests with coverage
	uv run pytest tests/unit tests/integration tests/conformance tests/discoverability tests/release --cov=$(PKG) --cov-report=term-missing --cov-report=html --cov-report=xml

test-all: test-cov ## Alias for full test run with coverage

http-policy-adoption: ## Validate the source-only HTTP-policy-v1 fleet adoption ledger
	uv run pytest tests/unit/test_http_policy_adoption.py -q

ENVELOPE_SCHEMA := envelope/envelope-v1.2.schema.json
envelope-check: ## Run the envelope README command lines over every vector (online: uvx, and npx when node is present)
	uvx check-jsonschema==0.39.0 --schemafile $(ENVELOPE_SCHEMA) envelope/vectors/valid/*.json
	@for f in envelope/vectors/invalid/*.json; do \
		if uvx check-jsonschema==0.39.0 --schemafile $(ENVELOPE_SCHEMA) "$$f" >/dev/null 2>&1; then echo "check-jsonschema accepted $$f"; exit 1; fi; \
	done; echo "check-jsonschema rejected every invalid vector"
	@if command -v npx >/dev/null 2>&1; then \
		npx --yes ajv-cli@5.0.0 validate --spec=draft2020 -s $(ENVELOPE_SCHEMA) -d "envelope/vectors/valid/*.json" || exit 1; \
		for f in envelope/vectors/invalid/*.json; do \
			if npx --yes ajv-cli@5.0.0 validate --spec=draft2020 -s $(ENVELOPE_SCHEMA) -d "$$f" >/dev/null 2>&1; then echo "ajv accepted $$f"; exit 1; fi; \
		done; echo "ajv rejected every invalid vector"; \
	else echo "npx not on PATH: ajv check skipped"; fi

check: format lint ## Format and lint

lint-all: format-check lint-ci lint-loc lint-skills lint-readme lint-description-lead lint-batch-pointers lint-metadata lint-server-json lint-provenance lint-actions typecheck ## Run all static checks (format, lint, metadata, typecheck)

ci-local: lint-all http-policy-adoption test-fast test-integration test-release test-e2e ## Fast local CI-equivalent checks
# NB: `lint-surface` is deliberately NOT in ci-local yet. It currently reports 595 real
# violations across 20 of the 21 backends — that is the point of it, and it is the failing test
# the fleet sweep exists to turn green. It joins ci-local in the same change that drives it to
# zero. See docs/TOOL-SURFACE-BUDGET-STANDARD-v1.md.

precommit: ci-local ## Run checks expected before commit

clean: ## Remove local caches and generated reports
	rm -rf .pytest_cache .ruff_cache .mypy_cache htmlcov .coverage coverage.xml

run: ## Run the router over Streamable HTTP locally (exports .env)
	set -a; [ -f .env ] && . ./.env; set +a; uv run genefoundry-router run --host 127.0.0.1 --port 8000

validate: ## Validate servers.yaml + env
	uv run genefoundry-router validate

doctor: ## Ping each backend and report reachability
	uv run genefoundry-router doctor

list-tools: ## Enumerate federated tools
	uv run genefoundry-router list-tools

bench-discoverability: ## Benchmark tool discoverability over the catalog snapshot (offline)
	uv run python scripts/discoverability_report.py --min-score 9.0

bench-rerank: ## Measure the configured GF_SEARCH_RERANK endpoint on the held-out set (online)
	set -a; [ -f .env ] && . ./.env; set +a; uv run python scripts/search_rerank_report.py

expansions: ## Regenerate stale BM25 document expansions after snapshot-catalog (online, OPENROUTER_API_KEY)
	uv run python scripts/gen_tool_expansions.py

docker-build: ## Build Docker image
	$(DOCKER_COMPOSE) -f docker/docker-compose.yml build

docker-up: ## Start Docker dev stack
	$(DOCKER_COMPOSE) -f docker/docker-compose.yml up -d

docker-down: ## Stop Docker dev stack
	$(DOCKER_COMPOSE) -f docker/docker-compose.yml down

docker-logs: ## Follow Docker logs
	$(DOCKER_COMPOSE) -f docker/docker-compose.yml logs -f

docker-rebuild: ## Rebuild image and (re)start the local stack (reads ../.env)
	$(DOCKER_COMPOSE) -f docker/docker-compose.yml up -d --build

docker-restart: ## Recreate the container to re-read ../.env (no image rebuild)
	$(DOCKER_COMPOSE) -f docker/docker-compose.yml up -d --force-recreate

docker-prod-config: ## Render production Compose configuration
	GENEFOUNDRY_IMAGE=$${GENEFOUNDRY_IMAGE:-ghcr.io/berntpopp/genefoundry-router@sha256:0000000000000000000000000000000000000000000000000000000000000000} \
		GF_ALLOWED_HOSTS=$${GF_ALLOWED_HOSTS:-genefoundry.org} \
		GF_HEALTHCHECK_HOST=$${GF_HEALTHCHECK_HOST:-genefoundry.org} \
		$(DOCKER_COMPOSE) -f docker/docker-compose.yml -f docker/docker-compose.prod.yml config

docker-npm-config: ## Render NPM Compose configuration
	GENEFOUNDRY_IMAGE=$${GENEFOUNDRY_IMAGE:-ghcr.io/berntpopp/genefoundry-router@sha256:0000000000000000000000000000000000000000000000000000000000000000} \
		$(DOCKER_COMPOSE) --env-file .env.docker.example -f docker/docker-compose.npm.yml config

container-validate: ## Validate container release configuration (CONFIG=path)
	uv run python scripts/container_release.py validate-config --config "$(or $(CONFIG),container-release.json)"

container-content: ## Inspect an OCI layout (OCI_LAYOUT=path)
	@test -n "$(OCI_LAYOUT)" || (echo "OCI_LAYOUT=<OCI image-layout path> is required"; exit 2)
	uv run python scripts/container_release.py inspect-oci --layout "$(OCI_LAYOUT)"

container-deploy-verify: ## Verify a reviewed deployment manifest (MANIFEST=path)
	@test -n "$(MANIFEST)" || (echo "MANIFEST=<application release manifest> is required"; exit 2)
	uv run python scripts/container_release.py verify-deployment --manifest "$(MANIFEST)"

dev-fleet: ## Run the offline fake MCP fleet (port 9100)
	uv run python -m genefoundry_router.devtools.fake_fleet

run-dev: ## Run the router against the fake fleet (exports .env.dev)
	set -a; . ./.env.dev; set +a; uv run genefoundry-router run --servers-file servers.dev.yaml

test-e2e: ## Run the offline end-to-end fake-fleet tests
	uv run pytest tests/e2e -q

snapshot-fleet: ## Refresh the fleet manifest from live backends (online)
	uv run python scripts/snapshot_fleet.py --out tests/fixtures/fleet_manifest.json \
		--captured-at $$(date -u +%FT%TZ)

snapshot-catalog: ## Regenerate the discoverability benchmark catalog from the live fleet (online)
	uv run --env-file ci/fleet-urls.env python scripts/snapshot_catalog.py

release-candidate: ## Author ci/release-candidate-inventory.json from the live fleet (online)
	@test -n "$(RELEASE_MANIFESTS)" || (echo "RELEASE_MANIFESTS=<verified backend application release manifest set> is required"; exit 2)
	@test -n "$(IDENTITY)" || (echo "IDENTITY=<reviewed release identity> is required"; exit 2)
	uv run --env-file ci/fleet-urls.env python scripts/make_release_candidate.py \
		--identity "$(IDENTITY)" --release-manifests "$(RELEASE_MANIFESTS)"

.PHONY: snapshot-baseline
snapshot-baseline: ## Re-pin the packaged drift baseline from the live fleet (online)
	@test -f "$(RELEASE_CANDIDATE_INVENTORY)" || (echo "RELEASE_CANDIDATE_INVENTORY=<source-controlled inventory path> is required"; exit 2)
	uv run --env-file ci/fleet-urls.env python scripts/snapshot_fleet.py \
		--out genefoundry_router/data/fleet-baseline.json --captured-at $$(date -u +%FT%TZ) \
		--candidate-inventory "$(RELEASE_CANDIDATE_INVENTORY)" --normalized

ci-full: ci-local ## Alias: ci-local now includes the offline e2e suite

.PHONY: conformance
conformance:  ## Probe a live MCP server: make conformance MCP_URL=... NAME=... TIER=stateless
	uv run python -m genefoundry_router.conformance $(MCP_URL) --name $(NAME) --tier $(or $(TIER),stateless)

.PHONY: behaviour
behaviour:  ## Probe a live MCP server for Behaviour Conformance v1: make behaviour MCP_URL=... NAME=...
	uv run python docs/conformance/behaviour.py $(MCP_URL) --name $(NAME)

.PHONY: identifiers
identifiers:  ## Probe a live MCP server for foreign-identifier handling (Envelope §2b): make identifiers MCP_URL=... NAME=...
	uv run python docs/conformance/identifiers.py $(MCP_URL) --name $(NAME)

.PHONY: survey
survey:  ## Measure the live fleet's tool surface (online): token cost, outputSchema %, doc %
	uv run python scripts/mcp_survey.py

.PHONY: fleet-probe
fleet-probe:  ## Probe EVERY enabled backend's live /mcp for transport conformance (online)
	uv run --env-file ci/fleet-urls.env genefoundry-router fleet-probe
