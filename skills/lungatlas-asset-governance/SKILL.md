---
name: lungatlas-asset-governance
description: 统计内存中合成图的资产类型、关系规模和待核事项。
---

# 资产治理

LA_ASSET_V1

仅处理任务绑定的合成图快照。不得访问外部档案、影像或请求原文。

1. 调用 asset_register(ticket) 统计输入节点的资产类型。
2. 调用 graph_construct(ticket) 取得宿主已构建的图中节点和关系的数量。
3. 调用 graph_quality_check(ticket) 核对关系两端的节点、档案归属、数据域和待核事项。
4. 每一步均须收到本轮回执。结构检查失败时中止，待核事项保留给人工复查。不得发布术语或写入图谱。
