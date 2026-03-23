# hooks/intercept.py -- Route Sapphire chat through Claude CLI
#
# Pre-chat hook that intercepts every message, builds the full context
# (system prompt + conversation history + user input), and calls the
# claude CLI instead of going through the Anthropic SDK or proxy.
#
# Optimizations over naive approach:
#   - Module-level caching for clean env, binary path, and settings
#   - History built via list comprehension with size cap
#   - Popen with timeout instead of blocking subprocess.run
#   - Single log-and-disable on binary-not-found (no spam)

import json
import logging
import os
import shutil
import subprocess
import sys
import threading
import time

logger = logging.getLogger(__name__)

_IS_WINDOWS = sys.platform == "win32"

# ---------------------------------------------------------------------------
# Module-level caches -- computed once, reused across every message
# Thread-safe via _cache_lock for all reads/writes.
# ---------------------------------------------------------------------------
_cache_lock = threading.Lock()

_cached_env = None
_cached_claude_path = None
_claude_search_failed = False

_settings_cache = None
_settings_timestamp = 0.0
_SETTINGS_TTL = 30                     # seconds


# ---------------------------------------------------------------------------
# Environment
# ---------------------------------------------------------------------------

def _build_clean_env():
    """Build a clean env dict for the CLI subprocess -- strip venv/conda paths.

    Called once and cached at module level.  _get_env() hands out copies so
    callers can't accidentally mutate the canonical version.
    """
    env = os.environ.copy()

    # Strip conda vars
    for key in (
        "CONDA_PREFIX", "CONDA_DEFAULT_ENV", "CONDA_PROMPT_MODIFIER",
        "CONDA_SHLVL", "CONDA_PYTHON_EXE", "CONDA_EXE",
    ):
        env.pop(key, None)

    # Strip venv vars
    env.pop("VIRTUAL_ENV", None)
    env.pop("UV_VIRTUALENV", None)

    # Remove fake API key so CLI uses Max plan OAuth
    env.pop("ANTHROPIC_API_KEY", None)

    # Clean PATH -- remove venv / conda directories
    sep = os.sep
    path_dirs = env.get("PATH", "").split(os.pathsep)
    clean_path = [
        d for d in path_dirs
        if f"{sep}envs{sep}" not in d
        and f"{sep}conda" not in d.lower()
        and f"{sep}.venv{sep}" not in d
        and f"{sep}venv{sep}" not in d
        and f"{sep}virtualenvs{sep}" not in d
    ]
    env["PATH"] = os.pathsep.join(clean_path)
    return env


def _get_env():
    """Return a *copy* of the cached clean env (computed once, thread-safe)."""
    global _cached_env
    with _cache_lock:
        if _cached_env is None:
            _cached_env = _build_clean_env()
        return _cached_env.copy()


# ---------------------------------------------------------------------------
# Binary lookup
# ---------------------------------------------------------------------------

def _find_claude_binary():
    """Locate the claude CLI binary using the clean env PATH.

    Called once and cached.  Returns path string or None.
    """
    env = _get_env()
    path = shutil.which("claude", path=env.get("PATH", ""))
    if path:
        return path

    # Windows fallback -- npm global installs land here
    if _IS_WINDOWS:
        local_bin = os.path.expanduser("~/.local/bin/claude.EXE")
        if os.path.isfile(local_bin):
            return local_bin

    return None


def _get_claude_path():
    """Return cached Claude CLI path (found once, thread-safe).

    If the binary was already looked up and not found, returns None
    immediately without re-scanning.  Logs a single warning on first failure.
    """
    global _cached_claude_path, _claude_search_failed

    with _cache_lock:
        if _claude_search_failed:
            return None

        if _cached_claude_path is None:
            _cached_claude_path = _find_claude_binary()
            if _cached_claude_path is None:
                _claude_search_failed = True
                logger.warning(
                    "[claude-cli] Claude CLI binary not found. "
                    "Install with: npm install -g @anthropic-ai/claude-code  -- "
                    "plugin will stay disabled for this session."
                )

        return _cached_claude_path


# ---------------------------------------------------------------------------
# Settings (TTL cache)
# ---------------------------------------------------------------------------

def _get_settings():
    """Get plugin settings, cached for _SETTINGS_TTL seconds (thread-safe)."""
    global _settings_cache, _settings_timestamp

    now = time.time()
    with _cache_lock:
        if _settings_cache is not None and (now - _settings_timestamp) < _SETTINGS_TTL:
            return _settings_cache

    # Do the I/O outside the lock to avoid blocking other threads
    try:
        from core.plugin_loader import plugin_loader
        new_settings = plugin_loader.get_plugin_settings("claude-cli-provider") or {}
    except Exception:
        new_settings = {}

    with _cache_lock:
        _settings_cache = new_settings
        _settings_timestamp = time.time()
        return _settings_cache


# ---------------------------------------------------------------------------
# System prompt
# ---------------------------------------------------------------------------

def _get_system_prompt(system):
    """Extract the current system prompt from Sapphire's chat system."""
    try:
        chat = system.llm_chat
        prompt, _user_name, dynamic = chat._get_system_prompt()
        if dynamic:
            return f"{prompt}\n\n{dynamic}"
        return prompt
    except Exception as e:
        logger.warning(f"[claude-cli] Could not get system prompt: {e}")
        return ""


# ---------------------------------------------------------------------------
# History
# ---------------------------------------------------------------------------

_MAX_HISTORY_CHARS = 8000

def _get_history(system, max_messages=20, max_chars=_MAX_HISTORY_CHARS):
    """Build recent conversation history as a single string.

    Uses a list comprehension for efficiency and caps total size at
    *max_chars* by dropping oldest messages first.
    """
    try:
        chat = system.llm_chat
        messages = chat.session_manager.get_messages_for_llm(reserved_tokens=500)
        recent = messages[-max_messages:]

        lines = []
        total = 0
        # Walk newest-first so we keep the most recent context when truncating
        for msg in reversed(recent):
            role = msg.get("role", "")
            if role not in ("user", "assistant"):
                continue

            content = msg.get("content", "")
            if isinstance(content, list):
                # Multi-part content (images, files) -- extract text parts
                content = "\n".join(
                    p.get("text", "") for p in content
                    if isinstance(p, dict) and p.get("type") == "text"
                )
            if not content:
                continue

            line = f"[{role}]: {content}"
            line_len = len(line) + 2  # account for join separator
            if total + line_len > max_chars:
                break
            lines.append(line)
            total += line_len

        # Reverse back to chronological order
        lines.reverse()
        return "\n\n".join(lines)

    except Exception as e:
        logger.warning(f"[claude-cli] Could not get history: {e}")
        return ""


# ---------------------------------------------------------------------------
# CLI invocation
# ---------------------------------------------------------------------------

def _call_claude(prompt, system_prompt, settings):
    """Call claude CLI via Popen and return (response_text, error_string).

    Uses Popen instead of subprocess.run so we can enforce a timeout
    without blocking the entire thread, read stdout/stderr efficiently,
    and report actual elapsed time on timeout.
    """
    global _cached_claude_path  # for cache invalidation on FileNotFoundError

    claude_path = _get_claude_path()
    if not claude_path:
        return None, (
            "Claude CLI not found. "
            "Install: npm install -g @anthropic-ai/claude-code"
        )

    model = settings.get("model", "sonnet")
    max_turns = int(settings.get("max_turns", 1))
    timeout = int(settings.get("timeout", 300))

    args = [claude_path, "-p", "--model", model, "--output-format", "json"]

    if system_prompt:
        args.extend(["--system-prompt", system_prompt])

    # max_turns 0 = no tool use; 1 also maps to 0 (simple chat)
    actual_max_turns = 0 if max_turns <= 1 else max_turns
    args.extend(["--max-turns", str(actual_max_turns)])

    env = _get_env()

    logger.info(
        "[claude-cli] Calling: claude -p (stdin) --model %s --max-turns %d (%d chars)",
        model, actual_max_turns, len(prompt),
    )

    start_time = time.monotonic()

    try:
        proc = subprocess.Popen(
            args,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            cwd=os.path.expanduser("~"),
        )

        try:
            stdout, stderr = proc.communicate(input=prompt, timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()  # reap
            elapsed = time.monotonic() - start_time
            return None, f"Claude CLI timed out after {elapsed:.1f}s (limit {timeout}s)"

        elapsed = time.monotonic() - start_time

        if proc.returncode != 0:
            stderr_tail = (stderr or "")[-500:]

            # Claude CLI returns error_max_turns as JSON on stdout even with
            # a non-zero exit code -- extract the useful part.
            if stdout and "error_max_turns" in stdout:
                try:
                    data = json.loads(stdout)
                    return data.get("result", stdout), None
                except (json.JSONDecodeError, TypeError):
                    pass

            logger.warning(
                "[claude-cli] Exit code %d after %.1fs: %s",
                proc.returncode, elapsed, stderr_tail,
            )

            # If there IS stdout despite the error code, treat it as a response
            if stdout and stdout.strip():
                return stdout.strip(), None

            return None, f"CLI error (code {proc.returncode}): {stderr_tail}"

        return (stdout or "").strip(), None

    except FileNotFoundError:
        # Binary vanished between lookup and exec -- invalidate cache but allow retry
        with _cache_lock:
            _cached_claude_path = None
            # Don't set _claude_search_failed -- let next request retry the lookup
        return None, "Claude CLI binary not found at expected path (will retry next message)"

    except Exception as e:
        return None, f"CLI error: {e}"


# ---------------------------------------------------------------------------
# Hook entry point
# ---------------------------------------------------------------------------

def pre_chat(event):
    """Pre-chat hook -- intercept message and route through Claude CLI.

    Signature and behavior are identical to the original:
      - Sets event.response and event.skip_llm = True on success
      - Sets event.response to an error string on failure
      - Returns silently if the plugin is disabled or input is empty
    """
    settings = _get_settings()

    if not settings.get("enabled", True):
        return

    system = event.metadata.get("system")
    if not system:
        logger.warning("[claude-cli] No system in metadata, skipping")
        return

    user_input = event.input
    if not user_input or not user_input.strip():
        return

    # Build system prompt from Sapphire's prompt system
    system_prompt = _get_system_prompt(system)

    # Build conversation context with history
    history = _get_history(system)
    if history:
        full_prompt = f"Previous conversation:\n{history}\n\nUser: {user_input}"
    else:
        full_prompt = user_input

    # Call CLI
    response, error = _call_claude(full_prompt, system_prompt, settings)

    if error:
        logger.error("[claude-cli] %s", error)
        event.response = f"*Claude CLI error: {error}*"
        event.skip_llm = True
        return

    if response:
        event.response = response
        event.skip_llm = True
        logger.info("[claude-cli] Response: %d chars", len(response))
    else:
        # Still skip LLM to prevent fallthrough loop to the proxy/SDK
        event.response = "*Claude CLI returned an empty response. Please try again.*"
        event.skip_llm = True
        logger.warning("[claude-cli] Empty response from CLI")
