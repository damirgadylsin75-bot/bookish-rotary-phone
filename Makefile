.PHONY: install run test lint docker-up docker-down docker-logs deploy

install:
	python -m venv .venv && .venv/bin/pip install -r requirements-dev.txt

run:
	python -m bot.main

test:
	python -m pytest

lint:
	python -m ruff check bot tests

docker-up:
	docker compose up -d --build

docker-down:
	docker compose down

docker-logs:
	docker compose logs -f --tail=100

deploy:
	bash deploy.sh
