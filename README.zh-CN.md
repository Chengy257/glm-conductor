# GLM Conductor

[English](./README.md) | **简体中文**

![Version](https://img.shields.io/badge/version-3.1.0-blue.svg)
![License](https://img.shields.io/badge/license-MIT-blue.svg)
![ZCode Plugin](https://img.shields.io/badge/ZCode-plugin-green.svg)
![Python](https://img.shields.io/badge/python-3.7%2B-blue.svg)

**强模型负责规划与验收，Flash 工作流负责实施。**

GLM Conductor 是一个 ZCode 插件：主会话（强模型）只做分析、决策和验收，每一行实施代码都交给由静态块清单编译出来的 GLM-5.3-Flash 工作流。它补上提示词给不了的几条确定性保证：一个仓库同时只有一个写者、改动不越出声明的文件范围、验收绑定到它验证过的那份改动、缺了这些任务就不能宣告完成。

> 设计目标：轻量的语义编排。Conductor 负责闭环（分析、决策、实施、验收、一次终审、收尾）；ZCode 负责执行（工作流运行、子代理、调度）。它不是第二个工作流引擎、任务调度器或额度控制面。

---

## 工作方式

```text
/glm-conductor:run <目标>

[1] 分析   主会话：读代码，仅在目标有歧义时提问
[2] 决策   主会话：块规格 + 任务卡 → conductor start
[3] 实施   Flash 工作流：conductor compile → CreateWorkflow → conductor launch
[4] 验收   主会话：亲自读全量 diff、重跑验证 → conductor validate
[5] 终审   全部实施完成后，glm-reviewer 审一次 → conductor review
[6] 收尾   [4] 与 [5] 都已记账时，Stop 守卫自动完成任务
```

| 主会话做 | 主会话不做 |
|---|---|
| 消除歧义、决定设计、把工作拆成块、写规格 | 改任何被交付的文件；修复同样交给工作流 |
| 读 diff、重跑检查、记录验收 | 在块与块之间做审查，或在没有修复轮的情况下再审一遍 |
| 裁决终审并收尾任务 | 为一个不产生改动的问题建任务 |

每个块是一个完整的交付物，带一份规格、它允许改动的文件范围，以及可选的**门**：一条由工作流自己运行的命令。门失败时，输出会交回同一个 worker 做有限次重试，所以坏掉的构建在运行过程中就被抓住，而不是留到最后。

下文中的 `conductor` 代表 `python3 <plugin>/runtime/cli.py`。

---

## 特性

- **一条闭环，没有路由。** 没有启动访谈，也没有路由矩阵：每个改动都走同样的六步。唯一的旋钮是保障级别：`standard`（默认）分批交付；`strict` 在任何实施开始前规格化全部块，并且必做终审。
- **只审一次。** 最后一个块落地、你完成验收之后，`glm-reviewer` 做唯一的一次终审。实施仍在进行时 CLI 拒绝记录审查，修复轮数上限为两轮。
- **确定性的完成守卫。** 主会话结束回合时，Stop 钩子检查每个进行中的任务：仓库写锁、至少一次工作流实施、块的所有权范围、验收记录是否仍与当前改动一致、终审。全部通过：任务自动完成。缺任何一项：回合被拦下并给出唯一的原因。
- **跨额度中断续跑。** `conductor start` 为下一次额度重置武装一个后台计时器。5 小时上限切断会话后，计时器把它唤起，任务从仓库事实继续，最多 `max_resumes`（默认 3）次。计时器不会落在高峰窗口里（默认周一至周五 14:00–18:00 UTC+8，此时用量按两倍计）：落进去的续跑会等到窗口结束。
- **工作流免确认提交。** 一个仓库级设置 `auto_approve_workflow`（默认 `all`），让工作流无需确认卡即可启动。任务卡在运行开始前列出每一条门命令。
- **默认省钱，需要时可覆盖。** worker 运行在 `GLM-5.3-Flash` 的 `max` 推理档。`--model <provider/model[$level]>` 或 `conductor config set worker_model ...` 可以指定你的 ZCode 账号能寻址的任何模型。
- **大范围阅读交给廉价的侦察员。** 分析阶段主会话可以把一个有界的问题交给 `conductor-scout`：一个只读的 `GLM-5.3-Flash` 子智能体，用 `file:line` 引用作答，不写文件、不执行命令。
- **零第三方依赖。** 只用 Python 3.7+ 标准库，针对 Windows 与 POSIX 做过加固。

---

## 环境要求

- **ZCode 4.2 或更新版本**（动态工作流、后台命令与 `PermissionRequest` 钩子在 4.2.1 上验证过）。
- 一个配置了 GLM 模型的 ZCode 账号（GLM Coding Plan 开箱即用）。
- **Python 3.7+**，且 `python3` 在 `PATH` 上。Windows 上如果只有 `python.exe`，请新建一个 `python3.exe` 别名；见[故障排查](./docs/troubleshooting.md)。

## 安装

1. 在 ZCode 中打开你的工作区。
2. 进入 **Settings → Plugins → Create → Add plugin marketplace**。
3. 填入 `https://github.com/Chengy257/glm-conductor`。
4. 在 **Personal** 区安装 **glm-conductor**。
5. **新建一个会话**，让技能、命令和钩子生效。

开发时，克隆仓库并把仓库根目录（含 `marketplace.json` 的那一级）添加为本地 marketplace。

## 快速上手

在新会话里：

```text
/glm-conductor:run 给 export 命令加一个 --dry-run 参数
```

入口只有这一个。主会话读代码、展示任务卡、运行闭环。只有三种情况会问你：改变要做的东西的歧义、破坏性范围、默认 provider 之外的模型。做完时你会拿到终审的裁决。随时查看任务进度：

```text
/glm-conductor:status
```

---

## 配置

默认值内置在插件里。可以按用户（`~/.glm-conductor/config.json`）或按仓库（`<repo>/.glm-conductor/config.json`）覆盖。主会话也能替你改：说"这个仓库用 deepseek flash"，它会执行 `conductor config set worker_model <id>`。

| 键 | 默认值 | 含义 |
|---|---|---|
| `worker_model` | `account:bigmodel-individual-coding-plan/GLM-5.3-Flash$max` | 工作流 worker：`provider/model`，可带 `$level`（`low`、`high`、`max`） |
| `auto_resume` | `true` | 任务启动时武装续跑计时器 |
| `max_resumes` | `3` | 每个任务的自动续跑次数；手动继续不计 |
| `wake_grace_minutes` | `5` | 额度重置后多少分钟触发 |
| `skip_peak_hours` | `true` | 不让续跑计时器落在高峰窗口里，推迟到窗口结束 |
| `peak_days` | `[1, 2, 3, 4, 5]` | 高峰窗口所在的星期，1 为周一，7 为周日 |
| `peak_windows` | `[["14:00", "18:00"]]` | UTC+8 下的高峰窗口，每个形如 `["HH:MM", "HH:MM"]`，不跨午夜 |
| `auto_approve_workflow` | `all` | `all`（仓库内的脚本文件、内联与已保存的工作流）、`path`（仅仓库内的脚本文件）或 `off` |
| `assure` | `standard` | `standard` 或 `strict` |
| `final_review` | `true` | 每个任务做一次 `glm-reviewer` 终审 |
| `max_fix_rounds` | `2` | `fix-first` 裁决之后允许的修复轮数 |

## CLI

`python3 <plugin>/runtime/cli.py <command> [--repo <path>]` 输出一行 JSON，成功退出 0，请求被拒绝退出 2（`error` 说明原因），运行时故障退出 1。插件目录是 `~/.zcode/cli/plugins/cache/glm-conductor/glm-conductor/<version>/`。

| 命令 | 作用 |
|---|---|
| `start <task> "<goal>" --blocks <file>` | 建任务、应用默认值、武装续跑计时器、输出任务卡 |
| `compile <blocks.json> --task <task>` | 把块合并进任务并写出工作流脚本 |
| `launch <task> <run_id>` | 取仓库写锁并登记这次运行 |
| `validate <task> <passed\|failed>` | 记录你的验收，绑定到那份改动 |
| `review <task> <reviewer> <verdict>` | 记录终审裁决：`ship`、`fix-first` 或 `rethink` |
| `finish <task> <complete\|fail\|cancel>` | 结束任务、释放写锁、停掉计时器；`complete` 仅在完成检查全部通过时成功 |
| `status [<task>]` | 任务、写锁、生效配置 |
| `wake <task> [--resume\|--wait\|--armed <id> --wake-at <iso>]` | 续跑判定与记账 |
| `config <get\|set\|list> [--user]` | 读取或修改默认值 |
| `doctor` | 解释器、钩子、配置、额度窗口、高峰窗口、模型覆盖 |

## 安全说明

`auto_approve_workflow` 设为 `all` 时，工作流脚本及其声明的门命令不经确认卡即运行。任务卡与每次 `compile` 的输出都会在运行开始前列出门命令；脚本文件必须位于仓库之内，门命令名必须是普通可执行文件（不能是 shell，不能含 shell 元字符）。把该键设为 `off` 即可改为每次提交都由你确认。

## 文档

- [架构](./docs/architecture.md)：模块、任务状态、守卫、续跑载体。
- [故障排查](./docs/troubleshooting.md)：回合被拦、写锁残留、工作流暂停、额度中断。
- [决策记录](./docs/decisions/ADR-001-v3-scope.md)：v3.0 为什么移除路由体系。
- [决策记录](./docs/decisions/ADR-002-v3.1-roles-and-peak.md)：3.1 为什么退役视觉角色、恢复侦察员并跳过高峰时段。
- [变更日志](./CHANGELOG.md)。v2 的文档与历史保存在 `archive/v2-docs` 分支。

## 开发

```bash
PYTHONUTF8=1 python3 -m unittest discover -s tests -p "test_*.py"
ruff check .
```

## 许可证

MIT
