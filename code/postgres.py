import subprocess
import json
try:
    import psycopg2
except ImportError:  # RobDP: fall back to psql, see _explain_json_via_psql
    psycopg2 = None
import os
from psql_explain_decoder import *
import numpy as np


def DropBufferCache(cursor_):
    # WARNING: no effect if PG is running on another machine
    # subprocess.check_output(['free', '&&', 'sync'])
    # subprocess.check_output(
    #     ['sudo', 'sh', '-c', 'echo 3 > /proc/sys/vm/drop_caches'])
    # subprocess.check_output(['free'])

    cursor_.execute('DISCARD ALL;')


def _pg_conninfo(db_name):
    # RobDP: the connection comes from the environment instead of being
    # hard-coded.  PAR2QO_DB overrides the database name the callers pass
    # (they pass 'imdbloadbase').
    return dict(host=os.environ.get("PAR2QO_PGHOST", "/tmp"),
                port=os.environ.get("PAR2QO_PGPORT", "5432"),
                user=os.environ.get("PAR2QO_PGUSER", os.environ.get("USER", "postgres")),
                dbname=os.environ.get("PAR2QO_DB", db_name))


def _explain_analyze():
    # RobDP: PAR2QO_EXPLAIN_TIMING=off runs EXPLAIN (ANALYZE, TIMING off):
    # the same plan and the same "Actual Rows", without a clock read per row
    # and plan node; "Actual Total Time" is then missing from the plan, so it
    # only suits the callers that read rows (the error-profile generator).
    if os.environ.get("PAR2QO_EXPLAIN_TIMING", "on").lower() in ("off", "0", "false"):
        return "EXPLAIN (ANALYZE, TIMING off, SUMMARY, COSTS, FORMAT JSON)"
    return "EXPLAIN (ANALYZE, SUMMARY, COSTS, FORMAT JSON)"


def _explain_json_via_psql(db_name, sql, limit_time, limit_worker):
    # RobDP: the same EXPLAIN (ANALYZE, ..., FORMAT JSON) and SET commands as
    # the psycopg2 path below, run through psql for machines without
    # psycopg2.  Returns what cursor.fetchall() returns: [(plan_json,)].
    ci = _pg_conninfo(db_name)
    psql = os.environ.get("PAR2QO_PSQL", "psql")
    stmts = ["SET enable_material = off;"]
    if limit_time:
        stmts.append(f"SET statement_timeout = {limit_time};")
    if limit_worker:
        stmts.append("SET max_parallel_workers_per_gather = 0;")
    stmts.append(_explain_analyze() + "\n" + sql)
    out = subprocess.run([psql, "-X", "-q", "-At", "-v", "ON_ERROR_STOP=1",
                          "-h", ci["host"], "-p", str(ci["port"]), "-U", ci["user"], "-d", ci["dbname"],
                          "-c", "\n".join(stmts)],
                         capture_output=True, text=True)
    if out.returncode != 0:
        raise RuntimeError(f"psql failed: {out.stderr.strip()}\nSQL: {sql}")
    return [(json.loads(out.stdout),)]


def get_real_latency(db_name, sql, hint=None, times=5, inject=False, output_plan=False, query_id=None, return_json=False, limit_time=10000, limit_worker=False, drop_buffer=True):
    # TODO inject or not is meaning less
    if psycopg2 is None:
        assert return_json and not inject and not hint, "psql fallback only supports return_json"
        return _explain_json_via_psql(db_name, sql, limit_time, limit_worker)
    conn = psycopg2.connect(**_pg_conninfo(db_name))
    conn.set_session(autocommit=True)
    cursor_ = conn.cursor()
    if inject:
        os.system("cp ./cardinality/new_single.txt ../imdb/")

    explain = _explain_analyze()
    latency_list = []
    rows_list = []
    
    for i in range(times):
        if drop_buffer: DropBufferCache(cursor_)
        if inject:
            cursor_.execute("SET ml_cardest_enabled=true;")
            cursor_.execute("SET query_no=0;")
            cursor_.execute("SET ml_cardest_fname='new_single.txt';")
        if hint:  # RobDP: pg_hint_plan is only needed for hints
            cursor_.execute("LOAD 'pg_hint_plan';")
        cursor_.execute('SET enable_material = off;')
        # cursor_.execute('SET top_n = 0;')
        if limit_time:
            cursor_.execute(f'SET statement_timeout = {limit_time};')
        if limit_worker:
            cursor_.execute('SET max_parallel_workers_per_gather = 0;')

            
        
        if hint:
            hint = hint
        else:
            hint = ""
        to_execute_ = explain + '\n' + hint + sql

        try:
            cursor_.execute(to_execute_)
            query_plan = cursor_.fetchall()
            if return_json:
                return query_plan
        except psycopg2.errors.QueryCanceled as e:
            print(e)
            input()
            # return float('inf')
            return 0.0
            pass

        cursor_.execute("SET query_no=0;")
        cur_latency = query_plan[0][0][0]['Plan']['Actual Total Time']
        latency_list.append(cur_latency)
        if cur_latency > 600000:
            return cur_latency
    
    if output_plan:
        join_order, _, scan_mtd = decode(query_plan[0][0][0]['Plan']['Plans'], query_plan[0][0][0]['Plan']['Node Type'])
        print(join_order)
        json_object = json.dumps(query_plan, indent=4)
        return json_object
        # with open(f"log/explain/{query_id}_explain.json", "a") as outfile:
        #     outfile.write(json_object)
    conn.close()
    return np.median(np.array(latency_list))



def get_plan_cost_simple(cursor, sql, hint=None, debug=None, explain=None):
    cursor.execute('DISCARD ALL;')
    cursor.execute('SET enable_material = off')
    # cursor.execute('SET top_n = 0')
    cursor.execute("SET ml_cardest_enabled=false;")
    cursor.execute("LOAD 'pg_hint_plan';")
    cursor.execute("SET ml_joinest_enabled=false;")


    try:
        if hint:
            to_execute_ = explain + '\n' + hint + sql
        else:
            to_execute_ = explain + '\n' + sql
        cursor.execute(to_execute_)
        query_plan = cursor.fetchall()
        cost = query_plan[0][0][0]['Plan']['Total Cost']
        join_order, _, scan_mtd = decode(query_plan[0][0][0]['Plan']['Plans'], query_plan[0][0][0]['Plan']['Node Type'])

    except psycopg2.OperationalError as e:            
        print(to_execute_)
    except psycopg2.errors.SyntaxError as e:            
        print(to_execute_)
    if debug:
        return cost, join_order, scan_mtd
    return cost



def get_plan_cost(cursor, sql, hint=None, debug=None, explain=None, plan=False):
    os.system("cp ./cardinality/join.txt ../imdb/")
    os.system("cp ./cardinality/new_single.txt ../imdb/")
    os.system("cp ./cardinality/pointers.txt ../imdb")
    cursor.execute('DISCARD ALL;')
    cursor.execute('SET enable_material = off')
    # cursor.execute('SET top_n = 0')
    cursor.execute("SET ml_cardest_enabled=true;")
    cursor.execute("SET query_no=0;")
    cursor.execute("SET ml_cardest_fname='new_single.txt';")
    cursor.execute("LOAD 'pg_hint_plan';")

    cursor.execute("SET ml_joinest_enabled=true;")
    cursor.execute("SET join_est_no=0;")
    cursor.execute("SET ml_joinest_fname='join.txt';")
    
    os.system("rm ../imdb/join_est_record_job.txt")
    os.system("rm ../imdb/single_tbl_est_record.txt")
    cursor.execute("SET print_single_tbl_queries=true;")
    cursor.execute("SET print_sub_queries=true;")

    try:
        if hint:
            to_execute_ = explain + '\n' + hint + sql
        else:
            to_execute_ = explain + '\n' + sql
        cursor.execute(to_execute_)
        query_plan = cursor.fetchall()
        cost = query_plan[0][0][0]['Plan']['Total Cost']
        join_order, _, scan_mtd = decode(query_plan[0][0][0]['Plan']['Plans'], query_plan[0][0][0]['Plan']['Node Type'])

    except psycopg2.OperationalError as e:            
        print(to_execute_)
    except psycopg2.errors.SyntaxError as e:            
        print(to_execute_)
    if plan:
        return cost, query_plan[0][0]
    if debug:
        return cost, join_order, scan_mtd
    return cost


def get_all_predicates(cursor, sql, explain):
    cursor.execute('DISCARD ALL;')
    cursor.execute('SET enable_material = off')
    # cursor.execute('SET top_n = 0')
    cursor.execute("SET query_no=0;")
    cursor.execute("SET join_est_no=0;")
    cursor.execute("SET print_single_tbl_queries=true;")
    cursor.execute("SET print_sub_queries=true;")

    try:
        to_execute_ = explain + '\n' + sql
        cursor.execute(to_execute_)
    except psycopg2.OperationalError as e:            
        print(to_execute_)
    except psycopg2.errors.SyntaxError as e:            
        print(to_execute_)
        

def get_all_plan_cost(cursor, sql, explain, cur_plan_list, debug=False):
    ### At current card, which plan is the best
    opt_cost_list = []    
    for hint_id in range(len(cur_plan_list)):
        hint = cur_plan_list[hint_id]
        cost_with_hint, join_order_with_hint, scan_mtd_with_hint = get_plan_cost(cursor, sql=sql, hint=hint, explain=explain, debug=True)
        if debug:
            print(hint_id, ": ", cost_with_hint, join_order_with_hint, scan_mtd_with_hint)
        opt_cost_list.append(cost_with_hint)
    return opt_cost_list