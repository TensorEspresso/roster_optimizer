import sys, os, math
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import s2_toy_compute as T
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import FancyBboxPatch, FancyArrowPatch, Circle, Ellipse, Rectangle, Wedge

fig = plt.figure(figsize=(16, 12.2), dpi=150)
fig.patch.set_facecolor("#0f1420")
ax = fig.add_axes([0, 0, 1, 1]); ax.set_xlim(0, 16); ax.set_ylim(0, 12.2); ax.axis("off")

C_TXT = "#e8ecf4"; C_SUB = "#9aa4b5"; C_EDGE = "#3a465c"; C_PANEL = "#141a28"
C_ACC = "#4fc3f7"; C_WARN = "#e8a33d"; C_BAD = "#e05c5c"; C_OK = "#57c785"
ENT_COL = {"A": C_OK, "B": C_WARN, "C": C_BAD}
COUNTY_POS = {"wayne": (0.16, 0.45), "washtenaw": (0.50, 0.50), "oakland": (0.84, 0.34)}
C_POS = (0.96, 0.06)
S = 0.048          # inches per mile, for true-scale member and provider dots

ax.text(8, 11.85, "Scoring engine · step by step, drawn — the toy network A · B · C", ha="center",
        fontsize=16, fontweight="bold", color=C_TXT)
ax.text(8, 11.52, "Three entities: A has 2 providers in wayne · B has 1 provider in washtenaw · C has 1 provider far from every county. 15 members, bucketed by county.",
        ha="center", fontsize=8.8, color=C_SUB)
ax.text(8, 0.14, "Touchpoints: toy2 → canonical spec · toy3 → reach prune · toy4 → squared-chord pair test · toy5 → county-local masks · toy6 → names + ramp · incremental add/remove = S3/S4, not drawn",
        ha="center", fontsize=7.4, color=C_SUB)

ROWS = [(7.05, 11.3), (3.35, 6.75), (0.35, 3.05)]
COLS = [(0.4, 7.7), (8.3, 15.6)]

def panel(col, row, title):
    x0, x1 = COLS[col]; y0, y1 = ROWS[row]
    ax.add_patch(FancyBboxPatch((x0, y0), x1 - x0, y1 - y0,
                 boxstyle="round,pad=0.05,rounding_size=0.10",
                 linewidth=1.4, facecolor=C_PANEL, edgecolor=C_EDGE))
    ax.text(x0 + 0.25, y1 - 0.32, title, ha="left", fontsize=9.6, fontweight="bold", color=C_TXT)
    return x0, y0, x1, y1

def map_area(x0, y0, x1, y1, top_pad):
    mx0, mx1 = x0 + 0.25, x1 - 0.25
    my0, my1 = y0 + top_pad, y1 - 0.55
    return mx0, my0, mx1 - mx0, my1 - my0

def pos(mx0, my0, mw, mh, uv):
    return mx0 + uv[0] * mw, my0 + uv[1] * mh

def county_blob(mx0, my0, mw, mh, c, face="#1d2a3d", edge="#2c3c55"):
    cx, cy = pos(mx0, my0, mw, mh, COUNTY_POS[c])
    ax.add_patch(Ellipse((cx, cy), 1.15, 0.85, facecolor=face, edgecolor=edge, linewidth=1.2))
    ax.plot([cx], [cy], marker="*", ms=8, color=C_SUB)
    ax.text(cx, cy + 0.52, c, ha="center", fontsize=8.0, color=C_TXT)

def members_dots(mx0, my0, mw, mh, c):
    cx, cy = pos(mx0, my0, mw, mh, COUNTY_POS[c])
    for (la, lo) in T.members[c]:
        dx = (lo - T.CENT[c][1]) * 69.0 * math.cos(math.radians(T.CENT[c][0])) * S
        dy = (la - T.CENT[c][0]) * 69.0 * S
        ax.plot([cx + dx], [cy + dy], "o", ms=4.2, color=C_ACC, alpha=0.9,
                markeredgecolor=C_PANEL, markeredgewidth=0.6)

def providers_dots(mx0, my0, mw, mh, crossed=None):
    for name, ps in T.PROV.items():
        col = ENT_COL[name]
        if name == "C":
            xs = [pos(mx0, my0, mw, mh, C_POS)]
        else:
            cc = "wayne" if name == "A" else "washtenaw"
            cx, cy = pos(mx0, my0, mw, mh, COUNTY_POS[cc])
            xs = []
            for pp in ps:
                dx = (pp[1] - T.CENT[cc][1]) * 69.0 * math.cos(math.radians(T.CENT[cc][0])) * S
                dy = (pp[0] - T.CENT[cc][0]) * 69.0 * S
                xs.append((cx + dx, cy + dy))
        for (x, y) in xs:
            ax.plot([x], [y], "o", ms=8.5, color=col, zorder=5,
                    markeredgecolor=C_PANEL, markeredgewidth=1.2)
            if crossed and name in crossed:
                ax.plot([x - 0.09, x + 0.09], [y - 0.09, y + 0.09], "-", color=C_BAD, lw=2, zorder=6)
                ax.plot([x - 0.09, x + 0.09], [y + 0.09, y - 0.09], "-", color=C_BAD, lw=2, zorder=6)

def chip(x, y, text, col, w=None):
    w = w or (0.10 + 0.062 * len(text))
    ax.add_patch(FancyBboxPatch((x, y), w, 0.30, boxstyle="round,pad=0.02,rounding_size=0.08",
                 linewidth=1.3, facecolor="#101623", edgecolor=col))
    ax.text(x + w / 2, y + 0.15, text, ha="center", va="center", fontsize=7.6, color=col)
    return w

# ============ P1: the world ============
x0, y0, x1, y1 = panel(0, 0, "Toy 1 · the world as saved — who A, B, C are")
ax.text(x0 + 0.3, y1 - 0.56, "Purpose: show who is in this network and where everyone lives.", fontsize=7.8, color=C_TXT)
mx0, my0, mw, mh = map_area(x0, y0, x1, y1, 0.95)
for c in T.CENT: county_blob(mx0, my0, mw, mh, c); members_dots(mx0, my0, mw, mh, c)
providers_dots(mx0, my0, mw, mh)
ax.text(pos(mx0, my0, mw, mh, (COUNTY_POS["wayne"][0] - 0.13, COUNTY_POS["wayne"][1] + 0.16))[0],
        pos(mx0, my0, mw, mh, (0, 0))[1] + COUNTY_POS["wayne"][1] * mh + 0.62,
        "A", fontsize=9, fontweight="bold", color=C_OK)
ax.text(pos(mx0, my0, mw, mh, (0, 0))[0] + COUNTY_POS["washtenaw"][0] * mw + 0.62,
        pos(mx0, my0, mw, mh, (0, 0))[1] + COUNTY_POS["washtenaw"][1] * mh + 0.10,
        "B", fontsize=9, fontweight="bold", color=C_WARN)
ax.text(pos(mx0, my0, mw, mh, (0, 0))[0] + C_POS[0] * mw - 0.10,
        pos(mx0, my0, mw, mh, (0, 0))[1] + C_POS[1] * mh + 0.16,
        "C", fontsize=9, fontweight="bold", color=C_BAD)
cy = y0 + 0.50
chip(x0 + 0.25, cy, "A · 2 providers · in wayne", C_OK)
chip(x0 + 0.25 + 2.35, cy, "B · 1 provider · in washtenaw", C_WARN)
chip(x0 + 0.25 + 4.70, cy, "C · 1 provider · far out", C_BAD)
ax.text(x0 + 0.25, y0 + 0.16, "Blue dots = 15 members, bucketed by county (wayne 6 · washtenaw 4 · oakland 5). ★ = county centroid.",
        fontsize=7.4, color=C_SUB, style="italic")

# ============ P2: spec card ============
x0, y0, x1, y1 = panel(1, 0, "Toy 2 · row → canonical spec → hash")
ax.text(x0 + 0.3, y1 - 0.56, "Purpose: read the saved settings into one agreed description of the network.", fontsize=7.8, color=C_TXT)
def card(cy, title, lines, col):
    ax.add_patch(FancyBboxPatch((x0 + 0.3, cy - 1.15), x1 - x0 - 0.6, 1.15,
                 boxstyle="round,pad=0.03,rounding_size=0.08", linewidth=1.3,
                 facecolor="#101623", edgecolor=col))
    ax.text(x0 + 0.5, cy - 0.22, title, fontsize=8.6, fontweight="bold", color=col)
    for i, ln in enumerate(lines):
        ax.text(x0 + 0.5, cy - 0.52 - i * 0.26, ln, fontsize=7.6, color=C_TXT, family="monospace")
card(y1 - 0.75, "networks row (as stored)", [
    'states ["mi"]  counties ["wayne","washtenaw","oakland"]',
    'specialties ["cardiology"]  radius_mode global  radius_mi 15.0'], C_WARN)
ax.add_patch(FancyArrowPatch(((x0 + x1) / 2, y1 - 1.95), ((x0 + x1) / 2, y1 - 2.20),
             arrowstyle="-|>", mutation_scale=13, linewidth=1.5, color=C_EDGE))
card(y1 - 2.25, f"NetworkSpec → hash {T.h}", [
    'states {mi}  counties {oakland, wayne, washtenaw}',
    'specialties {cardiology}  radius_mi 15.0  radii {}'], C_OK)
ax.text(x0 + 0.3, y0 + 0.20, "scope.network_scope_spec → scope_hash (scope.py). D2 made one spelling authoritative.",
        fontsize=7.4, color=C_SUB, style="italic")

# ============ P3: reach map ============
x0, y0, x1, y1 = panel(0, 1, "Toy 3 · reach prune — rings r and r + ρ around each centroid")
ax.text(x0 + 0.3, y1 - 0.56, "Purpose: skip providers that are too far to help anyone in a county.", fontsize=7.8, color=C_TXT)
mx0, my0, mw, mh = map_area(x0, y0, x1, y1, 0.95)
for c in T.CENT:
    cx, cy = pos(mx0, my0, mw, mh, COUNTY_POS[c])
    ax.plot([cx], [cy], marker="*", ms=8, color=C_SUB)
    ax.text(cx, cy + 0.52, c, ha="center", fontsize=8.0, color=C_TXT)
    members_dots(mx0, my0, mw, mh, c)
    ax.add_patch(Circle((cx, cy), T.rho[c] * S, fill=False, edgecolor=C_ACC, linewidth=1.5))
    ax.add_patch(Circle((cx, cy), T.R_MI * S, fill=False, edgecolor=C_OK, linewidth=1.4))
    ax.add_patch(Circle((cx, cy), (T.R_MI + T.rho[c]) * S, fill=False, edgecolor=C_WARN, linewidth=1.2, linestyle="--"))
providers_dots(mx0, my0, mw, mh, crossed={"C"})
cx, cy = pos(mx0, my0, mw, mh, COUNTY_POS["wayne"])
ax.annotate("ρ = 5.2 mi", xy=(cx - T.rho["wayne"] * S * 0.71, cy - T.rho["wayne"] * S * 0.71),
            xytext=(cx - 1.05, cy - 0.70), fontsize=7.4, color=C_ACC,
            arrowprops=dict(arrowstyle="->", color=C_ACC, lw=1.0))
ax.text(cx + 0.80, cy - 0.78, "r = 15 mi", fontsize=7.4, color=C_OK)
ax.text(cx + 0.45, cy - 0.95, "r + ρ ≈ 20.2 mi", fontsize=7.4, color=C_WARN)
cy = y0 + 0.46
chip(x0 + 0.25, cy, "A → {wayne}", C_OK)
chip(x0 + 2.10, cy, "B → {washtenaw}", C_WARN)
chip(x0 + 4.30, cy, "C → { }  62 mi > 15 + ρ", C_BAD, w=2.6)
ax.text(x0 + 0.25, y0 + 0.28, "ρ = radius to the farthest member of the county bucket (metric ball), set once per county at build.",
        fontsize=7.4, color=C_SUB, style="italic")
ax.text(x0 + 0.25, y0 + 0.06, "A provider outside r + ρ of a centroid can cover no member there — the triangle inequality makes the discard exact.",
        fontsize=7.4, color=C_SUB, style="italic")

# ============ P4: masks ============
x0, y0, x1, y1 = panel(0, 2, "Toy 5 · coverage masks — county-local bits")
ax.text(x0 + 0.3, y1 - 0.56, "Purpose: remember which people each provider can help, as yes/no boxes.", fontsize=7.8, color=C_TXT)
bw, bh = 0.42, 0.30
ry = y1 - 0.95
for c, n in [("wayne", 6), ("washtenaw", 4), ("oakland", 5)]:
    ax.text(x0 + 0.3, ry + 0.02, c, fontsize=8.0, color=C_TXT)
    for i in range(n):
        set_bit = (T.masks[c] >> i) & 1
        ax.add_patch(Rectangle((x0 + 1.75 + i * (bw + 0.06), ry), bw, bh,
                     facecolor=C_OK if set_bit else "#232c3d",
                     edgecolor=C_OK if set_bit else C_EDGE, linewidth=1.1))
        ax.text(x0 + 1.75 + i * (bw + 0.06) + bw / 2, ry - 0.16, f"m{i}", ha="center",
                fontsize=6.6, color=C_SUB)
    ax.text(x0 + 1.75 + n * (bw + 0.06) + 0.12, ry + 0.02,
            f"{n} bits · {bin(T.masks[c]).count('1')}/{n} covered", fontsize=7.6, color=C_SUB)
    ry -= 0.60
ax.text(x0 + 0.3, y0 + 0.22, "Green = covered member bit. Each cell's mask is one bit per member of its own county bucket — no dead bits.",
        fontsize=7.4, color=C_SUB, style="italic")
ax.text(x0 + 0.3, y0 + 0.06, "Member ids restart per county bucket: wayne m0–m5 · washtenaw m0–m3 · oakland m0–m4.",
        fontsize=7.4, color=C_SUB, style="italic")

# ============ P5: pair geometry ============
x0, y0, x1, y1 = panel(1, 1, "Toy 4 · the pair test, drawn — p · m against the constant")
ax.text(x0 + 0.3, y1 - 0.56, "Purpose: check one provider-person pair and decide if that person is helped.", fontsize=7.8, color=C_TXT)
ccx, ccy = x0 + 1.7, (y0 + y1) / 2 - 0.35
cr = 0.90
ax.add_patch(Circle((ccx, ccy), cr, fill=False, edgecolor=C_EDGE, linewidth=1.3))
ang_p, ang_m = 68, 44   # exaggerated apart so the angle is visible
pv = (ccx + cr * math.cos(math.radians(ang_p)), ccy + cr * math.sin(math.radians(ang_p)))
mv = (ccx + cr * math.cos(math.radians(ang_m)), ccy + cr * math.sin(math.radians(ang_m)))
ax.add_patch(FancyArrowPatch((ccx, ccy), pv, arrowstyle="-|>", mutation_scale=13,
             linewidth=2.0, color=C_OK))
ax.add_patch(FancyArrowPatch((ccx, ccy), mv, arrowstyle="-|>", mutation_scale=13,
             linewidth=2.0, color=C_ACC))
ax.plot([pv[0], mv[0]], [pv[1], mv[1]], color=C_WARN, lw=1.4, linestyle="--")
ax.text(pv[0] - 0.80, pv[1] + 0.06, "p — provider A1", fontsize=7.8, color=C_OK)
ax.text(mv[0] - 1.15, mv[1] - 0.25, f"m — wayne m{T.cov[T.j]}", fontsize=7.8, color=C_ACC)
cmx, cmy = (pv[0] + mv[0]) / 2, (pv[1] + mv[1]) / 2
ax.text(cmx + 0.10, cmy + 0.10, "chord", fontsize=7.2, color=C_WARN)
ax.text(ccx - 0.15, ccy - 0.45, "θ (exaggerated ×5)", fontsize=7.4, color=C_WARN)
nx = x0 + 3.3
a1 = T.PROV["A"][0]
mn = T.members["wayne"][T.cov[T.j]]
j = T.cov[T.j]
pa, la = math.radians(a1[0]), math.radians(a1[1])
ma, mla = math.radians(mn[0]), math.radians(mn[1])
pv, mv = T.unit(*a1), T.unit(*mn)
prods = [pv[i] * mv[i] for i in range(3)]
dot = sum(prods)
theta = math.acos(dot)
d_arc = T.R * theta
rows = [
    (f"Take provider A1: lat {a1[0]}, lon {a1[1]}, in degrees.", C_WARN),
    (f"To radians: φ = {a1[0]} × π/180 = {pa:.6f}; λ = {la:.6f}.", C_WARN),
    ("Unit vector: p = (cosφ cosλ, cosφ sinλ, sinφ).", C_WARN),
    (f"p = ({pv[0]:.6f}, {pv[1]:.6f}, {pv[2]:.6f}), stored at build.", C_TXT),
    (f"Member wayne m{j} at ({mn[0]:.2f}, {mn[1]:.2f}): radians {ma:.6f}, {mla:.6f}.", C_WARN),
    (f"m = ({mv[0]:.6f}, {mv[1]:.6f}, {mv[2]:.6f}), stored at build.", C_TXT),
    (f"Dot product: {prods[0]:.6f} + {prods[1]:.6f} + {prods[2]:.6f} = {dot:.9f}.", C_TXT),
    (f"For unit vectors p·m = cos θ, so θ = arccos({dot:.9f}).", C_TXT),
    (f"θ = {theta:.7f} rad = {math.degrees(theta):.4f}°.", C_TXT),
    (f"Arc d = R·θ = 3958.8 × {theta:.7f} = {d_arc:.3f} mi; haversine said {T.d_pair:.3f}.", C_TXT),
    (f"Cover needs d ≤ r = 15 mi: {d_arc:.3f} ≤ 15 → covered.", C_OK),
    (f"Trig-free form: slack = 1 − p·m = {1 - dot:.4e}.", C_OK),
    (f"Per-cell constant = 1 − cos(r/R) = {T.slack_const:.4e}.", C_OK),
    (f"{1 - dot:.4e} ≤ {T.slack_const:.4e} → covered; both tests agree.", C_OK),
]
yy = y1 - 0.75
for txt, col in rows:
    ax.text(nx, yy, txt, fontsize=7.9, color=col)
    yy -= 0.16
ax.text(x0 + 0.3, y0 + 0.30, "Unit vector: a point's direction as an arrow of length 1 from the Earth's center; length 1 makes p·m exactly cos θ.",
        fontsize=7.4, color=C_SUB, style="italic")
ax.text(x0 + 0.3, y0 + 0.16, "Why it helps: built once per point; each pair test is 3 multiplies + 2 adds + 1 compare on cached vectors — no trig per pair.",
        fontsize=7.4, color=C_SUB, style="italic")
ax.text(x0 + 0.3, y0 + 0.02, "Small angles: slack ≈ θ²/2 ≈ (d/R)²/2 and const ≈ (r/R)²/2 — the test is d² ≤ r² on the sphere: exact, no trig.",
        fontsize=7.4, color=C_SUB, style="italic")

# ============ P6: score bars ============
x0, y0, x1, y1 = panel(1, 2, "Toy 6 · scores out the door — unchanged by S2")
ax.text(x0 + 0.3, y1 - 0.56, "Purpose: turn the yes/no boxes into the numbers the app shows.", fontsize=7.8, color=C_TXT)
groups = [("wayne", T.adeq["wayne"] * 100, T.acc_cell["wayne"]),
          ("washtenaw", T.adeq["washtenaw"] * 100, T.acc_cell["washtenaw"]),
          ("oakland", T.adeq["oakland"] * 100, T.acc_cell["oakland"]),
          ("network", T.net_adeq * 100, T.net_acc)]
bx0 = x0 + 1.55; bar_w = 4.6
chip(x0 + 0.3, y1 - 0.95, "adequacy %", C_OK, w=1.3)
chip(x0 + 1.75, y1 - 0.95, "access / 100", C_ACC, w=1.5)
yy = y1 - 1.35
for name, a, acc in groups:
    ax.text(x0 + 0.3, yy + 0.15, name, fontsize=8.0, color=C_TXT)
    ax.add_patch(Rectangle((bx0, yy + 0.18), bar_w * a / 100, 0.13, facecolor=C_OK, edgecolor="none"))
    ax.add_patch(Rectangle((bx0, yy), bar_w * acc / 100, 0.13, facecolor=C_ACC, edgecolor="none"))
    ax.text(bx0 + bar_w * a / 100 + 0.10, yy + 0.22, f"{a:.1f}", fontsize=7.4, color=C_OK)
    ax.text(bx0 + bar_w * acc / 100 + 0.10, yy + 0.02, f"{acc:.1f}", fontsize=7.4, color=C_ACC)
    yy -= 0.36
ax.text(x0 + 0.3, y0 + 0.12, "adequacy(cell) = 100 × covered / total — covered = nearest specialty provider within r",
        fontsize=7.2, color=C_OK, style="italic")
ax.text(x0 + 0.3, y0 + 0.01, "access(cell) = 100 × mean over members of max(0, 1 − d/r) · network = mean over cells",
        fontsize=7.2, color=C_ACC, style="italic")

plt.savefig(os.path.join(HERE, "scoring_engine_walkthrough.png"), facecolor=fig.get_facecolor(), bbox_inches="tight")
print("saved")
# ---- per-panel PNGs for the docs page (cropped from the exact-geometry buffer) ----
import io
from PIL import Image as PILImage
buf = io.BytesIO()
fig.savefig(buf, format="png", dpi=fig.dpi)
im = PILImage.open(buf)
W, H = im.size
RECTS = {"toy1": (0, 0), "toy2": (1, 0), "toy3": (0, 1), "toy4": (1, 1), "toy5": (0, 2), "toy6": (1, 2)}
panels_dir = os.path.join(HERE, "panels")
os.makedirs(panels_dir, exist_ok=True)
for key, (col, row) in RECTS.items():
    x0, x1 = COLS[col]
    y0, y1 = ROWS[row]
    pad = 0.12
    px0 = int((x0 - pad) / 16.0 * W)
    px1 = int((x1 + pad) / 16.0 * W)
    py0 = int((1.0 - (y1 + pad) / 12.2) * H)
    py1 = int((1.0 - (y0 - pad) / 12.2) * H)
    im.crop((px0, py0, px1, py1)).save(os.path.join(panels_dir, key + ".png"))
print("panels saved:", sorted(os.listdir(panels_dir)))
