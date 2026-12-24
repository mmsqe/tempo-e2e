.PHONY: install test test-tempo test-consensus test-consensus-docker lint fmt node-up node-down

BIN := .venv/bin
# pytest-xdist workers; N=0 runs the tests one at a time.
N ?= auto

install:
	uv sync

# Full suite (launches a local dev node).
test:
	$(BIN)/pytest -vv -n $(N)

# Only tempo-native feature tests.
test-tempo:
	$(BIN)/pytest -m tempo -vv -n $(N)

# Consensus RPC tests against a 4-validator localnet (needs tempo-xtask built).
test-consensus:
	$(BIN)/pytest -m consensus --consensus -vv -n $(N)

# Same consensus tests, but the validators run in Docker (needs tempo-xtask built
# on the host and a `tempo:latest` image; override with TEMPO_IMAGE=...).
test-consensus-docker:
	$(BIN)/pytest -m consensus --consensus-docker -vv

lint:
	$(BIN)/ruff format --check . && $(BIN)/ruff check .

fmt:
	$(BIN)/ruff format .

# Launch / stop a standalone dev node (uses the same flags as the test harness).
node-up:
	$(BIN)/python -m integration_tests.devnode up

node-down:
	$(BIN)/python -m integration_tests.devnode down
