"""在新解释器中验证安装版入口的实例目录初始化顺序。"""

from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import List

import argparse
import json
import os
import signal
import subprocess
import sys
import textwrap

import pytest

from src.common.process_lease import ProcessLease
from src.host.config import HostConfig, save_host_config
from src.host.registry import Registry


PROJECT_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("entry", ["bootstrap", "host-list", "host-help"])
def test_packaged_entry_prepares_directory_before_business_import(tmp_path: Path, entry: str) -> None:
    environment = os.environ.copy()
    environment.pop("MAIBOT_INSTANCE_DIR", None)
    script = """
        from pathlib import Path
        import importlib.abc
        import os
        import sys

        sys.path.insert(0, sys.argv[1])
        from src.common import paths, version
        paths.PACKAGED_INSTALL = True
        version.read_project_version = lambda: "1.0.0"
        root = Path(sys.argv[2]).resolve()
        entry = sys.argv[3]

        class DirectoryReady(Exception):
            pass

        class CheckBusinessImport(importlib.abc.MetaPathFinder):
            def find_spec(self, fullname, path=None, target=None):
                if fullname in {"src.host.layout", "src.common.logger", "src.host.adopt"}:
                    assert os.environ.get(paths.INSTANCE_DIRECTORY_ENV) == str(root)
                    raise DirectoryReady(fullname)

        sys.meta_path.insert(0, CheckBusinessImport())
        if entry == "host-help":
            from src.cli.tool import main
            try:
                main(["host", "--help"])
            except SystemExit as exc:
                assert exc.code == 0
            else:
                raise AssertionError("help did not exit")
            assert paths.INSTANCE_DIRECTORY_ENV not in os.environ
        else:
            try:
                if entry == "bootstrap":
                    from src.host.bootstrap import main
                    main(root)
                else:
                    from src.cli.tool import main
                    main(["host", "list", "--directory", str(root)])
            except DirectoryReady:
                pass
            else:
                raise AssertionError("business import was not reached")
    """
    result = subprocess.run(
        [sys.executable, "-I", "-c", textwrap.dedent(script), str(PROJECT_ROOT), str(tmp_path), entry],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("previous_directory", [None, "another-workspace"])
@pytest.mark.parametrize("host_only", [False, True])
def test_launcher_supplies_directory_to_start_update_and_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, previous_directory: str | None, host_only: bool
) -> None:
    from src.host import launcher

    if previous_directory is None:
        monkeypatch.delenv("MAIBOT_INSTANCE_DIR", raising=False)
    else:
        monkeypatch.setenv("MAIBOT_INSTANCE_DIR", previous_directory)
    stages = []

    def command(stage: str, root: Path) -> List[str]:
        stages.append(stage)
        code = launcher.UPDATE_REQUESTED if len(stages) == 1 else 0
        # 实际启动新解释器，确保目录在 Python 执行任何业务代码之前已可见。
        script = (
            "import os, sys; "
            "from pathlib import Path; "
            "assert Path(os.environ['MAIBOT_INSTANCE_DIR']) == Path(sys.argv[1]); "
            f"assert ('--host-only' in sys.argv) is {host_only and stage == 'bootstrap'}; "
            f"sys.exit({code})"
        )
        return [sys.executable, "-I", "-c", script, str(root)]

    monkeypatch.setattr(launcher, "_command", command)
    assert launcher.main(tmp_path, host_only=host_only) == 0
    assert stages == ["bootstrap", "updater", "bootstrap"]
    assert os.environ.get("MAIBOT_INSTANCE_DIR") == previous_directory


def test_host_list_is_readonly_and_create_bot_holds_process_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from src.host import cli, layout

    uninitialized = tmp_path / "empty"
    uninitialized.mkdir()
    parser = argparse.ArgumentParser()
    MockError = type("ParserExit", (Exception,), {})

    def raise_parser_error(message: str) -> None:
        raise MockError(message)

    monkeypatch.setattr(parser, "error", raise_parser_error)
    with pytest.raises(MockError):
        cli.run_host_command(argparse.Namespace(directory=uninitialized, host_command="list"), parser)
    assert not (uninitialized / "host").exists()

    workspace_root = tmp_path / "workspace"
    (workspace_root / "host").mkdir(parents=True)
    save_host_config(workspace_root, HostConfig())
    registry = Registry(workspace_root)
    registry.create()
    bot_dir = workspace_root / "bots" / "demo"
    (bot_dir / "config").mkdir(parents=True)
    (bot_dir / "config" / "bot_config.toml").write_text("[inner]\n", encoding="utf-8")
    (bot_dir / "config" / "model_config.toml").write_text("[inner]\n", encoding="utf-8")
    bot = registry.add_bot("Demo", bot_dir, owned=True, initialization="initialized")

    with ProcessLease(workspace_root / "host" / "run.lock"):
        assert cli.run_host_command(argparse.Namespace(directory=workspace_root, host_command="list"), parser) == 0
        payload = json.loads(capsys.readouterr().out)
        assert [item["bot_id"] for item in payload] == [bot.bot_id]

        with pytest.raises(MockError, match="租约"):
            cli.run_host_command(
                argparse.Namespace(directory=workspace_root, host_command="create-bot", name="Blocked"),
                parser,
            )

    def assert_lease_held_during_create(workspace, name):
        with pytest.raises(RuntimeError, match="租约"):
            ProcessLease(workspace.root / "host" / "run.lock").__enter__()
        return bot

    monkeypatch.setattr(layout, "create_bot", assert_lease_held_during_create)
    assert cli.run_host_command(
        argparse.Namespace(directory=workspace_root, host_command="create-bot", name="Created"),
        parser,
    ) == 0


def test_launcher_does_not_terminate_updater_on_sigterm_and_updater_shields_signal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.host import launcher, updater

    terminated: List[str] = []

    class FakeChild:
        def __init__(self, stage: str, code: int) -> None:
            self.stage = stage
            self.code = code

        def poll(self):
            return None

        def terminate(self) -> None:
            terminated.append(self.stage)

        def wait(self) -> int:
            if self.stage == "updater":
                handler = signal.getsignal(signal.SIGTERM)
                assert callable(handler)
                handler(signal.SIGTERM, None)
            return self.code

    def fake_popen(cmd, **_kwargs):
        if "src.host.bootstrap" in cmd:
            return FakeChild("bootstrap", launcher.UPDATE_REQUESTED)
        return FakeChild("updater", 0)

    monkeypatch.setattr(launcher.subprocess, "Popen", fake_popen)
    assert launcher.main(tmp_path) == 130
    assert terminated == []

    def fake_apply_update(_logger, _root):
        handler = signal.getsignal(signal.SIGTERM)
        assert callable(handler)
        handler(signal.SIGTERM, None)
        return SimpleNamespace(rollback_error="", success=True, stage="done", rolled_back=False, error="")

    monkeypatch.setattr("src.common.self_update.apply_pending_update", fake_apply_update)
    monkeypatch.setattr(updater, "ensure_other_instances_stopped", lambda *_args: None)
    (tmp_path / "locks").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(updater, "update_environment", lambda: SimpleNamespace(locks=tmp_path / "locks"))
    monkeypatch.setattr(updater, "register_host_instance", lambda _root: nullcontext())
    (tmp_path / "host").mkdir(parents=True, exist_ok=True)
    assert updater.main(tmp_path) == 130
