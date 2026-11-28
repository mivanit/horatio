"""Run the OpenWrt installer with temporary files and mocked system commands.

Usage: uv run pytest tests/installers/test_openwrt.py
No network, package installation, service changes, or native modules are used.
"""

from __future__ import annotations

import hashlib
import json
import os
import pwd
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tests.support import ROOT

ASSET: bytes = b"// Chart.js test fixture\nwindow.Chart = {};\n"
ASSET_HASH: str = hashlib.sha256(ASSET).hexdigest()
MOCK: str = r"""#!/usr/bin/env python3
import json, os, pathlib, pwd, sys
name, args = pathlib.Path(sys.argv[0]).name, sys.argv[1:]
root = pathlib.Path(os.environ["HORATIO_INSTALL_TEST"])
event = {"command": name, "args": args}
if name == "crontab" and args[-1] != "-l":
    event["content"] = pathlib.Path(args[-1]).read_text()
if name == "test-uhttpd-service":
    config = root / "config.json"
    event["config"] = json.loads(config.read_text()) if config.exists() else None
with (root / "events").open("a") as out:
    out.write(json.dumps(event) + "\n")
if [name, *args] == json.loads(os.environ.get("HORATIO_FAIL_COMMAND", "[]")):
    print("injected command failure", file=sys.stderr)
    sys.exit(1)
if name == "uci" and args[:2] == ["get", "network.lan.ipaddr"]:
    print(os.environ.get("HORATIO_DETECTED_LAN_IP", "192.168.1.1"))
elif name == "uci" and args == ["-q", "get", "uhttpd.dashboard"]:
    sys.exit(1 if os.environ.get("HORATIO_SECTION_MISSING") == "1" else 0)
elif name == "apk" and args == ["list", "--installed"]:
    # HORATIO_APK_LIST: "plain" prints name-version lines, "other" a format the
    # installer does not know, "fail" nothing and a failure.
    mode = os.environ.get("HORATIO_APK_LIST", "plain")
    if mode == "fail":
        sys.exit(1)
    for package in os.environ.get("HORATIO_APK_INSTALLED", "uhttpd uhttpd-mod-lua").split():
        version = "-2026.01.02~abcdef12-r1 aarch64_cortex-a53 {feeds/base} (ISC) [installed]"
        print(package + version if mode == "plain" else "[installed] " + package)
elif name == "apk" and args[:2] == ["info", "-e"]:
    # HORATIO_APK_INFO=no: an apk without this query.
    known = os.environ.get("HORATIO_APK_INSTALLED", "uhttpd uhttpd-mod-lua").split()
    sys.exit(0 if os.environ.get("HORATIO_APK_INFO") != "no" and args[2] in known else 1)
elif name == "ip":
    print("    inet 127.0.0.1/8 scope host lo")
    address = os.environ.get("HORATIO_INTERFACE_IP", "192.168.2.1/24")
    if address:
        print("    inet " + address + " scope global br-lan")
elif name == "wget" and args[-1].startswith("https://"):
    dest = pathlib.Path(args[args.index("-qO") + 1])
    mode = os.environ.get("HORATIO_DOWNLOAD_MODE", "success")
    dest.write_bytes((root / "asset").read_bytes() if mode == "success" else b"partial download")
    sys.exit(4 if mode == "failure" else 0)
elif name == "crontab":
    assert args[:2] == ["-c", str(root / "crontabs")], args
    table = pathlib.Path(args[1]) / pwd.getpwuid(os.geteuid()).pw_name
    if args[2:] == ["-l"]:
        if not table.exists():
            sys.exit(1)
        sys.stdout.write(table.read_text())
    else:
        mode = os.environ.get("HORATIO_CRON_WRITE_MODE", "success")
        if mode == "failure":
            print("injected crontab write failure", file=sys.stderr)
            sys.exit(1)
        if mode != "silent":
            table.write_text(event["content"])
elif name == "test-uhttpd-service" and event["config"] is None and os.environ["HORATIO_UNINSTALL"] != "1":
    sys.exit(42)
"""


# The line of index.html's theme loader that the installer stamps; the real
# page must still contain it, or themes would be served unstamped.
THEME_LOADER: str = next(
    line + "\n"
    for line in (ROOT / "index.html").read_text().splitlines()
    if "+ t + '.css\"" in line
)


class TestOpenWrtInstaller:
    @pytest.fixture(autouse=True)
    def setup(self: TestOpenWrtInstaller, tmp_path: Path) -> None:
        self.root: Path = tmp_path
        (self.root / "lua").mkdir()
        (self.root / "static").mkdir()
        (self.root / "static/app.js").write_text("// app\n")
        (self.root / "index.html").write_text("<!doctype html>\n")
        (self.root / "themes").mkdir()
        (self.root / "themes/b-2.css").write_text(":root{}\n")
        (self.root / "themes/a_1.css").write_text(":root{}\n")
        (self.root / "themes/bad.name.css").write_text("")
        (self.root / "themes/default.css").write_text("")
        (self.root / "themes/README.md").write_text("")
        (self.root / ".git").mkdir()
        (self.root / ".git/config").write_text("[remote]\n")
        self.bin: Path = self.root / "bin"
        self.bin.mkdir()
        (self.root / "crontabs").mkdir()
        self.cron: Path = self.root / "crontabs" / pwd.getpwuid(os.geteuid()).pw_name
        self.asset: Path = self.root / "static/chart.umd.min.js"
        (self.root / "asset").write_bytes(ASSET)
        self.example: dict[str, Any] = {
            "title": "Example",
            "ping_targets": [{"address": "8.8.8.8"}],
        }
        (self.root / "config.example.json").write_text(json.dumps(self.example))
        script: str = (ROOT / "lua/install-openwrt.sh").read_text()
        # Redirect system paths to fixtures. The actual installer control flow,
        # checksum utility, temporary file and mv run.
        script = script.replace("/etc/init.d/uhttpd", "test-uhttpd-service")
        script = script.replace("/etc/init.d/cron", "test-cron-service")
        script = script.replace("/etc/crontabs", str(self.root / "crontabs"))
        helper = (ROOT / "lua/prepare-web.sh").read_text()
        helper = re.sub(
            r'CHARTJS_SHA256="[a-f0-9]+"', f'CHARTJS_SHA256="{ASSET_HASH}"', helper
        )
        (self.root / "lua/prepare-web.sh").write_text(helper)
        self.script: Path = self.root / "lua/install-openwrt.sh"
        self.script.write_text(script)
        mock: Path = self.bin / "mock"
        mock.write_text(MOCK)
        mock.chmod(0o755)
        name: str
        for name in (
            "uci",
            "uhttpd",
            "apk",
            "wget",
            "crontab",
            "sleep",
            "ip",
            "test-uhttpd-service",
            "test-cron-service",
        ):
            (self.bin / name).symlink_to(mock)

    def run_install(
        self: TestOpenWrtInstaller,
        mode: str = "success",
        *,
        extra_env: dict[str, str] | None = None,
        uninstall: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        env: dict[str, str] = dict(
            os.environ,
            PATH=f"{self.bin}:{os.environ['PATH']}",
            HORATIO_INSTALL_TEST=str(self.root),
            HORATIO_DOWNLOAD_MODE=mode,
            HORATIO_UNINSTALL="1" if uninstall else "0",
        )
        env.pop("LAN_IP", None)
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            ["sh", str(self.script), *(["--uninstall"] if uninstall else [])],
            env=env,
            text=True,
            capture_output=True,
            timeout=10,
        )

    def events(self: TestOpenWrtInstaller, command: str) -> list[dict[str, Any]]:
        path: Path = self.root / "events"
        entries: list[dict[str, Any]] = (
            [json.loads(line) for line in path.read_text().splitlines()]
            if path.exists()
            else []
        )
        return [entry for entry in entries if entry["command"] == command]

    def downloads(self: TestOpenWrtInstaller) -> list[dict[str, Any]]:
        return [
            entry
            for entry in self.events("wget")
            if entry["args"][-1].startswith("https://")
        ]

    def cron_writes(self: TestOpenWrtInstaller) -> list[dict[str, Any]]:
        return [entry for entry in self.events("crontab") if "content" in entry]

    def packages(self: TestOpenWrtInstaller) -> list[list[str]]:
        """The apk calls that change something, in order."""
        return [
            event["args"]
            for event in self.events("apk")
            if event["args"][0] not in ("list", "info")
        ]

    def test_apk_refreshes_its_index_and_upgrades_uhttpd_with_all_its_plugins(
        self: TestOpenWrtInstaller,
    ) -> None:
        wanted: list[str] = ["luci-lib-jsonc", "luci-lib-nixio"]
        assert self.run_install().returncode == 0
        assert self.packages() == [
            ["update"],
            ["add", "--upgrade", "uhttpd", "uhttpd-mod-lua", *wanted],
        ]
        # LuCI's plugins, when the router has them, go into the same transaction:
        # an old uhttpd-mod-ubus beside a new uhttpd breaks LuCI. A package
        # that merely starts with the same letters does not.
        (self.root / "events").unlink()
        installed: str = (
            "uhttpd uhttpd-mod-lua uhttpd-mod-ubus uhttpd-mod-ucode uhttpd-mod-ubusx"
        )
        assert (
            self.run_install(extra_env={"HORATIO_APK_INSTALLED": installed}).returncode
            == 0
        )
        upgrade: list[str] = [
            "add",
            "--upgrade",
            "uhttpd",
            "uhttpd-mod-lua",
            "uhttpd-mod-ubus",
            "uhttpd-mod-ucode",
            *wanted,
        ]
        assert self.packages()[1] == upgrade
        # The plugins are found whichever of apk's two answers still works: an apk
        # without `info -e`, or a list that fails or prints another format, must
        # not silently bring the breakage back.
        odd: dict[str, str]
        for odd in (
            {"HORATIO_APK_INFO": "no"},
            {"HORATIO_APK_LIST": "other"},
            {"HORATIO_APK_LIST": "fail"},
        ):
            (self.root / "events").unlink()
            result: subprocess.CompletedProcess[str] = self.run_install(
                extra_env={"HORATIO_APK_INSTALLED": installed, **odd}
            )
            assert result.returncode == 0, (odd, result.stderr)
            assert self.packages()[1] == upgrade, odd

    def test_a_failed_apk_update_is_a_warning_not_the_end(
        self: TestOpenWrtInstaller,
    ) -> None:
        result: subprocess.CompletedProcess[str] = self.run_install(
            extra_env={"HORATIO_FAIL_COMMAND": '["apk", "update"]'}
        )
        assert result.returncode == 0, result.stderr
        assert "apk update failed" in result.stdout + result.stderr
        assert self.packages()[1][:2] == ["add", "--upgrade"]

    def test_download_failure_is_retried_and_config_precedes_restart(
        self: TestOpenWrtInstaller,
    ) -> None:
        failed: subprocess.CompletedProcess[str] = self.run_install("failure")
        assert failed.returncode != 0
        assert not self.asset.exists()
        assert list((self.root / "static").glob(".chart.*")) == []
        assert self.events("test-uhttpd-service") == []
        recovered: subprocess.CompletedProcess[str] = self.run_install()
        assert recovered.returncode == 0, recovered.stderr + recovered.stdout
        assert self.asset.read_bytes() == ASSET
        assert len(self.downloads()) == 2
        assert self.events("test-uhttpd-service")[0]["config"] == self.example
        assert all((entry["args"][1] != str(self.asset) for entry in self.downloads()))

    def test_existing_empty_or_partial_asset_is_repaired(
        self: TestOpenWrtInstaller, subtests: pytest.Subtests
    ) -> None:
        old: bytes
        for old in (b"", b"old partial download"):
            with subtests.test(old=old):
                self.asset.write_bytes(old)
                result: subprocess.CompletedProcess[str] = self.run_install()
                assert result.returncode == 0, result.stderr + result.stdout
                assert self.asset.read_bytes() == ASSET

    def test_checksum_mismatch_keeps_previous_asset_and_does_not_restart(
        self: TestOpenWrtInstaller,
    ) -> None:
        previous: bytes = b"previous asset"
        self.asset.write_bytes(previous)
        result: subprocess.CompletedProcess[str] = self.run_install("mismatch")
        assert result.returncode != 0
        assert self.asset.read_bytes() == previous
        assert list((self.root / "static").glob(".chart.*")) == []
        assert self.events("test-uhttpd-service") == []

    def test_valid_asset_and_existing_config_are_preserved(
        self: TestOpenWrtInstaller,
    ) -> None:
        self.asset.write_bytes(ASSET)
        custom: dict[str, Any] = {"title": "My Router", "ping_targets": []}
        (self.root / "config.json").write_text(json.dumps(custom))
        result: subprocess.CompletedProcess[str] = self.run_install("failure")
        assert result.returncode == 0, result.stderr + result.stdout
        assert self.downloads() == []
        assert self.events("test-uhttpd-service")[0]["config"] == custom

    def test_pins_match_linux_installer(self: TestOpenWrtInstaller) -> None:
        key: str
        for key in ("CHARTJS_VERSION", "CHARTJS_SHA256"):
            pattern: str = rf'^{key}="([^"]+)"$'
            router: re.Match[str] | None = re.search(
                pattern, (ROOT / "lua/prepare-web.sh").read_text(), re.MULTILINE
            )
            linux: re.Match[str] | None = re.search(
                pattern, (ROOT / "install.sh").read_text(), re.MULTILINE
            )
            assert router is not None
            assert linux is not None
            assert router.group(1) == linux.group(1)

    def test_lan_ip_override_skips_detection_and_strips_cidr(
        self: TestOpenWrtInstaller,
        subtests: pytest.Subtests,
    ) -> None:
        address: str
        for address in ("192.168.50.1", "192.168.50.1/24"):
            with subtests.test(address=address):
                result: subprocess.CompletedProcess[str] = self.run_install(
                    extra_env={"LAN_IP": address}
                )
                assert result.returncode == 0, result.stderr + result.stdout
                assert [
                    "add_list",
                    "uhttpd.dashboard.listen_http=192.168.50.1:8080",
                ] in [event["args"] for event in self.events("uci")]
                assert ["get", "network.lan.ipaddr"] not in [
                    event["args"] for event in self.events("uci")
                ]
                assert self.events("ip") == []
                assert (
                    self.events("wget")[-1]["args"][-1]
                    == "http://192.168.50.1:8080/api/4/load"
                )

    def test_empty_override_uses_detected_lan_ip(self: TestOpenWrtInstaller) -> None:
        result: subprocess.CompletedProcess[str] = self.run_install(
            extra_env={"LAN_IP": "", "HORATIO_DETECTED_LAN_IP": "192.168.3.1/24"}
        )
        assert result.returncode == 0, result.stderr + result.stdout
        assert ["add_list", "uhttpd.dashboard.listen_http=192.168.3.1:8080"] in [
            event["args"] for event in self.events("uci")
        ]
        assert self.events("ip") == []

    def test_missing_uci_address_falls_back_to_non_loopback_interface(
        self: TestOpenWrtInstaller,
    ) -> None:
        result: subprocess.CompletedProcess[str] = self.run_install(
            extra_env={"HORATIO_DETECTED_LAN_IP": ""}
        )
        assert result.returncode == 0, result.stderr + result.stdout
        assert ["add_list", "uhttpd.dashboard.listen_http=192.168.2.1:8080"] in [
            event["args"] for event in self.events("uci")
        ]
        assert len(self.events("ip")) == 1
        assert "guessed 192.168.2.1 " in result.stdout

    def test_only_owned_cron_entries_are_replaced_or_removed(
        self: TestOpenWrtInstaller,
        subtests: pytest.Subtests,
    ) -> None:
        unrelated: str = (
            "0 1 * * * /usr/local/bin/dashboard-history-backup.sh\n"
            "5 1 * * * echo dashboard-history\n"
            "10 1 * * * /backup # dashboard-history-backup\n"
            "15 1 * * * /ordinary-job\n"
        )
        owned: str = (
            "0 3,15 * * * /old-job # dashboard-history\n"
            "0 3,15 * * * /duplicate-job # dashboard-history \t\n"
        )
        uninstall: bool
        for uninstall in (False, True):
            with subtests.test(uninstall=uninstall):
                self.cron.write_text(unrelated + owned)
                (self.root / "events").unlink(missing_ok=True)
                result: subprocess.CompletedProcess[str] = self.run_install(
                    uninstall=uninstall
                )
                assert result.returncode == 0, result.stderr + result.stdout
                writes: list[dict[str, Any]] = self.cron_writes()
                assert len(writes) == 1
                final: str = self.cron.read_text()
                assert writes[0]["content"] == final
                if uninstall:
                    assert final == unrelated
                else:
                    expected: str = (
                        "*/5 * * * * wget -qO /dev/null "
                        "http://192.168.1.1:8080/api/history/tick # dashboard-history\n"
                    )
                    assert final == unrelated + expected

    def test_missing_and_empty_cron_tables_are_supported(
        self: TestOpenWrtInstaller, subtests: pytest.Subtests
    ) -> None:
        exists: bool
        for exists in (False, True):
            uninstall: bool
            for uninstall in (False, True):
                with subtests.test(exists=exists, uninstall=uninstall):
                    self.cron.unlink(missing_ok=True)
                    if exists:
                        self.cron.write_text("")
                    result: subprocess.CompletedProcess[str] = self.run_install(
                        uninstall=uninstall
                    )
                    assert result.returncode == 0, result.stderr + result.stdout
                    assert self.cron.read_text().count("# dashboard-history") == (
                        0 if uninstall else 1
                    )

    def test_failed_cron_read_never_replaces_existing_jobs(
        self: TestOpenWrtInstaller,
        subtests: pytest.Subtests,
    ) -> None:
        previous: str = "0 1 * * * /backup\n0 3,15 * * * /record # dashboard-history\n"
        uninstall: bool
        for uninstall in (False, True):
            with subtests.test(uninstall=uninstall):
                self.cron.write_text(previous)
                result: subprocess.CompletedProcess[str] = self.run_install(
                    uninstall=uninstall,
                    extra_env={
                        "HORATIO_FAIL_COMMAND": json.dumps(
                            ["crontab", "-c", str(self.cron.parent), "-l"]
                        ),
                    },
                )
                assert result.returncode != 0
                assert self.cron.read_text() == previous
                assert self.cron_writes() == []
                assert "Dashboard removed." not in result.stdout

    def test_broken_cron_symlink_is_not_treated_as_an_empty_table(
        self: TestOpenWrtInstaller,
    ) -> None:
        self.cron.symlink_to(self.root / "missing-table")
        result: subprocess.CompletedProcess[str] = self.run_install()
        assert result.returncode != 0
        assert self.cron.is_symlink()
        assert self.cron_writes() == []

    def test_failed_or_silently_ignored_cron_write_is_reported(
        self: TestOpenWrtInstaller,
        subtests: pytest.Subtests,
    ) -> None:
        previous: str = "0 1 * * * /backup\n0 3,15 * * * /record # dashboard-history\n"
        mode: str
        for mode in ("failure", "silent"):
            uninstall: bool
            for uninstall in (False, True):
                with subtests.test(mode=mode, uninstall=uninstall):
                    self.cron.write_text(previous)
                    (self.root / "events").unlink(missing_ok=True)
                    result: subprocess.CompletedProcess[str] = self.run_install(
                        uninstall=uninstall, extra_env={"HORATIO_CRON_WRITE_MODE": mode}
                    )
                    assert result.returncode != 0
                    assert self.cron.read_text() == previous
                    assert len(self.cron_writes()) == 1
                    assert "Dashboard removed." not in result.stdout
                    assert "Dashboard is running!" not in result.stdout

    def test_uninstall_stops_on_uci_or_service_failure_before_removing_cron(
        self: TestOpenWrtInstaller,
        subtests: pytest.Subtests,
    ) -> None:
        previous: str = "0 3,15 * * * /record # dashboard-history\n"
        command: list[str]
        for command in (
            ["uci", "show", "uhttpd"],
            ["uci", "delete", "uhttpd.dashboard"],
            ["uci", "commit", "uhttpd"],
            ["test-uhttpd-service", "restart"],
        ):
            with subtests.test(command=command):
                self.cron.write_text(previous)
                result: subprocess.CompletedProcess[str] = self.run_install(
                    uninstall=True,
                    extra_env={"HORATIO_FAIL_COMMAND": json.dumps(command)},
                )
                assert result.returncode != 0
                assert "injected command failure" in result.stderr
                assert "Dashboard removed." not in result.stdout
                assert self.cron.read_text() == previous
                assert self.cron_writes() == []

    def test_uninstall_missing_section_is_repeatable_and_preserves_data(
        self: TestOpenWrtInstaller,
    ) -> None:
        previous: str = "0 1 * * * /backup\n"
        self.cron.write_text(previous)
        config: Path = self.root / "config.json"
        config.write_text('{"title": "My Router"}\n')
        history: Path = self.root / "logs/history.jsonl"
        history.parent.mkdir()
        history.write_text('{"ts": 42}\n')
        for _ in range(2):
            result: subprocess.CompletedProcess[str] = self.run_install(
                uninstall=True, extra_env={"HORATIO_SECTION_MISSING": "1"}
            )
            assert result.returncode == 0, result.stderr + result.stdout
            assert "Dashboard removed." in result.stdout
            assert self.cron.read_text() == previous
            assert config.read_text() == '{"title": "My Router"}\n'
            assert history.read_text() == '{"ts": 42}\n'
        assert ["delete", "uhttpd.dashboard"] not in [
            event["args"] for event in self.events("uci")
        ]

    def test_install_reports_cron_service_failure(self: TestOpenWrtInstaller) -> None:
        result: subprocess.CompletedProcess[str] = self.run_install(
            extra_env={
                "HORATIO_FAIL_COMMAND": json.dumps(["test-cron-service", "restart"]),
            }
        )
        assert result.returncode != 0
        assert "Dashboard is running!" not in result.stdout

    def uci_args(self: TestOpenWrtInstaller) -> list[list[str]]:
        return [event["args"] for event in self.events("uci")]

    def assert_served_tree(self: TestOpenWrtInstaller, config: Any) -> None:
        www: Path = self.root / "www"
        assert ["set", f"uhttpd.dashboard.home={www}"] in self.uci_args()
        assert ["set", "uhttpd.dashboard.no_symlinks=1"] in self.uci_args()
        assert sorted(path.name for path in www.iterdir()) == [
            "config.json",
            "index.html",
            "static",
            "themes",
        ]
        # Only loadable names are copied and listed for the picker.
        assert sorted(path.name for path in (www / "themes").iterdir()) == [
            "a_1.css",
            "b-2.css",
            "index.json",
        ]
        assert json.loads((www / "themes/index.json").read_text()) == ["a_1", "b-2"]
        assert (www / "index.html").read_text() == "<!doctype html>\n"
        assert (www / "static/app.js").read_text() == "// app\n"
        assert (www / "static/chart.umd.min.js").read_bytes() == ASSET
        served: Path = www / "config.json"
        assert served.is_file() and not served.is_symlink()
        assert json.loads(served.read_text()) == config
        # The handler and the documented edit path still reach the same file.
        link: Path = self.root / "config.json"
        assert link.is_symlink() and os.readlink(link) == "www/config.json"
        assert link.resolve() == served.resolve()

    def test_web_root_excludes_checkout_and_serves_example_config(
        self: TestOpenWrtInstaller,
    ) -> None:
        result: subprocess.CompletedProcess[str] = self.run_install()
        assert result.returncode == 0, result.stderr + result.stdout
        assert ["set", f"uhttpd.dashboard.home={self.root}"] not in self.uci_args()
        self.assert_served_tree(self.example)
        assert self.events("test-uhttpd-service")[0]["config"] == self.example

    def test_served_asset_urls_carry_the_version(
        self: TestOpenWrtInstaller,
    ) -> None:
        # uhttpd sends no Cache-Control: a versioned URL is what makes an update
        # reach browsers that cached the old scripts.
        (self.root / "VERSION").write_text("1.2.3\n")
        (self.root / "index.html").write_text(
            '<link rel="stylesheet" href="/static/style.css">\n'
            '<link rel="icon" href="/static/favicon.svg">\n'
            '<script src="/static/app.js"></script>\n' + THEME_LOADER
        )
        result: subprocess.CompletedProcess[str] = self.run_install()
        assert result.returncode == 0, result.stderr + result.stdout
        served: str = (self.root / "www/index.html").read_text()
        stamps: list[str] = re.findall(
            r'"/static/(?:style\.css|app\.js)\?v=([^"]+)"', served
        )
        assert len(stamps) == 2 and stamps[0] == stamps[1], served
        assert re.fullmatch(r"1\.2\.3-\d+", stamps[0]), stamps
        assert '"/static/favicon.svg"' in served, "only scripts and styles"
        # The theme loader builds its URL in JS; it gets the same stamp.
        assert f"+ t + '.css?v={stamps[0]}\"" in served, served

    def test_existing_config_is_migrated_and_rerun_is_idempotent(
        self: TestOpenWrtInstaller,
    ) -> None:
        custom: dict[str, Any] = {"title": "My Router", "ping_targets": []}
        (self.root / "config.json").write_text(json.dumps(custom))
        for _ in range(2):
            result: subprocess.CompletedProcess[str] = self.run_install()
            assert result.returncode == 0, result.stderr + result.stdout
            self.assert_served_tree(custom)
        # Edits through the root path reach the served file.
        edited: dict[str, Any] = {"title": "Edited"}
        (self.root / "config.json").write_text(json.dumps(edited))
        assert json.loads((self.root / "www/config.json").read_text()) == edited
        # Stale served assets are refreshed from the checkout on rerun.
        (self.root / "static/app.js").write_text("// app\n")
        (self.root / "www/static/stale.js").write_text("old")
        result = self.run_install()
        assert result.returncode == 0, result.stderr + result.stdout
        self.assert_served_tree(edited)

    def two_configs(self: TestOpenWrtInstaller, root_newer: bool) -> None:
        """A tool replaced the config.json link with a copy: two configs, one newer."""
        (self.root / "www").mkdir()
        (self.root / "www/config.json").write_text('{"title": "www"}')
        (self.root / "config.json").write_text('{"title": "root"}')
        newer: Path = self.root / ("config.json" if root_newer else "www/config.json")
        older: Path = self.root / ("www/config.json" if root_newer else "config.json")
        os.utime(older, (1_000_000, 1_000_000))
        os.utime(newer, (2_000_000, 2_000_000))

    def test_newer_root_copy_wins_and_served_copy_is_kept_as_bak(
        self: TestOpenWrtInstaller,
    ) -> None:
        # Edited through a tool that replaced the link: those edits are the latest.
        self.two_configs(root_newer=True)
        result: subprocess.CompletedProcess[str] = self.run_install()
        assert result.returncode == 0, result.stderr + result.stdout
        self.assert_served_tree({"title": "root"})
        assert json.loads((self.root / "config.json.bak").read_text()) == {
            "title": "www"
        }

    def test_newer_served_copy_wins_and_stray_copy_is_kept_as_bak(
        self: TestOpenWrtInstaller,
    ) -> None:
        # Edited www/config.json after the link was replaced: a rerun keeps it.
        self.two_configs(root_newer=False)
        result: subprocess.CompletedProcess[str] = self.run_install()
        assert result.returncode == 0, result.stderr + result.stdout
        self.assert_served_tree({"title": "www"})
        assert json.loads((self.root / "config.json.bak").read_text()) == {
            "title": "root"
        }

    def test_identical_copies_merge_without_bak(
        self: TestOpenWrtInstaller,
    ) -> None:
        (self.root / "www").mkdir()
        (self.root / "www/config.json").write_text('{"title": "same"}')
        (self.root / "config.json").write_text('{"title": "same"}')
        result: subprocess.CompletedProcess[str] = self.run_install()
        assert result.returncode == 0, result.stderr + result.stdout
        self.assert_served_tree({"title": "same"})
        assert not (self.root / "config.json.bak").exists()

    def test_existing_config_backup_is_never_overwritten(
        self: TestOpenWrtInstaller,
    ) -> None:
        self.two_configs(root_newer=True)
        previous = self.root / "config.json.bak"
        previous.write_text("older backup")
        result = self.run_install()
        assert result.returncode == 0, result.stderr + result.stdout
        assert previous.read_text() == "older backup"
        assert json.loads((self.root / "config.json.bak.1").read_text()) == {
            "title": "www"
        }

    def test_failed_readiness_is_a_failed_install(self: TestOpenWrtInstaller) -> None:
        result = self.run_install(
            extra_env={
                "HORATIO_FAIL_COMMAND": json.dumps(
                    [
                        "wget",
                        "-T",
                        "10",
                        "-qO",
                        "/dev/null",
                        "http://192.168.1.1:8080/api/4/load",
                    ]
                )
            }
        )
        assert result.returncode != 0
        assert "did not become ready" in result.stdout

    def test_without_themes_the_picker_list_is_empty(
        self: TestOpenWrtInstaller,
    ) -> None:
        shutil.rmtree(self.root / "themes")
        result: subprocess.CompletedProcess[str] = self.run_install()
        assert result.returncode == 0, result.stderr + result.stdout
        assert json.loads((self.root / "www/themes/index.json").read_text()) == []

    def test_uninstall_removes_served_copies_but_keeps_config(
        self: TestOpenWrtInstaller,
    ) -> None:
        assert self.run_install().returncode == 0
        result: subprocess.CompletedProcess[str] = self.run_install(uninstall=True)
        assert result.returncode == 0, result.stderr + result.stdout
        www: Path = self.root / "www"
        assert [path.name for path in www.iterdir()] == ["config.json"]
        assert json.loads((self.root / "config.json").read_text()) == self.example
