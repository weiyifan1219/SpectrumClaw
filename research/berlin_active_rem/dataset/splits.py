"""Zero-leakage train/val/test block splits for the 28-block Berlin urban benchmark."""

from __future__ import annotations

TRAIN_BLOCKS: list[int] = [0, 1, 2, 3, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21]
VAL_BLOCKS: list[int] = [4, 22, 23, 24]
TEST_BLOCKS: list[int] = [5, 25, 26, 27]
ALL_BLOCKS: list[int] = sorted(TRAIN_BLOCKS + VAL_BLOCKS + TEST_BLOCKS)

assert len(ALL_BLOCKS) == 28
assert set(TRAIN_BLOCKS).isdisjoint(VAL_BLOCKS)
assert set(TRAIN_BLOCKS).isdisjoint(TEST_BLOCKS)
assert set(VAL_BLOCKS).isdisjoint(TEST_BLOCKS)

LAYOUTS_PER_SPLIT: dict[str, int] = {
    "train": 3,
    "val": 2,
    "test": 4,
}

REALIZATIONS_PER_LAYOUT: dict[str, int] = {
    "train": 4,  # 3 x 4 = 12 maps/block -> 240 train maps
    "val": 4,    # 2 x 4 = 8 maps/block -> 32 val maps
    "test": 2,   # 4 x 2 = 8 maps/block -> 32 test scenes
}


def split_of(blk: int) -> str:
    if blk in TRAIN_BLOCKS:
        return "train"
    if blk in VAL_BLOCKS:
        return "val"
    if blk in TEST_BLOCKS:
        return "test"
    raise ValueError(f"Unknown block id: {blk}")
