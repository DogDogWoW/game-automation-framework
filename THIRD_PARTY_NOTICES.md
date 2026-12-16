# 第三方材料

自有代码采用 [GNU AGPL 第三版](LICENSE)，SPDX 标识为 AGPL-3.0-only。下列外部依赖及其传递依赖保留原许可，源码发行不包含其二进制。再分发前核对锁定版本及随包声明。

游戏、客户端、宿主、商标、归档、运行数据及其权利归各自权利人。使用者自行准备有权使用的配套。仓库不包含这些资产。

运行依赖以 pyproject.toml 和 [锁文件](requirements.lock) 为准。包含 HTTPX、jsonschema、MCP、Starlette、Uvicorn；测试依赖 pytest、pywin32。各依赖许可与版权信息保留在其安装包的元数据中。

## 锁定依赖

下表按已安装发行包元数据中的许可表达式或分类汇总。完整版权与许可条款以各发行包附带的原文为准。

| 许可声明 | 依赖与版本 |
| --- | --- |
| Apache-2.0 | `python-multipart==0.0.34` |
| Apache-2.0 OR BSD-2-Clause | `packaging==26.4` |
| Apache-2.0 OR BSD-3-Clause | `cryptography==51.0.1` |
| BSD License | `httpx==0.28.1` |
| BSD-3-Clause | `click==8.5.1`、`httpcore==1.0.9`、`idna==3.21`、`pycparser==3.12`、`python-dotenv==1.2.4`、`sse-starlette==3.7.1`、`starlette==1.10.0`、`uvicorn==0.56.0` |
| MIT | `annotated-types==0.8.0`、`anyio==4.16.0`、`attrs==26.1.0`、`httpx-sse==0.4.3`、`jsonschema==4.26.0`、`jsonschema-specifications==2025.9.1`、`pydantic==2.14.4`、`pydantic-settings==2.16.4`、`pydantic_core==2.50.5`、`PyJWT==2.15.1`、`referencing==0.37.0`、`rpds-py==2026.9.1`、`typing-inspection==0.4.5` |
| MIT License | `h11==0.16.0`、`mcp==1.26.0` |
| MIT-0 | `cffi==2.1.1` |
| Mozilla Public License 2.0 (MPL 2.0) | `certifi==2026.11.20` |
| PSF-2.0 | `typing_extensions==4.16.0` |
| Python Software Foundation License | `pywin32==311` |
