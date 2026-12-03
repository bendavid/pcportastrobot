#!/usr/bin/env bash
# Post-link code layout (llvm-bolt) for kyty_gpu.so, from a branch-sample profile of gameplay.
#
# Kyty's command-processor thread is front-end bound (half its pipeline slots lost to instruction
# fetch); BOLT packs the hot code (~0.7 MB of ~18 MB) and straightens its branches: about +1% in
# Sky Garden, Pro mode, bound by that thread (2026-12-03). The profile belongs to one binary, so
# redo all three steps after every rebuild.
#
#   1. Tools/linux/bolt-kyty.sh link
#      Relinks the objects of the current build (Build/kyty-clang, after build-kyty.sh) into
#      Build/kyty-gpu-bolt/kyty_gpu.so, keeping its symbols and static relocations
#      (build-kyty-gpu.py KYTY_BOLT_LINK=1).
#   2. Run the game with that kyty_gpu.so (copy it over Build/RunHybrid/libs/kyty_gpu.so while no game
#      runs, by a new file and a rename) and, during gameplay, record branch samples:
#        perf record -e cycles:u -j any,u -p "$(pgrep '^AstroBot' | head -1)" -o bolt.perf.data -- sleep 25
#      (AMD Zen 4/5: LBR v2; Intel: LBR.)
#   3. Tools/linux/bolt-kyty.sh optimize bolt.perf.data
#      perf2bolt and llvm-bolt, then strips: Build/kyty-gpu-bolt/kyty_gpu.bolt.so. Deploy it like any
#      kyty_gpu.so.
# Needs llvm-bolt (Arch: pacman -S llvm-bolt) and perf.
set -euo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
BUILD=$(realpath -m "${KYTY_BUILD:-$ROOT/Build/kyty-clang}")
OUT=$ROOT/Build/kyty-gpu-bolt

case "${1:-}" in
  link)
    mkdir -p "$OUT"
    KYTY_BOLT_LINK=1 python3 "$ROOT/Tools/linux/build-kyty-gpu.py" --build "$BUILD" --out "$OUT"
    readelf -S "$OUT/kyty_gpu.so" | grep -q '\.rela\.text' || { echo "no .rela.text in $OUT/kyty_gpu.so" >&2; exit 1; }
    echo "== relinked with relocations: $OUT/kyty_gpu.so"
    ;;
  optimize)
    profile=$(realpath "${2:?usage: $0 optimize <perf.data>}")
    # -strict=0: FFmpeg's hand-written x86 assembly leaves two PC-relative references in data. Lite
    # mode (on with a profile) rewrites only the profiled functions, so those stay where they are.
    perf2bolt -p "$profile" -o "$OUT/kyty_gpu.fdata" "$OUT/kyty_gpu.so" -strict=0 > "$OUT/perf2bolt.log" 2>&1
    grep -E 'have non-empty execution profile' "$OUT/perf2bolt.log" || true
    llvm-bolt "$OUT/kyty_gpu.so" -o "$OUT/kyty_gpu.bolt.unstripped.so" -data="$OUT/kyty_gpu.fdata" -strict=0 \
      -reorder-blocks=ext-tsp -reorder-functions=cdsort -split-functions -split-all-cold -split-eh \
      -icf=1 -use-gnu-stack -dyno-stats > "$OUT/bolt.log" 2>&1
    grep -E 'taken branches|splitting separates' "$OUT/bolt.log" || true
    llvm-strip --strip-all "$OUT/kyty_gpu.bolt.unstripped.so" -o "$OUT/kyty_gpu.bolt.so"
    echo "== $OUT/kyty_gpu.bolt.so"
    ;;
  *)
    sed -n '2,24p' "$0" >&2
    exit 2
    ;;
esac
