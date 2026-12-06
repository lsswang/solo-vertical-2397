# 演练链：可核查的归档与退款线

为预约市场实现一条可核查的归档与退款线：公开登记每批回执，用有序 Merkle 根
承诺；归档点可按原序号出具凭据，也可给出覆盖该店当期全部记录的**可验证区间**；
退款柜凭回执或**完整否定依据**发放真退款，对证据未知的预约留单，已履约的不退。
纯 Python 标准库，无第三方依赖。

## 快速开始

```bash
# C0 worktree 中的换班复核（原失败回归现已通过）
python3 known_issues/closed_order_readback.py -v   # 2 项：已结单回查 + 未决接续

# 真实跑一遍 C0 换班、领件前置证明、柜存检点、纠错、传送带与签领
python3 run_pickup_review.py                       # 24 项检查，写 artifacts/ JSON 审计记录

python3 acceptance.py                              # 13 个场景、46 项检查，端到端
python3 -m unittest discover -s tests -v           # 32 个单元测试（含 14 个取件柜测试）
```

C0 是本仓的独立 Git worktree（分支 `C0`，路径 `/workspace/C0`）。所有新增取件
逻辑和回归修复都在该 worktree 中完成；主工作区仍保留起始快照作为对照。

## 核心模型

| 概念 | 代码 | 说明 |
|------|------|------|
| 回执 | `model.Receipt` | 店号、序号、类别(sale/cancel/void)、工单号、付款人、订金、时刻。哈希叶子。 |
| 批头 | `model.BatchHeader` | 起止序号、有序回执根、承诺时刻、有效业务地址、版本。公开仅此。 |
| 归档点 | `archive.Archive` | 持有回执；按批承诺；可出具 inclusion / interval 凭据；版本化快照。 |
| 可验证区间 | `model.IntervalProof` | 每个被覆盖序号逐一出证，供下游审阅完整内容。 |
| 覆盖 | `coverage.Coverage` | 合并可证连续段；按店过滤；标注断档。 |
| 退款柜 | `refund.decide` | 出具判定：退款 / 留账 / 待定 / 已退。 |
| 退款账户 | `model.RefundAccount` | 付款人、可撤销类别、已退金额、支付回执。 |
| 柜员 | `orchestrate.Teller` | 持有可信根，接受工单号查询，跨批组装覆盖，换班交接；保留已结单回查索引。 |
| 换班回查 | `orchestrate.answer_after_close` | 未决单返回同一 `PENDING`；已结单按原工单号返回原 `REFUND/PAID` 结果与原支付回执。 |
| 领件前置证明 | `pickup.PickupClearanceCertificate` | 联合可信 Merkle 完结证据、原标本序列号、同型型号和仍需补入登记的理由；可独立验哈希与证明。 |
| 取件柜 | `pickup.PickupCabinet` | 精确序列号保管、格位、同型检点、代领时限、传送带、事件链、当天柜存复核与一次性签领。 |

## 判定规则（`refund.decide`）

按顺序短路：

1. **订金类别不可撤销** → `HOLD`，不退。
2. **无可信覆盖**（原始回执取不到且无可验证区间）→ `PENDING`，缺 来范围全窗。
3. **覆盖属于别的店** → `PENDING`（作用域不匹配，不能替本店作结）。
4. **窗口内有断档**（承诺缺中间序号 / 原始回执取不到）→ `PENDING`，把未覆盖区间
   **明确交给下游**，绝不记为「没查到」。
5. **本工单存在已履约成交** → `HOLD`，原请求留账不退。
6. **本工单存在取消回执**（可撤销订金）→ 发出真退款 `REFUND`；若余额已退光则
   `PAID`，幂等回放原支付结果。
7. **完整否定依据**：本店记录在目标两侧夹住、且窗口内无本工单成交 → `REFUND`。
8. 其余 → `PENDING`。

## 题目场景映射（对照 `acceptance.py`）

- **11/12/13，X 取消押 6，全退** → 场景 2。
- **只把 12 改为此前未揭开的真实成交，更新根并重验，原请求留账不退** → 场景 4、5。
  `Archive.amend_receipt` 发布新版本；旧版本凭据仍可在旧根下复查。已退款账户再查
  得 `HOLD`（履约），未退款账户也不退。
- **恢复取消记录，仅余额改为已退六，重查得原支付结果** → 场景 6（`PAID`）。
- **12 取不到且旧同步索引称没成交** → 场景 7。`withhold` 使该位不可证，断档如实
  上报；`SyncIndex` 仅作提示，绝不覆盖可验证区间；别的店的相邻记录不能填补本店缺口。
- **跨批补入关闭缺口** → 场景 8（营业时闭合），场景 9（关库仍缺一段 → 可查 `PENDING`）。
- **完整否定依据** → 场景 10；错店覆盖不能作结。
- **换班两次请求、晚到资料改变可答复范围** → 场景 11、12。`handover` 继承可信根与
  未决请求；晚到补入后由 `PENDING` 转为真退款。
- **公开承诺缺中间序号** → 场景 13。

## C0 换班取件线：结清旧单如何交出原标本

`known_issues/closed_order_readback.py` 暴露的问题是：已完成的 `REFUND` 在
`Teller.query` 后会离开 `_open_requests`，旧版 `answer_after_close(handover(...), WO-X)`
因此只能看到未决队列，把真实已结单误报成 `None`。C0 修复没有复制第二套账，而是在
`Teller` 上增加随 `handover` 复制的 `_closed_readback` 与 `_readback_history`：

- `PENDING` 仍留在开放请求表，换班后返回同一个未决判定，并可被晚到补入继续推进；
- `REFUND/PAID/HOLD` 等终态按原工单号进入结单回查表，换班后返回**同一个 Decision 和
  PaymentReceipt**，不会再发一笔退款；
- `answer_after_close` 先看未决，再看结单回查，正好同时满足回归的两个用例。

物理取件另起 `rehearsal_ledger/pickup.py`，但不把「账已结清」等同于「可把任意同额
手表交给申请者」。身份键是 `(model, serial)`，不是工单号金额或型号：

1. **旧账证端发前置证明**：`PickupClearanceIssuer` 从第二班 Teller 取 `WO-X` 的终态
   结果，重新取 seq 12 的 inclusion proof 并对可信根校验；证书绑定 Bob 的原支付回执、
   `SN-2397-0012` / `Chronos-2397` 和 `SpecimenRegistration.reason`
   （晚到盘点纠错与纸签登记仍需补入）。`verify_clearance` 重算证书哈希、Merkle 证明、
   付款哈希和所有跨对象绑定；证书只是领件前置，不是放行凭证。
2. **柜岗真实改变状态**：`PickupCabinet` 的每个动作都向 hash-chained `EventLog`
   追加事件，并更新物件/格位/传送带投影：`stored → on_conveyor → ready_at_pickup →
   released`；错扫可记录 `pickup_denied`，纠错后的错配物件可进入 `quarantined` 再
   `ready_at_pickup` 到正确权利人的格位。
3. **同型检点、代领时限、传送带**：`inventory_check` 按型号统计同型物件并逐序列号
   出扫描行；`ProxyAuthorization` 校验时间窗、工单号、授权序列号和代理人；
   `ConveyorBelt` 与 `DeliveryPromise` 组成可接传送带，`execute_delivery_promise`
   对同一 action 只执行一次，重复调用返回 `already_executed=True`。
4. **实跑序列**（`run_pickup_review.py`，24 项断言）：
   - 柜班交接记录 `CAB-HO-C0`：只把封好 Bob 原表的 `L-01` 作为可保格位带入第二班，
     `BOX-02` 的待确认纸签被显式列为 `pending_label_locations`；
   - 早班真实查询 `WO-X` 得 `REFUND/6`，交接后第二班按原号查到原支付；
   - 另一条 withheld lane 保持 `PENDING ((12,12),)`，交接后用 `B-late-c0` 补入并转为
     `REFUND/6`；
   - 柜内有三只同型表：Bob 的 `SN-2397-0012`（L-01 封好）、Carol 箱签待确认的
     `SN-2397-0013`、Dana 的同额 `SN-2397-0014`（纸签曾串到 WO-X，已预备给 Dana）；
   - 用 Bob 证书扫 `SN-2397-0014` 被精确序列号规则拒绝，事件中明确记录
     `model_match=true` 且 `same_settlement_amount=true`；
   - 晚到盘点纠错 `CORR-C0-01/02` 只追加新事件；`REM-C0-01` 隔离并把
     `SN-2397-0014` 恢复到 Dana 的 `TRAY-DANA`；
   - 取件当天 `CHECK-PICKUP-DAY-1000` 实扫柜存后，Mia 持有效代理 `PROXY-MIA`
     和一次性传送带动作 `DEL-C0-WO-X-0012` 签领 `SN-2397-0012`；
   - 重复签领返回同一张 `ReleaseReceipt`，交付事件只有一条；旧证书、旧 Decision、
     旧 PaymentReceipt 哈希和对象身份均不变。

C0 自选的实现路线是 **取件当天查实际柜存再签领用**（Route B）。受限带走凭件路线的
核心对象也保留在同一模块的证书/事件模型中，但本次实跑没有用「复核完结即放行」替代
当天柜存核对。配错对象后的善后全部通过新的 `InventoryCorrection`、
`RemediationRecord`、柜位和事件完成；代码不会回写或篡改旧账证、旧证书或旧支付凭证。
完整机器可读记录见 `artifacts/c0_pickup_review_transcript.json`。

## 设计要点

- **只信根，不信归档**：`verify_proof` 先用公开批头根校验；回执叶子由披露内容重新
  哈希，调包的「成交回执」无法通过（场景 1 的伪造检查）。
- **有序位置**：Merkle 证明绑定 `index`/`tree_size`，序号与位置都可复核。
- **版本化承诺**：改根后旧版本快照保留，历史凭据可回查；新版本才是当前真根。
- **覆盖是逐位合并的**：承诺缺号或回执取不到都会成为真实空洞，下游看见的是未覆盖
  区间，而不是一句「不存在」。
- **单一途径**（按题目「采用一种途径」）：统一走「受理后从可读归档点取验覆盖、逐段
  收齐缺口再出退款凭据」，不并行维护另一套离线小档。

## 目录

```
rehearsal_ledger/
  canonical.py   规范序列化与哈希
  merkle.py      RFC6962 风格 Merkle 树、inclusion 证明
  model.py       数据类与状态常量
  archive.py     归档点、版本化承诺、出证、withhold
  coverage.py    逐位合并的可验证覆盖、断档计算
  refund.py      退款判定与真退款回执
  orchestrate.py 批/班次编排、场景构造、换班与已结单回查
  pickup.py      领件前置证明、取件柜、同型检点、代理、传送带、事件链
acceptance.py       端到端验收（46 项）
run_pickup_review.py C0 换班取件实跑（24 项检查，输出 JSON 审计记录）
known_issues/
  closed_order_readback.py 换班已结单/未决回归（2 项）
tests/              单元测试（32 项，含 tests/test_pickup_cabinet.py 14 项）
artifacts/          C0 实跑生成的 JSON 审计记录
```
