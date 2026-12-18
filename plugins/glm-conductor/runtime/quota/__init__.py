"""GLM Conductor quota 观测核。

纯观测层：标准化解析与评估（parser）+ provider 抽象边界
（provider / _http / zai / bigmodel）+ 凭证解析（credentials）+
运行时窗口解析（resolver，包外唯一公共入口 resolve_window）。
全部离线可测；不含任何执行相决策语义。
"""
