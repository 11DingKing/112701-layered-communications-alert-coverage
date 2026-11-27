# 跨县通信告警的规则换版和证据覆盖

覆盖给出模拟区间。授权版本、观察时间和实际启用时间分开。 资料均为本地合成记录。

以 Python 3.11.2 运行，无第三方依赖。`records/` 中的 `policy`、`coverage`、`deployment` 对应独立来源。每份材料是 JSON 对象数组，`id` 在同一来源内唯一。报告和观察的时间以各原始记录给出的字段为准。

```sh
python3 -m unittest -v
python3 records_view.py
python3 acceptance.py
```

资料入口列出来源、记录标识及条数。通过 `--source` 指定来源，`--offset` 和 `--limit` 限定读取的位置与数量。`--records` 可指定同样结构的其他资料目录。

## 验收服务

`acceptance.py` 只读取本地合成记录，不接收真实流量。`--records` 同样可指向别的资料目录。

```sh
python3 acceptance.py                     # 总览：各区域当前规则、事件去重、换版决定
python3 acceptance.py --region b          # 单区域审计
python3 acceptance.py --readiness b:rule-new
python3 acceptance.py --approve b:rule-new --confirm b:rule-new \
    --receipt b:rule-new:40               # 值班台提交批准、核实、登记回执
```

### 材料字段

`policy` 中带 `applies` 的是规则，带 `state` 的是区域批准：

- 规则：`unit` 为 `device`（按单设备确认）或 `service`（按服务口径确认），`protected` 是受保护的通信业务范围，`scope: "migration"` 标记待换版本，`supersedes` 可指明被取代的规则。
- 批准：`region`、`revision`、`state`（`submitted` / `confirmed` / `rejected`）。

`deployment` 中带 `accepted` 或 `effective` 的是回执，其余是已发出的告警：

- 回执：`region`、`revision`、`accepted`、`effective`（实际启用时间，未启用为 `null`）。
- 告警：`region`、`event`、`revision`（登记依据）、`scope`（业务范围）、`detected`（设备）、`interval`、`recorded`，`point` 可标观察点。

`coverage` 中带 `cover` 的是观察样本，其余是告警通知：

- 观察样本：`region`、`service`、`interval`、`cover`（`full` / `partial` / `unknown`）、`reason`、`received`。
- 告警通知：`region`、`event`、`service`、`interval`、`action`（`confirm` / `unknown`）、`reason`。

### 判定口径

- **实际启用**以“已核实批准 + 已接受回执 + 实际启用时间”三者同时满足为准；只有批准或只有排队回执的点，继续按既有规则工作。`effective` 之后的时间点按当时的规则解释。
- **旧依据不改名**：已发出的告警保留登记时的规则，后到的记录也按当时生效的规则归因；无法判定时间的记录保持未知。
- **事件只计一次**：县网与市端各留一条时，只有事件、设备、规则依据相容且区间重叠、且确实来自不同观察点的记录才作为副本去掉；依据冲突或缺一段的记录保留为互补线索，但同一事件仍只计一次。
- **未知不等于正常**：无记录的空段和 `unknown` 样本都算未知，原因分为 `device-not-emitted`（设备暂未发出）、`collection-missing`（采集缺失）、`awaiting-confirmation`（尚待确认）。覆盖样本的结论优先于由告警通知推断的“已收到”。
- **换版验收**：逐区域检查待启用规则各保护范围的告警与覆盖。保护区域失去观察能力时给出 `hold`、暂缓下一批启用并附维护线索；其它业务只要有合法记录就照常审计。
