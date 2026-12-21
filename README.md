# TL-SG2226PE Prometheus and SNMP converter

This service reads the management interface of one TL-SG2226PE switch and exposes the same collected snapshot to Prometheus and SNMPv2c clients such as LibreNMS. It is a standalone, read-only, stateless service.

## Quick start

Copy [.env.example](.env.example) to `.env` and set your actual switch URL, username, password, and chosen read-only SNMP community. The example uses documentation-only IP addresses. Keep `.env` private.

### Docker Compose

```sh
docker compose up -d --build
```

The default endpoints on the Docker host are `http://HOST:9100/metrics` and `HOST:1161/udp`. The SNMP agent listens on UDP 161 inside the container. Set `SNMP_PUBLISH_HOST` to a dedicated host IP and `SNMP_PUBLISH_PORT=161` if UDP 161 is free on that address. Windows SNMP Service normally occupies UDP 161 on all local addresses. Set `HTTP_PUBLISH_PORT` if the HTTP port is already in use. To monitor another switch, run a separate container with its own configuration and a distinct SNMP endpoint.

### Kubernetes

Build and push the image to a registry your cluster can access. Replace the image field in `k8s/deployment.yaml` with that image. Create a Secret containing at least `SWITCH_URL`, `USERNAME`, `PASSWORD`, and `SNMP_COMMUNITY` using your credential file:

```sh
kubectl create secret generic tplink-switch-credentials --from-env-file=.env
kubectl apply -f k8s/deployment.yaml
```

The manifest supplies a Deployment and ClusterIP Service at `tplink-switch:9100/tcp` and `tplink-switch:161/udp` within the namespace. Change the service exposure to a reachable UDP endpoint, such as a LoadBalancer where available, when LibreNMS is outside the cluster. Kubernetes uses a single replica and a Recreate update strategy to avoid overlapping collectors. The readiness probe keeps the HTTP metrics endpoint routable during switch outages; `/readyz` independently reflects device availability.

### Release images

The GitHub Actions workflow runs the fixture-based tests before building and publishing AMD64 and ARM64 images to GitHub Container Registry. Push a tag (for example, `v0.1.0` or `20261221`) or publish a GitHub Release to trigger the workflow. The image receives the Git tag (normalized if it contains characters incompatible with Docker tags) and `latest`.

Once the first image is published, the versioned image can be pulled with:

```sh
docker pull ghcr.io/windoc/tl-sg2226pe_monitor:v0.1.0
```

The package's visibility may need to be set to Public in GitHub Packages before anonymous pulls work. The workflow authenticates using GitHub's built-in `GITHUB_TOKEN` and requires no switch credentials.

### Local Python

Python 3.13 and uv are recommended. Dependencies are locked in `uv.lock`.

```sh
uv sync --locked
uv run tplink-switch-converter
```

The local entrypoint reads `.env` by default. Values present in that file take precedence over process variables, including the Windows `USERNAME` environment variable. Pass `--no-env-file` for environment-only configuration. The container always uses environment-only configuration.

## Configuration

| Variable | Default | Description |
| --- | --- | --- |
| `SWITCH_URL` | Required | Switch web origin, e.g. `http://192.0.2.10` |
| `USERNAME`, `PASSWORD` | Required | Web credentials |
| `SNMP_COMMUNITY` | Required | Read-only community |
| `POLL_INTERVAL_SECONDS` | `300` | Collection start-to-start interval |
| `SNAPSHOT_MAX_AGE_SECONDS` | 1.2 × poll interval | Maximum accepted snapshot age |
| `HTTP_TIMEOUT_SECONDS` | `10` | Switch request timeout |
| `HTTP_LISTEN_HOST`, `HTTP_PORT` | `0.0.0.0`, `9100` | Metrics bind address/port |
| `SNMP_LISTEN_HOST`, `SNMP_PORT` | `0.0.0.0`, `161` | Internal SNMP bind address/port |
| `SWITCH_NAME` | Device's reported name | Override monitoring identity |
| `SNMP_SYS_OBJECT_ID` | `1.3.6.1.4.1.20408` | PySNMP agent enterprise identity. Override only with a verified appropriate OID. |

SNMPv2c communities are sent in plaintext. Restrict the reachable monitoring endpoints to trusted monitoring clients at the network layer. Web credentials are passed using the firmware-specific `securityEncode` login transform; tokens and credentials are never included in monitoring output. The switch's HTTP management protocol and SNMPv2c do not encrypt traffic.

## Collection and failure behavior

Every five minutes by default, the collector reuses a `SessionID` cookie to read:

- `MainRpm.htm`: identity, uptime, interface link state, speed and rates, and basic PoE power.
- `PortStatisticsRpm.htm`: overview good/bad RX/TX packet counters.
- `PoeConfigRpm.htm`: supply budget, consumption, remaining power, and 24 port electrical/status values.
- `PortStatisticsAllRpm.htm?port=<0..25>&token=<g_tid>`: 26 detailed interface statistics pages including packet categories, frame-size counts, pause and errors.

This is 29 data requests per successful cycle. Requests run sequentially with no overlapping cycles; the collector fetches `g_tid` from the landing page for the detail endpoint, reauthenticates on session expiration and retries transient read failures once. Prometheus and SNMP do not initiate switch requests. Both read the last complete snapshot with per-source freshness checks.

`/healthz` indicates the converter's process is serving HTTP. `/readyz` returns 503 until a fresh primary snapshot exists. `/metrics` remains accessible when the switch is down, exposes `tplink_switch_up 0` and omits unavailable switch metrics. The SNMP listener remains bound but stops responding when primary switch data is unavailable. A partial source failure removes only its dependent data and is visible in `tplink_source_up`. Availability recovers on the next successful collection.

## Prometheus metrics

Use [prometheus.example.yaml](prometheus.example.yaml) as a scrape configuration example. Metrics use the `tplink_` prefix and physical port number 1–26. Only the copper ports 1–24 expose PoE metrics. Most counters have `direction="rx"` or `"tx"` and a category.

| Metric | Description |
| --- | --- |
| `tplink_switch_up`, `tplink_source_up` | Collector and source health |
| `tplink_source_last_success_timestamp_seconds` | Last successful source read |
| `tplink_switch_info`, `tplink_switch_uptime_seconds` | Identity/configuration and physical uptime |
| `tplink_port_admin_up`, `tplink_port_oper_up` | Interface state |
| `tplink_port_speed_bits_per_second` | Negotiated link speed |
| `tplink_port_receive_bits_per_second`, `tplink_port_transmit_bits_per_second` | Rates reported by the switch, converted from kbit/s |
| `tplink_port_packets_total` | Overview good count and detailed unicast/multicast/broadcast/pause counts |
| `tplink_port_packet_errors_total` | Overview bad count and detailed error categories |
| `tplink_port_frame_size_packets_total` | Counts in separate frame-size categories (not a cumulative histogram) |
| `tplink_port_estimated_receive_bytes_total`, `tplink_port_estimated_transmit_bytes_total` | Synthetic cumulative octets |
| `tplink_poe_power_watts`, `tplink_poe_voltage_volts`, `tplink_poe_current_amperes` | Per-port measurements |
| `tplink_poe_budget_watts`, `tplink_poe_consumption_watts`, `tplink_poe_remaining_watts` | Supply figures |
| `tplink_poe_port_enabled`, `tplink_poe_port_priority`, `tplink_poe_port_class` | Per-port PoE configuration and device class |
| `tplink_poe_port_delivery_status` | Firmware state: 0 unpowered, 1 starting, 2 delivering, 3 overload, 4 short, 5 nonstandard PD, 6 overvoltage, 7 undervoltage, 8 hardware fault, 9 overtemperature |

Unknown values are omitted. PoE priority follows the switch's raw values (0 high, 1 middle, 2 low). Some detailed packet categories overlap, so query individual categories rather than summing all categories as a total. For example, `tplink_port_packets_total{category="good"}` is the device's overview packet count.

### Estimated traffic octets

The switch supplies current RX/TX rates, not exact cumulative byte counters. The collector estimates per-port cumulative bytes by integrating adjacent rate samples. For a constant 80 Mbps over 300 seconds the estimated increase is 3 GB. Traffic bursts and changes between polls can be missed. Decreasing the upstream polling interval improves temporal resolution; Prometheus and LibreNMS can keep five-minute polling independently. Prometheus's rate gauges retain the device's direct measurements.

The agent exposes the approximate byte totals as IF-MIB Counter64 and Counter32 values. Accumulation starts from zero after each container restart, skips invalid or missing intervals, and tracks discontinuities. The container needs no persistent storage. Hardware packet counters are exposed as reported; SNMP wraps values to the appropriate counter width.

## SNMP and LibreNMS

The SNMP agent supports read-only SNMPv2c GET, GETNEXT, GETBULK and standard lexicographic walks. SET requests are rejected. Use the converter's reachable IP/hostname and published UDP port. Docker Compose defaults to UDP 1161 on the host; Kubernetes Service defaults to UDP 161.

| OID subtree | MIB and data |
| --- | --- |
| `1.3.6.1.2.1.1` | SNMPv2-MIB system identity and physical switch uptime |
| `1.3.6.1.2.1.2` | IF-MIB 26 stable rows, admin/oper state, speed and 32-bit counters |
| `1.3.6.1.2.1.31.1.1` | IF-MIB interface names, high-capacity octet and packet counters, discontinuities |
| `1.3.6.1.2.1.10.7` | EtherLike-MIB supported duplex and receive FCS errors |
| `1.3.6.1.2.1.105` | POWER-ETHERNET-MIB class, priority, status and supply power (integer watts) |
| `1.3.6.1.4.1.11863.6.56` | TP-Link PoE global and per-port measurements for LibreNMS native PoE discovery, using the published TPLINK-POWER-OVER-ETHERNET-MIB |

The standard per-port PoE table uses group 1 and indices 1–24. Its priority ranks map from firmware high/middle/low to standard critical/high/low. The TP-Link compatibility table additionally exposes per-port power, current, voltage, limit, class and delivery status in the native vendor MIB units. The system description includes the JetStream PoE compatibility marker so LibreNMS can select that profile and discover its native per-port PoE data and global power sensors. The interface descriptions follow `gigabitEthernet 1/0/N`; physical ifIndex and ifName remain stable. Unsupported objects, including unverified counters, are omitted from the SNMP walk. `sysUpTime` represents the physical switch uptime reported by `MainRpm.htm` (`运行时间`), advanced by elapsed time since the last successful read. Interface changes and counter discontinuities use the same uptime clock. A converter restart marks the synthetic counter discontinuity while preserving physical uptime. The default agent identity uses the PySNMP enterprise OID and includes the actual model/firmware in `sysDescr`.

References: [IF-MIB](https://www.rfc-editor.org/rfc/rfc2863), [EtherLike-MIB](https://www.rfc-editor.org/rfc/rfc3635), [POWER-ETHERNET-MIB](https://www.rfc-editor.org/rfc/rfc3621), [LibreNMS detection](https://docs.librenms.org/Developing/os/Initial-Detection/).

Verify with Net-SNMP tools using your chosen community:

```sh
snmpget -v2c -c "$SNMP_COMMUNITY" CONVERTER_HOST 1.3.6.1.2.1.2.1.0
snmpwalk -v2c -c "$SNMP_COMMUNITY" CONVERTER_HOST 1.3.6.1.2.1.2.2.1.2
snmpbulkwalk -v2c -c "$SNMP_COMMUNITY" CONVERTER_HOST 1.3.6.1.2.1.31.1.1
snmpwalk -v2c -c "$SNMP_COMMUNITY" CONVERTER_HOST 1.3.6.1.2.1.105
```

For the default Docker Compose publication, replace `CONVERTER_HOST` with `udp:HOST:1161`. Add the endpoint to LibreNMS as SNMPv2c, select your community, and confirm interface discovery and graph generation. If the host has a firewall, allow inbound UDP traffic to the published port from the poller's network. If using a Kubernetes virtual IP that cannot answer ICMP, configure the monitored device's availability checks appropriately so SNMP reachability represents device availability.

## Development verification

Synthetic HTML fixtures are in `tests/fixtures`. Run regression tests with:

```sh
uv run python -m unittest discover -s tests -v
```

The project constraints are recorded in [AGENTS.md](AGENTS.md).

## License

[MIT License](LICENSE).
