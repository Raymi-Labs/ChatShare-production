# ChatShare 重建版

依据 `docs/design-v2/` 的十章方案实现。旧系统仍在生产运行，本目录与之完全隔离。

## 怎么跑

```sh
cd v2
python -m pytest tests/rule -q          # 规则层，不需要上游
python -m pytest tests -q               # 全部
```

## 分层

```
site      网站：落地页、登录、Dashboard、商店、账户
commerce  商业：订单、支付、权益、席位、体验次数、福利、补时
pool      号池：上游账号、出口、分配、健康三态、换号与换回、释放清理
mirror    镜像：页面取回与清洗、名单制、发送、历史、文件、连接、研究
ops       运维：日志、后台、任务调度
upstream  闸口：唯一出网点。选出口、带凭据、按状态卡放行、记结果
```

**依赖只能往下走**：site/mirror → commerce/pool → upstream。反向引用由 `tests/rule/test_layering.py` 自动拒绝。

**只有 `upstream/client.py` 可以创建网络客户端。** 其他模块要出网，一律经闸口。
