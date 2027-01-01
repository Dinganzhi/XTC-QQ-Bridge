# -*- coding: utf-8 -*-
"""反向链路：QQ → 小天才 的命令执行与送达确认（原 bridge.py 的一部分，逻辑未改动）。"""
from __future__ import annotations

from .shared import *  # noqa: F401,F403


def _allow_values(value, field: str, warn) -> set[str]:
    """把 webhook 白名单配置归一成字符串集合（容错，绝不因配置写法差异崩溃）。

    为什么必须归一：旧实现是 `{str(u) for u in (wh.get("allow_from") or [])}`，
    它假设配置一定是列表，但 YAML/JSON 里很容易写成：
      * 标量数字 `allow_from: 10001` -> 对 int 做迭代直接 TypeError，
        而 `do_POST` 当时没有兜底，处理线程不返回任何 HTTP 状态就退出，
        插件侧表现为"桥接未连接"；
      * 带引号的字符串 `allow_from: "10001"` -> 被当成可迭代对象逐个字符拆成
        {'1','0'}，配置里的号码被静默拒绝。
    归一规则：str 视为**单个值**（不拆字符）；int/float 视为单个号码
    （YAML 里 `allow_from: 10001` 不带引号就是数字，这是最常见的正确写法）；
    list/tuple 逐项转 str；其它类型（bool/dict/...）忽略并告警。

    命名以单下划线开头是历史原因；**命令侧 `_qq_scope` 也 import 它** ——
    两条链路必须用同一份归一语义，否则 `/小天才 提醒` 按字符拆群号永远匹配不上。
    """
    if value is None:
        return set()
    if isinstance(value, str):
        v = value.strip()
        return {v} if v else set()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        # bool 是 int 的子类，必须显式排除（`allow_from: true` 是配置错误，不是号码 True）
        return {str(value)}
    if isinstance(value, (list, tuple)):
        return {str(x).strip() for x in value
                if x is not None and str(x).strip()}
    warn(field, value)
    return set()


class ReverseMixin:
    """反向链路：QQ → 小天才 的命令执行与送达确认"""

    def _warn_allow_field_once(self, field: str, value) -> None:
        """白名单写法有问题时只告警一次（每条消息都刷屏反而看不到重点）。"""
        warned = getattr(self, "_allow_field_warned", None)
        if warned is None:
            warned = set()
            try:
                self._allow_field_warned = warned
            except Exception:  # noqa: BLE001 极端只读对象：退化成每次记
                warned = set()
        if field in warned:
            return
        warned.add(field)
        self._log("warning",
                  f"config.yaml -> webhook.{field} 的类型是 {type(value).__name__}，"
                  "已按空白名单处理；请写成列表（如 [10001]）或给号码加引号")

    def qq_sender_allowed(self, qq: str, group: str = "") -> bool:
        """QQ->小天才 接收白名单（config.yaml -> webhook）：
        - 私聊消息：QQ 号必须在 webhook.allow_from 列表里；
        - 群聊消息：群号必须在 webhook.allow_groups 列表里；
        - 对应列表为空 = 该类消息全部拒绝（严格白名单）。
        """
        wh = self.cfg.get("webhook") or {}
        if not isinstance(wh, dict):
            self._warn_allow_field_once("webhook", wh)
            wh = {}
        if group:
            allow = _allow_values(wh.get("allow_groups"), "allow_groups",
                                  self._warn_allow_field_once)
            ok = str(group) in allow
            if not ok:
                self._log("info", f"群聊 {group} 不在白名单（webhook.allow_groups），已忽略")
            return ok
        allow = _allow_values(wh.get("allow_from"), "allow_from",
                              self._warn_allow_field_once)
        ok = str(qq) in allow
        if not ok:
            self._log("info", f"私聊 {qq} 不在白名单（webhook.allow_from），已忽略")
        return ok

    def forward_to_xiaotiancai(self, text: str, user_id: str = "",
                               group_id: str = "", request_id: str = "",
                               images: list[dict] | None = None,
                               segments: list[dict] | None = None) -> bool:
        """QQ -> 小天才：入队（FIFO 保证多消息按顺序处理），由单工作线程串行执行。

        segments 是有序的图文段列表（文字与图片按 QQ 原顺序交替）；不传时保持旧的
        text + images（先文字后图片）行为。
        """
        img_list = [x for x in (images or []) if isinstance(x, dict)] if isinstance(images, list) else []
        seg_list = self._normalize_send_segments(text or "", img_list,
                                                 segments if isinstance(segments, list) else None)
        if not seg_list:
            return False
        where = f"群 {group_id}" if group_id else (f"私聊 {user_id}" if user_id else "未知会话")
        # 收到就打印：便于在控制台确认 QQ 命令/消息真的到达了桥接（用户报告"无法看到"）
        self._log("info", f"[收到QQ命令] 来源={where}"
                          + (f" 内容={text!r}" if text else "")
                          + (f" 图片={len(img_list)}张" if img_list else "")
                          + (f" 段={len(seg_list)}" if len(seg_list) > 1 else "")
                          + (f" request_id={request_id}" if request_id else "")
                          + f"（队列中 {self._job_queue.qsize() + self._fast_queue.qsize()}"
                            " 条待处理）")
        # 让轮询先停一轮 dump，把 adb/操作锁让给发送（见 _poll_loop 开头的让路逻辑）
        if not self._send_pending:
            self._send_pending_ts = time.monotonic()
        self._send_pending = True
        # 走**发送专用队列**：工作线程优先处理它，不排在转发/历史/回执后面（见 _next_job）
        if img_list or segments:
            self._fast_queue.put(("send", text or "", user_id, group_id, request_id,
                                  img_list, seg_list))
        else:
            self._fast_queue.put(("send", text, user_id, group_id, request_id))
        return True

    def _blind_send_allowed(self, contact: str) -> bool:
        """能不能走"预输入"：最近一次轮询确认过**就是目标聊天页**（含标题校验）。

        为什么要这个门闩：预输入是按**缓存坐标**盲点输入框/发送按钮，
        只有"确实在目标聊天页"时才安全。条件：
          * 近 30 秒内轮询判过 STATE_CHAT；
          * 那次读到的聊天标题就是目标联系人（防止盲点把消息发到别的聊天里）；
          * 上次成功发送留下了坐标缓存（`blind_send_ready`）。
        """
        if time.monotonic() - self._chat_ok_ts > 30.0:
            return False
        title = (self._chat_ok_title or "").strip()
        want = (self._display_name(contact) or contact or "").strip()
        if not title or not want:
            return False
        if want != title and want not in title and title not in want:
            return False
        try:
            if not self.xtc.blind_send_ready():
                return False
        except Exception:  # noqa: BLE001 判断失败就走稳妥流程
            return False
        return True

    def _push_text_to_xtc(self, text: str, tag: str = "QQ->小天才") -> bool:
        """把一段文字送进小天才聊天窗口（能用"预输入"就用，失败退回稳妥流程）。

        tag 只用于日志前缀（QQ->小天才 / 送达确认），两条路径共用同一套发送逻辑，
        所以"回执"也能享受预输入的 ~1 秒速度，而不是每次都走 2~3 次 dump 的稳妥流程。
        """
        contact = (self.cfg.get("target") or {}).get("xtc_contact", "")
        if not contact:
            self._log("error", "反向转发需要 config.yaml -> target.xtc_contact")
            return False
        ok = False
        skip_safe = False
        # ① "预输入"：直接按缓存坐标点输入框 + 广播注入 + 点发送，
        #    **不等轮询那次 dump、也不抢操作锁** —— 文字 ~1 秒内就出现在输入框里。
        #    复核放在后面（要 dump），失败再退回稳妥流程。
        if self._blind_send_allowed(contact):
            t0 = time.monotonic()
            staged, why = self.xtc.begin_blind_send(text)
            if staged:
                self._log("info", f"[{tag}] 已预输入（{time.monotonic() - t0:.1f}s），"
                                  "正在复核…")
                with self._op_lock:
                    ok, why, retryable = self.xtc.end_blind_send(text)
                if ok:
                    self._log("info", f"[{tag}] 预输入后发送已复核通过"
                                      f"（总 {time.monotonic() - t0:.1f}s）")
                else:
                    skip_safe = not retryable
                    self._log("warning" if skip_safe else "info",
                              f"[{tag}] 预输入发送未确认（{why}）"
                              + ("，且不宜重发，按失败上报" if skip_safe else "，改用稳妥流程"))
            else:
                self._log("debug", f"[{tag}] 预输入未启用（{why}），走稳妥流程")
        # ② 稳妥流程（未走预输入 / 预输入未送达且可安全重发时）
        if not ok and not skip_safe:
            with self._op_lock:
                in_chat = self.xtc.open_chat(contact)
                ok = in_chat and self.xtc.send_message(text)
            if not in_chat:
                self._log("error", f"[{tag}] 未能进入小天才聊天窗口，未发送")
        return ok

    def _push_image_to_xtc(self, img: dict, tag: str = "QQ->小天才") -> tuple[bool, str, bytes, str]:
        """向小天才发送单张图片，返回 `(成功, 失败原因, 图片字节, 扩展名)`。"""
        contact = (self.cfg.get("target") or {}).get("xtc_contact", "")
        if not contact:
            return False, "反向转发需要 config.yaml -> target.xtc_contact", b"", ""
        if not getattr(self.xtc, "supports_send_image", False):
            return False, "当前为 ADB 模式，仅 IM 直连模式支持向手表发送图片", b"", ""

        raw_bytes = b""
        b64 = str(img.get("image_b64") or "").strip()
        url = str(img.get("url") or "").strip()
        ext = str(img.get("ext") or "").strip().lstrip(".").lower()
        kind = str(img.get("kind") or "").strip().lower()
        if b64:
            import base64
            try:
                raw_bytes = base64.b64decode(b64)
            except Exception as e:  # noqa: BLE001
                return False, f"图片 base64 解码失败: {e}", b"", ""
        if not raw_bytes and not url:
            return False, "图片条目既无 base64 数据也无 URL", b"", ""

        with self._op_lock:
            in_chat = self.xtc.open_chat(contact)
            if not in_chat:
                return False, "未能打开小天才目标会话，未发送图片", raw_bytes, ext
            if kind:
                res = self.xtc.send_image(raw_bytes, url=url, ext=ext, kind=kind)
            else:
                res = self.xtc.send_image(raw_bytes, url=url, ext=ext)
        if isinstance(res, tuple):
            ok, why = bool(res[0]), str(res[1] or "")
        else:
            ok, why = bool(res), ""
        return ok, why, raw_bytes, ext

    # QQ 一条消息包含多段（图文混合 / 多图）时，在手表端加一条可见分组标记。
    _SEND_GROUP_MARKER = "【同一条 QQ 消息，共 {n} 个部分】"

    @staticmethod
    def _normalize_send_segments(text: str, images: list[dict],
                                 segments: list[dict] | None) -> list[dict]:
        """把入参统一成有序段列表，合并相邻文字，过滤视频/非法项。

        segments 为空时退化为旧行为（文字在前、图片在后），保证旧插件/旧调用仍可用。
        """
        out: list[dict] = []
        if isinstance(segments, list) and segments:
            for seg in segments:
                if not isinstance(seg, dict):
                    continue
                typ = str(seg.get("type") or "").lower()
                if typ == "text":
                    t = str(seg.get("text") or "")
                    if t:
                        out.append({"type": "text", "text": t})
                elif typ == "image":
                    item: dict = {k: seg.get(k) for k in ("url", "image_b64", "ext", "kind")
                                  if seg.get(k)}
                    if item:
                        out.append({"type": "image", **item})
                # video：不进入发送链路（QQ→小天才 不支持视频）
        else:
            if text:
                out.append({"type": "text", "text": text})
            for img in images:
                if isinstance(img, dict):
                    item = {k: img.get(k) for k in ("url", "image_b64", "ext", "kind")
                            if img.get(k)}
                    if item:
                        out.append({"type": "image", **item})
        # 合并相邻文字（特殊内容被过滤后留下的文字缝，不应当多算一段）
        merged: list[dict] = []
        for seg in out:
            if seg["type"] == "text" and merged and merged[-1]["type"] == "text":
                merged[-1]["text"] += seg["text"]
            else:
                merged.append(seg)
        return merged

    def _do_send_job(self, text: str, user_id: str, group_id: str, request_id: str,
                     images: list[dict] | None = None,
                     segments: list[dict] | None = None) -> None:
        """实际执行 QQ->小天才 发送 + 送达确认（工作线程内，按入队顺序）。"""
        text = text or ""
        img_list = [x for x in (images or []) if isinstance(x, dict)]
        seg_list = self._normalize_send_segments(text, img_list, segments)
        img_list = [seg for seg in seg_list if seg["type"] == "image"]
        all_text = "".join(seg["text"] for seg in seg_list if seg["type"] == "text")
        display_text = text if text else all_text
        first_text = next((seg["text"] for seg in seg_list if seg["type"] == "text"), "")
        contact = (self.cfg.get("target") or {}).get("xtc_contact", "")
        if not contact:
            self._log("error", "反向转发需要 config.yaml -> target.xtc_contact")
            return
        if not seg_list:
            self._log("warning", "[QQ->小天才] 没有可发送的文字/图片（视频不支持），已忽略")
            return
        # 兼容旧逻辑：整条全文也记一次回声（长文分条时每段另行标记）。
        if display_text and not self._is_media_placeholder(display_text):
            self.echo.mark(display_text)
        self._log("info", f"[QQ->小天才] 开始发送"
                          + (f": {display_text[:80]!r}" if display_text else "")
                          + (f"（含 {len(img_list)} 张图片）" if img_list else "")
                          + (f"（图文共 {len(seg_list)} 段）" if len(seg_list) > 1 else ""))
        t_all = time.monotonic()

        try:
            chunk_limit = int(getattr(self, "_xtc_max_text_chars", 900) or 900)
        except (TypeError, ValueError):
            chunk_limit = 900
        budget = chunk_limit * 10
        remaining = budget
        prepared: list[tuple[str, object]] = []
        too_long = False
        for seg in seg_list:
            if seg["type"] == "text":
                t = str(seg.get("text") or "")
                if not t:
                    continue
                if remaining <= 0:
                    too_long = True
                    continue
                if len(t) > remaining:
                    marker = "（过长截断）"
                    t = t[:max(0, remaining - len(marker))] + marker
                    remaining = 0
                    too_long = True
                else:
                    remaining -= len(t)
                chunks = split_xtc_text(t, chunk_limit)
                if chunks:
                    prepared.append(("text", chunks))
            else:
                prepared.append(("image", seg))
        if too_long:
            self._log("warning", f"[QQ->小天才] 消息过长（超过 {budget} 字），"
                                 "仅发送前部并在末段追加（过长截断）；余下内容未发送")
        if not prepared:
            self._log("warning", "[QQ->小天才] 过滤后没有可发送的内容")
            return

        image_supported = bool(getattr(self.xtc, "supports_send_image", False))
        marker_count = sum(1 for kind, _p in prepared
                           if kind == "text" or image_supported)
        text_ok = True
        img_ok = True
        sent = 0
        text_total = sum(len(p) for kind, p in prepared if kind == "text")
        img_sent = 0
        img_errors: list[str] = []
        marker_ok = True

        # 分组标记：只有 IM 模式能实际发出图片时，才把图片算作“部分”；
        # ADB 模式跳过图片时不应让手表端看到一条“共 N 部分”却少了图的分组。
        if marker_count > 1:
            marker = self._SEND_GROUP_MARKER.format(n=marker_count)
            try:
                self.echo.mark(marker)
                self.history.mark("qq2xtc", marker)
                marker_ok = self._push_text_to_xtc(marker, tag="QQ->小天才")
            except Exception as e:  # noqa: BLE001
                marker_ok = False
                self._log("warning", f"[QQ->小天才] 分组标记发送异常: {e}")
            if not marker_ok:
                self._log("warning", "[QQ->小天才] 分组标记发送失败，正文继续发送")

        try:
            for idx, (kind, payload) in enumerate(prepared, 1):
                if kind == "text":
                    chunks = payload  # type: ignore[assignment]
                    for cidx, chunk in enumerate(chunks, 1):
                        if not self._is_media_placeholder(chunk):
                            self.echo.mark(chunk)
                        try:
                            chunk_ok = self._push_text_to_xtc(chunk, tag="QQ->小天才")
                        except Exception as e:  # noqa: BLE001
                            self._log("warning", f"[QQ->小天才] 发送异常"
                                                 + (f"（第 {cidx}/{len(chunks)} 段）"
                                                    if len(chunks) > 1 else "")
                                                 + f": {e}")
                            chunk_ok = False
                        if not chunk_ok:
                            text_ok = False
                            self._log("error", f"[QQ->小天才] 第 {idx}/{len(prepared)} 段文字发送失败"
                                               + (f"（该段第 {cidx}/{len(chunks)} 小块）"
                                                  if len(chunks) > 1 else ""))
                            break
                        sent += 1
                        self.history.mark("qq2xtc", chunk)
                else:
                    img = payload
                    if not image_supported:
                        img_ok = False
                        reason = "当前为 ADB 模式，仅 IM 直连模式支持向手表发送图片"
                        if reason not in img_errors:
                            img_errors.append(reason)
                            self._log("warning", f"[QQ->小天才] 已跳过 {len(img_list)} 张图片：{reason}")
                        continue
                    try:
                        one_ok, why, raw_bytes, ext = self._push_image_to_xtc(img)  # type: ignore[arg-type]
                    except Exception as e:  # noqa: BLE001
                        one_ok, why, raw_bytes, ext = False, str(e), b"", ""
                    if one_ok:
                        img_sent += 1
                        import hashlib
                        if raw_bytes:
                            # 短期回声：手表端随后轮询到这张图时，用内容哈希识别并跳过，
                            # 避免“自己发的图片又被转发回 QQ”。不能用长期 history
                            # （否则用户 7 天内再发同一张图会被误杀）。
                            self.echo.mark("img:" + hashlib.sha1(raw_bytes).hexdigest()[:16])
                        sent_url = str(getattr(self.xtc, "_last_sent_media_url", "")
                                       or img.get("url") or "")
                        if sent_url:
                            self.echo.mark("url:" + sent_url)
                        # 保留旧的长历史标记（qq2xtc 侧，不参与“小天才→QQ”的 xtc 判重）。
                        h_seed = raw_bytes or str(img.get("url") or "").encode("utf-8")
                        if h_seed:
                            h = hashlib.sha256(h_seed).hexdigest()[:16]
                            self.history.mark("qq2xtc", "图片", h)
                        self._archive_qq_image(
                            raw_bytes, ext=ext,
                            user_id=user_id, group_id=group_id,
                            text_header=first_text or text,
                        )
                    else:
                        img_ok = False
                        if why:
                            img_errors.append(why)
                        self._log("error", f"[QQ->小天才] 第 {idx}/{len(prepared)} 段图片发送失败：{why}")
        finally:
            # 队列里还有待发的就继续让路（_send_pending_ts 不刷新，最长 30 秒兜底）
            self._send_pending = not (self._job_queue.empty() and self._fast_queue.empty())

        ok = text_ok and img_ok
        self._log("info" if ok else "error",
                  f"[QQ->小天才] {'发送成功' if ok else '发送失败'}"
                  + (f"（文字 {sent}/{text_total} 小块）" if text_total else "")
                  + (f"（图片 {img_sent}/{len(img_list)} 张）" if img_list else "")
                  + f"（总 {time.monotonic() - t_all:.1f}s）"
                  + (f": {display_text[:80]!r}" if display_text else ""))
        if display_text and text_ok:
            # 记录到长期历史：即使重启，这条消息也不会被当作"新消息"转发回 QQ
            self.history.mark("qq2xtc", display_text)
            self._archive_qq_send(display_text, user_id=user_id, group_id=group_id)
        # 命令类文本（/小天才 …）的"结果"由命令任务自己写回小天才聊天，
        # 不再向 QQ 发"发送成功"确认，避免误导。
        is_cmd_text = self._is_xtc_cmd_text(display_text)
        if self._confirm_delivery() and (user_id or group_id) and not is_cmd_text:
            img_part = ("[图片 x%d]" % len(img_list)) if len(img_list) > 1 else "[图片]"
            summary = f"{display_text} {img_part}".strip() if display_text else (
                img_part if img_list else "")
            if ok:
                result_msg = "发送成功：" + summary
            elif display_text and text_ok and img_list and not img_ok:
                err_tip = f"（{img_errors[0]}）" if img_errors else ""
                result_msg = f"文字已发送，图片发送失败{err_tip}：{summary}"
            else:
                err_tip = f"（{img_errors[0]}）" if img_errors else ""
                result_msg = f"发送失败{err_tip}：" + summary
            if not marker_ok:
                result_msg += "（分组标记发送失败）"
            if request_id:
                try:
                    ok_r = self.forwarder.reply_result(request_id, result_msg)
                    self._log("info" if ok_r else "error",
                              f"[送达确认] {result_msg}（引用+@ 回传{'成功' if ok_r else '失败'}）")
                except Exception as e:  # noqa: BLE001
                    self._log("warning", f"送达确认回传异常: {e}")
            else:
                self._send_confirm(user_id, group_id, result_msg)

    def _archive_qq_image(self, data: bytes, *, ext: str = "jpg",
                          user_id: str = "", group_id: str = "",
                          text_header: str = "") -> None:
        """QQ -> 小天才 图片发送成功后归档到 media_store 与 msg_log。"""
        sender = "QQ"
        m = re.match(r"^\[(\d{2}-\d{2} \d{2}:\d{2})\] \[(.+?)\] ", text_header or "")
        if m:
            sender = m.group(2)
        media_ref = ""
        if data and getattr(self, "media_store", None) is not None:
            try:
                media_ref = self.media_store.save(data, ext or "jpg") or ""
            except Exception:  # noqa: BLE001 归档失败不影响主流程
                media_ref = ""
        self.msgs.append("qq", sender, "[图片]",
                         source=self._qq_source(user_id, group_id),
                         source_id=str(group_id or user_id or ""),
                         media=media_ref)

    def _xtc_source(self, contact: str = "") -> str:
        """小天才（手表）侧来源：手表/家长侧在 App 内说的都归这里。

        注意：标签里不要出现 GBK 无法表示的符号（某些 emoji / 特殊符号）——中文 Windows 控制台
        会因此整条日志丢失（utils/logger.py 已做兜底，这里也不主动引入）。
        """
        who = self._display_name(contact) if contact else ""
        return "手表" + (f"-{who}" if who else "")

    @staticmethod
    def _qq_source(user_id: str = "", group_id: str = "") -> str:
        """QQ 侧来源：QQ群 <群号> / QQ私聊 <QQ号>。"""
        if group_id:
            return f"QQ群 {group_id}"
        if user_id:
            return f"QQ私聊 {user_id}"
        return "QQ"

    def _archive_qq_send(self, text: str, user_id: str = "", group_id: str = "") -> None:
        """QQ -> 小天才 发送成功后归档到本地消息库（带来源标签）。
        - 发送的整条消息是插件格式 `[MM-DD HH:MM] [QQ昵称] 内容` -> 拆出昵称与内容；
        - 命令文本（/小天才 …）与系统提示不入库。"""
        m = re.match(r"^\[(\d{2}-\d{2} \d{2}:\d{2})\] \[(.+?)\] (.*)$", text)
        if m:
            sender, content = m.group(2), m.group(3)
        else:
            sender, content = "QQ", text
        content = (content or "").strip()
        if not content:
            return
        if any(content.startswith(p) for p in self._system_msg_prefixes()):
            return
        if self._is_xtc_cmd_text(content):
            return
        self.msgs.append("qq", sender, content,
                         source=self._qq_source(user_id, group_id),
                         source_id=str(group_id or user_id or ""))

    def _confirm_delivery(self) -> bool:
        return bool((self.cfg.get("target") or {}).get("confirm_delivery", True))

    def _send_confirm(self, user_id: str, group_id: str, message: str) -> None:
        """向 QQ 发送方发送送达确认（无 request_id 时的降级路径，走插件 /api/forward）。"""
        try:
            if group_id:
                ok = self.forwarder.send("group", str(group_id), message)
            elif user_id:
                ok = self.forwarder.send("private", str(user_id), message)
            else:
                return
            self._log("info" if ok else "error",
                      f"[送达确认] {message} -> {group_id or user_id}（{'成功' if ok else '失败'}）")
        except Exception as e:  # noqa: BLE001
            self._log("warning", f"送达确认发送异常: {e}")

    def _confirm_xtc_delivery(self, message: str) -> None:
        """小天才消息转发到 QQ 成功后，在小天才聊天内回复「发送成功：<转发内容>」。
        确认消息以"发送成功"开头且为家长侧消息（右侧气泡），读取路径按前缀过滤，不会循环转发。

        这段是**低优先级任务**（见 `_queue_confirm_xtc`）：要往聊天页打字，占界面锁好几秒，
        所以排在用户新发的 QQ 消息后面做；能用预输入就用（~1 秒）。"""
        if not self._confirm_delivery():
            return
        try:
            contact = (self.cfg.get("target") or {}).get("xtc_contact", "")
            # 能用预输入时不必先 dump 一次查"在不在聊天页"（门闩已经保证刚确认过聊天页）
            if not self._blind_send_allowed(contact) and not self.xtc.is_in_chat():
                return  # 不在聊天页就不打扰
            confirm_text = "发送成功：" + message
            self.echo.mark(confirm_text)
            if self._push_text_to_xtc(confirm_text, tag="送达确认"):
                self._log("info", f"[送达确认] 已在小天才聊天回复 {confirm_text}")
            else:
                self._log("warning", f"[送达确认] 未能在小天才聊天回复 {confirm_text}")
        except Exception as e:  # noqa: BLE001
            self._log("debug", f"小天才送达确认跳过: {e}")

