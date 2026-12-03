-- 借来的商业席位（账本合并 · M2）。
--
-- 一个公益租约可能坐的是控制面按大类水位借出来的商业号。那种号在本地账号表里
-- 是 purpose=off / status=paused——它在公益侧不可"服务"，凭据要从控制面取。
--
-- 没有这一列，`consume_on` 的 `serviceable_on` 会把它拒掉：用户明明从目录里
-- 看见了那个号，点进去却拿不到票据。这不是权限放宽，是"本地的服务判断对
-- 借来的号不适用"——容量由控制面判断，凭据由控制面发。
ALTER TABLE pb_leases ADD COLUMN external INTEGER NOT NULL DEFAULT 0;
