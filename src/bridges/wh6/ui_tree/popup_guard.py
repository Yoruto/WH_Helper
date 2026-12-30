"""Three-way popup classification, modal blocking detection, and safe dismissal for WH6."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

from bridges.wh6.ui_tree.schema import PopupCategory, PopupRule, WH6UIMap


@dataclass(frozen=True)
class DialogObservation:
    """Captured metadata for a visible popup/dialog window."""

    hwnd: int
    title: str
    class_name: str
    body_texts: tuple[str, ...] = ()
    buttons: dict[str, int] = field(default_factory=dict)
    is_modal_blocking: bool = False


@dataclass(frozen=True)
class PopupDecision:
    """Action decision for a classified popup window."""

    category: PopupCategory
    rule_name: str | None
    action: str  # DISMISS | LEAVE_FOR_CONFIRM | BLOCK_AND_ALERT
    dismiss_button: str | None = None
    reason: str = ""
    dismissed: bool | None = None


_HIGH_SPECIFICITY_SAFE_RULES = frozenset({"safe_cancel_already_terminal"})
_FATAL_CRITICAL_KEYWORDS = (
    "资金不足",
    "可用资金不足",
    "保证金不足",
    "连接断开",
    "网络断开",
    "强平",
    "异地登录",
    "登录失效",
    "会话超时",
)

# Deterministic hard blocklist for autonomous non-trading popup dismissal.
# Any dialog whose title or body matches any keyword here is strictly forbidden from AI dismissal.
NON_TRADING_DIALOG_BLOCKLIST_KEYWORDS: tuple[str, ...] = (
    "下单",
    "平仓",
    "撤单",
    "改单",
    "委托",
    "成交",
    "手数",
    "开仓",
    "卖开",
    "买开",
    "买平",
    "卖平",
    "反手",
    "清仓",
    "止损",
    "止盈",
    "资金不足",
    "可用资金不足",
    "保证金",
    "强平",
    "爆仓",
    "异地登录",
    "登录失效",
    "会话超时",
    "验证码",
    "图形验证码",
    "短信验证码",
    "密码",
    "交易密码",
    "资金账号",
    "实盘",
    "模拟登录",
    "交易登录",
    "确认下单",
    "操作确认",
    "下单确认",
    "平仓确认",
    "撤单确认",
    "委托确认",
)

# Defense-in-depth blocklist for button labels that imply trading/risk/auth actions.
FORBIDDEN_DIALOG_BUTTON_KEYWORDS: tuple[str, ...] = (
    "买入",
    "卖出",
    "买开",
    "卖开",
    "买平",
    "卖平",
    "平仓",
    "撤单",
    "改单",
    "下单",
    "反手",
    "清仓",
    "强平",
    "爆仓",
    "实盘",
    "登录",
    "验证",
)

# Strictly passive, non-confirming buttons safe to auto-click on unknown non-trading popups
# (never includes confirm/update buttons like '确定'/'确认'/'是'/'同意'/'立即更新').
_PASSIVE_DISMISS_BUTTONS: tuple[str, ...] = (
    "关闭",
    "我知道了",
    "知道了",
    "不再提醒",
    "跳过",
    "以后再说",
    "以后提醒",
    "暂不",
    "稍后",
    "忽略",
    "取消",
    "Close",
    "Cancel",
)

# Common non-trading dialog buttons (both confirm/update and close/dismiss).
# Trading/risk/auth dialogs are blocked upstream by PopupCategory and NON_TRADING_DIALOG_BLOCKLIST_KEYWORDS;
# for all other dialogs (including notices and forced version upgrades), AI may choose any visible non-forbidden button.
SAFE_NON_TRADING_DISMISS_BUTTONS: frozenset[str] = frozenset(
    {
        "关闭",
        "取消",
        "否",
        "稍后",
        "暂不",
        "以后再说",
        "以后提醒",
        "跳过",
        "我知道了",
        "知道了",
        "不再提醒",
        "忽略",
        "确定",
        "确认",
        "是",
        "好的",
        "同意",
        "继续",
        "重试",
        "立即更新",
        "立即升级",
        "更新",
        "升级",
        "安装",
        "OK",
        "Yes",
        "No",
        "Cancel",
        "Close",
    }
)


def evaluate_safe_non_trading_dismiss(
    obs: DialogObservation,
    *,
    rules: tuple[PopupRule, ...],
    method: str = "click_button",
    button_text: str | None = None,
) -> tuple[bool, str, str]:
    """Deterministically verify whether a live dialog may be handled as a non-trading/non-risk/non-auth popup.

    Returns ``(allowed, code, reason)``. Strictly blocks trading confirmations, risk/critical alerts,
    and auth/captcha dialogs, as well as any trading/auth action buttons. For all other dialogs
    (including operational notices and forced version upgrade prompts), allows selecting a visible
    confirm or close button to keep the application running normally.
    """
    decision = classify_popup(obs, rules)
    if decision.category in {PopupCategory.CRITICAL_ALERT, PopupCategory.EXPECTED_CONFIRM}:
        return (
            False,
            "E_DIALOG_FORBIDDEN",
            f"命中受保护弹窗类别 {decision.category.value}（{decision.reason}），严禁自动操作",
        )

    title = obs.title.strip()
    body_joined = " | ".join(obs.body_texts)
    combined = f"{title} | {body_joined}"
    for kw in NON_TRADING_DIALOG_BLOCKLIST_KEYWORDS:
        if kw in combined:
            return (
                False,
                "E_DIALOG_TRADING_KEYWORD",
                f"弹窗包含受保护交易/风控/认证关键词 {kw!r}，严禁自动操作",
            )

    clean_method = str(method or "click_button").strip().lower()
    if clean_method not in {"click_button", "wm_close"}:
        return False, "E_DIALOG_METHOD_INVALID", f"不支持的弹窗处理方式: {method!r}"

    if clean_method == "click_button":
        clean_btn = str(button_text or "").strip()
        if not clean_btn or len(clean_btn) > 32:
            return (
                False,
                "E_DIALOG_BUTTON_NOT_ALLOWED",
                f"按钮文字无效: {clean_btn!r}",
            )
        for bad_kw in FORBIDDEN_DIALOG_BUTTON_KEYWORDS:
            if bad_kw in clean_btn:
                return (
                    False,
                    "E_DIALOG_BUTTON_NOT_ALLOWED",
                    f"按钮 {clean_btn!r} 包含受保护交易/认证关键词 {bad_kw!r}，已硬拦截",
                )
        if clean_btn not in obs.buttons:
            return (
                False,
                "E_DIALOG_BUTTON_NOT_ALLOWED",
                f"当前弹窗不存在目标按钮 {clean_btn!r}（可见按钮: {list(obs.buttons.keys())}）",
            )
    return True, "OK", "通过非交易/非风控/非认证弹窗双重校验"


def classify_popup(
    obs: DialogObservation,
    rules: tuple[PopupRule, ...],
) -> PopupDecision:
    """Classify an observed dialog using WH6UIMap popup rules."""
    title = obs.title.strip()
    body_joined = " | ".join(obs.body_texts)
    combined = f"{title} | {body_joined}"

    # High-specificity benign terminal notices (e.g. "撤单失败: 该委托已全部成交，不能进行撤单操作")
    # must not be shadowed by broad "失败" keywords in critical_trading_alert, unless a fatal risk keyword is present.
    if not any(k in combined for k in _FATAL_CRITICAL_KEYWORDS):
        for rule in rules:
            if rule.category == PopupCategory.SAFE_DISMISS and rule.name in _HIGH_SPECIFICITY_SAFE_RULES:
                if any(k in title for k in rule.title_keywords) or any(k in body_joined for k in rule.body_keywords):
                    btn = next((b for b in rule.dismiss_buttons if b in obs.buttons), None)
                    if obs.buttons and btn is None and not rule.allow_wm_close:
                        continue
                    return PopupDecision(
                        category=PopupCategory.SAFE_DISMISS,
                        rule_name=rule.name,
                        action="DISMISS",
                        dismiss_button=btn,
                        reason=f"命中可自动关闭提示弹窗规则 '{rule.name}': {title}",
                    )

    for rule in rules:
        if rule.category == PopupCategory.CRITICAL_ALERT:
            if any(k in title for k in rule.title_keywords) or any(k in body_joined for k in rule.body_keywords):
                return PopupDecision(
                    category=PopupCategory.CRITICAL_ALERT,
                    rule_name=rule.name,
                    action="BLOCK_AND_ALERT",
                    reason=f"命中重要告警弹窗规则 '{rule.name}': {title} | {body_joined}",
                )

    for rule in rules:
        if rule.category == PopupCategory.EXPECTED_CONFIRM:
            if any(k in title for k in rule.title_keywords):
                return PopupDecision(
                    category=PopupCategory.EXPECTED_CONFIRM,
                    rule_name=rule.name,
                    action="LEAVE_FOR_CONFIRM",
                    reason=f"检测到预期的交易确认弹窗: {title}",
                )

    for rule in rules:
        if rule.category == PopupCategory.SAFE_DISMISS:
            if any(k in title for k in rule.title_keywords) or any(k in body_joined for k in rule.body_keywords):
                btn = next((b for b in rule.dismiss_buttons if b in obs.buttons), None)
                if obs.buttons and btn is None and not rule.allow_wm_close:
                    # Only non-confirming buttons are allowed; never auto-click an unapproved button (e.g. '确定').
                    continue
                return PopupDecision(
                    category=PopupCategory.SAFE_DISMISS,
                    rule_name=rule.name,
                    action="DISMISS",
                    dismiss_button=btn,
                    reason=f"命中可自动关闭提示弹窗规则 '{rule.name}': {title}",
                )

    # Universal fallback for unknown software push/promo/notice popups:
    # if the dialog contains NO trading/risk/auth keywords and exposes a strictly passive
    # non-confirming close button, dismiss it automatically without needing a title whitelist.
    if not any(kw in combined for kw in NON_TRADING_DIALOG_BLOCKLIST_KEYWORDS):
        passive_btn = next((b for b in _PASSIVE_DISMISS_BUTTONS if b in obs.buttons), None)
        if passive_btn is not None:
            return PopupDecision(
                category=PopupCategory.SAFE_DISMISS,
                rule_name="auto_safe_passive_dismiss",
                action="DISMISS",
                dismiss_button=passive_btn,
                reason=f"非交易/非风控/非认证弹窗，命中安全关闭按钮 '{passive_btn}': {title}",
            )

    return PopupDecision(
        category=PopupCategory.UNKNOWN,
        rule_name=None,
        action="BLOCK_AND_ALERT",
        reason=f"检测到未识别弹窗: 窗口类={obs.class_name}, 标题={title}",
    )


class PopupGuard:
    """Scan and handle unexpected popups before UI navigation or execution."""

    def __init__(
        self,
        ui_map: WH6UIMap,
        *,
        dismiss_fn: Callable[[DialogObservation, str | None], bool] | None = None,
    ) -> None:
        self.ui_map = ui_map
        self._dismiss_fn = dismiss_fn

    def sweep(
        self,
        dialogs: list[DialogObservation],
        *,
        allow_expected_confirm: bool = False,
    ) -> list[PopupDecision]:
        """Evaluate visible dialogs; dismiss safe tips and return any blocking/alert decisions."""
        decisions: list[PopupDecision] = []
        for dlg in dialogs:
            dec = classify_popup(dlg, self.ui_map.popup_rules)
            if dec.category == PopupCategory.SAFE_DISMISS:
                dismissed_ok: bool | None = None
                if self._dismiss_fn is not None:
                    res = self._dismiss_fn(dlg, dec.dismiss_button)
                    dismissed_ok = True if res is None else bool(res)
                if dismissed_ok is False:
                    decisions.append(
                        PopupDecision(
                            category=PopupCategory.SAFE_DISMISS,
                            rule_name=dec.rule_name,
                            action="BLOCK_AND_ALERT",
                            dismiss_button=dec.dismiss_button,
                            reason=f"安全弹窗关闭失败 '{dec.rule_name}': {dlg.title}",
                            dismissed=False,
                        )
                    )
                else:
                    decisions.append(
                        PopupDecision(
                            category=dec.category,
                            rule_name=dec.rule_name,
                            action=dec.action,
                            dismiss_button=dec.dismiss_button,
                            reason=dec.reason,
                            dismissed=dismissed_ok,
                        )
                    )
                continue
            if dec.category == PopupCategory.EXPECTED_CONFIRM:
                if allow_expected_confirm:
                    decisions.append(dec)
                else:
                    decisions.append(
                        PopupDecision(
                            category=PopupCategory.EXPECTED_CONFIRM,
                            rule_name=dec.rule_name,
                            action="BLOCK_AND_ALERT",
                            reason=f"非预期状态下出现残留交易确认弹窗: {dlg.title}",
                        )
                    )
                continue
            decisions.append(dec)
        return decisions

    @staticmethod
    def has_blocking_alert(decisions: list[PopupDecision]) -> PopupDecision | None:
        for dec in decisions:
            if dec.action == "BLOCK_AND_ALERT":
                return dec
        return None

    @staticmethod
    def has_execution_blocker(
        dialogs: list[DialogObservation],
        decisions: list[PopupDecision],
    ) -> PopupDecision | None:
        """Return the first decision that truly blocks login/order/close execution.

        Always blocks on CRITICAL_ALERT and unexpected EXPECTED_CONFIRM dialogs.
        For UNKNOWN (or failed SAFE_DISMISS) decisions, only blocks when Win32 reports
        the dialog is actually modal-blocking (`dlg.is_modal_blocking == True`).
        """
        for dlg, dec in zip(dialogs, decisions):
            if dec.action != "BLOCK_AND_ALERT":
                continue
            if dec.category in {PopupCategory.CRITICAL_ALERT, PopupCategory.EXPECTED_CONFIRM}:
                return dec
            if dlg.is_modal_blocking:
                return dec
        return None
