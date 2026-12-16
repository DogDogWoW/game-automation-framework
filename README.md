# game-automation-framework

**Game Automation Framework** 用于在开发游戏服务端时，通过配套客户端执行回归测试。一个 CLI 管理测试环境、连接客户端、运行用例并保留结果，也能把同一套工具交给 AI Agent 调用。

[PyPI 安装包](https://pypi.org/project/game-automation-framework/) · [GitHub 发行页](https://github.com/DogDogWoW/game-automation-framework/releases/latest) · [第一次运行](docs/快速开始.md) · [雾神接入](docs/版本适配/S9A5/接入指南.md) · [Agent 接入](docs/使用指南/智能体接入.md)

[文档导航](docs/文档导航.md) · [安装与更新](docs/使用指南/组件安装与更新.md) · [接口参考](docs/接口参考/命令行与智能体工具.md) · [架构设计](docs/架构设计/整体架构.md) · [参与开发](CONTRIBUTING.md)

欢迎加入 [Discord 讨论群组](https://discord.gg/R3tbsfaBar)，交流使用经验、反馈问题和讨论开发。

## 快速开始

改完服务端代码后，最费时间的往往是反复进入相同场景、操作同一组控件、比对改动前后的读数。Framework 把这些步骤组织成能重复执行的任务。开发者准备测试数据和预期结果，脚本或 Agent 选择客户端，执行任务，再核对实际状态。

在 Windows x64 上使用 Python 3.11 和 PowerShell 7。在一个新的回归项目目录中执行以下命令。已有激活的独立 Python 环境时可跳过前两行。

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install game-automation-framework
game-automation init
game-automation sync
game-automation start
game-automation list_targets
```

默认项目使用 Mock。`sync` 从[推荐清单](https://github.com/DogDogWoW/game-automation-framework/blob/catalog/index.json)下载预编译 Driver CLI 和模拟程序。看到 `data.targets` 中的 `target.environment_id` 为 `mock`，说明 Runtime 已连接模拟实例。可以继续试用下面的 Agent 流程，结束后执行 `game-automation stop`。

这一步无需真实客户端、Rust、模型密钥或知识服务。要检查服务端改动，继续接入连接到测试服的客户端。

## 接入雾神客户端

在另一个空项目目录使用同一个已激活的 Python 环境。准备带匹配 GameNative（SPV1）宿主的 Windows x64 测试副本，先关闭副本，再执行以下命令。

```powershell
game-automation init --game dnf --version S9A5
game-automation sync
$clientDir = Read-Host '输入隔离测试副本的目录'
game-automation client add s9a5 --path $clientDir
game-automation client setup s9a5
```

`sync` 只准备项目组件，`client setup` 才会备份副本配置并安装插件。现在按原有方式启动这份副本，连接测试服，回到项目目录执行以下命令。

```powershell
game-automation start
game-automation doctor
game-automation list_targets
```

确认目标为 `s9a5` 并核对实例和构建。正式插件已通过[八项实机只读验收](https://github.com/DogDogWoW/game-automation-framework/actions/runs/49781684519)。要验证角色、装备或仓储逻辑，仍需准备对应测试数据并检查实际结果。副本恢复、权限和多实例排查见[雾神接入指南](docs/版本适配/S9A5/接入指南.md)。

## 接入 Agent

在已启动的项目中，按宿主支持的方式选择入口。

| 入口 | 使用方法 |
| --- | --- |
| 本地命令行 | 让 Agent 在项目目录调用 `game-automation`。先执行 `list_targets` 和 `get_capabilities`，再决定能运行什么 |
| 项目 Skill | 执行 `game-automation skill --output .agents/skills`，让宿主加载导出的[操作说明](skills/game-automation-framework/SKILL.md) |
| MCP | 执行 `game-automation mcp config --json`，按[接入指南](docs/使用指南/智能体接入.md)将 `data.mcpServers` 合并到宿主配置 |

可以先给 Agent 一次只读任务。

> 只查看当前项目的雾神测试实例。先核对实例和接口能力，判断是否具备检查背包的条件。列出当前可读字段、还需要准备的测试数据和未覆盖项。不要登录、选角或移动物品。

需要 Agent 先查阅接口和版本知识时，首次同步改用 `game-automation sync --with knowledge`。已运行的项目先 `stop`，同步后再 `start`。知识服务可以独立更新，具体操作见[知识服务接入](docs/使用指南/知识服务接入.md)。

## 服务端回归示例

以一次换装回归为例。通过同一个测试角色和相同的初始装备，可以分别在修改前后执行以下流程。

| 步骤 | 要检查的内容 |
| --- | --- |
| 选择目标 | 确认环境、客户端实例、构建及该实例支持的行为 |
| 准备基线 | 读取角色、背包来源格和当前穿戴栏，核对两个位置的物品 |
| 提交换装 | 传入预期物品和位置，保留提交标识与运行标识 |
| 检查结果 | 再次读取两个位置，确认实际交换结果。需要验证持久化时，另行核对服务端记录 |
| 排查失败 | 结合运行结果、动作回执和后续观测，区分条件不足、执行失败与结果无法确认 |

雾神版本提供了[背包读取、装备穿戴和目标任务](docs/版本适配/S9A5/接入指南.md)。初次体验可以先用 [Mock](docs/快速开始.md) 练习读取场景，再用[信号花园](docs/使用指南/信号花园.md)跑通一次从提交到复核的完整任务。

```mermaid
flowchart LR
    A["开发者修改服务端"] --> B["部署到测试环境"]
    B --> C["脚本或 Agent 选择实例"]
    C --> D["Framework 运行用例"]
    D --> E["通过 Driver 读取实际变化"]
    E --> F{"符合预期？"}
    F -->|是| G["记录回归结果"]
    F -->|否或无法判断| H["查看回执、日志与读数"]
    H --> A
```

Agent 可以直接提交已注册的行为。运行固定流程无需为 Framework 配置模型服务。涉及知识或模型的任务按各自的声明准备依赖，详见 [Agent 接入](docs/使用指南/智能体接入.md)。

## 整体架构

```mermaid
flowchart TB
    Caller["开发者 / 脚本 / AI Agent"] -->|CLI 或 MCP| Runtime
    subgraph F["game-automation-framework · 本仓库"]
        Runtime["Runtime 任务执行与恢复"] --> Scenes["行为、用例与目标"]
        Scenes --> Ports["客户端适配与通信"]
        Runtime --> Planner["Planner 规则与模型规划"]
    end
    Planner -.->|可选| Model["模型服务"]
    Runtime -.->|按任务查询| K["automation-knowledge-system<br/>知识检索与治理"]
    Ports -->|Agent API| D["game-client-driver<br/>客户端驱动"]
    D --> Client["测试客户端"]
    D --> Mock["模拟客户端 Mock"]
    Client <-->|游戏通信| Server["待测游戏服务端"]
```

| 仓库 | 职责 | 适用场景 |
| --- | --- | --- |
| [`game-client-driver`](https://github.com/DogDogWoW/game-client-driver) | 提供实例连接、状态、事件、动作及版本适配 | 单独检查一个面板、一条动作或一项客户端读数 |
| **`game-automation-framework`** | 管理任务、场景、目标规划、取消与运行证据 | 重跑一组步骤，判断业务结果，或向 Agent 提供工具 |
| [`automation-knowledge-system`](https://github.com/DogDogWoW/automation-knowledge-system) | 管理带来源和适用范围的知识 | 按任务查阅规则、版本差异和操作条件 |

三个仓库可以分开维护。Framework 通过公开接口连接 Driver，知识服务通过 HTTP 接口按需接入，三个项目无需使用相同的发行版本。客户端是否发生预期变化，由本次运行取得的证据判断。

## Framework 内部架构

```mermaid
flowchart TB
    CLI["game-automation"] --> Service["本机 Runtime 服务"]
    MCP["game-automation-mcp"] --> Service
    Service --> R["Runtime<br/>提交、调度、取消、恢复"]
    R --> Registry["Registry<br/>行为 / 测试 / 目标"]
    R --> Plan["Planner<br/>规则或模型候选"]
    Plan --> R
    Registry --> Game["游戏包<br/>公共场景与版本适配"]
    Game --> Execution["Execution 与公开端口"]
    Execution --> Backend["通信后端<br/>命名管道 / 本机 TCP"]
    R --> Evidence["运行记录与诊断"]
    Execution --> Evidence
```

上图表示任务执行时的调用关系。启动时由 `bootstrap` 根据配置装配游戏包、后端及可选服务。业务场景通过公开端口操作客户端。不同模块的依赖方向见[整体架构与模块职责](docs/架构设计/整体架构.md)。

## 当前适配范围

| 适配 | 用途 | 验证范围 |
| --- | --- | --- |
| [S9A5 · 雾神版本](docs/版本适配/S9A5/接入指南.md) | 角色、背包、穿戴、任务、副本等场景 | 版本工厂和模拟场景测试。正式插件已通过隔离实机只读验收，业务动作未做实机验收 |
| [Mock](docs/快速开始.md) | 在本机练习目标发现、行为提交、结果查询和复位 | 使用配套 Driver 的模拟实例联调 |
| [Signal Garden · 信号花园](docs/使用指南/信号花园.md) | 独立游戏包与本机 TCP 后端示例 | 验证灯光控制和状态读回 |

Driver 与 Framework 的适配范围分别维护。接入其他版本前，需要确认 Framework 已安装相应的版本包，并检查当前目标返回的能力。

## 多版本扩展与后续计划

我们希望熟悉不同版本的开发者可以在同一套接口下维护各自的适配。只要一个场景的业务目标和验证方式相同，就可以共享用例，把版本间的字段、能力和操作差异留在版本包中。

- 先增加可独立验证的版本适配，再按需要补充业务场景和知识。
- 将反复手动执行的检查整理为固定用例，记录前置条件、完成判据和复位步骤。
- 通过不同实例和虚构版本的测试，持续检查路由、状态和运行记录是否隔离。

欢迎从一个可复现的问题、一条用例或一项版本能力开始。具体步骤见[新版本与新游戏接入](docs/扩展开发/新版本与新游戏接入.md)。

## 参与开发

[贡献指南](CONTRIBUTING.md) · [开发约定](AGENTS.md) · [源码构建与回归示例](docs/扩展开发/源码构建与回归示例.md) · [检查与知识导出](docs/测试与诊断/检查与知识导出.md) · [安全报告](SECURITY.md)

## 开源许可

本项目自有代码采用 [AGPL-3.0-only](LICENSE) 许可证。第三方依赖及相关材料遵循各自的许可协议，详见[第三方声明](THIRD_PARTY_NOTICES.md)。

本仓库不分发游戏客户端、宿主程序、游戏资源、模型权重或运行数据。请仅在有权使用的开发和测试环境中运行。
