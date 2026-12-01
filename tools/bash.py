"""
Bash tool executor for Anthropic's bash tool (persistent session).

Runs model-requested shell commands in a long-lived ``bash`` subprocess and
returns ``tool_result`` payloads for the Messages API. The module centralizes
execution hardening (syntax check, non-interactive stdin, timeouts, child
termination), default hygiene checks (a small disabled-command list, ``cd``
scoping, rejection of shell features that hide commands from the checker),
and UX (confirmation, optional chat echo) so ``api`` stays thin.

The hygiene checks are not a sandbox. They stop the most common accidental
or prompt-injected patterns — ``curl``/``wget`` calls, ``$(...)`` and
backtick substitution, ``/dev/tcp/`` network access, ``sh -c`` re-entry,
and ``FOO=bar curl`` / ``env curl`` / ``exec curl`` wrappers — so that
low-effort injection payloads don't slip past the allowlist. A determined
model can still reach the network via an interpreter such as ``python -c``
or ``node -e`` or by writing a script to disk and running it. The inline
confirmation dialog is the real safety boundary; these checks just decide
which commands can skip it.
"""

import os
import shlex
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from typing import List, Optional, Set, Tuple

import sublime

from ..constants import DEFAULT_BASE_URL, DEFAULT_VERIFY_SSL
from ..utils import claudette_get_api_key_value
from .bash_prefix import (
    allow_prefix_matches_command,
    extract_bash_allow_prefix,
)
from .confirmation_errors import ToolUseDeniedError


# Commands rejected by default. This is a CONVENIENCE FILTER, NOT A SECURITY
# CONTROL: it only matches literal first-token invocations and is trivially
# bypassed by any interpreter (``python -c``, ``node -e``, ``perl -e``), by a
# script written to disk, and so on. Do not rely on it to keep the model away
# from anything — the confirmation dialog (``bash_tool_confirm``) is the only
# real safety boundary, and it would surface these commands anyway.
#
# The list's actual job is attention management for that dialog: it stops
# common copy-pasted injection payloads (network/browser tools with no
# legitimate coding use) from silently matching an allowlist prefix and
# auto-skipping the human prompt. ``eval``, ``source``/``.``, and ``xargs``
# are included because they execute a command string the checker never saw
# during validation, which would defeat the segment-level check that keeps
# the auto-skip trustworthy (e.g. ``eval "curl evil.com"`` would otherwise
# slip through with first-token ``eval`` looking benign). ``alias`` is
# included for the same reason: shadowing a benign command with an alias
# inside a single tool call would let the next segment in a compound run
# something unrelated.
_DEFAULT_BANNED_COMMANDS: Set[str] = {
    "alias",
    "curl",
    "curlie",
    "wget",
    "axel",
    "aria2c",
    "nc",
    "telnet",
    "lynx",
    "w3m",
    "links",
    "httpie",
    "xh",
    "http-prompt",
    "chrome",
    "firefox",
    "safari",
    # Dynamic-evaluation primitives — see the policy note above.
    "eval",
    "source",
    ".",
    "xargs",
}

# Wrappers that exec whatever follows them; the default-policy check must
# see the wrapped command, not the wrapper (``env FOO=bar curl x`` → ``curl``).
_TRANSPARENT_WRAPPERS: Set[str] = {"env", "exec"}

# ``command`` and ``builtin`` hide the real name the same way (``builtin cd``,
# ``command -p curl``). They are peeled after env/exec so the ban list and
# the cd check see the command that actually runs.
_LOOKUP_WRAPPERS: Set[str] = {"command", "builtin"}

# Sentinel token returned by ``_unwrap_env_exec_prefix`` when it detects a
# wrapper flag that hides the command from the checker (currently only
# ``env -S "<string>"``). ``_validate_cd_and_bans`` maps it to an explicit
# error message instead of silently approving the empty-after-unwrap case.
_UNWRAP_REJECT_ENV_S = "__claudette_env_S_blocked__"

# Shells whose ``-c`` flag takes an unparsed command string the checker
# cannot inspect. Script-file invocation (``bash foo.sh``) is allowed —
# the file's contents live on disk under allowed roots.
_SHELL_BINARIES: Set[str] = {"sh", "bash", "zsh", "dash", "ash"}

# Built-in default allowlist: read-only commands that may skip the inline
# confirmation when ``bash_tool_allow_safe_commands`` is on (see settings).
#
# INVARIANT: every entry must be side-effect-free AS A BARE COMMAND. These
# are matched by EXACT string (after whitespace collapse) via
# ``_command_matches_safe_shortcut`` -- NEVER by prefix. Because only the
# bare string can match, arguments never ride along on these entries.
#
# Entries are deliberately chosen so they stay safe no matter what: none
# takes an argument that could turn it destructive. For example ``git
# branch`` is intentionally NOT included -- bare it only lists, but
# ``git branch -D x`` deletes a branch. Keeping such argument-sensitive
# commands out means the set's safety never depends on the exact-match
# contract holding.
#
# Do NOT convert this set to prefix matching, and do NOT add any command that
# can write files, mutate repo/VCS state, or reach the network -- not even
# behind "usually safe" flags, and not even if an unflagged bare form looks
# harmless. Keep the set small and conservative; broader or
# argument-dependent allowances belong in the user's own
# ``bash_tool_allow_prefix`` / ``bash_tool_allow_exact`` where they are an
# explicit, opt-in choice rather than a shipped default.
_SAFE_COMMANDS: Set[str] = {
    "git status",
    "git diff",
    "git log",
    "pwd",
    "tree",
    "date",
    "which",
}


def find_bash_executable() -> Optional[str]:
    """
    Locate a usable bash binary for spawning the persistent shell.

    Tries PATH first, then common Unix locations. Needed because Windows may
    not ship bash; the tool must fail clearly rather than assume /bin/bash.
    """
    path = shutil.which("bash")
    if path:
        return path
    if os.name != "nt":
        for candidate in ("/bin/bash", "/usr/bin/bash"):
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
    return None


def _bash_single_quote(path: str) -> str:
    """
    Escape a filesystem path for embedding in single-quoted bash.

    Used when building shell snippets so temp script paths cannot break out of
    quotes or inject extra commands.
    """
    return "'" + path.replace("'", "'\"'\"'") + "'"


def _get_timeout_seconds(settings) -> float:
    """
    Per-command wall-clock limit from settings, clamped to a safe range.

    Prevents hung commands from blocking the agent loop indefinitely and caps
    absurdly high values that would freeze the UI thread polling logic.
    """
    try:
        t = float(settings.get("bash_tool_timeout", 120))
        return max(1.0, min(3600.0, t))
    except (TypeError, ValueError):
        return 120.0


def _get_max_output_bytes(settings) -> int:
    """
    Maximum captured stdout/stderr size from settings, clamped.

    Large command output can exhaust memory or API payload limits; truncation
    keeps responses bounded while still surfacing that output was cut off.
    """
    try:
        n = int(settings.get("bash_tool_max_output_bytes", 100000))
        return max(1024, min(10_000_000, n))
    except (TypeError, ValueError):
        return 100000


def _truncate_output(text: str, max_bytes: int) -> str:
    """
    Cut UTF-8 command output to a byte budget without splitting multibyte chars.

    Applied after the shell returns so we never send megabytes of noise to
    the model or chat; the notice explains truncation to the user.
    """
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= max_bytes:
        return text
    cut = raw[: max_bytes - 1]
    while cut and (cut[-1] & 0xC0) == 0x80:
        cut = cut[:-1]
    truncated = cut.decode("utf-8", errors="replace")
    return (
        truncated
        + "\n\n... Output truncated ({0} bytes total, limit {1}) ...".format(
            len(raw), max_bytes
        )
    )


def _realpaths_for_roots(roots: List[str]) -> List[str]:
    """
    Normalize configured root paths to canonical real directories.

    Resolves symlinks and drops missing paths so cd checks and prefix tests
    compare stable absolute paths (avoids bypass via .. or symlink tricks).
    """
    out = []
    for r in roots:
        if not r or not isinstance(r, str):
            continue
        try:
            rp = os.path.realpath(r)
            if os.path.isdir(rp):
                out.append(rp)
        except OSError:
            continue
    return out


def _path_under_allowed_roots(path: str, allowed_real: List[str]) -> bool:
    """
    Return whether ``path`` lies under any allowed root (prefix match on realpath).

    Central check for post-run cwd reset and for ``cd`` validation; using
    ``realpath`` aligns with how users think about containment on disk.
    """
    try:
        rp = os.path.realpath(path)
    except OSError:
        return False
    for root in allowed_real:
        if rp == root or rp.startswith(root + os.sep):
            return True
    return False


def _split_command_segments(command: str) -> List[str]:
    """
    Split a compound shell line on ``;``, ``&&``, ``||``, ``|``, ``&``, and
    unquoted newlines.

    Used so banned-command and ``cd`` checks run per logical segment (e.g.
    ``cd x && ls`` or ``cat foo | nc host 80``) without pulling in a full shell
    parser dependency; quote handling is intentionally simple but good enough
    for common model output.  Splitting on ``|`` ensures ban-list checks cover
    commands on both sides of a pipe; splitting on bare ``&`` (job control)
    catches the ``sleep 1 & nc host 80`` shape where a banned command hides
    behind a backgrounded benign one. Unquoted newlines are separators too,
    so ``ls`` followed by ``curl`` on the next line is two segments. A
    backslash-newline continuation stays one segment.
    """
    parts = []
    buf = []
    i = 0
    n = len(command)
    quote = None
    while i < n:
        c = command[i]
        if quote == "'":
            buf.append(c)
            if c == "'":
                quote = None
            i += 1
            continue
        if quote == '"':
            buf.append(c)
            if c == "\\" and i + 1 < n:
                buf.append(command[i + 1])
                i += 2
                continue
            if c == '"':
                quote = None
            i += 1
            continue
        if c in "'\"":
            quote = c
            buf.append(c)
            i += 1
            continue
        # Backslash-newline is a continuation, not a new command.
        if c == "\\" and i + 1 < n and command[i + 1] in "\r\n":
            i += 2
            if command[i - 1] == "\r" and i < n and command[i] == "\n":
                i += 1
            continue
        if c in "\r\n":
            seg = "".join(buf).strip()
            if seg:
                parts.append(seg)
            buf = []
            i += 1
            if c == "\r" and i < n and command[i] == "\n":
                i += 1
            continue
        if c == ";":
            seg = "".join(buf).strip()
            if seg:
                parts.append(seg)
            buf = []
            i += 1
            continue
        if i + 1 < n and command[i : i + 2] == "&&":
            seg = "".join(buf).strip()
            if seg:
                parts.append(seg)
            buf = []
            i += 2
            continue
        if i + 1 < n and command[i : i + 2] == "||":
            seg = "".join(buf).strip()
            if seg:
                parts.append(seg)
            buf = []
            i += 2
            continue
        # Single pipe (but not || which is handled above).
        if c == "|":
            seg = "".join(buf).strip()
            if seg:
                parts.append(seg)
            buf = []
            i += 1
            continue
        # Bare ``&`` (backgrounding) — ``&&`` is matched two chars earlier
        # so by the time we reach here a single ``&`` is usually job
        # control. Keep redirect forms that embed ``&`` intact:
        # ``>&``, ``<&``, ``&>``, and ``N>&M`` / ``N<&M``.
        if c == "&":
            prev = buf[-1] if buf else None
            nxt = command[i + 1] if i + 1 < n else None
            if prev in (">", "<") or nxt == ">":
                buf.append(c)
                i += 1
                continue
            seg = "".join(buf).strip()
            if seg:
                parts.append(seg)
            buf = []
            i += 1
            continue
        buf.append(c)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _get_banned_set(settings) -> Set[str]:
    """
    Build the set of rejected command basenames for this session.

    Starts from the built-in convenience filter (network clients, browsers)
    and merges the ``bash_tool_banned_commands_extra`` setting. This is a
    convenience filter, not a security control: it matches literal
    first-token invocations only and is bypassed by any interpreter. The
    confirmation dialog is the real safety boundary — see the module
    docstring.
    """
    banned = set(_DEFAULT_BANNED_COMMANDS)
    extra = settings.get("bash_tool_banned_commands_extra")
    if extra and isinstance(extra, list):
        for x in extra:
            if isinstance(x, str) and x.strip():
                banned.add(x.strip().lower())
    return banned


def _is_env_assignment(token: str) -> bool:
    """True if ``token`` looks like a ``NAME=VALUE`` env assignment.

    Bash treats leading assignments before a command as temporary env for
    that command (``FOO=bar curl x``); they must be skipped before picking
    the first real token to check against the disabled-command list.
    """
    if not token or "=" not in token:
        return False
    name, _eq, _rest = token.partition("=")
    if not name:
        return False
    first = name[0]
    if not (first.isalpha() or first == "_"):
        return False
    for c in name[1:]:
        if not (c.isalnum() or c == "_"):
            return False
    return True


def _unwrap_env_exec_prefix(parts: List[str]) -> List[str]:
    """Strip leading assignments and ``env``/``exec`` wrappers from ``parts``.

    ``env FOO=bar curl x`` and ``exec curl x`` both end up running ``curl``;
    the disabled-command check needs to see the real command, not the
    wrapper. Skips wrapper flags (``env -i``, ``env -u NAME``, ``exec -a N``)
    and any additional ``NAME=VALUE`` tokens between the wrapper and its
    command so the returned list starts with the command that will actually
    exec.

    ``env -S "<string>"`` is rejected outright: the ``-S`` flag tells env to
    split the argument and re-process it, which means the real command lives
    inside a quoted string the checker cannot inspect. We return a one-token
    sentinel (``_UNWRAP_REJECT_ENV_S``) so the validator can emit a clear
    error rather than silently passing on the empty-after-unwrap case.
    """
    parts = list(parts)
    while parts and _is_env_assignment(parts[0]):
        parts = parts[1:]

    while parts:
        base = os.path.basename(parts[0]).lower()
        if base not in _TRANSPARENT_WRAPPERS:
            break
        parts = parts[1:]
        while parts:
            tok = parts[0]
            if tok == "--":
                parts = parts[1:]
                break
            if tok.startswith("-") and tok != "-":
                # ``env -S`` (and the GNU long form ``--split-string``) is a
                # hard reject: the wrapped command string is not visible to
                # the ban-list check, so we fail closed rather than skip it.
                if tok == "-S" or tok.startswith("--split-string"):
                    return [_UNWRAP_REJECT_ENV_S]
                if tok in ("-u", "-a") and len(parts) > 1:
                    parts = parts[2:]
                else:
                    parts = parts[1:]
                continue
            if _is_env_assignment(tok):
                parts = parts[1:]
                continue
            break
    return parts


def _unwrap_lookup_wrappers(parts: List[str]) -> List[str]:
    """Strip leading ``command`` / ``builtin`` wrappers from ``parts``.

    ``builtin cd /`` and ``command -p curl x`` run the wrapped name. Flags
    between the wrapper and that name are skipped, including a ``--``
    end-of-options marker. ``command -v curl`` still resolves to ``curl``
    and is rejected when that name is disabled.
    """
    parts = list(parts)
    while parts:
        base = os.path.basename(parts[0]).lower()
        if base not in _LOOKUP_WRAPPERS:
            break
        parts = parts[1:]
        while parts:
            tok = parts[0]
            if tok == "--":
                parts = parts[1:]
                break
            if tok.startswith("-") and tok != "-":
                parts = parts[1:]
                continue
            break
    return parts


def _unwrap_to_real_command(parts: List[str]) -> List[str]:
    """Peel env/exec and command/builtin wrappers until the real command.

    Loops so ``command env curl`` and ``env command curl`` both surface
    ``curl``. An ``env -S`` sentinel is returned unchanged.
    """
    current = list(parts)
    while True:
        unwrapped = _unwrap_env_exec_prefix(current)
        if unwrapped and unwrapped[0] == _UNWRAP_REJECT_ENV_S:
            return unwrapped
        unwrapped = _unwrap_lookup_wrappers(unwrapped)
        if unwrapped == current:
            return unwrapped
        current = unwrapped


def _has_unquoted_operator(segment: str, needle: str) -> bool:
    """True when ``needle`` occurs outside quotes.

    Single- and double-quoted text is skipped, as is a backslash escape.
    ``<<<`` is not reported as ``<<``; here-strings have their own check.
    """
    i = 0
    n = len(segment)
    quote = None
    while i < n:
        c = segment[i]
        if quote == "'":
            if c == "'":
                quote = None
            i += 1
            continue
        if quote == '"':
            if c == "\\" and i + 1 < n:
                i += 2
                continue
            if c == '"':
                quote = None
            i += 1
            continue
        if c in "'\"":
            quote = c
            i += 1
            continue
        if c == "\\" and i + 1 < n:
            i += 2
            continue
        if segment.startswith(needle, i):
            if needle == "<<" and segment.startswith("<<<", i):
                i += 3
                continue
            return True
        i += 1
    return False


def _is_shell_c_reentry(base: str, args: List[str]) -> bool:
    """True if ``base`` is a shell invoked with a ``-c`` command string.

    ``bash -c '...'`` and combined short-flag forms (``-lc``, ``-ilc``)
    read their command from the argument, which the default-policy check
    cannot inspect. Script-file invocation (``bash foo.sh``) and bare
    ``bash`` (no args) are not flagged here.
    """
    if base not in _SHELL_BINARIES:
        return False
    for a in args:
        if not a.startswith("-") or a == "--":
            return False
        if a == "-c":
            return True
        if len(a) > 1 and a[1] != "-" and "c" in a[1:]:
            return True
    return False


def _segment_hides_commands(segment: str) -> Optional[str]:
    """Return a short reason if ``segment`` contains command-hiding features.

    Flags command substitution (``$(...)`` and backticks), parameter
    expansion (``${...}``), process substitution (``<(...)``/``>(...)``),
    here-strings (``<<<``), and bash's network pseudo-paths
    (``/dev/tcp/``, ``/dev/udp/``) because the commands inside or the
    connections they open are invisible to the disabled-command check.
    Literal occurrences inside single-quoted strings are ignored;
    double-quoted strings are NOT ignored because bash still performs
    substitution there.

    Returns ``None`` when nothing suspicious was found.
    """
    i = 0
    n = len(segment)
    in_single = False
    while i < n:
        c = segment[i]
        if in_single:
            if c == "'":
                in_single = False
            i += 1
            continue
        if c == "'":
            in_single = True
            i += 1
            continue
        if c == "\\" and i + 1 < n:
            i += 2
            continue
        if c == "`":
            return "backtick command substitution"
        if c == "$" and i + 1 < n and segment[i + 1] == "(":
            return "$(...) command substitution"
        if c == "$" and i + 1 < n and segment[i + 1] == "{":
            return "${...} parameter expansion"
        if c == "<" and i + 1 < n and segment[i + 1] == "(":
            return "<(...) process substitution"
        if c == ">" and i + 1 < n and segment[i + 1] == "(":
            return ">(...) process substitution"
        if segment.startswith("<<<", i):
            return "<<< here-string"
        if segment.startswith("/dev/tcp/", i):
            return "/dev/tcp/ network access"
        if segment.startswith("/dev/udp/", i):
            return "/dev/udp/ network access"
        i += 1
    return None


def _resolve_cd_target(arg: str, cur_cwd: str) -> str:
    """
    Resolve a ``cd`` argument to an absolute real path using simulated cwd.

    Walks relative targets from ``cur_cwd`` so chained ``cd`` segments in one
    command validate in order; ``expanduser`` handles ``~`` in the argument.
    """
    expanded = os.path.expanduser(arg.strip(" \t\"'"))
    if os.path.isabs(expanded):
        return os.path.realpath(expanded)
    return os.path.realpath(os.path.join(cur_cwd, expanded))


def _validate_cd_and_bans(
    command: str,
    start_cwd: str,
    allowed_real: List[str],
    restrict_initial_only: bool,
    initial_cwd_real: str,
    banned: Set[str],
) -> Optional[str]:
    """
    Apply default-policy checks before the command runs.

    For each segment of the compound command, rejects:

    * Shell features that hide commands from the checker:
      ``$(...)``, backticks, ``/dev/tcp/``, ``/dev/udp/``
      (see ``_segment_hides_commands``).
    * ``<shell> -c '...'`` re-entry for bash/sh/zsh/dash/ash, because the
      inner command string is not inspected. A here-document fed to one
      of those shells is rejected for the same reason.
    * Commands whose first real token (after stripping ``NAME=VALUE``
      assignments, ``env``/``exec``, and ``command``/``builtin``) is on
      the disabled list.
    * ``cd`` / ``pushd`` to a target outside the allowed roots; ``popd`` is
      rejected outright because the directory stack is not simulated.

    ``cd`` targets are resolved from a simulated cwd that advances across
    segments so ``cd a && cd b`` validates ``b`` from the right directory.
    When ``restrict_initial_only`` is true, only the session's initial
    directory tree is allowed for ``cd``; otherwise the full allowed-root
    union applies.

    Returns:
        Error message string, or ``None`` if the command passes.
    """
    simulated = start_cwd
    segments = _split_command_segments(command)
    if not segments:
        segments = [command.strip()]
    for seg in segments:
        if not seg.strip() or seg.strip().startswith("#"):
            continue

        hide_reason = _segment_hides_commands(seg)
        if hide_reason:
            return (
                "Error: {0} is blocked by the default bash policy "
                "because its inner command is not visible to the "
                "checker.".format(hide_reason)
            )

        try:
            parts = shlex.split(seg, posix=True)
        except ValueError:
            return "Error: Invalid shell quoting in command segment."
        if not parts:
            continue

        unwrapped = _unwrap_to_real_command(parts)
        if unwrapped and unwrapped[0] == _UNWRAP_REJECT_ENV_S:
            return (
                "Error: 'env -S' is blocked by the default bash policy; "
                "its argument is split and re-processed as a new command "
                "string that the checker cannot inspect."
            )
        if not unwrapped:
            # BB5: an entirely-empty unwrap (e.g. ``FOO=bar`` with no real
            # command) is benign — it just exports a variable into the
            # wrapper's argv list and exits. Skip the segment without
            # approving any later token.
            continue

        first_token = unwrapped[0]
        base = os.path.basename(first_token).lower()

        if _is_shell_c_reentry(base, unwrapped[1:]):
            return (
                "Error: '{0} -c' is blocked by the default bash policy; "
                "the inner command string is not inspected. Rewrite as "
                "individual commands or run a script file.".format(base)
            )
        if base in _SHELL_BINARIES and _has_unquoted_operator(seg, "<<"):
            return (
                "Error: '{0}' with a here-document is blocked by the "
                "default bash policy; the embedded script is not "
                "inspected.".format(base)
            )

        if base in banned:
            return (
                "Error: Command '{0}' is disabled by the default bash "
                "policy.".format(base)
            )

        # Treat cd and pushd identically: both change cwd and need scope
        # validation.  popd pops from a directory stack we cannot simulate
        # reliably, so block it to prevent scope escape.
        is_cd = first_token in ("cd", "pushd") or base in ("cd", "pushd")
        is_popd = first_token == "popd" or base == "popd"
        if is_popd:
            return (
                "Error: popd is not allowed. The directory stack cannot be "
                "validated against allowed roots."
            )
        if is_cd:
            roots = (
                [initial_cwd_real]
                if restrict_initial_only
                else allowed_real
            )
            if len(unwrapped) < 2:
                new_home = os.path.realpath(os.path.expanduser("~"))
                if not _path_under_allowed_roots(new_home, roots):
                    return (
                        "Error: {0} without argument targets a directory "
                        "outside allowed roots.".format(first_token)
                    )
                simulated = new_home
            else:
                target = _resolve_cd_target(unwrapped[1], simulated)
                if not _path_under_allowed_roots(target, roots):
                    return (
                        "Error: {0} to '{1}' was blocked. The bash tool is "
                        "scoped to allowed roots.".format(first_token, target)
                    )
                simulated = target
    return None


def _is_unsafe_shell_pattern(command: str) -> bool:
    """
    Detect patterns where allowlist / safe-shortcut skips are unsafe.

    Pipes and shell expansions can smuggle extra commands; we still run the
    command if the user confirms, but we never auto-skip the dialog for these
    strings even when a prefix or safe-command would otherwise match.

    ``<(...)`` and ``>(...)`` (process substitution) and ``<<<`` (here-string)
    can also inject command execution into an otherwise-allowlisted command,
    so they're treated as unsafe too. An unquoted newline is a second
    command, so it cannot ride along on a prefix or safe-command skip.
    """
    if "|" in command:
        return True
    if "`" in command:
        return True
    if "$(" in command or "${" in command:
        return True
    if "<(" in command or ">(" in command:
        return True
    if "<<<" in command:
        return True
    if _has_unquoted_operator(command, "\n"):
        return True
    if _has_unquoted_operator(command, "\r"):
        return True
    return False


def _normalize_cmd_key(command: str) -> str:
    """
    Collapse internal whitespace for exact-match allowlist and safe-command sets.

    Makes ``git  status`` and ``git status`` compare equal so small model
    formatting differences do not bypass user-configured shortcuts.
    """
    return " ".join(command.split())


def _allow_entries(configured, extra):
    """Yield allow-rule strings from a setting and an optional session list."""
    if configured and isinstance(configured, list):
        for item in configured:
            yield item
    if extra:
        for item in extra:
            yield item


def _command_matches_allowlist(
    command: str,
    settings,
    extra_exact=None,
    extra_prefix=None,
) -> bool:
    """
    Return whether the command is covered by an exact or prefix allow rule.

    Settings lists are the user's saved configuration. ``extra_exact`` and
    ``extra_prefix`` are rules accepted in this bash session only. Unsafe
    patterns are handled separately in ``_should_prompt_for_command``.
    """
    n = _normalize_cmd_key(command)
    for x in _allow_entries(
        settings.get("bash_tool_allow_exact"), extra_exact
    ):
        if isinstance(x, str) and _normalize_cmd_key(x) == n:
            return True
    n = command.strip()
    for p in _allow_entries(
        settings.get("bash_tool_allow_prefix"), extra_prefix
    ):
        if isinstance(p, str) and p.strip():
            pre = p.strip()
            # Match the prefix only at a whitespace boundary so prefix
            # ``git`` cannot silently authorize ``gitcurl evil.com`` or
            # ``git-status``. ``n == pre`` covers the bare-command case.
            if (
                n == pre
                or n.startswith(pre + " ")
                or n.startswith(pre + "\t")
            ):
                return True
    return False


def _command_matches_safe_shortcut(command: str, settings) -> bool:
    """
    Return whether a built-in read-only command may skip confirmation.

    Only applies when ``bash_tool_allow_safe_commands`` is enabled
    in settings. Uses EXACT match (whitespace collapsed), never prefix,
    so arguments can never ride along on a safe entry (e.g. a hostile
    ``git log; rm -rf .`` will not match bare ``git log``). Do not change
    this to prefix matching. See ``_SAFE_COMMANDS`` for the set and the
    rationale behind which commands are and are not included.
    """
    if not settings.get("bash_tool_allow_safe_commands", False):
        return False
    return _normalize_cmd_key(command) in _SAFE_COMMANDS


def _terminate_process_group(proc: Optional[subprocess.Popen]) -> None:
    """
    Signal SIGTERM then SIGKILL to the bash process group (POSIX only).

    ``_start_process`` spawns bash with ``start_new_session=True`` so every
    descendant inherits the shell's process group. A single ``killpg`` then
    reaches grandchildren (``bash -c 'sleep 999 & wait'``, backgrounded pipe
    stages, etc.) that the old ``pgrep -P`` walk missed, and avoids the
    PID-reuse race that walk had between listing and signalling.

    The two-step TERM → wait → KILL sequence covers children that trap
    SIGTERM and refuse to exit (``trap '' TERM; sleep 999``). Without the
    follow-up KILL, ``proc.kill()`` SIGKILLs only the bash leader and leaves
    those grandchildren reparented to init.
    """
    if proc is None or os.name == "nt":
        return
    if proc.poll() is not None:
        return
    try:
        pgid = os.getpgid(proc.pid)
    except (OSError, ProcessLookupError):
        return
    try:
        os.killpg(pgid, signal.SIGTERM)
    except (OSError, ProcessLookupError):
        return
    # Give well-behaved children a brief grace period to flush and exit,
    # then SIGKILL anything still alive in the group.
    try:
        proc.wait(timeout=0.5)
    except subprocess.TimeoutExpired:
        pass
    except OSError:
        return
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (OSError, ProcessLookupError):
        pass


def _run_bash_syntax_check(bash_exe: str, script_path: str) -> Optional[str]:
    """
    Run ``bash -n`` on the temp script before sourcing it in the live session.

    Catches parse errors early without mutating shell state; failures return a
    user-facing error string for the tool_result payload.
    """
    try:
        r = subprocess.run(
            [bash_exe, "-n", script_path],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return "Error: Could not validate shell syntax ({0}).".format(str(e))
    if r.returncode == 0:
        return None
    err = (r.stderr or r.stdout or "").strip() or "syntax error"
    return "Error: Shell syntax check failed: {0}".format(err[:2000])


def _parse_marker_block(data: str, marker: str) -> Optional[Tuple[str, int, str]]:
    """
    Parse stdout buffer for the unique marker, exit code, and post-command pwd.

    The marker protocol lets us delimit one command's output in a persistent
    shell; pwd is used to detect cwd escape and to update simulated cwd for
    the next validation pass.
    """
    needle = "__CTTE_BASH_{0}__".format(marker)
    pos = data.find(needle)
    if pos == -1:
        return None
    rest_start = pos + len(needle)
    if rest_start < len(data) and data[rest_start] == "\n":
        rest_start += 1
    rest = data[rest_start:]
    lines = rest.split("\n", 2)
    if len(lines) < 2:
        return None
    exit_str = lines[0].strip()
    pwd_line = lines[1].strip() if len(lines) > 1 else ""
    try:
        exit_code = int(exit_str)
    except ValueError:
        return None
    output = data[:pos].rstrip("\n")
    return output, exit_code, pwd_line


class BashSession:
    """
    Long-lived ``bash`` subprocess with serialized command execution.

    Commands are written as temp scripts and sourced so state persists across
    tool calls *and across user questions* (the session is owned by the
    ``ClaudetteChatView``, not by a single agent loop). Default-policy
    checks (syntax, stdin null, disabled commands, subshell hiding, cwd
    reset) wrap each invocation.

    ``allowed_roots`` snapshots the initial scope but is *not* the source of
    truth for later validation: the session re-resolves the allowed-roots
    list from ``settings`` + the original window on every command via the
    optional ``allowed_roots_provider``, so toggling the
    ``bash_tool_restrict_to_initial_root_only`` setting or adding a sidebar
    folder mid-conversation takes effect on the very next command without
    having to tear the session down.
    """

    def __init__(
        self,
        cwd: str,
        settings,
        allowed_roots: Optional[List[str]] = None,
        allowed_roots_provider=None,
    ):
        """
        Start a bash session at ``cwd`` with policy metadata from ``settings``.

        ``allowed_roots`` should be the same list as ``get_allowed_roots`` so
        bash and file tools agree on filesystem scope; when empty, falls back
        to the session cwd only.

        ``allowed_roots_provider`` is an optional zero-arg callable that
        returns a fresh list of allowed roots each time it is called. Used
        by the chat view to keep the session in sync with the user's
        sidebar / ``allowed_tool_roots`` setting between requests; ignored
        when ``None`` (the initial list is reused forever).
        """
        self._cwd = cwd
        self._settings = settings
        self._bash_exe = find_bash_executable()
        try:
            self._original_cwd_real = os.path.realpath(cwd)
        except OSError:
            self._original_cwd_real = os.path.realpath(os.path.expanduser("~"))
        roots_in = allowed_roots if allowed_roots else [self._original_cwd_real]
        self._initial_allowed_roots_real = _realpaths_for_roots(roots_in)
        if not self._initial_allowed_roots_real:
            self._initial_allowed_roots_real = [self._original_cwd_real]
        self._allowed_roots_provider = allowed_roots_provider
        self._current_cwd = self._original_cwd_real
        self._proc: Optional[subprocess.Popen] = None
        self._reader: Optional[threading.Thread] = None
        self._buf = ""
        self._buf_lock = threading.Lock()
        # Set to True by ``_read_loop`` when it has to discard bytes from the
        # head of ``_buf`` to keep memory bounded. ``execute_command`` reads
        # and clears it after parsing so the truncation notice only attaches
        # to the affected command's result.
        self._buf_head_truncated = False
        # "Don't ask again" rules live here, not in the settings file.
        # They die with the session: chat clear and tab close both
        # construct a new BashSession.
        self._session_allow_exact = []  # type: List[str]
        self._session_allow_prefix = []  # type: List[str]
        # Safe-command and allow-rule skips compare the command text only.
        # That stays valid until a command runs that could define a function,
        # an alias, or a PATH entry. Restart clears the flag with the process.
        self._confirmation_skips_trusted = True
        self._start_process()

    @property
    def bash_available(self) -> bool:
        """True if a bash binary was found and the session may run commands."""
        return self._bash_exe is not None

    @property
    def original_cwd(self) -> str:
        """Real path of the directory the session was created in (reset target)."""
        return self._original_cwd_real

    @property
    def settings(self):
        """The Sublime settings object backing this session's policy.

        Exposed so external helpers (prompt builder, validators) do not need
        to reach into ``_settings``. Read-only.
        """
        return self._settings

    def remember_allow_exact(self, command: str) -> None:
        """Remember an exact-match allow rule for this session only."""
        _remember_unique(self._session_allow_exact, command)

    def remember_allow_prefix(self, prefix: str) -> None:
        """Remember a prefix that may skip confirmation this session."""
        _remember_unique(self._session_allow_prefix, prefix)

    def note_user_command(self, command: str) -> None:
        """Drop confirmation skips after a command that can change the shell.

        A built-in safe command such as ``git status`` cannot install a
        function or change PATH, so repeats of those still skip the prompt.
        Anything else taints the session: the next command is shown even
        when its text matches a safe shortcut or an allow rule, because a
        function or PATH entry from the previous command may be what runs.
        """
        if not _command_matches_safe_shortcut(command, self._settings):
            self._confirmation_skips_trusted = False

    def _resolve_allowed_roots(self) -> List[str]:
        """Return the *current* allowed-roots list for validation.

        When an ``allowed_roots_provider`` was supplied at construction we
        call it each time so a sidebar folder added (or
        ``allowed_tool_roots`` edited) mid-conversation takes effect on the
        very next command. The provider's output is always merged with the
        session's original cwd so the initial scope can never be lost. When
        no provider is configured the initial snapshot is reused.
        """
        if self._allowed_roots_provider is None:
            return list(self._initial_allowed_roots_real)
        try:
            raw = self._allowed_roots_provider() or []
        except Exception:
            raw = []
        live = _realpaths_for_roots(list(raw))
        if self._original_cwd_real not in live:
            live.insert(0, self._original_cwd_real)
        return live or list(self._initial_allowed_roots_real)

    def _close_process(self) -> None:
        """
        Stop the bash process, close stdin, kill if needed, join reader thread.

        Ensures no zombie reader thread or open pipes when restarting after
        timeout or fatal shell errors.
        """
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
        except (OSError, BrokenPipeError, ValueError):
            pass
        # Kill the whole process group first (POSIX) so grandchildren
        # inherited via ``start_new_session=True`` die with the shell.
        # Without this, ``proc.kill()`` SIGKILLs only bash itself and leaves
        # background jobs reparented to init.
        _terminate_process_group(proc)
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            pass
        if self._reader is not None:
            self._reader.join(timeout=3)
            self._reader = None

    def _read_loop(self, proc: subprocess.Popen) -> None:
        """
        Background thread: read merged stdout/stderr into ``self._buf``.

        Runs for the lifetime of the process; coexists with the main thread
        that polls ``_buf`` for marker completion so stdin writes never block on
        a full pipe buffer.

        Caps the buffer at roughly ``2 * bash_tool_max_output_bytes`` so a
        runaway command cannot exhaust process memory before ``execute_command``
        either parses the marker or hits its wall-clock timeout. When the
        cap fires, the *head* of the buffer is dropped (the marker arrives
        at the tail, so preserving the most recent bytes is what matters),
        and ``_buf_head_truncated`` is set so ``execute_command`` can warn
        the user that their command's output was clipped from above.
        """
        stdout = proc.stdout
        if stdout is None:
            return
        try:
            cap = max(2048, 2 * _get_max_output_bytes(self._settings))
        except Exception:
            cap = 200000
        while True:
            try:
                chunk = stdout.read(4096)
            except (OSError, ValueError):
                break
            if not chunk:
                break
            if isinstance(chunk, bytes):
                chunk = chunk.decode("utf-8", errors="replace")
            with self._buf_lock:
                self._buf += chunk
                if len(self._buf) > cap:
                    overflow = len(self._buf) - cap
                    self._buf = self._buf[overflow:]
                    self._buf_head_truncated = True

    def _start_process(self) -> None:
        """
        Spawn a fresh non-login ``bash`` with cwd ``self._cwd`` and start reader.

        Called on construction and after restarts; clears the output buffer so
        stale marker lines cannot confuse the next command's parser.
        """
        self._close_process()
        if not self._bash_exe:
            return
        self._buf = ""
        # ``start_new_session=True`` makes the bash process a session and
        # process-group leader so ``os.killpg`` can reach every descendant on
        # timeout; the flag is POSIX-only. ``subprocess.Popen`` silently
        # ignores unknown kwargs on Windows, but we gate explicitly to keep
        # the cross-platform contract obvious.
        popen_kwargs = {
            "cwd": self._cwd,
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
            "text": False,
            "bufsize": 0,
            "env": os.environ.copy(),
        }
        if os.name != "nt":
            popen_kwargs["start_new_session"] = True
        try:
            self._proc = subprocess.Popen(
                [self._bash_exe],
                **popen_kwargs,
            )
        except OSError:
            self._proc = None
            return
        proc = self._proc
        self._reader = threading.Thread(
            target=self._read_loop,
            args=(proc,),
            daemon=True,
        )
        self._reader.start()

    def close(self) -> None:
        """Public shutdown: kill shell, join reader, discard buffered output."""
        self._close_process()
        with self._buf_lock:
            self._buf = ""

    def restart(self) -> None:
        """
        Replace the subprocess while keeping configured cwd and root metadata.

        Resets simulated cwd to ``self._cwd`` so validation matches a clean shell
        after crashes, timeouts, or explicit model ``restart`` tool input.
        """
        try:
            self._current_cwd = os.path.realpath(self._cwd)
        except OSError:
            self._current_cwd = self._original_cwd_real
        # New process: functions, aliases, and PATH changes are gone.
        self._confirmation_skips_trusted = True
        self._start_process()

    def validate_command(self, command: str) -> Optional[str]:
        """
        Run default-policy checks (disabled commands, subshell hiding,
        ``cd`` scope) without executing the command.

        Exposed so ``run_bash_tool`` can reject rejected shapes before showing
        the confirmation dialog; respects
        ``bash_tool_restrict_to_initial_root_only``.
        """
        settings = self._settings
        restrict = bool(
            settings.get("bash_tool_restrict_to_initial_root_only", True)
        )
        allowed = (
            [self._original_cwd_real]
            if restrict
            else self._resolve_allowed_roots()
        )
        return _validate_cd_and_bans(
            command,
            self._current_cwd,
            allowed,
            restrict,
            self._original_cwd_real,
            _get_banned_set(settings),
        )

    def execute_command(
        self,
        command: str,
        skip_validation: bool = False,
        skip_cwd_reset: bool = False,
    ) -> Tuple[str, bool]:
        """
        Execute one command in the persistent shell and return captured output.

        Writes the command to a temp script, runs ``bash -n``, sources it with
        stdin from ``/dev/null``, then polls for a unique marker with exit code
        and pwd. On timeout, SIGTERMs child processes and restarts the shell.
        ``skip_validation`` is used for internal ``cd`` resets after cwd escape;
        ``skip_cwd_reset`` prevents recursive reset when fixing cwd.
        """
        if not skip_validation:
            err = self.validate_command(command)
            if err:
                return err, True

        if not self._bash_exe:
            return (
                "Error: bash was not found on PATH. Install bash or add it to "
                "PATH (e.g. Git Bash on Windows).",
                True,
            )
        if not self._proc or self._proc.poll() is not None:
            self._start_process()
        if not self._proc or self._proc.poll() is not None:
            return "Error: Could not start bash session.", True

        timeout = _get_timeout_seconds(self._settings)
        max_out = _get_max_output_bytes(self._settings)

        marker = uuid.uuid4().hex

        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                suffix=".sh",
                delete=False,
            ) as tf:
                tf.write(command)
                script_path = tf.name
        except OSError as e:
            return "Error: Could not write command script: {0}".format(str(e)), True

        syn_err = _run_bash_syntax_check(self._bash_exe, script_path)
        if syn_err:
            try:
                os.unlink(script_path)
            except OSError:
                pass
            return syn_err, True

        path_q = _bash_single_quote(script_path)
        wrapped = (
            "{{ . {path}; }} < /dev/null 2>&1; ec=$?; "
            "pwd_line=$(pwd); rm -f {path}; "
            "printf '\\n__CTTE_BASH_{marker}__\\n'; "
            "printf '%s\\n' \"$ec\"; "
            "printf '%s\\n' \"$pwd_line\"\n"
        ).format(path=path_q, marker=marker)

        with self._buf_lock:
            self._buf = ""
            self._buf_head_truncated = False

        proc = self._proc
        stdin = proc.stdin
        if stdin is None:
            try:
                os.unlink(script_path)
            except OSError:
                pass
            return "Error: Bash stdin is not available.", True
        try:
            stdin.write(wrapped.encode("utf-8"))
            stdin.flush()
        except (OSError, BrokenPipeError, ValueError) as e:
            try:
                os.unlink(script_path)
            except OSError:
                pass
            self.restart()
            return (
                "Error: Lost connection to bash ({0}). Session restarted.".format(
                    str(e)
                ),
                True,
            )

        deadline = time.monotonic() + timeout
        found = False
        parsed: Optional[Tuple[str, int, str]] = None
        while time.monotonic() < deadline:
            with self._buf_lock:
                data = self._buf
            if "__CTTE_BASH_{0}__".format(marker) in data:
                parsed = _parse_marker_block(data, marker)
                if parsed:
                    found = True
                    break
            time.sleep(0.05)

        if not found:
            try:
                os.unlink(script_path)
            except OSError:
                pass
            # ``_close_process`` sends SIGTERM to the shell's process group
            # before SIGKILL, so background jobs (``sleep 999 &``) and pipe
            # stages all die with the session rather than leaking to init.
            self._close_process()
            self._start_process()
            return (
                "Error: Command timed out after {0} seconds. "
                "Bash session was restarted.".format(int(timeout)),
                True,
            )

        assert parsed is not None
        output, exit_code, pwd_after = parsed

        try:
            os.unlink(script_path)
        except OSError:
            pass

        with self._buf_lock:
            head_truncated = self._buf_head_truncated
            self._buf_head_truncated = False

        extra = ""
        if head_truncated:
            # Output was clipped from the *head* in ``_read_loop`` to keep
            # memory bounded; the marker (at the tail) survived. Tell the
            # user up front so partial output isn't mistaken for a complete
            # run.
            extra = (
                "... [earlier output truncated to keep memory bounded] ...\n"
            )
            output = extra + output
            extra = ""
        roots_check = self._resolve_allowed_roots()
        if self._settings.get("bash_tool_restrict_to_initial_root_only", True):
            roots_check = [self._original_cwd_real]
        if (
            not skip_cwd_reset
            and pwd_after
            and not _path_under_allowed_roots(pwd_after, roots_check)
        ):
            reset_target = self._original_cwd_real
            if _path_under_allowed_roots(reset_target, roots_check):
                inner = "cd {0}".format(_bash_single_quote(reset_target))
                self.execute_command(
                    inner,
                    skip_validation=True,
                    skip_cwd_reset=True,
                )
                try:
                    self._current_cwd = os.path.realpath(reset_target)
                except OSError:
                    self._current_cwd = reset_target
                extra = "\n\nShell cwd was outside allowed roots; reset to {0}.".format(
                    reset_target
                )
            else:
                extra = (
                    "\n\nWarning: shell cwd ({0}) is outside allowed roots; "
                    "could not reset automatically.".format(pwd_after)
                )
        else:
            try:
                if pwd_after:
                    self._current_cwd = os.path.realpath(pwd_after)
            except OSError:
                pass

        output = output + extra
        output = _truncate_output(output, max_out)
        is_error = exit_code != 0
        if is_error and not output.strip():
            output = "Exit code {0}".format(exit_code)
        return output, is_error


def _format_command_for_display(command: str) -> str:
    """Truncate a command for the inline prompt so huge pastes stay readable."""
    if len(command) > 2000:
        return command[:1997] + "..."
    return command


def _remember_unique(bucket: List[str], value: str) -> None:
    """Append ``value`` to ``bucket`` when it is not already present."""
    trimmed = value.strip()
    if not trimmed:
        return
    for existing in bucket:
        if existing.strip() == trimmed:
            return
    bucket.append(trimmed)


def _extra_option_from_prefix(prefix_info: dict, command: str):
    """Return the "don't ask again" option for a prefix-extractor result.

    Mirrors Claude Code's ``showDontAskAgainOption`` logic: the option only
    appears when the extractor returned a usable prefix or when the command
    is safe enough to permit an exact-match allow. For unsafe compounds or
    command-injection cases we return ``None`` so the user only sees
    Yes / No.
    """
    from ..chat.confirmation import ConfirmationOption

    kind = prefix_info.get("kind")
    prefix_value = prefix_info.get("value")
    if kind == "prefix" and isinstance(prefix_value, str) and prefix_value:
        return ConfirmationOption(
            id="yes_always_prefix",
            label="Yes, and don't ask again for `{0}` commands".format(
                prefix_value
            ),
        )
    if kind == "full":
        display_cmd = command.strip()
        if len(display_cmd) > 80:
            display_cmd = display_cmd[:77] + "..."
        return ConfirmationOption(
            id="yes_always_full",
            label="Yes, and don't ask again for `{0}`".format(display_cmd),
        )
    return None


def _get_prefix_extractor_config(settings) -> dict:
    """Gather the network/model config the prefix extractor needs.

    The extractor piggybacks on the same Anthropic credentials/base_url the
    main chat uses so self-hosted gateways and custom SSL settings apply.
    """
    return {
        "api_key": claudette_get_api_key_value(),
        "base_url": settings.get("base_url", DEFAULT_BASE_URL),
        "model": settings.get(
            "bash_prefix_extractor_model", "claude-haiku-4-5"
        ),
        "verify_ssl": bool(settings.get("verify_ssl", DEFAULT_VERIFY_SSL)),
    }


def _prompt_user_for_bash(
    command: str,
    tool_use_id: str,
    session: "BashSession",
    chat_view,
) -> None:
    """Ask the user to approve ``command`` via the inline chat prompt.

    The dialog renders immediately with Yes / No options. In parallel a
    short-timeout (5 s) prefix extractor runs on a background thread; if it
    returns with a usable verdict before the user picks, the matching
    "don't ask again" option is spliced into the live prompt via
    ``ConfirmationManager.inject_option_before_cancel`` — otherwise the user
    just sees Yes / No, which is the safe fallback.

    On approve the function returns; on deny it raises ``ToolUseDeniedError``
    so the API loop can cancel sibling tool calls and report the denial to
    Claude.
    """
    from ..chat.confirmation import (
        ConfirmationOption,
        ConfirmationRequest,
        RESULT_CANCELLED,
    )

    settings = session.settings

    if chat_view is None or not hasattr(chat_view, "request_confirmation"):
        raise ToolUseDeniedError(
            "Command execution denied: no chat view available for "
            "confirmation. Claude should ask what to do differently.",
            tool_use_id=tool_use_id,
        )

    message_markdown = (
        "Claude wants to run the following bash command:\n\n"
        "```bash\n{0}\n```".format(_format_command_for_display(command))
    )
    request = ConfirmationRequest(
        title="Bash",
        icon="ℹ️",
        message_markdown=message_markdown,
        question="Do you want to proceed?",
        options=[
            ConfirmationOption(id="yes", label="Yes"),
            ConfirmationOption(
                id="no",
                label="No, and tell Claude what to do differently",
            ),
        ],
        cancel_index=1,
    )

    # Run the extractor on a background thread so the dialog is interactive
    # immediately. The result is stashed in ``prefix_holder`` so we can
    # consult it after the user picks; injecting the "don't ask again"
    # option into the live prompt is handled by the extractor thread.
    prefix_holder = {"value": None}
    target_view = getattr(chat_view, "view", None)
    confirmation_mgr = getattr(chat_view, "confirmation", None)
    if target_view is not None and confirmation_mgr is not None:
        extractor_cfg = _get_prefix_extractor_config(settings)

        def fetch_async():
            try:
                info = extract_bash_allow_prefix(
                    command,
                    api_key=extractor_cfg["api_key"],
                    base_url=extractor_cfg["base_url"],
                    model=extractor_cfg["model"],
                    verify_ssl=extractor_cfg["verify_ssl"],
                    timeout=5.0,
                )
            except Exception:
                info = {"kind": "none", "value": None}
            prefix_holder["value"] = info
            extra = _extra_option_from_prefix(info, command)
            if extra is not None:
                confirmation_mgr.inject_option_before_cancel(
                    target_view, extra
                )

        threading.Thread(target=fetch_async, daemon=True).start()

    result = chat_view.request_confirmation(request)

    prefix_info = prefix_holder.get("value") or {
        "kind": "none",
        "value": None,
    }

    if result == RESULT_CANCELLED or result == "no":
        raise ToolUseDeniedError(
            "Command execution denied by user. Claude should ask what "
            "to do differently.",
            tool_use_id=tool_use_id,
        )
    if result == "yes_always_prefix":
        prefix_value = prefix_info.get("value")
        if (
            isinstance(prefix_value, str)
            and allow_prefix_matches_command(command, prefix_value)
        ):
            session.remember_allow_prefix(prefix_value.strip())
    elif result == "yes_always_full":
        session.remember_allow_exact(command)
    # "yes" (and anything else) falls through to running the command.


def _display_command_in_chat(
    chat_view,
    command: str,
    seen: Optional[Set[str]] = None,
) -> None:
    """
    Optionally echo the shell command into the chat transcript as markdown.

    Dedupes with ``seen`` because the model sometimes emits duplicate bash
    tool_use blocks in one assistant message; must schedule UI append on the
    main thread like other chat mutations.
    """
    if chat_view is None:
        return
    if seen is not None:
        if command in seen:
            return
        seen.add(command)

    def append_on_main():
        text = "**Running command:**\n\n```bash\n{0}\n```\n\n".format(command)
        chat_view.append_text(text)

    sublime.set_timeout(append_on_main, 0)


def _should_prompt_for_command(command: str, settings, session=None) -> bool:
    """
    Decide if the confirmation dialog is required for this command string.

    When ``bash_tool_confirm`` is on, safe shortcuts and allowlists can skip
    the prompt — but only when ``_is_unsafe_shell_pattern`` does NOT fire.
    Checking the unsafe pattern up front guarantees that growth of either
    the safe-shortcut list or the user's allowlists can never accidentally
    open a hole through pipe/substitution smuggling. Rules the user accepts
    with "don't ask again" are taken from ``session`` and last only as long
    as that session. After the session has run a command that can change
    PATH, functions, or aliases, every later command is prompted.
    """
    if _is_unsafe_shell_pattern(command):
        return True
    if session is not None and not session._confirmation_skips_trusted:
        return True
    if _command_matches_safe_shortcut(command, settings):
        return False
    extra_exact = None
    extra_prefix = None
    if session is not None:
        extra_exact = session._session_allow_exact
        extra_prefix = session._session_allow_prefix
    if _command_matches_allowlist(
        command, settings, extra_exact, extra_prefix
    ):
        return False
    return True


def run_bash_tool(
    tool_use_id: str,
    input_params: dict,
    session: BashSession,
    chat_view=None,
    chat_echo_seen: Optional[Set[str]] = None,
) -> dict:
    """
    Full handler for one Anthropic ``bash`` tool_use block.

    Validates before prompting (fail fast), optionally asks the user, echoes to
    chat if configured, then runs via ``execute_command`` with validation
    skipped to avoid duplicate work. Handles ``restart`` without executing a
    command.

    Args:
        tool_use_id: API tool use id.
        input_params: Model input (command, and/or restart).
        session: Active BashSession for this agent turn.
        chat_view: Optional ClaudetteChatView for displaying commands.
        chat_echo_seen: When echo-in-chat is on, dedupe keys for this assistant
            tool_use batch (same set for all bash calls in one response).

    Returns:
        Dict suitable for API user message content (tool_result).
    """
    inp = input_params or {}

    if inp.get("restart"):
        session.restart()
        return {
            "type": "tool_result",
            "tool_use_id": tool_use_id,
            "content": "Bash session restarted",
        }

    command = inp.get("command")
    if command is None or (
        isinstance(command, str) and not command.strip()
    ):
        return {
            "type": "tool_result",
            "tool_use_id": tool_use_id,
            "content": "Error: Missing command.",
            "is_error": True,
        }

    if not isinstance(command, str):
        command = str(command)

    pre_err = session.validate_command(command)
    if pre_err:
        return {
            "type": "tool_result",
            "tool_use_id": tool_use_id,
            "content": pre_err,
            "is_error": True,
        }

    settings = session.settings
    if settings.get("bash_tool_confirm", True):
        if _should_prompt_for_command(command, settings, session):
            _prompt_user_for_bash(command, tool_use_id, session, chat_view)

    if settings.get("bash_tool_echo_in_chat", False):
        _display_command_in_chat(chat_view, command, seen=chat_echo_seen)

    text, is_error = session.execute_command(command, skip_validation=True)
    session.note_user_command(command)
    return {
        "type": "tool_result",
        "tool_use_id": tool_use_id,
        "content": text,
        "is_error": is_error,
    }


def initial_bash_cwd(window, settings) -> Optional[str]:
    """
    Pick the starting cwd for a new bash session (first entry from ``get_allowed_roots``).

    Returns ``None`` when there are no sidebar folders, no ``allowed_tool_roots``,
    and no saved active file path so the API layer can refuse to start bash
    instead of falling back to an overly broad directory like home.
    """
    from .text_editor import get_allowed_roots

    roots = get_allowed_roots(window, settings)
    if roots:
        return roots[0]
    return None
