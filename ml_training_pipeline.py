"""OfferWise ML Training Pipeline — per-model subprocess entrypoints.

Each training step runs in its own Python process, so peak memory from one
model's encoding + fitting phase cannot compound with another's. When a
subprocess exits, the OS fully reclaims its memory. This is the bulletproof
architecture for 2GB-RAM environments where the embedder (~250MB) + XGBoost
training matrices + intermediate numpy arrays can collectively exceed limits
if they all coexist in one process.

Each function:
  1. Reads job state from disk (for logging into the shared log list)
  2. Loads embedder, queries DB, trains one model, saves artifacts
  3. Writes its portion of `results` back to the state file
  4. Returns (allowing the subprocess to exit cleanly)

Called via:
    python ml_training_pipeline.py <step> --job-id <uuid>

Steps: finding_classifier, contradiction_detector, cost_predictor, post_training
"""

from model_config import SONNET
import argparse
import json as _json
import os
import pickle
import sys
import time
import traceback
from collections import Counter

from model_storage import get_models_dir


# ── Shared helpers ────────────────────────────────────────────────────────────

def _make_logger(job_id, t_start):
    """Build a _log function scoped to this subprocess's job state file.

    Each subprocess appends to the job's `log` list on disk. Persists every 10s.
    The web-worker heartbeat keeps the file's mtime fresh between persist calls.
    """
    from admin_routes import _load_job_state, _save_job_state

    def _log(msg, level='info'):
        # Read-modify-write the state file on every call. Without this, between
        # 10s-interval persists, the disk file is stale and the next _log call
        # would load it and overwrite in-memory appends — effectively throwing
        # away every log line between saves. Writing every call is fine: the
        # file is <100KB, training emits <200 lines total, disk I/O is trivial.
        try:
            state = _load_job_state(job_id) or {}
            log = state.setdefault('log', [])
            log.append({'t': round(time.time() - t_start, 1), 'msg': msg, 'level': level})
            state['elapsed_total'] = time.time() - state.get('started_at', t_start)
            _save_job_state(job_id, state)
        except Exception:
            pass  # logging must never break training

    return _log


def _update_results(job_id, partial_results):
    """Merge partial_results into the job's results dict on disk."""
    from admin_routes import _load_job_state, _save_job_state
    try:
        state = _load_job_state(job_id) or {}
        existing = state.get('results') or {}
        existing.update(partial_results)
        state['results'] = existing
        _save_job_state(job_id, state)
    except Exception as e:
        print(f'[pipeline] _update_results failed: {e}', file=sys.stderr)


def _emit_classification_report(_log, y_true, y_pred, target_names, indent='  '):
    """Emit a sklearn-style classification report, one log line per row.

    Mirrors what sklearn.metrics.classification_report prints — header row,
    per-class precision/recall/f1/support, and accuracy/macro-avg/weighted-avg
    summary. This is the train.sh-style detail the user wants to see in the
    admin console.
    """
    try:
        from sklearn.metrics import classification_report
        report = classification_report(
            y_true, y_pred,
            target_names=target_names,
            zero_division=0,
            digits=2,
        )
        # Emit each line of the formatted report — preserves alignment.
        for line in report.split('\n'):
            if line.strip():
                _log(f'{indent}{line}')
            else:
                _log('')  # blank line for visual separation
    except Exception as e:
        _log(f'{indent}(could not generate per-class report: {e})', 'warn')


def _emit_confusion_diagnostics(
    _log, y_true, y_pred, target_names, texts,
    label='Classifier', max_pairs=6, examples_per_pair=2, indent='  ',
):
    """v5.89.36: emit confusion matrix + top confusion pairs + sample
    misclassifications. Used after both Category and Severity classifier
    eval to surface WHERE the model fails, not just aggregate accuracy.

    Args:
      y_true, y_pred: 1-D arrays of class indices (same length)
      target_names: list of class names, indexed by class id
      texts: list of original text strings, same length as y_true. Pass
        an empty list to skip the misclassification samples section.
      label: short prefix for log lines (e.g. "Category", "Severity")
      max_pairs: how many top confusion pairs to surface
      examples_per_pair: how many text examples per pair (capped at 3)
    """
    try:
        import numpy as _np
        from sklearn.metrics import confusion_matrix

        n_classes = len(target_names)
        cm = confusion_matrix(y_true, y_pred, labels=list(range(n_classes)))

        # --- 1. Confusion matrix grid ---
        # Each cell padded so values and abbreviated headers are visually
        # separated. cell_w = max(5, longest_count_digits + 1).
        # 4-char abbreviations + 1 space margin = width 5 minimum.
        max_count = int(cm.max()) if cm.size else 0
        cell_w = max(5, len(str(max_count)) + 1)
        # 4-char abbreviations for column headers (e.g. "elec", "envi")
        col_abbrevs = [n[:4] for n in target_names]
        # Row labels right-padded to the longest class-name length
        row_w = max(len(n) for n in target_names) + 2

        _log(f'{indent}Confusion matrix (rows=true, cols=predicted, diagonal=correct):')
        header = ' ' * row_w + ''.join(f'{a:>{cell_w}}' for a in col_abbrevs)
        _log(f'{indent}{header}')
        for i, name in enumerate(target_names):
            row = ''.join(f'{int(cm[i, j]):>{cell_w}}' for j in range(n_classes))
            _log(f'{indent}{name:>{row_w}}{row}')

        # --- 2. Top confusion pairs (off-diagonal errors only) ---
        pairs = []
        for i in range(n_classes):
            for j in range(n_classes):
                if i == j:
                    continue
                count = int(cm[i, j])
                if count > 0:
                    pairs.append((count, i, j))
        pairs.sort(reverse=True)  # most errors first

        if pairs:
            _log('')
            _log(f'{indent}Top {label} confusion pairs (errors only, descending):')
            for count, i, j in pairs[:max_pairs]:
                _log(f'{indent}  {target_names[i]:>{row_w-2}} → '
                     f'{target_names[j]:<{row_w-2}}  {count} misses')

        # --- 3. Sample misclassifications ---
        # Skip if texts unavailable (e.g. caller didn't preserve them).
        if not texts or not pairs:
            return

        examples_per_pair = min(3, max(1, examples_per_pair))
        _log('')
        _log(f'{indent}Sample misclassifications (up to {examples_per_pair} per top pair):')

        # Build (true_idx, pred_idx) → [text_idx, ...] index for fast lookup
        y_true_arr = _np.asarray(y_true)
        y_pred_arr = _np.asarray(y_pred)
        # For each top pair, pull a few example text indices and emit
        for count, i, j in pairs[:max_pairs]:
            mask = (y_true_arr == i) & (y_pred_arr == j)
            example_idxs = _np.where(mask)[0][:examples_per_pair]
            if len(example_idxs) == 0:
                continue
            _log(f'{indent}  [{target_names[i]} → {target_names[j]}]')
            for idx in example_idxs:
                # Truncate to keep one log line; collapse whitespace
                snippet = ' '.join(texts[int(idx)].split())[:120]
                _log(f'{indent}    "{snippet}"')
    except Exception as e:
        _log(f'{indent}(could not generate confusion diagnostics: {e})', 'warn')


def _persist_audit_queue(
    _log,
    training_job_id,
    y_true,
    y_pred,
    confidences,
    target_names,
    severity_names_for_each_row,
    texts,
    finding_ids,
    queue_type,
    target_count,
    high_conf_count=0,
):
    """v5.89.42: stratified sample of misclassifications, persisted to
    ml_label_audit_queue for operator review at /admin/labels/audit.

    The sampling distributes target_count rows across the top confusion
    pairs proportionally to error count. Then optionally adds
    high_conf_count rows where the model was ≥0.85 confident AND wrong
    (regardless of which pair). These are diagnostic of either label
    noise or systematic model failures.

    Args:
      training_job_id : per-run UUID (links rows of one training batch)
      y_true          : int array, true class indices
      y_pred          : int array, predicted class indices
      confidences     : float array, max predicted probability per row
      target_names    : list of class names indexed by class id
                        (e.g. ['electrical', 'environmental', ...])
      severity_names_for_each_row : per-row severity STRINGS aligned to
                        y_true/y_pred. For the category classifier this
                        is the row's actual severity label (we don't have
                        a severity prediction yet at that point — we
                        pass the original severity for both 'original'
                        and 'predicted'). For the severity classifier
                        this is irrelevant — pass the same list.
      texts           : per-row finding text snippet
      finding_ids     : per-row MLFindingLabel.id
      queue_type      : 'category' | 'severity' | 'high_conf'
      target_count    : how many primary-bucket rows to persist
      high_conf_count : how many extra rows from the high-conf-wrong
                        bucket to add (regardless of pair)

    Errors are logged but non-fatal — training continues even if the
    audit queue fails to populate. Returns the number of rows inserted.
    """
    try:
        import numpy as _np
        import random as _random
        from models import db as _db, MLLabelAuditQueue
        from datetime import datetime as _dt

        y_true_arr = _np.asarray(y_true)
        y_pred_arr = _np.asarray(y_pred)
        confs_arr = _np.asarray(confidences) if confidences is not None else None
        n = len(y_true_arr)

        # Build (true, pred) → [row indices] for off-diagonal cells
        wrong_mask = y_true_arr != y_pred_arr
        wrong_idxs = _np.where(wrong_mask)[0]
        if len(wrong_idxs) == 0:
            _log(f'  (no misclassifications to queue for audit — {queue_type})')
            return 0

        # Group by (true, pred) pair
        pair_buckets = {}
        for idx in wrong_idxs:
            pair = (int(y_true_arr[idx]), int(y_pred_arr[idx]))
            pair_buckets.setdefault(pair, []).append(int(idx))

        # Sort pairs by size (largest first) — primary error sources
        sorted_pairs = sorted(pair_buckets.items(), key=lambda kv: -len(kv[1]))

        # Distribute target_count proportionally across the top pairs.
        # Use simple proportional allocation with rounding.
        total_wrong = sum(len(v) for _, v in sorted_pairs)
        selected_indices = []
        for pair, bucket in sorted_pairs:
            share = max(1, round(target_count * len(bucket) / total_wrong))
            sampled = bucket if len(bucket) <= share else _random.sample(bucket, share)
            selected_indices.extend(sampled)
            if len(selected_indices) >= target_count:
                break
        # Cap to target_count
        selected_indices = selected_indices[:target_count]

        # Optionally add high-confidence-wrong rows. Pick top N by confidence
        # from the wrong set, excluding rows already selected above.
        if high_conf_count > 0 and confs_arr is not None:
            already = set(selected_indices)
            high_conf_candidates = [
                (int(idx), float(confs_arr[idx])) for idx in wrong_idxs
                if int(idx) not in already and float(confs_arr[idx]) >= 0.85
            ]
            high_conf_candidates.sort(key=lambda x: -x[1])
            for idx, _conf in high_conf_candidates[:high_conf_count]:
                selected_indices.append(idx)

        # Now build and insert the queue rows
        inserted = 0
        for idx in selected_indices:
            true_i = int(y_true_arr[idx])
            pred_i = int(y_pred_arr[idx])
            true_name = target_names[true_i]
            pred_name = target_names[pred_i]

            # For category queues: original_severity == predicted_severity
            # (same row, no severity prediction yet at category step).
            # For severity queues: target_names ARE severities, so
            # true_name/pred_name ARE the severity strings.
            if queue_type == 'category':
                orig_cat = true_name
                pred_cat = pred_name
                orig_sev = severity_names_for_each_row[idx] if severity_names_for_each_row else ''
                pred_sev = orig_sev
                conf_cat = float(confs_arr[idx]) if confs_arr is not None else None
                conf_sev = None
            elif queue_type == 'severity':
                orig_cat = ''  # unknown at this point
                pred_cat = ''
                orig_sev = true_name
                pred_sev = pred_name
                conf_cat = None
                conf_sev = float(confs_arr[idx]) if confs_arr is not None else None
            else:  # high_conf, treated like its underlying type
                orig_cat = true_name
                pred_cat = pred_name
                orig_sev = severity_names_for_each_row[idx] if severity_names_for_each_row else ''
                pred_sev = orig_sev
                conf_cat = float(confs_arr[idx]) if confs_arr is not None else None
                conf_sev = None

            confusion_pair = f'{true_name}→{pred_name}'

            try:
                row = MLLabelAuditQueue(
                    training_job_id=training_job_id,
                    finding_id=int(finding_ids[idx]),
                    queued_at=_dt.utcnow(),
                    queue_type=queue_type,
                    confusion_pair=confusion_pair[:100],
                    original_category=str(orig_cat)[:100],
                    original_severity=str(orig_sev)[:50],
                    predicted_category=str(pred_cat)[:100],
                    predicted_severity=str(pred_sev)[:50],
                    confidence_category=conf_cat,
                    confidence_severity=conf_sev,
                    text_snippet=(texts[idx] or '')[:5000],
                )
                _db.session.add(row)
                inserted += 1
            except Exception as row_err:
                _log(f'  (audit queue row failed: {row_err})', 'warn')

        try:
            _db.session.commit()
            _log(f'  Audit queue: persisted {inserted} {queue_type} misclassifications for review')
        except Exception as commit_err:
            _log(f'  Audit queue commit FAILED: {commit_err}', 'warn')
            try:
                _db.session.rollback()
            except Exception:
                pass
            return 0

        return inserted
    except Exception as e:
        _log(f'  Audit queue: persistence failed ({type(e).__name__}: {e})', 'warn')
        return 0


def _emit_distribution(_log, label, counts, indent='  '):
    """Emit a histogram-style distribution summary like train.sh does.

    Example output:
        Category distribution:
           foundation_structure            199  ################
           hvac_systems                     95  ########
    """
    if not counts:
        return
    _log(f'{label}:')
    max_cnt = max(counts.values())
    for key, cnt in sorted(counts.items(), key=lambda x: -x[1]):
        bar_len = max(1, int(cnt / max_cnt * 20))
        bar = '#' * bar_len
        _log(f'{indent}{key:28s} {cnt:5d}  {bar}')


def _get_embedder(_log):
    """Load the sentence-transformer embedder. Raises if it can't."""
    from ml_inference import get_classifier
    clf = get_classifier()
    if clf._embedder is None:
        # init_ml_inference didn't fire or failed. Force-load.
        from sentence_transformers import SentenceTransformer
        base_dir = os.path.dirname(os.path.abspath(__file__))
        cache_dir = os.path.join(base_dir, '.sentence_transformer_cache')
        _log('Loading sentence-transformer directly...')
        clf._embedder = SentenceTransformer('all-MiniLM-L6-v2', cache_folder=cache_dir)
    if clf._embedder is None:
        raise RuntimeError('Could not load sentence-transformer. Check model cache and Render logs.')
    return clf._embedder


# ── Step 1: Finding Classifier ────────────────────────────────────────────────

def train_finding_classifier(job_id):
    """Train category + severity classifiers. ~800MB peak memory."""
    import numpy as np
    from sklearn.preprocessing import LabelEncoder
    from sklearn.model_selection import train_test_split
    from sklearn.metrics import accuracy_score, classification_report
    import xgboost as xgb
    from models import MLFindingLabel

    t_start = time.time()
    _log = _make_logger(job_id, t_start)
    base_dir = os.path.dirname(os.path.abspath(__file__))
    # v5.89.55: write to persistent disk so artifacts survive deploys
    models_dir = get_models_dir()

    _log('═══ MODEL 1: FINDING CLASSIFIER ═══', 'header')
    try:
        # v5.86.99 OOM fix: previously we materialized all 79K rows as full
        # ORM objects via .all(), which consumed ~200MB just for the corpus
        # load before any ML work. Combined with the sentence-transformer
        # model (~90MB) and XGBoost training memory (~500MB), we blew past
        # Render's 2GB cgroup limit and got OOM-killed.
        #
        # Fix: query only the columns we use as tuples (no ORM overhead),
        # and stream via yield_per so rows flow through the filter loop
        # instead of all sitting in memory at once. Same semantic behavior,
        # ~80% lower memory for this phase.
        _log('Streaming finding rows from DB (columns-only, batched)...')
        row_query = (MLFindingLabel.query
                     # v5.89.42: respect audit decisions. Rows marked
                     # excluded_from_training (verdict 5 'junk') are skipped.
                     .filter(MLFindingLabel.excluded_from_training == False)
                     .with_entities(
                         MLFindingLabel.id,            # v5.89.42: for audit queue
                         MLFindingLabel.finding_text,
                         MLFindingLabel.category,
                         MLFindingLabel.severity,
                         MLFindingLabel.category_v2,
                         MLFindingLabel.severity_v2,
                         MLFindingLabel.is_real_finding,
                         MLFindingLabel.source,
                     )
                     .yield_per(2000))
        # We still need a total count for logging — also respecting the
        # exclusion filter so the displayed count matches what we'll train on
        total_count = MLFindingLabel.query.filter(
            MLFindingLabel.excluded_from_training == False
        ).count()
        _log(f'Streaming {total_count:,} finding labels')

        # v5.86.80: prefer v2 labels (from Stream 3 relabeler) when present.
        # The relabeler also flags boilerplate/disclaimer rows as
        # is_real_finding=False — those rows are skipped here so the
        # classifier doesn't learn from junk text.
        #
        # Row selection logic:
        #   - is_real_finding=False  → SKIP (Haiku flagged as junk)
        #   - is_real_finding=True   → use, prefer v2 labels
        #   - is_real_finding=None   → use (row hasn't been relabeled yet,
        #                              fall back to v1 labels)
        #
        # This means the corpus transitions smoothly as the relabel job
        # progresses: partially-labeled corpus still trains, and each
        # relabel pass shifts more rows from "v1 fallback" to "v2 primary".
        cat_map = {"foundation": "foundation_structure", "exterior": "roof_exterior",
                   "foundation & structure": "foundation_structure", "roof & exterior": "roof_exterior",
                   "hvac & systems": "hvac_systems", "hvac": "hvac_systems",
                   "roof": "roof_exterior", "general": "general",
                   "water_damage": "environmental", "pest": "environmental",
                   "safety": "electrical", "permits": "general", "legal & title": "general"}

        data = []
        stats = {'total': total_count, 'junk_filtered': 0, 'used_v2': 0,
                 'used_v1_fallback': 0, 'dropped_invalid': 0, 'dropped_short_text': 0,
                 'augmented_skipped': 0}

        # Stream rows in column-tuple form (from with_entities() + yield_per()).
        # Each row is a 8-tuple matching the with_entities() column order above.
        # v5.89.42: first element is now finding.id (added for audit queue).
        for row_tuple in row_query:
            (finding_id, finding_text, category_v1, severity_v1,
             category_v2, severity_v2, is_real_finding, source) = row_tuple

            # Skip Haiku-flagged junk (disclaimers, boilerplate, taxonomy labels)
            if is_real_finding is False:
                stats['junk_filtered'] += 1
                continue

            # v5.86.92: skip ai_augmented rows. They were generated to oversample
            # critical severity when natural critical was 0.09% of corpus. After
            # the v2 re-label, critical is now 16.8% naturally — augmentation no
            # longer needed and may be hurting: augmented rows use vivid technical
            # language ("imminent failure") that creates spurious correlation
            # between linguistic register and severity, causing minor/moderate
            # findings with descriptive language to be over-predicted as critical.
            if source == 'ai_augmented':
                stats['augmented_skipped'] += 1
                continue

            text = (finding_text or '').strip()
            if len(text) <= 10:
                stats['dropped_short_text'] += 1
                continue

            # Prefer v2 labels; fall back to v1 with cat_map normalization
            v2_cat = (category_v2 or '').strip().lower()
            v2_sev = (severity_v2 or '').strip().lower()

            if v2_cat and v2_sev:
                cat, sev = v2_cat, v2_sev
                stats['used_v2'] += 1
            else:
                cat = (category_v1 or '').strip().lower()
                sev = (severity_v1 or '').strip().lower()
                cat = cat_map.get(cat, cat)
                stats['used_v1_fallback'] += 1

            if cat and sev and sev in ('critical', 'major', 'moderate', 'minor'):
                # v5.89.42: preserve finding_id so the audit queue can
                # reference the source row
                data.append({'id': finding_id, 'text': text, 'category': cat, 'severity': sev})
            else:
                stats['dropped_invalid'] += 1

        # v5.86.99: Release the streaming query's session resources now that
        # we've accumulated the compact `data` list. SQLAlchemy may otherwise
        # hold references to result rows in an identity map.
        from models import db as _db
        _db.session.expunge_all()
        _db.session.close()

        _log(f'Selection stats: v2_labeled={stats["used_v2"]}, v1_fallback={stats["used_v1_fallback"]}, '
             f'junk_filtered={stats["junk_filtered"]}, augmented_skipped={stats["augmented_skipped"]}, '
             f'short_text={stats["dropped_short_text"]}, invalid={stats["dropped_invalid"]}')
        _log(f'Training set: {len(data)} rows ({stats["used_v2"]} v2, {stats["used_v1_fallback"]} v1 fallback)')

        # Dedup
        seen = set()
        deduped = []
        for d in data:
            if d['text'] not in seen:
                seen.add(d['text'])
                deduped.append(d)
        data = deduped
        _log(f'After cleaning + dedup: {len(data)} unique findings')

        cat_counts = Counter(d['category'] for d in data)
        sev_counts = Counter(d['severity'] for d in data)
        _log('')
        _emit_distribution(_log, 'Category distribution', cat_counts)
        _log('')
        _emit_distribution(_log, 'Severity distribution', sev_counts)

        if len(data) < 20:
            _log(f'Only {len(data)} findings — need 20+ to train', 'warn')
            _update_results(job_id, {'Finding Classifier': {'status': 'NOT ENOUGH DATA', 'data_points': len(data)}})
            return

        # Augmentation
        aug_count = 0
        api_key = os.environ.get('ANTHROPIC_API_KEY', '')
        if api_key:
            try:
                _log('Checking class balance for augmentation...')
                target_cat = int(max(cat_counts.values()) * 0.75)
                target_sev = int(max(sev_counts.values()) * 0.75)
                # Per-batch cap: prevents max_tokens overflow on the API response.
                # At ~60 tokens per finding JSON object, 30 items × 8 batches ≈ 14K
                # tokens worth of generation, comfortably under the 8000 max_tokens
                # even with prompt overhead. Previously: unbounded needs produced
                # 3000+ item requests that silently truncated mid-string.
                AUG_PER_BATCH = 30
                needs = []
                for cat, cnt in cat_counts.items():
                    if cnt < target_cat:
                        need = min(target_cat - cnt, cnt * 2, AUG_PER_BATCH)
                        if need >= 3:
                            # Pull diverse examples — don't just grab the first 2,
                            # which tend to be the same style. Sample across severities
                            # so Claude sees the range of what's in this category.
                            import random as _rnd
                            cat_rows = [d for d in data if d['category'] == cat]
                            _rnd.seed(hash(cat) % 10000)
                            _rnd.shuffle(cat_rows)
                            examples = [d['text'] for d in cat_rows[:3]]
                            needs.append(f'{need} findings for category "{cat}" (examples of existing style: {" | ".join(examples)})')
                            _log(f'  Need +{need} for {cat} (has {cnt}, target {target_cat})')
                for sev, cnt in sev_counts.items():
                    if cnt < target_sev:
                        need = min(target_sev - cnt, cnt * 2, AUG_PER_BATCH)
                        if need >= 3:
                            cats_for_sev = list(set(d['category'] for d in data if d['severity'] == sev))
                            # Same diversity fix for severity examples
                            import random as _rnd
                            sev_rows = [d for d in data if d['severity'] == sev]
                            _rnd.seed(hash(sev) % 10000)
                            _rnd.shuffle(sev_rows)
                            examples = [d['text'] for d in sev_rows[:3]]
                            needs.append(f'{need} findings with severity "{sev}" across {", ".join(cats_for_sev)} (examples of existing style: {" | ".join(examples)})')
                            _log(f'  Need +{need} for severity {sev} (has {cnt}, target {target_sev})')
                if needs:
                    _log(f'Calling Claude to generate {len(needs)} augmentation batches...')
                    from anthropic import Anthropic
                    client = Anthropic(api_key=api_key)
                    needs_text = '\n'.join(f'- {n}' for n in needs)
                    # The crucial instruction: generate REALISTIC DIVERSITY, not just
                    # worst-case examples. Previous prompt produced only extreme cases
                    # (e.g. every radon finding at 18+ pCi/L severity=critical), which
                    # taught the model "keyword radon → critical" regardless of level.
                    prompt = f"""Generate realistic, DIVERSE home inspection findings to balance a training dataset.

Critical instruction: produce a REALISTIC RANGE of severity within each finding, not just worst-case examples. Include borderline and moderate cases, not only catastrophic ones.

Severity guidelines (use all levels appropriately):
- critical: active safety hazard or imminent catastrophic failure (gas leak, active fire risk, structural collapse imminent, lead exposure to children above 40 μg/dL, radon above 20 pCi/L in occupied space)
- major: significant defect requiring prompt repair ($5K-$25K typical, still functional but degrading — radon 10-20 pCi/L, moderate mold, roof at end of life)
- moderate: defect that warrants attention within 6-12 months ($500-$5K — radon 4-10 pCi/L at EPA action level, minor water intrusion, HVAC near end of life, roof granule loss with 3-5 years remaining)
- minor: cosmetic or low-urgency item (<$500 — caulking, minor paint peeling, worn weather stripping, slight granule loss on newer roof)

Realistic diversity rules:
- For environmental findings (radon, mold, asbestos, lead): include BORDERLINE values near EPA action thresholds, not just catastrophic levels. Mix moderate/major with critical.
- For roof/shingle findings: include normal-aging cases (moderate granule loss, brittleness) with severity moderate or major, not every example as critical.
- For HVAC findings: include routine maintenance issues (severity minor/moderate), not just total system failures.
- For each category, aim for roughly: 15% critical, 35% major, 35% moderate, 15% minor unless the need explicitly targets one severity.

Sound like a professional home inspector. Use specific technical language with concrete measurements.

Categories: {', '.join(cat_counts.keys())}
Severities: critical, major, moderate, minor

Generate these quantities:
{needs_text}

Respond with ONLY a JSON array:
[{{"text": "finding", "category": "cat", "severity": "sev"}}]"""
                    resp = client.messages.create(model=SONNET, max_tokens=8000,
                        messages=[{'role': 'user', 'content': prompt}])
                    raw = resp.content[0].text.strip()
                    if raw.startswith('```'):
                        raw = raw.split('\n', 1)[-1]
                    if raw.endswith('```'):
                        raw = raw[:-3]
                    raw = raw.strip()
                    if raw.startswith('json'):
                        raw = raw[4:].strip()
                    items = _json.loads(raw)
                    for item in items:
                        if isinstance(item, dict) and item.get('text') and item.get('category') and item.get('severity'):
                            data.append({'text': item['text'], 'category': item['category'].lower().strip(),
                                'severity': item['severity'].lower().strip()})
                            aug_count += 1
                    _log(f'✅ Augmented with {aug_count} synthetic findings (total: {len(data)})', 'success')
                else:
                    _log('Classes well-balanced, no augmentation needed')
            except Exception as aug_err:
                _log(f'⚠ Augmentation skipped: {aug_err}', 'warn')

        # Row cap for 2GB Render Standard plan.
        # History: v5.86.51=5K (tests failing, underfit), v5.86.54=15K (OOM-killed),
        # v5.86.55=10K (compromise). The issue at 15K wasn't the resulting embedding
        # matrix (that's only 23MB) — it was transient torch activation memory
        # during forward passes. 10K + smaller chunks should fit comfortably.
        MAX_TRAINING_ROWS = 10000
        if len(data) > MAX_TRAINING_ROWS:
            _log(f'⚠ Dataset has {len(data):,} rows — capping to {MAX_TRAINING_ROWS:,} (severity-stratified within category)', 'warn')
            import random
            random.seed(42)

            # v5.86.92: Sample severity-stratified WITHIN each category instead of
            # uniform random within category. Goal: force the model to learn
            # severity gradations from substance, not from linguistic register.
            # Previous behavior: random.sample() within each category gave whatever
            # severity mix the corpus happened to have, which was minor-heavy.
            # New behavior: aim for 15/35/35/15 critical/major/moderate/minor
            # within each category. Best-effort — if a (category, severity) bucket
            # has fewer rows than its target, take what's available; remainder
            # spills to other severities to maintain per_cat total.
            SEVERITY_TARGETS = {'critical': 0.15, 'major': 0.35, 'moderate': 0.35, 'minor': 0.15}

            by_cat = {}
            for d in data:
                by_cat.setdefault(d['category'], []).append(d)

            sampled = []
            per_cat = max(100, MAX_TRAINING_ROWS // len(by_cat))

            sev_dist_log = []  # for surfacing what the sampler actually produced
            for cat, items in by_cat.items():
                if len(items) <= per_cat:
                    sampled.extend(items)
                    sev_counts = {}
                    for d in items:
                        sev_counts[d['severity']] = sev_counts.get(d['severity'], 0) + 1
                    sev_dist_log.append(f'{cat}: all {len(items)} (sev: {sev_counts})')
                    continue

                # Bucket items by severity
                by_sev = {'critical': [], 'major': [], 'moderate': [], 'minor': []}
                for d in items:
                    if d['severity'] in by_sev:
                        by_sev[d['severity']].append(d)

                # Compute desired count per severity, then take what's available
                cat_sample = []
                deficits = {}  # how many rows each severity bucket couldn't supply
                for sev, target_frac in SEVERITY_TARGETS.items():
                    want = int(per_cat * target_frac)
                    avail = by_sev[sev]
                    if len(avail) >= want:
                        cat_sample.extend(random.sample(avail, want))
                    else:
                        cat_sample.extend(avail)
                        deficits[sev] = want - len(avail)

                # If any severity was short, top up from severities that have surplus.
                # Cycle through major→moderate→minor→critical so we don't bias toward any one.
                shortfall = sum(deficits.values())
                if shortfall > 0:
                    surplus_pool = []
                    already_picked_ids = set(id(d) for d in cat_sample)
                    for sev in ('major', 'moderate', 'minor', 'critical'):
                        for d in by_sev[sev]:
                            if id(d) not in already_picked_ids:
                                surplus_pool.append(d)
                    if surplus_pool:
                        random.shuffle(surplus_pool)
                        cat_sample.extend(surplus_pool[:shortfall])

                sampled.extend(cat_sample)
                sev_counts = {}
                for d in cat_sample:
                    sev_counts[d['severity']] = sev_counts.get(d['severity'], 0) + 1
                sev_dist_log.append(f'{cat}: {len(cat_sample)} (sev: {sev_counts})')

            data = sampled[:MAX_TRAINING_ROWS]
            _log(f'  Sampled: {len(data):,} rows across {len(by_cat)} categories')
            for line in sev_dist_log:
                _log(f'    {line}')

            # v5.86.99: Release intermediate bucket structures before the
            # memory-heavy encoding phase. by_sev and surplus_pool are scoped
            # to the for-loop iterations (may or may not exist at outer scope
            # depending on short-circuit); by_cat and sampled are always set
            # when we reach this point. Reassign to None for safety.
            by_cat = None
            sampled = None
            import gc
            gc.collect()

        # v5.89.35: taxonomy + singleton-class filter.
        #
        # Root cause: the corpus contained 1 row labeled with the category
        # 'legal_title'. That category is in document_parser.py's 8-category
        # taxonomy (which the live disclosure analyzer uses) but NOT in the
        # ml_ingestion/relabel_v1.py 7-category taxonomy (which the ML
        # classifier targets). The single misaligned row made it into the
        # train/test split and XGBoost rejected the discontinuous class set
        # with a cryptic "Invalid classes inferred" error.
        #
        # Two defensive filters, both with clear logging:
        #
        # Filter 1: drop rows whose category or severity is not in the ML
        # taxonomy. Catches taxonomy drift between document_parser and
        # relabel_v1, label corruption, and stale rows from older crawler
        # versions.
        #
        # Filter 2: drop rows belonging to classes with fewer than
        # MIN_ROWS_PER_CLASS=20 rows. 20 gives a clear margin for the
        # downstream stratified 80/20 split (≥16 train + ≥4 test per class).
        # Below that, XGBoost may technically fit but the resulting class
        # estimates are noise. Catches future singleton/sparse classes.
        try:
            from ml_ingestion.relabel_v1 import VALID_CATEGORIES, VALID_SEVERITIES
        except ImportError:
            # Hardcoded fallback in case relabel_v1 import fails for any reason.
            # Matches the taxonomy at v5.89.35. If the taxonomy changes in
            # relabel_v1.py, update here too OR import will succeed and this
            # block won't be used.
            VALID_CATEGORIES = ['electrical', 'environmental', 'foundation_structure',
                                'general', 'hvac_systems', 'plumbing', 'roof_exterior']
            VALID_SEVERITIES = ['critical', 'major', 'moderate', 'minor']

        VALID_CAT_SET = set(VALID_CATEGORIES)
        VALID_SEV_SET = set(VALID_SEVERITIES)
        MIN_ROWS_PER_CLASS = 20

        # Filter 1: out-of-taxonomy values
        pre_filter_count = len(data)
        oob_cat_counts = {}
        oob_sev_counts = {}
        for d in data:
            if d.get('category') not in VALID_CAT_SET:
                oob_cat_counts[d.get('category')] = oob_cat_counts.get(d.get('category'), 0) + 1
            if d.get('severity') not in VALID_SEV_SET:
                oob_sev_counts[d.get('severity')] = oob_sev_counts.get(d.get('severity'), 0) + 1

        data = [
            d for d in data
            if d.get('category') in VALID_CAT_SET and d.get('severity') in VALID_SEV_SET
        ]
        oob_dropped = pre_filter_count - len(data)
        if oob_dropped > 0:
            if oob_cat_counts:
                _log(f'  Filter 1: dropped {oob_dropped} rows with out-of-taxonomy '
                     f'categories: {dict(oob_cat_counts)}', 'warn')
            if oob_sev_counts:
                _log(f'  Filter 1: dropped rows with out-of-taxonomy severities: '
                     f'{dict(oob_sev_counts)}', 'warn')

        # Filter 2: singleton/sparse classes. Applied AFTER Filter 1 so we
        # don't double-count rows already dropped for being out-of-taxonomy.
        cat_counts = {}
        for d in data:
            cat_counts[d['category']] = cat_counts.get(d['category'], 0) + 1

        rare_cats = {c: n for c, n in cat_counts.items() if n < MIN_ROWS_PER_CLASS}
        if rare_cats:
            _log(f'  Filter 2: dropping {sum(rare_cats.values())} rows from rare '
                 f'categories (< {MIN_ROWS_PER_CLASS} rows): {rare_cats}', 'warn')
            data = [d for d in data if d['category'] not in rare_cats]

        # Final safety check — if filters left us with too little, abort
        # cleanly rather than crash downstream.
        if len(data) < 20:
            _log(f'After taxonomy + singleton filters: only {len(data)} rows left '
                 f'(was {pre_filter_count}). Need 20+ to train.', 'error')
            _update_results(job_id, {'Finding Classifier': {
                'status': 'INSUFFICIENT_AFTER_FILTERS',
                'data_points': len(data),
                'pre_filter_count': pre_filter_count,
            }})
            return

        if len(data) < pre_filter_count:
            _log(f'  After filters: {len(data):,} rows ready for encoding '
                 f'(was {pre_filter_count:,})')

        # Log memory so we know how close we are to the 2GB cgroup limit
        def _log_mem(tag):
            try:
                import psutil
                mb = psutil.Process().memory_info().rss / (1024 * 1024)
                _log(f'  [mem:{tag}] {mb:.0f}MB RSS')
            except Exception:
                pass
        _log_mem('pre-encode')

        embedder = _get_embedder(_log)
        texts = [d['text'] for d in data]
        cats = [d['category'] for d in data]
        sevs = [d['severity'] for d in data]
        # v5.89.42: preserve finding_ids alongside texts so the audit
        # queue can reference the source ml_finding_labels rows
        finding_ids = [d['id'] for d in data]

        # Chunked encoding. chunk_size was 2000 in v5.86.54 which OOMed during
        # encoding at 15K rows — the transient torch activation tensors during
        # forward passes are the real memory peak, not the output matrix.
        # 500 rows/chunk × 32-batch = much smaller transient peak. Also gc.collect()
        # between chunks to force torch to release intermediate buffers.
        import gc
        chunk_size = 500
        encode_batch = 32
        n_texts = len(texts)
        _log(f'Encoding {n_texts} texts in chunks of {chunk_size} (batch={encode_batch})...')
        emb_chunks = []
        for start in range(0, n_texts, chunk_size):
            end = min(start + chunk_size, n_texts)
            chunk = embedder.encode(texts[start:end], batch_size=encode_batch, show_progress_bar=False)
            emb_chunks.append(chunk)
            if n_texts > chunk_size and (end % 2000 == 0 or end == n_texts):
                _log(f'  Encoded {end}/{n_texts} ({end*100//n_texts}%)')
                _log_mem('encoding')
            gc.collect()  # release torch intermediate tensors immediately
        emb = np.vstack(emb_chunks)
        del emb_chunks
        gc.collect()
        _log(f'Encoded: {emb.shape} embedding matrix')
        _log_mem('post-encode')

        cat_enc = LabelEncoder().fit(cats)
        sev_enc = LabelEncoder().fit(sevs)
        y_cat = cat_enc.transform(cats)
        y_sev = sev_enc.transform(sevs)

        # v5.89.36: also split indices so we can grab the original texts for
        # test-set rows. Used later for misclassification diagnostics.
        # texts_te kept; texts_tr is discarded along with `texts` below.
        idx_all = np.arange(len(cats))
        try:
            X_tr, X_te, yc_tr, yc_te, ys_tr, ys_te, idx_tr, idx_te = train_test_split(
                emb, y_cat, y_sev, idx_all, test_size=0.2, random_state=42, stratify=y_cat)
        except ValueError:
            X_tr, X_te, yc_tr, yc_te, ys_tr, ys_te, idx_tr, idx_te = train_test_split(
                emb, y_cat, y_sev, idx_all, test_size=0.2, random_state=42)
        _log(f'Train/test split: {len(X_tr)} train, {len(X_te)} test')
        # v5.89.36: keep test-set texts for misclassification logging.
        # ~10MB for 1748 strings × ~500 chars — negligible vs ~1.4GB peak.
        texts_te = [texts[i] for i in idx_te]
        # v5.89.42: also keep test-set finding_ids for audit queue population.
        # ~16KB for 1748 integers — negligible.
        finding_ids_te = [finding_ids[i] for i in idx_te]
        del emb, texts, cats, sevs, y_cat, y_sev, idx_all, idx_tr, finding_ids
        gc.collect()
        _log_mem('post-split')

        # Class weights — inverse frequency. Tells XGBoost: "predicting a rare
        # class wrong is N× worse than predicting common class wrong."
        # Without this, severity classifier ignores 'critical' (49/56K = 0.09%)
        # because predicting 'moderate' is statistically rational.
        from collections import Counter as _C
        _cat_counts_arr = _C(yc_tr.tolist())
        _sev_counts_arr = _C(ys_tr.tolist())
        _n_cat = len(yc_tr)
        _n_sev = len(ys_tr)
        # Weight = total_samples / (n_classes × class_count). Standard sklearn formula.
        cat_weights = np.array([
            _n_cat / (len(_cat_counts_arr) * _cat_counts_arr[y]) for y in yc_tr
        ], dtype=np.float32)
        sev_weights = np.array([
            _n_sev / (len(_sev_counts_arr) * _sev_counts_arr[y]) for y in ys_tr
        ], dtype=np.float32)
        _log(f'Class weights — category: min={cat_weights.min():.2f} max={cat_weights.max():.2f}')
        _log(f'Class weights — severity: min={sev_weights.min():.2f} max={sev_weights.max():.2f}')

        # Train category
        _log('')
        _log('--- Category Classifier ---')
        n_trees = 500 if len(data) > 10000 else 300
        cm = xgb.XGBClassifier(n_estimators=n_trees, max_depth=7, learning_rate=0.05,
            min_child_weight=2, subsample=0.8, colsample_bytree=0.8,
            objective='multi:softprob', eval_metric='mlogloss', n_jobs=1, random_state=42,
            early_stopping_rounds=30)
        cm.fit(X_tr, yc_tr, sample_weight=cat_weights, eval_set=[(X_te, yc_te)], verbose=False)
        cp = cm.predict(X_te)
        ca = accuracy_score(yc_te, cp)
        _emit_classification_report(_log, yc_te, cp, list(cat_enc.classes_))
        _log(f'Category accuracy: {ca:.1%}', 'success' if ca >= 0.75 else 'warn')

        # v5.89.36: confusion matrix + top confusion pairs + sample
        # misclassifications. Surfaces WHERE the model fails, not just
        # aggregate accuracy — gives operator the evidence base for
        # deciding which categories need targeted improvement.
        _emit_confusion_diagnostics(
            _log, yc_te, cp, list(cat_enc.classes_), texts_te,
            label='Category', max_pairs=6, examples_per_pair=2,
        )

        # v5.89.42: persist a stratified sample of category misclassifications
        # to ml_label_audit_queue. Operator reviews these via
        # /admin/labels/audit. ~120 rows for category errors distributed
        # across top confusion pairs, plus 20 high-confidence-wrong for
        # diagnostic value. The severity-names-for-each-row array is
        # the original sevs for these test-set rows (needed because the
        # severity classifier hasn't run yet at this point).
        #
        # We need the per-row original severity string. Pull from sev_enc
        # since we still have ys_te around.
        try:
            sevs_for_te = list(sev_enc.inverse_transform(ys_te))
        except Exception:
            sevs_for_te = []
        try:
            cat_conf_proba = cm.predict_proba(X_te)
            cat_conf_max = cat_conf_proba.max(axis=1)
        except Exception:
            cat_conf_max = None
        _persist_audit_queue(
            _log=_log,
            training_job_id=job_id,
            y_true=yc_te,
            y_pred=cp,
            confidences=cat_conf_max,
            target_names=list(cat_enc.classes_),
            severity_names_for_each_row=sevs_for_te,
            texts=texts_te,
            finding_ids=finding_ids_te,
            queue_type='category',
            target_count=120,
            high_conf_count=20,
        )

        # v5.87.0: Calibrate confidence scores so predict_proba outputs genuine
        # probabilities. Raw XGBoost softmax is overconfident — it can output
        # 0.95 on predictions that are right only 70% of the time. Isotonic
        # regression on a holdout set fixes this.
        #
        # We calibrate on the test set (cv='prefit'), which uses the held-out
        # data to map raw probas to empirical accuracy. Inference code then
        # wraps the calibrated model transparently.
        _log('  Calibrating probability outputs (isotonic regression)...')
        from sklearn.calibration import CalibratedClassifierCV
        cm_calibrated = CalibratedClassifierCV(cm, method='isotonic', cv='prefit')
        cm_calibrated.fit(X_te, yc_te)
        # Sanity-check: calibration shouldn't change top-1 accuracy much
        cp_cal = cm_calibrated.predict(X_te)
        ca_cal = accuracy_score(yc_te, cp_cal)
        _log(f'  Post-calibration accuracy: {ca_cal:.1%} (was {ca:.1%})')

        # Measure calibration quality: bucket predictions by confidence,
        # compare bucket accuracy to bucket mean confidence. Well-calibrated
        # model has |accuracy - confidence| small in each bucket.
        cat_probas_cal = cm_calibrated.predict_proba(X_te)
        cat_max_confs = cat_probas_cal.max(axis=1)
        for low, high in [(0.85, 1.01), (0.70, 0.85), (0.50, 0.70), (0.0, 0.50)]:
            mask = (cat_max_confs >= low) & (cat_max_confs < high)
            if mask.sum() > 0:
                bucket_acc = accuracy_score(yc_te[mask], cp_cal[mask])
                _log(f'    Conf {low:.2f}-{high:.2f}: n={mask.sum()} bucket_acc={bucket_acc:.1%} mean_conf={cat_max_confs[mask].mean():.2f}')

        cm.save_model(os.path.join(models_dir, 'finding_category.xgb'))
        pickle.dump(cat_enc, open(os.path.join(models_dir, 'category_encoder.pkl'), 'wb'))

        # v5.89.83 CRITICAL GUARD: CalibratedClassifierCV(cv='prefit') fit on
        # the test split silently drops any class that has zero examples in
        # that split. A calibrator with fewer classes than the encoder breaks
        # inference: the dropped class can never be predicted, and argmax
        # indices decode against a mismatched table → confident-WRONG output.
        # (This is exactly the bug that made roof_exterior unpredictable and
        # sent roof findings to 'plumbing'.) Only trust the calibrator if it
        # covers every class; otherwise skip it and let inference use the
        # complete raw XGBoost model.
        cal_path = os.path.join(models_dir, 'category_calibrator.pkl')
        n_cal = len(getattr(cm_calibrated, 'classes_', []))
        n_enc = len(cat_enc.classes_)
        if n_cal == n_enc:
            pickle.dump(cm_calibrated, open(cal_path, 'wb'))
            _log(f'  >> Saved finding_category.xgb + category_calibrator.pkl ({n_cal} classes)')
        else:
            # Remove any stale calibrator so inference doesn't load an old broken one
            try:
                if os.path.exists(cal_path):
                    os.remove(cal_path)
            except Exception:
                pass
            _log(f'  >> WARNING: calibrator covers only {n_cal}/{n_enc} classes '
                 f'(a category was absent from the test split). NOT saving calibrator — '
                 f'inference will use raw XGBoost (all {n_enc} classes). '
                 f'To restore calibration, ensure every category appears in the test split '
                 f'(stratified split or more data for rare categories).')
            _log('  >> Saved finding_category.xgb + category_encoder.pkl (no calibrator)')
        cm = None
        cp = None
        cm_calibrated = None
        yc_tr = None
        yc_te = None
        gc.collect()

        # Train severity
        _log('')
        _log('--- Severity Classifier ---')
        sm = xgb.XGBClassifier(n_estimators=n_trees, max_depth=7, learning_rate=0.05,
            min_child_weight=2, subsample=0.8, colsample_bytree=0.8,
            objective='multi:softprob', eval_metric='mlogloss', n_jobs=1, random_state=42,
            early_stopping_rounds=30)
        sm.fit(X_tr, ys_tr, sample_weight=sev_weights, eval_set=[(X_te, ys_te)], verbose=False)
        sp = sm.predict(X_te)
        sa = accuracy_score(ys_te, sp)
        _emit_classification_report(_log, ys_te, sp, list(sev_enc.classes_))
        _log(f'Severity accuracy: {sa:.1%}', 'success' if sa >= 0.75 else 'warn')

        # v5.89.36: same diagnostics as Category — confusion matrix + top
        # pairs + samples. 4 severity classes means at most 12 off-diagonal
        # cells, so max_pairs=4 is enough to cover the meaningful ones.
        _emit_confusion_diagnostics(
            _log, ys_te, sp, list(sev_enc.classes_), texts_te,
            label='Severity', max_pairs=4, examples_per_pair=2,
        )

        # v5.89.42: persist severity misclassifications to audit queue.
        # ~60 rows. No need for high-conf bucket — severity has only 4
        # classes so confusions are mostly between adjacent levels, all
        # of which are diagnostically valuable to audit.
        try:
            sev_conf_proba = sm.predict_proba(X_te)
            sev_conf_max = sev_conf_proba.max(axis=1)
        except Exception:
            sev_conf_max = None
        _persist_audit_queue(
            _log=_log,
            training_job_id=job_id,
            y_true=ys_te,
            y_pred=sp,
            confidences=sev_conf_max,
            target_names=list(sev_enc.classes_),
            severity_names_for_each_row=None,  # not used for severity queue
            texts=texts_te,
            finding_ids=finding_ids_te,
            queue_type='severity',
            target_count=60,
            high_conf_count=0,
        )

        # v5.87.0: Same calibration treatment for severity.
        _log('  Calibrating probability outputs (isotonic regression)...')
        sm_calibrated = CalibratedClassifierCV(sm, method='isotonic', cv='prefit')
        sm_calibrated.fit(X_te, ys_te)
        sp_cal = sm_calibrated.predict(X_te)
        sa_cal = accuracy_score(ys_te, sp_cal)
        _log(f'  Post-calibration accuracy: {sa_cal:.1%} (was {sa:.1%})')

        sev_probas_cal = sm_calibrated.predict_proba(X_te)
        sev_max_confs = sev_probas_cal.max(axis=1)
        for low, high in [(0.85, 1.01), (0.70, 0.85), (0.50, 0.70), (0.0, 0.50)]:
            mask = (sev_max_confs >= low) & (sev_max_confs < high)
            if mask.sum() > 0:
                bucket_acc = accuracy_score(ys_te[mask], sp_cal[mask])
                _log(f'    Conf {low:.2f}-{high:.2f}: n={mask.sum()} bucket_acc={bucket_acc:.1%} mean_conf={sev_max_confs[mask].mean():.2f}')

        # Report the key number: what % of predictions clear our 0.85 threshold?
        pct_cat_above_85 = float((cat_max_confs >= 0.85).mean() * 100)
        pct_sev_above_85 = float((sev_max_confs >= 0.85).mean() * 100)
        _log('')
        _log(f'Calibrated confidence ≥ 0.85: category {pct_cat_above_85:.0f}% · severity {pct_sev_above_85:.0f}%')

        sm.save_model(os.path.join(models_dir, 'finding_severity.xgb'))
        pickle.dump(sev_enc, open(os.path.join(models_dir, 'severity_encoder.pkl'), 'wb'))

        # v5.89.83: same class-coverage guard as the category calibrator.
        sev_cal_path = os.path.join(models_dir, 'severity_calibrator.pkl')
        n_sev_cal = len(getattr(sm_calibrated, 'classes_', []))
        n_sev_enc = len(sev_enc.classes_)
        if n_sev_cal == n_sev_enc:
            pickle.dump(sm_calibrated, open(sev_cal_path, 'wb'))
            _log(f'  >> Saved finding_severity.xgb + severity_calibrator.pkl ({n_sev_cal} classes)')
        else:
            try:
                if os.path.exists(sev_cal_path):
                    os.remove(sev_cal_path)
            except Exception:
                pass
            _log(f'  >> WARNING: severity calibrator covers only {n_sev_cal}/{n_sev_enc} classes. '
                 f'NOT saving — inference will use raw XGBoost.')
            _log('  >> Saved finding_severity.xgb + severity_encoder.pkl (no calibrator)')

        # v5.89.36: release the test-set texts that were preserved through
        # the train/test split for misclassification diagnostics. ~10MB,
        # consistent with the existing memory hygiene pattern.
        try:
            del texts_te
        except Exception:
            pass
        try:
            del finding_ids_te  # v5.89.42: also release the audit-queue IDs
        except Exception:
            pass
        gc.collect()

        _update_results(job_id, {'Finding Classifier': {
            'category': f'{ca_cal:.1%}', 'severity': f'{sa_cal:.1%}',
            'category_confident_pct': f'{pct_cat_above_85:.0f}%',
            'severity_confident_pct': f'{pct_sev_above_85:.0f}%',
            'data_points': len(data), 'augmented': aug_count,
            'calibrated': True,
            'status': 'READY' if ca_cal >= 0.75 and sa_cal >= 0.75 else 'MARGINAL',
        }})

        # v5.87.0: Release all remaining classifier state before subprocess
        # exits. Cost predictor runs in a separate subprocess but the subprocess
        # orchestrator re-imports sklearn/xgboost/sentence-transformers; keeping
        # these references alive longer than needed risks OOM during the handoff.
        sm = None
        sm_calibrated = None
        sp = None
        sp_cal = None
        X_tr = None
        X_te = None
        ys_tr = None
        ys_te = None
        cat_max_confs = None
        sev_max_confs = None
        cat_probas_cal = None
        sev_probas_cal = None
        gc.collect()
    except Exception as e:
        _log(f'Finding Classifier FAILED: {e}\n{traceback.format_exc()[:500]}', 'error')
        _update_results(job_id, {'Finding Classifier': {'status': 'FAILED', 'error': str(e)[:200]}})
        raise


# ── Step 2: Contradiction Detector ────────────────────────────────────────────

def train_contradiction_detector(job_id):
    """Train contradiction detector. ~500MB peak memory (smaller dataset)."""
    import numpy as np
    from sklearn.preprocessing import LabelEncoder
    from sklearn.model_selection import train_test_split
    from sklearn.metrics import accuracy_score
    import xgboost as xgb
    from models import MLContradictionPair

    t_start = time.time()
    _log = _make_logger(job_id, t_start)
    base_dir = os.path.dirname(os.path.abspath(__file__))
    # v5.89.55: persistent disk
    models_dir = get_models_dir()

    _log('═══ MODEL 3: CONTRADICTION DETECTOR ═══', 'header')
    try:
        rows = MLContradictionPair.query.all()
        _log(f'Loaded {len(rows)} raw contradiction pairs from database')
        data = []
        boilerplate = ["DISCLAIMER", "NOT hold us responsible", "MOLD DISCLAIMER",
            "not a qualified", "MAINTENANCE: Items marked", "intended to reduce",
            "you agree NOT", "non-discovery of any patent", "limitations of the inspection"]
        bp_removed = 0
        for r in rows:
            finding = (r.inspector_finding or '').strip()
            label = (r.label or '').strip()
            seller = (r.seller_claim or '').strip()
            if not finding or not label or len(finding) < 15:
                continue
            if any(bp.upper() in finding.upper() for bp in boilerplate):
                bp_removed += 1
                continue
            combined = (seller or '(not disclosed)') + ' [SEP] ' + finding
            data.append({'text': combined, 'label': label})

        # Dedup
        seen = set()
        deduped = []
        for d in data:
            if d['text'] not in seen:
                seen.add(d['text'])
                deduped.append(d)
        data = deduped
        if bp_removed:
            _log(f'Removed {bp_removed} boilerplate rows')
        _log(f'After cleaning: {len(data)} unique pairs')
        label_counts = Counter(d['label'] for d in data)
        _log('')
        _emit_distribution(_log, 'Label distribution', label_counts)

        unique_labels = list(set(d['label'] for d in data))
        if len(data) < 20 or len(unique_labels) < 2:
            _update_results(job_id, {'Contradiction Detector': {'status': 'NOT ENOUGH DATA', 'data_points': len(data)}})
            return

        embedder = _get_embedder(_log)
        import gc
        _log(f'Encoding {len(data)} pairs in chunks of 500...')
        texts = [d['text'] for d in data]
        labels = [d['label'] for d in data]
        emb_chunks = []
        for start in range(0, len(texts), 500):
            end = min(start + 500, len(texts))
            chunk = embedder.encode(texts[start:end], batch_size=32, show_progress_bar=False)
            emb_chunks.append(chunk)
            gc.collect()
        import numpy as _np
        emb = _np.vstack(emb_chunks) if len(emb_chunks) > 1 else emb_chunks[0]
        del emb_chunks
        gc.collect()
        c_enc = LabelEncoder().fit(labels)
        y_c = c_enc.transform(labels)

        n_cls = len(unique_labels)
        obj = 'binary:logistic' if n_cls == 2 else 'multi:softprob'
        metric = 'logloss' if n_cls == 2 else 'mlogloss'

        try:
            cX_tr, cX_te, cy_tr, cy_te = train_test_split(emb, y_c, test_size=0.2, random_state=42, stratify=y_c)
        except ValueError:
            cX_tr, cX_te, cy_tr, cy_te = train_test_split(emb, y_c, test_size=0.2, random_state=42)
        _log(f'Split: {len(cX_tr)} train, {len(cX_te)} test')

        _log('')
        _log('--- Contradiction Classifier ---')
        c_model = xgb.XGBClassifier(n_estimators=300, max_depth=6, learning_rate=0.08,
            min_child_weight=2, subsample=0.8, colsample_bytree=0.8,
            objective=obj, eval_metric=metric, n_jobs=1, random_state=42)
        c_model.fit(cX_tr, cy_tr, eval_set=[(cX_te, cy_te)], verbose=False)
        c_pred = c_model.predict(cX_te)
        c_acc = accuracy_score(cy_te, c_pred)
        _emit_classification_report(_log, cy_te, c_pred, list(c_enc.classes_))
        _log(f'Contradiction accuracy: {c_acc:.1%}', 'success' if c_acc >= 0.90 else 'warn')
        c_model.save_model(os.path.join(models_dir, 'contradiction_detector.xgb'))
        pickle.dump(c_enc, open(os.path.join(models_dir, 'contradiction_encoder.pkl'), 'wb'))
        _log('  >> Saved contradiction_detector.xgb + contradiction_encoder.pkl')

        _update_results(job_id, {'Contradiction Detector': {
            'accuracy': f'{c_acc:.1%}', 'data_points': len(data),
            'status': 'READY' if c_acc >= 0.75 else 'MARGINAL',
        }})
    except Exception as e:
        _log(f'Contradiction Detector FAILED: {e}\n{traceback.format_exc()[:500]}', 'error')
        _update_results(job_id, {'Contradiction Detector': {'status': 'FAILED', 'error': str(e)[:200]}})
        raise


# ── Step 3: Cost Predictor ────────────────────────────────────────────────────

def train_cost_predictor(job_id):
    """Train repair cost regressor. ~800MB peak (embedding + feature matrix)."""
    import numpy as np
    import pandas as pd
    from sklearn.model_selection import train_test_split
    from sklearn.metrics import mean_absolute_error, r2_score
    import xgboost as xgb
    from models import Analysis, Property

    t_start = time.time()
    _log = _make_logger(job_id, t_start)
    base_dir = os.path.dirname(os.path.abspath(__file__))
    # v5.89.55: persistent disk
    models_dir = get_models_dir()

    _log('═══ MODEL 2: REPAIR COST PREDICTOR ═══', 'header')
    try:
        cost_rows = []
        # v5.89.356: the predictor used to train on (a) the repair_estimate
        # breakdown of past analyses, which is this estimator's own output, and
        # (b) BASELINE_COSTS, which is its own lookup table. That taught the
        # model to reproduce the heuristic it was meant to improve. Only
        # observed costs are used now: crawled market data (MLCostData),
        # contractor job completions with a final price, and buyer post-close
        # surveys. Analyses and baselines are no longer training rows.
        _SURVEY_RANGE_MID = {
            'under_1k': 600, '1k_5k': 3000, '5k_15k': 10000,
            '15k_30k': 22500, '30k_plus': 40000,
        }
        try:
            from models import ContractorJobCompletion
            jobs = ContractorJobCompletion.query.filter(
                ContractorJobCompletion.won_job.is_(True),
                ContractorJobCompletion.final_price.isnot(None),
                ContractorJobCompletion.final_price > 0,
            ).all()
            added_jobs = 0
            for j in jobs:
                systems = [x.strip().lower() for x in (j.work_completed or '').split(',') if x.strip()]
                if not systems:
                    continue
                share = float(j.final_price) / len(systems)
                for sysname in systems:
                    cost_rows.append({
                        'text': f'{sysname} repair completed by contractor',
                        'category': sysname, 'severity': 'moderate',
                        'cost_mid': share, 'zip': j.zip_code or '', 'price': 0,
                    })
                    added_jobs += 1
            if jobs:
                _log(f'Contractor completions: {added_jobs} rows from {len(jobs)} won jobs')
        except Exception as job_err:
            _log(f'Contractor completion data skipped: {job_err}', 'warn')
        try:
            from models import PostCloseSurvey
            surveys = PostCloseSurvey.query.filter(
                PostCloseSurvey.status == 'completed',
                PostCloseSurvey.repair_cost_range.isnot(None),
            ).all()
            added_surveys = 0
            for sv in surveys:
                mid = _SURVEY_RANGE_MID.get(sv.repair_cost_range or '')
                if not mid:
                    continue
                try:
                    systems = _json.loads(sv.repairs_needed or '[]')
                except Exception:
                    systems = []
                systems = [str(x).strip().lower() for x in systems if str(x).strip()] or ['general']
                share = mid / len(systems)
                for sysname in systems:
                    cost_rows.append({
                        'text': f'{sysname} repair reported by buyer after close',
                        'category': sysname, 'severity': 'moderate',
                        'cost_mid': share, 'zip': '', 'price': float(sv.final_price or 0),
                    })
                    added_surveys += 1
            if surveys:
                _log(f'Post-close surveys: {added_surveys} rows from {len(surveys)} surveys')
        except Exception as sv_err:
            _log(f'Post-close survey data skipped: {sv_err}', 'warn')

        # External crawled data
        COST_BOUNDS = {
            'roof_exterior':        (800, 50000),
            'foundation_structure': (1000, 80000),
            'electrical':           (200, 25000),
            'plumbing':             (150, 20000),
            'hvac_systems':         (300, 30000),
            'environmental':        (500, 40000),
            'general':              (500, 30000),
        }
        try:
            from models import MLCostData
            # Filter EXCLUDED:* rows — these were marked by the audit endpoint
            # for known-bad data (e.g., 'electrical panel' priced like a full rewire).
            crawled = MLCostData.query.filter(
                ~MLCostData.source.like('EXCLUDED:%')
            ).all()
            added_crawled = 0
            filtered_crawled = 0
            for c in crawled:
                if not c.cost_mid or c.cost_mid <= 0:
                    continue
                cat = c.category or 'general'
                bounds = COST_BOUNDS.get(cat, (500, 50000))
                if c.cost_mid < bounds[0] or c.cost_mid > bounds[1]:
                    filtered_crawled += 1
                    continue
                cost_rows.append({
                    'text': c.finding_text[:200], 'category': cat,
                    'severity': c.severity or 'moderate', 'cost_mid': c.cost_mid,
                    'zip': c.zip_code or '', 'price': 0,
                })
                added_crawled += 1
            if crawled:
                _log(f'External data: {added_crawled} usable, {filtered_crawled} filtered as outliers (from {len(crawled)} total)')
        except Exception as crawl_err:
            _log(f'Crawled cost data skipped: {crawl_err}', 'warn')

        # Dedup
        seen = set()
        deduped = []
        for d in cost_rows:
            key = d['text'].lower()[:80]
            if key not in seen:
                seen.add(key)
                deduped.append(d)
        cost_rows = deduped
        _log(f'After dedup: {len(cost_rows)} unique cost entries')

        if len(cost_rows) < 10:
            _log(f'Only {len(cost_rows)} cost entries — need 10+', 'warn')
            _update_results(job_id, {'Repair Cost': {'status': 'NOT ENOUGH DATA', 'data_points': len(cost_rows)}})
            return

        # Hard row cap (same rationale as finding_classifier — cgroup-aware
        # memory reporting on Render is unreliable, so use a conservative fixed cap).
        MAX_COST_ROWS = 5000
        if len(cost_rows) > MAX_COST_ROWS:
            _log(f'⚠ Dataset has {len(cost_rows):,} cost entries — capping to {MAX_COST_ROWS:,} (random sample) for 2GB RAM', 'warn')
            import random
            random.seed(42)
            cost_rows = random.sample(cost_rows, MAX_COST_ROWS)

        rdf = pd.DataFrame(cost_rows)
        rdf = rdf[rdf['cost_mid'] > 0]
        _log('')
        _log(f'Cost range: ${rdf["cost_mid"].min():,.0f} — ${rdf["cost_mid"].max():,.0f}')
        _log(f'Mean: ${rdf["cost_mid"].mean():,.0f}, Median: ${rdf["cost_mid"].median():,.0f}')

        # Per-category breakdown — matches train.sh detail level
        try:
            _log('')
            _log('By category:')
            for cat, grp in sorted(rdf.groupby('category'), key=lambda x: -len(x[1])):
                n = len(grp)
                avg = grp['cost_mid'].mean()
                lo = grp['cost_mid'].min()
                hi = grp['cost_mid'].max()
                _log(f'  {cat:30s} n={n:3d}  avg=${avg:,.0f}  range=${lo:,.0f}-${hi:,.0f}')
        except Exception as e:
            _log(f'  (per-category breakdown failed: {e})', 'warn')

        # Per-severity breakdown
        try:
            _log('')
            _log('By severity:')
            for sev, grp in sorted(rdf.groupby('severity'), key=lambda x: -len(x[1])):
                n = len(grp)
                avg = grp['cost_mid'].mean()
                _log(f'  {sev:30s} n={n:3d}  avg=${avg:,.0f}')
        except Exception as e:
            _log(f'  (per-severity breakdown failed: {e})', 'warn')

        # Memory logger
        def _log_mem(tag):
            try:
                import psutil
                mb = psutil.Process().memory_info().rss / (1024 * 1024)
                _log(f'  [mem:{tag}] {mb:.0f}MB RSS')
            except Exception:
                pass
        _log_mem('pre-encode')

        import gc
        embedder = _get_embedder(_log)
        # Smaller chunks to reduce transient torch activation memory during encoding.
        # Same rationale as finding_classifier — see v5.86.55 notes above.
        chunk_size = 500
        encode_batch = 32
        cost_texts = rdf['text'].tolist()
        n_cost = len(cost_texts)
        _log(f'Encoding {n_cost} cost entries in chunks of {chunk_size} (batch={encode_batch})...')
        cost_emb_chunks = []
        for start in range(0, n_cost, chunk_size):
            end = min(start + chunk_size, n_cost)
            chunk = embedder.encode(cost_texts[start:end], batch_size=encode_batch, show_progress_bar=False)
            cost_emb_chunks.append(chunk)
            if n_cost > chunk_size and (end % 2000 == 0 or end == n_cost):
                _log(f'  Encoded {end}/{n_cost} ({end*100//n_cost}%)')
                _log_mem('encoding')
            gc.collect()
        emb = np.vstack(cost_emb_chunks)
        del cost_emb_chunks
        gc.collect()
        _log_mem('post-encode')

        cat_dummies = pd.get_dummies(rdf['category'], prefix='cat')
        sev_dummies = pd.get_dummies(rdf['severity'], prefix='sev')
        # Preserve column names BEFORE the delete — used in feature_meta below
        cat_cols = list(cat_dummies.columns)
        sev_cols = list(sev_dummies.columns)
        import re
        rdf['zip_num'] = rdf['zip'].apply(
            lambda z: float(re.search(r'\b(\d{5})\b', str(z)).group(1)) / 100000 if re.search(r'\b(\d{5})\b', str(z)) else 0)
        rdf['price_norm'] = rdf['price'].fillna(0) / 1_000_000

        structured = np.hstack([cat_dummies.values, sev_dummies.values, rdf[['zip_num', 'price_norm']].values]).astype(np.float32)
        X_all = np.hstack([emb.astype(np.float32, copy=False), structured])
        # v5.86.96: Prefer reassignment-to-None over `del` — `del` makes the
        # variable genuinely unbound, so any downstream reference raises
        # UnboundLocalError with the confusing message "cannot access local
        # variable 'X' where it is not associated with a value". That error
        # was observed in production (07:09 AM 2026-04-23) with cat_dummies.
        # Setting to None achieves the same memory release (refcount → 0,
        # immediate GC for large numpy/pandas objects) without the footgun.
        emb = None
        structured = None
        cat_dummies = None
        sev_dummies = None
        import gc
        gc.collect()
        emb_dim = 384
        struct_dim = X_all.shape[1] - emb_dim
        _log(f'Feature matrix: {X_all.shape} ({emb_dim} embedding + {struct_dim} structured)')
        y_cost = np.log1p(rdf['cost_mid'].values).astype(np.float32)

        X_tr, X_te, y_tr, y_te = train_test_split(X_all, y_cost, test_size=0.2, random_state=42)
        del X_all, y_cost
        gc.collect()
        _log(f'Split: train={len(X_tr)}, test={len(X_te)}')

        _log('')
        _log('--- Cost Predictor (quantile regression, log-scale) ---')
        # v5.87.0: Train THREE quantile regressors (p10, p50, p90) instead of
        # a single point estimate. This gives us:
        #   - p50 as the primary prediction (same role as the old single model)
        #   - p10 and p90 as the low/high bounds of a real 80% prediction interval
        #   - Confidence = narrowness of band relative to median. Narrow band
        #     (p10 close to p90) = model is confident; wide band = uncertain.
        #
        # Motivation: enables the "ML used only when confidence ≥ 0.85"
        # architectural guarantee across all models. Previously cost had no
        # confidence signal and always fired. Now cost gates on a real
        # distributional uncertainty measure.
        #
        # Memory discipline: train three models sequentially with explicit
        # reference-drop between them so peak RSS stays under 1.2GB on Render.
        n_cost_trees = 500 if len(rdf) > 5000 else 300

        def _train_quantile_model(alpha: float, label: str):
            """Train one quantile regressor at alpha ∈ (0, 1)."""
            m = xgb.XGBRegressor(
                n_estimators=n_cost_trees, max_depth=7, learning_rate=0.05,
                min_child_weight=3, subsample=0.8, colsample_bytree=0.8,
                objective='reg:quantileerror', quantile_alpha=alpha,
                n_jobs=1, random_state=42,
            )
            m.fit(X_tr, y_tr, eval_set=[(X_te, y_te)], verbose=False)
            _log(f'  ✓ Trained {label} (α={alpha:.2f})')
            _log_mem(f'post-fit {label}')
            return m

        _log(f'Training 3 quantile models (n_estimators={n_cost_trees}, depth=7)...')
        cost_model_p10 = _train_quantile_model(0.10, 'p10 (low)')
        gc.collect()
        cost_model_p50 = _train_quantile_model(0.50, 'p50 (median)')
        gc.collect()
        cost_model_p90 = _train_quantile_model(0.90, 'p90 (high)')
        gc.collect()

        # Evaluate on test set — use p50 as the primary point estimate
        y_pred_p50 = np.expm1(cost_model_p50.predict(X_te))
        y_pred_p10 = np.expm1(cost_model_p10.predict(X_te))
        y_pred_p90 = np.expm1(cost_model_p90.predict(X_te))
        y_actual = np.expm1(y_te)

        # Capture training set length for the sample-predictions log below,
        # then release the training arrays since they're no longer needed.
        n_train = len(X_tr)
        X_tr = None
        X_te = None
        y_tr = None
        y_te = None
        gc.collect()

        mae = mean_absolute_error(y_actual, y_pred_p50)
        r2 = r2_score(y_actual, y_pred_p50)
        pct_err = float(np.median(np.abs(y_actual - y_pred_p50) / np.maximum(y_actual, 1) * 100))

        # Interval calibration: what % of actuals fall within [p10, p90]?
        # If the model is well-calibrated, this should be ~80%.
        in_interval = float(np.mean((y_actual >= y_pred_p10) & (y_actual <= y_pred_p90)) * 100)

        # Confidence distribution: how tight are our bands?
        # relative_width = (p90 - p10) / p50. Smaller = more confident.
        # We convert to a 0-1 confidence score via exp decay.
        rel_width = (y_pred_p90 - y_pred_p10) / np.maximum(y_pred_p50, 1)
        # Confidence mapping: narrow band (rel_width ~0.3) → conf ≈ 0.93
        # Reasonable band (rel_width ~0.7) → conf ≈ 0.85 (our threshold)
        # Wide band (rel_width > 2.0) → conf < 0.60
        # Using exp(-rel_width/4.0) as the decay curve.
        conf_scores = np.exp(-rel_width / 4.0).clip(0.0, 1.0)
        pct_above_85 = float(np.mean(conf_scores >= 0.85) * 100)
        mean_conf = float(np.mean(conf_scores))

        _log('')
        _log(f'  Point estimate (p50):')
        _log(f'    Mean Absolute Error:    ${mae:,.0f}')
        _log(f'    Median % Error:         {pct_err:.0f}%')
        _log(f'    R-squared:              {r2:.3f}', 'success' if r2 >= 0.5 else 'warn')
        _log(f'  Interval calibration:')
        _log(f'    Actuals in [p10, p90]:  {in_interval:.1f}%  (target ~80%)')
        _log(f'    Mean confidence:        {mean_conf:.2f}')
        _log(f'    % at confidence ≥ 0.85: {pct_above_85:.1f}%',
             'success' if pct_above_85 >= 25 else 'warn')

        _log('')
        _log('  Sample predictions (actual · p10 | p50 | p90 · conf):')
        for i in range(min(8, len(y_actual))):
            try:
                desc = rdf.iloc[n_train+i]["text"][:40]
            except Exception:
                desc = '?'
            _log(f'    ${y_actual[i]:>7,.0f} · ${y_pred_p10[i]:>7,.0f}|${y_pred_p50[i]:>7,.0f}|${y_pred_p90[i]:>7,.0f} · {conf_scores[i]:.2f}  ({desc}...)')

        # Save all three models + legacy single-file filename for backward compat
        # (inference code in ml_inference.py must load all three or gracefully
        # degrade to p50-only when p10/p90 are missing from disk)
        cost_model_p10.save_model(os.path.join(models_dir, 'repair_cost_p10.xgb'))
        cost_model_p50.save_model(os.path.join(models_dir, 'repair_cost_p50.xgb'))
        cost_model_p90.save_model(os.path.join(models_dir, 'repair_cost_p90.xgb'))
        # Legacy path for existing inference code that loads repair_cost.xgb
        cost_model_p50.save_model(os.path.join(models_dir, 'repair_cost.xgb'))

        feature_meta = {
            'category_columns': cat_cols, 'severity_columns': sev_cols,
            'embedding_dim': 384, 'uses_log_transform': True,
            # v5.87.0: indicates this training run produced quantile models
            'quantile_version': 'v1',
            'quantile_alphas': [0.10, 0.50, 0.90],
            'confidence_decay_factor': 4.0,  # used by inference to reconstruct conf
        }
        pickle.dump(feature_meta, open(os.path.join(models_dir, 'cost_feature_meta.pkl'), 'wb'))
        _log('  >> Saved repair_cost_{p10,p50,p90}.xgb + cost_feature_meta.pkl')

        _update_results(job_id, {'Repair Cost': {
            'mae': f'${mae:,.0f}', 'median_pct_err': f'{pct_err:.0f}%',
            'r2': f'{r2:.3f}', 'data_points': len(cost_rows),
            'interval_calibration_pct': f'{in_interval:.0f}%',
            'mean_confidence': f'{mean_conf:.2f}',
            'pct_confident': f'{pct_above_85:.0f}%',
            'status': 'READY' if r2 >= 0.5 and pct_err <= 40 else 'MARGINAL',
        }})
    except Exception as e:
        tb = traceback.format_exc()
        _log(f'Repair Cost FAILED: {e}\n{tb[:1000]}', 'error')
        # v5.86.96: include last traceback frame in the error field so the UI
        # can show which line failed. Previously we showed only str(e), which
        # for UnboundLocalError is cryptic without the stack location.
        tb_lines = [ln.strip() for ln in tb.strip().splitlines()]
        last_frame = next((ln for ln in reversed(tb_lines) if 'File "' in ln and 'ml_training_pipeline' in ln), '')
        error_with_location = f'{str(e)[:160]} | {last_frame[:160]}' if last_frame else str(e)[:200]
        _update_results(job_id, {'Repair Cost': {'status': 'FAILED', 'error': error_with_location}})
        raise


# ── Step 4: Post-training (hot-reload + smoke tests + dashboard) ──────────────

def run_post_training(job_id):
    """Reload models into inference, run smoke tests, write dashboard, save history."""
    t_start = time.time()
    _log = _make_logger(job_id, t_start)
    base_dir = os.path.dirname(os.path.abspath(__file__))

    from admin_routes import _load_job_state, _save_job_state
    state = _load_job_state(job_id) or {}
    results = state.get('results') or {}
    started_at = state.get('started_at', t_start)

    _log('═══ RELOADING MODELS ═══', 'header')
    try:
        from ml_inference import init_ml_inference
        init_ml_inference(app_base_dir=base_dir)
        results['_reload'] = 'success'
        _log('Models hot-reloaded into inference pipeline', 'success')
    except Exception as e:
        results['_reload'] = f'failed: {e}'
        _log(f'Model reload failed: {e}', 'error')

    # Inference smoke tests
    _log('═══ INFERENCE SMOKE TESTS ═══', 'header')
    inference_results = {'passed': 0, 'failed': 0, 'skipped': 0, 'details': [], 'total': 0}
    try:
        from ml_inference_tests import run_inference_tests
        inference_results = run_inference_tests()
        for t in inference_results.get('details', []):
            icon = '✓' if t['status'] == 'PASS' else '✗' if t['status'] == 'FAIL' else '○'
            level = 'success' if t['status'] == 'PASS' else 'error' if t['status'] == 'FAIL' else 'info'
            model_short = t.get('model', '?').replace('FindingClassifier', 'FC').replace('ContradictionDetector', 'CD').replace('CostPredictor', 'Cost')
            if t['status'] == 'FAIL':
                if t.get('got_cat'):
                    cat_mark = '✓' if t.get('cat_ok') else '✗'
                    sev_mark = '✓' if t.get('sev_ok') else '✗'
                    conf_cat = f" ({t.get('cat_conf', 0):.0%})" if t.get('cat_conf') else ''
                    conf_sev = f" ({t.get('sev_conf', 0):.0%})" if t.get('sev_conf') else ''
                    _log(f'{icon} {model_short}: {t.get("input","")[:50]}', level)
                    _log(f'    {cat_mark} Category: expected={t.get("expected_cat")}  got={t["got_cat"]}{conf_cat}', level)
                    _log(f'    {sev_mark} Severity: expected={t.get("expected_sev")}  got={t["got_sev"]}{conf_sev}', level)
                elif t.get('expected_range'):
                    _log(f'{icon} {model_short}: {t.get("input","")[:50]}', level)
                    _log(f'    Expected: {t["expected_range"]}  Got: {t.get("got","?")}', level)
                elif t.get('got'):
                    _log(f'{icon} {model_short}: {t.get("input","")[:50]}', level)
                    _log(f'    Expected: {t.get("expected","?")}  Got: {t["got"]}  Conf: {t.get("confidence",0):.0%}', level)
                else:
                    _log(f'{icon} {model_short}: {t.get("input","")[:50]} — {t.get("reason","")}', level)
            else:
                detail = ''
                if t.get('got_cat'):
                    detail = f" → {t['got_cat']}/{t['got_sev']}"
                elif t.get('got'):
                    detail = f" → {t['got']}"
                elif t.get('status') == 'SKIP':
                    detail = f" — {t.get('reason','skipped')}"
                _log(f'{icon} {model_short}: {t.get("input","")[:50]}{detail}', level)
        _log(f'Results: {inference_results["passed"]} passed, {inference_results["failed"]} failed, {inference_results["skipped"]} skipped',
             'success' if inference_results['failed'] == 0 else 'warn')
        results['_inference_tests'] = {
            'passed': inference_results['passed'], 'failed': inference_results['failed'],
            'skipped': inference_results['skipped'],
            'total': inference_results.get('total', 0),
            'details': inference_results['details'],
        }
    except Exception as e:
        results['_inference_tests'] = {'error': str(e)[:200]}

    # Elapsed total time (since the web worker wrote started_at)
    elapsed = time.time() - started_at
    results['_elapsed'] = f'{elapsed:.1f}s'

    # Accuracy dashboard
    _log('', 'info')
    _log('═══ ACCURACY DASHBOARD ═══', 'header')
    fc = results.get('Finding Classifier', {})
    cd = results.get('Contradiction Detector', {})
    rc = results.get('Repair Cost', {})

    def _dash_line(model, metric, current, target, unit='%'):
        try:
            val = float(str(current).replace('%', '').replace('$', '').replace(',', ''))
            status = '✅' if val >= target else '❌'
        except Exception:
            status = '❌'
        _log(f'  {status} {model:25s} {metric:12s} {str(current):>8s} / {target}{unit}')

    if fc.get('category'):
        _dash_line('Finding Classifier', 'Category', fc['category'], 90)
        _dash_line('Finding Classifier', 'Severity', fc.get('severity', '?'), 85)
    if cd.get('accuracy'):
        _dash_line('Contradiction Detector', 'Accuracy', cd['accuracy'], 99)
    if rc.get('r2'):
        try:
            r2_pct = f"{float(rc['r2'])*100:.1f}%"
        except Exception:
            r2_pct = rc['r2']
        _dash_line('Repair Cost Predictor', 'R-squared', r2_pct, 85)
        _dash_line('Repair Cost Predictor', 'MAE', rc.get('mae', '?'), 1000, '')
        _dash_line('Repair Cost Predictor', 'Median err', rc.get('median_pct_err', '?'), 10)

    tests_passed = inference_results.get('passed', 0)
    tests_total = tests_passed + inference_results.get('failed', 0) + inference_results.get('skipped', 0)
    _log(f'  Inference tests: {tests_passed}/{tests_total} passed')
    _log(f'  Total time: {elapsed:.1f}s')
    _log('')

    # Save training history (best-effort)
    try:
        from models import db, MLTrainingRun
        run = MLTrainingRun(
            trigger='manual',
            elapsed_seconds=elapsed,
            fc_status=fc.get('status'),
            fc_category_acc=_parse_pct(fc.get('category')),
            fc_severity_acc=_parse_pct(fc.get('severity')),
            fc_data_points=fc.get('data_points'),
            fc_augmented=fc.get('augmented', 0),
            fc_error=(fc.get('error') or None) if fc.get('status') == 'FAILED' else None,
            cd_status=cd.get('status'),
            cd_accuracy=_parse_pct(cd.get('accuracy')),
            cd_data_points=cd.get('data_points'),
            cd_error=(cd.get('error') or None) if cd.get('status') == 'FAILED' else None,
            rc_status=rc.get('status'),
            rc_r2=_parse_float(rc.get('r2')),
            rc_mae=_parse_dollars(rc.get('mae')),
            rc_median_pct=_parse_pct(rc.get('median_pct_err')),
            rc_data_points=rc.get('data_points'),
            rc_error=(rc.get('error') or None) if rc.get('status') == 'FAILED' else None,
            inference_tested=True,
            inference_passed=inference_results.get('passed', 0),
            inference_failed=inference_results.get('failed', 0),
            inference_details=_json.dumps(inference_results.get('details', [])),
        )
        db.session.add(run)
        db.session.commit()
        results['_history_id'] = run.id
    except Exception as e:
        import logging
        logging.warning(f"ML training history save failed: {e}")
        try:
            from models import db as _db
            _db.session.rollback()
        except Exception:
            pass

    _log(f'Training complete in {elapsed:.1f}s', 'success')

    # Write the final 'log' into results too (frontend expects d._log)
    results['_log'] = (state.get('log') or [])
    state['results'] = results
    state['status'] = 'complete'
    state['elapsed_total'] = elapsed
    _save_job_state(job_id, state)


def _parse_pct(s):
    """Parse a percentage string like '90.4%' or '90.4' into a display-format float.
    Returns 90.4 (not 0.904) — the frontend adds the '%' suffix on render, so we
    preserve the display-format number in the DB. Matches the convention used by
    the original admin_routes.py training code.
    """
    try:
        return float(str(s).replace('%', ''))
    except Exception:
        return None


def _parse_float(s):
    try:
        return float(s)
    except Exception:
        return None


def _parse_dollars(s):
    try:
        return float(str(s).replace('$', '').replace(',', ''))
    except Exception:
        return None


# ── Entrypoint ────────────────────────────────────────────────────────────────

STEP_DISPATCH = {
    'finding_classifier': train_finding_classifier,
    'contradiction_detector': train_contradiction_detector,
    'cost_predictor': train_cost_predictor,
    'post_training': run_post_training,
}


def _validate_db_url_or_die():
    """v5.89.41: abort if DATABASE_URL doesn't look like real Postgres.

    Defense-in-depth against env-pollution from test_*.py module-load
    mutations leaking into a subprocess. Three failure modes:
      - DATABASE_URL not set → likely env-copy lost it
      - DATABASE_URL starts with sqlite: → test pollution
      - DATABASE_URL doesn't start with postgres:/postgresql: → unknown
        backend, refuse rather than guess

    Exits with code 2 (distinguishable from regular training failures
    which use code 1) and writes to stderr so the orchestrator's log
    pipeline captures it.
    """
    url = (os.environ.get('DATABASE_URL', '') or '').strip()
    if not url:
        print(
            '[pipeline] FATAL: DATABASE_URL is not set. '
            'Pipeline refuses to run without a real Postgres connection.',
            file=sys.stderr,
        )
        sys.exit(2)
    if url.startswith('sqlite:'):
        print(
            f'[pipeline] FATAL: DATABASE_URL points at SQLite ({url!r}). '
            f'Production training requires Postgres. This is almost certainly '
            f'env pollution from a test_*.py import — restart the web worker.',
            file=sys.stderr,
        )
        sys.exit(2)
    if not (url.startswith('postgres://') or url.startswith('postgresql://')
            or url.startswith('postgres+') or url.startswith('postgresql+')):
        print(
            f'[pipeline] FATAL: DATABASE_URL has unrecognized scheme '
            f'({url[:40]!r}...). Expected postgres:// or postgresql://.',
            file=sys.stderr,
        )
        sys.exit(2)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('step', choices=list(STEP_DISPATCH.keys()))
    parser.add_argument('--job-id', required=True)
    args = parser.parse_args()

    # v5.89.41: refuse to proceed if DATABASE_URL is polluted/missing.
    # Must run BEFORE `from app import app` because that import triggers
    # db.create_all() against whatever DATABASE_URL says — and against
    # SQLite, that creates empty tables which would then look like
    # "production lost all data" to anyone glancing at the schema.
    _validate_db_url_or_die()

    # Tell app.py to skip APScheduler startup in this subprocess
    os.environ['OFFERWISE_TRAINING_SUBPROCESS'] = '1'

    app_dir = os.path.dirname(os.path.abspath(__file__))
    if app_dir not in sys.path:
        sys.path.insert(0, app_dir)

    from app import app

    try:
        with app.app_context():
            STEP_DISPATCH[args.step](args.job_id)
        sys.exit(0)
    except Exception as e:
        print(f'[pipeline:{args.step}] FAILED for {args.job_id}: {e}\n{traceback.format_exc()}', file=sys.stderr)
        sys.exit(1)


if __name__ == '__main__':
    main()
