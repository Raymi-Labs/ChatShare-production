# 90 调研记录（2026-09-29）

每条标注来源类型。A：官方文档或标准；B：研究机构或公开实验；C：从业者文章、厂商博客；D：论坛经验帖。C、D 只作参考，不能单独支撑产品承诺。

## 行业与供给

| 结论 | 来源 | 等级 |
|---|---|---|
| OpenAI 条款禁止共享账号凭据或让他人使用账号 | [OpenAI Terms of Use](https://openai.com/policies/row-terms-of-use/) Registration 条 | A |
| 2026-06-05 一次大批封号，被封号中 Plus 约七成、Pro 约三成（楼主目测）；回帖多认为是官方误封，部分已解封 | [linux.do 2312312](https://linux.do/t/topic/2312312) | D |
| 社区推测的风控信号：IP/设备来回变、额度频繁打满、黑卡代充、违规警告、邮箱和手机号权重 | 同上 | D |
| 网页端 Pro 风控比 Codex 严，需静态 IP、禁止多设备同时用，一般用指纹浏览器管控 | [linux.do 2527971](https://linux.do/t/topic/2527971) | D |
| 市面拼车价格约 27 元/月起（Plus 合租） | [合租推荐页](https://sites.google.com/view/anyofai/chatgpt-plus-hezu) | D，推广页 |
| 行业利润率 | 未找到可信来源 | 无 |

## 续费

| 结论 | 来源 | 等级 |
|---|---|---|
| 腾讯云包年包月：到期前 7/5/3/1 天和当日提醒；到期约 48 小时后停服进回收站；保留 15 天可续费恢复，新周期从原到期日起算；超期释放 | [腾讯云 欠费说明](https://cloud.tencent.com/document/product/213/2181)、[回收或恢复实例](https://cloud.tencent.com/document/product/213/4931) | A |

## 转化、激活与引导

| 结论 | 来源 | 等级 |
|---|---|---|
| Gradual engagement：先让用户体验核心价值，推迟注册；Twitter 注册流程加一步但完成率 +29% | [Sign Up Forms Must Die](https://alistapart.com/article/signupforms/)、[Twitter 案例](https://articles.centercentre.com/twitter_sign_up/) | C（经典） |
| SaaS 落地页应只有一个主行动，卖结果而非功能，展示真实产品 | [Tenet](https://www.wearetenet.com/blog/how-to-design-saas-landing-pages)、[Landingi](https://landingi.com/blog/saas-landing-pages/) | C |
| 开场教程打断用户；70 人实验中看与不看教程任务成功率无显著差异（91% vs 94%），看的人觉得任务更难 | [NN/g Mobile Tutorials](https://www.nngroup.com/articles/mobile-tutorials/) | B |
| 推荐上下文帮助（pull revelation），可关闭、可再次调出 | [NN/g Onboarding Tutorials vs. Contextual Help](https://www.nngroup.com/articles/onboarding-tutorials/) | B |
| 引导清单平均完成率 19.2%（188 家公司），3–5 项最佳 | [Tour Kit 引用 Userpilot 2025 基准](https://usertourkit.com/blog/onboarding-checklist-psychology) | C |
| Endowed progress：预先盖 2 个章的洗车卡完成率 34%，空白卡 19% | Nunes & Drèze 2006，转引自 [Kompassify](https://kompassify.com/blog/onboarding-progress-bar-guide) | B（转引，原文未读） |
| Aha moment 定义与激活 | [Amplitude](https://amplitude.com/blog/aha-moment) | C |
| Reverse trial：注册即给付费功能，到期降回免费版；约 20% 转化提升，前提是试用期内真正用到付费功能 | [Elena Verna](https://www.elenaverna.com/p/10-pricing-and-packaging-optimizations)、[Amplitude](https://amplitude.com/blog/reverse-trial) | C |

## 邀请与活动

| 结论 | 来源 | 等级 |
|---|---|---|
| Dropbox：被邀请人奖励作为「朋友送的礼物」呈现；奖励在验证邮箱和安装后发放；所有用户默认有链接；邀请状态实时可见 | [Referral Rock](https://referralrock.com/blog/dropbox-referral-program/)、[WPLoyalty](https://wployalty.net/dropbox-referral-program/) | C |
| 按注册发奖最容易被刷；按首次付费发奖显著减少作弊但降低完成率；同 IP 只标记复核，不直接拒绝 | [Let's Build](https://letsbuildsolutions.com/blog/system-design/designing-a-referral-and-invite-system-double-sided-rewards-fraud-prevention-and-attribution-tracking-at-scale/) | C |

## 会话与性能

| 结论 | 来源 | 等级 |
|---|---|---|
| NIST SP 800-63B-4：AAL1 整体超时建议不超过 30 天，空闲超时可不设；AAL2 为 24 小时、空闲 1 小时 | [NIST AAL](https://pages.nist.gov/800-63-4/sp800-63b/aal/) | A |
| 1 秒内加载完不需要骨架屏或加载动画；骨架屏适合 2–10 秒整页加载；超过 10 秒用进度条；骨架屏不能替代性能优化 | [NN/g Skeleton Screens 101](https://www.nngroup.com/articles/skeleton-screens/) | B |
| 136 人实验中骨架屏主观等待评价最差 | [Viget](https://www.viget.com/articles/a-bone-to-pick-with-skeleton-screens) | C，小样本 |
| INP 于 2024-03-12 取代 FID；良好标准 INP ≤ 200ms（第 75 百分位） | [web.dev](https://web.dev/blog/inp-cwv-launch) | A |

## 对之前对话内容的更正

| 之前的说法 | 更正 |
|---|---|
| 行业毛利率 40–50% | 无来源，作废。按内部成本算，满员账号毛利 Plus 约 20%、Pro 约 0% |
| Plus 封号率约 70%，Pro 约 30% | 是一次事件中被封账号的构成，楼主目测，不是封号率 |
| 骨架屏提升 20–30% 感知速度，Dashboard 用骨架屏 | 来源为 C 级；NN/g 结论是 1 秒内不需要；改为服务端直出首屏 |
| 目标 FID < 100ms | FID 已于 2024 年废弃，改用 INP |
| 推荐登录保持 7 天、「记住我」30 天 | 改为 30 天滑动有效期，依据 NIST AAL1 |
| 产品介绍页完全缺失 | 已存在（`/` 匿名访问即为落地页），问题是内容和效果 |
| 腾讯云 IAM 登录保持 1–48 小时 | 那是云控制台子账号的设置，不适用于消费产品，已删除 |
