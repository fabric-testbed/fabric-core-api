"""Mutation runner for the quotas state oracle (17f-2, A4 box (b)).

Not a pytest module (underscore-prefixed, never collected). Each mutation
makes ONE claim of ``_quotas_oracle``'s docstring false by rewriting the
module's source IN MEMORY (the rewritten source is exec'd into the imported
module; nothing on disk is touched) and then runs the oracle's tests. A
mutation the DB-free pins do not notice prints ``NOT CAUGHT`` and the run
exits 1, so "N/N red" is reproducible:

    PYTHONPATH=server uv run --group dev --group pilot python \\
        server/swagger_server/test/_mutate_quotas_oracle.py

runs every mutation against the DB-free pins (``test_quotas_oracle.py``).
With ``--live`` and FASTAPI_PILOT_TEST_DSN set it also runs each against
``test_quotas_oracle_live.py`` (legacy on a throwaway Postgres) and lists
the mutations the live module does not catch by itself. Both lists matter:
the pins are what the default ``pytest`` run executes, so every mutation
must be red THERE; the live list is what only real rows can or cannot
tell, and each entry on it should be explainable (a clock skew the test
host does not have, a helper no live case calls).

**SQL and DDL mutations** (marked ``sql`` below) are caught by the pins
only as TEXT: a fake session cannot run SQL, so the pin compares the
statement with the one that was reviewed. That proves the statement did
not change, not that it works. For those mutations the behavioural
evidence is the LIVE column, and the run says so beside each.

The baseline (no mutation) must be green in both before the first
mutation and again after the last one is undone, or the run stops.
"""

import importlib
import os
import sys

import pytest

_SERVER_DIR = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
)
if _SERVER_DIR not in sys.path:
    sys.path.insert(0, _SERVER_DIR)

oracle = importlib.import_module("swagger_server.test._quotas_oracle")
_TEST_DIR = os.path.dirname(os.path.abspath(__file__))
PINS = os.path.join(_TEST_DIR, "test_quotas_oracle.py")
LIVE = os.path.join(_TEST_DIR, "test_quotas_oracle_live.py")
REAL = open(oracle.__file__).read()

_SELECT_SQL = '"select uuid, id, xmin::text, {0}{1} from {2} order by id"'
_STAMP_COLS = "                stamp_cols = [c for c in STAMP_COLUMNS[table] if c in changed[key]]"
_SORT = '        lines.sort(key=lambda w: (_table_rank(w["table"]), str(w.get("row") or "")))\n'
_TABLES_SQL = "    \" and tablename <> '_quotas_oracle_journal' order by tablename\"\n"
_OFFSET = "            offsets.append((value, base, (value - base).total_seconds()))\n"
_STATE_PATH = '_STATE_PATH = r"(?:{0})\\.(?:added|removed|changed)\\.[^.\\[\\]]+\\.[^.\\[\\]]+".format('
_JOURNAL_PATH = (
    '_JOURNAL_PATH = r"\\[\\d+\\]\\[\\d+\\]\\.(?:image|changed)\\.[^.\\[\\]]+"'
)

# (name, the claim made false, exact source anchor, replacement[, "sql"])
MUTATIONS = [
    # ---- strict values ----------------------------------------------------
    (
        "strict_merges_int_and_float",
        "7 is not 7.0",
        'return ("float", repr(value))',
        'return ("int", value)',
    ),
    (
        "strict_floats_by_value_not_repr",
        "floats compare by repr (-0.0 is not 0.0)",
        'return ("float", repr(value))',
        'return ("float", value)',
    ),
    (
        "strict_bool_is_an_int",
        "True is not 1",
        '    if isinstance(value, bool):\n        return ("bool", value)\n',
        "",
    ),
    (
        "strict_dicts_by_insertion_order",
        "key order is not a difference",
        'return ("dict", tuple(sorted((str(k), strict(v)) for k, v in value.items())))',
        'return ("dict", tuple((str(k), strict(v)) for k, v in value.items()))',
    ),
    (
        "strict_lists_unordered",
        "list order is a difference",
        'return ("list", tuple(strict(v) for v in value))',
        'return ("list", tuple(sorted(strict(v) for v in value)))',
    ),
    # ---- snapshot ---------------------------------------------------------
    (
        "snapshot_filters_rows",
        "every row of the three tables is read",
        _SELECT_SQL,
        _SELECT_SQL.replace("from {2}", "from {2} where uuid like 'f%'"),
        "sql",
    ),
    (
        "snapshot_ordered_by_uuid",
        "rows are read in id order",
        _SELECT_SQL,
        _SELECT_SQL.replace("order by id", "order by uuid"),
        "sql",
    ),
    (
        "snapshot_drops_requested_by_uuid",
        "every column is read (fabric_operations.requested_by_uuid)",
        '        ("requested_by_uuid", "requested_by_uuid"),\n',
        "",
    ),
    (
        "snapshot_drops_max_attempts",
        "every column is read (job_queue.max_attempts)",
        '        ("max_attempts", "max_attempts"),\n',
        "",
    ),
    (
        "snapshot_drops_quota_used",
        "every column is read (quotas.quota_used)",
        '        ("quota_used", "quota_used"),\n',
        "",
    ),
    (
        "snapshot_txn_is_a_constant",
        "_txn is the row's xmin",
        "            values[TXN] = row[2]\n",
        '            values[TXN] = "0"\n',
    ),
    (
        "snapshot_id_is_a_constant",
        "_id is the row's id",
        "            values[ID] = row[1]\n",
        "            values[ID] = 0\n",
    ),
    (
        "snapshot_json_null_read_as_sql_null",
        "a JSON null is not SQL NULL",
        '                if typeof == "null":\n',
        "                if False:\n",
    ),
    (
        "json_null_masked_as_sql_null",
        "a JSON null is masked as the text null, not None",
        '                return "null"\n',
        "                return None\n",
    ),
    (
        "diff_ignores_the_transaction_column",
        "_txn is a compared column",
        "    table: tuple(name for name, _expr in cols) + (ID, TXN)\n",
        "    table: tuple(name for name, _expr in cols) + (ID,)\n",
    ),
    (
        "diff_ignores_the_id_column",
        "_id is a compared column",
        "    table: tuple(name for name, _expr in cols) + (ID, TXN)\n",
        "    table: tuple(name for name, _expr in cols) + (TXN,)\n",
    ),
    (
        "duplicate_uuid_overwrites",
        "a duplicate uuid is a row of its own",
        "    if uuid not in rows:\n        return uuid\n",
        "    if True:\n        return uuid\n",
    ),
    # ---- diff -------------------------------------------------------------
    (
        "diff_compares_with_python_equality",
        "diff_state compares type-strictly",
        "if not strict_equal(b_rows[k][col], a_rows[k][col])",
        "if b_rows[k][col] != a_rows[k][col]",
    ),
    (
        "diff_forgets_removed_rows",
        "removed rows are named",
        '        if removed:\n            entry["removed"] = removed\n',
        "",
    ),
    (
        "diff_forgets_added_rows",
        "added rows are named",
        '        if added:\n            entry["added"] = added\n',
        "",
    ),
    (
        "without_columns_drops_added_rows",
        "without_columns touches only changed rows",
        '        kept = dict((k, v) for k, v in entry.items() if k != "changed")',
        "        kept = {}",
    ),
    # ---- the journal: structure -------------------------------------------
    (
        "journal_not_compared",
        "journal is a compared facet",
        '    "state_diff",\n    "journal",\n    "gap",',
        '    "state_diff",\n    "gap",',
    ),
    (
        "journal_forgets_the_transactions",
        "journal writes are grouped by transaction",
        "    return [groups[txid] for txid in order]\n",
        "    return [[w for txid in order for w in groups[txid]]]\n",
    ),
    (
        "journal_transactions_in_id_order",
        "transactions are in the order each first wrote (review 2, S5)",
        "    return [groups[txid] for txid in order]\n",
        "    return [groups[txid] for txid in sorted(order)]\n",
    ),
    (
        "journal_transaction_order_free",
        "the order of the transactions is compared (review 2, S3)",
        "        out.append(lines)\n    return out\n",
        "        out.append(lines)\n    return sorted(out, key=str)\n",
    ),
    (
        "journal_order_strict_across_rows",
        "inside a transaction, writes to different rows are a set (review 2, S3)",
        _SORT,
        "",
    ),
    (
        "journal_order_free_on_one_row",
        "inside a transaction, writes to ONE row keep their order (review 2, S3)",
        _SORT,
        "        lines.sort(key=str)\n",
    ),
    (
        "journal_ignores_other_tables",
        "a write to any other table is a journal line",
        '        write = {"table": table, "op": row["op"]}\n',
        '        write = {"table": table, "op": row["op"]}\n'
        "        if table not in IMAGE_TABLES:\n            continue\n",
    ),
    (
        "journal_left_unmasked",
        "journal lines are masked like the state diff",
        "        lines = [masker.write(write) for write in txn]\n",
        "        lines = [dict(write) for write in txn]\n",
    ),
    # ---- the journal: content (review 2, M1 / M2 / S2 / job claim) --------
    (
        "journal_insert_without_its_image",
        "an INSERT line carries the whole row (review 2, M2)",
        '            line["image"] = self.row(table, write["new"], "after")\n',
        '            line["image"] = {}\n',
    ),
    (
        "journal_delete_without_its_image",
        "a DELETE line carries the row that left",
        '            line["image"] = self.row(table, write["old"], "before")\n',
        '            line["image"] = {}\n',
    ),
    (
        "journal_update_shows_only_status",
        "an UPDATE line carries every changed column (review 2, M1/M2)",
        "                for column in changed_columns(write)\n",
        '                for column in changed_columns(write)\n                if column == "status"\n',
    ),
    (
        "journal_stamps_not_registered",
        "a stamp only the journal held is a stamp of the case (review 2, M1)",
        "    for txn in journal or ():\n",
        "    for txn in ():\n",
    ),
    (
        "journal_image_floats_untyped",
        "a journal image types float8 columns as the snapshot does",
        "            value = float(value)\n",
        "            pass\n",
    ),
    (
        "journal_image_stamps_untyped",
        "a journal image types stamps as the snapshot does",
        "            value = datetime.fromisoformat(value)\n",
        "            pass\n",
    ),
    (
        "journal_image_json_null_as_sql_null",
        "a journal image tells a JSON null from SQL NULL",
        "                value = JSON_NULL\n",
        "                pass\n",
    ),
    (
        "rows_born_and_gone_are_not_born",
        "a row born and deleted within a step is a born row",
        '                if table in TABLES and write["row"] not in before[table]:\n',
        "                if False:\n",
    ),
    # ---- the journal: SQL and DDL (text pins; behaviour is the live column)
    (
        "journal_only_on_four_tables",
        "every table carries the triggers: the tripwire (review 2, S5)",
        _TABLES_SQL,
        "    \" and tablename in ('quotas', 'fabric_operations', 'job_queue',\""
        "\n    \" 'service_tokens') order by tablename\"\n",
        "sql",
    ),
    (
        "journal_position_by_count",
        "the journal's position is max(seq) (review 2, S5)",
        '    "select coalesce(max(seq), 0),"',
        '    "select count(*),"',
        "sql",
    ),
    (
        "journal_cursor_drops_the_transactions_in_flight",
        "the cursor reads a line whose transaction was in flight (review of #356)",
        '    " where seq > :since or txid = any(cast(:pending as bigint[]))"',
        '    " where seq > :since and cast(:pending as bigint[]) is not null"',
        "sql",
    ),
    (
        "snapshot_reads_without_one_snapshot",
        "a snapshot reads every table under one snapshot (review of #356)",
        '                text("set transaction isolation level repeatable read")',
        '                text("set transaction isolation level read committed")',
    ),
    (
        "journal_trigger_without_the_transaction_id",
        "the trigger records txid_current()",
        '"      (txid_current(), transaction_timestamp(), tg_table_name, tg_op,\\n"\n'
        '    "       to_jsonb(new), to_jsonb(old), new_nulls, old_nulls);\\n"',
        '"      (0, transaction_timestamp(), tg_table_name, tg_op,\\n"\n'
        '    "       to_jsonb(new), to_jsonb(old), new_nulls, old_nulls);\\n"',
        "sql",
    ),
    (
        "journal_update_without_the_old_row",
        "an UPDATE journals old and new",
        '"       to_jsonb(new), to_jsonb(old), new_nulls, old_nulls);\\n"',
        '"       to_jsonb(new), to_jsonb(new), new_nulls, old_nulls);\\n"',
        "sql",
    ),
    (
        "journal_sql_nulls_read_from_the_old_row",
        "the trigger records which JSONB columns of the NEW row are SQL NULL",
        "\"      execute format('select ($1).%I is null', col) into is_null using new;\\n\"",
        "\"      execute format('select ($1).%I is null', col) into is_null using old;\\n\"",
        "sql",
    ),
    (
        "journal_without_truncate_triggers",
        "a TRUNCATE is journaled (review 2)",
        "        statements.append(_JOURNAL_TRUNCATE_TRIGGER_SQL.format(table))\n",
        "",
        "sql",
    ),
    (
        "uninstall_leaves_the_journal_table",
        "uninstall_journal removes the table",
        '    "drop table if exists _quotas_oracle_journal",\n',
        "",
        "sql",
    ),
    (
        "journal_ddl_without_a_lock_timeout",
        "install and uninstall give up on a lock (review 2, S6)",
        "            db.session.execute(text(_LOCK_TIMEOUT_SQL.format(int(lock_timeout_ms))))\n",
        "",
        "sql",
    ),
    (
        "lock_timeout_not_explained",
        "a lock timeout names its likely cause (review 2, S6)",
        '            if "lock timeout" not in str(exc).lower():\n',
        "            if True:\n",
    ),
    (
        "observe_runs_without_a_journal",
        "observe refuses a database without the journal",
        "    if journal and since is None:\n",
        "    if False:\n",
    ),
    (
        "journal_read_although_not_asked_for",
        "journal=False reads no journal (review 2, S5)",
        "        since if journal else None,\n",
        "        since,\n",
    ),
    # ---- the gap (review 2, S1) -------------------------------------------
    (
        "gap_not_compared",
        "gap is a compared facet",
        '    "journal",\n    "gap",\n    "stamp_order",',
        '    "journal",\n    "stamp_order",',
    ),
    (
        "gap_not_observed",
        "with carry, what was written between two steps is observed",
        "    if carry is not None and carry.at_rest is not None:\n",
        "    if False:\n",
    ),
    (
        "gap_journal_not_read",
        "with carry, the journal between two steps is read",
        '        ended["journal_seq"] if journal and ended else None,\n',
        "        None,\n",
    ),
    (
        "gap_masked_like_a_step",
        "a gap's stamps, ids and transactions are placeholders",
        '        "state_diff": mask_state_diff(gap["state_diff"], ledger, found=True),\n',
        '        "state_diff": mask_state_diff(gap["state_diff"], ledger),\n',
    ),
    # ---- born uuids and ids -----------------------------------------------
    (
        "born_token_untyped",
        "born tokens are typed by table",
        'tokens[key] = "<new-{0}-{1}>".format(_BORN_LABEL[table], n)',
        'tokens[key] = "<new-{0}>".format(n)',
    ),
    (
        "born_token_unnumbered",
        "born tokens are numbered",
        'tokens[key] = "<new-{0}-{1}>".format(_BORN_LABEL[table], n)',
        'tokens[key] = "<new-{0}>".format(_BORN_LABEL[table])',
    ),
    (
        "born_order_by_uuid",
        "born ordinals follow id order",
        "    new = {t: [k for k in after[t] if k not in before[t]] for t in TABLES}\n",
        "    new = {t: sorted(k for k in after[t] if k not in before[t]) for t in TABLES}\n",
    ),
    (
        "any_uuid_shape_is_masked",
        "a born key that is not uuid4-shaped is not masked",
        'r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"',
        'r"(?i)[0-9a-f]{8}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{12}"',
    ),
    (
        "carry_forgets_born_rows",
        "carry keeps the rows born in earlier steps",
        "    born = {t: list(previous.born[t]) for t in TABLES}\n",
        "    born = {t: [] for t in TABLES}\n",
    ),
    (
        "carry_forgets_born_ids",
        "carry keeps the ids of rows born in earlier steps",
        "    ids = {t: dict(previous.ids[t]) for t in TABLES}\n",
        "    ids = {t: {} for t in TABLES}\n",
    ),
    (
        "any_new_id_is_a_token",
        "only an id above every id the table held is a born id",
        "        if row_id is not None and (not held[table] or row_id > max(held[table])):\n",
        "        if row_id is not None:\n",
    ),
    (
        "surviving_id_masked_generically",
        "a surviving row's id is compared raw on the after side",
        '            return OLD_ID if side == "before" or self.found else value\n',
        "            return OLD_ID\n",
    ),
    (
        "before_side_id_compared_raw",
        "the before side of _id is a placeholder",
        '            return OLD_ID if side == "before" or self.found else value\n',
        "            return value\n",
    ),
    (
        "carry_forgets_stamps",
        "carry keeps the stamps of earlier steps",
        "    stamps = list(previous.stamps)\n",
        "    stamps = []\n",
    ),
    (
        "carry_forgets_transactions",
        "carry keeps the transactions of earlier steps",
        "    txns = list(previous.txns)\n",
        "    txns = []\n",
    ),
    # ---- stamps -----------------------------------------------------------
    (
        "stamps_masked_whatever_their_value",
        "a stamp outside the clock window is not masked",
        "        if in_window(value, window):\n",
        "        if True:\n",
    ),
    (
        "window_on_the_app_clock_only",
        "the window is read on both clocks (database now())",
        "    for start, end in ((py_start, py_end), (db_start, db_end)):",
        "    for start, end in ((py_start, py_end),):",
    ),
    (
        "window_on_the_database_clock_only",
        "the window is read on both clocks (datetime.now)",
        "    for start, end in ((py_start, py_end), (db_start, db_end)):",
        "    for start, end in ((db_start, db_end),):",
    ),
    (
        "window_bounds_exclusive",
        "the window includes its two readings",
        "start <= value <= end",
        "start < value < end",
    ),
    (
        "changed_rows_stamps_not_registered",
        "a stamp written to an existing row is a generated stamp",
        _STAMP_COLS,
        "                stamp_cols = []",
    ),
    (
        "unmoved_stamp_registered",
        "only the stamp columns a step CHANGED are generated",
        "                columns = [c for c in STAMP_COLUMNS[table] if c in changed]\n",
        "                columns = STAMP_COLUMNS[table]\n",
    ),
    (
        "after_side_stamp_masked_generically",
        "an unregistered stamp a step left behind stays raw",
        '            return OLD_STAMP if side == "before" or self.found else value\n',
        "            return OLD_STAMP\n",
    ),
    (
        "before_side_stamp_compared_raw",
        "the before side of a stamp is a placeholder",
        '            return OLD_STAMP if side == "before" or self.found else value\n',
        "            return value\n",
    ),
    (
        "null_stamp_masked_like_a_set_one",
        "NULL stays NULL",
        "        if value is None:\n            return None\n        if column == ID:",
        "        if value is None:\n"
        "            return OLD_STAMP if column in STAMP_COLUMNS.get(table, ()) else None\n"
        "        if column == ID:",
    ),
    (
        "one_token_for_every_stamp",
        "equal stamps share a token and unequal ones do not",
        "            value: stamp_token(table, uuids.get(key, key), column, clock, n)\n",
        '            value: "<t>"\n',
    ),
    (
        "second_value_of_a_column_shares_the_first_token",
        "the n-th value a column held has its own token (review 2)",
        "            nth = 1 + len([1 for entry in stamps if entry[1] == origin])\n",
        "            nth = 1\n",
    ),
    (
        "database_clock_not_told_from_the_app_clock",
        "a stamp that is a transaction's now() says so",
        '            clock = "db" if value in db_nows else "app"\n',
        '            clock = "app"\n',
    ),
    (
        "stamp_token_drops_the_clock",
        "the stamp token carries its clock",
        '        "" if clock == "app" else "." + clock,\n',
        '        "",\n',
    ),
    (
        "stamp_order_not_compared",
        "stamp_order is a compared facet (review 2)",
        '    "gap",\n    "stamp_order",\n    "metrics_lines",',
        '    "gap",\n    "metrics_lines",',
    ),
    (
        "stamp_order_is_registration_order",
        "stamp_order is the stamps in TIME order (review 2)",
        "            clock: sorted(entry[0] for entry in fresh if entry[2] == clock)\n",
        "            clock: [entry[0] for entry in fresh if entry[2] == clock]\n",
    ),
    (
        "no_offset_base_declared",
        "a lease expiry is masked as updated_at plus the lease",
        'OFFSET_BASES = {"fabric_operations": {"lock_expires_at": "updated_at"}}',
        "OFFSET_BASES = {}",
    ),
    (
        "offset_mask_drops_the_length",
        "the offset token carries the lease length",
        _OFFSET,
        "            offsets.append((value, base, 0.0))\n",
    ),
    (
        "offset_rounded_to_the_second",
        "the offset is exact, not rounded (review 2, S5)",
        _OFFSET,
        "            offsets.append(\n"
        "                (value, base, float(round((value - base).total_seconds())))\n"
        "            )\n",
    ),
    (
        "offset_from_a_base_that_is_no_stamp_of_the_step",
        "an offset needs a base that is a stamp of the step (review 2, M1)",
        "        if isinstance(base, datetime) and base in seen_stamps:\n",
        "        if isinstance(base, datetime):\n",
    ),
    (
        "whole_seconds_when_several_lengths_fit",
        "a whole-seconds stamp is masked only when ONE length fits",
        "    return low if low == high and low > 0 else None\n",
        "    return low if low > 0 else None\n",
    ),
    (
        "whole_seconds_token_drops_the_length",
        "the whole-seconds token carries the length (review 2, job claim)",
        '                tokens[value] = "<step+{0}s>".format(seconds)\n',
        '                tokens[value] = "<step>"\n',
    ),
    (
        "text_stamp_loses_its_rendering",
        "a stamp in text keeps the shape of its rendering",
        '        return "{0}|{1}>".format(token[:-1], _DIGIT_RE.sub("N", rendered))',
        "        return token",
    ),
    (
        "text_stamp_masked_when_not_the_rows",
        "a stamp in text is masked only when it is a generated stamp",
        "        if token is None:\n            return rendered\n",
        '        if token is None:\n            return _DIGIT_RE.sub("N", rendered)\n',
    ),
    # ---- transactions -----------------------------------------------------
    (
        "one_token_for_every_transaction",
        "rows committed apart get different tokens",
        '    return "<txn:{0}/{1}>".format(_BORN_LABEL[table], key)',
        '    return "<txn>"',
    ),
    (
        "txn_token_drops_the_row_key",
        "a transaction token names the row it first wrote",
        '    return "<txn:{0}/{1}>".format(_BORN_LABEL[table], key)',
        '    return "<txn:{0}>".format(_BORN_LABEL[table])',
    ),
    (
        "before_side_transaction_compared_raw",
        "the before side of _txn is a placeholder",
        '            return OLD_TXN if side == "before" or self.found else value\n',
        "            return value\n",
    ),
    (
        "changed_row_transaction_not_registered",
        "the transaction that rewrote an existing row is registered",
        "                wrote = TXN in changed[key]\n",
        "                wrote = False\n",
    ),
    # ---- owners, job ids, JSON --------------------------------------------
    (
        "owner_mask_drops_the_role",
        "a lease owner keeps its role",
        'm.group(1) + ":<host>:<pid>"',
        '"<owner>"',
    ),
    (
        "any_job_id_is_masked",
        "only a born job's id is masked",
        '        return match.group(0) if token is None else "job id=" + token\n',
        '        return "job id=<job>"\n',
    ),
    (
        "job_id_left_raw_in_text",
        "job id=N is masked in every text, JSON columns included",
        "        text = _JOB_ID_RE.sub(self._job_id, text)\n",
        "",
    ),
    (
        "json_columns_left_unmasked",
        "JSON columns are masked as canonical text",
        "            return self.text(json.dumps(value, sort_keys=True))\n",
        "            return value\n",
    ),
    (
        "masked_row_drops_nulls",
        "the mask drops no NULL",
        "        return {c: self.value(table, c, v, side) for c, v in row.items()}",
        "        return {\n"
        "            c: self.value(table, c, v, side)\n"
        "            for c, v in row.items()\n"
        "            if v is not None\n        }",
    ),
    # ---- comparison -------------------------------------------------------
    (
        "paths_compared_with_python_equality",
        "masked leaves are compared type-strictly",
        "    if strict_equal(legacy, port):\n        return []\n",
        "    if legacy == port:\n        return []\n",
    ),
    (
        "headers_compared_unmasked",
        "headers are masked before comparison",
        "    return {name: masker.text(str(value)) for name, value in headers.items()}",
        "    return {name: str(value) for name, value in headers.items()}",
    ),
    (
        "body_compared_unmasked",
        "the body is masked before comparison",
        '    return mask_text(body_bytes.decode("utf-8", "replace"), ledger).encode("utf-8")',
        "    return body_bytes",
    ),
    (
        "body_decoded_as_ascii",
        "a non-ASCII body is compared character for character",
        'body_bytes.decode("utf-8", "replace")',
        'body_bytes.decode("ascii", "ignore")',
    ),
    (
        "console_lines_not_compared",
        "console_lines is a compared facet (review 2, M3: red LIVE too)",
        '    "metrics_lines",\n    "console_lines",\n)\n_PATH_FACETS',
        '    "metrics_lines",\n)\n_PATH_FACETS',
    ),
    (
        "longer_list_compared_as_equal_prefix",
        "a position one side lacks is a difference",
        "        for n in range(max(len(legacy), len(port))):\n",
        "        for n in range(min(len(legacy), len(port))):\n",
    ),
    (
        "location_header_not_observed",
        "Location is an observed header",
        'EXTRA_HEADER_NAMES = ("Location",)',
        "EXTRA_HEADER_NAMES = ()",
    ),
    (
        "contract_headers_not_observed",
        "the golden harness's header contract is observed",
        "    picked = contract_headers(headers)\n",
        "    picked = {}\n",
    ),
    (
        "non_request_step_has_empty_body",
        "a step that is not a request is observed by its repr",
        '    return None, repr(resp).encode("utf-8"), {}',
        '    return None, b"", {}',
    ),
    # ---- Ignore (review 2, S4) --------------------------------------------
    (
        "ignore_without_a_reason",
        "an Ignore needs a reason",
        "        if not entry.reason or not str(entry.reason).strip():\n",
        "        if False:\n",
    ),
    (
        "ignore_of_any_path",
        "an Ignore's path names ONE value, never a table, row or transaction",
        "            if not _IGNORE_PATH_RE[entry.facet].match(path):\n",
        "            if not path.strip():\n",
    ),
    (
        "ignore_of_a_whole_state_row",
        "a state_diff Ignore names a row AND a column",
        _STATE_PATH,
        '_STATE_PATH = r"(?:{0})\\.(?:added|removed|changed)\\.[^.\\[\\]]+".format(',
    ),
    (
        "ignore_of_a_whole_journal_line",
        "a journal Ignore names a line AND a field",
        _JOURNAL_PATH,
        '_JOURNAL_PATH = r"\\[\\d+\\]\\[\\d+\\]"',
    ),
    (
        "ignore_pattern_matching_every_line",
        "a line pattern must not match the empty line",
        '            if not path or re.compile(path).search("") is not None:\n',
        "            if not path:\n",
    ),
    (
        "ignore_of_status_or_body",
        "status, body and stamp_order cannot be ignored",
        "        if entry.facet not in _PATH_FACETS + _LINE_FACETS:\n",
        "        if entry.facet not in FACETS:\n",
    ),
    (
        "ignore_accepts_a_bare_name",
        "ignore takes Ignore entries only",
        "        if not isinstance(entry, Ignore):\n",
        "        if False:\n",
    ),
    (
        "ignore_path_is_a_string_prefix",
        "an ignored path is a path, not a prefix of a name",
        '    return path == prefix or path.startswith((prefix + ".", prefix + "["))',
        "    return path.startswith(prefix)",
    ),
    (
        "ignore_reaches_other_facets",
        "an Ignore applies to its own facet only",
        "        mine = [entry for entry in ignore if entry.facet == facet]\n",
        "        mine = list(ignore)\n",
    ),
    (
        "unused_ignore_is_not_an_error",
        "an Ignore that swallowed nothing is an error",
        "    if unused:\n",
        "    if False:\n",
    ),
    (
        "ignored_counts_not_kept",
        "the result says how much each Ignore swallowed",
        "        self.ignored = dict(ignored or {})\n",
        "        self.ignored = {}\n",
    ),
    # ---- log capture ------------------------------------------------------
    (
        "capture_keeps_only_quotas_lines",
        "every metricsLogger line is captured (AUTHN included)",
        "def capture_log_lines(metrics_prefixes=None):",
        'def capture_log_lines(metrics_prefixes=("Quotas operation",)):',
    ),
    (
        "capture_drops_console_lines",
        "consoleLogger lines are captured",
        "        (logging.getLogger(CONSOLE_LOGGER_NAME), _Capture(console, None)),",
        "        (logging.getLogger(CONSOLE_LOGGER_NAME), _Capture([], None)),",
    ),
    (
        "capture_drops_the_level",
        "a captured line carries its level",
        '                self.sink.append("{0} {1}".format(record.levelname, message))',
        "                self.sink.append(message)",
    ),
]


class _Failures:
    def __init__(self):
        self.failed = []

    def pytest_runtest_logreport(self, report):
        if report.failed:
            name = report.nodeid.split("::", 1)[-1]
            if name not in self.failed:
                self.failed.append(name)


# Objects the test modules bound at import (``Ignore = oracle.Ignore``) or
# that live inside snapshots: re-executing the source would mint new ones,
# and every isinstance / identity test on them would fail for a reason that
# is not the mutation. No mutation targets them.
_KEEP = {name: getattr(oracle, name) for name in ("Ignore", "_JsonNull", "JSON_NULL")}


def _load(source):
    exec(compile(source, oracle.__file__, "exec"), oracle.__dict__)
    oracle.__dict__.update(_KEEP)


def _run(path):
    """``(exit code, [failed test names])`` of one in-process pytest run."""
    collector = _Failures()
    devnull = open(os.devnull, "w")
    stdout, stderr = sys.stdout, sys.stderr
    sys.stdout = sys.stderr = devnull
    try:
        code = pytest.main(
            [
                "-q",
                "-p",
                "no:cacheprovider",
                "-W",
                "ignore::DeprecationWarning",
                "--tb=no",
                path,
            ],
            plugins=[collector],
        )
    finally:
        sys.stdout, sys.stderr = stdout, stderr
        devnull.close()
    return int(code), collector.failed


def _mutated(anchor, replacement):
    assert REAL.count(anchor) == 1, (
        "mutation anchor not found exactly once: %r" % anchor
    )
    return REAL.replace(anchor, replacement)


def main(argv):
    live = "--live" in argv
    only = [a for a in argv if not a.startswith("--")]
    if live and not os.getenv("FASTAPI_PILOT_TEST_DSN"):
        sys.exit("--live needs FASTAPI_PILOT_TEST_DSN (a throwaway Postgres)")
    suites = [("pins", PINS)] + ([("live", LIVE)] if live else [])

    names = [m[0] for m in MUTATIONS]
    assert len(set(names)) == len(names), "duplicate mutation names"
    for mutation in MUTATIONS:
        _mutated(mutation[2], mutation[3])  # every anchor, before anything runs

    for label, path in suites:
        code, failed = _run(path)
        if code != 0:
            sys.exit(
                "baseline {0} is not green (exit {1}): {2}".format(label, code, failed)
            )
        print("baseline {0}: green".format(label))

    not_caught, live_blind, sql_live_blind = [], [], []
    ran = sql = 0
    try:
        for mutation in MUTATIONS:
            name, claim, anchor, replacement = mutation[:4]
            is_sql = len(mutation) > 4
            if only and name not in only:
                continue
            ran += 1
            sql += is_sql
            _load(_mutated(anchor, replacement))
            results = {}
            for label, path in suites:
                code, failed = _run(path)
                results[label] = (code, failed)
            _load(REAL)
            code, failed = results["pins"]
            verdict = "red" if code != 0 else "NOT CAUGHT"
            if code == 0:
                not_caught.append(name)
            line = "{0:<48} pins: {1} ({2} failed; first: {3})".format(
                name, verdict, len(failed), failed[0] if failed else "-"
            )
            if live:
                code, failed = results["live"]
                line += " | live: {0} ({1} failed)".format(
                    "red" if code != 0 else "green", len(failed)
                )
                if code == 0:
                    live_blind.append(name)
                    if is_sql:
                        sql_live_blind.append(name)
            print(line)
            print(
                "    claim: {0}{1}".format(
                    claim,
                    "  [SQL/DDL: the pin compares TEXT; behaviour is the live column]"
                    if is_sql
                    else "",
                )
            )
    finally:
        _load(REAL)

    # the runner itself must leave nothing behind: a suite that stayed red
    # after the first mutation would make every later one "red"
    for label, path in suites:
        code, failed = _run(path)
        if code != 0:
            sys.exit(
                "{0} is not green after the last mutation was undone: {1}".format(
                    label, failed
                )
            )
        print("after the run {0}: green".format(label))

    print(
        "\n{0} mutations, {1} red on the DB-free pins, {2} not caught".format(
            ran, ran - len(not_caught), len(not_caught)
        )
    )
    print(
        "{0} of them are SQL/DDL mutations: the pins catch those by comparing the"
        " statement's TEXT, so their behavioural evidence is the live column"
        "{1}.".format(sql, "" if live else " (run with --live)")
    )
    if live:
        print(
            "live module: {0} red, {1} green by itself: {2}".format(
                ran - len(live_blind), len(live_blind), live_blind
            )
        )
        print(
            "SQL/DDL mutations the live module does NOT catch (no behavioural"
            " evidence): {0}".format(sql_live_blind or "none")
        )
    if not_caught:
        print("NOT CAUGHT: {0}".format(not_caught))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
