"""Regression guard (Stage 7.5-B.2, D1): frozen outputs of the Stage 7.5-B.1 OI analytics (``oi_price``).

A seeded corpus of SYNTHETIC scenarios (periods, units, gaps, provisional / wrong-length / duplicate /
late / corrupt buckets, missing / negative / non-finite / extreme values, currency changes, candle gaps,
conflicts and bad closes, freshness limits, custom horizons, non-UTC and naive ``as_of``, malformed rows)
is run through BOTH public entry points. Every result (``as_dict()``, in output order) or exception
(type and message) is canonicalised and hashed. The digests below were generated from the B.1
implementation at commit 4a8ac48, BEFORE the shared horizon logic was moved to ``horizon_change``.
Any change of a status, reason, number, timestamp, field or exception changes a digest.

A small hand-built set (``TARGETED``, audit L4) adds paths the seeded corpus never reaches - point-record
buckets, a currency change at a compared end, FLAT sides - with digests generated the same way from 4a8ac48.

Regenerate ONLY for an intended behaviour change of the OI analytics - never to make a refactor pass.
No network, no database.
"""

import hashlib
import json
import random
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

from app.derivatives.oi_price import open_interest_changes, price_oi_analysis
from app.market_data.timeframes import Timeframe

H = timedelta(hours=1)
MS = timedelta(milliseconds=1)
AS_OF = datetime(2026, 11, 3, tzinfo=UTC)
PERIODS = ("1H", "1H", "1H", "4H", "4H", "1Dutc", "1D", "5m", "2H", "snapshot", "1h", "bogus")
BAR_SECONDS = {"1H": 3600, "4H": 14400, "1Dutc": 86400, "1D": 86400, "5m": 300, "2H": 7200}
CANDLE_TF = {"1H": Timeframe.H1, "4H": Timeframe.H4, "1Dutc": Timeframe.D1}
CASES = 400
SEED = 75_000


@dataclass
class Bucket:
    period_start: datetime
    period_end: datetime
    available_at: datetime
    is_final: bool = True
    oi_contracts: Decimal | None = None
    oi_coin: Decimal | None = None
    oi_coin_ccy: str | None = "BTC"
    oi_usd: Decimal | None = None
    oi_usd_ccy: str | None = "USDT"


@dataclass
class Candle:
    open_time: datetime
    close_time: datetime
    close: object
    is_final: bool = True


class Bare:
    pass


def _value(rng: random.Random) -> Decimal | None:
    roll = rng.random()
    if roll < 0.80:
        return Decimal(rng.choice((str(rng.randint(0, 60)), f"{rng.randint(0, 999)}.{rng.randint(0, 99)}")))
    return rng.choice((None, None, Decimal(-1), Decimal("NaN"), Decimal("1E+2000"), Decimal("1E+999998"),
                       Decimal(0), Decimal("0.0000000001")))


def _close(rng: random.Random) -> object:
    if rng.random() < 0.88:
        return Decimal(str(rng.randint(1, 500)))
    return rng.choice((Decimal(0), Decimal(-5), Decimal("NaN"), 100.5, Decimal("1E+2000"), None))


def scenario(i: int) -> dict:
    rng = random.Random(SEED + i)
    period = rng.choice(PERIODS)
    bar = timedelta(seconds=BAR_SECONDS.get(period, 3600))
    unit = rng.choice(("coin", "coin", "coin", "contracts", "usd")) if rng.random() > 0.02 else "lots"
    n = rng.choice((0, 1, 2, 3, 5, 7, 13, 25, 25, 26, 30))
    last = AS_OF - bar * rng.choice((0, 0, 0, 1, 2, 5))
    buckets: list = []
    for k in range(n):
        end = last - bar * (n - 1 - k)
        b = Bucket(end - bar, end, end, True, _value(rng), _value(rng), "BTC", _value(rng), "USDT")
        if rng.random() < 0.03:
            b.oi_coin_ccy = rng.choice(("ETH", None))
        if rng.random() < 0.03:
            b.oi_usd_ccy = rng.choice(("USDC", None))
        buckets.append(b)
    if buckets and rng.random() < 0.3:  # gaps
        for _ in range(min(rng.randint(1, 3), len(buckets))):
            buckets.pop(rng.randrange(len(buckets)))
    if buckets and rng.random() < 0.15:  # provisional
        rng.choice(buckets).is_final = False
    if buckets and rng.random() < 0.1:  # wrong length
        b = rng.choice(buckets)
        b.period_start = b.period_end - 2 * bar
    if buckets and rng.random() < 0.15:  # duplicate (identical or different value)
        src = rng.choice(buckets)
        buckets.append(Bucket(src.period_start, src.period_end, src.available_at, src.is_final, src.oi_contracts,
                              src.oi_coin if rng.random() < 0.5 else Decimal(7), src.oi_coin_ccy, src.oi_usd,
                              src.oi_usd_ccy))
    if buckets and rng.random() < 0.1:  # not yet available at as_of
        rng.choice(buckets).available_at = AS_OF + MS
    if rng.random() < 0.08:  # corrupt: available before its end, ending after as_of
        buckets.append(Bucket(AS_OF, AS_OF + bar, AS_OF - bar, True, Decimal(5), Decimal(5), "BTC", Decimal(5), "USDT"))
    if rng.random() < 0.1:  # future bucket
        buckets.append(Bucket(AS_OF, AS_OF + bar, AS_OF + bar, True, Decimal(9), Decimal(9), "BTC", Decimal(9), "USDT"))
    if rng.random() < 0.02:
        buckets.append(Bare())

    tf = CANDLE_TF.get(period, Timeframe.H1)
    ends = sorted({b.period_end for b in buckets if isinstance(b, Bucket)})
    candles: list = []
    for end in ends:
        if rng.random() < 0.06:
            continue  # candle gap
        candles.append(Candle(end - tf.delta, end - MS, _close(rng), rng.random() > 0.04))
    if candles and rng.random() < 0.08:  # conflicting or identical duplicate candle
        src = rng.choice(candles)
        candles.append(Candle(src.open_time, src.close_time, src.close if rng.random() < 0.5 else Decimal(123),
                              src.is_final))
    if candles and rng.random() < 0.05:  # inconsistent close_time
        c = rng.choice(candles)
        c.close_time = c.close_time + MS
    if rng.random() < 0.08:  # candle after as_of
        candles.append(Candle(AS_OF, AS_OF + tf.delta - MS, Decimal(999)))
    if rng.random() < 0.02:
        candles.append(Bare())

    max_age = rng.choice((bar.total_seconds() + 3600, bar.total_seconds() + 3600, bar.total_seconds(),
                          bar.total_seconds() + 600, 2 * bar.total_seconds() + 1, 900, 7200))
    if rng.random() < 0.02:
        max_age = rng.choice((-1, float("nan"), True))
    horizons = None if rng.random() < 0.8 else rng.choice(({"2h": 7200}, {"x": 0}, {"1h": 3600, "12h": 43200}))
    roll = rng.random()
    as_of = (AS_OF if roll < 0.7 else AS_OF - bar if roll < 0.8 else AS_OF + timedelta(minutes=30) if roll < 0.9
             else AS_OF.astimezone(timezone(timedelta(hours=8))) if roll < 0.98 else datetime(2026, 11, 3))  # noqa: DTZ001
    return {"buckets": buckets, "candles": candles, "period": period, "unit": unit, "max_age": max_age,
            "horizons": horizons, "as_of": as_of}


def _run(fn) -> object:
    try:
        out = fn()
    except Exception as exc:  # noqa: BLE001 - exceptions are part of the frozen contract
        return {"raises": type(exc).__name__, "message": str(exc)}
    return [[name, result.as_dict()] for name, result in out.items()]


def _outputs(s: dict) -> dict:
    kw = {"as_of": s["as_of"], "max_age_seconds": s["max_age"], "unit": s["unit"], "horizons": s["horizons"]}
    return {"oi": _run(lambda: open_interest_changes(s["buckets"], s["period"], **kw)),
            "po": _run(lambda: price_oi_analysis(s["buckets"], s["candles"], s["period"], **kw))}


def outputs(i: int) -> dict:
    return _outputs(scenario(i))


def _canon(value: object) -> str:
    if isinstance(value, Decimal):
        return f"D:{value}"
    if isinstance(value, datetime):
        return f"T:{value.isoformat()}"
    raise TypeError(f"not canonicalisable: {type(value).__name__}")


def _digest(out: dict) -> str:
    blob = json.dumps(out, sort_keys=True, default=_canon, allow_nan=False)
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


def digest(i: int) -> str:
    return _digest(outputs(i))


EXPECTED_DIGESTS: tuple[str, ...] = (
    "900b1d984a52641a", "b9b6ed143e9b9bbc", "84255a4e56d1890b", "16b627011dc5c0dd", "9402131ee1e98712", "a241cd03904a17cd",
    "a485e0d3b414b1e0", "362764792d088da8", "628ee27bed09d955", "0cb51eacfcd62eae", "fe790f9a07f3126d", "87227db564e41dce",
    "a10bc09ce6b5a333", "4ce6cab5bb8e78ec", "4456e9db69e192ce", "c9f6119c955d2084", "44971633c4278982", "628ee27bed09d955",
    "87227db564e41dce", "e4db1d9a2ff85700", "16b627011dc5c0dd", "f8f3fc2dcb9a74d1", "628ee27bed09d955", "bc36d523dbe3fef3",
    "030a62b77aebbc2f", "16b627011dc5c0dd", "fc84b13a844e5c48", "44971633c4278982", "6cce46882ee18b99", "1bd9159861ba7e20",
    "87227db564e41dce", "720cfae5b03ac572", "8f41cc073e9fc15c", "5d9e2e75f7a7419e", "89920de07fe70161", "86ad13f9bf2656e8",
    "628ee27bed09d955", "0b55b86111ab5fd7", "66081b8e67870653", "79cf4c25789b93a8", "9f9be923a0c1b342", "66081b8e67870653",
    "9165ba4e785b34c1", "85129599e58442b0", "9402131ee1e98712", "628ee27bed09d955", "906e42d0910cb403", "d082aa23c98d9f86",
    "5b3aa6d861031b56", "5a09adaacac08912", "ad77705804d17f41", "900b1d984a52641a", "a7cadb02f61a2574", "133675ac6f06f1db",
    "c148a03083640115", "112e63b5ba490ac9", "f341c9b82d732dce", "5d9e2e75f7a7419e", "722af4333903a14d", "87227db564e41dce",
    "7c82fcbbd62e967b", "628ee27bed09d955", "0d7a3bd8405383d2", "16b627011dc5c0dd", "afeb378e2e02f7d7", "358595154aa79bdb",
    "dfd268c1678fb78c", "16b627011dc5c0dd", "44b2b5d64d0154be", "836e89babfc194b8", "628ee27bed09d955", "239a831b54863e9a",
    "a87d9b79a30a65dd", "628ee27bed09d955", "e1c60027128ab9ff", "85129599e58442b0", "b7417f6073cd6cff", "2ee3872dbc1c0d5d",
    "fa1c513c54840434", "16b627011dc5c0dd", "beee0b91247bb336", "5891a696acc72ad9", "628ee27bed09d955", "030a62b77aebbc2f",
    "3126acd50e4e1ea7", "2dadcffa16c37680", "16b627011dc5c0dd", "628ee27bed09d955", "3e255a681a3bf48f", "bb17f9db709f764c",
    "ffe50a4da9a6763a", "5d676ea3bb07f84e", "d58ef3021f8e4b6e", "38506e0dc755404f", "7c64e06cb9b08bda", "9402131ee1e98712",
    "432bf4b03579b6df", "f2cc46400d4f767c", "d251860c9fa94865", "66081b8e67870653", "79f8f05ab996c8cd", "91a83e33bd1d1b1e",
    "dfd268c1678fb78c", "628ee27bed09d955", "52756a90f39f8992", "5d9e2e75f7a7419e", "5c36fcea63f9ebac", "628ee27bed09d955",
    "3ea448408de0f13e", "8f41cc073e9fc15c", "66081b8e67870653", "66081b8e67870653", "a63b70ee2cec7ee5", "f10b03b3a9b37368",
    "8f074f24173491c2", "519b9619a152f2bb", "628ee27bed09d955", "789be615b899c0b1", "628ee27bed09d955", "f2cc46400d4f767c",
    "91d4bffb870ce257", "8f41cc073e9fc15c", "16b627011dc5c0dd", "5aeaff760453e97b", "8f41cc073e9fc15c", "1f42028caa08b3ad",
    "27fa67712beedb5d", "16b627011dc5c0dd", "2c53ffcd9908d6a8", "5c9d7f0fe1f1750b", "52756a90f39f8992", "8bc70ef47f53e5ab",
    "d0f9f6a0809f591d", "183132f95c23aa34", "1f177fe91b8286ee", "8f41cc073e9fc15c", "628ee27bed09d955", "51b6d4fc6036cf18",
    "8aa876ba80826204", "628ee27bed09d955", "030a62b77aebbc2f", "16b627011dc5c0dd", "8c245f660c47de87", "0e58511b1775c37b",
    "691b6362963e1c6b", "9b465187153b9e13", "8f41cc073e9fc15c", "f201d20ddae3daa5", "28346acaaf4778c3", "9452bfaaf540cfe4",
    "91f0c3b87b12ccaf", "9f0c75ac9d655fd2", "519b9619a152f2bb", "362764792d088da8", "87227db564e41dce", "030a62b77aebbc2f",
    "023ce77f20c60a27", "f14041be1fb42681", "5884a1de39e6df52", "628ee27bed09d955", "12b0c3c8619df4df", "2d2912e7ff60077d",
    "519b9619a152f2bb", "628ee27bed09d955", "5d676ea3bb07f84e", "e8f6dad905f6edaa", "15e4d2b0c099e7d0", "8752eaff21edd2c2",
    "836e89babfc194b8", "628ee27bed09d955", "8f41cc073e9fc15c", "5d9e2e75f7a7419e", "5d9e2e75f7a7419e", "458f1bae41a0fa21",
    "519b9619a152f2bb", "52756a90f39f8992", "b9b6ed143e9b9bbc", "cafe9393d783c15a", "b05f36522d7c0a30", "16b627011dc5c0dd",
    "9402131ee1e98712", "240568332cf009df", "9885db3390880d3e", "bc36d523dbe3fef3", "0da8267b093d5783", "2a19fc8983fdfe58",
    "66081b8e67870653", "5d676ea3bb07f84e", "87227db564e41dce", "4c070cffa7123cbb", "ba2d29d73ef91433", "119601055bb6d6a6",
    "8f41cc073e9fc15c", "417af0b2c7263c10", "6c2bea7c0ff21093", "f8f3fc2dcb9a74d1", "1f42028caa08b3ad", "5dc7865a2067c074",
    "ba2d29d73ef91433", "030a62b77aebbc2f", "7fed0fcdc9555942", "5dc7865a2067c074", "bb021c8a3a459516", "5d9e2e75f7a7419e",
    "030a62b77aebbc2f", "8a04def035f54ef9", "2bb5be45df144633", "5d676ea3bb07f84e", "16b354e1bbab3745", "5d676ea3bb07f84e",
    "8f41cc073e9fc15c", "87227db564e41dce", "ecab0ee7e204f4a8", "ec5ef232ee6eea5a", "78567c3633f3f77d", "030a62b77aebbc2f",
    "8771e5616351a511", "9402131ee1e98712", "e008a3d7afea3c68", "5309cf7e67d5009b", "8f41cc073e9fc15c", "9db613c477e6b6d9",
    "c9fe0a4459f5a9db", "16b354e1bbab3745", "628ee27bed09d955", "f8f3fc2dcb9a74d1", "9a661cb831ce2e86", "16b627011dc5c0dd",
    "79f8f05ab996c8cd", "ecab0ee7e204f4a8", "e117cbdb5df4f13c", "66081b8e67870653", "7a9895cb0fae3fce", "12d56912bf26aa5c",
    "9b6baa7b71478ff5", "628ee27bed09d955", "762358a7226e65dd", "d74ccedf45ed54d4", "a4a031ffde7add56", "628ee27bed09d955",
    "52756a90f39f8992", "628ee27bed09d955", "991fb2ef177a2d96", "66081b8e67870653", "706148a65873be82", "358ab0c0066ae64a",
    "9a3f745f25f23aa0", "f2baad7aac426a63", "eb21172e61c3e969", "c39dcc550a54192d", "5d676ea3bb07f84e", "38026f31526173e1",
    "e62fea93b2d89ead", "628ee27bed09d955", "c27df5898a9e1679", "b9b6ed143e9b9bbc", "87227db564e41dce", "dfd268c1678fb78c",
    "155bb3a84b3d4830", "774aa4b9358108e9", "7d2afe968d1f1f97", "5d676ea3bb07f84e", "628ee27bed09d955", "628ee27bed09d955",
    "89920de07fe70161", "519b9619a152f2bb", "66081b8e67870653", "44971633c4278982", "8163539a08280bfe", "ead0f213869d17f1",
    "66081b8e67870653", "65c125d7549a6c0d", "25108a30adf95968", "df88de280344f77b", "46cfe1d8f5d944e8", "2ce0a3009eb806c9",
    "0305d55f3d4639a4", "5dc7865a2067c074", "6e843f495086f6e7", "628ee27bed09d955", "dd8d888939df1c6c", "a241cd03904a17cd",
    "362764792d088da8", "85129599e58442b0", "611d2f7085e079eb", "628ee27bed09d955", "16b627011dc5c0dd", "79f8f05ab996c8cd",
    "7515751c6c863da4", "c12242b7605e1d95", "01bb2bfe3963fa05", "87227db564e41dce", "030a62b77aebbc2f", "4589a1814a093c18",
    "519b9619a152f2bb", "628ee27bed09d955", "52756a90f39f8992", "8f41cc073e9fc15c", "7e8f3656ea60aa27", "f2f99d02a2e7fed3",
    "8f41cc073e9fc15c", "387aa0f9ea6e6646", "6f76632e0ecfc0c8", "f75113db3ac467bb", "628ee27bed09d955", "e52b4d22c892d323",
    "8f41cc073e9fc15c", "5dc7865a2067c074", "52756a90f39f8992", "22ce5564b03a8e0f", "37378dc9630fb3da", "df9bc8278b598c52",
    "628ee27bed09d955", "1ca3923483390776", "d3fdceea8e1ad7a6", "628ee27bed09d955", "5d9e2e75f7a7419e", "38702748b28ae789",
    "ac745a8b42c66548", "0605aaab486fc37d", "16b627011dc5c0dd", "44971633c4278982", "463008a144d7d02c", "811d836d0e96258b",
    "f8f3fc2dcb9a74d1", "b8691b49cecd918a", "471e29de78535394", "628ee27bed09d955", "5d676ea3bb07f84e", "ad75703b9556bc58",
    "ecab0ee7e204f4a8", "36a5e8c428fdfb0c", "44971633c4278982", "628ee27bed09d955", "628ee27bed09d955", "183132f95c23aa34",
    "2eda10e55ab0f431", "66081b8e67870653", "514e52345eb8cd92", "b9b6ed143e9b9bbc", "38026f31526173e1", "9c113765dcd5387d",
    "d225ecd2f4aa24cc", "f8c47f36e71de834", "bc36d523dbe3fef3", "183132f95c23aa34", "8502e1139ac456c9", "8a04def035f54ef9",
    "be0920b84c483f6e", "628ee27bed09d955", "87227db564e41dce", "0e546068ceb77bcd", "c699acb962257608", "6471a69e25948f8c",
    "09a04cacf7ecb4ff", "8f41cc073e9fc15c", "ba9b5b772cd03bfe", "f82486f3ac284141", "83c8bf2fd04c68e1", "8706d44430f08f10",
    "66081b8e67870653", "9402131ee1e98712", "66081b8e67870653", "628ee27bed09d955", "ad6a13910ebc668d", "628ee27bed09d955",
    "183132f95c23aa34", "06bb29422d3719fc", "5d676ea3bb07f84e", "87227db564e41dce", "39467523909e6c10", "628ee27bed09d955",
    "8f41cc073e9fc15c", "f8f3fc2dcb9a74d1", "5d676ea3bb07f84e", "59c5088cbb949faa", "628ee27bed09d955", "16b354e1bbab3745",
    "5d676ea3bb07f84e", "f2cc46400d4f767c", "f8f3fc2dcb9a74d1", "2ee3872dbc1c0d5d", "628ee27bed09d955", "1b23f28551d330ab",
    "628ee27bed09d955", "628ee27bed09d955", "628ee27bed09d955", "f8f3fc2dcb9a74d1", "51b6d4fc6036cf18", "89920de07fe70161",
    "5bb87ffb0e6e07dc", "51b6d4fc6036cf18", "8f41cc073e9fc15c", "628ee27bed09d955", "16b627011dc5c0dd", "b9b6ed143e9b9bbc",
    "8f41cc073e9fc15c", "66081b8e67870653", "dfd268c1678fb78c", "a241cd03904a17cd",
)


def test_oi_analytics_outputs_are_frozen():
    assert len(EXPECTED_DIGESTS) == CASES
    changed = [i for i in range(CASES) if digest(i) != EXPECTED_DIGESTS[i]]
    assert changed == [], f"B.1 OI analytics output changed for corpus cases {changed[:20]} (of {len(changed)})"


def test_corpus_exercises_every_status_and_exception_path():
    statuses, raised = set(), set()
    for i in range(CASES):
        for out in outputs(i).values():
            if isinstance(out, dict):
                raised.add(out["raises"])
            else:
                statuses.update(result["status"] for _, result in out)
    assert statuses == {"OK", "NO_DATA", "STALE", "INSUFFICIENT_HISTORY", "MISSING_VALUE", "UNALIGNED",
                        "UNSUPPORTED", "INVALID"}
    assert {"ValueError", "TimingError"} <= raised


# ------------------------------------------------------------------ targeted cases (audit L4)
# The seeded corpus never builds a point-record bucket or a currency change and reaches a FLAT side (the price/OI
# ``note``) only once. These hand-built scenarios cover those paths without touching the frozen corpus above;
# their digests were generated the same way, from the B.1 implementation at commit 4a8ac48.


def _clean(period: str = "1H", n: int = 25, oi=lambda k: Decimal(100 + k), close=lambda k: Decimal(1000 + 10 * k)):
    """A complete, fresh bar series ending at AS_OF with one matching candle per bar (oldest first)."""
    bar, tf = timedelta(seconds=BAR_SECONDS[period]), CANDLE_TF[period]
    buckets, candles = [], []
    for k in range(n):
        end = AS_OF - bar * (n - 1 - k)
        buckets.append(Bucket(end - bar, end, end, True, oi(k), oi(k), "BTC", oi(k) * 1000, "USDT"))
        candles.append(Candle(end - tf.delta, end - MS, close(k)))
    return {"buckets": buckets, "candles": candles, "period": period, "unit": "coin",
            "max_age": bar.total_seconds() + 3600, "horizons": None, "as_of": AS_OF}


def _point_record(field: str) -> dict:
    s = _clean()
    point = Bucket(AS_OF - 3 * H, AS_OF - 2 * H, AS_OF - 2 * H, True, Decimal(9), Decimal(9), "BTC", Decimal(9), "USDT")
    setattr(point, field, None)  # no interval: a point record, never aligned or used
    s["buckets"].append(point)
    return s


def _currency(unit: str, field: str, value: str | None, index: int) -> dict:
    s = _clean()
    s["unit"] = unit
    setattr(s["buckets"][index], field, value)
    return s


TARGETED = (
    lambda: _point_record("period_start"),
    lambda: _point_record("period_end"),
    lambda: _currency("coin", "oi_coin_ccy", "ETH", -1),  # the latest bar in another base currency
    lambda: _currency("usd", "oi_usd_ccy", "USDC", 0),  # the 24h start in another quote currency
    lambda: _currency("coin", "oi_coin_ccy", None, -1),  # the latest bar without a currency
    lambda: _clean(oi=lambda k: Decimal(500)),  # OI unchanged, price rising
    lambda: _clean(close=lambda k: Decimal(1000)),  # price unchanged, OI rising
    lambda: _clean(oi=lambda k: Decimal(500), close=lambda k: Decimal(1000)),  # both unchanged
    lambda: _clean("4H", 7, oi=lambda k: Decimal(500 if k in (0, 6) else 400 + k), close=lambda k: Decimal(1000 - k)),
)
TARGETED_DIGESTS: tuple[str, ...] = (
    "4c2dd80a54316993", "4c2dd80a54316993", "04e9c06443bbdd4d", "14dfe8a76151c92c", "d36b49d439806dda",
    "5f47a83484060a40", "7dd88f670b7be773", "bc143c0bd2e710f9", "801c40b99bb27e99",
)


def test_targeted_outputs_are_frozen():
    assert len(TARGETED_DIGESTS) == len(TARGETED)
    changed = [k for k, build in enumerate(TARGETED) if _digest(_outputs(build())) != TARGETED_DIGESTS[k]]
    assert changed == [], f"B.1 OI analytics output changed for targeted cases {changed}"


def test_targeted_cases_reach_the_corpus_blind_spots():
    results = [r for build in TARGETED for out in _outputs(build()).values() for _, r in out]
    reasons = [r["reason"] or "" for r in results]
    assert sum(r["rejected"].get("buckets_not_interval", 0) for r in results) == 12  # 2 cases x 3 horizons x 2 APIs
    assert sum("changed unit/currency" in t for t in reasons) == 8  # coin: every horizon; usd: the 24h start; x 2
    assert sum("coin needs a currency" in t for t in reasons) == 6
    assert sum(1 for r in results if r.get("note")) == 10  # three all-FLAT cases x 3 horizons + the 4H 24h horizon
