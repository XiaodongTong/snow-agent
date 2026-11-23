# 修复 Snow 对 ZCode 生效模型目录和套餐权益的解析

## 背景与目标

Snow 的 `delegate models --agent zcode` 用于查询执行设备上的 ZCode 套餐模型，任务首次启动也需要根据同一套账号、套餐和模型信息选模。ZCode Desktop 4.0.0 已上线 Coding Plan 的 GLM-5.4。本机对同一个已登录 BigModel 个人版账号做了两次只读对照，使用相同的 Snow 命令，仅更换目录来源。默认读取的 Desktop 安装包目录（revision 44）只返回 GLM-5.3 和 GLM-5.3-Flash；通过现有 `ZCODE_BUILTIN_PROVIDER_CONFIG_FILE` 指向 Desktop 同步的生效目录（revision 48）后，返回 GLM-5.4、GLM-5.3、GLM-5.3-Flash。两次 Start Plan 均由实时接口返回 `no_entitlement`，可用模型为空。两次任务默认仍是 GLM-5.3-Flash，本机桌面也保存了该个人套餐模型作为默认选择。官方发布记录见 https://zcode.z.ai/cn/changelog。

ZCode 4.0 的原生宿主通过客户端配置中的 `builtin_provider_config_json` 获取目录并维护生效缓存。macOS arm64 上实际文件在 `~/.zcode/v2/runtime/provider/darwin-aarch64/4.0.0/endpoint-<hash>/zcode-builtin.json`，版本、平台和服务地址共同划分目录。同目录有刷新状态文件。原生包的 `resolveZCodeBuiltinCachePaths` 和 `createZCodeBuiltinEndpointKey` 可核对定位规则。端点键使用规范化 origin 的 SHA-256 前 32 位，具体平台值以及数据根应以该版本原生行为和现有部署配置为准。

Start Plan 活动有权益时，仓库查证的真实余额记录只授予 `model:glm-5.3-flash`。安装包的 Start Plan 候选还含 GLM-5.2、GLM-5-Turbo，生效目录甚至把 GLM-5.4 放在该套餐的规则里。静态规则无法证明活动授权。另一个已复现的错误是，`inspectStartPlan` 收到显式 Flash capability、同条记录的 `show_name` 恰好匹配 GLM-5.2 时会额外返回 GLM-5.2；没有 capability 时还能把任意显示名当模型 ID。

目标是让 Snow 随 ZCode 实际使用的目录更新，准确表达目录候选、套餐连接和实时权益，并让目录查询与任务选模得到一致结果。

## 实施要求

- 追踪 `src/snow_agent/adapters/zcode.py` 的 `catalog` 和 Python 降级分支、`zcode_runtime.mjs` 的查询与任务准备、`src/snow_agent/core/model_catalog.py` 的输出与默认选择。共用生效目录定位和解析契约。保留显式目录覆盖的优先级。正常按当前数据根、平台、Desktop 版本和端点读取 ZCode 校验过的生效目录。缺失或无效时回退到安装包目录，并准确标注来源。不要串用其他版本或端点的文件，也不要把 GLM-5.4 或其他版本模型硬编码进清单。
- Coding Plan 按当前账号族和具体 Individual/Team 连接读取对应规则。区分版本目录候选、账号连接、实时权益；只有拿到相应账号级证据才确认逐模型可用性。缺少套餐规则时不要将普通 API 模板列为已经授权的 Coding Plan 模型。沿用结构化输出及跨设备调用契约，并让文本输出同样清楚。
- Start Plan 只从当前有效套餐关联的实时 `model:` capabilities 确定授权模型。用生效目录做大小写无关的 ID 规范化，保留明确授予、目录尚未收录的模型 ID。显示名可以帮助呈现，不能增加授权模型。没有权益或已过期时模型列表为空，查询失败或账号不可读时表达未知。若保留 `known_models` 作为兼容字段，明确其候选语义，避免当作当前 Start Plan 支持清单展示或据此确认默认。若原生协议确认余额耗尽或刷新时点等字段，按实际证据区分授权和剩余可用性。
- 目录查询与任务启用共用可信模型和默认选择规则。Start Plan 的优先级仅在实时确认可用时成立。Coding Plan 优先使用同一账号族、同一套餐且存在于有效目录中的桌面模型选择，其余按可验证的原生默认或有效目录顺序。清除写死 GLM-5.3-Flash 的 Coding Plan 回退。保留已运行任务的固定选模及无效时的可诊断失败语义，避免静默换套餐或模型。
- 保持 `delegate models` 为只读元数据路径。复用原生账号机制，不打印凭据、不写任务配置、不发送推理请求。既有模型和思考档元数据按真实来源表达。当前 Desktop 捆绑 CLI 为 0.18.0，Snow 的 `delegate targets` 版本探针仍以 0.17.x 为验收基线。验证查询及任务准备覆盖 4.0 的目录路径，记录此版本门槛对实际运行验收的影响。只有完成相应兼容验证后才调整已验证版本范围。

## 验收

- 用版本化 fixture 模拟安装包旧目录和生效新目录，查询和新的任务准备都能读取新模型。覆盖生效目录缺失或损坏、不同端点或版本的隔离、显式覆盖、账号不可读时的降级、个人版和团队版规则。测试加入一个替代模型 ID，证明更新不依赖模型字面量。
- 覆盖无权益、过期、接口失败、只有 Flash capability、显式 capability 与其他模型显示名冲突、纯显示名和新模型 capability。确认目录候选不会进入 Start Plan 实时列表或默认选择。覆盖 Coding Plan 的同套餐桌面默认选择和无效默认回退。
- 在可用的本机 ZCode 4.0 上优先做只读 Snow CLI 验证。确认无需环境变量覆盖即可看到生效目录中的 GLM-5.4，Start Plan 的结果随实时权益返回。若环境限制账号服务获取临时锁，区分权限错误与实际未登录，使用可安全运行的同一只读命令或注明未核实项。
- 按 `docs/testing.md` 运行相关 adapter、模型目录和任务选模回归，以及源文件大小检查。同步受影响的 CLI 使用、设计及 ZCode 模型来源文档，原位清除失效描述。遵循项目 `AGENTS.md`。
