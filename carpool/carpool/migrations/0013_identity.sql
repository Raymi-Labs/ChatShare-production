-- 号池身份统一（2026-10-17 interview 定稿，见 docs/V3-IDENTITY.md）。
--
-- 一个号对外就是一台固定机器：UA/TLS 指纹/设备号/屏幕/时区/语言都不随乘客变。
-- 时区锚点是出口 IP 的地理；出口配置里的 exit_ip/timezone 在建档时探测一次、
-- 之后固化，**不自动漂移**——出口变了只在健康页标红，由人处理。
ALTER TABLE egress ADD COLUMN exit_ip TEXT NOT NULL DEFAULT '';
ALTER TABLE egress ADD COLUMN timezone TEXT NOT NULL DEFAULT '';
ALTER TABLE egress ADD COLUMN probed_at INTEGER NOT NULL DEFAULT 0;

-- 档案是 JSON（字段见 carpool/identity.py 的 Profile）。
-- `client_egress_id` 记的是建档时用的那条出口，用来展示和人工判断漂移；
-- **不用于自动改档案**。
ALTER TABLE accounts ADD COLUMN client_profile TEXT NOT NULL DEFAULT '';
ALTER TABLE accounts ADD COLUMN client_profile_at INTEGER NOT NULL DEFAULT 0;
ALTER TABLE accounts ADD COLUMN client_egress_id TEXT NOT NULL DEFAULT '';
