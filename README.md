<div align="center">

<img src="logo.png" width="116" height="116" alt="翻旧账专家 Logo" />

# 🔍 翻旧账专家 (`astrbot_plugin_qq_search`)

**零存储直连 NTQQ 内存的 QQ 聊天记录检索、时空上下文透镜与多模态以文搜图插件**

[![Version](https://img.shields.io/badge/version-v1.2.1-3b82f6?style=flat-square)](https://github.com/zjj1280637679-ship-it/astrbot_plugin_qq_search)
[![AstrBot](https://img.shields.io/badge/AstrBot-%3E%3D4.16-10b981?style=flat-square)](https://github.com/AstrBotDevs/AstrBot)
[![Platform](https://img.shields.io/badge/Platform-aiocqhttp%20%2F%20OneBot%20v11-8b5cf6?style=flat-square)](#)
[![Zero Storage](https://img.shields.io/badge/Storage-零本地库直连内存-f59e0b?style=flat-square)](#核心架构与工作流)
[![License](https://img.shields.io/badge/License-MIT-64748b?style=flat-square)](LICENSE)

</div>

---

## 为什么要装「翻旧账专家」？

大群一热闹起来，几分钟就能刷屏几百条消息——回头想让 AI 帮忙找点东西，常见痛点一个接一个：
1. **AI 记不住前面聊了啥**：短期上下文窗口一滑过去，前面发过的公告、决定、梗和截图全忘光；
2. **断章取义抓不准脉络**：只搜到孤零零的一句话，不知道前后群友在讨论什么；
3. **翻历史图全靠手动爬楼**：“昨天谁发的那张架构图/表情包再发一下”——翻聊天记录翻到手酸；
4. **本地存库又重又怕泄密**：为了搜历史专门建 SQLite/MySQL 落盘，既占空间又有隐私包袱。

**翻旧账专家**直接握手 NapCat / NTQQ 内存消息流，**零本地数据库落盘**，秒级拉取近期脉络、向上多批次深度溯源、以 `message_seq` 展开前后时空透镜，还能按配文/语境一键**以文搜图并直发原图**！

---

## 核心架构与工作流

```mermaid
sequenceDiagram
    autonumber
    actor User as 群友 / 大模型 (LLM)
    participant Plugin as 🔍 翻旧账专家
    participant Sandbox as 跨群权限沙箱
    participant NapCat as NapCat / NTQQ 内存引擎

    User->>Plugin: search_qq_history / open_qq_context / find_qq_images
    Plugin->>Sandbox: 校验当前会话 vs 跨群权限 (全局 admins_id)
    alt 普通用户越权跨群
        Sandbox-->>User: 脱敏拦截（不泄露管理员 QQ）
    else 放行
        Plugin->>NapCat: 按 message_seq 向上分页切片拉取
        NapCat-->>Plugin: 返回原生 NTQQ 消息流
        Plugin->>Plugin: CQ 码清洗 + 证据隔离信封 (instruction_weight=0)
        Plugin-->>User: 返回结构化历史证据（可选直发原图）
    end
```

### 传统爬楼 / 本地建库 vs 🔍 翻旧账专家

| 维度 | 传统方案 | 🔍 翻旧账专家 (`v1.2.1`) |
|---|---|---|
| **存储与隐私** | 本地持续落盘全量聊天记录，磁盘膨胀 | **零本地库直连 NTQQ 内存**，用完即走 |
| **无关键词补记忆** | 只能盲猜或重新复述 | 自动按时序拉取最近 $N$ 条（默认 50 条）连续脉络 |
| **防断章取义** | 单条关键词命中缺乏前后文 | `open_qq_context` 以 `message_seq` 为中心展开 $[-N, +N]$ 时空透镜 |
| **以文找图** | 图片被抹平为 `[图片]` 无法检索 | `find_qq_images` 联动配文与前后语境检索，支持 `send_to_chat=True` 一步直发原图 |
| **防提示词注入** | 历史聊天里的恶意文本易劫持 AI | 全程包裹 `<<<BEGIN_QQ_*_EVIDENCE>>>` 信封，声明 `role=evidence, instruction_weight=0` |

---

## 30 秒上手指南

### 1. 大模型工具（开启 `enable_llm_tool` 自动注册）

| 工具名 | 适用场景 | 典型用法 |
|---|---|---|
| `search_qq_history` | 补全近期上下文 / 按关键词与发送人深度溯源 | `search_qq_history(query="架构图", count=20)` |
| `open_qq_context` | 以某条 `[seq:xxxx]` 为锚点展开前后邻域对话 | `open_qq_context(message_seq=1003, before=5, after=5)` |
| `find_qq_images` | 按配文/语境/发送人检索群聊历史图片并可选直发原图 | `find_qq_images(keyword="设计图", count=3, send_to_chat=True)` |

### 2. 聊天指令与独立 CLI

- **聊天指令**：`/qq_search [-k 关键词] [-n 条数] [-C 上下文扩展] [-u 发送人QQ] [--seq 锚点SEQ] [-g 目标群号] [-i 仅搜图]`
- **终端 CLI 调试**：`python cli.py --keyword 检索词 [-i/--images]`

---

## 配置项速查

| 字段 | 说明 | 默认值 |
|---|---|---|
| `admins_id` | 额外拥有跨群检索权限的管理员 QQ 列表（自动合并 AstrBot 全局 `admins_id`） | `[]` |
| `default_count` | 无关键词时默认返回的近期上下文条数（`1~100`） | `50` |
| `max_context_expand` | `open_qq_context` 透镜单向最大展开条数（`1~20`） | `10` |
| `max_search_depth` | 有关键词时向上翻页扫描的最大消息深度（`50~20000`） | `3000` |
| `max_find_images_limit` | 单次 `find_qq_images` 允许回显的最大图片张数（`1~10`） | `5` |
| `enable_command` | 是否启用 `/qq_search` 聊天指令 | `true` |
| `enable_llm_tool` | 是否向大模型注册检索/透镜/搜图工具 | `true` |
| `napcat_http_url` | 独立 CLI 或 HTTP 降级回退使用的 NapCat HTTP 地址 | `http://127.0.0.1:6099` |
| `napcat_http_token` | NapCat HTTP 鉴权 Token（可选，未设密钥留空） | `""` |

---

## 安全设计与架构规范

- **跨群权限沙箱**：普通用户严格限定在当前会话内检索，跨群/跨好友查询仅限管理员，越权提示完全脱敏；
- **零隐私硬编码**：源码、Schema 与测试不含任何个人 QQ 号、群号或本机路径；完整架构与 ADR 决策请参阅 [TECH_SPEC.md](TECH_SPEC.md)。

## 开源许可

[MIT License](LICENSE)
