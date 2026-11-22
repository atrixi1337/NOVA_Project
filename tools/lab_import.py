#!/usr/bin/env python3
"""Import the SOC lab's LLM provider keys + catalogue into NOVA's vault (READ-ONLY on the lab).

Reads (never writes): <lab>/lab.env, ~/.agentic_keys/store.json, the lab's
agentic-agent/llm_providers.py catalogue (for inline default keys).
Sends key VALUES to the phone's vault over SSH stdin (never argv, temp files,
terminal or logs) and the NON-secret provider specs to ~/.nova/providers.json.

    python3 tools/lab_import.py --dry-run     # names/counts only
    python3 tools/lab_import.py --apply       # push keys + provider specs
    python3 tools/lab_import.py --check       # one ping per provider (from the phone), disable failures

Only inference keys are imported. Explicitly excluded: VT, abuse.ch, Slack,
BRIDGE_*, AGENT_API_KEY, CMD_API_KEY, YOU_API_KEY, SERVICENOW, dashboard, wazuh.
"""
import argparse, json, os, re, subprocess, sys, shlex
from pathlib import Path

LAB = Path(os.getenv("LAB_DIR", "/home/dev/soc-lab"))
STORE = Path.home() / ".agentic_keys" / "store.json"
SSH = ["ssh", "-i", str(Path.home() / ".ssh/nova_phone_key"), "-p", "8022", "-o", "BatchMode=yes",
       "-o", "ConnectTimeout=10", "u0_a318@192.168.10.112"]

EXCLUDE = {"VT_API_KEY", "ABUSECH_AUTH_KEY", "SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "SLACK_SIGNING_SECRET",
           "BRIDGE_KEY", "BRIDGE_SECRET", "AGENT_API_KEY", "CMD_API_KEY", "YOU_API_KEY", "DASHBOARD_PASSWORD",
           "SERVICENOW_PASSWORD", "WAZUH_INDEXER_PASS", "WAZUH_MANAGER_PASS"}

# (provider id, label, base_url, models, paid, rpm, note, extra) ; key from ("env", NAME)|("store", name)|("llm", lab-provider-id)
P = lambda **k: k
SPECS = [
 # ---- lab triage chain: shared freely, only each provider's own limits ----
 P(id="ifm-lab", label="IFM K2-Horizon (lab key, free)", base="https://api.ifm.ai/v1", models=["IFM/K2-Horizon-375B-A23B"],
   paid=False, rpm=0, key=("env", "IFM_API_KEY"), slow=True, note="lab triage primary; ~20M tok/day free"),
 P(id="tokenharbor", label="TokenHarbor MiMo (free)", base="https://tokenharbor.ai/v1", models=["mimo-v2.6-flash:free"],
   paid=False, rpm=0, key=("env", "TOKENHARBOR_API_KEY"), note=":free models only; weekly token quota"),
 P(id="coarena", label="Coarena (free tier)", base="https://coarena.ai/api/v1",
   models=["gemini-3-8-flash", "deepseek-v4-1-flash-1017"], paid=False, rpm=10, key=("env", "COARENA_API_KEY"),
   note="free tier: 10 req/min shared bucket + daily cap; do not poll"),
 P(id="infron-lab", label="Infron free (lab key)", base="https://llm.onerouter.pro/v1",
   models=["deepseek/deepseek-v4-flash-0731:free"], paid=False, rpm=0, key=("env", "INFRON_API_KEY"), note=":free ids only"),
 # ---- other free / free-launch providers found in the lab ----
 P(id="hms", label="100milionseek (free)", base="https://100milionseek.top/v1", models=["deepseek-v4.1-flash-free"],
   paid=False, rpm=0, key=("env", "HMS_API_KEY"), note="free gateway"),
 P(id="kilo", label="Kilo gateway (:free only)", base="https://api.kilo.ai/api/gateway",
   models=["dots-studio/dots-3-note-preview:free", "particle-ai/particle-1:free", "kilo-auto/free"], paid=False, rpm=0,
   key=("env", "KILO_API_KEY"), logs_prompts=True, note="free tier LOGS PROMPTS - do not send real lab data"),
 P(id="packet", label="Packet (free launch month)", base="https://api.packet.ai/v1",
   models=["minimaxai-minimax-m3-1-flash", "nvidia-deepseek-v4-1-flash-nvfp4"], paid=False, rpm=0, key=("store", "packet"),
   note="free during launch month (from 2026-11-21); may turn paid"),
 P(id="numes", label="Numes (free)", base="https://api.numes.ai/api/v1",
   models=["moonshotai/kimi-k3.1-pro", "dealignai/glm-5.3-uncensored-fp8"], paid=False, rpm=0, key=("env", "NUMES_API_KEY"),
   note="listed $0; keys were flaky (401/503) in lab runs"),
 P(id="nvidia-lab", label="NVIDIA NIM (lab key, free)", base="https://integrate.api.nvidia.com/v1",
   models=["nvidia/nemotron-3-ultra-550b-a55b", "nvidia/nemotron-3-super-120b-a12b", "nvidia/nemotron-3.5-super-vl-120b-a12b",
           "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning", "stepfun-ai/step-5-preview"],
   paid=False, rpm=40, key=("llm", "nvidia-nemotron-3-ultra"), slow=True, note="NIM free tier ~40 rpm"),
 P(id="experiential", label="Experiential Labs (free quota)", base="https://api.experientiallabs.ai/v1", models=["gpt-6-luna"],
   paid=False, rpm=10, key=("env", "EXPERIENTIAL_API_KEY"), note="free tier 10 req/min; limiter required"),
 # ---- PAID / credit-based / unverified => paid:true (explicit selection only) ----
 P(id="bailian", label="Alibaba Bailian (paid plan)", base_env="BAILIAN_BASE_URL",
   base="https://token-plan.ap-southeast-1.maas.aliyuncs.com/compatible-mode/v1",
   models=["qwen3.8-max", "qwen3.8-flash", "qwen4-max-preview"], paid=True, rpm=0, key=("env", "BAILIAN_API_KEY"), slow=True,
   note="paid token plan"),
 P(id="mango", label="Mango Inference (paid credit)", base="https://api.mangoboost.io/v1",
   models=["deepseek-ai/DeepSeek-V4.1-Flash-1017", "zai-org/GLM-5.3-Flash"], paid=True, rpm=40, key=("env", "MANGO_API_KEY"),
   note="$11 credit expiring 2026-12-11; tier 1: 40 rpm, 4 concurrent"),
 P(id="river", label="River (paid)", base="https://api.river.ai/v1", models=["deepseek-ai/DeepSeek-V4.1-Flash-1017"],
   paid=True, rpm=0, key=("env", "RIVER_API_KEY"), note="paid"),
 P(id="grove", label="Grove (paid subscription)", base="https://api.pgsgrove.com/v1",
   models=["deepseek-v4.1-flash", "deepseek-v4.1-flash-1017", "deepseek-v4-flash-0731", "mimo-v2.6-flash", "glm-5.3-flash"],
   paid=True, rpm=0, key=("env", "GROVE_API_KEY"), note="subscription ends 2026-11-22"),
 P(id="telnyx", label="Telnyx AI (paid)", base="https://api.telnyx.com/v2/ai", models=["MiniMaxAI/MiniMax-M3-MXFP8"],
   paid=True, rpm=0, key=("env", "TELNYX_API_KEY"), note="paid, <$1 per 200-alert run"),
 P(id="dahl", label="Dahl (paid)", base="https://inference.dahl.global/v1",
   models=["MiniMaxAI/MiniMax-M2.7", "zai-org/GLM-5.3-Flash"], paid=True, rpm=0, key=("env", "DAHL_API_KEY"), note="paid"),
 P(id="yeta", label="Yeta (paid)", base="https://platform.yeta.ai/v1", models=["deepseek-v4.1-flash-uncensored"],
   paid=True, rpm=0, key=("env", "YETA_API_KEY"), note="paid"),
 P(id="runcrate", label="RunCrate (paid)", base="https://api.runcrate.ai/v1", models=["zai-org/GLM-5.3"],
   paid=True, rpm=0, key=("env", "RUNCRATE_API_KEY"), note="paid ($2.63 per run)"),
 P(id="kios", label="Kios reseller (credit, unverified)", base="https://kiosapi.com/v1",
   models=["beam-free", "glyph-cluster", "laguna-xs-2.1", "dots-3-note-preview", "particle-1"], paid=True, rpm=0,
   key=("env", "KIOS_API_KEY"), note="reseller; plan unverified => treated as paid"),
 P(id="iteracompute", label="Iteracompute (unverified)", base="https://api.iteracompute.com/v1", models=["Auto"],
   paid=True, rpm=0, key=("env", "ITERACOMPUTE_API_KEY"), note="router; plan unverified => treated as paid"),
 P(id="intern", label="Intern discovery API (unverified)", base="https://discovery-api.intern-ai.org.cn/v1",
   models=["Agents-A1", "Sage-A1.5", "Atria-Dawn", "Atria-Dawn-Preview", "deepseek-v4-flash-0731", "deepseek-v4-flash-vision",
           "deepseek-v4-pro-0813", "glm-5.3", "intern-s2", "kimi-k2.6", "minimax-m3", "qwen3.8-27b"],
   paid=True, rpm=0, key=("env", "INTERN_AI_API_KEY"), slow=True, note="plan unverified => treated as paid"),
 P(id="openrouter-lab", label="OpenRouter (lab key, paid account)", base="https://openrouter.ai/api/v1", models=["openrouter/free"],
   paid=True, rpm=0, key=("env", "OPENROUTER_API_KEY"), note="lab account carries paid credit"),
 P(id="groq", label="Groq (plan unverified)", base="https://api.groq.com/openai/v1", models=["llama-3.3-70b-versatile"],
   paid=True, rpm=0, key=("env", "GROQ_API_KEY"), note="plan unverified => treated as paid"),
]
# keys stored in the vault with no provider entry (alt/backup keys or unknown endpoints)
VAULT_ONLY = [
 ("ifm-lab-backup", "ifm-lab", ("env", "IFM_API_KEY_BACKUP"), False, "IFM backup key (lab ifm-backup)"),
 ("ifm-lab-bench", "ifm-lab", ("env", "IFM_BENCH_API_KEY"), False, "IFM bench key (not for live triage)"),
 ("tokenharbor-backup", "tokenharbor", ("env", "TOKENHARBOR_API_KEY_BACKUP"), False, "second TokenHarbor key"),
 ("inception-lab", "inception", ("env", "INCEPTION_API_KEY"), False, "lab Mercury key (NOVA has its own 'inception')"),
 ("requesty-lab", "requesty", ("env", "REQUESTY_API_KEY"), False, "lab Requesty key"),
 ("agnes-lab", "agnes", ("env", "AGNES_API_KEY"), True, "lab Agnes key (plan unverified)"),
 ("openrouter-lab-bench", "openrouter-lab", ("env", "OPENROUTER_BENCH_API_KEY"), True, "paid bench key"),
 ("openrouter-store", "openrouter-lab", ("store", "openrouter"), True, "~/.agentic_keys openrouter"),
 ("orcarouter", "", ("store", "orcarouter"), True, "endpoint unknown: key only, no provider"),
 ("maritaca", "", ("env", "MARITACA_API_KEY"), True, "models/endpoint unverified: key only"),
 ("intern-chat", "intern", ("env", "INTERN_CHAT_API_KEY"), True, "Intern chat-platform key (intern-latest); endpoint differs: key only"),
]


def parse_env(path):
    out = {}
    for ln in Path(path).read_text().splitlines():
        m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", ln)
        if m:
            out[m.group(1)] = m.group(2).strip().strip('"').strip("'")
    return out


def load_sources():
    env = parse_env(LAB / "lab.env")
    store = json.loads(STORE.read_text()) if STORE.exists() else {}
    llm = {}
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(LAB / "agentic-agent"))
    try:
        import llm_providers as L          # read-only import of the catalogue
        llm = L.providers()
    except Exception as e:                  # noqa: BLE001
        print(f"note: lab catalogue import failed ({type(e).__name__}); using lab.env only", file=sys.stderr)
    return env, store, llm


def resolve(src, env, store, llm):
    kind, name = src
    if kind == "env":
        v = env.get(name, "") or os.environ.get(name, "")
        if not v:  # a lab provider may carry an inline default_key
            for p in llm.values():
                if p.get("key_env") == name and p.get("default_key"):
                    return p["default_key"]
        return v
    if kind == "store":
        v = store.get(name, "")
        return v if isinstance(v, str) else ""
    if kind == "llm":
        p = llm.get(name, {})
        return p.get("default_key") or env.get(p.get("key_env", ""), "")
    return ""


def build(env, store, llm):
    keys, provs, missing = [], {}, []
    for s in SPECS:
        v = resolve(s["key"], env, store, llm)
        if s["key"][1] in EXCLUDE:
            continue
        base = (env.get(s["base_env"]) if s.get("base_env") else None) or s["base"]
        if not v:
            missing.append(s["id"]); continue
        keys.append({"id": s["id"], "value": v, "provider": s["id"], "paid": s["paid"],
                     "source": f"lab {s['key'][0]}:{s['key'][1]}", "note": s["note"]})
        provs[s["id"]] = {"label": s["label"], "base_url": base.rstrip("/"), "models": s["models"],
                          "default_model": s["models"][0], "paid": s["paid"], "rpm": s["rpm"], "key_id": s["id"],
                          "note": s["note"], "logs_prompts": bool(s.get("logs_prompts")), "slow": bool(s.get("slow")),
                          "enabled": True, "source": "lab-import"}
    for kid, prov, src, paid, note in VAULT_ONLY:
        v = resolve(src, env, store, llm)
        if v:
            keys.append({"id": kid, "value": v, "provider": prov, "paid": paid, "source": f"lab {src[0]}:{src[1]}", "note": note})
        else:
            missing.append(kid)
    # same upstream key shared by several vault ids is fine (kept separate); report dupes by id only
    return keys, provs, missing


REMOTE_APPLY = r"""
import sys, json, os
sys.path.insert(0, os.path.expanduser('~/NOVA_Project'))
import vault
doc = json.load(sys.stdin)
res = {"created": 0, "rotated": 0}
for k in doc["keys"]:
    res[vault.VAULT.put(k["id"], k["value"], k.get("provider", ""), k.get("source", ""), bool(k.get("paid")), "inference", k.get("note", ""))] += 1
pf = vault.vault_dir() / "providers.json"
cur = json.loads(pf.read_text()) if pf.exists() else {}
cur.setdefault("providers", {}).update(doc["providers"])
tmp = pf.with_suffix(".tmp")
fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as f: json.dump(cur, f, indent=1)
os.replace(tmp, pf)
res["providers"] = len(doc["providers"])
print(json.dumps(res))
"""

REMOTE_DISABLE = r"""
import sys, json, os
sys.path.insert(0, os.path.expanduser('~/NOVA_Project'))
import vault
bad = json.load(sys.stdin)     # {pid: reason}
pf = vault.vault_dir() / "providers.json"
cur = json.loads(pf.read_text())
for pid, why in bad.items():
    if pid in cur["providers"]:
        cur["providers"][pid]["enabled"] = False
        cur["providers"][pid]["disabled_reason"] = why
tmp = pf.with_suffix(".tmp")
fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as f: json.dump(cur, f, indent=1)
os.replace(tmp, pf)
print(len(bad), "disabled")
"""

PING_SH = r"""cd ~/NOVA_Project
TOK=$(sed -n 's/^NOVA_AUTH_PASSPHRASE=//p' .env | tr ',' '\n' | sed -n 's/^owner://p' | head -1)
for pid in "$@"; do
  printf 'header = "x-nova-token: %s"\n' "$TOK" | curl -s -m 70 -K - -X POST "http://127.0.0.1:8000/api/admin/providers/$pid/ping" -H 'content-type: application/json' -d '{}' | tr -d '\n'
  echo
done
"""


def ssh_py(code, payload):
    r = subprocess.run(SSH + ["~/NOVA_Project/.venv/bin/python", "-c", shlex.quote(code)], input=json.dumps(payload).encode(),
                       capture_output=True, timeout=120)
    return r.returncode, r.stdout.decode(errors="replace").strip(), r.stderr.decode(errors="replace").strip()[-300:]


def main():
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--dry-run", action="store_true"); g.add_argument("--apply", action="store_true"); g.add_argument("--check", action="store_true")
    a = ap.parse_args()
    env, store, llm = load_sources()
    keys, provs, missing = build(env, store, llm)
    print(f"providers={len(provs)} (free={sum(1 for p in provs.values() if not p['paid'])}, paid={sum(1 for p in provs.values() if p['paid'])}) "
          f"vault_keys={len(keys)} missing_key={missing}")
    if a.dry_run:
        for p in provs: print(f"  {p:14} paid={int(provs[p]['paid'])} rpm={provs[p]['rpm']:<3} models={len(provs[p]['models'])}")
        return
    if a.apply:
        rc, out, err = ssh_py(REMOTE_APPLY, {"keys": keys, "providers": provs})
        print("remote:", out or err, "rc", rc)
        return
    # --check: reload registry then one ping per provider (paid => zero-cost /models check)
    ids = list(provs)
    r = subprocess.run(SSH + ["bash", "-s", "--"] + ids, input=PING_SH.encode(), capture_output=True, timeout=1500)
    bad = {}
    for pid, line in zip(ids, r.stdout.decode(errors="replace").strip().splitlines()):
        try: j = json.loads(line)
        except Exception: j = {"status": "error", "note": "unparseable"}
        ok = j.get("status") == "ok"
        print(f"  {pid:14} {'OK ' if ok else 'FAIL'} mode={j.get('mode','chat')} ms={j.get('ms')} http={j.get('http')} {'' if ok else (j.get('note') or '')[:90]}")
        if not ok:
            bad[pid] = f"{j.get('mode','chat')} ping failed: http={j.get('http')} {(j.get('note') or '')[:120]}".strip()
    if bad and os.environ.get("DISABLE_FAILED") == "1":
        print(ssh_py(REMOTE_DISABLE, bad)[1])
    print("failed:", sorted(bad))


if __name__ == "__main__":
    main()
