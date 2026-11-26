# O10：扫码浏览器身份与清除登录

**状态：** in-progress（实现及完整回归通过，待真人扫码验收）

## 事实与决策

官网技能页公开脚本 DX1g1roM.js 的 getLoginUid 无额外设备参数，getLoginInfo 只有 uid/otp；la 包装器仅补请求ID，最终调用原生 fetch。公开缓存位于 .scratch/weread-login-identity-public/，003.js SHA256 为35925307872dd296007a52a2509bd9b9d47100c303b5b0612344699ef3738d8f。参考 weread.nvim 固定提交 efae383b7c91ff0753b3354b10f3cff271b75fa5 的固定完整UA事实，独立实现；不添加推测的 browser/os/platform 字段。

官网来源：https://cdn.weread.qq.com/web/wrweb-next/_nuxt/DX1g1roM.js
UA规范：https://www.chromium.org/updates/ua-reduction/ 、 https://webkit.org/blog/17333/webkit-features-in-safari-26-0/#update-to-ua-string

## 实现

保留TUI扫码，异步查询默认HTTPS浏览器及发布版本，支持Chrome和Safari。失败、无版本或不支持时提示并回退到本机Chrome主版本或Chrome158兼容身份。Chrome使用主版本.0.0.0，Safari使用发布版本和标准605.1.15标识，不启动浏览器或修改系统设置。

凭据增加可选user_agent；扫码实际UA随授权保存，后续网页、图片及重启续用一致，写入上下文使用实际客户端UA生成appId及签名。旧凭据无字段时保留原身份，不强制重登。

CLI logout和TUI Ctrl+p「退出登录」共用凭据清除能力，删除全部本地授权，保留进度、待同步队列及缓存；TUI结束旧任务、丢弃原书恢复目标后自动扫码，取消保留入口。CLI无图形检查，不清理其他运行实例。删除失败明确报错，不冒报成功。

## 验证

浏览器规范化、会话持久化、实际HTTP UA/appId一致、CLI幂等与删除失败、真实命令面板退出及取消等专项通过；最终完整回归280项通过（146.17秒），类型检查105文件通过，git diff --check通过。UI测试仅固定外部osascript边界，浏览器检测与身份传递保持真实；补齐退出时书架挂载任务的生命周期检查，避免查询已销毁部件。真实验收需新扫码后核对微信读书客户端新增设备的浏览器和系统名称；不声称修改既有设备记录。

## 提交状态

当前工作区仍包含上轮O09会话恢复改动，尚未提交；.git写权限此前被系统拒绝。真人验收后需整理独立提交，不将已有设备历史记录的名称当作新扫码验收结果。
