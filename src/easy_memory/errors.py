"""
向命令调用者暴露稳定错误码，隔离原始异常内容。

@since 2026-12-28
@author Easy Coding With Qoder
"""

ERRORS = {
    "E_INTERNAL": (1, "未分类的运行错误。"),
    "E_USAGE": (2, "命令参数无效；请查看 --help。"),
    "E_CONFIG": (2, "配置字段、类型、取值或组合无效。"),
    "E_NOT_INITIALIZED": (3, "记忆目录未初始化；请先运行 emem init。"),
    "E_STORAGE": (3, "无法安全访问记忆目录或数据库。"),
    "E_SCHEMA_VERSION": (3, "不支持当前记忆库 schema 版本。"),
    "E_FTS_UNAVAILABLE": (3, "当前 SQLite 缺少所需的 FTS5 tokenizer。"),
    "E_SOURCE_DEFERRED": (4, "暂时无法建立受保护的来源快照。"),
    "E_SOURCE_SCHEMA": (4, "来源投影表、字段或记录不符合约定。"),
    "E_SOURCE_UNAVAILABLE": (4, "找不到可用的本机来源文件。"),
    "E_BUSY": (5, "另一个进程正在写入记忆。"),
    "E_NOT_FOUND": (6, "找不到请求的事实或项目。"),
    "E_AMBIGUOUS_PROJECT": (6, "项目不唯一；请显式指定项目 key。"),
    "E_CONFLICT": (7, "事实版本、有效期或遗忘记录冲突。"),
    "E_RENDER": (8, "受管视图未完全更新；请重试 render。"),
    "E_PARTIAL": (8, "命令部分完成；请查看阶段结果。"),
    "E_LAUNCHD": (8, "无法安全生成或安装 LaunchAgent。"),
    "E_BUDGET_PRICE_MISSING": (2, "启用金额门槛需要同时配置输入和输出单价。"),
    "E_CANDIDATE_INVALID": (2, "候选事实结构或证据校验失败。"),
}


class EmemError(Exception):

    """
    领域错误，仅携带稳定码和调用者明确构造的安全诊断。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    def __init__(self, code: str, **details):
        """
        建立可序列化错误，不把底层异常作为消息。

        @param code 稳定错误码。
        @param details 允许公开的计数、状态或阶段结果。
        @return 无。
        """
        self.code = code
        self.details = details
        self.exit_code, message = ERRORS.get(code, ERRORS["E_INTERNAL"])
        super().__init__(message)

    def payload(self) -> dict:
        """
        生成 CLI 的统一失败响应。

        @return 含错误码、安全消息和可选诊断的字典。
        """
        return {"ok": False, "error": {"code": self.code, "message": str(self)}, **self.details}
