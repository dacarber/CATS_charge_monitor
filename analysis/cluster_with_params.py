"""Run charge_clustering.py with overridden DBSCAN parameters.

Usage (run with cwd = charge_reco/, like charge_clustering.py itself):

    python3 cluster_with_params.py --eps 15 --min_samples 2 \
        SingleCube in.h5 out.h5 --save_hits=True

Everything after the --eps / --min_samples options is passed to
``charge_clustering.run_reconstruction`` exactly as the real script would get
it from ``fire``.

Why patch three modules: ``consts.eps`` / ``consts.min_samples`` are copied by
``from consts import *`` (calibrate.py), ``from calibrate import *``
(build_events.py) and ``from build_events import *`` (charge_clustering.py).
Each star-import makes its own binding, and build_events.analysis() and
charge_clustering.run_reconstruction() read their *own* module globals, so
changing consts alone would have no effect.
"""

import argparse
import os
import sys


def main(argv=None):
    ap = argparse.ArgumentParser(add_help=False)
    ap.add_argument("--eps", type=float, default=None)
    ap.add_argument("--min_samples", type=int, default=None)
    known, rest = ap.parse_known_args(argv)

    # charge_reco modules are imported from the CWD (charge_reco/).
    sys.path.insert(0, os.getcwd())
    import fire
    import consts
    import build_events
    import charge_clustering

    eps = known.eps if known.eps is not None else consts.eps
    min_samples = (known.min_samples if known.min_samples is not None
                   else consts.min_samples)
    for mod in (consts, build_events, charge_clustering):
        mod.eps = eps
        mod.min_samples = min_samples
    print("DBSCAN parameters: eps=%s mm, min_samples=%s" % (eps, min_samples),
          flush=True)

    fire.Fire(charge_clustering.run_reconstruction, command=rest)


if __name__ == "__main__":
    main()
