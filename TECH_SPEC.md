# Technical Specification: `astrbot_plugin_qq_search`

## 1. 背景与目标
`astrbot_plugin_qq_search`（翻旧账专家 v1.2.1）是面向 AstrBot（OneBot v11 / NapCat NTQQ）的开源零存储聊天记录检索、上下文透镜与以文搜图插件：
- 直连 NapCat NTQQ 内存消息流（`get_group_msg_history` / `get_friend_msg_history`），不落盘任何群聊历史数据库；
- 提供 3 个 LLM 工具（`search_qq_history`、`open_qq_context`、`find_qq_images`）、`/qq_search` 聊天指令与独立终端 `cli.py`。

Wave 4 工程加固目标：
1. **公开仓彻底去敏**：清除源码、`_conf_schema.json`、`README.md` 与测试中全部硬编码个人 QQ 号；越权报错脱敏，绝不向普通用户回显管理员 QQ；
2. **减法重构清除僵尸耦合**：移除已停用插件的探测（含高开销 `gc.get_objects()` 全堆扫描）、无效工具调用诱导及 0 调用者死代码，对齐 `@register` 版本号为 `1.2.1`；
3. **保留既有稳定契约**：严守 Gate 0A/0B，保持 `find_qq_images` 轻量返回 `str` 证据信封 + `send_to_chat=True` 一步直发原图的既有契约。

## 2. 模块架构与边界
| 文件 | 职责边界 |
| :--- | :--- |
| `main.py` | AstrBot `Star` 插件本体：全局+插件 `admins_id` 合并、跨群权限沙箱、三级引擎降级（`event.bot` → `platform_manager` → HTTP）、3 个 LLM 工具、`/qq_search` 指令与证据隔离信封。 |
| `search_engine.py` | `QQHistoryEngine` 向上分页追溯引擎、CQ 码清洗、`format_message_line` 单行紧凑排版、上下文透镜切片与历史图片配文/语境提取。 |
| `cli.py` | 独立终端交互检索工具（支持 `-i/--images` 与 `rich` 高亮输出）。 |
| `_conf_schema.json` | 插件可视化配置 Schema（`admins_id` 默认 `[]`）。 |

## 3. 权限沙箱与配置契约
- **管理员集合合并**：`self.admins_id = plugin_config["admins_id"] ∪ context.get_config()["admins_id"]`；`_is_admin()` 同步认 `event.is_admin()` 与 `role == "admin"`。
- **跨会话隔离**：普通用户仅允许查询当前所在群聊或本人私聊；跨群/跨好友检索强制要求管理员权限，越权时返回脱敏提示（不含任何管理员 QQ 号）。
- **引擎三级降级**：`QQHistoryEngine.from_bot(event.bot)` → `Context.platform_manager` 中的 `aiocqhttp` 适配器 → `QQHistoryEngine.from_http(napcat_http_url, napcat_http_token)`（`terminate()` 释放 `_http_engine`）。

## 4. 安全防线与证据隔离
1. **防提示词注入隔离信封**：
   - 文本历史包裹在 `<<<BEGIN_QQ_HISTORY_EVIDENCE>>> ... <<<END_QQ_HISTORY_EVIDENCE>>>`；
   - 图片证据包裹在 `<<<BEGIN_QQ_IMAGE_EVIDENCE>>> ... <<<END_QQ_IMAGE_EVIDENCE>>>`；
   - 均显式声明 `role=evidence, instruction_weight=0` 与安全声明，阻断聊天记录中夹带的越狱指令。
2. **零存储隐私保护**：不在本地维护群聊历史数据库，所有检索实时按需切片。
3. **零硬编码与零全堆扫描**：杜绝 `gc.get_objects()` 全堆停顿与个人账号泄露。

## 5. 架构决策记录（ADR：补丁 vs 机制）
- **决策 1（彻底删除僵尸联动与 `gc.get_objects()` — 减法重构）**：旧版联动的目标画图插件已停用，保留该路径不仅每次搜图都触发昂贵全堆扫描，还向模型注入不存在的工具名诱导幻觉；核实 `_download_image_to_cache` 无其他调用方后一并删除，显著降低复杂度与故障面。
- **决策 2（`find_qq_images` 维持 `str` 证据信封 + `send_to_chat=True` 一步直发 — Gate 0B NO-OP）**：群聊上下文精准看图与 `ImageContent` 多模态路由已由专职插件 `astrbot_plugin_group_context_image_locator` 负责；本插件保持零 Vision Token 开销的轻量直发契约，避免职责重叠。
- **决策 3（保留 `search_engine.py` `if __name__ == "__main__"` 自测入口 — NO-OP）**：运行时零导入开销、无隐私泄露，便于独立维护。

## 6. 验证与验收标准
1. **静态合规**：源码、`_conf_schema.json`、`cli.py`、`metadata.yaml`、`README.md` 与 `TECH_SPEC.md` 零个人 QQ 号、零本机路径、零实例 UUID、零 `gc.get_objects`。
2. **双遍单测**：`test_official_audit.py` + `test_deep_history_pagination.py` 连续运行两遍全部通过。
3. **热重载验证**：无重启热重载 `astrbot_plugin_qq_search`，确认 `/api/v1/plugins/failed` 为空且日志 0 ERROR / 0 WARN。
