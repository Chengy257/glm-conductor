# GLM Conductor

[English](./README.md) | **简体中文**

![Version](https://img.shields.io/badge/version-3.3.0-blue.svg)
![License](https://img.shields.io/badge/license-MIT-blue.svg)
![ZCode Plugin](https://img.shields.io/badge/ZCode-plugin-green.svg)
![Python](https://img.shields.io/badge/python-3.7%2B-blue.svg)

**强模型负责规划与验收，Flash 工作流负责实施。**

GLM Conductor 是一个 ZCode 插件：主会话（强模型）只做分析、决策和验收，每一行实施代码都交给由静态块清单编译出来的 GLM-5.3-Flash 工作流。它补上提示词给不了的几条确定性保证：一个仓库同时只有一个写者、改动不越出声明的文件范围、关于运行的每个说法都是有出处的已记账事实、缺了这些任务就不能宣告完成。

> 设计目标：轻量的语义编排。Conductor 负责闭环（分析、决策、实施、验收、一次终审、收尾）；ZCode 负责执行（工作流运行、子代理、调度）。它不是第二个工作流引擎、任务调度器或额度控制面。

---

## 工作方式

在输入框里，命令后面直接跟目标：

```text
/glm-conductor 给 export 命令加一个 --dry-run 参数
```

入口只有这一个。接下来是六步：

```text
[1] 分析   主会话：读代码，仅在目标有歧义时提问
[2] 决策   主会话：块规格 + 任务卡 → conductor start
[3] 实施   Flash 工作流：compile → reserve → CreateWorkflow → launch
[4] 验收   主会话：亲自读全量 diff、重跑验证 → conductor validate
[5] 终审   全部实施完成后，glm-reviewer 审一次 → conductor review
[6] 收尾   记账的事实允许时，Stop 守卫自动完成任务
```

| 主会话做 | 主会话不做 |
|---|---|
| 消除歧义、决定设计、把工作拆成块、写规格 | 改任何被交付的文件；修复同样交给工作流 |
| 读 diff、重跑检查、记录验收 | 在块与块之间做审查，或在没有修复轮的情况下再审一遍 |
| 裁决终审并收尾任务 | 为一个不产生改动的问题建任务 |

每个块是一个完整的交付物，带一份规格、它允许改动的文件范围，以及可选的**门**：一条由工作流自己运行的命令。门失败时，输出会交回同一个 worker 做有限次重试，所以坏掉的构建在运行过程中就被抓住，而不是留到最后。任何东西运行之前，任务卡会列出每一条门命令；每个块的结果分两层：块本身返回什么（`status`），以及它的门过没过（`gate`）。

---

## 特性

- **一个入口，全程自然语言。** `/glm-conductor <目标>` 直接开工；`/glm-conductor` 后面什么都不带，显示当前任务和下一步。「查看进度」「暂停」「继续」「取消」「导出交接信息」都是普通聊天。CLI 由主会话执行；平时不需要你自己动手。
- **只审一次，且按事实绑定。** 最后一个块落地、你完成验收之后，`glm-reviewer` 做唯一的一次终审。裁决绑定到它审过的 Git 交付事实——之后再有一次提交或任何 Git 可见变化，记录即失效——修复轮数有上限。
- **完成守卫查的是真东西。** 主会话结束回合时，Stop 钩子按序核对已记账的事实：仓库写预约、仍在等你确认的取消、已预约但未提交或提交结果未知的批次、越出声明块范围的改动、覆盖每个已落地批次且仍与交付一致的验收、终审。缺第一项就拦下回合并给出唯一原因；全部通过，任务自动完成。
- **续跑计时器是默认项，且强制执行。** 主会话分析实施类请求之前先启动唤醒计时器，任务建立后直接接管这个计时器。计时器未武装时什么都不派发、有工作在途的回合也结束不了：`reserve` 会被拒绝，完成守卫会拦住回合，两者都把该启动的计时器交给你。规划不出计时器时（额度窗口读不到、下次重置太远、续跑预算已用完），两者都放行并说明原因。插件会核实计时器进程确实在运行；宿主的进程表不显示命令行时，把 `verify_carrier` 设为 `false`。
- **额度中断后的续跑，计数不出错。** 唤醒行带载体标识：只有任务自己武装的计时器才能记一次唤醒，而且唤醒只有真的给主会话派了活才算一次续跑——工作流或终审还在运行时计时器到点，不耗预算。计时器默认不落进高峰窗口（默认周一至周五 14:00–18:00 UTC+8，用量按两倍计），等到窗口结束才触发。
- **每个仓库确认一次。** 默认 `conductor` 档只放行「与本仓库账本里某个未结束任务的已预约批次——该批次不在途、提交结果并非未知、其任务也不在等待用户——所登记的那份脚本完全一致」的脚本，而且只在你确认过一次的工作区里。你的用户级设置是上限；仓库文件只能收紧。
- **默认省钱，需要时可覆盖。** worker 运行在 `GLM-5.3-Flash` 的 `max` 推理档。`--model <provider/model[$level]>` 或 `conductor config set worker_model <id>` 可以指定你的 ZCode 账号能寻址的任何模型。
- **大范围阅读交给廉价的侦察员。** 分析阶段主会话可以把一个有界的问题交给 `conductor-scout`：一个只读的 `GLM-5.3-Flash` 子智能体，用 `file:line` 引用作答，不写文件、不执行命令。
- **零第三方依赖。** 只用 Python 3.7+ 标准库，针对 Windows 与 POSIX 做过加固。

---

## 环境要求

- **ZCode 4.2 或更新版本**（动态工作流、后台命令与 `PermissionRequest` 钩子在 4.2.1 上验证过）。
- **会话里有工作流工具。** ZCode 宿主可能把工作流工具挡在会话之外，直到你提出要用工作流，也可能把它们整个关掉。插件会在分析任何东西之前发现这一点：工具只是按需提供时，它交给你一行可直接发送的消息，`/workflow /glm-conductor <你的请求>`；工具被整个关掉时，回复会点名那个宿主设置，因为发任何一行消息都没有用。宿主会在主会话读到这条消息之前注册工具；请求随后是否按同一入口处理，尚未在真实会话里验证。由 ZCode Source Server（WSL、SSH）托管的工作区跟随该服务器自己的 `dynamicWorkflowMode` 设置，而不是桌面端的设置；见[故障排查](./docs/troubleshooting.md)。
- 一个配置了 GLM 模型的 ZCode 账号（GLM Coding Plan 开箱即用）。
- **Python 3.7+**，且 `python3` 在 `PATH` 上。Windows 上如果只有 `python.exe`，请新建一个 `python3.exe` 别名；见[故障排查](./docs/troubleshooting.md)。

## 安装

1. 在 ZCode 中打开你的工作区。
2. 进入 **Settings → Plugins → Create → Add plugin marketplace**。
3. 填入 `https://github.com/Chengy257/glm-conductor`。
4. 在 **Personal** 区安装 **glm-conductor**。
5. **新建一个会话**，让技能、命令和钩子生效。

开发时，克隆仓库并把仓库根目录（含 `marketplace.json` 的那一级）添加为本地 marketplace。

从 3.1 及更早版本升级：`/glm-conductor` 取代 3.1 的两个命令（斜杠菜单里的 `run` 和 `status` 两项），合并为一个入口。旧版本创建的任务只读显示——自己核实其状态后，为后续工作新建任务；不会自动升级任何东西。

## 快速上手

在新会话里，命令后面直接跟目标：

```text
/glm-conductor 给 export 命令加一个 --dry-run 参数
```

主会话读代码、展示任务卡、运行闭环。命令后面什么都不带，显示当前任务和下一步：

```text
/glm-conductor
```

其余都是输入框里的普通聊天：

```text
查看进度
暂停
继续
取消
导出交接信息
```

只有三种情况会问你：改变要做的东西的歧义、破坏性范围、默认 provider 之外的模型。一个仓库的首次工作流提交会看到一次确认卡——确认一次，这个仓库就不再询问。CLI 不需要你自己执行；主会话替你执行。

---

## 配置

默认值内置在插件里。可以按用户（`~/.glm-conductor/config.json`）或按仓库（`<repo>/.glm-conductor/config.json`）覆盖；`start` 的显式参数优先于两者。主会话也能替你改：说"这个仓库用 deepseek flash"，它会执行 `conductor config set worker_model <id>`。

| 键 | 默认值 | 含义 |
|---|---|---|
| `worker_model` | `account:bigmodel-individual-coding-plan/GLM-5.3-Flash$max` | 工作流 worker：`provider/model`，可带 `$level`（`low`、`high`、`max`） |
| `scout_model` | `null` | `null`：侦察员沿用其 agent 文件，再沿用会话模型 |
| `reviewer_model` | `null` | `null`：终审者沿用其 agent 文件，再沿用会话模型 |
| `trusted_workspaces` | `[]` | 仅用户级：已确认过提交放行的仓库根 |
| `auto_resume` | `true` | 自动续跑：任务建立之前就规划一个计时器（由主会话启动），每次唤醒之后再规划下一个 |
| `max_resumes` | `3` | 每个任务的自动续跑次数；只有给主会话派了活的续跑才计一次；把等待中的任务续起来不计 |
| `wake_grace_minutes` | `5` | 额度重置后多少分钟触发 |
| `skip_peak_hours` | `true` | 不落进高峰窗口，推迟到窗口结束 |
| `verify_carrier` | `true` | 登记计时器时、预约批次之前、以及有工作在途的回合结束之前，核实计时器进程确实在运行；只有宿主的进程表不显示命令行时才设为 `false`（`conductor doctor` 会说明） |
| `peak_days` | `[1, 2, 3, 4, 5]` | 高峰窗口所在的星期，1 为周一，7 为周日 |
| `peak_windows` | `[["14:00", "18:00"]]` | UTC+8 下的高峰窗口，每个形如 `["HH:MM", "HH:MM"]`，不跨午夜 |
| `auto_approve_workflow` | `conductor` | 档位序 `off < conductor < path < all`；用户级是上限、仓库文件只能下调；用户级显式 `off` 永远询问 |
| `assure` | `standard` | `standard` 或 `strict` |
| `final_review` | `true` | 每个任务做一次 `glm-reviewer` 终审 |
| `max_fix_rounds` | `2` | `fix-first` 或 `rethink` 裁决之后允许的修复轮数 |
| `max_parallel_workers` | `null` | `null`：不向宿主传 `max_concurrency` |
| `max_gate_attempts` | `5` | 块 `max_attempts` 的上限（块显式值优先，但不超过这里） |
| `max_workflow_runs` | `null` | 单个任务的工作流 run 数上限；`null` 为不限 |
| `allow_real_execution` | `true` | 命令与测试是否真的执行 |
| `allow_downloads` | `false` | 外部下载 |
| `allow_hpc_submit` | `false` | HPC 作业提交 |
| `git_commit` | `true` | 允许提交 |
| `git_push` | `false` | 不允许推送 |
| `git_merge` | `false` | 不允许合并 |
| `spec_required` | `false` | 为 `true` 时，启动任务必须带规格文件 |

对于 `allow_real_execution`、`allow_downloads`、`allow_hpc_submit`、`git_commit`、`git_push` 与 `git_merge`，你的用户级配置是上限——仓库文件只能把它们关掉；对 `final_review` 来说用户级是下限——仓库文件只能把它打开；仓库文件可以把 `assure` 提到 `strict`，但永远不能把它调低。仓库文件想要更宽的取值会被忽略，`conductor doctor` 会点名这些键。

### 模型

worker 的模型来自 `worker_model`（或启动任务时一次性的 `--model`）；主会话在提交工作流时把它显式传给宿主。侦察员和终审者没有逐次派发的模型参数。实际生效的模型按这个顺序读取：先是你仓库里的 `.zcode/agents/<agent>.md`（裸名派发时，同名文件取代插件自带的 agent），然后是 ZCode 的 agent 设置里的模型覆盖，然后是插件自带 agent 文件的 `model`，最后是会话模型。当仓库副本与宿主覆盖同时存在时，宿主实际运行哪一个没有在真机上验证；任务卡按仓库副本上报，并注明这一点。未钉 scout / reviewer 模型时，任务卡与交接显示 `继承会话模型（未钉）`（界面原文为 `inherits the session model (not pinned)`）。任务卡与 `conductor status` 显示每个角色的 requested → effective 模型及其来源。

要给一个仓库换终审者或侦察员的模型：把插件自带的 agent 文件（例如 `agents/glm-reviewer.md`）复制到 `<repo>/.zcode/agents/` 下，只改 `model` 与 `thoughtLevel`。钉了 `model` 就必须带理由档（`thoughtLevel` 或 `$level` 后缀），否则 ZCode 拒绝启动该 agent。重启 ZCode 后生效；此后启动的会话里，这份副本优先于插件自带的文件。

## 高级：CLI

用这个插件不需要读这一节——CLI 由主会话执行。`python3 <plugin>/runtime/cli.py <command> [--repo <path>]` 输出一行 JSON，成功退出 0，请求被拒绝退出 2（`error` 说明原因），运行时故障退出 1。插件目录是 `~/.zcode/cli/plugins/cache/glm-conductor/glm-conductor/<version>/`。下表中的 `conductor` 代表这条命令。

| 动词 | 作用 |
|---|---|
| `start <task> "<goal>" --blocks <file> [--assure strict] [--no-review] [--model <id>] [--models <path>] [--max-resumes N] [--no-resume] [--spec <path>] [--worktree]` | 建任务、冻结政策与角色、把任务前计时器接管为续跑计时器（或规划一个新的）、输出任务卡。`--spec` 用规格文件驱动任务；`--worktree` 把交付隔离进独立的 Git worktree，仅在你明确要求隔离时使用——门命令仍在会话工作区执行 |
| `compile <blocks.json> --task <task> [--out <path>] [--kind implement\|fix]` | 为该文件里的块写出确定性工作流脚本；输出列出每一条门命令 |
| `reserve <task> --batch <k> [--release\|--unknown\|--rejected]` | 在提交任何东西之前先取仓库写预约；`--release` 在明确的未提交后释放，`--unknown` 在提交结果核实期间保留预约，`--rejected` 记下被宿主或用户拒绝的提交并释放预约 |
| `launch <task> <run_id> --batch <k>` | 把宿主 run 绑定到已预约的批次 |
| `result <task> --batch <k> --run <run_id> --state <s> [--stop-reason <r>] --source <src> [--blocks <file>]` | 登记运行的事实：状态、停止原因、事实出处、每个块的 `status` 与 `gate` |
| `validate <task> passed\|failed [--summary <s>] [--commands "<exit_code> <command>"]... [--evidence run\|static_only\|not_run]` | 记录你的验收，绑定到 Git 交付事实 |
| `review <task> <reviewer> pending\|ship\|fix-first\|rethink [--findings <s>] [--dispatch <agent id>] [--interrupted] [--extra-round]` | 记录终审裁决；`--extra-round` 是你在上限之后明确授权追加一轮修复，`--interrupted` 标记被切断的 pending 派发 |
| `finish <task> complete\|fail\|cancel` | 结束任务、释放写预约、停掉计时器；`complete` 仅在完成检查全部通过时成功 |
| `status [<task>] [--json]` | 任务、批次、下一步、写预约、生效配置 |
| `wake <task> [--resume [--carrier <id>]\|--wait\|--armed <id> --wake-at <iso>]`，`wake --pre-task [--armed <id> --wake-at <iso> \| --carrier <id>]` | 续跑判定与记账；只有给主会话派了活的续跑才计一次——任务计时器的唤醒行，或对进行中的任务不带 `--carrier` 的 `--resume`。`--pre-task` 规划、登记或应答任务建立之前覆盖分析阶段的计时器 |
| `config <get\|set\|list> [--user]` · `config trust on\|off\|list [--repo <path>]` | 读取或修改默认值；管理信任清单（仅用户级） |
| `doctor` | 解释器、钩子、配置、额度窗口、高峰窗口、模型覆盖 |
| `handoff [<task>] [--out <path>] [--json]` | 只读导出，供另一个会话或机器接续下一步 |

## 安全说明

### 先公告要运行什么

任务卡与每次 `compile` 的输出都会在运行开始前列出每一条门命令。门命令以参数数组直接调用，不经 shell；门命令名必须是普通可执行文件（不能是 shell，不能含 shell 元字符）。

### 首次提交确认一次

一个仓库的首次工作流提交会看到确认卡。确认之后，你打开的工作区目录（通常即仓库根）会记入你的用户级 `trusted_workspaces`。请把仓库根作为工作区打开——信任与账本都以你打开的工作区目录为锚点。默认 `conductor` 档只在「脚本是本仓库账本里某个未结束任务的已预约批次——该批次不在途、提交结果并非未知、其任务也不在等待用户——所登记的那份脚本」时无需确认卡放行。要撤销对一个仓库的信任，让主会话执行 `conductor config trust off`——或自己运行它。`auto_approve_workflow` 的四个档位：`off` 永远询问；`conductor` 即上述默认；`path` 放行仓库内的任何脚本文件；`all` 放行所有提交。`path` 与 `all` 两档既不查账本也不查信任清单；启用其中一档时 `conductor doctor` 会给出警告。你的用户级设置是上限——仓库文件只能收紧，而用户级的 `off` 无论仓库文件怎么写都永远询问。

### `path` 档的一个已知限制

在 Windows + Python 3.7（包括 Microsoft Store 解释器）上，解释器无法解析目录符号链接与 junction，仓库内一个指向仓库外的链接可能通过「严格位于仓库内」的检查。因此在这种环境下，钩子对路径经过这类链接的脚本一律拒绝放行，你会看到确认卡。默认的 `conductor` 档比对的是登记脚本的精确路径，不受影响。Python 3.8 或更新版本上链接会被解析，检查是精确的。同一检查还会把每个云占位符都当成链接：在这种环境下，放在 OneDrive 这类保留云占位符的目录下的工作区，`path` 档可能每次提交都需要确认。

### 如实的边界

`conductor` 档检查只在宿主真的弹出确认卡时才运行（你对某个脚本点过「本会话始终允许」之后，该钩子在这个会话里不再运行）。它不是沙箱：工作流执行的东西用的是你当前会话的权限。范围检查在事后执行：验收与完成守卫把仓库的 Git 事实与各块声明的所有权做比较。守卫无法求值时——不是 git 仓库、git 调用失败——它放行回合并在 stderr 报告 `ENFORCEMENT DEGRADED`。

## 文档

- [架构](./docs/architecture.md)：模块、任务状态、交付身份、守卫、续跑载体。
- [故障排查](./docs/troubleshooting.md)：回合被拦、预约、按需工作流工具、工作流暂停、额度中断、信任、agent 模型。
- [决策记录](./docs/decisions/ADR-001-v3-scope.md)：v3.0 为什么移除路由体系。
- [决策记录](./docs/decisions/ADR-002-v3.1-roles-and-peak.md)：3.1 为什么退役视觉角色、恢复侦察员并跳过高峰时段。
- [决策记录](./docs/decisions/ADR-003-v3.2-single-entry-and-trust.md)：3.2 为什么只有一个入口、按仓库信任、以事实判完成。
- [变更日志](./CHANGELOG.md)。v2 的文档与历史保存在 `archive/v2-docs` 分支。

## 开发

```bash
PYTHONUTF8=1 python3 -m unittest discover -s tests -p "test_*.py"
ruff check .
python3 scripts/smoke_plugin_load.py
```

仓库不设托管 CI——推送前请自己在本地跑上面三条命令。它们不覆盖真实 ZCode 宿主内的验收。

## 许可证

MIT
