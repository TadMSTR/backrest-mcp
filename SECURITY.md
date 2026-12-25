# Security Policy

## Reporting a Vulnerability

**Please do not open a public GitHub issue for security vulnerabilities.**

To report a vulnerability, use one of these channels:

- **GitHub private disclosure:** Use the [Security tab](https://github.com/TadMSTR/backrest-mcp/security/advisories/new) to submit a private advisory.
- **Email:** Send a description to `security.i9v75@8alias.com` with the subject line `[backrest-mcp] Security Report`.

Include as much detail as possible: the affected component, steps to reproduce, and potential impact.

## Scope

**In scope:**

- SSRF via the Backrest endpoint configuration
- Injection in backup job names, paths, or restore target arguments passed to Backrest
- Information disclosure through backup status responses exposing file paths or credentials
- Dependency vulnerabilities with a plausible exploitation path in backrest-mcp's usage

**Out of scope:**

- Vulnerabilities in the host system, underlying services, or MCP transport layer
- Issues that require attacker control of configuration environment variables
  (operator-controlled trust boundaries, not input attack surfaces)
- Theoretical weaknesses without a realistic attack path against the MCP tool surface

## What the read tools redact

`get_config`, `list_plans`, `find_plan_for_path` and `get_backup_freshness` return an
allowlist projection of the Backrest config: repo passwords, env values, restic flags and
hook commands and targets are never returned (see the README, *get_config output*).

`get_logs` and `get_operations` relay operation text that Backrest and restic wrote, so they
cannot be allowlisted. They scrub URLs and credential-shaped values from it before returning
it (README, *Operation text*), and mark it untrusted with a `content_trust` field. That
scrubbing is best-effort: a secret in a shape it does not recognise passes through, and an
unquoted secret value that contains whitespace, `"`, `'`, `<`, `>`, a backtick, `&`, `,` or `;`
keeps the part after that character (README, *Operation text*, has the exact rules, including
quoted values and `rclone:` URIs). Do not
put secrets in hook commands; a report that the scrubber misses a common credential shape is
in scope.

## Response Expectations

| Stage | Timeline |
|-------|----------|
| Acknowledgement | Within 3 business days |
| Initial assessment | Within 7 business days |
| Fix or remediation plan | Within 30 days for critical/high; 60 days for medium/low |

This is a personal project maintained by one developer. Response times are best-effort.
If you haven't heard back within 3 business days, a follow-up email is welcome.

## Disclosure

Coordinated disclosure is preferred. Please allow time for a fix to be released before
public disclosure. The CHANGELOG documents remediated findings at an appropriate level
of detail after each release.
