# Monitoring and metrics

The API exposes an optional Prometheus text-exposition endpoint at `GET /metrics`.
It is disabled by default (opt-in). Enable it by setting `METRICS_ENABLED=true` in
`api/.env` (or the service environment) and restarting the API. No extra Python
dependency is needed; the endpoint uses the standard library text format.

## Authentication and safety

- With `METRICS_TOKEN` unset, the enabled endpoint is readable by any client that
  can reach the API (bind the API to loopback/Tailscale or set the token).
- With `METRICS_TOKEN` set, scrapers send `Authorization: Bearer <token>` or
  `X-Metrics-Token: <token>`. The comparison is constant-time. Ordinary pet and
  desktop tokens (`DORF_API_TOKEN`, `DORF_CLIENT_TOKENS`) are not accepted as
  metrics tokens unless the same secret is explicitly configured as
  `METRICS_TOKEN`.
- The endpoint exposes counts, aggregates, and fixed labels only. It never emits
  prompts, answers, context, dead-letter payloads, error messages, or tokens.
- When Redis is unavailable the endpoint still returns HTTP 200 with
  `dorf_metrics_redis_up 0`, static API/version metrics, and `NaN` for unknown
  Redis-backed gauges. `/api/health` is unchanged and remains the readiness probe.

## Environment

| Variable | Default | Purpose |
|---|---|---|
| `METRICS_ENABLED` | `false` | Set to `true`, `1`, `yes`, or `on` to expose `/metrics`. |
| `METRICS_TOKEN` | unset | Optional bearer/`X-Metrics-Token` secret for scraping. |
| `DORF_ADMIN_TOKEN` | unset | Dedicated token for `/api/admin/*` (separate from metrics and pet tokens). |

## Metrics reference

All metrics use the `dorf_` prefix and Prometheus gauge format.

| Metric | Labels | Meaning |
|---|---|---|
| `dorf_api_info` | `version`, `git_sha` | API build metadata (value `1`). |
| `dorf_api_uptime_seconds` | | Process uptime. |
| `dorf_contract_schema_version` | | Shared contract schema version. |
| `dorf_metrics_redis_up` | | `1` when Redis ping succeeds, `0` otherwise. |
| `dorf_redis_latency_ms` | | Last Redis ping latency when available. |
| `dorf_queue_depth` | `queue` | Depth for each contract queue (`NaN` when Redis is down). |
| `dorf_queue_limit` | `queue` | Configured queue limit (`NaN` when unbounded/unknown). |
| `dorf_worker_ready` | `queue` | Worker readiness heartbeat present (`1`/`0`). |
| `dorf_worker_heartbeat_age_seconds` | `queue` | Age of the latest worker heartbeat (`NaN` when absent). |
| `dorf_dead_letter_count` | `queue` | Dead-letter queue depths. |
| `dorf_dead_letters_total` | | Total dead letters. |
| `dorf_requests_recorded` | | Requests in the bounded history window. |
| `dorf_request_stage_count` | `stage` | Retained request-history entries by stage. |
| `dorf_request_result_count` | `result_status` | Retained entries by result status. |
| `dorf_request_tts_count` | `tts_status` | Retained entries by TTS status (including `tts_failed`). |
| `dorf_request_duration_seconds_count` / `_sum` | | Count and total of recorded request durations. |
| `dorf_tts_provider_ready` | `provider` | TTS ready marker present (`1`/`0`). |
| `dorf_tts_provider_error` | `provider` | TTS error marker active (`1`/`0`). |
| `dorf_tts_error_markers` | | Current bounded per-request pet TTS error markers. |
| `dorf_avatar_state` | `state` | Active avatar state marker (value `1`). |
| `dorf_avatar_active` | | `1` when the avatar is not idle. |
| `dorf_voice_stop_markers` | | Current voice stop-before watermark markers. |
| `dorf_discord_heartbeat_present` | `bot` | Discord heartbeat present (`1`/`0`). |
| `dorf_discord_heartbeat_age_seconds` | `bot` | Age of the latest Discord heartbeat. |

## Prometheus scrape example

```yaml
scrape_configs:
  - job_name: dorf-api
    metrics_path: /metrics
    scheme: http
    authorization:
      type: Bearer
      credentials_file: /etc/prometheus/dorf_metrics_token
    static_configs:
      - targets: ["127.0.0.1:8100"]
    scrape_interval: 15s
    scrape_timeout: 5s
```

When the API is reachable only through Tailscale Serve or a reverse proxy, point
the target at that private address and keep the token in a protected file.
Prefer loopback or Tailscale exposure rather than a public listener.

## Example alert rules

```yaml
groups:
  - name: dorf-api
    rules:
      - alert: DorfMetricsRedisDown
        expr: dorf_metrics_redis_up == 0
        for: 2m
        labels:
          severity: critical
        annotations:
          summary: "DORF API cannot reach Redis"
      - alert: DorfRequiredWorkerMissing
        expr: >
          dorf_worker_ready{queue=~"response_queue|response_android_queue|response_desktop_queue|pet_check_queue"} == 0
        for: 1m
        labels:
          severity: critical
        annotations:
          summary: "DORF reply worker {{ $labels.queue }} is not heartbeating"
      - alert: DorfQueueNearFull
        expr: >
          dorf_queue_limit > 0 and
          (dorf_queue_depth / dorf_queue_limit) >= 0.8
        for: 5m
        labels:
          severity: warning
        annotations:
          summary: "DORF queue {{ $labels.queue }} is above 80% capacity"
      - alert: DorfDeadLettersGrowing
        expr: increase(dorf_dead_letters_total[30m]) > 0
        labels:
          severity: warning
        annotations:
          summary: "DORF dead-letter queues are receiving failed jobs"
      - alert: DorfTtsProviderError
        expr: dorf_tts_provider_error == 1
        for: 5m
        labels:
          severity: warning
        annotations:
          summary: "DORF TTS provider {{ $labels.provider }} is reporting errors"
      - alert: DorfRequestFailures
        expr: dorf_request_result_count{result_status=~"failed|cancelled"} > 0
        for: 10m
        labels:
          severity: info
        annotations:
          summary: "Recent DORF requests include failures or cancellations"
      - alert: DorfDiscordHeartbeatMissing
        expr: dorf_discord_heartbeat_present == 0
        for: 2m
        labels:
          severity: warning
        annotations:
          summary: "DORF Discord bot {{ $labels.bot }} heartbeat missing"
```

## Dashboard suggestions

Useful panels for a Grafana dashboard built from the same scrape job:

- Queue depth vs. limit per queue (`dorf_queue_depth` / `dorf_queue_limit`).
- Required worker readiness and heartbeat age (`dorf_worker_ready`,
  `dorf_worker_heartbeat_age_seconds`).
- Dead-letter counts by queue and total (`dorf_dead_letter_count`,
  `dorf_dead_letters_total`).
- Request stage/result/TTS outcome mixes and average duration
  (`dorf_request_stage_count`, `dorf_request_result_count`,
  `dorf_request_tts_count`, `dorf_request_duration_seconds_sum` / `_count`).
- TTS provider readiness/error markers and request marker counts.
- API uptime and build info; Redis up/latency; Discord heartbeat presence/age.
- Avatar and voice activity markers (`dorf_avatar_state`, `dorf_avatar_active`,
  `dorf_voice_stop_markers`).

## Admin API relationship

For ad-hoc inspection, `/api/admin/*` (gated by `DORF_ADMIN_TOKEN`) exposes queue
depths, bounded redacted dead-letter samples, bounded requeue/purge actions, and a
non-secret configuration/persona summary. Admin calls emit `admin.audit` log lines
and never log payload content or tokens. See `api/README.md` for endpoint details.
