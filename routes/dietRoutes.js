const express            = require("express");
const router             = express.Router();
const dietAiService      = require("../utils/dietAiService");
const dietPlanAiService  = require("../utils/dietPlanAiService");

/* =====================================================
   SCHEMA MIGRATION
   Called once on server startup via initTables(pool).

   The table was created in a previous migration without:
     - a CHECK constraint on verification_status
     - a safe DEFAULT ('PENDING', not 'VERIFIED')
     - indexes for the three most common query patterns

   ALTER TABLE ... ADD CONSTRAINT / ADD COLUMN IF NOT EXISTS
   are idempotent — safe to run on every startup.
   No existing rows or columns are dropped or modified.
===================================================== */
async function initTables(pool) {

    /* 1. Ensure the table exists with the full column set */
    await pool.query(`
        CREATE TABLE IF NOT EXISTS diet_recommendations (
            id                  SERIAL PRIMARY KEY,
            patient_id          INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            doctor_id           INTEGER NOT NULL REFERENCES users(id),
            visit_id            INTEGER REFERENCES patient_visits(id) ON DELETE SET NULL,
            appointment_id      INTEGER REFERENCES appointments(id) ON DELETE SET NULL,
            recommended_diet    TEXT    NOT NULL,
            recommended_food    TEXT,
            meal_type           TEXT,
            recommendation_date TIMESTAMP NOT NULL DEFAULT NOW(),
            verification_status VARCHAR(20) NOT NULL DEFAULT 'PENDING',
            verified_at         TIMESTAMP,
            rejected_at         TIMESTAMP,
            doctor_notes        TEXT
        )
    `);

    /* 2. Fix the column default that was shipped as 'VERIFIED' */
    await pool.query(`
        ALTER TABLE diet_recommendations
            ALTER COLUMN verification_status SET DEFAULT 'PENDING'
    `).catch(() => {});

    /* 3. Add CHECK constraint — only PENDING / VERIFIED / REJECTED allowed */
    await pool.query(`
        ALTER TABLE diet_recommendations
            ADD CONSTRAINT diet_rec_status_check
            CHECK (verification_status IN ('PENDING', 'VERIFIED', 'REJECTED'))
    `).catch(() => {});   /* catch: constraint already exists on re-run */

    /* 4. Indexes — patient history, appointment lookup, status filter */
    await pool.query(`
        CREATE INDEX IF NOT EXISTS idx_diet_rec_patient_id
            ON diet_recommendations (patient_id)
    `);
    await pool.query(`
        CREATE INDEX IF NOT EXISTS idx_diet_rec_appointment_id
            ON diet_recommendations (appointment_id)
    `);
    await pool.query(`
        CREATE INDEX IF NOT EXISTS idx_diet_rec_patient_status
            ON diet_recommendations (patient_id, verification_status)
    `);

    /* 5. Seven-day plan drafts and their review verdict.
          A generated plan is stored as PENDING — it is a draft and is
          NEVER part of the patient's approved history. Only a doctor's
          explicit Verify & Save moves it to VERIFIED; Reject moves it to
          REJECTED. Approved history queries filter on VERIFIED only. */
    await pool.query(`
        CREATE TABLE IF NOT EXISTS diet_plans (
            id                  SERIAL PRIMARY KEY,
            patient_id          INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            doctor_id           INTEGER NOT NULL REFERENCES users(id),
            visit_id            INTEGER REFERENCES patient_visits(id) ON DELETE SET NULL,
            appointment_id      INTEGER REFERENCES appointments(id) ON DELETE SET NULL,
            plan                JSONB   NOT NULL,
            model_prediction    JSONB,
            patient_context     JSONB,
            excluded_foods      JSONB,
            warnings            JSONB,
            verification_status VARCHAR(20) NOT NULL DEFAULT 'PENDING',
            verified_at         TIMESTAMP,
            rejected_at         TIMESTAMP,
            doctor_notes        TEXT,
            created_at          TIMESTAMP NOT NULL DEFAULT NOW(),
            CONSTRAINT diet_plans_status_check
                CHECK (verification_status IN ('PENDING', 'VERIFIED', 'REJECTED'))
        )
    `);

    await pool.query(`
        CREATE INDEX IF NOT EXISTS idx_diet_plans_patient_id
            ON diet_plans (patient_id)
    `);
    await pool.query(`
        CREATE INDEX IF NOT EXISTS idx_diet_plans_appointment_id
            ON diet_plans (appointment_id)
    `);
    await pool.query(`
        CREATE INDEX IF NOT EXISTS idx_diet_plans_patient_status
            ON diet_plans (patient_id, verification_status)
    `);
    await pool.query(`
        CREATE INDEX IF NOT EXISTS idx_diet_plans_patient_visit
            ON diet_plans (patient_id, visit_id)
    `);
    await pool.query(`
        ALTER TABLE diet_plans
            ADD CONSTRAINT diet_plans_status_check
            CHECK (verification_status IN ('PENDING', 'VERIFIED', 'REJECTED'))
    `).catch(() => {});   /* catch: constraint already exists on re-run */

    console.log("✅ diet_recommendations table ready");
    console.log("✅ diet_plans table ready");
}

/* =====================================================
   REQUIRED FIELDS — mirrors the Python service contract
===================================================== */
const REQUIRED_NUMERIC = [
    "age", "height_cm", "weight_kg", "bmi",
    "daily_steps", "exercise_hours", "sleep_hours", "water_intake_liters",
    "fasting_glucose", "hba1c",
    "systolic_bp", "diastolic_bp",
    "total_cholesterol", "ldl", "hdl", "triglycerides",
    "daily_calorie_target"
];

const REQUIRED_CATEGORICAL = [
    "gender",                  // Male | Female
    "activity_level",          // Low | Moderate | High
    "diet_preference",         // Vegetarian | Non-Vegetarian | Vegan
    "diabetes",                // Yes | No
    "hypertension",            // Yes | No
    "cardiovascular_disease",  // Yes | No
    "goal"                     // Weight_Loss | Weight_Maintenance | Muscle_Gain | Healthy_Lifestyle
];

const OPTIONAL_FIELDS = [
    "medical_history", "symptoms", "dietary_restrictions",
    "allergies", "preferred_cuisine", "recommended_food", "meal_type"
];

/* =====================================================
   HELPERS
===================================================== */
function validatePredictBody(body) {
    const errors = [];
    for (const f of REQUIRED_NUMERIC) {
        const v = body[f];
        if (v === undefined || v === null || String(v).trim() === "")
            errors.push(`'${f}' is required.`);
        else if (isNaN(parseFloat(v)))
            errors.push(`'${f}' must be a number.`);
    }
    for (const f of REQUIRED_CATEGORICAL) {
        if (!body[f] || String(body[f]).trim() === "")
            errors.push(`'${f}' is required.`);
    }
    return errors;
}

function buildAiPayload(body) {
    const p = {};
    for (const f of REQUIRED_NUMERIC)    p[f] = parseFloat(body[f]);
    for (const f of REQUIRED_CATEGORICAL) p[f] = String(body[f]).trim();
    for (const f of OPTIONAL_FIELDS) {
        const v = body[f];
        if (v !== undefined && v !== null && String(v).trim() !== "")
            p[f] = String(v).trim();
    }
    return p;
}

/* Resolve visit_id for an appointment — returns null when no visit row exists */
async function resolveVisitId(pool, appointmentId) {
    const r = await pool.query(
        `SELECT id FROM patient_visits WHERE appointment_id = $1 LIMIT 1`,
        [appointmentId]
    ).catch(() => ({ rows: [] }));
    return r.rows[0]?.id ?? null;
}

/* Resolve the consultation visit for an appointment AND validate that it
   belongs to the same patient and doctor. A plan can only be stored when
   this association is complete. Returns { ok, visitId, status, message }. */
async function resolveValidatedVisit(pool, appointmentId, patientId, doctorId) {
    const r = await pool.query(
        `SELECT id, appointment_id, patient_id, doctor_id
         FROM patient_visits
         WHERE appointment_id = $1
         ORDER BY id DESC
         LIMIT 1`,
        [appointmentId]
    ).catch(() => ({ rows: [] }));

    if (!r.rows.length)
        return {
            ok: false,
            status: 409,
            message: "No consultation visit exists for this appointment. Start the consultation before generating a diet plan."
        };

    const visit = r.rows[0];

    if (Number(visit.appointment_id) !== Number(appointmentId))
        return { ok: false, status: 409, message: "The consultation visit does not belong to this appointment." };
    if (visit.patient_id != null && Number(visit.patient_id) !== Number(patientId))
        return { ok: false, status: 409, message: "The consultation visit does not belong to this patient." };
    if (visit.doctor_id != null && Number(visit.doctor_id) !== Number(doctorId))
        return { ok: false, status: 409, message: "The consultation visit does not belong to this doctor." };

    return { ok: true, visitId: visit.id };
}

/* =====================================================
   SERVER-SIDE AUTHORIZATION
   Confirms that:
     1. The appointment exists
     2. The appointment belongs to the stated patient
     3. The doctor_id is the treating doctor on that appointment
   Returns the appointment row on success, null on failure.
===================================================== */
async function authorizeAppointmentDoctor(pool, appointmentId, patientId, doctorId) {
    const r = await pool.query(
        `SELECT id, patient_id, doctor_id
         FROM appointments
         WHERE id = $1`,
        [appointmentId]
    );
    if (!r.rows.length) return { ok: false, reason: "Appointment not found." };

    const appt = r.rows[0];
    if (Number(appt.patient_id) !== Number(patientId))
        return { ok: false, reason: "Appointment does not belong to this patient." };
    if (Number(appt.doctor_id) !== Number(doctorId))
        return { ok: false, reason: "You are not the treating doctor for this appointment." };

    return { ok: true, appt };
}

/* =====================================================
   POST /api/diet/predict
   Stateless — runs the AI model and returns the three
   predictions. Nothing is written to the database.
   The doctor reviews the result and then calls /review.
===================================================== */
router.post("/predict", async (req, res) => {

    const body   = req.body || {};
    const errors = validatePredictBody(body);

    if (errors.length)
        return res.status(422).json({ success: false, message: "Validation failed.", errors });

    try {
        const result = await dietAiService.predictDiet(buildAiPayload(body));
        return res.json({
            success:          true,
            recommended_diet: result.recommended_diet,
            recommended_food: result.recommended_food,
            meal_type:        result.meal_type
        });
    } catch (err) {
        console.error("DIET PREDICT ERROR:", err.message);
        return res.status(502).json({ success: false, message: "Diet AI service unavailable.", error: err.message });
    }

});

/* =====================================================
   POST /api/diet/predict/:patientId
   Profile-assisted variant — merges stored vitals and
   profile from the DB before calling the AI service.
   Body fields always override DB values.
   Nothing is written to the database.
===================================================== */
router.post("/predict/:patientId", async (req, res) => {

    const pool      = req.app.locals.pool;
    const patientId = req.params.patientId;
    const body      = req.body || {};

    try {
        const profileRes = await pool.query(`
            SELECT COALESCE(p.age, u.age)       AS age,
                   COALESCE(p.gender, u.gender) AS gender,
                   p.weight, p.allergies
            FROM users u
            LEFT JOIN patients p ON p.user_id = u.id
            WHERE u.id = $1
        `, [patientId]);

        if (!profileRes.rows.length)
            return res.status(404).json({ success: false, error: "Patient not found." });

        const profile = profileRes.rows[0];

        let vitals = {};
        const vitalsRes = await pool.query(`
            SELECT pv.height_cm, pv.weight_kg, pv.bmi, pv.bp_systolic, pv.bp_diastolic
            FROM patient_visits pv
            JOIN appointments a ON a.id = pv.appointment_id
            WHERE a.patient_id = $1
            ORDER BY pv.created_at DESC LIMIT 1
        `, [patientId]).catch(() => ({ rows: [] }));
        vitals = vitalsRes.rows[0] || {};

        const merged = {
            age:         profile.age,
            height_cm:   vitals.height_cm,
            weight_kg:   vitals.weight_kg ?? profile.weight,
            bmi:         vitals.bmi,
            systolic_bp: vitals.bp_systolic,
            diastolic_bp: vitals.bp_diastolic,
            gender:      profile.gender,
            allergies:   profile.allergies,
            ...body   /* body always wins */
        };

        const errors = validatePredictBody(merged);
        if (errors.length)
            return res.status(422).json({
                success: false,
                message: "Validation failed. Supply the missing fields in the request body.",
                errors
            });

        const result = await dietAiService.predictDiet(buildAiPayload(merged));
        return res.json({
            success:          true,
            patient_id:       parseInt(patientId),
            recommended_diet: result.recommended_diet,
            recommended_food: result.recommended_food,
            meal_type:        result.meal_type
        });

    } catch (err) {
        console.error("DIET PREDICT ERROR:", err.message);
        return res.status(502).json({ success: false, message: "Diet AI service unavailable.", error: err.message });
    }

});

/* =====================================================
   POST /api/diet/review
   The single write endpoint for the doctor's verdict.

   VERIFIED  — permanently saves the recommendation to the
               patient's medical record (verified_at = NOW()).
   REJECTED  — records the rejection (rejected_at = NOW()).
               The row is stored for audit purposes but is
               never surfaced to the patient.

   Authorization rules (server-side, not trust-the-client):
     • doctor_id must be the treating doctor on appointment_id
     • patient_id must match the appointment's patient
     • recommended_diet is required for VERIFIED status

   Each call always inserts a new row — previous visits are
   never overwritten. Idempotency: a second identical VERIFIED
   submission for the same appointment returns the existing
   row rather than inserting a duplicate.

   Body:
     appointment_id   (required)
     patient_id       (required)
     doctor_id        (required)
     status           VERIFIED | REJECTED  (required)
     recommended_diet (required when VERIFIED)
     recommended_food (optional)
     meal_type        (optional)
     doctor_notes     (optional)
===================================================== */
router.post("/review", async (req, res) => {

    const pool = req.app.locals.pool;
    const {
        appointment_id, patient_id, doctor_id,
        status, recommended_diet, recommended_food,
        meal_type, doctor_notes
    } = req.body || {};

    /* ── 1. Input validation ── */
    if (!appointment_id || !patient_id || !doctor_id)
        return res.status(422).json({ success: false, message: "appointment_id, patient_id, and doctor_id are required." });

    if (!["VERIFIED", "REJECTED"].includes(status))
        return res.status(422).json({ success: false, message: "status must be VERIFIED or REJECTED." });

    if (status === "VERIFIED" && (!recommended_diet || !String(recommended_diet).trim()))
        return res.status(422).json({ success: false, message: "recommended_diet is required when verifying." });

    /* ── 2. Server-side authorization ── */
    const auth = await authorizeAppointmentDoctor(pool, appointment_id, patient_id, doctor_id);
    if (!auth.ok)
        return res.status(403).json({ success: false, message: auth.reason });

    try {
        const visitId    = await resolveVisitId(pool, appointment_id);
        const isVerified = status === "VERIFIED";

        /* ── 3. Idempotency — only for VERIFIED rows ── */
        if (isVerified) {
            const dup = await pool.query(`
                SELECT id, recommendation_date, verified_at
                FROM diet_recommendations
                WHERE appointment_id      = $1
                  AND patient_id          = $2
                  AND doctor_id           = $3
                  AND verification_status = 'VERIFIED'
                  AND recommended_diet    = $4
                  AND COALESCE(recommended_food, '') = COALESCE($5, '')
                  AND COALESCE(meal_type, '')        = COALESCE($6, '')
                ORDER BY id DESC LIMIT 1
            `, [appointment_id, patient_id, doctor_id,
                recommended_diet,
                recommended_food || null,
                meal_type        || null]);

            if (dup.rows.length) {
                return res.json({
                    success:   true,
                    duplicate: true,
                    id:        dup.rows[0].id,
                    message:   "This diet recommendation was already verified and saved."
                });
            }
        }

        /* ── 4. Insert — always a new row, never an UPDATE ── */
        const result = await pool.query(`
            INSERT INTO diet_recommendations
                (patient_id, doctor_id, visit_id, appointment_id,
                 recommended_diet, recommended_food, meal_type, doctor_notes,
                 verification_status, verified_at, rejected_at)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9,
                    $10, $11)
            RETURNING id, verification_status, verified_at, rejected_at,
                      recommendation_date
        `, [
            patient_id,
            doctor_id,
            visitId,
            appointment_id,
            isVerified ? String(recommended_diet).trim() : (recommended_diet || null),
            recommended_food || null,
            meal_type        || null,
            doctor_notes     || null,
            status,
            isVerified ? new Date() : null,   /* verified_at  */
            isVerified ? null : new Date()    /* rejected_at  */
        ]);

        const row = result.rows[0];
        return res.status(201).json({
            success:     true,
            duplicate:   false,
            id:          row.id,
            status:      row.verification_status,
            verified_at: row.verified_at,
            rejected_at: row.rejected_at,
            message: isVerified
                ? "Diet recommendation verified and saved to the patient's medical record."
                : "Diet recommendation rejected and recorded for audit."
        });

    } catch (err) {
        console.error("DIET REVIEW ERROR:", err.message);
        return res.status(500).json({ success: false, message: "Unable to save the diet recommendation." });
    }

});

/* =====================================================
   PATIENT OWNERSHIP GUARD
   Verifies that:
     1. patientId exists and has role = 'patient'
     2. requesterId (from query string) matches patientId
   Returns { ok, status, message } — never throws.
===================================================== */
async function guardPatientOwnership(pool, patientId, requesterId) {
    if (!requesterId || String(requesterId) !== String(patientId))
        return { ok: false, status: 403, message: "Access denied." };

    const r = await pool.query(
        `SELECT id FROM users WHERE id = $1 AND role = 'patient' LIMIT 1`,
        [patientId]
    ).catch(() => ({ rows: [] }));

    if (!r.rows.length)
        return { ok: false, status: 404, message: "Patient not found." };

    return { ok: true };
}

/* =====================================================
   GET /api/diet/history/:patientId
   Returns every VERIFIED recommendation for the patient,
   newest first. Rejected / pending rows are never returned.
   Each visit's recommendation is a separate row — history
   is never overwritten.
   Query param: requesterId — must equal patientId.
===================================================== */
router.get("/history/:patientId", async (req, res) => {

    const pool = req.app.locals.pool;
    const guard = await guardPatientOwnership(pool, req.params.patientId, req.query.requesterId);
    if (!guard.ok) return res.status(guard.status).json({ success: false, message: guard.message });

    try {
        const result = await pool.query(`
            SELECT
                dr.id,
                dr.patient_id,
                dr.doctor_id,
                dr.visit_id,
                dr.appointment_id,
                dr.recommended_diet,
                dr.recommended_food,
                dr.meal_type,
                dr.recommendation_date,
                dr.verification_status,
                dr.verified_at,
                dr.doctor_notes,
                u.name          AS doctor_name,
                d.specialisation AS doctor_specialisation
            FROM diet_recommendations dr
            LEFT JOIN users   u ON u.id = dr.doctor_id
            LEFT JOIN doctors d ON d.user_id = dr.doctor_id
            WHERE dr.patient_id         = $1
              AND dr.verification_status = 'VERIFIED'
            ORDER BY COALESCE(dr.verified_at, dr.recommendation_date) DESC
        `, [req.params.patientId]);

        return res.json({ success: true, recommendations: result.rows });

    } catch (err) {
        console.error("DIET HISTORY ERROR:", err.message);
        return res.status(500).json({ success: false, message: "Unable to load diet recommendation history." });
    }

});

/* =====================================================
   GET /api/diet/latest/:patientId
   Returns the single most recent VERIFIED recommendation.
   Unverified / rejected rows are never returned.
   Query param: requesterId — must equal patientId.
===================================================== */
router.get("/latest/:patientId", async (req, res) => {

    const pool = req.app.locals.pool;
    const guard = await guardPatientOwnership(pool, req.params.patientId, req.query.requesterId);
    if (!guard.ok) return res.status(guard.status).json({ success: false, message: guard.message });

    try {
        const result = await pool.query(`
            SELECT
                dr.id,
                dr.patient_id,
                dr.doctor_id,
                dr.visit_id,
                dr.appointment_id,
                dr.recommended_diet,
                dr.recommended_food,
                dr.meal_type,
                dr.recommendation_date,
                dr.verification_status,
                dr.verified_at,
                dr.doctor_notes,
                u.name          AS doctor_name,
                d.specialisation AS doctor_specialisation
            FROM diet_recommendations dr
            LEFT JOIN users   u ON u.id = dr.doctor_id
            LEFT JOIN doctors d ON d.user_id = dr.doctor_id
            WHERE dr.patient_id         = $1
              AND dr.verification_status = 'VERIFIED'
            ORDER BY COALESCE(dr.verified_at, dr.recommendation_date) DESC
            LIMIT 1
        `, [req.params.patientId]);

        return res.json({
            success:        true,
            recommendation: result.rows[0] ?? null
        });

    } catch (err) {
        console.error("DIET LATEST ERROR:", err.message);
        return res.status(500).json({ success: false, message: "Unable to load the diet recommendation." });
    }

});

/* =====================================================
   GET /api/diet/appointment/:appointmentId
   Returns all recommendations (any status) for a single
   appointment. Used by the doctor's consultation view to
   show what was generated and what was decided.
===================================================== */
router.get("/appointment/:appointmentId", async (req, res) => {

    const pool = req.app.locals.pool;

    try {
        const result = await pool.query(`
            SELECT
                dr.id,
                dr.patient_id,
                dr.doctor_id,
                dr.visit_id,
                dr.recommended_diet,
                dr.recommended_food,
                dr.meal_type,
                dr.recommendation_date,
                dr.verification_status,
                dr.verified_at,
                dr.rejected_at,
                dr.doctor_notes,
                u.name AS doctor_name
            FROM diet_recommendations dr
            LEFT JOIN users u ON u.id = dr.doctor_id
            WHERE dr.appointment_id = $1
            ORDER BY dr.id DESC
        `, [req.params.appointmentId]);

        return res.json({ success: true, recommendations: result.rows });

    } catch (err) {
        console.error("DIET APPOINTMENT FETCH ERROR:", err.message);
        return res.status(500).json({ success: false, message: "Unable to load recommendations for this appointment." });
    }

});

/* =====================================================
   SEVEN-DAY PLAN  —  POST /api/diet/generate
   -----------------------------------------------------
   Generates a complete seven-day meal plan by:
     1. validating the request,
     2. authorizing the doctor against the database,
     3. loading the patient's chart from PostgreSQL,
     4. calling the separate Python plan service (:5052),
     5. returning the structured plan.

   NOTHING is written to the database here. The generated
   plan is NOT approved. A doctor must still review it and
   POST /api/diet/review to record VERIFIED / REJECTED.
   No existing route or response is modified.

   The patient_id sent by the frontend is never trusted on
   its own: it must match a real patient, and the doctor
   must be linked to that patient by an appointment in the
   database (the supplied appointment, when present, must
   belong to both).
   ===================================================== */

/* ---- small value helpers ---------------------------- */

function _hasValue(value) {
    if (value === undefined || value === null) return false;
    if (typeof value === "string") return value.trim() !== "";
    if (typeof value === "number") return Number.isFinite(value);
    if (Array.isArray(value)) return value.length > 0;
    return true;
}

/* Each picker receives a priority chain of [value, sourceName] pairs
   and returns the first usable value together with where it came from. */
function pickNumeric(chain) {
    for (const [value, source] of chain) {
        if (!_hasValue(value)) continue;
        const n = Number(value);
        if (Number.isFinite(n)) return { value: n, source };
    }
    return { value: null, source: null };
}

function pickText(chain) {
    for (const [value, source] of chain) {
        if (!_hasValue(value)) continue;
        const text = String(value).trim();
        if (!text || text.toLowerCase() === "none") continue;
        return { value: text, source };
    }
    return { value: null, source: null };
}

function normaliseYesNo(value) {
    if (typeof value === "boolean") return value ? "Yes" : "No";
    const s = String(value == null ? "" : value).trim().toLowerCase();
    if (["yes", "y", "true", "1"].includes(s)) return "Yes";
    if (["no", "n", "false", "0"].includes(s)) return "No";
    return null;
}

function normaliseGender(value) {
    const s = String(value == null ? "" : value).trim().toLowerCase();
    if (/^m(ale)?$/.test(s)) return "Male";
    if (/^f(emale)?$/.test(s)) return "Female";
    return null;
}

function normaliseActivity(value) {
    const s = String(value == null ? "" : value).trim().toLowerCase();
    if (!s) return null;
    if (/^low$/.test(s)) return "Low";
    if (/^moderate$/.test(s)) return "Moderate";
    if (/^high$/.test(s)) return "High";
    if (/low|sedentary|light|inactive/.test(s)) return "Low";
    if (/high|vigorous|intense|very active/.test(s)) return "High";
    if (/moderate|medium|active/.test(s)) return "Moderate";
    return null;
}

function normaliseDietPreference(value) {
    const s = String(value == null ? "" : value).trim().toLowerCase();
    if (!s) return null;
    if (/vegan|plant.?based/.test(s)) return "Vegan";
    if (/non.?\s?veg|omnivore|mixed/.test(s)) return "Non-Vegetarian";
    if (/vegetarian|\bveg\b/.test(s)) return "Vegetarian";
    return null;
}

function normaliseGoal(value) {
    const s = String(value == null ? "" : value).trim().toLowerCase().replace(/[\s-]+/g, "_");
    const map = {
        weight_loss:       "Weight_Loss",
        weight_maintenance: "Weight_Maintenance",
        muscle_gain:       "Muscle_Gain",
        healthy_lifestyle: "Healthy_Lifestyle"
    };
    return map[s] || null;
}

/* "7-8" / "Less than 5" / "More than 8" / "7" -> hours */
function sleepHoursFrom(value) {
    const s = String(value == null ? "" : value).replace(/\s+/g, " ").trim().toLowerCase();
    if (!s) return null;
    if (/less than|<|under|fewer/.test(s)) return 5;
    if (/more than|>|over|above/.test(s)) return 9;
    const range = s.match(/(\d+)\s*[-–—]\s*(\d+)/);
    if (range) return (Number(range[1]) + Number(range[2])) / 2;
    const n = parseFloat(s);
    return Number.isFinite(n) && n > 0 && n <= 24 ? n : null;
}

/* ---- request validation ----------------------------- */

const GENERATE_NUMERIC_FIELDS = [
    "age", "height_cm", "weight_kg", "bmi",
    "daily_steps", "exercise_hours", "sleep_hours", "water_intake_liters",
    "fasting_glucose", "hba1c",
    "systolic_bp", "diastolic_bp",
    "total_cholesterol", "ldl", "hdl", "triglycerides",
    "daily_calorie_target"
];

const GENERATE_YES_NO_FIELDS = [
    "diabetes", "hypertension", "cardiovascular_disease"
];

const GENERATE_ENUM_FIELDS = [
    "gender", "activity_level", "diet_preference", "goal"
];

const GENERATE_TEXT_FIELDS = [
    "medical_history", "symptoms", "allergies",
    "dietary_restrictions", "preferred_cuisine"
];

/* Read the optional "consultation" overrides (live values the doctor
   just entered). Returns { values, errors }. Unknown keys are ignored
   so the caller cannot smuggle database-owned fields into the model. */
function readConsultation(source) {
    const values = {};
    const errors = [];

    if (!source || typeof source !== "object" || Array.isArray(source))
        return { values, errors };

    for (const field of GENERATE_NUMERIC_FIELDS) {
        if (!_hasValue(source[field])) continue;
        const n = Number(source[field]);
        if (!Number.isFinite(n)) {
            errors.push(`'${field}' must be a number.`);
            continue;
        }
        values[field] = n;
    }

    for (const field of GENERATE_YES_NO_FIELDS) {
        if (!_hasValue(source[field])) continue;
        const yn = normaliseYesNo(source[field]);
        if (!yn) errors.push(`'${field}' must be Yes or No.`);
        else values[field] = yn;
    }

    for (const field of GENERATE_TEXT_FIELDS) {
        if (!_hasValue(source[field])) continue;
        const text = String(source[field]).trim();
        if (text) values[field] = text;
    }

    for (const field of GENERATE_ENUM_FIELDS) {
        if (!_hasValue(source[field])) continue;
        const text = String(source[field]).trim();
        if (text) values[field] = text;
    }

    /* Enumerated values are normalised now so an explicit but invalid
       value fails fast instead of being silently replaced later. */
    if (values.gender !== undefined && !normaliseGender(values.gender))
        errors.push("'gender' must be Male or Female.");
    if (values.activity_level !== undefined && !normaliseActivity(values.activity_level))
        errors.push("'activity_level' must be Low, Moderate or High.");
    if (values.diet_preference !== undefined && !normaliseDietPreference(values.diet_preference))
        errors.push("'diet_preference' must be Vegetarian, Non-Vegetarian or Vegan.");
    if (values.goal !== undefined && !normaliseGoal(values.goal))
        errors.push("'goal' must be Weight_Loss, Weight_Maintenance, Muscle_Gain or Healthy_Lifestyle.");

    return { values, errors };
}

function toPositiveInt(value) {
    if (!_hasValue(value)) return null;
    const n = Number(value);
    return Number.isInteger(n) && n > 0 ? n : null;
}

/* ---- authorization ---------------------------------- */

/* Confirms, against the database only:
     1. the doctor exists, is role='doctor' and is approved;
     2. the patient exists and is role='patient';
     3. an appointment links them, and — when appointment_id is
        supplied — that appointment belongs to both.
   Returns { ok, status, message, doctor, patient, appointment }. */
async function authorizeDoctorForPatient(pool, { doctorId, patientId, appointmentId }) {

    const docRes = await pool.query(
        `SELECT u.id, u.name, u.role, u.approved
         FROM users u
         WHERE u.id = $1`,
        [doctorId]
    );
    if (!docRes.rows.length)
        return { ok: false, status: 404, message: "Doctor not found." };

    const doctor = docRes.rows[0];
    if (doctor.role !== "doctor")
        return { ok: false, status: 403, message: "Only a doctor can generate a diet plan." };
    if (doctor.approved !== true)
        return { ok: false, status: 403, message: "This doctor account is not approved." };

    const patRes = await pool.query(
        `SELECT id, name FROM users WHERE id = $1 AND role = 'patient'`,
        [patientId]
    );
    if (!patRes.rows.length)
        return { ok: false, status: 404, message: "Patient not found." };

    const pat = patRes.rows[0];

    let appointment;
    if (appointmentId) {
        const apptRes = await pool.query(
            `SELECT id, patient_id, doctor_id, status, symptoms, appointment_date
             FROM appointments
             WHERE id = $1`,
            [appointmentId]
        );
        if (!apptRes.rows.length)
            return { ok: false, status: 404, message: "Appointment not found." };

        appointment = apptRes.rows[0];

        if (Number(appointment.patient_id) !== Number(patientId))
            return { ok: false, status: 403, message: "This appointment does not belong to the selected patient." };
        if (Number(appointment.doctor_id) !== Number(doctorId))
            return { ok: false, status: 403, message: "You are not the treating doctor for this appointment." };
    } else {
        /* No appointment supplied — require an existing doctor/patient
           relationship. A patient id on its own is never enough. */
        const apptRes = await pool.query(
            `SELECT id, patient_id, doctor_id, status, symptoms, appointment_date
             FROM appointments
             WHERE patient_id = $1 AND doctor_id = $2
             ORDER BY appointment_date DESC NULLS LAST, id DESC
             LIMIT 1`,
            [patientId, doctorId]
        );
        if (!apptRes.rows.length)
            return { ok: false, status: 403, message: "No appointment links this doctor to the selected patient." };

        appointment = apptRes.rows[0];
    }

    return {
        ok: true,
        doctor: { id: doctor.id, name: doctor.name },
        patient: { id: pat.id, name: pat.name },
        appointment
    };
}

/* ---- patient chart from PostgreSQL ------------------ */

async function loadPatientChart(pool, { patientId, appointmentId }) {
    const chart = {
        profile: null,
        visit: null,
        dataset: null,
        lifestyle: null,
        medicalHistory: null
    };

    const profileRes = await pool.query(
        `SELECT u.id AS user_id, u.name, u.age AS user_age, u.gender AS user_gender,
                p.patient_age, p.patient_gender, p.weight, p.allergies, p.blood_group
         FROM users u
         LEFT JOIN LATERAL (
             SELECT p.age AS patient_age, p.gender AS patient_gender,
                    p.weight, p.allergies, p.blood_group
             FROM patients p
             WHERE p.user_id = u.id
             ORDER BY p.id DESC
             LIMIT 1
         ) p ON TRUE
         WHERE u.id = $1`,
        [patientId]
    );
    if (!profileRes.rows.length)
        return null;
    chart.profile = profileRes.rows[0];

    /* Vitals: the visit for this appointment first, then the patient's
       most recent visit so a plan is still possible after a rebooking. */
    if (appointmentId) {
        const visitRes = await pool.query(
            `SELECT * FROM patient_visits
             WHERE appointment_id = $1 AND patient_id = $2
             ORDER BY created_at DESC NULLS LAST, id DESC
             LIMIT 1`,
            [appointmentId, patientId]
        ).catch(() => ({ rows: [] }));
        if (visitRes.rows.length) chart.visit = visitRes.rows[0];
    }
    if (!chart.visit) {
        const visitRes = await pool.query(
            `SELECT * FROM patient_visits
             WHERE patient_id = $1
             ORDER BY created_at DESC NULLS LAST, id DESC
             LIMIT 1`,
            [patientId]
        ).catch(() => ({ rows: [] }));
        if (visitRes.rows.length) chart.visit = visitRes.rows[0];
    }

    /* Consultation dataset (vitals + lifestyle + medical history + labs) */
    const datasetRes = appointmentId
        ? await pool.query(
            `SELECT dataset FROM consultation_datasets
             WHERE appointment_id = $1 AND patient_id = $2
             ORDER BY id DESC LIMIT 1`,
            [appointmentId, patientId]
        ).catch(() => ({ rows: [] }))
        : await pool.query(
            `SELECT dataset FROM consultation_datasets
             WHERE patient_id = $1
             ORDER BY id DESC LIMIT 1`,
            [patientId]
        ).catch(() => ({ rows: [] }));
    if (datasetRes.rows.length) chart.dataset = datasetRes.rows[0].dataset || null;

    const lifestyleRes = await pool.query(
        `SELECT * FROM patient_lifestyle
         WHERE user_id = $1
         ORDER BY updated_at DESC NULLS LAST, id DESC
         LIMIT 1`,
        [patientId]
    ).catch(() => ({ rows: [] }));
    if (lifestyleRes.rows.length) chart.lifestyle = lifestyleRes.rows[0];

    const medHistRes = await pool.query(
        `SELECT * FROM patient_medical_history
         WHERE user_id = $1
         ORDER BY updated_at DESC NULLS LAST, id DESC
         LIMIT 1`,
        [patientId]
    ).catch(() => ({ rows: [] }));
    if (medHistRes.rows.length) chart.medicalHistory = medHistRes.rows[0];

    return chart;
}

/* ---- merge DB chart + consultation overrides -------- */

function buildPlanInput({ chart, consultation, appointment }) {
    const dataset      = chart.dataset || {};
    const info         = dataset.patient_information || {};
    const dsLifestyle  = info.lifestyle || {};
    const dsVitals     = dataset.vitals || {};
    const dsBp         = dsVitals.blood_pressure || {};
    const dsMh         = dataset.medical_history || {};
    const dsFamily     = dsMh.family_history || {};
    const dsLabs       = dataset.lab_results || {};
    const visit        = chart.visit || {};
    const profile      = chart.profile || {};
    const lifestyle    = chart.lifestyle || {};
    const medhist      = chart.medicalHistory || {};

    /* --- demographics --- */
    const age = pickNumeric([
        [consultation.age, "consultation"],
        [info.age, "consultation_dataset"],
        [profile.patient_age, "patients"],
        [profile.user_age, "users"]
    ]);
    const genderPick = pickText([
        [consultation.gender, "consultation"],
        [info.gender, "consultation_dataset"],
        [profile.patient_gender, "patients"],
        [profile.user_gender, "users"]
    ]);
    const gender = {
        value: normaliseGender(genderPick.value),
        source: genderPick.source
    };

    /* --- body measurements --- */
    const height = pickNumeric([
        [consultation.height_cm, "consultation"],
        [dsVitals.height_cm, "consultation_dataset"],
        [visit.height_cm, "patient_visits"]
    ]);
    const weight = pickNumeric([
        [consultation.weight_kg, "consultation"],
        [dsVitals.weight_kg, "consultation_dataset"],
        [visit.weight_kg, "patient_visits"],
        [profile.weight, "patients"]
    ]);

    const givenBmi = pickNumeric([
        [consultation.bmi, "consultation"]
    ]);
    const storedBmi = pickNumeric([
        [dsVitals.bmi, "consultation_dataset"],
        [visit.bmi, "patient_visits"]
    ]);
    /* An explicitly supplied BMI wins. Otherwise always recompute from the
       resolved height/weight so a live measurement correction is not paired
       with a stale stored BMI. The stored value is only a last resort. */
    const bmi = givenBmi.value !== null
        ? givenBmi
        : (height.value !== null && weight.value !== null && height.value > 0
            ? {
                value: Number((weight.value / ((height.value / 100) ** 2)).toFixed(1)),
                source: "computed"
            }
            : storedBmi);

    /* --- vitals --- */
    const systolic = pickNumeric([
        [consultation.systolic_bp, "consultation"],
        [dsBp.systolic, "consultation_dataset"],
        [visit.bp_systolic, "patient_visits"]
    ]);
    const diastolic = pickNumeric([
        [consultation.diastolic_bp, "consultation"],
        [dsBp.diastolic, "consultation_dataset"],
        [visit.bp_diastolic, "patient_visits"]
    ]);
    const glucose = pickNumeric([
        [consultation.fasting_glucose, "consultation"],
        [visit.blood_sugar_random, "patient_visits"],
        [dsVitals.blood_sugar_random, "consultation_dataset"]
    ]);

    /* --- labs --- */
    const hba1c = pickNumeric([
        [consultation.hba1c, "consultation"],
        [dsLabs.hba1c, "consultation_dataset"]
    ]);
    const totalCholesterol = pickNumeric([
        [consultation.total_cholesterol, "consultation"],
        [dsLabs.total_cholesterol, "consultation_dataset"],
        [dsLabs.total_cholesterol_mg_dl, "consultation_dataset"]
    ]);
    const ldl = pickNumeric([
        [consultation.ldl, "consultation"],
        [dsLabs.ldl, "consultation_dataset"],
        [dsLabs.ldl_mg_dl, "consultation_dataset"]
    ]);
    const hdl = pickNumeric([
        [consultation.hdl, "consultation"],
        [dsLabs.hdl, "consultation_dataset"],
        [dsLabs.hdl_mg_dl, "consultation_dataset"]
    ]);
    const triglycerides = pickNumeric([
        [consultation.triglycerides, "consultation"],
        [dsLabs.triglycerides, "consultation_dataset"],
        [dsLabs.triglycerides_mg_dl, "consultation_dataset"]
    ]);

    /* --- required model inputs --- */
    const errors = [];
    if (age.value === null)
        errors.push("Patient age is missing. Record it in the patient profile or send 'consultation.age'.");
    if (gender.value === null)
        errors.push("Patient gender is missing. Record it in the patient profile or send 'consultation.gender'.");
    if (height.value === null)
        errors.push("Patient height is missing. Record it in Patient Vitals for this visit or send 'consultation.height_cm'.");
    if (weight.value === null)
        errors.push("Patient weight is missing. Record it in Patient Vitals for this visit or send 'consultation.weight_kg'.");

    /* --- lifestyle --- */
    const activityGiven = pickText([
        [consultation.activity_level, "consultation"],
        [dsLifestyle.physical_activity, "consultation_dataset"],
        [lifestyle.physical_activity, "patient_lifestyle"]
    ]);
    const activity = normaliseActivity(activityGiven.value);

    const dietGiven = pickText([
        [consultation.diet_preference, "consultation"],
        [dsLifestyle.diet_quality, "consultation_dataset"],
        [dsLifestyle.diet, "consultation_dataset"],
        [lifestyle.diet, "patient_lifestyle"],
        [info.dietary_restrictions, "consultation_dataset"]
    ]);
    const dietPreference = normaliseDietPreference(dietGiven.value);

    const goalGiven = pickText([[consultation.goal, "consultation"]]);
    const goal = normaliseGoal(goalGiven.value);

    const sleep = pickNumeric([
        [consultation.sleep_hours, "consultation"],
        [sleepHoursFrom(dsLifestyle.sleep_hours), "consultation_dataset"],
        [sleepHoursFrom(lifestyle.sleep_hours), "patient_lifestyle"]
    ]);
    const steps = pickNumeric([[consultation.daily_steps, "consultation"]]);
    const water = pickNumeric([[consultation.water_intake_liters, "consultation"]]);
    const exercise = pickNumeric([[consultation.exercise_hours, "consultation"]]);
    const calorieTarget = pickNumeric([[consultation.daily_calorie_target, "consultation"]]);

    /* --- allergies / history / symptoms / restrictions --- */
    const allergies = pickText([
        [consultation.allergies, "consultation"],
        [profile.allergies, "patients"],
        [medhist.allergy_details, "patient_medical_history"],
        [
            Array.isArray(info.allergies)
                ? info.allergies.filter(a => a && String(a).trim().toLowerCase() !== "none").join(", ")
                : info.allergies,
            "consultation_dataset"
        ]
    ]);
    const medicalHistory = pickText([
        [consultation.medical_history, "consultation"],
        [
            Array.isArray(dsMh.existing_diseases)
                ? dsMh.existing_diseases.join(", ")
                : dsMh.existing_diseases,
            "consultation_dataset"
        ],
        [medhist.existing_conditions, "patient_medical_history"]
    ]);
    const symptoms = pickText([
        [consultation.symptoms, "consultation"],
        [dataset.symptoms, "consultation_dataset"],
        [appointment && appointment.symptoms, "appointments"]
    ]);
    const restrictions = pickText([
        [consultation.dietary_restrictions, "consultation"],
        [info.dietary_restrictions, "consultation_dataset"]
    ]);
    const cuisine = pickText([[consultation.preferred_cuisine, "consultation"]]);

    /* --- health flags: explicit override, otherwise derived from the
           chart using the same rules as the consultation screen --- */
    const conditionText = [
        Array.isArray(dsMh.existing_diseases) ? dsMh.existing_diseases.join(" ") : dsMh.existing_diseases,
        medhist.existing_conditions,
        consultation.medical_history
    ]
        .filter(v => v && String(v).trim() && String(v).trim().toLowerCase() !== "none")
        .join(" ")
        .toLowerCase();

    const derivedDiabetes =
        (glucose.value !== null && glucose.value >= 180) ||
        dsFamily.diabetes === true ||
        /diabet|blood sugar|high sugar/.test(conditionText);

    const derivedHypertension =
        (systolic.value !== null && systolic.value >= 140) ||
        (diastolic.value !== null && diastolic.value >= 90) ||
        dsFamily.hypertension === true ||
        /hypertens|high blood pressure/.test(conditionText);

    const derivedCvd =
        dsFamily.heart_disease === true ||
        /heart|cardio/.test(conditionText);

    const diabetes = consultation.diabetes !== undefined
        ? consultation.diabetes
        : (derivedDiabetes ? "Yes" : "No");
    const hypertension = consultation.hypertension !== undefined
        ? consultation.hypertension
        : (derivedHypertension ? "Yes" : "No");
    const cardiovascular = consultation.cardiovascular_disease !== undefined
        ? consultation.cardiovascular_disease
        : (derivedCvd ? "Yes" : "No");

    /* --- assemble the Python service input --- */
    const payload = {
        age:                    age.value,
        gender:                 gender.value,
        height_cm:              height.value,
        weight_kg:              weight.value,
        activity_level:         activity || "Moderate",
        diet_preference:        dietPreference || "Non-Vegetarian",
        diabetes,
        hypertension,
        cardiovascular_disease: cardiovascular,
        goal:                   goal || "Healthy_Lifestyle"
    };

    const optionalNumbers = [
        ["bmi", bmi],
        ["fasting_glucose", glucose],
        ["systolic_bp", systolic],
        ["diastolic_bp", diastolic],
        ["hba1c", hba1c],
        ["total_cholesterol", totalCholesterol],
        ["ldl", ldl],
        ["hdl", hdl],
        ["triglycerides", triglycerides],
        ["sleep_hours", sleep],
        ["daily_steps", steps],
        ["water_intake_liters", water],
        ["exercise_hours", exercise],
        ["daily_calorie_target", calorieTarget]
    ];
    for (const [key, pick] of optionalNumbers) {
        if (pick.value !== null) payload[key] = pick.value;
    }

    if (allergies.value) payload.allergies = allergies.value;
    if (medicalHistory.value) payload.medical_history = medicalHistory.value;
    if (symptoms.value) payload.symptoms = symptoms.value.replace(/\s*,\s*/g, ", ");
    if (restrictions.value) payload.dietary_restrictions = restrictions.value;
    if (cuisine.value) payload.preferred_cuisine = cuisine.value;

    /* Provenance, so the caller can see which value came from where. */
    const sources = {
        age: age.source,
        gender: gender.source,
        height_cm: height.source,
        weight_kg: weight.source,
        bmi: bmi.source,
        systolic_bp: systolic.source,
        diastolic_bp: diastolic.source,
        fasting_glucose: glucose.source,
        hba1c: hba1c.source,
        total_cholesterol: totalCholesterol.source,
        ldl: ldl.source,
        hdl: hdl.source,
        triglycerides: triglycerides.source,
        activity_level: activity ? activityGiven.source : "default",
        diet_preference: dietPreference ? dietGiven.source : "default",
        goal: goal ? goalGiven.source : "default",
        sleep_hours: sleep.source,
        diabetes: consultation.diabetes !== undefined ? "consultation" : (derivedDiabetes ? "derived" : "default"),
        hypertension: consultation.hypertension !== undefined ? "consultation" : (derivedHypertension ? "derived" : "default"),
        cardiovascular_disease: consultation.cardiovascular_disease !== undefined ? "consultation" : (derivedCvd ? "derived" : "default"),
        allergies: allergies.source,
        medical_history: medicalHistory.source,
        symptoms: symptoms.source,
        dietary_restrictions: restrictions.source
    };

    return { payload, errors, sources };
}

/* =====================================================
   SEVEN-DAY PLAN CONTRACT GUARD
   The Python service is the only producer of plan content. Before a
   plan is stored, confirm it is a complete 7-day / 5-slot plan so a
   malformed response can never become a reviewed medical record.
===================================================== */
const DIET_PLAN_SLOT_KEYS = ["breakfast", "morning_snack", "lunch", "evening_snack", "dinner"];

function validateGeneratedPlan(plan) {
    const errors = [];

    if (!plan || typeof plan !== "object" || Array.isArray(plan)) {
        return ["plan must be an object."];
    }

    const days = Array.isArray(plan.days) ? plan.days : null;
    if (!days) return ["plan.days must be an array."];
    if (days.length !== 7) errors.push("plan.days must contain exactly 7 days.");

    const seenDays = new Set();

    days.forEach((day, index) => {
        const at = `plan.days[${index}]`;

        if (!day || typeof day !== "object" || Array.isArray(day)) {
            errors.push(`${at} must be an object.`);
            return;
        }

        const dayNumber = Number(day.day);
        if (!Number.isInteger(dayNumber) || dayNumber < 1 || dayNumber > 7)
            errors.push(`${at}.day must be an integer from 1 to 7.`);
        else if (seenDays.has(dayNumber))
            errors.push(`${at}.day ${dayNumber} is duplicated.`);
        else
            seenDays.add(dayNumber);

        const meals = Array.isArray(day.meals) ? day.meals : null;
        if (!meals) {
            errors.push(`${at}.meals must be an array.`);
            return;
        }
        if (meals.length !== DIET_PLAN_SLOT_KEYS.length)
            errors.push(`${at}.meals must contain exactly ${DIET_PLAN_SLOT_KEYS.length} meal slots.`);

        const slots = meals.map(meal => String((meal && meal.slot) || "").trim().toLowerCase());
        for (const slot of DIET_PLAN_SLOT_KEYS) {
            if (!slots.includes(slot))
                errors.push(`${at}.meals is missing the "${slot}" slot.`);
        }

        meals.forEach((meal, mealIndex) => {
            const mealAt = `${at}.meals[${mealIndex}]`;
            if (!meal || typeof meal !== "object" || Array.isArray(meal)) {
                errors.push(`${mealAt} must be an object.`);
                return;
            }
            if (!String(meal.slot || "").trim())
                errors.push(`${mealAt}.slot is required.`);
            if (!Array.isArray(meal.items)) {
                errors.push(`${mealAt}.items must be an array.`);
                return;
            }
            meal.items.forEach((item, itemIndex) => {
                if (!item || typeof item !== "object" || !String(item.food_name || "").trim())
                    errors.push(`${mealAt}.items[${itemIndex}].food_name is required.`);
            });
        });
    });

    return errors;
}

/* ---- route ------------------------------------------ */

router.post("/generate", async (req, res) => {

    const pool = req.app.locals.pool;
    const body = req.body || {};

    /* ── 1. Request validation ── */
    const doctorId      = toPositiveInt(body.doctor_id ?? body.doctorId);
    const patientId     = toPositiveInt(body.patient_id ?? body.patientId);
    const appointmentRaw = body.appointment_id ?? body.appointmentId;
    const appointmentId = _hasValue(appointmentRaw) ? toPositiveInt(appointmentRaw) : null;

    const errors = [];
    if (!doctorId)  errors.push("'doctor_id' is required and must be a positive integer.");
    if (!patientId) errors.push("'patient_id' is required and must be a positive integer.");
    if (_hasValue(appointmentRaw) && !appointmentId)
        errors.push("'appointment_id' must be a positive integer when supplied.");

    /* Consultation values may be sent at the top level or nested
       under "consultation"; explicit nested values win. */
    const flatConsult   = readConsultation(body);
    const nestedConsult = readConsultation(body.consultation);
    errors.push(...flatConsult.errors, ...nestedConsult.errors);

    const consultation = { ...flatConsult.values, ...nestedConsult.values };

    if (errors.length)
        return res.status(422).json({ success: false, message: "Validation failed.", errors });

    try {
        /* ── 2. Server-side authorization (patient id is never trusted) ── */
        const auth = await authorizeDoctorForPatient(pool, {
            doctorId,
            patientId,
            appointmentId
        });
        if (!auth.ok)
            return res.status(auth.status).json({ success: false, message: auth.message });

        /* ── 3. Patient data from PostgreSQL ── */
        const chart = await loadPatientChart(pool, {
            patientId,
            appointmentId: auth.appointment.id
        });
        if (!chart)
            return res.status(404).json({ success: false, message: "Patient not found." });

        const built = buildPlanInput({
            chart,
            consultation,
            appointment: auth.appointment
        });

        if (built.errors.length)
            return res.status(422).json({
                success: false,
                message: "Consultation data is incomplete.",
                errors: built.errors,
                data_sources: built.sources
            });

        /* ── 4. Validate the consultation visit before generating ──
           The plan must be tied to a visit that belongs to this exact
           patient, doctor and appointment. Never trust a client visit id. */
        const visit = await resolveValidatedVisit(
            pool,
            auth.appointment.id,
            auth.patient.id,
            auth.doctor.id
        );
        if (!visit.ok)
            return res.status(visit.status).json({ success: false, message: visit.message });

        /* ── 5. Call the Python seven-day plan service ── */
        let planResult;
        try {
            planResult = await dietPlanAiService.generatePlan(built.payload);
        } catch (err) {
            if (err instanceof dietPlanAiService.DietPlanServiceError) {
                console.error("DIET GENERATE SERVICE ERROR:", err.message);
                return res.status(err.status).json({
                    success: false,
                    message: err.message,
                    errors: err.details,
                    missing_files: err.missingFiles || undefined
                });
            }
            throw err;
        }

        /* ── 6. Contract guard — never store a malformed plan ── */
        const planErrors = validateGeneratedPlan(planResult.plan);
        if (planErrors.length) {
            console.error("DIET GENERATE INVALID PLAN:", planErrors);
            return res.status(502).json({
                success: false,
                message: "The diet plan service returned an incomplete plan. Nothing was stored.",
                errors: planErrors
            });
        }

        /* ── 7. Store the plan as an unapproved draft ──
           PENDING is not approved and is never returned by approved-history
           queries. The patient / doctor / appointment / visit association is
           taken from server-side authorization above — never from the
           request body. */
        const visitId = visit.visitId;
        const stored = await pool.query(`
            INSERT INTO diet_plans
                (patient_id, doctor_id, visit_id, appointment_id,
                 plan, model_prediction, patient_context,
                 excluded_foods, warnings,
                 verification_status)
            VALUES ($1, $2, $3, $4, $5::jsonb, $6::jsonb, $7::jsonb, $8::jsonb, $9::jsonb, 'PENDING')
            RETURNING id, verification_status, created_at
        `, [
            auth.patient.id,
            auth.doctor.id,
            visitId,
            auth.appointment.id,
            JSON.stringify(planResult.plan),
            JSON.stringify(planResult.model_prediction || null),
            JSON.stringify(planResult.patient || null),
            JSON.stringify(planResult.excluded_foods || []),
            JSON.stringify(planResult.warnings || [])
        ]);

        const draft = stored.rows[0];

        /* ── 8. Respond. The draft is NOT approved and NOT in history. ── */
        return res.json({
            success: true,
            saved: false,
            draft_saved: true,
            review_required: true,
            plan_id: draft.id,
            status: draft.verification_status,
            created_at: draft.created_at,
            message:
                "Seven-day diet plan generated and stored as a PENDING draft. " +
                "It is not part of the patient's approved diet history until a doctor verifies it.",
            doctor: auth.doctor,
            patient: auth.patient,
            appointment_id: auth.appointment.id,
            visit_id: visitId,
            data_sources: built.sources,
            patient_context: planResult.patient,
            environment: planResult.environment,
            model_prediction: planResult.model_prediction,
            plan: planResult.plan,
            excluded_foods: planResult.excluded_foods,
            warnings: planResult.warnings
        });

    } catch (err) {
        console.error("DIET GENERATE ERROR:", err.message);
        return res.status(500).json({
            success: false,
            message: "Unable to generate the diet plan."
        });
    }

});

/* =====================================================
   SEVEN-DAY PLAN REVIEW
   A generated plan is stored with verification_status='PENDING'.
   These endpoints are the ONLY way it can change state:
       POST /api/diet/plans/:planId/verify   → VERIFIED
       POST /api/diet/plans/:planId/reject   → REJECTED

   The patient, doctor, appointment and visit are resolved from the
   stored plan and re-checked against PostgreSQL. The client supplies
   only the plan id and the acting doctor id — never patient identity.
   REJECTED plans are recorded but are never returned by the approved
   history endpoints below.
===================================================== */

const PLAN_HISTORY_COLUMNS = `
    id, patient_id, doctor_id, visit_id, appointment_id,
    plan, model_prediction, patient_context, excluded_foods, warnings,
    verification_status, verified_at, rejected_at, doctor_notes, created_at
`;

/* Confirms the plan exists, belongs to the acting doctor, and is still
   linked to the same patient / doctor / appointment / visit in the DB. */
async function authorizePlanAccess(pool, planId, doctorId) {

    const planRes = await pool.query(
        `SELECT ${PLAN_HISTORY_COLUMNS} FROM diet_plans WHERE id = $1`,
        [planId]
    );
    if (!planRes.rows.length)
        return { ok: false, status: 404, message: "Diet plan not found." };

    const plan = planRes.rows[0];

    if (Number(plan.doctor_id) !== Number(doctorId))
        return { ok: false, status: 403, message: "This diet plan belongs to another doctor." };

    const auth = await authorizeDoctorForPatient(pool, {
        doctorId,
        patientId: plan.patient_id,
        appointmentId: plan.appointment_id
    });
    if (!auth.ok)
        return { ok: false, status: auth.status, message: auth.message };

    const visit = await resolveValidatedVisit(
        pool,
        plan.appointment_id,
        plan.patient_id,
        plan.doctor_id
    );
    if (!visit.ok)
        return { ok: false, status: visit.status, message: visit.message };

    if (plan.visit_id != null && Number(plan.visit_id) !== Number(visit.visitId))
        return {
            ok: false,
            status: 409,
            message: "The consultation visit stored with this plan no longer matches its appointment."
        };

    return { ok: true, plan, visitId: visit.visitId, auth };
}

async function handlePlanDecision(req, res, status) {

    const pool   = req.app.locals.pool;
    const body   = req.body || {};
    const planId = toPositiveInt(req.params.planId);
    const doctorId = toPositiveInt(body.doctor_id ?? body.doctorId);

    if (!planId)
        return res.status(422).json({ success: false, message: "A valid plan id is required." });
    if (!doctorId)
        return res.status(422).json({ success: false, message: "doctor_id is required." });

    let doctorNotes = body.doctor_notes ?? body.doctorNotes ?? null;
    if (doctorNotes != null) {
        doctorNotes = String(doctorNotes).trim() || null;
        if (doctorNotes && doctorNotes.length > 2000)
            return res.status(422).json({ success: false, message: "doctor_notes must be 2000 characters or fewer." });
    }

    const isVerified = status === "VERIFIED";

    try {
        const access = await authorizePlanAccess(pool, planId, doctorId);
        if (!access.ok)
            return res.status(access.status).json({ success: false, message: access.message });

        const plan = access.plan;

        /* Already in the requested state — idempotent success. */
        if (plan.verification_status === status) {
            return res.json({
                success: true,
                duplicate: true,
                plan_id: plan.id,
                status: plan.verification_status,
                patient_id: plan.patient_id,
                doctor_id: plan.doctor_id,
                visit_id: access.visitId,
                appointment_id: plan.appointment_id,
                verified_at: plan.verified_at,
                rejected_at: plan.rejected_at,
                message: isVerified
                    ? "This diet plan was already verified and saved."
                    : "This diet plan was already rejected."
            });
        }

        /* A verified plan can never be flipped to rejected afterwards. */
        if (plan.verification_status === "VERIFIED" && !isVerified)
            return res.status(409).json({
                success: false,
                message: "This diet plan has already been verified and cannot be rejected."
            });

        /* A rejected plan is final; generate a new plan instead. */
        if (plan.verification_status === "REJECTED" && isVerified)
            return res.status(409).json({
                success: false,
                message: "This diet plan was rejected. Generate a new plan before verifying."
            });

        const updated = await pool.query(`
            UPDATE diet_plans
               SET verification_status = $1,
                   verified_at = CASE WHEN $2 THEN NOW() ELSE NULL END,
                   rejected_at = CASE WHEN $2 THEN NULL ELSE NOW() END,
                   doctor_notes = COALESCE($3::text, doctor_notes),
                   visit_id = COALESCE(visit_id, $4::integer)
             WHERE id = $5
               AND verification_status = 'PENDING'
             RETURNING ${PLAN_HISTORY_COLUMNS}
        `, [status, isVerified, doctorNotes, access.visitId, plan.id]);

        if (!updated.rows.length) {
            const current = await pool.query(
                `SELECT verification_status FROM diet_plans WHERE id = $1`,
                [plan.id]
            );
            if (current.rows.length && current.rows[0].verification_status === status) {
                return res.json({
                    success: true,
                    duplicate: true,
                    plan_id: plan.id,
                    status,
                    message: isVerified
                        ? "This diet plan was already verified and saved."
                        : "This diet plan was already rejected."
                });
            }
            return res.status(409).json({
                success: false,
                message: "The diet plan was reviewed by another request. Reload and try again."
            });
        }

        const row = updated.rows[0];

        return res.json({
            success: true,
            duplicate: false,
            plan_id: row.id,
            id: row.id,
            status: row.verification_status,
            patient_id: row.patient_id,
            doctor_id: row.doctor_id,
            visit_id: row.visit_id,
            appointment_id: row.appointment_id,
            verified_at: row.verified_at,
            rejected_at: row.rejected_at,
            doctor_notes: row.doctor_notes,
            created_at: row.created_at,
            message: isVerified
                ? "Diet plan verified and saved to the patient's approved diet history."
                : "Diet plan rejected. It has not been published to the patient's approved diet history."
        });

    } catch (err) {
        console.error("DIET PLAN REVIEW ERROR:", err.message);
        return res.status(500).json({
            success: false,
            message: "Unable to record the diet plan review."
        });
    }
}

router.post("/plans/:planId/verify", (req, res) => handlePlanDecision(req, res, "VERIFIED"));
router.post("/plans/:planId/reject", (req, res) => handlePlanDecision(req, res, "REJECTED"));

/* ---- doctor view of one plan (any status) ------------ */
router.get("/plans/:planId", async (req, res) => {

    const pool     = req.app.locals.pool;
    const planId   = toPositiveInt(req.params.planId);
    const doctorId = toPositiveInt(req.query.doctor_id ?? req.query.doctorId);

    if (!planId)
        return res.status(422).json({ success: false, message: "A valid plan id is required." });
    if (!doctorId)
        return res.status(422).json({ success: false, message: "doctor_id is required." });

    try {
        const access = await authorizePlanAccess(pool, planId, doctorId);
        if (!access.ok)
            return res.status(access.status).json({ success: false, message: access.message });

        const plan = access.plan;

        return res.json({
            success: true,
            plan_id: plan.id,
            status: plan.verification_status,
            patient_id: plan.patient_id,
            doctor_id: plan.doctor_id,
            visit_id: access.visitId,
            appointment_id: plan.appointment_id,
            created_at: plan.created_at,
            verified_at: plan.verified_at,
            rejected_at: plan.rejected_at,
            doctor_notes: plan.doctor_notes,
            plan: plan.plan,
            model_prediction: plan.model_prediction,
            patient_context: plan.patient_context,
            excluded_foods: plan.excluded_foods,
            warnings: plan.warnings
        });

    } catch (err) {
        console.error("DIET PLAN FETCH ERROR:", err.message);
        return res.status(500).json({ success: false, message: "Unable to load the diet plan." });
    }
});

/* ---- approved plan history (VERIFIED only) ------------ */
router.get("/plans/history/:patientId", async (req, res) => {

    const pool = req.app.locals.pool;
    const guard = await guardPatientOwnership(pool, req.params.patientId, req.query.requesterId);
    if (!guard.ok)
        return res.status(guard.status).json({ success: false, message: guard.message });

    try {
        const result = await pool.query(`
            SELECT ${PLAN_HISTORY_COLUMNS}
            FROM diet_plans
            WHERE patient_id = $1
              AND verification_status = 'VERIFIED'
            ORDER BY verified_at DESC NULLS LAST, id DESC
        `, [req.params.patientId]);

        return res.json({
            success: true,
            count: result.rows.length,
            plans: result.rows
        });

    } catch (err) {
        console.error("DIET PLAN HISTORY ERROR:", err.message);
        return res.status(500).json({ success: false, message: "Unable to load the diet plan history." });
    }
});

/* ---- latest approved plan (VERIFIED only) ------------ */
router.get("/plans/latest/:patientId", async (req, res) => {

    const pool = req.app.locals.pool;
    const guard = await guardPatientOwnership(pool, req.params.patientId, req.query.requesterId);
    if (!guard.ok)
        return res.status(guard.status).json({ success: false, message: guard.message });

    try {
        const result = await pool.query(`
            SELECT ${PLAN_HISTORY_COLUMNS}
            FROM diet_plans
            WHERE patient_id = $1
              AND verification_status = 'VERIFIED'
            ORDER BY verified_at DESC NULLS LAST, id DESC
            LIMIT 1
        `, [req.params.patientId]);

        return res.json({
            success: true,
            plan: result.rows[0] || null
        });

    } catch (err) {
        console.error("DIET PLAN LATEST ERROR:", err.message);
        return res.status(500).json({ success: false, message: "Unable to load the latest diet plan." });
    }
});

router.initTables = initTables;
module.exports = router;
