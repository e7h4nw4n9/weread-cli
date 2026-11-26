# 云端阅读位置只读协议调查

调研日期：2026-11-22。服务方文档固定于 Tencent/WeChatReading 提交 `61c337269bdaf078615bdd8919ed2592043c142e`，版本 1.0.6。本次仅查看公开资料，未读取真实账号、凭据或私人正文，未调用进度写入、阅读时长或真实账号进度接口。[官方提交](https://github.com/Tencent/WeChatReading/commit/61c337269bdaf078615bdd8919ed2592043c142e)

## 官方确认的请求与字段

微信读书官网的 Skill 页面给出的安装仓库是 `Tencent/WeChatReading`，因此下述依据是服务方文档，而非社区整理。[官网](https://weread.qq.com/r/weread-skills)

统一请求入口为 `POST https://i.weread.qq.com/api/agent/gateway`，使用 `Authorization: Bearer <API Key>`、`Content-Type: application/json`。业务参数与 `api_name`、`skill_version` 必须放在 JSON 顶层；不能包进 `params`。身份由绑定 API Key 的账号注入。[官方调用规范](https://github.com/Tencent/WeChatReading/blob/61c337269bdaf078615bdd8919ed2592043c142e/skills/SKILL.md)

本次目标的请求体为以下合成示例；它不是已执行的请求。官方将该能力定义为查询阅读进度，参数仅要求字符串 `bookId`。[官方书籍文档](https://github.com/Tencent/WeChatReading/blob/61c337269bdaf078615bdd8919ed2592043c142e/skills/book.md)

```json
{"api_name":"/book/getprogress","bookId":"synthetic-book","skill_version":"1.0.6"}
```

| 回包路径 | 官方语义 | 本次可采用的范围 |
| --- | --- | --- |
| `bookId` | 书籍标识 | 必须核对响应是否属于目标书籍 |
| `book.chapterUid` | 当前阅读章节 UID | 按 UID 查目录，不能当目录序号 |
| `book.chapterOffset` | 当前章节内偏移 | 官方未规定坐标单位、原点或 HTML 处理方式 |
| `book.updateTime` | 最后阅读时间 | 新旧比较应读取此字段 |
| `timestamp` | 服务端时间戳 | 不是该位置最后阅读时间，不能作为位置更新时间 |
| `book.progress` | 0 至 100 的整数百分比 | 无法替代准确的章内位置 |
| `book.recordReadingTime` | 累计阅读秒数 | 是时长，不能替代位置更新时间 |

上表的字段语义来自[官方书籍文档](https://github.com/Tencent/WeChatReading/blob/61c337269bdaf078615bdd8919ed2592043c142e/skills/book.md)；核对书籍、使用章节 UID 和区分时间用途是本项目根据该语义提出的正确性约束。文档没有为回包每个字段声明 JSON 类型，也没有承诺所有字段必定存在。

官方通用规范将 `updateTime` 等归为 Unix 时间戳，并用 `1748563200` 对应 `2025-05-30`；这个示例采用 Unix 秒，而非毫秒。因此将 `book.updateTime` 理解为 Unix 秒有官方通用说明的支持，但文档没有为 `/book/getprogress` 单列类型与单位 schema，本次也没有真实响应对拍。不能仅凭数值位数对异常响应自动猜单位。[官方时间戳规范](https://github.com/Tencent/WeChatReading/blob/61c337269bdaf078615bdd8919ed2592043c142e/skills/SKILL.md)

网关裁剪响应字段，`errcode` 非零表示业务失败；`upgrade_info` 是非阻塞提示，不应因它重复当前请求。官方另提供 `/_list` 查询接口及参数定义，但本次未访问账号或调用该接口。[官方响应与版本规范](https://github.com/Tencent/WeChatReading/blob/61c337269bdaf078615bdd8919ed2592043c142e/skills/SKILL.md)

## 坐标口径的第一方确证

社区客户端存在 Unicode 码点和 UTF-16 两种不同解释，不能据此直接选择。本次改为静态分析官网实际阅读页所加载的公共脚本；仅缓存公共 JavaScript，未执行脚本或翻译其实现。固定入口为 `app.d51b45eb.js`，阅读路由声明 common、utils、10、2、9 五个依赖。坐标生成模块 0x65a 位于 utils，而非入口或 common。[官网入口脚本](https://cdn.weread.qq.com/web/wrwebnjlogic/js/app.d51b45eb.js)、[公共工具脚本](https://cdn.weread.qq.com/web/wrwebnjlogic/js/utils.2f050835.js)

1. 阅读器将解码后的完整 XHTML 直接交给解析器，并用进度 `chapterOffset` 查找 `data-wr-co`。这是恢复坐标与生成坐标属于同一接口的证据。[阅读器脚本](https://cdn.weread.qq.com/web/wrwebnjlogic/js/9.625560b7.js)
2. 解析器虽然提取并拼接 body 块，但保留每块 `indexInFullHtml`，将过滤前的 `sourcePosition` 还原到完整 XHTML；不是去标签文本或裁剪后的 body 索引。原始字符位置由 JavaScript 字符串索引、slice 和 length 计算，因此单位是 UTF-16 代码单元。标签和实体的源拼写计入长度。[公共工具脚本，模块 0x65a，原文件字符区间约 62658–81400](https://cdn.weread.qq.com/web/wrwebnjlogic/js/utils.2f050835.js)
3. 文本片段在对应原始起点上累加片段内字符串位置，图片等标签保留标签来源坐标。TXT 则以原文逐行索引保留换行和行首被 trim 掉的源长度，仍是 UTF-16，不是规范化文本长度。[同一解析模块](https://cdn.weread.qq.com/web/wrwebnjlogic/js/utils.2f050835.js)
4. 解码模块调用 Base64.decode 后直接返回文本；所用解码库将 UTF-8 字节转换为 JavaScript 字符串，未删除文首 BOM；解析器也未先整体 trim 原文。因此不能额外减去头部、标签、实体或 BOM 长度。[解码模块 0x659](https://cdn.weread.qq.com/web/wrwebnjlogic/js/utils.2f050835.js)、[Base64 模块 0x568](https://cdn.weread.qq.com/web/wrwebnjlogic/js/10.e8f29f0a.js)

本项目据此独立采用标准库 UTF-16 前缀解码换算 Python 码点，再使用现有原文到本地锚点映射；不复制生成器、DOM 包装、混淆器或解码库源码。越界、代理对中间和明显不在正文中的位置明确失败，不用比例或附近句子猜测。

## 实际只读对拍与证据边界

用户在本人已登录环境执行探针，查询最近本地阅读书籍的 `/book/getprogress` 与该章节正文。报告仅保留字段名、类型、长度和匹配布尔值，没有正文、摘要、凭据或真实书籍标识。实际 `chapterUid`、`chapterOffset`、`updateTime` 均为整数，且阅读时间与顶层服务端时间不同；该响应没有摘要，不能依赖摘要进行恢复。

实际样本原文为 4939 个码点/UTF-16 单元、7887 个 UTF-8 字节，云端偏移 768。该位置之前没有补充平面字符，因此该样本只能排除 UTF-8 字节边界，不能单独区分码点和 UTF-16；最终单位依据是上面的第一方生成器。偏移 768 在源正文内，用户已通过真实界面确认云端阅读进度可恢复。

自造样本 `BOM + <p>甲😀&amp;锚</p>` 中，锚的 UTF-16 偏移为 12、原始码点位置为 11、规范化片段内偏移为 3；落在 emoji 代理对中间的 6 必须拒绝。TXT 的 `甲 + CRLF + 😀锚` 中，云端偏移 5 对应原文码点位置 4、规范化片段偏移 3。测试使用这些手算坐标，不从被测转换器生成预期值。

## 公共脚本指纹

以下仅固定本次静态分析的公共资产，不是服务方永久协议承诺。升级或实际位置不符时需重新验证。

- [app.d51b45eb.js](https://cdn.weread.qq.com/web/wrwebnjlogic/js/app.d51b45eb.js)：SHA-256 `54b3fb59f6b33dc2b425f94cde3d8a6e1a40d36e3243cdecc25a538d55a50fca`。
- [9.625560b7.js](https://cdn.weread.qq.com/web/wrwebnjlogic/js/9.625560b7.js)：SHA-256 `ba993fec345c6f2e498379b729ebcbb306fb54bfb398a8d396bc62c7ce954203`。
- [utils.2f050835.js](https://cdn.weread.qq.com/web/wrwebnjlogic/js/utils.2f050835.js)：SHA-256 `ea68c52a57cece6c6192406c8ac914696d599743b232f4cf4bb4585f74afa48c`。
- [10.e8f29f0a.js](https://cdn.weread.qq.com/web/wrwebnjlogic/js/10.e8f29f0a.js)：SHA-256 `cb5e462566984eed09814600997a0e70a4f464985d839ef787147ab29d5d6c2a`。
