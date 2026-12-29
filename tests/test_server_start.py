# SPDX-License-Identifier: Apache-2.0
"""Trusted user hints cannot substitute for isolation checks on the live server."""

from contextlib import contextmanager
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    import dispatcher
    import codex_api
    import process_host


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(sys, "path", [str(SCRIPTS), *sys.path]))
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home, self.repo = root / "home", root / "project"
        self.home.mkdir()
        self.repo.mkdir()
        self.config = self.home / "config.toml"
        self.enterContext(patch.dict(os.environ, CODEX_HOME=str(self.home)))
        self.args = SimpleNamespace(cpu_percent=25, memory_mib=512, codex=root / "codex", cwd=self.repo)
        self.calls = []
        self.procs = []
        self.enterContext(patch.object(process_host, "limited_process", self.spawn))
        self.clients = [Mock(), Mock()]
        self.enterContext(patch.object(codex_api, "Client", side_effect=self.clients))

    @contextmanager
    def spawn(self, argv, cwd, cpu, memory, **kwargs):
        self.assertEqual((cwd, cpu, memory), (str(self.repo), 25, 512))
        proc = Mock()
        self.procs.append(proc)
        self.calls.append(tuple(argv))
        yield proc

    def test_only_safe_names_no_values_one_verified_launch(self):
        self.config.write_bytes(b'\xef\xbb\xbf[mcp_servers.docs-1]\ncommand="sensitive"\n'
                                b'[mcp_servers."unsafe.name"]\ncommand="hidden"\n'
                                b'[mcp_servers.disabled]\nenabled=false\n')
        self.clients[0].enabled_servers.return_value = []
        with dispatcher.worker(self.args) as (proc, client):
            self.assertEqual(proc.autshift_starts, 1)
            client.require_chatgpt.assert_called_once_with()
            client.enabled_servers.assert_called_once_with(self.repo)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0], (*dispatcher.server_args(self.args.codex),
                                         "-c", "mcp_servers.docs-1.enabled=false"))

    def test_project_layer_keeps_hints_and_is_rechecked_before_use(self):
        self.config.write_bytes(b'[mcp_servers.one]\nenabled=true\n')
        first, second = self.clients
        first.enabled_servers.return_value = ["two"]
        second.enabled_servers.return_value = []
        with dispatcher.worker(self.args) as (proc, client):
            self.assertIs(client, second)
            self.assertEqual(proc.autshift_starts, 2)
        self.assertEqual(self.calls[0][-1], "mcp_servers.one.enabled=false")
        self.assertEqual(self.calls[1], (*self.calls[0], "-c", "mcp_servers.two.enabled=false"))
        for candidate in self.clients:
            candidate.require_chatgpt.assert_called_once_with()
            candidate.enabled_servers.assert_called_once_with(self.repo)
        self.procs[0].stdin.close.assert_called_once()
        self.procs[0].wait.assert_called_once_with(timeout=5)

    def test_missing_oversized_and_untrusted_settings_use_discovery(self):
        self.assertFalse(dispatcher._mcp_hints(self.repo))
        for payload in (b'\xff', b'[bad', b'mcp_servers=1', b'[mcp_servers.docs]\n#' + b'x' * 2**20):
            self.config.write_bytes(payload)
            self.assertFalse(dispatcher._mcp_hints(self.repo))
        self.config.write_bytes(b'[mcp_servers.docs]\n')
        self.assertFalse(dispatcher._mcp_hints(self.home))
        with patch.dict(os.environ, CODEX_HOME="relative"):
            self.assertFalse(dispatcher._mcp_hints(self.repo))
        with patch.dict(os.environ, CODEX_HOME=""):
            self.assertFalse(dispatcher._mcp_hints(self.repo))

    def test_still_enabled_after_restart_fails_closed(self):
        self.config.write_bytes(b'[mcp_servers.one]\n')
        for client in self.clients:
            client.enabled_servers.return_value = ["two"]
        with self.assertRaises(RuntimeError), dispatcher.worker(self.args):
            self.fail()
        self.assertEqual(len(self.calls), 2)
        for client in self.clients:
            client.open.assert_not_called()

    def test_bad_key_is_never_passed_to_retry(self):
        self.clients[0].enabled_servers.return_value = ["foo.bar"]
        with self.assertRaises(RuntimeError), dispatcher.worker(self.args):
            self.fail()
        self.assertEqual(len(self.calls), 1)

    def test_failed_account_never_retries(self):
        self.config.write_bytes(b'[mcp_servers.docs]\n')
        self.clients[0].require_chatgpt.side_effect = RuntimeError("unverified")
        with self.assertRaisesRegex(RuntimeError, "unverified"), dispatcher.worker(self.args):
            self.fail()
        self.assertEqual(len(self.calls), 1)
        self.clients[0].enabled_servers.assert_not_called()

    def test_error_after_lease_is_not_a_signal_to_repeat(self):
        self.clients[0].enabled_servers.return_value = []
        with self.assertRaises(TimeoutError), dispatcher.worker(self.args):
            raise TimeoutError
        self.assertEqual(len(self.calls), 1)
