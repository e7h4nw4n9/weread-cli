"""命令行入口；帮助解析完成之前不加载界面或原生排版依赖。"""

import typer

from weread_cli.terminal.startup import TerminalProbe

app = typer.Typer(invoke_without_command=True, help="微信读书终端阅读器")


def check_startup(*, verbose: bool = False) -> TerminalProbe:
    """启动与 doctor 共用诊断；必要能力缺失时集中显示修复办法并退出。"""
    from weread_cli.core.diagnostics import failure, phase
    from weread_cli.terminal.startup import check_environment

    with phase("startup.environment"):
        report = check_environment()
    if report.issues:
        failure("startup.environment", RuntimeError())
        typer.echo("环境检查未通过：")
        for issue in report.issues:
            typer.echo(f"- {issue}")
        raise typer.Exit(1)
    terminal = report.terminal
    if verbose:
        typer.echo(
            f"环境检查通过：{terminal.protocol}，单元格 {terminal.cell_width}×{terminal.cell_height}px，"
            f"前景 {terminal.foreground}，背景 {terminal.background}；中文排版与栅格化正常。"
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


def _configure_logging(debug: bool, log_level: str | None) -> None:
    """按 debug 与 log_level 配置诊断日志，非法等级以中文提示非零退出。"""
    from weread_cli.core.diagnostics import configure

    _validate_log_level(log_level)
    configure(debug=debug, level=log_level)


def _subcommand_logging(context: typer.Context, log_level: str | None) -> None:
    """合并根命令 context 与子命令 log_level 并完成日志初始化，子命令参数优先。"""
    parent = context.obj if isinstance(context.obj, dict) else {}
    effective_level = log_level if log_level is not None else parent.get("log_level")
    _configure_logging(bool(parent.get("debug", False)), effective_level)


def _print_version(show_version: bool) -> None:
    """show_version 为真时打印已安装版本并退出，不加载界面或原生库。"""
    if not show_version:
        return
    from importlib.metadata import PackageNotFoundError, version

    try:
        installed_version = version("weread-cli")
    except PackageNotFoundError:
        installed_version = "0.0.0+unknown"
    typer.echo(f"weread-cli {installed_version}")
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

    _configure_logging(debug, log_level)
    info("app.start", debug=debug, log_level=current_level_name())

    try:
        _run_reader(debug)
    except typer.Exit:
        raise
    except Exception as error:
        failure("startup.application", error)
        typer.echo("阅读器启动失败，请运行 weread doctor 检查环境，或查看本地诊断日志。", err=True)
        raise typer.Exit(1) from None
    info("app.exit")


def _run_reader(debug: bool) -> None:
    """debug 控制首页诊断，启动失败统一交由命令入口处理。"""
    from weread_cli.core.diagnostics import phase

    terminal = check_startup()
    from weread_cli.terminal.startup import initialize_graphics

    with phase("startup.graphics"):
        initialize_graphics(terminal)
    from weread_cli.core.config import load_config
    from weread_cli.core.paths import progress_db_path
    from weread_cli.storage.progress import ProgressStore
    from weread_cli.ui.app import WereadApp

    loaded_config = load_config()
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

    _subcommand_logging(context, log_level)
    terminal = check_startup(verbose=True)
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


def main() -> None:
    """解析帮助或子命令，然后执行相应入口。"""
    app(prog_name="weread")
