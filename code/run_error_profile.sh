#!/bin/zsh
# RobDP: build the PAR2QO error profiles of one workload, end to end.
#
#   ./run_error_profile.sh <workload> [templates]
#     workload : cardinality | kepler | csv   (= CARVER | Uniform | Historical;
#                the names CARVER/Uniform/Historical are accepted too)
#     templates: comma-separated template numbers (default 1..33 but 29, whose
#                released sample-50.csv another script version wrote)
#
# Steps, per template (OUT defaults to $ROBDP_HOME/data/par2qo-ep, ROBDP_HOME to ~/RobDP):
#   0. cached_info/{query_to_local_selection_dict,gen_real_error_params}.json
#      are rebuilt from the released data if missing (ep_tools/rebuild_meta.py)
#   1. stage the released split, byte for byte (ep_tools/stage_data.py):
#      OUT/imdb/<q>-0_<w>/raw_data/  50 training queries + 200 test queries.
#      Profiles come from the 50 training queries only.
#   2. sample-50.csv from the training conditions (trans_pqo_combination_to_csv.py),
#      checked against the released sample-50.csv
#   3. the querylets whose tables exist and whose SQL runs (ep_tools/runnable.py)
#   4. error profiles (gen_real_error_pqo.py --gen_err_profile, FIX_L=1 applies
#      the left predicate in the "_l" querylets) -> OUT/imdb/<q>-0_<w>/error_profile/
#   5. m3 layout (ep_tools/to_m3.py) -> OUT/m3/<w>/<q>-0/<alias or a=b>.txt + manifest.csv
#   Logs: OUT/logs/<w>/.  The statistics the estimates come from are
#   fingerprinted in OUT/m3/<w>/stats_fingerprint.txt: a profile's sel_est is
#   only meaningful for a planner with the same statistics (no ANALYZE between
#   generation and evaluation).
#
# Environment: PAR2QO_PGHOST (default /tmp) PAR2QO_PGPORT PAR2QO_PGUSER PAR2QO_DB
#   PAR2QO_PSQL (psql binary), OUT, JOBS (templates run in parallel, default 2),
#   FIX_L (default 1; 0 = the released code's "_l" querylets), PY (default /usr/bin/python3),
#   FORCE (default 0: keep the profiles an earlier, interrupted run wrote and
#   generate only the missing ones; 1: regenerate every profile)
# Stopping and resuming: kill the run (and cancel its queries), then rerun
# the same command; finished querylets are kept.
set -u
cd "${0:A:h}"

w=${1:?usage: $0 <cardinality|kepler|csv> [templates]}
case $w in
  CARVER|carver) w=cardinality ;;
  Uniform|uniform) w=kepler ;;
  Historical|historical) w=csv ;;
  cardinality|kepler|csv) ;;
  *) echo "unknown workload $w" >&2; exit 2 ;;
esac
templates=${2:-$(seq 1 33 | grep -vx 29 | paste -sd, -)}
OUT=${OUT:-${ROBDP_HOME:-$HOME/RobDP}/data/par2qo-ep}
JOBS=${JOBS:-2}
FIX_L=${FIX_L:-1}
FORCE=${FORCE:-0}
PY=${PY:-/usr/bin/python3}
export PAR2QO_PGHOST=${PAR2QO_PGHOST:-/tmp} PAR2QO_PGPORT=${PAR2QO_PGPORT:-5432} \
       PAR2QO_PGUSER=${PAR2QO_PGUSER:-$USER} PAR2QO_DB=${PAR2QO_DB:-imdb} PAR2QO_PSQL=${PAR2QO_PSQL:-psql}
BASE=$OUT/imdb
LOG=$OUT/logs/$w
M3=$OUT/m3/$w
mkdir -p $LOG $M3
fixflag=(); [ "$FIX_L" = 1 ] && fixflag=(--fix_l)

echo "workload $w, templates $templates, db $PAR2QO_DB at $PAR2QO_PGHOST:$PAR2QO_PGPORT, FIX_L=$FIX_L, OUT=$OUT"
$PAR2QO_PSQL -X -At -h $PAR2QO_PGHOST -p $PAR2QO_PGPORT -U $PAR2QO_PGUSER -d $PAR2QO_DB -c "select 1" >/dev/null || exit 1

# 0. metadata
if [ ! -f cached_info/gen_real_error_params.json ] || [ ! -f cached_info/query_to_local_selection_dict.json ]; then
  $PY ep_tools/rebuild_meta.py > $LOG/rebuild_meta.log 2>&1
  cat $LOG/rebuild_meta.log
fi

# 1. stage
$PY ep_tools/stage_data.py --src data/imdb-new --dst $BASE --workloads $w --templates $templates | tee $LOG/stage.log

# statistics fingerprint of the generation database
$PAR2QO_PSQL -X -At -h $PAR2QO_PGHOST -p $PAR2QO_PGPORT -U $PAR2QO_PGUSER -d $PAR2QO_DB -c "
  select 'server ' || version();
  select 'pg_stats md5 ' || md5(string_agg(tablename || '.' || attname || ':' || null_frac || ':' || n_distinct || ':' ||
         coalesce(most_common_vals::text, '') || coalesce(most_common_freqs::text, '') || coalesce(histogram_bounds::text, ''),
         '|' order by tablename, attname)) from pg_stats where schemaname = 'public';
  select 'reltuples ' || string_agg(relname || '=' || reltuples::bigint, ' ' order by relname)
    from pg_class where relkind = 'r' and relnamespace = 'public'::regnamespace;" > $M3/stats_fingerprint.txt

one() {
  local q=$1 t0=$(date +%s) d=$BASE/$q-0_$w
  local tl=$LOG/$q-0.log
  if [ ! -d $d/raw_data ]; then echo "$q-0: not staged" | tee $tl; return; fi
  # 2. sample-50.csv
  $PY trans_pqo_combination_to_csv.py --q $q --t 0 --n 50 --workload $w --base_path $BASE/ > $tl 2>&1 \
    || { echo "$q-0: trans failed (see $tl)"; return; }
  local same="same as released"
  cmp -s $d/sample-50.csv data/imdb-new/$q-0_$w/sample-50.csv || same="DIFFERS from released"
  # 3. runnable querylets
  local only todo k
  only=$($PY ep_tools/runnable.py --q $q --check $d/sample-50.csv $fixflag 2> $LOG/$q-0.skipped)
  if [ -z "$only" ]; then echo "$q-0: no runnable querylet (see $LOG/$q-0.skipped)"; return; fi
  # 4. profiles; a querylet whose profile exists is kept (resume after an
  #    interrupted run: profiles are written atomically and deterministic)
  [ "$FORCE" = 1 ] && rm -rf $d/error_profile
  todo=()
  for k in ${(s:,:)only}; do
    [ -f $d/error_profile/$k-q$q-t0-50.txt ] || todo+=($k)
  done
  if (( ${#todo} )); then
    $PY gen_real_error_pqo.py --q $q --t 0 --n 50 --workload $w --gen_err_profile --base_path $BASE/ \
        --only ${(j:,:)todo} $fixflag >> $tl 2>&1 || { echo "$q-0: gen_real_error failed (see $tl)"; return; }
  fi
  # 5. m3 layout
  rm -rf $M3/$q-0
  $PY ep_tools/to_m3.py --src $d/error_profile --q $q --out $M3/$q-0 >> $tl 2>&1
  local n_ok=$(echo $only | tr ',' '\n' | grep -c .) n_skip=$(grep -c . $LOG/$q-0.skipped)
  local n_empty=$(grep -c "WARNING: no usable point" $tl)
  echo "$q-0: sample-50.csv $same; $n_ok querylets ($(( n_ok - ${#todo} )) kept from an earlier run), $n_skip skipped, $n_empty empty; $(( $(date +%s) - t0 ))s"
}

# running background jobs; in the shell itself: $(jobs) runs in a subshell, which has none
count_running() { REPLY=0; local s; for s in ${(v)jobstates}; do [[ $s == running:* ]] && (( REPLY++ )); done; return 0 }

for q in ${(s:,:)templates}; do
  while count_running; (( REPLY >= JOBS )); do sleep 1; done
  one $q > $LOG/$q-0.summary &
done
wait
cat $LOG/*-0.summary | sort -n | tee $LOG/summary.txt
echo "m3 profiles: $M3/<q>-0/ (manifest.csv per template); skipped querylets: $LOG/*.skipped"
