---
name: game-automation-framework
description: 使用 game-automation 或 MCP 在指定测试实例上组织游戏服务端回归，执行注册行为、固定用例或目标任务，查回运行证据和未决操作。
---

# 游戏自动化验证

验证默认不启动游戏客户端。先用定向测试、Mock 或历史证据检查验收项。用户要求实机验收或必查项依赖真实客户端表现时，说明要观察的结果，在授权内使用隔离实例。报告时区分模拟、历史记录和本次实测。

知识依赖由所选场景的注册项声明。只有任务所需的必需知识缺失时才阻断该任务。可用知识用于理解规则与操作条件，当前实例的行为结果以独立读回为准。

用 `game-automation skill --json` 查看 `data.path`，按需用 `game-automation skill --output <宿主技能父目录>` 导出完整目录。

先在服务端项目根目录运行 `game-automation version --json` 和 `game-automation doctor --json`。已有锁文件时，获准恢复环境后使用 `game-automation sync --locked`。新建 Mock 项目可依次使用 `game-automation init`、`game-automation sync` 和 `game-automation start`。只在明确请求配置测试客户端时使用 `client setup`。

用 `game-automation list_targets` 发现目标，用 `game-automation get_capabilities --schema` 读取请求格式。连接已有 Runtime 时，将 `--endpoint-file <描述文件>` 放在业务子命令前。将选定实例返回的完整 `target` 放入 UTF-8 JSON 请求，按 Schema 补齐参数，再执行 `game-automation get_capabilities --request <请求文件>`。需要追踪所选 Skill 时，在子命令前传入 `--skill-dir` 和本目录的路径。需要 MCP 配置可用 `game-automation mcp config --json`。

验证公开基础原语、高层动作或已公布的版本扩展时，可直接使用 `game-driverctl`。先用 `sessions` 发现，以 `--pid` 或 `--instance` 显式选定管道，用 `ping` 和 `info` 核对实例、构建和能力。DNF 模块用 `biz capabilities` 查看当前绑定，按实际修订、参数和范围选用。保留原生 `actionId`，用 `action.status` 查回原回执，并用独立查询确认效果。管道所属进程变化后重新发现。

需要组合行为、固定回归、目标规划或运行证据时，使用宿主已配置的 `game_automation_*` MCP 工具或 CLI。两种入口访问同一常驻 Runtime。出现接入或审批问题时，查阅 [宿主接入与审批](references/工具与命令行.md#宿主接入与审批)。

1. 用 `game_automation_list_targets` 确认环境和目标实例，再用 `game_automation_get_capabilities` 读取当前构建的所需能力。精简实例列表只用于发现。用 `negotiated` 分区核对实连能力，再按目标参数检查必要的动作、事件和读回。用 `sections` 选择本次需要的行为、用例、目标、观测、诊断或限制，核对相关诊断来源的可用状态和原因。状态修改前确认用户授权的环境和目标，目标、构建或连接变化后重新发现。
2. 已知组合行为用 `game_automation_start_behavior`，有对应固定回归用 `game_automation_start_test`，目标需要规划时才用 `game_automation_start_goal`。从能力响应取得已注册行为、用例或目标的名称、版本和参数。选定场景后按需读取已有场景说明与完成条件。服务端专用回执未配置时，按用例证据要求核对现有状态、事件和日志。
3. 提交时指定 `submission_id` 和目标。取得 RunHandle 后用 `game_automation_get_run` 等待或跟踪。响应丢失时用原 `submission_id` 调用 `game_automation_lookup_submission`，取得 operation ID 后可用 `game_automation_get_operation_trace` 查已有证据。查回为 unknown 时保留未决副作用。只有核对原运行及重做条件后才提交已获授权的重跑，生成新的 `submission_id` 并用 `parent_run_id` 关联原运行。
4. 用户要求停止时调用 `game_automation_cancel_run`，再查询终态、输入清理和效果。启动应答、取消接纳、任务终态及业务通过是不同的判断。
5. 按用例完成契约核对本次运行的新证据。报告目标、版本、执行路径、终态、断言和未决缺口。对失败或不确定结果，按 [验证与调查](references/验证与证据.md) 获取相关证据。

事件游标缺口可以重新建立只读观测，但不能补造本轮事件。事件源丢失时停止写入并退役受影响实例。断线后先查原操作和原订阅，无法确认连续性时保留未知。

Runtime 的写锁只约束其自身接纳的提交。在同一实例串行安排 `game-driverctl`、手动操作和 Runtime 写入，等原动作的回执、独立状态和 Runtime 终态满足下一步的条件后再提交。直接动作使用 `actionId`，Runtime 运行使用 `run_id`。

若缺少所需字段、能力或契约版本不匹配，停止使用受影响的工具并报告缺口。仅支持对话的宿主可分析既有报告。部署运行时、安装宿主配置、选用外部模型和操作共享游戏环境均使用各自已获得的授权。
