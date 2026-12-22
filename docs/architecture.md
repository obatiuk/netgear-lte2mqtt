# Architecture

Read when: modifying module responsibilities, startup or shutdown lifecycle, dynamic topic resolution, session recovery,
or deployment layout.

## Repository Layout

```text
├── deploy/
│   ├── .env.full.example      # Complete environment variable template
│   ├── .env.minimal.example   # Minimal required environment variable template
│   ├── Dockerfile             # Multi-stage rootless Python 3.14 container build
│   └── docker-compose.yml     # Self-contained consumer Compose example (ghcr.io image + Mosquitto)
├── docs/
│   ├── TODO.md                # Open tasks and backlog
│   └── architecture.md        # Architecture, layout, and lifecycle reference
├── src/netgear_lte2mqtt/
│   ├── main.py                # CLI --healthcheck gate, config bootstrap, signal handlers
│   ├── app.py                 # MonitorApp: polling loop, topic placeholders, state logging, readiness file
│   ├── config.py              # Config: strict env parsing, bounds/placeholder validation, secret masking
│   ├── modem_client.py        # ModemClient: eternalegypt wrapper with session-expiry re-authentication
│   └── mqtt_client.py         # MqttClient: MQTT v5 connection backoff, TLS/auth, Last Will, JSON publish
└── tests/
    ├── conftest.py            # Shared pytest fixtures and randomized string helpers
    ├── integration/           # Standalone opt-in E2E tests and Compose/Mosquitto resources
    └── netgear_lte2mqtt/      # 1:1 unit test mirror of src/netgear_lte2mqtt/
```

## Runtime Data Flow & Lifecycle

```text
main.py ──► get_config() ──► MonitorApp.run()
  ├── touch /tmp/healthcheck
  ├── dynamic MQTT_TOPIC: ModemClient.login/get_status ──► validate & MqttClient.set_topic ──► connect (CONNACK)
  ├── static MQTT_TOPIC:  MqttClient.connect (CONNACK) ──► ModemClient.login (non-fatal on failure)
  ├── poll loop: ModemClient.get_status() ──► MqttClient.publish_status() (QoS 1, retain)
  └── finally: unlink /tmp/healthcheck ──► publish "{}" (wait + confirm) ──► disconnect ──► loop_stop
```

- **Startup & Topic Placeholders**: When `MQTT_TOPIC` contains `{model}` or `{serial_number}`,
  [app.py](../src/netgear_lte2mqtt/app.py) queries the modem (up to `3` interruptible attempts), validates placeholder
  values (rejecting empty strings, whitespace, and `MQTT` wildcards/separators via `validate_mqtt_topic()`), and updates
  the `MQTT` Last Will topic before connecting to the broker. The prefetched status is reused for the first publish
  unless broker connection delays reach `MQTT_PUBLISH_INTERVAL`, in which case it is discarded in favor of a fresh
  poll. Static topics connect to `MQTT` first and tolerate an unreachable modem at startup by publishing `{}` until
  recovery.
- **`MQTT` Connection & Reconnect**: [mqtt_client.py](../src/netgear_lte2mqtt/mqtt_client.py) connects with
  `clean_start=True` and waits for broker `CONNACK` (raced with `MQTT_CONNECTION_TIMEOUT` and shutdown signals),
  aborting and retrying with backoff on refused, timed-out, or pre-`CONNACK` disconnects rather than assuming a `TCP`
  socket implies an active session. Before automatic reconnects, `_on_pre_connect()` clears queued unacknowledged
  `QoS 1` publishes so stale telemetry is never replayed.
- **Session Recovery**: `eternalegypt` can return unauthenticated or empty fields without raising when the modem web
  session expires; [modem_client.py](../src/netgear_lte2mqtt/modem_client.py) checks `session.userrole` (falling back
  to `wire_connected` on failover models or core fields on non-failover models), logs at `DEBUG`, re-authenticates once,
  and retries the poll inside the same cycle while catching operational `eternalegypt`, network, timeout, and
  `UnicodeDecodeError` failures (malformed modem `HTTP` bodies) without masking unexpected programming bugs.
- **Stale-State Protection**: Consumers never read stale telemetry across failures:
  1. Unreachable modem polls publish retained `{}` without expiry (first failure logged at `WARNING`, consecutive
     failures at `DEBUG`).
  2. Graceful `SIGINT`/`SIGTERM` shutdowns synchronously publish retained `{}` without expiry, verify publish
     acknowledgement via `is_published()` before reporting success, and flush `DISCONNECT`.
  3. Broker-side `MQTT` Last Will publishes retained `{}` without expiry on unexpected disconnects, while live telemetry
     carries `MQTT` v5 `MessageExpiryInterval` (`3x` `MQTT_PUBLISH_INTERVAL`) so stale readings expire if both the
     daemon and Last Will fail.
  4. While the `MQTT` session is inactive, [mqtt_client.py](../src/netgear_lte2mqtt/mqtt_client.py) skips `QoS 1`
     publishes to avoid unbounded offline queue growth and discards any unacked `QoS 1` backlog before reconnecting.

For telemetry `JSON` fields and environment variables, see [README.md](../README.md) and
[.env.full.example](../deploy/.env.full.example).
