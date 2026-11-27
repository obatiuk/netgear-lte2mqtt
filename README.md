# netgear-lte2mqtt

[![CI](https://github.com/obatiuk/netgear-lte2mqtt/actions/workflows/release.yml/badge.svg)](../../actions)
[![Release](https://img.shields.io/github/v/tag/obatiuk/netgear-lte2mqtt?label=release)](../../releases)
[![Python 3.14](https://img.shields.io/badge/python-3.14-blue.svg)](https://www.python.org/)
[![Ruff](https://img.shields.io/badge/code%20style-ruff-000000.svg)](https://github.com/astral-sh/ruff)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

> [!NOTE]
> **Disclaimer:** This project was originally built by hand and now includes AI-generated updates, fixes, and
> improvements. Every change is supervised and tested by a human.

Lightweight service that polls a Netgear LTE modem and publishes its status telemetry to an MQTT broker, making live
connection state, active failover path, data usage, and signal health easy to consume from shell scripts,
[Home Assistant](https://www.home-assistant.io/), dashboards, and automations.

Because it runs standalone next to your MQTT broker and talks to the modem from a single place, your backup scripts and
monitoring tools can read internet status straight from MQTT even when Home Assistant is stopped - while also avoiding
the single-session login conflicts that happen when multiple tools poll the modem's web interface directly.

## Table of Contents

Read straight through from top to bottom for a first-time setup, or jump to any section:

- [Supported Modems & Published Status](#supported-modems--published-status)
- [Quick Start](#quick-start)
- [Use Cases](#use-cases)
  - [Use Case 1: Pause Backups While on Cellular Data](#use-case-1-pause-backups-while-on-cellular-data)
  - [Use Case 2: Home Assistant Monitoring, Dashboard &
    Auto-Restart](#use-case-2-home-assistant-monitoring-dashboard--auto-restart)
    - [1. Add the Modem Device to `configuration.yaml`](#1-add-the-modem-device-to-configurationyaml)
    - [2. Build a Modem & Internet Status Dashboard](#2-build-a-modem--internet-status-dashboard)
    - [3. Automated Wired Modem Restart in Node-RED](#3-automated-wired-modem-restart-in-node-red)
  - [Use Case 3: Internet Status Metrics in Prometheus &
    Grafana](#use-case-3-internet-status-metrics-in-prometheus--grafana)
    - [1. Expose MQTT Metrics with Telegraf](#1-expose-mqtt-metrics-with-telegraf)
    - [2. Add Telegraf to Prometheus](#2-add-telegraf-to-prometheus)
    - [3. Build Panels in Grafana](#3-build-panels-in-grafana)
- [Advanced Configuration](#advanced-configuration)
- [Acknowledgments](#acknowledgments)
- [License](#license)

## Supported Modems & Published Status

Supported models (via [eternalegypt](https://github.com/amelchio/eternalegypt)):

- `LB1120`
- `LB1121`
- `LB2120`
- `LM1200`
- `Nighthawk M1 (MR1100)`
- `Nighthawk M2 (MR2100)`

Every 60 seconds, the service publishes a retained JSON message to `netgear-lte2mqtt/state`:

```json
{
  "model": "LM1200",
  "serial_number": "SN0000000000",
  "wire_connected": true,
  "mobile_connected": false,
  "upstream": "WAN",
  "connection_text": "4G",
  "connection_type": "IPv4",
  "current_nw_service_type": "LTE",
  "current_ps_service_type": "LTE",
  "register_network_display": "LTE Carrier",
  "roaming": false,
  "radio_quality": 85,
  "rx_level": -92,
  "tx_level": -50,
  "current_band": "LTE B4",
  "cell_id": 1234567,
  "usage": 45219840
}
```

The fields you will use most often:

- `wire_connected` and `mobile_connected`: True or false flags showing whether your primary wired internet and cellular
  backup connection are active.
- `upstream`: Which connection is carrying your internet traffic right now (such as `WAN` / `Wired` normally, or `LTE`
  / `Mobile` during an outage).
- `register_network_display` and `current_ps_service_type`: Your cellular carrier name and network type (such as LTE).
- `radio_quality` and `rx_level`: Cellular signal quality (0 to 100%) and signal strength (in dBm).
- `usage`: Cellular data used in your current billing cycle, measured in bytes.

If the modem cannot be reached, or if `netgear-lte2mqtt` stops or crashes, the topic is automatically cleared to `{}` so
your scripts and dashboards immediately see that status is unavailable instead of trusting outdated numbers. Getting
this feed running on your network only takes a couple of minutes.

## Quick Start

**Prerequisites:**

- A supported Netgear LTE modem reachable on your local network (default IP is `192.168.5.1`) and its admin web
  password. *(If your Netgear modem runs in Bridge or IP-Passthrough mode ahead of your router, make sure your router
  can reach `192.168.5.1` on its WAN port.)*
- [Docker](https://www.docker.com/) (or [Podman](https://podman.io/)) and an MQTT broker such as
  [Mosquitto](https://mosquitto.org/). If you do not have an MQTT broker yet,
  [deploy/docker-compose.yml](deploy/docker-compose.yml) starts both Mosquitto and `netgear-lte2mqtt` together.

**Setup:**

1. **Get your modem credentials**: Check the sticker on the bottom of your modem for its IP address and admin web
   password.
2. **Create a `.env` file** (see [deploy/.env.minimal.example](deploy/.env.minimal.example)):

```ini
MODEM_HOST=192.168.5.1
MODEM_PASSWORD=<your_admin_password>
MQTT_HOST=<mqtt_host>
```

3. **Run the container**:

```bash
docker run -d \
  --name netgear-lte2mqtt \
  --restart unless-stopped \
  --env-file .env \
  ghcr.io/obatiuk/netgear-lte2mqtt:latest
```

Once `netgear-lte2mqtt/state` is live on your broker, you can use it in backup scripts, Home Assistant,
[Node-RED](https://nodered.org/), or [Prometheus](https://prometheus.io/) and [Grafana](https://grafana.com/) right
away.

## Use Cases

### Use Case 1: Pause Backups While on Cellular Data

Even "unlimited" cellular backup plans enforce strict high-speed data caps, so the last thing you want during a wired
internet outage is an automated backup uploading gigabytes over cellular - especially if your backup script shuts down
Home Assistant first to take clean database snapshots.

**Prerequisites:** `mosquitto_sub` (from the `mosquitto-clients` package) and [`jq`](https://jqlang.org/) installed on
the machine running your backup script.

Add this check to the top of your backup script (such as [Restic](https://restic.net/),
[Borg](https://www.borgbackup.org/), or [Rclone](https://rclone.org/)):

```bash
if mosquitto_sub -h <mqtt_host> -t netgear-lte2mqtt/state -C 1 -W 5 2>/dev/null \
  | jq -e '.wire_connected == true' >/dev/null 2>&1; then
  echo "Wired internet active, starting backup..."
else
  echo "On cellular backup or status unavailable, skipping backup."
  exit 0
fi
```

If your home has failed over to cellular, the modem is unreachable, the service is stopped, or the MQTT broker is down,
the check safely skips the upload until wired internet is back.

Beyond backup scripts, the same MQTT message can power a full internet status page and automatic modem recovery in Home
Assistant.

### Use Case 2: Home Assistant Monitoring, Dashboard & Auto-Restart

Whether you are setting up internet monitoring from scratch or replacing Home Assistant's old built-in Netgear LTE
integration, reading from MQTT gives you live updates, accurate unavailable states if the modem goes offline, and zero
login conflicts with your other tools.

**Prerequisites:**

- **For the device and dashboard (Steps 1 and 2)**: Home Assistant connected to the same MQTT broker (using the
  built-in MQTT integration), plus access to edit `configuration.yaml`.
- **For automatic modem restarts (Step 3, optional)**: Node-RED connected to Home Assistant (via the
  [Home Assistant WebSocket](https://zachowj.github.io/node-red-contrib-home-assistant-websocket/) integration), plus a
  way to reboot your modem locally while the internet is out:
  - **Local smart plug (easiest, works with any ISP modem)**: Plug your wired cable or fiber modem into a smart plug
    that works over your local network (Zigbee, Z-Wave, Matter, or local Wi-Fi such as [ESPHome](https://esphome.io/)
    or [Tasmota](https://tasmota.github.io/docs/) - avoid cloud-only plugs, since they cannot toggle without internet).
    Leave the Netgear LTE modem on wall or UPS power so cellular backup stays online while the wired modem reboots, or
    put it on a second smart plug if you also want a way to power-cycle it remotely.
  - **Remote software reboot (no smart plug needed)**: Many wired modems and routers - as well as the Netgear LTE modem
    itself - also let you trigger a reboot over your local network through their web admin page, SSH, or a small script
    called from Home Assistant or Node-RED.

> [!TIP]
> **Replacing Home Assistant's built-in Netgear LTE integration?** Delete the old Netgear LTE entry under **Settings ->
> Devices & services** *before* reloading MQTT entities, and set `default_entity_id` below to match your existing
> entity IDs (for example `binary_sensor.netgear_lm1200_wire_connected`). Home Assistant will keep all of your past
> history and data-usage graphs without creating duplicate `_2` entities.

#### 1. Add the Modem Device to `configuration.yaml`

Assuming a standard Home Assistant setup with a single `configuration.yaml` file, add the `mqtt:` block below. All
seven sensors group neatly under a single **Netgear LTE Modem** device page with a **Visit** link to
`http://192.168.5.1`:

```yaml
mqtt:
  binary_sensor:
    - name: "Wired Internet"
      unique_id: "netgear_lte_wired_internet"
      default_entity_id: "binary_sensor.wired_internet"
      state_topic: "netgear-lte2mqtt/state"
      value_template: >-
        {{ 'ON' if value_json.get('wire_connected') is sameas true
           else ('OFF' if value_json.get('wire_connected') is sameas false else none) }}
      availability: &modem_availability
        - topic: "netgear-lte2mqtt/state"
          value_template: "{{ 'online' if value_json is mapping and 'wire_connected' in value_json else 'offline' }}"
      device_class: connectivity
      device: &modem_device
        identifiers:
          - "netgear_lte_modem"
        name: "Netgear LTE Modem"
        manufacturer: "Netgear"
        model: "LTE Failover Modem"
        configuration_url: "http://192.168.5.1"

    - name: "Cellular Backup"
      unique_id: "netgear_lte_cellular_backup"
      default_entity_id: "binary_sensor.cellular_backup"
      state_topic: "netgear-lte2mqtt/state"
      value_template: >-
        {{ 'ON' if value_json.get('mobile_connected') is sameas true
           else ('OFF' if value_json.get('mobile_connected') is sameas false else none) }}
      availability: *modem_availability
      device_class: connectivity
      device: *modem_device

  sensor:
    - name: "Cellular Data Usage"
      unique_id: "netgear_lte_cellular_data_usage"
      default_entity_id: "sensor.cellular_data_usage"
      state_topic: "netgear-lte2mqtt/state"
      value_template: >-
        {{ (value_json.get('usage') | float(0) / 1048576) | round(2)
           if value_json.get('usage') is not none else none }}
      availability: *modem_availability
      device_class: data_size
      unit_of_measurement: "MiB"
      state_class: total_increasing
      device: *modem_device

    - name: "Internet Upstream"
      unique_id: "netgear_lte_upstream"
      default_entity_id: "sensor.internet_upstream"
      state_topic: "netgear-lte2mqtt/state"
      value_template: "{{ value_json.get('upstream') }}"
      availability: *modem_availability
      entity_category: diagnostic
      device: *modem_device

    - name: "Cellular Network"
      unique_id: "netgear_lte_network"
      default_entity_id: "sensor.cellular_network"
      state_topic: "netgear-lte2mqtt/state"
      value_template: "{{ value_json.get('current_ps_service_type') }}"
      availability: *modem_availability
      entity_category: diagnostic
      device: *modem_device

    - name: "Cellular Signal Quality"
      unique_id: "netgear_lte_radio_quality"
      default_entity_id: "sensor.cellular_signal_quality"
      state_topic: "netgear-lte2mqtt/state"
      value_template: "{{ value_json.get('radio_quality') if value_json.get('radio_quality') is number else none }}"
      availability: *modem_availability
      unit_of_measurement: "%"
      state_class: measurement
      entity_category: diagnostic
      device: *modem_device

    - name: "Cellular Signal Strength"
      unique_id: "netgear_lte_rx_level"
      default_entity_id: "sensor.cellular_signal_strength"
      state_topic: "netgear-lte2mqtt/state"
      value_template: "{{ value_json.get('rx_level') if value_json.get('rx_level') is number else none }}"
      availability: *modem_availability
      device_class: signal_strength
      unit_of_measurement: "dBm"
      state_class: measurement
      entity_category: diagnostic
      device: *modem_device
```

In Home Assistant, click **Developer Tools -> YAML -> Manually configured MQTT entities** and your new modem device is
ready to put on a dashboard.

#### 2. Build a Modem & Internet Status Dashboard

Using built-in Home Assistant cards, you can put together a single status panel that shows:

- **Two live connection tiles** at the top so you can see right away whether wired internet and cellular backup are
  connected.
- **A 24-hour connectivity timeline** in the middle so brief overnight ISP dropouts are easy to spot even after they
  recover.
- **Modem and cellular details** at the bottom for the active upstream path, cellular network type, billing-cycle data
  usage, and signal strength.

What the card looks like in Home Assistant's dark theme:

![Home Assistant Internet & Cellular Failover Dashboard](docs/images/sample-ha-dashboard.png)

Paste this into **Edit Dashboard -> Add Card -> Manual**:

```yaml
type: vertical-stack
cards:
  - type: grid
    columns: 2
    square: false
    cards:
      - type: tile
        entity: binary_sensor.wired_internet
        name: Wired Internet
      - type: tile
        entity: binary_sensor.cellular_backup
        name: Cellular Backup
  - type: history-graph
    title: 24h Connectivity History
    hours_to_show: 24
    entities:
      - entity: binary_sensor.wired_internet
        name: Wired Internet
      - entity: binary_sensor.cellular_backup
        name: Cellular Backup
  - type: entities
    title: Modem & Cellular Telemetry
    entities:
      - entity: sensor.internet_upstream
        name: Active Upstream
      - entity: sensor.cellular_network
        name: Cellular Network
      - entity: sensor.cellular_data_usage
        name: Cellular Data Usage
      - entity: sensor.cellular_signal_quality
        name: Cellular Signal Quality
      - entity: sensor.cellular_signal_strength
        name: Cellular Signal Strength
```

Seeing an outage on a dashboard is helpful, and having your setup fix a frozen modem on its own is even better.

#### 3. Automated Wired Modem Restart in Node-RED

Cable and fiber modems occasionally freeze up until someone unplugs them and plugs them back in. If your wired modem is
plugged into a local smart plug, this simple four-step flow will power-cycle it automatically whenever your primary
internet stays offline for 5 minutes:

![Automated Wired Modem Restart Flow in Node-RED](docs/images/sample-node-red-restart-flow.png)

How it works from left to right:

1. **Watch wired internet**: Starts a 5-minute countdown as soon as your wired internet disconnects. If the connection
   recovers on its own before the 5 minutes are up (or if status temporarily goes unavailable), the countdown cancels
   itself automatically.
2. **Turn the modem plug off**: Cuts power to the smart plug feeding your cable or fiber modem.
3. **Wait 10 seconds**: Gives the modem's power supply a moment to fully discharge.
4. **Turn the modem plug back on**: Restores power so the wired modem boots back up, reconnects to your ISP, and takes
   traffic back from cellular backup. *(If you reboot your modem with a local command or script instead of a smart
   plug, just replace the two plug steps with your reboot action.)*

To try it out, copy the flow below into **Node-RED Menu -> Import -> Clipboard**. Right after importing, the three blue
Home Assistant nodes will show an orange warning triangle (`Invalid properties: - server`) because every Node-RED
installation has its own unique server ID - just double-click each blue node, pick your Home Assistant **Server** and
smart plug entity, click **Done**, and click **Deploy**:

```json
[
  {
    "id": "wired_internet_off_5m",
    "type": "server-state-changed",
    "name": "Wired Internet off for 5m",
    "version": 6,
    "outputs": 2,
    "exposeAsEntityConfig": "",
    "entities": {
      "entity": ["binary_sensor.wired_internet"],
      "substring": [],
      "regex": []
    },
    "outputInitially": false,
    "stateType": "str",
    "ifState": "off",
    "ifStateType": "str",
    "ifStateOperator": "is",
    "outputOnlyOnStateChange": true,
    "for": "5",
    "forType": "num",
    "forUnits": "minutes",
    "ignorePrevStateNull": false,
    "ignorePrevStateUnknown": false,
    "ignorePrevStateUnavailable": false,
    "ignoreCurrentStateUnknown": false,
    "ignoreCurrentStateUnavailable": false,
    "outputProperties": [
      {
        "property": "payload",
        "propertyType": "msg",
        "value": "",
        "valueType": "entityState"
      }
    ],
    "x": 180,
    "y": 120,
    "wires": [["wired_modem_plug_off"], []]
  },
  {
    "id": "wired_modem_plug_off",
    "type": "api-call-service",
    "name": "Turn modem plug OFF",
    "version": 7,
    "debugenabled": false,
    "action": "switch.turn_off",
    "floorId": [],
    "areaId": [],
    "deviceId": [],
    "entityId": ["switch.wired_modem_plug"],
    "labelId": [],
    "data": "",
    "dataType": "jsonata",
    "mergeContext": "",
    "mustacheAltTags": false,
    "outputProperties": [],
    "queue": "none",
    "blockInputOverrides": true,
    "domain": "switch",
    "service": "turn_off",
    "x": 440,
    "y": 120,
    "wires": [["wired_modem_wait_10s"]]
  },
  {
    "id": "wired_modem_wait_10s",
    "type": "delay",
    "name": "Wait 10s",
    "pauseType": "delay",
    "timeout": "10",
    "timeoutUnits": "seconds",
    "rate": "1",
    "nbRateUnits": "1",
    "rateUnits": "second",
    "randomFirst": "1",
    "randomLast": "5",
    "randomUnits": "seconds",
    "drop": false,
    "allowrate": false,
    "outputs": 1,
    "x": 660,
    "y": 120,
    "wires": [["wired_modem_plug_on"]]
  },
  {
    "id": "wired_modem_plug_on",
    "type": "api-call-service",
    "name": "Turn modem plug ON",
    "version": 7,
    "debugenabled": false,
    "action": "switch.turn_on",
    "floorId": [],
    "areaId": [],
    "deviceId": [],
    "entityId": ["switch.wired_modem_plug"],
    "labelId": [],
    "data": "",
    "dataType": "jsonata",
    "mergeContext": "",
    "mustacheAltTags": false,
    "outputProperties": [],
    "queue": "none",
    "blockInputOverrides": true,
    "domain": "switch",
    "service": "turn_on",
    "x": 880,
    "y": 120,
    "wires": [[]]
  }
]
```

If you prefer tracking your network in a dedicated observability stack - or do not run Home Assistant at all - you can
feed the exact same MQTT topic into Prometheus and Grafana.

### Use Case 3: Internet Status Metrics in Prometheus & Grafana

Bringing your modem's status into [Prometheus](https://prometheus.io/) and [Grafana](https://grafana.com/) lets you
chart ISP outages, cellular signal trends, and monthly data usage over months or years right alongside the rest of your
server and network metrics.

Because Prometheus collects numbers by pulling them from a web page (`/metrics`) rather than listening to MQTT
directly, you run a lightweight bridge in between. Tools like
[mqtt2prometheus](https://github.com/hikhvar/mqtt2prometheus) or
[Telegraf](https://www.influxdata.com/time-series-platform/telegraf/) both handle this job - the example below uses
Telegraf because it turns `true` and `false` connection flags into `1` and `0` numbers out of the box and automatically
clears stale metrics when the modem goes offline.

**Prerequisites:**

- An existing [Prometheus](https://prometheus.io/) and [Grafana](https://grafana.com/) setup (with Prometheus already
  added as a data source in Grafana).
- [Telegraf](https://www.influxdata.com/time-series-platform/telegraf/) installed on your machine or run in Docker on a
  host that can reach both your MQTT broker and Prometheus.

#### 1. Expose MQTT Metrics with Telegraf

Save the configuration below as `telegraf.conf` and replace `<mqtt_host>` with your MQTT broker's IP address or
hostname (uncomment `username` and `password` if your broker requires login). If you already run Telegraf on your
system, drop this file into `/etc/telegraf/telegraf.d/netgear-lte.conf` and restart the Telegraf service instead:

```toml
[[inputs.mqtt_consumer]]
  servers = ["tcp://<mqtt_host>:1883"]
  topics = ["netgear-lte2mqtt/state"]
  # username = "<mqtt_username>"
  # password = "<mqtt_password>"
  data_format = "json_v2"

  [[inputs.mqtt_consumer.json_v2]]
    measurement_name = "netgear_lte"

    [[inputs.mqtt_consumer.json_v2.tag]]
      path = "model"
      optional = true

    [[inputs.mqtt_consumer.json_v2.tag]]
      path = "serial_number"
      optional = true

    [[inputs.mqtt_consumer.json_v2.field]]
      path = "wire_connected"
      type = "int"
      optional = true

    [[inputs.mqtt_consumer.json_v2.field]]
      path = "mobile_connected"
      type = "int"
      optional = true

    [[inputs.mqtt_consumer.json_v2.field]]
      path = "roaming"
      type = "int"
      optional = true

    [[inputs.mqtt_consumer.json_v2.field]]
      path = "radio_quality"
      type = "int"
      optional = true

    [[inputs.mqtt_consumer.json_v2.field]]
      path = "rx_level"
      type = "int"
      optional = true

    [[inputs.mqtt_consumer.json_v2.field]]
      path = "tx_level"
      type = "int"
      optional = true

    [[inputs.mqtt_consumer.json_v2.field]]
      path = "usage"
      rename = "usage_bytes"
      type = "int"
      optional = true

[[outputs.prometheus_client]]
  listen = ":9273"
  metric_version = 2
  expiration_interval = "2m"
  collectors_exclude = ["gocollector", "process"]
```

If you are running Telegraf in Docker, start the container from the same folder as `telegraf.conf`:

```bash
docker run -d \
  --name netgear-lte-telegraf \
  --restart unless-stopped \
  -p 9273:9273 \
  -v ./telegraf.conf:/etc/telegraf/telegraf.conf:ro \
  telegraf:latest
```

After a few seconds, open `http://<telegraf_host>:9273/metrics` in your browser to confirm you see `netgear_lte_*`
lines before moving on to Prometheus.

#### 2. Add Telegraf to Prometheus

Add a scrape job for Telegraf's port `9273` under `scrape_configs` in your `prometheus.yml` and reload Prometheus:

```yaml
scrape_configs:
  - job_name: "netgear-lte"
    static_configs:
      - targets: ["<telegraf_host>:9273"]
```

#### 3. Build Panels in Grafana

In Grafana, create a new dashboard using your Prometheus data source. Every metric below automatically carries `model`
and `serial_number` labels from your modem:

| Metric                         | Values               | Suggested Grafana Visualization                             |
| ------------------------------ | -------------------- | ----------------------------------------------------------- |
| `netgear_lte_wire_connected`   | `1` = up, `0` = down | **State timeline** or **Stat** tile for wired internet      |
| `netgear_lte_mobile_connected` | `1` = up, `0` = down | **State timeline** showing when cellular backup is active   |
| `netgear_lte_roaming`          | `1` = yes, `0` = no  | **Stat** tile or alert when roaming onto partner towers     |
| `netgear_lte_radio_quality`    | `0` to `100` (%)     | **Gauge** or **Time series** for cellular signal quality    |
| `netgear_lte_rx_level`         | dBm (e.g. `-92`)     | **Time series** for cellular signal strength over time      |
| `netgear_lte_tx_level`         | dBm (e.g. `-50`)     | **Time series** for cellular transmit power                 |
| `netgear_lte_usage_bytes`      | Bytes                | **Stat** or **Time series** (unit: **Data -> bytes (IEC)**) |

If the modem becomes unreachable or `netgear-lte2mqtt` stops, the empty `{}` message leaves those optional fields blank
and Telegraf's 2-minute expiration timer drops the metrics automatically - so Grafana shows a clean gap instead of
repeating outdated numbers. If you change `MQTT_PUBLISH_INTERVAL` below, adjust `expiration_interval` to at least twice
your polling interval so metrics do not expire between updates.

## Advanced Configuration

See [deploy/.env.full.example](deploy/.env.full.example) for a complete template with all optional settings:

- `MQTT_TOPIC`: `MQTT` topic to publish status, supports `{model}` and `{serial_number}` placeholders (default:
  `netgear-lte2mqtt/state`)
- `MQTT_PUBLISH_INTERVAL`: Seconds between polls, minimum `1` (default: `60`)
- `MQTT_PORT`: Broker port (default: `1883`)
- `MQTT_CLIENT_ID`: Client identifier, max 64 chars (default: `netgear-lte2mqtt`)
- `MQTT_USERNAME`: Broker username (default: empty)
- `MQTT_PASSWORD`: Broker password, requires `MQTT_USERNAME` (default: empty)
- `MQTT_CONNECTION_TIMEOUT`: Broker connection timeout in seconds, minimum `5` (default: `60`)
- `MQTT_MAX_RETRIES`: Startup connection retries, `0` for unlimited (default: `5`)
- `MQTT_TLS`: Enable `TLS` (`true`/`false`, default: `false`)
- `MQTT_VALIDATE_CERT`: Verify broker `TLS` certificate (`true`/`false`, default: `false`)
- `MQTT_CA_CERT_PATH`: Path to custom `CA` certificate file (default: empty, uses system `CA`s)
- `LOG_LEVEL`: Logging verbosity, case-insensitive (`DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`; default: `INFO`)

> [!NOTE]
> To monitor multiple modems, run one container per modem with a unique `MODEM_HOST`, `MQTT_CLIENT_ID`, and
> `MQTT_TOPIC`. For example:
> - Dynamic placeholders: `MQTT_TOPIC=netgear-lte2mqtt/{model}/state` or `netgear-lte2mqtt/{serial_number}/state`
> - Separate static paths: `MQTT_TOPIC=netgear-lte2mqtt/primary/state` and `MQTT_TOPIC=netgear-lte2mqtt/secondary/state`

## Acknowledgments

Thanks to Anders Melchiorsen ([@amelchio](https://github.com/amelchio)) for creating and maintaining the
[eternalegypt](https://github.com/amelchio/eternalegypt) library that powers communication with the Netgear modem.

## License

[MIT](LICENSE)
