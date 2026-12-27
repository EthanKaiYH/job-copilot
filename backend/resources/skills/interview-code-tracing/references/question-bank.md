# 内置题库 · Synthetic Examples

以下 24 道练习为本次发行独立设计的合成题。发题只提取题面，提交前保留判题卡。

## 业务方向

| 方向 | 题号 |
| --- | --- |
| 登记与事件 | T01、T04 |
| 时段与报表 | T02、T03 |
| 重试与恢复 | T05、T06、T08 |
| 回执与撤回 | T07、T10 |
| 快照变化 | T09 |
| 借用与计费 | T11、T12 |
| 寄存与分配 | T13、T14 |
| 权限与额度 | T15、T16 |
| 优先级与超时 | T17、T18 |
| 内容与分页 | T19、T20 |
| 分组与验证 | T21、T22 |
| 监测与告警 | T23、T24 |

## T01 展柜登记

### 题面

展柜登记系统按下列固定数据处理一次业务。请判断程序打印什么，并解释业务规则影响了哪些记录。

```python
seen = set()
issued = []
for tag in ['elm','ash','elm','fir']:
    if tag not in seen:
        seen.add(tag)
        issued.append(tag)
print(issued)
```

- A `['ash', 'elm', 'fir']`
- B `['elm', 'ash', 'elm', 'fir']`
- C `['elm', 'ash', 'fir']`
- D `['elm', 'fir']`

### 判题卡

- 正解 C
- 按登记顺序只发首次出现的标签。

## T02 温室巡检

### 题面

温室巡检系统按下列固定数据处理一次业务。请判断程序打印什么，并解释业务规则影响了哪些记录。

```python
marks = [8, 11, 14, 17, 20]
print(sum(11 <= m < 20 for m in marks))
```

- A `2`
- B `4`
- C `5`
- D `3`

### 判题卡

- 正解 D
- 下界 11 计入，上界 20 排除。

## T03 展览扫描汇总

### 题面

展览扫描汇总系统按下列固定数据处理一次业务。请判断查询返回哪些行，并解释业务规则影响了哪些记录。

```sql
WITH scans(zone, band) AS (VALUES ('east','a'),('east',NULL),('east','a'),('west','b'))
SELECT zone, COUNT(*), COUNT(DISTINCT band) FROM scans GROUP BY zone ORDER BY zone;
```

- A `[('east', 3, 1), ('west', 1, 1)]`
- B `[('east', 2, 1), ('west', 1, 1)]`
- C `[('east', 3, 2), ('west', 1, 1)]`
- D `[('east', 3, 1)]`

### 判题卡

- 正解 A
- COUNT(*) 保留空值行，去重计数忽略 NULL。

## T04 温室事件分流

### 题面

温室事件分流系统按下列固定数据处理一次业务。请判断程序打印什么，并解释业务规则影响了哪些记录。

```python
messages = ['heat','heater-ok','heat','preheat','heat-check']
print([i for i, m in enumerate(messages) if m == 'heat'])
```

- A `[0, 1, 2, 4]`
- B `[0, 2]`
- C `[0, 2, 4]`
- D `[1, 3]`

### 判题卡

- 正解 B
- 只有精确等于 heat 的事件送入处理。

## T05 邮袋读取

### 题面

邮袋读取系统按下列固定数据处理一次业务。请判断程序打印什么，并解释业务规则影响了哪些记录。

```python
seen = []
for status in [503, 503, 204, 404]:
    seen.append(status)
    if status != 503:
        break
print(seen)
```

- A `[503, 503]`
- B `[503, 503, 204, 404]`
- C `[503, 503, 204]`
- D `[204]`

### 判题卡

- 正解 C
- 204 结束循环，404 从未读取。

## T06 会场通行凭证

### 题面

会场通行凭证系统按下列固定数据处理一次业务。请判断程序打印什么，并解释业务规则影响了哪些记录。

```python
output = []
passes = iter(['day', 'night'])
card = next(passes)
for door in ['main','storage','main']:
    if door == 'storage' and card == 'day':
        card = next(passes)
    output.append(door + ' ' + card)
print(output)
```

- A `['main day', 'storage day', 'main night']`
- B `['main night', 'storage night', 'main night']`
- C `['main day', 'storage night', 'main day']`
- D `['main day', 'storage night', 'main night']`

### 判题卡

- 正解 D
- storage 首次触发换证，后续沿用 night。

## T07 洗衣工坊收件

### 题面

洗衣工坊收件系统按下列固定数据处理一次业务。请判断程序打印什么，并解释业务规则影响了哪些记录。

```python
booked = set()
weight = 0
for ticket, kg in [('q',2), ('r',4), ('q',7)]:
    if ticket in booked:
        continue
    booked.add(ticket)
    weight += kg
print(weight)
```

- A `6`
- B `13`
- C `11`
- D `9`

### 判题卡

- 正解 A
- 同票后到事件被忽略。

## T08 陶器批次续跑

### 题面

陶器批次续跑系统按下列固定数据处理一次业务。请判断程序打印什么，并解释业务规则影响了哪些记录。

```python
done = 6
accepted = []
for seq in [5,7,9,8]:
    if seq == done + 1:
        accepted.append(seq)
        done = seq
print(done, accepted)
```

- A `9 [7, 8, 9]`
- B `8 [7, 8]`
- C `7 [7]`
- D `9 [7, 9]`

### 判题卡

- 正解 B
- 9 到达时缺少 8，当次跳过，之后未重读。

## T09 图书馆馆藏变化

### 题面

图书馆馆藏变化系统按下列固定数据处理一次业务。请判断查询返回哪些行，并解释业务规则影响了哪些记录。

```sql
WITH stock(day,n) AS (VALUES (1,8),(2,11),(4,9))
SELECT b.day,b.n-a.n FROM stock a JOIN stock b ON b.day=a.day+1 ORDER BY b.day;
```

- A `[(2, 3), (4, -2)]`
- B `[(1, 8), (2, 3)]`
- C `[(2, 3)]`
- D `[(4, -2)]`

### 判题卡

- 正解 C
- 连接要求相邻日；第 3 天没有快照。

## T10 场地账项撤回

### 题面

场地账项撤回系统按下列固定数据处理一次业务。请判断程序打印什么，并解释业务规则影响了哪些记录。

```python
paid = {'hall': 13, 'yard': 4}
print(paid.pop('shop',0), paid.pop('hall',0), sum(paid.values()))
```

- A `0 4 13`
- B `13 0 4`
- C `0 13 17`
- D `0 13 4`

### 判题卡

- 正解 D
- 不存在的账项返回 0；撤回 hall 后只剩 yard。

## T11 社区相机借用

### 题面

社区相机借用系统按下列固定数据处理一次业务。请判断程序打印什么，并解释业务规则影响了哪些记录。

```python
free = 2
accepted = []
for request in [3,2,1]:
    if request <= free:
        free -= request
        accepted.append(request)
print(accepted, free)
```

- A `[2] 0`
- B `[3] -1`
- C `[2, 1] -1`
- D `[1] 1`

### 判题卡

- 正解 A
- 第一笔超量，第二笔耗尽可用数。

## T12 工坊材料计费

### 题面

工坊材料计费系统按下列固定数据处理一次业务。请判断程序打印什么，并解释业务规则影响了哪些记录。

```python
units = 9
fee = min(units,4)*3 + max(0, units-4)*2
print(fee + (0 if fee >= 20 else 5))
```

- A `27`
- B `22`
- C `25`
- D `18`

### 判题卡

- 正解 B
- 前 4 个按 3，其余按 2，超过门槛免固定费。

## T13 寄存柜回执汇总

### 题面

寄存柜回执汇总系统按下列固定数据处理一次业务。请判断查询返回哪些行，并解释业务规则影响了哪些记录。

```sql
WITH logs(id,state) AS (VALUES (1,'stored'),(1,'stored'),(2,'void'),(3,'stored'))
SELECT COUNT(DISTINCT id) FROM logs WHERE state='stored';
```

- A `[(3,)]`
- B `[(4,)]`
- C `[(2,)]`
- D `[(1,)]`

### 判题卡

- 正解 C
- 筛掉撤销，再按柜单去重。

## T14 展厅展架分配

### 题面

展厅展架分配系统按下列固定数据处理一次业务。请判断程序打印什么，并解释业务规则影响了哪些记录。

```python
left = [3,4]
for width in [2,3,2]:
    for i, capacity in enumerate(left):
        if capacity >= width:
            left[i] -= width
            break
print(left)
```

- A `[0, 0]`
- B `[1, 4]`
- C `[3, 1]`
- D `[1, 1]`

### 判题卡

- 正解 D
- 前两件分别使用 0 号和 1 号，最后一件均放不下。

## T15 档案阅览资格

### 题面

档案阅览资格系统按下列固定数据处理一次业务。请判断程序打印什么，并解释业务规则影响了哪些记录。

```python
rules = {'clerk': {'read'}, 'keeper': {'read','loan'}}
checks = [('keeper','loan'), ('clerk','loan'), ('visitor','read')]
print([role for role, op in checks if op in rules.get(role,set())])
```

- A `['keeper']`
- B `['keeper', 'clerk']`
- C `['visitor']`
- D `[]`

### 判题卡

- 正解 A
- 未知角色的操作集合为空。

## T16 观星场次配额

### 题面

观星场次配额系统按下列固定数据处理一次业务。请判断查询返回哪些行，并解释业务规则影响了哪些记录。

```sql
WITH signups(slot,active) AS (VALUES ('a',1),('a',0),('b',1),('b',1))
SELECT slot,SUM(active) FROM signups GROUP BY slot HAVING SUM(active)>=2 ORDER BY slot;
```

- A `[('a', 2), ('b', 2)]`
- B `[('b', 2)]`
- C `[('a', 1)]`
- D `[('b', 1)]`

### 判题卡

- 正解 B
- 对有效标志求和，只有 b达到门槛。

## T17 社区修理排程

### 题面

社区修理排程系统按下列固定数据处理一次业务。请判断程序打印什么，并解释业务规则影响了哪些记录。

```python
jobs = [('gate',2),('roof',1),('path',2)]
print([name for name, _ in sorted(jobs,key=lambda job: -job[1])])
```

- A `['path', 'gate', 'roof']`
- B `['roof', 'gate', 'path']`
- C `['gate', 'path', 'roof']`
- D `['gate', 'roof', 'path']`

### 判题卡

- 正解 C
- 优先级降序，相同优先级保留输入顺序。

## T18 温室故障计时

### 题面

温室故障计时系统按下列固定数据处理一次业务。请判断程序打印什么，并解释业务规则影响了哪些记录。

```python
elapsed = 0
for span, active in [(6,True),(11,False),(4,True)]:
    if active:
        elapsed += span
print(elapsed)
```

- A `21`
- B `17`
- C `15`
- D `10`

### 判题卡

- 正解 D
- 暂停段 11 不计入有效时长。

## T19 公共公告展示

### 题面

公共公告展示系统按下列固定数据处理一次业务。请判断查询返回哪些行，并解释业务规则影响了哪些记录。

```sql
WITH notices(id,pub,expires) AS (VALUES (11,1,9),(12,1,7),(13,0,9),(14,1,10))
SELECT id FROM notices WHERE pub=1 AND expires>7 ORDER BY id DESC;
```

- A `[(14,), (11,)]`
- B `[(11,), (14,)]`
- C `[(14,), (12,), (11,)]`
- D `[(14,), (13,), (11,)]`

### 判题卡

- 正解 A
- 已发布且严格晚于截止点，按 ID 倒序。

## T20 展签翻页

### 题面

展签翻页系统按下列固定数据处理一次业务。请判断程序打印什么，并解释业务规则影响了哪些记录。

```python
labels = [(4,1),(4,3),(5,1),(5,2)]
print([key for key in labels if key > (4,1)][:2])
```

- A `[(4, 1), (4, 3)]`
- B `[(4, 3), (5, 1)]`
- C `[(5, 1), (5, 2)]`
- D `[(4, 3), (5, 2)]`

### 判题卡

- 正解 B
- 元组逐项比较，跳过游标本身。

## T21 志愿班次择优

### 题面

志愿班次择优系统按下列固定数据处理一次业务。请判断程序打印什么，并解释业务规则影响了哪些记录。

```python
entries = [('desk','m'),('yard','p'),('desk','n')]
first = {}
for team, shift in entries:
    first.setdefault(team,shift)
print(list(first.items()))
```

- A `[('desk', 'n'), ('yard', 'p')]`
- B `[('yard', 'p'), ('desk', 'm')]`
- C `[('desk', 'm'), ('yard', 'p')]`
- D `[('desk', 'm')]`

### 判题卡

- 正解 C
- setdefault 保留分组的首次值。

## T22 气象包校验

### 题面

气象包校验系统按下列固定数据处理一次业务。请判断程序打印什么，并解释业务规则影响了哪些记录。

```python
packets = [{'ok': True}, {'n': 0}, {'n': False}, {'n': 3}]
print([i for i,p in enumerate(packets) if type(p.get('n')) is int])
```

- A `[2, 3]`
- B `[1, 2, 3]`
- C `[3]`
- D `[1, 3]`

### 判题卡

- 正解 D
- 精确类型排除布尔，零仍是整数。

## T23 河道刻度告警

### 题面

河道刻度告警系统按下列固定数据处理一次业务。请判断程序打印什么，并解释业务规则影响了哪些记录。

```python
run = 0
alerts = []
for minute, level in enumerate([9,8,4,10,9,8]):
    run = run + 1 if level >= 8 else 0
    if run == 2:
        alerts.append(minute)
print(alerts)
```

- A `[1, 4]`
- B `[1, 4, 5]`
- C `[0, 3]`
- D `[1, 5]`

### 判题卡

- 正解 A
- 低值重置，连续段仅在达到第二次时报告。

## T24 苗床最新观测

### 题面

苗床最新观测系统按下列固定数据处理一次业务。请判断查询返回哪些行，并解释业务规则影响了哪些记录。

```sql
WITH beds(id) AS (VALUES (1),(2),(3)), obs(id,t) AS (VALUES (1,4),(1,9),(2,7))
SELECT beds.id, MAX(obs.t) FROM beds LEFT JOIN obs ON beds.id=obs.id GROUP BY beds.id ORDER BY beds.id;
```

- A `[(1, 4), (2, 7), (3, None)]`
- B `[(1, 9), (2, 7), (3, None)]`
- C `[(1, 9), (2, 7)]`
- D `[(1, 9), (2, 7), (3, 0)]`

### 判题卡

- 正解 B
- 左连接保留没有观测的苗床，MAX 空值结果为 NULL。
