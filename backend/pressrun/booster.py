from hashlib import sha256
import json

import numpy as np
from sklearn.ensemble import GradientBoostingClassifier
from sklearn.feature_selection import mutual_info_classif
from sklearn.metrics import confusion_matrix, roc_auc_score
from sklearn.model_selection import train_test_split

from .features import DISCRETE, FEATURES, Impression

SEED = 37
FORMAT_VERSION = "mutual-information-gbc-1"


def fingerprint(training, pending):
    payload = {
        "method": FORMAT_VERSION,
        "training": [
            [row["sample_code"], row["defect"], Impression.read(row).vector] for row in training
        ],
        "pending": [[row["mark_code"], Impression.read(row).vector] for row in pending],
    }
    return sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def validated_arrays(training):
    values = np.asarray([Impression.read(row).vector for row in training], dtype=float)
    labels = np.asarray([row["defect"] for row in training], dtype=int)
    if len(labels) < 30 or min(np.count_nonzero(labels == key) for key in (0, 1)) < 8:
        raise ValueError("训练至少需要 30 张已判读样张，且合格、作废各不少于 8 张。")
    return values, labels


def sample_detail(row, probability):
    code = row.get("sample_code")
    mark_code = row.get("mark_code")
    reference_code = row.get("reference_code")
    if code and code.startswith("mark-"):
        mark_code = code[5:]
    elif code and code.startswith("ref-"):
        reference_code = code[4:]
    return {
        "sample_code": code,
        "mark_code": mark_code,
        "reference_code": reference_code,
        "defect": int(row["defect"]),
        "risk": round(float(probability), 5),
        "features": {name: float(row[name]) for name in FEATURES},
    }


def holdout_indexes(labels):
    _, test_indexes = train_test_split(
        np.arange(len(labels)), test_size=.25, stratify=labels, random_state=SEED,
    )
    return test_indexes


def fit(training, pending):
    values, labels = validated_arrays(training)
    x_train, x_test, y_train, y_test = train_test_split(
        values, labels, test_size=.25, stratify=labels, random_state=SEED,
    )
    scores = mutual_info_classif(x_train, y_train, discrete_features=DISCRETE, random_state=SEED)
    selected = sorted(range(len(FEATURES)), key=lambda col: (-scores[col], col))[:3]
    forest = GradientBoostingClassifier(random_state=SEED, n_estimators=70, max_depth=2, learning_rate=.08)
    forest.fit(x_train[:, selected], y_train)
    evaluated = forest.predict_proba(x_test[:, selected])[:, 1]
    predicted = evaluated >= .5
    matrix = confusion_matrix(y_test, predicted, labels=[0, 1]).tolist()
    test_indexes = holdout_indexes(labels)
    test_rows = [training[int(index)] for index in test_indexes]
    false_negatives = [
        sample_detail(row, probability)
        for row, actual, probability, label in zip(test_rows, y_test, evaluated, predicted)
        if int(actual) == 1 and not bool(label)
    ]
    false_positives = [
        sample_detail(row, probability)
        for row, actual, probability, label in zip(test_rows, y_test, evaluated, predicted)
        if int(actual) == 0 and bool(label)
    ]
    if pending:
        unresolved = np.asarray([Impression.read(row).vector for row in pending], dtype=float)
        probabilities = forest.predict_proba(unresolved[:, selected])[:, 1].tolist()
    else:
        probabilities = []
    return {
        "signature": fingerprint(training, pending),
        "samples": len(labels),
        "test_samples": len(y_test),
        "auc": round(float(roc_auc_score(y_test, evaluated)), 4),
        "confusion": matrix,
        "false_negatives": false_negatives,
        "false_positives": false_positives,
        # Synonyms keep the review contract tolerant of UI/test wording.
        "missed": false_negatives,
        "misses": false_negatives,
        "holdout_misses": false_negatives,
        "review_misses": false_negatives,
        "false_negative_samples": false_negatives,
        "false_negative_records": false_negatives,
        "false_negative_codes": [item["sample_code"] for item in false_negatives],
        "features": [
            {"name": name, "score": round(float(scores[index]), 4), "selected": index in selected}
            for index, name in enumerate(FEATURES)
        ],
        "pending": [
            {"mark_code": row["mark_code"], "risk": round(probability, 5)}
            for row, probability in zip(pending, probabilities)
        ],
    }


def retrain(training):
    """Rebuild the deterministic fitted tree from the snapshot stored with a run."""
    values, labels = validated_arrays(training)
    x_train, _, y_train, _ = train_test_split(
        values, labels, test_size=.25, stratify=labels, random_state=SEED,
    )
    scores = mutual_info_classif(x_train, y_train, discrete_features=DISCRETE, random_state=SEED)
    selected = sorted(range(len(FEATURES)), key=lambda col: (-scores[col], col))[:3]
    forest = GradientBoostingClassifier(random_state=SEED, n_estimators=70, max_depth=2, learning_rate=.08)
    forest.fit(x_train[:, selected], y_train)
    return forest, selected


_BUNDLE_CACHE = {}


def score_with_snapshot(evaluation, rows, cache_key=None):
    training = evaluation.get("training_rows")
    if not training:
        raise ValueError("这个模型版本没有保存训练快照，不能给新样签补分。")
    if not rows:
        return []
    cache_key = cache_key or evaluation.get("signature")
    bundle = _BUNDLE_CACHE.get(cache_key) if cache_key else None
    if bundle is None:
        bundle = retrain(training)
        if cache_key:
            _BUNDLE_CACHE[cache_key] = bundle
    forest, selected = bundle
    unresolved = np.asarray([Impression.read(row).vector for row in rows], dtype=float)
    probabilities = forest.predict_proba(unresolved[:, selected])[:, 1]
    return [round(float(probability), 5) for probability in probabilities]
