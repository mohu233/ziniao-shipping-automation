"""Reuse browser sessions and fill the official password forms when needed."""

from pathlib import Path
import re
from urllib.parse import urlsplit

from playwright.sync_api import Error as BrowserError, TimeoutError as BrowserTimeout
import yaml


LOGIN_CONFIG = Path(__file__).with_name("config.yaml")
SITE_LABELS = {"lingxing": "领星", "kjtong": "跨境通"}


def load_login_config(path=None, *, site=None):
    if path is None and not LOGIN_CONFIG.exists():
        return {}
    path = Path(path or LOGIN_CONFIG)
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
    except (UnicodeError, yaml.YAMLError):
        raise ValueError(f"网页登录配置格式无效：{path}。请检查 YAML 缩进和引号。") from None
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"{path.name} 须按平台分组填写账号和密码。")
    credentials = {}
    for key in (SITE_LABELS if site is None else (site,)):
        label = SITE_LABELS[key]
        entry = raw.get(key, {})
        if not isinstance(entry, dict):
            raise ValueError(f"{label}登录配置须包含账号和密码字段。")
        username, password = entry.get("username", ""), entry.get("password", "")
        if not isinstance(username, str) or not isinstance(password, str):
            raise ValueError(f"{label}的账号和密码须为带引号的字符串。")
        if bool(username.strip()) != bool(password.strip()):
            raise ValueError(f"{label}的账号和密码须一起填写。")
        if username.strip():
            credentials[key] = (username.strip(), password)
    return credentials


def _is_login_page(url, site):
    parsed = urlsplit(url)
    if parsed.scheme != "https":
        return False
    if site == "lingxing":
        return (
            parsed.netloc.lower() in ("erp.lingxing.com", "erp.lingxing.com:443")
            and parsed.path.rstrip("/") == "/login"
        )
    return (
        parsed.netloc.lower() in ("ctp.kjtong.com", "ctp.kjtong.com:443")
        and parsed.path in ("", "/")
        and parsed.fragment.split("?", 1)[0].rstrip("/") in ("", "/login", "/SKUManage")
    )


def _is_business_page(current_url, target_url):
    current, target = urlsplit(current_url), urlsplit(target_url)
    if current.scheme != "https" or current.netloc.lower() not in (target.netloc, f"{target.netloc}:443"):
        return False
    if (current.path, current.fragment.split("?", 1)[0]) == (target.path, target.fragment):
        return True
    return target.hostname == "erp.lingxing.com" and current.path.rstrip("/") == "/erp/home"


def _kjtong_fields(page):
    username = page.get_by_placeholder("请输入用户名/手机号", exact=True).filter(visible=True)
    password = page.locator('input[type="password"][placeholder="请输入密码"]').filter(visible=True)
    return username, password


def _put_credentials(page, site, credentials):
    if not _is_login_page(page.url, site):
        return False
    if site == "lingxing":
        username = page.locator('input[name="account"]').filter(visible=True)
        if not username.count():
            account_tab = page.get_by_text(re.compile(r"^(账号登录|Account Login)$", re.I)).filter(visible=True)
            if account_tab.count() == 1:
                account_tab.click(timeout=3000)
        password = page.locator('input[name="pwd"][type="password"]').filter(visible=True)
        challenge = page.get_by_placeholder("输入验证码", exact=True).filter(visible=True)
    else:
        username, password = _kjtong_fields(page)
        challenge = page.get_by_placeholder("请输入验证码", exact=True).filter(visible=True)
    if username.count() != 1 or password.count() != 1 or not _is_login_page(page.url, site):
        return False
    try:
        username.fill(credentials[0], timeout=4000)
        if not _is_login_page(page.url, site):
            return False
        password.fill(credentials[1], timeout=4000)
    except BrowserError:
        # Playwright fill errors can include the attempted value in the call log.
        print(f"{SITE_LABELS[site]}登录框已变化，请在页面完成登录。")
        return False

    if challenge.count():
        if site == "kjtong":
            challenge.focus()
        print(f"已填写{SITE_LABELS[site]}账号和密码。请在网页完成验证码并登录。")
        return False
    if site == "lingxing":
        agreement = page.locator('input[name="agreeTerm"][type="checkbox"]').filter(visible=True)
        if agreement.count() == 1 and not agreement.is_checked():
            print("已填写领星账号和密码。请在网页阅读协议并完成登录。")
            return False
    submit = page.get_by_role("button", name=re.compile(r"^(登\s*录|Log\s*in)$", re.I)).filter(visible=True)
    if submit.count() != 1 or not submit.is_enabled() or not _is_login_page(page.url, site):
        print(f"已填写{SITE_LABELS[site]}账号和密码。请查看登录页面并完成登录。")
        return False
    submit.click(timeout=4000)
    return True


def _login_kjtong(page, url, ready, credentials, config_path):
    username, password = _kjtong_fields(page)
    ready.or_(password).filter(visible=True).first.wait_for(timeout=30000)
    if _is_business_page(page.url, url) and ready.is_visible():
        return
    if not _is_login_page(page.url, "kjtong"):
        raise ValueError("当前页面不是跨境通登录页，请检查浏览器网址。")
    username.wait_for(timeout=15000)
    password.wait_for(timeout=15000)
    credentials = credentials or load_login_config(config_path, site="kjtong").get("kjtong")
    if credentials:
        _put_credentials(page, "kjtong", credentials)
    else:
        print(f"{Path(config_path or LOGIN_CONFIG).name} 的 kjtong 账号和密码为空，本次请在网页手动登录。")
    password.wait_for(state="hidden", timeout=0)
    if not _is_business_page(page.url, url):
        page.goto(url)
    ready.wait_for(timeout=30000)


def _open_lingxing_after_login(page, url):
    if _is_login_page(page.url, "lingxing"):
        page.wait_for_url(lambda current: _is_business_page(current, url), timeout=20000)
    if page.url == url:
        return
    try:
        page.goto(url, wait_until="domcontentloaded")
    except BrowserError as error:
        if "interrupted by another navigation" not in str(error).casefold():
            raise
        page.wait_for_url(lambda current: _is_business_page(current, url), timeout=20000)
        if page.url != url:
            page.goto(url, wait_until="domcontentloaded")


def require_login(page, url, ready, site, credentials=None, *, config_path=None):
    page.goto(url)
    if site == "kjtong":
        _login_kjtong(page, url, ready, credentials, config_path)
        return
    try:
        ready.wait_for(timeout=6000)
        return
    except BrowserTimeout:
        pass

    credentials = credentials or load_login_config(config_path, site=site).get(site)
    if credentials:
        try:
            if _put_credentials(page, site, credentials):
                _open_lingxing_after_login(page, url)
                ready.wait_for(timeout=6000)
                return
        except BrowserError:
            print(f"{SITE_LABELS[site]}自动登录尚未完成，请查看网页提示。")

    input(f"请在流程浏览器完成{SITE_LABELS[site]}登录，确认成功后在终端按 Enter：")
    _open_lingxing_after_login(page, url)
    ready.wait_for(timeout=20000)
