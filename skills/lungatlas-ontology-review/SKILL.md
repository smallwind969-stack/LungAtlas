---
name: lungatlas-ontology-review
description: 回放合成术语映射，核对人工确认过的发布或回滚预览。
---

# 术语试算与版本控制

LA_LEX_V1

仅接受后台为当前工程师签发的临时任务票，任务类型取自服务端，不从自由文本推断。

1. 试算时调用 ontology_discover(ticket) 获取候选摘要，再用 ontology_simulate(ticket) 比较同一批合成输入应用映射前后的结果。
2. 发布时须由宿主提供单独的人工确认记录，仅调用 ontology_publish(ticket)。
3. 回滚时须另行确认，仅调用 ontology_rollback(ticket)。
4. 任一步缺少回执、来源已改变或预览结果不一致时中止。公开版仅计算拟变更版本与统计结果，没有写入或发布权限。
