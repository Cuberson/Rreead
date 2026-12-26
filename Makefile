PYTHON ?= python3
CLAUDE ?= $(shell command -v claude 2>/dev/null || echo npm exec --yes --package=@anthropic-ai/claude-code -- claude)

.PHONY: test validate check benchmark

test:
	$(PYTHON) -m unittest discover -s selective-context/tests -v

validate:
	$(CLAUDE) plugin validate ./selective-context --strict --profile directory
	$(CLAUDE) plugin validate . --strict

benchmark:
	$(PYTHON) selective-context/scripts/benchmark.py

check: test validate
