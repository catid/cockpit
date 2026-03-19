from __future__ import annotations

import json
import os
import platform
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import pexpect

from cockpit.homes import account_auth_path, account_home, ensure_account_home
from cockpit.models import AppPaths, GoogleAccountConfig

DEVICE_URL = "https://auth.openai.com/codex/device"
GOOGLE_EMAIL_SELECTORS = [
    "input[type='email']:visible",
    "input[name='identifier']:visible",
    "input[autocomplete='username']:visible",
]
GOOGLE_PASSWORD_SELECTORS = [
    "input[type='password']:visible",
    "input[name='Passwd']:visible",
    "input[autocomplete='current-password']:visible",
]
GOOGLE_EMAIL_NEXT_SELECTORS = ["#identifierNext", "button:has-text('Next')"]
GOOGLE_PASSWORD_NEXT_SELECTORS = ["#passwordNext", "button:has-text('Next')"]
GOOGLE_CODE_SELECTORS = [
    "input[name*=code]",
    "input[name^='character_']",
    "input[autocomplete='one-time-code']",
    "input[aria-label*='Code character']",
    "input[inputmode='numeric']",
]
GOOGLE_ERROR_SNIPPETS = (
    "Couldn’t find your Google Account",
    "Couldn't find your Google Account",
    "Enter a valid email or phone number",
    "Enter an email or phone number",
    "Wrong password",
    "This browser or app may not be secure",
    "Couldn’t sign you in",
    "Couldn't sign you in",
    "2-Step Verification",
    "Verify it’s you",
    "Verify it's you",
)
GOOGLE_MANUAL_CHALLENGE_SNIPPETS = {
    "2-Step Verification",
    "Verify it’s you",
    "Verify it's you",
}


class RetryableLoginError(RuntimeError):
    pass


class NoAuthLoginError(RuntimeError):
    pass


class CodexDeviceAuthRateLimit(RuntimeError):
    pass


@dataclass(slots=True)
class LoginResult:
    account_key: str
    email: str
    logged_in: bool


def browser_runtime_available() -> bool:
    try:
        from playwright.sync_api import sync_playwright
    except ModuleNotFoundError:
        return False
    try:
        with sync_playwright() as playwright:
            _resolve_browser_binary(playwright)
        return True
    except Exception:
        return False


def _with_node_warnings_suppressed(env: dict[str, str]) -> dict[str, str]:
    updated = dict(env)
    updated.setdefault("NODE_NO_WARNINGS", "1")
    existing_node_options = updated.get("NODE_OPTIONS", "").strip()
    extra = "--no-deprecation --no-warnings"
    updated["NODE_OPTIONS"] = f"{existing_node_options} {extra}".strip()
    return updated


def _codex_executable() -> str:
    override = os.environ.get("COCKPIT_CODEX_BINARY", "").strip()
    if override:
        return override
    wrapper = shutil.which("codex")
    if not wrapper:
        return "codex"
    resolved = Path(wrapper).resolve()
    if resolved.name != "codex.js":
        return wrapper
    package_root = resolved.parent.parent
    binary_name = "codex.exe" if sys.platform == "win32" else "codex"
    target = _codex_target_triple()
    if target:
        candidates = [
            package_root / "node_modules" / "@openai" / _codex_platform_package(target) / "vendor" / target / "codex" / binary_name,
            package_root / "vendor" / target / "codex" / binary_name,
        ]
        for candidate in candidates:
            if candidate.exists():
                return str(candidate)
    return wrapper


def _codex_target_triple() -> str | None:
    system = platform.system().lower()
    machine = platform.machine().lower()
    if system in {"linux", "android"}:
        if machine in {"x86_64", "amd64"}:
            return "x86_64-unknown-linux-musl"
        if machine in {"aarch64", "arm64"}:
            return "aarch64-unknown-linux-musl"
    if system == "darwin":
        if machine in {"x86_64", "amd64"}:
            return "x86_64-apple-darwin"
        if machine in {"aarch64", "arm64"}:
            return "aarch64-apple-darwin"
    if system == "windows":
        if machine in {"x86_64", "amd64"}:
            return "x86_64-pc-windows-msvc"
        if machine in {"aarch64", "arm64"}:
            return "aarch64-pc-windows-msvc"
    return None


def _codex_platform_package(target_triple: str) -> str:
    packages = {
        "x86_64-unknown-linux-musl": "codex-linux-x64",
        "aarch64-unknown-linux-musl": "codex-linux-arm64",
        "x86_64-apple-darwin": "codex-darwin-x64",
        "aarch64-apple-darwin": "codex-darwin-arm64",
        "x86_64-pc-windows-msvc": "codex-win32-x64",
        "aarch64-pc-windows-msvc": "codex-win32-arm64",
    }
    return packages[target_triple]


def _codex_cli_args(*args: str) -> list[str]:
    return [_codex_executable(), "-c", 'auth_mode="file_storage"', *args]


def install_browser_runtime() -> None:
    subprocess.run([sys.executable, "-m", "playwright", "install", "chromium"], check=True)


def codex_logged_in_for_home(home: Path) -> bool:
    env = _with_node_warnings_suppressed(os.environ.copy())
    env["HOME"] = str(home)
    env["CODEX_HOME"] = str(home / ".codex")
    result = subprocess.run(
        _codex_cli_args("login", "status"),
        check=False,
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
    )
    if result.returncode != 0:
        return False
    combined = f"{result.stdout}\n{result.stderr}".strip().lower()
    return "logged in" in combined


def login_codex_account(
    paths: AppPaths,
    account: GoogleAccountConfig,
    *,
    headed: bool = False,
    timeout_seconds: int = 180,
) -> LoginResult:
    ensure_account_home(paths, account.key)
    home = account_home(paths, account.key)
    if account_auth_path(paths, account.key).exists() and codex_logged_in_for_home(home):
        return LoginResult(account_key=account.key, email=account.email, logged_in=True)
    try:
        from playwright.sync_api import sync_playwright
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            "Playwright is not installed. Install project dependencies and run `python -m playwright install chromium`."
        ) from exc

    env = _with_node_warnings_suppressed(os.environ.copy())
    env["HOME"] = str(home)
    env["CODEX_HOME"] = str(home / ".codex")
    child = None
    try:
        child, url, device_code = _start_codex_device_auth(env)
        with sync_playwright() as playwright:
            with _isolated_chrome(paths, playwright, account.key, headed=headed) as (_browser, _context, page):
                try:
                    _complete_openai_google_sign_in(page, url, device_code, account, headed=headed)
                    _wait_for_codex_auth(child, home, timeout_seconds)
                except Exception as exc:
                    debug_dir = _write_debug_artifacts(paths, page, account.key)
                    raise _wrap_login_error(exc, f"{str(exc).strip() or exc.__class__.__name__} (debug: {debug_dir})") from exc
        return LoginResult(account_key=account.key, email=account.email, logged_in=True)
    except Exception as exc:
        raise _wrap_login_error(exc, str(exc).strip() or exc.__class__.__name__) from exc
    finally:
        if child is not None and child.isalive():
            child.terminate(force=True)


def login_all_accounts(
    paths: AppPaths,
    accounts: list[GoogleAccountConfig],
    *,
    headed: bool = False,
    timeout_seconds: int = 180,
) -> list[LoginResult]:
    results: list[LoginResult] = []
    failures: list[str] = []
    for account in accounts:
        try:
            results.append(login_codex_account(paths, account, headed=headed, timeout_seconds=timeout_seconds))
        except Exception as exc:
            failures.append(f"{account.email or account.key}: {exc}")
    if failures:
        raise RuntimeError("account login completed with failures:\n- " + "\n- ".join(failures))
    return results


def _start_codex_device_auth(env: dict[str, str], *, max_attempts: int = 3) -> tuple[pexpect.spawn, str, str]:
    last_error: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        child = pexpect.spawn(
            _codex_executable(),
            ["-c", 'auth_mode="file_storage"', "login", "--device-auth"],
            env=env,
            encoding="utf-8",
            timeout=30,
        )
        output = _collect_child_output(child, seconds=5)
        try:
            url, device_code = _extract_device_flow(output)
            return child, url, device_code
        except CodexDeviceAuthRateLimit as exc:
            last_error = exc
            if child.isalive():
                child.terminate(force=True)
            if attempt >= max_attempts:
                break
            time.sleep(min(30, attempt * 10))
        except Exception as exc:
            if child.isalive():
                child.terminate(force=True)
            raise RetryableLoginError(str(exc).strip() or exc.__class__.__name__) from exc
    detail = str(last_error).strip() if last_error is not None else "rate limited"
    raise RetryableLoginError(f"codex device-auth hit OpenAI rate limits after {max_attempts} attempts: {detail}")


def _extract_device_flow(output: str) -> tuple[str, str]:
    ansi_re = re.compile(r"\x1b\[[0-9;]*m")
    clean = ansi_re.sub("", output)
    if "429 Too Many Requests" in clean or "rate limit" in clean.lower():
        raise CodexDeviceAuthRateLimit(_truncate_output(clean))
    url_match = re.search(r"https://auth\.openai\.com/codex/device", clean)
    code_match = re.search(r"\b([A-Z0-9]{4}-[A-Z0-9]{5})\b", clean)
    if not url_match or not code_match:
        raise RuntimeError(f"unable to parse device login flow from codex output: {clean!r}")
    return DEVICE_URL, code_match.group(1)


def _collect_child_output(child: pexpect.spawn, seconds: int) -> str:
    deadline = time.time() + max(1, seconds)
    chunks: list[str] = []
    while time.time() < deadline:
        try:
            chunk = child.read_nonblocking(size=4096, timeout=1)
        except Exception:
            continue
        if chunk:
            chunks.append(chunk)
    return "".join(chunks)


def _wait_for_codex_auth(child: pexpect.spawn, home: Path, timeout_seconds: int) -> None:
    deadline = time.time() + timeout_seconds
    output_tail: deque[str] = deque(maxlen=12)
    while time.time() < deadline:
        _drain_child_output(child, output_tail=output_tail)
        if codex_logged_in_for_home(home):
            child.terminate(force=True)
            return
        if not child.isalive():
            _drain_child_output(child, output_tail=output_tail)
            if codex_logged_in_for_home(home):
                return
            raise RetryableLoginError(_codex_auth_wait_error("codex login exited before authentication completed", output_tail))
        time.sleep(1)
    child.terminate(force=True)
    _drain_child_output(child, output_tail=output_tail)
    raise RetryableLoginError(_codex_auth_wait_error("timed out waiting for codex login to finish", output_tail))


def _drain_child_output(child: pexpect.spawn, *, output_tail: deque[str] | None = None) -> None:
    while True:
        try:
            chunk = child.read_nonblocking(size=4096, timeout=0)
        except (pexpect.TIMEOUT, pexpect.EOF):
            return
        except Exception:
            return
        if not chunk:
            return
        if output_tail is None:
            continue
        ansi_re = re.compile(r"\x1b\[[0-9;]*m")
        cleaned = ansi_re.sub("", chunk)
        for raw_line in cleaned.splitlines():
            line = _truncate_output(raw_line.strip(), limit=240)
            if line:
                output_tail.append(line)


def _codex_auth_wait_error(message: str, output_tail: deque[str]) -> str:
    if not output_tail:
        return message
    return f"{message}; codex output tail: {' | '.join(output_tail)}"


def _complete_openai_google_sign_in(
    page: object,
    url: str,
    device_code: str,
    account: GoogleAccountConfig,
    *,
    headed: bool,
) -> None:
    page.goto(url, wait_until="domcontentloaded")
    _normalize_openai_login_entry(page)
    flow_page = page
    if _has_visible(page, ["button:has-text('Continue with Google')", "text=Continue with Google"], timeout_ms=5000):
        flow_page = _click_google_and_capture_page(page)
    _advance_auth_flow(flow_page, account, device_code, headed=headed)


def _advance_auth_flow(page: object, account: GoogleAccountConfig, device_code: str, *, headed: bool) -> None:
    deadline = time.time() + 120
    while time.time() < deadline:
        try:
            page.wait_for_load_state("domcontentloaded", timeout=1000)
        except Exception:
            pass
        url = getattr(page, "url", "")
        body = _body_text(page)
        _raise_if_google_error(page, account.email, headed=headed)
        if _auth_flow_completed(page, body=body, url=url):
            return
        if _has_visible(page, ["button:has-text('Continue with Google')", "text=Continue with Google"], timeout_ms=500):
            page = _click_google_and_capture_page(page)
            continue
        if "Choose an account" in body:
            if _click_matching_account(page, account.email):
                continue
            _click_optional(page, ["text=Use another account", "button:has-text('Use another account')"])
        if _visible_now(page, GOOGLE_EMAIL_SELECTORS):
            _advance_google_form_step(page, step_name="email", field_selectors=GOOGLE_EMAIL_SELECTORS, value=account.email, next_selectors=GOOGLE_EMAIL_NEXT_SELECTORS, submitted_value=account.email)
            continue
        if _visible_now(page, GOOGLE_PASSWORD_SELECTORS):
            _advance_google_form_step(page, step_name="password", field_selectors=GOOGLE_PASSWORD_SELECTORS, value=account.password, next_selectors=GOOGLE_PASSWORD_NEXT_SELECTORS, hide_value=True)
            continue
        if _visible_now(page, GOOGLE_CODE_SELECTORS) or _body_mentions_device_code(body):
            if _enter_device_code(page, device_code):
                _click_enabled_continue(page)
            continue
        if _body_mentions_workspace(body):
            _complete_workspace_consent(page)
            continue
        time.sleep(0.5)
    raise RuntimeError(f"timed out waiting for Google/OpenAI auth flow to settle at {getattr(page, 'url', '<unknown>')}")


def _auth_flow_completed(page: object, *, body: str, url: str) -> bool:
    if "/deviceauth/callback" not in url:
        return False
    title = _page_title(page)
    if "Signed in to Codex" in title:
        return True
    if "You may now close this page" in body or "Signed in to Codex" in body:
        return True
    if _body_mentions_device_code(body) or _body_mentions_workspace(body):
        return False
    return False


def _click_matching_account(page: object, email: str) -> bool:
    selectors = [f"text={email}", f"[role='button']:has-text('{email}')", f"div:has-text('{email}')"]
    for selector in selectors:
        locator = page.locator(selector).first
        try:
            locator.wait_for(state="visible", timeout=1000)
            locator.click()
            return True
        except Exception:
            continue
    return False


def _body_mentions_device_code(body: str) -> bool:
    return "Use your device code to grant access to Codex CLI" in body or "Enter the 9-character code displayed in your terminal" in body


def _body_mentions_workspace(body: str) -> bool:
    return "Select a workspace" in body or "Sign in to Codex with ChatGPT" in body


def _advance_google_form_step(
    page: object,
    *,
    step_name: str,
    field_selectors: list[str],
    value: str,
    next_selectors: list[str],
    submitted_value: str | None = None,
    hide_value: bool = False,
) -> None:
    _fill_first(page, field_selectors, value)
    if _submit_google_form_step(page, step_name=step_name, next_selectors=next_selectors, submitted_value=submitted_value, hide_value=hide_value):
        return
    _type_first(page, field_selectors, value)
    if _submit_google_form_step(page, step_name=step_name, next_selectors=next_selectors, submitted_value=submitted_value, hide_value=hide_value):
        return
    error_text = _google_inline_error(page)
    raise RuntimeError(_format_google_step_error(step_name, submitted_value, error_text, hide_value=hide_value))


def _submit_google_form_step(
    page: object,
    *,
    step_name: str,
    next_selectors: list[str],
    submitted_value: str | None = None,
    hide_value: bool = False,
) -> bool:
    actions = [
        lambda: _click_first(page, next_selectors),
        lambda: page.keyboard.press("Enter"),
    ]
    for action in actions:
        try:
            action()
        except Exception:
            pass
        if _wait_for_google_step_transition(page, step_name):
            return True
        error_text = _google_inline_error(page)
        if error_text:
            raise RuntimeError(_format_google_step_error(step_name, submitted_value, error_text, hide_value=hide_value))
    return False


def _wait_for_google_step_transition(page: object, step_name: str, timeout_seconds: int = 6) -> bool:
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        body = _body_text(page)
        if step_name == "email":
            if _visible_now(page, GOOGLE_PASSWORD_SELECTORS) or _visible_now(page, GOOGLE_CODE_SELECTORS):
                return True
            if "Choose an account" in body or "Use another account" in body or "Select a workspace" in body or "Sign in to Codex with ChatGPT" in body:
                return True
            if not _visible_now(page, GOOGLE_EMAIL_SELECTORS):
                return True
        elif step_name == "password":
            if _visible_now(page, GOOGLE_CODE_SELECTORS):
                return True
            if "Select a workspace" in body or "Sign in to Codex with ChatGPT" in body or "/deviceauth/callback" in getattr(page, "url", ""):
                return True
            if not _visible_now(page, GOOGLE_PASSWORD_SELECTORS):
                return True
        else:
            return True
        time.sleep(0.25)
    return False


def _google_inline_error(page: object) -> str | None:
    body = " ".join(_body_text(page).split())
    for snippet in GOOGLE_ERROR_SNIPPETS:
        if snippet in body:
            return snippet
    return None


def _raise_if_google_error(page: object, account_email: str, *, headed: bool) -> None:
    error_text = _google_inline_error(page)
    if not error_text:
        return
    if error_text in GOOGLE_MANUAL_CHALLENGE_SNIPPETS and headed and sys.stdin.isatty():
        print(f"Complete Google verification for {account_email} in the opened browser, then press Enter to continue.", flush=True)
        input()
        return
    if error_text in GOOGLE_MANUAL_CHALLENGE_SNIPPETS:
        raise RuntimeError(f"Google requires manual verification and cannot be completed headlessly here: {error_text}")
    if error_text == "This browser or app may not be secure":
        raise RuntimeError("Google rejected the browser session as not secure")
    if _visible_now(page, GOOGLE_PASSWORD_SELECTORS):
        raise NoAuthLoginError(_format_google_step_error("password", None, error_text, hide_value=True))
    if _visible_now(page, GOOGLE_EMAIL_SELECTORS):
        raise NoAuthLoginError(_format_google_step_error("email", account_email, error_text))
    if _visible_now(page, GOOGLE_CODE_SELECTORS):
        raise RetryableLoginError(_format_google_step_error("device-code", None, error_text))
    raise RuntimeError(f"Google rejected the sign-in flow: {error_text}")


def _format_google_step_error(step_name: str, submitted_value: str | None, error_text: str | None, *, hide_value: bool = False) -> str:
    detail = error_text or "Google kept the step open without returning a clearer error"
    if step_name == "email" and submitted_value and not hide_value:
        return f"Google rejected the configured email {submitted_value!r}: {detail}"
    if step_name == "password":
        return f"Google rejected the configured password or requested extra verification: {detail}"
    return f"Google rejected the {step_name} step: {detail}"


def _complete_workspace_consent(page: object) -> None:
    continue_button = page.locator("button:has-text('Continue')").first
    try:
        continue_button.wait_for(state="visible", timeout=10000)
    except Exception as exc:
        raise RuntimeError(f"workspace consent page missing Continue button at {page.url!r}") from exc
    for _ in range(8):
        if continue_button.is_enabled():
            continue_button.click()
            if _workspace_step_advanced(page):
                return
        time.sleep(0.5)
    if not _click_first_workspace_option(page):
        raise RuntimeError(f"unable to choose a workspace on consent page at {page.url!r}")
    for _ in range(20):
        if continue_button.is_enabled():
            continue_button.click()
            if _workspace_step_advanced(page):
                return
        time.sleep(0.5)
    raise RuntimeError(f"workspace Continue button stayed disabled at {page.url!r}")


def _click_first_workspace_option(page: object) -> bool:
    radio_inputs = page.locator("input[type='radio']:visible")
    for index in range(radio_inputs.count()):
        element = radio_inputs.nth(index)
        try:
            element.click(force=True)
        except Exception:
            continue
        if _continue_enabled(page) or _checked_workspace_selected(page):
            return True
    candidates = [
        page.locator("label:visible"),
        page.locator("[role='radio']:visible"),
        page.locator("[role='button']:visible"),
        page.locator("button:visible"),
    ]
    for locator in candidates:
        count = locator.count()
        for index in range(count):
            element = locator.nth(index)
            try:
                label = " ".join(element.inner_text().split())
            except Exception:
                continue
            if not label or label in {"Continue", "Cancel"}:
                continue
            try:
                element.click(force=True)
            except Exception:
                continue
            if _continue_enabled(page) or _checked_workspace_selected(page):
                return True
    return False


def _checked_workspace_selected(page: object) -> bool:
    selectors = [
        "input[type='radio']:checked",
        "[role='radio'][aria-checked='true']",
    ]
    for selector in selectors:
        try:
            if page.locator(selector).count() > 0:
                return True
        except Exception:
            continue
    return False


def _workspace_step_advanced(page: object) -> bool:
    deadline = time.time() + 6
    while time.time() < deadline:
        url = getattr(page, "url", "")
        if "/deviceauth/callback" in url:
            return True
        body = _body_text(page)
        if "Select a workspace" not in body and "Sign in to Codex with ChatGPT" not in body:
            return True
        time.sleep(0.25)
    return False


def _enter_device_code(page: object, device_code: str) -> bool:
    visible_inputs = page.locator("input:visible")
    input_count = visible_inputs.count()
    if input_count == 0:
        deadline = time.time() + 6
        while time.time() < deadline:
            try:
                page.wait_for_load_state("domcontentloaded", timeout=1000)
            except Exception:
                pass
            body = _body_text(page)
            if _auth_flow_completed(page, body=body, url=getattr(page, "url", "")):
                return False
            input_count = visible_inputs.count()
            if input_count > 0:
                break
            if not _body_mentions_device_code(body):
                return False
            time.sleep(0.25)
        if input_count == 0:
            raise RuntimeError(f"device code page has no visible inputs at {page.url!r}")
    normalized = device_code.replace("-", "")
    if input_count == 1:
        input_field = visible_inputs.first
        input_field.fill(device_code)
        if _continue_enabled(page):
            return True
        input_field.fill(normalized)
        return True
    max_lengths = [visible_inputs.nth(index).get_attribute("maxlength") for index in range(input_count)]
    if all(length in {None, "1", "2"} for length in max_lengths):
        try:
            visible_inputs.first.click()
            page.keyboard.type(normalized, delay=60)
            if _continue_enabled(page):
                return True
        except Exception:
            pass
        for index, char in enumerate(normalized[:input_count]):
            visible_inputs.nth(index).fill(char)
        if _continue_enabled(page):
            return True
        for index, char in enumerate(normalized[:input_count]):
            visible_inputs.nth(index).click()
            page.keyboard.press("Control+A")
            page.keyboard.type(char, delay=20)
        return True
    visible_inputs.first.fill(device_code)
    if _continue_enabled(page):
        return True
    visible_inputs.first.fill(normalized)
    return True


def _click_enabled_continue(page: object) -> None:
    continue_button = page.locator("button:has-text('Continue'), button:has-text('Submit'), button:has-text('Authorize')").first
    for _ in range(40):
        if continue_button.is_visible() and continue_button.is_enabled():
            continue_button.click()
            return
        time.sleep(0.25)
    raise RuntimeError(f"device code Continue button never enabled; title={page.title()!r}; url={page.url!r}; body={_body_text(page)[:240]!r}")


def _continue_enabled(page: object) -> bool:
    button = page.locator("button:has-text('Continue'), button:has-text('Submit'), button:has-text('Authorize')").first
    try:
        return button.is_visible() and button.is_enabled()
    except Exception:
        return False


def _click_google_and_capture_page(page: object) -> object:
    from playwright.sync_api import TimeoutError

    original_url = page.url
    try:
        with page.expect_popup(timeout=5000) as popup_info:
            _click_first(page, ["button:has-text('Continue with Google')", "text=Continue with Google"])
        return popup_info.value
    except TimeoutError:
        deadline = time.time() + 15
        while time.time() < deadline:
            current_url = page.url
            if "accounts.google.com" in current_url or current_url != original_url:
                break
            if _has_visible(page, GOOGLE_EMAIL_SELECTORS + GOOGLE_PASSWORD_SELECTORS + ["text=Choose an account"], timeout_ms=500):
                break
            try:
                page.wait_for_timeout(250)
            except Exception:
                break
        try:
            page.wait_for_load_state("domcontentloaded", timeout=10000)
        except Exception:
            pass
        return page


def _normalize_openai_login_entry(page: object) -> None:
    _wait_for_live_login_surface(page, timeout_seconds=30)
    body = _body_text(page)
    if "Your session has ended" in body and _has_visible(page, ["text=Log in"], timeout_ms=5000):
        page.locator("text=Log in").first.click()
        _wait_for_live_login_surface(page, timeout_seconds=45)
    if "Oops, an error occurred!" in body and _has_visible(page, ["button:has-text('Try again')"], timeout_ms=5000):
        page.locator("button:has-text('Try again')").first.click()
        _wait_for_live_login_surface(page, timeout_seconds=30)


def _wait_for_live_login_surface(page: object, timeout_seconds: int) -> None:
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        title = _page_title(page)
        body = _body_text(page)
        if _has_visible(page, ["button:has-text('Continue with Google')", "text=Continue with Google"], timeout_ms=1000):
            return
        if _has_visible(page, GOOGLE_EMAIL_SELECTORS, timeout_ms=1000):
            return
        if _has_visible(page, GOOGLE_PASSWORD_SELECTORS, timeout_ms=1000):
            return
        if _has_visible(page, GOOGLE_CODE_SELECTORS, timeout_ms=1000):
            return
        if "Sign in to Codex with ChatGPT" in body or "Select a workspace" in body:
            return
        if "Use your device code to grant access to Codex CLI" in body:
            return
        if "Oops, an error occurred!" in body:
            raise RuntimeError(f"OpenAI auth returned an error page: {body[:240]}")
        if title != "Just a moment..." and "Just a moment..." not in body:
            time.sleep(1)
            continue
        time.sleep(2)
    raise RuntimeError(f"timed out waiting for auth challenge to clear at {getattr(page, 'url', '<unknown>')}")


class _ProcessOutputTail:
    def __init__(self, stream: object, *, log_path: Path | None = None) -> None:
        self._stream = stream
        self._log_path = log_path
        self._lines: deque[str] = deque(maxlen=40)
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        if self._log_path is not None:
            self._log_path.parent.mkdir(parents=True, exist_ok=True)
            self._log_path.write_text("", encoding="utf-8")
        if stream is not None:
            self._thread = threading.Thread(target=self._drain_stream, daemon=True)
            self._thread.start()

    def _drain_stream(self) -> None:
        try:
            while True:
                raw_line = self._stream.readline()
                if not raw_line:
                    break
                line = _truncate_output(str(raw_line).strip(), limit=400)
                if not line:
                    continue
                with self._lock:
                    self._lines.append(line)
                    if self._log_path is not None:
                        with self._log_path.open("a", encoding="utf-8") as handle:
                            handle.write(f"{line}\n")
        except Exception as exc:
            with self._lock:
                self._lines.append(f"<browser output reader error: {exc}>")

    def summary(self) -> str:
        with self._lock:
            parts = list(self._lines)[-8:]
        return " | ".join(parts)

    def join(self, timeout_seconds: float = 1.0) -> None:
        if self._thread is not None:
            self._thread.join(timeout=max(0.0, timeout_seconds))


@contextmanager
def _isolated_chrome(paths: AppPaths, playwright: object, account_key: str, *, headed: bool):
    chrome_binary = _resolve_browser_binary(playwright)
    profile_dir = paths.browser_profiles_dir / account_key
    profile_dir.mkdir(parents=True, exist_ok=True)
    _cleanup_stale_chrome_profile(profile_dir)
    port = _reserve_port()
    command = _build_chrome_command(chrome_binary, profile_dir, port, headed=headed)
    process = None
    output_tail = None
    browser = None
    try:
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            start_new_session=True,
        )
        output_tail = _ProcessOutputTail(process.stdout, log_path=paths.debug_dir / f"{int(time.time())}-{account_key}-browser.log")
        endpoint = _wait_for_cdp_endpoint(port, timeout_seconds=30, process=process, output_tail=output_tail)
        browser = playwright.chromium.connect_over_cdp(endpoint)
        context = browser.contexts[0]
        page = context.new_page()
        yield browser, context, page
    finally:
        try:
            if browser is not None:
                browser.close()
        except Exception:
            pass
        _stop_browser_process(process, output_tail)


def _resolve_browser_binary(playwright: object) -> str:
    bundled = getattr(getattr(playwright, "chromium", None), "executable_path", "")
    if callable(bundled):
        bundled = bundled()
    bundled_path = str(bundled or "").strip()
    if bundled_path and Path(bundled_path).exists():
        return bundled_path
    system_chrome = shutil.which("google-chrome") or shutil.which("google-chrome-stable")
    if system_chrome:
        return system_chrome
    raise RuntimeError("no browser binary is available; run `python -m playwright install chromium` first")


def _build_chrome_command(chrome_binary: str, profile_dir: Path, port: int, *, headed: bool) -> list[str]:
    version = _browser_product_version(chrome_binary) or "145.0.0.0"
    user_agent = (
        "Mozilla/5.0 (X11; Linux x86_64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        f"Chrome/{version} Safari/537.36"
    )
    command = [
        chrome_binary,
        f"--user-data-dir={profile_dir}",
        f"--remote-debugging-port={port}",
        f"--user-agent={user_agent}",
        "--no-first-run",
        "--no-default-browser-check",
        "--start-maximized",
        "--disable-background-networking",
        "--disable-blink-features=AutomationControlled",
        "--disable-dev-shm-usage",
        "--disable-sync",
        "--lang=en-US,en",
        "--window-size=1366,768",
        "--no-sandbox",
        "--disable-setuid-sandbox",
    ]
    if not headed:
        command.extend(["--headless=new", "--disable-gpu"])
    command.append("about:blank")
    return command


def _browser_product_version(chrome_binary: str) -> str:
    try:
        output = subprocess.check_output([chrome_binary, "--product-version"], text=True, stderr=subprocess.DEVNULL).strip()
    except Exception:
        output = ""
    if not re.fullmatch(r"\d+\.\d+\.\d+\.\d+", output):
        return ""
    return output


def _cleanup_stale_chrome_profile(profile_dir: Path) -> None:
    token = f"--user-data-dir={profile_dir}"
    try:
        output = subprocess.check_output(["ps", "-eo", "pid=,args="], text=True, stderr=subprocess.DEVNULL)
    except Exception:
        output = ""
    stale_pids: list[int] = []
    for line in output.splitlines():
        if token not in line:
            continue
        pid_text, _, _args = line.strip().partition(" ")
        try:
            pid = int(pid_text)
        except ValueError:
            continue
        if pid != os.getpid():
            stale_pids.append(pid)
    _terminate_pids(stale_pids, signal.SIGTERM, timeout_seconds=3.0)
    _terminate_pids(stale_pids, signal.SIGKILL, timeout_seconds=1.0)
    for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
        try:
            (profile_dir / name).unlink()
        except FileNotFoundError:
            continue
        except Exception:
            continue


def _terminate_pids(pids: list[int], sig: signal.Signals, timeout_seconds: float) -> None:
    pending: list[int] = []
    for pid in pids:
        try:
            os.kill(pid, sig)
            pending.append(pid)
        except ProcessLookupError:
            continue
        except Exception:
            continue
    deadline = time.time() + max(0.1, timeout_seconds)
    while pending and time.time() < deadline:
        remaining: list[int] = []
        for pid in pending:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                continue
            except Exception:
                continue
            remaining.append(pid)
        pending = remaining
        if pending:
            time.sleep(0.2)


def _wait_for_cdp_endpoint(port: int, timeout_seconds: int, *, process: subprocess.Popen[str] | None, output_tail: _ProcessOutputTail | None) -> str:
    deadline = time.time() + timeout_seconds
    url = f"http://127.0.0.1:{port}/json/version"
    last_error = None
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as response:
                payload = json.load(response)
            web_socket_url = payload.get("webSocketDebuggerUrl")
            if web_socket_url:
                return f"http://127.0.0.1:{port}"
        except Exception as exc:
            last_error = exc
            if process is not None and process.poll() is not None:
                detail = f"browser exited before opening DevTools endpoint on port {port} with exit code {process.poll()}"
                summary = output_tail.summary() if output_tail is not None else ""
                if summary:
                    detail = f"{detail}; browser output tail: {summary}"
                raise RuntimeError(detail) from exc
        time.sleep(0.5)
    detail = f"timed out waiting for Chrome DevTools endpoint on port {port}"
    if last_error is not None:
        detail = f"{detail}: {last_error}"
    summary = output_tail.summary() if output_tail is not None else ""
    if summary:
        detail = f"{detail}; browser output tail: {summary}"
    raise RuntimeError(detail)


def _reserve_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _stop_browser_process(process: subprocess.Popen[str] | None, output_tail: _ProcessOutputTail | None) -> None:
    if process is not None:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except Exception:
            pass
        try:
            process.wait(timeout=10)
        except Exception:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except Exception:
                pass
    if output_tail is not None:
        output_tail.join()


def _fill_first(page: object, selectors: list[str], value: str) -> None:
    for selector in selectors:
        locator = page.locator(selector)
        try:
            count = locator.count()
        except Exception:
            count = 0
        candidates = [locator.nth(index) for index in range(count)] or [locator.first]
        for candidate in candidates:
            try:
                candidate.wait_for(state="visible", timeout=7000)
                candidate.fill(value)
                return
            except Exception:
                continue
    raise RuntimeError(f"unable to fill any selector from {selectors}; title={_page_title(page)!r}; url={page.url!r}; body={_body_text(page)[:240]!r}")


def _type_first(page: object, selectors: list[str], value: str) -> None:
    for selector in selectors:
        locator = page.locator(selector)
        try:
            count = locator.count()
        except Exception:
            count = 0
        candidates = [locator.nth(index) for index in range(count)] or [locator.first]
        for candidate in candidates:
            try:
                candidate.wait_for(state="visible", timeout=7000)
                candidate.click()
                page.keyboard.press("Control+A")
                page.keyboard.type(value, delay=20)
                return
            except Exception:
                continue
    raise RuntimeError(f"unable to type into any selector from {selectors}; title={_page_title(page)!r}; url={page.url!r}; body={_body_text(page)[:240]!r}")


def _click_first(page: object, selectors: list[str]) -> None:
    for selector in selectors:
        locator = page.locator(selector)
        try:
            count = locator.count()
        except Exception:
            count = 0
        candidates = [locator.nth(index) for index in range(count)] or [locator.first]
        for candidate in candidates:
            try:
                candidate.wait_for(state="visible", timeout=7000)
                candidate.click()
                return
            except Exception:
                continue
    raise RuntimeError(f"unable to click any selector from {selectors}; title={_page_title(page)!r}; url={page.url!r}; body={_body_text(page)[:240]!r}")


def _click_optional(page: object, selectors: list[str]) -> None:
    for selector in selectors:
        locator = page.locator(selector)
        try:
            count = locator.count()
        except Exception:
            count = 0
        candidates = [locator.nth(index) for index in range(count)] or [locator.first]
        for candidate in candidates:
            try:
                candidate.wait_for(state="visible", timeout=1500)
                candidate.click()
                return
            except Exception:
                continue


def _has_visible(page: object, selectors: list[str], timeout_ms: int) -> bool:
    slice_timeout = max(250, timeout_ms // max(1, len(selectors)))
    for selector in selectors:
        locator = page.locator(selector)
        try:
            count = locator.count()
        except Exception:
            count = 0
        candidates = [locator.nth(index) for index in range(count)] or [locator.first]
        for candidate in candidates:
            try:
                candidate.wait_for(state="visible", timeout=slice_timeout)
                return True
            except Exception:
                continue
    return False


def _visible_now(page: object, selectors: list[str]) -> bool:
    for selector in selectors:
        locator = page.locator(selector)
        try:
            count = locator.count()
        except Exception:
            count = 0
        candidates = [locator.nth(index) for index in range(count)] or [locator.first]
        for candidate in candidates:
            try:
                if candidate.is_visible():
                    return True
            except Exception:
                continue
    return False


def _body_text(page: object) -> str:
    try:
        return page.locator("body").inner_text(timeout=1000)
    except Exception:
        return ""


def _page_title(page: object) -> str:
    try:
        return page.title()
    except Exception:
        return ""


def _truncate_output(text: str, *, limit: int = 240) -> str:
    compact = " ".join(text.split())
    if len(compact) <= limit:
        return compact
    return f"{compact[: limit - 3]}..."


def _write_debug_artifacts(paths: AppPaths, page: object, account_key: str) -> Path:
    debug_dir = paths.debug_dir / account_key
    debug_dir.mkdir(parents=True, exist_ok=True)
    timestamp = int(time.time())
    screenshot_path = debug_dir / f"{timestamp}.png"
    html_path = debug_dir / f"{timestamp}.html"
    meta_path = debug_dir / f"{timestamp}.txt"
    meta_lines: list[str] = []
    try:
        page.screenshot(path=str(screenshot_path), full_page=True)
        meta_lines.append(f"screenshot={screenshot_path.name}")
    except Exception as exc:
        meta_lines.append(f"screenshot_error={exc}")
    try:
        html_path.write_text(page.content(), encoding="utf-8")
        meta_lines.append(f"html={html_path.name}")
    except Exception as exc:
        meta_lines.append(f"html_error={exc}")
    try:
        meta_lines.append(f"url={page.url}")
    except Exception as exc:
        meta_lines.append(f"url_error={exc}")
    try:
        meta_lines.append(f"title={page.title()}")
    except Exception as exc:
        meta_lines.append(f"title_error={exc}")
    meta_path.write_text("\n".join(meta_lines) + "\n", encoding="utf-8")
    return debug_dir


def _enrich_login_error(paths: AppPaths, exc: Exception, page: object | None, account_key: str) -> RuntimeError:
    message = str(exc).strip() or exc.__class__.__name__
    if page is None:
        return _wrap_login_error(exc, message)
    debug_dir = _write_debug_artifacts(paths, page, account_key)
    return _wrap_login_error(exc, f"{message} (debug: {debug_dir})")


def _wrap_login_error(exc: Exception, message: str) -> RuntimeError:
    if isinstance(exc, NoAuthLoginError):
        return NoAuthLoginError(message)
    if isinstance(exc, RetryableLoginError):
        return RetryableLoginError(message)
    return RetryableLoginError(message)
