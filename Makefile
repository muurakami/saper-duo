PY := .venv/bin/python
PIP := .venv/bin/pip

.PHONY: run install test

.venv/bin/python:
	python3 -m venv .venv
	$(PIP) install -r requirements.txt

install: .venv/bin/python

run: .venv/bin/python
	$(PY) server.py

test: .venv/bin/python
	$(PIP) install -q pytest httpx
	$(PY) -m pytest -q
