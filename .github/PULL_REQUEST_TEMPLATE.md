## 关联工单

Refs #<issue-number>

## 变更摘要

<!-- 用简体中文撰写 PR 标题摘要和正文。简要说明本次改动和原因。 -->

## 变更类型

- [ ] `feat` 新功能
- [ ] `fix` 缺陷修复
- [ ] `refactor` 重构
- [ ] `docs` 文档、`GLOSSARY.md` 或 ADR 更新
- [ ] `test` 新增或更新测试
- [ ] `ci` GitHub Actions、模板或构建工具
- [ ] `chore` 维护或依赖更新

## 本地检查

创建或更新草稿 PR 前运行以下检查。若确认失败来自基线或运行环境，记录失败原因和已验证的内容。请求评审前确认所有检查通过。

- [ ] `ruff check .` 通过，无警告或错误
- [ ] `ruff format --check .` 通过
- [ ] `mypy app` 通过
- [ ] `pytest -v --cov=app --cov-report=term-missing` 通过

## 架构、文档与安全检查

- [ ] 如有架构或领域模型变更，已按需更新 `GLOSSARY.md` 或 `docs/adr/`
- [ ] 变更保持向后兼容，或提供幂等的 SQLite 迁移和测试
- [ ] 已确认提交中没有密钥、`.env`、`.env.*`（允许 `.env.example`）、`data/` 或 `private_overlay/` 文件
- [ ] 已确认隔离的 `agy` 子进程环境继续剔除敏感凭据
- [ ] 如有面向用户的行为或配置变更，已更新相关文档（`README.md`、`.env.example`、部署文档）
