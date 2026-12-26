# -*- coding: utf-8 -*-
"""项目元信息（版本/作者/贡献者/仓库/许可证/版权）：程序入口、编译脚本、CI 都读这里。"""

__version__ = "1.1.0-alpha.1"
APP_NAME = "xtc-qq-bridge"          # 可执行文件名与数据目录名（保持小写，兼容各平台路径）

PROJECT_TITLE = "XTC-QQ-Bridge"     # 对外展示名称
AUTHOR = "Dinganzhi"
# 「关于」里展示的贡献者名单（与 CONTRIBUTORS.md 的 All Contributors 一致）。
# 只放展示名、不加 @，避免在 QQ/手表侧输出账号链接。
CONTRIBUTORS = ("Dinganzhi", "ShameimaruAyaw")
REPO_URL = "https://github.com/Dinganzhi/xtc-qq-bridge"
ISSUES_URL = REPO_URL + "/issues"
LICENSE_NAME = "Apache-2.0"
COPYRIGHT = "Copyright 2026 Dinganzhi"


def about_text() -> str:
    """「关于」命令文案（QQ 侧与手表侧共用；保持精简，便于手表窄屏显示）。

    行数上限 6 行（手表窄屏只有寥寥几行可见，tests 有守卫）；贡献者名单占一行，
    与「许可/版权」合并成一行后仍控制在 240 字符以内。
    """
    return (f"{PROJECT_TITLE} {__version__}\n"
            f"作者：{AUTHOR}\n"
            f"贡献者：{'、'.join(CONTRIBUTORS)}\n"
            f"许可：{LICENSE_NAME}；版权：{COPYRIGHT}\n"
            f"仓库：{REPO_URL}\n"
            f"反馈：{ISSUES_URL}")
