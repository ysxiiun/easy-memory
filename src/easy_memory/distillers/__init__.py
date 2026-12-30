"""
显式注册的内置蒸馏器，不支持动态加载任意外部命令。

@since 2026-12-28
@author Easy Coding With Qoder
"""

from ..config import Config, managed_path
from .openai_compatible import OpenAICompatibleDistiller
from .qoder_cli import QoderCliDistiller
from .rule_only import RuleOnlyDistiller

DISTILLERS = {"rule_only": RuleOnlyDistiller, "qoder_cli": QoderCliDistiller,
              "openai_compatible": OpenAICompatibleDistiller}


def make_distiller(config: Config, *, model: str):
    """
    为实际目标创建适配器；只改设置副本，不调用供应商。

    @param config 入口已验证的配置。
    @param model 解析后的目标模型；Qoder 允许空值使用供应商默认模型。
    @return 选中的内置蒸馏器。
    @throws EmemError Qoder 运行目录越界或包含符号链接。
    """
    name = config.distill["provider"]
    if name == "rule_only":
        return RuleOnlyDistiller()
    settings = {**config.distill[name], "model": model}
    if name == "qoder_cli":
        return QoderCliDistiller(settings, managed_path(config.home, "run"))
    return OpenAICompatibleDistiller(settings)
