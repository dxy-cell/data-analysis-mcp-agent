import argparse
import asyncio
import json
import sqlite3
import time
import uuid
from collections import Counter
from pathlib import Path

from agent.graph import create_agent_graph


def normalize_rows(rows: list[tuple], float_ndigits: int = 4) -> set[tuple]:
    """Normalize SQL result rows with float rounding to avoid trailing precision mismatches."""
    normalized = set()
    for row in rows:
        norm_row = tuple(
            round(v, float_ndigits) if isinstance(v, float) else v
            for v in row
        )
        normalized.add(norm_row)
    return normalized


def execute_gold_sql(db_path: str, sql: str) -> set[tuple]:
    uri = f"{Path(db_path).resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        rows = conn.execute(sql).fetchall()
        return normalize_rows(rows)
    finally:
        conn.close()


def make_sample_key(item: dict) -> str:
    if "question_id" in item:
        return str(item["question_id"])
    return f"{item['db_id']}||{item['question']}"


def _round_robin_by_db(items: list[dict], target: int) -> list[dict]:
    buckets: dict[str, list[dict]] = {}
    for s in items:
        buckets.setdefault(s["db_id"], []).append(s)

    selected: list[dict] = []
    pos = 0
    while len(selected) < target:
        added = False
        for db_items in buckets.values():
            if pos < len(db_items) and len(selected) < target:
                selected.append(db_items[pos])
                added = True
        if not added:
            break
        pos += 1
    return selected


def stratified_sample_by_difficulty(all_samples: list[dict], limit: int) -> list[dict]:
    """Natural BIRD-SQL difficulty distribution (simple ~60%, moderate ~29%, challenging ~11%) with cross-DB round-robin."""
    if limit == 55:
        quotas = {"simple": 33, "moderate": 16, "challenging": 6}
    else:
        n_simp = round(limit * 0.60)
        n_mod = round(limit * 0.29)
        n_chal = max(0, limit - n_simp - n_mod)
        quotas = {"simple": n_simp, "moderate": n_mod, "challenging": n_chal}

    by_diff: dict[str, list[dict]] = {"simple": [], "moderate": [], "challenging": []}
    for s in all_samples:
        d = s.get("difficulty", "simple")
        if d in by_diff:
            by_diff[d].append(s)

    selected: list[dict] = []
    used_keys: set[str] = set()
    for diff in ("simple", "moderate", "challenging"):
        picked = _round_robin_by_db(by_diff[diff], quotas[diff])
        for p in picked:
            k = make_sample_key(p)
            if k not in used_keys:
                used_keys.add(k)
                selected.append(p)

    if len(selected) < limit:
        remaining = [s for s in all_samples if make_sample_key(s) not in used_keys]
        selected.extend(_round_robin_by_db(remaining, limit - len(selected)))

    return selected[:limit]


async def _run_single_candidate(app, question: str, db_id: str, idx: int) -> tuple[dict, str | None]:
    state: dict = {}
    invoke_error = None
    for attempt in range(1, 4):
        try:
            thread_id = f"eval-{uuid.uuid4().hex[:8]}"
            state = await app.ainvoke(
                {"query": question, "messages": []},
                config={"configurable": {"thread_id": thread_id}},
            )
            return state, None
        except Exception as e:
            err_msg = f"{type(e).__name__}: {e}"
            if "400" in err_msg or "InvalidRequest" in type(e).__name__:
                return {}, err_msg
            if attempt == 3:
                return {}, err_msg
            wait_s = 3 * attempt
            print(f"[{db_id} #{idx}] transient error ({type(e).__name__}), retrying in {wait_s}s...")
            await asyncio.sleep(wait_s)
    return state, invoke_error


def _select_by_majority_vote(
    candidates: list[tuple[dict, str | None]],
    db_path: str,
) -> tuple[dict, str | None, set[tuple] | None, str | None]:
    """Execution-guided majority voting across K candidate SQLs."""
    executed: list[tuple[frozenset, dict, set[tuple]]] = []
    fallback_state: dict = {}
    fallback_err: str | None = None

    for state, invoke_err in candidates:
        if not fallback_state and state:
            fallback_state = state
        if invoke_err and not fallback_err:
            fallback_err = invoke_err
            continue
        sql = state.get("last_sql") or ""
        if not sql:
            continue
        try:
            res = execute_gold_sql(db_path, sql)
            executed.append((frozenset(res), state, res))
        except Exception as e:
            if not fallback_err:
                fallback_err = f"{type(e).__name__}: {e}"

    if not executed:
        return fallback_state, fallback_err or "EMPTY_PRED_SQL", None, None

    # Prefer non-empty results if any candidate produced rows
    non_empty = [item for item in executed if len(item[0]) > 0]
    pool = non_empty if non_empty else executed

    counts = Counter(item[0] for item in pool)
    best_key, _ = counts.most_common(1)[0]
    for key, state, res in pool:
        if key == best_key:
            return state, None, res, None

    return pool[0][1], None, pool[0][2], None


async def evaluate_dataset(
    dev_json: Path,
    db_root: Path,
    limit: int = 55,
    max_retries: int = 3,
    num_candidates: int = 3,
    reset: bool = False,
):
    all_samples = json.loads(dev_json.read_text(encoding="utf-8"))
    samples = stratified_sample_by_difficulty(all_samples, limit)

    report_dir = Path("eval/results")
    report_dir.mkdir(parents=True, exist_ok=True)
    tag = f"retry{max_retries}_k{num_candidates}"
    checkpoint_jsonl = report_dir / f"bird_eval_{tag}_details.jsonl"

    if reset and checkpoint_jsonl.exists():
        checkpoint_jsonl.unlink()

    completed: dict[str, dict] = {}
    if checkpoint_jsonl.exists():
        for line in checkpoint_jsonl.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            rec = json.loads(line)
            completed[rec["sample_key"]] = rec
        print(f"[RESUME] Loaded {len(completed)} completed samples from {checkpoint_jsonl}")

    by_db: dict[str, list[dict]] = {}
    for s in samples:
        by_db.setdefault(s["db_id"], []).append(s)

    skipped_broken_gold = 0
    temp = 0.4 if num_candidates > 1 else 0.0

    for db_id, items in by_db.items():
        pending_items = [it for it in items if make_sample_key(it) not in completed]
        if not pending_items:
            print(f"[SKIP] All {len(items)} samples for '{db_id}' already completed.")
            continue

        db_path = db_root / db_id / f"{db_id}.sqlite"
        if not db_path.exists():
            print(f"[SKIP] Database missing: {db_path}")
            continue

        async with create_agent_graph(
            db_path=str(db_path),
            enable_hitl=False,
            max_retries=max_retries,
            strict_sql_eval=True,
            temperature=temp,
        ) as app:
            for idx, item in enumerate(items, 1):
                skey = make_sample_key(item)
                if skey in completed:
                    continue

                gold_sql = item["SQL"]
                try:
                    gold_res = execute_gold_sql(str(db_path), gold_sql)
                    gold_preview = [list(r) for r in list(gold_res)[:3]]
                except Exception as e:
                    skipped_broken_gold += 1
                    print(f"[{db_id} #{idx}] [SKIP BROKEN GOLD] {type(e).__name__}: {e}")
                    continue

                question = item["question"]
                if item.get("evidence"):
                    question += f"\nHint: {item['evidence']}"

                t0 = time.perf_counter()
                cand_results = await asyncio.gather(
                    *[_run_single_candidate(app, question, db_id, idx) for _ in range(num_candidates)]
                )
                elapsed = round(time.perf_counter() - t0, 2)

                best_state, eval_error, pred_res, _ = _select_by_majority_vote(
                    list(cand_results), str(db_path)
                )

                pred_sql = best_state.get("last_sql") or ""
                actual_retries = min(best_state.get("retry_count", 0), max_retries)
                final_error = best_state.get("last_error") or eval_error

                is_match = False
                pred_preview = None
                if pred_res is not None and not eval_error:
                    pred_preview = [list(r) for r in list(pred_res)[:3]]
                    is_match = gold_res == pred_res

                recovered = bool(
                    is_match and actual_retries > 0 and max_retries > 0 and not final_error
                )

                record = {
                    "sample_key": skey,
                    "db_id": db_id,
                    "question": item["question"],
                    "difficulty": item.get("difficulty", "unknown"),
                    "match": is_match,
                    "retries": actual_retries,
                    "recovered": recovered,
                    "elapsed_s": elapsed,
                    "eval_error": eval_error,
                    "gold_sql": gold_sql,
                    "pred_sql": pred_sql,
                    "gold_preview": gold_preview,
                    "pred_preview": pred_preview,
                }
                completed[skey] = record
                with checkpoint_jsonl.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(record, ensure_ascii=False) + "\n")

                print(
                    f"[{db_id} #{idx}] ({record['difficulty']}) match={is_match} "
                    f"retries={actual_retries} recovered={recovered} time={elapsed}s err={eval_error}"
                )

    ordered_details = [
        completed[make_sample_key(s)] for s in samples if make_sample_key(s) in completed
    ]
    total = len(ordered_details)
    correct = sum(1 for d in ordered_details if d["match"])
    recovered_by_retry = sum(1 for d in ordered_details if d.get("recovered"))
    latencies = [d["elapsed_s"] for d in ordered_details]

    ex_acc = (correct / total * 100.0) if total else 0.0
    avg_lat = (sum(latencies) / len(latencies)) if latencies else 0.0

    diff_stats: dict[str, list[bool]] = {}
    for d in ordered_details:
        diff_stats.setdefault(d["difficulty"], []).append(d["match"])
    diff_lines = [
        "\n## Accuracy by Difficulty\n",
        "| Difficulty | Correct / Total | EX |",
        "| :--- | :---: | :---: |",
    ]
    for diff in ("simple", "moderate", "challenging"):
        if diff in diff_stats:
            vals = diff_stats[diff]
            c = sum(vals)
            t = len(vals)
            diff_lines.append(f"| {diff} | {c}/{t} | {c / t * 100:.2f}% |")

    report_md = report_dir / f"bird_eval_{tag}.md"
    report_md.write_text(
        f"# BIRD-SQL Evaluation Report (max_retries={max_retries}, K={num_candidates})\n\n"
        f"- **Samples Evaluated**: {total} (skipped broken gold: {skipped_broken_gold})\n"
        f"- **Execution Accuracy (EX)**: **{ex_acc:.2f}%** ({correct}/{total})\n"
        f"- **Recovered via Self-Correction**: {recovered_by_retry}\n"
        f"- **Average Latency**: {avg_lat:.2f} s\n"
        + "\n".join(diff_lines)
        + "\n",
        encoding="utf-8",
    )

    details_json = report_dir / f"bird_eval_{tag}_details.json"
    details_json.write_text(
        json.dumps(ordered_details, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"\nSaved report to {report_md} and details to {details_json}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--dev-json", type=Path, required=True, help="Path to BIRD dev.json")
    parser.add_argument("--db-root", type=Path, required=True, help="Path to dev_databases folder")
    parser.add_argument("--limit", type=int, default=55)
    parser.add_argument("--max-retries", type=int, default=3)
    parser.add_argument("--num-candidates", type=int, default=3, help="Number of candidates for self-consistency voting")
    parser.add_argument("--reset", action="store_true", help="Clear previous checkpoint and rerun from scratch")
    args = parser.parse_args()
    asyncio.run(
        evaluate_dataset(
            args.dev_json,
            args.db_root,
            args.limit,
            args.max_retries,
            args.num_candidates,
            args.reset,
        )
    )
