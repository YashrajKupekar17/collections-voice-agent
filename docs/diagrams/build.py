"""Hand-drawn architecture diagrams (rough.js, the Excalidraw look), and Excalidraw files to edit them.

Outputs in docs/diagrams/: <name>.html (open in a browser), <name>.excalidraw (excalidraw.com: File > Open),
and <name>.png when Google Chrome is installed (headless screenshot).
Usage: python3 docs/diagrams/build.py
"""

import json
import random
import subprocess
from pathlib import Path

OUT = Path(__file__).parent
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
YELLOW, BLUE, GREEN, RED, NOTE, GREY = "#ffec99", "#a5d8ff", "#b2f2bb", "#ffc9c9", "#fff3bf", "#e9ecef"

# Each diagram: size, title, zones (x, y, w, h, label, label offset), boxes (id, x, y, w, h, fill, title, subtitle),
# badges (x, y, w, h, text, fill), notes (x, y, w, h, text with \n), labels (x, y, text, size, anchor, colour),
# arrows (points, label, label x/y, anchor, both ends, dashed).
DIAGRAMS = {
    "system": {
        "w": 1400, "h": 900, "title": "YK Finance voice agent: architecture",
        "zones": [(20, 80, 1360, 140, "OUTSIDE", 14), (20, 250, 1360, 200, "OUR PROCESSES · stateless", 235),
                  (20, 490, 1360, 230, "STATE · must survive", 14), (20, 750, 1360, 125, "OPERATE", 14)],
        "boxes": [
            ("loan", 40, 115, 210, 70, YELLOW, "Loan system", "system of record"),
            ("borrower", 290, 115, 170, 70, YELLOW, "Borrower", "on the phone"),
            ("tel", 500, 115, 220, 70, YELLOW, "Twilio", "calls · recordings"),
            ("ai", 760, 115, 280, 70, YELLOW, "STT · LLM · TTS", "Deepgram · OpenAI"),
            ("team", 1080, 115, 280, 70, YELLOW, "Human team", "care · assistance · disputes"),
            ("api", 40, 290, 210, 110, BLUE, "API", "loan events · payments"),
            ("wf", 290, 290, 300, 110, BLUE, "Journey workers", "Temporal · gate · dial slots"),
            ("voice", 630, 290, 420, 110, BLUE, "Voice bots ×N", "≤20 calls each · STT → LLM → TTS"),
            ("ob", 1090, 290, 270, 110, BLUE, "Outbox worker", "SMS · memory · audit · replay"),
            ("temporal", 340, 525, 250, 76, GREEN, "Temporal", "timers · progress"),
            ("spool", 900, 525, 180, 76, GREEN, "Spool", "if Postgres is down"),
            ("pg", 40, 625, 1320, 80, GREEN, "Postgres",
             "cases · attempts · promises · outbox  |  compliance · consent · decisions  |  audits · escalations · facts"),
            ("traces", 40, 785, 300, 70, GREY, "Traces", "Jaeger · no call content"),
            ("slo", 380, 785, 280, 70, GREY, "SLO report", "error budgets"),
            ("rel", 700, 785, 340, 70, GREY, "Releases", "gate · shadow replay · canary"),
            ("evals", 1080, 785, 280, 70, GREY, "Evals", "scenarios · guardrail · audit"),
        ],
        "badges": [(305, 368, 140, 28, "compliance", RED), (645, 368, 140, 28, "compliance", RED),
                   (795, 368, 120, 28, "review gate", RED), (925, 368, 110, 28, "watchdog", RED)],
        "notes": [(40, 528, 210, 85, "Rules live in code.\nThe LLM only\nproposes.")],
        "labels": [],
        "arrows": [
            ([(145, 187), (145, 288)], "EMI bounced · paid", (155, 240), "start", False, False),
            ([(462, 150), (498, 150)], "call", (480, 140), "middle", True, False),
            ([(560, 288), (560, 187)], "dial", (570, 240), "start", False, False),
            ([(680, 187), (680, 288)], "signed media stream", (690, 240), "start", True, False),
            ([(900, 288), (900, 187)], "audio ↔ text", (910, 240), "start", True, False),
            ([(1040, 288), (1040, 228), (1150, 228), (1150, 187)], "warm transfer", (1095, 220), "middle", False, False),
            ([(1225, 288), (1225, 187)], "queue · deadlines", (1235, 240), "start", False, False),
            ([(252, 345), (288, 345)], "start", (270, 335), "middle", False, False),
            ([(520, 402), (520, 523)], "tasks · results", (530, 470), "start", True, False),
            ([(310, 412), (310, 623)], "case state", (320, 470), "start", False, False),
            ([(700, 412), (700, 623)], "calls · promises · escalations", (710, 470), "start", False, False),
            ([(990, 412), (990, 523)], "Postgres down", (1000, 470), "start", False, True),
            ([(1082, 563), (1130, 563), (1130, 402)], "replay", (1140, 470), "start", False, True),
            ([(1300, 402), (1300, 623)], "jobs", (1310, 520), "start", True, False),
            ([(520, 707), (520, 783)], "SLIs", (530, 768), "start", False, False),
        ],
    },
    "call-turn": {
        "w": 1400, "h": 610, "title": "One turn of a call",
        "zones": [(20, 80, 1360, 170, "LISTEN", 14), (20, 290, 1360, 300, "ANSWER · every sentence checked", 14)],
        "boxes": [
            ("in", 40, 120, 150, 95, YELLOW, "Borrower", "speaks"),
            ("vad", 230, 120, 230, 95, BLUE, "VAD + Smart Turn", "+1 s while reading DOB"),
            ("stt", 500, 120, 190, 95, BLUE, "Deepgram STT", "~0.22 s"),
            ("ig", 730, 120, 240, 95, BLUE, "Input guard", "distress · stop · policy"),
            ("llm", 1010, 120, 170, 95, BLUE, "LLM", "gpt-4.1-mini"),
            ("tools", 1210, 120, 160, 95, GREEN, "Tools", "checked in code"),
            ("rg", 1000, 330, 180, 90, BLUE, "Reply guard", "code check"),
            ("tts", 680, 330, 240, 90, BLUE, "Deepgram TTS", "~0.44 s to first audio"),
            ("rc", 680, 480, 260, 85, BLUE, "Model check", "gpt-4.1 · ~0.8 s"),
            ("gate", 360, 385, 240, 105, BLUE, "Review gate", "plays only what passed"),
            ("out", 40, 395, 160, 90, YELLOW, "Borrower", "hears"),
        ],
        "badges": [(375, 470, 210, 28, "blocked → safe line", RED)],
        "notes": [(1020, 470, 340, 100, "Code speaks fixed lines:\ndisclosure · read-back\nfiller · support line · goodbye")],
        "labels": [],
        "arrows": [
            ([(192, 167), (228, 167)], "", (0, 0), "middle", False, False),
            ([(462, 167), (498, 167)], "", (0, 0), "middle", False, False),
            ([(692, 167), (728, 167)], "", (0, 0), "middle", False, False),
            ([(972, 167), (1008, 167)], "", (0, 0), "middle", False, False),
            ([(1182, 167), (1208, 167)], "", (0, 0), "middle", True, False),
            ([(1095, 217), (1095, 328)], "reply", (1105, 280), "start", False, False),
            ([(998, 375), (922, 375)], "sentence", (960, 365), "middle", False, False),
            ([(1030, 422), (1030, 448), (965, 448), (965, 522), (942, 522)], "same sentence", (975, 440), "end", False, False),
            ([(678, 375), (640, 375), (640, 415), (602, 415)], "audio", (655, 365), "middle", False, False),
            ([(678, 522), (640, 522), (640, 465), (602, 465)], "verdict", (655, 545), "middle", False, False),
            ([(358, 440), (202, 440)], "passed", (280, 430), "middle", False, False),
        ],
    },
    "failures": {
        "w": 1400, "h": 860, "title": "When something fails",
        "zones": [],
        "boxes": [],
        "badges": [],
        "notes": [],
        "labels": [(40, 100, "WHAT FAILS", 15, "start", "#6c757d"), (520, 100, "WHAT THE BORROWER HEARS", 15, "start", "#6c757d"),
                   (1040, 100, "WHAT IS RECORDED", 15, "start", "#6c757d")],
        "arrows": [],
        "rows": [
            ("Silence 10 s", "dead TTS · STT · stuck tool", "Apology, then hang up", "if even that can't play",
             "SYSTEM_FAILURE", "journey calls again"),
            ("LLM slow > 4 s", "", "'Sorry, just a moment.'", "then one more try", "Normal outcome", "or SYSTEM_FAILURE"),
            ("LLM down · no credits", "", "Technical-problem line", "with the callback number", "SYSTEM_FAILURE", ""),
            ("Reply check times out", "", "Sentence still goes out", "on the code check", "Counted", "for the audit"),
            ("Postgres down", "during the call", "'A colleague will contact you'", "promise not confirmed",
             "Escalation + spool", "written when it's back"),
            ("Temporal down · worker killed", "", "Calls in progress finish", "", "One call per case", "journeys resume"),
            ("Transfer unanswered 20 s", "", "Callback time + SMS", "", "Escalation open", "with its deadline"),
            ("Bot process full", "", "No call placed", "no dial slot", "Dialed later", ""),
        ],
    },
    "release": {
        "w": 1400, "h": 440, "title": "Releasing a change",
        "zones": [],
        "boxes": [
            ("cand", 40, 140, 200, 95, YELLOW, "Candidate", "prompt · model · rules"),
            ("gate", 290, 140, 220, 95, BLUE, "Tests + eval gate", "rule written first"),
            ("shadow", 560, 140, 220, 95, BLUE, "Shadow replay", "vs 83% noise floor"),
            ("c20", 830, 140, 170, 95, BLUE, "Canary 20%", "per borrower"),
            ("c50", 1040, 140, 130, 95, BLUE, "50%", "check again"),
            ("c100", 1210, 140, 150, 95, GREEN, "100%", "promote"),
            ("stop", 290, 320, 490, 80, RED, "Stop", "fix and start again"),
            ("rb", 830, 320, 340, 80, RED, "Rollback", "canary_percent: 0 · next call"),
        ],
        "badges": [(840, 105, 150, 28, "~2,300 calls each", NOTE)],
        "notes": [],
        "labels": [],
        "arrows": [
            ([(242, 187), (288, 187)], "", (0, 0), "middle", False, False),
            ([(512, 187), (558, 187)], "pass", (535, 177), "middle", False, False),
            ([(782, 187), (828, 187)], "pass", (805, 177), "middle", False, False),
            ([(1002, 187), (1038, 187)], "", (0, 0), "middle", False, False),
            ([(1172, 187), (1208, 187)], "", (0, 0), "middle", False, False),
            ([(400, 237), (400, 318)], "fail", (410, 285), "start", False, False),
            ([(670, 237), (670, 318)], "differs", (680, 285), "start", False, False),
            ([(915, 237), (915, 318)], "finding · 2× failures", (925, 285), "start", False, False),
            ([(1105, 237), (1105, 318)], "", (0, 0), "middle", False, False),
        ],
    },
}


def expand_rows(spec):
    """The failures diagram is a table of rows: failure (red) -> what is heard (blue) -> what is recorded (green)."""
    rows = spec.pop("rows", None)
    if not rows:
        return spec
    for i, (f, fs, h, hs, r, rs) in enumerate(rows):
        y = 120 + i * 90
        spec["boxes"] += [(f"f{i}", 40, y, 380, 70, RED, f, fs), (f"h{i}", 520, y, 420, 70, BLUE, h, hs),
                          (f"r{i}", 1040, y, 320, 70, GREEN, r, rs)]
        spec["arrows"] += [([(422, y + 35), (518, y + 35)], "", (0, 0), "middle", False, False),
                           ([(942, y + 35), (1038, y + 35)], "", (0, 0), "middle", False, False)]
    return spec


# ---------- Excalidraw file ----------

def base(kind, x, y, w, h, **extra):
    seed = random.randint(1, 2**31)
    el = {"id": f"{kind}-{seed}", "type": kind, "x": x, "y": y, "width": w, "height": h, "angle": 0,
          "strokeColor": "#1e1e1e", "backgroundColor": "transparent", "fillStyle": "hachure", "strokeWidth": 2,
          "strokeStyle": "solid", "roughness": 1, "opacity": 100, "groupIds": [], "frameId": None, "roundness": None,
          "seed": seed, "version": 1, "versionNonce": seed, "isDeleted": False, "boundElements": [], "updated": 1,
          "link": None, "locked": False}
    el.update(extra)
    return el


def text_el(x, y, text, size=18, align="left", container=None, color="#1e1e1e"):
    lines = text.split("\n")
    w, h = max(len(line) for line in lines) * size * 0.55, len(lines) * size * 1.25
    x -= w / 2 if align == "center" else (w if align == "right" else 0)
    return base("text", x, y, w, h, text=text, originalText=text, fontSize=size, fontFamily=1, textAlign=align,
                verticalAlign="middle" if container else "top", containerId=container, lineHeight=1.25,
                strokeColor=color, autoResize=True)


def boxed(x, y, w, h, fill, text, size, fill_style="hachure", stroke="#1e1e1e"):
    box = base("rectangle", x, y, w, h, backgroundColor=fill, fillStyle=fill_style, strokeColor=stroke,
               roundness={"type": 3})
    t = text_el(x + w / 2, y + h / 2 - 12, text, size=size, align="center", container=box["id"])
    box["boundElements"] = [{"type": "text", "id": t["id"]}]
    return [box, t]


def excalidraw(s):
    els = [text_el(40, 25, s["title"], size=28)]
    for x, y, w, h, label, off in s["zones"]:
        els.append(base("rectangle", x, y, w, h, strokeStyle="dashed", strokeColor="#868e96", strokeWidth=1,
                        roundness={"type": 3}))
        els.append(text_el(x + off, y + 8, label, size=14, color="#868e96"))
    for _, x, y, w, h, fill, title, sub in s["boxes"]:
        els += boxed(x, y, w, h, fill, f"{title}\n{sub}" if sub else title, 16)
    for x, y, w, h, label, fill in s["badges"]:
        els += boxed(x, y, w, h, fill, label, 14, "solid")
    for x, y, w, h, label in s["notes"]:
        els += boxed(x, y, w, h, NOTE, label, 16, "solid", "#f08c00")
    for x, y, text, size, anchor, colour in s["labels"]:
        els.append(text_el(x, y - size, text, size=size, color=colour))
    for pts, label, (lx, ly), anchor, both, dashed in s["arrows"]:
        x0, y0 = pts[0]
        rel = [[px - x0, py - y0] for px, py in pts]
        xs, ys = [p[0] for p in rel], [p[1] for p in rel]
        els.append(base("arrow", x0, y0, max(xs) - min(xs), max(ys) - min(ys), points=rel,
                        strokeStyle="dashed" if dashed else "solid", startArrowhead="arrow" if both else None,
                        endArrowhead="arrow", startBinding=None, endBinding=None, lastCommittedPoint=None,
                        elbowed=False))
        if label:
            els.append(text_el(lx, ly - 14, label, size=14,
                               align={"start": "left", "middle": "center", "end": "right"}[anchor]))
    return {"type": "excalidraw", "version": 2, "source": "https://excalidraw.com", "elements": els,
            "appState": {"viewBackgroundColor": "#ffffff", "gridSize": None}, "files": {}}


# ---------- Hand-drawn HTML (rough.js) ----------

HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Kalam:wght@400;700&display=swap">
<style>
  body { margin: 0; background: #ffffff; color: #1e1e1e; }
  .wrap { padding: 16px; }
  svg { display: block; width: 100%; max-width: __W__px; margin: 0 auto; height: auto;
        font-family: "Kalam", "Comic Sans MS", cursive; }
</style>
</head>
<body>
<div class="wrap"><svg id="d" viewBox="0 0 __W__ __H__" role="img" aria-label="__TITLE__"></svg></div>
<script src="https://cdn.jsdelivr.net/npm/roughjs@4.6.6/bundled/rough.js"></script>
<script>
const S = __SPEC__;
const svg = document.getElementById("d");
const rc = rough.svg(svg);
const NS = "http://www.w3.org/2000/svg";
let seed = 7;
const o = (extra) => Object.assign({ roughness: 1.1, bowing: 1, stroke: "#1e1e1e", strokeWidth: 1.6, seed: seed++ }, extra);

function text(x, y, str, size, opts = {}) {
  const t = document.createElementNS(NS, "text");
  t.setAttribute("x", x); t.setAttribute("y", y);
  t.setAttribute("font-size", size);
  t.setAttribute("text-anchor", opts.anchor || "start");
  t.setAttribute("fill", opts.color || "#1e1e1e");
  if (opts.bold) t.setAttribute("font-weight", "700");
  t.textContent = str;
  svg.appendChild(t);
}

document.fonts.load("20px Kalam").finally(() => {
  text(40, 50, S.title, 30, { bold: true });
  for (const [x, y, w, h, label, off] of S.zones) {
    svg.appendChild(rc.rectangle(x, y, w, h, o({ stroke: "#868e96", strokeWidth: 1.2, strokeLineDash: [8, 6], roughness: 0.8 })));
    text(x + off, y + 22, label, 14, { color: "#6c757d" });
  }
  for (const [x, y, str, size, anchor, color] of S.labels) text(x, y, str, size, { anchor, color });
  for (const [id, x, y, w, h, fill, title, sub] of S.boxes) {
    svg.appendChild(rc.rectangle(x, y, w, h, o({ fill, fillStyle: "hachure", hachureGap: 7, fillWeight: 1.2 })));
    const mid = y + h / 2 + (sub ? -4 : 7);
    text(x + w / 2, mid, title, 19, { anchor: "middle", bold: true });
    if (sub) text(x + w / 2, mid + 22, sub, 14.5, { anchor: "middle", color: "#343a40" });
  }
  for (const [x, y, w, h, label, fill] of S.badges) {
    svg.appendChild(rc.rectangle(x, y, w, h, o({ fill, fillStyle: "solid", strokeWidth: 1.3 })));
    text(x + w / 2, y + h / 2 + 5, label, 14, { anchor: "middle" });
  }
  for (const [x, y, w, h, label] of S.notes) {
    svg.appendChild(rc.rectangle(x, y, w, h, o({ fill: "#fff3bf", fillStyle: "solid", stroke: "#f08c00" })));
    const lines = label.split("\\n");
    const top = y + h / 2 - (lines.length - 1) * 12 + 5;
    lines.forEach((line, i) => text(x + w / 2, top + i * 24, line, 16, { anchor: "middle" }));
  }
  function head(p, q) {
    const a = Math.atan2(q[1] - p[1], q[0] - p[0]), L = 12, s = 0.45;
    for (const d of [a + Math.PI - s, a + Math.PI + s])
      svg.appendChild(rc.line(q[0], q[1], q[0] + L * Math.cos(d), q[1] + L * Math.sin(d), o({ roughness: 0.6 })));
  }
  for (const [pts, label, [lx, ly], anchor, both, dashed] of S.arrows) {
    svg.appendChild(rc.linearPath(pts, o(dashed ? { roughness: 0.9, strokeLineDash: [7, 6] } : { roughness: 0.9 })));
    head(pts[pts.length - 2], pts[pts.length - 1]);
    if (both) head(pts[1], pts[0]);
    if (label) text(lx, ly, label, 15, { anchor, color: "#1971c2" });
  }
  document.body.setAttribute("data-done", "1");
});
</script>
</body>
</html>
"""


def html(s):
    spec = {k: s[k] for k in ("title", "zones", "boxes", "badges", "notes", "labels", "arrows")}
    return (HTML.replace("__SPEC__", json.dumps(spec, ensure_ascii=False)).replace("__TITLE__", s["title"])
                .replace("__W__", str(s["w"])).replace("__H__", str(s["h"])))


def png(name, s):
    if not Path(CHROME).exists():
        return False
    subprocess.run([CHROME, "--headless=new", "--hide-scrollbars", "--force-device-scale-factor=2",
                    "--virtual-time-budget=10000", f"--window-size={s['w'] + 32},{s['h'] + 32}",
                    f"--screenshot={OUT / (name + '.png')}", f"file://{OUT / (name + '.html')}"],
                   check=True, capture_output=True)
    return True


if __name__ == "__main__":
    random.seed(42)
    for name, spec in DIAGRAMS.items():
        spec = expand_rows(dict(spec, boxes=list(spec["boxes"]), arrows=list(spec["arrows"])))
        (OUT / f"{name}.excalidraw").write_text(json.dumps(excalidraw(spec), indent=1, ensure_ascii=False))
        (OUT / f"{name}.html").write_text(html(spec))
        print(f"{name}: html, excalidraw" + (", png" if png(name, spec) else " (no Chrome: no png)"))
