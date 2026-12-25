"""Exercise the published runtime and its receipts without a plugin checkout."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from tests import test_release as release
from tests import test_uninstall_continuity as continuity
from tests import test_runtime_v10_live_loop as v10


def _publication():
    """Use the installer itself for staging, publication and both receipts."""
    script = release._read("install.sh")
    functions = []
    for name in ("owned_metadata", "owned_file_cas", "owned_tree_cas",
                 "owned_tree_generation", "atomic_install_tree", "atomic_install_file",
                 "write_managed_receipt", "install_preflighted_cli",
                 "runtime_tree_digest", "write_runtime_receipt"):
        start = script.index("\n" + name + "() {")
        end = script.index("\n}\n", start)
        functions.append(script[start:end + 3])
    stage = script.split('\nstep "3/9 runtime"\n', 1)[1].split(
        "\nupdate_install_launch_fence_desired ", 1)[0]
    return "set -euo pipefail\n" + "".join(functions) + stage + r'''
BINDIR="$SHARE/bin"
MANAGED_DIR="$HOME/.local/state/sia/managed-install"
CLI_PATH="$HOME/.local/bin/sia"
CLI_RECEIPT="$MANAGED_DIR/sia-cli"
RUNTIME_RECEIPT="$MANAGED_DIR/runtime"
SIA_CLI_EXPECTED=absent
published="$(atomic_install_tree "$SIA_RUNTIME_STAGE" "$BINDIR" \
    "$SHARE/.bin.previous.XXXXXX" absent)"
install_preflighted_cli
IFS=$'\t' read -r installed backup <<< "$published"
[ -z "$backup" ]
write_runtime_receipt "$installed" "$STAGED_RUNTIME_DIGEST"
'''


class InstalledUninstall(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory(prefix="sia-published-")
        self.addCleanup(work.cleanup)
        home, trace, self.env = continuity.ContinuityUninstall()._environment(work.name)
        self.home = Path(home)
        self.trace = Path(trace)
        self.share = self.home / ".local/share/sia"
        self.runtime = self.share / "bin"
        self.cli = self.home / ".local/bin/sia"
        self.managed = self.home / ".local/state/sia/managed-install"
        self.share.mkdir(parents=True)
        launcher = os.path.join(work.name, "stable-launcher")
        self.launcher = launcher
        release._generate_stable_launcher(launcher)
        staged = subprocess.run(
            ["bash", "-s"], input=_publication(), text=True, cwd=home,
            capture_output=True, timeout=60,
            env=dict(self.env, REPO=release.REPO, SHARE=str(self.share),
                     SIA_STABLE_LAUNCHER=launcher))
        self.assertEqual(staged.returncode, 0, staged.stderr)
        self.corpus = self.share / "corpus" / "synthetic.txt"
        release._write(str(self.corpus), "synthetic\n", 0o600)

    def _uninstall(self, *arguments):
        return subprocess.run(
            [str(self.cli), "uninstall", *arguments], env=self.env,
            cwd=self.home, capture_output=True, text=True, timeout=60)

    def test_uninstall_without_checkout(self):
        result = self._uninstall()
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        for path in (self.cli, self.runtime, self.managed / "runtime",
                     self.managed / "sia-cli"):
            self.assertFalse(path.exists(), path)
        self.assertEqual(self.corpus.read_bytes(), b"synthetic\n")

    def test_invalid_authority_refuses_before_teardown_and_retry_works(self):
        helper = self.runtime / "siarelease.py"
        original = helper.read_bytes()
        marker = self.home / "executed"
        paths = (self.cli, self.managed / "runtime", self.managed / "sia-cli",
                 self.corpus, self.runtime / "uninstall.sh")
        before = [path.read_bytes() for path in paths]
        alternate = self.home / "alternate.py"
        alternate.write_bytes(original)
        for damage in ("missing", "replacement", "symlink", "hardlink",
                       "writable", "fifo", "oversized"):
            with self.subTest(damage=damage):
                helper.unlink()
                if damage == "replacement":
                    helper.write_text(f"open({str(marker)!r}, 'wb').close()\n")
                elif damage == "symlink":
                    helper.symlink_to(alternate)
                elif damage == "hardlink":
                    helper.hardlink_to(alternate)
                elif damage == "writable":
                    helper.write_bytes(original)
                    helper.chmod(0o666)
                elif damage == "fifo":
                    os.mkfifo(helper)
                elif damage == "oversized":
                    with helper.open("wb") as stream:
                        stream.truncate(16_777_217)
                result = self._uninstall("--purge")
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("release lifetime refused", result.stderr)
                self.assertFalse(marker.exists())
                self.assertFalse(self.trace.exists())
                self.assertEqual([path.read_bytes() for path in paths], before)
                helper.unlink(missing_ok=True)
                helper.write_bytes(original)
                helper.chmod(0o644)
        retry = self._uninstall()
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertFalse(self.runtime.exists())
        self.assertEqual(self.corpus.read_bytes(), b"synthetic\n")

    def test_modified_runtime_does_not_authorize_removal_or_purge(self):
        member = self.runtime / "siatakes.py"
        member.write_bytes(b"changed\n")
        receipt = self.managed / "runtime"
        before = receipt.read_bytes()
        result = self._uninstall("--purge")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("runtime preserved", result.stderr)
        self.assertEqual(receipt.read_bytes(), before)
        self.assertEqual(member.read_bytes(), b"changed\n")
        self.assertEqual(self.corpus.read_bytes(), b"synthetic\n")

    def test_stale_pin_blocks_staging_before_publication(self):
        # Corrupt only the staged helper, after copying and before measurement.
        probe = 'python3 -I "$REPO/bin/sialifetime.py" check-installed-authority'
        script = _publication()
        self.assertEqual(script.count(probe), 1)
        sabotage = 'printf "raise SystemExit(0)" > "$SIA_RUNTIME_STAGE/siarelease.py"'
        target = self.home / "empty"
        target.mkdir()
        check = subprocess.run(
            ["bash", "-s"], input=script.replace(probe, sabotage + "\n" + probe),
            cwd=self.home, text=True, capture_output=True, timeout=30,
            env=dict(self.env, REPO=release.REPO, SHARE=str(target),
                     SIA_STABLE_LAUNCHER=self.launcher))
        self.assertEqual(check.returncode, 2, check.stderr)
        self.assertIn("authority digest mismatch", check.stderr)
        self.assertFalse((target / "bin").exists())
        self.assertFalse(self.trace.exists())


class RuntimeReceiptCompatibility(unittest.TestCase):
    def test_v18_helper_is_required_and_v17_keeps_its_digest(self):
        authority = release.SIARELEASE
        fence = v10.RuntimeV10LiveLoop
        old = "d50c9471fe0c9299981f64d5969ecda757e076e3bffb64e2258893d7328cbb47"
        new = "7c531023513ee29b87a9b19c069afe35b800cb782a2f10ae562dcc0f4ab6ee9e"
        function = release._uninstaller_fenced_runtime_shell(
            release._read("uninstall.sh"))
        with tempfile.TemporaryDirectory() as root:
            runtime = os.path.join(root, "runtime")
            helper = os.path.join(runtime, "siarelease.py")
            paths = fence.fence_paths(root, runtime)
            release._plant_runtime_tree(runtime, authority.MODERN_V17_RUNTIME_NAMES)
            self.assertEqual(authority.runtime_tree_digest(runtime), old)
            fence.publish_fence(paths, old)
            self.assertEqual(fence.fence_result(function, paths).returncode, 0)
            release._write(helper, "siarelease.py\n", 0o644)
            self.assertEqual(authority.runtime_tree_digest(runtime), new)
            self.assertNotEqual(fence.fence_result(function, paths).returncode, 0)
            fence.publish_fence(paths, new)
            self.assertEqual(fence.fence_result(function, paths).returncode, 0)
            release._write(helper, "changed\n", 0o644)
            self.assertNotEqual(fence.fence_result(function, paths).returncode, 0)
            os.unlink(helper)
            self.assertEqual(authority.runtime_tree_digest(runtime), old)
            self.assertNotEqual(fence.fence_result(function, paths).returncode, 0)
