# 手机网络性能检查

从仓库根运行。Node使用既有Playwright skill的后台有头启动器，测试不激活Chrome；Python使用项目venv。**不要运行默认无头bench.py**。这里保留同样的分位数/冷上下文/限速方法并适配用户的后台测试要求。

```sh
PERF_N=10 PERF_OUT=perf/artifacts/baseline-online.json node perf/bench/mobile.cjs
PERF_CAPTURE=1 PERF_N=1 PERF_OUT=perf/artifacts/capture.json node perf/bench/mobile.cjs
python perf/bench/verify_capture.py
python perf/bench/replay.py --port 8870
python perf/bench/replay.py --port 8871 --candidate
# 两个服务都启动后，单独执行（不并发跑其他浏览器性能测试）：
PERF_N=10 node perf/bench/paired.cjs
```

线上脚本只使用`~/.chatshare-ops/session-isolation/accounts.json`的固定A账号，不发送测试消息、不创建用户、不购买/领取权益。网站Cookie只存内存，响应录制和截图可能含测试账号信息，全部在`perf/artifacts/`，不要上传。

环境：`PERF_CASES=home,dashboard,free,plus,pro`；补测可用`PERF_CPU=4 PERF_LATENCY=150`。pair支持`PERF_WIDTH=1440`桌面截图。每个sample都新context；CDP网络限速覆盖localhost。回放只监听127.0.0.1，无数据库/后台任务/生产写入。未录制API明确404，不能伪造成功或将回放当作真实发送验收。

`ratchet.py`使用nearest-rank分位数，检查缺失case、样本少于10、任一失败、p75超过上限。失败率另报，不能用成功子集掩盖。线上时间和回放时间不能互作前后对照。

回归测试中旧文件使用`chromium.launch`，可用本目录`background-only.cjs`作为`NODE_OPTIONS=--require <绝对路径>`适配为后台有头。每个脚本finally关闭自己的浏览器；异常中断后须核对并关闭本任务的残留Chrome。保留用户浏览器。

公网首次基线的停止条件尚不包含SVG箭头实绘；最终配对已加上这一条件。捕获时会在退出上下文后收尾被取消的请求，防止长连接卡住录制。若缺少晚加载的公开文件，应从真实带hash的资源URL补录；不能伪造接口成功，也不能将缺文件的截图当成通过。

配对脚本每完成一组五页即重启自己的后台浏览器，避免长时CDP会话卡死。若测试进程中断，先将原始结果另存到ignored artifacts并记录故障，再用`PERF_START=<首个未完成组索引>`恢复；该组完整重测，只保留此前完整成对样本。页面失败不得用此机制删除重跑。

真实核心流程的静态资源验证（需既有固定A/B测试账号和线上访问授权）：保持候选replay服务运行，设置`CHATSHARE_BACKGROUND_LAUNCHER`为本目录`candidate-browser.cjs`的绝对路径，运行既有`scripts/e2e/run.cjs`的`mirrors`套件。仅录制到的同域同hash公开assets使用候选编码后的原始字节；未录制的静态资源和所有私有接口仍访问真实线上。CDP fulfill要求解压后的字节，适配器先解压候选HTTP响应再传入浏览器；该路径验证候选资源的真实回复、历史及A/B隔离，不用于报性能数字。浏览器真实HTTP解码由配对服务验证。结束保存`live-static-proof.json`并关闭任务浏览器和两个本地服务。

最终配对完成后运行`python perf/bench/summarize_pair.py`：同时核对同轮基线和已提交的`ceilings.json`，不会自动调高上限。只有全部通过后才可用`--record`把上限继续降低。原始完整页面结果和可提交的脱敏统计分开保存。

本轮回归执行目录为`/Users/Zhuanz/chat-mirror/work/mobile-performance`，Python来自`/Users/Zhuanz/chat-mirror/.venv/bin/python`。验证命令：

```sh
python -m pytest -q tests/test_public_encoding.py tests/test_public_asset_cache.py tests/test_navigation_performance.py tests/test_frontend_sync.py tests/test_resp_cache.py tests/test_m2_stream_encoding.py tests/test_fp_header_boundary.py tests/test_chat_upstream_failclosed.py
NODE_OPTIONS='--require /Users/Zhuanz/chat-mirror/work/mobile-performance/perf/bench/background-only.cjs' python -m pytest -q tests/test_preparation_unit.py tests/test_chat_ui_readiness.py
python perf/bench/summarize_pair.py
python perf/bench/visual_diff.py perf/artifacts/paired
python perf/bench/visual_diff.py perf/artifacts/desktop
```

预期：146项Python回归通过、12项后台有头浏览器回归通过；配对每项每版至少10次、无失败、候选p75不超过基线或已锁定上限；视觉差异≤0.5%，动态文字差异另作人工核对。

发布后真实公网验收：`PERF_N=10 PERF_OUT=perf/artifacts/production-cold.json node perf/bench/mobile.cjs`。`PERF_WARM=1`先在同一上下文实际打开目标页面，再测第二次打开；冷/热样本必须分开统计。热缓存预热在计时之外，预热失败直接让命令失败，保留其日志，不能当作通过。公网实测与受控回放不能混用；beta77结果见production-encoding.json、production-e2e.json及报告。

## 初始化结果有效期回归

福利入口专项使用同一成功响应延迟6秒、官网消费延迟16秒的受控实验，原始脚本与当前候选交替各10次。它证明慢初始化路径消除重复请求后的耗时变化，不代表整站或真实大陆手机提速比例。

```sh
.venv/bin/python perf/bench/prepare_init.py --baseline ff955a2 --output work/trial-latency/policies
INIT_FIXTURES=work/trial-latency/policies INIT_OUTPUT=work/trial-latency/lifetime-paired.json node perf/bench/init-lifetime.cjs
NODE_OPTIONS='--require /absolute/repo/perf/bench/background-only.cjs' .venv/bin/python -m pytest tests/test_preparation_latency.py tests/test_frontend_prewarm.py tests/test_chat_preparation.py tests/acceptance/chatshare/test_tc_004_frontend_cache.py
```

beta78 基线：新鲜入口准备不再强制回源；后台每轮最多4账号、2并发，失败账号按最近尝试让出优先级。Dashboard为有效入口准备公开依赖清单，同页面共享最多16文件/2并发，每入口默认最多4文件，实际意图或最近点击可用剩余预算；去重按完整URL，不声称跨域浏览器缓存共享。省流、2G/3G关闭推测，认证重定向只在真实点击时发生。初始化在途超时15秒、完整成功结果复用15秒，仍仅同页面单次消费。

### Composer sprite scheduling (2026-09-26)

`composer-icons.cjs` compares the currently running pre-optimization server with
exactly the candidate icon script added at document start, without request
interception. Run from repository root with `PERF_STORAGE_STATE` pointing to a
mode-600 authorized browser state, `ENTRY_OUT` under ignored `work/`, and
`ENTRY_KINDS=benefits-plus,paid-pro PERF_N=10 node perf/bench/composer-icons.cjs`.
The account must already have those entries; the probe never creates entitlements
or sends messages. It refuses a baseline that already contains the candidate.
Each sample uses a fresh mobile-sized headful background context; no bandwidth
throttling is applied. Raw samples retain CDP queue/TTFB and resource timings.
Results can resume from the existing output; screenshots only on the first pair
and bounded to five seconds so late fonts cannot stall the measurement runner.
These are live-network measurements, not claims about a real mobile carrier.

### Classic 路由发现配对实验

`route-hints.cjs` 在尚未包含 route-hints 的服务上运行。两个分支均通过 CDP 重放同一 HTML、均注入官网图标候选；只在 candidate 添加由当前 HTML 生成的 route hints，因此用于隔离模块发现的增量收益。不能把拦截重放的绝对耗时当作部署后直连耗时。未知模板保留并记录 `hintFound=false`，不得当作成功优化样本。

```sh
PERF_STORAGE_STATE=/private/path/state.json \
ENTRY_OUT=work/route-hints-paired.json ENTRY_KINDS=benefits-plus,paid-pro \
PERF_N=10 PERF_WEAK=1 node perf/bench/route-hints.cjs
```

默认每个全新上下文先冷启动、再从Dashboard重复进入；后者复用HTTP缓存、连接与合法设备cookie。`PERF_WEAK=1` 表示CDP 4Mbps下行/1Mbps上行/150ms延迟的受控实验，不代表真实手机基带、CPU和信号变化；默认不额外限速。测试只填草稿、不发送。私密state必须来自授权测试用户，原始输出0600保存在ignored work目录；浏览器后台有头并在finally关闭。每档每分支10个有效点击之外的失败也保留，报告分开列出登录环境失败、入口失败及聊天就绪超时。

### Dashboard 公共资源准备配对实验

在 beta78 基线上使用下列参数，两个分支都带图标和路由/中文提示，仅 candidate 替换 Dashboard 准备脚本与公开资源清单。冻结候选代码后再开始，不把中途修改前后的样本合并。

```sh
PERF_STORAGE_STATE=/private/path/state.json \
ENTRY_OUT=work/dashboard-prefetch-paired.json ENTRY_KINDS=benefits-plus,paid-pro \
PERF_N=10 PERF_WEAK=1 PERF_CACHE_STATES=cold PERF_PREPARE=1 PERF_DWELL_MS=20000 \
node perf/bench/route-hints.cjs
```

Dashboard 停留20秒是提前准备窗口，不计入点击后的耗时，但必须随结果报告。每镜像域公平轮转，最多48文件，每页128文件，6并发（三域各2项）；显式省流模式停用。此实验的旧服务不返回 `prepared_url`，因此只证明公共资源预取收益，不证明原生完整页面预渲染收益。原生激活需在部署后另测 `navigation.activationStart` 和 `chatshare-activation-validation-end`；正常入口回退也必须通过。
