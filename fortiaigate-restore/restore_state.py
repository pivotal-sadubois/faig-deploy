"""Private restore state shared by checkouts. No cloud calls or third-party imports."""
import filecmp
import hashlib
import os
from pathlib import Path
import shutil
import tempfile


ROOT = Path(__file__).resolve().parent
DEMO_PLAN = ROOT / 'demo-tenants-plan.yaml'
LEGACY_PLAN = ROOT / 'legacy' / 'fortiaigate-config.yaml'
DEMO_KEYS = 'demo-created-credentials.json'
LEGACY_KEYS = 'created-virtual-keys.json'


def private_directory(path):
    if path.is_symlink():
        raise OSError(f'Refusing symbolic link at {path}')
    path.mkdir(mode=0o700, exist_ok=True)
    path.chmod(0o700)


def state_file(plan, *, legacy=False, write=False):
    """The bundled plans have stable paths. Custom plans get separate namespaces."""
    plan = Path(plan).resolve()
    name = LEGACY_KEYS if legacy else DEMO_KEYS
    folder = Path.home() / '.faig' / 'restore'
    bundled = LEGACY_PLAN if legacy else DEMO_PLAN
    directories = [folder.parent, folder]
    if plan != bundled:
        key = hashlib.sha256(os.fsencode(plan)).hexdigest()
        folder = folder / 'plans' / key
        directories.extend([folder.parent, folder])
    for directory in directories:
        if directory.is_symlink():
            raise OSError(f'Refusing symbolic link at {directory}')
        if write:
            private_directory(directory)
    target = folder / name
    if target.is_symlink():
        raise OSError(f'Refusing symbolic link at {target}')
    previous = plan.with_name(name)
    if plan != bundled and plan.parent == bundled.parent:
        previous = target
    if previous != target and previous.exists():
        if plan == bundled:
            raise OSError('Run .venv/bin/python restore_state.py --migrate in fortiaigate-restore first.')
        raise OSError(f'Check existing custom credentials at {previous} before moving them privately to {target}.')
    if write and target.exists():
        target.chmod(0o600)
    return target


def migrate(root=ROOT):
    """Preflight every destination, then verify every copy before removing sources."""
    source = Path(root)
    target = Path.home() / '.faig' / 'restore'
    for folder in (target.parent, target, target / 'backups'):
        private_directory(folder)
    if (source / 'backups').is_symlink() or (source / 'legacy').is_symlink():
        raise OSError('Unexpected symbolic link in restore source')
    pairs = [(source / DEMO_KEYS, target / DEMO_KEYS),
             (source / 'legacy' / LEGACY_KEYS, target / LEGACY_KEYS)]
    for pattern in ('backups/*', 'demo-created-credentials-before-reinstall-*.json',
                    'provider-endpoint-before-*.json', 'gateway-cors-before.json'):
        pairs.extend((p, target / 'backups' / p.name) for p in source.glob(pattern))
    pairs = [(src, dst) for src, dst in pairs if src.exists() or src.is_symlink()]
    if len({dst for _, dst in pairs}) != len(pairs):
        raise OSError('Multiple source files have the same backup name')
    for src, dst in pairs:
        if src.is_symlink() or not src.is_file() or dst.is_symlink():
            raise OSError(f'Unexpected file type for {src.name}')
        if dst.exists() and (not dst.is_file() or not filecmp.cmp(src, dst, shallow=False)):
            raise FileExistsError(f'Conflicting restore state at {dst}. Both copies preserved.')
    for src, dst in pairs:
        if not dst.exists():
            with tempfile.NamedTemporaryFile(dir=dst.parent, delete=False) as tmp:
                try:
                    with src.open('rb') as stream:
                        shutil.copyfileobj(stream, tmp)
                    tmp.flush()
                    os.fsync(tmp.fileno())
                    os.link(tmp.name, dst)  # An existing target is never replaced.
                finally:
                    os.unlink(tmp.name)
        dst.chmod(0o600)
    if any(not filecmp.cmp(src, dst, shallow=False) for src, dst in pairs):
        raise OSError('Restore file verification failed. Original files preserved.')
    for src, _ in pairs:
        src.unlink()
    old = source / 'backups'
    if old.is_dir() and not any(old.iterdir()):
        old.rmdir()
    return len(pairs)


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--migrate', action='store_true', required=True,
                        help='Move existing local keys and backups to ~/.faig/restore')
    parser.parse_args()
    try:
        count = migrate()
    except OSError as error:
        raise SystemExit(f'Cannot migrate restore files. {error}') from None
    if count:
        print(f' ▪ Migrated {count} verified files to ~/.faig/restore')
