"""
内置来源注册表，不从用户配置动态加载代码。

@since 2026-12-28
@author Easy Coding With Qoder
"""

from .t3_sqlite import T3SQLiteAdapter

SOURCES = {"t3_sqlite": T3SQLiteAdapter}
