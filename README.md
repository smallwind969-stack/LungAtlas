# 肺见 LungAtlas · 医疗档案检索与会诊问答

医生查完一份 CT 报告，接着问「那次的体征怎么样？」。如果按时间倒序取第一条，可能会把另一次就诊的记录带进来。肺见先在医生获授权的档案内找到上一轮引用，再查同一天或同一次就诊的记录。**旧引用已经失效，就停下来，不拿最新记录补位。** [查看这个用例](tests/test_chart.py#L193)

我在华为 ICT 大赛创新赛中担任队长，带领 3 人团队开发院内档案检索原型，主导系统架构和多智能体编排。我负责把医生、管理员和工程师三端的授权规则落实到工具调用和答复发送两个环节。

[离线复现](#run) · [我的实现](#design) · [工具分工](#tools) · [异常测试](#tests) · [影像复核项目「明鉴智析」](https://github.com/smallwind969-stack/MingJian-CT)

![离线会诊回放。平台改写原文返回 409，发送前撤销再恢复权限返回 403，两次响应正文均为空。](docs/consult.png)

*上图根据 [FastAPI 回放程序](lungatlas/replay.py#L16) 的实际输出排版。用颜色标签代替档案正文，离线模拟 Nexent 的调度和流式响应。*

<a id="design"></a>
## 我设计和实现的部分

### 1. 让工具只读到这次查询允许的材料

管理员签发一次性档案凭证。医生兑换凭证后，会话只能打开一份档案，换档会让旧句柄失效。两个人同时兑换同一凭证时，SQLite 用 `BEGIN IMMEDIATE` 串行处理，成功的一方会清空凭证摘要。[签发和兑换](lungatlas/grants.py#L46-L91) · [并发兑换测试](tests/test_access.py#L85)

档案凭证和会诊任务票据分开使用。前者决定能看哪份档案，后者只允许执行一轮问答。宿主把已授权的文档集合交给控制器，控制器保存内容摘要，签发有效期 135 秒的随机票据。发给 Nexent 的首条会诊指令只带票据和固定指令，不含病历、原始问题或登录凭证。读取、选文返回和最终交付时都要重新核验会话、档案授权和摘要。[任务生命周期](lungatlas/server.py#L49-L76) · [请求构造](lungatlas/bridge.py#L10)

### 2. 把「工具执行过」和「这段文字可以展示」分开核对

| 阶段 | 我在服务端做的检查 | 代码 |
| --- | --- | --- |
| 定位记录 | 日期、检查类别和上一轮引用能确定范围时，按条件取记录。开放问题交给本地选文器，JSON Schema 只允许返回候选集合中至多 4 个文档键。 | [范围筛选](lungatlas/answers.py#L33) · [选文约束](lungatlas/answers.py#L104) |
| 执行工具 | 控制器要求先读取、再核验。回执摘要包含本轮票据、工具名、结果和此前回执。上一步缺失，或拿另一轮的回执来续跑，都会被拒绝。 | [步骤与回执](lungatlas/server.py#L78-L131) |
| 取得原文 | 服务端复查返回结构、引用键和文档快照，按键拼接原文。选文器额外返回的自由文本会导致核验失败。 | [原文提取](lungatlas/answers.py#L144) |
| 发送答复 | FastAPI 对接的内部适配器暂存平台的 `final_answer` 分片。流结束后校验完成标记，去除外层空白后逐字比对正文。通过才返回结果并注销票据。 | [流式接收](lungatlas/bridge.py#L17-L48) · [最终比对](lungatlas/server.py#L133-L145) |

这里放弃了医生端逐字显示的体验。即使第一段看起来正确，最后一段也可能被改写，或者平台在末尾才报错。等整段核验完成，可以在发送前拦下这两种情况。**核验能确认文字来自指定快照，选中的材料是否恰好回答了问题仍需人工判断。**

### 3. 处理查询中途撤权又恢复的情况

只检查岗位当前是否启用，会漏掉请求执行期间发生的权限变化。我为每个岗位维护独立的授权版本。重新启用时生成新版本，旧会话即使还没过期也不能继续使用。FastAPI 中间件在业务处理前后各查一次，发送前发现版本变化就丢弃正文。

[并发测试](tests/test_access.py#L13-L51)用两个事件暂停并恢复一个正在执行的请求。旧请求返回 **403，正文为空**，旧会话再次访问返回 401。工程师会话检查仍返回 204。医生重新登录并获授权后可再次查询。[岗位版本](lungatlas/role_access.py#L7) · [发送前检查](lungatlas/role_access.py#L59)

<a id="tools"></a>
## 三个智能体怎样分工

Nexent 提供智能体运行环境，FastMCP 负责工具注册。我们编写了下列 4 份 Skill 和 13 个工具处理函数。三个角色分别注册工具，业务端再按任务类型限定执行顺序。公开版保留了[会诊注册](lungatlas/server.py#L148)、[更新与治理注册](lungatlas/operations.py#L262)以及[进程内工具隔离测试](tests/test_operations.py#L138)。

| 入口 | Skill 与工具数 | 服务端处理 |
| --- | --- | --- |
| 医生 · 会诊问答 | [档案问答](skills/lungatlas-chart-qa/SKILL.md) · 2 | 读取快照并核验引用。工具返回文档键、摘要和回执。 |
| 管理员 · 资料更新 | [更新送审](skills/lungatlas-update-review/SKILL.md) · 4 | 读取文件、解析候选、比对版本、准备送审。不能修改生效目录。 |
| 工程师 · 数据治理 | [资产检查](skills/lungatlas-asset-governance/SKILL.md) · 3 | 对宿主提供的合成图统计资产，检查重复节点和跨档案连边。 |
| 工程师 · 数据治理 | [术语试算](skills/lungatlas-ontology-review/SKILL.md) · 4 | 回放同一批输入，核对人工确认时的版本和结果。公开版只返回发布或回滚预览。 |

资料送审也需要防止提交过期结果。我们在[解析文档](lungatlas/update_readers.py#L154)时记录来源位置，先按字段和原句提取关系，再交给[冲突检查](lungatlas/knowledge_updates.py#L83)过滤重复、冲突和循环。送审前[重新计算清单摘要并核对文件指纹](lungatlas/operations.py#L126)。比对后目录版本发生变化，整批暂停，留给工程师重新审核。

<a id="run"></a>
## 离线复现

在仓库根目录打开 PowerShell，使用 Python 3.10。第一条命令只用标准库，无需账号、密钥或模型。

```powershell
py -3.10 -m lungatlas.demo
```

预期选中标签 `B`，`old_request_blocked`、`engineer_session_valid` 和 `new_doctor_session_valid` 都为 `true`。要复现上图的 HTTP 请求和完整测试，继续运行以下命令。

```powershell
py -3.10 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m lungatlas.replay
.\.venv\Scripts\python.exe -m pytest -q
```

<a id="tests"></a>
### 可以直接复查的失败场景

- [另一轮回执、跳步与重复调用](tests/test_chart.py#L43)和[回复结束后又收到错误](tests/test_chart.py#L125)。
- [选文越界、档案改动、授权撤回和超时](tests/test_chart.py#L84-L112)。
- [送审时版本被改动](tests/test_operations.py#L47)、[跨档案连边](tests/test_operations.py#L71)和[术语预览失效](tests/test_operations.py#L85)。

### 公开范围

这里发布的是从团队交付版拆出的服务端代码、适配器和合成回放。示例用进程内策略代替实际身份系统，用临时 SQLite 库保存凭证状态，退出后清理。未包含三端完整界面、实际档案、图谱底库、模型、平台配置和部署记录。

票据本身具有访问能力，已核验的答复也会经过平台。只在受信环境用合成数据做实验，勿把内部适配器直接挂到公网或上传真实档案。本项目用于检索与来源核对，不提供诊疗建议。
