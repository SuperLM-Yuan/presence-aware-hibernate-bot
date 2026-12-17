# -*- coding: utf-8 -*-
"""
DeskBot-S3 v1.0.2 — Original Multimodal Natural-Attention Engine
多模态“自然对话感知（Addressed-to-Me）”核心状态机：

在关闭唤醒词（自然感知模式）时，综合 4 路信号判断你是在“自言自语 / 跟别人说话”还是“在对机器人说话”：
  1. 声纹识别（Voiceprint）：区分主人声音 vs 旁人/视频背景人声
  2. 视觉注视/瞥一眼（ESP32-S3 5关键点头部朝向 + 4秒滑动峰值窗口）
  3. 语用与对话状态机（连续追问窗口 + 12秒反问确认窗口 + 自言自语/打电话快筛）
  4. 单次融合 LLM 裁判与回复（零额外延迟：一次调用同时输出 [IGNORE] / [ASK] / [REPLY]）
"""

from dataclasses import dataclass, field
import re
import time
from typing import Dict, Optional, Tuple

from voiceprint import VoiceprintResult


# 明显属于口头禅 / 叹词 / 思考停顿（没看机器人时直接 0ms 静默忽略）
SHORT_FILLERS = {
    "嗯", "哦", "啊", "额", "呃", "唉", "哎", "哎呀", "哇", "卧槽", "我去",
    "哈哈", "哈哈哈", "呵呵", "嘶", "嗯哼", "好", "好的", "行", "行吧", "嗯嗯",
    "哦哦", "好吧", "没事", "算了", "完了", "不对", "等等", "等一下", "稍等",
}

# 明确属于自言自语/思考吐槽的模式（未注视机器人时扣分）
SELF_TALK_PATTERNS = (
    "不对啊", "怎么回事啊", "怎么又报错", "报错了", "完蛋了", "忘带了", "忘了",
    "先这样吧", "算了算了", "不管了", "麻烦死了", "累死了", "困死了", "饿死了",
    "奇怪了", "真奇怪", "搞不定", "试一下", "我看看", "让我看看", "等会儿",
    "啥玩意", "什么鬼", "神经病", "服了", "无语了",
    "好卡", "太卡", "卡死了", "卡住了", "真慢", "好慢",
    "肯定是这样", "肯定这样", "就是说了", "我就说", "真服了", "太难了",
)

# 明确属于打电话 / 跟旁边真人(舍友/家人)说话的模式（未注视机器人时 0ms 直接忽略）
TALK_TO_OTHER_PATTERNS = (
    "喂你好", "喂你", "喂，", "你到了吗", "你在哪呢", "你过来一下", "过来一下",
    "你帮我拿", "帮我拿", "拿一下", "你递给我", "帮我递", "递一下", "帮我开",
    "关一下门", "开一下门", "关一下灯", "开一下灯", "借我", "借一下",
    "去买", "点外卖", "吃啥", "吃什么", "走吧", "回宿舍",
    "等一下我接个电话", "我接个电话", "先挂了", "挂了啊", "拜拜",
    "妈我", "爸我", "哥们", "兄弟你", "老板", "快递放", "外卖放",
)

# 明确指向 AI 助手的表达（显著加分）
DIRECT_ASSISTANT_PATTERNS = (
    "你好", "你好呀", "哈喽", "在吗", "早安", "早上好", "下午好", "晚上好",
    "帮我", "查一下", "搜一下", "算一下", "翻译", "解释一下", "告诉我",
    "看看这", "看一下", "拍张", "拍照", "识别", "这是什么", "这是啥",
    "几点了", "今天几号", "星期几", "今天天气", "明天天气", "会下雨吗",
    "讲个笑话", "写一段", "写一个", "总结一下", "你觉得", "你认为",
    "你知道吗", "你能", "你可以", "你会", "你叫什么", "机器人",
)

# 反问确认窗口内（机器人刚问完“嗯？是在问我吗？”）的肯定与否定回复
CLARIFY_YES = (
    "对", "是的", "嗯", "嗯对", "问你呢", "叫你呢", "跟你说呢", "找你呢",
    "没错", "对啊", "是的呀", "就是问你", "回答我", "帮我", "快说",
)
CLARIFY_NO = (
    "不是", "没有", "没叫你", "没问你", "不是叫你", "不是问你", "自言自语",
    "跟别人", "不用", "没事", "算了", "闭嘴", "安静", "别插嘴",
)
END_CONVO_WORDS = (
    "行了", "好了没事了", "没事了", "不用了", "退下吧", "闭嘴", "安静吧", "先这样吧",
)


@dataclass
class GazeSnapshot:
    """来自 ESP32-S3 的实时注视/瞥一眼感知快照。"""
    look_now: int = 0            # 当前瞬间正对注视度 0..100
    look_recent_peak: int = 0    # 过去 ~4s 内最高注视度（捕捉说话前短暂瞥一眼）
    look_speech_peak: int = 0    # 本句说话期间最高注视度
    face_cnt: int = 0            # 当前画面人脸数
    max_faces_speech: int = 0    # 说话期间出现过的最多人脸数（>=2 说明旁边有人）
    face_area_pct: int = 0       # 主人脸占画面面积百分比 0..100
    valid: bool = False          # 是否收到过板子的有效注视数据
    ts: float = field(default_factory=time.time)

    @property
    def best_look(self) -> int:
        return max(self.look_now, self.look_recent_peak, self.look_speech_peak)

    def describe_cn(self) -> str:
        if not self.valid:
            return "未获取到摄像头注视信息"
        best = self.best_look
        if best >= 72:
            gaze = f"说话前/中明确正眼看你(注视度{best}%)"
        elif best >= 48:
            gaze = f"说话前/中瞥了你一眼(注视度{best}%)"
        elif best >= 25:
            gaze = f"偏头看别处(注视度{best}%)"
        else:
            gaze = f"完全没看你(注视度{best}%)"
        extra = []
        if max(self.face_cnt, self.max_faces_speech) >= 2:
            extra.append(f"画面中出现多人({max(self.face_cnt, self.max_faces_speech)}人)")
        elif self.face_area_pct >= 12:
            extra.append("人靠得比较近")
        return gaze + ("，" + "、".join(extra) if extra else "")


@dataclass
class AttentionDecision:
    action: str               # "IGNORE" | "RESPOND" | "JUDGE_AND_REPLY" | "DISMISS"
    query: str                # 待回答的文本（若是反问确认成功，自动还原为上一句待答问题）
    score: float              # 0.0 ~ 1.0 综合注意力得分
    reason: str               # 供日志与 UI 展示的中文解释
    prompt_context: str = ""  # 传给单次融合 LLM 裁判的感知上下文
    dismiss_reply: str = ""   # DISMISS 时的简短安抚语（可为空表示静默）
    from_clarify: bool = False


def parse_multimodal_llm_output(raw: str) -> Tuple[str, str]:
    """解析单次融合 LLM 输出的 [IGNORE] / [ASK] / [REPLY] 标签。"""
    s = (raw or "").strip()
    if not s:
        return "IGNORE", ""
    # 兼容半角 [] 与全角 【】
    m = re.match(r"^[\[\【]\s*(IGNORE|ASK|REPLY)\s*[\]\】]\s*(.*)$", s, flags=re.IGNORECASE | re.DOTALL)
    if m:
        tag = m.group(1).upper()
        body = m.group(2).strip()
        if tag == "IGNORE":
            return "IGNORE", ""
        if tag == "ASK":
            return "ASK", body or "嗯？是在问我吗？"
        return "REPLY", body
    # 兜底：若模型直接输出了 IGNORE 字样
    upper = s.upper()
    if upper.startswith("IGNORE"):
        return "IGNORE", ""
    if upper.startswith("ASK"):
        body = s[3:].lstrip(":：- \n")
        return "ASK", body or "嗯？是在问我吗？"
    return "REPLY", s


class NaturalAttentionEngine:
    """每台机器人独立维护对话窗口、反问待答状态与多模态融合打分。"""

    def __init__(self):
        self._followup_until: Dict[str, float] = {}
        self._clarify_until: Dict[str, float] = {}
        self._clarify_query: Dict[str, str] = {}
        self._latest_gaze: Dict[str, GazeSnapshot] = {}

    def update_heartbeat_gaze(
        self, ip: str, look_now: int, look_peak: int, face_cnt: int, face_area: int
    ):
        if not ip:
            return
        self._latest_gaze[ip] = GazeSnapshot(
            look_now=max(0, min(100, int(look_now))),
            look_recent_peak=max(0, min(100, int(look_peak))),
            look_speech_peak=0,
            face_cnt=max(0, int(face_cnt)),
            max_faces_speech=max(0, int(face_cnt)),
            face_area_pct=max(0, min(100, int(face_area))),
            valid=True,
            ts=time.time(),
        )

    def get_recent_gaze(self, ip: str, max_age: float = 5.0) -> GazeSnapshot:
        g = self._latest_gaze.get(ip)
        if g and (time.time() - g.ts) <= max_age:
            return g
        return GazeSnapshot(valid=False)

    def mark_replied(self, ip: str, window_sec: float = 18.0):
        self._followup_until[ip] = time.time() + window_sec
        self._clarify_until.pop(ip, None)
        self._clarify_query.pop(ip, None)

    def mark_clarifying(self, ip: str, pending_query: str, window_sec: float = 13.0):
        self._clarify_until[ip] = time.time() + window_sec
        self._clarify_query[ip] = pending_query
        # 反问时不开启普通追问窗口，避免下一句乱触发
        self._followup_until.pop(ip, None)

    def clear_state(self, ip: str):
        self._followup_until.pop(ip, None)
        self._clarify_until.pop(ip, None)
        self._clarify_query.pop(ip, None)

    def in_followup(self, ip: str) -> bool:
        return time.time() < self._followup_until.get(ip, 0.0)

    def in_clarify(self, ip: str) -> bool:
        return time.time() < self._clarify_until.get(ip, 0.0)

    def evaluate(
        self,
        ip: str,
        text: str,
        vp: VoiceprintResult,
        gaze: Optional[GazeSnapshot],
        wake_hit: bool,
        wake_cleaned_query: str,
        strict_owner: bool = False,
        allow_clarify: bool = True,
        gaze_boost: bool = True,
    ) -> AttentionDecision:
        """评估当前语音段应当如何响应（0ms 本地快速判定 + 候选句交由单次融合 LLM 裁判）。"""
        now = time.time()
        norm = re.sub(r"[\s，。！？,.!?、~～]+", "", text or "")
        if not norm:
            return AttentionDecision("IGNORE", "", 0.0, "空文本")

        g = gaze if (gaze and gaze.valid) else self.get_recent_gaze(ip)

        # 0. 严格主人声纹锁：明显是非主人（旁人/视频声音）时，连唤醒词也拦截（除非未录声纹或语音太短）
        if strict_owner and vp.enrolled and vp.verdict == "OTHER":
            return AttentionDecision(
                "IGNORE", "", 0.05,
                f"严格主人声纹拦截：非主人声音 (相似度 {vp.score:.2f} < 阈值 {vp.threshold:.2f})"
            )

        # 1. 明确喊了唤醒词 -> 立即响应
        if wake_hit:
            return AttentionDecision(
                "RESPOND", wake_cleaned_query or "你好", 0.98,
                f"命中唤醒词 (声纹:{vp.verdict} {vp.score:.2f}, 注视:{g.best_look}%)"
            )

        # 2. 处于“嗯？是在问我吗？”反问确认窗口内 (13s)
        if now < self._clarify_until.get(ip, 0.0):
            pending = self._clarify_query.get(ip, "")
            if any(norm == w or (len(norm) <= 6 and w in norm) for w in CLARIFY_NO):
                self.clear_state(ip)
                return AttentionDecision(
                    "DISMISS", "", 0.10,
                    f"用户否认在叫机器人(“{text}”)，回到安静待命",
                    dismiss_reply="好嘞，我不打扰你。",
                )
            if any(norm == w or (len(norm) <= 8 and w in norm) for w in CLARIFY_YES):
                self.clear_state(ip)
                if pending:
                    return AttentionDecision(
                        "RESPOND", pending, 0.95,
                        f"用户确认是在问机器人(“{text}”)，直接续答原问题：{pending}",
                        from_clarify=True,
                    )
            # 如果用户直接重说/补充了一句完整问题（且不是明显非主人），直接回答新问题
            if len(norm) >= 3 and vp.verdict != "OTHER":
                self.clear_state(ip)
                return AttentionDecision(
                    "RESPOND", text, 0.88,
                    f"反问窗口内用户直接继续提问：{text}",
                    from_clarify=True,
                )

        # 3. 处于正常多轮对话连续追问窗口内 (18s)
        in_followup_bonus = False
        if now < self._followup_until.get(ip, 0.0):
            if any(norm == w or (len(norm) <= 6 and w in norm) for w in END_CONVO_WORDS):
                self.clear_state(ip)
                return AttentionDecision("IGNORE", "", 0.05, f"用户结束本轮对话(“{text}”)")
            if vp.enrolled and vp.verdict == "OTHER" and g.best_look < 65:
                return AttentionDecision(
                    "IGNORE", "", 0.15,
                    f"追问窗口内检测到非主人说话且未注视 (声纹:{vp.score:.2f})"
                )
            if norm in SHORT_FILLERS and g.best_look < 55:
                return AttentionDecision("IGNORE", "", 0.12, f"追问窗口内短叹词忽略(“{text}”)")
            if any(p in norm for p in TALK_TO_OTHER_PATTERNS) and g.best_look < 65:
                return AttentionDecision(
                    "IGNORE", "", 0.08,
                    f"追问窗口内检测到跟旁人/舍友说话(“{text}”，注视:{g.best_look}%)"
                )
            fu_direct = any(p in norm for p in DIRECT_ASSISTANT_PATTERNS)
            fu_self = any(p in norm for p in SELF_TALK_PATTERNS)
            # 只有明确还在看机器人(>=50%)，或给出清晰助手指令，或无摄像头且非自言自语时，才直通追问；
            # 若主人已经转头不看机器人(注视<50%)且在随口吐槽，绝不盲目插嘴，交给下方多模态打分/裁判！
            if (g.valid and g.best_look >= 50) or (fu_direct and not fu_self) or ((not g.valid) and not fu_self):
                return AttentionDecision(
                    "RESPOND", text, 0.90,
                    f"连续对话追问窗口内自然接话 (声纹:{vp.verdict} {vp.score:.2f}, 注视:{g.best_look}%)"
                )
            in_followup_bonus = True

        # 4. 非对话空闲态 —— 0ms 快速过滤明显噪声/叹词/打电话/非主人视频人声
        if vp.enrolled and vp.verdict == "OTHER":
            # 没开严格锁时：如果有人直勾勾盯着机器人问很明确的指令，仍给一个极高门槛机会；否则直接忽略
            if not (g.valid and g.best_look >= 78 and any(p in norm for p in DIRECT_ASSISTANT_PATTERNS)):
                return AttentionDecision(
                    "IGNORE", "", 0.08,
                    f"非主人/背景视频人声静默忽略 (声纹:{vp.score:.2f} < {vp.threshold:.2f}, 注视:{g.best_look}%)"
                )

        # 4.5 眼神×声纹双因子防大声视频误触发：
        # 单麦在旁边大声放同性别视频时，视频主播声纹可能偶发蹭到 0.50~0.61，但此时注视度为 0%！
        # 因此非唤醒、非追问且完全未看机器人(<30%)时，自动把声纹门槛收紧 +0.14，杜绝视频声乱插嘴！
        if vp.enrolled and g.valid and g.best_look < 30 and not in_followup_bonus:
            no_gaze_thr = min(0.75, max(0.62, float(vp.threshold) + 0.14))
            if vp.score < no_gaze_thr:
                return AttentionDecision(
                    "IGNORE", "", 0.10,
                    f"未看机器人(注视 {g.best_look}%)且声纹未达盲听高门槛 ({vp.score:.2f} < {no_gaze_thr:.2f})，疑似视频/背景人声，静默忽略"
                )

        if len(norm) <= 2 and norm in SHORT_FILLERS and g.best_look < 60:
            return AttentionDecision(
                "IGNORE", "", 0.08,
                f"短口头禅/思考叹词忽略(“{text}”，注视:{g.best_look}%)"
            )

        if any(p in norm for p in TALK_TO_OTHER_PATTERNS) and g.best_look < 65:
            return AttentionDecision(
                "IGNORE", "", 0.06,
                f"疑似打电话或跟旁人交流(“{text}”，注视:{g.best_look}%)"
            )

        # 5. 计算多模态综合注意力先验分 (0.0 ~ 1.0)
        score = 0.35
        reasons = []
        if in_followup_bonus:
            score += 0.10
            reasons.append("刚对话过(但已转头)")

        # 5a. 声纹线索
        if vp.enrolled:
            if vp.verdict == "OWNER":
                score += 0.22
                reasons.append(f"主人声纹({vp.score:.2f})")
            elif vp.verdict == "UNCERTAIN":
                score += 0.04
                reasons.append(f"声纹模糊({vp.score:.2f})")
            elif vp.verdict == "OTHER":
                score -= 0.35
                reasons.append(f"非主人({vp.score:.2f})")
        else:
            reasons.append("已关闭声纹" if vp.verdict == "DISABLED" else "未录声纹")

        # 5b. 视觉瞥一眼/注视线索
        if gaze_boost and g.valid:
            bl = g.best_look
            if bl >= 72:
                score += 0.32
                reasons.append(f"正眼注视({bl}%)")
            elif bl >= 48:
                score += 0.18
                reasons.append(f"瞥了一眼({bl}%)")
            elif bl < 25:
                score -= 0.16
                reasons.append(f"未看机器人({bl}%)")
            if max(g.face_cnt, g.max_faces_speech) >= 2 and bl < 65:
                score -= 0.18
                reasons.append("画面多人")

        # 5c. 语言指向线索
        has_direct = any(p in norm for p in DIRECT_ASSISTANT_PATTERNS)
        has_question = (
            ("？" in text) or ("?" in text)
            or any(k in norm for k in ("吗", "呢", "什么", "怎么", "为啥", "为什么", "多少", "哪", "几", "谁"))
        )
        has_self_talk = any(p in norm for p in SELF_TALK_PATTERNS)

        if has_direct:
            score += 0.28
            reasons.append("明确助手意图")
        elif has_question:
            score += 0.10
            reasons.append("疑问句式")

        if has_self_talk and not has_direct:
            score -= 0.28
            reasons.append("疑似自言自语/吐槽")

        if len(norm) <= 3 and not has_direct and g.best_look < 55:
            score -= 0.15
            reasons.append("极短碎语")

        score = max(0.0, min(1.0, score))
        reason_str = " | ".join(reasons)

        # 明显低分（比如低头自言自语、跟旁边人聊天）：直接本地 0ms 忽略，绝不浪费 API 也不闪屏
        if score < 0.26:
            return AttentionDecision(
                "IGNORE", "", score,
                f"综合注意力过低({score:.2f})，静默忽略 [{reason_str}]"
            )

        # 极高确定性（主人声纹或高注视 + 明确助手指令，且无自言自语干扰）：直接进入 RESPOND
        if score >= 0.85 and has_direct and not has_self_talk:
            return AttentionDecision(
                "RESPOND", text, score,
                f"高置信度直接响应({score:.2f}) [{reason_str}]"
            )

        # 候选区（0.26 ~ 0.85 或一般提问）：交给单次融合 LLM 裁判（IGNORE / ASK / REPLY）
        vp_desc = (
            f"主人声纹匹配(相似度{vp.score:.2f})" if vp.verdict == "OWNER"
            else f"声纹略模糊(相似度{vp.score:.2f})" if vp.verdict == "UNCERTAIN"
            else f"疑似非主人(相似度{vp.score:.2f})" if vp.verdict == "OTHER"
            else "已关闭声纹识别" if vp.verdict == "DISABLED"
            else "尚未录入声纹"
        )
        gaze_desc = g.describe_cn() if gaze_boost else "已关闭注视感知"
        ask_rule = (
            "2. [ASK] 确实拿不准主人是在自言自语还是在问你（比如声音模糊、没看你但像在提问）-> "
            "输出 `[ASK] ` 后接一句极简自然反问（如“嗯？是在问我吗？”或“啊？你刚叫我吗？”），不要超过10个字。\n"
            if allow_clarify else
            "2. （当前已关闭反问功能，拿不准时请直接输出 `[IGNORE]`，不要反问。）\n"
        )
        prompt_ctx = (
            f"【实时多模态感知线索】声纹：{vp_desc}；视线：{gaze_desc}；综合先验分：{score:.2f}/1.00。\n"
            f"你是桌面 AI 伴侣小机器人“Lumo（咯莫）”。请结合语气、内容和视线判断主人刚才这句话是不是在对你说：\n"
            f"1. [IGNORE] 只要像在自言自语、随口吐槽/抱怨（如“好卡/免费的肯定这样”）、念屏幕、或跟舍友/家人说话（尤其是“帮我拿/递东西”等需要真人动手的请求，以及主人完全没看你注视0%时的闲聊吐槽）-> 只输出 `[IGNORE]`，不要多写任何字！\n"
            f"{ask_rule}"
            f"3. [REPLY] 如果明显是在向你提问、聊天、求助，或者主人特意看了你一眼跟你说话 -> 输出 `[REPLY] ` 后直接给出亲切简短的口语回复（严格不超过35字，无Markdown）。"
        )

        return AttentionDecision(
            "JUDGE_AND_REPLY", text, score,
            f"送入多模态语境裁判({score:.2f}) [{reason_str}]",
            prompt_context=prompt_ctx,
        )
