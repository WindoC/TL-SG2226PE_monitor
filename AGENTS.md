# TL-SG2226PE monitoring converter

## Project scope

- Follow the project scope and behavior documented in `README.md`.
- Build a standalone monitoring service for one TL-SG2226PE switch per container, deployable using both Docker and Kubernetes.
- Keep the container stateless. Estimated octet counters and collector state are held in memory. No persistent volume is required.
- Use one authenticated background collector and a shared snapshot for both Prometheus and SNMP. The default collection, Prometheus scrape and LibreNMS polling interval is 300 seconds. Collection intervals must be configurable.

## Switch data collection

- Read `SWITCH_URL`, `USERNAME`, and `PASSWORD` from runtime configuration. Use an ignored `.env` file for local credentials.
- The firmware's `cryp.js` implements a proprietary `securityEncode` routine misleadingly named `hex_md5`; apply the browser-equivalent transform before posting credentials to `/logon.cgi`. Retain the returned `SessionID` cookie and obtain `g_tid` for token-dependent GET requests.
- Collect `MainRpm.htm`, `PortStatisticsRpm.htm`, `PoeConfigRpm.htm`, and `PortStatisticsAllRpm.htm?port=<0..25>&token=<g_tid>` for all physical ports.
- Use stable physical port indices 1–26. Ports 1–24 support PoE, with two SFP uplinks. Respect the reported port count and exclude reserved array entries.
- Requests must be read-only after login. Do not reset ports, clear counters, or modify any switch configuration.
- Never log or disclose credentials, encoded passwords, session cookies or tokens. Keep real configuration, private reference scripts and captured device data outside version control and container build context. Use synthetic fixtures and documentation-only addresses in repository files.

## Monitoring interfaces

- Expose Prometheus metrics at `/metrics` on TCP port 9100, with standard units and explicit metric types. Raw firmware traffic-rate values are kbit/s; main-page PoE power values use tenths of a watt.
- Expose a read-only SNMPv2c agent with a configurable community and GET, GETNEXT, GETBULK support. The container and Kubernetes Service use UDP 161. Docker Compose publishes UDP 1161 on the host by default to coexist with the Windows SNMP Service, and the published address and port are configurable. Support the standard system, IF-MIB, applicable EtherLike-MIB and POWER-ETHERNET-MIB objects.
- Also expose verified TPLINK-POWER-OVER-ETHERNET-MIB objects for LibreNMS JetStream PoE discovery. Preserve physical ifIndex and ifName; use a JetStream-compatible ifDescr and identify the compatibility in sysDescr without assigning a fabricated TP-Link model OID.
- Expose physical uptime from `MainRpm.htm` as SNMP sysUpTime in TimeTicks, advancing from the last successful sample. Track interface changes and counter discontinuities on the same physical uptime clock, including a stateless converter restart.
- The switch provides measured traffic rates and packet counters. Generate approximate cumulative octet counters by integrating valid measured rates over elapsed time, document the approximation, and expose Counter64 and compatible Counter32 representations. Handle resets, discontinuities and unavailable intervals. Never invent missing counters or vendor OIDs.
- If the physical switch becomes unreachable, expose collector health to Prometheus and stop responding via SNMP once the device data is unavailable. Suppress stale telemetry, retry authentication as needed and recover automatically. Preserve independent source health for partial page failures.

## Verification

- Verify authentication, page parsing and all 26 interfaces against the actual device. Verify PoE readings for the 24 supported ports.
- Validate Prometheus exposition, SNMP walks and LibreNMS discovery and polling, including interface identity, link state, counters, PoE, restart and unavailable-device behavior.
- Use synthetic data for fixtures and examples, and follow the project scope.
