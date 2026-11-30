# 我的成果支持归档

状态：implemented  
类型：feature  
Owner：backend/zs/modules/workspace/services/deliverables.py

## 问题

用户需要整理网盘「我的成果」的列表，同时继续从来源对话读取生成的文件。

## 决策

### 实现方案

Workspace 在成果记录上保存归档状态。点击成果旁的「归档」会按成果 ID 提交归档，在同一条写入语句中检查当前用户及 Web APP 归属。提交成功后，页面重新读取成果列表。成果列表和文件读取接口只提供未归档成果。对话文件卡片通过来源文件接口继续提供下载。

显式数据库迁移为已有成果设置未归档默认值，部署步骤见[部署与升级](../../../advanced/deployment.md)。文件副本由[对话交付文件自动归集](./2026-11-16-workspace-deliverables.md)管理。

## 替代方案

在磁盘上新增归档目录需要移动文件、更新读取路径并处理部分失败。当前需求由成果记录上的状态满足，归档不涉及文件路径或存储位置。

## 后果

归档状态随成果表一起备份。历史成果升级后进入未归档列表，重复升级保留已设置的归档状态。

## 验证

- `test/integration/api/test_workspace_deliverables_api.py` 经真实 HTTP、PostgreSQL 和文件系统验证归档、身份隔离、归档后的列表和直接读取限制，以及来源文件和成果副本的独立字节。通过已保存成果验证 `4/3` 升级和幂等重跑。
- `test/integration/services/test_workspace_deliverables_schema.py` 验证 `3/3` 升级、未知版本和未版本化表拒绝。
- Chromium 使用独立页面数据验证归档按钮、归档后移出列表以及剩余文件的下载入口。
