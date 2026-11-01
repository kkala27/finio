"""Read fund data from the source DB (read-only) and store a pinned snapshot in the local engine DB."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from finio import snapshot, store  # noqa: E402

if __name__ == "__main__":
    snap = snapshot.build_snapshot()
    store.save_snapshot(store.make_engine(), snap)
    elig = sum(1 for s in snap["schemes"] if s["vol_3y"])
    print(f"snapshot {snap['snapshot_id']} asof={snap['asof']} quality={snap['quality']} "
          f"schemes={len(snap['schemes'])} with_3y_metrics={elig}")
