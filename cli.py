#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AstrBot 原生 QQ 聊天记录独立终端 CLI 驱动工具 (v1.1.0): cli.py
==============================================================
无需启动完整的 AstrBot 运行时，直接基于 NapCat OneBot 11 HTTP 接口
检索群聊/私聊真实历史消息、展开上下文透镜及多模态以文搜图。

用法示例:
  1. 拉取群聊最新 20 条消息脉络:
     python cli.py -g 123456 -n 20

  2. 搜索指定群聊中包含“周会”或“bug”的历史发言:
     python cli.py -g 123456 -k "周会" -n 50

  3. 仅检索群聊或私聊中的历史图片（多模态搜图）:
     python cli.py -g 123456 -i -n 10
     python cli.py -g 123456 -i -k "架构图" -n 5

  4. 过滤指定发言人的群内历史记录:
     python cli.py -g 123456 -u 10001 -n 30

  5. 以指定消息序号为中心展开前后上下文透镜:
     python cli.py -g 123456 --seq 1003 -C 5

  6. 输出包含图片实体元数据的原始 JSON:
     python cli.py -g 123456 -i -k "设计图" --raw

  7. 覆盖 NapCat 连接地址与 Token:
     python cli.py -g 123456 -k "部署" --host http://127.0.0.1:6099 --token my_secret
"""

from __future__ import annotations

import argparse
import asyncio
import datetime
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

# 优先导入同目录下的 search_engine 核心引擎
current_dir = Path(__file__).resolve().parent
if str(current_dir) not in sys.path:
    sys.path.insert(0, str(current_dir))

from search_engine import (
    QQHistoryAPIError,
    QQHistoryEngine,
    QQHistoryEngineError,
    QQHistoryNetworkError,
    clean_cq_code,
    extract_message_caption,
    extract_message_images,
    extract_message_text,
    format_message_line,
    format_message_list,
)

# 尝试载入 rich 库支持色彩渲染与面板展示
try:
    import rich
    from rich.console import Console
    from rich.markup import escape
    from rich.panel import Panel
    from rich.table import Table
    from rich.text import Text
    _HAS_RICH = True
except ImportError:
    _HAS_RICH = False
    escape = lambda s: s  # 回退兜底函数


# =====================================================================
# 默认配置读取辅助
# =====================================================================

def load_default_config() -> Dict[str, Any]:
    """从同目录下的 _conf_schema.json 中读取默认服务配置"""
    schema_file = current_dir / "_conf_schema.json"
    defaults = {
        "napcat_http_url": "http://127.0.0.1:6099",
        "napcat_http_token": "",
        "default_count": 50,
        "max_context_expand": 10,
        "max_search_depth": 500,
        "max_find_images_limit": 5,
        "auto_sync_minimal_draw": True,
    }
    if schema_file.is_file():
        try:
            raw = json.loads(schema_file.read_text(encoding="utf-8"))
            for k, v in raw.items():
                if isinstance(v, dict) and "default" in v:
                    defaults[k] = v["default"]
        except Exception:
            pass
    return defaults


# =====================================================================
# 终端格式化与高亮渲染器
# =====================================================================

class TerminalRenderer:
    """终端排版输出渲染器，自动适配 Rich、ANSI 与 Plain Text，支持多模态图片元数据高亮渲染"""

    def __init__(self, use_color: bool = True, force_rich: bool = True) -> None:
        self.use_rich = _HAS_RICH and use_color and force_rich
        self.use_color = use_color
        self.console = Console() if self.use_rich else None

    def print_banner(self, title: str, details: Dict[str, str]) -> None:
        """打印任务摘要面板"""
        if self.use_rich and self.console:
            detail_lines = [f"[bold cyan]{k}:[/bold cyan] [white]{v}[/white]" for k, v in details.items()]
            self.console.print(
                Panel(
                    "\n".join(detail_lines),
                    title=f"[bold green]🔍 {title}[/bold green]",
                    border_style="cyan",
                    padding=(0, 2),
                )
            )
        else:
            sep = "=" * 60
            print(f"\n{sep}\n🔍 {title}\n{sep}")
            for k, v in details.items():
                print(f"  • {k}: {v}")
            print("-" * 60)

    def print_messages(
        self,
        msg_list: List[Dict[str, Any]],
        keyword: str = "",
        target_seq: Optional[int] = None,
        images_only_mode: bool = False,
    ) -> None:
        """格式化输出消息列表并高亮焦点、关键词与提取到的图片元数据"""
        if not msg_list:
            if self.use_rich and self.console:
                self.console.print("[dim yellow]（未检索到相关消息）[/dim yellow]")
            else:
                print("（未检索到相关消息）")
            return

        kw_lower = keyword.strip().lower() if keyword else ""

        for msg in msg_list:
            # 提取序号
            seq = msg.get("message_seq")
            if seq is None:
                seq = msg.get("real_id")
            if seq is None:
                seq = msg.get("message_id")
            is_focus = (target_seq is not None and seq is not None and int(seq) == int(target_seq))

            # 提取时间
            ts = msg.get("time")
            if isinstance(ts, (int, float)) and ts > 0:
                dt = datetime.datetime.fromtimestamp(ts)
                time_str = dt.strftime("%H:%M:%S")
            else:
                time_str = "00:00:00"

            # 提取发送者
            sender = msg.get("sender") or {}
            uid = sender.get("user_id") or msg.get("user_id") or "未知"
            nickname = sender.get("card") or sender.get("nickname") or str(uid)
            text_content = extract_message_text(msg)
            caption = extract_message_caption(msg)
            images = extract_message_images(msg)
            seq_str = f"[seq:{seq}]" if seq is not None else ""

            if self.use_rich and self.console:
                prefix = "[bold red on yellow] >>> [/bold red on yellow] " if is_focus else "    "
                time_part = f"[dim cyan][{escape(time_str)}][/dim cyan]"
                user_part = f"[bold cyan][{escape(nickname)}({escape(str(uid))})][/bold cyan]:"
                seq_part = f"[magenta]{escape(seq_str)}[/magenta]" if seq_str else ""

                # 关键词安全高亮
                body_text = text_content
                if kw_lower and kw_lower in body_text.lower():
                    start = 0
                    segments = []
                    lower_content = body_text.lower()
                    while True:
                        idx = lower_content.find(kw_lower, start)
                        if idx == -1:
                            segments.append(escape(body_text[start:]))
                            break
                        segments.append(escape(body_text[start:idx]))
                        matched_segment = body_text[idx : idx + len(kw_lower)]
                        segments.append(f"[bold black on yellow]{escape(matched_segment)}[/bold black on yellow]")
                        start = idx + len(kw_lower)
                    rendered_body = "".join(segments)
                else:
                    rendered_body = escape(body_text)

                focus_style_start = "[bold yellow]" if is_focus else ""
                focus_style_end = "[/bold yellow]" if is_focus else ""

                line = f"{prefix}{time_part} {user_part} {focus_style_start}{rendered_body}{focus_style_end} {seq_part}"
                self.console.print(line)

                # 图片元数据高亮渲染
                if images:
                    for img_idx, img in enumerate(images, 1):
                        u = img.get("url", "")
                        f = img.get("file", "")
                        st = img.get("sub_type", 0)
                        file_hint = f" [dim](标识: {escape(f)})[/dim]" if f and f != u else ""
                        subtype_hint = f" [dim](sub_type: {st})[/dim]" if st else ""
                        img_line = f"       [bold magenta]🖼️ [图片{img_idx}][/bold magenta] [cyan underline]{escape(u)}[/cyan underline]{file_hint}{subtype_hint}"
                        self.console.print(img_line)

                    if caption and caption != text_content:
                        self.console.print(f"       [dim yellow]💬 配文:[/dim yellow] [yellow]\"{escape(caption)}\"[/yellow]")
            else:
                # ANSI 颜色或纯文本模式
                prefix = ">>> " if is_focus else "    "
                if self.use_color and sys.stdout.isatty():
                    # ANSI 转义码
                    c_time = f"\033[90m[{time_str}]\033[0m"
                    c_user = f"\033[36m[{nickname}({uid})]\033[0m:"
                    c_seq = f"\033[35m{seq_str}\033[0m" if seq_str else ""
                    c_body = text_content
                    if kw_lower and kw_lower in text_content.lower():
                        c_body = text_content.replace(keyword, f"\033[43;30m{keyword}\033[0m")
                    if is_focus:
                        c_prefix = "\033[41;37m>>>\033[0m "
                        print(f"{c_prefix}{c_time} {c_user} \033[1;33m{c_body}\033[0m {c_seq}")
                    else:
                        print(f"    {c_time} {c_user} {c_body} {c_seq}")

                    if images:
                        for img_idx, img in enumerate(images, 1):
                            u = img.get("url", "")
                            f = img.get("file", "")
                            f_info = f" (标识: {f})" if f and f != u else ""
                            print(f"       \033[35m🖼️ [图片{img_idx}]\033[0m \033[4;36m{u}\033[0m\033[90m{f_info}\033[0m")
                        if caption and caption != text_content:
                            print(f"       \033[33m💬 配文: \"{caption}\"\033[0m")
                else:
                    # 纯文本
                    line = format_message_line(msg, is_target=is_focus)
                    print(line)
                    if images:
                        for img_idx, img in enumerate(images, 1):
                            u = img.get("url", "")
                            f = img.get("file", "")
                            f_info = f" (标识: {f})" if f and f != u else ""
                            print(f"       [图片{img_idx}] {u}{f_info}")
                        if caption and caption != text_content:
                            print(f"       配文: \"{caption}\"")

    def print_footer(self, total: int, elapsed_ms: float, hint: str = "") -> None:
        """输出底部统计信息"""
        if self.use_rich and self.console:
            status_text = f"[bold green]✔ 完成[/bold green] | 结果共计 [bold yellow]{total}[/bold yellow] 条 | 耗时: [cyan]{elapsed_ms:.1f}ms[/cyan]"
            if hint:
                status_text += f" | [dim]{hint}[/dim]"
            self.console.print(Panel(status_text, border_style="green", padding=(0, 2)))
        else:
            print("-" * 60)
            status_text = f"✔ 完成 | 结果共计 {total} 条 | 耗时: {elapsed_ms:.1f}ms"
            if hint:
                status_text += f" | {hint}"
            print(status_text)
            print("=" * 60)

    def print_error(self, message: str, advice: Optional[str] = None) -> None:
        """打印异常面板与排查建议"""
        if self.use_rich and self.console:
            err_content = f"[bold red]{message}[/bold red]"
            if advice:
                err_content += f"\n\n[bold yellow]💡 排查建议:[/bold yellow]\n{advice}"
            self.console.print(Panel(err_content, title="[bold red]❌ 检索失败[/bold red]", border_style="red"))
        else:
            print("\n" + "!" * 60)
            print(f"❌ 检索失败: {message}")
            if advice:
                print(f"\n💡 排查建议:\n{advice}")
            print("!" * 60 + "\n")


# =====================================================================
# CLI 核心异步主流程
# =====================================================================

async def run_cli(args: argparse.Namespace, defaults: Dict[str, Any]) -> int:
    """执行 CLI 主业务逻辑"""
    use_color = not args.no_color
    renderer = TerminalRenderer(use_color=use_color)

    # 1. 确定目标与类型
    if not args.group and not args.user:
        renderer.print_error(
            "未指定查询目标！必须通过 -g/--group 指定群号，或通过 -u/--user 指定私聊 QQ 号。",
            "示例:\n"
            "  python cli.py -g 123456 -k 周会\n"
            "  python cli.py -g 123456 -i -n 5\n"
            "  python cli.py -u 10001 -n 20\n"
            "输入 python cli.py --help 查看完整参数说明。",
        )
        return 1

    if args.group:
        target_type = "group"
        target_id = args.group.strip()
        sender_filter = args.user.strip() if args.user else None
    else:
        target_type = "friend"
        target_id = args.user.strip()
        sender_filter = None

    # 2. 确定 NapCat 通信地址与 Token
    host = (args.host or defaults.get("napcat_http_url") or "http://127.0.0.1:6099").rstrip("/")
    token = args.token if args.token is not None else defaults.get("napcat_http_token") or None

    # 3. 构造引擎
    engine = QQHistoryEngine.from_http(base_url=host, token=token, timeout=12.0)

    start_time = time.perf_counter()
    banner_details = {
        "NapCat 地址": host,
        "目标会话": f"{'QQ群' if target_type == 'group' else '私聊好友'} {target_id}",
    }

    try:
        async with engine:
            # 模式 A: 上下文透镜展开 (--seq)
            if args.seq is not None:
                context_count = max(0, min(args.context, 20))
                if not args.raw:
                    banner_details["运行模式"] = f"上下文透镜 (锚点 seq:{args.seq}, 前后各 {context_count} 条)"
                    renderer.print_banner("QQ 消息上下文透镜展开", banner_details)

                msgs = await engine.open_context(
                    target_type=target_type,
                    target_id=target_id,
                    message_seq=args.seq,
                    before=context_count,
                    after=context_count,
                )

                elapsed_ms = (time.perf_counter() - start_time) * 1000

                if args.raw:
                    enriched = []
                    for m in msgs:
                        m_copy = dict(m)
                        m_copy["images"] = extract_message_images(m)
                        m_copy["caption"] = extract_message_caption(m)
                        enriched.append(m_copy)
                    print(json.dumps(enriched, ensure_ascii=False, indent=2))
                    return 0

                renderer.print_messages(msgs, target_seq=args.seq)
                renderer.print_footer(
                    total=len(msgs),
                    elapsed_ms=elapsed_ms,
                    hint="焦点中心消息已由 >>> 标出",
                )
                return 0

            # 模式 B: 消息检索 (支持 -i 仅图片模式、无关键词脉络拉取、关键词向上追溯)
            req_count = max(1, min(args.count, 100))
            kw = args.keyword.strip() if args.keyword else ""
            cursor_seq = args.cursor if args.cursor and args.cursor > 0 else None
            is_images_only = bool(args.images_only)

            if is_images_only:
                mode_desc = f"多模态以文搜图模式 (仅检索历史图片, N={req_count})"
                if kw:
                    banner_details["搜图关键词"] = f"'{kw}'"
                if sender_filter:
                    banner_details["发言人过滤"] = sender_filter
            elif kw or sender_filter or cursor_seq is not None:
                mode_desc = f"关键词追溯搜索 (深度: {args.depth})"
                if kw:
                    banner_details["检索关键词"] = f"'{kw}'"
                if sender_filter:
                    banner_details["发言人过滤"] = sender_filter
                if cursor_seq:
                    banner_details["起始游标 seq"] = str(cursor_seq)
            else:
                mode_desc = f"最新消息脉络拉取 (N={req_count})"

            if not args.raw:
                banner_details["运行模式"] = mode_desc
                banner_details["期望条数"] = str(req_count)
                renderer.print_banner("QQ 历史记录多模态检索", banner_details)

            # 执行查询
            if not kw and not sender_filter and cursor_seq is None:
                msgs = await engine.get_recent_history(
                    target_type=target_type,
                    target_id=target_id,
                    count=req_count,
                    images_only=is_images_only,
                )
            else:
                msgs = await engine.search_history(
                    target_type=target_type,
                    target_id=target_id,
                    keyword=kw,
                    count=req_count,
                    sender_id=sender_filter,
                    cursor=cursor_seq,
                    batch_size=50,
                    max_scan_depth=args.depth,
                    images_only=is_images_only,
                )

            elapsed_ms = (time.perf_counter() - start_time) * 1000

            # 模式 C: --raw 原始 JSON 输出，丰富包含图片实体元数据
            if args.raw:
                enriched_msgs = []
                for m in msgs:
                    m_copy = dict(m)
                    m_copy["images"] = extract_message_images(m)
                    m_copy["caption"] = extract_message_caption(m)
                    enriched_msgs.append(m_copy)
                print(json.dumps(enriched_msgs, ensure_ascii=False, indent=2))
                return 0

            # 终端排版渲染
            renderer.print_messages(msgs, keyword=kw, images_only_mode=is_images_only)

            hint = (
                "提取到的图片直链可直接配合 minimal_draw 画图插件进行以图生图"
                if is_images_only
                else "可使用 --seq <seq> -C 3 展开单条消息前后上下文透镜"
            )
            renderer.print_footer(
                total=len(msgs),
                elapsed_ms=elapsed_ms,
                hint=hint,
            )
            return 0

    except QQHistoryAPIError as e:
        renderer.print_error(
            f"NapCat OneBot 11 API 拒绝响应: {e}",
            f"1. 确认目标群号/QQ号 ({target_id}) 是否有效，机器人是否处于该群中；\n"
            f"2. NapCat 接口返回码: retcode={e.retcode}, 动作: {e.action}。",
        )
        return 2

    except QQHistoryNetworkError as e:
        renderer.print_error(
            f"无法连接到 NapCat 服务端 ({host}): {e}",
            f"1. 确认 NapCat 进程是否正在运行？\n"
            f"2. 确认 NapCat 的 OneBot 11 HTTP 监听端口是否为 {host}？\n"
            f"3. 若 NapCat 启用了 HTTP 鉴权 Token，请通过命令行参数 --token <密钥> 传入；\n"
            f"4. 可通过浏览器或 curl 验证访问: curl {host}/get_version_info",
        )
        return 3

    except Exception as e:
        renderer.print_error(f"执行过程中发生未捕获异常: {e}")
        return 4


# =====================================================================
# CLI 命令行入口解析
# =====================================================================

def build_parser(defaults: Dict[str, Any]) -> argparse.ArgumentParser:
    """构建命令行参数解析器"""
    default_host = defaults.get("napcat_http_url", "http://127.0.0.1:6099")
    default_count = defaults.get("default_count", 50)
    default_depth = defaults.get("max_search_depth", 500)
    default_expand = defaults.get("max_context_expand", 10)

    parser = argparse.ArgumentParser(
        prog="python cli.py",
        description="AstrBot 原生 QQ 聊天记录与多模态图片独立终端检索驱动与上下文透镜工具 (v1.1.0)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
使用示例:
  • 拉取群聊最新 30 条对话记录:
      python cli.py -g 123456 -n 30

  • 仅检索群聊中最近发送的历史图片:
      python cli.py -g 123456 -i -n 10

  • 根据关键词以文搜图（匹配同条配文或前后语境）:
      python cli.py -g 123456 -i -k "架构图" -n 5

  • 搜索群聊中包含“周会”的历史文本消息:
      python cli.py -g 123456 -k "周会" -n 50

  • 以指定消息 seq 为中心展开前后 5 条上下文透镜:
      python cli.py -g 123456 --seq 1003 -C 5

  • 检索指定发言人在群内的发言:
      python cli.py -g 123456 -u 10001 -n 20

  • 输出包含图片实体元数据的原始 JSON:
      python cli.py -g 123456 -i -k "海报" --raw
        """,
    )

    # 目标定位
    target_group = parser.add_argument_group("目标定位 (至少指定一项)")
    target_group.add_argument(
        "-g", "--group",
        type=str,
        default="",
        help="目标群号 (QQ 群号)",
    )
    target_group.add_argument(
        "-u", "--user",
        type=str,
        default="",
        help="目标私聊好友 QQ 号（若同时指定了 -g，则作为该群发言人过滤条件）",
    )

    # 检索条件
    filter_group = parser.add_argument_group("检索过滤参数")
    filter_group.add_argument(
        "-k", "--keyword",
        type=str,
        default="",
        help="搜索关键词（不区分大小写模糊匹配；留空则直接获取最新消息/图片）",
    )
    filter_group.add_argument(
        "-i", "--images-only",
        action="store_true",
        help="仅检索包含历史图片的消息（多模态搜图模式）",
    )
    filter_group.add_argument(
        "-n", "--count",
        type=int,
        default=default_count,
        help=f"获取结果条数，默认 {default_count}（有效范围 1~100）",
    )
    filter_group.add_argument(
        "--cursor",
        type=int,
        default=None,
        help="追溯起始游标消息 seq（从此 seq 往前追溯）",
    )
    filter_group.add_argument(
        "--depth",
        type=int,
        default=default_depth,
        help=f"关键词匹配时的最大向上追溯扫描总深度，默认 {default_depth} 条",
    )

    # 上下文透镜
    lens_group = parser.add_argument_group("上下文透镜展开参数")
    lens_group.add_argument(
        "--seq",
        type=int,
        default=None,
        help="指定中心焦点消息序号 seq，开启上下文透镜模式",
    )
    lens_group.add_argument(
        "-C", "--context",
        type=int,
        default=3,
        help="透镜展开时前后各拉取的邻近消息条数（默认 3，范围 0~20）",
    )

    # 服务端通信与格式
    conn_group = parser.add_argument_group("NapCat 服务端通信与输出格式")
    conn_group.add_argument(
        "--host",
        type=str,
        default=None,
        help=f"NapCat OneBot 11 HTTP API 基础地址（默认读取配置: {default_host}）",
    )
    conn_group.add_argument(
        "--token",
        type=str,
        default=None,
        help="NapCat OneBot 11 HTTP API 鉴权密钥 (Authorization Token)",
    )
    conn_group.add_argument(
        "--raw",
        action="store_true",
        help="以原始 JSON 格式输出消息字典列表（包含 images 实体元数据，便于管道与脚本二次处理）",
    )
    conn_group.add_argument(
        "--no-color",
        action="store_true",
        help="禁用彩色排版高亮，输出纯文本",
    )

    return parser


def main() -> None:
    defaults = load_default_config()
    parser = build_parser(defaults)
    args = parser.parse_args()

    # 运行异步事件循环
    try:
        code = asyncio.run(run_cli(args, defaults))
        sys.exit(code)
    except KeyboardInterrupt:
        print("\n\n[已中断] 用户取消操作。")
        sys.exit(130)


if __name__ == "__main__":
    main()
