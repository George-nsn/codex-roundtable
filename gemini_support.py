from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional


BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
SECRETS_FILE = DATA_DIR / "secrets.json"
PROFILE_DIR = DATA_DIR / "gemini-profile"
MODES_FILE = DATA_DIR / "gemini_modes.json"

BROWSER_LOCK = threading.RLock()

COOKIE_NAMES = {
    "__Secure-1PSID",
    "__Secure-1PSIDTS",
    "__Secure-3PSID",
    "__Secure-3PSIDTS",
    "__Secure-1PAPISID",
    "__Secure-3PAPISID",
    "SID",
    "HSID",
    "SSID",
    "APISID",
    "SAPISID",
    "SIDCC",
    "NID",
    "AEC",
    "SOCS",
}

FALLBACK_THINKING_LEVELS = [
    {"id": "low", "label": "低", "desc": "快速、高效"},
    {"id": "medium", "label": "中", "desc": "深度适中"},
    {"id": "high", "label": "高", "desc": "超级详尽"},
]

FALLBACK_MODES = [
    {"id": "auto", "mode_id": "", "label": "自动", "sublabel": "根据需求调整回答", "desc": "由 Gemini 根据问题自动选择", "locked": False},
    {"id": "hydrogen", "mode_id": "", "label": "日常帮助", "sublabel": "4 Hydrogen", "desc": "快速、轻量", "locked": False},
    {"id": "neon", "mode_id": "", "label": "更深入的分析", "sublabel": "4 Neon", "desc": "平衡速度与深度", "locked": False},
    {"id": "carbon", "mode_id": "", "label": "代码和复杂工作", "sublabel": "4 Carbon", "desc": "面向代码与复杂任务", "locked": False},
]


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _read_secrets() -> dict[str, Any]:
    if not SECRETS_FILE.exists():
        return {}
    try:
        data = json.loads(SECRETS_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_secrets(data: dict[str, Any]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = SECRETS_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(SECRETS_FILE)


def gemini_cookies() -> dict[str, str]:
    gemini = _read_secrets().get("gemini") or {}
    cookies = gemini.get("cookies") or {}
    return {str(k): str(v) for k, v in cookies.items() if v}


def gemini_status() -> dict[str, Any]:
    secrets = _read_secrets()
    gemini = secrets.get("gemini") or {}
    cookies = gemini.get("cookies") or {}
    captured_at = gemini.get("captured_at")
    age_hours = None
    try:
        if captured_at:
            captured = datetime.fromisoformat(str(captured_at))
            age_hours = round(max(0.0, (datetime.now().astimezone() - captured.astimezone()).total_seconds() / 3600.0), 1)
    except Exception:
        pass
    return {
        "logged_in": bool(cookies.get("__Secure-1PSID") and cookies.get("__Secure-1PSIDTS")),
        "captured_at": captured_at,
        "cookie_age_hours": age_hours,
        "needs_verification": bool(age_hours is not None and age_hours > 6),
        "cookie_names": sorted(cookies.keys()),
        "profile_dir": gemini.get("profile_dir") or str(PROFILE_DIR),
    }


def _find_browser(settings: dict[str, Any]) -> Optional[str]:
    candidates = [
        str(settings.get("gemini_browser_path") or "").strip(),
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ]
    for candidate in candidates:
        if candidate and Path(candidate).exists():
            return candidate
    return None


def _save_cookies(cookies: list[dict[str, Any]]) -> None:
    values: dict[str, str] = {}
    for cookie in cookies:
        name = str(cookie.get("name") or "")
        value = cookie.get("value")
        if not name or value is None:
            continue
        if name in COOKIE_NAMES or "google.com" in str(cookie.get("domain") or ""):
            values[name] = str(value)
    if not values.get("__Secure-1PSID") or not values.get("__Secure-1PSIDTS"):
        raise RuntimeError("Google 已返回页面，但还没有拿到完整的 Gemini 登录 Cookie。请确认已经进入 gemini.google.com/app。")
    secrets = _read_secrets()
    secrets["gemini"] = {
        "cookies": values,
        "captured_at": now_iso(),
        "profile_dir": str(PROFILE_DIR),
        "source": "playwright",
    }
    _write_secrets(secrets)


def _launch_context(playwright: Any, settings: dict[str, Any], headless: bool = True) -> Any:
    browser = _find_browser(settings)
    if not browser:
        raise RuntimeError("找不到 Edge 或 Chrome。请在设置里填写 gemini_browser_path。")
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    return playwright.chromium.launch_persistent_context(
        user_data_dir=str(PROFILE_DIR),
        executable_path=browser,
        headless=headless,
        viewport={"width": 1440, "height": 1000},
        args=["--no-sandbox", "--disable-blink-features=AutomationControlled"],
    )


def _mode_trigger(page: Any) -> Any:
    for selector in (
        "button[aria-label*='模式选择器']",
        "button[aria-label*='mode selector']",
        "button[aria-label*='Mode selector']",
    ):
        locator = page.locator(selector)
        if locator.count():
            return locator.first
    return page.locator("button").filter(has_text=re.compile(r"^(Neon|Hydrogen|Carbon|Auto|自动)$")).first


def _visible_menu(page: Any) -> Any:
    menus = page.locator("gem-menu[role='menu']")
    for i in range(menus.count() - 1, -1, -1):
        item = menus.nth(i)
        try:
            if item.is_visible():
                return item
        except Exception:
            continue
    return None


def _read_menu_items(menu: Any) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    items = menu.locator("gem-menu-item[role='menuitemradio']")
    for i in range(items.count()):
        item = items.nth(i)
        try:
            if not item.is_visible():
                continue
            label_el = item.locator(".label").first
            sub_el = item.locator(".sublabel").first
            desc_el = item.locator(".description").first
            label = (label_el.inner_text() if label_el.count() else "").strip()
            sublabel = (sub_el.inner_text() if sub_el.count() else "").strip()
            desc = (desc_el.inner_text() if desc_el.count() else "").strip()
            cls = item.get_attribute("class") or ""
            mode_id = item.get_attribute("data-mode-id") or ""
            selected = "selected" in cls or item.locator("[aria-label='已选中']").count() > 0
            locked = mode_id.lower().startswith("upsell_") or "locked" in cls.lower() or "disabled" in cls.lower()
            result.append(
                {
                    "mode_id": mode_id,
                    "label": label,
                    "sublabel": sublabel,
                    "desc": desc,
                    "selected": selected,
                    "locked": locked,
                }
            )
        except Exception:
            continue
    return result


def _mode_key(label: str, sublabel: str, mode_id: str) -> str:
    if label in {"自动", "Auto", "自动选择"}:
        return "auto"
    tokens = re.findall(r"[A-Za-z0-9]+", sublabel or "")
    if tokens:
        return tokens[-1].lower()
    slug = re.sub(r"[^a-z0-9]+", "-", (label or "").lower()).strip("-")
    if slug:
        return slug[:40]
    return "mode-" + hashlib.sha1((mode_id or label).encode("utf-8")).hexdigest()[:8]


def _thinking_key(label: str, index: int) -> str:
    low = (label or "").strip().lower()
    if low in {"低", "low"}:
        return "low"
    if low in {"中", "medium", "mid"}:
        return "medium"
    if low in {"高", "high"}:
        return "high"
    return ["low", "medium", "high"][index] if index < 3 else f"level-{index + 1}"


def open_mode_menu(page: Any, wait_ms: int = 700) -> Any:
    trigger = _mode_trigger(page)
    if not trigger.count():
        raise RuntimeError("找不到 Gemini 模式选择器。页面可能还没有加载完成，或者登录已失效。")
    trigger.click()
    page.wait_for_timeout(wait_ms)
    menu = _visible_menu(page)
    if menu is None:
        raise RuntimeError("Gemini 模式菜单没有打开。")
    return menu


def _click_text(page: Any, pattern: str, scope: Any = None, timeout: int = 4000) -> bool:
    root = scope or page
    locator = root.get_by_text(re.compile(pattern))
    count = locator.count()
    for i in range(count):
        el = locator.nth(i)
        try:
            if el.is_visible():
                el.click()
                return True
        except Exception:
            continue
    return False


def discover_gemini_modes(settings: dict[str, Any], timeout: float = 60.0) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "detected_at": now_iso(),
        "source": "playwright",
        "modes": [],
        "thinking_levels": list(FALLBACK_THINKING_LEVELS),
        "default_mode": "hydrogen",
        "error": None,
    }
    with BROWSER_LOCK:
        from playwright.sync_api import sync_playwright

        context = None
        try:
            with sync_playwright() as playwright:
                context = _launch_context(playwright, settings, headless=True)
                page = context.pages[0] if context.pages else context.new_page()
                page.goto("https://gemini.google.com/app", wait_until="domcontentloaded", timeout=60000)
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    if _mode_trigger(page).count():
                        break
                    page.wait_for_timeout(1000)
                page.wait_for_timeout(1500)
                menu = open_mode_menu(page)
                raw_items = _read_menu_items(menu)
                modes: list[dict[str, Any]] = []
                seen: set[str] = set()
                for raw in raw_items:
                    if not raw.get("label"):
                        continue
                    key = _mode_key(raw["label"], raw.get("sublabel") or "", raw.get("mode_id") or "")
                    if key in seen:
                        continue
                    seen.add(key)
                    modes.append(
                        {
                            "id": key,
                            "mode_id": raw.get("mode_id") or "",
                            "label": raw["label"],
                            "sublabel": raw.get("sublabel") or "",
                            "desc": raw.get("desc") or "",
                            "selected": bool(raw.get("selected")),
                            "locked": bool(raw.get("locked")),
                        }
                    )
                if not modes:
                    raise RuntimeError("Gemini 模式菜单里没有读到任何模型选项。")
                payload["modes"] = modes
                selected = next((m["id"] for m in modes if m.get("selected")), "")
                payload["default_mode"] = selected or "auto"

                # Thinking levels live in a second-level menu.
                try:
                    if _click_text(page, r"思考等级|Thinking level|思考级别", menu, timeout=3000):
                        page.wait_for_timeout(600)
                        submenu = _visible_menu(page)
                        if submenu is not None:
                            levels = []
                            for index, raw in enumerate(_read_menu_items(submenu)):
                                if not raw.get("label"):
                                    continue
                                levels.append(
                                    {
                                        "id": _thinking_key(raw["label"], index),
                                        "label": raw["label"],
                                        "desc": raw.get("sublabel") or raw.get("desc") or "",
                                    }
                                )
                            if levels:
                                payload["thinking_levels"] = levels
                except Exception:
                    pass
        except Exception as exc:
            payload["error"] = str(exc)
        finally:
            try:
                if context:
                    context.close()
            except Exception:
                pass
    if payload["modes"]:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        tmp = MODES_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(MODES_FILE)
    return payload


def cached_gemini_modes() -> dict[str, Any]:
    if MODES_FILE.exists():
        try:
            data = json.loads(MODES_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("modes"):
                data.setdefault("thinking_levels", list(FALLBACK_THINKING_LEVELS))
                data.setdefault("default_mode", "auto")
                data["source"] = data.get("source") or "cache"
                return data
        except Exception:
            pass
    return {
        "detected_at": None,
        "source": "fallback",
        "modes": list(FALLBACK_MODES),
        "thinking_levels": list(FALLBACK_THINKING_LEVELS),
        "default_mode": "hydrogen",
        "error": None,
    }


def resolve_mode(settings: dict[str, Any], wanted: str) -> dict[str, Any]:
    catalog = cached_gemini_modes()
    modes = catalog.get("modes") or []
    target = (wanted or "").strip().lower()
    if target:
        for mode in modes:
            if mode.get("locked"):
                continue
            keys = {
                str(mode.get("id") or "").lower(),
                str(mode.get("mode_id") or "").lower(),
                str(mode.get("label") or "").lower(),
                str(mode.get("sublabel") or "").lower(),
                _mode_key(str(mode.get("label") or ""), str(mode.get("sublabel") or ""), str(mode.get("mode_id") or "")),
            }
            if target in keys:
                return mode
    default = str(catalog.get("default_mode") or "")
    for mode in modes:
        if default and str(mode.get("id") or "") == default:
            return mode
    if modes:
        return modes[0]
    return dict(FALLBACK_MODES[0])


def _apply_mode(page: Any, mode: dict[str, Any]) -> None:
    trigger = _mode_trigger(page)
    before = (trigger.inner_text() or "").strip() if trigger.count() else ""
    menu = open_mode_menu(page)
    target = menu.locator("gem-menu-item[role='menuitemradio']")
    clicked = False
    wanted_id = str(mode.get("mode_id") or "")
    if wanted_id:
        for i in range(target.count()):
            item = target.nth(i)
            if (item.get_attribute("data-mode-id") or "") == wanted_id:
                item.click()
                clicked = True
                break
    if not clicked:
        needles = [str(mode.get("sublabel") or ""), str(mode.get("label") or "")]
        for needle in needles:
            if not needle:
                continue
            for i in range(target.count()):
                item = target.nth(i)
                try:
                    text = (item.inner_text() or "").strip()
                except Exception:
                    continue
                if needle.lower() in text.lower():
                    item.click()
                    clicked = True
                    break
            if clicked:
                break
    if not clicked:
        page.keyboard.press("Escape")
        raise RuntimeError(f"Gemini 网页里没有找到模型「{mode.get('label') or mode.get('id')}」。请点「从网页刷新模型」后再试。")
    page.wait_for_timeout(1200)
    trigger_after = _mode_trigger(page)
    after = (trigger_after.inner_text() or "").strip() if trigger_after.count() else ""
    expected = str(mode.get("sublabel") or mode.get("label") or "").strip()
    token = expected.split()[-1] if expected.split() else ""
    accepted = [x for x in (token, str(mode.get("label") or ""), expected) if x]
    matched = any(x.lower() in after.lower() for x in accepted)
    if mode.get("id") != "auto" and after and not matched:
        page.keyboard.press("Escape")
        raise RuntimeError(
            f"Gemini 没有切换到「{mode.get('label') or mode.get('id')}」，当前显示「{after}」。"
            "该模型可能需要更高订阅，或在网页菜单里不可用。"
        )


def _apply_thinking(page: Any, level: str) -> None:
    wanted = (level or "").strip().lower()
    if not wanted or wanted not in {"low", "medium", "high"}:
        return
    menu = open_mode_menu(page)
    if not _click_text(page, r"思考等级|Thinking level|思考级别", menu, timeout=4000):
        page.keyboard.press("Escape")
        raise RuntimeError("Gemini 网页没有找到「思考等级」菜单，可能当前账号/模型不支持。")
    page.wait_for_timeout(700)
    submenu = _visible_menu(page)
    if submenu is None:
        page.keyboard.press("Escape")
        raise RuntimeError("Gemini 思考等级菜单没有打开。")
    items = submenu.locator("gem-menu-item[role='menuitemradio']")
    index = {"low": 0, "medium": 1, "high": 2}[wanted]
    clicked = False
    labels = {"low": {"低", "low"}, "medium": {"中", "medium", "mid"}, "high": {"高", "high"}}
    for i in range(items.count()):
        item = items.nth(i)
        try:
            label_el = item.locator(".label").first
            label = (label_el.inner_text() if label_el.count() else (item.inner_text() or "")).strip().lower()
        except Exception:
            label = ""
        if label in labels[wanted]:
            item.click()
            clicked = True
            break
    if not clicked and items.count() > index:
        items.nth(index).click()
        clicked = True
    page.wait_for_timeout(900)
    if not clicked:
        page.keyboard.press("Escape")
        raise RuntimeError("Gemini 网页里没有找到对应的思考等级。")


class GeminiLoginManager:
    def __init__(self, store: Any):
        self.store = store
        self._lock = threading.RLock()
        self._status: dict[str, Any] = {
            "state": "idle",
            "message": "尚未开始登录",
            "started_at": None,
            "error": None,
        }
        self._stop: Optional[threading.Event] = None
        self._thread: Optional[threading.Thread] = None

    def status(self) -> dict[str, Any]:
        with self._lock:
            current = dict(self._status)
        current.update(gemini_status())
        return current

    def start(self) -> dict[str, Any]:
        with self._lock:
            if self._thread and self._thread.is_alive():
                return self.status()
            self._stop = threading.Event()
            self._status = {
                "state": "starting",
                "message": "正在打开 Google 登录窗口…",
                "started_at": now_iso(),
                "error": None,
            }
            self._thread = threading.Thread(target=self._run, daemon=True, name="gemini-login")
            self._thread.start()
        return self.status()

    def cancel(self) -> dict[str, Any]:
        with self._lock:
            if self._stop:
                self._stop.set()
            if self._status.get("state") in ("starting", "waiting_login"):
                self._status = {
                    "state": "cancelled",
                    "message": "登录已取消。",
                    "started_at": self._status.get("started_at") or now_iso(),
                    "error": None,
                }
        return self.status()

    def _set(self, state: str, message: str, error: Optional[str] = None) -> None:
        with self._lock:
            self._status = {
                "state": state,
                "message": message,
                "started_at": self._status.get("started_at") or now_iso(),
                "error": error,
            }

    def _run(self) -> None:
        settings = self.store.settings()
        timeout = float(settings.get("gemini_login_timeout") or 600)
        playwright = None
        context = None
        try:
            from playwright.sync_api import sync_playwright

            with BROWSER_LOCK:
                playwright = sync_playwright().start()
                context = _launch_context(playwright, settings, headless=False)
                page = context.pages[0] if context.pages else context.new_page()
                page.goto("https://gemini.google.com/app", wait_until="domcontentloaded", timeout=60000)
                self._set("waiting_login", "请在打开的浏览器里完成 Google 登录，登录成功后会自动抓取 Cookie。")
                deadline = time.monotonic() + timeout
                captured = False
                while self._stop and not self._stop.is_set() and time.monotonic() < deadline:
                    if page.is_closed():
                        raise RuntimeError("登录窗口已关闭。")
                    cookies = context.cookies(["https://gemini.google.com", "https://accounts.google.com"])
                    values = {str(c.get("name")): c.get("value") for c in cookies}
                    has_cookies = bool(values.get("__Secure-1PSID") and values.get("__Secure-1PSIDTS"))
                    composer = False
                    try:
                        composer = page.locator("rich-textarea, [contenteditable='true']").count() > 0
                    except Exception:
                        pass
                    if has_cookies and (composer or "gemini.google.com" in page.url):
                        _save_cookies(cookies)
                        captured = True
                        self._set("captured", "登录成功，Gemini Cookie 已保存。")
                        break
                    time.sleep(1.5)
                if not captured and (self._stop and self._stop.is_set()):
                    self._set("cancelled", "登录已取消。")
                elif not captured:
                    self._set("timeout", "等待登录超时。可以再次点击登录按钮刷新 Cookie。")
        except Exception as exc:
            self._set("error", f"登录流程失败：{exc}", str(exc))
        finally:
            try:
                if context:
                    context.close()
            except Exception:
                pass
            try:
                if playwright:
                    playwright.stop()
            except Exception:
                pass


@dataclass
class GeminiResult:
    text: str = ""
    error: Optional[str] = None
    duration: float = 0.0
    usage: dict[str, Any] = field(default_factory=dict)
    stderr: str = ""
    thread_id: Optional[str] = None
    session: Optional[dict[str, Any]] = None
    events: list[dict[str, Any]] = field(default_factory=list)


def _wait_for_editor(page: Any, deadline: float) -> Any:
    editor = page.locator("rich-textarea [contenteditable='true']").first
    while time.monotonic() < deadline:
        if "accounts.google.com" in page.url:
            raise RuntimeError("Gemini 登录已失效，请重新点「打开 Google 登录」。")
        try:
            if editor.count() and editor.is_visible():
                return editor
        except Exception:
            pass
        page.wait_for_timeout(700)
    raise RuntimeError("Gemini 网页没有加载出输入框。登录可能已失效，请重新打开 Google 登录。")


def _wait_for_mode_trigger(page: Any, deadline: float) -> Any:
    while time.monotonic() < deadline:
        trigger = _mode_trigger(page)
        try:
            if trigger.count() and trigger.is_visible():
                return trigger
        except Exception:
            pass
        page.wait_for_timeout(600)
    raise RuntimeError("找不到 Gemini 模式选择器。页面可能还没有加载完成，或者登录已失效。")


RESPONSE_SELECTORS = ("response-container", "model-response", "message-content")


def _login_required(page: Any) -> bool:
    try:
        if "accounts.google.com" in str(page.url):
            return True
        body = ""
        try:
            body = page.locator("body").inner_text()
        except Exception:
            pass
        if "登录即可保存活动记录" in body:
            return True
        if "使用您的 Google 账号" in body or "Email or phone" in body:
            return True
        return False
    except Exception:
        return False


def _response_items(page: Any) -> Any:
    for selector in RESPONSE_SELECTORS:
        try:
            locator = page.locator(selector)
            if locator.count():
                return locator
        except Exception:
            continue
    return page.locator(RESPONSE_SELECTORS[0])


def _response_count(page: Any) -> int:
    try:
        return int(_response_items(page).count())
    except Exception:
        return 0


def _response_last_text(page: Any) -> str:
    try:
        items = _response_items(page)
        if items.count():
            return (items.last.inner_text() or "").strip()
    except Exception:
        pass
    return ""


def _assistant_text(page: Any) -> str:
    try:
        primary = page.locator("assistant-messages-primary")
        if primary.count():
            return (primary.first.inner_text() or "").strip()
    except Exception:
        pass
    return _response_last_text(page)


def _response_finished(page: Any) -> bool:
    try:
        pending = page.locator("pending-response")
        for i in range(pending.count()):
            if pending.nth(i).is_visible():
                return False
        stops = page.locator("button[aria-label*='停止'], button[aria-label*='Stop response']")
        for i in range(stops.count()):
            if stops.nth(i).is_visible():
                return False
        return True
    except Exception:
        return True


def _wait_for_response(
    page: Any,
    before_count: int,
    before_assistant: str,
    deadline: float,
    stop_event: Optional[threading.Event] = None,
    pause_event: Optional[threading.Event] = None,
) -> str:
    last_text = ""
    stable = 0
    while time.monotonic() < deadline:
        if stop_event and stop_event.is_set():
            raise RuntimeError("已停止。")
        if pause_event and pause_event.is_set():
            while pause_event.is_set() and not (stop_event and stop_event.is_set()):
                page.wait_for_timeout(500)
            continue
        page.wait_for_timeout(1000)
        try:
            if "accounts.google.com" in str(page.url):
                raise RuntimeError("Gemini 登录已失效，请重新点「打开 Google 登录」。")
            current = ""
            count = _response_count(page)
            if count > before_count:
                current = _response_last_text(page)
            else:
                whole = _assistant_text(page)
                if whole and whole != before_assistant:
                    if before_assistant and whole.startswith(before_assistant):
                        current = whole[len(before_assistant):].strip()
                    else:
                        current = whole.strip()
            current = re.sub(r"^(?:Gemini\s*)?(?:正在输入|思考中|Thinking)[\s:：]*", "", current.strip(), flags=re.I).strip()
            if not current:
                continue
            if current == last_text:
                stable += 1
            else:
                last_text = current
                stable = 0
            if stable >= 2 and _response_finished(page):
                return current
        except RuntimeError:
            raise
        except Exception:
            continue
    if last_text:
        return last_text
    raise RuntimeError("等待 Gemini 回复超时。Gemini 网页可能仍在思考，或者页面结构已变化。")

def run_gemini(
    prompt: str,
    persona: dict[str, Any],
    timeout: float,
    on_event: Callable[[dict[str, Any]], None],
    session: Optional[dict[str, Any]] = None,
    settings: Optional[dict[str, Any]] = None,
    stop_event: Optional[threading.Event] = None,
    pause_event: Optional[threading.Event] = None,
) -> GeminiResult:
    result = GeminiResult()
    started = time.monotonic()
    cookies = gemini_cookies()
    if not cookies.get("__Secure-1PSID") or not cookies.get("__Secure-1PSIDTS"):
        result.error = "Gemini 网页账号尚未登录。请到设置里点击「打开 Google 登录」，完成登录并抓取 Cookie。"
        return result
    settings = settings or {}
    wanted_mode = str(persona.get("gemini_model") or "").strip()
    thinking = str(persona.get("gemini_thinking") or "").strip().lower()
    mode = resolve_mode(settings, wanted_mode)
    context = None
    try:
        from playwright.sync_api import sync_playwright

        with BROWSER_LOCK:
            with sync_playwright() as playwright:
                context = _launch_context(playwright, settings, headless=True)
                page = context.pages[0] if context.pages else context.new_page()
                target_url = str((session or {}).get("url") or "").strip() or "https://gemini.google.com/app"
                page.goto(target_url, wait_until="domcontentloaded", timeout=60000)
                page.wait_for_timeout(3500)
                gemini_timeout = float(settings.get("gemini_timeout") or 600)
                deadline = time.monotonic() + max(20.0, float(timeout), gemini_timeout)
                editor = _wait_for_editor(page, min(deadline, time.monotonic() + 30.0))
                _wait_for_mode_trigger(page, min(deadline, time.monotonic() + 30.0))

                if _login_required(page):
                    raise RuntimeError("Gemini 登录已失效，请重新点「打开 Google 登录」。当前无头浏览器没有登录态。")

                _apply_mode(page, mode)
                if thinking:
                    try:
                        _apply_thinking(page, thinking)
                    except Exception as exc:
                        on_event({"type": "thinking", "text": f"思考等级设置失败，已使用网页默认值：{exc}"})

                while pause_event and pause_event.is_set() and not (stop_event and stop_event.is_set()):
                    page.wait_for_timeout(500)
                if stop_event and stop_event.is_set():
                    raise RuntimeError("已停止。")

                # Close any leftover menu and focus the composer.
                page.keyboard.press("Escape")
                page.wait_for_timeout(300)
                editor = page.locator("rich-textarea [contenteditable='true']").first
                editor.click()
                page.wait_for_timeout(200)
                before = _response_count(page)
                before_assistant = _assistant_text(page)
                editor.fill(prompt)
                page.wait_for_timeout(500)
                sent = False
                send = page.locator("button[aria-label='发送'], button[aria-label*='发送'], button[aria-label*='Send']")
                for i in range(send.count()):
                    try:
                        if send.nth(i).is_visible() and not send.nth(i).is_disabled():
                            send.nth(i).click()
                            sent = True
                            break
                    except Exception:
                        continue
                if not sent:
                    editor.press("Enter")
                page.wait_for_timeout(1200)
                text = _wait_for_response(page, before, before_assistant, deadline, stop_event=stop_event, pause_event=pause_event)
                result.text = text.strip()
                result.session = {
                    "url": page.url,
                    "mode": mode.get("id"),
                    "mode_label": mode.get("sublabel") or mode.get("label") or "Gemini",
                    "thinking": thinking,
                    "thinking_label": next(
                        (item.get("label") for item in cached_gemini_modes().get("thinking_levels", []) if item.get("id") == thinking),
                        thinking,
                    ),
                }
                result.duration = round(time.monotonic() - started, 2)
                if result.text:
                    on_event({"type": "assistant_text", "text": result.text})
                else:
                    result.error = "Gemini 没有返回文本。"
    except Exception as exc:
        if stop_event and stop_event.is_set():
            result.error = "已停止。"
        else:
            result.error = f"Gemini 网页调用失败：{exc}"
        result.stderr = str(exc)
        result.duration = round(time.monotonic() - started, 2)
    finally:
        try:
            if context:
                context.close()
        except Exception:
            pass
    return result
