#!/bin/zsh
# RobDP: build the PAR2QO error profiles of one workload, end to end.
#
#   ./run_error_profile.sh <workload> [templates]
#     workload : cardinality | kepler | csv   (= CARVER | Uniform | Historical;
#                the names CARVER/Uniform/Historical are accepted too)
#     templates: comma-separated template numbers (default 1..33 but 29, whose
#                released sample-50.csv another script version wrote)
#
# Profiles come from the 50 TRAINING queries of each template only
# (raw_data/<q>-0_training_50.json -> sample-50.csv); the 200 test queries
# (testing_0..199) are staged for the evaluation but never read here.
#
# Phase A, per template, sequential (OUT defaults to $ROBDP_HOME/data/par2qo-ep):
#   0. cached_info/{query_to_local_selection_dict,gen_real_error_params}.json
#      are rebuilt from the released data if missing (ep_tools/rebuild_meta.py)
#   1. stage the released split, byte for byte (ep_tools/stage_data.py):
#      OUT/imdb/<q>-0_<w>/raw_data/
#   2. sample-50.csv from the training conditions (trans_pqo_combination_to_csv.py),
#      checked against the released sample-50.csv
#   3. the querylets whose tables exist and whose SQL runs (ep_tools/runnable.py)
#   -> one work list of (template, querylet) whose profile is still missing
# Phase B: the work list, JOBS querylets at a time, one gen_real_error_pqo.py
#   --only <querylet> process each, killed after QLET_TIMEOUT seconds; its
#   queries are cancelled on the server (application_name ep_<q>_<querylet>).
#   A querylet that timed out is listed in OUT/logs/<w>/timeouts.txt and skipped
#   by later runs (RETRY_TIMEOUT=1 tries it again).  Progress bar on a terminal,
#   one line per finished querylet.
#   Profiles -> OUT/imdb/<q>-0_<w>/error_profile/
# Phase C: m3 layout (ep_tools/to_m3.py) -> OUT/m3/<w>/<q>-0/<alias or a=b>.txt
#   + manifest.csv; summary in OUT/logs/<w>/summary.txt.
#   The statistics the estimates come from are fingerprinted in
#   OUT/m3/<w>/stats_fingerprint.txt: a profile's sel_est is only meaningful
#   for a planner with the same statistics (no ANALYZE between generation and
#   evaluation).
#
# Environment: PAR2QO_PGHOST (default /tmp) PAR2QO_PGPORT PAR2QO_PGUSER PAR2QO_DB
#   PAR2QO_PSQL (psql binary), OUT, PY (default /usr/bin/python3),
#   JOBS (querylets in parallel, default 2),
#   QLET_TIMEOUT (seconds per querylet, default 1800; 0 = no limit),
#   RETRY_TIMEOUT (default 0), TEMP_FILE_LIMIT (per query, default 2GB, guards
#   the disk; '' = server setting; a querylet that hits it fails and is
#   retried by the next run), FIX_L (default 1; 0 = the released code's "_l"
#   querylets), FORCE (default 0: keep the profiles an earlier run wrote;
#   1: regenerate every profile and forget the timeouts)
#   EXPLAIN_TIMING (default off: EXPLAIN (ANALYZE, TIMING off), the same rows
#   without a clock read per row and plan node; on = the released statements),
#   QUIET (default 1: the per-querylet logs keep only stderr, i.e. errors;
#   0 = also the generator's prints),
#   FASTCOUNT (default 1: ep_tools/fastcount.py counts the rows of one- and
#   two-table querylet SQL in batched GROUP BY scans and takes the estimate
#   from plain EXPLAIN, instead of running every join in full; the same
#   numbers, so the same profile files; 0 = the released EXPLAIN ANALYZE of
#   every SQL), FASTCOUNT_CHECK (default 0; 1 = also run the released path
#   for every counted SQL and stop on a difference), COUNT_WORK_MEM
#   (work_mem of the counting queries only, default 1GB),
#   SEED (default 42: seeds the generator, so a profile is the same file on
#   every machine; the released code is unseeded, which only changes the order
#   of the lines; '' = unseeded)
# Stopping and resuming: Ctrl-C (cancels the running querylets and their
# queries), then rerun the same command; finished querylets are kept.
set -u
cd "${0:A:h}"
zmodload zsh/datetime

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
QLET_TIMEOUT=${QLET_TIMEOUT:-1800}
RETRY_TIMEOUT=${RETRY_TIMEOUT:-0}
TEMP_FILE_LIMIT=${TEMP_FILE_LIMIT-2GB}
FIX_L=${FIX_L:-1}
FORCE=${FORCE:-0}
SEED=${SEED-42}
QUIET=${QUIET:-1}
export PAR2QO_EXPLAIN_TIMING=${EXPLAIN_TIMING:-off}
export PAR2QO_FASTCOUNT=${FASTCOUNT:-1} PAR2QO_FASTCOUNT_CHECK=${FASTCOUNT_CHECK:-0} PAR2QO_COUNT_WORK_MEM=${COUNT_WORK_MEM:-1GB}
PY=${PY:-/usr/bin/python3}
export PAR2QO_PGHOST=${PAR2QO_PGHOST:-/tmp} PAR2QO_PGPORT=${PAR2QO_PGPORT:-5432} \
       PAR2QO_PGUSER=${PAR2QO_PGUSER:-$USER} PAR2QO_DB=${PAR2QO_DB:-imdb} PAR2QO_PSQL=${PAR2QO_PSQL:-psql}
[ -n "$TEMP_FILE_LIMIT" ] && export PGOPTIONS="${PGOPTIONS:-} -c temp_file_limit=$TEMP_FILE_LIMIT"
BASE=$OUT/imdb
LOG=$OUT/logs/$w
M3=$OUT/m3/$w
ST=$LOG/status          # one file per finished querylet of this run
QL=$LOG/qlets           # one log per querylet
TO=$LOG/timeouts.txt    # "<q> <querylet> <seconds>" of the querylets that timed out
mkdir -p $LOG $M3 $QL
rm -rf $ST; mkdir -p $ST
touch $TO
fixflag=(); [ "$FIX_L" = 1 ] && fixflag=(--fix_l)
seedflag=(); [ -n "$SEED" ] && seedflag=(--seed $SEED)
psqlc=($PAR2QO_PSQL -X -At -h $PAR2QO_PGHOST -p $PAR2QO_PGPORT -U $PAR2QO_PGUSER -d $PAR2QO_DB)
if (( QLET_TIMEOUT > 0 )) && ! command -v timeout >/dev/null; then
  echo "QLET_TIMEOUT needs GNU timeout (coreutils)" >&2; exit 2
fi

echo "workload $w, templates $templates"
echo "db $PAR2QO_DB at $PAR2QO_PGHOST:$PAR2QO_PGPORT, JOBS=$JOBS, QLET_TIMEOUT=${QLET_TIMEOUT}s, FIX_L=$FIX_L, SEED=$SEED, EXPLAIN_TIMING=$PAR2QO_EXPLAIN_TIMING, QUIET=$QUIET, FASTCOUNT=$PAR2QO_FASTCOUNT, OUT=$OUT"
$psqlc -c "select 1" >/dev/null || exit 1

# 0. metadata
if [ ! -f cached_info/gen_real_error_params.json ] || [ ! -f cached_info/query_to_local_selection_dict.json ]; then
  $PY ep_tools/rebuild_meta.py > $LOG/rebuild_meta.log 2>&1
  cat $LOG/rebuild_meta.log
fi

# 1. stage
$PY ep_tools/stage_data.py --src data/imdb-new --dst $BASE --workloads $w --templates $templates > $LOG/stage.log 2>&1 \
  || { cat $LOG/stage.log; exit 1; }

# statistics fingerprint of the generation database
$psqlc -c "
  select 'server ' || version();
  select 'pg_stats md5 ' || md5(string_agg(tablename || '.' || attname || ':' || null_frac || ':' || n_distinct || ':' ||
         coalesce(most_common_vals::text, '') || coalesce(most_common_freqs::text, '') || coalesce(histogram_bounds::text, ''),
         '|' order by tablename, attname)) from pg_stats where schemaname = 'public';
  select 'reltuples ' || string_agg(relname || '=' || reltuples::bigint, ' ' order by relname)
    from pg_class where relkind = 'r' and relnamespace = 'public'::regnamespace;" > $M3/stats_fingerprint.txt
grep "pg_stats md5" $M3/stats_fingerprint.txt

profile() { REPLY=$BASE/$1-0_$w/error_profile/$2-q$1-t0-50.txt }

# ---- Phase A: work list
typeset -a work         # "q k"
typeset -A nrun nkept nskip ntodo_to note
echo "== preparing (sample-50.csv, runnable querylets)"
for q in ${(s:,:)templates}; do
  d=$BASE/$q-0_$w
  note[$q]=""
  if [ ! -d $d/raw_data ]; then note[$q]="not staged"; echo "  $q-0: not staged"; continue; fi
  $PY trans_pqo_combination_to_csv.py --q $q --t 0 --n 50 --workload $w --base_path $BASE/ > $LOG/$q-0.log 2>&1 \
    || { note[$q]="trans failed"; echo "  $q-0: trans failed (see $LOG/$q-0.log)"; continue; }
  same="same as released"
  cmp -s $d/sample-50.csv data/imdb-new/$q-0_$w/sample-50.csv || same="DIFFERS from released"
  only=$($PY ep_tools/runnable.py --q $q --check $d/sample-50.csv $fixflag 2> $LOG/$q-0.skipped)
  nskip[$q]=$(grep -c . $LOG/$q-0.skipped)
  [ "$FORCE" = 1 ] && rm -rf $d/error_profile
  nrun[$q]=0 nkept[$q]=0 ntodo_to[$q]=0
  for k in ${(s:,:)only}; do
    (( nrun[$q]++ ))
    profile $q $k
    if [ -f $REPLY ]; then (( nkept[$q]++ )); continue; fi
    if [ "$FORCE" != 1 ] && [ "$RETRY_TIMEOUT" != 1 ] && grep -qx "$q $k [0-9]*" $TO; then
      (( ntodo_to[$q]++ )); continue
    fi
    work+=("$q $k")
  done
  echo "  $q-0: sample-50.csv $same; ${nrun[$q]} runnable, ${nkept[$q]} done before, ${ntodo_to[$q]} timed out before, ${nskip[$q]} not runnable"
done
if [ "$FORCE" = 1 ] || [ "$RETRY_TIMEOUT" = 1 ]; then
  for qk in $work; do grep -vx "${qk} [0-9]*" $TO > $TO.new; mv $TO.new $TO; done
fi

# ---- Phase B: the work list
total=${#work}
done_n=0 ok_n=0 to_n=0 fail_n=0
typeset -A running      # pid -> "q k"
start=$EPOCHSECONDS
tty=0 cols=160; [ -t 1 ] && { tty=1; cols=$(tput cols 2>/dev/null || echo 160); }

hms() { printf '%d:%02d:%02d' $(( $1 / 3600 )) $(( $1 % 3600 / 60 )) $(( $1 % 60 )) }

cancel_backends() {     # $1: application_name pattern (LIKE)
  $psqlc -c "select count(pg_terminate_backend(pid)) from pg_stat_activity
             where application_name like '$1' and pid <> pg_backend_pid()" >/dev/null 2>&1
}

worker() {
  local q=$1 k=$2 t0=$EPOCHSECONDS app="ep_${1}_${2}" rc
  mkdir -p $QL/$q-0
  local tcmd=(); (( QLET_TIMEOUT > 0 )) && tcmd=(timeout -k 30 $QLET_TIMEOUT)
  local out=$QL/$q-0/$k.log; [ "$QUIET" = 1 ] && out=/dev/null
  PGAPPNAME=${app[1,63]} $tcmd $PY gen_real_error_pqo.py --q $q --t 0 --n 50 --workload $w --gen_err_profile \
      --base_path $BASE/ --only $k $fixflag $seedflag > $out 2> $QL/$q-0/$k.log
  rc=$?
  local secs=$(( EPOCHSECONDS - t0 ))
  profile $q $k
  if (( rc == 124 || rc == 137 )); then
    cancel_backends ${app[1,63]}
    rm -f $REPLY.tmp
    echo "$q $k $secs" >> $TO
    echo "timeout $secs" > $ST/$q.$k
  elif (( rc != 0 )) || [ ! -f $REPLY ]; then
    rm -f $REPLY.tmp
    echo "fail $secs rc=$rc" > $ST/$q.$k
  elif [ ! -s $REPLY ]; then             # no usable point: empty profile
    echo "empty $secs" > $ST/$q.$k
  else
    echo "ok $secs" > $ST/$q.$k
  fi
}

draw() {
  local el=$(( EPOCHSECONDS - start )) pct=0 eta="?" bar width=30 fill e=""
  (( total )) && pct=$(( 100 * done_n / total ))
  (( done_n )) && eta=$(hms $(( el * (total - done_n) / done_n )))
  fill=$(( width * pct / 100 ))
  bar="${(l:$fill::#:)e}${(l:$(( width - fill ))::.:)e}"
  local now="${(j:, :)${(v)running}}"
  local line="[$bar] $done_n/$total ${pct}% | ok $ok_n timeout $to_n fail $fail_n | $(hms $el) ETA $eta | $now"
  if (( tty )); then printf '\r\e[K%s' "${line[1,$(( cols - 1 ))]}"; else print -r -- "$line"; fi
}

say() { (( tty )) && printf '\r\e[K'; print -r -- "$*"; }

cleanup() {
  say "interrupted: cancelling ${#running} running querylets"
  pkill -TERM -f "gen_real_error_pqo.py .*--base_path $BASE/" 2>/dev/null
  cancel_backends 'ep\_%'
  for qk in ${(v)running}; do profile ${=qk}; rm -f $REPLY.tmp; done
  say "rerun the same command to resume"
  exit 130
}
trap cleanup INT TERM

echo "== generating $total querylet profiles (max ${QLET_TIMEOUT}s each, $JOBS at a time); logs in $QL/"
i=1 last_draw=0
while (( i <= total || ${#running} )); do
  # reap
  for pid in ${(k)running}; do
    kill -0 $pid 2>/dev/null && continue
    wait $pid 2>/dev/null
    qk=${running[$pid]}; unset "running[$pid]"
    set -- ${=qk}
    st=$(cat $ST/$1.$2 2>/dev/null || echo "fail 0 lost")
    (( done_n++ ))
    case ${st%% *} in
      ok|empty) (( ok_n++ )) ;;
      timeout) (( to_n++ )) ;;
      *) (( fail_n++ )) ;;
    esac
    set -- ${=st}
    say "$(printf '%-7s %5s %-22s %8s' $1 ${qk%% *}-0 ${qk#* } $(hms $2))  ${@[3,-1]}"
    last_draw=0
  done
  # dispatch
  while (( i <= total && ${#running} < JOBS )); do
    worker ${=work[$i]} &
    running[$!]=${work[$i]}
    (( i++ )); last_draw=0
  done
  if (( EPOCHSECONDS - last_draw >= (tty ? 1 : 60) )); then draw; last_draw=$EPOCHSECONDS; fi
  sleep 1
done
(( total )) && { draw; (( tty )) && echo; }
trap - INT TERM

# ---- Phase C: m3 layout and summary
echo "== m3 layout"
: > $LOG/summary.txt
for q in ${(s:,:)templates}; do
  if [ -n "${note[$q]}" ]; then echo "$q-0: ${note[$q]}" >> $LOG/summary.txt; continue; fi
  d=$BASE/$q-0_$w
  rm -rf $M3/$q-0
  n_m3=0
  if [ -d $d/error_profile ]; then
    $PY ep_tools/to_m3.py --src $d/error_profile --q $q --out $M3/$q-0 >> $LOG/$q-0.log 2>&1
    n_m3=$(( $(wc -l < $M3/$q-0/manifest.csv) - 1 ))
  fi
  n_to=$(awk -v q=$q '$1 == q' $TO | wc -l | tr -d ' ')
  n_fail=0 n_empty=0
  for s in $ST/$q.*(N); do
    case $(cut -d" " -f1 $s) in fail) (( n_fail++ )) ;; empty) (( n_empty++ )) ;; esac
  done
  echo "$q-0: ${nrun[$q]} runnable, $n_m3 profiles, $n_to timed out, $n_fail failed, $n_empty empty (this run), ${nskip[$q]} not runnable" >> $LOG/summary.txt
done
cat $LOG/summary.txt
echo "this run: $ok_n ok, $to_n timed out, $fail_n failed in $(hms $(( EPOCHSECONDS - start )))"
[ -s $TO ] && { echo "timed out (skipped by later runs unless RETRY_TIMEOUT=1): $TO"; awk '{printf "  %s-0 %s\n", $1, $2}' $TO; }
(( fail_n )) && echo "failed (rerun to retry): $(grep -l '^fail' $ST/* | xargs -n1 basename | tr '\n' ' ')"
echo "m3 profiles: $M3/<q>-0/ (manifest.csv per template); not runnable: $LOG/*.skipped"
