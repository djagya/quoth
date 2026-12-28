"""Offline nightly builder, frozen quality gate, atomic serving-pointer switch.

Receipts contain aggregates and regression IDs only, never questions/note text.
No gateway/config/scheduler mutation. Mutable state belongs outside the repository.
"""
from __future__ import annotations

import argparse
from contextlib import redirect_stdout
from datetime import UTC, datetime
import fcntl
from functools import cache

import io
import json
import os
from pathlib import Path
import re
import shutil
import signal
import threading
import time
import uuid

from .dense import _MATRIX_CACHE
from .embed.backends import get_embedder
from .evals.format import EvalSetError, manifest_path, vault_paths
from .evals.gate import CODE_FILES as GATE_CODE_FILES
from .evals.run import Receipt
from .evals.suite import (Suite, SuiteError, compare_suites, load_entry, load_suite,
                          run_suite_on_snapshot, without_roles)
from .freshness import model_contract, status, successor
from .gold_drift import ExcessiveDrift, report_only, snapshot_inventory
from .heartbeat import check, write_heartbeat
from . import mcp_server  # at import, not after a switch: a broken install fails before any pointer moves
from .refresh import (REBASE_CONTRACT_FILES, SERVING_CONTRACT_FILES, _json_write, code_digests,
                      index_code_digests, sha)
from .runtime_budget import DeadlineReached, budget
from .serving import open_snapshot, replace_pointer

# A successor whose index-code digests match the serving snapshot differs only in vault
# content (see `gate_mode`): metric drops up to this are accepted there, and an item that
# loses all gold is excused when a note its gold points at was changed or deleted.
CONTENT_TOLERANCE = 0.03
GOLD_NOTE_CHANGED, GOLD_NOTE_REMOVED = 'gold_note_changed', 'gold_note_removed'
# The gate (docs/EVAL.md#the-nightly-suite-gate). Both snapshots are scored on the suite's
# gated sets and compared with `eval suite compare`'s rules: smoke and regression sets block
# on their tolerances and lost gold, quality sets only on a significantly worse paired test,
# tune sets are not scored. Latency rules are not gated (machine load varies between the two
# runs). The other ('code') mode applies every tolerance as written.
SUITE_GATE = {'version': 'quoth-nightly-suite/v1', 'latency': 'not_gated',
              'roles': {'smoke': 'blocks', 'regression': 'blocks',
                        'quality': 'blocks_when_significantly_worse', 'tune': 'not_scored'}}
SUITE_FIXTURE = 'private'  # what `eval convert` writes for sets of the owner's own vault
SUITE_SKIPPED_ROLES = ('tune',)
SUITE_CODE_FILES = ('evals/suite.py', 'evals/compare.py', 'evals/stats.py')
SUITE_RUNS = 'suite-runs'
KEEP_SUITE_RUNS = 14
RUN_TOKEN = re.compile(r'\d{8}T\d{6}Z-[0-9a-f]{12}')


def gate_mode(old: Path, candidate: Path, *, allow_index_contract_rebase=False):
    """'content' when the successor differs from the serving snapshot only in vault content.

    Index-code digests must match. Under --allow-index-contract-rebase the operator has
    declared REBASE_CONTRACT_FILES changes semantics-preserving, so differences limited
    to those files still count as content-only; any other difference, or a manifest
    without digests, selects the strict 'code' gate.
    """
    manifests = [json.loads(db.with_suffix('.manifest.json').read_text()) for db in (old, candidate)]
    # Older snapshots carry only code_digests. Serving-only files (search.py) run the same
    # code against both snapshots during eval, so they never distinguish the two builds.
    key = next((k for k in ('index_code_digests', 'code_digests')
                if all(isinstance(m.get(k), dict) and m.get(k) for m in manifests)), None)
    if key is None:
        return 'code'
    digests = [{k: v for k, v in m[key].items() if k not in SERVING_CONTRACT_FILES} for m in manifests]
    differing = {k for k in set(digests[0]) | set(digests[1]) if digests[0].get(k) != digests[1].get(k)}
    allowed = REBASE_CONTRACT_FILES if allow_index_contract_rebase else frozenset()
    return 'content' if differing <= allowed else 'code'


def note_changes(old: Path, candidate: Path):
    """Old current notes changed or deleted by this refresh (path -> reason).

    A path whose identical content now lives at exactly one other path is a pure
    rename, not a content change: gold drift aliases it and it is not excused.
    """
    before, after = snapshot_inventory(old), snapshot_inventory(candidate)
    moved = {}
    for identity in after.values():
        moved[identity] = moved.get(identity, 0) + 1
    changes = {}
    for path, identity in before.items():
        if path in after:
            if after[path] != identity:
                changes[path] = GOLD_NOTE_CHANGED
        elif moved.get(identity) != 1:
            changes[path] = GOLD_NOTE_REMOVED
    return changes


def load_embedder():
    """A new copy of bge-m3, the gate's model."""
    return get_embedder('bge-m3', threads=2)


class SuiteGateError(ValueError):
    """A gate failure whose code is the receipt's reason (`suite_invalid`,
    `suite_incomparable`); never carries a path or the suite's content."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def gate_suite(value, fixture: str = SUITE_FIXTURE) -> tuple[Suite, list[str]]:
    """(the suite's gated part, the ids of the sets it does not score).

    The suite's fixture must be `fixture` (--suite-fixture, default `private`: the sets were
    written against this install's own vault); `load_entry` then holds every set to the
    suite's fixture or `any`. Raises SuiteGateError('suite_invalid')."""
    try:
        suite = value if isinstance(value, Suite) else load_suite(value)
        if suite.fixture != fixture:
            raise SuiteError('suite fixture is not the nightly fixture')
        gated = without_roles(suite, SUITE_SKIPPED_ROLES)
        if not gated.entries:
            raise SuiteError('suite has no gated sets')
        for entry in gated.entries:
            load_entry(gated, entry)
    except (SuiteError, EvalSetError, OSError) as error:
        raise SuiteGateError('suite_invalid') from error
    return gated, [e.id for e in suite.entries if e.role in SUITE_SKIPPED_ROLES]


def suite_identity(suite: Suite, skipped) -> dict:
    """Content-free identity of the suite for the receipt."""
    return {'name': suite.name, 'fixture': suite.fixture, 'sha256': suite.sha256,
            'roles': {e.id: e.role for e in suite.entries}, 'skipped': sorted(skipped)}


def excusable(rows, changes) -> dict:
    """{row id: reason} of rows whose (as written) vault gold this refresh changed or deleted."""
    out = {}
    for row in rows:
        why = {changes[p] for p in vault_paths(row) if p in changes}
        if why:
            out[row['id']] = GOLD_NOTE_REMOVED if GOLD_NOTE_REMOVED in why else GOLD_NOTE_CHANGED
    return out


def suite_tolerances(tolerances: dict, *, mode: str = 'code', excused=()) -> dict:
    """A set's tolerances as the nightly gate applies them: latency rules dropped; in content
    mode every `max_drop` is at least CONTENT_TOLERANCE and `excused` ids may lose gold."""
    metrics = {path: rule for path, rule in (tolerances.get('metrics') or {}).items()
               if not path.startswith('latency_ms.')}
    out = {**tolerances, 'metrics': metrics}
    if mode == 'content':
        out['metrics'] = {path: ({**rule, 'max_drop': max(rule['max_drop'], CONTENT_TOLERANCE)}
                                 if 'max_drop' in rule else rule) for path, rule in metrics.items()}
        out['excused_lost_gold'] = sorted(set(tolerances.get('excused_lost_gold') or ()) | set(excused))
    return out


def suite_drift(out_dir: Path, summaries: dict) -> dict:
    """The candidate side's gold drift over every set. Excessive drift on either side fails
    the run (ExcessiveDrift)."""
    total = {'renamed': 0, 'stale': 0, 'ids': set()}
    for label, summary in summaries.items():
        for meta in summary['sets'].values():
            data = Receipt.load(out_dir / label / meta['receipt']).data
            report = data.get('gold_drift') or {'renamed': 0, 'stale': 0, 'ids': []}
            if data.get('status') == 'gold_drift_excessive':
                raise ExcessiveDrift(report)
            if data.get('status') != 'ok':
                raise ValueError('eval_run_not_ok')
            if label == 'candidate':
                total['renamed'] += report['renamed']
                total['stale'] += report['stale']
                total['ids'] |= set(report['ids'])
    return {**total, 'ids': sorted(total['ids'])}


def evaluate_suite_pair(current: Path, candidate: Path, suite: Suite, out_dir: Path, *,
                        mode: str = 'code', note_changes=None, run_embedder=load_embedder):
    """Score both snapshots on the suite's gated sets and compare them set by set.

    Returns (`compare_suites` result, evidence), on `run_embedder()`: a run's copy of bge-m3,
    which its self-check then reuses. Outside a run: a new copy. The per-set run receipts and the comparison stay in `out_dir` (`current/`, `candidate/`,
    `compare.json`)."""
    try:
        return _evaluate_suite_pair(current, candidate, suite, Path(out_dir), mode=mode,
                                    note_changes=note_changes or {}, run_embedder=run_embedder)
    finally:
        _MATRIX_CACHE.clear()


def _evaluate_suite_pair(current, candidate, suite, out_dir, *, mode, note_changes, run_embedder):
    sets = {e.id: load_entry(suite, e) for e in suite.entries}
    tolerance_files = [suite.tolerances, *(e.tolerances for e in suite.entries)]
    inputs = dict.fromkeys([suite.path, *(p for e in suite.entries for p in (e.path, manifest_path(e.path))),
                            *(t for t in tolerance_files if t is not None)])
    datasets = {str(p): sha(p) for p in inputs}
    code = {name: sha(Path(__file__).parent / name)
            for name in ('nightly.py', *GATE_CODE_FILES, *SUITE_CODE_FILES)}
    snapshot_hashes = {db: sha(db) for db in (current, candidate)}
    excused = {sid: excusable(evalset.rows, note_changes) if mode == 'content' else {}
               for sid, evalset in sets.items()}
    embedder = run_embedder()
    summaries = {}
    for label, db in (('current', current), ('candidate', candidate)):
        summaries[label] = run_suite_on_snapshot(suite, db, out_dir / label, embedder=embedder)
        _MATRIX_CACHE.clear()
        if sha(db) != snapshot_hashes[db]:
            raise ValueError('eval_snapshot_changed')
    if datasets != {str(p): sha(p) for p in inputs}:
        raise ValueError('eval_inputs_changed')
    if code != {name: sha(Path(__file__).parent / name) for name in code}:
        raise ValueError('eval_code_changed')
    drift = suite_drift(out_dir, summaries)
    comparison = compare_suites(out_dir / 'current', out_dir / 'candidate', suite,
                                tolerances_for=lambda sid, tol: suite_tolerances(
                                    tol, mode=mode, excused=excused[sid]))
    for sid, result in comparison['sets'].items():
        result['excused_reasons'] = {i: excused[sid][i]
                                     for i in result['compare'].get('excused_lost_gold', [])}
    (out_dir / 'compare.json').write_text(json.dumps(comparison, indent=2, sort_keys=True) + '\n',
                                          encoding='utf-8')
    headlines = {label: {sid: s['headline'] for sid, s in summary['sets'].items()}
                 for label, summary in summaries.items()}
    return comparison, {'input_sha256': datasets, 'source_sha256': code, 'gold_drift': drift,
                        'headlines': headlines, 'engine': 'quoth.evals.suite',
                        'model': 'bge-m3', 'threads': 2}


def suite_gate(comparison: dict) -> tuple[list, dict, dict, dict]:
    """(reasons, lost gold ids, excused {id, reason}, per-set report) of a suite comparison.

    A failing smoke or regression set holds the successor (`suite_<id>_regressed`), a
    significantly worse quality set too (`suite_<id>_quality_worse`); a comparison that is
    not possible fails the run (SuiteGateError `suite_incomparable`)."""
    if comparison.get('exit') == 3 or comparison.get('problems'):
        raise SuiteGateError('suite_incomparable')
    reasons, lost, excused, report = [], {}, {}, {}
    for sid, result in sorted(comparison['sets'].items()):
        detail = result['compare']
        if result['exit'] == 3:
            raise SuiteGateError('suite_incomparable')
        reasons_of = result.get('excused_reasons') or {}
        lost[sid] = list(detail.get('lost_gold', []))
        excused[sid] = [{'id': i, 'reason': reasons_of.get(i)} for i in detail.get('excused_lost_gold', [])]
        if result['exit'] == 1:
            reasons.append(f"suite_{sid}_{'quality_worse' if result['role'] == 'quality' else 'regressed'}")
        report[sid] = {'role': result['role'], 'result': result['result'],
                       'failed_checks': [c['metric'] for c in detail.get('checks', [])
                                         if c.get('result') == 'fail'],
                       'paired': detail.get('paired', {}),
                       'quality_failed_on': detail.get('quality_failed_on', [])}
    return reasons, lost, excused, report


def prune_suite_runs(receipts: Path, keep: int = KEEP_SUITE_RUNS) -> list[str]:
    """Keep the newest `keep` suite-run directories this module wrote; touch nothing else."""
    root = receipts / SUITE_RUNS
    if root.is_symlink() or not root.is_dir():
        return []
    runs = sorted(p for p in root.iterdir()
                  if RUN_TOKEN.fullmatch(p.name) and p.is_dir() and not p.is_symlink())
    removed = []
    for path in runs[:max(0, len(runs) - max(1, keep))]:
        shutil.rmtree(path)
        removed.append(path.name)
    return removed


SELF_CHECK_SECONDS = 180  # how long the self-check may take, as long as the stdio probe's wait


def probe(pointer, identity, run_embedder, *, seconds=SELF_CHECK_SECONDS):
    """The self-check after a switch: the one evidence call of ``quoth mcp --self-check``,
    made in this process by the tool's own code (no stdio client, no child process), on
    ``run_embedder()``: the run's copy of the model, which the gate loaded.

    A tool that does not answer, or answers with nothing, is `CheckFailed`: the run records
    its tool and code. A check still running after ``seconds`` is `TimeoutError`; it runs on
    a daemon thread, so it can hold up neither the run nor its exit.
    """
    out = {}

    def check():  # its failure travels back to the run: the thread itself prints nothing
        try:
            out['report'] = mcp_server.self_check(db_path=str(pointer), embedder=run_embedder())
        except BaseException as error:
            out['error'] = error

    worker = threading.Thread(target=check, name='quoth-self-check', daemon=True)
    worker.start()
    worker.join(seconds)
    if 'error' in out:
        raise out['error']
    if 'report' not in out:
        raise TimeoutError('self_check_timeout')
    if out['report']['snapshot_id'] != identity:
        raise ValueError('probe_snapshot')
    return out['report']


def retention(staging, pointer, previous, held):
    """Only recognized frozen nightly outputs; never touch other builders' files."""
    keep = {pointer.resolve(strict=True), previous}
    if held:
        keep.add(Path(held).resolve())
    removed = []
    for db in staging.glob('nightly-*.db'):
        if db.is_symlink() or db.resolve() in keep:
            continue
        try:
            manifest = json.loads(db.with_suffix('.manifest.json').read_text())
            if manifest.get('db') != str(db.absolute()) or manifest.get('status') != 'frozen_current_vault_candidate':
                continue
        except (OSError, ValueError):
            continue
        # Re-read pointer before each deletion. External cutovers are not owned here.
        if db.resolve() == pointer.resolve(strict=True):
            continue
        db.unlink()
        db.with_suffix('.manifest.json').unlink()
        removed.append(db.name)
    # A build's lock (freshness.successor) outlives its database: drop those nobody holds. Nightly builds
    # run one at a time under the pointer's lock, which this run has, so none is about to take one.
    for path in staging.glob('nightly-*.lock'):
        if path.with_suffix('.db').exists():
            continue
        try:
            with os.fdopen(os.open(path, os.O_RDWR | os.O_NOFOLLOW), 'r+') as handle:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                path.unlink()
        except OSError:
            pass  # held, or gone: cleanup never undoes a switch
    return removed


def resumable_target(staging: Path, source_id: str) -> Path | None:
    """Newest compatible durable nightly target; called under the pointer lock.

    Match refresh's closed checkpoint contract, including model identity. Infer
    the target from the staging filename, never follow a checkpoint-supplied path.
    Incomplete backups without a durable DB and frozen outputs are not resumable.
    """
    expected = {'source_sha256': source_id, 'code_digests': code_digests(),
                'index_code_digests': index_code_digests(),
                'model_manifest_sha256': model_contract()}
    compatible = []
    for checkpoint in staging.glob('nightly-*.checkpoint.json'):
        target = checkpoint.with_suffix('').with_suffix('.db')
        manifest = target.with_suffix('.manifest.json')
        try:
            if (checkpoint.is_symlink() or not checkpoint.is_file()
                    or target.is_symlink() or not target.is_file()
                    or manifest.exists() or manifest.is_symlink()):
                continue
            if json.loads(checkpoint.read_text()) == {**expected, 'target': str(target)}:
                compatible.append((checkpoint.stat().st_mtime_ns, checkpoint.name, target))
        except (OSError, ValueError):
            continue
    return max(compatible)[2] if compatible else None


def run(*args, deadline_seconds: float = 3000, **kwargs):
    with budget(deadline_seconds):
        return _run(*args, **kwargs)


def reusable_frozen_target(staging, source_id, vault):
    """Reuse a fresh same-lineage frozen output after an eval deadline or HOLD.

    No successor base/gate change: the comparison remains against the serving DB.
    Skip foreign/symlink/incompatible artifacts; full status admission rehashes.
    """
    files = sorted(staging.glob('nightly-*.db'), key=lambda p: (p.lstat().st_mtime_ns, p.name), reverse=True)
    for target in files:
        manifest = target.with_suffix('.manifest.json')
        try:
            if target.is_symlink() or manifest.is_symlink() or not manifest.is_file():
                continue
            data = json.loads(manifest.read_text())
            if (data.get('source_db_sha256') == source_id
                    and data.get('index_code_digests') == index_code_digests()
                    and status(target, vault)['state'] == 'fresh'):
                return target
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return None


def _run(pointer: Path, vault: Path, staging: Path, receipts: Path, *, suite, build=successor,
        self_check=probe, suite_fixture=SUITE_FIXTURE, suite_evaluate=evaluate_suite_pair,
        **build_settings):
    """`suite`: the suite file (or `Suite`) both snapshots are scored on."""
    start = time.monotonic()

    @cache
    def run_embedder():  # this run's one copy of bge-m3: the gate loads it, the self-check reuses it
        return load_embedder()

    pointer, staging, receipts = pointer.absolute(), staging.absolute(), receipts.absolute()
    receipts.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(receipts, 0o700)
    token = time.strftime('%Y%m%dT%H%M%SZ', time.gmtime()) + '-' + uuid.uuid4().hex[:12]
    receipt_path = receipts / (token + '.json')
    receipt = {'schema': 'quoth-nightly/v1', 'gate': SUITE_GATE, 'outcome': 'FAIL',
               'reasons': [], 'seconds': {}, 'receipt_id': token}
    # Same pointer always shares one lock, even if output directories differ.
    fd = os.open(pointer.with_name(pointer.name + '.refresh.lock'),
                 os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'w') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {'outcome': 'BUSY', 'reasons': ['refresh_busy']}
        stage = 'preflight'
        switched = False
        old = None
        try:
            gated, skipped = gate_suite(suite, suite_fixture)
            receipt['suite'] = suite_identity(gated, skipped)
            if not pointer.is_symlink():
                raise ValueError('symlink_required')
            old = pointer.resolve(strict=True)
            conn, old_id = open_snapshot(old)
            conn.close()
            receipt['old'] = {'db': str(old), 'snapshot_id': old_id}
            prior = status(old, vault, allow_index_contract_rebase=build_settings.get(
                'allow_index_contract_rebase', False))
            if prior['state'] == 'fresh':
                receipt['outcome'] = 'SKIP'
            else:
                if prior['state'] != 'stale':
                    raise ValueError('source_not_compatible')
                staging.mkdir(parents=True, exist_ok=True)
                if shutil.disk_usage(staging).free < 2 * old.stat().st_size:
                    raise ValueError('disk_preflight')
                candidate = resumable_target(staging, old_id)
                settings = dict(build_settings)
                if candidate is not None:
                    receipt['resumed_from'] = str(candidate)
                    settings['resume'] = True
                else:
                    candidate = reusable_frozen_target(staging, old_id, vault)
                    if candidate is not None:
                        receipt['reused_frozen_from'] = str(candidate)
                    else:
                        candidate = staging / ('nightly-' + token + '.db')
                receipt['candidate'] = str(candidate)
                stage = 'build'
                t = time.monotonic()
                try:
                    built = build(old, candidate, vault, **settings)
                finally:
                    receipt['seconds']['build'] = time.monotonic() - t
                if built.get('action') != 'activation_required' or status(candidate, vault)['state'] != 'fresh':
                    raise ValueError('candidate_not_fresh')
                conn, identity = open_snapshot(candidate)
                conn.close()
                stage = 'eval'
                t = time.monotonic()
                reasons = _suite_eval(receipt, old, candidate, gated, receipts, token,
                                      suite_evaluate, build_settings, run_embedder)
                receipt['seconds']['eval'] = time.monotonic() - t
                stage = 'recheck'
                if pointer.resolve(strict=True) != old or sha(old) != old_id:
                    raise ValueError('source_changed')
                if status(candidate, vault)['state'] != 'fresh' or sha(candidate) != identity:
                    raise ValueError('candidate_changed')
                state_path = pointer.with_name(pointer.name + '.refresh-state.json')
                state = json.loads(state_path.read_text()) if state_path.exists() else {}
                if reasons:
                    receipt['outcome'] = 'HOLD'
                    state['last_held'] = str(candidate)
                    _json_write(state_path, state, exclusive=False)
                else:
                    stage = 'switch'
                    # Do not let an alarm land between atomic replacement and
                    # recording ownership needed for rollback.
                    previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGALRM})
                    try:
                        replace_pointer(pointer, candidate)
                        switched = True
                    finally:
                        signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)
                    receipt['new'] = {'db': str(candidate), 'snapshot_id': identity}
                    stage = 'self_check'
                    t = time.monotonic()
                    receipt['self_check'] = self_check(pointer, identity, run_embedder)
                    receipt['seconds']['self_check'] = time.monotonic() - t
                    if pointer.resolve(strict=True) != candidate:
                        raise ValueError('pointer_changed')
                    receipt['outcome'] = 'SWITCH'
                    state['previous'] = str(old)
                    _json_write(state_path, state, exclusive=False)
                    stage = 'retention'
                    receipt['removed'] = retention(staging, pointer, old, state.get('last_held'))
        except (Exception, DeadlineReached) as error:
            receipt['outcome'] = 'INCOMPLETE' if isinstance(error, DeadlineReached) else 'FAIL'
            receipt['reasons'] = ['internal_deadline'] if isinstance(error, DeadlineReached) else [stage + '_failed']
            receipt['error_class'] = type(error).__name__
            if isinstance(error, mcp_server.CheckFailed):  # a tool and a code, never a path
                receipt['self_check_error'] = {'code': 'probe_tool_error', 'class': error.error}
            if isinstance(error, SuiteGateError):
                receipt['reasons'] = [error.code]
            if isinstance(error, ExcessiveDrift):
                receipt['reasons'] = ['gold_drift_excessive']
                receipt['gold_drift'] = report_only(error.report)
            if switched:
                # Roll back only our own switch; never overwrite an unrelated external one.
                try:
                    if pointer.resolve(strict=True) == candidate:
                        replace_pointer(pointer, old)
                        receipt['rollback'] = 'restored_previous'
                    else:
                        receipt['rollback'] = 'external_pointer_change_not_overwritten'
                except Exception:
                    receipt['rollback'] = 'failed_requires_operator'
        # The suite's quality sets are reported with the gate; there is no separate daily run.
        receipt['serving_quality'] = ({'status': 'deferred', 'reason': 'internal_deadline'}
                                      if receipt['outcome'] == 'INCOMPLETE'
                                      else {'status': 'not_measured', 'reason': 'suite_gate'})
        # No alarm may interrupt the small final receipt write/fsync.
        signal.setitimer(signal.ITIMER_REAL, 0)
        receipt['seconds']['total'] = time.monotonic() - start
        receipt['recorded_at'] = datetime.now(UTC).isoformat().replace('+00:00', 'Z')
        _json_write(receipt_path, receipt)
        receipt['receipt'] = str(receipt_path)
        try:
            prune_suite_runs(receipts)
        except OSError:
            pass  # retention is best effort; the receipt is already written
        return receipt


def _suite_eval(receipt, old, candidate, suite, receipts, token, suite_evaluate, build_settings,
                run_embedder):
    """The gate's eval stage: score, compare, fill the receipt; returns the reasons."""
    mode = gate_mode(old, candidate, allow_index_contract_rebase=build_settings.get(
        'allow_index_contract_rebase', False))
    changes = note_changes(old, candidate) if mode == 'content' else None
    runs = receipts / SUITE_RUNS
    runs.mkdir(mode=0o700, exist_ok=True)
    receipt['suite']['runs'] = SUITE_RUNS + '/' + token
    comparison, evidence = suite_evaluate(old, candidate, suite, runs / token, mode=mode,
                                          note_changes=changes, run_embedder=run_embedder)
    headlines = evidence.pop('headlines', {})
    if 'gold_drift' in evidence:
        receipt['gold_drift'] = report_only(evidence['gold_drift'])
        evidence = {**evidence, 'gold_drift': receipt['gold_drift']}
    gate_info = {**SUITE_GATE, 'mode': mode}
    if mode == 'content':
        gate_info.update(content_max_drop=CONTENT_TOLERANCE,
                         lost_gold_excused='gold_note_changed_or_removed')
    receipt.update(gate=gate_info, gate_mode=mode, eval=evidence)
    receipt['suite'].update(result=comparison.get('result'), problems=comparison.get('problems', []))
    reasons, lost, excused, report = suite_gate(comparison)
    for sid, part in report.items():
        part.update(current=headlines.get('current', {}).get(sid),
                    candidate=headlines.get('candidate', {}).get(sid))
    receipt['suite']['sets'] = report
    receipt.update(lost_gold_ids=lost, excused_lost_gold=excused, reasons=reasons)
    return reasons


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog='quoth refresh-nightly',
        description='Build a successor snapshot when the vault changed, score it against the'
                    ' serving snapshot on an eval suite, and switch the serving pointer when it'
                    ' passes. Prints one status line; the full receipt is written to --receipts.',
        epilog='exit codes: 0 serving is fresh, 1 runtime failure, 2 usage error,'
               ' 3 successor held back, run incomplete, or heartbeat not green')
    parser.add_argument('--pointer', type=Path, required=True,
                        help='serving pointer: a symlink to the snapshot being served')
    parser.add_argument('--vault', type=Path, required=True, help='vault directory')
    parser.add_argument('--staging', type=Path, required=True,
                        help='directory for successor snapshots and their checkpoints')
    parser.add_argument('--receipts', type=Path, required=True,
                        help='directory the run receipts are written to')
    # The suite's sets must be private sets written against the real vault: the wheel only
    # carries fixture sets, whose paths do not exist in a real vault.
    parser.add_argument('--suite', type=Path, required=True,
                        help='eval suite (quoth-evalsuite/v1) the gate scores both snapshots on:'
                             ' smoke/regression sets block on their tolerances, quality sets on a'
                             ' significantly worse paired test, tune sets are skipped')
    parser.add_argument('--suite-fixture', default=SUITE_FIXTURE,
                        help=f'the fixture the suite must declare (default {SUITE_FIXTURE!r}, what'
                             ' `eval convert` writes for sets of your own vault)')
    parser.add_argument('--deadline-seconds', type=float, default=3000,
                        help='internal wall-clock budget, >0 and <=3000; preserves receipt/checkpoint')
    parser.add_argument('--heartbeat', type=Path,
                        help='heartbeat JSON written after every run (default: <receipts>/../heartbeat.json)')
    parser.add_argument('--allow-index-contract-rebase', action='store_true',
                        help='one operator-run successor across a declared semantics-preserving'
                             ' index-code change; never set this in the scheduled job')
    args = parser.parse_args(argv)
    settings = dict(vars(args))
    heartbeat_path = settings.pop('heartbeat') or args.receipts.absolute().parent / 'heartbeat.json'
    if not settings['allow_index_contract_rebase']:
        settings.pop('allow_index_contract_rebase')
    try:
        # Suppress underlying progress text, never leak queries or note paths to cron.
        with redirect_stdout(io.StringIO()):
            result = run(**settings)
    except Exception:
        print('FAIL quoth-nightly runner_failed')
        result = {'outcome': 'FAIL'}
    if result['outcome'] == 'BUSY':
        return 0  # the run holding the lock writes the heartbeat
    try:
        beat = write_heartbeat(heartbeat_path, check(args.pointer, args.receipts))
    except Exception:
        print('FAIL quoth-nightly heartbeat_unavailable')
        return 1
    if result['outcome'] not in ('SKIP', 'BUSY') and 'receipt' in result:
        print(f"{result['outcome']} quoth-nightly receipt={result['receipt']}")
    if beat['status'] != 'green':
        print('RED quoth-heartbeat ' + ','.join(beat['reasons']))
    # Non-zero whenever serving is not demonstrably fresh, so the scheduler sees it.
    return {'FAIL': 1, 'HOLD': 3, 'INCOMPLETE': 3}.get(result['outcome'], 0 if beat['status'] == 'green' else 3)
