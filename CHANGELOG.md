# Changelog

## [0.4.0](https://github.com/e7h4nw4n9/weread-cli/compare/v0.3.0...v0.4.0) (2026-12-17)


### 新功能

* **cli:** add weread upgrade self-upgrade command ([50d74e8](https://github.com/e7h4nw4n9/weread-cli/commit/50d74e81cabd0f2cf81cf01a885ce8557b1d3ff3))
* **config,reader,storage:** 扩展本地整体配置、单书排版覆写持久化与阅读页 Shift+R 还原 ([a76d83d](https://github.com/e7h4nw4n9/weread-cli/commit/a76d83dfbe52fa9aef5e9507331ab0a617d8ffe7))
* **config,rendering,ui:** 支持自适应阅读行宽与宽屏自动双页/居中排版 ([0b55aef](https://github.com/e7h4nw4n9/weread-cli/commit/0b55aefbbc9106c900e574e172863dae07d9ce28))
* **library,ui,config:** 新增书架 R 一键续读、只读行号配置、目录同款高亮与可复用 Vim 计数跳转 ([1d9235b](https://github.com/e7h4nw4n9/weread-cli/commit/1d9235b73b0872be07deca013270c6938c50e918))
* **reading,terminal,ui:** 实现单页光标定位与流式选区复制基础闭环 ([5c5e15a](https://github.com/e7h4nw4n9/weread-cli/commit/5c5e15aeec78894fa46c7b809fa8bbdbaa164398))
* **reading,ui,docs:** 补齐双页对开跨页选区复制、生命周期收口、原生契约与领域文档 ([60c14d8](https://github.com/e7h4nw4n9/weread-cli/commit/60c14d87de15c0a61f908be4630d1c2200f3ca21))
* **reading,ui:** 实现左侧混合相对行号、Vim 大步长移动与行/段复制 ([2cb70d5](https://github.com/e7h4nw4n9/weread-cli/commit/2cb70d546c5467308d34f7832cfa19e5b5058ad6))
* **release:** 实现自动定版、中文更新说明与 macOS 离线归档打包 ([f1d275f](https://github.com/e7h4nw4n9/weread-cli/commit/f1d275fde8a9c27ef73d528ecd57ee9f40270bb2))
* **rendering,ui:** 原书批注颜色按终端背景色执行 OKLCH 保色相按需对比度自适应 ([cdac1b8](https://github.com/e7h4nw4n9/weread-cli/commit/cdac1b8563e5d6b50790076083c754794193a247))
* **ui,rendering:** 禁用阅读页鼠标上下滑动、注释选取角标对齐正文字号并保留原书批注彩色 ([a49a9b2](https://github.com/e7h4nw4n9/weread-cli/commit/a49a9b21bab87668a0c3e2851c2053da82af8587))
* **ui:** move reader mode status info to bottom bar ([7fa04d6](https://github.com/e7h4nw4n9/weread-cli/commit/7fa04d6444f7b05a3c80c2dd0dbb473c108b7180))
* **ui:** support Shift+Space for previous page in graphics reader ([bd1e454](https://github.com/e7h4nw4n9/weread-cli/commit/bd1e4545b8c87ee3137badb09f928b9e1b4e01c8))
* **ui:** 统一快捷键单一事实源、移除 b 键翻页并补齐 Vim y+motion 复制 ([fd025ff](https://github.com/e7h4nw4n9/weread-cli/commit/fd025ff97dded37e56bb9adba6cb25f9b68c1de3))


### 问题修复

* **ci:** preserve tag_name when patching draft release ([a60df5a](https://github.com/e7h4nw4n9/weread-cli/commit/a60df5a8a0a9e4882913cfca2998380003b3f68f))
* **ci:** 动态解析 Release PR 分支以自动同步 uv.lock ([920ce0e](https://github.com/e7h4nw4n9/weread-cli/commit/920ce0e5269a80a1a7443ed68a8df01eee4593a9))
* **terminal,ui:** TGP 单流串行化、共享覆层无闪烁生命周期与高速渲染优化 ([acf34d6](https://github.com/e7h4nw4n9/weread-cli/commit/acf34d64c2f66f28c5b385edf5bdefa78b05ab5b))
* **test:** 同步关闭期登录收尾用例与消息循环关闭边界 ([1d9c8f2](https://github.com/e7h4nw4n9/weread-cli/commit/1d9c8f263282e24935045b2b43ac775876f6ff59))
* **test:** 用可控手动防抖定时器替换 SearchBar 墙钟等待以消除 CI 竞态 ([e69d164](https://github.com/e7h4nw4n9/weread-cli/commit/e69d1645d6116ba4fc39764584d73544377efb32))
* **test:** 隔离光标选区测试剪贴板并移除误测的 y 前缀键 ([ecf49b4](https://github.com/e7h4nw4n9/weread-cli/commit/ecf49b41e3506bb873b75111319dcfd9d57b36ae))
* **ui,test:** 收口应用关闭期账号回调竞态并修正持续失效恢复等待条件 ([9544734](https://github.com/e7h4nw4n9/weread-cli/commit/9544734135c75efb35eafb68d8d683c4e536b38e))
* **ui:** 书架改为双击打开并补齐阅读页跨终端翻页快捷键 ([c2dadc3](https://github.com/e7h4nw4n9/weread-cli/commit/c2dadc3c6f1359b2a08d779c9bb8e53078ab1f58))
* **ui:** 会话恢复与强刷保留精确阅读锚点避免重排后退回行首 ([a03dc58](https://github.com/e7h4nw4n9/weread-cli/commit/a03dc58e56ed5a1ab8d6586dee63e6e81a6c2506))
* **ui:** 失焦后点击书籍列表仅获取焦点不打开书籍 ([ba2b72c](https://github.com/e7h4nw4n9/weread-cli/commit/ba2b72c428191a73d0be700cf2f61a440f073bcd))
* **ui:** 收口会话恢复与登出状态机竞态并放宽预取防抖测试窗口 ([7f19830](https://github.com/e7h4nw4n9/weread-cli/commit/7f198305eaf1428dd12a89e4aabffe74a6a069f7))
* **ui:** 禁用 NavigationList 悬停黑底背景并保留选中态高亮 ([d147d12](https://github.com/e7h4nw4n9/weread-cli/commit/d147d1216ef4929865ced104c9c53b4362a87796))


### 重构优化

* **reading,ui,test:** 提炼 ReadingSessionCoordinator 深模块、抽提共享界面测试脚手架并裁剪冗余界面测试 ([c5435af](https://github.com/e7h4nw4n9/weread-cli/commit/c5435afd4451262643049d5bbf9ec4d05db1d202))
* **reading,ui:** 提炼 AnnotationNavigator 深模块并收敛图形书页构造接口 ([1153e47](https://github.com/e7h4nw4n9/weread-cli/commit/1153e479f1c966c4073af819d0ec88b5e2f41edf))
* **rendering:** 建立 RenderWorker 接缝、内存分页适配器与原生共享子进程测试分层 ([e02bb12](https://github.com/e7h4nw4n9/weread-cli/commit/e02bb12758b799565a40bb51f1ca1efedfc9cd59))
* **sync,ui:** 收口时钟防抖与超时预算接缝、清除测试墙钟等待并同步 ADR ([736c857](https://github.com/e7h4nw4n9/weread-cli/commit/736c857d6f8e94d49a64b023e0eaba57a5813f7b))
* **test:** 收口平台与全局状态接缝、隔离宿主机并解锁跨平台单测 ([6148d45](https://github.com/e7h4nw4n9/weread-cli/commit/6148d45ce5aaf898f80671638d4dc820f06ad974))
* **ui:** simplify copy toast and right-align bottom mode status ([5c312c3](https://github.com/e7h4nw4n9/weread-cli/commit/5c312c3c96811ddbf92bdea80a1ec047193d08a6))


### 文档

* **agents:** update navigation pointers for phase boundaries and rendering pipeline ([92b9983](https://github.com/e7h4nw4n9/weread-cli/commit/92b9983f8d3d44d1d361b3e6910a4110a169d95b))
* **agents:** 明确代码修改须在 dev 分支进行并禁止直接在 main 修改 ([9d0e710](https://github.com/e7h4nw4n9/weread-cli/commit/9d0e710eb7890b3a7f6a4d5adc2ff51028f39111))
* 精简 README 文档并补充免责声明 ([bb3ab61](https://github.com/e7h4nw4n9/weread-cli/commit/bb3ab618ca5a9c2b9db04ef30e07b19b2a61270d))

## [0.3.0](https://github.com/e7h4nw4n9/weread-cli/compare/v0.2.0...v0.3.0) (2026-12-17)


### 新功能

* **cli:** add weread upgrade self-upgrade command ([50d74e8](https://github.com/e7h4nw4n9/weread-cli/commit/50d74e81cabd0f2cf81cf01a885ce8557b1d3ff3))
* **config,reader,storage:** 扩展本地整体配置、单书排版覆写持久化与阅读页 Shift+R 还原 ([a76d83d](https://github.com/e7h4nw4n9/weread-cli/commit/a76d83dfbe52fa9aef5e9507331ab0a617d8ffe7))
* **config,rendering,ui:** 支持自适应阅读行宽与宽屏自动双页/居中排版 ([0b55aef](https://github.com/e7h4nw4n9/weread-cli/commit/0b55aefbbc9106c900e574e172863dae07d9ce28))
* **library,ui,config:** 新增书架 R 一键续读、只读行号配置、目录同款高亮与可复用 Vim 计数跳转 ([1d9235b](https://github.com/e7h4nw4n9/weread-cli/commit/1d9235b73b0872be07deca013270c6938c50e918))
* **reading,terminal,ui:** 实现单页光标定位与流式选区复制基础闭环 ([5c5e15a](https://github.com/e7h4nw4n9/weread-cli/commit/5c5e15aeec78894fa46c7b809fa8bbdbaa164398))
* **reading,ui,docs:** 补齐双页对开跨页选区复制、生命周期收口、原生契约与领域文档 ([60c14d8](https://github.com/e7h4nw4n9/weread-cli/commit/60c14d87de15c0a61f908be4630d1c2200f3ca21))
* **reading,ui:** 实现左侧混合相对行号、Vim 大步长移动与行/段复制 ([2cb70d5](https://github.com/e7h4nw4n9/weread-cli/commit/2cb70d546c5467308d34f7832cfa19e5b5058ad6))
* **release:** 实现自动定版、中文更新说明与 macOS 离线归档打包 ([f1d275f](https://github.com/e7h4nw4n9/weread-cli/commit/f1d275fde8a9c27ef73d528ecd57ee9f40270bb2))
* **rendering,ui:** 原书批注颜色按终端背景色执行 OKLCH 保色相按需对比度自适应 ([cdac1b8](https://github.com/e7h4nw4n9/weread-cli/commit/cdac1b8563e5d6b50790076083c754794193a247))
* **ui,rendering:** 禁用阅读页鼠标上下滑动、注释选取角标对齐正文字号并保留原书批注彩色 ([a49a9b2](https://github.com/e7h4nw4n9/weread-cli/commit/a49a9b21bab87668a0c3e2851c2053da82af8587))
* **ui:** move reader mode status info to bottom bar ([7fa04d6](https://github.com/e7h4nw4n9/weread-cli/commit/7fa04d6444f7b05a3c80c2dd0dbb473c108b7180))
* **ui:** support Shift+Space for previous page in graphics reader ([bd1e454](https://github.com/e7h4nw4n9/weread-cli/commit/bd1e4545b8c87ee3137badb09f928b9e1b4e01c8))
* **ui:** 统一快捷键单一事实源、移除 b 键翻页并补齐 Vim y+motion 复制 ([fd025ff](https://github.com/e7h4nw4n9/weread-cli/commit/fd025ff97dded37e56bb9adba6cb25f9b68c1de3))


### 问题修复

* **ci:** preserve tag_name when patching draft release ([a60df5a](https://github.com/e7h4nw4n9/weread-cli/commit/a60df5a8a0a9e4882913cfca2998380003b3f68f))
* **ci:** 动态解析 Release PR 分支以自动同步 uv.lock ([920ce0e](https://github.com/e7h4nw4n9/weread-cli/commit/920ce0e5269a80a1a7443ed68a8df01eee4593a9))
* **terminal,ui:** TGP 单流串行化、共享覆层无闪烁生命周期与高速渲染优化 ([acf34d6](https://github.com/e7h4nw4n9/weread-cli/commit/acf34d64c2f66f28c5b385edf5bdefa78b05ab5b))
* **test:** 同步关闭期登录收尾用例与消息循环关闭边界 ([1d9c8f2](https://github.com/e7h4nw4n9/weread-cli/commit/1d9c8f263282e24935045b2b43ac775876f6ff59))
* **test:** 用可控手动防抖定时器替换 SearchBar 墙钟等待以消除 CI 竞态 ([e69d164](https://github.com/e7h4nw4n9/weread-cli/commit/e69d1645d6116ba4fc39764584d73544377efb32))
* **test:** 隔离光标选区测试剪贴板并移除误测的 y 前缀键 ([ecf49b4](https://github.com/e7h4nw4n9/weread-cli/commit/ecf49b41e3506bb873b75111319dcfd9d57b36ae))
* **ui,test:** 收口应用关闭期账号回调竞态并修正持续失效恢复等待条件 ([9544734](https://github.com/e7h4nw4n9/weread-cli/commit/9544734135c75efb35eafb68d8d683c4e536b38e))
* **ui:** 书架改为双击打开并补齐阅读页跨终端翻页快捷键 ([c2dadc3](https://github.com/e7h4nw4n9/weread-cli/commit/c2dadc3c6f1359b2a08d779c9bb8e53078ab1f58))
* **ui:** 会话恢复与强刷保留精确阅读锚点避免重排后退回行首 ([a03dc58](https://github.com/e7h4nw4n9/weread-cli/commit/a03dc58e56ed5a1ab8d6586dee63e6e81a6c2506))
* **ui:** 失焦后点击书籍列表仅获取焦点不打开书籍 ([ba2b72c](https://github.com/e7h4nw4n9/weread-cli/commit/ba2b72c428191a73d0be700cf2f61a440f073bcd))
* **ui:** 收口会话恢复与登出状态机竞态并放宽预取防抖测试窗口 ([7f19830](https://github.com/e7h4nw4n9/weread-cli/commit/7f198305eaf1428dd12a89e4aabffe74a6a069f7))
* **ui:** 禁用 NavigationList 悬停黑底背景并保留选中态高亮 ([d147d12](https://github.com/e7h4nw4n9/weread-cli/commit/d147d1216ef4929865ced104c9c53b4362a87796))


### 重构优化

* **reading,ui,test:** 提炼 ReadingSessionCoordinator 深模块、抽提共享界面测试脚手架并裁剪冗余界面测试 ([c5435af](https://github.com/e7h4nw4n9/weread-cli/commit/c5435afd4451262643049d5bbf9ec4d05db1d202))
* **reading,ui:** 提炼 AnnotationNavigator 深模块并收敛图形书页构造接口 ([1153e47](https://github.com/e7h4nw4n9/weread-cli/commit/1153e479f1c966c4073af819d0ec88b5e2f41edf))
* **rendering:** 建立 RenderWorker 接缝、内存分页适配器与原生共享子进程测试分层 ([e02bb12](https://github.com/e7h4nw4n9/weread-cli/commit/e02bb12758b799565a40bb51f1ca1efedfc9cd59))
* **sync,ui:** 收口时钟防抖与超时预算接缝、清除测试墙钟等待并同步 ADR ([736c857](https://github.com/e7h4nw4n9/weread-cli/commit/736c857d6f8e94d49a64b023e0eaba57a5813f7b))
* **test:** 收口平台与全局状态接缝、隔离宿主机并解锁跨平台单测 ([6148d45](https://github.com/e7h4nw4n9/weread-cli/commit/6148d45ce5aaf898f80671638d4dc820f06ad974))
* **ui:** simplify copy toast and right-align bottom mode status ([5c312c3](https://github.com/e7h4nw4n9/weread-cli/commit/5c312c3c96811ddbf92bdea80a1ec047193d08a6))


### 文档

* **agents:** update navigation pointers for phase boundaries and rendering pipeline ([92b9983](https://github.com/e7h4nw4n9/weread-cli/commit/92b9983f8d3d44d1d361b3e6910a4110a169d95b))
* **agents:** 明确代码修改须在 dev 分支进行并禁止直接在 main 修改 ([9d0e710](https://github.com/e7h4nw4n9/weread-cli/commit/9d0e710eb7890b3a7f6a4d5adc2ff51028f39111))
* 精简 README 文档并补充免责声明 ([bb3ab61](https://github.com/e7h4nw4n9/weread-cli/commit/bb3ab618ca5a9c2b9db04ef30e07b19b2a61270d))

## [0.2.0](https://github.com/e7h4nw4n9/weread-cli/compare/v0.1.0...v0.2.0) (2026-12-16)


### 新功能

* **cli:** add weread upgrade self-upgrade command ([50d74e8](https://github.com/e7h4nw4n9/weread-cli/commit/50d74e81cabd0f2cf81cf01a885ce8557b1d3ff3))
* **config,reader,storage:** 扩展本地整体配置、单书排版覆写持久化与阅读页 Shift+R 还原 ([a76d83d](https://github.com/e7h4nw4n9/weread-cli/commit/a76d83dfbe52fa9aef5e9507331ab0a617d8ffe7))
* **config,rendering,ui:** 支持自适应阅读行宽与宽屏自动双页/居中排版 ([0b55aef](https://github.com/e7h4nw4n9/weread-cli/commit/0b55aefbbc9106c900e574e172863dae07d9ce28))
* **library,ui,config:** 新增书架 R 一键续读、只读行号配置、目录同款高亮与可复用 Vim 计数跳转 ([1d9235b](https://github.com/e7h4nw4n9/weread-cli/commit/1d9235b73b0872be07deca013270c6938c50e918))
* **reading,terminal,ui:** 实现单页光标定位与流式选区复制基础闭环 ([5c5e15a](https://github.com/e7h4nw4n9/weread-cli/commit/5c5e15aeec78894fa46c7b809fa8bbdbaa164398))
* **reading,ui,docs:** 补齐双页对开跨页选区复制、生命周期收口、原生契约与领域文档 ([60c14d8](https://github.com/e7h4nw4n9/weread-cli/commit/60c14d87de15c0a61f908be4630d1c2200f3ca21))
* **reading,ui:** 实现左侧混合相对行号、Vim 大步长移动与行/段复制 ([2cb70d5](https://github.com/e7h4nw4n9/weread-cli/commit/2cb70d546c5467308d34f7832cfa19e5b5058ad6))
* **rendering,ui:** 原书批注颜色按终端背景色执行 OKLCH 保色相按需对比度自适应 ([cdac1b8](https://github.com/e7h4nw4n9/weread-cli/commit/cdac1b8563e5d6b50790076083c754794193a247))
* **ui,rendering:** 禁用阅读页鼠标上下滑动、注释选取角标对齐正文字号并保留原书批注彩色 ([a49a9b2](https://github.com/e7h4nw4n9/weread-cli/commit/a49a9b21bab87668a0c3e2851c2053da82af8587))
* **ui:** move reader mode status info to bottom bar ([7fa04d6](https://github.com/e7h4nw4n9/weread-cli/commit/7fa04d6444f7b05a3c80c2dd0dbb473c108b7180))
* **ui:** support Shift+Space for previous page in graphics reader ([bd1e454](https://github.com/e7h4nw4n9/weread-cli/commit/bd1e4545b8c87ee3137badb09f928b9e1b4e01c8))
* **ui:** 统一快捷键单一事实源、移除 b 键翻页并补齐 Vim y+motion 复制 ([fd025ff](https://github.com/e7h4nw4n9/weread-cli/commit/fd025ff97dded37e56bb9adba6cb25f9b68c1de3))


### 问题修复

* **ci:** preserve tag_name when patching draft release ([a60df5a](https://github.com/e7h4nw4n9/weread-cli/commit/a60df5a8a0a9e4882913cfca2998380003b3f68f))
* **ci:** 动态解析 Release PR 分支以自动同步 uv.lock ([920ce0e](https://github.com/e7h4nw4n9/weread-cli/commit/920ce0e5269a80a1a7443ed68a8df01eee4593a9))
* **terminal,ui:** TGP 单流串行化、共享覆层无闪烁生命周期与高速渲染优化 ([acf34d6](https://github.com/e7h4nw4n9/weread-cli/commit/acf34d64c2f66f28c5b385edf5bdefa78b05ab5b))
* **test:** 用可控手动防抖定时器替换 SearchBar 墙钟等待以消除 CI 竞态 ([e69d164](https://github.com/e7h4nw4n9/weread-cli/commit/e69d1645d6116ba4fc39764584d73544377efb32))
* **ui,test:** 收口应用关闭期账号回调竞态并修正持续失效恢复等待条件 ([9544734](https://github.com/e7h4nw4n9/weread-cli/commit/9544734135c75efb35eafb68d8d683c4e536b38e))
* **ui:** 书架改为双击打开并补齐阅读页跨终端翻页快捷键 ([c2dadc3](https://github.com/e7h4nw4n9/weread-cli/commit/c2dadc3c6f1359b2a08d779c9bb8e53078ab1f58))
* **ui:** 失焦后点击书籍列表仅获取焦点不打开书籍 ([ba2b72c](https://github.com/e7h4nw4n9/weread-cli/commit/ba2b72c428191a73d0be700cf2f61a440f073bcd))
* **ui:** 收口会话恢复与登出状态机竞态并放宽预取防抖测试窗口 ([7f19830](https://github.com/e7h4nw4n9/weread-cli/commit/7f198305eaf1428dd12a89e4aabffe74a6a069f7))
* **ui:** 禁用 NavigationList 悬停黑底背景并保留选中态高亮 ([d147d12](https://github.com/e7h4nw4n9/weread-cli/commit/d147d1216ef4929865ced104c9c53b4362a87796))


### 重构优化

* **ui:** simplify copy toast and right-align bottom mode status ([5c312c3](https://github.com/e7h4nw4n9/weread-cli/commit/5c312c3c96811ddbf92bdea80a1ec047193d08a6))


### 文档

* **agents:** update navigation pointers for phase boundaries and rendering pipeline ([92b9983](https://github.com/e7h4nw4n9/weread-cli/commit/92b9983f8d3d44d1d361b3e6910a4110a169d95b))
* 精简 README 文档并补充免责声明 ([bb3ab61](https://github.com/e7h4nw4n9/weread-cli/commit/bb3ab618ca5a9c2b9db04ef30e07b19b2a61270d))

## 0.1.0 (2026-12-10)


### 新功能

* **release:** 实现自动定版、中文更新说明与 macOS 离线归档打包 ([f1d275f](https://github.com/e7h4nw4n9/weread-cli/commit/f1d275fde8a9c27ef73d528ecd57ee9f40270bb2))


### 问题修复

* **ui:** 会话恢复与强刷保留精确阅读锚点避免重排后退回行首 ([a03dc58](https://github.com/e7h4nw4n9/weread-cli/commit/a03dc58e56ed5a1ab8d6586dee63e6e81a6c2506))


### 重构优化

* **reading,ui,test:** 提炼 ReadingSessionCoordinator 深模块、抽提共享界面测试脚手架并裁剪冗余界面测试 ([c5435af](https://github.com/e7h4nw4n9/weread-cli/commit/c5435afd4451262643049d5bbf9ec4d05db1d202))
* **reading,ui:** 提炼 AnnotationNavigator 深模块并收敛图形书页构造接口 ([1153e47](https://github.com/e7h4nw4n9/weread-cli/commit/1153e479f1c966c4073af819d0ec88b5e2f41edf))
* **rendering:** 建立 RenderWorker 接缝、内存分页适配器与原生共享子进程测试分层 ([e02bb12](https://github.com/e7h4nw4n9/weread-cli/commit/e02bb12758b799565a40bb51f1ca1efedfc9cd59))
* **sync,ui:** 收口时钟防抖与超时预算接缝、清除测试墙钟等待并同步 ADR ([736c857](https://github.com/e7h4nw4n9/weread-cli/commit/736c857d6f8e94d49a64b023e0eaba57a5813f7b))
* **test:** 收口平台与全局状态接缝、隔离宿主机并解锁跨平台单测 ([6148d45](https://github.com/e7h4nw4n9/weread-cli/commit/6148d45ce5aaf898f80671638d4dc820f06ad974))
