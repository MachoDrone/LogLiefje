# LogLiefje

Collect host, GPU, container, and Nosana diagnostics on the affected Ubuntu host. Run this in Bash from a directory where the collector can write `mylog.txt`:

```bash
bash <(wget -qO- https://raw.githubusercontent.com/MachoDrone/LogLiefje/refs/heads/main/LogLiefje.sh)
```

The standard command collects and uploads the report. Append `--no-upload` to keep the report local or `--test` to route the Slack upload to the test channel. The default node-log excerpt includes startup and the last 48 hours. Append `--100` to include older retained history, subject to the report size limit.

Starting with v0.00.95, collection shows the current stage and elapsed time. During each node-log read, it reports bytes processed against the file size measured at the start, updating every five seconds. It reads only that initial byte range, so an active log cannot keep extending the scan. A read stops after 300 seconds in total or 60 seconds without forwarding bytes; qualification parsing and date filtering each have a separate 60-second limit. The collected portion remains in the report with an explicit coverage notice if reading fails, times out, or the file changes incompatibly. Recent errors may be missing from a partial read; do not treat a partial report as a complete history. Python is used for periodic byte progress; without it the bounded fallback reports start/end and its reduced verification coverage. These limits apply to the node-log stages, not the total collection/upload duration.

Collect on the affected host’s normal internet connection while the issue is occurring, and keep that connection unchanged during collection.

On a Docker host running Nosana inside Podman, the collector checks the node and its matching API proxy before the host bandwidth test. Read the DNS and API results for each container alongside the retained FRPC log. A skipped check gives the reason. The per-node qualification timeline shows the decision and speeds printed by the node at each observation. The same measurement can appear in several evaluations.

Starting with v0.00.93, the report also samples Host Manager DNS and HTTPS from the host and every detected running Nosana node container. The default is **six rounds, at least five seconds apart**. Each round starts the host and container checks concurrently; a slow round finishes before the next begins. Run the collector while the problem is occurring. The sampling phase normally adds about 25–30 seconds, and can take about 90 seconds when connections time out; the rest of collection takes additional time.

For a longer observation window, append these options to the same command:

```bash
bash <(wget -qO- "https://raw.githubusercontent.com/MachoDrone/LogLiefje/main/LogLiefje.sh?$(date +%s)") --network-samples=12 --network-interval=5
```

Both values accept integers from 1 to 30; the interval is seconds between round starts, with no overlapping rounds. Every sample retains its UTC timestamp, DNS addresses or error, HTTPS response status or transport error, and elapsed time. Failed samples remain visible even if later ones succeed. The container check records its Node.js and bundled Undici versions when available and uses a fresh Node process with `fetch`; the host uses the OS resolver and curl. These are different clients, and neither reproduces the running Nosana process's connection pool.

The HTTPS probe makes an unauthenticated GET to `https://host-manager.k8s.prd.nos.ci/`, verifies TLS, bypasses proxy settings, follows no redirects, and discards the response body. **HTTP 404 means that request reached an HTTPS responder; it does not establish authenticated Host Manager endpoint health.** HTTP responses such as 403 or 503 are reported separately from DNS failures and connection timeouts. No wallet signature or Authorization header is sent by these probes. The host curl probe stops bodies larger than 1 KiB and retains `CURL_BODY_LIMIT` alongside any received HTTP status.

Container sampling supports the Docker-wrapped Podman deployment discovered by this collector. Native/systemd and standalone Podman node discovery are not included. Missing tools, stopped containers and discovery limits produce explicit skipped/unavailable results; host samples can still run without a container match. Run on both affected hosts and identify whether they share one internet connection when forwarding the reports. `--no-upload` works with all sampling options.

Starting with v0.00.94, the report includes a driver and container-start diagnostic section. It compares the loaded NVIDIA driver with the installed module and packages, preserves raw `nvidia-smi` errors and exit codes, checks the persistence socket and services, and checks whether NVIDIA CDI host paths still exist. Checks run on the host and each detected running Docker-wrapped Podman instance. Recent NVIDIA package transactions and service/kernel logs help establish whether a driver update preceded the failure. Unavailable tools, permissions, unsupported CDI syntax and collection limits are reported explicitly. These checks do not restart services, regenerate CDI, load drivers or start test containers. Collect before reboot when possible to preserve a pending driver/library mismatch.

The latest retained Host Manager heartbeat and market-request error blocks are also captured before ordinary line shortening and log-budget trimming. Each excerpt keeps its timestamps and observed wallet identity, with credentials redacted. A bounded excerpt that cannot be complete is labeled as truncated. These priority diagnostics are reserved in the full report even when ordinary logs must be shortened. They do not replay authenticated requests, read wallet keys, or establish the server-side cause of a 403; use the timestamps and wallet/site mapping to correlate Nosana ingress logs. The Slack preview can still be shorter than the full report.

For each matched proxy, v0.00.92 shows the active node's IP addresses on their shared networks. It compares them with direct IPv4 and IPv6 DNS answers from inside FRPC, shows FRPC's normal lookup and any matching `/etc/hosts` entry, and checks that the HTTP response identifies the expected wallet. A successful HTTP check alongside `NXDOMAIN` and a matching hosts-file entry can explain why an API is reachable even when DNS has no record for the node.
