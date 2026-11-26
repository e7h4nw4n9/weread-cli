"""微信读书公开端点与客户端标识。"""

WEB_ORIGIN = "https://weread.qq.com"
SKILLS_PAGE = f"{WEB_ORIGIN}/r/weread-skills"
GATEWAY = "https://i.weread.qq.com/api/agent/gateway"
SKILL_VERSION = "1.0.6"
# 旧凭据缺少身份字段时保持原始标识；新扫码使用独立检测的完整浏览器身份。
USER_AGENT = "Mozilla/5.0"
