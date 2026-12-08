"""通过已安装的命令入口验证用户可见行为。"""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _strip_ansi(text: str) -> str:
    """移除 text 中的 ANSI 终端转义序列，避免 CI 强制彩色输出拆断选项名。"""
    return _ANSI_ESCAPE_RE.sub("", text)


def test_installed_command_shows_help_without_starting_ui() -> None:
    """帮助命令无需交互终端即可成功退出。"""
    command = Path(sys.executable).parent / "weread"
    result = subprocess.run([str(command), "--help"], capture_output=True, text=True, timeout=10)

    assert result.returncode == 0, result.stderr
    stdout = _strip_ansi(result.stdout)
    assert "微信读书" in stdout
    assert "--help" in stdout
    assert "--debug" in stdout
    assert "--version" in stdout


@pytest.mark.parametrize("flag", ["--version", "-V"])
def test_version_flag_outputs_package_version_without_native_imports(
    tmp_path: Path, flag: str
) -> None:
    """flag 触发版本输出，须返回已安装版本号且不导入界面或原生排版库。"""
    import os
    from importlib.metadata import version

    (tmp_path / "sitecustomize.py").write_text("""
import sys
class DenyNative:
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split('.')[0] in ('weasyprint', 'pypdfium2', 'textual_image') or fullname == 'weread_cli.ui.app':
            raise ImportError('version imported rendering')
sys.meta_path.insert(0, DenyNative())
""")
    result = subprocess.run(
        [str(Path(sys.executable).parent / "weread"), flag],
        env={**os.environ, "PYTHONPATH": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == f"weread-cli {version('weread-cli')}"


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
        if fullname.split('.')[0] in ('weasyprint', 'pypdfium2', 'textual_image') or fullname == 'weread_cli.ui.app':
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
    assert "doctor" in _strip_ansi(result.stdout)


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


@pytest.mark.parametrize(
    ("install_source", "expected_snippet", "unexpected_snippet"),
    [
        ("bundle", "install.sh", "uv sync --dev"),
        ("homebrew", "brew reinstall weread-cli", "uv sync --dev"),
    ],
)
def test_doctor_tailors_native_failure_guidance_by_install_source(
    tmp_path: Path,
    install_source: str,
    expected_snippet: str,
    unexpected_snippet: str,
) -> None:
    """非源码安装入口的 doctor 故障提示应匹配其安装来源，不出现 uv 源码指引。"""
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
        env={
            **os.environ,
            "PYTHONPATH": str(tmp_path),
            "WEREAD_CLI_INSTALL_SOURCE": install_source,
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 1
    assert expected_snippet in result.stdout
    assert unexpected_snippet not in result.stdout
    assert "Traceback" not in result.stdout + result.stderr


def test_render_environment_includes_custom_homebrew_lib_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """render_environment 应优先合并自定义 Homebrew 库路径并去重。"""
    import os

    from weread_cli.rendering.graphics_render import render_environment

    custom_lib = tmp_path / "custom-lib"
    prefix_lib = tmp_path / "custom-prefix" / "lib"
    custom_lib.mkdir(parents=True)
    prefix_lib.mkdir(parents=True)
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setenv("WEREAD_CLI_HOMEBREW_LIB", f"{custom_lib}:{custom_lib}")
    monkeypatch.setenv("HOMEBREW_PREFIX", str(tmp_path / "custom-prefix"))
    monkeypatch.delenv("DYLD_FALLBACK_LIBRARY_PATH", raising=False)

    env = render_environment()
    entries = env["DYLD_FALLBACK_LIBRARY_PATH"].split(os.pathsep)
    assert entries[0] == str(custom_lib)
    assert str(prefix_lib) in entries
    assert entries.count(str(custom_lib)) == 1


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
    from weread_cli.cli import check_startup
    from weread_cli.terminal import startup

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
    assert "--log-level" in _strip_ansi(result.stdout)


def test_help_output_contains_options_under_github_actions_ansi() -> None:
    """CI 强制彩色输出使 Rich 给选项加 ANSI 转义时，去转义后的帮助文本仍完整包含选项名。"""
    command = Path(sys.executable).parent / "weread"
    env = {**os.environ, "GITHUB_ACTIONS": "true", "TERM": "xterm-256color"}
    result = subprocess.run(
        [str(command), "--help"], env=env, capture_output=True, text=True, timeout=10
    )
    assert result.returncode == 0, result.stderr
    stdout = _strip_ansi(result.stdout)
    assert "--help" in stdout
    assert "--log-level" in stdout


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

    from weread_cli.cli import app
    from weread_cli.core import diagnostics
    from weread_cli.terminal import startup

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    report = startup.StartupReport(
        terminal=startup.TerminalProbe("kitty", 10, 20, "#000000", "#ffffff")
    )
    monkeypatch.setattr(startup, "check_environment", lambda: report)

    result = CliRunner().invoke(app, arguments)
    assert result.exit_code == 0, result.output
    assert diagnostics.current_level_name() == expected_level
    content = (tmp_path / ".local/state/weread-cli/weread.log").read_text()
    assert '"stage": "startup.doctor"' in content


def test_logout_logs_info_when_log_level_info(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """logout 支持 --log-level 并在 info 级别记录 account.logout。"""
    from typer.testing import CliRunner

    from weread_cli.account.credentials import CredentialStore
    from weread_cli.cli import app
    from weread_cli.core import diagnostics

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    store = CredentialStore()
    monkeypatch.setattr(CredentialStore, "system", classmethod(lambda cls: store))

    result = CliRunner().invoke(app, ["logout", "--log-level", "info"])
    assert result.exit_code == 0, result.output
    assert diagnostics.current_level_name() == "info"
    content = (tmp_path / ".local/state/weread-cli/weread.log").read_text()
    assert '"stage": "account.logout"' in content
