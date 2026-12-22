import email.message
import html as html_lib
import http.server
import io
import json
import logging
import os
import pathlib
import socket
import socketserver
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

import endpoint_monitor_watchdog as w

NOW = 1800000000
FINGERPRINT = "sha256:" + "a" * 64
GOOD = w.observation(True, "fresh")
BAD = w.observation(False, "http-network-error")


def timestamp(value):
    return w.datetime.datetime.fromtimestamp(value, w.UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def payload(now=NOW):
    return {"enabled": True, "deliveryEnabled": True, "readAt": timestamp(now), "configurationRevision": 1,
            "configurationFingerprint": FINGERPRINT,
            "execution": {"state": "fresh", "freshUntil": timestamp(now + 120), "expectedIntervalSeconds": 60,
                          "lastRun": {"enabled": True, "scheduledAt": timestamp(now - 60), "startedAt": timestamp(now - 50),
                                      "completedAt": timestamp(now - 49), "targetCount": 20, "phaseErrors": 0, "deliveriesFailed": 0,
                                      "configurationRevision": 1, "configFingerprint": FINGERPRINT, "failedProbes": 3}}}


class EvaluationTests(unittest.TestCase):
    def test_scheduler_delay_and_execution_duration_remain_distinct(self):
        data = payload()
        data["execution"]["lastRun"]["runId"] = "12345678-1234-4234-8234-123456789abc"
        result = w.evaluate(data, NOW)
        self.assertEqual(result.get("schedulerDelayMilliseconds"), 10000)
        self.assertEqual(result.get("durationMilliseconds"), 1000)
        self.assertEqual(result.get("startedAt"), timestamp(NOW - 50))
        self.assertEqual(result.get("runId"), "12345678-1234-4234-8234-123456789abc")
        self.assertEqual(result.get("configurationRevision"), 1)

    def test_worker_payload_cannot_supply_observer_timings(self):
        data = payload()
        data["execution"]["lastRun"].update(timeoutPhase="dns", firstTimeoutMilliseconds=250, tcpMilliseconds=11)
        self.assertEqual(w.evaluate(data, NOW), w.evaluate(payload(), NOW))

    def test_target_failures_do_not_mean_scheduler_failure(self):
        self.assertTrue(w.evaluate(payload(), NOW)["healthy"])

    def test_local_clock_ages_a_response_claiming_fresh(self):
        data = payload()
        data["readAt"] = timestamp(NOW + 120)
        self.assertEqual(w.evaluate(data, NOW + 120)["reason"], "run-stale")

    def test_disabled_errors_clocks_and_configuration(self):
        cases = [(["enabled"], False, "monitor-disabled"), (["deliveryEnabled"], False, "delivery-disabled"),
                 (["execution", "lastRun", "phaseErrors"], 1, "monitor-phase-error"),
                 (["execution", "lastRun", "deliveriesFailed"], 1, "monitor-delivery-error"),
                 (["execution", "lastRun", "completedAt"], timestamp(NOW + 31), "run-clock-invalid"),
                 (["readAt"], timestamp(NOW - 31), "response-clock-invalid"),
                 (["execution", "freshUntil"], timestamp(NOW + 999), "run-cadence-invalid"),
                 (["execution", "lastRun", "targetCount"], 0, "no-targets"),
                 (["configurationRevision"], 2, "configuration-not-observed"),
                 (["configurationFingerprint"], "sha256:" + "b" * 64, "configuration-not-observed"),
                 (["execution", "lastRun"], None, "run-unobserved")]
        for keys, value, reason in cases:
            data = payload()
            target = data
            for key in keys[:-1]:
                target = target[key]
            target[keys[-1]] = value
            with self.subTest(keys=keys):
                self.assertEqual(w.evaluate(data, NOW)["reason"], reason)

    def test_malformed_json_shapes_fail_closed(self):
        for data in (None, [], {}, {"enabled": True, "deliveryEnabled": True}, {"enabled": True, "deliveryEnabled": True, "readAt": "today"}):
            with self.subTest(data=data):
                self.assertFalse(w.evaluate(data, NOW)["healthy"])
        data = payload()
        data["execution"]["lastRun"]["phaseErrors"] = False
        self.assertEqual(w.evaluate(data, NOW)["reason"], "status-schema-invalid")
        data = payload()
        data["configurationFingerprint"] = None
        data["execution"]["lastRun"]["configFingerprint"] = None
        self.assertEqual(w.evaluate(data, NOW)["reason"], "status-schema-invalid")


class StateTests(unittest.TestCase):
    def advance(self, state, result, at):
        return w.advance(state, result, at)[0]

    def test_failure_recovery_deduplication_and_stable_retry_id(self):
        state = self.advance(w.initial_state(), BAD, NOW)
        self.assertIsNone(state["pending"])
        state = self.advance(state, BAD, NOW + 60)
        event = state["pending"]
        self.assertEqual(event["kind"], "PROBLEM")
        state = self.advance(state, BAD, NOW + 120)
        self.assertEqual(state["pending"]["id"], event["id"])
        w.acknowledge(state, event, NOW + 120)
        state = self.advance(state, BAD, NOW + 180)
        self.assertIsNone(state["pending"])
        state = self.advance(state, GOOD, NOW + 240)
        self.assertIsNone(state["pending"])
        state = self.advance(state, GOOD, NOW + 300)
        self.assertIsNone(state["pending"])
        for at in (360, 420, 480, 540):
            state = self.advance(state, GOOD, NOW + at)
        self.assertEqual(state["pending"]["kind"], "RECOVERY")
        w.acknowledge(state, state["pending"], NOW + 540)
        self.assertIsNone(state["incident"])

    def test_recovery_before_delivery_becomes_one_outage_summary(self):
        state = self.advance(w.initial_state(), BAD, NOW)
        state = self.advance(state, BAD, NOW + 60)
        state = self.advance(state, GOOD, NOW + 120)
        for at in (180, 240, 300, 360, 420):
            state = self.advance(state, GOOD, NOW + at)
        self.assertEqual(state["pending"]["kind"], "RECOVERY")
        self.assertIsNone(state["pending"]["incident"]["problemSentAt"])
        self.assertIn("outage summary", w.mail_message(config(), state["pending"]).get_body(preferencelist=("plain",)).get_content())

    def test_rapid_manual_runs_do_not_cross_threshold_and_gaps_reset_counts(self):
        state = self.advance(w.initial_state(), BAD, NOW)
        unchanged, changed = w.advance(state, BAD, NOW + 5)
        self.assertFalse(changed)
        self.assertEqual(unchanged, state)
        state = self.advance(state, BAD, NOW + 181)
        self.assertEqual(state["failures"], 1)
        self.assertIsNone(state["incident"])
        with self.assertRaises(w.WatchdogError):
            w.advance(state, GOOD, NOW)

    def test_hourly_reminders_and_daily_heartbeats(self):
        state = self.advance(w.initial_state(), BAD, NOW)
        state = self.advance(state, BAD, NOW + 60)
        w.acknowledge(state, state["pending"], NOW + 60)
        state = self.advance(state, BAD, NOW + 3600)
        self.assertIsNone(state["pending"])
        state = self.advance(state, BAD, NOW + 3660)
        self.assertEqual(state["pending"]["kind"], "REMINDER")
        state = self.advance(w.initial_state(), GOOD, NOW)
        state = self.advance(state, GOOD, NOW + 60)
        self.assertEqual(state["pending"]["kind"], "HEARTBEAT")
        w.acknowledge(state, state["pending"], NOW + 60)
        state = self.advance(state, GOOD, NOW + 86400)
        self.assertIsNone(state["pending"])
        state = self.advance(state, GOOD, NOW + 86460)
        self.assertEqual(state["pending"]["kind"], "HEARTBEAT")

    def test_new_failure_cancels_pending_recovery(self):
        state = self.advance(w.initial_state(), BAD, NOW)
        state = self.advance(state, BAD, NOW + 60)
        w.acknowledge(state, state["pending"], NOW + 60)
        state = self.advance(state, GOOD, NOW + 120)
        for at in (180, 240, 300, 360, 420):
            state = self.advance(state, GOOD, NOW + at)
        self.assertEqual(state["pending"]["kind"], "RECOVERY")
        state = self.advance(state, BAD, NOW + 480)
        self.assertIsNone(state["pending"])
        self.assertIsNone(state["incident"]["recoveredAt"])

    def test_flapping_preserves_incident_and_first_worst_last_evidence(self):
        state = self.advance(w.initial_state(), w.evaluate(payload(), NOW), NOW)
        failure = w.observation(False, "run-stale", ageSeconds=240, schedulerDelayMilliseconds=200000)
        state = self.advance(state, failure, NOW + 120)
        state = self.advance(state, failure, NOW + 180)
        identity = state["incident"]["id"]
        w.acknowledge(state, state["pending"], NOW + 180)
        for at in (240, 300, 360):
            state = self.advance(state, GOOD, NOW + at)
        state = self.advance(state, dict(failure, ageSeconds=600), NOW + 420)
        self.assertEqual(state["incident"]["id"], identity)
        self.assertIsNone(state["pending"])
        evidence = state["incident"].get("evidence", {})
        self.assertEqual(evidence.get("firstFailure", {}).get("ageSeconds"), 240)
        self.assertEqual(evidence.get("worstFailure", {}).get("ageSeconds"), 600)
        self.assertTrue(evidence.get("lastHealthy", {}).get("healthy"))
        self.assertEqual(state["incident"].get("failureSamples"), 3)

    def test_long_sample_gap_restarts_recovery_stability(self):
        state = self.advance(w.initial_state(), BAD, NOW)
        state = self.advance(state, BAD, NOW + 60)
        w.acknowledge(state, state["pending"], NOW + 60)
        state = self.advance(state, GOOD, NOW + 120)
        state = self.advance(state, GOOD, NOW + 360)
        state = self.advance(state, GOOD, NOW + 420)
        self.assertIsNone(state["pending"])
        self.assertEqual(state.get("healthySince"), NOW + 360)

    def test_gap_revalidates_a_recovery_that_mail_has_not_accepted(self):
        state = self.advance(w.initial_state(), BAD, NOW)
        state = self.advance(state, BAD, NOW + 60)
        w.acknowledge(state, state["pending"], NOW + 60)
        identity = state["incident"]["id"]
        for at in (120, 180, 240, 300, 360, 420):
            state = self.advance(state, GOOD, NOW + at)
        self.assertEqual(state["pending"]["kind"], "RECOVERY")
        state = self.advance(state, GOOD, NOW + 1200)
        self.assertIsNone(state["pending"])
        self.assertIsNone(state["incident"]["recoveredAt"])
        self.assertNotIn("recovery", state["incident"]["evidence"])
        self.assertEqual(state["incident"]["id"], identity)
        for at in (1260, 1320, 1380, 1440, 1500):
            state = self.advance(state, GOOD, NOW + at)
        self.assertEqual(state["pending"]["kind"], "RECOVERY")

    def test_closed_incidents_and_daily_aggregates_are_bounded_and_redacted(self):
        state = w.initial_state()
        for incident in range(140):
            at = NOW + incident * 600
            state = self.advance(state, dict(BAD, secret="never-retain-me"), at)
            state = self.advance(state, BAD, at + 60)
            w.acknowledge(state, state["pending"], at + 60)
            for tick in (120, 180, 240, 300, 360, 420):
                state = self.advance(state, GOOD, at + tick)
            w.acknowledge(state, state["pending"], at + 420)
        self.assertEqual(len(state.get("incidents", [])), 128)
        self.assertNotIn("never-retain-me", json.dumps(state))
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "state.json")
            w.atomic_save(path, state)
            self.assertGreater(os.path.getsize(path), 64 * 1024)
            self.assertEqual(len(w.load_state(path)["incidents"]), 128)
        for day in range(95):
            state = self.advance(state, GOOD, NOW + 86400 * (day + 2))
        self.assertLessEqual(len(state.get("daily", [])), 90)
        self.assertEqual(state.get("incidents"), [])


def config():
    return {"label": "Example watchdog", "status_url": "https://monitor.example.com/api/status", "status_token_file": "/unused/status-token",
            "sender": "sender@example.com", "recipient": "recipient@example.com", "smtp_password_file": "/unused/password"}


class MailTests(unittest.TestCase):
    def event(self, result):
        state, _ = w.advance(w.initial_state(), result, NOW)
        state, _ = w.advance(state, result, NOW + 60)
        return state["pending"]

    def bodies(self, event, configuration=None):
        message = w.mail_message(configuration or config(), event)
        self.assertEqual(message.get_content_type(), "multipart/alternative")
        return message, message.get_body(preferencelist=("plain",)).get_content(), message.get_body(preferencelist=("html",)).get_content()

    def test_stale_email_explains_scheduled_freshness_and_readable_timings(self):
        event = self.event(w.observation(False, "run-stale", ageSeconds=250, schedulerDelayMilliseconds=1250,
                                        durationMilliseconds=250, scheduledAt=timestamp(NOW - 250)))
        message, plain, html = self.bodies(event)
        for body in (plain, html):
            self.assertIn("No fresh completed monitor run", body)
            self.assertIn("3 minutes from scheduled time", body)
            self.assertIn("4 minutes 10 seconds", body)
            self.assertIn("1.25 seconds", body)
            self.assertIn("0.25 seconds", body)
            self.assertIn("Run age at observation", body)
            self.assertIn("run-stale", body)
            self.assertNotIn("schedulerDelayMilliseconds:", body)
        self.assertIn("4 minutes 10 seconds", plain.split("\nIncident\n")[0])
        self.assertEqual(message["Subject"], "[Example watchdog] PROBLEM: Monitor needs attention")
        self.assertEqual(message["Message-ID"], "<watchdog-" + event["id"] + "@gmail.com>")

    def test_every_reason_and_http_status_has_a_plain_language_explanation(self):
        cases = {"fresh": "fresh completed-run evidence", "monitor-disabled": "Monitoring is disabled",
                 "delivery-disabled": "Alert delivery is disabled", "run-unobserved": "No completed monitor run has been observed",
                 "run-clock-invalid": "run timestamps", "response-clock-invalid": "30 seconds",
                 "run-cadence-invalid": "expected schedule", "run-stale": "No fresh completed monitor run",
                 "run-disabled": "monitoring disabled", "no-targets": "no targets",
                 "configuration-not-observed": "active configuration", "monitor-phase-error": "processing errors",
                 "monitor-delivery-error": "failed alert deliveries", "status-schema-invalid": "missing or invalid monitoring data",
                 "status-credential-invalid": "status token", "status-media-type-invalid": "content type",
                 "status-response-too-large": "512 KiB", "http-timeout": "10 seconds",
                 "http-network-error": "network request", "dns-error": "resolve the status endpoint",
                 "tls-error": "secure TLS connection", "status-json-invalid": "valid UTF-8 JSON",
                 "unknown-error": "could not confirm monitor health", "http-302": "HTTP 302",
                 "http-401": "rejected the watchdog's status token", "http-403": "refused access",
                 "http-404": "Not Found", "http-429": "Too Many Requests",
                 "http-500": "Internal Server Error", "http-503": "Service Unavailable",
                 "http-599": "unrecognized status code"}
        cases.update({
            "hookrelay-fresh": "fresh sweep evidence", "hookrelay-intake-paused": "Check the recovery key",
            "hookrelay-alerts-disabled": "enabled operational alert configuration",
            "hookrelay-sweep-unobserved": "no completed maintenance sweep",
            "hookrelay-sweep-stale": "12 minutes", "hookrelay-self-excluded": "only alert route",
            "hookrelay-rejected": "rejected the request", "hookrelay-retry-failed": "after a retry",
            "hookrelay-overdue": "retry is overdue", "hookrelay-recovered-unreported": "before confirming",
            "paired-probe-timeout": "9 seconds",
        })
        self.assertEqual(w.REASONS - set(cases), set())
        for reason, explanation in cases.items():
            with self.subTest(reason=reason):
                _, plain, html = self.bodies(self.event(w.observation(reason == "fresh", reason)))
                self.assertIn(explanation, plain)
                self.assertIn(html_lib.escape(explanation), html)
                self.assertIn(reason, plain)

    def test_recovery_separates_previous_failure_from_current_health(self):
        state, _ = w.advance(w.initial_state(), w.observation(False, "run-stale", ageSeconds=240), NOW)
        state, _ = w.advance(state, w.observation(False, "run-stale", ageSeconds=300), NOW + 60)
        for offset in (120, 180, 240, 300, 360, 420):
            state, _ = w.advance(state, w.observation(True, "fresh", ageSeconds=60), NOW + offset)
        _, plain, html = self.bodies(state["pending"])
        for body in (plain, html):
            self.assertIn("Monitor recovered", body)
            self.assertIn("Previous problem", body)
            self.assertIn("No fresh completed monitor run", body)
            self.assertIn("5 minutes", body)
            self.assertIn("outage summary", body)
            self.assertIn("1 minute", body)
            self.assertIn("Worst recorded run age", body)
        self.assertIn("5 minutes earlier", plain.split("\nIncident\n")[0])

    def test_reminder_and_heartbeat_have_distinct_summaries(self):
        state, _ = w.advance(w.initial_state(), BAD, NOW)
        state, _ = w.advance(state, BAD, NOW + 60)
        w.acknowledge(state, state["pending"], NOW + 60)
        for offset in range(120, 3661, 60):
            state, _ = w.advance(state, BAD, NOW + offset)
        message, plain, html = self.bodies(state["pending"])
        self.assertIn("REMINDER", message["Subject"])
        for body in (plain, html):
            self.assertIn("Monitor still needs attention", body)
        _, plain, html = self.bodies(self.event(GOOD))
        for body in (plain, html):
            self.assertIn("Monitor healthy", body)
            self.assertIn("fresh completed-run evidence", body)
            self.assertNotIn("Previous problem", body)

    def test_legacy_incident_without_evidence_does_not_invent_a_run_age(self):
        event = self.event(w.observation(False, "run-stale"))
        event["incident"] = {key: event["incident"][key] for key in w.INCIDENT_FIELDS}
        _, plain, html = self.bodies(event)
        for body in (plain, html):
            self.assertIn("3 minutes from scheduled time", body)
            self.assertNotIn("Run age at observation", body)
            self.assertNotIn("Worst recorded run age", body)
            self.assertNotIn("Failing observations: 0", body)

    def test_html_escapes_labels_and_excludes_unsanitized_diagnostics(self):
        configuration = dict(config(), label="Example <watchdog> & mail")
        event = self.event(BAD)
        event["observation"].update(runId="<script>secret-value</script>", error="secret-value")
        _, plain, html = self.bodies(event, configuration)
        self.assertIn("Example <watchdog> & mail", plain)
        self.assertIn("Example &lt;watchdog&gt; &amp; mail", html)
        self.assertNotIn("<watchdog>", html)
        for body in (plain, html):
            self.assertNotIn("secret-value", body)
            self.assertNotIn("/unused/", body)
            self.assertNotIn("monitor.example.com", body)


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.directory = self.temporary.name
        self.token_path = os.path.join(self.directory, "status-token")
        pathlib.Path(self.token_path).write_text("x" * 43)
        os.chmod(self.token_path, 0o600)
        self.config = config()
        self.config["status_token_file"] = self.token_path
        self.stream = io.StringIO()
        self.log = logging.Logger("test")
        self.log.addHandler(logging.StreamHandler(self.stream))

    def tearDown(self):
        self.temporary.cleanup()

    def test_retry_survives_process_state_reload_and_logs_no_secret(self):
        delivered = []
        def send_failure(configuration, event):
            raise RuntimeError("secret-value-must-never-appear")
        for at in (NOW, NOW + 60):
            w.run_once(self.config, self.directory, self.log, clock=lambda: at, observe=lambda _: BAD, notify=send_failure)
        pending = w.load_state(os.path.join(self.directory, "state.json"))["pending"]
        result, code = w.run_once(self.config, self.directory, self.log, clock=lambda: NOW + 120, observe=lambda _: BAD, notify=lambda c, e: delivered.append(e))
        self.assertEqual(delivered[0]["id"], pending["id"])
        self.assertFalse(result["notificationPending"])
        self.assertEqual(code, 1)
        self.assertNotIn("secret-value", self.stream.getvalue())
        self.assertNotIn("example.com", self.stream.getvalue())
        self.assertEqual(os.stat(os.path.join(self.directory, "state.json")).st_mode & 0o777, 0o600)

    def test_lock_prevents_overlapping_probe_or_email(self):
        with w.state_lock(self.directory) as acquired:
            self.assertTrue(acquired)
            def forbidden(_):
                self.fail("overlapping run reached network")
            result, code = w.run_once(self.config, self.directory, self.log, observe=forbidden)
            self.assertEqual(result["event"], "overlap-skipped")
            self.assertEqual(code, 0)

    def test_private_file_permissions_symlinks_and_corrupt_state(self):
        os.chmod(self.token_path, 0o644)
        self.assertEqual(w.probe(self.config)["reason"], "status-credential-invalid")
        os.chmod(self.token_path, 0o600)
        link = os.path.join(self.directory, "link")
        os.symlink(self.token_path, link)
        with self.assertRaises(OSError):
            w.private_read(link)
        fifo = os.path.join(self.directory, "fifo")
        os.mkfifo(fifo, 0o600)
        with self.assertRaises(w.WatchdogError):
            w.private_read(fifo)
        state = os.path.join(self.directory, "state.json")
        pathlib.Path(state).write_text("{}")
        os.chmod(state, 0o600)
        with self.assertRaises(w.WatchdogError):
            w.load_state(state)

    def test_formatted_app_password_and_smtp_rejection(self):
        path = os.path.join(self.directory, "password")
        pathlib.Path(path).write_text("abcd efgh ijkl mnop\n")
        os.chmod(path, 0o600)
        self.config["smtp_password_file"] = path
        state, _ = w.advance(w.initial_state(), GOOD, NOW)
        state, _ = w.advance(state, GOOD, NOW + 60)
        with patch.object(w.smtplib, "SMTP_SSL") as connection:
            client = connection.return_value
            client.send_message.return_value = {self.config["recipient"]: (550, b"rejected")}
            with self.assertRaises(w.WatchdogError):
                w.send_mail(self.config, state["pending"])
            client.login.assert_called_once_with(self.config["sender"], "abcdefghijklmnop")
            self.assertEqual(connection.call_args[1]["context"].verify_mode, w.ssl.CERT_REQUIRED)
            self.assertTrue(connection.call_args[1]["context"].check_hostname)
            client.close.assert_called_once()

    def test_http_redirect_never_forwards_bearer(self):
        paths = []
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                paths.append(self.path)
                self.send_response(302)
                self.send_header("Location", "/unexpected-target")
                self.end_headers()
            def log_message(self, *args):
                pass
        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            self.config["status_url"] = "http://127.0.0.1:" + str(server.server_port) + "/api/status"
            result = w.probe(self.config)
            self.assertEqual(result["reason"], "http-302")
            self.assertEqual(paths, ["/api/status"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_bounded_body_and_timeout(self):
        class Response:
            status = 200
            headers = email.message.Message()
            headers["Content-Type"] = "application/json"
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def read(self, size):
                self.requested = size
                return b"x" * size
        response = Response()
        class Opener:
            def open(self, request, timeout):
                return response
        self.assertEqual(w.probe(self.config, opener=Opener())["reason"], "status-response-too-large")
        self.assertEqual(response.requested, w.MAX_RESPONSE_BYTES + 1)
        class TimeoutOpener:
            def open(self, request, timeout):
                raise socket.timeout()
        self.assertEqual(w.probe(self.config, opener=TimeoutOpener())["reason"], "http-timeout")

    def test_deadline_preserves_partial_body_evidence_without_secrets(self):
        with patch("urllib.request.build_opener") as opener:
            response = opener.return_value.open.return_value.__enter__.return_value
            response.status = 200
            response.headers = email.message.Message()
            response.headers["Content-Type"] = "application/json"
            response.headers["CF-Ray"] = "0123456789abcdef-ABC"
            response.read.side_effect = w.ServiceDeadline("secret-value")
            result = w.probe(self.config)
        self.assertEqual(result["reason"], "paired-probe-timeout")
        self.assertEqual(result["timeoutPhase"], "body")
        self.assertEqual(result["cfRay"], "0123456789abcdef-ABC")
        self.assertEqual(result["httpStatus"], 200)
        for field in ("responseHeadersMilliseconds", "bodyReadMilliseconds", "httpElapsedMilliseconds"):
            self.assertGreaterEqual(result[field], 0)
        self.assertNotIn("secret-value", json.dumps(result))

    def test_network_failure_categories_never_retain_exception_text(self):
        class Opener:
            def __init__(self, error):
                self.error = error
            def open(self, request, timeout):
                raise w.urllib.error.URLError(self.error)
        for error, expected in ((socket.gaierror("secret-host"), "dns-error"),
                                (ssl.SSLCertVerificationError("secret-cert"), "tls-error"),
                                (socket.timeout("secret-timeout"), "http-timeout")):
            result = w.probe(self.config, opener=Opener(error))
            self.assertEqual(result["reason"], expected)
            self.assertNotIn("secret-", json.dumps(result))
            self.assertGreaterEqual(result.get("httpElapsedMilliseconds", -1), 0)

    def test_real_https_transport_records_tls_failure_and_connection_timings(self):
        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                self.request.sendall(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n")
        server = socketserver.TCPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            self.config["status_url"] = "https://127.0.0.1:" + str(server.server_address[1]) + "/api/status"
            result = w.probe(self.config)
            self.assertEqual(result["reason"], "tls-error")
            for field in ("dnsMilliseconds", "tcpMilliseconds", "tlsMilliseconds", "httpElapsedMilliseconds"):
                self.assertGreaterEqual(result[field], 0)
            self.assertNotIn("127.0.0.1", json.dumps(result))
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_http_correlation_is_validated_and_status_body_is_discarded(self):
        class Response:
            status = 200
            headers = email.message.Message()
            headers["Content-Type"] = "application/json"
            headers["CF-Ray"] = "1234567890abcdef-IAD"
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def read(self, size):
                return json.dumps(dict(payload(), secret="never-retain-me", configuration={"url": "https://private.example.com/"})).encode()
        class Opener:
            def open(self, request, timeout):
                return Response()
        result = w.probe(self.config, clock=lambda: NOW, opener=Opener())
        self.assertEqual(result["cfRay"], "1234567890abcdef-IAD")
        self.assertEqual(result["httpStatus"], 200)
        self.assertGreaterEqual(result["responseHeadersMilliseconds"], 0)
        self.assertNotIn("never-retain-me", json.dumps(result))
        self.assertNotIn("private.example.com", json.dumps(result))
        Response.headers.replace_header("CF-Ray", "secret-header-value")
        self.assertNotIn("cfRay", w.probe(self.config, clock=lambda: NOW, opener=Opener()))

    def test_legacy_state_migrates_without_changing_notification_identity(self):
        state, _ = w.advance(w.initial_state(), BAD, NOW)
        state, _ = w.advance(state, BAD, NOW + 60)
        state = {key: state[key] for key in ("version", "lastCheckAt", "failures", "successes", "firstFailureAt", "incident", "pending", "lastHeartbeatAt", "lastObservation")}
        state["version"] = 1
        path = os.path.join(self.directory, "state.json")
        w.atomic_save(path, state)
        before = pathlib.Path(path).read_bytes()
        loaded = w.load_state(path)
        self.assertEqual(loaded["version"], 2)
        self.assertEqual(loaded["pending"]["id"], state["pending"]["id"])
        self.assertEqual(loaded["incident"]["id"], state["incident"]["id"])
        self.assertEqual(pathlib.Path(path).read_bytes(), before)

    def test_legacy_incident_does_not_invent_its_original_failure_observation(self):
        state, _ = w.advance(w.initial_state(), BAD, NOW)
        state, _ = w.advance(state, BAD, NOW + 60)
        legacy = {key: state[key] for key in ("version", "lastCheckAt", "failures", "successes", "firstFailureAt", "incident", "pending", "lastHeartbeatAt", "lastObservation")}
        legacy["version"] = 1
        legacy["incident"] = {key: state["incident"][key] for key in ("id", "openedAt", "reason", "problemSentAt", "lastAlertAt", "recoveredAt")}
        legacy["pending"]["incident"] = dict(legacy["incident"])
        path = os.path.join(self.directory, "state.json")
        w.atomic_save(path, legacy)
        upgraded, _ = w.advance(w.load_state(path), BAD, NOW + 120)
        self.assertIsNone(upgraded["incident"]["evidence"].get("firstFailure"))
        self.assertEqual(upgraded["incident"]["openedAt"], NOW)

    def test_legacy_clock_skew_is_normalized_without_losing_pending_mail(self):
        legacy = {key: value for key, value in w.initial_state().items() if key in
                  ("version", "lastCheckAt", "failures", "successes", "firstFailureAt", "incident", "pending", "lastHeartbeatAt", "lastObservation")}
        skewed = w.observation(True, "fresh", ageSeconds=-10)
        legacy.update(version=1, lastCheckAt=NOW, lastObservation=skewed,
                      pending={"id": "a" * 32, "kind": "HEARTBEAT", "createdAt": NOW, "incident": None, "observation": dict(skewed)})
        path = os.path.join(self.directory, "state.json")
        w.atomic_save(path, legacy)
        loaded = w.load_state(path)
        self.assertEqual(loaded["lastObservation"]["ageSeconds"], 0)
        self.assertEqual(loaded["pending"]["observation"]["ageSeconds"], 0)
        self.assertEqual(loaded["pending"]["id"], "a" * 32)

    def test_report_cli_requires_no_configuration_and_changes_no_files(self):
        w.run_once(self.config, self.directory, self.log, observe=lambda _: BAD)
        files = {p.name: p.read_bytes() for p in pathlib.Path(self.directory).iterdir() if p.is_file()}
        result = subprocess.run([sys.executable, "-B", w.__file__, "report", "-s", self.directory,
                                 "-c", "/missing/config.json"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["lastObservation"]["reason"], "http-network-error")
        self.assertEqual(report["daily"][0]["unhealthy"], 1)
        self.assertEqual({p.name: p.read_bytes() for p in pathlib.Path(self.directory).iterdir() if p.is_file()}, files)

    def test_skipped_samples_are_visible_without_advancing_failure_count(self):
        for at in (NOW, NOW + 5):
            w.run_once(self.config, self.directory, self.log, clock=lambda: at, observe=lambda _: BAD)
        state = w.load_state(os.path.join(self.directory, "state.json"))
        self.assertEqual(state["failures"], 1)
        self.assertEqual(state.get("daily", [{}])[0].get("skipped"), 1)
        logs = [json.loads(line) for line in self.stream.getvalue().splitlines()]
        self.assertEqual(logs[-1].get("sampleGapSeconds"), 5)

    def test_sampling_gap_uses_the_same_probe_completion_time_as_health_counters(self):
        state = w.initial_state()
        state.update(lastCheckAt=NOW, successes=1, lastObservation=GOOD)
        w.atomic_save(os.path.join(self.directory, "state.json"), state)
        current = [NOW + 175]
        def observe(_):
            current[0] = NOW + 185
            return GOOD
        result, code = w.run_once(self.config, self.directory, self.log, clock=lambda: current[0], observe=observe)
        self.assertEqual(code, 0)
        self.assertEqual(result["sampleGapSeconds"], 185)
        self.assertTrue(result["sampleGapExceeded"])
        loaded = w.load_state(os.path.join(self.directory, "state.json"))
        self.assertEqual(loaded["successes"], 1)
        self.assertEqual(loaded["daily"][0]["maximumSampleGapSeconds"], 185)

    def test_reports_reject_corrupt_retained_records_without_printing_them(self):
        path = os.path.join(self.directory, "state.json")
        cases = (("daily", [{"date": "2026-10-23", "secret": "never-print-me"}]),
                 ("incidents", [{"id": {"secret": "never-print-me"}, "closedAt": NOW}]),
                 ("pending", {"id": "bad", "kind": "never-print-me", "createdAt": NOW}))
        for key, value in cases:
            state = w.initial_state()
            state[key] = value
            w.atomic_save(path, state)
            with self.subTest(field=key), self.assertRaisesRegex(w.WatchdogError, "state-invalid"):
                w.read_diagnostics(self.directory, NOW)

    def test_cli_help_options_and_configuration_errors(self):
        script = str(pathlib.Path(w.__file__))
        for option in ("-h", "--help"):
            result = subprocess.run([sys.executable, "-B", script, option], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.assertEqual(result.returncode, 0)
            self.assertIn(b"Exit:", result.stdout)
            self.assertEqual(result.stderr, b"")
        for options in (("check", "--bad"), ("check", "-c"), ("check", "--config="), ("check", "--state-dir=")):
            result = subprocess.run([sys.executable, "-B", script] + list(options), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.assertEqual(result.returncode, 2)
        path = os.path.join(self.directory, "config.json")
        pathlib.Path(path).write_text(json.dumps(self.config))
        os.chmod(path, 0o600)
        os.unlink(self.token_path)
        for options in (("check", "-c", path), ("-c" + path, "check"), ("--config=" + path, "--", "check")):
            result = subprocess.run([sys.executable, "-B", script] + list(options), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.assertEqual(result.returncode, 1)
            self.assertIn(b"status-credential-invalid", result.stdout)
            self.assertFalse(os.path.exists(os.path.join(self.directory, "state.json")))


def relay_payload(now=NOW, age=60, recoveries=0, **alerts):
    counts = dict(selfExcluded=0, permanent=0, retryFailed=0, overdue=0, pending=0)
    counts.update(alerts)
    return {"version": 1, "readAt": timestamp(now), "intakeReady": True, "alertsEnabled": True,
            "sweep": {"scheduledAt": timestamp(now - age), "completedAt": timestamp(now - age + 1)},
            "alerts": counts, "unreportedRecoveries": recoveries}


class HookrelayTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = pathlib.Path(temporary.name)
        self.config = dict(config(), hookrelay_status_url="https://relay.example.com/api/watchdog/status",
                           hookrelay_status_token_file=str(self.directory / "separate-token"))
        self.log = logging.Logger("test")
        self.stream = io.StringIO()
        self.log.addHandler(logging.StreamHandler(self.stream))
        self.mail = []
        self.now = NOW

    def capture(self, settings, event):
        self.mail.append((settings["service"], event["kind"], event["id"], w.mail_message(settings, event)))

    def sample(self, relay=None, monitor=None, notify=None):
        def observe(settings):
            if settings["service"] == "hookrelay":
                self.assertEqual(settings["status_token_file"], self.config[w.RELAY_TOKEN])
                return relay or w.evaluate_hookrelay(relay_payload(self.now), self.now)
            return monitor or w.evaluate(payload(self.now), self.now)
        result = w.run_once(self.config, self.directory, self.log, clock=lambda: self.now, observe=observe, notify=notify or self.capture)
        self.now += 60
        return result

    def test_credentials_are_paired_and_distinct(self):
        path = self.directory / "settings.json"
        w.atomic_save(path, self.config)
        self.assertEqual(w.load_config(path), self.config)
        for wrong in (None, "", self.config["status_token_file"], self.config["smtp_password_file"], "relative"):
            invalid = dict(self.config)
            if wrong is None:
                del invalid[w.RELAY_TOKEN]
            else:
                invalid[w.RELAY_TOKEN] = wrong
            w.atomic_save(path, invalid)
            with self.assertRaises(w.WatchdogError):
                w.load_config(path)
        for url in ("http://bad.example.org/api/watchdog/status", "https://user@bad.example.org/api/watchdog/status",
                    "https://bad.example.org/other", self.config[w.RELAY_URL] + "?secret=private"):
            w.atomic_save(path, dict(self.config, hookrelay_status_url=url))
            with self.assertRaises(w.WatchdogError):
                w.load_config(path)

    def test_status_contract_and_local_deadline(self):
        for name, reason in w.RELAY_ALERTS:
            with self.subTest(name=name):
                result = w.evaluate_hookrelay(relay_payload(**{name: 2}), NOW)
                self.assertEqual(result["reason"], reason)
                state, _ = w.advance(w.initial_state(), result, NOW)
                self.assertEqual(state["pending"]["kind"], "PROBLEM")
                self.assertEqual(state["incident"]["failureSamples"], 1)
        self.assertTrue(w.evaluate_hookrelay(relay_payload(age=719, pending=1), NOW)["healthy"])
        self.assertEqual(w.evaluate_hookrelay(relay_payload(age=720), NOW)["reason"], "hookrelay-sweep-stale")
        delayed = relay_payload(age=800)
        delayed["sweep"]["completedAt"] = timestamp(NOW)
        self.assertEqual(w.evaluate_hookrelay(delayed, NOW)["reason"], "hookrelay-sweep-stale")
        for fields, reason in (({"alertsEnabled": False}, "hookrelay-alerts-disabled"),
                               ({"intakeReady": False}, "hookrelay-intake-paused"),
                               ({"sweep": None}, "hookrelay-sweep-unobserved")):
            self.assertEqual(w.evaluate_hookrelay(dict(relay_payload(), **fields), NOW)["reason"], reason)
        for entry in (None, [], {}, dict(relay_payload(), version=True), dict(relay_payload(), alerts={}),
                      dict(relay_payload(), intakeReady=1), relay_payload(pending=False), relay_payload(overdue=-1),
                      relay_payload(permanent=1.25), relay_payload(recoveries=-1), relay_payload(age=-1),
                      dict(relay_payload(), readAt=timestamp(NOW - 31))):
            self.assertFalse(w.evaluate_hookrelay(entry, NOW)["healthy"])

    def test_probe_uses_separate_token_and_discards_untrusted_data(self):
        path = pathlib.Path(self.config[w.RELAY_TOKEN])
        path.write_text("r" * 43)
        path.chmod(0o600)
        headers = email.message.Message()
        headers["Content-Type"] = "application/json"
        seen = []
        class Response(io.BytesIO):
            status = 200
        class Opener:
            def open(self, request, timeout):
                seen.append((request.full_url, request.get_header("Authorization")))
                response = Response(json.dumps(dict(relay_payload(selfExcluded=1), extra="untrusted")).encode())
                response.headers = headers
                return response
        def observe(settings):
            if settings["service"] == "monitor":
                return GOOD
            return w.probe(settings, clock=lambda: NOW, opener=Opener())
        result = w.check_services(self.config, observe)
        self.assertEqual(seen, [(self.config[w.RELAY_URL], "Bearer " + "r" * 43)])
        self.assertFalse(result["healthy"])
        self.assertEqual(result["hookrelay"]["reason"], "hookrelay-self-excluded")
        self.assertNotIn("untrusted", json.dumps(result))
        self.assertNotIn("r" * 43, json.dumps(result))

    def test_one_combined_heartbeat_and_no_duplicate_when_retry_succeeds(self):
        waiting = w.evaluate_hookrelay(relay_payload(pending=1), NOW)
        self.sample(waiting)
        for _ in range(3):
            self.sample()
        self.assertEqual([m[:2] for m in self.mail], [("monitor", "HEARTBEAT")])
        message = self.mail[0][3]
        self.assertIn("Endpoint Monitor and Hookrelay healthy", str(message["Subject"]))
        for part in message.iter_parts():
            self.assertIn("Sweep completed", part.get_content())
            self.assertIn("Configured targets", part.get_content())
        self.assertEqual(w.read_diagnostics(self.directory, self.now)["hookrelay"]["daily"][0]["healthy"], 4)

    def test_immediate_escalation_and_stable_recovery_survive_reloads(self):
        excluded = w.evaluate_hookrelay(relay_payload(selfExcluded=1), NOW)
        for _ in range(2):
            self.assertEqual(self.sample(excluded)[1], 1)
        for _ in range(5):
            self.sample(w.evaluate_hookrelay(relay_payload(recoveries=1), NOW))
        self.assertEqual([m[:2] for m in self.mail], [("hookrelay", "PROBLEM")])
        self.sample(w.evaluate_hookrelay(relay_payload(recoveries=1), NOW))
        self.assertEqual([m[:2] for m in self.mail], [("hookrelay", "PROBLEM"), ("hookrelay", "RECOVERY")])
        self.assertIn("Hookrelay recovered", str(self.mail[-1][3]["Subject"]))
        for part in self.mail[-1][3].iter_parts():
            self.assertIn("only alert route", part.get_content())
        report = w.read_diagnostics(self.directory, self.now)
        self.assertIsNone(report["incident"])
        self.assertEqual(len(report["hookrelay"]["incidents"]), 1)
        self.assertEqual(report["hookrelay"]["incidents"][0]["newRecoveries"], 1)
        self.assertIsNone(report["hookrelay"]["incident"])

    def test_short_recovery_summary_uses_a_persistent_cursor_and_retries_one_message(self):
        def relay(n):
            return w.evaluate_hookrelay(relay_payload(self.now, recoveries=n), self.now)
        def reject(settings, event):
            self.capture(settings, event)
            raise OSError("private-gmail-response")
        self.sample(relay(8))
        self.assertFalse(self.mail)
        self.sample(BAD)
        self.sample(relay(9), notify=reject)
        self.sample(relay(10))
        self.sample(relay(10))
        self.assertEqual([m[1] for m in self.mail], ["SUMMARY", "SUMMARY", "HEARTBEAT"])
        self.assertEqual(self.mail[0][2], self.mail[1][2])
        self.assertIn("Recoveries without confirmed alerts: 2", self.mail[1][3].get_body("plain").get_content())
        self.assertNotIn("private-gmail-response", self.stream.getvalue())
        self.assertEqual(w.load_state(self.directory / w.RELAY_STATE)["recoveryCursor"], 10)

    def test_heartbeat_retry_uses_both_fresh_samples_and_same_message_id(self):
        def reject(settings, event):
            self.capture(settings, event)
            raise OSError("transient failure")
        self.sample()
        self.sample(notify=reject)
        self.sample()
        self.assertEqual(self.mail[0][2], self.mail[1][2])
        plain = self.mail[1][3].get_body("plain").get_content()
        self.assertIn("Endpoint Monitor\nObserved", plain)
        self.assertIn("Run scheduled: " + w.mail_time(NOW + 60), plain)
        self.assertIn("Sweep scheduled: " + w.mail_time(NOW + 60), plain)

    def test_unaccepted_heartbeat_never_masks_an_outage(self):
        def fail(settings, event):
            self.capture(settings, event)
            raise OSError()
        self.sample()
        self.sample(notify=fail)
        self.sample(BAD)
        self.sample(BAD)
        self.assertEqual([m[:2] for m in self.mail], [("monitor", "HEARTBEAT"), ("hookrelay", "PROBLEM")])
        self.assertIsNone(w.load_state(self.directory / "state.json")["pending"])

    def test_pending_summary_is_folded_into_a_new_incident(self):
        self.sample()
        def unavailable(settings, event):
            raise OSError("submission unavailable")
        self.sample(w.evaluate_hookrelay(relay_payload(recoveries=2), NOW), notify=unavailable)
        self.sample(w.evaluate_hookrelay(relay_payload(recoveries=2, permanent=1), NOW))
        self.assertEqual([m[:2] for m in self.mail], [("hookrelay", "PROBLEM")])
        message = self.mail[0][3].get_body("plain").get_content()
        self.assertIn("Recoveries without confirmed alerts: 2", message)
        self.assertIn("rejected the request", message)

    def test_paired_incidents_and_pending_mail_are_independent(self):
        def fail_one(settings, event):
            self.capture(settings, event)
            for filename in ("state.json", w.RELAY_STATE):
                self.assertIsNotNone(w.load_state(self.directory / filename)["pending"])
            if settings["service"] == "hookrelay":
                raise w.ServiceDeadline("service-timeout")
        self.sample(BAD, BAD)
        self.assertFalse(self.mail)
        result, code = self.sample(BAD, BAD, notify=fail_one)
        self.assertEqual(code, 1)
        self.assertFalse(result["monitor"]["notificationPending"])
        self.assertTrue(result["hookrelay"]["notificationPending"])
        self.assertNotEqual(result["monitor"]["incidentId"], result["hookrelay"]["incidentId"])
        self.sample(BAD, BAD)
        self.assertEqual([m[0] for m in self.mail], ["hookrelay", "monitor", "hookrelay"])
        self.assertEqual(self.mail[0][2], self.mail[2][2])
        self.now += w.REMINDER_SECONDS
        self.sample(BAD, BAD)
        self.assertEqual([m[1] for m in self.mail[-2:]], ["REMINDER", "REMINDER"])

    def test_relay_deadline_and_peer_failure_are_distinct(self):
        for _ in range(2):
            self.sample(relay=w.observation(False, "paired-probe-timeout"), monitor=BAD)
        message = self.mail[0][3]
        self.assertIn("Hookrelay status timed out", str(message["Subject"]))
        for part in message.iter_parts():
            body = part.get_content()
            self.assertIn("could not verify Hookrelay within 9 seconds", body)
            self.assertIn("Endpoint Monitor at notification time", body)
            self.assertIn("Check failed (http-network-error)", body)
            self.assertNotIn("Timeout during", body)

    def test_timeout_retry_is_bounded_and_counts_as_one_sample(self):
        calls = []
        def observe(settings):
            calls.append((settings["service"], w.signal.getitimer(w.signal.ITIMER_REAL)[0]))
            if len(calls) == 1:
                os.kill(os.getpid(), w.signal.SIGALRM)
            return GOOD if settings["service"] == "hookrelay" else BAD
        result = w.check_services(self.config, observe)
        self.assertEqual([service for service, _ in calls], ["hookrelay", "hookrelay", "monitor"])
        self.assertTrue(0 < calls[0][1] <= w.PAIRED_FIRST_ATTEMPT_SECONDS)
        self.assertTrue(0 < calls[1][1] <= w.PAIRED_HTTP_SECONDS)
        self.assertTrue(result["hookrelay"]["healthy"])
        self.assertIn("firstTimeoutMilliseconds", result["hookrelay"])
        self.assertEqual(result["monitor"], BAD)

    def test_timeout_alert_identifies_service_peer_and_failed_phase_through_recovery(self):
        self.sample()
        timeout = w.observation(False, "paired-probe-timeout", httpElapsedMilliseconds=5000,
                                timeoutPhase="headers", dnsMilliseconds=15, tlsMilliseconds=72)
        def observe(settings):
            if settings["service"] == "hookrelay":
                return w.evaluate_hookrelay(relay_payload(self.now), self.now)
            return timeout
        for _ in range(2):
            w.run_once(self.config, self.directory, self.log, clock=lambda: self.now, observe=observe, notify=self.capture)
            self.now += 60
        self.assertEqual([m[1] for m in self.mail], ["PROBLEM"])
        problem = self.mail[0][3]
        self.assertIn("Endpoint Monitor status timed out", str(problem["Subject"]))
        for _ in range(6):
            self.sample()
        self.assertEqual(self.mail[-1][1], "RECOVERY")
        for message in (problem, self.mail[-1][3]):
            for part in message.iter_parts():
                body = part.get_content()
                for detail in ("Last healthy", "Latest failure", "First attempt", "response headers",
                               "5 seconds", "15 ms", "72 ms", "Hookrelay", "hookrelay-fresh"):
                    self.assertIn(detail, body)
                self.assertNotIn("Hookrelay or Endpoint Monitor", body)
                self.assertNotIn("example.com", body)
        self.assertNotIn("timeoutPhase", w.safe_observation(dict(timeout, timeoutPhase="arbitrary-secret")))

    def test_timeouts_do_not_retry_after_budget_or_swallow_process_deadline(self):
        with patch.object(w.time, "monotonic", side_effect=lambda: self.now):
            def slow(settings):
                self.now += w.PAIRED_HTTP_SECONDS
                raise w.ServiceDeadline("service-timeout")
            result = w.check_services(self.config, slow)
            self.assertEqual(self.now, NOW + 2 * w.PAIRED_HTTP_SECONDS)
            self.assertNotIn("firstTimeoutMilliseconds", result["monitor"])
        def expired(settings):
            raise w.ProcessDeadline("process-deadline")
        with self.assertRaises(w.ProcessDeadline):
            w.check_services(self.config, expired)

    def test_probe_budget_and_broken_state_do_not_block_other_service(self):
        def observe(settings):
            if settings["service"] == "hookrelay":
                os.kill(os.getpid(), w.signal.SIGALRM)
            return BAD
        original = w.signal.getsignal(w.signal.SIGALRM)
        result = w.check_services(self.config, observe)
        self.assertEqual(result["hookrelay"]["reason"], "paired-probe-timeout")
        self.assertEqual(result["monitor"]["reason"], BAD["reason"])
        self.assertEqual(w.signal.getsignal(w.signal.SIGALRM), original)
        w.atomic_save(self.directory / w.RELAY_STATE, {"version": "private-content"})
        self.sample(monitor=BAD)
        result, _ = self.sample(monitor=BAD)
        self.assertEqual(result["hookrelay"]["event"], "state-failed")
        self.assertEqual([m[:2] for m in self.mail], [("monitor", "PROBLEM")])
        self.assertNotIn("private-content", self.stream.getvalue())


if __name__ == "__main__":
    unittest.main()
