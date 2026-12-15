# 模型推理状态的跨请求延续

面向协议适配层（`core/model_*.py`）的参考文档：解释各供应商协议如何表示"模型自己的思考"、如何在多轮请求间延续这份思考、延续失败时会发生什么，以及本项目采取的隔离与回放规则。

阅读顺序建议：第 1 节建立问题，第 2 节按协议展开，第 3 节横向对比，第 4 节是本项目的落地规则，第 5 节是可直接迁移的经验，第 6 节是自测题。

---

## 1. 问题定义：为什么"思考"需要延续

### 1.1 Agent 循环的本质是多次无状态请求

```
用户: 修好这个测试失败
   │
   ├─ 请求 ①  user + system                         → 模型: 思考A + tool_call(Read)
   ├─ 本地执行 Read                                  → 工具结果
   ├─ 请求 ②  user + assistant(思考A) + tool_result   → 模型: 思考B + tool_call(Edit)
   ├─ 本地执行 Edit                                  → 工具结果
   ├─ 请求 ③  user + assistant(思考A,B) + 两个 tool_result → 模型: 思考C + 最终答案
   │
   └─ 三个独立 HTTP 请求，服务端不保留任何东西
```

每个请求都只携带"请求体里有什么就有什么"。服务端没有会话、没有上一轮的隐式状态。因此**任何需要跨请求延续的东西，都必须由客户端显式回放**。对话历史、工具调用、工具结果、推理状态，四者都是这样延续的。

推理状态是其中最特殊的一项，原因有三：

1. **它不可重建**。工具结果可以重新读文件，但模型当时的"推理路径"（为什么选了这个文件而不是那个）无法从任何其他数据推导出来。
2. **它不是纯展示**。很多供应商把思考文本渲染成"摘要"，看上去像自然语言，但对模型而言它是**状态载体**：模型的下一轮采样以它为条件。丢掉它，模型就是"失忆重来"，可能重复已经试过的路径。
3. **它的合法性由服务端定义**。回放什么、放在什么字段、能不能改动、跨模型能不能用，各协议规则不同。发错字段不是"效果变差"，是 **400**。

### 1.2 三层语义必须分开看

```
┌─────────────────────────────────────────────────────────┐
│ 第 3 层  可见对话   user/assistant 文本、工具调用与结果  │
│                  → 客户端全权负责，回放即可，无协议约束     │
├─────────────────────────────────────────────────────────┤
│ 第 2 层  推理状态   thinking / reasoning_content /      │
│                  reasoning item / encrypted_content     │
│                  → 协议强约束：字段、位置、顺序、完整性     │
│                  → 跨请求延续的真正难点                    │
├─────────────────────────────────────────────────────────┤
│ 第 1 层  会话锚点   provider session id、response id、  │
│                  签名、加密块                            │
│                  → 服务端用于验证"这段确实是我上次的"      │
└─────────────────────────────────────────────────────────┘
```

大部分实现错误来自把第 2 层当成第 1 层处理：以为"把思考文本放回 messages 里"就完事了。实际上第 2 层能不能回放，由第 1 层的锚点机制决定。

---

## 2. 各协议的技术机制

### 2.1 Anthropic Messages：签名 = 加密的完整推理副本

Anthropic 的 `thinking` 块有两个字段：

```json
{
  "type": "thinking",
  "thinking": "Let me break this down. The question has two parts...",
  "signature": "WaUjzkypQ2mUEVM36O2Txu...."
}
```

关键事实：

- **`signature` 是完整推理的加密副本**，不是对 `thinking` 文本的签名。服务端解密 `signature` 就能还原出未经摘要的原始推理，用于构造下一次请求的 prompt。
- 因此 **`thinking` 文本可以是空的**（`display: "omitted"` 时服务端只返回签名，不返回思考文本），但 `signature` 必须在。
- `thinking` 字段是**摘要**，由另一个模型生成，计费按原始推理长度算。摘要文本被篡改不影响服务端——服务端以签名里的内容为准。
- `redacted_thinking` 块是"内容被安全过滤后不可展示"的推理，只有一段加密数据，同样必须原样回传。

**回放的硬规则**（违反即报错或静默丢块）：

| 规则 | 说明 |
| --- | --- |
| 原样回传 | thinking 块必须完整、不修改地随 tool_use 一起回传 |
| 顺序不可动 | 最新一条 assistant 消息内，连续 thinking 块的顺序必须与原始响应完全一致，不能重排、编辑或部分丢弃（含 `redacted_thinking`） |
| 工具轮内必回 | 一次工具调用轮内必须回传 thinking 块，否则 Claude 无法续接推理 |
| 跨轮建议全回 | 跨轮回传由服务端按模型决定保留与否：keep-all 模型保留全部旧 thinking 并计入输入 token；last-turn-only 模型自动剥离旧 thinking |
| 前缀检查 | 新模型上做 prefix check：system/tools/更早消息一旦被改写，其后的 thinking 块全部失效，可能 400 |
| 会话绑定 | preserved thinking 模型上，块绑定到产生它的那次对话；拿到别的会话的块会报 "The block is bound to a different conversation" |
| 跨模型读取 | 不同模型能读彼此 thinking 的范围是白名单；读不了的块被服务端忽略或丢弃，且不计费 |

**时序图（Anthropic Messages，含一次工具调用）**

```
客户端                                  Anthropic 服务端
  │                                            │
  │ ① POST /v1/messages                        │
  │   messages=[user]                          │
  │   thinking={type:enabled,budget_tokens:N}  │
  │───────────────────────────────────────────▶│
  │                                            │ 生成：思考 + tool_use
  │                                            │ 签名 thinking（含加密副本）
  │ ② SSE content_block_start(thinking)       │
  │   content_block_start(text)                │
  │   content_block_stop                       │
  │   content_block_stop                       │
  │◀───────────────────────────────────────────│
  │ 本地执行 tool                              │
  │                                            │
  │ ③ POST /v1/messages                        │
  │   messages=[                              │
  │     user,                                  │
  │     assistant{thinking{signature}, tool_use},│ ★ thinking 块原样回传
  │     user{tool_result}                      │
  │   ]                                        │
  │───────────────────────────────────────────▶│
  │                                            │ 服务端：解密 signature 还原
  │                                            │ 原始推理 → 拼进 prompt
  │                                            │ ★ prefix check：更早消息是否被改
  │                                            │ ★ 会话绑定：块是否属于本对话
  │ ④ 续接生成，返回新的 thinking+signature    │
  │◀───────────────────────────────────────────│
```

如果第 ③ 步客户端把 thinking 块丢了或改了顺序：prefix check 失败 → 400；或者模型读不了 → 静默丢弃（不报错，但推理连续性断裂，效果上等同于失忆）。

### 2.2 OpenAI Responses：reasoning item + 加密推理内容

Responses 的推理不是消息上的一个字段，而是**输出数组里的一等公民**：

```json
{
  "type": "reasoning",
  "id": "rs_...",
  "summary": [ { "type": "summary_text", "text": "..." } ],
  "encrypted_content": "gAAAA...",
  "status": "completed"
}
```

关键事实：

- **原始推理 token 从不返回**。客户端能看到的只有 `summary`（摘要）与 `encrypted_content`（密文）。
- **有状态模式**（`store: true` 或绑定会话）：服务端保存 response，客户端用 `previous_response_id` 续接，无需回放 item。
- **无状态模式**（`store: false`，或组织启用了 Zero Data Retention）：服务端不保存任何东西，**推理必须靠 `encrypted_content` 密文回放**。这是本项目使用的模式（会话历史完全本地管理，天然无状态）。
- `include: ["reasoning.encrypted_content"]` 是兼容写法；无状态模式下 `encrypted_content` 默认就会返回。
- **密文只有服务端能解**，客户端既不能伪造也不能读懂——这是三家里"是不是我自己的"最强的一档。
- `reasoning.context` 控制跨轮可用性：`current_turn`（默认，早期模型）只渲染本轮推理；`all_turns`（GPT-5.6 系列默认）把历史兼容推理项渲染进下一次采样。
- **服务端会主动丢弃推理项**，并给出明确原因：

| 原因 | 触发条件 |
| --- | --- |
| `prefix_mismatch` | 推理项之前的历史被改写（重写工具结果、删用户消息） |
| `end_user_mismatch` | `safety_identifier` 与产生该项的请求不一致 |
| `model_mismatch` | 跨模型族或换成更弱的模型 |
| `organization_mismatch` | 跨组织/跨工作区/跨用户复用 |
| `turn_boundary` | 来自更早的轮次而模型只用 `current_turn` |

- **phase 区分助手消息阶段**：Responses 的 assistant 消息可带 `phase`，区分过程中的说明（`commentary`）与最终答案（`final_answer`）。合并这两段会同时破坏用户可读性和模型的续接。

**时序图（OpenAI Responses，无状态 + 工具调用）**

```
客户端                                  OpenAI 服务端
  │                                            │
  │ ① POST /v1/responses                       │
  │   store=false                              │
  │   input=[user]                             │
  │   include=["reasoning.encrypted_content"]  │
  │───────────────────────────────────────────▶│
  │                                            │ 内部：reasoning tokens（不可见）
  │                                            │ 产出：reasoning item(含密文)
  │                                            │       + function_call item
  │ ② SSE response.reasoning_summary_text.delta│
  │   response.output_item.done(reasoning)     │
  │   response.output_text.delta               │
  │   response.output_item.done(function_call) │
  │   response.completed(含 usage 与完整 output)│
  │◀───────────────────────────────────────────│
  │ 本地执行 tool                              │
  │                                            │
  │ ③ POST /v1/responses                       │
  │   store=false                              │
  │   input=[                                 │
  │     user,                                  │
  │     reasoning{id, encrypted_content},  ★ 密文原样回放
  │     function_call{call_id,...},            │
  │     function_call_output{...}              │
  │   ]                                        │
  │───────────────────────────────────────────▶│
  │                                            │ 解密密文 → 还原推理 token
  │                                            │ 校验：id / 模型族 / 组织 /
  │                                            │       前缀 / 用户标识
  │                                            │ 不匹配 → 丢弃该 item（计费照旧）
  │ ④ 续接生成                                 │
  │◀───────────────────────────────────────────│
```

### 2.3 Chat Completions + DeepSeek：明文回声，把信任交给客户端

这是三种机制里最弱的一档，也是最容易踩坑的一档。

DeepSeek 的思考模式在 Chat Completions 上表现为 assistant 消息上的一个**非标准字段**：

```json
{
  "role": "assistant",
  "content": "最终答案",
  "reasoning_content": "思维链全文",
  "tool_calls": [ ... ]
}
```

#### DeepSeek 到底靠什么"保障发来的思考是他自己的"

严格说：**它不保障，它只是相信**。服务端对 `reasoning_content` 没有签名、没有密文、没有会话绑定，能做的只有三件事：

1. **位置绑定**：`reasoning_content` 只能出现在 assistant 消息上，且与该消息的 `content` / `tool_calls` 同属一轮。服务端按消息序列与 `tool_call_id` 定位这一轮，把思考拼到该轮的上下文里。
2. **形状校验**：请求带 `tools` 时，历史中的 assistant 消息必须带 `reasoning_content` 键。**完全省略该键 → 400**（典型报错：`The reasoning_content in the thinking mode must be passed back to the API.`）；传空串能通过 schema 校验但没有连续性收益。
3. **语义拼接**：服务端把这些文本原样拼进下一次采样的上下文，模型因此"看到自己上一次的思考"，推理链得以延续。

因此服务端**不能**做到的两件事，恰恰是"是不是我自己的"的关键：

- **不能证明来源**：中间层完全可以伪造一段 `reasoning_content` 塞进 assistant 消息，服务端照单全收。伪造的思考会被拼接进上下文，被模型当成"我上一步就是这么想的"来继续推理。
- **不能检测篡改**：改一个字服务端也不报错。被改过的思考同样进入上下文，模型的结论可能因此偏移。

也就是说，DeepSeek 路线上"思考是自己的"这件事，**唯一的保障来自客户端的纪律**：

```
这段文本必须  ① 确实来自该模型同一次响应的 reasoning_content
              ② 未被任何中间层剥离、截断或改写
              ③ 原样、按原位置回放给同一条路由
```

客户端一旦违反第 ② 条，后果分两种：
- 剥离/丢失 → 下一次带 `tools` 的请求 **400**，整个会话从那一刻起持续失败（坏历史会被反复重放）。
- 改写/伪造 → 不报错，但模型沿着被污染的"假记忆"继续推理，结论悄悄跑偏。

#### 回传义务随 `tools` 而变

DeepSeek 的规则是分情况的，这一点极易被忽略：

| 请求是否带 `tools` | `reasoning_content` 的处理 |
| --- | --- |
| 带 `tools` | **必须**原样回传此前**所有轮次**的 `reasoning_content`（即使那一轮模型没有发起工具调用）。缺失 → 400。这些内容会被拼进上下文。 |
| 不带 `tools` | **不需要**回传；即使传了，服务端也会忽略，不会拼进上下文。 |

早期 `deepseek-reasoner` 模型的规则不同（普通多轮夹带 `reasoning_content` 直接 400，必须先删掉），当前思考模式默认开启的模型改成了上面的规则。

**时序图（DeepSeek Chat Completions，带工具，含两条失败分支）**

```
客户端                                  DeepSeek 服务端
  │                                            │
  │ ① POST /chat/completions                   │
  │   model=deepseek-v4.1-flash                │
  │   messages=[user]                          │
  │   tools=[Read, Edit, ...]                  │
  │───────────────────────────────────────────▶│
  │                                            │ 思考模式默认开启
  │ ② SSE delta.reasoning_content (思维链)     │
  │   delta.content / delta.tool_calls         │
  │   finish_reason=tool_calls                 │
  │◀───────────────────────────────────────────│
  │ 客户端必须保留完整 assistant 消息：          │
  │   {role, content, reasoning_content,       │
  │    tool_calls[]}   ← 整体对象，最不容易丢字段│
  │                                            │
  │ 本地执行 Read                              │
  │                                            │
  │ ③ POST /chat/completions                   │
  │   messages=[user, assistant(含思维链), tool]│
  │   tools=[...]                              │
  │───────────────────────────────────────────▶│
  │                                            │ 形状校验：assistant 消息是否有
  │                                            │ reasoning_content？
  │        ┌───────────────────────────────────┤
  │        │ 有 → 拼进上下文 → 续接推理 ✓       │
  │        │ 无 → 400 "reasoning_content must  │
  │        │       be passed back to the API"  │
  │        │       ★ 坏历史入库 → 之后每次请求 │
  │        │         都会 400，直到人工修历史   │
  │        └───────────────────────────────────┘
  │ ④ 续接生成                                 │
  │◀───────────────────────────────────────────│
```

**失败时序（最常见的真实故障）**

```
代理/序列化层只重建 {role, content, tool_calls}
        ↓ 丢掉 reasoning_content
客户端看起来一切正常（第一次请求成功、工具也执行了）
        ↓
第二次请求（带 tools）→ 400
        ↓
会话历史里那条坏 assistant 消息仍在 → 每次重试都 400
```

这解释了为什么"第一轮正常、一进工具调用就 400"是这类问题的典型症状：**错误不在工具 schema，而在历史重建环节丢了字段**。

#### DeepSeek 也有 Anthropic 形态的端点

DeepSeek 同时提供 Anthropic 兼容端点（`base_url=https://api.deepseek.com/anthropic`）。在那个形态下，同一条规则换了形状：思考保留在 `content` 数组的 `type: "thinking"` 块里，必须原样保留；丢了同样是 400。协议不同，但"客户端是唯一守门人"的性质完全一样。

---

## 3. 横向对比

| 维度 | Anthropic Messages | OpenAI Responses | DeepSeek / Chat Completions |
| --- | --- | --- | --- |
| 推理载体 | `thinking` 块 + `signature` | `reasoning` item + `encrypted_content` | assistant 消息的 `reasoning_content` |
| 客户端可见思考 | 摘要（可为空） | 仅摘要 | 思维链全文（明文） |
| 服务端能否验证"是自己发的" | **能**：签名解出副本；前缀/会话/模型白名单校验 | **能**：密文不可伪造；id/模型族/组织/前缀/用户校验 | **不能**：只校验存在与形状 |
| 篡改能否被检测 | **能**（签名不匹配 / prefix check） | **能**（密文损坏即解密失败或校验不通过） | **不能** |
| 伪造能否被检测 | **能** | **能** | **不能** |
| 跨模型/跨组织复用 | 白名单内可读，否则丢弃 | 按 `model_mismatch` 等原因丢弃 | 不校验（也不会报错） |
| 无状态下的延续方式 | 回传签名块 | 回放完整 output items（含密文） | 回传 `reasoning_content` 文本 |
| 回传义务 | 工具轮内必回，顺序不可变 | 与 function_call 配对，按原序回放 | 带 `tools` 时必回所有轮次 |
| 违规的表现 | 400 / 静默丢块 | 静默丢 item（计费照旧） | 400（带 tools）或忽略（不带 tools） |
| 主要故障模式 | 改写 thinking 文本、丢块、换序、改更早消息 | 丢 output item、改写历史前缀、跨模型复用 | 中间层丢字段 → 持续 400 |

**一句话总结**：

> Anthropic 用**签名**让你能验证思考的真实性与完整性；OpenAI 用**密文**让你既伪造不了、也读不懂；DeepSeek 什么都不给，只把明文交给你，说"请相信它，并原样带回来"。

因此在本项目里，协议越弱，客户端的来源隔离就越必须严格——这是后文所有规则的根本动机。

---

## 4. 本项目的落地规则

代码位置：

| 关注点 | 文件 |
| --- | --- |
| 协议中立的消息与部件 | `core/model_messages.py` |
| 抽象基类、来源指纹、助手消息封装 | `core/model_adapter_base.py` |
| Chat Completions 编码 | `core/model_openai.py` |
| Responses 编码与输出重建 | `core/model_openai_responses.py` |
| Anthropic 编码 | `core/model_anthropic.py` |
| 会话持久化编解码 | `core/agent_session_codec.py` |
| 端点/模型能力目录 | `core/provider_catalog.py` |

### 4.1 协议中立层：推理有四种形态

```python
TextPart(text, phase=None)              # 普通文本；phase 区分 commentary / final_answer
ThinkingPart(thinking, signature=None)  # 明文思考；signature 非空表示 Anthropic 签名块
RedactedThinkingPart(data)              # Anthropic 被安全过滤的推理块，密文原样保留
OpaqueReasoningPart(data, protocol)     # 协议私有的不透明推理负载（如 Responses 的 reasoning item）
```

`OpaqueReasoningPart.protocol` 记录来源协议，回放时只允许"同协议 + 同来源"使用。

### 4.2 来源指纹：把"是谁产生的"钉死在消息上

```python
route = (self.wire_api, entry.provider, entry.base_url.rstrip("/"), entry.model)
self._reasoning_source = hashlib.sha256(json.dumps(route).encode()).hexdigest()
```

- 只在消息**真的带有推理状态**时才打标（`_assistant_message()` 检测 thinking / redacted / opaque / 带 phase 的文本）。
- 指纹绑定"实际路由"而不是"配置里的别名"：本地模型别名可以被重新绑定到另一条路由，绑定实际路由才能在别名变更时正确隔离。
- 哈希不含 URL 明文与密钥：base_url 可能带凭据，指纹只用于相等性比较。
- 回放条件统一为 `msg.reasoning_source == self._reasoning_source`。

**这一条等价于"客户端纪律"的自动化**：Anthropic / OpenAI 由服务端验证来源，DeepSeek 没有服务端保障，于是由本项目在客户端补上——**不同路由产生的思考绝不混用**。

### 4.3 能力探测优先于硬编码

```python
model = cached_endpoint_model(entry.provider, entry.base_url, entry.model)
if model is not None and model.interleaved_field is not None:
    return model.interleaved_field == "reasoning_content"   # 只认这一个字段名
# 目录未缓存时，退回已知 DeepSeek 路由
return entry.base_url in {"https://api.deepseek.com", "https://api.deepseek.com/v1"} \
       or _is_opencode_gateway(entry.base_url)
```

- 模型目录（models.dev）为模型声明其"交错推理"的原生字段名，只有当它等于 `reasoning_content` 时才启用回放——**目录不能指定任意 assistant 消息键名**，否则可能构造出服务端不认的字段。
- 目录不可用（首次运行尚未缓存）时，只放行已知的 DeepSeek 官方端点与 OpenCode 网关。

### 4.4 `with_tools` 门：把 DeepSeek 的回传义务直接写进条件

```python
"messages": self.encode_history(history, with_tools=bool(tool_schemas))
```

请求带工具时才回传 `reasoning_content`；不带工具时不回传。这与 DeepSeek 的官方规则一一对应，同时避免在纯对话场景把大段思维链塞进上下文。

### 4.5 Responses：重建输出顺序 + 只回放完整加密项

```
流事件到达顺序 ≠ 输出顺序（多 item 并发完成）
      ↓ _ResponseOutput 按 output_index 归档
      ↓ parts() 时 sorted(items ∪ text) 归并
      ↓ 归纳为有序 NeutralPart 列表
```

- 只有同时具备 `id` 与 `encrypted_content`、且 `status` 为空或 `completed` 的 reasoning item 才被保存为可回放的 `OpaqueReasoningPart`；只有摘要、没有密文的项不可回放。
- 回放时同时要求：同源（指纹一致）且 `protocol == "responses"`。
- `phase` 仅在同源时随文本一起回放。
- 导出（`agent sessions show --messages`）时剔除 `protocol == "responses"` 的不透明推理块：**加密内容可回放，但不应出现在面向人的导出里**。

### 4.6 Anthropic：签名是回放的前提

```python
if same_source and p.signature:
    blocks.append({"type": "thinking", "thinking": p.thinking, "signature": p.signature})
```

无签名的思考块（来自其他协议的明文推理）不上线——服务端没有签名就无法还原原始推理，发过去只会造成前缀不匹配。`redacted_thinking` 与 Anthropic 协议的 opaque 块同样要求同源。

### 4.7 规则总表

| 规则 | 目的 |
| --- | --- |
| 有推理状态才打来源指纹 | 纯文本消息不携带无意义的来源信息 |
| 指纹 = wire_api + provider + base_url + model | 别名可重绑，路由才是真实身份 |
| 回放必须同源 | 跨模型/跨端点/跨协议不混用推理状态 |
| 能力探测决定字段名 | 不给不支持的端点发字段 |
| 带 tools 才回传 `reasoning_content` | 对齐 DeepSeek 的回传义务与报错边界 |
| Responses 只回放完整加密项 | 缺密文的项回放无意义 |
| Responses 按 output_index 重建顺序 | 阶段、文本、函数调用的相对次序不能错 |
| Anthropic 无签名不上线 | 服务端需要签名还原推理 |
| 导出剔除加密推理块 | 加密内容不进面向人的输出 |

---

## 5. 可迁移的经验

1. **"续接"永远是客户端的活**。服务端不保存的东西，就必须由客户端回放；没有回放，就没有续接。
2. **协议的强弱决定客户端的责任**。签名/密文 → 服务端能验真，客户端只需保真；明文 → 服务端无法验真，客户端必须自己保证来源与完整性。
3. **弱协议上，来源隔离是刚需**。DeepSeek 路线上唯一能防止"伪造思考混入"的手段，就是客户端记得"这段思考来自哪条路由"。
4. **回放是增强，不是正确性前提**。把推理回放做成"能力探测 + 条件满足才做"，而不是"必须做"。否则不支持的端点会直接报错。
5. **形状错误的表现是 400，不是效果变差**。丢字段、丢 item、改顺序、改前缀，在这些协议上首先是**硬失败**。写完编码逻辑要专门想一遍"如果中间层重建历史会怎样"。
6. **顺序与配对属于数据完整性**。Responses 的 output 顺序、Anthropic 的 thinking 块顺序、工具调用与结果的配对，都不能靠"到达顺序"近似。
7. **加密内容不外泄**。可以存、可以回放、可以用于跨请求续接，但不该出现在面向人的导出里。

---

## 6. 自测题

1. DeepSeek 在带 `tools` 的请求中，如果历史里某条 assistant 消息缺 `reasoning_content`，服务端返回什么？为什么"第一次请求成功、第二次才 400"？
2. Anthropic 把 `thinking` 文本改一个字再回传，会发生什么？如果只把 thinking 文本清空但保留 `signature` 呢？
3. OpenAI Responses 无状态模式下，回放 reasoning item 时哪几个条件不满足会导致服务端**静默丢弃**该 item（不报错）？这对客户端的可观测性提出什么要求？
4. 为什么 `reasoning_source` 要绑定 `base_url` 而不是只绑定 `provider` + `model`？本地模型别名重绑时会发生什么？
5. DeepSeek 官方文档说"不带 `tools` 时传了 `reasoning_content` 也会被忽略"。既然如此，为什么本项目还要在编码层区分 `with_tools`？
6. 如果把 Responses 的 `encrypted_content` 换成只有 `summary` 的 reasoning item 回放，会发生什么？为什么"有摘要"不等于"可回放"？
7. Anthropic 的 `display: "omitted"` 会返回空的 `thinking` 文本，但 `signature` 仍在。这种情况下客户端能不能把思考显示给用户？回传时 `thinking` 字段该填什么？

---

## 7. 参考资料

- Anthropic, *Thinking*（签名语义、display 三态、thinking 块保留规则、prefix check、preserved thinking）：<https://platform.claude.com/docs/en/build-with-claude/thinking>
- Anthropic, *Extended thinking*（budget_tokens、interleaved thinking、模式切换的缓存影响）：<https://platform.claude.com/docs/en/build-with-claude/extended-thinking>
- OpenAI, *Reasoning models*（reasoning item、`encrypted_content`、`reasoning.context`、item removal 原因表、Responses 无状态回放示例）：<https://developers.openai.com/api/docs/guides/reasoning>
- OpenAI, *Keep the prefix unchanged*（改写前缀导致推理项失效）：<https://developers.openai.com/api/docs/guides/keep-prefix-unchanged>
- DeepSeek API 文档首页（思考模式开关、`reasoning_effort`、Anthropic 兼容端点）：<https://api-docs.deepseek.com/>
- DeepSeek 思考模式指南（带 `tools` 必须完整回传 `reasoning_content`，否则 400）：见官方文档站 *Thinking Mode* 章节

延伸阅读：Agent 重复执行的成因与防御见 [docs/agent-repeat-work-guardrails.md](agent-repeat-work-guardrails.md)。
