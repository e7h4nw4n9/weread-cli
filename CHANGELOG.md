# Changelog

## [0.2.0](https://github.com/e7h4nw4n9/weread-cli/compare/v0.1.0...v0.2.0) (2026-12-10)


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
