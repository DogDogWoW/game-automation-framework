# game-automation-framework

**Game Automation Framework（游戏自动化框架）** 用于游戏服务端开发中的客户端回归测试。开发者可以把重复的操作写成测试用例，通过命令行重复执行，也可以让 AI Agent 连接指定的测试客户端，执行操作并检查结果。

[快速开始](docs/快速开始.md) · [文档导航](docs/文档导航.md) · [接口参考](docs/接口参考/命令行与智能体工具.md) · [架构设计](docs/架构设计/整体架构.md) · [参与开发](CONTRIBUTING.md)

欢迎加入 [Discord 讨论群组](https://discord.gg/R3tbsfaBar)，交流使用经验、反馈问题和讨论开发。

## 项目背景

改完服务端的装备逻辑，往往要重新登录客户端，找到测试角色，检查背包和穿戴栏，换上装备，再切换场景确认结果。修复一个问题后，同样的步骤还得再跑一次。换一个角色或同时测试几个客户端，光是记录每一步在哪个实例上执行、当时看到了什么，就要花不少时间。

[Game Client Driver](https://github.com/DogDogWoW/game-client-driver) 已经能让脚本读取客户端状态、执行动作。我们还需要把这些操作组织成可以重复执行的流程，统一处理等待、取消、断线和结果记录，让下一次回归可以直接复用。

**Framework 负责管理一次测试从提交到结束的全过程。** 开发者定义要验证的行为和预期结果，框架选择目标实例、调用 Driver、检查实际变化，并保留可供排查的运行记录。

## 主要功能

- **行为与测试用例**　执行单个行为，或将多个步骤组织为固定回归用例。相同的输入和断言可以重复使用。
- **目标任务**　按规则执行已注册的目标，也可以配置模型参与规划。运行时核对当前实例的能力、参数和执行条件。
- **多实例隔离**　按环境和客户端实例路由请求。各次运行有独立标识，可以分别查询、取消和核对结果。
- **结果与诊断**　关联动作回执、状态读回、日志和运行资料。提交响应丢失时，可以用原提交标识查回任务。
- **AI Agent 接入**　CLI 和 MCP 连接同一个常驻 Runtime。Agent 可以发现目标、调用行为、运行用例和读取证据。
- **多版本扩展**　公共场景可以复用，版本差异由对应适配器处理。新游戏也可以注册自己的游戏包和通信后端。

## 使用场景

### 服务端改动后的回归测试

以一次换装回归为例。通过同一个测试角色和相同的初始装备，可以分别在修改前后执行以下流程。

| 步骤 | 要检查的内容 |
| --- | --- |
| 选择目标 | 确认环境、客户端实例、构建及该实例支持的行为 |
| 准备基线 | 读取角色、背包来源格和当前穿戴栏，核对两个位置的物品 |
| 提交换装 | 传入预期物品和位置，保留提交标识与运行标识 |
| 检查结果 | 再次读取两个位置，确认实际交换结果。需要验证持久化时，另行核对服务端记录 |
| 排查失败 | 结合运行结果、动作回执和后续观测，区分条件不足、执行失败与结果无法确认 |

雾神版本提供了[背包读取、装备穿戴和目标任务](docs/版本适配/S9A5/接入指南.md)。初次体验可以先运行下面的 Mock 示例，验证背包窗口的打开、关闭和复位。

### 让 AI Agent 操作测试客户端

在已配置 MCP 或具备本地命令执行能力的开发环境中，可以给 Agent 一条具体的验证任务。

> 对指定的 Mock 实例做一次背包窗口回归。先确认角色已经进城且背包关闭，再打开背包，独立读取窗口确认它可见。最后关闭背包并确认恢复初始状态。把两次运行的标识和实际读数发给我。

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
| `automation-knowledge-system` | 管理带来源和适用范围的知识 | 按任务查阅规则、版本差异和操作条件 |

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
| [S9A5 · 雾神版本](docs/版本适配/S9A5/接入指南.md) | 角色、背包、穿戴、任务、副本等场景 | 版本工厂和模拟场景测试。候选插件已在隔离客户端完成只读联测，业务动作未做实机验收 |
| [Mock](docs/快速开始.md) | 在本机练习目标发现、行为提交、结果查询和复位 | 使用配套 Driver 的模拟实例联调 |
| [Signal Garden · 信号花园](docs/使用指南/信号花园.md) | 独立游戏包与本机 TCP 后端示例 | 验证灯光控制和状态读回 |

Driver 与 Framework 的适配范围分别维护。接入其他版本前，需要确认 Framework 已安装相应的版本包，并检查当前目标返回的能力。

## 快速开始

使用 Windows x64 和 Python 3.11。项目正式发布到 PyPI 且首个 Mock 推荐配套通过验收后，在测试项目目录执行以下命令。

```powershell
python -m pip install game-automation-framework
game-automation init
game-automation sync
game-automation doctor
game-automation start
game-automation list_targets
game-automation stop
```

默认环境只需要 Framework、预编译 Driver CLI 和 Mock。知识服务可按项目启用。当前发布候选可通过[离线产物](docs/使用指南/组件安装与更新.md#离线候选演练)演练安装。连接真实测试副本时，参阅[雾神版本接入](docs/版本适配/S9A5/接入指南.md)。

[快速开始](docs/快速开始.md) · [项目环境与组件更新](docs/使用指南/组件安装与更新.md) · [接入 Agent](docs/使用指南/智能体接入.md)

## Agent Skill

安装包内附[中文 Skill](skills/game-automation-framework/SKILL.md)，供 Agent 进行目标发现、回归执行和证据核对。以下命令先显示内置路径，再导出到支持项目级技能的宿主目录。

```powershell
game-automation skill
game-automation skill --output .agents/skills
```

可以把 `.agents/skills` 换成宿主使用的父目录。导出会创建 `game-automation-framework` 子目录，遇到同名但内容不同的文件时停止。安装 Python 包本身不会更改宿主配置。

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
