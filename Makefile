.PHONY: test test-v install link uninstall clean check

PYTHON ?= python3

test:
	$(PYTHON) -m unittest discover -s tests -p 'test_*.py'

test-v:
	$(PYTHON) -m unittest discover -s tests -p 'test_*.py' -v

install:
	./scripts/install.sh

link:
	./scripts/install.sh --link

uninstall:
	./scripts/uninstall.sh

check: test
	@echo "Checking syntax compilation..."
	$(PYTHON) -m compileall -q src tests

clean:
	rm -rf build dist *.egg-info src/*.egg-info .pytest_cache
	find . -type d -name '__pycache__' -exec rm -rf {} +
