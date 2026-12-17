from time import perf_counter

import numpy as np
import pandas as pd
from sklearn.ensemble import IsolationForest
from sklearn.metrics import (
    average_precision_score,
    f1_score,
    precision_score,
    recall_score,
)
from sklearn.neighbors import LocalOutlierFactor

FIELDS = ["refund", "volume", "decline", "suspicious", "seasonal"]
LABELS = FIELDS + ["normal"]


def stream(seed=42, days=400):
    """Synthetic daily batches. Labels are held out of the feature matrix."""
    rng = np.random.default_rng(seed)
    for i, day in enumerate(pd.date_range("2024-01-01", periods=days, tz="UTC")):
        label = LABELS[(i - 160) // 2 % 6] if i >= 160 and i % 2 == 0 else "normal"
        strength = rng.uniform(0.15, 0.95)
        n = int(rng.poisson(60 if day.weekday() < 5 else 100))
        if label == "volume":
            n += int(120 * strength)
        if label == "seasonal":
            n = int(n * (1 - 0.7 * strength))
        for j in range(n):
            status = rng.choice(["success", "refunded", "failed"], p=[0.92, 0.03, 0.05])
            if label == "refund" and rng.random() < strength * 0.45:
                status = "refunded"
            if label == "suspicious" and rng.random() < strength * 0.65:
                status = "failed"
            yield dict(
                id=f"sim-{seed}-{i}-{j}",
                ts=day + pd.Timedelta(minutes=j),
                amount=round(
                    rng.lognormal(5, 0.4) * (1 - strength if label == "decline" else 1),
                    2,
                ),
                status=status,
                label=label,
                source="synthetic",
            )


def clean(rows):
    f = pd.DataFrame(rows).copy()
    required = ["id", "ts", "amount", "status"]
    if set(required) - set(f):
        raise ValueError("missing columns")
    if "currency" in f and (f.currency.isna().any() or f.currency.nunique() != 1):
        raise ValueError("one currency required")
    f = f.replace(r"^\s*$", None, regex=True)
    missing = f[required].isna().any(axis=1)
    f["amount"] = pd.to_numeric(f.amount, errors="coerce")
    f["ts"] = pd.to_datetime(f.ts, utc=True, errors="coerce", format="mixed")
    valid = (
        ~missing
        & f.amount.between(0.000001, 1e12)
        & f.ts.notna()
        & f.status.isin(["success", "failed", "refunded", "chargeback"])
    )
    f = f[valid].copy()
    f["id"] = f.id.astype(str).str.strip()
    dup = f.duplicated("id")
    return f[~dup].sort_values("ts"), dict(
        total=len(rows),
        missing=int(missing.sum()),
        invalid=int((~valid & ~missing).sum()),
        duplicates=int(dup.sum()),
        accepted=int((~dup).sum()),
    )


def features(f):
    d = (
        f.assign(
            refund=f.status.eq("refunded"),
            suspicious=f.status.isin(["failed", "chargeback"]),
            sales=f.amount.where(f.status.eq("success")),
        )
        .groupby(f.ts.dt.floor("D"))
        .agg(
            refund=("refund", "mean"),
            volume=("id", "size"),
            decline=("sales", "mean"),
            revenue=("sales", "sum"),
            suspicious=("suspicious", "mean"),
        )
    )
    d.decline = d.decline.fillna(0)
    # Separate recurring weekday effects from overall count growth.
    d["seasonal"] = d.volume
    h = d.shift().rolling(56, min_periods=28)
    mean, std = h.mean(), h.std()
    for field in ["seasonal", "revenue"]:
        w = d[field].groupby(d.index.day_of_week)
        for dest, method in [(mean, "mean"), (std, "std")]:
            dest[field] = w.transform(
                lambda x, method=method: getattr(
                    x.shift().rolling(8, min_periods=4), method
                )()
            )
    z = (d - mean) / std.clip(
        lower=pd.Series([0.01, 1, 1, 0.01, 3, 1], index=FIELDS + ["revenue"]), axis=1
    )
    z[["decline", "seasonal"]] *= -1
    z["decline"] = np.maximum(z.decline, -z.revenue)
    return z[FIELDS].dropna()


def benchmark(f):
    z = features(f)
    train, test = z.loc[:"2024-06-08"].values, z.loc["2024-06-09":].values
    y = (
        f.groupby(f.ts.dt.floor("D"))
        .label.first()
        .loc[z.index[-len(test) :]]
        .ne("normal")
        .values
    )
    result = {}
    for name, model in [
        ("z", None),
        ("cusum", None),
        ("forest", IsolationForest(random_state=42)),
        ("lof", LocalOutlierFactor(novelty=True)),
    ]:
        if model is not None:
            model.fit(train)

        def score(x, model=model, name=name):
            if model is not None:
                return -model.score_samples(x)
            if name == "z":
                return x.max(axis=1)
            s = np.cumsum(x - 0.75, axis=0)
            return (s - np.minimum.accumulate(np.minimum(s, 0), axis=0)).max(axis=1)

        cutoff = np.quantile(score(train), 0.97)
        start = perf_counter()
        scores = score(test)
        elapsed = (perf_counter() - start) * 1000 / len(y)
        pred = scores > cutoff
        result[name] = dict(
            n=len(y),
            positive=int(y.sum()),
            precision=precision_score(y, pred, zero_division=0),
            recall=recall_score(y, pred),
            f1=f1_score(y, pred),
            average_precision=average_precision_score(y, scores),
            fpr=pred[~y].mean(),
            ms_per_day=elapsed,
        )
    return result
