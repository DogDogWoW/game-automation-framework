# 贡献指南

欢迎单独贡献一个版本、一条接口或一个最小复现。先读 [模块边界](AGENTS.md)。从 master 创建功能分支，说明支持范围、输入、可观察结果、失败行为及兼容性。新能力按实际支持情况声明，未知值保留未知。示例用合成数据，清理个人路径和真实运行资料。新版本贡献可以独立于知识服务。请补充能力缺失、构建不匹配和多实例隔离用例。

使用 Python 3.11+ 和 PowerShell 7，在仓库根目录运行以下检查。只运行受影响链路的定向测试，将结果和未验证项写在合并请求中。

```powershell
./scripts/check-repository.ps1
./scripts/check-architecture.ps1
python -B scripts/check_repository.py --self-test
```

提交自有代码采用 [AGPL-3.0-only](LICENSE)。第三方材料附来源、版本和许可说明。
