#!/usr/bin/env python3
"""Build the multi-region Bedrock-Usage-Dashboard (usage + estimated cost).

    python3 bedrock_usage_dashboard.py           # write dashboard.json only
    python3 bedrock_usage_dashboard.py --apply   # publish to CloudWatch

Installers call publish(region). Models with token usage in the last
LOOKBACK_DAYS are priced from the AWS Price List API, so re-run after adopting
a new model or region.

The dashboard is shared by several projects and each keeps an identical copy of
this file. Apply any change to all copies.
"""
import datetime as dt
import json
import logging
import re
import sys

import boto3

logger = logging.getLogger(__name__)

NAME = "Bedrock-Usage-Dashboard"
HOME = "us-west-2"
REGIONS = ["us-west-2", "ap-northeast-2", "us-east-1", "us-east-2", "eu-central-1", "ap-southeast-1"]
LOOKBACK_DAYS = 60
NS = "AWS/Bedrock"
KINDS = {
    "input": "InputTokenCount",
    "output": "OutputTokenCount",
    "cache_read": "CacheReadInputTokenCount",
    "cache_write": "CacheWriteInputTokenCount",
}
SKIP = re.compile(r"batch|flex|priority|provisioned|reserved|latency|custom|ultrafast|1h")


def usage(region):
    """{(model_id, long_ctx): {kind: tokens}} over the lookback window."""
    cw = boto3.client("cloudwatch", region_name=region)
    end = dt.datetime.now(dt.timezone.utc)
    out = {}
    for long_ctx, dims in ((False, "ModelId"), (True, "ModelId,ContextWindow")):
        for kind, metric in KINDS.items():
            query = [{"Id": "q", "Expression":
                      f"SEARCH('{{{NS},{dims}}} MetricName=\"{metric}\"', 'Sum', 86400)"}]
            for page in cw.get_paginator("get_metric_data").paginate(
                    MetricDataQueries=query, StartTime=end - dt.timedelta(days=LOOKBACK_DAYS), EndTime=end):
                for r in page["MetricDataResults"]:
                    total = sum(r["Values"])
                    if total:
                        model = r["Label"].split()[0]
                        row = out.setdefault((model, long_ctx), {})
                        row[kind] = row.get(kind, 0) + total
    return out


def norm(text):
    return re.sub(r"[^a-z0-9]", "", text.lower())


def price_table(region):
    """{(model_key, is_global, long_ctx, kind): USD per 1M tokens}."""
    client = boto3.client("pricing", region_name="us-east-1")
    table = {}
    for service in ("AmazonBedrock", "AmazonBedrockFoundationModels", "AmazonBedrockService"):
        for page in client.get_paginator("get_products").paginate(
                ServiceCode=service, Filters=[{"Type": "TERM_MATCH", "Field": "regionCode", "Value": region}]):
            for raw in page["PriceList"]:
                product = json.loads(raw)
                attrs = product["product"]["attributes"]
                usage_type = attrs.get("usagetype", "").lower()
                if SKIP.search(usage_type):
                    continue
                flat = norm(usage_type)
                kind = ("cache_read" if "cacheread" in flat else
                        "cache_write" if "cachewrite" in flat else
                        "output" if "outputtoken" in flat else
                        "input" if "inputtoken" in flat else None)
                if not kind:
                    continue
                name = attrs.get("model") or attrs.get("servicename", "")
                if "titanembeddingv2" in flat:
                    name = "titanembedtextv2"
                key = norm(name.replace("(Amazon Bedrock Edition)", ""))
                for prefix in ("claude", "openai", "amazon"):
                    key = key.removeprefix(prefix)
                for term in product["terms"].get("OnDemand", {}).values():
                    for dim in term["priceDimensions"].values():
                        usd = float(dim["pricePerUnit"].get("USD", 0))
                        if dim["unit"].startswith("1K"):
                            usd *= 1000
                        if usd:
                            table[(key, "global" in flat, "longctx" in flat or "longcontext" in flat, kind)] = usd
    return table


def model_key(model_id):
    m = model_id.split("/")[-1]
    if "titan-embed-text-v2" in m:
        return "titanembedtextv2"
    m = re.sub(r"^(us|eu|apac|global)\.", "", m)
    m = re.sub(r"^(anthropic|openai|amazon|cohere|stability)\.", "", m)
    m = re.sub(r"(-\d{8})?(-v\d+)?(:\d+)?$", "", m)
    return norm(m.removeprefix("claude-"))


def short_name(model_id):
    m = model_id.split("/")[-1]
    m = re.sub(r"^(us|eu|apac|global)\.", "", m)
    m = re.sub(r"^(anthropic|openai|amazon)\.", "", m)
    m = re.sub(r"(-\d{8})?(-v\d+)?(:\d+)?$", "", m).removeprefix("claude-")
    m = re.sub(r"(\d)-(\d)(?!\d)", r"\1.\2", m)
    return m


def collect(regions):
    """One row per (region, model) with its tokens and prices."""
    rows, unpriced, active = [], set(), []
    for region in regions:
        try:
            data = usage(region)
        except Exception as e:  # e.g. region blocked by policy
            logger.warning("Usage lookup failed for %s: %s", region, e)
            continue
        if not data:
            continue
        active.append(region)
        try:
            prices = price_table(region)
        except Exception as e:  # e.g. no pricing:GetProducts permission: show usage without cost
            logger.warning("Price lookup failed for %s: %s", region, e)
            prices = {}
        for model in sorted({m for m, _ in data}):
            is_global = model.startswith("global.")

            def price(kind, long_ctx):
                key = model_key(model)
                return prices.get((key, is_global, long_ctx, kind))

            base = {k: price(k, False) for k in data.get((model, False), {})}
            if any(v is None for v in base.values()):
                unpriced.add(model)
            long_ctx = data.get((model, True), {})
            rows.append({
                "region": region, "model": model, "name": short_name(model),
                "tokens": data.get((model, False), {}),
                "price": {k: v for k, v in base.items() if v is not None},
                # Long-context series is a subset of the base series: add only the price difference.
                "extra": {k: price(k, True) - base[k] for k in long_ctx
                          if base.get(k) is not None and price(k, True) is not None},
            })
    return rows, sorted(unpriced), active


class Query:
    """Accumulates hidden source metrics and visible expressions for one widget."""

    def __init__(self):
        self.metrics, self.n = [], 0

    def source(self, row, kind, long_ctx=False):
        self.n += 1
        mid = f"m{self.n}"
        dims = ["ModelId", row["model"]] + (["ContextWindow", "1M"] if long_ctx else [])
        self.metrics.append([NS, KINDS[kind], *dims,
                             {"id": mid, "region": row["region"], "stat": "Sum", "visible": False}])
        return mid

    def cost_terms(self, rows):
        terms = []
        for row in rows:
            for kind, usd in row["price"].items():
                terms.append(f"FILL({self.source(row, kind)},0)*{usd / 1e6:.12f}")
            for kind, usd in row["extra"].items():
                if usd:
                    terms.append(f"FILL({self.source(row, kind, True)},0)*{usd / 1e6:.12f}")
        return terms

    def total(self, terms, label):
        """Show the sum of terms, split into hidden parts to keep each expression short."""
        if not terms:
            return None
        parts = []
        for i in range(0, len(terms), 20):
            self.n += 1
            parts.append(f"p{self.n}")
            self.metrics.append([{"expression": "+".join(terms[i:i + 20]), "id": parts[-1], "visible": False}])
        return self.show("+".join(parts), label)

    def show(self, expression, label, **opts):
        self.n += 1
        self.metrics.append([{"expression": expression, "label": label, "id": f"e{self.n}", **opts}])
        return f"e{self.n}"


def widget(x, y, w, h, title, metrics, view="timeSeries", period=3600, **extra):
    props = {"title": title, "view": view, "period": period, "metrics": metrics, **extra}
    if view in ("singleValue", "pie", "bar"):
        props["setPeriodToTimeRange"] = True
    return {"type": "metric", "x": x, "y": y, "width": w, "height": h, "properties": props}


def text(y, markdown, height=1):
    return {"type": "text", "x": 0, "y": y, "width": 24, "height": height, "properties": {"markdown": markdown}}


def account_total(regions, metric, label):
    """Sum of the dimensionless (all models) series across regions."""
    q = Query()
    ids = []
    for i, region in enumerate(regions):
        ids.append(f"r{i}")
        q.metrics.append([NS, metric, {"id": f"r{i}", "region": region, "stat": "Sum", "visible": False}])
    q.total([f"FILL({i},0)" for i in ids], label)
    return q.metrics


def by_region(regions, metric):
    return [[NS, metric, {"region": r, "stat": "Sum", "label": r}] for r in regions]


def search(regions, metric, stat, period):
    return [[{"expression": f"SEARCH('{{{NS},ModelId}} MetricName=\"{metric}\"', '{stat}', {period})",
              "region": r, "id": f"s{i}", "label": f"{r[:2]}·{r.split('-')[1]} ${{PROP('Dim.ModelId')}}"}]
            for i, r in enumerate(regions)]


def build(rows, unpriced, regions, home):
    names = sorted({r["name"] for r in rows if r["price"]})
    priced = lambda **f: [r for r in rows if r["price"] and all(r[k] == v for k, v in f.items())]
    widgets = []

    note = (f"# Bedrock 사용량 · 비용\n리전: {', '.join(regions)} (합산) · 기본 기간 7일 · 시간축은 UTC/브라우저 설정\n\n"
            "**비용은 추정치입니다.** 토큰 × 온디맨드 Standard 단가이며 캐시 쓰기는 5분/30분 단가를 적용합니다. "
            "실제 청구액은 Cost Explorer를 확인하세요. 새 모델은 `bedrock_usage_dashboard.py --apply` 재실행 후 비용에 반영됩니다.")
    if unpriced:
        note += f"\n\n단가 미확인(비용에서 제외): {', '.join('`%s`' % m for m in unpriced)}"
    widgets.append(text(0, note, 4))

    q = Query()
    q.total(q.cost_terms(priced()), "추정 비용 (USD)")
    widgets.append(widget(0, 4, 6, 4, "추정 비용 (USD)", q.metrics, "singleValue", singleValueFullPrecision=False))
    widgets.append(widget(6, 4, 6, 4, "API 호출", account_total(regions, "Invocations", "호출"), "singleValue"))
    q = Query()
    q.total([f"FILL({q.source(r, k)},0)" for r in rows for k in r["tokens"]], "전체 토큰")
    widgets.append(widget(12, 4, 6, 4, "전체 토큰 (캐시 포함)", q.metrics, "singleValue"))
    q = Query()
    read, total = [], []
    for r in rows:
        for k in r["tokens"]:
            if k == "output":
                continue
            mid = q.source(r, k)
            total.append(f"FILL({mid},0)")
            if k == "cache_read":
                read.append(f"FILL({mid},0)")
    if read:
        read_id, total_id = q.total(read, "read"), q.total(total, "total")
        for metric in q.metrics:
            if isinstance(metric[0], dict) and metric[0]["id"] in (read_id, total_id):
                metric[0]["visible"] = False
        q.show(f"100*{read_id}/{total_id}", "%")
        widgets.append(widget(18, 4, 6, 4, "캐시 읽기 비율 (% of 입력)", q.metrics, "singleValue"))

    q = Query()
    for name in names:
        q.total(q.cost_terms(priced(name=name)), name)
    widgets.append(widget(0, 8, 12, 8, "모델별 추정 비용 (USD)", q.metrics, "bar"))
    q = Query()
    for region in regions:
        if priced(region=region):
            q.total(q.cost_terms(priced(region=region)), region)
    widgets.append(widget(12, 8, 12, 8, "일별 추정 비용 · 리전별 (USD)", q.metrics, "timeSeries", 86400, stacked=True))

    widgets.append(text(16, "## 토큰"))
    q = Query()
    for kind, label in (("input", "입력"), ("output", "출력"), ("cache_read", "캐시 읽기"), ("cache_write", "캐시 쓰기")):
        q.total([f"FILL({q.source(r, kind)},0)" for r in rows if kind in r["tokens"]], label)
    widgets.append(widget(0, 17, 12, 7, "토큰 유형별 추이", q.metrics, stacked=True))
    q = Query()
    for name in sorted({r["name"] for r in rows if r["tokens"]}):
        q.total([f"FILL({q.source(r, k)},0)" for r in rows if r["name"] == name for k in r["tokens"]], name)
    widgets.append(widget(12, 17, 12, 7, "모델별 토큰 (캐시 포함)", q.metrics, "bar"))

    widgets.append(text(24, "## 호출 · 성능 · 오류"))
    widgets.append(widget(0, 25, 12, 7, "리전별 호출", by_region(regions, "Invocations"), stacked=True))
    widgets.append(widget(12, 25, 12, 7, "모델별 호출", search(regions, "Invocations", "Sum", 3600), stacked=True))
    widgets.append(widget(0, 32, 12, 7, "응답 지연 p90 (ms)", search(regions, "InvocationLatency", "p90", 3600)))
    widgets.append(widget(12, 32, 12, 7, "첫 토큰까지 p90 (ms, 스트리밍)", search(regions, "TimeToFirstToken", "p90", 3600)))
    for x, metric, title in ((0, "InvocationClientErrors", "클라이언트 오류 (4xx)"),
                             (8, "InvocationServerErrors", "서버 오류 (5xx)"),
                             (16, "InvocationThrottles", "스로틀")):
        widgets.append(widget(x, 39, 8, 6, title, by_region(regions, metric), stacked=True))
    widgets.append(widget(0, 45, 24, 6, "TPM 쿼터 사용 추정 (분당, 모델별)",
                          search(regions, "EstimatedTPMQuotaUsage", "Sum", 60), period=60))
    widgets = [w for w in widgets if w["type"] != "metric" or w["properties"]["metrics"]]
    for w in widgets:
        if w["type"] == "metric":
            w["properties"]["region"] = home
    return {"start": "-P7D", "periodOverride": "inherit", "widgets": widgets}


def publish(region=HOME, apply=True):
    """Build the dashboard and, if apply is set, put it in the given region."""
    regions = sorted(set(REGIONS) | {region}, key=lambda r: (r != region, r))
    rows, unpriced, active = collect(regions)
    if apply and not active:
        logger.warning("No Bedrock usage found; publishing a dashboard without cost or token data")
    body = build(rows, unpriced, active or [region], region)
    if not apply:
        return body
    result = boto3.client("cloudwatch", region_name=region).put_dashboard(
        DashboardName=NAME, DashboardBody=json.dumps(body, ensure_ascii=False))
    for message in result.get("DashboardValidationMessages", []):
        logger.warning("Dashboard validation: %s", message)
    return body


def main():
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    apply = "--apply" in sys.argv
    body = publish(HOME, apply)
    if apply:
        logger.info("Published %s (%s)", NAME, HOME)
    else:
        with open("dashboard.json", "w") as f:
            json.dump(body, f, ensure_ascii=False, indent=1)
        logger.info("Wrote dashboard.json")


if __name__ == "__main__":
    main()
