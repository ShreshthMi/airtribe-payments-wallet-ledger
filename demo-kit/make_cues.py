"""Builds demo_steps.md (narration cue sheet) from run_log.json written by record.js."""
import json, subprocess

d = json.load(open("run_log.json"))
dur = float(subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                     "-of", "default=nw=1:nk=1", "demo_flow_silent.mp4"]).decode().strip())
mmss = lambda s: f"{int(s)//60}:{int(s)%60:02d}"
log = d["log"]
out = ["# Wallet ledger — demo flow (raw footage, silent): narration cue sheet", "",
       f"Video: `demo_flow_silent.mp4`, 1280x720 H.264, no audio, {mmss(dur)} ({dur:.1f} s).", "",
       "Every step below is a real HTTP request sent by the recorded browser page to the running API "
       "(through a pass-through proxy on :8100 that forwards `/api/*` unchanged to `localhost:8000`). "
       "Status codes and bodies are exactly what the API returned. The request block on screen is drawn as "
       "`curl ... localhost:8000/...`; that is the equivalent call. "
       "Timestamps are when the step appears; the response shows about 1.5 s later. "
       "Amounts are integer paise (100 paise = ₹1).", "",
       "| # | Time | Request | Status |", "|---|---|---|---|"]
for l in log:
    t = mmss(l.get("offsetSec") or 0)
    if l["step"] == 0:
        out.append(f"| — | {t} | Title card | — |")
    elif l.get("captured"):
        out.append(f"| {l['step']} | {t} | Captured terminal output: `docker compose exec -T api python -m scripts.stampede_http --runs 3` (run {l['ranAt']}) | exit 0 |")
    elif "status" in l:
        rep = " (`idempotent-replayed: true`)" if l.get("replayed") == "true" else ""
        out.append(f"| {l['step']} | {t} | `{l['method']} {l['path']}` | **{l['status']}**{rep} |")
    else:
        out.append(f"| — | {t} | {l['title']} | — |")
out += ["", "## Step by step", ""]
for l in log:
    t = mmss(l.get("offsetSec") or 0)
    if l["step"] == 0:
        out += [f"**[{t}] Title card** — \"Wallet ledger — demo flow (raw footage, silent)\".", ""]
        continue
    if l.get("captured"):
        out += [f"{l['step']}. **[{t}] {l['title']}**",
                f"   - Command (run from the repo dir at {l['ranAt']}, before recording): "
                "`docker compose exec -T api python -m scripts.stampede_http --runs 3`",
                "   - Output shown on screen:", "", "```", l["output"].rstrip(), "```", ""]
        continue
    if "status" not in l:
        out += [f"**[{t}] {l['title']}** — table of the status codes observed above.", ""]
        continue
    hdrs = ", ".join(f"`{k}: {v}`" for k, v in l["headers"].items() if k != "Content-Type")
    out.append(f"{l['step']}. **[{t}] {l['title']}**")
    out.append(f"   - Request: `{l['method']} {l['path']}`" + (f" — headers {hdrs}" if hdrs else ""))
    if l.get("body") is not None:
        out.append(f"   - Body: `{json.dumps(l['body'], ensure_ascii=False)}`")
    line = f"   - Real status: **{l['status']}**"
    if l.get("replayed"):
        line += f", response header `idempotent-replayed: {l['replayed']}`"
    out.append(line)
    r = l["response"]
    if isinstance(r, dict):
        keys = ["id", "status", "code", "amount", "balance", "answer", "mismatch_count", "entries_scanned", "checks_run"]
        bits = [f"{k}={json.dumps(r[k], ensure_ascii=False)}" for k in keys if k in r]
        if r.get("risk_flags"):
            bits.append("risk_flags=" + ",".join(f["rule"] for f in r["risk_flags"]))
        if "entries" in r and isinstance(r["entries"], list):
            bits.append(f"{len(r['entries'])} entries")
        if "transfers" in r:
            bits.append("held ids=" + ",".join(str(x["id"]) for x in r["transfers"]))
        if bits:
            out.append("   - Response highlights: " + "; ".join(bits))
    if l.get("note"):
        out.append(f"   - On-screen note: {l['note']}")
    out.append("")
open("demo_steps.md", "w").write("\n".join(out) + "\n")
print("\n".join(out[:40]))
