# Author: Idriz Haxhimolla — https://github.com/Idriz-hax
"""Private-corpus retrieval evaluation harness.

A dependency-free toolkit for measuring whether Harbor Ledger Memory actually
retrieves the right note for a natural-language question, on Hax's own corpus.
The public leaderboards for agent memory are theatre (one is won by a heuristic
that always returns the longest answer); this harness produces the only
evidence that matters -- numbers on a private corpus that regress if a change
makes retrieval worse.

Modules:
    metrics -- pure recall@k / reciprocal-rank scorers.
    runner  -- drives retrieval over a labelled dataset and aggregates metrics.
    dataset -- the labelled (query, gold paths) dataset schema and I/O.
"""
