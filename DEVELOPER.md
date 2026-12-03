# 开发入口

本分支为独立镜像研发，不能使用旧公益发布脚本或直接套用公益数据库。源码/测试入口在 [README](README.md)，启动和 API 在 [control/README](mirror/control/README.md)。

## 验证

Python 3.12。安装 `mirror/requirements.txt`、`mirror/control/requirements.txt` 和 `mirror/control/requirements-dev.txt`（锁定哈希）。

```sh
cd mirror
PYTHONPATH=. python -m pytest -q
cd control
PYTHONPATH=.:.. python -m pytest -q
```

CI 同样运行这两套测试。镜像端与控制端通过独立 API 通信，不允许导入旧业务代码或读业务库。

## 浏览器与发布

严肃最终 E2E 必须在用户本机已开启的常用 Chrome 中后台模拟真人操作，保留现有身份，不关闭用户标签。单元测试、API 探针、空数据库启动不能替代真实上游 E2E。

本轮仅拆分商业分支：不部署、不改公益 DNS/服务/数据库、不并行调度公益上游账号。历史运营记录仍在 `docs/`，不是新镜像上线证明。生产发布必须记录精确 SHA、不可变版本、回退步骤及新浏览器证据。
