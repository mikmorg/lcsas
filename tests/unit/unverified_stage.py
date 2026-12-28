"""The arguments that stage a repository with no ``password_file``.

Most tests stage from a made-up mirror no rustic wrote, so no password
opens it: they pass the owner's per-run opt-out (#1302), where they set
``allow_unverified_repo_format = true`` in lcsas.toml before.
"""

ALLOW = "--allow-unverified-repo-format"

#: ``main([..., *STAGE, ...])``
STAGE = ("stage", ALLOW)


def with_password_files(cfg, tmp_path) -> None:
    """Give each ``[repos.*]`` table of *cfg* that has none a password
    file, which ``config check`` always asks for."""
    pw = tmp_path / "config-check.pw"
    pw.write_text("a password for config check only\n")
    pw.chmod(0o600)
    lines = cfg.read_text().splitlines()
    out = []
    for i, line in enumerate(lines):
        out.append(line)
        if line.startswith("mirror_path = "):
            table = []
            for later in lines[i + 1:]:
                if later.startswith("["):
                    break
                table.append(later)
            if not any(x.startswith("password_file") for x in table):
                out.append(f'password_file = "{pw}"')
    cfg.write_text("\n".join(out) + "\n")
