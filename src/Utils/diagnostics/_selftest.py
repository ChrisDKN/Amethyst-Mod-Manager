"""Tests for what gets reported. Run: PYTHONPATH=src python3 -m Utils.diagnostics._selftest"""

from __future__ import annotations

import errno
import http.server
import socket
import ssl
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import requests

from Utils.deployment.shared import (
    DeploymentValidationError, RestoreIncompleteError, RestoreUnavailableError,
)
from Utils.diagnostics import crash_reports
from Utils.diagnostics.crash_reports import Failure, report_failure
from Utils.diagnostics.expected import is_expected_problem
from Utils.diagnostics.session_log import SessionLogWriter
from Utils.environment import name_lookup


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/slow":
            self.send_response(200)
            self.send_header("Content-Length", "10")
            self.end_headers()
            self.wfile.write(b"12345")
            self.wfile.flush()
            self.server.release.wait(5)
            return
        self.send_response(int(self.path[1:]))
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *_args):
        pass


def _catch(call):
    try:
        call()
    except Exception as exc:
        return exc
    raise AssertionError("expected an error")


def _raise_from(error, cause):
    try:
        raise error from cause
    except Exception as exc:
        return exc


class NetworkProblemTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.server.release = threading.Event()
        cls.url = f"http://127.0.0.1:{cls.server.server_port}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            cls.closed = f"http://127.0.0.1:{probe.getsockname()[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.release.set()
        cls.server.shutdown()
        cls.server.server_close()

    def test_connection_problems_are_expected(self):
        for name, call in {
            "urllib refused": lambda: urllib.request.urlopen(self.closed, timeout=1),
            "urllib read timeout": lambda: urllib.request.urlopen(self.url + "/slow", timeout=.2).read(),
            "requests refused": lambda: requests.get(self.closed, timeout=1),
            "requests read timeout": lambda: requests.get(self.url + "/slow", timeout=.2),
        }.items():
            with self.subTest(name):
                self.assertTrue(is_expected_problem(_catch(call)))
        dns = urllib.error.URLError(socket.gaierror(-5, "No address associated with hostname"))
        self.assertTrue(is_expected_problem(dns))

    def test_only_server_side_statuses_are_expected(self):
        for status, expected in ((500, True), (503, True), (429, True), (404, False), (403, False)):
            for name, call in {
                "urllib": lambda: urllib.request.urlopen(f"{self.url}/{status}", timeout=1),
                "requests": lambda: requests.get(f"{self.url}/{status}", timeout=1).raise_for_status(),
            }.items():
                with self.subTest(status=status, client=name):
                    error = _catch(call)
                    self.assertEqual(is_expected_problem(error), expected)
                    if isinstance(error, urllib.error.HTTPError):
                        error.close()

    def test_certificate_failures_are_reported(self):
        certificate = ssl.SSLCertVerificationError("certificate verify failed")
        for error in (certificate, urllib.error.URLError(certificate),
                      requests.exceptions.SSLError(certificate)):
            self.assertFalse(is_expected_problem(error))

    def test_other_timeouts_and_pipes_are_reported(self):
        for error in (TimeoutError("lock"), BrokenPipeError(errno.EPIPE, "pipe"), RuntimeError("x"),
                      ValueError("x"), None):
            self.assertFalse(is_expected_problem(_catch(lambda: (_ for _ in ()).throw(error))
                                                 if error else None))


class StorageProblemTests(unittest.TestCase):
    def test_full_and_read_only_drives_are_expected(self):
        for code in (errno.ENOSPC, errno.EDQUOT, errno.EROFS, errno.ESTALE):
            self.assertTrue(is_expected_problem(OSError(code, "x", "/games/file")))
        for code in (errno.EACCES, errno.ENOENT, errno.EIO, errno.ENOTCONN):
            self.assertFalse(is_expected_problem(OSError(code, "x", "/games/file")))

    def test_writing_into_the_app_itself_is_reported(self):
        for path in ("/tmp/.mount_Amethy/usr/x", "/app/share/x"):
            self.assertFalse(is_expected_problem(OSError(errno.EROFS, "x", path)))

    def test_wrapped_causes_count(self):
        full = OSError(errno.ENOSPC, "x")
        self.assertTrue(is_expected_problem(_raise_from(RuntimeError("save"), full)))
        self.assertFalse(is_expected_problem(_raise_from(RuntimeError("save"), KeyError("x"))))


class ReportTests(unittest.TestCase):
    def reported(self, error, kind=Failure.RESTORE):
        sent = []
        with patch.object(crash_reports, "_failure_sink",
                          lambda fingerprint, event, warnings=None: sent.append(event)):
            report_failure(kind, error=error)
        return bool(sent)

    def test_only_unexpected_failures_are_sent(self):
        self.assertFalse(self.reported(DeploymentValidationError("fix your mod")))
        self.assertFalse(self.reported(RestoreUnavailableError("drive missing")))
        self.assertTrue(self.reported(RestoreIncompleteError("journal damaged")))
        self.assertTrue(self.reported(RuntimeError("bug")))
        self.assertTrue(self.reported(None))

    def test_missing_restore_folders_are_expected(self):
        from Utils.deployment.custom_rules import _root_record
        from Utils.deployment.pipeline import _apply_recorded_restore_paths, _recover_restore_profile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "staging").mkdir()
            context = {"staging_root": _root_record(root / "staging"),
                       "game_root": {"path": str(root / "gone")}, "prefix_root": None,
                       "filemap_path": str(root / "staging" / "filemap.txt")}
            game = SimpleNamespace(get_deployment_context=lambda: context)
            self.assertIsInstance(_catch(lambda: _apply_recorded_restore_paths(game)),
                                  RestoreUnavailableError)
            context["game_root"] = _root_record(root / "staging")
            profile = root / "staging" / "profiles" / "p"
            profile.parent.mkdir()
            damaged = _catch(lambda: _recover_restore_profile(
                profile, context, root / "staging", lambda _m: None))
            self.assertIs(type(damaged), RestoreIncompleteError)

    def test_kcd_mod_without_an_id_is_expected(self):
        from Utils.kcd import load_order

        mod = SimpleNamespace(folder=Path("/mods/a"), identifier="", warnings=())
        with (patch.object(load_order, "folder_priorities", return_value={"a": 1}),
              patch.object(load_order, "mod_folders", return_value=[mod.folder]),
              patch.object(load_order, "inspect_mod", return_value=mod),
              patch.object(load_order, "game_version", return_value="")):
            error = _catch(lambda: load_order.build_order(
                SimpleNamespace(steam_id="1", get_game_path=lambda: None),
                Path("/nowhere"), Path("/nowhere"), lambda _m: None))
        self.assertIsInstance(error, DeploymentValidationError)


class NameLookupTests(unittest.TestCase):
    V4 = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.1", 443))
    V6 = (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2001:db8::1", 443, 0, 0))

    def lookup(self, *answers):
        self.families = []

        def system(host, port, family=0, *_rest):
            self.families.append(family)
            found = [a for a in answers if family in (0, a[0])]
            if not found:
                raise socket.gaierror(socket.EAI_NONAME, f"no {family}")
            return found
        return name_lookup._separate_families(system)

    def test_families_are_never_mixed_in_one_lookup(self):
        self.assertEqual(self.lookup(self.V6, self.V4)("host", 443), [self.V4, self.V6])
        self.assertEqual(self.families, [socket.AF_INET, socket.AF_INET6])
        self.assertEqual(self.lookup(self.V6)("host", 443), [self.V6])
        self.assertEqual(self.lookup(self.V4)("host", 443), [self.V4])
        self.assertEqual(self.lookup(self.V4)("host", 443, family=socket.AF_INET), [self.V4])
        self.assertEqual(self.families, [socket.AF_INET])
        with self.assertRaisesRegex(socket.gaierror, f"no {int(socket.AF_INET)}"):
            self.lookup()("host", 443)

    def test_lookups_are_unchanged_on_working_kernels(self):
        original = socket.getaddrinfo
        with (patch.object(socket, "getaddrinfo", original),
              patch.object(name_lookup, "_socket_reset_denied", return_value=False)):
            self.assertIsNone(name_lookup.protect_name_lookups())
            self.assertIs(socket.getaddrinfo, original)

    def test_lookups_are_split_on_affected_kernels(self):
        original = socket.getaddrinfo
        with (patch.object(socket, "getaddrinfo", original),
              patch.object(name_lookup, "_socket_reset_denied", return_value=True)):
            self.assertIn("kernel bug", name_lookup.protect_name_lookups())
            self.assertIsNot(socket.getaddrinfo, original)
            self.assertTrue(socket.getaddrinfo("127.0.0.1", 80))


class CrashContextTests(unittest.TestCase):
    def test_a_slow_disk_does_not_hold_up_status_updates(self):
        writing, release, saved = threading.Event(), threading.Event(), []

        def sink():
            with crash_reports._diagnostics_lock:
                crumbs = [crumb["message"] for crumb in crash_reports._crash_breadcrumbs]
            writing.set()
            release.wait(10)
            saved.append(crumbs)

        with (patch.object(crash_reports, "_native_context_sink", sink),
              patch.object(crash_reports, "_crash_breadcrumbs", crash_reports.deque(maxlen=5))):
            threading.Thread(target=crash_reports._persist_native_context, daemon=True).start()
            crash_reports.reporting_breadcrumb("application", "first")
            self.assertTrue(writing.is_set())
            started = time.monotonic()
            crash_reports.update_application(tab="Tab")
            crash_reports.reporting_breadcrumb("application", "second")
            self.assertLess(time.monotonic() - started, 0.2)
            release.set()
            crash_reports.reporting_breadcrumb("application", "third")
            deadline = time.monotonic() + 5
            while (not saved or saved[-1] != ["first", "second", "third"]) and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(saved[-1], ["first", "second", "third"])


class SessionLogTests(unittest.TestCase):
    def test_lines_stay_in_order_and_clearing_replaces_them(self):
        with tempfile.TemporaryDirectory() as folder:
            writer = SessionLogWriter(Path(folder) / "session.log")
            for number in range(50):
                writer.write([(f"line {number}", "now")])
            self.assertTrue(writer.flush(5))
            self.assertEqual(writer.path.read_text().splitlines(),
                             [f"[now]  line {number}" for number in range(50)])
            writer.replace([("banner", "now")])
            writer.write([("after", "now")])
            self.assertTrue(writer.flush(5))
            self.assertEqual(writer.path.read_text(), "[now]  banner\n[now]  after\n")

    def test_a_write_error_is_kept_and_stops_the_log(self):
        with tempfile.TemporaryDirectory() as folder:
            writer = SessionLogWriter(Path(folder) / "missing" / "session.log")
            writer.write([("line", "now")])
            self.assertTrue(writer.flush(5))
            self.assertIn("could not write", writer.error)
            writer.write([("line", "now")])
            self.assertTrue(writer.flush(5))


if __name__ == "__main__":
    unittest.main()
