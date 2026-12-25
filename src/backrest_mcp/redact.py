"""
Allowlist projection of the Backrest config (#1176).

Backrest's GetConfig returns ``repos[].password`` (the restic key) in cleartext, along
with ``env`` values, credential-bearing ``uri`` userinfo, restic ``flags``, hook targets
(webhook URLs, bot tokens, commands) and the multihost identity. Its own sanitiser masks
only ``auth.users[].passwordBcrypt``.

Everything here builds a **new** dict from named keys only. A key that is not listed is
dropped by construction, so a secret field added by a future Backrest version never reaches
a caller. Do not add a "pass through anything else" branch.

Pure functions, no I/O: other tools (list_plans, find_plan_for_path) reuse them.

Field names follow Backrest v1.13.0 ``proto/v1/config.proto``.
"""

from __future__ import annotations

import copy
import re
from typing import Any

_TOP_LEVEL_KEYS = ("modno", "version", "instance")

_REPO_KEYS = (
    "id",
    "guid",
    "autoUnlock",
    "autoInitialize",
    "shared",
    "originInstanceId",
)

_PLAN_KEYS = (
    "id",
    "repo",
    "paths",
    "excludes",
    "iexcludes",
    "skipIfUnchanged",
)

# Nested policy messages, projected through their own key allowlists (audit F-04). A field
# Backrest adds to one of them is dropped until it is named here, the same rule as the top
# level. ``None`` marks a scalar or enum (only str/int/float/bool pass); a dict marks a
# nested message. Names are the JSON names in v1.13.0 config.proto.
_SCHEDULE: dict = {
    "disabled": None,
    "cron": None,
    "maxFrequencyDays": None,
    "maxFrequencyHours": None,
    "clock": None,
}
_RETENTION: dict = {
    "policyKeepLastN": None,
    "policyTimeBucketed": {
        "hourly": None,
        "daily": None,
        "weekly": None,
        "monthly": None,
        "yearly": None,
        "keepLastN": None,
    },
    "policyKeepAll": None,
}
REPO_MESSAGES: dict[str, dict] = {
    "prunePolicy": {"schedule": _SCHEDULE, "maxUnusedBytes": None, "maxUnusedPercent": None},
    "checkPolicy": {"schedule": _SCHEDULE, "structureOnly": None, "readDataSubsetPercent": None},
    "forgetPolicy": {"schedule": _SCHEDULE, "retention": _RETENTION},
    "commandPrefix": {"ioNice": None, "cpuNice": None},
}
PLAN_MESSAGES: dict[str, dict] = {
    "schedule": _SCHEDULE,
    "retention": _RETENTION,
}

_SCALARS = (str, int, float, bool)

_HOOK_KEYS = ("conditions", "onError")

REDACTED = "[REDACTED]"


def _pick(src: dict, keys: tuple[str, ...]) -> dict:
    return {k: copy.deepcopy(src[k]) for k in keys if k in src}


def _project_message(value: Any, spec: dict) -> dict:
    """Copy only the keys ``spec`` names, recursing into nested messages."""
    if not isinstance(value, dict):
        return {}
    out: dict = {}
    for key, sub in spec.items():
        if key not in value:
            continue
        v = value[key]
        if sub is None:
            if isinstance(v, _SCALARS):
                out[key] = v
        elif isinstance(v, dict):
            out[key] = _project_message(v, sub)
    return out


def _pick_messages(src: dict, messages: dict[str, dict]) -> dict:
    return {k: _project_message(src[k], spec) for k, spec in messages.items() if k in src}


def _unknown(value: Any, spec: dict, where: str) -> list[str]:
    if not isinstance(value, dict):
        return []
    found = []
    for key, v in value.items():
        if key not in spec:
            found.append(f"{where}.{key}")
        elif isinstance(spec[key], dict):
            found.extend(_unknown(v, spec[key], f"{where}.{key}"))
    return found


def unknown_policy_keys(cfg: Any) -> list[str]:
    """Key paths inside the nested policy messages that the allowlists do not name.

    Returns names only, for example ``repos[0].prunePolicy.newField``, never values. The
    live conformance check uses it to report a new Backrest field before anyone needs it.
    """
    if not isinstance(cfg, dict):
        return []
    found: list[str] = []
    for kind, messages in (("repos", REPO_MESSAGES), ("plans", PLAN_MESSAGES)):
        for i, item in enumerate(_dicts(cfg.get(kind))):
            for name, spec in messages.items():
                found.extend(_unknown(item.get(name), spec, f"{kind}[{i}].{name}"))
    return found


def _dicts(value: Any) -> list[dict]:
    if not isinstance(value, list):
        return []
    return [v for v in value if isinstance(v, dict)]


def _strings(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [v for v in value if isinstance(v, str)]


# The text before the first "://" that may open the URL branch of strip_userinfo. Anything
# else holding "://" is redacted after its backend prefix (a scheme is trusted from this
# list, never because text looks like one). From restic's
# "Preparing a new repository" docs: plain http(s) and sftp:// URLs, and the two backends
# that take a URL, rest:http(s):// and s3:http(s)://. swift:, b2:, azure: and gs: name a
# container or bucket, never a URL, so they are not listed.
URL_SCHEMES = frozenset({"http", "https", "sftp"})
URL_BACKENDS = frozenset({"rest", "s3"})


def _is_url_prefix(before: str) -> bool:
    if before in URL_SCHEMES:
        return True
    backend, sep, scheme = before.partition(":")
    return bool(sep) and backend in URL_BACKENDS and scheme in ("http", "https")


def strip_userinfo(uri: str) -> str:
    """Remove ``user[:pass]@`` from a URL-shaped repo URI, and redact anything unclear.

    The branch is decided by the backend prefix (the text before the first ``:``, with no
    ``/`` in it), never by where ``://`` happens to appear:

    - ``rclone:``: an inline rclone connection string carries credentials
      (``rclone::s3,access_key_id=…,secret_access_key=…:bucket``), and a parameter may
      itself be a URL (``endpoint='https://…'``). Any ``=``, ``@`` or ``://`` means
      ``rclone:[REDACTED]``. ``rclone:remote:path`` has none and is returned unchanged.
    - A URI holding ``://`` takes the URL branch only when the text before the first
      ``://`` is on the allowlist: ``http``, ``https``, ``sftp``, or ``rest:`` / ``s3:``
      followed by ``http`` or ``https``. Any other URI with ``://`` is ambiguous, and
      everything after its backend prefix is replaced with ``[REDACTED]``.
    - A URI without ``://`` that contains ``=`` is redacted after its backend prefix.
      Other URIs without ``://`` are returned unchanged: local paths (``/mnt/…``) and
      restic's short ``sftp:user@host:/path`` form. In that form ``user`` is an SSH login
      name, not a secret. SFTP cannot carry a password in the URI.

    The URL branch works by string handling, since ``urllib.parse.urlsplit`` does not parse
    ``rest:https://…`` as a URL. Userinfo is decided on everything after ``://``, before
    anything else is cut. If that text holds an ``@``, the part before the last ``@`` must
    be a clean userinfo, with no ``/``, ``?`` or ``#``. Then it is dropped. Otherwise the
    boundary is ambiguous: for example a password with an unencoded ``/``, ``?`` or ``#``,
    or an ``@`` in the path. In that case everything after ``://`` is replaced with
    ``[REDACTED]``. This over-redacts a URI with ``@`` in its path rather than risk returning
    part of a password. A query string or fragment is then replaced with ``?[REDACTED]``,
    since tokens are sometimes passed there.

    Without a clean backend prefix, a redacted URI becomes ``[REDACTED]`` whole.
    """
    if not uri:
        return uri
    head, sep, _ = uri.partition(":")
    redacted = f"{head}:{REDACTED}" if sep and head and "/" not in head else REDACTED
    if redacted != REDACTED and head == "rclone":
        return redacted if any(c in uri for c in ("=", "@", "://")) else uri
    if "://" not in uri:
        return redacted if "=" in uri else uri
    prefix, rest = uri.split("://", 1)
    if not _is_url_prefix(prefix):
        return redacted
    prefix += "://"
    # Decide userinfo on the whole remainder first: cutting at "?" or "#" before looking for
    # "@" would cut a password that contains one and return its prefix (audit F-01).
    if "@" in rest:
        userinfo, rest = rest.rsplit("@", 1)
        if any(c in userinfo for c in "/?#"):
            return prefix + REDACTED
    for mark in ("?", "#"):
        if mark in rest:
            rest = rest.split(mark, 1)[0] + "?" + REDACTED
    return prefix + rest


# scrub_text patterns. Every pattern is linear in its input: every repeat is bounded or
# possessive, so a 100 kB log line cannot backtrack (ReDoS). None is anchored on the
# character before it, since text glued in front (a long word) would then hide the secret
# behind it. The lookbehinds in _KEY_VALUE, _FLAG and _USER_FLAG do refuse a match right after
# a letter, and a terminal escape sequence usually ends in one (\x1b[31m, \x1b(B), so
# _scrub_line removes escape sequences (_ANSI) first. After that, _KEY_VALUE's key is
# searched for a credential word anywhere in it, so a glued prefix lengthens the key without
# hiding the word; a whole-part word (pass, key) still needs a separator before it. No
# character class admits a newline, so nothing matches across lines.
_STOP = "\\s\"'<>`"
# A URL of any scheme: http(s), and the Shoutrrr-style URLs hooks use (discord://,
# telegram://, gotify://, generic+https://). Only http(s) keeps its host: in several Shoutrrr
# formats the host slot is the credential (pushbullet://<token>/, ifttt://<webhook id>/).
_URL = re.compile(rf"([A-Za-z][A-Za-z0-9+.\-]{{0,31}}+)://([^{_STOP}]*+)")
_HOST = re.compile(r"[A-Za-z0-9.\-_:\[\]%]*")
# restic repo URIs, run through strip_userinfo. An rclone connection string runs to the next
# whitespace outside quotes, since its values may be quoted ('https://…', 'a b'). An
# unterminated quote is taken as an ordinary character, so the match still runs on.
_RESTIC_URI = re.compile(
    rf"(?:rclone:(?:'[^'\r\n]*+'|\"[^\"\r\n]*+\"|\S)++|(?:rest|s3):[^{_STOP}]++)"
)
_AUTH_HEADER = re.compile(
    r"(?i)((?:proxy-)?authorization|(?:set-)?cookie)([\"']?[ \t]*+[:=][ \t]*+)[^\r\n\"']++"
)
_BEARER = re.compile(r"(?i)(bearer|basic)([ \t]++)[A-Za-z0-9._~+/=\-]++")
# A key and its separator. Only a credential-named key consumes its value, so a pair nested
# in another pair's value (--header='X-Token: …') is still found.
_KEY_VALUE = re.compile(r"(?<![A-Za-z0-9_.\-])([A-Za-z0-9_.\-]++)([\"']?[ \t]*+[:=][ \t]*+)")
# A command-line flag and the whitespace before its value (--token <v>, --password <v>).
_FLAG = re.compile(r"(?<![A-Za-z0-9_.\-])(--?[A-Za-z][A-Za-z0-9_.\-]*+)([ \t]++)")
# curl's -u/--user and -U/--proxy-user user:password, with either separator.
_USER_FLAG = re.compile(r"(?<![A-Za-z0-9_.\-])(-[uU]|--user|--proxy-user)([ \t]++|=)")
# Terminal escape sequences (ECMA-48): CSI (colour codes, 7- or 8-bit), string sequences (OSC
# titles and hyperlinks, DCS, ...) to their terminator or the end of the line, and the short
# ESC forms (charset selects such as ESC ( B, two-byte ESC M). Most end in a letter, which
# would make the lookbehinds above refuse a flag or key glued to it.
_ANSI = re.compile(
    r"(?:\x1b\[|\x9b)[0-?]*+[ -/]*+[@-~]"
    r"|(?:\x1b[\]PX^_]|[\x90\x98\x9d\x9e\x9f])[^\x07\x1b\x9c\r\n]*+(?:\x07|\x1b\\|\x9c)?"
    r"|\x1b[ -/]*+[0-~]"
)
# A quoted value runs to its closing quote, past backslash-escaped quotes, or to the end of
# the line if there is none.
_VALUE = re.compile(rf"\"(?:[^\"\\\r\n]|\\.)*+\"?|'(?:[^'\\\r\n]|\\.)*+'?|[^{_STOP}&,;]++")
# Key names whose value is a credential. account/private key and credential cover restic's
# own B2_ACCOUNT_KEY, AZURE_ACCOUNT_KEY and GOOGLE_APPLICATION_CREDENTIALS; sas and st_key
# its AZURE_ACCOUNT_SAS and swift ST_KEY; key rclone's backend keys (--b2-key,
# RCLONE_CONFIG_X_KEY) and Gotify's X-Gotify-Key header. pass, pwd, sas, key and st_key count
# only as a whole part of the key (between _, - or . or at either end), so
# RCLONE_CONFIG_X_PASS, MYSQL_PWD and --pass match and passive, compass, keyboard and monkey
# do not. A camelCase part (dbPass, sftpKey) counts too (_CAMEL_SECRET_KEY, case-sensitive):
# Pass, Pwd, Sas or Key after a lowercase letter or digit, at the end or before an uppercase
# letter or separator.
_SECRET_KEY = re.compile(
    r"(?i)token|secret|passw|passphrase|credential|authorization|cookie|requirepass"
    r"|(?:api|access|account|private)[_-]?key"
    r"|(?:^|[_.\-])(?:pass|pwd|sas|key|st[_-]?key)(?:$|[_.\-])"
)
_CAMEL_SECRET_KEY = re.compile(r"[a-z0-9](?:Pass|Pwd|Sas|Key)(?:$|[A-Z_.\-])")


def _scrub_url(m: re.Match) -> str:
    scheme, rest = m.group(1), m.group(2)
    if "@" in rest or scheme.lower() not in ("http", "https"):
        return f"{scheme}://{REDACTED}"
    host = re.split(r"[/?#]", rest, maxsplit=1)[0]
    if not _HOST.fullmatch(host):
        return f"{scheme}://{REDACTED}"
    if host == rest:
        return m.group(0)
    return f"{scheme}://{host}/{REDACTED}"


def _scrub_pairs(line: str, pattern: re.Pattern, key_ok, value_ok=None) -> str:
    """Redact the value after each ``pattern`` match whose key passes ``key_ok``.

    ``value_ok``, when given, must pass too. The key is checked before the value is matched:
    an unquoted value runs to the next stop character, so matching it after every key of a
    line like ``a:a:a:…`` would be quadratic.
    """
    out: list[str] = []
    pos = 0
    for m in pattern.finditer(line):
        if m.start() < pos or not key_ok(m.group(1)):
            continue
        value = _VALUE.match(line, m.end())
        if value is None or (value_ok is not None and not value_ok(value.group(0))):
            continue
        out += [line[pos : m.end()], REDACTED]
        pos = value.end()
    out.append(line[pos:])
    return "".join(out)


def _secret_key(key: str) -> bool:
    return _SECRET_KEY.search(key) is not None or _CAMEL_SECRET_KEY.search(key) is not None


def _scrub_line(line: str) -> str:
    line = _ANSI.sub("", line)
    line = _RESTIC_URI.sub(lambda m: strip_userinfo(m.group(0)), line)
    line = _URL.sub(_scrub_url, line)
    line = _AUTH_HEADER.sub(lambda m: m.group(1) + m.group(2) + REDACTED, line)
    line = _BEARER.sub(lambda m: m.group(1) + m.group(2) + REDACTED, line)
    line = _scrub_pairs(line, _KEY_VALUE, _secret_key)
    line = _scrub_pairs(line, _FLAG, _secret_key)
    # curl -u/-U user:password: only a value holding ":" is a password.
    return _scrub_pairs(line, _USER_FLAG, lambda _key: True, lambda value: ":" in value)


def scrub_text(text: str) -> str:
    """Best-effort removal of credentials from Backrest operation text (logs, messages).

    Backrest's operation logs and ``displayMessage`` carry what ``project_hook`` keeps out
    of ``get_config``. A command hook logs the script it ran, and a failed webhook hook
    reports a Go ``url.Error`` holding the full request URL, token included. Line by line:

    - every ``http(s)://…`` URL becomes ``scheme://host[:port]/[REDACTED]``. The path,
      query, fragment and userinfo are dropped, since webhook tokens sit in the path (Discord
      ``/api/webhooks/<id>/<token>``, Telegram ``/bot<token>/…``). A URL of any other scheme
      (the Shoutrrr forms, whose host slot can be the token), a URL with an ``@`` anywhere,
      or one whose host is not a plain host becomes ``scheme://[REDACTED]``;
    - restic ``rest:``, ``s3:`` and ``rclone:`` repo URIs go through ``strip_userinfo``. An
      ``rclone:`` URI runs to the next whitespace outside quotes;
    - ``Authorization`` and ``Cookie``/``Set-Cookie`` values (as a header or a quoted JSON
      field), ``Bearer``/``Basic`` credentials, and the value of any ``key=value`` or
      ``key: value`` pair, or ``--flag value`` flag, whose key contains ``token``,
      ``secret``, ``passw``, ``credential``, ``authorization``, ``cookie``, ``requirepass``,
      ``passphrase``, or ``api``/``access``/``account``/``private`` + ``key`` (``_`` or
      ``-`` allowed between), or has ``pass``, ``pwd``, ``sas``, ``key`` or ``st_key`` as a
      whole part (separated by ``_``, ``-`` or ``.``, or camelCase: ``dbPass``), become
      ``[REDACTED]``. So does the value after ``-u``/``--user`` or ``-U``/``--proxy-user``
      when it holds a ``:`` (``curl -u user:password``).

    Terminal escape sequences (ANSI colour codes, OSC titles and links, charset selects) are
    removed from the text first.

    An unquoted value ends at whitespace, ``"``, ``'``, ``<``, ``>``, a backtick, ``&``,
    ``,`` or ``;``, so a value containing one of those keeps the part after it. A quoted
    value ends at its closing quote (a backslash-escaped quote does not close it), or at the
    end of the line.

    This is defence in depth, not a guarantee: a secret in a shape it does not know passes
    through. The control that holds by construction is not putting a secret in a hook.
    """
    return "".join(_scrub_line(line) for line in text.splitlines(keepends=True))


def project_hook(hook: dict) -> dict:
    """Project a repo or plan hook to its conditions, onError and action *name*.

    ``action`` is the name of the oneof key that is set (e.g. ``"actionHealthchecks"``).
    No field of the action body is returned: it holds commands, webhook URLs (with the
    token in the URL), Gotify tokens, Shoutrrr URLs and Telegram bot tokens.
    """
    out = _pick(hook, _HOOK_KEYS)
    action = next((k for k in hook if isinstance(k, str) and k.startswith("action")), None)
    if action is not None:
        out["action"] = action
    return out


_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _env_name(entry: str) -> str | None:
    """The variable name of a ``NAME=value`` env entry, or None to drop the entry.

    Names only. An entry with no ``=`` has no name to show and may be a bare value. A name
    that is not an env var name (``^[A-Za-z_][A-Za-z0-9_]*$``) is dropped, and so is an
    entry whose value is empty or all ``=``: that is how a bare base64 value with ``=``
    padding splits (``dGVzdA==`` would show ``dGVzdA``). An empty ``NAME=`` is
    dropped with it, an accepted over-redaction.
    """
    name, sep, value = entry.partition("=")
    if not sep or not _ENV_NAME.fullmatch(name) or not value.strip("="):
        return None
    return name


def project_repo(repo: dict) -> dict:
    """Project one repo. Never returns ``password``, ``env`` values or ``flags``."""
    out = _pick(repo, _REPO_KEYS)
    out.update(_pick_messages(repo, REPO_MESSAGES))
    uri = repo.get("uri")
    if isinstance(uri, str):
        out["uri"] = strip_userinfo(uri)
    out["envKeys"] = [n for n in map(_env_name, _strings(repo.get("env"))) if n is not None]
    out["hasPassword"] = bool(repo.get("password"))
    out["flagCount"] = len(_strings(repo.get("flags")))
    out["hooks"] = [project_hook(h) for h in _dicts(repo.get("hooks"))]
    return out


def project_plan(plan: dict) -> dict:
    """Project one plan. ``backup_flags`` is reduced to a count."""
    out = _pick(plan, _PLAN_KEYS)
    out.update(_pick_messages(plan, PLAN_MESSAGES))
    out["backupFlagCount"] = len(_strings(plan.get("backup_flags")))
    out["hooks"] = [project_hook(h) for h in _dicts(plan.get("hooks"))]
    return out


def project_auth(auth: dict) -> dict:
    """Project auth to ``disabled`` and user names. ``passwordBcrypt`` is never returned."""
    out = _pick(auth, ("disabled",))
    out["users"] = [_pick(u, ("name",)) for u in _dicts(auth.get("users"))]
    return out


def project_config(cfg: dict) -> dict:
    """Build a secret-free projection of a Backrest GetConfig response.

    Returns ``modno``, ``version``, ``instance``, projected ``repos`` and ``plans``, and
    ``auth`` reduced to ``disabled`` plus user names. The multihost ``sync`` block
    (private identity, pairing secrets) is omitted entirely, as is any key not named here.
    """
    if not isinstance(cfg, dict):
        return {}
    out = _pick(cfg, _TOP_LEVEL_KEYS)
    out["repos"] = [project_repo(r) for r in _dicts(cfg.get("repos"))]
    out["plans"] = [project_plan(p) for p in _dicts(cfg.get("plans"))]
    if isinstance(cfg.get("auth"), dict):
        out["auth"] = project_auth(cfg["auth"])
    return out
