# 试验舱夜间风险重放与拆检安排

本项目用 Python 标准库实现一套可从终端重放的两状态 HMM 风险判断、不可变报告批次回查、班次名额/授权办理和一体化验收。无第三方运行依赖；Python 3.11 即可。

状态约定：

- `STATIC=0`：持续静置；
- `STOPPED=1`：停转；
- 输出的 `risk_stop` 是**完整已确认现场时序下，末端时刻处于停转状态的过滤后验份额**。

## 一分钟运行

```bash
# 1. 生成确定性模拟案例（仓库已附带生成结果；需要重建时执行）
python -m chamber_risk.generate --out data/case

# 2. 同一次运行完成三项验收：
#    高精度误差、顺序/重排/锚点一致性、办理与更正、3×4800 性能/RSS
python -m chamber_risk.accept --case data/case --out reports/acceptance
# 或：./run_acceptance.py

# 3. 终端重放当前风险排序和最终班次办理
python -m chamber_risk.replay --case data/case

# 4. 查看两轮“原报告 → 末段更正/撤权”的已签安排
python -m chamber_risk.replay --staged --acceptance-out reports/acceptance

# 5. 单独跑预热后三次计时与内存测量
python -m chamber_risk.benchmark --case data/case --runs 3 --warmup 1 \
  --out reports/acceptance/benchmark.json

# 6. 单元/属性测试与一键验证
python -m unittest discover -s tests
./verify.sh
```

最新一次完整验收结果：`reports/acceptance/acceptance_report.json` 中 `acceptance_passed=true`，23 项检查全部通过。

- 32 个基准舱 × 每舱 4800 条有效时刻，共 153,600 条；
- 生产 float 对数域结果对 Decimal 70 位独立参考的最大绝对误差：`4.432010314303625e-13`，小于 `1e-9`；
- 预热后三次“读取 → 风险 → 安排 → 回查”耗时约 `0.893s / 0.932s / 0.897s`（最大值 `0.932s`），均小于 8s；
- 基准子进程 Linux `/proc/self/status VmHWM` 峰值约 `35.3 MiB`，低于 80 MiB；
- 完整验收进程约 9.4s（含 Decimal 参考、全部一致性检查和独立基准子进程），8s 限制只针对要求的三次流水线。

## 数据与场景

案例由 `chamber_risk/generate.py` 用固定种子生成，目录为 `data/case/`：

```text
data/case/
  registration.json          # 每舱初次状态、自有行为表、机会表、批准线
  directory.json             # 班次名额和可拆舱名单基线（另一工位）
  directory_updates.jsonl     # 名额/授权独立更新
  applications.jsonl         # 固定申请及一条精确重发
  table_updates.jsonl        # CH-011 表版本更新和迟到旧读数
  case_manifest.json         # 种子、时间常数、阶段时刻、场景说明
  reports/CH-001.jsonl ...   # 每舱 JSONL 事件流
  reports/CH-MISS.jsonl      # 缺读载荷
  reports/CH-UNKNOWN.jsonl   # 两状态表均不能解释的读数组
  reports/CH-NOREG.jsonl     # 缺少本舱登记资料
  reports/CH-DUPCONFLICT.jsonl
```

32 个基准舱中嵌入了题目要求的关键情形：

| 舱/对象 | 设计与验收结论 |
|---|---|
| `CH-001` | 近确定静置初值 `[1-1e-12, 1e-12]`；开头短时正常，随后 48 条 `NIGHT_R` 极小机会连串和长段停转证据；末端 `P(STOPPED)≈0.999424`，可安排。 |
| `CH-002` | 前半段材料近似 `CH-001` 的异常段；正序末端为长段静置，`P(STOPPED)≈6.79e-5`。同一序列倒序分析时末端为强停转，`P(STOPPED)=1`。系统始终按原始现场 `t` 对齐，不把倒序当合法时序。 |
| `CH-003` | 原末段合法报告 `R-CH-003-04799-v1/FINAL_Q` 下 `P(STOPPED)≈3.75e-20`，第一轮拒绝；更正批次 `B-CH-003-CORR` 签署 `R-CH-003-04799-v2/FINAL_S` 后 `P(STOPPED)=1`，同一固定申请下一轮签发。 |
| `CH-004`（甲舱） | 高风险且第一轮有已签 `RCP-ROUND1-INITIAL-APP-CH004-ORIG`；另一工位独立撤权后，新申请 `APP-CH004-NEW` 以 `UNAUTHORIZED` 退回；报告和旧回执仍可按原批次回查。 |
| `CH-005/CH-010/CH-012` | 同班合法高风险舱。撤权后新增的 `APP-CH012-A` 仍可办理；重放已签发申请不重复占名额。 |
| `CH-006/007/008` | `SHIFT-B` 名额 2；`CH-006/007` 签发，`CH-008` 得到可独立查询的 `SHIFT_FULL`。 |
| `CH-009` | 风险约 `3.3e-5`，原因 `BELOW_APPROVAL_LINE`。 |
| `CH-011` | 有 `T-CH-011-v1/v2`；`t>=2400` 的报告使用 v2，而 `t=500` 的旧读数在表更新发布后才抵达，仍携带并使用其签署的 v1 表。 |
| 其余 `CH-013..CH-032` | 32 舱性能主体，含随机转移、极小机会值、缺失事件和精确重复投递。 |
| `CH-MISS` | 最后一条报告 `group=null`，标 `PENDING_REVIEW:MISSING_READ_PAYLOAD`。普通 `missing` 事件只跳过，不向任一状态投射证据。 |
| `CH-UNKNOWN` | 读数组不在本舱机会表中，标 `UNKNOWN_READING_GROUP`。 |
| `CH-NOREG` | 没有本舱登记/表，标 `MISSING_REGISTRATION`；绝不借用邻舱表。 |
| `CH-DUPCONFLICT` | 同一 `report_id` 出现不同载荷，标 `DUPLICATE_ID_CONFLICT`；完全相同的重复 ID 则幂等折叠。 |

## 概率模型与数值策略

对每个舱只使用它自己的批准表：

\[
\pi_j=P(S_0=j),\quad
T_{ij}=P(S_{k+1}=j\mid S_k=i),\quad
E_{j,g}=P(O_k=g\mid S_k=j)
\]

有效报告按现场时间 `t` 排序；`missing` 事件不产生发射项，重复投递按 `report_id` 和载荷摘要去重。生产前向递推在对数域进行：

\[
\alpha_k(j)=\log E_{j,O_k}
+\operatorname{logsumexp}_{i}\left(\alpha_{k-1}(i)+\log T_{ij}\right)
\]

末端可信份额：

\[
\widehat P(S_{N-1}=1\mid O_{0:N-1})
=\exp(\alpha_{N-1}(1)-\operatorname{logsumexp}\alpha_{N-1})
\]

实现要点：

- 表中的零概率和极小概率先转成 `log`；不会先做长串乘法，因此长序列极小机会不会因连乘下溢而变成空白。
- `logsumexp` 先减最大值，避免指数溢出。
- 每 256 个有效时刻保存一个可恢复的对数前向锚点（`chamber_risk/model.py:ForwardEngine`）。`CH-003` 更正位于最后一块时，只从 `processed=4608` 的锚点重放 192 个后缀步骤；锚点重演结果与全量 4800 步完全相等。
- 独立参考 `decimal_reference` 使用 `decimal.Decimal`（精度 70）和**逐步归一化滤波**，与生产的对数累加不是同一条数值路径。验收逐舱比较，最大误差远低于 `1e-9`。
- 选择“分段锚点 + 对数累加”而不是只留精简摘要：更正末段时可局部重演，同时锚点很小；代价是保存少量锚点和日志表缓存。若只保留最终摘要，任何末段更正都必须整段重算。
- 批处理中逐舱流式读取 JSONL，不把 32 舱全部原始事件常驻内存；结果只保留紧凑风险行和锚点。

一致性检查对全部 32 舱执行：

1. 原始 JSONL 行按固定种子打乱接收顺序后重新解析、按 `t` 对齐，风险值与规范结果差为 `0`；
2. 用 `[1,13,256,1000]` 等合法分段逐块喂入同一引擎，风险差为 `0`；
3. 精确重复报告不改变计数和结果；
4. 锚点局部重演与全量结果一致。

## 实验办理、幂等与回查

办理顺序固定为：

1. 舱状态必须为 `SCORED`；否则拒绝并保留具体原因（缺读载荷、未知组、缺登记、重复冲突）；
2. `risk_stop >= approval_line(0.85)`；
3. 当前班次目录中该舱在可拆名单内；
4. 班次剩余名额满足 `occupied + slot_units <= capacity`；
5. 全部通过才签发带 SHA-256 封签的回执。

`ShiftDirectory` 重放 `directory_updates.jsonl` 中按 `visible_t` 排序的独立更新；名额和授权来自不同更新记录。`ApplicationStore` 对相同 `application_id` + 相同载荷的重发幂等折叠。`BookingLedger` 以已签发申请 ID 为占用键；同一账本重复运行时，已签发申请返回 `IDEMPOTENT_REPLAY`，不新增名额。

验收中的时间线：

- `ROUND1-INITIAL`（逻辑时刻 `48200`）：`CH-003` 旧报告低于线被拒；`CH-004-ORIG` 签发旧回执；`SHIFT-B` 的 `CH-008` 因名额 2 被拒；三类待核原因分别可查。
- 末段更正批次在逻辑时刻 `49200` 可见；验收进程记录了真实主机 UTC 可见时间和 `time.monotonic_ns()`，写入 `reports/acceptance/visibility.json`。
- 独立撤权更新在 `49800` 生效；`APP-CH004-NEW` 在 `49860` 提交。
- `ROUND2-CORRECTED`（逻辑时刻 `50000`）复用第一轮账本：旧 `CH-004-ORIG` 等回执按原报告快照重放，不被撤权追溯删除；`CH-003` 同申请因更正签发并借占一个名额；`CH-012` 新合法申请签发；`CH-004-NEW` 因未授权拒绝。
- 再次完整重放申请集后，签发回执仍为 8 张：`SHIFT-A` 占用 6、`SHIFT-B` 占用 2，没有重复占用。
- 第二轮安排可见的主机时间同样记录在 `visibility.json`。

回查命令示例：

```bash
# 当前最终舱风险
python -m chamber_risk.replay --chamber CH-003

# 按报告批次重建该批次可见时刻的完整确认记录
python -m chamber_risk.replay --chamber CH-003 --batch B-CH-003-INIT
python -m chamber_risk.replay --chamber CH-003 --batch B-CH-003-CORR

# 按申请查两轮决定和回执
python -m chamber_risk.replay --application APP-CH004-NEW
python -m chamber_risk.replay --application APP-CH004-ORIG
python -m chamber_risk.replay --application APP-CH008-B

# 两轮签核安排总览
python -m chamber_risk.replay --staged
```

## 验收产物

`reports/acceptance/`：

- `acceptance_report.json`：23 项检查、总结果、误差、顺序、场景、可见时刻和基准摘要；
- `accuracy_reference.jsonl`：32 舱生产值、Decimal 参考值和绝对误差；
- `risk_results_final.jsonl`：按风险降序的舱级结果；
- `segment_anchors.jsonl`：每舱 18 个分段锚点；
- `consistency_checks.jsonl`：乱序和分段误差；
- `decisions_round1.jsonl` / `decisions_round2.jsonl`：每轮每个申请的决定与原因；
- `receipts_round1.jsonl` / `receipts_round2.jsonl`：带封签和风险批次引用的回执；
- `stage_risk_snapshots.jsonl`：`CH-003/CH-004` 阶段风险快照；
- `visibility.json`：末段更正有效报告与第二轮实际安排各自的可见时刻；
- `benchmark.json`：预热、三次计时、查询数、RSS 诊断和通过结论。

## 代码结构

```text
chamber_risk/
  model.py        # JSONL 解析/去重、时间对齐、对数 HMM、锚点、Decimal 参考
  schedule.py     # 独立班次目录、申请幂等、账本、批准/授权/名额规则、封签
  pipeline.py     # 读取全部舱 -> 风险排序 -> 办理 -> 回查的一次流水线
  generate.py     # 确定性 32×4800 案例和边界场景生成
  benchmark.py    # 预热 + 三次计时和 RSS 测量
  acceptance.py   # 同一次运行的完整验收
  cli.py          # generate/accept/benchmark/replay 终端命令
  accept.py       # python -m chamber_risk.accept 兼容入口
  replay.py       # python -m chamber_risk.replay 兼容入口
tests/test_core.py
run_acceptance.py
verify.sh
```

## 复现说明

案例数据已随交付目录生成；如需从零重建，删除或指定新的 `--out` 后运行生成命令。生成器固定种子 `20261210`，因此表值、序列、重复、更正、更新和申请均可复现。验收命令会在 `reports/acceptance` 重写全部证据；终端 `replay` 默认读取 `data/case` 的最终视图，`--staged` 读取最近一次验收保留的两轮签核产物。
