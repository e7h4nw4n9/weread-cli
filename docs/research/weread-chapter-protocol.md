# 网页章节协议观察记录

调研日期：2026-11-22。只读查看公开仓库，未访问真实账号、Keychain 或线上章节，未运行或移植上游实现。

## 证据范围与停止条件

固定参考提交为 [efae383b7c91ff0753b3354b10f3cff271b75fa5](https://github.com/picong/weread.nvim/commit/efae383b7c91ff0753b3354b10f3cff271b75fa5)。以下是该客户端自身行为的一手证据，不是微信读书服务方承诺。该项目及所参考模块采用 AGPL；本笔记不包含上游源码、翻译代码或逐行移植。

上游 README 明确限定为本人账号有权阅读的内容，并说明正文由网页前端解码；正文模块仍依赖网页会话与页面状态，没有在本次查看范围发现 DRM 许可破解、密钥提取或伪造购买状态。不能仅凭签名或混淆认定 DRM，也不能据此保证不存在 DRM。下述是正常已返回响应的互操作格式，不提供绕过拒绝的办法；遇到付费、会员、验证码、风控、设备或地区限制时报告拒绝。来源：[README](https://github.com/picong/weread.nvim/blob/efae383b7c91ff0753b3354b10f3cff271b75fa5/README.md)。

## 已确认的最小链路

已知书籍原始标识和章节 UID 后，上游按以下流程获取正文。只有获取附图时才需要资源包；纯文本链路不需要 CSS 和图片。[来源：content.lua](https://github.com/picong/weread.nvim/blob/efae383b7c91ff0753b3354b10f3cff271b75fa5/lua/weread/content.lua)

1. `GET https://weread.qq.com/web/reader/{编码书籍标识}k{编码章节UID}`，带正常网页会话，取得该章节的页面状态。省略章节时，路径止于编码书籍标识。
2. 从页面内嵌的 `window.__INITIAL_STATE__` JSON 读取 `reader.psvts`；缺失时不能继续正文请求。
3. `POST /web/book/chapter/e_0`。若返回普通分片，接着取得 `e_1` 和 `e_3`，三者按 `e_0, e_1, e_3` 顺序组成 EPUB 正文。若 `e_0` 返回包含 `bookId`、`chapterUid` 或 `title` 的 JSON 元数据，上游转为 TXT 路径，取得 `t_0, t_1`。
4. 必须区分 HTTP、JSON 错误、完整性错误与文本错误，成功后才允许输出或缓存。

`e_1/e_3` 可以并行，但响应到达顺序不决定拼接顺序。TXT 的短章节可能没有第二份内容，上游接受 `t_1` 的空 JSON 对象。该现象不能推广成任意 JSON 都是空正文。[来源：content.lua](https://github.com/picong/weread.nvim/blob/efae383b7c91ff0753b3354b10f3cff271b75fa5/lua/weread/content.lua)

## 页面状态与标识

网页路径使用独立的标识表示，而不是直接使用原始 bookId/chapterUid。其表示涉及 MD5、数字或字节的十六进制表示、长度及校验后缀；原始标识应完整保留为字符串，不能把网页标识反向当成目录中的原始 ID。请求体中的 `b`、`c` 使用相同编码表示。[来源：protocol.lua](https://github.com/picong/weread.nvim/blob/efae383b7c91ff0753b3354b10f3cff271b75fa5/lua/weread/protocol.lua)

内嵌 JSON 的 `reader` 包含 `psvts`、`pclts`、`token`、`bookInfo`、`currentChapter`、`progress`。书籍信息位于 `bookInfo.bookId/title/author`，当前章节 UID 位于 `currentChapter.chapterUid`；进度也可能位于 `progress.book`。上游说明 `psvts` 随章节重新发放，应从当前章节页面提取，不能复用另一章节状态。`pclts` 与 `token` 出现在状态中，但该上游的章节正文请求不使用它们。[来源：reader_state.lua](https://github.com/picong/weread.nvim/blob/efae383b7c91ff0753b3354b10f3cff271b75fa5/lua/weread/reader_state.lua)、[protocol.lua](https://github.com/picong/weread.nvim/blob/efae383b7c91ff0753b3354b10f3cff271b75fa5/lua/weread/protocol.lua)

独立实现应解析数据而非执行页面 JavaScript，并核对实际页面状态中的书籍和章节，避免请求某章却显示页面回退到的另一章。这是根据状态字段提出的正确性要求，尚未实测网页回退行为。

## 请求字段和附属资源

分片采用 JSON POST，Referer 为对应章节阅读器 URL。上游请求字段如下；这只是字段语义记录，不构成完整签名实现。[来源：content.lua](https://github.com/picong/weread.nvim/blob/efae383b7c91ff0753b3354b10f3cff271b75fa5/lua/weread/content.lua)、[protocol.lua](https://github.com/picong/weread.nvim/blob/efae383b7c91ff0753b3354b10f3cff271b75fa5/lua/weread/protocol.lua)

| 字段 | 观察到的值或用途 |
| --- | --- |
| b / c | 编码书籍标识、编码章节 UID |
| ps | 当前页面的 psvts，原样传递，正常预期为 JSON 字符串 |
| ct | 秒级 Unix 时间整数 t 的十进制字符串；若 e(t) 与 psvts 相等则先令 t=t+1 |
| pc | e(t)，其中 e 就是本文定义的标识编码，t 为与 ct 相同的最终整数 |
| r | 先取整数 u∈[0,9999]，再取 u² 的十进制字符串；可能值为完全平方数，范围 0 至 99980001，不补零 |
| sc | 默认 1；e_3 和 t_1 使用 0 |
| prevChapter | JSON 布尔值 false |
| st | 正文 0；CSS 1 |
| s | 根据其余字段计算的签名 |

这里的 ps/pc 是不同字段：pc 不是 psvts 的重新编码，也不是 pclts。上游直接将当前秒数作为 e 的输入，将同一个最终秒数转换成 ct；只有二者编码值恰好相同的碰撞分支才加一秒。r 的数学值为上述范围内的整数平方；上游通过 Lua 数值转字符串，其跨运行时的整数字符串细节未经线上对拍，不应把小数点或科学计数表示视为服务端保证。[来源：protocol.lua](https://github.com/picong/weread.nvim/blob/efae383b7c91ff0753b3354b10f3cff271b75fa5/lua/weread/protocol.lua)

psvts 的类型证据需要区分：页面字符串回退提取只匹配带双引号的 JSON 字符串，且协议层将它与 e(t) 的字符串结果比较，因此正常预期是字符串；完整 JSON 提取分支却不做类型检查，会原样保留 JSON 数值等异常类型。本次没有真实页面样本，不能宣称已验证所有在线响应的实际类型。实现时应验证非空字符串；异常时报告页面状态格式错误，不能擅自把数值、对象转换成字符串后继续。[来源：reader_state.lua](https://github.com/picong/weread.nvim/blob/efae383b7c91ff0753b3354b10f3cff271b75fa5/lua/weread/reader_state.lua)、[protocol.lua](https://github.com/picong/weread.nvim/blob/efae383b7c91ff0753b3354b10f3cff271b75fa5/lua/weread/protocol.lua)

目录和资源元数据来自 `POST /web/book/chapterInfos`，请求含 `bookIds` 字符串数组以及 `synckeys: [0]`。响应可以直接是记录数组，也可以位于 `data`；记录包含 `bookId`、`format`、`synckey` 与章节集合，上游兼容 `updated/chapterInfos/chapters`。章节的 `tar` 字段是资源包下载地址，上游直接 GET，Referer 使用阅读器地址。EPUB CSS 单独从 `e_2` 请求，`st=1`，不与正文三片合并。图片内容来自 tar 包，按文件内容识别媒体类型。[来源：content.lua](https://github.com/picong/weread.nvim/blob/efae383b7c91ff0753b3354b10f3cff271b75fa5/lua/weread/content.lua)

## 分片线格式与一致性

每个非 JSON 分片由 32 个字符的 MD5 十六进制前缀加后续载荷组成。上游对后续载荷计算 MD5，转为大写与前缀比较。EPUB 各片分别校验，然后先合并载荷再进行整体逆变换；不能先分别解码再连接。CSS 使用单片路径。MD5 仅能验证相应载荷的一致性，不能证明来源、授权或多片属于同一章节版本。[来源：content.lua](https://github.com/picong/weread.nvim/blob/efae383b7c91ff0753b3354b10f3cff271b75fa5/lua/weread/content.lua)

TXT 与 EPUB 使用同一套分片校验及整体逆变换，区别仅在分片来源、数量及输出解释：TXT 将 t_0 的载荷接在前、t_1 的载荷接在后，对各片分别核对 MD5，随后连接、只去掉整个连接结果的第一个字符、整体逆交换和 Base64 解码。不能对两片各去一个首字符或各自解码。t_1 为合法空 JSON 对象时不增加载荷、也不作该片 MD5 校验；这不等于缺失或网络失败。TXT 输出为纯文本，EPUB 输出为 XHTML；TXT 不使用 EPUB 的三片长度差检查和 XML 控制字符检查，只检查 UTF-8。e_0 的 TXT 元数据不加入正文。上游将纯文本按换行分段仅属于呈现层行为，不是线上响应格式。[来源：content.lua](https://github.com/picong/weread.nvim/blob/efae383b7c91ff0753b3354b10f3cff271b75fa5/lua/weread/content.lua)

上游另检查 EPUB 三片扣除前缀后的长度最大差不超过 2，并检查结果为合法 UTF-8；EPUB 还拒绝 XML 禁止的 C0 控制字符。上游将混入另一版本或缺片作为乱码的一种原因，失败时整组重新获取。这是客户端经验检查，不能作为服务端版本原子性保证；未发现章节分片响应中可直接核对的版本号。目录 synckey 是否能约束分片版本，也没有证据。[来源：content.lua](https://github.com/picong/weread.nvim/blob/efae383b7c91ff0753b3354b10f3cff271b75fa5/lua/weread/content.lua)

## 拒绝与错误信号

上游将 `errCode/errcode=-2012` 解释为登录过期、`-2010` 解释为未登录或凭据无效，存在 `errMsg/errmsg` 时显示服务端消息。正文端点即使 HTTP 200，也可能返回 JSON 错误；不能直接送进分片解码。缺少 psvts 只能说明状态不可用，不能精确判定为过期，因为页面结构变化也可能造成同样结果。[来源：auth.lua](https://github.com/picong/weread.nvim/blob/efae383b7c91ff0753b3354b10f3cff271b75fa5/lua/weread/auth.lua)、[content.lua](https://github.com/picong/weread.nvim/blob/efae383b7c91ff0753b3354b10f3cff271b75fa5/lua/weread/content.lua)

本次三个核心模块未提供可靠的“未购买”“会员到期”“DRM”专用错误码映射。不能把所有失败合并成重新登录，更不能在未知错误时尝试改变参数绕过拒绝。

## 自造验证向量

以下只验证状态解析与完整性边界，不涉及真实书籍、授权或正文逆变换，也未参考上游测试。

| 输入 | 预期 |
| --- | --- |
| HTML 内嵌 JSON 为 `{"reader":{"bookInfo":{"bookId":"synthetic-book"},"currentChapter":{"chapterUid":7},"psvts":"synthetic-state"}}` | 提取上述三个字段，不执行脚本 |
| 相同 HTML 去掉 psvts | 状态不可用于正文请求；不猜测或伪造 ps |
| 分片 `900150983CD24FB0D6963F7D28E17F72abc` | MD5 层接受，载荷为 abc；不代表后续编码层接受 |
| 相同前缀、载荷改为 abd | MD5 层拒绝 |
| 三片载荷长度 10、11、12 | 只通过上游长度启发检查；不代表版本一致 |
| HTTP 200、响应 `{"errCode":-2010,"errMsg":"synthetic denial"}` | 错误而非正文 |
| EPUB 解码结果包含字节 00 | 拒绝 XML 非法控制字符 |

MD5 向量可用标准库对 ASCII 字节 abc 计算复核。标识和重排的额外自造向量见下节。真实服务的授权保证未经实测。

## 编码和签名的数学事实

以下只描述线上格式，不提供上游代码；索引均从 0 起，MD5 使用输入字符串字节的小写十六进制表示。来源：[protocol.lua](https://github.com/picong/weread.nvim/blob/efae383b7c91ff0753b3354b10f3cff271b75fa5/lua/weread/protocol.lua)。

标识表示：设原始字符串为 x，h=MD5(x)。全数字 x 按从左至右每 9 位分组，各组转为无前导零的小写十六进制，类型标记为 3；非数字 x 则逐字节转为无补零的十六进制并连接，类型标记为 4。初始串为 h 前 3 字符、类型标记、字符 2、h 后 2 字符的连接。其后对每组追加该组字符长度的至少两位十六进制表示和该组本身，组间用 g 分隔。若总长度少于 20，追加 h 的前若干字符补足 20。最后追加当前串 MD5 的前 3 字符。

签名先排除字段 s，按字段名排序，把每个值转为字符串并按 URI 百分号规则编码，组成以 & 连接的 key=value。布尔值为小写 false/true，空值字符串为 null，字节百分号编码采用大写十六进制；非保留字符为 ASCII 字母、数字及 -_.~。设该串字节 q 的长度为 L，两个累积数 A、B 都初始化为十六进制 15051505。从索引 i=L-1 开始每轮减 2，直至 i<1；A 与 q[i] 左移 ((L-i) mod 30) 异或，B 与 q[i-1] 左移 (i mod 30) 异或，每次只保留低 31 位。结果为 A+B 的小写十六进制。奇数字节长度时最左边的第 0 字节不参与该循环。这是公开字段的校验式签名，算法本身不接受账号密钥；能否通过服务端会话与内容权限检查仍由服务端决定。

正文重排：每片先独立核对 MD5，再顺序连接载荷，去掉整个连接结果的第一个字符。设余串 E 长度 N。N<4 时无交换；4≤N<11 时位置序列为 [0,2]。N≥11 时取 n=min(4, floor((N+9)/10))，倒序读取 E 的最后 n 个字节；把各字节的二进制数字串作为四进制数读取，将所得十进制字符串依次连接为 T。设 m=N-n-2，d 为 m 的十进制位数。从 T 的第 0 位开始按 d 步长移动，每次取 d 位和右移一位的相邻窗口（后者允许在结尾截短），各自转十进制再对 m 取余，形成至多 10 个位置；只有首窗口后仍有至少一个字符时才进行该轮。按位置序列的成对顺序逆序处理，每对 (a,b) 先交换 E[a+1] 与 E[b+1]，再交换 E[a] 与 E[b]。最后移除空白，把 -/_ 分别规范为 +/，补足至 4 的倍数后作 Base64 解码，输出必须通过严格 UTF-8 检查。来源：[content.lua](https://github.com/picong/weread.nvim/blob/efae383b7c91ff0753b3354b10f3cff271b75fa5/lua/weread/content.lua)。

自造可手算向量：正文载荷 `!QkJDRA==`，去掉 ! 后 N=8，位置序列为 [0,2]；恢复后为 `JDQkRA==`，Base64 结果字节为 `24 34 24 44`（ASCII `$4$D`）。该向量只验证短串交换与 Base64，不代表完整线上分片。签名输入空串时 A+B 为 `2a0a2a0a`；输入两个 ASCII 字节 `ab` 时，A=0x15051505 XOR (98<<1)，B=0x15051505 XOR (97<<1)，求和为 `2a0a2b88`。

另一份自造长分支向量为完整分片 `58FB914A2658F1AA81D21B7C935B8187!AAAAAAAAAAAAAAAA`。载荷为感叹号加 16 个 A，MD5 和 Base64 结果已用标准库独立复核。去首字符后 N=16，n=2；末尾两个字节都是十进制 65，二进制 1000001 按四进制读取为 4097，因此 T=40974097、m=12、d=2，位置序列为 [4,9,1,2,4,9]。所有字符相同，交换后仍是 16 个 A，Base64 结果为 12 个零字节。它覆盖 N≥11 的位置生成与 XML 拒绝边界：字节序列是合法 UTF-8，但 EPUB 应拒绝其中的 XML 禁止控制字符；它不验证非相同字符的长串交换，也不代表正常章节。

## 章节图片与资源引用补充（05）

以下仍以同一固定提交为证据，未读取本人的真实章节或资源；“实测”仅在明确指明时代表上游作者的观察，本次没有进行线上资源实测。

### 资源元数据请求

`POST /web/book/chapterInfos` 使用网页 Cookie 会话，不额外设置 Agent API Bearer Key 或 X-Vid/X-Skey。该调用的通用 HTTP 层带浏览器 User-Agent，默认 Accept 为 `application/json, text/plain, */*`，Content-Type 为 `application/json;charset=UTF-8`，Origin 为网页源，默认 Referer 为网页源加 `/`。请求 JSON 为 `bookIds` 原始 ID 字符串数组和与之对应的 `synckeys` 数组，首次全量取目录时上游使用 `[0]`。这些是上游实际发送的头部，不是“每个头都必需”的服务端保证。[content.lua](https://github.com/picong/weread.nvim/blob/efae383b7c91ff0753b3354b10f3cff271b75fa5/lua/weread/content.lua)、[http.lua](https://github.com/picong/weread.nvim/blob/efae383b7c91ff0753b3354b10f3cff271b75fa5/lua/weread/http.lua)

响应可为记录数组，或由 `data` 包裹；单条记录亦被上游兼容。先依据 `bookId` 找到书籍记录，再从 `updated`、`chapterInfos` 或 `chapters` 读取章节列表。资源获取消费的是每个章节对象的 `tar` 字符串，与 `chapterUid` 同层；本次代码未使用书籍记录上的 `tar`。这证明上游消费位置，不证明所有服务端版本都只在该位置返回该字段。已用官方目录不含 tar 时，不能推定该章节没有图片。[content.lua](https://github.com/picong/weread.nvim/blob/efae383b7c91ff0753b3354b10f3cff271b75fa5/lua/weread/content.lua)

### 包下载与格式

上游直接 GET 章节的 tar URL，Accept 为 `*/*`，Referer 为该书该章的阅读器 URL；请求仍走 Cookie jar 的正常域匹配，未为 CDN 主机手工复制认证头。HTTP 层跟随 HTTP/HTTPS 重定向并处理 HTTP 压缩，响应体始终按二进制读取，不作换行转换。没有发现将相对 tar URL 补全、将 `//` 补成 HTTPS 或额外 URL 解码的逻辑，因此不能从该代码推出相对 URL 的线上基址规则。[content.lua](https://github.com/picong/weread.nvim/blob/efae383b7c91ff0753b3354b10f3cff271b75fa5/lua/weread/content.lua)、[http.lua](https://github.com/picong/weread.nvim/blob/efae383b7c91ff0753b3354b10f3cff271b75fa5/lua/weread/http.lua)

`tar.lua` 将输入视为未压缩 POSIX tar，支持普通文件、GNU 长文件名和 PAX path，跳过目录及链接。它没有 gzip 文件层解压或 zip 解析能力。HTTP Content-Encoding 的解压与包自身 gzip 压缩是两回事：不能因 HTTP 层支持 gzip，就认定 `.tar.gz` 文件已能解析。README 和 image.lua 又明确记录某些 tar 字段实际下发 zip，作者曾观察到一章六图全部无法从该包获取，因此不能凭字段名或 URL 后缀断言归档类型。[tar.lua](https://github.com/picong/weread.nvim/blob/efae383b7c91ff0753b3354b10f3cff271b75fa5/lua/weread/tar.lua)、[image.lua](https://github.com/picong/weread.nvim/blob/efae383b7c91ff0753b3354b10f3cff271b75fa5/lua/weread/image.lua)、[README](https://github.com/picong/weread.nvim/blob/efae383b7c91ff0753b3354b10f3cff271b75fa5/README.md)

### 引用与归档成员的对应

上游使用的图片 ID 规则是：删掉第一个 `?` 及其后内容，取剩余字符串的最后一个非空路径段。对 XHTML img 的 src 和 tar member 的 name 都采用同一规则，匹配成功就以本地图片替换显示引用。它不保留完整目录、不会移除扩展名、不会专门剥离 `#fragment`，也没有证明同名尾段跨目录唯一。因此这是上游经验映射，并非 EPUB 标准相对路径解析规则。[content.lua](https://github.com/picong/weread.nvim/blob/efae383b7c91ff0753b3354b10f3cff271b75fa5/lua/weread/content.lua)、[chapter_pipeline.lua](https://github.com/picong/weread.nvim/blob/efae383b7c91ff0753b3354b10f3cff271b75fa5/lua/weread/chapter_pipeline.lua)

自造例子：src 为 `https://example.invalid/book/assets/picture-key?token=synthetic`，member 名为 `Images/picture-key`，二者键均为 picture-key；member 若为 `Images/picture-key.jpg` 则不匹配。`A/image` 与 `B/image` 会碰撞，不能把尾段匹配视为无歧义。示例没有发起网络请求。

固定提交的内容重写函数只处理单引号或双引号的 img src，实际 XHTML 转换器亦以 img 为图片分支；本次没有找到 SVG image 元素的 href/xlink:href 对应处理。因此不能引用该项目证明 SVG 引用映射规则，也不能将其遗漏当成服务端不会下发 SVG。作为归档成员的 SVG 图像本体与 XHTML 内嵌 SVG image 引用是不同问题。[content.lua](https://github.com/picong/weread.nvim/blob/efae383b7c91ff0753b3354b10f3cff271b75fa5/lua/weread/content.lua)、[xhtml.lua](https://github.com/picong/weread.nvim/blob/efae383b7c91ff0753b3354b10f3cff271b75fa5/lua/weread/xhtml.lua)

### 正文远程 URL 与内容类型

上游允许正文图片保留普通 HTTP/HTTPS URL：资源包匹配不到时，转换器保留原始引用，UI 再下载该 URL，并使用网页根路径 Referer。作者说明这是与资源包相同图片的另一种正常下发方式；这不证明任意第三方 CDN 都可信或允许附带账号凭据，也没有给出完整 CDN 主机名单。相对 src 或协议相对 src 不属于其直接下载识别范围。[image.lua](https://github.com/picong/weread.nvim/blob/efae383b7c91ff0753b3354b10f3cff271b75fa5/lua/weread/image.lua)、[xhtml.lua](https://github.com/picong/weread.nvim/blob/efae383b7c91ff0753b3354b10f3cff271b75fa5/lua/weread/xhtml.lua)

归档成员的扩展名可能缺失，上游按字节检测 PNG、JPEG、GIF、WebP、BMP 和 SVG；未知成员不作为图片。下载 URL 图片时先检查 HTTP 200，再读文件前 64 字节作相同类型嗅探，不信任 URL 扩展名或仅信任 Content-Type。tar 的 SVG 嗅探检查前 300 字节，URL 路径因只传入 64 字节而有效检测范围更短。魔数检查不等于完整图片可解码性验证，尤其 SVG 的文本片段检查不能证明可安全内联。[tar.lua](https://github.com/picong/weread.nvim/blob/efae383b7c91ff0753b3354b10f3cff271b75fa5/lua/weread/tar.lua)、[image.lua](https://github.com/picong/weread.nvim/blob/efae383b7c91ff0753b3354b10f3cff271b75fa5/lua/weread/image.lua)

没有证据证明资源包一定包含或一定不包含 CSS/字体：提取层只接受检测为图片的成员，其他成员被跳过。章节 CSS 另取 e_2，字体功能在 README 中描述为独立字体目录下载，不能据此推断 tar 包的全部内容。[content.lua](https://github.com/picong/weread.nvim/blob/efae383b7c91ff0753b3354b10f3cff271b75fa5/lua/weread/content.lua)、[README](https://github.com/picong/weread.nvim/blob/efae383b7c91ff0753b3354b10f3cff271b75fa5/README.md)

连续切章时图片网络响应可能晚于页面切换。上游 UI 以每次附加的 generation 对结果验收，避免前一章图片放进后一章；这是呈现生命周期事实，不是服务端协议字段。图片失败时正文仍可显示。[image.lua](https://github.com/picong/weread.nvim/blob/efae383b7c91ff0753b3354b10f3cff271b75fa5/lua/weread/image.lua)、[chapter_pipeline.lua](https://github.com/picong/weread.nvim/blob/efae383b7c91ff0753b3354b10f3cff271b75fa5/lua/weread/chapter_pipeline.lua)

## 本项目图片故障复现（2026-11-22）

用户已实际确认登录、书架、目录、正文和上下章切换可用。图片故障的本机诊断显示：当前章节资源包下载成功，但正文引用和包内图片尾名存在差异；直接图片地址返回 302。不能依据文件名中间片段相同而猜测别名映射。

用户进一步确认 302 目标为 `https://wrco-40036.sh.gfp.tencent-cloud.com`。本项目分别以同源 302 和该腾讯云目标建立了 HTTP 边界回归，先复现缺图，再补充逐跳允许域检查和已观察到的精确图片域。测试同时核对跨到该域时不携带网页 Cookie、X-Skey 或官方 API Key。用户已在原失败章节确认图片可显示；临时诊断代码已移除。此记录是本机观察，不代表完整或永久不变的腾讯云域名清单。

### 资源名不一致时的证据边界与直链请求复核

固定提交的远程 fallback 没有先改写 CB_ 名称：它将正文给出的原始 HTTP/HTTPS src 连同查询串交给下载层。实际参数如下；图片 ID 去查询串只用于本地缓存命名，不会删除发往远程的查询串。[image.lua](https://github.com/picong/weread.nvim/blob/efae383b7c91ff0753b3354b10f3cff271b75fa5/lua/weread/image.lua)、[http.lua](https://github.com/picong/weread.nvim/blob/efae383b7c91ff0753b3354b10f3cff271b75fa5/lua/weread/http.lua)

| 项目 | 上游直链 fallback 实际设置 |
| --- | --- |
| 方法 | GET |
| 重定向 | 跟随 HTTP 30x，初始与后续 URL 协议仅允许 HTTP/HTTPS |
| Referer | `https://weread.qq.com/`（使用配置的网页源），不是具体章节 URL |
| Origin | `https://weread.qq.com`（使用配置的网页源） |
| Accept | `*/*` |
| User-Agent | `Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36 Edg/135.0.0.0` |
| Cookie | 共享 Cookie jar，由 curl 按域和路径匹配；不为任意 CDN 手工复制 Cookie 头 |
| 其他认证头 | 该调用未额外配置 X-Vid、X-Skey 或 Bearer Key |
| HTTP 压缩 | 自动协商并解压 |
| 超时与重试 | 单次 45 秒、配置 1 次重试；HTTP 层主要针对传输失败、5xx、429 重试，普通 4xx 不因此改变请求 |
| 成功验收 | 最终响应须 HTTP 200，随后检查实际图像字节 |

在已经查看的 content.lua、image.lua、chapter_pipeline.lua 中，没有 manifest 别名读取、CB_ 图片名编码解码或“中间片段相同即可映射”的逻辑。README 的 CB_ 用于描述本人上传书籍，也未给出图片名中前缀、尾部与资源版本的编码规范。不能将这几个模块的未发现扩大成微信读书全站不存在合法 manifest；本次仓库搜索工具甚至对已知标识 image_id 也返回空结果，因此搜索空结果不构成进一步的否定证据。

若正文名与归档名只有中间一段相同，现有证据不能证明它们必然指向同一图片，不能截除前后缀作模糊匹配。应先核对直链的最终 HTTP 状态与重定向链是否正常；30x 未跟随与最终 CDN 的 403/404 是不同问题。若正常授权直链可获取图片，则不需要放宽精确归档资源名映射。本次没有请求真实图片，也没有新增任何 CB_ 推定规则。
