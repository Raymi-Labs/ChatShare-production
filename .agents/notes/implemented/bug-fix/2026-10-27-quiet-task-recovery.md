# Agent Note: 当前轮恢复默认静默

Status: implemented

## Problem

先前当前轮提示把后台诊断状态变成固定横幅；恢复 sessionStorage 一律标不确定、首页允许显示、完成不清理。旧 cs-task-recovery 还有另一条全局横幅。

## Decision

采用用户已批准的体验：正常生成/工具执行/完成与短暂续流不增加提示。确知浏览器传输失败后至少30秒，仅当前对话对应回复附近且无原生进度/错误反馈时补充“暂时无法更新这条回复。”及只读“查看最新回复”。不刷新、跳页、生成重放或改草稿。原生续流实际收到数据即消隐；恢复保存记录不制造新故障。后台完成审计、保活、预算、授权不变。

## Alternatives considered

固定横幅容易发现，但跨对话残留且把正常恢复暴露成错误，用户明确否决。router.revalidate 看似可复用；当前原站 loader 返回 conversation:null，Chrome 实测未读会话，不可作为恢复。直接改原生 DOM 渲染最终内容会绕过原生文件和工具组件，不能冒充恢复。

## Testing

原始流字节及背压保持；正常长任务、短断线、终态、主页与换对话无额外通知；真实恢复失败30秒后才局部展示；原生错误去重；按钮只读取原任务，草稿/URL/滚动不变。两分支独立 staging 与生产证据分开记录。

## Consequences

上游 DOM 和客户端数据层会变化，定位必须以当前实际结构验证；无法可靠识别时不把全局提示作为兜底，不伪造完成。

## Related notes audit

[回答交付与历史回退](2026-11-05-stream-delivery-history-regression.md)取代原生DOM complete直接清除传输失败、thinking永久压制失败提示的判据；短时正常恢复安静、局部提示、不重新生成的边界保留。

[long-task-stream](../../implemented/bug-fix/2026-10-27-long-task-stream.md) 部分重叠：传输和后台契约保留，前台横幅决定由本篇取代。历史读取预算笔记与本改动不冲突。

当前代码本地回归：静默契约 RED→GREEN；商业 mirror全套1560通过，CI通过。Chrome独立公网工具/断流恢复/只读成功与429失败/原生反馈去重已验证；精确生产发布事实见 RELEASE_PLAN。

手动结果读取复用当前queryFn，只有成功才setQueryData。Chrome证明直接query.fetch失败会污染原生error状态并卸载输入框，故不使用它。读取30秒超时、30秒点击预算，失败保留原内容/草稿；不得用query状态或原生complete替代后台完成审计。
