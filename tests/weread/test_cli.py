"""通过已安装的命令入口验证用户可见行为。"""

import subprocess
import sys
from pathlib import Path

import pytest


def test_installed_command_shows_help_without_starting_ui() -> None:
    """帮助命令无需交互终端即可成功退出。"""
    command = Path(sys.executable).parent / "weread"
    result = subprocess.run([str(command), "--help"], capture_output=True, text=True, timeout=10)

    assert result.returncode == 0, result.stderr
    assert "微信读书" in result.stdout
    assert "--help" in result.stdout
    assert "--debug" in result.stdout


@pytest.mark.parametrize("arguments", [[], ["doctor"]])
def test_doctor_fails_cleanly_without_interactive_terminal(arguments: list[str]) -> None:
    """arguments 选择启动/doctor；无交互终端时都须非零退出，不进入 TUI。"""
    command = Path(sys.executable).parent / "weread"
    result = subprocess.run([str(command), *arguments], capture_output=True, text=True, timeout=30)
    assert result.returncode == 1
    assert "交互式终端" in result.stdout
    assert "Ghostty" in result.stdout
    assert "Traceback" not in result.stderr


def test_help_does_not_import_ui_or_native_libraries(tmp_path: Path) -> None:
    """tmp_path 提供进程级导入故障，帮助不能触发界面或排版导入。"""
    import os

    (tmp_path / "sitecustomize.py").write_text("""
import sys
class DenyNative:
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split('.')[0] in ('weasyprint', 'pypdfium2', 'textual_image') or fullname == 'weread_tui.ui.app':
            raise ImportError('help imported rendering')
sys.meta_path.insert(0, DenyNative())
""")
    result = subprocess.run(
        [str(Path(sys.executable).parent / "weread"), "--help"],
        env={**os.environ, "PYTHONPATH": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert "doctor" in result.stdout


def test_doctor_reports_native_import_failure_without_traceback(tmp_path: Path) -> None:
    """tmp_path 的进程导入钩子复现缺原生依赖，实际诊断入口须给修复办法。"""
    import os

    if sys.platform != "darwin":
        return
    (tmp_path / "sitecustomize.py").write_text("""
import sys
class DenyNative:
    def find_spec(self, fullname, path=None, target=None):
        if fullname == 'weasyprint':
            raise ImportError('synthetic native dependency failure')
sys.meta_path.insert(0, DenyNative())
""")
    result = subprocess.run(
        [str(Path(sys.executable).parent / "weread"), "doctor"],
        env={**os.environ, "PYTHONPATH": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 1
    assert "brew install pango" in result.stdout and "uv sync --dev" in result.stdout
    assert "synthetic" not in result.stdout + result.stderr
    assert "Traceback" not in result.stdout + result.stderr


def test_doctor_reports_missing_chinese_glyphs(tmp_path: Path) -> None:
    """tmp_path 提供空 Fontconfig，真实 Pango 字形检查不能把方框当作中文成功。"""
    import os

    if sys.platform != "darwin":
        pytest.skip("中文排版验收针对 macOS")
    configuration = tmp_path / "fonts.conf"
    configuration.write_text(
        f"<fontconfig><dir>{tmp_path / 'no-fonts'}</dir><cachedir>{tmp_path}</cachedir></fontconfig>"
    )
    result = subprocess.run(
        [str(Path(sys.executable).parent / "weread"), "doctor"],
        capture_output=True,
        text=True,
        timeout=30,
        env={**os.environ, "FONTCONFIG_FILE": str(configuration)},
    )
    assert result.returncode == 1
    assert "中文字符的字形" in result.stdout and "字体册" in result.stdout
    assert "Traceback" not in result.stdout + result.stderr


def test_successful_startup_is_silent(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """monkeypatch 提供已通过的环境；capsys 验证普通启动与 doctor 的输出差异。"""
    from weread_tui.cli import check_startup
    from weread_tui.terminal import startup

    report = startup.StartupReport(
        terminal=startup.TerminalProbe("kitty", 10, 20, "#000000", "#ffffff")
    )
    monkeypatch.setattr(startup, "check_environment", lambda: report)
    assert check_startup() == report.terminal
    assert capsys.readouterr().out == ""
    check_startup(verbose=True)
    assert "环境检查通过" in capsys.readouterr().out


@pytest.mark.parametrize("arguments", [["--help"], ["doctor", "--help"], ["logout", "--help"]])
def test_commands_expose_log_level_help(arguments: list[str]) -> None:
    """根命令及子命令帮助均展示 --log-level 选项。"""
    command = Path(sys.executable).parent / "weread"
    result = subprocess.run([str(command), *arguments], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert "--log-level" in result.stdout


@pytest.mark.parametrize(
    "arguments",
    [
        ["--log-level", "verbose"],
        ["doctor", "--log-level", "verbose"],
        ["--log-level", "verbose", "doctor"],
        ["logout", "--log-level", "verbose"],
    ],
)
def test_invalid_log_level_exits_cleanly_without_traceback(arguments: list[str]) -> None:
    """非法 --log-level 以中文提示非零退出，不打印 traceback。"""
    command = Path(sys.executable).parent / "weread"
    result = subprocess.run([str(command), *arguments], capture_output=True, text=True, timeout=10)
    assert result.returncode != 0
    combined = result.stdout + result.stderr
    assert "日志等级" in combined
    assert "Traceback" not in combined


@pytest.mark.parametrize(
    ("arguments", "expected_level"),
    [
        (["--log-level", "info", "doctor"], "info"),
        (["doctor", "--log-level", "debug"], "debug"),
        (["--log-level", "error", "doctor", "--log-level", "info"], "info"),
    ],
)
def test_doctor_supports_parent_and_subcommand_log_level(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    arguments: list[str],
    expected_level: str,
) -> None:
    """arguments 覆盖父级与子命令参数位置，验证生效等级并记录 startup.doctor。"""
    from typer.testing import CliRunner

    from weread_tui.cli import app
    from weread_tui.core import diagnostics
    from weread_tui.terminal import startup

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    report = startup.StartupReport(
        terminal=startup.TerminalProbe("kitty", 10, 20, "#000000", "#ffffff")
    )
    monkeypatch.setattr(startup, "check_environment", lambda: report)

    result = CliRunner().invoke(app, arguments)
    assert result.exit_code == 0, result.output
    assert diagnostics.current_level_name() == expected_level
    content = (tmp_path / ".local/state/weread-tui/weread.log").read_text()
    assert '"stage": "startup.doctor"' in content


def test_logout_logs_info_when_log_level_info(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """logout 支持 --log-level 并在 info 级别记录 account.logout。"""
    from typer.testing import CliRunner

    from weread_tui.account.credentials import CredentialStore
    from weread_tui.cli import app
    from weread_tui.core import diagnostics

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    store = CredentialStore()
    monkeypatch.setattr(CredentialStore, "system", classmethod(lambda cls: store))

    result = CliRunner().invoke(app, ["logout", "--log-level", "info"])
    assert result.exit_code == 0, result.output
    assert diagnostics.current_level_name() == "info"
    content = (tmp_path / ".local/state/weread-tui/weread.log").read_text()
    assert '"stage": "account.logout"' in content
