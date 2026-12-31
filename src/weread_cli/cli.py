"""命令行入口；帮助解析完成之前不加载界面或原生排版依赖。"""

from typing import TYPE_CHECKING

import typer

from weread_cli.terminal.startup import TerminalProbe

if TYPE_CHECKING:
    from weread_cli.core.config import ConfigLoadResult, RenderProtocolMode
    from weread_cli.core.upgrade import InstallSource

app = typer.Typer(invoke_without_command=True, help="微信读书终端阅读器")


def check_startup(
    *,
    verbose: bool = False,
    protocol: "RenderProtocolMode" = "auto",
    font_family: str | None = None,
    config_warnings: tuple[str, ...] = (),
) -> TerminalProbe:
    """启动与 doctor 共用诊断；必要能力缺失时集中显示修复办法并退出。"""
    from weread_cli.core.config import DEFAULT_FONT_FAMILY
    from weread_cli.core.diagnostics import failure, phase
    from weread_cli.terminal.startup import check_environment

    effective_font = DEFAULT_FONT_FAMILY if font_family is None else font_family
    if verbose and config_warnings:
        for item in config_warnings:
            typer.echo(f"配置提示：{item}")
    with phase("startup.environment"):
        report = check_environment(protocol=protocol, font_family=effective_font)
    if report.issues:
        failure("startup.environment", RuntimeError())
        typer.echo("环境检查未通过：")
        for issue in report.issues:
            typer.echo(f"- {issue}")
        raise typer.Exit(1)
    terminal = report.terminal
    if verbose:
        if report.configured_protocol == "auto":
            protocol_summary = f"{terminal.protocol}（自动探测）"
        else:
            detected_label = report.detected_protocol or "未探测到"
            protocol_summary = f"{terminal.protocol}（配置强制，终端探测：{detected_label}）"
        typer.echo(
            f"环境检查通过：{protocol_summary}，单元格 {terminal.cell_width}×{terminal.cell_height}px，"
            f"前景 {terminal.foreground}，背景 {terminal.background}，字体 {effective_font}；中文排版与栅格化正常。"
        )
    return terminal


def _validate_log_level(log_level: str | None) -> None:
    """校验非空 log_level 合法性，非法等级以中文提示非零退出。"""
    if log_level is None:
        return
    from weread_cli.core.diagnostics import parse_log_level

    try:
        parse_log_level(log_level)
    except ValueError as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(2) from None


def _load_and_configure_logging(debug: bool, log_level: str | None) -> "ConfigLoadResult":
    """先校验 CLI 日志等级并加载本地整体配置，再按优先级初始化日志并补发配置诊断。"""
    from weread_cli.core.config import emit_config_diagnostics, load_config
    from weread_cli.core.diagnostics import configure

    _validate_log_level(log_level)
    loaded_config = load_config(emit_logs=False)
    # 日志等级优先级：CLI --log-level > CLI --debug > config.toml [logging].level > warning。
    effective_level: str | None
    if log_level is not None:
        effective_level = log_level
    elif debug:
        effective_level = "debug"
    else:
        effective_level = loaded_config.config.logging.level
    configure(debug=debug, level=effective_level)
    emit_config_diagnostics(loaded_config)
    return loaded_config


def _subcommand_logging(context: typer.Context, log_level: str | None) -> "ConfigLoadResult":
    """合并根命令 context 与子命令 log_level，加载配置并完成日志初始化。"""
    parent = context.obj if isinstance(context.obj, dict) else {}
    effective_level = log_level if log_level is not None else parent.get("log_level")
    return _load_and_configure_logging(bool(parent.get("debug", False)), effective_level)


def _installed_version() -> str:
    """返回当前环境已安装的 weread-cli 版本号，未查到包元数据时回退占位版本。"""
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("weread-cli")
    except PackageNotFoundError:
        return "0.0.0+unknown"


def _print_version(show_version: bool) -> None:
    """show_version 为真时打印已安装版本并退出，不加载界面或原生库。"""
    if not show_version:
        return
    typer.echo(f"weread-cli {_installed_version()}")
    raise typer.Exit(0)


@app.callback()
def launch(
    context: typer.Context,
    debug: bool = typer.Option(False, "--debug", help="显示首页诊断信息"),
    log_level: str | None = typer.Option(
        None, "--log-level", help="设置日志等级（error/warning/info/debug）"
    ),
    version: bool = typer.Option(
        False,
        "--version",
        "-V",
        callback=_print_version,
        is_eager=True,
        help="显示已安装版本并退出",
    ),
) -> None:
    """context 无子命令时先检测再启动，debug 开启首页诊断，log_level 显式控制日志等级。"""
    _ = version
    _validate_log_level(log_level)
    context.obj = {"debug": debug, "log_level": log_level}
    if context.invoked_subcommand is not None:
        return
    from weread_cli.core.diagnostics import current_level_name, failure, info

    loaded_config = _load_and_configure_logging(debug, log_level)
    info(
        "app.start",
        version=_installed_version(),
        debug=debug,
        log_level=current_level_name(),
        config_loaded=loaded_config.loaded_from_file,
        font_family=loaded_config.config.reader.font_family,
        protocol=loaded_config.config.rendering.protocol,
    )

    try:
        _run_reader(debug, loaded_config)
    except typer.Exit:
        raise
    except Exception as error:
        failure("startup.application", error)
        typer.echo("阅读器启动失败，请运行 weread doctor 检查环境，或查看本地诊断日志。", err=True)
        raise typer.Exit(1) from None
    info("app.exit")


def _run_reader(debug: bool, loaded_config: "ConfigLoadResult") -> None:
    """debug 控制首页诊断，使用启动期已加载的本地整体配置运行阅读器。"""
    from weread_cli.core.diagnostics import phase

    terminal = check_startup(
        protocol=loaded_config.config.rendering.protocol,
        font_family=loaded_config.config.reader.font_family,
    )
    from weread_cli.terminal.startup import initialize_graphics

    with phase("startup.graphics"):
        initialize_graphics(terminal)
    from weread_cli.core.paths import progress_db_path
    from weread_cli.storage.progress import ProgressStore
    from weread_cli.ui.app import WereadApp

    progress = ProgressStore(progress_db_path())
    application = WereadApp(
        progress=progress,
        debug_mode=debug,
        config=loaded_config.config,
        config_warnings=loaded_config.warnings,
    )
    application.run()


@app.command()
def doctor(
    context: typer.Context,
    log_level: str | None = typer.Option(
        None, "--log-level", help="设置日志等级（error/warning/info/debug）"
    ),
) -> None:
    """检查终端、中文字体与原生图形依赖，不打开阅读器；context 继承父级选项，log_level 覆盖日志等级。"""
    from weread_cli.core.diagnostics import info

    loaded_config = _subcommand_logging(context, log_level)
    terminal = check_startup(
        verbose=True,
        protocol=loaded_config.config.rendering.protocol,
        font_family=loaded_config.config.reader.font_family,
        config_warnings=loaded_config.warnings,
    )
    info("startup.doctor", protocol=terminal.protocol)


@app.command()
def logout(
    context: typer.Context,
    log_level: str | None = typer.Option(
        None, "--log-level", help="设置日志等级（error/warning/info/debug）"
    ),
) -> None:
    """清除本应用全部本地登录凭据，保留阅读记录和缓存；context 继承父级选项，log_level 覆盖日志等级。"""
    from keyring.errors import KeyringError

    from weread_cli.account.credentials import CredentialStore
    from weread_cli.core.diagnostics import failure, info

    _subcommand_logging(context, log_level)
    try:
        CredentialStore.system().clear()
    except KeyringError as error:
        failure("logout.credentials", error)
        typer.echo("清除登录失败，请检查钥匙串访问权限。", err=True)
        raise typer.Exit(1) from None
    info("account.logout", source="cli")
    typer.echo("已清除登录，下次启动请重新扫码。")


def _upgrade_guidance(source: "InstallSource") -> str:
    """按安装来源 source 返回对应的升级命令提示。"""
    if source == "homebrew":
        return "当前通过 Homebrew 安装，请运行：brew upgrade weread-cli"
    if source == "source":
        return "当前为源码运行模式，请运行：git pull && uv sync"
    return "运行 weread upgrade 即可执行升级。"


@app.command()
def upgrade(
    context: typer.Context,
    check: bool = typer.Option(False, "--check", help="仅检查版本更新，不下载或安装"),
    target_version: str | None = typer.Option(
        None, "--version", help="指定目标已发布版本号（仅支持高于当前版本）"
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="跳过确认提示直接执行升级"),
    log_level: str | None = typer.Option(
        None, "--log-level", help="设置日志等级（error/warning/info/debug）"
    ),
) -> None:
    """检查或升级到 GitHub Releases 已发布的更高正式版本（仅离线安装包支持原地自升级）。"""
    import tempfile
    from pathlib import Path

    from weread_cli.core import upgrade as upgrade_mod
    from weread_cli.core.diagnostics import failure, info

    _subcommand_logging(context, log_level)

    source = upgrade_mod.detect_install_source()
    if not check and source != "bundle":
        typer.echo(_upgrade_guidance(source), err=True)
        raise typer.Exit(1)

    try:
        current = upgrade_mod.installed_version()
        current_tuple = upgrade_mod.parse_semver(current)
        release = upgrade_mod.fetch_release(target_version)
        target_tuple = upgrade_mod.parse_semver(release.version)
    except upgrade_mod.UpgradeError as error:
        failure("upgrade", error)
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from None

    info(
        "upgrade.check",
        source=source,
        current_version=current,
        target_version=release.version,
        check_only=check,
    )

    if check:
        label = "目标正式版" if target_version is not None else "最新正式版"
        typer.echo(f"当前版本：{current}")
        typer.echo(f"{label}：{release.version}（{release.tag_name}）")
        if target_tuple == current_tuple:
            typer.echo(f"当前已是版本 {current}，无需升级。")
        elif target_tuple < current_tuple:
            typer.echo(f"目标版本 {release.version} 低于当前版本 {current}（不支持降级）。")
        else:
            typer.echo(f"发现可用更新：{current} -> {release.version}")
        if target_tuple > current_tuple or source != "bundle":
            typer.echo(_upgrade_guidance(source))
        return

    if target_tuple == current_tuple:
        typer.echo(f"当前已是版本 {current}，无需升级。")
        return

    if target_tuple < current_tuple:
        typer.echo(
            f"不支持降级：当前版本 {current} 高于目标版本 {release.version}。",
            err=True,
        )
        raise typer.Exit(1)

    if not yes:
        typer.echo(f"即将升级 weread-cli：{current} -> {release.version}")
        if not typer.confirm("确认执行升级？", default=False):
            typer.echo("已取消升级。")
            return

    info("upgrade.start", current_version=current, target_version=release.version)
    try:
        with tempfile.TemporaryDirectory(prefix="weread-upgrade-") as tmp_dir:
            archive_path = upgrade_mod.download_and_verify_bundle(release, Path(tmp_dir))
            upgrade_mod.extract_and_install(archive_path, release.version)
    except upgrade_mod.UpgradeError as error:
        failure("upgrade", error)
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from None

    info("upgrade.complete", previous_version=current, target_version=release.version)
    typer.echo(f"升级完成：weread-cli {current} -> {release.version}")


def main() -> None:
    """解析帮助或子命令，然后执行相应入口。"""
    app(prog_name="weread")
