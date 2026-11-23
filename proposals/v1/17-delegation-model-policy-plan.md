# 委派模型的成本与质量策略

## 背景

Snow 委派给 Cursor 时，未显式选模会沿用原生 CLI 的选择。此前本机一次无选模委派实际启动了 Grok 4.5 Low。

ZCode 4.0 同步后的个人 Coding Plan 生效目录已列出 GLM-5.4、GLM-5.3 和 GLM-5.3-Flash。Start Plan 的可选模型由当前有效权益决定。已核实的活动只授予 GLM-5.3-Flash，本机最近一次实时查询无有效权益。生效目录读取和 Start Plan 权益判定由独立修复交付，本方案以它们输出的套餐候选和实时权益为选模依据。

- **Cursor** 的 Grok 4.5、4.6、4.7 标准档输入、缓存读和输出单价相同。Grok 4.7 标准档和 Fast 档每百万输出 token 分别为 $6 和 $12，超过 256K 输入还有长上下文计价。Composer 2.5 标准档和 Fast 档每百万输出 token 分别为 $2.50 和 $15，输入单价也相差 6 倍。Cursor 将 Grok 4.7 定位为复杂长任务的旗舰模型。 [Grok 4.5](https://prod.cursor.com/docs/models/grok-4-5) · [Grok 4.6](https://prod.cursor.com/docs/models/grok-4-6) · [Grok 4.7](https://prod.cursor.com/docs/models/grok-4-7) · [Composer 2.5](https://cursor.com/docs/models/cursor-composer-2-5)
- **智谱** 官方个人 Coding Plan 积分表显示，GLM-5.4 的输入、输出抵扣系数分别为 4.6 和 16，GLM-5.3 分别为 6.9 和 24。按相同积分预算和同类输入输出计算，可用量约为 1.5 倍，实际用量受缓存命中和使用时段影响。GLM-5.3-Flash 的抵扣系数更低，可作为低消耗备选。 [智谱套餐概览](https://docs.bigmodel.cn/cn/coding-plan/overview) · [Z.ai 套餐概览](https://docs.z.ai/devpack/overview)

## 目标

由 Snow 集中维护并版本化委派选模策略。策略表达禁用、默认、显式授权和候选顺序，模型换代、价格或套餐变动时，可以独立调整规则。执行端用自己账号当前可用的型号和档位作选择，同一套规则适用于本机及配对设备上的 Coding 和 Free 委派。

## 需求

### 首版选模规则

| 委派目标 | 允许与禁止 | 自动选择 |
| --- | --- | --- |
| Cursor | Composer 2.5 只允许标准档。Grok 4.7 允许标准档，Fast 仅在该任务明确请求且账号支持时允许。Grok 4.5、4.6 的所有变体均禁止。只使用上述已批准的明确型号，Auto 或其他动态路由不进入候选。 | 保留当前合规的模型选择并使用标准档。当前选中 Composer 2.5 Fast 或 Grok 4.7 Fast 时，自动选择同型号的标准档。当前选择被禁止、未知或不可用时，优先 Composer 2.5 标准档，再选 Grok 4.7 标准档。 |
| ZCode 个人 Coding Plan | 只允许 GLM-5.4 和 GLM-5.3-Flash。所有 ZCode 套餐均精确禁用 GLM-5.3，GLM-5.3-Flash 是独立型号。 | 当前套餐通道实际支持 GLM-5.4 时优先使用，否则选可用的 GLM-5.3-Flash。 |
| ZCode 免费权益 | 只从当前账号的有效免费模型权益取候选，例如 Start Plan 实时结果。 | 从有权益且合规的候选中选质量优先级最高的一项。首版顺序为 GLM-5.4、GLM-5.3-Flash，每项均须有当期授权。免费权益无合规候选时，已有合规的 Coding Plan 连接可按该套餐规则承接。 |
| ZCode 团队 Coding Plan | 按团队权益应用 GLM-5.3 禁止规则。 | 按现有团队选择顺序在合规候选中选取。 |

以执行端原生标识识别模型与档位，覆盖大小写、别名和可组合的变体。Cursor 的思考强度和 Fast 分别判断，High 可以用于标准档。继承的原生默认值不能作为 Fast 的授权。显式请求被禁止、已固定的模型不再合规，或者没有可用的合规候选时，报告具体原因和可用替代项，避免启动后由原生默认值代选。任务各轮使用已固定且仍合规的选择。目录能区分账号原生可见项、Snow 允许项以及最终默认选择，便于提交前核对。

### 事实来源与策略更新

| 需要确认的事实 | 优先来源 |
| --- | --- |
| 某个账号现在能用哪些型号、档位和套餐 | 执行端 Cursor 原生模型目录。ZCode 的账号连接和同步后的生效目录用于确定对应套餐候选，实时权益用于确认免费的授权模型。公开发行说明用于确认发布范围。 |
| 单价、计量与套餐规则 | Cursor 官方产品价格和档位文档，智谱或 Z.ai 对应地区的套餐、积分与用量文档。记录适用产品、套餐、价格口径和查证日期。 |
| 在 Snow 委派任务上的质量和成本 | 同组代表性项目任务的验收通过率、完成总成本（计入重试）和耗时。独立评测可以提供相近 Agent、模型和思考档位的参考。 [Artificial Analysis Coding Agent Index API](https://artificialanalysis.ai/data-api/docs/reference) |

可机器读取的通用目录适合补充模型身份和公开 API 价格，例如 Models.dev 与 OpenRouter。套餐实际权益和渠道差异仍由原生账号数据与供应商文档确认。Snow 的允许名单和偏好顺序随核验结果更新。新型号进入目录只代表有了候选，零标价也不足以证明有免费权益。任务启动使用已经确认并随项目交付的规则。价格页面或第三方目录临时不可用时，仍按现有规则和执行端可验证的可用性选模。 [Models.dev](https://models.dev/) · [OpenRouter 模型目录 API](https://openrouter.ai/docs/api/api-reference/models/get-models)

## 验收标准

1. Cursor 在原生默认指向禁用模型、Fast 或 Auto 时，实际启动明确的允许标准档。Composer 2.5 Fast 和 Grok 4.5/4.6 的显式提交被拒绝。Grok 4.7 仅在显式请求且账号支持时实际使用 Fast。以原生启动或会话记录核对模型及档位。
2. ZCode 个人 Coding Plan 在 GLM-5.4 实际可用时使用 GLM-5.4，只有 GLM-5.3-Flash 合规可用时使用 Flash。Start Plan 仅授权 Flash 时使用 Flash，即使生效目录也列有 GLM-5.4。二者均获当期授权时选择 GLM-5.4。任一套餐只剩 GLM-5.3 时，报告无合规候选并且不启动该型号。
3. 目录给出的策略默认与同一权益下的实际启动一致。配对执行、续接和重试不能用旧默认绕过禁用规则。通过调整策略数据即可更换首选模型、改动档位授权或调整免费模型排名。上游新型号、价格来源故障和未知账号权益都不能自动放开禁用项。

**同步审视测试与文档 harness**：调研当前测试 harness 和文档 harness 是否包含会维持、校验或重新生成与本次需求相违背内容的规则、断言或基线；如有冲突，方案必须把相应调整纳入需求和验收范围，不能只要求修改业务实现。未发现冲突时不虚构额外工作，且仍遵守本方案不预设具体文件和改法的边界。
