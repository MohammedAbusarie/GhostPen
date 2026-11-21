"""CT-04: configuration is data, reloadable without a restart."""

from __future__ import annotations

from pathlib import Path

import yaml

from aesp.batch.planner import BatchPlanner
from aesp.core.config import ConfigStore
from aesp.core.db import Database
from aesp.core.models import Passage
from aesp.providers import ProviderRegistry

REPO = Path(__file__).resolve().parents[1]


def _config_dir(tmp_path: Path, max_words: int) -> Path:
    dir_ = tmp_path / "config"
    (dir_ / "providers").mkdir(parents=True)
    row = {
        "id": "reload.target",
        "kind": "mock",
        "config": {"strategy": "identity"},
        "capabilities": {"max_words_per_request": max_words, "max_items_per_request": 50},
    }
    (dir_ / "providers" / "target.yaml").write_text(yaml.safe_dump([row]), encoding="utf-8")
    return dir_


def _passage(words: int, order: int = 0) -> Passage:
    """A passage made of 10-word sentences so it can be split at sentence boundaries."""
    sentences = []
    remaining = words
    index = 0
    while remaining > 0:
        take = min(10, remaining)
        sentences.append(" ".join(f"word{index + i}" for i in range(take)) + ".")
        index += take
        remaining -= take
    text = " ".join(sentences)
    return Passage(
        id=f"pas_{order:026d}",
        doc_id="doc_x",
        order=order,
        page=3,
        bbox=(0.0, 0.0, 100.0, 10.0),
        text=text,
    )


def test_reload_changes_revision_and_digest(tmp_path: Path) -> None:
    dir_ = _config_dir(tmp_path, 500)
    store = ConfigStore.load(dir_)
    rev1, digest1 = store.revision, store.digest
    store.reload()
    assert store.revision == rev1, "an unchanged tree must not bump the revision"
    assert store.digest == digest1

    (dir_ / "providers" / "target.yaml").write_text(
        yaml.safe_dump(
            [
                {
                    "id": "reload.target",
                    "kind": "mock",
                    "capabilities": {"max_words_per_request": 2500},
                }
            ]
        ),
        encoding="utf-8",
    )
    store.reload()
    assert store.revision == rev1 + 1
    assert store.digest != digest1


def test_reloaded_capability_changes_the_next_batch_plan(tmp_path: Path) -> None:
    dir_ = _config_dir(tmp_path, 500)
    store = ConfigStore.load(dir_)
    registry = ProviderRegistry(db=Database.open(":memory:"), config=store)
    planner = BatchPlanner()

    passage = _passage(400)
    caps_small = registry.capabilities("reload.target")
    small = planner.plan("job_a", [passage], capabilities=caps_small)
    assert sum(b.words for b in small) >= 400

    (dir_ / "providers" / "target.yaml").write_text(
        yaml.safe_dump(
            [
                {
                    "id": "reload.target",
                    "kind": "mock",
                    "capabilities": {"max_words_per_request": 120, "max_items_per_request": 50},
                }
            ]
        ),
        encoding="utf-8",
    )
    store.reload()
    registry.discover()
    caps_tight = registry.capabilities("reload.target")
    tight = planner.plan("job_b", [passage], capabilities=caps_tight)
    assert caps_tight.max_words_per_request == 120
    assert len(tight) > len(small), "shrinking the cap must split the work more"
    assert all(b.words <= 120 for b in tight)


def test_missing_config_tree_is_empty_not_fatal(tmp_path: Path) -> None:
    store = ConfigStore.load(tmp_path / "does-not-exist")
    assert store.providers() == []
    assert store.revision >= 0, "an empty tree must still load"
