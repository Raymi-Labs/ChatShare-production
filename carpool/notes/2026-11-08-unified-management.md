# 公益管理连接器

公益业务和公益号池是统一后台的两个独立逻辑空间，但当前均由本 carpool 公益服务拥有数据。商业管理站通过 `/internal/manage/v1/` 管理协议调用领域操作，不挂载本数据库，不接触凭据查询。

新增 management.py 与 0038 管理操作审计表。接口需要专用 `CHATSHARE_MANAGEMENT_KEY`（至少32字符）、`x-management-owner: public` 和被认证的管理员标识；默认关闭。公网仍应拒绝 `/internal/`，只允许私有管理网络接入。

账号与槽位操作沿用领域校验。请求参数摘要绑定 operation_id，变更和审计同事务；同编号重复提交不会重复创建槽位。查询固定字段投影，不返回 ST、RT、代理口令或 cookie。代理不能重复绑定到多个已存在槽位。

`CHATSHARE_MANAGEMENT_RUNTIME_ACTIONS=browser,slots` 只能在确认对应 worker 消费本数据库后配置；未配置时隐藏并拒绝导入/生命周期操作。与商业库的 worker 不可混用。

本地验证使用合成 SQLite；公益全套第一次 1426 通过，1 项 schema_max 声明失败；已将 site、worker、mirror 的声明同步为38，相关管理/队列/导入/槽位70项复测通过。正式说明、UI 与跨服务测试由商业仓库 `docs/commercial/UNIFIED_ADMIN.md` 维护。

未发布生产，旧公益管理入口仍有效，待新入口运行能力接通并公网验收后退役。
