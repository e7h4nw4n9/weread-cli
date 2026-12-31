"""通过进程内命令运行器与最小子进程冒烟验证命令行用户可见行为。"""

import json
import os
import re
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path

import pytest
from typer.testing import CliRunner

from weread_cli.cli import app as cli_app

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_CLI_ENV = {"NO_COLOR": "1", "TERM": "dumb", "COLUMNS": "120"}


def _strip_ansi(text: str) -> str:
    """移除 text 中的 ANSI 终端转义序列，避免 CI 强制彩色输出拆断选项名。"""
    return _ANSI_ESCAPE_RE.sub("", text)


def _isolated_subprocess_env(
    tmp_path: Path, *, allow_color: bool = False, **extra: str
) -> dict[str, str]:
    """构造隔离主目录/XDG、固定列宽且默认禁用色彩的子进程环境变量，extra 可追加覆盖项。"""
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env = {
        **os.environ,
        "HOME": str(home),
        "XDG_DATA_HOME": str(home / ".local/share"),
        "XDG_STATE_HOME": str(home / ".local/state"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "TERM": "dumb",
        "COLUMNS": "120",
    }
    env.pop("GITHUB_ACTIONS", None)
    env.pop("FORCE_COLOR", None)
    if allow_color:
        env.pop("NO_COLOR", None)
    else:
        env["NO_COLOR"] = "1"
    env.update(extra)
    return env


def test_installed_command_shows_help_without_starting_ui() -> None:
    """帮助命令无需交互终端即可成功退出。"""
    result = CliRunner().invoke(cli_app, ["--help"], env=_CLI_ENV)

    assert result.exit_code == 0, result.output
    stdout = _strip_ansi(result.output)
    assert "微信读书" in stdout
    assert "--help" in stdout
    assert "--debug" in stdout
    assert "--version" in stdout


@pytest.mark.parametrize("flag", ["--version", "-V"])
def test_version_flag_outputs_package_version(flag: str) -> None:
    """flag 触发版本输出，须返回已安装版本号。"""
    result = CliRunner().invoke(cli_app, [flag], env=_CLI_ENV)

    assert result.exit_code == 0, result.output
    assert result.output.strip() == f"weread-cli {version('weread-cli')}"


@pytest.mark.parametrize("arguments", [[], ["doctor"]])
def test_doctor_fails_cleanly_without_interactive_terminal(
    monkeypatch: pytest.MonkeyPatch, arguments: list[str]
) -> None:
    """arguments 选择启动/doctor；无交互终端时都须非零退出，不进入 TUI。"""

    def fake_native_check(
        command: list[str], *args: object, **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        """隔离 macOS 原生排版子进程，仅验证非交互终端退出路径。"""
        return subprocess.CompletedProcess(command, 0, '{"ok": true}', "")

    monkeypatch.setattr(subprocess, "run", fake_native_check)
    result = CliRunner().invoke(cli_app, arguments, env=_CLI_ENV)

    assert result.exit_code == 1
    assert "交互式终端" in result.output
    assert "Ghostty" in result.output
    assert "Traceback" not in result.output


@pytest.mark.parametrize("flag", ["--version", "--help"])
def test_cli_lazy_imports_do_not_load_ui_or_native_libraries(tmp_path: Path, flag: str) -> None:
    """tmp_path 提供进程级导入守卫，版本与帮助命令不得触发界面或原生排版库导入。"""
    (tmp_path / "sitecustomize.py").write_text("""
import sys
class DenyNative:
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split('.')[0] in ('weasyprint', 'pypdfium2', 'textual_image') or fullname == 'weread_cli.ui.app':
            raise ImportError('cli imported rendering')
sys.meta_path.insert(0, DenyNative())
""")
    result = subprocess.run(
        [str(Path(sys.executable).parent / "weread"), flag],
        env=_isolated_subprocess_env(tmp_path, PYTHONPATH=str(tmp_path)),
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    stdout = _strip_ansi(result.stdout)
    if flag == "--version":
        assert stdout.strip() == f"weread-cli {version('weread-cli')}"
    else:
        assert "doctor" in stdout


@pytest.mark.macos_native
def test_doctor_reports_native_import_failure_without_traceback(tmp_path: Path) -> None:
    """tmp_path 的进程导入钩子复现缺原生依赖，实际诊断入口须给修复办法。"""
    if sys.platform != "darwin":
        pytest.skip("原生依赖缺失引导验收针对 macOS")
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
        env=_isolated_subprocess_env(tmp_path, PYTHONPATH=str(tmp_path)),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 1
    assert "brew install pango" in result.stdout and "uv sync --dev" in result.stdout
    assert "synthetic" not in result.stdout + result.stderr
    assert "Traceback" not in result.stdout + result.stderr


@pytest.mark.macos_native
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
    if sys.platform != "darwin":
        pytest.skip("原生依赖缺失引导验收针对 macOS")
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
        env=_isolated_subprocess_env(
            tmp_path,
            PYTHONPATH=str(tmp_path),
            WEREAD_CLI_INSTALL_SOURCE=install_source,
        ),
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


@pytest.mark.macos_native
def test_doctor_reports_missing_chinese_glyphs(tmp_path: Path) -> None:
    """tmp_path 提供空 Fontconfig，真实 Pango 字形检查不能把方框当作中文成功。"""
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
        env=_isolated_subprocess_env(tmp_path, FONTCONFIG_FILE=str(configuration)),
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
    monkeypatch.setattr(startup, "check_environment", lambda **_kwargs: report)
    assert check_startup() == report.terminal
    assert capsys.readouterr().out == ""
    check_startup(verbose=True)
    assert "环境检查通过" in capsys.readouterr().out


@pytest.mark.parametrize(
    "arguments", [["--help"], ["doctor", "--help"], ["logout", "--help"], ["upgrade", "--help"]]
)
def test_commands_expose_log_level_help(arguments: list[str]) -> None:
    """根命令及子命令帮助均展示 --log-level 选项。"""
    result = CliRunner().invoke(cli_app, arguments, env=_CLI_ENV)
    assert result.exit_code == 0, result.output
    assert "--log-level" in _strip_ansi(result.output)


def test_help_output_contains_options_under_github_actions_ansi(tmp_path: Path) -> None:
    """CI 强制彩色输出使 Rich 给选项加 ANSI 转义时，去转义后的帮助文本仍完整包含选项名。"""
    command = Path(sys.executable).parent / "weread"
    env = _isolated_subprocess_env(
        tmp_path, allow_color=True, GITHUB_ACTIONS="true", TERM="xterm-256color"
    )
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
    result = CliRunner().invoke(cli_app, arguments, env=_CLI_ENV)
    assert result.exit_code != 0
    assert "日志等级" in result.output
    assert "Traceback" not in result.output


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
    from weread_cli.core import diagnostics
    from weread_cli.terminal import startup

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    report = startup.StartupReport(
        terminal=startup.TerminalProbe("kitty", 10, 20, "#000000", "#ffffff")
    )
    monkeypatch.setattr(startup, "check_environment", lambda **_kwargs: report)

    result = CliRunner().invoke(cli_app, arguments, env=_CLI_ENV)
    assert result.exit_code == 0, result.output
    assert diagnostics.current_level_name() == expected_level
    content = (tmp_path / ".local/state/weread-cli/weread.log").read_text()
    assert '"stage": "startup.doctor"' in content


def test_logout_logs_info_when_log_level_info(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """logout 支持 --log-level 并在 info 级别记录 account.logout。"""
    from weread_cli.account.credentials import CredentialStore
    from weread_cli.core import diagnostics

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    store = CredentialStore()
    monkeypatch.setattr(CredentialStore, "system", classmethod(lambda cls: store))

    result = CliRunner().invoke(cli_app, ["logout", "--log-level", "info"], env=_CLI_ENV)
    assert result.exit_code == 0, result.output
    assert diagnostics.current_level_name() == "info"
    content = (tmp_path / ".local/state/weread-cli/weread.log").read_text()
    assert '"stage": "account.logout"' in content


@pytest.mark.parametrize(
    ("arguments", "config_level", "expected_level"),
    [
        (["doctor"], "info", "info"),
        (["--debug", "doctor"], "error", "debug"),
        (["--debug", "--log-level", "error", "doctor"], "info", "error"),
        (["doctor", "--log-level", "debug"], "error", "debug"),
    ],
)
def test_logging_level_precedence_with_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    arguments: list[str],
    config_level: str,
    expected_level: str,
) -> None:
    """日志等级严格遵循 CLI --log-level > CLI --debug > config.toml > warning。"""
    from weread_cli.core import diagnostics
    from weread_cli.terminal import startup

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    cfg = tmp_path / "config" / "weread-cli" / "config.toml"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(f'[logging]\nlevel = "{config_level}"\n', encoding="utf-8")

    report = startup.StartupReport(
        terminal=startup.TerminalProbe("kitty", 10, 20, "#000000", "#ffffff"),
        detected_protocol="kitty",
    )
    monkeypatch.setattr(startup, "check_environment", lambda **_kwargs: report)

    result = CliRunner().invoke(cli_app, arguments, env=_CLI_ENV)
    assert result.exit_code == 0, result.output
    assert diagnostics.current_level_name() == expected_level


def test_logout_respects_config_log_level(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """logout 子命令未传 --log-level 时应遵循 config.toml 中的 [logging].level。"""
    from weread_cli.account.credentials import CredentialStore
    from weread_cli.core import diagnostics

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    cfg = tmp_path / "config" / "weread-cli" / "config.toml"
    cfg.parent.mkdir(parents=True)
    cfg.write_text('[logging]\nlevel = "info"\n', encoding="utf-8")

    store = CredentialStore()
    monkeypatch.setattr(CredentialStore, "system", classmethod(lambda cls: store))

    result = CliRunner().invoke(cli_app, ["logout"], env=_CLI_ENV)
    assert result.exit_code == 0, result.output
    assert diagnostics.current_level_name() == "info"
    content = (tmp_path / ".local/state/weread-cli/weread.log").read_text()
    assert '"stage": "account.logout"' in content


def test_doctor_passes_protocol_and_font_and_shows_config_warnings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """doctor 透传配置协议与正文字体，打印配置告警并清晰展示配置强制协议与探测结果。"""
    from weread_cli.terminal import startup

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    cfg = tmp_path / "config" / "weread-cli" / "config.toml"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(
        '[rendering]\nprotocol = "sixel"\n[reader]\nfont_family = "PingFang SC"\nfont_scale = 99\n',
        encoding="utf-8",
    )

    received: list[dict[str, object]] = []

    def fake_check_environment(
        *, protocol: str = "auto", font_family: str = "'Songti SC', serif"
    ) -> startup.StartupReport:
        received.append({"protocol": protocol, "font_family": font_family})
        return startup.StartupReport(
            terminal=startup.TerminalProbe("sixel", 10, 20, "#000000", "#ffffff"),
            configured_protocol="sixel",
            detected_protocol="kitty",
        )

    monkeypatch.setattr(startup, "check_environment", fake_check_environment)

    result = CliRunner().invoke(cli_app, ["doctor"], env=_CLI_ENV)
    assert result.exit_code == 0, result.output
    assert received == [{"protocol": "sixel", "font_family": "PingFang SC"}]
    assert "reader.font_scale" in result.output
    assert "sixel" in result.output and "配置强制" in result.output and "kitty" in result.output
    assert "PingFang SC" in result.output


def test_default_launch_respects_config_log_level(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """默认 weread 入口未传 CLI 日志参数时应遵循 config.toml 的 [logging].level。"""
    from weread_cli import cli
    from weread_cli.core import diagnostics

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    cfg = tmp_path / "config" / "weread-cli" / "config.toml"
    cfg.parent.mkdir(parents=True)
    cfg.write_text('[logging]\nlevel = "info"\n', encoding="utf-8")

    observed_levels: list[str] = []

    def fake_run_reader(_debug: bool, _loaded_config: object) -> None:
        observed_levels.append(diagnostics.current_level_name())

    monkeypatch.setattr(cli, "_run_reader", fake_run_reader)

    result = CliRunner().invoke(cli_app, [], env=_CLI_ENV)
    assert result.exit_code == 0, result.output
    assert observed_levels == ["info"]
    content = (tmp_path / ".local/state/weread-cli/weread.log").read_text()
    start_records = [
        json.loads(line.split(" ", 3)[3])
        for line in content.splitlines()
        if '"stage": "app.start"' in line
    ]
    assert len(start_records) == 1
    assert start_records[0]["version"] == version("weread-cli")
    assert start_records[0]["config_loaded"] is True
    assert start_records[0]["protocol"] == "auto"
    assert "PingFang SC" in start_records[0]["font_family"]


def test_default_launch_logs_config_loaded_false_when_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """未配置 config.toml 且通过 --log-level info 启动时，app.start 应记录 config_loaded=False。"""
    from weread_cli import cli

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "missing-config"))
    monkeypatch.setattr(cli, "_run_reader", lambda _debug, _loaded: None)

    result = CliRunner().invoke(cli_app, ["--log-level", "info"], env=_CLI_ENV)
    assert result.exit_code == 0, result.output
    content = (tmp_path / ".local/state/weread-cli/weread.log").read_text()
    start_records = [
        json.loads(line.split(" ", 3)[3])
        for line in content.splitlines()
        if '"stage": "app.start"' in line
    ]
    assert len(start_records) == 1
    assert start_records[0]["config_loaded"] is False
    assert start_records[0]["version"] == version("weread-cli")


def _fake_release(version_str: str = "0.2.0") -> object:
    """构造测试用 ReleaseInfo 对象。"""
    from weread_cli.core.upgrade import ReleaseAsset, ReleaseInfo

    archive_name = f"weread-cli-{version_str}-macos-arm64.tar.gz"
    return ReleaseInfo(
        version=version_str,
        tag_name=f"v{version_str}",
        html_url=f"https://github.com/e7h4nw4n9/weread-cli/releases/tag/v{version_str}",
        archive=ReleaseAsset(
            name=archive_name,
            download_url=f"https://github.com/e7h4nw4n9/weread-cli/releases/download/v{version_str}/{archive_name}",
        ),
        checksum=ReleaseAsset(
            name=f"{archive_name}.sha256",
            download_url=f"https://github.com/e7h4nw4n9/weread-cli/releases/download/v{version_str}/{archive_name}.sha256",
        ),
    )


@pytest.mark.parametrize(
    ("source", "target_version", "expected_snippets"),
    [
        ("bundle", "0.2.0", ["0.1.0", "0.2.0", "weread upgrade"]),
        ("bundle", "0.1.0", ["0.1.0", "已是"]),
        ("homebrew", "0.2.0", ["0.1.0", "0.2.0", "brew upgrade weread-cli"]),
        ("source", "0.2.0", ["0.1.0", "0.2.0", "git pull && uv sync"]),
    ],
)
def test_upgrade_check_reports_status_and_guidance_for_all_sources(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    target_version: str,
    expected_snippets: list[str],
) -> None:
    """weread upgrade --check 在所有安装来源下均可只读查询并退出 0。"""
    from weread_cli.core import upgrade as upgrade_mod

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(upgrade_mod, "detect_install_source", lambda **_kwargs: source)
    monkeypatch.setattr(upgrade_mod, "installed_version", lambda: "0.1.0")
    monkeypatch.setattr(
        upgrade_mod, "fetch_release", lambda _target=None, **_kwargs: _fake_release(target_version)
    )

    result = CliRunner().invoke(
        cli_app, ["upgrade", "--check", "--log-level", "info"], env=_CLI_ENV
    )
    assert result.exit_code == 0, result.output
    for snippet in expected_snippets:
        assert snippet in result.output
    content = (tmp_path / ".local/state/weread-cli/weread.log").read_text()
    assert '"stage": "upgrade.check"' in content


@pytest.mark.parametrize(
    ("source", "expected_guidance"),
    [
        ("homebrew", "brew upgrade weread-cli"),
        ("source", "git pull && uv sync"),
    ],
)
def test_upgrade_refuses_non_bundle_sources(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    expected_guidance: str,
) -> None:
    """homebrew 与 source 来源执行 weread upgrade 必须被拦截提示并退出 1。"""
    from weread_cli.core import upgrade as upgrade_mod

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(upgrade_mod, "detect_install_source", lambda **_kwargs: source)

    def fail_if_called(_target: str | None = None, **_kwargs: object) -> object:
        raise AssertionError("非 bundle 来源在非 --check 模式下不应发起 GitHub API 请求")

    monkeypatch.setattr(upgrade_mod, "fetch_release", fail_if_called)

    result = CliRunner().invoke(cli_app, ["upgrade", "-y"], env=_CLI_ENV)
    assert result.exit_code == 1
    assert expected_guidance in result.output


def test_upgrade_rejects_downgrade_and_is_idempotent_on_same_version(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """bundle 来源下目标版本低于当前版本必须拒绝退出 1，同版本幂等退出 0。"""
    from weread_cli.core import upgrade as upgrade_mod

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(upgrade_mod, "detect_install_source", lambda **_kwargs: "bundle")
    monkeypatch.setattr(upgrade_mod, "installed_version", lambda: "0.2.0")
    monkeypatch.setattr(
        upgrade_mod,
        "fetch_release",
        lambda target=None, **_kwargs: _fake_release(target or "0.2.0"),
    )

    downgrade = CliRunner().invoke(cli_app, ["upgrade", "--version", "0.1.0", "-y"], env=_CLI_ENV)
    assert downgrade.exit_code == 1
    assert "降级" in downgrade.output

    same = CliRunner().invoke(cli_app, ["upgrade", "--version", "0.2.0", "-y"], env=_CLI_ENV)
    assert same.exit_code == 0, same.output
    assert "已是" in same.output


@pytest.mark.parametrize(
    ("args", "user_input", "should_install"),
    [
        (["upgrade", "-y", "--log-level", "info"], None, True),
        (["upgrade", "--log-level", "info"], "y\n", True),
        (["upgrade", "--log-level", "info"], "n\n", False),
    ],
)
def test_upgrade_bundle_flow_with_yes_and_interactive_confirmation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    args: list[str],
    user_input: str | None,
    should_install: bool,
) -> None:
    """bundle 来源支持 -y 跳过确认以及交互式确认（同意执行、取消安全退出 0）。"""
    from weread_cli.core import upgrade as upgrade_mod

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(upgrade_mod, "detect_install_source", lambda **_kwargs: "bundle")
    monkeypatch.setattr(upgrade_mod, "installed_version", lambda: "0.1.0")
    monkeypatch.setattr(
        upgrade_mod, "fetch_release", lambda _target=None, **_kwargs: _fake_release("0.2.0")
    )

    calls: list[str] = []

    def fake_download(release: object, dest_dir: Path, **_kwargs: object) -> Path:
        calls.append("download")
        archive = dest_dir / "weread-cli-0.2.0-macos-arm64.tar.gz"
        archive.write_bytes(b"ok")
        return archive

    def fake_install(archive_path: Path, version_str: str, **_kwargs: object) -> None:
        calls.append(f"install:{version_str}:{archive_path.exists()}")

    monkeypatch.setattr(upgrade_mod, "download_and_verify_bundle", fake_download)
    monkeypatch.setattr(upgrade_mod, "extract_and_install", fake_install)

    result = CliRunner().invoke(cli_app, args, input=user_input, env=_CLI_ENV)
    assert result.exit_code == 0, result.output
    if should_install:
        assert calls == ["download", "install:0.2.0:True"]
        assert "0.1.0 -> 0.2.0" in result.output
        content = (tmp_path / ".local/state/weread-cli/weread.log").read_text()
        assert '"stage": "upgrade.start"' in content
        assert '"stage": "upgrade.complete"' in content
    else:
        assert calls == []
        assert "取消" in result.output
