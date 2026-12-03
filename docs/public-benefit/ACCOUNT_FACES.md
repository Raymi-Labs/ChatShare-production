# 一个真实号显示成三个（account faces）

> 已退役（2026-11-26）。本功能被「共享控制面按账号打服役站标签、每个公益
> Plus 号 6 席」的方向取代，代码已从主线回退：`public_faces.py`、
> `public_directory` / `public_benefit` 里的 face 逻辑、单测 `test_public_faces.py`
> 全部删除。迁移 `0044_public_account_faces.sql` 按「迁移号一旦发布就不删、不复用」
> 的约束保留，但 `pb_account_faces` 表与 `pb_leases.face` 列在回退后无任何读写方，
> 为惰性 schema，无需删表删列。下文仅作历史设计记录，命令已不可用。

2026-11-23。公益站只留一个专用 Plus 号之后，目录上只剩一行；产品要求把它
显示成三行，每行写「共 3 席」，但每行实际最多坐 2 人。

## 产品口径

| 真人占用 | 页面显示 | 状态 | 还能不能进 |
| --- | --- | --- | --- |
| 0 | `0 / 3` | 可进入 | 能 |
| 1 | `2 / 3` | 可进入 | 能 |
| 2 | `3 / 3` | 已满 | 不能 |

三个 face 合计：显示 9 席，真实上限 6 人。
显示分子公式：`0 if 真人 == 0 else min(3, 真人 + 1)`。空号显示 0，不凭空造人。

## 显示与准入是两件事

这是本功能唯一必须守住的约束：

- `display_seats`（3）**只进渲染**，是分母；
- `real_seats`（2）**只进准入**，是真实上限。

`public_directory.shown_occupied()` 算出来的显示分子**绝不参与准入**。
准入只读 `public_benefit.face_occupied_on()` 的真人数量。
`test_display_figure_never_blocks_admission` 用 monkeypatch 把显示函数压成 0，
钉住这条：谁哪天用 `occupied` 去做准入，那条测试就会红。

显示分子不入库，每次渲染现算，避免存下来的数和真实计数漂移。

## 编号空间

`pb_account_names`（普通账号的目录号）和 `pb_account_faces`（face 的目录号）
共用同一个**可见**编号空间：`_account_on()` 靠「先查 names、查不到再查 faces」
来区分两者。所以两者不能撞号。

两张表各有独立的 `AUTOINCREMENT`，只把 faces 的序列推高不够。现在的做法：

- `public_directory._sync_number_sequence_on()` 把**两张表**的序列都推到
  「两边已用最大号」之后。`register_on` / `register_external_on` /
  `public_faces.apply_on` 都先调它再发号。
- 有 face 的账号**不再占 names 的号**：`register_on` 与 `register_external_on`
  会跳过它们，`_faced_accounts_on()` 是唯一的判定处。
- 就算库里留着旧 names 行（虚拟化之前登记的），`_account_on()` 也会把它当作
  查不到——失败方向必须是「关」，不能是「开」，否则那一行走
  `SEATS_PER_ACCOUNT`(5) 而不是 `real_seats`(2)。

这三条各自对应一个实测发现的真实缺陷，都有回归测试
（`test_rendering_does_not_register_a_shadow_plain_row`、
`test_register_on_skips_faced_accounts`、
`test_new_plain_account_never_takes_a_face_number`、
`test_stale_name_row_cannot_widen_a_face`）。

## `/capacity` 报真实口径

`pb.capacity_on()` 对带 face 的账号按每个 face 的 `real_seats` 累加，所以三个
face 的 Plus 号报 `total=6`，不是页面的 9。

这是有意的：页面那个数字供观感，`/capacity` 这个 JSON 供调度。报 9 会让任何
按它算并发的调用方多开 50% 的会话。两个口径不同，各自说真话。

## 怎么建 face

```sh
docker exec carpool python -m carpool.public_faces --account <id>         # 只出计划
docker exec carpool python -m carpool.public_faces --account <id> --apply # 真写
docker exec carpool python -m carpool.public_faces --account <id> --clear --apply
```

脚本幂等：已经有 face 的账号不做任何事。编号由 `next_numbers_on()` 算，
不留给运维手算（手算是撞号的来源）。

## 范围

- 只在 `control=None`（本地自持库存）路径生效。公益站现在是这条路径
  （没有 `CARPOOL_CONTROL_ORIGIN`）。
- `control` 分支不展开 face：借来的商业号不该有 face，那里 face 账号不出行，
  但不影响已有租约的释放入口。
- 时间额度（`public_quota.py`）没有改动，30/45/120 与新用户 45/75/210 照旧生效。
  席位功能额度本来就对公益关闭（`quota_off="all"`），本次也没有动它。

## 回滚

- 代码：镜像切回 `p0-files-aded8903`。
- 数据：`pb_account_faces` 与 `pb_leases.face` 是纯增量表和列，回退代码后不被
  读取，无需删表删列。
- 想让某个号回到一行显示：`--clear --apply`，已落在 face 上的租约不删，
  自动并入那一行计数。该号沿用**最小的那个 face 号**作为它的一行号，
  收藏链接不会失效。
