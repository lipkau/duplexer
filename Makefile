.PHONY: help venv install fmt fmt-check lint lint-md test test-ci test-performance docker-build docker-run clean

help:
	@echo "Available targets:"
	@echo "  venv              - Create virtual environment in .venv"
	@echo "  install           - Install package with dev dependencies"
	@echo "  fmt               - Format code with ruff and Markdown with Biome"
	@echo "  fmt-check         - Check code formatting without changes"
	@echo "  lint              - Run ruff and pyright"
	@echo "  lint-md           - Lint and format-check Markdown with Biome"
	@echo "  test              - Run all tests, including slow performance tests"
	@echo "  test-ci           - Run tests except slow ones, with coverage, as CI does"
	@echo "  test-performance  - Run only slow performance tests"
	@echo "  docker-build      - Build Docker image"
	@echo "  docker-run        - Run Docker container with dev volumes"
	@echo "  clean             - Remove build artifacts and caches"

venv:
	python3 -m venv .venv
	@echo "Activate with: source .venv/bin/activate"

install:
	pip install -e ".[dev]"
	npm install

fmt:
	ruff format src tests
	ruff check --fix src tests
	npm run fmt:md

fmt-check:
	ruff format --check src tests

lint:
	ruff check src tests
	pyright

lint-md:
	npm run lint:md

test:
	pytest -q

test-ci:
	pytest -v -m "not slow" --cov=src/duplexer --cov-report=xml

test-performance:
	pytest -v -m slow --no-cov

docker-build:
	docker build -t duplexer:latest .

docker-run:
	@mkdir -p dev/ingest dev/completed
	docker run --rm -it \
		-v $(PWD)/dev/ingest:/ingest \
		-v $(PWD)/dev/completed:/completed \
		-e LOG_LEVEL=DEBUG \
		duplexer:latest

clean:
	@echo "Cleaning cache..."
	rm -rf build src/*.egg-info .pytest_cache .ruff_cache .coverage coverage.xml
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
	find . -type f -name '*.pyc' -delete
	@echo "Cleaning dev/ directories..."
	rm -rf dev/ingest/*.pdf dev/ingest/archive/*.pdf dev/ingest/failed/*.pdf
	rm -rf dev/completed/*.pdf
