# 独立镜像验收记录

2026-10-25。分支 `feature/commercial`。公网候选产品源码为 `60096fecd61e30d77a63ee935c2b9665cefc0016`；后续文档及测试提交未改变运行代码。新增边界回归提交 `53c2b484`。

## 结论

常用 Chrome 中，Free 聊天和 Plus/Pro 聊天、八附件读取、生成文件下载、图片、研究、后台独立授权与真实 ST 导入已经跑通。公网候选可用于继续验收，但不等于商业站正式上线。严格的原 M01–M18 全量验收尚不能标为全部 PASS，具体缺口见下表；没有用单元测试或一个档位成功代替缺失的真实验证。

早前 Pro 失登曾按用户要求暂缓；2026-10-25 用户提供新会话并授权刷新公益与镜像后，已恢复并补测，结果见下节。Free 当前文件上传额度为零，界面明确拒绝上传，不能声称上传通过。共享公益账号仍正常服务，本轮没有冻结、排空、迁移或修改它们。

## 环境与回退

- HTTPS：`https://acceptance.chat.chatshare.tv`；后台 `https://acceptance-control.chat.chatshare.tv`；独立 DIL 与研究沙箱子域。
- 专用测试库、状态目录、容器和网络；不使用公益业务库承担商业授权。取用的选定账号凭据保存在受限测试配置中，不纳入 Git。
- mirror digest：`sha256:09a3e2f38de1cc4cb26ba4e1f837c63468f947cefe1bf745d3571485b4dcd51c`。
- control digest：`sha256:96cda2bad950f98a38f34f2fb256d249e41ee68d55e2d980cc414342fea0923c`。
- 实际回退控制服务至 `7c2fe9b985cf25a7e9ce4153d62a8d42444b811f`（兼容同一测试库），Chrome 原测试历史三轮回复仍可见；恢复上述当前 digest 后再次确认历史可见。此演练没有部署旧公益版或操作公益数据库。
- 实际备份 39 表、5 个测试账号、6 个授权、36 条任务，异目录恢复校验、外键校验和读取通过。备份清单轮转遗漏是本轮此前修复的产品缺陷，修复提交为 `60096fec`。

## 验收矩阵与证据边界

证据根目录：`work/mirror-acceptance/`（含受限诊断资料，不可整体公开或提交）。下列证据名称均相对此目录。

| 项 | 已验证 | 结果或缺口 |
|---|---|---|
| M01 独立性 | 两个真容器、独立新库、无业务站启动；相关完整回归 | PASS |
| M02 回归与构建 | 镜像 1448、控制 176；原候选 Linux 镜像1445/控制174；两个实际构建、依赖审计 | PASS；最后新增测试本机执行，产品源码未变 |
| M03 API | 七类API回归；真实HTTP并发20幂等创建、续期撤销竞争；公网冲突、查询 | PASS；`http-result.json`、`public-api-result.json` |
| M04 身份 | ticket重放/过期/并发、绑定、Origin、多标签确定性回归；公网Chrome兑换和刷新 | PASS；原用户Chrome身份保留，辅助HTTP身份用于负例 |
| M05 到期 | 公网50秒真实授权，到期前204/后401；真实本地socket的WS、SSE与下载到期截断、释放、重连拒绝 | 公网活跃WS/下载恰好跨到期的组合 NOT_RUN；不得把本地socket写成公网此项实测 |
| M06 归属 | 公网不同使用者读取原测试对话403；其他client、文件、研究、WS归属全套负例；重启原历史保留 | PASS；真实上游只用合成内容 |
| M07 ST后台 | 常用Chrome新增独立槽位、绑定代理、导入ST，worker完成；独立授权后对应Plus真实回复 | PASS；长ST、错误输入、身份不符、修复路径由确定性测试证明 |
| M08 运行环境 | 实际创建、查询、名称/独占修改、探测、暂停/恢复、账号移除、空槽删除；异步worker实跑 | PASS；追加空槽实际两条有效代理切换、新出口探测、停用删除均通过；失败代理/旧revision/忙碌/锁由回归覆盖 |
| M09 聊天 | Free三短回复、多轮、刷新；Plus三短回复、停止、断网后读取原任务 | Chrome Free/Plus/Pro三档 PASS；豆包专项 NOT_RUN（未获得后台浏览器控制通路），不宣称全浏览器通过 |
| M10 上传 | Plus同时8格式全部上传，八个随机校验码全部读对 | Plus PASS；刷新重开后再次提交读取请求，八个校验码全部匹配（public-upload-reread.json）；Free额度0，成功路径 BLOCKED；Pro八附件读取及刷新后复读PASS |
| M11 下载 | PPTX/DOCX/XLSX/PDF/TXT/HTML/PNG实际生成、点击下载、历史重开后再次下载；两次SHA256一致 | PASS；`download-results.json`；Word/HTML可见内容，HTML预览不能读父页面 |
| M12 图片研究 | 真实图片显示/刷新/下载；上传PNG读取；研究2完成1停止，停止后重开仍停止；PDF/DOCX导出校验 | PASS；`research-export-result.json`；图像/研究查看器中文，未宣称上游所有菜单都翻译 |
| M13 收尾 | 300任务真实恢复器压力、205公平分页、404停止读取、429退避与各种断流负例 | PASS（合成故障）；不在共享上游制造限流 |
| M14 容量资源 | 20请求争最后1个执行名额，仅1成功，失败后新请求可进入；400资源关闭场景；30分钟socket负载 | PASS；授权数量不是执行并发，未引入公益5席规则 |
| M15 预算缓存 | 新旧历史格式、按对话缓存保护、前台/恢复共享预算、合并、退避全量回归 | PASS（确定性）；不代表上游不再429或健康探测已纳入同一预算 |
| M16 故障域 | 公网控制服务停止时入口400，恢复后同张未消费ticket成功；内部路径匿名拒绝；安全负例全量回归 | PASS；`public-outage-result.json`；终态补送由确定性测试证明 |
| M17 运维 | 真实备份恢复、重启与兼容版本回退、原身份历史仍可见；日志/保留回归 | PASS；`rollback-result.json` |
| M18 性能兼容 | 同机基线/候选冷暖各1/4/8并发；30分钟7996请求0错误；桌面/390pxChrome | 性能门槛PASS；真实Safari/Android/iOS NOT_RUN（扩展矩阵） |

上述 NOT_RUN 保留为补测项，不将整张矩阵包装成“完整验收通过”。尤其到期的公网活跃流组合和豆包 AUTH，尚不能由相邻场景直接推定。


## Pro 凭据恢复后的补测（2026-10-25）

用户明确授权使用新附件会话刷新公益和独立镜像。先核对原账号身份，再通过公益现有同账号 repair 路径执行；导入 `a421befed95be41d9a5e9a30f5079916` committed，凭据版本46，原账号active。验证包括真实session、账号ID、邮箱匹配、Pro档位、原代理出口；保留原任务与归属。随后将该验证结果和完整binding/profile元数据同步独立验收库，未将测试授权或合成对话写入公益库，也未修改生产代理、限额或代码。

常用 Chrome 公网对话 `6addbbb2-6744-83ee-bfb5-353004cd2112`：

- 三次短回复分别得到 `PRO-REFRESH-OK-6251`、`6252`、`PRO-THIRD-OK-6253`，刷新后仍可读。
- 同时选择 TXT/CSV/JSON/PDF/DOCX/XLSX/PPTX/PNG 八附件，全部校验码正确；刷新后复读仍八码正确。
- 七种文件真实生成并通过预览菜单/附件下载控件下载；Office ZIP完整、文本标记正确、PDF与PNG有效。重开历史后再次下载全部七种，SHA256全部与首次一致。
- 橙色帆船图片真实生成，刷新后1254×1254图像显示正常，下载1175205字节。查看器控件中文。
- Python pathlib/os.path研究真实完成；期间在同页操作文件下载，研究继续完成。刷新后仍可读，PDF947749字节和DOCX156270字节导出有效且包含报告内容。停止研究的通用路径沿用此前Plus真实证据，不冒称本轮又停止了Pro任务。随后重新进入Plus和Free，分别确认原测试历史标记仍可见。
- Pro测试账本：chat6 completed、research1 completed、upload24 completed，无running；上传数含文件生成关联生命周期，不能当作24次人工附件上传。

证据：`pro-refresh-result.json`、`pro-download-results.json`、`pro-redownload-results.json`、`pro-research-export.json`、`public-pro-image.png`、`public-pro-research.png`。

本轮全量镜像回归第一次1446通过/2失败，定位为本机系统代理影响HTTPX loopback测试；测试客户端显式trust_env=False后，2项原失败通过、全量1448通过（93.25秒）。控制端176通过（3.37秒）。修复仅测试代码，提交 `8f19e8ac`，不更换公网产品镜像。证据 `mirror-pro-refresh.log`、`download-direct.log`、`mirror-pro-refresh-final.log`、`control-pro-refresh.log`。没有把首次失败隐藏。

此次恢复补齐Pro真实能力，但仍不等于原矩阵全部通过：Free上传额度0；豆包缺少可用后台自动化通路；公网活跃WS/下载恰跨到期组合仍未实测（已有真实本地socket与公网到期请求拒绝的分别证据）。先前未受影响的Plus/Free、性能30分钟、代理切换与回退证据继续沿用，产品源码仍60096fec。

## 性能

同机合成上游固定20ms；每组20次预热+100次测量。p95冷缓存并发1/4/8：基线30.31/30.77/44.24ms，候选32.93/32.16/44.96ms；暖缓存1.03/3.22/13.63ms，候选1.79/6.04/13.14ms，均满足约定门槛。30分钟7996请求0错误，FD结束稳定22，RSS约36.8MB。证据 `perf-baseline.json`、`perf-candidate.json`。这不是生产p95，也不能证明共享上游性能改善。

## 本轮诊断纠正

- 原本机DIL空白没有最终确认唯一根因。公网真实DIL显示通过，不允许反推“只有证书问题”，更未删除DIL字段冒充修复。
- 后台研究iframe24px：正确目标frame的RPC及React高度已为484，隐藏标签布局暂停；后台focus emulation后实际484，撤销临时style、刷新仍正确。属于测试环境可见性，不是产品CSS修复。
- ST导入前两次失败：独立测试worker缺mirror模块路径，发生于真正导入前；补齐测试脚本路径后真实导入和聊天成功。
- 新WS边界测试第一次未通过是测试错误使用原始签名key；改用既有pass_for派生规则后14项通过，增加HTTP真实socket后16项通过。未放宽生产鉴权。

## 清理

独立测试槽位已标deleted，其Chrome服务inactive；临时控制器停止；导入账号仅从测试槽位移除，公益原账号未动。本机本轮CA已从login keychain删除，并按SHA256确认不再存在。公网候选容器与兼容回退镜像保留供后续验收。本机仅关闭本任务两个 Chrome 标签，已恢复默认下载行为和后台焦点模拟；用户原有标签与浏览器保留。

## 可重跑命令

```sh
# mirror/
PYTHONPATH=. ../work/mirror-acceptance/venv/bin/python -m pytest -q
# mirror/control/
PYTHONPATH=.:.. ../../work/mirror-acceptance/venv/bin/python -m pytest -q
```

全量证据：`mirror-final.log/xml`、`control-complete.log/xml`。真实上游操作受测试预算限制，不自动重跑生成脚本；测试状态与凭据不得复制到报告或公共仓库。
