"""Run offline against a locally saved envelope from the approved GitHub run."""

import argparse
import sys
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import replay_analysis
    import replay_io

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--key", type=Path, default=Path(".alpholio-private/replay.key"))
    args = parser.parse_args()
    try:
        replay = replay_io.unseal(args.archive, args.key)
        print(replay_analysis.classify(replay))
    except Exception:
        raise SystemExit("Cannot read the private replay") from None
