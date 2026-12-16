"""Rollback artifacts must include the gate's configuration and current graph."""

import io
import tarfile
from pathlib import Path

from tools import assemble_rollback_release as rollback


def test_rollback_preserves_old_application_and_packages_current_startup_contract(
    tmp_path, monkeypatch
):
    source = tmp_path / "source" / "backend"
    for relative in rollback.COMPAT_FILES:
        path = source / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"apiPort":8066}' if path.suffix == ".json" else "# current gate\n")
    versions = source / "alembic" / "versions"
    versions.mkdir(parents=True)
    (versions / "0017_parent.py").write_text("revision='0017'\ndown_revision=None\n")
    (versions / "0018_lifecycle.py").write_text("revision='0018'\ndown_revision='0017'\n")
    monkeypatch.setattr(rollback, "BACKEND", source)

    def git(*args):
        if args[0] == "rev-parse":
            return "a" * 40
        archive = Path(args[args.index("--output") + 1])
        with tarfile.open(archive, "w") as bundle:
            content = b"# original account model\n"
            item = tarfile.TarInfo("backend/app/models.py")
            item.size = len(content)
            bundle.addfile(item, io.BytesIO(content))
        return ""

    monkeypatch.setattr(rollback, "_git", git)
    output = rollback.assemble("previous", tmp_path / "rollback")
    assert (output / "app/models.py").read_text() == "# original account model\n"
    assert (output / "app/local-services.json").read_text() == '{"apiPort":8066}'
    assert (output / "alembic/versions/0018_lifecycle.py").is_file()
    assert "Keep revision 0018 installed" in (output / "ROLLBACK_RELEASE.md").read_text()
