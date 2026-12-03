-- 席位搬到号上：票据要说清是哪个号，占座也要占在号上。
--
-- 这一份只有三件事，但第一件是一道不变式，不是一次检查。

-- 一、票据带账号。
--
-- 席位号是**按账号作用域**的（每个号都有自己的 seat-1），所以「他坐哪」
-- 在多账号之后有两个答案：哪个号 + 哪个位子。镜像拿到的凭证必须同时说清
-- 这两件事——只给席位号，它不知道该打开哪个号的会话。
ALTER TABLE entry_tickets ADD COLUMN account_id TEXT NOT NULL DEFAULT '';

-- 二、下单占座占在号上。
--
-- 原来只有 `hold_seat`，因为只有一个号。多号之后「seat-2 被占着」
-- 是一句不完整的话：哪个号的 seat-2。
ALTER TABLE orders ADD COLUMN hold_account_id TEXT NOT NULL DEFAULT '';

-- 三、一辆车上的一个位子最多坐一个人。
--
-- **这是一条不变式。** 没有它，两次指派撞到同一个 (号, 位子) 时两边都写成功，
-- 而两个人坐在同一个席位上意味着他们互相看得见对方的对话——正是整套隔离
-- 要防的那件事，而且是静默发生的：没有任何一步会失败，只有两个人往后
-- 会在自己的侧栏里看到对方的会话。
--
-- 部分索引：只约束还占着的行。放掉的历史行当然可以重复——同一个 seat-1
-- 被不同的人先后坐过，那是正常的，也是保留整条历史的意义。
CREATE UNIQUE INDEX IF NOT EXISTS uniq_seat_held
  ON seat_bindings(account_id, seat)
  WHERE state IN ('active', 'retained');

-- 四、凭据记下采集时的 `Originator` 头。
--
-- 镜像每次出网都要带上它（`upstream.outbound_headers`），而它不是能猜的东西：
-- 采集时用的是哪个值，出网就得用哪个，否则上游认不出这是同一个客户端。
-- 原来只有 user_agent 记了，因为最早那一个号是从 chatgpt.com 采的，
-- 默认值恰好是对的——多号之后那是运气，不是设计。
ALTER TABLE account_credentials ADD COLUMN originator TEXT NOT NULL DEFAULT '';
