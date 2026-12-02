"""Pytest plugin used only by the offline stress runner, after each Local workload."""

import psutil
import pytest

from kblast.local.models import JOBS, STAGING, Dataset, Manifest, Role
from kblast.local.sequences import SequenceReader


@pytest.fixture(autouse=True)
def check_finished_cycle(local_home, tmp_path):
    owner = psutil.Process()
    initial = set(owner.children(recursive=True))
    yield
    remaining = set(owner.children(recursive=True)) - initial
    assert not remaining, f"Local workload left owned processes: {remaining}"
    for directory in tmp_path.rglob("*"):
        if directory.is_dir() and directory.name.lower() in {JOBS.lower(), STAGING.lower()}:
            assert not list(directory.iterdir()), f"Local workspaces remain under {directory}"
    for role in Role:
        folder = local_home / role.folder
        for item in folder.iterdir() if folder.is_dir() else ():
            manifest = Manifest.read(item)
            assert manifest.id == item.name and manifest.role is role
            with SequenceReader(Dataset(item, manifest)) as reader:
                assert reader.count() == manifest.sequence_count
                total = 0
                for entry in reader.each():
                    residues = reader.sequence(entry)
                    assert len(residues) == entry.length
                    total += entry.length
                assert total == manifest.total_length
            if role is Role.DATABASE:
                suffix = manifest.molecule.db_type[0] + "in"
                assert any(index.stat().st_size for index in item.glob(f"db.*{suffix}"))
