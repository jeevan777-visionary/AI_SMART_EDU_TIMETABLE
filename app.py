import os
import io
import csv
from datetime import time
from flask import Flask, render_template, request, redirect, url_for, flash, send_file
from pymongo import MongoClient
from pymongo.errors import DuplicateKeyError
from bson import ObjectId

app = Flask(__name__)
app.secret_key = "change-me-in-production"

MONGO_URI = os.environ.get("MONGO_URI", "mongodb://localhost:27017/")
client = MongoClient(MONGO_URI)
db = client["timetable_ai_app"]

config_col   = db["config"]
teachers_col = db["teachers"]
classes_col  = db["classes"]
assign_col   = db["assignments"]
tables_col   = db["tables"]

# ---------------- schema/defaults ----------------
DEFAULT_DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]
DEFAULT_SLOTS = [
    {"label":"9:15-10:10","type":"Normal"},
    {"label":"10:10-11:00","type":"Normal"},
    {"label":"11:00-11:10","type":"Break"},
    {"label":"11:10-12:00","type":"Normal"},
    {"label":"12:00-12:50","type":"Normal"},
    {"label":"12:50-13:30","type":"Lunch"},
    {"label":"13:30-14:20","type":"Normal"},
    {"label":"14:20-15:10","type":"Normal"},
    {"label":"15:10-16:00","type":"Normal"},
]
DEFAULT_LAB_SPAN = 2

# Constraint defaults (you can tweak in code or later expose in UI)
MAX_SUBJECT_PER_DAY = 2      # a class should not get more than this subject periods in a single day
MAX_TEACHER_PER_DAY = 5      # a teacher should not teach more than this many periods per day
AVOID_BACK_TO_BACK  = True   # avoid consecutive same subject periods

# ---------- fix DuplicateKeyError on teachers.email ----------
def ensure_teacher_email_index():
    teachers_col.update_many({"email": None}, {"$unset": {"email": ""}})
    try:
        teachers_col.drop_index("email_1")
    except Exception:
        pass
    teachers_col.create_index(
        [("email", 1)],
        unique=True,
        partialFilterExpression={"email": {"$type": "string"}}
    )

# ---------- robust config getter / migrator ----------
def get_config():
    cfg = config_col.find_one({})
    if not cfg:
        cfg = {"days": DEFAULT_DAYS, "slots": DEFAULT_SLOTS, "lab_span": DEFAULT_LAB_SPAN}
        config_col.insert_one(cfg)
        return config_col.find_one({})

    changed = False
    if "days" not in cfg or not isinstance(cfg.get("days"), list) or not cfg["days"]:
        cfg["days"] = DEFAULT_DAYS; changed = True
    if "slots" not in cfg or not isinstance(cfg.get("slots"), list) or not cfg["slots"]:
        cfg["slots"] = DEFAULT_SLOTS; changed = True
    if "lab_span" not in cfg or not isinstance(cfg.get("lab_span"), int) or cfg["lab_span"] < 1:
        cfg["lab_span"] = DEFAULT_LAB_SPAN; changed = True

    if changed:
        config_col.update_one({"_id": cfg["_id"]},
                              {"$set": {"days": cfg["days"], "slots": cfg["slots"], "lab_span": cfg["lab_span"]}})
        cfg = config_col.find_one({"_id": cfg["_id"]})
    return cfg

ensure_teacher_email_index()
_ = get_config()

# ---------------- helpers ----------------
def _parse_slot_start(label: str):
    try:
        start = label.split("-")[0].strip()
        hh, mm = start.split(":")
        return time(int(hh), int(mm))
    except Exception:
        return None

def is_morning(slot):
    t = _parse_slot_start(slot.get("label",""))
    return (t is not None) and (t < time(12, 0))

def build_empty_grid(cfg):
    grid = []
    for _ in cfg["days"]:
        row = []
        for s in cfg["slots"]:
            t = s.get("type","Normal")
            row.append("Break" if t=="Break" else ("Lunch" if t=="Lunch" else ""))
        grid.append(row)
    return grid

def teacher_busy(occ, teacher, day_idx, slot_idx, span=1):
    if not teacher:
        return False
    for k in range(span):
        if occ.get((teacher, day_idx, slot_idx+k)):
            return True
    return False

def class_busy(grid, day_idx, slot_idx, span=1):
    row = grid[day_idx]
    for k in range(span):
        if isinstance(row[slot_idx+k], str) and row[slot_idx+k].strip() != "":
            return True
    return False

def mark_teacher(occ, teacher, day_idx, slot_idx, span=1):
    if not teacher:
        return
    for k in range(span):
        occ[(teacher, day_idx, slot_idx+k)] = True

def place_text(grid, text, day_idx, slot_idx, span=1):
    grid[day_idx][slot_idx] = text
    for k in range(1, span):
        grid[day_idx][slot_idx+k] = "—"

def split_day_slots_by_type(cfg):
    slots = cfg["slots"]
    normal_idx = [i for i, s in enumerate(slots) if s.get("type") == "Normal"]
    if any(_parse_slot_start(slots[i].get("label","")) is None for i in normal_idx):
        half = len(normal_idx)//2
        return normal_idx[:half], normal_idx[half:]
    return [i for i in normal_idx if is_morning(slots[i])], [i for i in normal_idx if not is_morning(slots[i])]

def expand_subject_pool(subjects):
    pool = []
    for s in subjects:
        remaining = int(s.get("periods_per_week", 0))
        if remaining <= 0:
            continue
        s2 = dict(s)
        s2["remaining"] = remaining
        s2["credits"] = int(s.get("credits", 0))
        s2["span"] = int(s.get("span", 1))
        s2["type"] = s.get("type", "Normal")
        pool.append(s2)
    return pool

def subject_count_in_day(grid, day_idx, subject_name):
    row = grid[day_idx]
    count = 0
    for cell in row:
        if isinstance(cell, str) and cell and cell not in ("Break", "Lunch", "—"):
            if cell.startswith(subject_name + " "):
                count += 1
    return count

def teacher_day_count(occ_map_counts, teacher, day_idx):
    return occ_map_counts.get((teacher, day_idx), 0)

def inc_teacher_day_count(occ_map_counts, teacher, day_idx):
    if not teacher:
        return
    occ_map_counts[(teacher, day_idx)] = occ_map_counts.get((teacher, day_idx), 0) + 1

def avoid_back_to_back_ok(grid, day_idx, slot_idx, subject_name):
    if not AVOID_BACK_TO_BACK:
        return True
    prev_ok = True
    if slot_idx - 1 >= 0:
        prev = grid[day_idx][slot_idx-1]
        if isinstance(prev, str) and prev.startswith(subject_name + " "):
            prev_ok = False
    return prev_ok

def fair_spread_key(grid, day_idx, subject_name):
    # Lower count for this subject today = better (to spread across days)
    return subject_count_in_day(grid, day_idx, subject_name)

def teacher_unavailable(tdoc, days, day_idx, slot_idx):
    if not tdoc:
        return False
    unav = tdoc.get("unavailable") or {}
    day = days[day_idx]
    blocked = unav.get(day, [])
    return slot_idx in blocked

def get_teacher_doc(name):
    if not name:
        return None
    return teachers_col.find_one({"name": name})

# ---------------- routes ----------------
@app.route("/")
def index():
    cfg = get_config()
    tcount = teachers_col.count_documents({})
    ccount = classes_col.count_documents({})
    acount = assign_col.count_documents({})
    return render_template("index.html", cfg=cfg, tcount=tcount, ccount=ccount, acount=acount)

@app.route("/configure", methods=["GET","POST"])
def configure():
    cfg = get_config()
    if request.method == "POST":
        labels = request.form.getlist("slotLabel[]")
        types  = request.form.getlist("slotType[]")
        lab_span = int(request.form.get("lab_span", str(DEFAULT_LAB_SPAN)))
        new_slots = []
        for lab, typ in zip(labels, types):
            lab = (lab or "").strip()
            if not lab: continue
            new_slots.append({"label": lab, "type": typ})
        config_col.update_one({"_id": cfg["_id"]},
                              {"$set": {"slots": new_slots or DEFAULT_SLOTS, "lab_span": lab_span}})
        flash("Configuration saved.", "success")
        return redirect(url_for("configure"))
    cfg = get_config()
    return render_template("configure.html", cfg=cfg)

@app.route("/availability", methods=["GET", "POST"])
def availability():
    cfg = get_config()
    days = cfg["days"]
    slots = cfg["slots"]
    teachers = list(teachers_col.find({}))
    if request.method == "POST":
        # Expect keys like unavail_<teacher_id>_<day_idx>_<slot_idx> = "on"
        for t in teachers:
            unav = {day: [] for day in days}
            for d_idx, _ in enumerate(days):
                for s_idx, s in enumerate(slots):
                    if s.get("type") != "Normal":
                        continue
                    key = f"u_{t['_id']}_{d_idx}_{s_idx}"
                    if request.form.get(key):
                        unav[days[d_idx]].append(s_idx)
            # remove empties to keep doc tidy
            unav = {k:v for k,v in unav.items() if v}
            teachers_col.update_one({"_id": t["_id"]}, {"$set": {"unavailable": unav}})
        flash("Availability updated.", "success")
        return redirect(url_for("availability"))
    # GET render
    teachers = list(teachers_col.find({}))
    return render_template("availability.html", cfg=cfg, teachers=teachers)

@app.route("/manage", methods=["GET","POST"])
def manage():
    if request.method == "POST":
        action = request.form.get("action","")

        # -------- Teachers --------
        if action == "add_teacher":
            name  = (request.form.get("teacher_name","") or "").strip()
            subj  = (request.form.get("teacher_subject","") or "").strip()
            email = (request.form.get("teacher_email","") or "").strip()
            if not name:
                flash("Teacher name is required.", "danger")
            else:
                doc = {"name": name}
                if subj:  doc["subject"] = subj
                if email: doc["email"] = email
                existing = teachers_col.find_one({"name": name})
                try:
                    if existing:
                        teachers_col.update_one({"_id": existing["_id"]}, {"$set": doc})
                        flash("Teacher updated.", "success")
                    else:
                        teachers_col.insert_one(doc)
                        flash("Teacher added.", "success")
                except DuplicateKeyError:
                    flash("Email already exists for another teacher.", "danger")

        elif action == "remove_teacher":
            name = request.form.get("teacher_remove")
            if name:
                teachers_col.delete_one({"name": name})
                assign_col.update_many({"teacher": name}, {"$set": {"teacher": None}})
                flash("Teacher removed.", "info")

        elif action == "force_remove_teacher":
            name = request.form.get("teacher_remove")
            if name:
                teachers_col.delete_one({"name": name})
                assign_col.delete_many({"teacher": name})
                flash("Teacher and related assignments removed.", "warning")

        # -------- Classes --------
        elif action == "add_class":
            cname = (request.form.get("class_name","") or "").strip()
            if cname:
                if classes_col.find_one({"name": cname}):
                    flash("Class already exists.", "warning")
                else:
                    classes_col.insert_one({"name": cname})
                    flash("Class added.", "success")

        elif action == "remove_class":
            cname = request.form.get("class_remove")
            if cname:
                classes_col.delete_one({"name": cname})
                assign_col.delete_many({"class": cname})
                tables_col.delete_many({"class": cname})
                flash("Class removed.", "info")

        # -------- Subjects / Assignments --------
        elif action == "add_subject":
            cname   = request.form.get("class_for_subject")
            sname   = (request.form.get("subject_name","") or "").strip()
            ppw     = int(request.form.get("ppw","0"))
            is_lab  = bool(request.form.get("is_lab"))
            stype   = "Lab" if is_lab else "Normal"
            span    = int(request.form.get("span", "2" if is_lab else "1"))
            credits = int(request.form.get("credits","0") or 0)
            tname   = request.form.get("subject_teacher") or None

            # Auto-map teacher by expertise if left blank
            if not tname and sname:
                exact = teachers_col.find_one(
                    {"subject": {"$regex": f"^{sname}$", "$options": "i"}},
                    sort=[("name", 1)]
                )
                chosen = exact or teachers_col.find_one(
                    {"subject": {"$regex": sname, "$options": "i"}},
                    sort=[("name", 1)]
                )
                if chosen: tname = chosen["name"]

            if cname and sname and ppw > 0:
                assign_col.insert_one({
                    "class": cname,
                    "subject": sname,
                    "teacher": tname,
                    "periods_per_week": ppw,
                    "type": stype,
                    "span": span,
                    "credits": credits
                })
                flash(f"Subject added{f' and teacher auto-assigned: {tname}' if tname else ''}.", "success")
            else:
                flash("Please fill required fields.", "danger")

        elif action == "remove_subject":
            cname = request.form.get("class_remove_subject")
            sname = (request.form.get("subject_remove","") or "").strip()
            if cname and sname:
                assign_col.delete_many({"class": cname, "subject": sname})
                flash("Subject(s) removed from class.", "info")
            else:
                flash("Select class and subject to remove.", "warning")

    teachers = list(teachers_col.find({}, {"_id":0}))
    classes  = list(classes_col.find({}, {"_id":0}))

    classes_with_subs = []
    for c in classes:
        subs = list(assign_col.find({"class": c["name"]}, {"_id":0}))
        classes_with_subs.append({"name": c["name"], "subjects": subs})

    cfg = get_config()
    return render_template("manage.html",
                           teachers=teachers,
                           classes=classes,
                           classes_with_subs=classes_with_subs,
                           cfg=cfg)

# ---------- Generator with constraints ----------
def can_place_normal(rec, day_idx, slot_idx, teacher_occ, teacher_counts, grid, cfg):
    subject = rec["subject"]
    teacher = rec.get("teacher")
    # slot must be a normal slot
    if cfg["slots"][slot_idx].get("type") != "Normal":
        return False
    # class and teacher free
    if class_busy(grid, day_idx, slot_idx):
        return False
    if teacher_busy(teacher_occ, teacher, day_idx, slot_idx):
        return False
    # teacher availability
    tdoc = get_teacher_doc(teacher)
    if teacher and teacher_unavailable(tdoc, cfg["days"], day_idx, slot_idx):
        return False
    # max per day per subject for the class
    if subject_count_in_day(grid, day_idx, subject) >= MAX_SUBJECT_PER_DAY:
        return False
    # teacher daily limit
    if teacher and teacher_day_count(teacher_counts, teacher, day_idx) >= MAX_TEACHER_PER_DAY:
        return False
    # avoid back to back
    if not avoid_back_to_back_ok(grid, day_idx, slot_idx, subject):
        return False
    return True

def can_place_lab(rec, day_idx, slot_idx, teacher_occ, teacher_counts, grid, cfg):
    teacher = rec.get("teacher")
    span = int(rec.get("span", 2))
    if span <= 1:
        return False
    for k in range(span):
        idx = slot_idx + k
        if idx >= len(cfg["slots"]):
            return False
        if cfg["slots"][idx].get("type") != "Normal":
            return False
        if class_busy(grid, day_idx, idx):
            return False
        if teacher_busy(teacher_occ, teacher, day_idx, idx):
            return False
        tdoc = get_teacher_doc(teacher)
        if teacher and teacher_unavailable(tdoc, cfg["days"], day_idx, idx):
            return False
    # teacher per-day limit check (reserve span)
    if teacher and teacher_day_count(teacher_counts, teacher, day_idx) + span > MAX_TEACHER_PER_DAY:
        return False
    return True

@app.route("/generate", methods=["GET","POST"])
def generate():
    cfg = get_config()
    if request.method == "POST":
        days  = cfg["days"]
        slots = cfg["slots"]
        morning_idx, later_idx = split_day_slots_by_type(cfg)

        tables_col.delete_many({})

        for c in classes_col.find({}, {"_id":0}):
            cname = c["name"]
            subs = list(assign_col.find({"class": cname}))
            if not subs:
                continue

            grid = build_empty_grid(cfg)
            teacher_occ = {}          # (teacher, day, slot) -> True
            teacher_counts = {}       # (teacher, day) -> count
            pool = expand_subject_pool(subs)

            # 1) LABS: try morning starts, then later
            for day_idx, _day in enumerate(days):
                for s_idx in morning_idx:
                    placed = None
                    for rec in sorted([p for p in pool if p["remaining"]>0 and p.get("type")!="Normal"],
                                      key=lambda r: -(r.get("credits") or 0)):
                        if can_place_lab(rec, day_idx, s_idx, teacher_occ, teacher_counts, grid, cfg):
                            placed = rec; break
                    if placed:
                        span = int(placed.get("span", 2))
                        txt = f"{placed['subject']} ({placed.get('teacher') or '-'}) [LAB]"
                        place_text(grid, txt, day_idx, s_idx, span=span)
                        placed["remaining"] -= span
                        mark_teacher(teacher_occ, placed.get("teacher"), day_idx, s_idx, span=span)
                        # increment teacher counts for span
                        for _ in range(span):
                            inc_teacher_day_count(teacher_counts, placed.get("teacher"), day_idx)
            for day_idx, _day in enumerate(days):
                for s_idx in later_idx:
                    placed = None
                    for rec in sorted([p for p in pool if p["remaining"]>0 and p.get("type")!="Normal"],
                                      key=lambda r: -(r.get("credits") or 0)):
                        if can_place_lab(rec, day_idx, s_idx, teacher_occ, teacher_counts, grid, cfg):
                            placed = rec; break
                    if placed:
                        span = int(placed.get("span", 2))
                        txt = f"{placed['subject']} ({placed.get('teacher') or '-'}) [LAB]"
                        place_text(grid, txt, day_idx, s_idx, span=span)
                        placed["remaining"] -= span
                        mark_teacher(teacher_occ, placed.get("teacher"), day_idx, s_idx, span=span)
                        for _ in range(span):
                            inc_teacher_day_count(teacher_counts, placed.get("teacher"), day_idx)

            # 2) Normal periods, morning: high credits, fair spread (lower day count first)
            for day_idx, _day in enumerate(days):
                for s_idx in morning_idx:
                    if grid[day_idx][s_idx] != "": continue
                    candidates = [p for p in pool if p["remaining"]>0 and p.get("type","Normal")=="Normal"]
                    # Sort by: credits desc, fair-spread (fewer of this subject today), subject name
                    candidates.sort(key=lambda r: (-(r.get("credits") or 0),
                                                   fair_spread_key(grid, day_idx, r["subject"]),
                                                   r.get("subject","")))
                    chosen = None
                    for rec in candidates:
                        if can_place_normal(rec, day_idx, s_idx, teacher_occ, teacher_counts, grid, cfg):
                            chosen = rec; break
                    if chosen:
                        txt = f"{chosen['subject']} ({chosen.get('teacher') or '-'})"
                        place_text(grid, txt, day_idx, s_idx)
                        chosen["remaining"] -= 1
                        mark_teacher(teacher_occ, chosen.get("teacher"), day_idx, s_idx)
                        inc_teacher_day_count(teacher_counts, chosen.get("teacher"), day_idx)

            # 3) Normal periods, later: low credits first, still obey constraints
            for day_idx, _day in enumerate(days):
                for s_idx in later_idx:
                    if grid[day_idx][s_idx] != "": continue
                    candidates = [p for p in pool if p["remaining"]>0 and p.get("type","Normal")=="Normal"]
                    candidates.sort(key=lambda r: ((r.get("credits") or 0),
                                                   fair_spread_key(grid, day_idx, r["subject"]),
                                                   r.get("subject","")))
                    chosen = None
                    for rec in candidates:
                        if can_place_normal(rec, day_idx, s_idx, teacher_occ, teacher_counts, grid, cfg):
                            chosen = rec; break
                    if chosen:
                        txt = f"{chosen['subject']} ({chosen.get('teacher') or '-'})"
                        place_text(grid, txt, day_idx, s_idx)
                        chosen["remaining"] -= 1
                        mark_teacher(teacher_occ, chosen.get("teacher"), day_idx, s_idx)
                        inc_teacher_day_count(teacher_counts, chosen.get("teacher"), day_idx)

            tables_col.insert_one({
                "class": cname,
                "days": days,
                "slots": slots,
                "grid": grid
            })

        flash("Generated with constraints: availability, max/day, no back-to-back, fair spread.", "success")
        return redirect(url_for("view"))

    return render_template("generate.html")

# ---------- Inline edit endpoints ----------
def parse_teacher_from_cell(cell):
    # "subject (teacher)" or "subject (teacher) [LAB]"
    if not cell or cell in ("Break", "Lunch", "—"): return None, None, False
    lab = "[LAB]" in cell
    main = cell.replace(" [LAB]", "")
    if " (" in main and main.endswith(")"):
        subject = main[:main.rfind(" (")]
        teacher = main[main.rfind(" (")+2:-1]
        if teacher == "-": teacher = None
        return subject, teacher, lab
    return None, None, lab

def rebuild_occupancy_from_grid(days, slots, grid):
    occ = {}
    counts = {}
    for d_idx, _ in enumerate(days):
        for s_idx, _ in enumerate(slots):
            cell = grid[d_idx][s_idx]
            subject, teacher, lab = parse_teacher_from_cell(cell)
            if subject and teacher:
                occ[(teacher, d_idx, s_idx)] = True
                counts[(teacher, d_idx)] = counts.get((teacher, d_idx), 0) + 1
    return occ, counts

@app.route("/edit_cell", methods=["POST"])
def edit_cell():
    cname = request.form.get("class")
    day_idx = int(request.form.get("day_idx"))
    slot_idx = int(request.form.get("slot_idx"))
    new_sub  = request.form.get("subject") or ""
    new_t    = request.form.get("teacher") or None

    doc = tables_col.find_one({"class": cname})
    if not doc:
        flash("Timetable not found.", "danger")
        return redirect(url_for("view"))

    days  = doc["days"]; slots = doc["slots"]
    grid  = doc["grid"]

    if slots[slot_idx].get("type") != "Normal":
        flash("Cannot edit Break/Lunch cells.", "warning")
        return redirect(url_for("view"))

    # Rebuild occupancy & teacher day counts from the current grid
    teacher_occ, teacher_counts = rebuild_occupancy_from_grid(days, slots, grid)

    # Validate constraints for the new placement (Normal period)
    rec = {"subject": new_sub, "teacher": new_t}
    cfg = {"days": days, "slots": slots}
    if not can_place_normal(rec, day_idx, slot_idx, teacher_occ, teacher_counts, grid, cfg):
        flash("Edit violates constraints (availability / max/day / back-to-back / busy).", "danger")
        return redirect(url_for("view"))

    # Apply change
    grid[day_idx][slot_idx] = f"{new_sub} ({new_t or '-'})"
    tables_col.update_one({"_id": doc["_id"]}, {"$set": {"grid": grid}})
    flash("Cell updated.", "success")
    return redirect(url_for("view"))

# ---------- Export ----------
@app.route("/export_csv/<cname>")
def export_csv(cname):
    doc = tables_col.find_one({"class": cname})
    if not doc:
        flash("No timetable to export for that class.", "warning")
        return redirect(url_for("view"))

    output = io.StringIO()
    writer = csv.writer(output)
    header = ["Day / Time"] + [s["label"] for s in doc["slots"]]
    writer.writerow(header)
    for d_idx, day in enumerate(doc["days"]):
        row = [day]
        for s_idx, s in enumerate(doc["slots"]):
            cell = doc["grid"][d_idx][s_idx]
            row.append(cell)
        writer.writerow(row)
    output.seek(0)
    return send_file(
        io.BytesIO(output.getvalue().encode("utf-8-sig")),
        mimetype="text/csv",
        as_attachment=True,
        download_name=f"{cname}_timetable.csv"
    )

@app.route("/view")
def view():
    cfg = get_config()
    docs = list(tables_col.find({}))
    tables = {}
    for d in docs:
        tables[d["class"]] = {
            "days": d["days"],
            "slots": d["slots"],
            "grid": d["grid"]
        }
    # Build data needed for inline edit dropdowns
    classes = list(classes_col.find({}, {"_id":0}))
    class_subjects = {c["name"]: list(assign_col.find({"class": c["name"]}, {"_id":0})) for c in classes}
    all_teachers = list(teachers_col.find({}, {"_id":0}))
    return render_template("view.html", cfg=cfg, tables=tables,
                           class_subjects=class_subjects, all_teachers=all_teachers)

@app.route("/reset_all")
def reset_all():
    config_col.delete_many({})
    teachers_col.delete_many({})
    classes_col.delete_many({})
    assign_col.delete_many({})
    tables_col.delete_many({})
    flash("Database cleared.", "warning")
    return redirect(url_for("index"))

if __name__ == "__main__":
    app.run(debug=True)
