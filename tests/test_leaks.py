from virtudoc.cli import main
from virtudoc.config import Config
from virtudoc.leaks import PATTERNS, Finding, active_patterns, mask, scan_text

AWS_KEY = "AKIAIOSFODNN7EXAMPLE"
JWT = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
    ".eyJzdWIiOiIxMjM0NTY3ODkwIn0"
    ".dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"
)


def _docs(tmp_path, layout: dict[str, str]):
    docs = tmp_path / "docs"
    docs.mkdir()
    for name, content in layout.items():
        target = docs / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    return docs


def _add(docs, capsys) -> str:
    assert main(["add", str(docs), "--name", "demo"]) == 0
    return capsys.readouterr().out


def test_doctor_leaks_reports_masked_secrets_only(home, tmp_path, capsys):
    docs = _docs(
        tmp_path,
        {
            "secret.md": (
                f"# Credentials\n\nAWS key {AWS_KEY}\n\n"
                f"JWT {JWT}\n\nThe quick brown fox jumps over the lazy dog.\n"
            )
        },
    )
    _add(docs, capsys)

    assert main(["doctor", "--leaks"]) == 0
    out = capsys.readouterr().out
    assert "possible secret (aws_access_key_id)" in out
    assert "possible secret (jwt)" in out
    assert "AKIAIOSFODNN..." in out
    assert "eyJhbGciOiJI..." in out
    assert AWS_KEY not in out
    assert JWT not in out
    assert "quick brown fox" not in out
    assert "secret.md" in out


def test_doctor_leaks_findings_need_strict_for_nonzero_exit(home, tmp_path, capsys):
    docs = _docs(tmp_path, {"secret.md": f"# Keys\n\n{AWS_KEY}\n"})
    _add(docs, capsys)

    assert main(["doctor", "--leaks"]) == 0
    assert main(["doctor", "--leaks", "--strict"]) == 1


def test_doctor_without_leaks_flag_does_not_scan(home, tmp_path, capsys):
    docs = _docs(tmp_path, {"secret.md": f"# Keys\n\n{AWS_KEY}\n"})
    _add(docs, capsys)

    assert main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "leaks:" not in out
    assert "possible secret" not in out


def test_placeholders_produce_no_finding(home, tmp_path, capsys):
    docs = _docs(
        tmp_path,
        {
            "config.md": (
                "# Config\n\n"
                "token = ${VAULT_TOKEN}\n\n"
                "password = <your-password>\n\n"
                "api_key = changeme\n"
            )
        },
    )
    _add(docs, capsys)

    assert main(["doctor", "--leaks"]) == 0
    out = capsys.readouterr().out
    assert "no secrets found in the indexed chunks" in out
    assert "possible secret" not in out


def test_extra_patterns_and_disabled_config(home, tmp_path, capsys):
    home.mkdir(parents=True)
    (home / "config.toml").write_text(
        '[leaks]\nextra_patterns = "INTERNAL-[0-9]{4}"\ndisabled = "jwt"\n',
        encoding="utf-8",
    )
    docs = _docs(tmp_path, {"secret.md": f"# Keys\n\nINTERNAL-1234\n\n{JWT}\n"})
    _add(docs, capsys)

    assert main(["doctor", "--leaks"]) == 0
    out = capsys.readouterr().out
    assert "extra:INTERNAL-[0-9]{4}" in out
    assert "possible secret (jwt)" not in out


def test_virtudocignore_excludes_file_from_the_index(home, tmp_path, capsys):
    docs = _docs(
        tmp_path,
        {
            ".virtudocignore": "private.md\n# ignore drafts too\ndrafts/\n",
            "visible.md": "# Visible\n\nneedle alpha\n",
            "private.md": "# Private\n\nneedle beta\n",
            "drafts/plan.md": "# Draft\n\nneedle gamma\n",
        },
    )
    out = _add(docs, capsys)
    assert "using ignore rules from" in out
    assert ".virtudocignore" in out

    assert main(["search", "needle"]) == 0
    out = capsys.readouterr().out
    assert "needle alpha" in out
    assert "needle beta" not in out
    assert "needle gamma" not in out


def test_each_builtin_pattern_detects_its_shape():
    samples = {
        "aws_access_key_id": AWS_KEY,
        "aws_secret_access_key": "aws_secret_access_key = " + "A" * 40,
        "authorization_header": "Authorization: Bearer abcdefgh12345678",
        "bearer_token": "Bearer abcdefghij1234567890",
        "secret_assignment": "password = hunter2hunter2",
        "jwt": JWT,
        "pem_private_key": "-----BEGIN RSA PRIVATE KEY-----",
        "github_token": "ghp_" + "a" * 36,
        "slack_token": "xoxb-" + "1" * 12,
        "google_api_key": "AIza" + "a" * 35,
        "connection_string": "postgres://user:s3cr3tpass@localhost/db",
    }
    assert set(samples) == set(PATTERNS)
    for name, text in samples.items():
        findings = scan_text(text, PATTERNS)
        assert name in {finding.pattern for finding in findings}, name


def test_extra_pattern_compiles_and_disabled_applies():
    cfg = Config()
    cfg.values["leaks.extra_patterns"] = "INTERNAL-[0-9]{4}"
    cfg.values["leaks.disabled"] = "jwt, google_api_key"
    patterns = active_patterns(cfg)
    assert "jwt" not in patterns
    assert "google_api_key" not in patterns
    assert "extra:INTERNAL-[0-9]{4}" in patterns
    assert [f.pattern for f in scan_text("INTERNAL-1234", patterns)] == ["extra:INTERNAL-[0-9]{4}"]


def test_mask_never_reveals_the_full_value():
    assert mask(AWS_KEY) == "AKIAIOSFODNN..."
    assert mask("short") != "short"
    assert "curt" not in mask("curt")
    assert mask("abcd") == "ab..."


def test_scan_text_deduplicates_repeated_matches():
    findings = scan_text(f"{AWS_KEY} and {AWS_KEY}", PATTERNS, "local/demo", "a.md")
    assert findings == [Finding("local/demo", "a.md", "aws_access_key_id", "AKIAIOSFODNN...")]
