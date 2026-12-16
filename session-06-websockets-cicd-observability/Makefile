.PHONY: install hooks lint lint-fix format typecheck type-check test pre-commit precommit run migrate quality up down docker-up docker-down docker-test image release rollback staging-status staging-down docker-logs docker-migrate redis-cli seed-rbac create-admin celery-worker celery-ping flower

install:
	uv sync
	$(MAKE) hooks

hooks:
	uv run pre-commit install --config .pre-commit-config.yaml --install-hooks

lint:
	uv run ruff check .

lint-fix:
	uv run ruff check --fix .

format:
	uv run ruff format .

type-check:
	uv run mypy app

test:
	uv run pytest -v

precommit:
	uv run pre-commit run --all-files

run:
	uv run uvicorn app.main:application --reload --host 0.0.0.0 --port 8000 --ws websockets --ws-max-size 65536 --ws-ping-interval 20 --ws-ping-timeout 20

migrate:
	uv run alembic upgrade head

migrate-next:
	uv run alembic upgrade +1

migrate-previous:
	uv run alembic downgrade -1

migrate-base:
	uv run alembic downgrade base

seed:
	uv run python -m seeds.run

seed-rbac:
	uv run python -m seeds.rbac_demo

create-admin:
	uv run python -m scripts.create_admin

demo-assignment:
	uv run python -m scripts.demo_transaction_safe_assignment

demo-workflow:
	uv run python -m scripts.demo_domain_workflow

migration-test:
	uv run alembic downgrade base
	uv run alembic upgrade +1
	uv run python -m seeds.run
	uv run alembic upgrade head

quality:
	uv run ruff check .
	uv run ruff format --check .
	uv run mypy app
	uv run pytest

docker-up:
	docker compose up --build

docker-down:
	docker compose down

# Short aliases used in the Session 6 docs.
up: docker-up

down: docker-down

docker-test:
	docker compose --profile test run --rm test

# Build the API image the way CI does: tagged with the commit and the version.
IMAGE_NAME ?= ghcr.io/iris-wamo/taskflow-api-group-a
GIT_SHA = $(shell git rev-parse HEAD)
GIT_SHORT_SHA = $(shell git rev-parse --short=7 HEAD)
APP_VERSION = $(shell sed -n 's/^version = "\(.*\)"/\1/p' pyproject.toml | head -1)

image:
	docker build --build-arg GIT_SHA=$(GIT_SHA) \
		-t $(IMAGE_NAME):sha-$(GIT_SHORT_SHA) \
		-t $(IMAGE_NAME):$(APP_VERSION) .

# Staging release simulation (S6-03). See docs/release.md.
#   make release TAG=sha-c65df8a [CONFIG=staging/bad-config.env]
release:
	@test -n "$(TAG)" || { echo "Usage: make release TAG=sha-<commit> [CONFIG=<file>]"; exit 2; }
	./scripts/release.sh deploy $(TAG) $(CONFIG)

rollback:
	./scripts/release.sh rollback

staging-status:
	./scripts/release.sh status

staging-down:
	./scripts/release.sh down

docker-logs:
	docker compose logs -f api postgres redis celery-worker celery-beat flower

docker-migrate:
	docker compose exec api uv run alembic upgrade head

.PHONY: demo-shared test-foundations

demo-shared:
	uv run python -m scripts.demo_shared_package

test-foundations:
	uv run pytest tests/integration/test_shared_foundations.py

redis-cli:
	docker compose exec redis redis-cli

PROMETHEUS_MULTIPROC_DIR ?= /tmp/taskflow-prometheus-celery
CELERY_METRICS_PORT ?= 9808
CELERY_METRICS_ENV = PROMETHEUS_MULTIPROC_DIR=$(PROMETHEUS_MULTIPROC_DIR) CELERY_METRICS_PORT=$(CELERY_METRICS_PORT)

celery-worker:
	rm -rf $(PROMETHEUS_MULTIPROC_DIR) && mkdir -p $(PROMETHEUS_MULTIPROC_DIR)
	$(CELERY_METRICS_ENV) uv run celery -A app.worker.celery_app worker --loglevel=INFO

celery-ping:
	docker compose exec celery-worker uv run python -c "from app.worker.tasks import ping; print(ping.delay().get(timeout=10))"

flower:
	docker compose up --build celery-worker celery-beat flower

.PHONY: demo-async

N ?= 20
DELAY ?=
demo-async:
	N=$(N) DELAY=$(DELAY) uv run python -m scripts.demo_async_summary

.PHONY: pubsub-consumer

pubsub-consumer:
	uv run python -m app.events.pubsub_consumer

.PHONY: stream-consumer

# CRASH=1 exits after processing one message without acking it
stream-consumer:
	uv run python -m app.events.stream_consumer $(if $(CRASH),--crash-before-ack,)

.PHONY: celery-worker-flaky demo-notification bench-assign

# S5-09: worker whose notification jobs fail their first N attempts (retry demo)
FAIL_N ?= 2
celery-worker-flaky:
	rm -rf $(PROMETHEUS_MULTIPROC_DIR) && mkdir -p $(PROMETHEUS_MULTIPROC_DIR)
	NOTIFICATION_FAIL_FIRST_N=$(FAIL_N) $(CELERY_METRICS_ENV) uv run celery -A app.worker.celery_app worker --loglevel=INFO

# S5-09 demo driver: MODE=assign|wait|redeliver|queue (see docs/s5-09-assignment-notification.md)
MODE ?= assign
COUNT ?= 3
WAIT ?= 0
demo-notification:
	MODE=$(MODE) COUNT=$(COUNT) WAIT=$(WAIT) uv run python -m scripts.demo_assignment_notification

# S5-09: POST /tasks/{id}/assign latency against a running API
bench-assign:
	uv run python -m scripts.bench_assign_latency

.PHONY: dlq-list dlq-replay dlq-purge

# #84: jobs that failed for good (see docs/s5-09-assignment-notification.md §7)
dlq-list:
	uv run python -m app.worker.dead_letter list

dlq-replay:
	uv run python -m app.worker.dead_letter replay --count $(or $(DLQ_COUNT),10)

dlq-purge:
	uv run python -m app.worker.dead_letter purge

.PHONY: celery-beat demo-reminders

# S5-10: the scheduler. Run exactly one (see docs/s5-10-unread-reminders.md).
celery-beat:
	uv run celery -A app.worker.celery_app beat --loglevel=INFO --schedule=/tmp/taskflow-celerybeat-schedule

# S5-10 demo driver: STEP=seed|status|hold-lock|trigger (see the doc)
STEP ?= status
demo-reminders:
	MODE=$(STEP) uv run python -m scripts.demo_unread_reminders

.PHONY: metrics worker-metrics

API_URL ?= http://localhost:8000
metrics:
	curl -fsS $(API_URL)/metrics

worker-metrics:
	curl -fsS http://localhost:$(CELERY_METRICS_PORT)/metrics

.PHONY: obs-up obs-down slo-load

OBS_COMPOSE = docker compose -f compose.yaml -f compose.observability.yaml

obs-up:
	$(OBS_COMPOSE) up --build

obs-down:
	$(OBS_COMPOSE) down

RPS ?= 30
DURATION ?= 120
USERS ?= 10
slo-load:
	RPS=$(RPS) DURATION=$(DURATION) USERS=$(USERS) uv run --group load python -m scripts.slo_load

.PHONY: incident-redis-down incident-restore incident-status incident-drive incident-run

INCIDENT_MODE ?= stop
# Seconds incident-restore waits for Redis to report healthy before failing
INCIDENT_RESTORE_TIMEOUT ?= 60
INCIDENT_MAKE = $(MAKE) --no-print-directory
INCIDENT_OUT ?= demos/09-redis-incident/evidence/run-$(shell date +%Y%m%d-%H%M%S)

incident-redis-down:
	@date -u +"%Y-%m-%dT%H:%M:%SZ fault injected: redis $(INCIDENT_MODE)"
ifeq ($(INCIDENT_MODE),pause)
	docker compose pause redis
else
	docker compose stop redis
endif

incident-restore:
	@date -u +"%Y-%m-%dT%H:%M:%SZ mitigation: restore redis"
	-docker compose unpause redis 2>/dev/null
	docker compose start redis
	@for i in $$(seq 1 $(INCIDENT_RESTORE_TIMEOUT)); do \
		[ "$$(docker inspect -f '{{.State.Health.Status}}' $$(docker compose ps -q redis))" = "healthy" ] && break; \
		if [ $$i -eq $(INCIDENT_RESTORE_TIMEOUT) ]; then \
			echo "redis not healthy after $(INCIDENT_RESTORE_TIMEOUT)s: see docker compose logs redis"; exit 1; \
		fi; \
		sleep 1; \
	done
	@date -u +"%Y-%m-%dT%H:%M:%SZ redis healthy"
	$(MAKE) incident-status

incident-status:
	@docker compose ps redis
	@curl -s -w "  HTTP %{http_code}\n" $(API_URL)/health/ready

incident-drive:
	uv run python -m scripts.incident_drive --base-url $(API_URL) --worker-metrics http://localhost:$(CELERY_METRICS_PORT)/metrics --baseline 1000000

incident-run:
	uv run python -m scripts.incident_drive --base-url $(API_URL) \
		--worker-metrics http://localhost:$(CELERY_METRICS_PORT)/metrics \
		--baseline 60 --outage 120 --recovery 60 \
		--down-cmd "$(INCIDENT_MAKE) incident-redis-down INCIDENT_MODE=$(INCIDENT_MODE)" \
		--up-cmd "$(INCIDENT_MAKE) incident-restore" \
		--out $(INCIDENT_OUT)
