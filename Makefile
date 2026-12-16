.PHONY: up test test-postgres lint release
# APP_VERSION is shown under the side navigation of the web app.
export APP_VERSION ?= $(shell git describe --tags --always --dirty 2>/dev/null || echo dev)
up:
	docker compose up --build
# make release            next patch (v1.0.3 -> v1.0.4)
# make release BUMP=minor  or major, or an explicit vX.Y.Z; DRY_RUN=1 only previews
release:
	scripts/release.sh $(or $(BUMP),patch) $(if $(DRY_RUN),--dry-run)
test:
	cd apps/api && pytest
# Queue/pgvector tests against a throwaway PostgreSQL (database name must end in _test).
# --build: the test image copies the code, so a stale image would test old code.
test-postgres:
	docker compose -f docker-compose.pgvector-test.yml run --build --rm api-pgvector-test; \
	status=$$?; docker compose -f docker-compose.pgvector-test.yml down -v; exit $$status
lint:
	cd apps/api && ruff check .

