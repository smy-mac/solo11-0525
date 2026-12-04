# 有轨电车接触网张力、分段馈电与受流磨耗账

Python 3.11+ 标准库离线训练台。线路、设备和判据均为合成数据。账本只记录证据、办理由来和回执。

```sh
work=$(mktemp -d)
python3 -B -m tram_contact --help
python3 -B -m tram_contact --db "$work/line.db" init
python3 -B -m tram_contact --db "$work/line.db" demo
python3 -B -m tram_contact --db "$work/line.db" contact query --journey main-trip
python3 -B -m tram_contact --db "$work/line.db" geometry query anchor --at 12
python3 -B -m tram_contact --db "$work/line.db" supply query --section east --slot main-feed
python3 -B -m tram_contact --db "$work/line.db" audit
python3 -B -m unittest
```

`fixture NAME` 在新库办理单一岗位场景。NAME 为 `geometry`、`supply`、`contact` 之一加 `-normal`、`-denied` 或 `-recovered`。演示和夹具输出每步的正式回执。各场景应使用各自的新库。`examples` 的三个目录保存对应正常夹具的办理文件，按文件名顺序即可逐笔执行。例如：

```sh
for file in examples/contact-normal/*.json; do
  case "$file" in *-register-*) phase=register ;; *) phase=execute ;; esac
  python3 -B -m tram_contact --db "$work/contact.db" contact "$phase" --input "$file"
done
```

受流示例前十步受理，第 11 步预核因前一笔磨耗将残厚推过下限而返回退出码 `3`。可用 `contact query --bow bow` 查看拒绝回执和双账。

## 共用字段和回执

每笔登记与执行都带 `kind` 和 `request_id`。下表中的实作带 `evidence`，其字段为 `source`、`actual_id` 和整数秒 `time`。标识用 1–64 位 ASCII 字母、数字、连字符或下划线。`source` 和 `opening_id` 用于登记期初。所有对象键均受校验。数值可用 JSON 整数或最多六位小数的十进制字符串，绝对值上限为 10¹²。秒数、游标和弧次须为非负整数。账中分数用 `{"n":分子,"d":正分母}`。逗号分隔的区间字段在 JSON 中均为二元素数组。时刻相对于 `2030-01-01T00:00:00Z`，时间区间采用 `[开始,结束)`。

- 退出码 `0` 表示办理成功，实绩中的越限见 `result` 内各实体的 `reasons`。
- 退出码 `2` 表示结构或输入错误，`3` 表示领域拒绝，`4` 表示数据库故障，`5` 表示审计差异。
- 回执包含 `status`、`reason` 和已提交的 `commit_seq`。具名实作附事实序号。原键同文和换键同一实作均可返回原回执。领域拒绝可原键回查，条件恢复后以新键办理。
- 查询可用位置 ID 或 `--id`，并用 `--at` 指定截至的提交序号。岗位过滤项分别为 `--section`，`--section/--slot`，以及 `--bow/--strip/--cell/--journey`。审计针对只读快照，用空账重放并报告首个差异。

## 接触网 `geometry`

|入口与 kind|其余字段和约束|
|---|---|
|register `anchor`|`section,version,source,opening_id,rule_version,rules,points,spans`|
|execute `counterweight`（实作）|`section,version,temperature,position,mass`。温度 m°C、滑轮实位 mm、正质量 mg|
|execute `survey`（实作）|`section,version,measurements`。每项为 `id,height,stagger`，顺序与当前实物版的点表一致，高度及带符号拉出值单位 mm|
|execute `adjust`（实作）|`section,previous,version,rule_version,rules,points,spans,compensation_changed`。`previous` 为现行版，布尔字段表示补偿组件已变更|

`rules` 字段为 `t0,x0,a,travel,tolerance,n_per_kg,multiplier,tension`。`a` 为非负 mm/°C，参考实位、行程和容差单位 mm，张力闭区间单位 N。`points` 各项为 `id,height,stagger`，后两者为闭区间。`spans` 各项为 `id,left,middle,right,sag`，弛度单位 mm。相邻跨共享唯一端点，点表按跨度顺序列出。触行程端点得到 `exhausted`，张力和几何检查各自保留判据。调线后新几何需完整复测，涉及补偿组件或其规则版本变化时需新配重观测。

## 供电 `supply`

|入口与 kind|其余字段和约束|
|---|---|
|register `section`|`section,version,source,opening_id,limits,rectifiers,combinations,cells,boundaries`|
|execute `revise`（实作）|`section,previous,version,limits,rectifiers,combinations,cells,boundaries,available,isolated`|
|execute `state`（实作）|`section,version,available,isolated`，可用整流器属于本段，`isolated` 是布尔值|
|execute `charge`（实作）|`batch,sections,valid,amount`，`amount` 为正 A·s，`valid` 起点不早于实作秒|
|register `slot` 和 execute `recheck`|`slot,section,interval,version,d,b,h`，可选 `batch`。电流均为非负 A，正 `h` 需要有效批次|
|execute `settle`（实作）|`slot,version,d,b,outage`，可选整数秒 `cut`。`outage` 为布尔值，证据时刻等于切点或原终点|

`limits` 为里程 m 的边界。`cells` 列出本段供电的单元，`boundaries` 各项为 `other,point,bridge`，`bridge` 为布尔值。`rectifiers` 和 `available` 是 ID 列表。`combinations` 各项为 `rectifiers,u0,resistance,rated,voltage`，依次给出整流器组合、基准 V、电阻 mΩ、额定 A、电压闭区间 V。

已结槽保留实际占用区间和旧参数；计划槽可能因状态改变待重核。已发生前缀可在变化点结算，未发生区间关闭后可另开新槽。H 覆盖量用 `H×秒数` 检查，实际核销 `max(0,min(B,D+H)-D)×秒数`。断供槽的电压和受纳量为空。

## 受流 `contact`

|入口与 kind|其余字段和约束|
|---|---|
|register `material`|`material,version,source,opening_id,speed,bands`|
|register `strip`|`strip,version,source,opening_id,material,material_version,initial,minimum,mg_per_um`|
|register `wire`|滑板字段中的 `strip` 换成 `cell`，另加 `section,anchor,limits,cursor`|
|register `bow`|`bow,cursor,source,opening_id`|
|register `opening`|`condition,version,cell,cell_version,slot,limits,interval,geometry_ok,supply_ok,source,opening_id`，两个资格字段是布尔值|
|execute `install`、`uninstall`（实作）|`bow,strip,version`，版本为滑板版|
|execute `plan`、`recheck`、`resume`|`plan,journey,bow,direction,pieces`。重核输入只列待执行片段，续行沿原方向自实到点至原目标|
|execute `trip`、`trip_recheck`|`journey,bow,direction,start,end,deadline,candidates`。候选片段申请，`candidates` 为具名片段列表，每片在普通片段字段外加非负整数预算弧次 `arcs`；复核须回传同一申请。行程只接线路供电槽，候选不得带 `condition` 或 `touch`|
|execute `pass`、`abnormal`、`interrupt`、`incident`（实作）|展开单片字段，另加 `pass_id,bow,strip,strip_version,bow_sequence,wire_sequence,direction,distance,force,arcs`，可选成对的 `plan,journey`；挂候选行程时给 `trip,candidate`（仅 `pass` 受理）|
|execute `supplement`（实作）|`pass_id,version`，提供 `strip` 或 `wire` 中至少一项，每项为 `per_m,per_arc`|

片段字段为 `cell,cell_version,start,end,interval,speed,slot`，可选 `touch`（同触的邻段）或 `condition`（独立条件 ID）。计划 `pieces` 为有序片段列表。方向取 `forward` 或 `reverse`，起讫里程、距离和里程边界用 m。速度是正 mm/s，力用 N，弧次为非负整数。两个实作序号分别自弓和导线期初游标加一。槽引用必须覆盖片段并对应主导线单元。一个片段只对一个主单元记磨耗。

`initial`、`minimum` 是 µm，`mg_per_um` 为正。材料 `speed` 和每个速度带的 `speed` 是速度区间。每个带均给 `per_m`（mg/m）和 `per_arc`（mg/弧），可选 `force` 闭区间。速度带须连续覆盖，左闭右开，末带含右端。力表缺行时预核给出 `force_unknown`，有效实绩仍可入磨耗。超材料速度域的实绩可用 `abnormal` 保留，补量回执针对具名经过一次核销。中断只登记已走距离和实际时间、弧次。事故回执关联双侧状态和原经过，卸装分别提交且导线账连续累计。

### 候选片段行程

调度入口采用一套固定优先办法，申请人无需选择计算模式：先找出所有能从起点按方向首尾接续、时段不重叠、在 `deadline` 前到达终点、且逐片通过现有联合预核（供电槽覆盖、几何、速度带、力表）与预算磨耗门的完整方案，再在这些方案中签发**到达终点时刻最早**的一条；同时刻按候选名序列的字典序决胜。该办法保住的运营利益是正点与区段通行能力——尽早清空接触网区段、保住时刻表接续；磨耗下限对每条方案都是硬门槛，滑板是可随车更换的消耗品，因此不会为局部省磨耗而牺牲唯一可走完全程的路线。任何单凭最早到达中间里程或单项资产最省就淘汰前程的做法都被禁止。

预算弧次只是预测，按候选速度分别取滑板和导线材料档，以端点距离和预算弧次算 `距离×per_m + 弧次×per_arc`，再按各自 `mg_per_um` 精确（分数）扣残厚；查不到材料速度档按不合格处理，绝不按零磨耗放行。同一导线单元被同行程的几片经过时始终共用同一份余额累计，预测残厚恰好抵到下限可以签。一张行程只使用签发时在弓上的滑板，途中换弓将使后续实绩无法挂该行程。

行程状态为 `active`、`review` 或 `completed`。实绩仍按原实绩规则以实报弧次入滑板和导线两本磨耗账；每笔受理后，系统从实际到达里程和秒数起，按最新残厚和仍有资格的原候选重算余程并写入 `history`。找不到可走完的接法时行程转 `review`，余程暂停授权，任何后续实绩被拒；外部供电变化后用 `trip_recheck` 复核，只有结算实际窗口仍完整覆盖片段时段的候选能重新接上。已受理事实重放返回原回执，不重复扣磨耗、不推进游标。`contact query --journey` 可查签发片段、逐片预测残厚（`proofs.predictions` 的 `margin`）、当前余程（`remainder`）和每次重算的历史（`history`）。
