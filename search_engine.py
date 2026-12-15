# -*- coding: utf-8 -*-
"""
AstrBot 原生聊天记录搜索插件核心底层引擎: search_engine.py
===========================================================
版本：v1.1.0 多模态图文互锁与历史搜图引擎
零存储、纯内存直连 NapCat / NTQQ OneBot 11 历史消息检索器。

核心特性：
1. 0 数据库冗余、0 缓存积压、0 同步延迟：直连 NTQQ 内存拉取正本数据；
2. 统一接口抽象：支持 AstrBot 平台适配器、aiocqhttp.CQHttp、自定义 api_caller，
   以及基于 aiohttp 的 HTTP 直连 NapCat 独立调用；
3. 多模态图文互锁引擎：不再将图片粗暴抹平为 "[图片]"，完整保留图片实体元信息（URL、file 标识、sub_type 等）；
4. 配文提取与以文搜图：精准提取同条纯文本配文，支持匹配前后 1~2 条上下文语境实现高精度以文搜图；
5. 历史检索图片过滤：支持 images_only=True 快速拉取群聊/私聊图片流；
6. 自适应 N=50 规则：支持无关键词秒级脉络获取与有关键词多批次安全追溯；
7. 上下文透镜（open_context）：以指定消息 seq 为中心展开前后邻近对话并标记；
8. 单行紧凑排版：智能清洗 CQ 码、压缩换行，最大化节省 LLM Token。
"""

import asyncio
import datetime
import re
from typing import Any, Awaitable, Callable, Dict, List, Optional, Union

try:
    from astrbot.api import logger
except Exception:  # pragma: no cover - standalone import fallback
    class _NullLogger:
        def debug(self, *a: Any, **kw: Any) -> None: pass
        def info(self, *a: Any, **kw: Any) -> None: pass
        def warning(self, *a: Any, **kw: Any) -> None: pass
        def error(self, *a: Any, **kw: Any) -> None: pass
    logger = _NullLogger()  # type: ignore[assignment]


# =====================================================================
# 异常定义
# =====================================================================

class QQHistoryEngineError(Exception):
    """QQ 聊天记录引擎基础异常类"""
    pass


class QQHistoryAPIError(QQHistoryEngineError):
    """OneBot 11 API 业务逻辑错误（例如返回 retcode != 0）"""

    def __init__(self, retcode: int, message: str, action: str):
        self.retcode = retcode
        self.message = message
        self.action = action
        super().__init__(f"OneBot API [{action}] 失败 (retcode={retcode}): {message}")


class QQHistoryNetworkError(QQHistoryEngineError):
    """网络或连接异常（例如 NapCat HTTP 连接超时或拒绝）"""
    pass


# =====================================================================
# 消息紧凑清洗与格式化工具函数
# =====================================================================

# 匹配 CQ 码的正则
_RE_CQ_CODE = re.compile(r"\[CQ:([a-zA-Z0-9_-]+)(?:,([^\]]*))?\]")
# 匹配 CQ:image 码的正则
_RE_CQ_IMAGE = re.compile(r"\[CQ:image(?:,([^\]]*))?\]", re.IGNORECASE)
# 匹配连续空白与换行的正则
_RE_MULTIPLE_SPACES = re.compile(r"[ \t\f\v]+")
_RE_NEWLINES = re.compile(r"[\r\n]+")


def _parse_cq_params(cq_data_str: str) -> Dict[str, str]:
    """解析 CQ 码内的 key=val 参数串"""
    params: Dict[str, str] = {}
    if not cq_data_str:
        return params
    for pair in cq_data_str.split(","):
        if "=" in pair:
            k, v = pair.split("=", 1)
            params[k.strip().lower()] = v.strip()
    return params


def clean_cq_code(raw_text: str) -> str:
    """
    对 CQ 码进行紧凑语义化清洗，转换为人类/LLM 更友好的短标签。
    例如：
      [CQ:image,...] -> [图片]
      [CQ:at,qq=123456] -> @123456
      [CQ:at,qq=all] -> @全体成员
      [CQ:record,...] -> [语音]
      [CQ:video,...] -> [视频]
      [CQ:face,id=123] -> [表情]
      [CQ:reply,id=...] -> [回复]
      [CQ:share,...] -> [链接]
      [CQ:file,...] -> [文件]
      [CQ:json,...] -> [卡片]
      [CQ:xml,...] -> [卡片]
    """
    if not raw_text:
        return ""

    def _replace_cq(match: re.Match) -> str:
        cq_type = match.group(1).lower()
        cq_data_str = match.group(2) or ""

        # 解析参数字典
        params = _parse_cq_params(cq_data_str)

        if cq_type == "image":
            return "[图片]"
        elif cq_type == "at":
            qq = params.get("qq", "")
            return "@全体成员" if qq == "all" else f"@{qq}" if qq else "[@某人]"
        elif cq_type == "face":
            return "[表情]"
        elif cq_type == "record":
            return "[语音]"
        elif cq_type == "video":
            return "[视频]"
        elif cq_type == "reply":
            return "[回复]"
        elif cq_type == "file":
            name = params.get("name", "")
            return f"[文件: {name}]" if name else "[文件]"
        elif cq_type in ("share", "forward"):
            title = params.get("title", "")
            return f"[链接: {title}]" if title else "[链接]"
        elif cq_type in ("json", "xml"):
            return "[卡片消息]"
        elif cq_type == "poke":
            return "[戳一戳]"
        else:
            return f"[{cq_type}]"

    return _RE_CQ_CODE.sub(_replace_cq, raw_text)


def extract_message_text(msg: dict) -> str:
    """
    从 OneBot 11 消息字典中提取紧凑单行纯文本内容。
    优先解析 message 结构化消息段列表，其次回退到 raw_message 字段。
    """
    if not isinstance(msg, dict):
        return "[空白消息]"

    raw_message = msg.get("raw_message")
    message_obj = msg.get("message")

    text_parts: List[str] = []

    if isinstance(message_obj, list):
        # 结构化段落列表形式
        for seg in message_obj:
            if not isinstance(seg, dict):
                continue
            stype = seg.get("type", "").lower()
            sdata = seg.get("data", {})
            if stype == "text":
                text = sdata.get("text", "")
                if text:
                    text_parts.append(text)
            elif stype == "image":
                text_parts.append("[图片]")
            elif stype == "at":
                qq = str(sdata.get("qq", ""))
                text_parts.append("@全体成员" if qq == "all" else f"@{qq}")
            elif stype == "face":
                text_parts.append("[表情]")
            elif stype == "record":
                text_parts.append("[语音]")
            elif stype == "video":
                text_parts.append("[视频]")
            elif stype == "reply":
                text_parts.append("[回复]")
            elif stype == "file":
                fname = sdata.get("name", "") or sdata.get("file", "")
                text_parts.append(f"[文件: {fname}]" if fname else "[文件]")
            elif stype in ("json", "xml"):
                text_parts.append("[卡片消息]")
            elif stype == "forward":
                text_parts.append("[合并转发]")
            else:
                text_parts.append(f"[{stype}]")
        raw_result = "".join(text_parts)
    elif isinstance(raw_message, str) and raw_message:
        raw_result = clean_cq_code(raw_message)
    elif isinstance(message_obj, str) and message_obj:
        raw_result = clean_cq_code(message_obj)
    else:
        raw_result = "[空白消息]"

    # 压缩多行与空白为单行
    single_line = _RE_NEWLINES.sub(" ", raw_result)
    single_line = _RE_MULTIPLE_SPACES.sub(" ", single_line).strip()
    return single_line if single_line else "[空白消息]"


def extract_message_images(msg: dict) -> List[Dict[str, Any]]:
    """
    从 OneBot 11 消息字典中提取有效图片元数据列表。

    提取规范：
      1. 优先检查结构化段落 msg.get("message")（若为 list，遍历 type=="image" 的 seg，
         从 data 中提取 url, file, subType, file_id 等）；
      2. 兼容字符串 CQ 码：若未从结构化消息中提取到有效图片（或 message 不是 list），
         解析 raw_message 或 message 字符串中的 [CQ:image,...] 提取 url=, file=, subType= 等参数；
      3. 过滤无效空 URL，规整每个图片字典格式：
         {"url": url, "file": file, "sub_type": sub_type}
    """
    if not isinstance(msg, dict):
        return []

    images: List[Dict[str, Any]] = []
    seen_urls = set()

    def _normalize_sub_type(st: Any) -> Any:
        if st is None:
            return 0
        if isinstance(st, int):
            return st
        st_str = str(st).strip()
        if st_str.isdigit():
            return int(st_str)
        return st_str if st_str else 0

    # 1. 优先检查结构化段落 msg.get("message")
    message_obj = msg.get("message")
    if isinstance(message_obj, list):
        for seg in message_obj:
            if not isinstance(seg, dict):
                continue
            stype = str(seg.get("type", "")).lower()
            if stype == "image":
                sdata = seg.get("data") or {}
                raw_url = str(sdata.get("url") or "").strip()
                raw_file = str(sdata.get("file") or sdata.get("file_id") or "").strip()
                st = _normalize_sub_type(sdata.get("subType") if "subType" in sdata else sdata.get("sub_type"))

                # 若 url 为空，但 file 为 http(s) 外链，则自动作为 url
                if not raw_url and (raw_file.startswith("http://") or raw_file.startswith("https://")):
                    raw_url = raw_file

                # 过滤无效空 URL
                if raw_url and raw_url not in seen_urls:
                    seen_urls.add(raw_url)
                    images.append({
                        "url": raw_url,
                        "file": raw_file,
                        "sub_type": st,
                    })

    # 2. 兼容字符串 CQ 码：若未从结构化段落中提取到图片（或 message 不是 list），解析 raw_message 或 message 字符串
    if not images:
        candidates = []
        raw_message = msg.get("raw_message")
        if isinstance(raw_message, str) and raw_message:
            candidates.append(raw_message)
        if isinstance(message_obj, str) and message_obj and message_obj != raw_message:
            candidates.append(message_obj)

        for text in candidates:
            for match in _RE_CQ_IMAGE.finditer(text):
                cq_data_str = match.group(1) or ""
                params = _parse_cq_params(cq_data_str)
                raw_url = params.get("url", "").strip()
                raw_file = (params.get("file") or params.get("file_id") or "").strip()
                st = _normalize_sub_type(params.get("subtype") or params.get("sub_type"))

                if not raw_url and (raw_file.startswith("http://") or raw_file.startswith("https://")):
                    raw_url = raw_file

                # 过滤无效空 URL
                if raw_url and raw_url not in seen_urls:
                    seen_urls.add(raw_url)
                    images.append({
                        "url": raw_url,
                        "file": raw_file,
                        "sub_type": st,
                    })

    return images


def extract_message_caption(msg: dict) -> str:
    """
    从 OneBot 11 消息中提取纯文本配文（排除图片本身及 [图片] 占位符）。
    若消息仅包含图片而无任何配文文字，返回空字符串 ""。
    """
    if not isinstance(msg, dict):
        return ""

    message_obj = msg.get("message")
    raw_message = msg.get("raw_message")

    text_parts: List[str] = []

    if isinstance(message_obj, list):
        for seg in message_obj:
            if not isinstance(seg, dict):
                continue
            stype = str(seg.get("type", "")).lower()
            sdata = seg.get("data") or {}
            if stype == "text":
                text = sdata.get("text", "")
                if text:
                    text_parts.append(text)
            elif stype == "at":
                qq = str(sdata.get("qq", ""))
                text_parts.append("@全体成员" if qq == "all" else f"@{qq}")
            elif stype == "face":
                text_parts.append("[表情]")
        raw_result = "".join(text_parts)
    elif isinstance(raw_message, str) and raw_message:
        cleaned = _RE_CQ_IMAGE.sub("", raw_message)
        raw_result = clean_cq_code(cleaned)
    elif isinstance(message_obj, str) and message_obj:
        cleaned = _RE_CQ_IMAGE.sub("", message_obj)
        raw_result = clean_cq_code(cleaned)
    else:
        raw_result = ""

    single_line = _RE_NEWLINES.sub(" ", raw_result)
    single_line = _RE_MULTIPLE_SPACES.sub(" ", single_line).strip()
    single_line = single_line.replace("[图片]", "").strip()
    return single_line


def format_message_line(msg: dict, is_target: bool = False) -> str:
    """
    将单条消息字典格式化为紧凑单行文本。
    格式规范：
      [12:30:15] [群员昵称(QQ号)]: 消息文本 [seq:1082]
    若 is_target 为 True，则在行首添加上下文焦点标识符:
      >>> [12:30:15] [群员昵称(QQ号)]: 消息文本 [seq:1082]
    """
    # 提取时间（跨多周搜索时保留日期，避免只剩 HH:MM:SS 分不清是哪天）
    ts = msg.get("time")
    if isinstance(ts, (int, float)) and ts > 0:
        dt = datetime.datetime.fromtimestamp(ts)
        now_dt = datetime.datetime.now()
        if dt.date() == now_dt.date():
            time_str = dt.strftime("%H:%M:%S")
        elif dt.year == now_dt.year:
            time_str = dt.strftime("%m-%d %H:%M:%S")
        else:
            time_str = dt.strftime("%Y-%m-%d %H:%M:%S")
    else:
        time_str = "未知时间"

    # 提取发言人信息
    sender = msg.get("sender") or {}
    uid = sender.get("user_id") or msg.get("user_id") or "未知"
    nickname = sender.get("card") or sender.get("nickname") or str(uid)
    sender_str = f"{nickname}({uid})"

    # 提取文本内容
    text_content = extract_message_text(msg)

    # 提取序号 (message_seq 优先，若无则使用 real_id 或 message_id)
    seq = msg.get("message_seq")
    if seq is None:
        seq = msg.get("real_id")
    if seq is None:
        seq = msg.get("message_id")
    seq_str = f" [seq:{seq}]" if seq is not None else ""

    line = f"[{time_str}] [{sender_str}]: {text_content}{seq_str}"
    if is_target:
        return f">>> {line}"
    return line


def format_message_list(msg_list: List[dict], target_seq: Optional[int] = None) -> str:
    """
    格式化消息列表为按换行符连接的紧凑对话文本。
    支持指定 target_seq，为焦点消息添加 `>>> ` 高亮标记。
    """
    if not msg_list:
        return "（未检索到相关消息）"

    lines = []
    for msg in msg_list:
        seq = msg.get("message_seq")
        if seq is None:
            seq = msg.get("real_id")
        if seq is None:
            seq = msg.get("message_id")

        is_target = (target_seq is not None and seq is not None and int(seq) == int(target_seq))
        lines.append(format_message_line(msg, is_target=is_target))

    return "\n".join(lines)


# =====================================================================
# QQ 历史消息核心底层引擎类
# =====================================================================

class QQHistoryEngine:
    """
    直连 NapCat / NTQQ OneBot 11 的高性能零存储聊天记录与多模态搜图引擎。
    """

    def __init__(
        self,
        api_caller: Optional[Callable[[str, Dict[str, Any]], Awaitable[Any]]] = None,
        http_url: Optional[str] = None,
        http_token: Optional[str] = None,
        timeout: float = 10.0,
    ):
        """
        初始化 QQHistoryEngine。
        
        :param api_caller: 异步 API 调用函数，签名如 `async def call(action: str, params: dict) -> Any`
        :param http_url: NapCat HTTP API 基础地址（如 "http://127.0.0.1:3000"）
        :param http_token: OneBot 11 HTTP Authorization Token（可选）
        :param timeout: HTTP 请求超时时间（秒）
        """
        self.api_caller = api_caller
        self.http_url = http_url.rstrip("/") if http_url else None
        self.http_token = http_token
        self.timeout = timeout
        self._http_session: Optional[Any] = None
        self.last_scan_meta: Dict[str, Any] = {}

    @classmethod
    def from_bot(cls, bot: Any) -> "QQHistoryEngine":
        """
        从 aiocqhttp.CQHttp 实例构建引擎。
        优先使用 bot.call_action 或 bot.call_api。
        """
        if hasattr(bot, "call_action"):
            async def _caller(action: str, params: dict) -> Any:
                return await bot.call_action(action, **params)
            return cls(api_caller=_caller)
        elif hasattr(bot, "call_api"):
            async def _caller(action: str, params: dict) -> Any:
                return await bot.call_api(action, **params)
            return cls(api_caller=_caller)
        else:
            raise TypeError("传入的 bot 实例不包含 call_action 或 call_api 方法")

    @classmethod
    def from_adapter(cls, adapter: Any) -> "QQHistoryEngine":
        """
        从 AstrBot 的 AiocqhttpAdapter 或类似平台适配器构建引擎。
        """
        if hasattr(adapter, "bot") and adapter.bot:
            return cls.from_bot(adapter.bot)
        elif hasattr(adapter, "call_api"):
            async def _caller(action: str, params: dict) -> Any:
                return await adapter.call_api(action, **params)
            return cls(api_caller=_caller)
        raise TypeError("传入的 adapter 不支持获取 bot 或 call_api")

    @classmethod
    def from_event(cls, event: Any) -> "QQHistoryEngine":
        """
        从 AstrBot 消息事件 (AiocqhttpMessageEvent) 中提取底层的 bot 并构建引擎。
        """
        if hasattr(event, "bot") and event.bot:
            return cls.from_bot(event.bot)
        raise TypeError("事件对象未包含有效的 bot 属性")

    @classmethod
    def from_http(cls, base_url: str, token: Optional[str] = None, timeout: float = 10.0) -> "QQHistoryEngine":
        """
        直连 NapCat HTTP API 端点构建引擎（适用于独立 CLI 或第三方服务）。
        """
        return cls(http_url=base_url, http_token=token, timeout=timeout)

    async def _get_http_session(self) -> Any:
        """获取或创建 aiohttp.ClientSession"""
        if self._http_session is None or self._http_session.closed:
            try:
                import aiohttp
                headers = {}
                if self.http_token:
                    headers["Authorization"] = f"Bearer {self.http_token}"
                self._http_session = aiohttp.ClientSession(
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=self.timeout),
                )
            except ImportError:
                raise QQHistoryNetworkError("未安装 aiohttp 依赖，无法使用 HTTP 模式调用 NapCat API")
        return self._http_session

    async def close(self) -> None:
        """释放底层 HTTP 会话资源"""
        if self._http_session and not self._http_session.closed:
            await self._http_session.close()
            self._http_session = None

    async def __aenter__(self) -> "QQHistoryEngine":
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        await self.close()

    # -----------------------------------------------------------------
    # 底层 API 调用与响应解析
    # -----------------------------------------------------------------

    async def call_api(self, action: str, **params: Any) -> Any:
        """
        统一调用 OneBot 11 API 并做严格的异常捕获与解析。
        """
        if self.api_caller:
            try:
                res = await self.api_caller(action, params)
                return self._unwrap_response(res, action)
            except QQHistoryAPIError:
                raise
            except Exception as e:
                logger.error(f"调用 API [{action}] 发生异常: {e}")
                raise QQHistoryEngineError(f"API 调用 [{action}] 失败: {e}") from e

        elif self.http_url:
            session = await self._get_http_session()
            url = f"{self.http_url}/{action}"
            try:
                async with session.post(url, json=params) as resp:
                    if resp.status != 200:
                        raise QQHistoryNetworkError(f"HTTP 状态码异常: {resp.status} - {await resp.text()}")
                    data = await resp.json()
                    return self._unwrap_response(data, action)
            except Exception as e:
                if isinstance(e, (QQHistoryAPIError, QQHistoryNetworkError)):
                    raise
                logger.error(f"HTTP 直连 NapCat [{action}] 发生异常: {e}")
                raise QQHistoryNetworkError(f"直连 NapCat 失败: {e}") from e

        else:
            raise QQHistoryEngineError("未配置 api_caller 也未配置 http_url，无法执行 OneBot API 调用")

    @staticmethod
    def _unwrap_response(resp: Any, action: str) -> Any:
        """
        拆包 OneBot 11 响应结构，做兼容校验。
        """
        if isinstance(resp, dict):
            status = resp.get("status")
            retcode = resp.get("retcode")
            # 当返回标准的 OneBot 响应封装时检查状态码
            if status == "failed" or (retcode is not None and retcode != 0):
                msg = resp.get("message") or resp.get("wording") or resp.get("msg") or "未知错误"
                raise QQHistoryAPIError(retcode=retcode or -1, message=msg, action=action)
            # 若有 data 字段，提取实际 data
            if "data" in resp:
                return resp["data"]
            return resp
        return resp

    @staticmethod
    def _extract_messages_from_payload(payload: Any) -> List[dict]:
        """
        从不同的 API 返回格式中安全解析出原始消息字典列表。
        兼容以下情形：
          1. payload 本身是 list
          2. payload 是 dict，包含 "messages" 列表
          3. payload 是 dict，包含 "data"，且 data 包含 "messages" 列表
        """
        if isinstance(payload, list):
            return [m for m in payload if isinstance(m, dict)]
        if isinstance(payload, dict):
            if "messages" in payload and isinstance(payload["messages"], list):
                return [m for m in payload["messages"] if isinstance(m, dict)]
            if "data" in payload:
                sub = payload["data"]
                if isinstance(sub, list):
                    return [m for m in sub if isinstance(m, dict)]
                if isinstance(sub, dict) and "messages" in sub and isinstance(sub["messages"], list):
                    return [m for m in sub["messages"] if isinstance(m, dict)]
        return []

    # -----------------------------------------------------------------
    # 单批次正本数据拉取 (fetch_group_history / fetch_friend_history)
    # -----------------------------------------------------------------

    @staticmethod
    def _wire_seq_value(seq: Union[int, str]) -> Union[int, str]:
        """超过 JS Number.MAX_SAFE_INTEGER (2^53-1) 的 64 位 NTQQ ID 必须以字符串传给 Node/NapCat，防止 JSON.parse 浮点截断。"""
        iv = int(str(seq).strip())
        if abs(iv) > 9_007_199_254_740_991:
            return str(iv)
        return iv

    async def fetch_group_history(
        self,
        group_id: Union[int, str],
        count: int = 50,
        message_seq: Optional[Union[int, str]] = None,
        reverse_order: Optional[bool] = None,
        disable_get_url: Optional[bool] = None,
    ) -> List[dict]:
        """
        直接向 NTQQ 内存拉取指定群聊历史正本。
        
        :param group_id: 群号
        :param count: 获取条数 (1~100)
        :param message_seq: 起始消息游标（NapCat 中为 message_id / shortId，可选）
        :param reverse_order: 可选传给 NapCat reverseOrder 参数
        :param disable_get_url: 纯文本扫描时传 True 跳过逐图向腾讯 CDN 换链，提速 10 倍以上
        """
        params: Dict[str, Any] = {
            "group_id": int(group_id),
            "count": max(1, min(int(count), 100)),
        }
        if message_seq is not None:
            params["message_seq"] = self._wire_seq_value(message_seq)
        if reverse_order is not None:
            params["reverseOrder"] = bool(reverse_order)
        if disable_get_url is not None:
            params["disable_get_url"] = bool(disable_get_url)

        raw = await self.call_api("get_group_msg_history", **params)
        return self._extract_messages_from_payload(raw)

    async def fetch_friend_history(
        self,
        user_id: Union[int, str],
        count: int = 50,
        message_seq: Optional[Union[int, str]] = None,
        reverse_order: Optional[bool] = None,
        disable_get_url: Optional[bool] = None,
    ) -> List[dict]:
        """
        直接向 NTQQ 内存拉取指定好友私聊历史正本。
        
        :param user_id: 好友 QQ 号
        :param count: 获取条数 (1~100)
        :param message_seq: 起始消息游标（可选）
        :param reverse_order: 可选传给 NapCat reverseOrder 参数
        :param disable_get_url: 纯文本扫描时传 True 跳过逐图向腾讯 CDN 换链
        """
        params: Dict[str, Any] = {
            "user_id": int(user_id),
            "count": max(1, min(int(count), 100)),
        }
        if message_seq is not None:
            params["message_seq"] = self._wire_seq_value(message_seq)
        if reverse_order is not None:
            params["reverseOrder"] = bool(reverse_order)
        if disable_get_url is not None:
            params["disable_get_url"] = bool(disable_get_url)

        raw = await self.call_api("get_friend_msg_history", **params)
        return self._extract_messages_from_payload(raw)

    async def fetch_history(
        self,
        target_type: str,
        target_id: Union[int, str],
        count: int = 50,
        message_seq: Optional[Union[int, str]] = None,
        reverse_order: Optional[bool] = None,
        disable_get_url: Optional[bool] = None,
    ) -> List[dict]:
        """
        统一拉取群聊或私聊正本历史消息。
        :param target_type: 'group' 或 'friend' (或 'private')
        :param target_id: 群号或 QQ 号
        """
        t = target_type.lower()
        if t in ("group", "group_message"):
            return await self.fetch_group_history(
                target_id,
                count=count,
                message_seq=message_seq,
                reverse_order=reverse_order,
                disable_get_url=disable_get_url,
            )
        elif t in ("friend", "private", "user", "friend_message"):
            return await self.fetch_friend_history(
                target_id,
                count=count,
                message_seq=message_seq,
                reverse_order=reverse_order,
                disable_get_url=disable_get_url,
            )
        else:
            raise ValueError(f"未知的目标类型: {target_type}，仅支持 'group' 或 'friend'")

    # -----------------------------------------------------------------
    # 消息规范化与排序辅助
    # -----------------------------------------------------------------

    @staticmethod
    def _get_seq(msg: dict) -> int:
        """获取 OneBot 消息游标 ID（NapCat 下 message_seq == message_id == shortId，用于传回 get_*_msg_history）"""
        seq = msg.get("message_seq")
        if seq is None:
            seq = msg.get("real_id")
        if seq is None:
            seq = msg.get("message_id")
        try:
            return int(seq)
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _get_real_seq(msg: dict) -> int:
        """获取 NTQQ 真实单调递增消息序号 real_seq（若缺失则回退 0，绝不把随机 hash 当成单调序号做大小比较）"""
        raw = msg.get("real_seq")
        if raw is not None and str(raw).strip() != "":
            try:
                return int(raw)
            except (TypeError, ValueError):
                pass
        return 0

    @staticmethod
    def _get_dedup_key(msg: dict) -> Any:
        """构造稳定的消息去重键"""
        nt_id = msg.get("nt_msg_id")
        if nt_id:
            return ("nt", str(nt_id))
        mid = msg.get("message_id")
        if mid is not None:
            return ("id", str(mid))
        mseq = msg.get("message_seq")
        if mseq is not None:
            return ("seq", str(mseq))
        return ("obj", id(msg))

    @staticmethod
    def _sort_key(msg: dict) -> tuple:
        """
        按真实时间线升序（旧 -> 新）排序键：
        优先 (time, real_seq, message_seq)，彻底避免 NapCat 随机 hash message_seq 导致乱序！
        """
        ts = msg.get("time") or 0
        try:
            ts_int = int(ts)
        except (TypeError, ValueError):
            ts_int = 0
        rseq = QQHistoryEngine._get_real_seq(msg)
        cseq = QQHistoryEngine._get_seq(msg)
        return (ts_int, rseq, cseq)

    @staticmethod
    def _normalize_and_sort(msgs: List[dict]) -> List[dict]:
        """
        去重并按真实时间升序（旧 -> 新）正序排列消息。
        """
        seen_keys = set()
        unique_msgs = []
        for m in msgs:
            key = QQHistoryEngine._get_dedup_key(m)
            if key not in seen_keys:
                seen_keys.add(key)
                unique_msgs.append(m)

        unique_msgs.sort(key=QQHistoryEngine._sort_key)
        return unique_msgs

    async def _try_deep_history_action(
        self,
        target_type: str,
        target_id: Union[int, str],
        keyword: str = "",
        count: int = 50,
        sender_id: Optional[Union[int, str]] = None,
        cursor: Optional[Union[int, str]] = None,
        max_scan_depth: int = 3000,
        images_only: bool = False,
        start_time: Optional[int] = None,
        end_time: Optional[int] = None,
    ) -> Optional[tuple]:
        """
        优先尝试 NapCat 桥接插件注册的 `deep_msg_history` 自定义动作：
        直连 NTQQ NodeIKernelMsgService (64位真实 msgId 无限翻页 + 断层 getMsgsBySeqAndCount 补拉
        + queryMsgsWithFilterEx 索引加速)。若 NapCat 未安装该插件则返回 None 平滑回退标准 API。
        """
        t = target_type.lower()
        is_group = t in ("group", "group_message")
        params: Dict[str, Any] = {
            "chat_type": "group" if is_group else "private",
            "count": max(1, min(int(count), 100)),
            "max_scan": max(50, min(int(max_scan_depth), 20000)),
            "batch_size": 80,
            "keyword": keyword or "",
            "images_only": bool(images_only),
        }
        if is_group:
            params["group_id"] = str(target_id)
        else:
            params["user_id"] = str(target_id)
        if sender_id:
            params["sender_id"] = str(sender_id).strip()
        if start_time and int(start_time) > 0:
            params["start_time"] = int(start_time)
        if end_time and int(end_time) > 0:
            params["end_time"] = int(end_time)

        if cursor is not None and str(cursor).strip() not in ("", "0"):
            c_str = str(cursor).strip()
            if c_str.startswith("nt:"):
                params["before_msg_id"] = c_str[3:]
            elif c_str.startswith("seq:"):
                try:
                    params["before_seq"] = int(c_str[4:])
                except ValueError:
                    pass
            elif len(c_str) >= 16 and c_str.isdigit():
                params["before_msg_id"] = c_str
            else:
                # 尝试通过 get_msg 把 NapCat shortId 转换成真实 real_seq
                try:
                    info = await self.call_api("get_msg", message_id=int(c_str))
                    if isinstance(info, dict) and info.get("real_seq"):
                        params["before_seq"] = int(info["real_seq"])
                    else:
                        params["before_seq"] = int(c_str)
                except Exception:
                    try:
                        params["before_seq"] = int(c_str)
                    except ValueError:
                        pass

        try:
            raw = await self.call_api("deep_msg_history", **params)
        except Exception as e:
            logger.debug(f"deep_msg_history 不可用，回退标准 OneBot 分页: {e}")
            return None

        if not isinstance(raw, dict) or "messages" not in raw:
            return None

        msgs = self._normalize_and_sort(self._extract_messages_from_payload(raw))
        next_nt = str(raw.get("next_cursor_msg_id") or "").strip()
        next_seq = raw.get("next_cursor_seq") or 0
        next_cursor = f"nt:{next_nt}" if next_nt else (f"seq:{next_seq}" if next_seq else "")
        meta = {
            "strategy": raw.get("strategy") or "napcat_deep_msg_history",
            "scanned_count": int(raw.get("scanned_count") or len(msgs)),
            "oldest_time": int(raw.get("oldest_time") or 0),
            "newest_time": int(raw.get("newest_time") or 0),
            "next_cursor": next_cursor,
            "has_more": bool(raw.get("has_more")),
            "gaps_backfilled": int(raw.get("gaps_backfilled") or 0),
        }
        return msgs, meta

    # -----------------------------------------------------------------
    # 高级检索：无关键词模式（秒级脉络获取）
    # -----------------------------------------------------------------

    async def get_recent_history(
        self,
        target_type: str,
        target_id: Union[int, str],
        count: int = 50,
        sender_id: Optional[Union[int, str]] = None,
        cursor: Optional[int] = None,
        images_only: bool = False,
    ) -> List[dict]:
        """
        【无关键词模式】秒级获取群聊/私聊最近 N 条消息脉络。
        按时间由旧到新正序排列。
        
        :param target_type: 'group' 或 'friend'
        :param target_id: 群号或 QQ 号
        :param count: 默认 50 条（自动截断保护在 1~100）
        :param sender_id: 发言人 QQ 过滤（可选）
        :param cursor: 指定消息 seq 游标往前拉取（可选）
        :param images_only: 是否仅匹配包含有效图片的消息（默认 False）
        """
        n = max(1, min(int(count), 100))

        # 若不需要发言人过滤且不需要仅图片，单次拉取即刻完成，性能最高
        if not sender_id and not images_only:
            batch = await self.fetch_history(target_type, target_id, count=n, message_seq=cursor)
            sorted_msgs = self._normalize_and_sort(batch)
            return sorted_msgs[-n:]

        # 若指定了发言人过滤或仅图片过滤，则向上追溯补齐到 n 条或追溯完毕
        return await self.search_history(
            target_type=target_type,
            target_id=target_id,
            keyword="",
            count=n,
            sender_id=sender_id,
            cursor=cursor,
            max_scan_depth=300,
            images_only=images_only,
        )

    # -----------------------------------------------------------------
    # 高级检索：有关键词模式（多批次安全追溯扫描）
    # -----------------------------------------------------------------

    async def search_history(
        self,
        target_type: str,
        target_id: Union[int, str],
        keyword: str = "",
        count: int = 50,
        sender_id: Optional[Union[int, str]] = None,
        cursor: Optional[Union[int, str]] = None,
        batch_size: int = 50,
        max_scan_depth: int = 3000,
        images_only: bool = False,
        start_time: Optional[int] = None,
        end_time: Optional[int] = None,
    ) -> List[dict]:
        """
        【有关键词/时间范围模式】多批次安全向上追溯扫描。
        优先走 NapCat 桥接插件的 `deep_msg_history`（NTQQ 64位 msgId 无限翻页 + 断层补拉 + 索引加速）；
        若不可用则平滑回退标准 OneBot `get_*_msg_history` 分页（已修复 NapCat 非单调 hash message_seq 误杀翻页的缺陷）。
        """
        target_count = max(1, min(int(count), 100))
        step_size = max(10, min(int(batch_size), 100))
        depth_limit = max(50, min(int(max_scan_depth), 20000))
        kw = keyword.strip().lower() if keyword else ""
        sender_filter_str = str(sender_id).strip() if sender_id else None
        st_ts = int(start_time) if start_time and int(start_time) > 0 else 0
        et_ts = int(end_time) if end_time and int(end_time) > 0 else 0

        # 1. 优先尝试 NapCat 深度桥接动作（原生 NTQQ 数周漫游/断层补拉/服务端高速过滤）
        deep_res = await self._try_deep_history_action(
            target_type=target_type,
            target_id=target_id,
            keyword=kw,
            count=target_count,
            sender_id=sender_filter_str,
            cursor=cursor,
            max_scan_depth=depth_limit,
            images_only=images_only,
            start_time=st_ts or None,
            end_time=et_ts or None,
        )
        if deep_res is not None:
            msgs, meta = deep_res
            self.last_scan_meta = meta
            return msgs[:target_count]

        # 2. 回退标准 OneBot 11 分页（彻底修复 NapCat 默认 reverseOrder=False 往未来拉 + hash message_seq 误杀翻页两大 Bug！）
        collected_matches: List[dict] = []
        seen_keys = set()
        seen_cursors = set()
        scanned_count = 0
        oldest_time = 0
        newest_time = 0
        last_cursor_id: Optional[int] = None
        has_more = False
        # 实测 NapCat v4.18.42 / NTQQ 9.9.33: reverseOrder=True 才是从 message_seq 向【更早/过去】翻页！
        backward_rev_order: Optional[bool] = True
        import time as _time
        fallback_deadline = _time.monotonic() + 25.0

        current_cursor: Optional[int] = None
        if cursor is not None and str(cursor).strip() not in ("", "0"):
            c_str = str(cursor).strip()
            if c_str.startswith("seq:"):
                c_str = c_str[4:]
            try:
                current_cursor = int(c_str)
            except ValueError:
                current_cursor = None

        while scanned_count < depth_limit and len(collected_matches) < target_count:
            if scanned_count > 0 and _time.monotonic() >= fallback_deadline:
                has_more = True
                break
            if current_cursor is not None:
                if current_cursor in seen_cursors:
                    break
                seen_cursors.add(current_cursor)

            # 因为 getMsgsIncludeSelf 包含锚点消息自身，带游标时至少拉 2 条（余量 +1）避免最后 1 条只拉回锚点误判 has_more=False
            remaining = depth_limit - scanned_count
            pull_count = min(step_size, max(2, remaining + 1) if current_cursor is not None else remaining)
            skip_url_sign = (not images_only)
            try:
                batch = await self.fetch_history(
                    target_type=target_type,
                    target_id=target_id,
                    count=pull_count,
                    message_seq=current_cursor,
                    reverse_order=backward_rev_order if current_cursor is not None else None,
                    disable_get_url=skip_url_sign,
                )
            except Exception as e:
                logger.warning(f"搜索追溯拉取批次失败 (cursor={current_cursor}): {e}")
                break

            # 自动方向校准：若传 reverseOrder=True 没拿到比已见更老的新消息，自动反试一次 reverseOrder=False 兼容旧端
            if current_cursor is not None and batch:
                has_unseen = any(self._get_dedup_key(m) not in seen_keys for m in batch)
                if not has_unseen and backward_rev_order is True:
                    try:
                        alt_batch = await self.fetch_history(
                            target_type=target_type,
                            target_id=target_id,
                            count=pull_count,
                            message_seq=current_cursor,
                            reverse_order=False,
                            disable_get_url=skip_url_sign,
                        )
                        if alt_batch and any(self._get_dedup_key(m) not in seen_keys for m in alt_batch):
                            backward_rev_order = False
                            batch = alt_batch
                    except Exception:
                        pass

            if not batch:
                has_more = False
                break

            # 按真实去重键过滤，彻底避免非单调 hash 碰撞丢消息
            new_msgs = []
            for m in batch:
                dkey = self._get_dedup_key(m)
                if dkey not in seen_keys:
                    seen_keys.add(dkey)
                    new_msgs.append(m)

            if not new_msgs:
                has_more = False
                break

            # 关键修复：按真实时间 (time, real_seq) 升序排序，绝不按随机 hash message_seq 排序！
            new_msgs.sort(key=self._sort_key)
            scanned_count += len(new_msgs)

            oldest_msg = new_msgs[0]
            newest_msg = new_msgs[-1]
            bt_old = int(oldest_msg.get("time") or 0)
            bt_new = int(newest_msg.get("time") or 0)
            if bt_old > 0 and (oldest_time == 0 or bt_old < oldest_time):
                oldest_time = bt_old
            if bt_new > newest_time:
                newest_time = bt_new

            # 从本批最新往最旧评估匹配
            for m in reversed(new_msgs):
                mt = int(m.get("time") or 0)
                if et_ts > 0 and mt > et_ts:
                    continue
                if st_ts > 0 and mt > 0 and mt < st_ts:
                    continue

                if images_only:
                    imgs = extract_message_images(m)
                    if not imgs:
                        continue

                if sender_filter_str:
                    s_info = m.get("sender") or {}
                    msg_sender = str(s_info.get("user_id") or m.get("user_id") or "")
                    if msg_sender != sender_filter_str:
                        continue

                if kw:
                    text_repr = extract_message_text(m).lower()
                    if kw not in text_repr:
                        continue

                collected_matches.append(m)
                if len(collected_matches) >= target_count:
                    break

            # 关键修复：用“时间最老那条消息”的 NapCat shortId 作为下一批游标！
            # 绝不做 `min_seq_in_batch >= current_cursor` 数值大小比较（因为 NapCat shortId 是随机哈希，非单调！）
            next_cursor_id = self._get_seq(oldest_msg)
            oldest_real_seq = self._get_real_seq(oldest_msg)
            last_cursor_id = next_cursor_id

            if st_ts > 0 and bt_old > 0 and bt_old < st_ts:
                has_more = True
                break
            if oldest_real_seq > 0 and oldest_real_seq <= 1:
                has_more = False
                break
            if next_cursor_id == 0:
                has_more = False
                break
            if current_cursor is not None and next_cursor_id == current_cursor:
                has_more = False
                break

            has_more = True
            current_cursor = next_cursor_id

        self.last_scan_meta = {
            "strategy": "onebot_standard_scroll_fixed",
            "scanned_count": scanned_count,
            "oldest_time": oldest_time,
            "newest_time": newest_time,
            "next_cursor": str(last_cursor_id) if last_cursor_id else "",
            "has_more": has_more,
            "gaps_backfilled": 0,
        }
        return self._normalize_and_sort(collected_matches)

    # -----------------------------------------------------------------
    # 高级检索：高层多模态图文互锁历史搜图 (find_history_images)
    # -----------------------------------------------------------------

    async def find_history_images(
        self,
        target_type: str,
        target_id: Union[int, str],
        keyword: str = "",
        count: int = 3,
        sender_id: Optional[Union[int, str]] = None,
        cursor: Optional[int] = None,
        max_scan_depth: int = 300,
        context_window: int = 1,
    ) -> List[Dict[str, Any]]:
        """
        【高层多模态图文互锁搜图】在 NTQQ 历史消息中按条件或以文搜图。

        :param target_type: 'group' 或 'friend'
        :param target_id: 群号或 QQ 号
        :param keyword: 搜索关键词（支持以文搜图：匹配同条配文或前后 1~2 条上下文语境）
        :param count: 期望收集的图片条数（自动截断在 1~10 之间，默认 3）
        :param sender_id: 发送人 QQ 号过滤（可选）
        :param cursor: 起始扫描游标 message_seq（可选）
        :param max_scan_depth: 最大向上扫描消息总深度（默认 300）
        :param context_window: 上下文语境前后关联条数（默认 1，范围 1~2）
        :return: 匹配到的图片列表，每个元素包含：
            url, file, sender_id, sender_name, time, message_seq, caption, context_text, raw_msg
            结果按时间由旧到新正序排列。
        """
        target_count = max(1, min(int(count), 10))
        depth_limit = max(10, min(int(max_scan_depth), 10000))
        ctx_win = max(1, min(int(context_window), 2))
        kw = keyword.strip().lower() if keyword else ""
        sender_filter_str = str(sender_id).strip() if sender_id else None

        all_msgs_dict: Dict[Any, dict] = {}
        seen_cursors = set()
        scanned_count = 0
        current_cursor = cursor
        step_size = 50
        backward_rev_order: Optional[bool] = True

        while scanned_count < depth_limit:
            if current_cursor is not None:
                if current_cursor in seen_cursors:
                    break
                seen_cursors.add(current_cursor)

            pull_count = min(step_size, depth_limit - scanned_count)
            try:
                batch = await self.fetch_history(
                    target_type=target_type,
                    target_id=target_id,
                    count=pull_count,
                    message_seq=current_cursor,
                    reverse_order=backward_rev_order if current_cursor is not None else None,
                )
            except Exception as e:
                logger.warning(f"搜图追溯拉取批次失败 (cursor={current_cursor}): {e}")
                break

            if current_cursor is not None and batch:
                if not any(self._get_dedup_key(m) not in all_msgs_dict for m in batch) and backward_rev_order is True:
                    try:
                        alt_batch = await self.fetch_history(
                            target_type=target_type,
                            target_id=target_id,
                            count=pull_count,
                            message_seq=current_cursor,
                            reverse_order=False,
                        )
                        if alt_batch and any(self._get_dedup_key(m) not in all_msgs_dict for m in alt_batch):
                            backward_rev_order = False
                            batch = alt_batch
                    except Exception:
                        pass

            if not batch:
                break

            new_msgs = []
            for m in batch:
                dkey = self._get_dedup_key(m)
                if dkey not in all_msgs_dict:
                    all_msgs_dict[dkey] = m
                    new_msgs.append(m)

            if not new_msgs:
                break

            new_msgs.sort(key=self._sort_key)
            scanned_count += len(new_msgs)
            oldest_msg = new_msgs[0]
            oldest_real_seq = self._get_real_seq(oldest_msg)
            next_cursor_id = self._get_seq(oldest_msg)

            # 将当前累积的消息池按真实时间升序排列
            sorted_pool = self._normalize_and_sort(list(all_msgs_dict.values()))

            # 评估当前消息池中是否已满足搜图需求
            matched_candidates = self._eval_history_images(
                sorted_pool=sorted_pool,
                kw=kw,
                sender_filter_str=sender_filter_str,
                target_count=target_count,
                context_window=ctx_win,
            )

            # 如果已经收集到足够数量的图片，且最早命中的图片前置上下文充足（或已触底），安全提前退出
            if len(matched_candidates) >= target_count:
                earliest_seq = matched_candidates[-1]["message_seq"]
                earliest_idx = next(
                    (i for i, m in enumerate(sorted_pool) if self._get_seq(m) == earliest_seq),
                    0,
                )
                if earliest_idx >= ctx_win or (oldest_real_seq > 0 and oldest_real_seq <= 1):
                    break

            if oldest_real_seq > 0 and oldest_real_seq <= 1:
                break
            if next_cursor_id == 0:
                break
            if current_cursor is not None and next_cursor_id == current_cursor:
                break
            current_cursor = next_cursor_id

        # 最终在全量拉取的消息池中提取匹配图片
        sorted_pool = self._normalize_and_sort(list(all_msgs_dict.values()))
        final_matches = self._eval_history_images(
            sorted_pool=sorted_pool,
            kw=kw,
            sender_filter_str=sender_filter_str,
            target_count=target_count,
            context_window=ctx_win,
        )

        # 按时间正序排列（旧 -> 新）
        final_matches.sort(key=lambda x: (x.get("time") or 0, x.get("message_seq") or 0))
        return final_matches[:target_count]

    def _eval_history_images(
        self,
        sorted_pool: List[dict],
        kw: str,
        sender_filter_str: Optional[str],
        target_count: int,
        context_window: int = 1,
    ) -> List[Dict[str, Any]]:
        """
        在按时间升序排序的消息池中，倒序（从新到旧）评估并提取匹配的图片列表。
        """
        matched_items: List[Dict[str, Any]] = []

        # 从最新消息往最旧消息检查
        for i in range(len(sorted_pool) - 1, -1, -1):
            m = sorted_pool[i]

            # 1. 发送人过滤
            if sender_filter_str:
                s_info = m.get("sender") or {}
                msg_sender = str(s_info.get("user_id") or m.get("user_id") or "")
                if msg_sender != sender_filter_str:
                    continue

            # 2. 提取消息中的图片元数据
            imgs = extract_message_images(m)
            if not imgs:
                continue

            # 3. 提取同条消息配文
            caption = extract_message_caption(m)

            # 4. 提取前后相邻 1~2 条上下文语境
            ctx_start = max(0, i - context_window)
            ctx_end = min(len(sorted_pool), i + context_window + 1)
            ctx_slice = sorted_pool[ctx_start:ctx_end]
            context_text = format_message_list(ctx_slice, target_seq=self._get_seq(m))

            # 5. 关键词以文搜图匹配
            if kw:
                caption_lower = caption.lower()
                text_repr_lower = extract_message_text(m).lower()
                context_lower = context_text.lower()
                # 匹配同条配文、完整文本或前后相邻上下文语境
                if kw not in caption_lower and kw not in text_repr_lower and kw not in context_lower:
                    continue

            # 6. 构造图片结果对象
            sender = m.get("sender") or {}
            sender_uid = sender.get("user_id") or m.get("user_id") or "未知"
            sender_name = sender.get("card") or sender.get("nickname") or str(sender_uid)
            ts = m.get("time") or 0
            seq = self._get_seq(m)

            for img in imgs:
                matched_items.append({
                    "url": img["url"],
                    "file": img.get("file", ""),
                    "sender_id": sender_uid,
                    "sender_name": sender_name,
                    "time": ts,
                    "message_seq": seq,
                    "caption": caption,
                    "context_text": context_text,
                    "raw_msg": m,
                })
                if len(matched_items) >= target_count:
                    break

            if len(matched_items) >= target_count:
                break

        return matched_items

    # -----------------------------------------------------------------
    # 上下文透镜展开能力 (open_context)
    # -----------------------------------------------------------------

    async def open_context(
        self,
        target_type: str,
        target_id: Union[int, str],
        message_seq: int,
        before: int = 3,
        after: int = 3,
    ) -> List[dict]:
        """
        【上下文透镜】根据目标中心消息 seq，精准展开前后各 N 条邻近消息。
        拼接连贯对话上下文，并在后续展示时标明目标中心。
        
        :param target_type: 'group' 或 'friend'
        :param target_id: 群号或 QQ 号
        :param message_seq: 目标中心消息序号 seq
        :param before: 中心消息之前拉取的条数（默认 3，范围 0~20）
        :param after: 中心消息之后拉取的条数（默认 3，范围 0~20）
        :return: 包含中心消息在内的前后邻近消息列表，正序排列
        """
        b_count = max(0, min(int(before), 20))
        a_count = max(0, min(int(after), 20))
        target_seq = int(str(message_seq).strip())

        # 1. 优先走 NapCat 深度桥接插件的 `deep_msg_context`（基于真实 NTQQ msgId / real_seq 精准双向展开，绝不对随机 hash 做加减法！）
        t = target_type.lower()
        is_group = t in ("group", "group_message")
        deep_params: Dict[str, Any] = {
            "chat_type": "group" if is_group else "private",
            "message_id": self._wire_seq_value(target_seq),
            "before": b_count,
            "after": a_count,
        }
        if is_group:
            deep_params["group_id"] = str(target_id)
        else:
            deep_params["user_id"] = str(target_id)
        try:
            deep_raw = await self.call_api("deep_msg_context", **deep_params)
            if isinstance(deep_raw, dict) and isinstance(deep_raw.get("messages"), list) and deep_raw["messages"]:
                return self._normalize_and_sort(deep_raw["messages"])
        except Exception as e:
            logger.debug(f"deep_msg_context 不可用，回退标准 OneBot 透镜: {e}")

        # 2. 回退标准 OneBot 透镜：
        #    注意：NapCat 中 message_seq 是 32 位随机哈希 shortId（通常绝对值很大，且不能做 +1 运算）；
        #    对锚点直接用 reverseOrder=False + reverseOrder=True 双向拉取，仅在像测试桩这样的小整数递增 seq 时才使用 target_seq + a_count + 1！
        collected: List[dict] = []
        looks_like_sequential_seq = 0 < target_seq < 10_000_000

        if looks_like_sequential_seq:
            estimated_future_cursor = target_seq + a_count + 1
            pull_count = min(b_count + a_count + 15, 100)
            try:
                batch = await self.fetch_history(
                    target_type=target_type,
                    target_id=target_id,
                    count=pull_count,
                    message_seq=estimated_future_cursor,
                )
                collected.extend(batch)
            except Exception as e:
                logger.warning(f"透镜向未来拉取失败: {e}")

            has_target = any(self._get_seq(m) == target_seq for m in collected)
            if not has_target or b_count > 0:
                try:
                    before_batch = await self.fetch_history(
                        target_type=target_type,
                        target_id=target_id,
                        count=max(b_count + 5, 10),
                        message_seq=target_seq + 1,
                    )
                    collected.extend(before_batch)
                except Exception as e:
                    logger.warning(f"透镜向前补充拉取失败: {e}")
        else:
            # NapCat 随机哈希 shortId 锚点：直接以 target_seq 自身为锚点双向拉取
            span = max(b_count, a_count) + 5
            for rev in (False, True):
                try:
                    part = await self.fetch_history(
                        target_type=target_type,
                        target_id=target_id,
                        count=min(span, 50),
                        message_seq=target_seq,
                        reverse_order=rev,
                    )
                    collected.extend(part)
                except Exception as e:
                    logger.warning(f"透镜双向拉取失败 (reverseOrder={rev}): {e}")

        # 规范化与排序
        all_sorted = self._normalize_and_sort(collected)
        if not all_sorted:
            return []

        # 寻找目标中心消息的索引
        target_idx = -1
        for idx, m in enumerate(all_sorted):
            if self._get_seq(m) == target_seq:
                target_idx = idx
                break

        if target_idx == -1:
            # 若仍未精准找到 target_seq（可能被撤回或 seq 跨越），找到最近的一个 seq
            closest_idx = 0
            min_diff = float("inf")
            for idx, m in enumerate(all_sorted):
                diff = abs(self._get_seq(m) - target_seq)
                if diff < min_diff:
                    min_diff = diff
                    closest_idx = idx
            target_idx = closest_idx

        # 截取前后窗口 [target_idx - b_count, target_idx + a_count + 1]
        start_idx = max(0, target_idx - b_count)
        end_idx = min(len(all_sorted), target_idx + a_count + 1)

        return all_sorted[start_idx:end_idx]


# =====================================================================
# 模块级独立自测试验桩
# =====================================================================

if __name__ == "__main__":
    print("======================================================")
    print("开始运行 QQHistoryEngine v1.1.0 模块级独立自测...")
    print("======================================================")

    # 1. 构造 Mock 数据源（模拟真实的 NTQQ OneBot 11 响应，涵盖多模态图文场景）
    _MOCK_GROUP_MESSAGES = [
        {
            "message_id": 1001,
            "message_seq": 1001,
            "real_id": 1001,
            "time": 1715000000 + 10,
            "sender": {"user_id": 10001, "nickname": "管理员小王", "card": "管理-小王"},
            "raw_message": "各位请注意，今天下午两点开周会[CQ:at,qq=all]",
            "message": [
                {"type": "text", "data": {"text": "各位请注意，今天下午两点开周会"}},
                {"type": "at", "data": {"qq": "all"}},
            ],
        },
        {
            "message_id": 1002,
            "message_seq": 1002,
            "real_id": 1002,
            "time": 1715000000 + 30,
            "sender": {"user_id": 10002, "nickname": "研发小李", "card": ""},
            "raw_message": "收到，这是最新的设计图[CQ:image,file=design_v1.png,url=http://img.example.com/design_v1.png]",
            "message": [
                {"type": "text", "data": {"text": "收到，这是最新的设计图"}},
                {"type": "image", "data": {"file": "design_v1.png", "url": "http://img.example.com/design_v1.png"}},
            ],
        },
        {
            "message_id": 1003,
            "message_seq": 1003,
            "real_id": 1003,
            "time": 1715000000 + 60,
            "sender": {"user_id": 10003, "nickname": "测试小赵", "card": "QA-小赵"},
            "raw_message": "发现一个紧急 bug：登录模块在 iOS 端闪退\n请研发跟进修复！",
            "message": [
                {"type": "text", "data": {"text": "发现一个紧急 bug：登录模块在 iOS 端闪退\n请研发跟进修复！"}},
            ],
        },
        {
            "message_id": 1004,
            "message_seq": 1004,
            "real_id": 1004,
            "time": 1715000000 + 90,
            "sender": {"user_id": 10002, "nickname": "研发小李", "card": ""},
            "raw_message": "[CQ:reply,id=1003] 我来看下这个 bug，马上拉取日志排查",
            "message": [
                {"type": "reply", "data": {"id": "1003"}},
                {"type": "text", "data": {"text": " 我来看下这个 bug，马上拉取日志排查"}},
            ],
        },
        {
            "message_id": 1005,
            "message_seq": 1005,
            "real_id": 1005,
            "time": 1715000000 + 120,
            "sender": {"user_id": 10001, "nickname": "管理员小王", "card": "管理-小王"},
            "raw_message": "下午周会重点讨论这个 bug[CQ:face,id=14]",
            "message": [
                {"type": "text", "data": {"text": "下午周会重点讨论这个 bug"}},
                {"type": "face", "data": {"id": "14"}},
            ],
        },
        {
            "message_id": 1006,
            "message_seq": 1006,
            "real_id": 1006,
            "time": 1715000000 + 150,
            "sender": {"user_id": 10002, "nickname": "研发小李", "card": ""},
            "raw_message": "bug 已修复，请重新打包验证",
            "message": [
                {"type": "text", "data": {"text": "bug 已修复，请重新打包验证"}},
            ],
        },
        {
            "message_id": 1007,
            "message_seq": 1007,
            "real_id": 1007,
            "time": 1715000000 + 180,
            "sender": {"user_id": 10003, "nickname": "测试小赵", "card": "QA-小赵"},
            "raw_message": "[CQ:image,file=issue_screenshot.png,url=http://img.example.com/issue_screenshot.png]",
            "message": [
                {"type": "image", "data": {"file": "issue_screenshot.png", "url": "http://img.example.com/issue_screenshot.png"}},
            ],
        },
        {
            "message_id": 1008,
            "message_seq": 1008,
            "real_id": 1008,
            "time": 1715000000 + 200,
            "sender": {"user_id": 10003, "nickname": "测试小赵", "card": "QA-小赵"},
            "raw_message": "闪退问题已验证解决，测试通过！",
            "message": [
                {"type": "text", "data": {"text": "闪退问题已验证解决，测试通过！"}},
            ],
        },
        {
            "message_id": 1009,
            "message_seq": 1009,
            "real_id": 1009,
            "time": 1715000000 + 220,
            "sender": {"user_id": 10002, "nickname": "研发小李", "card": ""},
            "raw_message": "好的，大家顺便看一下后台最新的系统架构图",
            "message": [
                {"type": "text", "data": {"text": "好的，大家顺便看一下后台最新的系统架构图"}},
            ],
        },
        {
            "message_id": 1010,
            "message_seq": 1010,
            "real_id": 1010,
            "time": 1715000000 + 240,
            "sender": {"user_id": 10002, "nickname": "研发小李", "card": ""},
            "raw_message": "[CQ:image,file=arch.png,url=http://img.example.com/arch.png]",
            "message": [
                {"type": "image", "data": {"file": "arch.png", "url": "http://img.example.com/arch.png"}},
            ],
        },
        {
            "message_id": 1011,
            "message_seq": 1011,
            "real_id": 1011,
            "time": 1715000000 + 260,
            "sender": {"user_id": 10001, "nickname": "管理员小王", "card": "管理-小王"},
            "raw_message": "收到，整体分层清晰",
            "message": [
                {"type": "text", "data": {"text": "收到，整体分层清晰"}},
            ],
        },
        {
            "message_id": 1012,
            "message_seq": 1012,
            "real_id": 1012,
            "time": 1715000000 + 280,
            "sender": {"user_id": 10004, "nickname": "产品小周", "card": "PM-小周"},
            "raw_message": "UI 方案对比[CQ:image,file=ui_a.png,url=http://img.example.com/ui_a.png][CQ:image,file=ui_b.png,url=http://img.example.com/ui_b.png]",
            "message": [
                {"type": "text", "data": {"text": "UI 方案对比"}},
                {"type": "image", "data": {"file": "ui_a.png", "url": "http://img.example.com/ui_a.png", "subType": 0}},
                {"type": "image", "data": {"file": "ui_b.png", "url": "http://img.example.com/ui_b.png", "subType": 0}},
            ],
        },
        {
            "message_id": 1013,
            "message_seq": 1013,
            "real_id": 1013,
            "time": 1715000000 + 300,
            "sender": {"user_id": 10002, "nickname": "研发小李", "card": ""},
            "raw_message": "本地草稿文件[CQ:image,file=local_only.png]",
            "message": [
                {"type": "text", "data": {"text": "本地草稿文件"}},
                {"type": "image", "data": {"file": "local_only.png"}},
            ],
        },
        {
            "message_id": 1014,
            "message_seq": 1014,
            "real_id": 1014,
            "time": 1715000000 + 330,
            "sender": {"user_id": 10002, "nickname": "研发小李", "card": ""},
            "raw_message": "纯 CQ 码图[CQ:image,file=https://cdn.example.com/pure_cq.png]",
            "message": "纯 CQ 码图[CQ:image,file=https://cdn.example.com/pure_cq.png]",
        },
    ]

    async def mock_caller(action: str, params: dict) -> Any:
        if action == "get_group_msg_history":
            gid = params.get("group_id")
            count = params.get("count", 20)
            cursor_seq = params.get("message_seq")

            # 筛选
            filtered = _MOCK_GROUP_MESSAGES
            if cursor_seq is not None:
                filtered = [m for m in filtered if m["message_seq"] < cursor_seq]

            # 取最后 count 条
            res = filtered[-count:] if len(filtered) > count else filtered
            return {"status": "ok", "retcode": 0, "data": {"messages": res}}

        elif action == "get_friend_msg_history":
            return {"status": "ok", "retcode": 0, "data": {"messages": []}}

        raise QQHistoryAPIError(-1, f"未知的 action: {action}", action)

    async def run_tests():
        engine = QQHistoryEngine(api_caller=mock_caller)

        # -------------------------------------------------------------
        # 单元测试 1: CQ 码清洗与格式化验证
        # -------------------------------------------------------------
        print("\n[测试 1] 验证单行紧凑排版与 CQ 码语义化清洗...")
        test_line = format_message_line(_MOCK_GROUP_MESSAGES[0])
        print(f"  格式化输出: {test_line}")
        assert "@全体成员" in test_line, "CQ:at 解析失败"
        assert "[seq:1001]" in test_line, "seq 格式化失败"
        assert "\n" not in test_line, "未保持单行紧凑排版"

        test_line_img = format_message_line(_MOCK_GROUP_MESSAGES[1])
        print(f"  图片清洗输出: {test_line_img}")
        assert "[图片]" in test_line_img, "CQ:image 简化失败"

        test_line_multiline = format_message_line(_MOCK_GROUP_MESSAGES[2])
        print(f"  换行压缩输出: {test_line_multiline}")
        assert "\n" not in test_line_multiline, "换行未被压缩为单行"
        print("  -> 测试 1 通过！")

        # -------------------------------------------------------------
        # 单元测试 2: 无关键词模式（最近 N 条消息脉络）
        # -------------------------------------------------------------
        print("\n[测试 2] 验证无关键词模式获取最近消息脉络...")
        recent = await engine.get_recent_history("group", 12345678, count=3)
        assert len(recent) == 3, f"预期 3 条，实际获取 {len(recent)} 条"
        assert recent[-1]["message_seq"] == 1014, "最后一条消息应为最新 seq 1014"
        formatted_recent = format_message_list(recent)
        print("  格式化最近消息脉络:\n" + formatted_recent)
        print("  -> 测试 2 通过！")

        # -------------------------------------------------------------
        # 单元测试 3: 有关键词模式（向上追溯与筛选）
        # -------------------------------------------------------------
        print("\n[测试 3] 验证有关键词多批次追溯扫描（搜索 'bug'）...")
        bug_results = await engine.search_history("group", 12345678, keyword="bug", count=10)
        print(f"  检索到包含 'bug' 的消息数: {len(bug_results)}")
        assert len(bug_results) == 4, f"预期 4 条包含 bug 的消息，实际得到 {len(bug_results)}"
        formatted_search = format_message_list(bug_results)
        print("  搜索结果排版:\n" + formatted_search)
        print("  -> 测试 3 通过！")

        # -------------------------------------------------------------
        # 单元测试 4: 发言人过滤
        # -------------------------------------------------------------
        print("\n[测试 4] 验证指定发言人过滤 (user_id=10002)...")
        sender_results = await engine.search_history(
            "group", 12345678, keyword="", count=20, sender_id=10002
        )
        print(f"  研发小李 (10002) 的发言数: {len(sender_results)}")
        assert len(sender_results) == 7, f"预期 7 条，实际得到 {len(sender_results)}"
        assert all(m["sender"]["user_id"] == 10002 for m in sender_results), "存在未匹配发言人的消息"
        print("  -> 测试 4 通过！")

        # -------------------------------------------------------------
        # 单元测试 5: 上下文透镜展开能力 (open_context)
        # -------------------------------------------------------------
        print("\n[测试 5] 验证上下文透镜展开（以 seq:1003 为中心，前后各 1 条）...")
        context_msgs = await engine.open_context(
            "group", 12345678, message_seq=1003, before=1, after=1
        )
        print(f"  上下文消息条数: {len(context_msgs)}")
        assert len(context_msgs) == 3, f"预期 3 条消息，实际得到 {len(context_msgs)}"
        assert context_msgs[0]["message_seq"] == 1002
        assert context_msgs[1]["message_seq"] == 1003
        assert context_msgs[2]["message_seq"] == 1004

        context_output = format_message_list(context_msgs, target_seq=1003)
        print("  上下文透镜排版:\n" + context_output)
        assert ">>> [" in context_output, "未出现目标中心焦点标记 '>>> '"
        print("  -> 测试 5 通过！")

        # -------------------------------------------------------------
        # 单元测试 6: 错误处理测试
        # -------------------------------------------------------------
        print("\n[测试 6] 验证错误处理与保护机制...")
        async def mock_error_caller(action: str, params: dict):
            return {"status": "failed", "retcode": 100, "message": "群不存在或已被风控"}

        err_engine = QQHistoryEngine(api_caller=mock_error_caller)
        try:
            await err_engine.fetch_group_history(999999)
            assert False, "未能捕获 QQHistoryAPIError"
        except QQHistoryAPIError as e:
            print(f"  成功捕获业务异常: {e}")
            assert e.retcode == 100

        print("  -> 测试 6 通过！")

        # -------------------------------------------------------------
        # 单元测试 7: 多模态图片提取 (extract_message_images)
        # -------------------------------------------------------------
        print("\n[测试 7] 验证 extract_message_images 单图、多图、CQ 码与无效 URL 过滤...")
        # 7.1 单图提取
        img_1002 = extract_message_images(_MOCK_GROUP_MESSAGES[1])
        assert len(img_1002) == 1, f"单图提取条数错误: {img_1002}"
        assert img_1002[0]["url"] == "http://img.example.com/design_v1.png"
        assert img_1002[0]["file"] == "design_v1.png"

        # 7.2 多图提取 (1012 有两张图片)
        imgs_1012 = extract_message_images(_MOCK_GROUP_MESSAGES[11])
        assert len(imgs_1012) == 2, f"多图提取条数错误: {imgs_1012}"
        assert imgs_1012[0]["file"] == "ui_a.png"
        assert imgs_1012[1]["file"] == "ui_b.png"

        # 7.3 无效空 URL 过滤 (1013 只有本地 file 无 URL)
        imgs_1013 = extract_message_images(_MOCK_GROUP_MESSAGES[12])
        assert len(imgs_1013) == 0, f"无效空 URL 未被过滤: {imgs_1013}"

        # 7.4 纯 CQ 码图提取且 file 为 URL (1014)
        imgs_1014 = extract_message_images(_MOCK_GROUP_MESSAGES[13])
        assert len(imgs_1014) == 1, f"CQ 码外链提取失败: {imgs_1014}"
        assert imgs_1014[0]["url"] == "https://cdn.example.com/pure_cq.png"
        print("  -> 测试 7 通过！")

        # -------------------------------------------------------------
        # 单元测试 8: 配文提取 (extract_message_caption)
        # -------------------------------------------------------------
        print("\n[测试 8] 验证 extract_message_caption 配文提取...")
        cap_1002 = extract_message_caption(_MOCK_GROUP_MESSAGES[1])
        print(f"  1002 配文: '{cap_1002}'")
        assert cap_1002 == "收到，这是最新的设计图", f"配文不符: {cap_1002}"

        cap_1007 = extract_message_caption(_MOCK_GROUP_MESSAGES[6])
        print(f"  1007 纯图配文: '{cap_1007}'")
        assert cap_1007 == "", f"纯图配文应为空字符串，实际为: '{cap_1007}'"

        cap_1012 = extract_message_caption(_MOCK_GROUP_MESSAGES[11])
        print(f"  1012 多图配文: '{cap_1012}'")
        assert cap_1012 == "UI 方案对比", f"多图配文不符: {cap_1012}"
        print("  -> 测试 8 通过！")

        # -------------------------------------------------------------
        # 单元测试 9: 仅图片检索过滤 (images_only=True)
        # -------------------------------------------------------------
        print("\n[测试 9] 验证 get_recent_history 与 search_history 仅图片过滤...")
        recent_images = await engine.get_recent_history("group", 12345678, count=10, images_only=True)
        print(f"  检索到包含有效图片的消息条数: {len(recent_images)}")
        # 包含有效图片的消息: 1002, 1007, 1010, 1012, 1014 共 5 条 (1013 无 URL 被过滤)
        assert len(recent_images) == 5, f"预期 5 条包含有效图片的消息，实际得到 {len(recent_images)}"
        for msg in recent_images:
            assert len(extract_message_images(msg)) > 0, "存在不含有效图片的消息"

        # 结合 keyword 搜索包含图片的消息
        kw_images = await engine.search_history("group", 12345678, keyword="设计图", images_only=True)
        assert len(kw_images) == 1, f"预期 1 条，实际得到 {len(kw_images)}"
        assert kw_images[0]["message_seq"] == 1002
        print("  -> 测试 9 通过！")

        # -------------------------------------------------------------
        # 单元测试 10: 高层多模态历史搜图 (find_history_images)
        # -------------------------------------------------------------
        print("\n[测试 10] 验证 find_history_images 以文搜图与语境互锁...")
        # 10.1 以同条配文搜图 ("设计图")
        found_design = await engine.find_history_images("group", 12345678, keyword="设计图", count=3)
        print(f"  以文搜图 '设计图' 找到图片数: {len(found_design)}")
        assert len(found_design) == 1, f"预期 1 张设计图，实际得到 {len(found_design)}"
        res_design = found_design[0]
        assert res_design["url"] == "http://img.example.com/design_v1.png"
        assert res_design["caption"] == "收到，这是最新的设计图"
        assert res_design["sender_name"] == "研发小李"
        assert "context_text" in res_design and ">>> [" in res_design["context_text"]

        # 10.2 以相邻前后语境搜图 ("架构图")
        # 1009 是 "好的，大家顺便看一下后台最新的系统架构图"，1010 是无配文的架构图
        found_arch = await engine.find_history_images("group", 12345678, keyword="架构图", count=3)
        print(f"  以文搜图 '架构图' (上下文互锁) 找到图片数: {len(found_arch)}")
        assert len(found_arch) == 1, f"预期通过前后语境命中 1 张架构图，实际得到 {len(found_arch)}"
        assert found_arch[0]["file"] == "arch.png"
        assert "架构图" in found_arch[0]["context_text"], "上下文语境未包含关键词"

        # 10.3 多图消息与 count 自适应截断 (请求 2 张)
        found_multi = await engine.find_history_images("group", 12345678, keyword="UI", count=2)
        print(f"  多图截断搜图 'UI' 结果数: {len(found_multi)}")
        assert len(found_multi) == 2, f"预期截断为 2 张图片，实际得到 {len(found_multi)}"
        assert found_multi[0]["file"] == "ui_a.png"
        assert found_multi[1]["file"] == "ui_b.png"
        assert found_multi[0]["caption"] == "UI 方案对比"

        # 10.4 发言人过滤搜图 (指定产品小周 user_id=10004)
        found_pm = await engine.find_history_images("group", 12345678, sender_id=10004, count=5)
        print(f"  产品小周发送的图片数: {len(found_pm)}")
        assert len(found_pm) == 2, f"预期产品小周发送 2 张图片，实际得到 {len(found_pm)}"
        assert all(str(item["sender_id"]) == "10004" for item in found_pm)

        # 10.5 验证排序（时间正序）与 9 大字段规范
        all_imgs = await engine.find_history_images("group", 12345678, count=10)
        print(f"  群内全量有效图片数: {len(all_imgs)}")
        # 有效图片: 1002(1张), 1007(1张), 1010(1张), 1012(2张), 1014(1张) 共 6 张
        assert len(all_imgs) == 6, f"预期共 6 张有效图片，实际得到 {len(all_imgs)}"
        # 验证时间正序
        times = [item["time"] for item in all_imgs]
        assert times == sorted(times), "搜图结果未按时间正序排列"

        # 验证 9 大必要字段
        required_keys = {"url", "file", "sender_id", "sender_name", "time", "message_seq", "caption", "context_text", "raw_msg"}
        for item in all_imgs:
            missing_keys = required_keys - set(item.keys())
            assert not missing_keys, f"图片结果缺少字段: {missing_keys}"

        print("  -> 测试 10 通过！")

        print("\n======================================================")
        print("所有自测用例（1 ~ 10）全部通过！QQHistoryEngine v1.1.0 运行正常。")
        print("======================================================")

    asyncio.run(run_tests())
