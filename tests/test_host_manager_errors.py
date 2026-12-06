"""Exercise only the error-capture fragment shipped in LogLiefje, with synthetic stdin."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


MAIN = Path(__file__).resolve().parents[1] / "LogLiefje.sh"
SOURCE = Path(os.environ.get("HOST_MANAGER_ERRORS_SOURCE", MAIN)).read_text()
FUNCTION = SOURCE.split("# BEGIN HOST MANAGER ERROR CAPTURE\n", 1)[1].split(
    "# END HOST MANAGER ERROR CAPTURE", 1
)[0]
STAMP = "2026-12-06T11:44:00.123456789Z"
WALLET = "FxYYXoDZb8yLSk161vHxos161saZ5hMVxuxB9WSCiXYK"


def lines(text, stamp=STAMP):
    return "".join(f"{stamp} stderr F {line}\n" for line in text.splitlines()).encode()


def report(raw, label="podman-gpu2/nosana-node"):
    with tempfile.TemporaryDirectory() as folder:
        output = Path(folder) / "selected.txt"
        proc = subprocess.run(
            ["bash", "-c", FUNCTION + '\n_ll_capture_host_manager_errors "$1" "$2"', "test", str(output), label],
            input=raw, capture_output=True, check=True,
        )
        selected = output.read_text()
    if proc.stderr:
        raise AssertionError(proc.stderr)
    if proc.stdout != raw:
        raise AssertionError("raw input was modified by the capture stage")
    return selected


class HostManagerErrorsTests(unittest.TestCase):
    def test_offset_timestamp_is_normalized_to_utc(self):
        raw = lines('Error requesting market: 403\nNode will restart in 60 seconds.\n',
                    '2026-12-06T06:44:19.294-05:00')
        result = report(raw)
        self.assertIn('Observed UTC: 2026-12-06T11:44:19.294000Z', result)
        self.assertIn('Boundary: next application status', result)
        self.assertNotIn('Node will restart in 60 seconds.', result)

    def test_complete_market_block_before_general_trimming(self):
        raw = lines(f"Wallet: {WALLET}\n" + "noise\n" * 10000)
        raw += lines("""========== ERROR ==========
Timestamp: 2026-12-06T11:44:00.123Z
Error Name: Error
Message: Error requesting market: <html>
<head><title>403 Forbidden</title></head>
<body>
access denied
</body></html>
Trace: Error: rejected at hostManager.js:29:19
===========================
Get support in our Discord Server. Join:
""")
        raw += lines("noise\n" * 10000)
        result = report(raw)
        self.assertIn(f"Wallet: {WALLET}", result)
        self.assertIn("Observed UTC: " + STAMP, result)
        self.assertIn("<body>\naccess denied\n</body></html>", result)
        self.assertIn("hostManager.js:29:19", result)
        self.assertIn("Boundary: error block delimiter", result)
        self.assertNotIn("Get support", result)
        self.assertLess(len(result), 2500)

    def test_latest_heartbeat_and_market_are_retained_independently(self):
        raw = lines("Ping failed: Error: Error sending heartbeat: old heartbeat\nRESTARTING\n")
        raw += lines("Error requesting market: old market\nRESTARTING\n")
        raw += lines('Ping failed: Error: Error sending heartbeat: "<html>\\n403 Forbidden\\n</html>"\n    at HostManager.sendHeartbeat (hostManager.js:100:19)\nRESTARTING\n', "2026-12-06T15:12:00Z")
        raw += lines("Error requesting market: latest market 403\nRESTARTING\n", "2026-12-06T15:13:00Z")
        result = report(raw)
        self.assertNotIn("old heartbeat", result)
        self.assertNotIn("old market", result)
        self.assertIn("<html>\n403 Forbidden\n</html>", result)
        self.assertIn("hostManager.js:100:19", result)
        self.assertIn("latest market 403", result)
        self.assertIn("2026-12-06T15:12:00Z", result)
        self.assertIn("2026-12-06T15:13:00Z", result)

    def test_cri_partials_ansi_and_no_wallet(self):
        raw = (f"{STAMP} stderr P \x1b[31mPing failed: Error: Error sending heart\n"
               f"{STAMP} stderr P beat: <html>\n"
               f"{STAMP} stderr F 403 Forbidden</html>\x1b[0m\n"
               f"{STAMP} stdout F RESTARTING\rSTARTING\n").encode()
        result = report(raw, "full-wrapper-name/full-inner-name")
        self.assertIn("Node: full-wrapper-name/full-inner-name", result)
        self.assertIn("Wallet: unavailable; use node label above", result)
        self.assertIn("Error sending heartbeat: <html>403 Forbidden</html>", result)
        self.assertNotIn("\x1b", result)

    def test_redacts_secrets_from_the_excerpt_not_the_pass_through(self):
        raw = lines("""Error requesting market: 403 Forbidden
Authorization: Bearer live-auth-secret
Cookie: session=cookie-secret
Set-Cookie: auth=second-cookie-secret
url=https://example.invalid/nodes/request-market?token=query-secret&session=unknown
request=/nodes/request-market?signature=relative-secret
password="quoted password secret"
token=token-secret
api_key: api-secret
private_key: [1, 2, 3, 4]
-----BEGIN PRIVATE KEY-----
PEM-SECRET-CONTENT
-----END PRIVATE KEY-----
===========================
""")
        result = report(raw)
        for secret in ["live-auth-secret", "cookie-secret", "second-cookie-secret", "query-secret", "relative-secret", "quoted password secret", "token-secret", "api-secret", "1, 2, 3, 4", "PEM-SECRET-CONTENT"]:
            self.assertNotIn(secret, result)
        self.assertIn("403 Forbidden", result)
        self.assertIn("https://example.invalid/nodes/request-market", result)
        self.assertIn("[REDACTED", result)

    def test_large_line_and_multiline_block_are_explicitly_bounded(self):
        raw = lines("Error requesting market: 403 " + "a" * 200000)
        raw += lines("\n".join("z" * 1000 for _ in range(200)))
        raw += lines("===========================")
        result = report(raw)
        self.assertIn("EXCERPT TRUNCATED: 64 KiB", result)
        self.assertIn("INPUT LINE TRUNCATED", result)
        self.assertLess(len(result.encode()), 67500)

    def test_quoted_multiline_and_json_escaped_credentials_are_redacted(self):
        raw = lines('Error requesting market: 403 Forbidden\n'
                    'token: "multi-line-secret-a\nmulti-line-secret-b"\n'
                    'json={\\"Authorization\\":\\"Bearer escaped-secret\\"}\\n403 Forbidden\n'
                    'url=/rpc?session=session-secret&other=query-secret\n'
                    '===========================')
        result = report(raw)
        for secret in ['multi-line-secret-a', 'multi-line-secret-b', 'escaped-secret', 'session-secret', 'query-secret']:
            self.assertNotIn(secret, result)
        self.assertIn('403 Forbidden', result)

    def test_wallet_switch_keeps_each_block_identity(self):
        other = "3VitCiNqscMnYX1FFfF7NdGd1u2t5LzvCHEMXaQMQxfN"
        raw = lines(f"Wallet: {WALLET}\nError requesting market: 403\nRESTARTING\nWallet: {other}\nPing failed: Error sending heartbeat: 403\nRESTARTING")
        result = report(raw)
        self.assertIn("--- market-request ---\nWallet: " + WALLET, result)
        self.assertIn("--- heartbeat ---\nWallet: " + other, result)

    def test_unframed_timestamp_and_unterminated_block_are_honest(self):
        raw = b"========== ERROR ==========\nTimestamp: 2026-12-06T15:00:00Z\nError Name: Error\nMessage: Error requesting market: 403 Forbidden\n<html>unfinished"
        result = report(raw)
        self.assertIn("Observed UTC: 2026-12-06T15:00:00Z", result)
        self.assertIn("end of retained log; block may be incomplete", result)
        self.assertIn("<html>unfinished", result)

    def test_unrelated_registry_403_is_not_a_host_manager_rejection(self):
        result = report(lines("Registry pull failed: 403 Forbidden\nRequesting image nosana/job-runtime:v0.3.7"))
        self.assertIn("No heartbeat or market-request error observed", result)
        self.assertNotIn("Registry pull failed", result)


if __name__ == "__main__":
    unittest.main()
