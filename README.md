# RepoUniqueNormalisedIdentifier — FastAPI Managed API scaffold

A minimal, **parity-complete** FastAPI scaffold for the Pellerex Managed API Service product.
It satisfies the same platform contract as the .NET/Go/Node minimal scaffolds, so the generic
provisioning chain runs against it with no special-casing.

## What you get

- **FastAPI + uvicorn** on port **<port-number>** (`uvicorn app.main:app --host 0.0.0.0 --port <port-number>`).
- Health routes at the **root**: `/health/startup`, `/health/live`, `/health/ready` (no `/api`),
  answering `Healthy` (200) or `Unhealthy` (503) from a health test that runs once a minute
  (`app/health_tester.py`) and writes one log line per test; calls to them write no request line.
  A new app has nothing to test: give the tester a `HealthCheck` in `app/main.py`'s lifespan for
  what the app cannot work without.
- A database check at `/health/database`, beside the health routes and not one of them
  (`app/database_check.py`). Each call signs in to the database `DbConnectionString` names and
  sends one `SELECT 1`, within 5 seconds, and answers `{"database": "reached"}` (200),
  `{"database": "not-reached"}` (503), or `{"database": "none"}` (200) when the app has no
  connection string; why a check failed goes in one log line. The health test does not run it, so
  a database that is down never takes the app out of traffic or restarts it. Pellerex's move job
  asks it before it moves the app to its other cloud. It uses Microsoft's SQL Server driver,
  `mssql-python`, whose three system libraries the Dockerfile installs.
- A sample router (`/v1/hello`, `/v1/echo`) with Pydantic request/response models.
- Config via **pydantic-settings** (env + `config.{env}.json`), validated at boot (fail fast).
- Every reply, health and error replies included, carries `Cache-Control: no-store`.
- The websites whose browser pages may call the app are listed in `cors_allowed_origins`
  (`config.{env}.json`, or `CORS_ALLOWED_ORIGINS` as a JSON list). There are none by default and
  none in qualityassurance, staging and production, so the app sends no origin headers. A listed
  website may use any method and header, never with the browser's cookies.
- Secrets read from the **CSI tmpfs file mount** via `secrets_dir` — never env vars, never etcd.
- Telemetry via the first-party **`azure-monitor-opentelemetry`** distro: a request record for
  every call, none dropped by sampling, with no query text and none for the health routes, and
  records of the app's outgoing calls, also with no query text, but none of the distro's own calls
  to its settings address. Every record names the app as its cloud role (`app/telemetry.py`).
- Traces and log lines to the shard's node collector over OTLP gRPC when the shard names one
  (`OTEL_EXPORTER_OTLP_ENDPOINT`, from the chart's `nodeCollectorEndpoint`, empty by default):
  each request, each outgoing call, over HTTP and to the database, and each line of the `app`
  logger, every one naming the app and its environment (`app/node_collector.py`). With no address
  the app sends no OTLP.
- **Structured logging** (Serilog parity, all stdlib): JSON console + daily-rolling
  `log-<date>.log`/`.json` files + App Insights (the distro exports the `app` logger) —
  enriched with service name/version/environment and a per-request `X-Correlation-Id`.
- Multi-stage **`python:3.12-slim`** Dockerfile (builder venv → clean slim runtime), non-root.
- Helm chart (`Deployment`+`Service`+`serviceaccount`) whose Kubernetes checks take a pod out of
  traffic after two failed health tests and restart it after five, with pod/container
  hardening: read-only root FS, dropped capabilities, `runAsNonRoot`, seccomp `RuntimeDefault`,
  and no service account token in the pod (`automountServiceAccountToken: false`). A pod that
  stops waits 15 seconds first (`preStop`), so the calls it holds finish with their records, and
  has up to 2 minutes in all to leave (`terminationGracePeriodSeconds: 120`).
  There is no `Ingress`: ProxyApi is the only front door to the product.
- CI pipeline: `pip install` → `pip-audit` → unit tests with coverage → docker build → push.

## Layout

```
app/                 FastAPI app: main.py, config.py (Settings + Secrets), telemetry.py,
                     node_collector.py (traces and log lines to the shard's node collector),
                     node_collector_records.py (what each of them carries there, and its limits),
                     request_operation.py (the request's name on them),
                     logging_config.py (JSON console + rolling file sinks),
                     middleware.py (correlation id + request log + no-store), routers/
config.{env}.json    Per-env config (carries the tokenised App Insights connection string)
tests/               pytest: routes, config validation, secret-from-tmpfs read
acceptance-tests/    black-box tests of the running app, with packages and pytest settings of their
                     own; no part of the app or its image
infrastructure/      Helm chart, secret-provider-class-{env}.yaml (and in aws/, the same for an app
                     that runs on AWS), azure-containers-pipelines.yml
start/               run-local.sh, run-docker.sh, setup-secrets.sh
Dockerfile           multi-stage python:3.12-slim
requirements.txt     pinned runtime deps
```

## Run locally

```bash
./start/setup-secrets.sh          # seeds ~/.pellerex/secrets/<product>/ from secrets.example (one file per secret)
./start/run-local.sh              # http://127.0.0.1:<port-number> — reads secrets from the local mount (prod parity)
curl http://127.0.0.1:<port-number>/health/ready
```

Swagger is at `http://localhost:<port-number>/docs` on your own computer only; `app/main.py` says how to show it elsewhere.

## Run in Docker

```bash
./start/run-docker.sh
curl http://127.0.0.1:<port-number>/health/ready
```

## Test

```bash
pip install -r requirements-dev.txt
pytest -q
pip-audit --strict --requirement requirements.txt
```

The build runs these tests with coverage in the Dockerfile's `unit-tests` stage and keeps the
results as the `test-coverage` artifact; a failing test stops the build before the image is built.

## Acceptance Tests

`acceptance-tests/` holds the app's acceptance tests: black-box tests that call the running app over HTTP, as any client does, and never load its code. They have packages and pytest settings of their own, so nothing they use reaches the app or its image, and `pytest` at the root still runs the unit tests in `tests/` alone.

- **The machinery is one package.** `pellerex-testing`, Pellerex's testing library for Python, holds in its acceptance part the client the tests call the app with, set-up and tear-down, the program that runs the tests, the checks every run makes, and the adapter that writes the result file. `acceptance-tests/requirements.in` pins its version and names the feed it comes from; moving to a new version changes that one number, and `requirements.txt` is made again from it with the command at the top of the file. A test file takes it with `from pellerex_testing.acceptance import make_client`. The package's code and its own tests live in the `pellerex.ecosystem.sdk.testing.python` repository.
- **Every test has a type.** Mark it `@pytest.mark.release`, `@pytest.mark.acceptance`, or both. Release tests are the only ones that ever run against a deployed copy, so they must be safe on live: light, and touching only data they create. Acceptance tests run only against a local copy. A test with no type, or with a mark nobody declared, makes the run an error.
- **Every test has a name of its own.** The result file keeps a test by its name alone, so two tests with one name, even in different files, make the run an error.
- **Run a set** against a running copy of the app, with Python 3.12 or later installed:
  ```bash
  acceptance-tests/run.sh --type Acceptance --target http://localhost:<port-number> --out result.json
  ```
  It ends with 0 when every test passed, 1 when a test failed, and 2 when the run itself broke. The result file holds every test with every request it sent and every response it got, with secrets taken out. It installs the pack's packages first, into a folder of the run's own that goes when it ends, since the adapter comes in the package; when they cannot be installed, the run ends with 2 and pip's errors, and no result file.
- **Call the app** with `make_client()`, using paths without a leading slash, such as `v1/hello`. When the run has a credential, a folder of files named in `ACCEPTANCE_TESTS_CREDENTIALS`, the client sends it.
- **Set-up and tear-down.** Name each record a test creates with `name_record("kind")`, create it through the app's API, and register how to remove it with `remove_after_test(name, lambda api: api.delete(...))`. Tear-down removes it after the test, even when the test fails. A record it could not remove fails the test, and the run's result names it, so it can be found by the run's id and removed by hand.
- **Examples** are in `acceptance-tests/examples`: one Release test, one Acceptance test, and one of both.
- **`standup.yaml`** tells the stand-up tool how to start this app in a container for a local run.

## Logging (Serilog parity)

Structured logging via the **stdlib `logging` module** (no extra dependencies), fanned out to
three sinks like the .NET scaffold's Serilog:

1. **Console** — JSON to stdout (always; collected by the platform). uvicorn's lifecycle logs
   flow through the same sinks; its plain access log is replaced by one structured request
   line per request. The Azure SDK's own loggers write their warnings and errors only.
2. **Files** — daily-rolling `log-<date>.log` (text) + `log-<date>.json` (JSON) under
   `log_file_directory` (default `logs` locally, `/var/log/app` in-cluster on a writable
   `emptyDir`), pruned after `log_retention_days`.
3. **Azure Application Insights** — `configure_azure_monitor` attaches the first-party OTel
   exporter to the `app` logger, so every `app.*` record also lands in App Insights
   (in-process, no collector).

On a shard that names a node collector, every `app.*` record also goes there, or only there when
there is no connection string, with the same text, level and fields as in App Insights. There, a
request's own span, each of its lines and each of its outgoing calls also carry the request's name
as `RequestOperation`: its method and route, such as `GET /v1/orders/{id}`, never the address as it
was called. At most 50 records go in one call, and a long text is cut (32,768
bytes for a line's text or an error's stack, 4,096 for any other value) and ends in `[cut]`. A
collector that does not answer slows and fails no request: when too many records wait, the oldest
are dropped.

Every record carries `service.name` / `service.version` / `deployment.environment`. Every
request has a correlation id: an inbound `X-Correlation-Id` is taken as sent when it is at most
128 characters of ASCII letters, digits, hyphens, underscores and dots, and any other, or none,
is replaced with a new UUID. The id is always echoed on the response, and every record written
while the request is served carries it as `CorrelationId`, in every sink. The reply to a request
that fails and the record of its error carry it too.

Settings precedence: env var (`LOG_LEVEL`,
`LOG_FILE_ENABLED`, `LOG_FILE_DIRECTORY`, `LOG_RETENTION_DAYS`) > `config.{env}.json` > default.

## Config & secrets

| Concern | Source | Notes |
|---|---|---|
| Config | env vars + `config.{ENVIRONMENT}.json` | `ENVIRONMENT` is required; validated at boot |
| App Insights connection string | `config.{env}.json` token | `<azure-app-insights-connection-string-in-{env}>` |
| Node collector address | `OTEL_EXPORTER_OTLP_ENDPOINT`, from the chart's `nodeCollectorEndpoint` | empty by default: no OTLP; on AWS `http://customer-apps-collector.monitoring:4317` |
| Secret material (e.g. DB) | CSI tmpfs file mount (`/mnt/secrets-store`) | one file per secret, read via `secrets_dir`; never env |

`secret-provider-class-{env}.yaml` names the Key Vault and the vault secrets the app reads,
never their values. EngineeringOps fills in both when it makes the app; the list of secrets is
Environment, a starter secret it puts in every vault, and DbConnectionString when a database is
made with the app. An app made without a vault does not mount these files, so it reads no vault
secret. `aws/secret-provider-class-{env}.yaml` lists the same secrets for an app that runs on AWS:
they come from AWS Secrets Manager, in files with the same names. No secret value ever lands in the
repo, image, config, etcd, or process environment.

## Tokens

`RepoUniqueNormalisedIdentifier`, `RepoUniqueIdentifier`, `<marketplace-product-id>`,
`<{env}-namespace>`, `<{env}-keyvault-name>`, `<secret-provider-class-enabled>`,
`<azure-app-insights-connection-string-in-{env}>`, `<target-branch>`, `<identity-id>`,
`<tenant-id>` are substituted at `InstallRepoTemplate`. The container **port is the
`<port-number>` token**, provisioned platform-wide.
