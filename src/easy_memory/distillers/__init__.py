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


def make_distiller(config: Config):
    """
    创建已明确配置的蒸馏器，不执行调用和外部诊断。

    @param config 入口已验证的配置。
    @return 选中的内置蒸馏器。
    """
    name = config.distill["provider"]
    if name == "rule_only":
        return RuleOnlyDistiller()
    if name == "qoder_cli":
        return QoderCliDistiller(config.distill[name], managed_path(config.home, "run"))
    return OpenAICompatibleDistiller(config.distill[name])
