import csv
import json
import os
import sqlite3
import sys
from collections import Counter
from pathlib import Path

BASE = Path(__file__).resolve().parent
Data = BASE.parent / "dataset"
Out = BASE.parent / "output.csv"
MIN_OUTCOMES = 20
_WARNED: dict = {}

# Colums in sqlite

COLS = {
	"ad_id": "ad_id",
	"scope_id": "scope_id",
	"spend": "spend_usd",
	"impressions": "impressions",
	"clicks": "clicks",
	"outcomes": "outcomes",
	"secondary_num": "returns",
	"secondary_den": "orders",
	"published": "published_at",
}


# Sqlite

def query(db_name: str, sql: str, params: tuple = ()) -> list[dict]:
	path = Data / db_name.strip()
	if not path.exists():
		raise FileNotFoundError(
			f"{path} not found. Files in {Data}: {sorted(p.name for p in Data.glob('*'))}"
		)

	con = sqlite3.connect(path)
	con.row_factory = sqlite3.Row
	try:
		return [dict(r) for r in con.execute(sql, params).fetchall()]
	except sqlite3.OperationalError as e:
		tables = [r[0] for r in con.execute(
			"SELECT name FROM sqlite_master WHERE type='table' ")]
		raise RuntimeError(f"{e} in {db_name}. Tables that exist: {tables}") from e
	finally:
		con.close()


def query_in(db_name: str, sql: str, ids: list, extra: tuple = (), size: int = 500) -> list[dict]:
	out = []
	for i in range(0, len(ids), size):
		chunk = ids[i:i + size]
		out += query(db_name, sql.format(q=",".join("?" * len(chunk))), (*chunk, *extra))

	return out

def latest(rows: list[dict], keys: list[str]) -> list[dict]:
	best: dict = {}
	for r in rows:
		k = tuple(r.get(x) for x in keys)
		if k not in best or (r.get("reported_on") or "") >= (best[k].get("reported_on") or ""):
			best[k] = r
		
	return list(best.values())


def inspect_all() -> None:
	for db in sorted(Data.glob("*.sqlite")):
		print(f"\n== {db.name}")
		for t in query(db.name, "SELECT name FROM sqlite_master WHERE type='table' "):
			cols = [c["name"] for c in query(db.name, f"PRAGMA table_info({t['name']})")]
			print(f" {t['name']}: { ', '.join(cols)}")


# sqlite values
def show_values() -> None:
	checks = [
		("outcome_reports.sqlite", "outcome_reports", "event"),
		("outcome_reports.sqlite", "outcome_reports", "stage"),
		("outcome_reports.sqlite", "outcome_reports", "measurement_definition"),
		("secondary_reports.sqlite", "secondary_reports", "metric"),
		("secondary_reports.sqlite", "secondary_reports", "window_days"),
		("ad_limits.sqlite", "ad_limits", "reason"),
		("case_scopes.sqlite", "case_scopes", "eligible"),
	]
	for db, tbl, col in checks:
		rows = query(db, f"SELECT {col} AS v, COUNT(*) AS n FROM {tbl} GROUP BY {col} ORDER BY n DESC LIMIT 15")
		print(f"{tbl}.{col}: {[(r['v'], r['n']) for r in rows]}")
	with open(requests_file(False), newline="") as f:
		reader = csv.DictReader(f)
		print("\n marketing_requests.csv columns:", reader.fieldnames)
		print("first row:", next(reader, None))	



def get_brief(campaign_id: str) -> str:
	""" Capaign briefs in dataset. Match by campaign_id. """
	for p in (Data / "campaign_briefs").glob(f"*{campaign_id}*"):
		return p.read_text()
	return ""



def get_scopes(case_id: str) -> list[dict]:
	return query("case_scopes.sqlite", "SELECT * FROM case_scopes WHERE case_id = ?",(case_id,))


def get_deliveries(scope_id: str, as_of: str) -> list[dict]:
	return query("delivery_report.sqlite", " SELECT * FROM delivery_report WHERE scope_id = ? AND delivery_date <= ?",(scope_id, as_of) )


def get_ad_limits(scope_id: str, as_of: str) -> dict:
	rows = query("ad_limits.sqlite",
				 "SELECT * FROM ad_limits WHERE scope_id = ? AND reported_on <= ?"
				 "AND (effective_on IS NULL OR effective_on <= ?)",
				 (scope_id, as_of, as_of))
	return {r["ad_id"]: r for r in latest(rows, ["ad_id"])}


def get_outcomes(delivery_ids: list[str],as_of: str, event:str) -> list[dict]:
	sql = " SELECT * FROM outcome_reports WHERE delivery_id IN ({q}) AND reported_on <= ?"
	extra = (as_of,)
	if event:
		sql += " AND event = ?"
		extra += (event,)
	return latest(query_in("outcome_reports.sqlite", sql,delivery_ids,extra),["delivery_id","event","stage"])



def get_secondary(delivery_ids: list[str],as_of: str, metric: str) -> list[dict]:
	sql = "SELECT * FROM secondary_reports WHERE delivery_id IN ({q}) AND reported_on <= ?"
	extra = (as_of,)
	if metric:
		sql += " AND metric = ?"
		extra += (metric,)
	return latest(query_in("secondary_reports.sqlite", sql, delivery_ids,extra), ["delivery_id", "metric", "window_days"])


def get_ab_tests(delivery_ids: list) -> list[dict]:
	return query("ab_tests.sqlite", "SELECT * FROM ab_tests WHERE delivery_id IN ({q})",delivery_ids)


def get_video_segments(delivery_id: str) -> list[dict]:
	return query("video_segment_metrics.sqlite", 
		"SELECT * FROM video_segment_metrics WHERE delivery_id = ? ORDER BY segment_start_ms",(delivery_id,))


def get_creative(ad_id: str) -> dict:
	rows = query("ads.sqlite", "SELECT * FROM ads WHERE ad_id = ?", (ad_id,))
	return rows[0] if rows else {}


# Metrics

def safe_div(a, b):
	return a / b if b else None

def num(x) -> float:
	try:
		return float(x)
	except (TypeError, ValueError):
		return 0.0



def summarize(deliveries: list[dict], outcomes: list[dict], secondary: list[dict]) -> dict:
	spend = sum(num(r.get("spend_usd")) for r in deliveries)
	imps = sum(num(r.get("impressions")) for r in deliveries)
	clicks = sum(num(r.get("clicks")) for r in deliveries)
	outs = sum(num(r.get("count")) for r in outcomes)
	sec_n = sum(num(r.get("numerator")) for r in secondary)
	sec_d = sum(num(r.get("denominator")) for r in secondary)

	return {
	"spend": spend,
	"impressions": imps,
	"outcomes": outs,
	"ctr": safe_div(clicks, imps),
	"cost_per_outcome": safe_div(spend, outs),
	"secondary_rate": safe_div(sec_n, sec_d),
	}


# Passes secondary
def passes_secondary(rate, op, limit_pct) -> bool:
	if rate is None or limit_pct is None:
		return True
	pct = rate * 100
	o = (op or "<=").strip().lower()
	if o in ("<", "lt", "less_than"):
		return pct < limit_pct
	if o in (">", "gt", "greater_than"):
		return pct > limit_pct
	if o in (">=", "gte", "min", "at_least"):
		return pct >= limit_pct
	return pct <= limit_pct



# reject reasons

def reject_reason(c: dict, sec: tuple, min_outcomes: int = MIN_OUTCOMES):
	if c["cost_per_outcome"] is None:
		return "no outcomes"
	if c["outcomes"] < min_outcomes:
		return "below min outcomes"
	if not passes_secondary(c["secondary_rate"], *sec):
		return "secondary limit exceeded"
	if c["cap_usd"] <= 0:
		return "no spend capacity"
	return None


# Allocation

def allocate(candiates: list[dict], budget: float, sec: tuple, scope_caps: dict) -> tuple[list[dict], float]:
		ok = [c for c in candiates if reject_reason(c, sec) is None]
		
		ok.sort(key = lambda c: c["cost_per_outcome"])
		left, plan = budget, []
		scope_left = dict(scope_caps)
		for c in ok:
			sid = c["scope_id"]
			amt = min(left, c["cap_usd"], scope_left.get(sid, float("inf")) )
			if amt > 0:
				plan.append({"ad_id": c["ad_id"], "scope_id": c["scope_id"], "amount_usd": round(amt, 2)})
				left -= amt
				scope_left[sid] = scope_left.get(sid, float("inf")) - amt
			
		return plan, round(left, 2)


# LLM analyze
def llm_creative_notes(ad_id: str, brief: str) -> list[dict]:
	return[]

def propose_test(ad_id: str) -> list[dict]:
	return [{
		"type": "proposed",
		"ad_id": ad_id,
		"arms": ["control", "variant"],
		"changes": "TODO",
		"held_fixed": ["audience", "placement", "offer"],
		"decision_rule": "TODO: primary & secondary result that would change the plan",
	}]

def pick(req: dict, *names, default=None):
	for n in names:
		v = req.get(n)
		if v not in (None, ""):
			return v
	return default


def is_eligible(scope: dict) -> bool:
	return str(scope.get("eligible", 1)).strip().lower() not in ("0", "false","no","n","")



# Per - case pipeline
def plan_case(req: dict) -> dict:
	case_id = req["case_id"]
	campaign_id = pick(req, "campaign_id", default="")
	as_of = pick(req, "as_of", "as_of_date", default="9999-12-31")
	budget = num(pick(req, "budget_usd", "budget_inr", "budget", default=0))
	event = pick(req, "primary_event", "outcome_event", "primary_outcome")
	metric = pick(req, "secondary_metric")
	op = pick(req, "secondary_operator", default="<=")
	lp = pick(req, "secondary_limit_pct", "secondary_limit")
	limit_pct = None if lp is None else num(lp)
	sec = (op, limit_pct)

	if not event and not _WARNED.get("event"):
		print("Warning: no success_event in the request; summing ALL outcome events")
		_WARNED["event"] = True

	brief = get_brief(campaign_id)
	cands, refs, scope_caps = [], [], {}


	for scope in get_scopes(case_id):
		if not is_eligible(scope):
			continue

		sid = scope["scope_id"]
		scope_caps[sid] = num(scope["max_spend_usd"]) if scope.get("max_spend_used") not in (None, "") else float("inf")
		
		deliveries = get_deliveries(sid, as_of)
		if not deliveries:
			continue

		ids = [d["delivery_id"] for d in deliveries]
		ad_of = {d["delivery_id"]: d["ad_id"] for d in deliveries}
		outcomes = get_outcomes(ids, as_of, event)
		secondary = get_secondary(ids, as_of, metric)
		limits = get_ad_limits(sid, as_of)
		
		for ad_id in sorted({d["ad_id"] for d in deliveries}):
			d_rows = [d for d in deliveries if d["ad_id"] == ad_id]
			o_rows = [o for o in outcomes if ad_of.get(o["delivery_id"]) == ad_id ]
			s_rows = [s for s in secondary if ad_of.get(s["delivery_id"]) == ad_id ]
			s = summarize(d_rows, o_rows, s_rows)


			caps = []
			lim = limits.get(ad_id)
			if lim:
				for k in ("remaining_capacity", "max_spend_usd"):
					if lim.get(k) not in (None, ""):
						caps.append(num(lim[k]))

			cap = min(caps) if caps else min(scope_caps[sid], budget)
			cands.append({"ad_id": ad_id, "scope_id": sid, "cap_usd": cap, **s})
			refs.append({"source": f"delivery:{sid}:{ad_id}","supports": "performace used for ranking" })




    # > cands -> candidates 
	plan, unalloc = allocate(cands, budget, sec, scope_caps)
	funded = {p["ad_id"] for p in plan}
	rejected = Counter(r for c in cands if (r := reject_reason(c, sec)))
	rationale = ("Funded the lowest cost_per_outcome placements within the secondary_limit;" "the remainder is unallocated for lack of supported placements.")
	if rejected:
		rationale += "Excluded candidaes: " + ", ".join(f"{n} {k}" for k, n in rejected.items()) + "."

	return {
		"case_id": case_id,
		"allocations_json": plan,
		"unallocated_budget_usd": unalloc,
		"decision_metrics_json": [{"ad_id": c["ad_id"], "scope_id": c["scope_id"],
								  "primary": c["cost_per_outcome"],
								  "secondary": c["secondary_rate"],
								  "secondary_limit": limit_pct,
								  "within_limit": passes_secondary(c["secondary_rate"], op, limit_pct)}
								  for c in cands if c["ad_id"] in funded ],

		"creative_recommendations_json": [n for a in funded for n in llm_creative_notes(a, brief)],
		"comparisons_json": [t for a in list(funded) for t in propose_test(a)],
		"evidence_refs_json": refs,
		"rationale": rationale,
					 
	}



# Output + Evaluation
JSON_COLS = ["allocations_json", "decision_metrics_json", "creative_recommendations_json",
				"comparisons_json","evidence_refs_json"]

HEADER = ["case_id", "allocations_json", "unallocated_budget_usd","decision_metrics_json",
			"creative_recommendations_json", "comparisons_json","evidence_refs_json", "rationale"]

def requests_file(sample: bool) -> Path:
	return Data/("sample_marketing_requests.csv" if sample else Data/"marketing_requests.csv") 


# run - Generates *.csv file
def run(sample: bool = False) -> None:	
	with open(requests_file(sample),newline="") as f, open(Out, "w", newline="") as o:
		reader = csv.DictReader(f)
		print("request columns:", reader.fieldnames)
		w = csv.DictWriter(o, fieldnames=HEADER)
		w.writeheader()
		for req in reader:
			row = plan_case(req)
			for c in JSON_COLS:
				row[c] = json.dumps(row[c])
			w.writerow(row)

	print(f"wrote {Out}")


# Evaluation fron the *csv file
def evaluate(sample: bool = False) -> None:
	with open(requests_file(sample), newline="") as f:
		reqs = {r["case_id"]: r for r in csv.DictReader(f)}


	lines = ["# Evaluation", ""]
	for row in csv.DictReader(f):
		cid, problems = row["case_id"], []
		alloc = json.loads(row["allocations_json"])
		total = sum(a["amount_usd"] for a in alloc)
		budget = num(pick(reqs.get(cid, {}),"budget_usd","budget_inr",budget, default=0))
		
		if abs(total + float(row["unallocated_budget_usd"]) - budget) > 0.01:
			problems.append("allocated + unallocated != budget")

		if any(not m.get("within_limit", True) for m in json.loads(row["decision_metrics_json"])):
			problems.append("funded ad breaks secondary limit")

		if alloc and not json.loads(row["evidence_refs_json"]):
			problems.append(" no evidence refs ")

		status = "PASS" if not problems else "FAIL (" + ";".join(problems) +")"
		lines.append(f"- {cid}: {status}")

	Path("evaluation").mkdir(exist_ok=True)
	Path("evaluation/evaluation.md").write_text("\n".join(lines))
	print("wrote evaluation/evaluation.md")



if __name__ == '__main__':
	cmd = sys.argv[1] if len(sys.argv) > 1 else "run"
	sample = "--sample" in sys.argv
	{
		"inspect": inspect_all,
		"values": show_values,
		"run": lambda: run(sample),
		"eval": lambda: evaluate(sample), 
	} [cmd]()

 