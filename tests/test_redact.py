"""Unit tests for the allowlist projection helpers in backrest_mcp.redact (#1176)."""

from __future__ import annotations

import time

import pytest

from backrest_mcp.redact import (
    PLAN_MESSAGES,
    REPO_MESSAGES,
    project_config,
    project_hook,
    project_plan,
    project_repo,
    scrub_text,
    strip_userinfo,
    unknown_policy_keys,
)


@pytest.mark.parametrize(
    ("uri", "expected"),
    [
        ("rest:https://u:p@h/", "rest:https://h/"),
        ("s3:https://u:p@h/b", "s3:https://h/b"),
        ("https://u@h/", "https://h/"),
        ("rest:https://u:p@h:8000", "rest:https://h:8000"),
        ("rest:https://a@b:c@h/r", "rest:https://h/r"),
        ("rest:https://h/repo", "rest:https://h/repo"),
        ("/mnt/atlas/forge/backups/restic", "/mnt/atlas/forge/backups/restic"),
        ("sftp:u@h:/p", "sftp:u@h:/p"),
        ("rclone:myremote:bucket/path", "rclone:myremote:bucket/path"),
        ("s3:s3.amazonaws.com/bucket", "s3:s3.amazonaws.com/bucket"),
        ("rclone::s3,access_key_id=A,secret_access_key=S:bucket", "rclone:[REDACTED]"),
        ("/mnt/odd=path", "[REDACTED]"),
        ("rest:https://h/repo?token=T", "rest:https://h/repo?[REDACTED]"),
        ("rest:https://u:p@h/repo#frag", "rest:https://h/repo?[REDACTED]"),
        ("https://u:p@[::1]:8000/r", "https://[::1]:8000/r"),
        ("", ""),
    ],
)
def test_strip_userinfo(uri, expected):
    assert strip_userinfo(uri) == expected


@pytest.mark.parametrize(
    "uri",
    [
        "rest:https://u:pa/ss@h/repo",
        # audit F-01: '?' or '#' inside the password must not cut the userinfo short
        "rest:https://user:SECRETa?b@host:8000/repo",
        "rest:https://user:SECRETa#b@host/repo",
        "rest:https://user:SEC/RET?x@host/repo",
        # '@' in the path is indistinguishable from one in a password: over-redact
        "rest:https://u:p@h/a@b",
    ],
)
def test_strip_userinfo_ambiguous_boundary_fails_safe(uri):
    """An unencoded '/', '?' or '#' before the last '@' makes the boundary ambiguous."""
    out = strip_userinfo(uri)
    assert out == uri.split("://", 1)[0] + "://[REDACTED]"
    assert "SECRET" not in out and "SEC" not in out


def test_project_config_tolerates_empty_and_malformed_input():
    assert project_config({}) == {"repos": [], "plans": []}
    assert project_config(None) == {}  # type: ignore[arg-type]
    assert project_config({"repos": ["x", None], "plans": "nope", "auth": "nope"}) == {
        "repos": [],
        "plans": [],
    }


def test_env_entry_without_equals_is_dropped():
    """A bare env entry has no name to show and may be a value."""
    out = project_repo({"id": "r", "env": ["NAME=v", "barevalue-secret"]})
    assert out["envKeys"] == ["NAME"]
    assert "barevalue-secret" not in repr(out)


def test_repo_without_password_reports_false():
    assert project_repo({"id": "r"})["hasPassword"] is False


def test_hook_without_action_has_no_action_key():
    assert project_hook({"conditions": ["CONDITION_ANY_ERROR"]}) == {
        "conditions": ["CONDITION_ANY_ERROR"]
    }


def test_projection_does_not_alias_input():
    """The result is a new structure: mutating it must not touch the raw config."""
    cfg = {"plans": [{"id": "p", "paths": ["/a"]}]}
    out = project_config(cfg)
    out["plans"][0]["paths"].append("/b")
    assert cfg["plans"][0]["paths"] == ["/a"]


# ---------------------------------------------------------------------------
# F-04: nested policy messages are projected through pinned key allowlists
# ---------------------------------------------------------------------------

# Field JSON names from Backrest v1.13.0 proto/v1/config.proto, written out by hand so a
# change to redact.py's allowlists has to change this table too.
_SCHEDULE = {"disabled", "cron", "maxFrequencyDays", "maxFrequencyHours", "clock"}
_RETENTION = {"policyKeepLastN", "policyTimeBucketed", "policyKeepAll"}
_TIME_BUCKETED = {"hourly", "daily", "weekly", "monthly", "yearly", "keepLastN"}
_PINNED = {
    "prunePolicy": {"schedule", "maxUnusedBytes", "maxUnusedPercent"},
    "checkPolicy": {"schedule", "structureOnly", "readDataSubsetPercent"},
    "forgetPolicy": {"schedule", "retention"},
    "commandPrefix": {"ioNice", "cpuNice"},
    "schedule": _SCHEDULE,
    "retention": _RETENTION,
}


def test_nested_message_field_names_are_pinned():
    specs = {**REPO_MESSAGES, **PLAN_MESSAGES}
    assert set(specs) == set(_PINNED)
    for name, fields in _PINNED.items():
        assert set(specs[name]) == fields, name
    for name in ("prunePolicy", "checkPolicy", "forgetPolicy"):
        assert set(REPO_MESSAGES[name]["schedule"]) == _SCHEDULE
    assert set(REPO_MESSAGES["forgetPolicy"]["retention"]) == _RETENTION
    assert set(PLAN_MESSAGES["retention"]["policyTimeBucketed"]) == _TIME_BUCKETED


def _repo_with_unknown_subfields():
    return {
        "id": "r",
        "prunePolicy": {
            "schedule": {"cron": "0 3 * * 0", "futureSched": "LEAKCANARY-a"},
            "maxUnusedPercent": 10,
            "futurePrune": "LEAKCANARY-b",
        },
        "checkPolicy": {"readDataSubsetPercent": 5.0, "futureCheck": {"x": "LEAKCANARY-c"}},
        "forgetPolicy": {
            "schedule": {"maxFrequencyDays": 7},
            "retention": {"policyTimeBucketed": {"daily": 7, "futureBucket": "LEAKCANARY-d"}},
        },
        "commandPrefix": {"ioNice": "IO_IDLE", "futurePrefix": "LEAKCANARY-e"},
    }


def test_unknown_nested_repo_fields_are_dropped():
    out = project_repo(_repo_with_unknown_subfields())
    assert "LEAKCANARY" not in repr(out)
    assert out["prunePolicy"] == {"schedule": {"cron": "0 3 * * 0"}, "maxUnusedPercent": 10}
    assert out["checkPolicy"] == {"readDataSubsetPercent": 5.0}
    assert out["forgetPolicy"] == {
        "schedule": {"maxFrequencyDays": 7},
        "retention": {"policyTimeBucketed": {"daily": 7}},
    }
    assert out["commandPrefix"] == {"ioNice": "IO_IDLE"}


def test_unknown_nested_plan_fields_are_dropped():
    out = project_plan(
        {
            "id": "p",
            "schedule": {"maxFrequencyHours": 6, "clock": "CLOCK_UTC", "x": "LEAKCANARY-f"},
            "retention": {"policyKeepLastN": 30, "y": "LEAKCANARY-g"},
        }
    )
    assert "LEAKCANARY" not in repr(out)
    assert out["schedule"] == {"maxFrequencyHours": 6, "clock": "CLOCK_UTC"}
    assert out["retention"] == {"policyKeepLastN": 30}


def test_non_scalar_in_a_scalar_slot_is_dropped():
    """A known name whose value turned into a message or list is not copied whole."""
    out = project_plan(
        {
            "id": "p",
            "schedule": {"cron": {"expr": "LEAKCANARY-h"}, "clock": ["LEAKCANARY-i"]},
            "retention": "LEAKCANARY-j",
        }
    )
    assert "LEAKCANARY" not in repr(out)
    assert out["schedule"] == {}
    assert out["retention"] == {}


def test_unknown_policy_keys_reports_names_not_values():
    cfg = {"repos": [_repo_with_unknown_subfields()], "plans": [{"schedule": {"z": "LEAKCANARY"}}]}
    found = unknown_policy_keys(cfg)
    assert sorted(found) == [
        "plans[0].schedule.z",
        "repos[0].checkPolicy.futureCheck",
        "repos[0].commandPrefix.futurePrefix",
        "repos[0].forgetPolicy.retention.policyTimeBucketed.futureBucket",
        "repos[0].prunePolicy.futurePrune",
        "repos[0].prunePolicy.schedule.futureSched",
    ]
    assert "LEAKCANARY" not in repr(found)
    assert unknown_policy_keys(None) == []
    assert unknown_policy_keys({"repos": [{"prunePolicy": {"maxUnusedPercent": 1}}]}) == []


# ---------------------------------------------------------------------------
# strip_userinfo: the URL branch comes from an allowlist, not from where "://" appears
# ---------------------------------------------------------------------------

_MINIO = (
    "rclone::s3,provider=Minio,access_key_id=AKID,secret_access_key=SK,"
    "endpoint='https://minio.lan:9000':bucket"
)


@pytest.mark.parametrize(
    ("uri", "expected"),
    [
        (_MINIO, "rclone:[REDACTED]"),
        ("rclone::webdav,url='https://h/',user=u,pass=P:p", "rclone:[REDACTED]"),
        ("rclone::s3,endpoint=https://h,secret_access_key=K:bucket", "rclone:[REDACTED]"),
        # an rclone: URI with URL userinfo and no "=" is still redacted
        ("rclone:remote:https://u:p@h/x", "rclone:[REDACTED]"),
        ("rclone:remote:u:p@h/x", "rclone:[REDACTED]"),
        ("rclone:remote:s3:http://u:p@minio:9000/b", "rclone:[REDACTED]"),
        ("rclone:remote:path/to/repo", "rclone:remote:path/to/repo"),
        # "://" behind a prefix that is not on the allowlist is ambiguous
        ("foo:bar=1,x://y", "foo:[REDACTED]"),
        ("foo:x://u:p@h/", "foo:[REDACTED]"),
        ("ftp://u:p@h/", "ftp:[REDACTED]"),
        ("rest:ftp://u:p@h/", "rest:[REDACTED]"),
        ("/odd/path://x", "[REDACTED]"),
        # restic's URL forms stay on the URL branch
        ("sftp://user@[::1]:2222//srv/restic-repo", "sftp://[::1]:2222//srv/restic-repo"),
        ("s3:http://u:p@minio:9000/b", "s3:http://minio:9000/b"),
        ("http://h/r", "http://h/r"),
    ],
)
def test_strip_userinfo_branch_comes_from_the_allowlist(uri, expected):
    out = strip_userinfo(uri)
    assert out == expected
    for secret in ("AKID", "SK", "P:p", "=K", "u:p"):
        assert secret not in out


def test_project_config_redacts_an_rclone_uri_with_a_url_parameter():
    uri = _MINIO.replace("AKID", "LEAKCANARY-akid").replace("=SK", "=LEAKCANARY-sk")
    out = project_config({"repos": [{"id": "r", "uri": uri}]})
    assert "LEAKCANARY" not in repr(out)
    assert out["repos"][0]["uri"] == "rclone:[REDACTED]"


def test_env_keys_are_env_var_names_only():
    """A bare base64 value with '=' padding must not show as its own prefix."""
    out = project_repo({"id": "r", "env": ["AWS_KEY=v", "dGVzdA==", "B=1", "a-b=1", "C="]})
    assert out["envKeys"] == ["AWS_KEY", "B"]
    assert "dGVzdA" not in repr(out)


# ---------------------------------------------------------------------------
# scrub_text removes URLs and credentials from operation text
# ---------------------------------------------------------------------------


# Kept out of the literal so secret scanners' curl rules do not read the row as a credential.
_CURL = "curl"


@pytest.mark.parametrize(
    ("text", "kept"),
    [
        ('Post "https://discord.com/api/webhooks/123/SECRET": dial tcp', "https://discord.com/"),
        ("curl -H 'X-Token: SECRET' https://h/hook?k=SECRET", "X-Token: [REDACTED]"),
        ("https://api.telegram.org/botSECRET/sendMessage", "https://api.telegram.org/"),
        ("https://hooks.slack.com/services/T/B/SECRET", "https://hooks.slack.com/"),
        ("telegram://SECRET@telegram?chats=1", "telegram://[REDACTED]"),
        ("gotify://gotify.lan/SECRET", "gotify://[REDACTED]"),
        ("pushbullet://SECRET/device", "pushbullet://[REDACTED]"),
        ("ifttt://SECRET/?events=backup", "ifttt://[REDACTED]"),
        ("Cookie: session=SECRET", "Cookie: [REDACTED]"),
        ("set-cookie: sid=SECRET; Path=/", "set-cookie: [REDACTED]"),
        ("https://u:SECRET@h/x", "https://[REDACTED]"),
        ("https://u:SE/CRET@h/x", "https://[REDACTED]"),
        ("https://h,SECRET/x", "https://[REDACTED]"),
        ("https://h(SECRET)", "https://[REDACTED]"),
        ("Authorization: Bearer SECRET", "Authorization: [REDACTED]"),
        ("header bearer SECRET", "bearer [REDACTED]"),
        ("password=SECRET user=bob", "user=bob"),
        ('{"api_key": "SECRET", "id": 1}', '"id": 1'),
        ("B2_ACCOUNT_KEY=x RESTIC_PASSWORD=SECRET", "RESTIC_PASSWORD=[REDACTED]"),
        ("B2_ACCOUNT_KEY=SECRET", "B2_ACCOUNT_KEY=[REDACTED]"),
        ("AZURE_ACCOUNT_KEY: SECRET", "AZURE_ACCOUNT_KEY: [REDACTED]"),
        ("private-key=SECRET", "private-key=[REDACTED]"),
        ("credentials=SECRET", "credentials=[REDACTED]"),
        ("repo rest:https://u:SECRET@h:8000/r opened", "rest:https://h:8000/[REDACTED]"),
        ("rclone::webdav,url='https://h/',user=u,pass=SECRET:p", "rclone:[REDACTED]"),
        # pass, pwd, sas and st_key as a whole part of the key
        ("pass=SECRET", "pass=[REDACTED]"),
        ("RCLONE_CONFIG_REMOTE_PASS=SECRET x=1", "x=1"),
        ("requirepass=SECRET", "requirepass=[REDACTED]"),
        ("MYSQL_PWD=SECRET", "MYSQL_PWD=[REDACTED]"),
        ("ST_KEY=SECRET", "ST_KEY=[REDACTED]"),
        ("AZURE_ACCOUNT_SAS=SECRET", "AZURE_ACCOUNT_SAS=[REDACTED]"),
        # a credential-named flag with its value after whitespace
        ("restic --token SECRET snapshots", "--token [REDACTED] snapshots"),
        ("tool --password 'SECRET VALUE' -v", "--password [REDACTED] -v"),
        ("tool --pass SECRET", "--pass [REDACTED]"),
        # curl -u user:password
        (f"{_CURL} -u bob:SECRET https://h/x", f"{_CURL} -u [REDACTED] https://h/"),
        (f"{_CURL} --user=bob:SECRET https://h/x", "--user=[REDACTED]"),
        (f"{_CURL} --user 'bob:SECRET' https://h/x", "--user [REDACTED]"),
        # JSON-quoted Cookie and non-Bearer Authorization values
        ('{"Cookie": "sid=SECRET", "id": 1}', '"id": 1'),
        ('{"Authorization": "token SECRET", "id": 1}', '"id": 1'),
        ("{'authorization': 'Token SECRET'}", "'authorization': [REDACTED]"),
        # a backslash-escaped quote does not end a quoted value
        ('password="ab\\"SECRET" x=1', "x=1"),
        ("password='ab\\'SECRET' x=1", "x=1"),
        # a quoted rclone parameter keeps its spaces inside the URI
        ("rclone::s3,secret_access_key='a SECRET':bucket done", "rclone:[REDACTED] done"),
        ('rclone::s3,secret_access_key="a SECRET":bucket', "rclone:[REDACTED]"),
        ("rclone::s3,secret_access_key='SECRET unterminated", "rclone:[REDACTED]"),
        # key as a whole part: rclone backend keys and Gotify's header
        ("rclone --b2-key SECRET ls", "--b2-key [REDACTED] ls"),
        ("RCLONE_B2_KEY=SECRET x=1", "x=1"),
        ("RCLONE_CONFIG_REMOTE_KEY=SECRET", "RCLONE_CONFIG_REMOTE_KEY=[REDACTED]"),
        ("rclone --azureblob-key=SECRET ls", "--azureblob-key=[REDACTED] ls"),
        ("rclone --sftp-key-pem SECRET ls", "--sftp-key-pem [REDACTED] ls"),
        ("curl -H 'X-Gotify-Key: SECRET' https://h/message", "X-Gotify-Key: [REDACTED]"),
        # passphrase anywhere in the key, and camelCase parts
        ("BORG_PASSPHRASE=SECRET", "BORG_PASSPHRASE=[REDACTED]"),
        ("PASSPHRASE=SECRET", "PASSPHRASE=[REDACTED]"),
        ('{"passphrase": "SECRET", "id": 1}', '"id": 1'),
        ('{"dbPass": "SECRET", "id": 1}', '"id": 1'),
        ('{"sftpKey": "SECRET", "id": 1}', '"id": 1'),
        # curl's proxy credentials
        ("curl --proxy-user bob:SECRET https://h/x", "--proxy-user [REDACTED]"),
        ("curl -U bob:SECRET https://h/x", "-U [REDACTED]"),
    ],
)
def test_scrub_text_removes_the_secret(text, kept):
    out = scrub_text(text)
    assert "SECRET" not in out
    assert kept in out


@pytest.mark.parametrize(
    "line",
    [
        "Files:         10 new,     2 changed,  3 unmodified\n",
        "Added to the repository: 1.234 MiB (512.000 KiB stored)\n",
        "snapshot 1a2b3c4d saved at 2026-12-25 12:30:45\n",
        "/home/user/docs/token expired.txt\n",
        "repository opened (version 2, compression level auto)\n",
        "https://h\n",
        "token=, none set\n",
        "passive=1 compass=2 bypass=3 passport=4\n",
        "curl -u bob https://h\n",
        "keyboard=us monkey=1 keys=3 turnkey=4 hotkeyboard=5\n",
        "sortKeys=1 dbPassive=2 monkeyKey9=3\n",
        "curl -U bob https://h\n",
        "",
    ],
)
def test_scrub_text_leaves_ordinary_restic_output_alone(line):
    assert scrub_text(line) == line


def test_scrub_text_drops_escape_sequences_and_keeps_the_text():
    assert scrub_text("\x1b[31merror\x1b[0m: \x1b(Bdone\x1b]0;t\x07!\n") == "error: done!\n"


def test_scrub_text_keeps_line_structure():
    text = "a\npassword=SECRET\r\nb"
    assert scrub_text(text) == "a\npassword=[REDACTED]\r\nb"


@pytest.mark.parametrize(
    "line",
    [
        "a" * 200_000,
        "token=" * 40_000,
        "a:" * 100_000,
        "bearer " * 30_000,
        "h://" * 50_000,
        "a=" * 100_000,
        "token='" * 30_000,
        'k="' * 60_000,
        "x" * 31 + "://" * 50_000,
        "--token " * 30_000,
        "-u " * 60_000,
        "-u a:" * 40_000,
        'password="' + "\\" * 200_000,
        "rclone:" + "'" * 200_000,
        "rclone:" + "'a" * 100_000,
        "rclone:'" + "a" * 200_000,
        "x_pass=" * 30_000,
        "\x1b[" * 60_000,
        "\x1b[31m" * 30_000,
        "\x1b]" * 60_000,
        "\x1b(" * 60_000,
        "\x1b[" + "1;" * 100_000,
        "x_key " * 30_000,
        "-U a:" * 40_000,
    ],
)
def test_scrub_text_is_linear_on_a_long_line(line):
    """ReDoS: a 200 kB line must not backtrack. The bound is generous on purpose."""
    t0 = time.perf_counter()
    scrub_text(line)
    assert time.perf_counter() - t0 < 2.0


_ANSI = "\x1b[31m"


@pytest.mark.parametrize(
    "text",
    [
        # nothing glued in front of a secret, and no enclosing pair, may hide it
        f"{_ANSI}rclone::webdav,url='https://h/',user=u,pass=SECRET:p",
        f"{_ANSI}https://discord.com/api/webhooks/1/SECRET",
        f"{_ANSI}Bearer SECRET",
        f"{_ANSI}Authorization: Basic SECRET",
        f"{_ANSI}password=SECRET",
        # an escape sequence ends in a letter; it must not shield a flag or whole-part key
        f"{_ANSI}--token SECRET",
        "\x1b[0m--password SECRET",
        f"{_ANSI}-u bob:SECRET",
        f"{_ANSI}pass=SECRET",
        f"{_ANSI}--b2-key SECRET",
        "\x1b[1;31mkey=SECRET",
        "\x1b(B--token SECRET",
        "\x1bM--token SECRET",
        "\x9b31m--token SECRET",
        "\x1b]0;title\x07--token SECRET",
        "\x1b]8;;https://h/\x1b\\pass=SECRET",
        "\x1b]0;--token SECRET",
        "x" * 40 + "https://discord.com/api/webhooks/1/SECRET",
        "error:rest:https://u:SECRET@h/r",
        "xAuthorization: SECRET",
        "x" * 300 + "_password=SECRET",
        "wget --header='X-Token: SECRET' https://h/",
        'opts="--token=SECRET --v"',
        "a=b,api-key=SECRET",
        'password="' + "SECRET " * 300 + '"',
        "password='SECRET unterminated",
    ],
)
def test_scrub_text_catches_glued_and_nested_secrets(text):
    assert "SECRET" not in scrub_text(text)
