-- 一个真实账号在目录里显示成多个「号」。
--
-- 公益站只留一个 Plus 号之后，目录上只剩一行，看起来单薄。产品要求把它显示成
-- 三行：每行都写「共 3 席」（合计 9 席），但每一行实际最多坐 2 个人。
--
-- **显示与准入是两件事。** 这一版里它们是分开的：
--   * `display_seats` 只进渲染，是分母；
--   * `real_seats` 只进准入判断，是真实上限。
-- 显示分子不入库，每次渲染按 `0 if 真人==0 else min(display_seats, 真人+1)` 算，
-- 避免存下来的数字和真实计数漂移。份 0042 那样只存一份真相。
--
-- 没有 face 行的账号行为完全不变：目录照旧一行，容量照旧 `SEATS_PER_ACCOUNT`。
-- 这是让迁移对现有 Free 号零影响的保证，也是回滚时不读这张表的理由。
CREATE TABLE pb_account_faces (
 -- 这个 face 在目录里的编号。它和 `pb_account_names.number` 是同一个编号空间，
 -- 但**不能**合表：`pb_account_names.account_id` 是 UNIQUE，一个号只能有一行。
 -- 所以 face 有自己的自增号，且必须从 names 之后接着排，见下面的 `next_number`。
 number        INTEGER PRIMARY KEY AUTOINCREMENT,
 account_id    TEXT NOT NULL REFERENCES accounts(account_id),
 -- 分母。产品口径固定 3，留成列是为了以后不必改表。
 display_seats INTEGER NOT NULL DEFAULT 3,
 -- 真实并发上限。三个 face 各 2 人，合计 6。
 real_seats    INTEGER NOT NULL DEFAULT 2,
 CHECK(display_seats > 0),
 CHECK(real_seats > 0),
 -- 显示不能小于真实：否则会出现「坐满了但页面显示还有空位」。
 -- 反过来的 2/3 是本需求要的观感，允许。
 CHECK(display_seats >= real_seats)
);
CREATE INDEX pb_faces_account ON pb_account_faces(account_id);

-- 租约记下它坐的是哪个 face。0 = 未虚拟化，与 0043 之前的行为一致。
-- 没有 DEFAULT 0 以外的影响：老行的 face 全是 0，`COUNT(*) ... WHERE face=0`
-- 就是它们原来的占用数。
ALTER TABLE pb_leases ADD COLUMN face INTEGER NOT NULL DEFAULT 0;

-- face 的编号必须避开 `pb_account_names` 已经用掉的号，否则同一个数字会同时
-- 是一个普通账号和一个 face，`_account_on` 无法区分。
--
-- ⚠ 改了这段注释：原版试图 `INSERT INTO sqlite_sequence(...) ... ON CONFLICT
-- DO UPDATE SET seq = MAX(seq, excluded.seq)`，那是错的——`MAX(a,b)` 在这里
-- 会被当成聚合调用（`excluded.seq` 不是列），SQLite 报 misuse of aggregate。
--
-- 正确做法：表刚建好，`sqlite_sequence` 里还没有它的行。直接插一行，seq 取
-- names 的最大号（names 为空则 0）。之后 AUTOINCREMENT 从这个值往上发号。
INSERT INTO sqlite_sequence(name, seq)
 SELECT 'pb_account_faces', COALESCE(MAX(number), 0) FROM pb_account_names;
