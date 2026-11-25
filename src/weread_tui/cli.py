"""命令行入口；帮助解析完成之前不加载界面或原生排版依赖。"""

import typer

from weread_tui.terminal.startup import TerminalProbe

app = typer.Typer(invoke_without_command=True, help="微信读书终端阅读器")


def check_startup() -> TerminalProbe:
    """启动与 doctor 共用诊断；必要能力缺失时集中显示修复办法并退出。"""
    from weread_tui.terminal.startup import check_environment

    report = check_environment()
    if report.issues:
        typer.echo("环境检查未通过：")
        for issue in report.issues:
            typer.echo(f"- {issue}")
        raise typer.Exit(1)
    terminal = report.terminal
    typer.echo(f"环境检查通过：{terminal.protocol}，单元格 {terminal.cell_width}×{terminal.cell_height}px，"
               f"前景 {terminal.foreground}，背景 {terminal.background}；中文排版与栅格化正常。")
    return terminal


@app.callback()
def launch(context: typer.Context, debug: bool = typer.Option(False, "--debug", help="显示首页诊断信息")) -> None:
    """context 无子命令时先检测再启动，debug 开启首页诊断。"""
    if context.invoked_subcommand is not None:
        return
    terminal = check_startup()
    from weread_tui.terminal.startup import initialize_graphics

    initialize_graphics(terminal)
    from pathlib import Path
    from weread_tui.ui.app import WereadApp
    from weread_tui.storage.progress import ProgressStore

    progress = ProgressStore(Path.home() / ".local/share/weread-tui/progress.sqlite3")
    WereadApp(progress=progress, debug_mode=debug).run()


@app.command()
def doctor() -> None:
    """检查终端、中文字体与原生图形依赖，不打开阅读器。"""
    check_startup()


def main() -> None:
    """解析帮助或子命令，然后执行相应入口。"""
    app()
