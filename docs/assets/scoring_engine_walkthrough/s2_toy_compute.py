import json
import math
import sys

sys.path.insert(0, "/Users/andy/projects/roster_optimizer/src")
from roster_optimizer.scope import network_scope_spec, scope_hash

R = 3958.8
def hav_mi(a, b):
    la1, lo1 = a
    la2, lo2 = b
    p1, p2 = math.radians(la1), math.radians(la2)
    dphi = math.radians(la2 - la1)
    dl = math.radians(lo2 - lo1)
    s = math.sin(dphi/2)**2 + math.cos(p1)*math.cos(p2)*math.sin(dl/2)**2
    return 2*R*math.asin(math.sqrt(max(0.0, s)))
def unit(lat, lon):
    p, lam = math.radians(lat), math.radians(lon)
    return (math.cos(p)*math.cos(lam), math.cos(p)*math.sin(lam), math.sin(p))

CENT = {"wayne": (42.35, -83.10), "washtenaw": (42.28, -83.74), "oakland": (42.95, -83.30)}
MEM = {
    "wayne": [(-.04,.03),(.02,-.05),(-.06,-.02),(.05,.04),(-.01,.06),(.06,-.06)],
    "washtenaw": [(-.03,.04),(.02,-.03),(-.04,-.04),(.04,.02)],
    "oakland": [(-.04,.02),(.03,-.03),(-.02,.04),(.04,.04),(-.04,-.04)],
}
members = {c: [(CENT[c][0]+d[0], CENT[c][1]+d[1]) for d in offs] for c, offs in MEM.items()}
PROV = {"A": [(42.38, -83.14), (42.31, -83.06)], "B": [(42.30, -83.70)], "C": [(43.60, -84.20)]}
R_MI = 15.0

rho = {c: max(hav_mi(m, CENT[c]) for m in members[c]) for c in CENT}
prov_reach = {name: [{c: hav_mi(pp, CENT[c]) <= R_MI + rho[c] for c in CENT} for pp in ps] for name, ps in PROV.items()}

masks = {}
for c in CENT:
    bits = 0
    for ps in PROV.values():
        for pp in ps:
            for i, m in enumerate(members[c]):
                if hav_mi(m, pp) <= R_MI:
                    bits |= (1 << i)
    masks[c] = bits

adeq = {c: bin(masks[c]).count("1")/len(members[c]) for c in CENT}
acc_cell = {}
for c in CENT:
    vals = []
    for m in members[c]:
        d = min(hav_mi(m, pp) for ps in PROV.values() for pp in ps)
        vals.append(100*max(0.0, 1 - d/R_MI))
    acc_cell[c] = sum(vals)/len(vals)
net_adeq = sum(adeq.values())/3
net_acc = sum(acc_cell.values())/3

row = {"states": '["mi"]', "state": "mi", "counties": '["wayne","washtenaw","oakland"]',
       "specialties": '["cardiology"]', "radius_mode": "global", "radius_mi": 15.0, "radii": "{}"}
spec = network_scope_spec(row)
h = scope_hash(spec)

# one worked pair: provider A1 and its nearest covered wayne member
a1 = PROV["A"][0]
cov = [i for i in range(len(members["wayne"])) if (masks["wayne"] >> i) & 1]
dists = [hav_mi(members["wayne"][i], a1) for i in cov]
j = max(range(len(cov)), key=lambda k: dists[k])
m_near = members["wayne"][cov[j]]
d_pair = dists[j]
p_vec, m_vec = unit(*a1), unit(*m_near)
dot = sum(x*y for x, y in zip(p_vec, m_vec))
const = math.cos(R_MI/R)
slack, slack_const = 1 - dot, 1 - const

RESULT = json.dumps({
    "hash": h, "rho": {c: round(rho[c],1) for c in rho},
    "reach": {n: [[r[c] for c in ("wayne","washtenaw","oakland")] for r in rs] for n, rs in prov_reach.items()},
    "masks": {c: format(masks[c], "06b") for c in masks},
    "adeq": {c: round(adeq[c]*100,1) for c in adeq}, "acc_cell": {c: round(acc_cell[c],1) for c in acc_cell},
    "net_adeq": round(net_adeq*100,1), "net_acc": round(net_acc,1),
    "pair": {"d_mi": round(d_pair,2), "dot": round(dot,6), "const": round(const,6),
             "slack": round(slack, 9), "slack_const": round(slack_const, 9),
             "p": [round(v,6) for v in p_vec], "m": [round(v,6) for v in m_vec]},
}, indent=1)

if __name__ == "__main__":
    print(RESULT)
